from contextlib import closing
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from test_curiosity import actor
from test_internal_chat import model
from test_memory import activity, event, remember
from test_memory_dependencies import derive
from test_model_gateway import ScriptedProvider, answer
from test_reading import send
from test_scheduler import choice, enable, receive, setting

from mkbot.api.app import create_app
from mkbot.domain.errors import Conflict, NotFound
from mkbot.memory.contracts import ManualMemory, MemoryProposal
from mkbot.runtime.clock import timestamp
from mkbot.runtime.kernel import Kernel
from mkbot.runtime.lifecycle import audit


class EvaluationReceiver:
    def __init__(self):
        self.messages = []

    async def send(self, conversation_id, payload, action_key):
        self.messages.append((conversation_id, payload.get("text", ""), action_key))
        return {"ok": True, "action_key": action_key}


def use_previous_forget_path(k):
    # 旧版记忆页调用通用清理，记忆读取者和原始材料读取者会留下各自的失效原因。
    def legacy(tx, sources, *, memory_ids, reason):
        return k.memory.suppress_sources_in(tx, sources, memory_ids=memory_ids)

    k.memory.forget_sources_in = legacy


def test_source_inspector_uses_content_evidence_and_forgetting_propagates_forward(kernel, clock):
    k = kernel
    first = event(k, clock, text="长期偏好松烟线")
    keep = remember(k, first, text="用松烟线")
    second = event(k, clock, text="借桌和私人别名")
    parent = remember(k, second, text="私人别名")
    temporary = remember(
        k, second, kind="current_state", text="借桌", valid_until=clock.now() + timedelta(minutes=2)
    )
    aid = activity(k)
    k.memory.select_sources(aid, ["event:" + first, "event:" + second])
    child = derive(k, aid, ["event:" + second], "从私人别名形成的摘要")
    assert "event:" + first in child["scope_refs"]
    view = k.scheduler.replies
    assert [r["id"] for r in view.event_memories(first)["items"]] == [keep["id"]]
    one, two = view.event_memories(second, 0, 2), view.event_memories(second, 2, 2)
    assert one["has_more"] and not two["has_more"]
    assert {r["id"] for r in one["items"] + two["items"]} == {
        parent["id"],
        temporary["id"],
        child["id"],
    }
    clock.advance(seconds=120)
    assert (
        next(
            r["validity"]
            for r in view.event_memories(second)["items"]
            if r["id"] == temporary["id"]
        )
        == "expired"
    )
    assert not view.forget_event(second)["already_forgotten"]
    assert view.forget_event(second)["already_forgotten"]
    assert view.event_memories(second) == {
        "event_id": second,
        "items": [],
        "forgotten": True,
        "has_more": False,
    }
    for key in (parent["id"], child["id"], temporary["id"]):
        assert k.memory.get(key)["status"] == "forgotten"
    assert k.memory.get(keep["id"])["validity"] == "current"
    with k.db.read() as tx:
        with pytest.raises(Conflict, match="遗忘"):
            k.memory._source(tx, "event:" + second)
        assert k.memory._source(tx, "event:" + first)
    assert len([r for r in k.audit() if r["event_type"] == "inbox.source_forgotten"]) == 1


