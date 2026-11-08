import json
import sqlite3
from datetime import timedelta
from uuid import uuid4

import pytest
from conftest import restore_v13_plan_schema
from test_memory import activity, event, remember
from test_model_gateway import ScriptedProvider
from test_plans import new_plan, progress
from test_scheduler import enable, receive

from mkbot.domain.errors import AdmissionDenied, Conflict
from mkbot.domain.models import SleepRequest, StrictModel
from mkbot.models.contracts import ModelReply, ToolCall, Usage
from mkbot.plugins.contracts import Manifest, Plugin, Tool, ToolResult
from mkbot.runtime.kernel import Kernel
from mkbot.runtime.planning import ManualPlan, PlanEdit, PlanOutcome, PlanPromise, PlanProposal
from mkbot.storage.database import SCHEMA_VERSION


def edit(kernel, plan, **changes):
    current = kernel.plans.get(plan["id"])
    request = dict(
        goal=current["goal"],
        next_step=current["next_step"],
        expected_version=current["version"],
        status=current["status"],
        progress=current["progress"],
    )
    return kernel.plans.edit(plan["id"], PlanEdit(**(request | changes)))


def delivered_plan(kernel, clock, **changes):
    return new_plan(
        kernel,
        clock,
        conversation_id="private:alice",
        acceptance_criteria="交付四格草稿",
        completion_mode="delivered",
        **changes,
    )


def promise_reply(clock, **changes):
    args = dict(
        goal="整理阅读清单",
        next_step="核对书目",
        beneficiary_id="test/alice",
        acceptance_criteria="发来三本书及理由",
        deadline_at=(clock.now() + timedelta(hours=1)).isoformat(),
    )
    return ModelReply(
        tool_calls=[ToolCall(id=str(uuid4()), name="plans__promise", arguments=args | changes)],
        usage=Usage(input_tokens=10, output_tokens=10),
    )


def settle(kernel, delivery_id, status="sent"):
    kernel.outbox.claim(delivery_id)
    return kernel.outbox.settle(
        delivery_id, status, receipt={"platform_id": delivery_id} if status == "sent" else None
    )


def test_dependency_dag_scope_and_legacy_edits_preserve_new_fields(kernel, clock):
    a = new_plan(kernel, clock)
    b = new_plan(
        kernel,
        clock,
        depends_on=[a["id"]],
        priority=40,
        deadline_at=clock.now() + timedelta(hours=2),
        acceptance_criteria="构图完整",
    )
    with pytest.raises(Conflict, match="循环"):
        edit(kernel, a, depends_on=[b["id"]])
    with pytest.raises(Conflict, match="同一会话"):
        new_plan(kernel, clock, conversation_id="private:bob", depends_on=[a["id"]])
    saved = edit(kernel, b, progress="准备好了")
    assert saved["depends_on"] == [a["id"]]
    assert saved["priority"] == 40 and saved["deadline_at"] == b["deadline_at"]
    assert saved["acceptance_criteria"] == "构图完整"


def test_v13_migration_preserves_existing_goals_without_inventing_promises(tmp_path, clock):
    directory = tmp_path / "v13"
    old = Kernel(directory, clock)
    plan = new_plan(old, clock)
    edit(old, plan, progress="已有进度", due_at=clock.now())
    old.close()
    with sqlite3.connect(directory / "mkbot.sqlite3") as tx:
        restore_v13_plan_schema(tx)
        tx.execute("PRAGMA user_version=13")
    new = Kernel(directory, clock)
    try:
        saved = new.plans.get(plan["id"])
        assert saved["progress"] == "已有进度" and saved["due_at"] == plan["due_at"]
        assert saved["root_id"] == plan["root_id"] and saved["steps"] == 0
        assert saved["completion_mode"] == "reported" and saved["beneficiary_id"] is None
        assert not saved["evidence"] and not saved["depends_on"]
        assert new.db.rows("PRAGMA user_version")[0]["user_version"] == SCHEMA_VERSION
    finally:
        new.close()


async def test_waiting_dependency_keeps_due_and_unblocks_once_with_original_root(kernel, clock):
    first = kernel.plans.create(ManualPlan(goal="先收集材料", next_step="找材料"))
    second = new_plan(kernel, clock, depends_on=[first["id"]], priority=30)
    provider = ScriptedProvider(progress(clock, "completed"))
    enable(kernel, provider)
    for _ in range(3):
        await kernel.scheduler.step()
        clock.advance(seconds=60)
    saved = kernel.plans.get(second["id"])
    assert saved["due_at"] == second["due_at"] and saved["blockers"]
    assert kernel.plans.next_at() is None and not provider.requests
    edit(kernel, first, status="completed", next_step="", progress="资料已齐")
    assert kernel.plans.next_at() == second["due_at"]
    await kernel.scheduler.step()
    saved = kernel.plans.get(second["id"])
    assert saved["status"] == "completed" and len(saved["runs"]) == 1
    run = kernel.activities.get(saved["runs"][0]["id"])
    assert run["priority"] == 30 and run["root_id"] == second["root_id"]
    assert first["root_id"] != run["root_id"]
    assert "资料已齐" in str(provider.requests[0].messages)
    await kernel.scheduler.step()
    assert len(provider.requests) == 1


