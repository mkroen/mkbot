import json
import sqlite3
from datetime import timedelta
from uuid import uuid4

import pytest
from conftest import restore_v14_plan_schema
from test_memory import activity, event, remember
from test_model_gateway import ScriptedProvider
from test_plan_followup import edit, settle
from test_plans import progress
from test_scheduler import enable, setting

from mkbot.domain.errors import AdmissionDenied, Conflict
from mkbot.domain.models import SleepRequest, StrictModel
from mkbot.models.contracts import ModelReply, ToolCall, Usage
from mkbot.plugins.contracts import Manifest, Plugin, Tool, ToolResult
from mkbot.runtime.kernel import Kernel
from mkbot.runtime.plan_change_contracts import (
    ManualPlanChange,
    PlanChangeResponse,
    PlanChangeWithdrawal,
)
from mkbot.runtime.planning import ManualPlan, PlanProposal
from mkbot.storage.database import SCHEMA_VERSION


def commitment(k, clock, *, internal=False, **changes):
    conversation = k.chat.create("模拟承诺")["id"] if internal else "private:alice"
    args = dict(
        goal="整理三本书及理由",
        next_step="核对书目",
        conversation_id=conversation,
        beneficiary_id="internal-console/operator" if internal else "test/alice",
        deadline_at=clock.now() + timedelta(hours=2),
        acceptance_criteria="三本书及理由",
        commitment_note="管理员确认原约定",
        completion_mode="delivered",
    )
    return k.plans.create(ManualPlan(**(args | changes)))


def proposal(k, clock, plan, **changes):
    current = k.plans.get(plan["id"])
    args = dict(
        plan_id=plan["id"],
        expected_version=current["version"],
        request_id=str(uuid4()),
        kind="reschedule",
        reason="需要额外核对书目",
        deadline_at=clock.now() + timedelta(hours=4),
        next_step="补充核对",
    )
    if changes.get("kind") == "cancel":
        args.pop("deadline_at")
        args.pop("next_step")
    return k.plans.changes.propose(ManualPlanChange(**(args | changes)))


def resolve(k, change, decision="accept", *, internal=False):
    plan = k.plans.get(change["plan_id"])
    return k.plans.changes.respond(
        change["id"],
        PlanChangeResponse(
            expected_revision=change["revision"],
            decision=decision,
            note="" if internal else "管理员核对原会话中对方的明确回应",
        ),
        conversation_id=plan["conversation_id"] if internal else None,
    )


def test_proposal_preserves_original_terms_and_waits_for_receipt_and_explicit_acceptance(
    kernel, clock
):
    plan = commitment(kernel, clock)
    change = proposal(
        kernel, clock, plan, goal="整理四本书及理由", acceptance_criteria="四本书及理由"
    )
    saved = kernel.plans.get(plan["id"])
    assert saved["goal"] == plan["goal"] and saved["deadline_at"] == plan["deadline_at"]
    assert saved["status"] == "paused" and saved["blockers"]
    assert change["notice"]["status"] == "pending"
    assert kernel.activities.get(change["notice_activity_id"])["root_id"] == plan["root_id"]
    with pytest.raises(Conflict, match="送达"):
        resolve(kernel, change)
    settle(kernel, change["notice"]["id"])
    assert kernel.plans.changes.get(change["id"])["status"] == "pending"
    assert kernel.plans.get(plan["id"])["terms_revision"] == 1
    result = resolve(kernel, change)
    saved = kernel.plans.get(plan["id"])
    assert result["status"] == "accepted" and result["resolution_kind"] == "operator"
    assert saved["goal"] == "整理四本书及理由" and saved["terms_revision"] == 2
    assert saved["root_id"] == plan["root_id"] and saved["steps"] == plan["steps"]
    assert not kernel.models.calls()
    resolve(kernel, change)
    assert kernel.plans.get(plan["id"])["version"] == saved["version"]


def test_internal_acceptance_is_a_real_scoped_event_and_duplicate_click_is_idempotent(
    kernel, clock
):
    plan = commitment(kernel, clock, internal=True)
    change = proposal(
        kernel, clock, plan, goal="新的四本书目标", acceptance_criteria="四本书及理由"
    )
    assert "operator" not in change["notice_text"]
    kernel.chat.deliver()
    result = resolve(kernel, change, internal=True)
    events = kernel.db.rows("SELECT * FROM events")
    assert len(events) == 1 and events[0]["id"] == result["response_event_id"]
    assert events[0]["source"] == "internal-console" and events[0]["sender_id"] == "operator"
    assert events[0]["conversation_id"] == plan["conversation_id"]
    reply_text = json.loads(events[0]["payload"])["text"]
    assert (
        "新的四本书目标" in reply_text
        and "四本书及理由" in reply_text
        and "Asia/Shanghai" in reply_text
    )
    assert "event:" + events[0]["id"] in kernel.memory.source_references(plan["id"])
    resolve(kernel, change, internal=True)
    assert len(kernel.db.rows("SELECT * FROM events")) == 1