@pytest.mark.parametrize("entry", ["unfiled", "memory"])
async def test_forgotten_message_cannot_reenter_via_history_quotes_or_attachments(
    tmp_path, clock, entry
):
    with closing(Kernel(tmp_path, clock)) as k:
        setting(k, "diagnostics", enabled=True)
        peer = ScriptedProvider(answer("收到纸鹊编号。"))
        model(k, peer)
        chat = k.chat.create()["id"]
        doc = k.assets.store(chat, "样册.txt", "私用编号纸鹊".encode())
        incoming = send(k, chat, "编号是纸鹊", doc)
        ref = "event:" + incoming
        await k.scheduler.step()
        assert k.scheduler.replies.event_memories(incoming)["items"] == []
        [delivery] = k.outbox.list()
        assert delivery["status"] == "sent"
        if entry == "memory":
            saved = remember(k, incoming, text="编号是纸鹊", subjects=["internal-console/operator"])
            k.memory.forget(saved["id"], saved["revision"])
        else:
            k.scheduler.replies.forget_event(incoming)
        [snapshot] = k.db.rows("SELECT status,payload FROM model_input_snapshots")
        assert snapshot["payload"] is None
    with closing(Kernel(tmp_path, clock)) as k:
        assert k.scheduler.replies.forget_event(incoming)["already_forgotten"]
        [stored] = k.inbox.list()
        assert stored["source_forgotten"] and stored["payload"]["text"] == "编号是纸鹊"
        assert k.outbox.get(delivery["id"])["receipt"] == delivery["receipt"]
        assert not k.chat.quote_options(chat, query="纸鹊")["items"]
        with pytest.raises(NotFound):
            k.chat.quote_original(chat, ref)
        fresh = actor(k, chat)
        with pytest.raises(NotFound):
            k.history.read(fresh, ref)
        assert not k.reading.catalog(fresh, "", 0)["items"]


@pytest.mark.parametrize("stage", ["claimed", "model", "draft"])
@pytest.mark.parametrize("entry", ["inbox", "memory"])
async def test_source_forgetting_releases_sibling_into_original_budget(
    tmp_path, clock, stage, entry
):
    route, reply = "private:alice", "周五见。"
    with closing(Kernel(tmp_path, clock)) as k:
        old, other = (receive(k, body, route) for body in ("旧编号纸鹊", "周几见？"))
        saved = remember(k, old, text="旧编号纸鹊") if entry == "memory" else None

        def forget():
            if saved:
                return k.memory.forget(saved["id"], saved["revision"])
            return k.scheduler.replies.forget_event(old)

        async def first_answer():
            if stage == "model":
                forget()
            return choice("reply", text="纸鹊。")

        enable(
            k, ScriptedProvider(first_answer), debounce_seconds=0, conversation_cooldown_seconds=0
        )
        if stage == "claimed":
            k.scheduler._claim_batch(route)
        else:
            await k.scheduler.step()
        if stage != "model":
            forget()
        [original] = k.activities.list()
        assert not k.outbox.list() or all(d["status"] == "cancelled" for d in k.outbox.list())
        by_id = {r["id"]: r for r in k.inbox.list()}
        assert by_id[old]["status"] == "ignored" and by_id[other]["status"] == "pending"
    with closing(Kernel(tmp_path, clock)) as k:
        peer = ScriptedProvider(choice("reply", text=reply))
        k.models.register("primary", peer)
        clock.advance(seconds=5)
        turn = await k.scheduler.step()
        recovered = k.activities.get(turn["activity_id"])
        assert recovered["root_id"] == original["root_id"] and recovered["trigger_event_ids"] == [
            other
        ]
        assert len(peer.requests) == 1 and "纸鹊" not in str(peer.requests[0])
        [draft] = [d for d in k.outbox.list() if d["status"] == "pending"]
        receiver = EvaluationReceiver()
        await k.outbox.send(draft["id"], receiver)
        assert len(receiver.messages) == 1 and receiver.messages[0][:2] == (route, reply)


def test_http_source_forgetting_requires_operator_and_human_incoming(tmp_path, clock):
    token = "local-memory-test-admin"
    with TestClient(create_app(tmp_path, token, clock=clock)) as client:
        k = client.app.state.kernel
        real = event(k, clock)
        own = k.db.rows("SELECT self_id FROM characters WHERE id='main'")[0]["self_id"]
        invalid = [event(k, clock, sender=own), event(k, clock, kind="system")]
        path = f"/api/inbox/{real}"
        assert client.post(path + "/forget").status_code == 401
        client.headers["Authorization"] = "Bearer " + token
        assert client.get(path + "/memories", params={"limit": 0}).status_code == 422
        for eid in invalid + ["missing"]:
            code = 404 if eid == "missing" else 409
            assert client.get(f"/api/inbox/{eid}/memories").status_code == code
            assert client.post(f"/api/inbox/{eid}/forget").status_code == code
        assert not client.get(path + "/memories").json()["forgotten"]
        assert client.post(path + "/forget").json()["forgotten"]
        assert client.get(path + "/memories").json()["forgotten"]


