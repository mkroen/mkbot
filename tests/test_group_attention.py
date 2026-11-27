import json
from contextlib import closing
from datetime import timedelta
from uuid import uuid4

import pytest
from test_plan_changes import commitment
from test_scheduler import receive, setting

from mkbot.domain.errors import NotFound
from mkbot.domain.models import InboundEvent, ReviewDecision
from mkbot.runtime.chat_revisit import capture_in
from mkbot.runtime.clock import timestamp
from mkbot.runtime.kernel import Kernel


class _DummyReceiver:
    def __init__(self):
        self.messages = []

    async def send(self, conversation_id, payload, action_key):
        self.messages.append((conversation_id, payload, action_key))
        return {"ok": True, "action_key": action_key}


def test_preemption_deadline_starts_when_the_commitment_becomes_imminent(kernel, clock):
    start = clock.now()
    commitment(kernel, clock, conversation_id="group:a", deadline_at=start + timedelta(seconds=310))
    receive(kernel, "你方便吗", "group:a", conversation_kind="group")
    receive(kernel, "你方便吗", "group:b", conversation_kind="group")
    batches = {r["conversation_id"]: r for r in kernel.scheduler._candidates()}
    assert batches["group:a"]["interrupt_at"] == timestamp(start + timedelta(seconds=130))
    assert batches["group:b"]["interrupt_at"] == timestamp(start + timedelta(seconds=180))
    assert kernel.commitments.attention_terms("group:a", "test/other") == (0, None)


async def test_deferred_group_history_freezes_at_claim_and_survives_restart(tmp_path, clock):
    path = tmp_path / "instance"
    group = "group:study"
    with closing(Kernel(path, clock, channel_adapters=())) as k:
        setting(k, "scheduler", max_batch_events=1)
        original = receive(k, "等群里公布", group, conversation_kind="group")
        k.inbox.resolve(
            ReviewDecision(
                event_ids=[original],
                decision="defer",
                reason="稍后复核",
                revisit_at=clock.now() + timedelta(seconds=30),
            )
        )
        clock.advance(seconds=30)

        def publish(source, route, kind, text):
            item = k.assets.store(route, text + ".txt", text.encode())
            event = k.inbox.receive(
                InboundEvent(
                    source=source,
                    external_id=str(uuid4()),
                    sender_id="desk",
                    conversation_id=route,
                    conversation_kind=kind,
                    occurred_at=clock.now(),
                    text=text,
                    attachments=[{"asset_id": item["id"]}],
                )
            )["id"]
            with k.db.transaction() as tx:
                tx.execute(
                    "UPDATE assets SET source_ref=? WHERE id=?", ("event:" + event, item["id"])
                )
            return event, item["id"]

        public, public_file = publish("test", group, "group", "同群公开的公告")
        withdrawn = publish("test", group, "group", "已经撤回的公告")
        # 模拟两条渠道碰巧使用相同的字符串会话号，并覆盖非公开消息和其他群。
        hidden = [
            publish("another", group, "group", "其它平台的公告"),
            publish("test", group, "private", "不同类型的公告"),
            publish("test", "group:other", "group", "隔壁群的公告"),
            withdrawn,
        ]
        for eid in [public, *(key for key, _ in hidden)]:
            k.inbox.resolve(ReviewDecision(event_ids=[eid], decision="no_reply", reason="已经看过"))
        receiver = _DummyReceiver()
        prior = k.outbox.enqueue(str(uuid4()), group, {"text": "已送达的答复"})
        await k.outbox.send(prior["id"], receiver)
        unseen = k.outbox.enqueue(str(uuid4()), group, {"text": "未送达的草稿"})
        turn = k.scheduler._claim_batch(group)
        assert k.activities.get(turn)["trigger_event_ids"] == [original]
        with k.db.transaction() as tx:
            k.memory._source(tx, "event:" + withdrawn[0])
            k.scheduler.replies.recall_source_in(tx, withdrawn[0], "群公告撤回")
        after, after_file = publish("test", group, "group", "领取之后的公告")
        later = k.outbox.enqueue(str(uuid4()), group, {"text": "领取之后的答复"})
        await k.outbox.send(later["id"], receiver)
        with k.db.read() as tx:
            edge = tx.execute("SELECT rowid FROM events WHERE id=?", (public,)).fetchone()[0]
            frozen = capture_in(tx, group, [original], edge, timestamp(clock.now()))
            assert frozen["edge"] == edge and frozen["sources"] == ["test"]
            settled = tx.execute(
                "SELECT seq FROM audit WHERE event_type='delivery.settled' AND entity_id=?",
                (prior["id"],),
            ).fetchone()[0]
            assert frozen["audit"] < settled
    with closing(Kernel(path, clock, channel_adapters=())) as k:
        k.activities.claim(turn)
        activity = k.activities.get(turn)
        prompts = k.context.build(activity)
        recent = next(m.content for m in prompts if m.content.startswith("当前会话的最近记录："))
        rows = {r["source_ref"]: r for r in json.loads(recent.split("\n", 1)[1])}
        assert set(rows) == {"event:" + public, "event:" + original}
        assert rows["event:" + public]["revisit_update"] and not rows["event:" + public]["assigned"]
        assert k.history.read(turn, "event:" + public)["text"] == "同群公开的公告"
        assert [r["source_ref"] for r in k.history.recent_replies(turn)] == [
            "delivery:" + prior["id"]
        ]
        assert [r["id"] for r in k.reading.catalog(turn, "", 0)["items"]] == [public_file]
        for eid, _ in [*hidden, (after, after_file)]:
            with pytest.raises(NotFound):
                k.history.read(turn, "event:" + eid)
        for delivery in [unseen, later]:
            with pytest.raises(NotFound):
                k.history.read(turn, "delivery:" + delivery["id"])