def test_cancelled_prerequisite_does_not_erase_dependent_progress(kernel, clock):
    first = new_plan(kernel, clock)
    second = new_plan(kernel, clock, depends_on=[first["id"]])
    edit(kernel, second, progress="已确认的独立准备结果", due_at=clock.now())
    edit(kernel, first, status="cancelled")
    saved = kernel.plans.get(second["id"])
    assert saved["progress"] == "已确认的独立准备结果"
    assert "取消" in saved["blockers"][0]
    assert saved["due_at"] is not None
    assert not kernel.db.rows("SELECT * FROM context_invalidations")


def test_edit_preserves_unchanged_past_due_while_dependency_waits(kernel, clock):
    first = new_plan(kernel, clock)
    second = new_plan(kernel, clock, depends_on=[first["id"]])
    clock.advance(seconds=3600)
    saved = edit(kernel, second, progress="独立准备已完成", due_at=second["due_at"])
    assert saved["due_at"] == second["due_at"] and saved["progress"] == "独立准备已完成"


def test_refreshed_chat_reuses_unsent_promise_without_allocating_new_goal(kernel, clock):
    enable(kernel, ScriptedProvider(), debounce_seconds=0, max_plans_per_root=1)
    receive(kernel)
    parent = kernel.scheduler._claim_batch("private:alice")
    kernel.activities.claim(parent)
    request = PlanPromise.model_validate(promise_reply(clock).tool_calls[0].arguments)
    plan = kernel.plans.create(request, activity_id=parent, key="first")
    assert "Asia/Shanghai" in plan["announcement_text"] and "alice" in plan["announcement_text"]
    # 模拟受限上下文刷新已撤销尚未发送的终止决定，原本地创建操作仍已确认。
    with kernel.db.transaction() as tx:
        tx.execute(
            "UPDATE activity_decisions SET status='invalidated',payload='{}' WHERE activity_id=?",
            (parent,),
        )
    again = kernel.plans.create(request, activity_id=parent, key="after-refresh")
    assert again["id"] == plan["id"] and len(kernel.plans.list()) == 1
    assert kernel.scheduler.decision(parent)["data"]["plan_id"] == plan["id"]
    assert again["root_id"] == plan["root_id"]


async def test_progress_notice_is_visible_and_blocks_next_round_until_receipt(kernel, clock):
    plan = delivered_plan(kernel, clock)
    provider = ScriptedProvider(progress(clock, delivery_text="草稿已经完成，下一次补色"))
    enable(kernel, provider)
    await kernel.scheduler.step()
    saved = kernel.plans.get(plan["id"])
    assert len(saved["notices"]) == 1 and saved["notices"][0]["status"] == "pending"
    clock.advance(seconds=60)
    assert kernel.plans.next_at() is None
    await kernel.scheduler.step()
    assert len(provider.requests) == 1
    settle(kernel, saved["notices"][0]["id"])
    assert kernel.plans.next_at() == saved["due_at"]


async def test_overdue_deadline_does_not_wake_or_call_model(kernel, clock):
    plan = new_plan(kernel, clock, deadline_at=clock.now() + timedelta(seconds=30))
    provider = ScriptedProvider()
    enable(kernel, provider)
    wake = clock.now() + timedelta(hours=2)
    kernel.lifecycle.request_sleep(SleepRequest(earliest_wake_at=wake, latest_wake_at=wake))
    clock.advance(seconds=60)
    await kernel.scheduler.step()
    saved = kernel.plans.get(plan["id"])
    assert saved["overdue"] and saved["deadline_at"] != saved["due_at"]
    assert not saved["runs"] and not provider.requests