def test_another_conversation_cannot_accept_and_plain_sending_is_not_acceptance(kernel, clock):
    plan = commitment(kernel, clock, internal=True)
    other = kernel.chat.create("另一个人")
    change = proposal(kernel, clock, plan)
    kernel.chat.deliver()
    with pytest.raises(Conflict, match="参与者"):
        kernel.plans.changes.respond(
            change["id"],
            PlanChangeResponse(expected_revision=1, decision="accept"),
            conversation_id=other["id"],
        )
    assert kernel.plans.changes.get(change["id"])["status"] == "pending"
    assert kernel.plans.get(plan["id"])["terms_revision"] == 1


def test_rejection_retains_original_agreement_and_progress(kernel, clock):
    plan = commitment(kernel, clock)
    plan = edit(kernel, plan, progress="已完成第一本书的核对")
    change = proposal(kernel, clock, plan)
    settle(kernel, change["notice"]["id"])
    result = resolve(kernel, change, "reject")
    saved = kernel.plans.get(plan["id"])
    assert result["status"] == "rejected" and saved["status"] == "paused"
    assert (
        saved["progress"] == "已完成第一本书的核对" and saved["deadline_at"] == plan["deadline_at"]
    )
    assert saved["terms_revision"] == 1
    with pytest.raises(Conflict):
        resolve(kernel, change, "accept")


async def test_expiration_stops_timer_without_changing_terms_or_calling_model(kernel, clock):
    plan = commitment(kernel, clock)
    change = proposal(kernel, clock, plan, expires_at=clock.now() + timedelta(seconds=30))
    assert kernel.scheduler.next_at() == change["expires_at"]
    clock.advance(seconds=31)
    await kernel.scheduler.step()
    assert kernel.plans.changes.get(change["id"])["status"] == "expired"
    assert kernel.plans.get(plan["id"])["deadline_at"] == plan["deadline_at"]
    assert kernel.scheduler.next_at() is None and not kernel.models.calls()
    assert kernel.outbox.get(change["notice"]["id"])["status"] == "cancelled"


async def test_operator_can_queue_change_during_sleep_but_notice_waits_for_wake(kernel, clock):
    plan = commitment(kernel, clock, internal=True)
    wake = clock.now() + timedelta(minutes=10)
    kernel.lifecycle.request_sleep(SleepRequest(earliest_wake_at=wake, latest_wake_at=wake))
    change = proposal(kernel, clock, plan)
    assert change["notice"] is None and kernel.outbox.list() == []
    await kernel.scheduler.step()
    assert kernel.outbox.list() == [] and not kernel.models.calls()
    clock.advance(seconds=600)
    await kernel.scheduler.step()
    saved = kernel.plans.changes.get(change["id"])
    assert saved["notice"]["status"] == "sent"
    assert not kernel.models.calls()


def test_cancellation_stops_goal_then_tracks_notice_and_retry_separately(kernel, clock):
    plan = commitment(kernel, clock)
    plan = edit(kernel, plan, progress="已有两本书的确认结果")
    change = proposal(kernel, clock, plan, kind="cancel", reason="无法按约定继续")
    saved = kernel.plans.get(plan["id"])
    assert saved["status"] == "cancelled" and saved["progress"] == "已有两本书的确认结果"
    assert change["status"] == "cancelled" and change["notice"]["status"] == "pending"
    settle(kernel, change["notice"]["id"], "failed")
    kernel.plans.retry_delivery(plan["id"], change["notice"]["id"])
    settle(kernel, change["notice"]["id"])
    assert kernel.plans.changes.get(change["id"])["notice"]["status"] == "sent"
    assert kernel.plans.changes.get(change["id"])["resolution_kind"] is None
    with pytest.raises(Conflict, match="取消说明"):
        proposal(kernel, clock, saved, kind="cancel", reason="再次说明")


