from datetime import timedelta

from mkbot.domain.models import ActivityRequest, InboundEvent
from mkbot.runtime.clock import timestamp
from mkbot.runtime.inbox_handling import message_handling
from mkbot.runtime.lifecycle import audit


def test_other_conversations_deadline_and_forgotten_sources_stay_private(kernel, clock):
    actor = kernel.activities.create(
        ActivityRequest(kind="plan", goal="去仓库验收私人订单", conversation_id="private:other")
    )["id"]
    event = kernel.inbox.receive(
        InboundEvent(
            source="studio",
            external_id="group-incoming",
            sender_id="reed",
            conversation_kind="group",
            conversation_id="group:studio",
            text="现在方便帮我看看吗？",
            occurred_at=clock.now(),
        )
    )["id"]
    now = timestamp(clock.now())
    end = timestamp(clock.now() + timedelta(seconds=30))
    with kernel.db.transaction() as tx:
        audit(
            tx,
            "inbox.plan_first",
            event,
            {
                "activity_id": actor,
                "normally_eligible_at": now,
                "plan_deadline": end,
                "reconsider_at": end,
            },
            now,
        )
    detail = message_handling(kernel, event)["attention"]
    assert detail["activity_id"] == actor and detail["goal"] is None
    assert detail["plan_first"] == {"at": now, "reviewed_at": None}
    with kernel.db.transaction() as tx:
        audit(
            tx,
            "inbox.attention_received",
            event,
            {
                "activity_id": actor,
                "waiting_since": now,
                "eligible_at": end,
                "precedence": "wait_elapsed",
            },
            end,
        )
    assert message_handling(kernel, event)["attention"]["eligible_at"] is None
    assert kernel.inbox.page("all", "", 0, 10)["items"][0]["handling"]["eligible_at"] is None
    kernel.scheduler.replies.forget_event(event)
    detail = message_handling(kernel, event)["attention"]
    assert "plan_first" not in detail and detail["goal"] is None