async def test_delivery_receipt_gates_completion_and_prevents_duplicate_work(kernel, clock):
    plan = delivered_plan(kernel, clock)
    provider = ScriptedProvider(progress(clock, "completed", delivery_text="这是完成的四格草稿"))
    enable(kernel, provider)
    await kernel.scheduler.step()
    saved = kernel.plans.get(plan["id"])
    assert saved["status"] == "waiting" and saved["due_at"] is None
    delivery = saved["fulfillment"]["id"]
    assert saved["fulfillment"]["status"] == "pending"
    for _ in range(3):
        clock.advance(seconds=60)
        await kernel.scheduler.step()
    assert len(provider.requests) == len(saved["runs"]) == 1
    settle(kernel, delivery, "unknown")
    with pytest.raises(AdmissionDenied):
        kernel.plans.retry_delivery(plan["id"], delivery)
    with pytest.raises(Conflict):
        edit(
            kernel,
            plan,
            status="completed",
            completion_note="自称完成",
            completion_receipt="假设已送达",
        )
    kernel.outbox.settle(delivery, "failed", error="确认未被平台接受")
    kernel.plans.retry_delivery(plan["id"], delivery)
    settle(kernel, delivery)
    saved = kernel.plans.get(plan["id"])
    assert saved["status"] == "completed" and saved["fulfillment"]["sent_at"]
    kernel.plans.reconcile()
    assert kernel.plans.get(plan["id"])["version"] == saved["version"]
    assert len(kernel.outbox.list()) == 1 and len(provider.requests) == 1


async def test_receipt_wait_survives_restart_without_repeating_tools(tmp_path, clock):
    directory = tmp_path / "receipt-restart"
    k = Kernel(directory, clock)
    plan = delivered_plan(k, clock)
    enable(k, ScriptedProvider(progress(clock, "completed", delivery_text="交付文件")))
    await k.scheduler.step()
    delivery = k.plans.get(plan["id"])["fulfillment"]["id"]
    k.outbox.claim(delivery)
    k.close()
    k = Kernel(directory, clock)
    try:
        provider = ScriptedProvider()
        enable(k, provider)
        await k.scheduler.step()
        assert k.outbox.get(delivery)["status"] == "unknown"
        assert not provider.requests and len(k.plans.get(plan["id"])["runs"]) == 1
        k.outbox.settle(delivery, "sent", receipt={"platform_id": "verified-after-restart"})
        assert k.plans.get(plan["id"])["status"] == "completed"
    finally:
        k.close()


async def test_promise_requires_actual_announcement_then_follows_up(kernel, clock):
    provider = ScriptedProvider(
        promise_reply(clock), progress(clock, "completed", delivery_text="三本书与阅读理由")
    )
    enable(kernel, provider, debounce_seconds=0)
    receive(kernel, "能帮我选三本书吗")
    result = await kernel.scheduler.step()
    plan = kernel.plans.list()[0]
    assert plan["beneficiary_id"] == "test/alice" and plan["completion_mode"] == "delivered"
    assert plan["parent_id"] == result["activity_id"]
    assert plan["announcement"]["status"] == "pending"
    payload = kernel.outbox.get(plan["announcement"]["id"])["payload"]
    assert plan["goal"] in payload["text"] and plan["acceptance_criteria"] in payload["text"]
    clock.advance(seconds=60)
    assert kernel.plans.next_at() is None
    await kernel.scheduler.step()
    assert not kernel.plans.get(plan["id"])["runs"] and len(provider.requests) == 1
    settle(kernel, plan["announcement"]["id"])
    await kernel.scheduler.step()
    saved = kernel.plans.get(plan["id"])
    assert len(saved["runs"]) == 1 and saved["status"] == "waiting"
    settle(kernel, saved["fulfillment"]["id"])
    assert kernel.plans.get(plan["id"])["status"] == "completed"
    assert len(provider.requests) == 2


async def test_wrong_promise_recipient_creates_nothing_and_returns_tool_error(kernel, clock):
    from test_scheduler import choice

    provider = ScriptedProvider(promise_reply(clock, beneficiary_id="test/bob"), choice())
    enable(kernel, provider, debounce_seconds=0)
    receive(kernel)
    await kernel.scheduler.step()
    assert not kernel.plans.list() and not kernel.outbox.list()
    assert "实际参与" in str(provider.requests[1].messages)


def test_manual_commitment_needs_explicit_operator_basis_and_cannot_silently_change(kernel, clock):
    args = dict(
        goal="整理书单",
        next_step="选书",
        conversation_id="private:alice",
        beneficiary_id="test/alice",
        deadline_at=clock.now() + timedelta(hours=1),
        acceptance_criteria="三本书和理由",
    )
    with pytest.raises(Conflict, match="实际约定"):
        kernel.plans.create(ManualPlan(**args))
    plan = kernel.plans.create(ManualPlan(**args, commitment_note="管理员确认昨天已约定"))
    assert plan["completion_mode"] == "delivered"
    with pytest.raises(Conflict, match="静默改约"):
        edit(kernel, plan, deadline_at=clock.now() + timedelta(days=1))
    with pytest.raises(Conflict, match="核实依据"):
        edit(kernel, plan, status="completed")
    saved = edit(
        kernel,
        plan,
        status="completed",
        completion_note="人工核对三本书及理由完整",
        completion_receipt="对方在原会话确认收到，人工登记",
    )
    assert saved["status"] == "completed" and saved["fulfillment"] is None
    assert "人工" in saved["completion_receipt"]


