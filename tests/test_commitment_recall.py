import json
from contextlib import closing
from datetime import timedelta

import pytest
from test_model_gateway import ScriptedProvider, answer
from test_plan_followup import promise_reply
from test_plans import progress
from test_scheduler import choice, enable

from mkbot.channels.internal import ChatMessage
from mkbot.domain.errors import Conflict
from mkbot.domain.models import SleepRequest
from mkbot.models.contracts import ModelReply, ToolCall, Usage
from mkbot.runtime.clock import timestamp
from mkbot.runtime.kernel import Kernel
from mkbot.runtime.plan_change_contracts import PlanChangeResponse
from mkbot.runtime.planning import ManualPlan


def visible_plans(request):
    prefix = "当前受众可用的目标与进度资料：\n"
    return next(
        (
            json.loads(message.content.removeprefix(prefix))
            for message in request.messages
            if message.content.startswith(prefix)
        ),
        [],
    )


def other_promise(
    kernel, conversation, title, deadline, *, beneficiary="internal-console/operator"
):
    return kernel.plans.create(
        ManualPlan(
            conversation_id=conversation,
            goal=title,
            acceptance_criteria=title,
            next_step="核对并交付",
            deadline_at=deadline,
            beneficiary_id=beneficiary,
            commitment_note="此前在本会话约定",
            completion_mode="delivered",
        )
    )


@pytest.mark.parametrize("original_hour", [14, 10], ids=["after-wake", "during-sleep"])
async def test_named_commitment_rescheduled_after_sleep_and_fulfilled_on_the_new_day(
    tmp_path, clock, original_hour
):
    clock.advance(seconds=12 * 3600)
    start = clock.now()  # 周五 21:00，角色使用 Asia/Shanghai。
    old_due = start + timedelta(hours=original_hour)
    old_deadline = start + timedelta(hours=15)
    new_due = start + timedelta(hours=42)
    new_deadline = new_due + timedelta(hours=1)
    wake = start + timedelta(hours=12)
    goal = "整理银杏观测手册"
    instance = tmp_path / "instance"
    with closing(Kernel(instance, clock)) as k:
        first = ScriptedProvider(
            promise_reply(
                clock,
                goal=goal,
                beneficiary_id="internal-console/operator",
                next_step="核对观测图例",
                acceptance_criteria="附上银杏图例",
                due_at=old_due.isoformat(),
                deadline_at=old_deadline.isoformat(),
            )
        )
        enable(k, first, debounce_seconds=0, conversation_cooldown_seconds=0)
        chat = k.chat.create("观测日程")["id"]
        other = k.chat.create("独立私聊")["id"]
        k.chat.send(chat, ChatMessage(request_id="ask", text="明天交给我银杏观测手册好吗？"))
        await k.scheduler.step()
        (original,) = k.plans.list()
        assert original["announcement"]["status"] == "sent"
        key = original["id"]
        for title in (
            "铅笔清单",
            "晚餐食谱",
            "海边相册",
            "钟表目录",
            "春季茶单",
            "练习琴谱",
            "雨量记录",
        ):
            clock.advance(seconds=2)
            other_promise(k, chat, title, start + timedelta(days=3))
        unrelated = other_promise(k, other, goal, new_deadline)
        k.lifecycle.request_sleep(SleepRequest(earliest_wake_at=wake, latest_wake_at=wake))
        clock.advance(seconds=3 * 3600)
        note = k.chat.send(
            chat, ChatMessage(request_id="move", text="银杏观测手册改到周日下午给我，可以吗？")
        )
        await k.scheduler.step()
        assert k.lifecycle.state()["phase"] == "sleeping" and len(first.requests) == 1
        assert k.plans.get(key)["terms_revision"] == 1

    with closing(Kernel(instance, clock)) as k:

        async def propose_from_visible_terms():
            # 独立作答只能从该次请求取得目标编号和当前版本。
            candidates = visible_plans(model.requests[-1])
            found = [plan for plan in candidates if plan["goal"] == goal]
            if len(found) != 1:
                return answer("请再说明是哪一项约定。")
            return ModelReply(
                tool_calls=[
                    ToolCall(
                        id="reschedule",
                        name="plans__change",
                        arguments={
                            "plan_id": found[0]["id"],
                            "expected_version": found[0]["version"],
                            "kind": "reschedule",
                            "reason": "收到原会话的改期请求",
                            "next_step": "周日下午交付手册",
                            "due_at": new_due.isoformat(),
                            "deadline_at": new_deadline.isoformat(),
                        },
                    )
                ],
                usage=Usage(input_tokens=10, output_tokens=10),
            )

        model = ScriptedProvider(propose_from_visible_terms, choice())
        k.models.register("primary", model)
        clock.advance(seconds=(wake - clock.now()).total_seconds())
        reviewed = await k.scheduler.step()
        candidates = visible_plans(model.requests[0])
        assert len(candidates) == 5 and candidates[0]["id"] == key
        assert unrelated["id"] not in str(model.requests[0].messages)
        assert k.activities.get(reviewed["activity_id"])["trigger_event_ids"] == [note["id"]]
        (proposal,) = k.plans.get(key)["changes"]
        assert proposal["notice"]["status"] == "sent"
        assert proposal["status"] == "pending" and k.plans.get(key)["deadline_at"] == timestamp(
            old_deadline
        )
        (notice,) = [m for m in k.chat.snapshot(chat)["messages"] if m.get("plan_change")]
        action = notice["plan_change"]
        assert action["can_respond"] and action["id"] == proposal["id"]
        acceptance = PlanChangeResponse(expected_revision=action["revision"], decision="accept")
        with pytest.raises(Conflict, match="参与者"):
            k.plans.changes.respond(action["id"], acceptance, conversation_id=other)
        receipt = k.plans.changes.respond(action["id"], acceptance, conversation_id=chat)
        duplicate = k.plans.changes.respond(action["id"], acceptance, conversation_id=chat)
        assert receipt["response_event_id"] == duplicate["response_event_id"]
        assert k.plans.get(key)["due_at"] == timestamp(new_due)
        clock.advance(seconds=2)
        await k.scheduler.step()
        assert not k.plans.get(key)["fulfillment"]
        if old_due > clock.now():
            clock.advance(seconds=(old_due - clock.now()).total_seconds())
            await k.scheduler.step()
            assert not k.plans.get(key)["fulfillment"]

    with closing(Kernel(instance, clock)) as k:
        final = ScriptedProvider(
            progress(clock, "completed", delivery_text="银杏观测手册和图例已备好。")
        )
        k.models.register("primary", final)
        clock.advance(seconds=(new_due - clock.now()).total_seconds() - 1)
        await k.scheduler.step()
        assert not final.requests
        clock.advance(seconds=1)
        await k.scheduler.step()
        k.plans.reconcile()
        saved = k.plans.get(key)
        assert len(final.requests) == 1 and saved["status"] == "completed"
        assert saved["root_id"] == original["root_id"] and saved["terms_revision"] == 2
        assert saved["deadline_at"] == timestamp(new_deadline)
        assert saved["fulfillment"]["status"] == "sent"
        delivery = k.outbox.get(saved["fulfillment"]["id"])
        assert delivery["conversation_id"] == chat and delivery["sent_at"] == timestamp(new_due)
        assert (
            k.plans.get(unrelated["id"])["terms_revision"] == 1
            and k.chat.snapshot(other)["messages"] == []
        )