def test_unknown_notice_cannot_be_retried_or_accepted(kernel, clock):
    plan = commitment(kernel, clock)
    change = proposal(kernel, clock, plan)
    settle(kernel, change["notice"]["id"], "unknown")
    with pytest.raises(AdmissionDenied):
        kernel.plans.retry_delivery(plan["id"], change["notice"]["id"])
    with pytest.raises(Conflict, match="送达"):
        resolve(kernel, change)
    kernel.outbox.settle(change["notice"]["id"], "sent", receipt={"platform_id": "verified"})
    resolve(kernel, change)
    assert len(kernel.outbox.list()) == 1


def test_withdrawal_cancels_unsent_proposal_and_cannot_be_replayed(kernel, clock):
    plan = commitment(kernel, clock)
    change = proposal(kernel, clock, plan)
    saved = kernel.plans.changes.withdraw(
        change["id"], PlanChangeWithdrawal(expected_revision=1, reason="先保留原约定")
    )
    assert saved["status"] == "withdrawn" and saved["notice"]["status"] == "cancelled"
    assert kernel.plans.get(plan["id"])["terms_revision"] == 1
    with pytest.raises(Conflict):
        resolve(kernel, change)
    with pytest.raises(Conflict):
        kernel.plans.retry_delivery(plan["id"], change["notice"]["id"])


def test_duplicate_manual_request_and_stale_version_cannot_create_extra_notices(kernel, clock):
    plan = commitment(kernel, clock)
    args = dict(
        plan_id=plan["id"],
        expected_version=plan["version"],
        request_id="same",
        kind="reschedule",
        reason="补资料",
        deadline_at=clock.now() + timedelta(hours=4),
        next_step="核对",
    )
    first = kernel.plans.changes.propose(ManualPlanChange(**args))
    again = kernel.plans.changes.propose(ManualPlanChange(**args))
    assert again["id"] == first["id"] and len(kernel.outbox.list()) == 1
    with pytest.raises(Conflict):
        kernel.plans.changes.propose(ManualPlanChange(**(args | {"reason": "不同内容"})))
    with pytest.raises(Conflict):
        edit(kernel, plan, progress="绕过等待")


async def test_model_can_propose_from_own_run_and_terminates_without_replaying_tools(kernel, clock):
    plan = commitment(kernel, clock, due_at=clock.now())

    async def reply():
        saved = kernel.plans.get(plan["id"])
        args = dict(
            plan_id=plan["id"],
            expected_version=saved["version"],
            kind="reschedule",
            reason="需要继续核实",
            deadline_at=(clock.now() + timedelta(hours=4)).isoformat(),
            next_step="核实第三本",
        )
        return ModelReply(
            tool_calls=[
                ToolCall(id="change", name="plans__change", arguments=args),
                ToolCall(
                    id="extra",
                    name="notebook__write",
                    arguments={"key": "must-not-run", "value": {}},
                ),
            ],
            usage=Usage(input_tokens=10, output_tokens=10),
        )

    provider = ScriptedProvider(reply)
    enable(kernel, provider)
    await kernel.scheduler.step()
    saved = kernel.plans.get(plan["id"])
    assert saved["changes"][0]["status"] == "pending"
    assert saved["changes"][0]["notice"]["status"] == "pending"
    assert saved["status"] == "paused" and len(saved["runs"]) == 1
    assert not kernel.db.rows("SELECT * FROM plugin_values")
    assert saved["root_id"] == plan["root_id"] and len(provider.requests) == 1


async def test_model_cancellation_applies_after_its_original_run_finishes(kernel, clock):
    plan = commitment(kernel, clock, due_at=clock.now())

    async def reply():
        saved = kernel.plans.get(plan["id"])
        return ModelReply(
            tool_calls=[
                ToolCall(
                    id="cancel",
                    name="plans__change",
                    arguments={
                        "plan_id": plan["id"],
                        "expected_version": saved["version"],
                        "kind": "cancel",
                        "reason": "无法继续核对书目",
                    },
                )
            ],
            usage=Usage(input_tokens=10, output_tokens=10),
        )

    enable(kernel, ScriptedProvider(reply))
    await kernel.scheduler.step()
    saved = kernel.plans.get(plan["id"])
    assert saved["status"] == "cancelled" and saved["changes"][0]["status"] == "cancelled"
    assert saved["changes"][0]["notice"]["status"] == "pending"
    assert saved["runs"][0]["status"] == "completed"