async def test_evidence_mode_uses_actual_tool_receipt_and_rejects_fabrication(kernel, clock):
    class NoArgs(StrictModel):
        pass

    async def artifact(context, args):
        return ToolResult(data={"artifact": "verified-sketch-1"})

    kernel.plugins.register(
        Plugin(
            Manifest(id="sketch", name="草图", version="1", description="测试产物"),
            (Tool("draw", "生成草图", NoArgs, artifact, effect="local", evidence_kind="artifact"),),
        )
    )
    plan = new_plan(kernel, clock, completion_mode="evidence", acceptance_criteria="有草图产物")

    async def finish():
        tool = kernel.db.rows("SELECT id FROM tool_calls WHERE tool='sketch__draw'")[0]
        return progress(clock, "completed", evidence_refs=["tool:" + tool["id"]])

    provider = ScriptedProvider(
        ModelReply(
            tool_calls=[ToolCall(id="draw", name="sketch__draw", arguments={})],
            usage=Usage(input_tokens=10, output_tokens=10),
        ),
        finish,
    )
    enable(kernel, provider)
    kernel.scheduler._adopt_plans()
    child = kernel.plans.get(plan["id"])["runs"][0]["id"]
    kernel.activities.claim(child)
    with pytest.raises(Conflict, match="成功工具"):
        kernel.plans.choose(
            child, PlanOutcome(decision="completed", result="自称完成", progress="自称完成")
        )
    with pytest.raises(Conflict, match="完成证据"):
        kernel.plans.choose(
            child,
            PlanOutcome(
                decision="completed",
                result="自称完成",
                progress="自称完成",
                evidence_refs=["activity:" + child],
            ),
        )
    await kernel.agent.run(child)
    saved = kernel.plans.get(plan["id"])
    assert saved["status"] == "completed"
    assert len(saved["evidence"]) == 1 and saved["evidence"][0]["valid"]
    assert saved["evidence"][0]["kind"] == "artifact"


def test_hard_forgetting_erases_commitment_text_and_allows_cancellation(kernel, clock):
    source = event(kernel, clock, text="秘密承诺")
    memory = remember(kernel, source, text="秘密承诺", tier="long")
    parent = activity(kernel)
    kernel.memory.select_refs(parent, [{"id": memory["id"], "revision": memory["revision"]}])
    plan = kernel.plans.create(
        PlanProposal(
            goal="秘密承诺",
            next_step="秘密下一步",
            completion_mode="delivered",
            acceptance_criteria="秘密标准",
        ),
        activity_id=parent,
        key="private",
    )
    kernel.memory.forget(memory["id"], memory["revision"])
    saved = kernel.plans.get(plan["id"])
    assert "秘密" not in json.dumps(saved, ensure_ascii=False)
    saved = edit(
        kernel,
        saved,
        status="cancelled",
        acceptance_criteria="秘密标准",
        completion_note="秘密记录",
    )
    assert saved["status"] == "cancelled" and "秘密" not in json.dumps(saved, ensure_ascii=False)


async def test_cancel_pending_delivery_keeps_progress_but_cancels_unsent_draft(kernel, clock):
    plan = delivered_plan(kernel, clock)
    enable(kernel, ScriptedProvider(progress(clock, "completed", delivery_text="尚未发送的成果")))
    await kernel.scheduler.step()
    saved = edit(kernel, plan, status="cancelled")
    assert saved["progress"] == "已完成构图"
    assert saved["fulfillment"]["status"] == "cancelled"
    assert kernel.outbox.get(saved["fulfillment"]["id"])["payload"]["text"] == "尚未发送的成果"


async def test_late_continuation_requires_notice_without_changing_promised_deadline(kernel, clock):
    plan = delivered_plan(
        kernel,
        clock,
        beneficiary_id="test/alice",
        commitment_note="人工确认已约定",
        deadline_at=clock.now() + timedelta(seconds=30),
    )
    enable(kernel, ScriptedProvider())
    kernel.plans.dispatch_due()
    child = kernel.plans.get(plan["id"])["runs"][0]["id"]
    kernel.activities.claim(child)
    args = dict(
        decision="continue",
        result="草稿已完成，尚需校对",
        progress="草稿已完成",
        next_step="校对",
        due_at=clock.now() + timedelta(seconds=60),
    )
    with pytest.raises(Conflict, match="告知"):
        kernel.plans.choose(child, PlanOutcome(**args))
    kernel.plans.choose(
        child, PlanOutcome(**args, delivery_text="草稿已好，校对会晚于原约定时间。")
    )
    assert kernel.plans.get(plan["id"])["deadline_at"] == plan["deadline_at"]