@pytest.mark.parametrize("stage", ["leased", "draft", "sent", "unknown", "channel_cancelled"])
async def test_recover_preexisting_forgotten_sources_only_reopens_unsent_requests(
    tmp_path, clock, stage
):
    receiver = EvaluationReceiver()
    with closing(Kernel(tmp_path, clock)) as k:
        old, other = (receive(k, text) for text in ("旧号纸鹊", "集合时间？"))
        item = remember(k, old, text="旧号纸鹊")
        enable(k, ScriptedProvider(choice("reply", text="纸鹊，14:00。")), debounce_seconds=0)
        if stage == "leased":
            original = k.scheduler._claim_batch("private:alice")
        else:
            original = (await k.scheduler.step())["activity_id"]
            draft = k.outbox.list()[0]["id"]
            if stage == "sent":
                await k.outbox.send(draft, receiver)
            elif stage == "unknown":
                k.outbox.claim(draft)
                k.outbox.settle(draft, "unknown", error="平台回执中断")
            elif stage == "channel_cancelled":
                now = timestamp(k.clock.now())
                with k.db.transaction() as tx:
                    tx.execute(
                        "UPDATE deliveries SET status='cancelled',error=?,updated_at=? "
                        "WHERE id=? AND status='pending'",
                        ("渠道已撤回草稿", now, draft),
                    )
                    audit(tx, "delivery.cancelled", draft, {"reason": "渠道已撤回草稿"}, now)
        # 用旧版本的记忆页保存方式建立遗留状态，随后只走实例的正常启动入口。
        use_previous_forget_path(k)
        k.memory.forget(item["id"], 1)
        assert k.inbox.list()[-1]["status"] != "ignored"
    for _ in range(2):
        with closing(Kernel(tmp_path, clock)) as k:
            rows = {row["id"]: row for row in k.inbox.list()}
            assert rows[old]["status"] == "ignored"
            closed = stage in ("sent", "unknown", "channel_cancelled")
            assert rows[other]["status"] == ("reviewed" if closed else "pending")
            assert not k.db.rows("SELECT 1 FROM inbox_leases")
    with closing(Kernel(tmp_path, clock)) as k:
        provider = ScriptedProvider(choice("reply", text="14:00。"))
        k.models.register("primary", provider)
        clock.advance(seconds=11)
        resumed = await k.scheduler.step()
        if closed:
            assert resumed["status"] == "waiting" and not provider.requests
        else:
            actor = k.activities.get(resumed["activity_id"])
            assert actor["root_id"] == original and actor["trigger_event_ids"] == [other]
            assert "纸鹊" not in str(provider.requests)
            [draft] = [d for d in k.outbox.list() if d["status"] == "pending"]
            await k.outbox.send(draft["id"], receiver)
        assert len(receiver.messages) == int(stage not in ("unknown", "channel_cancelled"))


