import json
from datetime import datetime, timedelta
from uuid import uuid4

import pytest
from test_memory import remember
from test_model_gateway import ScriptedProvider
from test_scheduler import choice, enable

from mkbot.domain.errors import NotFound, ObsoleteChatRequest
from mkbot.domain.models import InboundEvent, ReviewDecision, SleepRequest
from mkbot.runtime.kernel import Kernel


def put(k, tx, chat, text, sender, *, addressed=False, source="test"):
    return k.inbox.receive_in(
        tx,
        InboundEvent(
            source=source,
            external_id=str(uuid4()),
            sender_id=sender,
            conversation_id=chat,
            conversation_kind="private" if chat.startswith("private:") else "group",
            directed=addressed,
            text=text,
            occurred_at=k.clock.now(),
        ),
    )["id"]


def records(messages):
    return next(
        json.loads(m.content.split("\n", 1)[1])
        for m in messages
        if m.content.startswith("当前会话的最近记录：\n")
    )


async def test_ready_chat_dispatches_while_the_clock_advances(kernel, clock, monkeypatch):
    provider = ScriptedProvider(choice())
    enable(kernel, provider, debounce_seconds=2)
    with kernel.db.transaction() as tx:
        event_id = put(kernel, tx, "private:clock", "请确认", "sender")
    read_clock = clock.now

    def ticking_clock():
        clock.advance(seconds=0.001)
        return read_clock()

    monkeypatch.setattr(clock, "now", ticking_clock)
    assert (await kernel.scheduler.step())["status"] == "waiting"
    assert not provider.requests
    clock.advance(seconds=2)
    turn = await kernel.scheduler.step()
    assert turn["result"]["status"] == "completed"
    assert kernel.activities.get(turn["activity_id"])["trigger_event_ids"] == [event_id]
    assert len(provider.requests) == 1


@pytest.mark.parametrize("limit", [1, 80])
async def test_mention_and_known_cancellation_survive_a_full_group_queue(kernel, clock, limit):
    async def decide():
        seen = [r["text"] for r in records(provider.requests[-1].messages)]
        if "取消预约，原请求已撤回" in seen:
            return choice()
        return choice("reply", text="我会按原请求预约")

    provider = ScriptedProvider(decide)
    enable(kernel, provider, max_batch_events=limit)
    group = "group:busy"
    with kernel.db.transaction() as tx:
        for index in range(80):
            put(kernel, tx, group, f"闲聊 {index}", "bystander")
        request = put(kernel, tx, group, "请帮我预约", "organizer", addressed=True)
        for index in range(95):
            put(kernel, tx, group, f"后来的闲聊 {index}", "bystander")
        cancel = put(kernel, tx, group, "取消预约，原请求已撤回", "organizer")
        put(kernel, tx, group, "同名的另一平台账号", "organizer", source="another")
        put(kernel, tx, "private:other", "另一人的私事", "other")
    clock.advance(seconds=3)
    outcome = await kernel.scheduler.step()
    batch = kernel.activities.get(outcome["activity_id"])["trigger_event_ids"]
    assert request in batch and len(batch) <= limit
    seen = records(provider.requests[0].messages)
    assert [r["text"] for r in seen if r["text"].startswith("请帮") or "已撤回" in r["text"]] == [
        "请帮我预约",
        "取消预约，原请求已撤回",
    ]
    assert all(r["text"] not in {"同名的另一平台账号", "另一人的私事"} for r in seen)
    assert next(r["assigned"] for r in seen if r["source_ref"] == "event:" + cancel) == (limit > 1)
    decision = kernel.db.rows("SELECT status,decision FROM inbox WHERE event_id=?", (request,))[0]
    assert decision == {"status": "reviewed", "decision": "no_reply"}
    assert kernel.db.rows("SELECT status FROM inbox WHERE event_id=?", (cancel,))[0]["status"] == (
        "reviewed" if limit > 1 else "pending"
    )
    assert not kernel.outbox.list()


async def test_old_groups_keep_arriving_while_mentions_and_private_chats_are_reviewed(
    tmp_path, clock
):
    groups = [f"group:{i}" for i in range(12)]
    requested = [groups[0], "private:one", groups[5], "private:two"]
    times = {}
    ordinary_turns = 0

    async def review():
        clock.advance(seconds=2)  # 模型占用同一个执行槽。
        return choice()

    provider = ScriptedProvider(*([review] * 8))
    directory = tmp_path / "pressure"
    k = Kernel(directory, clock)
    try:
        enable(k, provider)
        with k.db.transaction() as tx:
            for chat in groups:
                for index in range(160):
                    put(k, tx, chat, f"{chat} 闲聊 {index}", f"sender-{index % 8}")
        for chat in groups[1:4]:
            k.scheduler._claim_batch(chat)  # 模拟重启前已领、尚未执行的普通批次。
        clock.advance(seconds=3 * 3600)
        with k.db.transaction() as tx:
            for chat in requested:
                event_id = put(k, tx, chat, "请确认 " + chat, "asker", addressed=chat in groups)
                times[event_id] = clock.now()
        clock.advance(seconds=3)

        serviced = []
        for turn in range(7):
            with k.db.transaction() as tx:
                for chat in groups:
                    for index in range(5):
                        put(k, tx, chat, f"{chat} 持续来信 {turn}/{index}", f"sender-{index}")
            result = await k.scheduler.step()
            batch = k.activities.get(result["activity_id"])
            assert batch["status"] == "completed"
            incoming = set(batch["trigger_event_ids"]) & times.keys()
            if incoming:
                serviced.append(batch["conversation_id"])
            else:
                ordinary_turns += 1
            if turn == 0:
                k.close()
                k = Kernel(directory, clock)
                k.models.register("primary", provider)
            clock.advance(seconds=1)
        assert serviced == requested
        assert ordinary_turns == 3
        rows = k.db.rows(
            "SELECT event_id,reviewed_at,review_count FROM inbox "
            "WHERE event_id IN (SELECT value FROM json_each(?))",
            (json.dumps(list(times)),),
        )
        waits = [
            (datetime.fromisoformat(r["reviewed_at"]) - times[r["event_id"]]).total_seconds()
            for r in rows
        ]
        assert sorted(waits) == [5, 11, 17, 23]
        assert all(r["review_count"] == 1 for r in rows)
        assert len(provider.requests) == 7
        dispatch = [
            json.loads(r["data"])
            for r in k.db.rows(
                "SELECT data FROM audit WHERE event_type='scheduler.dispatched' ORDER BY seq"
            )
        ]
        assert [r["addressed_wait_seconds"] for r in dispatch if r["addressed"]] == [3, 9, 15, 21]
    finally:
        k.close()