def test_hard_forgetting_redacts_change_history_and_queued_notice(kernel, clock):
    source = event(kernel, clock, text="秘密安排")
    memory = remember(kernel, source, text="秘密安排", tier="long")
    parent = activity(kernel)
    kernel.memory.select_refs(parent, [{"id": memory["id"], "revision": 1}])
    plan = kernel.plans.create(
        PlanProposal(goal="秘密安排", next_step="整理"), activity_id=parent, key="private"
    )
    plan = edit(
        kernel,
        plan,
        beneficiary_id="test/alice",
        deadline_at=clock.now() + timedelta(hours=2),
        acceptance_criteria="秘密标准",
        completion_mode="delivered",
        commitment_note="秘密约定",
    )
    kernel.activities.transition(parent, "completed")
    change = proposal(kernel, clock, plan, goal="秘密新安排", reason="秘密原因")
    kernel.memory.forget(memory["id"], memory["revision"])
    saved = kernel.plans.get(plan["id"])
    assert "秘密" not in json.dumps(saved, ensure_ascii=False)
    assert saved["changes"][0]["status"] == "invalidated"
    assert kernel.outbox.get(change["notice"]["id"])["status"] == "cancelled"


def test_v14_upgrade_preserves_goal_and_initializes_terms_without_inventing_agreement(
    tmp_path, clock
):
    directory = tmp_path / "v14-change"
    old = Kernel(directory, clock)
    plan = commitment(old, clock)
    old.close()
    with sqlite3.connect(directory / "mkbot.sqlite3") as tx:
        restore_v14_plan_schema(tx)
        tx.execute("PRAGMA user_version=14")
    new = Kernel(directory, clock)
    try:
        saved = new.plans.get(plan["id"])
        assert saved["goal"] == plan["goal"] and saved["deadline_at"] == plan["deadline_at"]
        assert (
            saved["terms_revision"] == saved["progress_terms_revision"] == 1
            and saved["changes"] == []
        )
        assert new.db.rows("PRAGMA user_version")[0]["user_version"] == SCHEMA_VERSION
    finally:
        new.close()


async def test_new_terms_preserve_old_results_without_reusing_basis_or_budget(kernel, clock):
    class NoArgs(StrictModel):
        pass

    async def observe(context, arguments):
        return ToolResult(data={"books": ["书一", "书二", "书三"]})

    kernel.plugins.register(
        Plugin(
            Manifest(id="books", name="模拟书目", version="1", description="观察书目"),
            (Tool("list", "读取模拟书目", NoArgs, observe, evidence_kind="observation"),),
        )
    )
    plan = commitment(kernel, clock, completion_mode="delivered_evidence", due_at=clock.now())

    async def saved_progress():
        source = kernel.db.rows("SELECT id FROM tool_calls WHERE tool='books__list'")[0]["id"]
        return progress(
            clock,
            "pause",
            progress="已核对三本书",
            next_step="整理理由",
            evidence_refs=["tool:" + source],
        )

    provider = ScriptedProvider(
        ModelReply(
            tool_calls=[ToolCall(id="books", name="books__list", arguments={})],
            usage=Usage(input_tokens=10, output_tokens=10),
        ),
        saved_progress,
    )
    setting(kernel, "execution", max_steps=5)
    enable(kernel, provider)
    await kernel.scheduler.step()
    before = kernel.plans.get(plan["id"])
    assert before["evidence"][0]["valid"] and before["steps"] == 5
    change = proposal(
        kernel, clock, before, goal="整理四本书及理由", acceptance_criteria="四本书及理由"
    )
    settle(kernel, change["notice"]["id"])
    resolve(kernel, change)
    saved = kernel.plans.get(plan["id"])
    assert (
        saved["progress"] == "已核对三本书"
        and saved["progress_terms_revision"] == 1
        and saved["terms_revision"] == 2
    )
    assert not saved["evidence"][0]["valid"] and saved["evidence"][0]["source_valid"]
    source_id = saved["evidence"][0]["source_id"][5:]
    assert (
        kernel.db.rows("SELECT status,result FROM tool_calls WHERE id=?", (source_id,))[0]["status"]
        == "succeeded"
    )
    assert saved["steps"] == before["steps"] and saved["root_id"] == before["root_id"]
    clock.advance(seconds=60)
    await kernel.scheduler.step()
    assert len(provider.requests) == 2 and kernel.plans.get(plan["id"])["steps"] == 5