async def test_upgrade_recovers_a_draft_based_only_on_a_forgotten_manual_memory(tmp_path, clock):
    with closing(Kernel(tmp_path, clock)) as k:
        item = k.memory.create_manual(
            ManualMemory(
                kind="fact", subjects=["self"], content="交稿日期是周五", scope=["private:alice"]
            )
        )
        eid = receive(k, "请确认交稿日期")
        enable(k, ScriptedProvider(choice("reply", text="周五交。")), debounce_seconds=0)
        original = (await k.scheduler.step())["activity_id"]
        assert k.db.rows(
            "SELECT 1 FROM memory_selections WHERE activity_id=? AND memory_id=?",
            (original, item["id"]),
        )
        use_previous_forget_path(k)
        k.memory.forget(item["id"], item["revision"])
        assert [r["status"] for r in k.outbox.list()] == ["cancelled"]
        assert not k.db.rows("SELECT 1 FROM memory_suppression WHERE source_id LIKE 'event:%'")
    with closing(Kernel(tmp_path, clock)) as k:
        assert k.inbox.list()[0]["status"] == "pending"
        clock.advance(seconds=11)
        peer = ScriptedProvider(choice("reply", text="你希望哪天交？"))
        k.models.register("primary", peer)
        actor = k.activities.get((await k.scheduler.step())["activity_id"])
        assert actor["root_id"] == original and actor["trigger_event_ids"] == [eid]
        assert len(peer.requests) == 1 and "周五" not in str(peer.requests[0])


def test_forget_preview_pages_include_scope_and_guard_changes_to_related_records(kernel, clock):
    k = kernel
    first, other = (
        event(k, clock, text=text) for text in ("样册借用登记", "只在同轮提到的开门时间")
    )
    refs = ["event:" + first, "event:" + other]
    retained = remember(k, other, text="平常九点开门")
    actor_id = activity(k)
    k.memory.select_sources(actor_id, refs)
    record = derive(k, actor_id, refs[:1], "样册在资料室")

    def preview(offset):
        return k.memory.forget_preview(record["id"], offset, 1)

    before, second = preview(0), preview(1)
    assert before["incoming"]["total"] == before["incoming"]["waiting"] == 2
    assert before["incoming"]["items"][0]["id"] == first
    assert second["incoming"]["items"][0]["role"] == "scope"
    assert second["incoming"]["items"][0]["excerpt"] == "只在同轮提到的开门时间"
    assert before["expected_impact"] == second["expected_impact"]
    assert not k.db.rows("SELECT * FROM memory_suppression")
    remember(k, first, text="样册是第三册")
    with pytest.raises(Conflict, match="再次确认"):
        k.memory.forget(record["id"], before["expected_revision"], before["expected_impact"])
    assert all(row["status"] == "pending" for row in k.inbox.list())
    k.scheduler.replies.forget_event(first)
    gone = k.memory.get(record["id"])
    with pytest.raises(Conflict, match="已遗忘"):
        preview(0)
    with pytest.raises(Conflict, match="已遗忘"):
        k.memory.forget(gone["id"], gone["revision"])
    assert k.memory.get(retained["id"])["status"] == "active"


async def test_forgetting_one_record_can_remove_multiple_requests_with_one_surviving_sibling(
    kernel, clock
):
    k = kernel
    first, second, keep = (receive(k, text) for text in ("私人甲纸鹊", "私人乙木鸢", "几点开门？"))
    item = k.memory.propose(
        MemoryProposal(
            kind="fact",
            subjects=["test/alice"],
            content="两项编号",
            source_refs=["event:" + first, "event:" + second],
        ),
        operator=True,
    )
    provider = ScriptedProvider(
        choice("reply", text="原来两项编号都在。"), choice("reply", text="14:00。")
    )
    enable(k, provider, debounce_seconds=0)
    old = (await k.scheduler.step())["activity_id"]
    [cancelled] = k.outbox.list()
    k.memory.forget(item["id"], item["revision"])
    assert k.outbox.get(cancelled["id"])["status"] == "cancelled"
    by_id = {r["id"]: r for r in k.inbox.list()}
    assert {r["id"] for r in by_id.values() if r["status"] == "ignored"} == {first, second}
    assert by_id[keep]["status"] == "pending"
    clock.advance(seconds=11)
    actor = k.activities.get((await k.scheduler.step())["activity_id"])
    assert actor["root_id"] == old and actor["trigger_event_ids"] == [keep]
    assert len(provider.requests) == 2 and all(
        word not in str(provider.requests[1]) for word in ("纸鹊", "木鸢")
    )