async def test_sleeping_flood_and_pinned_followups_keep_the_wake_boundary_on_restart(
    tmp_path, clock
):
    directory = tmp_path / "sleep-queue"
    k = Kernel(directory, clock)

    async def read_during_review():
        observed = k.history.read(activity_id, "event:" + notes[-1])
        assert observed["text"] == "原预约补充 5"
        for other in (notes[0], late):
            with pytest.raises(NotFound):
                k.history.read(activity_id, "event:" + other)
        return choice()

    provider = ScriptedProvider(read_during_review)
    try:
        enable(k, provider, max_batch_events=1, debounce_seconds=0)
        wake_at = clock.now() + timedelta(hours=7)
        k.lifecycle.request_sleep(SleepRequest(earliest_wake_at=wake_at, latest_wake_at=wake_at))
        with k.db.transaction() as tx:
            for n in range(1200):
                put(k, tx, f"group:{n % 8}", "群里闲聊", "passerby")
            request = put(k, tx, "group:3", "请确认原预约", "organizer", addressed=True)
            notes = [put(k, tx, "group:3", f"原预约补充 {i}", "organizer") for i in range(6)]
        assert (await k.scheduler.step())["status"] == "waiting"
        assert not provider.requests
        for table in ("activities", "model_calls", "memory_uses", "deliveries"):
            assert not k.db.rows(f"SELECT 1 FROM {table} LIMIT 1")
        clock.advance(seconds=7 * 3600)
        k.lifecycle.tick()
        k.scheduler._expire_and_wake()  # 记下本次唤醒的最后收件，再让新消息抵达。
        with k.db.transaction() as tx:
            late = put(k, tx, "group:3", "醒后才收到的更改", "organizer")
        activity_id = k.scheduler._claim_batch("group:3")
        k.close()
        k = Kernel(directory, clock)
        k.models.register("primary", provider)
        result = await k.scheduler.step()
        assert result["activity_id"] == activity_id and result["result"]["status"] == "completed"
        seen = records(provider.requests[0].messages)
        assert [r["source_ref"] for r in seen if r.get("read_only_followup")] == [
            "event:" + key for key in notes[-4:]
        ]
        assert [r["source_ref"] for r in seen if r["assigned"]] == ["event:" + request]
        assert "醒后才收到的更改" not in str(provider.requests[0])
        assert k.db.rows("SELECT count(*) AS n FROM inbox WHERE status='reviewed'") == [{"n": 1}]
    finally:
        k.close()


def test_recovery_distinguishes_a_pinned_note_from_a_new_or_separately_reviewed_request(kernel):
    enable(kernel, ScriptedProvider(), max_batch_events=1)
    with kernel.db.transaction() as tx:
        put(kernel, tx, "private:one", "原来的安排", "one")
        note = put(kernel, tx, "private:one", "我又补充了一句", "one")
    activity = kernel.scheduler._claim_batch("private:one")
    with kernel.db.read() as tx:
        kernel.scheduler.replies.assert_request_in(tx, activity)
    kernel.inbox.resolve(ReviewDecision(event_ids=[note], decision="no_reply", reason="人工已处置"))
    with kernel.db.read() as tx, pytest.raises(ObsoleteChatRequest):
        kernel.scheduler.replies.assert_request_in(tx, activity)


async def test_forgotten_followups_release_preview_space_and_stay_out_of_the_request(kernel):
    provider = ScriptedProvider(choice())
    enable(kernel, provider, max_batch_events=1)
    with kernel.db.transaction() as tx:
        put(kernel, tx, "private:one", "请核对原安排", "one")
        notes = [put(kernel, tx, "private:one", f"附带说明 {n}", "one") for n in range(6)]

    def forget_note(key, text):
        memory = remember(kernel, key, subjects=["test/one"], text=text, kind="fact")
        kernel.memory.forget(memory["id"], memory["revision"])

    forget_note(notes[-2], "附带说明 4")
    actor = kernel.scheduler._claim_batch("private:one")
    with kernel.db.read() as tx:
        pinned = {
            r[0]
            for r in tx.execute(
                "SELECT event_id FROM chat_batch_followups WHERE activity_id=?", (actor,)
            )
        }
        assert pinned == {notes[1], notes[2], notes[3], notes[5]}
    forget_note(notes[5], "附带说明 5")
    result = await kernel.scheduler.step()
    assert result["activity_id"] == actor and result["result"]["status"] == "completed"
    prompt = str(provider.requests[0])
    assert "附带说明 4" not in prompt and "附带说明 5" not in prompt
    seen = records(provider.requests[0].messages)
    assert [r["text"] for r in seen if r.get("read_only_followup")] == [
        "附带说明 1",
        "附带说明 2",
        "附带说明 3",
    ]
