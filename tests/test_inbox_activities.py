from datetime import timedelta

import pytest

from mkbot.channels.internal import ChatMessage
from mkbot.domain.errors import AdmissionDenied, Conflict
from mkbot.domain.models import ActivityRequest, InboundEvent, ReviewDecision
from mkbot.storage.database import encode


def event(clock, external_id="e1", conversation="private:a", sender="a", text="你好"):
    return InboundEvent(
        source="test",
        external_id=external_id,
        conversation_id=conversation,
        sender_id=sender,
        text=text,
        occurred_at=clock.now(),
    )


def test_replayed_event_is_deduplicated_and_collision_rejected(kernel, clock):
    first = kernel.inbox.receive(event(clock))
    again = kernel.inbox.receive(event(clock))
    assert first["id"] == again["id"] and again["duplicate"]
    assert len(kernel.inbox.list()) == 1
    with pytest.raises(Conflict):
        kernel.inbox.receive(event(clock, text="另一条内容"))


def test_inbox_search_counts_match_rows_and_keep_page_order(kernel, clock):
    first = kernel.inbox.receive(event(clock, "A", text="在图书馆集合"))["id"]
    second = kernel.inbox.receive(event(clock, "B", text="图书馆入口"))["id"]
    kernel.inbox.receive(event(clock, "C", text="去操场"))
    page = kernel.inbox.page("auto", " 图书馆 ", 0, 1)
    assert page["counts"] == {"all": 2, "pending": 2}
    assert page["status"] == "pending" and page["has_more"] and page["items"][0]["id"] == second
    assert kernel.inbox.page("pending", "图书馆", 1, 1)["items"][0]["id"] == first
    kernel.inbox.resolve(ReviewDecision(event_ids=[second], decision="no_reply", reason="已查看"))
    assert kernel.inbox.page("reviewed", "图书馆", 0, 1)["counts"] == {
        "reviewed": 1,
        "pending": 1,
        "all": 2,
    }


def test_own_message_does_not_create_review_candidate(kernel, clock):
    kernel.inbox.receive(event(clock, sender="mkbot"))
    assert kernel.inbox.batches() == []
    assert kernel.inbox.list()[0]["status"] == "ignored"


def test_batches_use_receipt_order_for_new_and_legacy_activity_sources(kernel, monkeypatch):
    # 同一时刻，第二条的 ID 排在第一条之前。这使 UUID 排序的错误可以稳定复现。
    keys = iter(["00000000-0000-4000-8000-000000000002", "00000000-0000-4000-8000-000000000001"])
    monkeypatch.setattr("mkbot.runtime.inbox.uuid4", lambda: next(keys))
    chat = kernel.chat.create()["id"]
    first = kernel.chat.send(chat, ChatMessage(request_id="one", text="请提醒我"))["id"]
    last = kernel.chat.send(chat, ChatMessage(request_id="two", text="取消刚才的提醒"))["id"]
    request = ActivityRequest(
        kind="chat", goal="合批审阅", conversation_id=chat, trigger_event_ids=[last, first, last]
    )
    actor = kernel.activities.create(request)["id"]
    stored = kernel.db.rows("SELECT trigger_event_ids FROM activities WHERE id=?", (actor,))
    assert stored[0]["trigger_event_ids"] == encode([first, last])
    with kernel.db.transaction() as tx:
        tx.execute(
            "UPDATE activities SET trigger_event_ids=? WHERE id=?", (encode([last, first]), actor)
        )
    assert kernel.activities.get(actor)["trigger_event_ids"] == [first, last]
    assert kernel.activities.list()[0]["trigger_event_ids"] == [first, last]
    assert kernel.chat.snapshot(chat)["activities"][0]["trigger_event_ids"] == [first, last]
    with pytest.raises(Conflict):
        kernel.activities.create(request.model_copy(update={"conversation_id": "private:other"}))


def test_batching_preserves_private_boundaries(kernel, clock):
    ids = [
        kernel.inbox.receive(event(clock, "a1"))["id"],
        kernel.inbox.receive(event(clock, "a2", text="后面不用了"))["id"],
    ]
    other = kernel.inbox.receive(event(clock, "b1", "private:b", "b"))["id"]
    assert sorted(len(b["events"]) for b in kernel.inbox.batches()) == [1, 2]
    with pytest.raises(Conflict):
        kernel.inbox.resolve(
            ReviewDecision(event_ids=[ids[0], other], decision="no_reply", reason="混合")
        )
    kernel.inbox.resolve(ReviewDecision(event_ids=ids, decision="no_reply", reason="请求已取消"))
    assert len(kernel.inbox.batches()) == 1
    assert kernel.outbox.list() == []


def test_defer_has_a_bounded_revisit_trigger(kernel, clock):
    received = kernel.inbox.receive(event(clock))
    kernel.inbox.resolve(
        ReviewDecision(
            event_ids=[received["id"]],
            decision="defer",
            reason="稍后看",
            revisit_at=clock.now() + timedelta(minutes=30),
        )
    )
    assert kernel.inbox.batches() == []
    clock.advance(seconds=1800)
    assert len(kernel.inbox.batches()) == 1
    kernel.inbox.resolve(
        ReviewDecision(
            event_ids=[received["id"]],
            decision="expired",
            reason="已过时",
        )
    )
    assert kernel.inbox.batches() == []


def test_steps_and_checkpoint_survive_pause_and_descendant(kernel):
    parent = kernel.activities.create(ActivityRequest(kind="read", goal="阅读主题"))
    active = kernel.activities.claim(parent["id"])
    assert kernel.activities.step(parent["id"], max_steps=2) == 1
    checkpoint = kernel.activities.checkpoint(parent["id"], active["version"], {"page": 3})
    with pytest.raises(Conflict):
        kernel.activities.checkpoint(parent["id"], active["version"], {"page": 1})
    kernel.activities.transition(parent["id"], "paused")
    resumed = kernel.activities.claim(parent["id"])
    assert resumed["checkpoint"] == checkpoint["checkpoint"]
    child = kernel.activities.create(
        ActivityRequest(kind="research", goal="跟进", parent_id=parent["id"])
    )
    kernel.activities.claim(child["id"])
    assert kernel.activities.step(child["id"], max_steps=2) == 2
    with pytest.raises(AdmissionDenied):
        kernel.activities.step(parent["id"], max_steps=2)