async def test_unknown_change_notice_survives_restart_without_resending(tmp_path, clock):
    directory = tmp_path / "change-restart"
    first = Kernel(directory, clock)
    plan = commitment(first, clock)
    change = proposal(first, clock, plan)
    first.outbox.claim(change["notice"]["id"])
    first.close()
    second = Kernel(directory, clock)
    try:
        await second.scheduler.step()
        saved = second.plans.changes.get(change["id"])
        assert saved["notice"]["status"] == "unknown" and saved["status"] == "pending"
        assert len(second.outbox.list()) == 1 and not second.models.calls()
        second.outbox.settle(
            saved["notice"]["id"], "sent", receipt={"platform": "confirmed after restart"}
        )
        resolve(second, saved)
        assert second.plans.get(plan["id"])["terms_revision"] == 2
    finally:
        second.close()


def test_operator_local_cancel_withdraws_pending_proposal_and_keeps_history(kernel, clock):
    plan = commitment(kernel, clock)
    change = proposal(kernel, clock, plan)
    saved = edit(kernel, plan, status="cancelled")
    assert saved["status"] == "cancelled" and saved["changes"][0]["status"] == "withdrawn"
    assert saved["changes"][0]["previous_terms"]["goal"] == plan["goal"]
    assert kernel.outbox.get(change["notice"]["id"])["status"] == "cancelled"


def test_plan_change_does_not_accept_arbitrary_unselected_or_cross_conversation_goal(kernel, clock):
    from mkbot.runtime.plan_change_contracts import PlanChangeProposal

    plan = commitment(kernel, clock)
    actor = activity(kernel, "private:bob")
    request = PlanChangeProposal(
        plan_id=plan["id"], expected_version=plan["version"], kind="cancel", reason="不属于本轮"
    )
    with pytest.raises(Conflict, match="本轮"):
        kernel.plans.changes.propose(request, activity_id=actor, key="cross")
    assert kernel.plans.get(plan["id"])["status"] == "waiting"
    assert kernel.db.rows("SELECT * FROM plan_changes") == []


def test_change_limit_does_not_prevent_final_cancellation_notice(kernel, clock):
    plan = commitment(kernel, clock)
    for _ in range(16):
        change = proposal(kernel, clock, plan)
        kernel.plans.changes.withdraw(
            change["id"], PlanChangeWithdrawal(expected_revision=1, reason="重新核对")
        )
    with pytest.raises(AdmissionDenied, match="16"):
        proposal(kernel, clock, plan)
    final = proposal(kernel, clock, plan, kind="cancel", reason="无法继续，明确告知停止")
    assert final["status"] == "cancelled" and final["notice"]["status"] == "pending"
    assert kernel.plans.get(plan["id"])["root_id"] == plan["root_id"]


async def test_withdrawal_before_final_send_refreshes_same_run_and_keeps_confirmed_tool_receipt(
    kernel, clock
):
    plan = commitment(kernel, clock, due_at=clock.now())

    async def propose_from_model():
        current = kernel.plans.get(plan["id"])
        return ModelReply(
            tool_calls=[
                ToolCall(
                    id="change",
                    name="plans__change",
                    arguments={
                        "plan_id": plan["id"],
                        "expected_version": current["version"],
                        "kind": "reschedule",
                        "reason": "需要额外核对",
                        "deadline_at": (clock.now() + timedelta(hours=4)).isoformat(),
                        "next_step": "核对第四本",
                    },
                )
            ],
            usage=Usage(input_tokens=10, output_tokens=10),
        )

    original = kernel.plugins.execute

    async def withdraw_after_receipt(activity_id, key, call):
        result = await original(activity_id, key, call)
        if call.name == "plans__change" and result.ok:
            record = kernel.plans.changes.get(result.data["change_id"])
            kernel.plans.changes.withdraw(
                record["id"],
                PlanChangeWithdrawal(
                    expected_revision=record["revision"], reason="管理员在发送前撤回"
                ),
            )
        return result

    kernel.plugins.execute = withdraw_after_receipt
    provider = ScriptedProvider(
        propose_from_model,
        progress(clock, "pause", progress="保留已确认的原结果", result="提议已撤回，暂停等待安排"),
    )
    enable(kernel, provider)
    await kernel.scheduler.step()
    saved = kernel.plans.get(plan["id"])
    assert saved["changes"][0]["status"] == "withdrawn" and not kernel.outbox.list()
    assert len(provider.requests) == 2 and "withdrawn" in str(provider.requests[1].messages)
    calls = kernel.db.rows("SELECT status FROM tool_calls WHERE tool='plans__change'")
    assert len(calls) == 1 and calls[0]["status"] == "succeeded"
    assert len(saved["runs"]) == 1 and saved["root_id"] == plan["root_id"]