async def test_chat_can_read_the_matching_part_of_a_long_criterion_and_keeps_the_five_plan_limit(
    kernel, clock
):
    chat = kernel.chat.create("标本资料")["id"]
    clue = "必须附上 Zinnia 风干标本的馆藏号"
    original = kernel.plans.create(
        ManualPlan(
            conversation_id=chat,
            goal="更新这一册目录",
            next_step="装订目录",
            acceptance_criteria="按采集顺序登记。" * 115 + clue + "。用素色纸封底。",
        )
    )
    for index in range(7):
        clock.advance(seconds=1)
        other_promise(kernel, chat, f"杂志第 {index} 期", clock.now() + timedelta(hours=4))
    recent = [p["id"] for p in kernel.plans.list()[:5]]
    model = ScriptedProvider(choice(), choice())
    enable(kernel, model, debounce_seconds=0, conversation_cooldown_seconds=0)
    kernel.chat.send(
        chat, ChatMessage(request_id="clue", text="那份带 ＺＩＮＮＩＡ 风干标本的目录有什么要求？")
    )
    await kernel.scheduler.step()
    candidates = visible_plans(model.requests[0])
    assert len(candidates) == 5 and candidates[0]["id"] == original["id"]
    excerpt = candidates[0]["acceptance_criteria"]
    assert candidates[0]["summary_truncated"] and clue in excerpt and len(excerpt) <= 502
    assert excerpt.strip("…") in original["acceptance_criteria"]
    clock.advance(seconds=3)
    kernel.chat.send(chat, ChatMessage(request_id="other", text="hello"))
    await kernel.scheduler.step()
    assert [p["id"] for p in visible_plans(model.requests[1])] == recent
