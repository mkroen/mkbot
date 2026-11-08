import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from uuid import uuid4

import pytest
from conftest import restore_v15_budget_schema
from test_memory import event, remember
from test_model_gateway import MESSAGES, ScriptedProvider, answer, configured
from test_plan_followup import edit
from test_plans import new_plan, progress
from test_plugins_agent import note_call
from test_scheduler import enable, setting

from mkbot.accounting.renewal_contracts import (
    AllowanceDelta,
    BudgetGrant,
    BudgetReclaim,
    UsageConfirmation,
)
from mkbot.domain.errors import AdmissionDenied, BudgetExceeded, Conflict
from mkbot.domain.models import ActivityRequest, SleepRequest
from mkbot.models.contracts import ModelReply, ModelUnavailable, ProviderError, Usage
from mkbot.runtime.kernel import Kernel
from mkbot.runtime.recovery import WorkResolution
from mkbot.storage.database import SCHEMA_VERSION


def grant(
    k, activity_id, *, plan_id=None, request_id=None, reason="已核对进展，继续原工作", **amounts
):
    root = k.activities.get(activity_id)["root_id"]
    view = k.root_budgets.inspect(root)
    return k.root_budgets.change(
        root,
        BudgetGrant(
            expected_revision=view["revision"],
            request_id=request_id or str(uuid4()),
            basis_activity_id=activity_id,
            plan_id=plan_id,
            amounts=AllowanceDelta(**amounts),
            reason=reason,
        ),
    )


def paused_work(k, *, conversation=None):
    item = k.activities.create(
        ActivityRequest(kind="task", goal="继续原工作", conversation_id=conversation)
    )
    k.activities.claim(item["id"])
    k.agent._guard(item["id"])
    k.agent._pause_clock(item["id"])
    k.activities.transition(item["id"], "paused")
    return item["id"]


async def test_grant_completes_original_final_step_without_repeating_model_or_tool(kernel):
    setting(kernel, "execution", max_steps=3)
    provider = ScriptedProvider(ModelReply(tool_calls=[note_call()]), answer("已经完成"))
    enable(kernel, provider)
    item = kernel.activities.create(
        ActivityRequest(kind="task", goal="记下内容并回复", conversation_id="private:alice")
    )
    first = await kernel.agent.run(item["id"])
    assert first["status"] == "paused" and "步骤" in first["reason"]
    before = kernel.root_budgets.inspect(item["id"])
    assert before["metrics"]["steps"]["used"] == 3 and not kernel.outbox.list()
    request = BudgetGrant(
        expected_revision=before["revision"],
        request_id="finish-once",
        basis_activity_id=item["id"],
        amounts=AllowanceDelta(steps=1),
        reason="工具已成功，只追加收尾一步",
    )
    saved = kernel.root_budgets.change(item["id"], request)
    assert saved["limits"]["steps"] == 4 and saved["base_limits"]["steps"] == 3
    assert saved["changes"][0]["usage_snapshot"]["steps"]["used"] == 3
    assert kernel.activities.get(item["id"])["status"] == "paused"
    result = await kernel.agent.run(item["id"])
    assert result["status"] == "completed" and len(provider.requests) == 2
    assert len(kernel.db.rows("SELECT * FROM tool_calls")) == 1 and len(kernel.outbox.list()) == 1
    assert kernel.root_budgets.inspect(item["id"])["metrics"]["steps"]["used"] == 4
    repeated = kernel.root_budgets.change(item["id"], request)
    assert repeated["revision"] == saved["revision"] and len(repeated["changes"]) == 1


async def test_root_model_limits_are_pinned_and_new_defaults_do_not_silently_refill(kernel):
    provider = ScriptedProvider(answer(), answer())
    actor = configured(kernel, provider, root_call_limit=1)
    await kernel.models.call(actor, "one", "planner", MESSAGES)
    setting(kernel, "models", root_call_limit=100, root_limit_micro_usd=1_000_000)
    with pytest.raises(BudgetExceeded) as error:
        await kernel.models.call(actor, "two", "planner", MESSAGES)
    assert error.value.metric == "model_attempts" and len(provider.requests) == 1
    kernel.activities.transition(actor, "paused")
    before = kernel.root_budgets.inspect(actor)
    grant(kernel, actor, model_attempts=1)
    kernel.activities.claim(actor)
    await kernel.models.call(actor, "two", "planner", MESSAGES)
    saved = kernel.root_budgets.inspect(actor)
    assert (
        saved["limits"]["model_attempts"] == 2 and saved["metrics"]["model_attempts"]["used"] == 2
    )
    assert saved["limits"]["micro_usd"] == before["limits"]["micro_usd"]
    assert len(provider.requests) == 2
    other = kernel.activities.create(ActivityRequest(kind="task", goal="新的默认额度"))["id"]
    kernel.activities.claim(other)
    kernel.agent._guard(other)
    assert kernel.root_budgets.inspect(other)["limits"]["model_attempts"] == 100


async def test_root_extension_cannot_bypass_shared_daily_limit(kernel):
    provider = ScriptedProvider(answer())
    actor = configured(kernel, provider, root_call_limit=1)
    await kernel.models.call(actor, "one", "planner", MESSAGES)
    kernel.activities.transition(actor, "paused")
    grant(kernel, actor, model_attempts=3, micro_usd=10000)
    setting(kernel, "models", daily_limit_micro_usd=20)
    kernel.activities.claim(actor)
    with pytest.raises(BudgetExceeded) as failure:
        await kernel.models.call(actor, "two", "planner", MESSAGES)
    assert failure.value.scope.startswith("day:")
    view = kernel.root_budgets.inspect(actor)
    assert view["metrics"]["model_attempts"]["used"] == 1
    assert view["blocks"][0]["scope"].startswith("day:") and len(provider.requests) == 1


async def test_unknown_result_blocks_grant_but_known_result_unknown_fee_stays_reserved(kernel):
    actor = configured(kernel, ScriptedProvider(ProviderError("timeout")))
    with pytest.raises(ModelUnavailable):
        await kernel.models.call(actor, "one", "planner", MESSAGES)
    view = kernel.root_budgets.inspect(actor)
    with pytest.raises(AdmissionDenied, match="核对"):
        grant(kernel, actor, model_attempts=1)
    call = kernel.models.calls()[0]
    with pytest.raises(Conflict, match="执行结果"):
        kernel.root_budgets.confirm_usage(
            call["id"],
            UsageConfirmation(
                request_id="usage", usage=Usage(input_tokens=0, output_tokens=0), reason="模拟核对"
            ),
        )
    work = kernel.db.rows("SELECT work_id FROM model_calls WHERE id=?", (call["id"],))[0]["work_id"]
    kernel.recovery.resolve(
        work, WorkResolution(outcome="failed", detail="确认没有成功结果，用量待提供")
    )
    granted = grant(kernel, actor, model_attempts=1)
    assert granted["metrics"]["micro_usd"]["reserved"] == view["metrics"]["micro_usd"]["reserved"]
    assert granted["metrics"]["micro_usd"]["unknown"] > 0


async def test_usage_confirmation_uses_original_prices_and_settles_all_original_scopes(kernel):
    provider = ScriptedProvider(ModelReply(text="已完成", usage=None))
    actor = configured(kernel, provider)
    await kernel.models.call(actor, "one", "planner", MESSAGES)
    kernel.activities.transition(actor, "paused")
    call = kernel.models.calls()[0]
    reserved = kernel.root_budgets.inspect(actor)["metrics"]["micro_usd"]["reserved"]
    assert reserved > 0
    setting(
        kernel,
        "models",
        roles={
            "planner": [
                {
                    "provider": "primary",
                    "model": "new",
                    "prices": {"input_usd_per_million": "99", "output_usd_per_million": "99"},
                }
            ]
        },
    )
    request = UsageConfirmation(
        request_id="bill-1",
        usage=Usage(input_tokens=10, output_tokens=5),
        reason="供应商记录确认实际用量",
    )
    view = kernel.root_budgets.confirm_usage(call["id"], request)
    assert (
        view["metrics"]["micro_usd"]["settled"] == 20
        and view["metrics"]["micro_usd"]["reserved"] == 0
    )
    assert view["metrics"]["model_attempts"]["used"] == 1
    assert all(
        row["actual"] == 20
        for row in kernel.db.rows(
            "SELECT actual FROM reservations WHERE id=? AND metric='micro_usd'", (call["id"],)
        )
    )
    assert kernel.models.calls()[0]["status"] == "succeeded" and len(provider.requests) == 1
    again = kernel.root_budgets.confirm_usage(call["id"], request)
    assert len(again["usage_reviews"]) == 1
    with pytest.raises(Conflict):
        kernel.root_budgets.confirm_usage(
            call["id"], request.model_copy(update={"reason": "改写说明"})
        )


async def test_reclaim_only_unused_quota_and_never_reduces_confirmed_consumption(kernel):
    setting(kernel, "execution", max_steps=3)
    enable(kernel, ScriptedProvider(ModelReply(tool_calls=[note_call()]), answer()))
    item = kernel.activities.create(ActivityRequest(kind="task", goal="完成笔记"))
    await kernel.agent.run(item["id"])
    saved = grant(kernel, item["id"], steps=5)
    request = BudgetReclaim(
        expected_revision=saved["revision"],
        request_id="reclaim",
        amounts=AllowanceDelta(steps=4),
        reason="只需保留收尾一步",
    )
    reclaimed = kernel.root_budgets.change(item["id"], request, grant_id=saved["change_id"])
    assert reclaimed["limits"]["steps"] == 4 and reclaimed["metrics"]["steps"]["used"] == 3
    await kernel.agent.run(item["id"])
    with pytest.raises(Conflict, match="已经使用"):
        kernel.root_budgets.change(
            item["id"],
            BudgetReclaim(
                expected_revision=reclaimed["revision"],
                request_id="too-much",
                amounts=AllowanceDelta(steps=1),
                reason="不能收回已经使用的最后一步",
            ),
            grant_id=saved["change_id"],
        )
    assert kernel.root_budgets.inspect(item["id"])["metrics"]["steps"]["used"] == 4


async def test_time_extension_keeps_elapsed_time_and_excludes_paused_wait(kernel, clock):
    setting(kernel, "execution", max_seconds=1)

    async def long_reply():
        clock.advance(seconds=2)
        return answer("返回了实际结果")

    actor = configured(kernel, ScriptedProvider(long_reply))
    paused = await kernel.agent.run(actor)
    assert paused["status"] == "paused" and "时间" in paused["reason"]
    before = kernel.root_budgets.inspect(actor)
    assert before["metrics"]["seconds"]["used"] == 2
    saved = grant(kernel, actor, seconds=2)
    assert saved["metrics"]["seconds"]["used"] == 2 and saved["limits"]["seconds"] == 3
    clock.advance(seconds=3600)
    assert kernel.root_budgets.inspect(actor)["metrics"]["seconds"]["used"] == 2
    assert (await kernel.agent.run(actor))["status"] == "completed"
    assert len(kernel.models.calls()) == 1


async def test_extra_plan_runs_continue_same_goal_and_do_not_reset_steps(kernel, clock):
    enable(
        kernel, ScriptedProvider(progress(clock), progress(clock, "completed")), max_runs_per_plan=1
    )
    plan = new_plan(kernel, clock)
    await kernel.scheduler.step()
    clock.advance(seconds=60)
    await kernel.scheduler.step()
    before = kernel.plans.get(plan["id"])
    assert before["status"] == "paused" and len(before["runs"]) == 1
    view = grant(kernel, plan["id"], plan_id=plan["id"], plan_runs=1)
    assert view["plans"][0]["limit"] == 2 and view["plans"][0]["used"] == 1
    edit(kernel, before, status="waiting", due_at=clock.now())
    await kernel.scheduler.step()
    final = kernel.plans.get(plan["id"])
    assert final["status"] == "completed" and len(final["runs"]) == 2
    assert final["steps"] == before["steps"] + 3 and final["root_id"] == before["root_id"]


async def test_refresh_allowance_does_not_clear_old_refresh_count(kernel):
    setting(kernel, "execution", max_context_refreshes=0)
    enable(kernel, ScriptedProvider(answer()))
    source = kernel.activities.create(ActivityRequest(kind="task", goal="作为近况的工作"))
    actor = kernel.activities.create(ActivityRequest(kind="task", goal="读取更新后的近况"))
    kernel.activities.claim(actor["id"])
    with kernel.db.transaction() as tx:
        kernel.memory.select_activity_in(tx, source["id"], actor["id"], source["version"])
    kernel.activities.claim(source["id"])
    kernel.activities.transition(source["id"], "completed")
    first = await kernel.agent.run(actor["id"])
    assert first["status"] == "paused" and "刷新" in first["reason"]
    grant(kernel, actor["id"], context_refreshes=1)
    assert (await kernel.agent.run(actor["id"]))["status"] == "completed"
    assert kernel.root_budgets.inspect(actor["id"])["metrics"]["context_refreshes"]["used"] == 1


def test_budget_changes_are_versioned_atomic_and_not_exposed_as_model_tools(kernel):
    actor = paused_work(kernel)

    def submit(label):
        try:
            kernel.root_budgets.change(
                actor,
                BudgetGrant(
                    expected_revision=1,
                    request_id=label,
                    basis_activity_id=actor,
                    amounts=AllowanceDelta(steps=2),
                    reason="并发管理员操作",
                ),
            )
            return True
        except Conflict:
            return False

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(submit, ["one", "two"]))
    assert sorted(results) == [False, True]
    view = kernel.root_budgets.inspect(actor)
    assert view["limits"]["steps"] == view["base_limits"]["steps"] + 2 and len(view["changes"]) == 1
    assert not any(
        "grant" in tool.name or "reclaim" in tool.name for tool in kernel.plugins.definitions()
    )
    with pytest.raises(Conflict):
        kernel.budgets.configure("root:" + actor, "model_attempts", 999)


def test_policy_bounds_new_grants_and_reclaim_remains_available(kernel):
    actor = paused_work(kernel)
    setting(kernel, "renewal", max_extra_steps=2, max_grants_per_root=1)
    saved = grant(kernel, actor, steps=2)
    with pytest.raises(AdmissionDenied):
        grant(kernel, actor, steps=1)
    back = kernel.root_budgets.change(
        actor,
        BudgetReclaim(
            expected_revision=saved["revision"],
            request_id="return",
            amounts=AllowanceDelta(steps=2),
            reason="收回未用额度",
        ),
        grant_id=saved["change_id"],
    )
    assert back["limits"]["steps"] == back["base_limits"]["steps"]


def test_grant_does_not_wake_or_start_paused_work(kernel, clock):
    actor = paused_work(kernel)
    wake = clock.now() + timedelta(hours=1)
    kernel.lifecycle.request_sleep(SleepRequest(earliest_wake_at=wake, latest_wake_at=wake))
    saved = grant(kernel, actor, steps=2)
    assert saved["metrics"]["steps"]["used"] == 0
    assert kernel.lifecycle.state()["phase"] == "sleeping" and not kernel.models.calls()
    assert kernel.activities.get(actor)["status"] == "paused"


def test_forgetting_redacts_budget_notes_but_preserves_numerical_ledger(kernel, clock):
    src = event(kernel, clock, text="秘密工作")
    record = remember(kernel, src, text="秘密工作", tier="long")
    actor = paused_work(kernel, conversation="private:alice")
    kernel.activities.claim(actor)
    kernel.memory.select_refs(actor, [{"id": record["id"], "revision": record["revision"]}])
    kernel.activities.transition(actor, "paused")
    saved = grant(kernel, actor, steps=1, reason="秘密工作的追加说明")
    assert "秘密" not in json.dumps(kernel.root_budgets.runtime(actor), ensure_ascii=False)
    kernel.memory.forget(record["id"], record["revision"])
    view = kernel.root_budgets.inspect(actor)
    assert "秘密" not in json.dumps(view, ensure_ascii=False)
    assert view["limits"] == saved["limits"] and view["changes"][0]["redacted"]
    with pytest.raises(Conflict, match="来源"):
        grant(kernel, actor, steps=1)
    returned = kernel.root_budgets.change(
        actor,
        BudgetReclaim(
            expected_revision=view["revision"],
            request_id="private-return",
            amounts=AllowanceDelta(steps=1),
            reason="秘密不能重新写回",
        ),
        grant_id=saved["change_id"],
    )
    assert "秘密" not in json.dumps(returned, ensure_ascii=False)


async def test_restart_preserves_grants_and_original_reservations(tmp_path, clock):
    directory = tmp_path / "budget-restart"
    k = Kernel(directory, clock)
    actor = configured(k, ScriptedProvider(answer()), root_call_limit=1)
    await k.models.call(actor, "one", "planner", MESSAGES)
    k.activities.transition(actor, "paused")
    saved = grant(k, actor, model_attempts=1, steps=3)
    k.close()
    k = Kernel(directory, clock)
    try:
        view = k.root_budgets.inspect(actor)
        assert view["revision"] == saved["revision"] and view["limits"] == saved["limits"]
        assert view["metrics"]["model_attempts"]["used"] == 1
        assert len(view["changes"]) == 1 and len(k.models.calls()) == 1
    finally:
        k.close()


async def test_v15_upgrade_keeps_prior_guard_limits_and_known_or_reserved_usage(tmp_path, clock):
    directory = tmp_path / "budget-v15"
    k = Kernel(directory, clock)
    setting(k, "execution", max_steps=3)
    actor = configured(
        k, ScriptedProvider(ModelReply(text="已完成", usage=None)), root_call_limit=2
    )
    k.agent._guard(actor)
    await k.models.call(actor, "one", "planner", MESSAGES)
    k.agent._pause_clock(actor)
    k.activities.transition(actor, "paused")
    before = k.root_budgets.inspect(actor)
    k.close()
    with sqlite3.connect(directory / "mkbot.sqlite3") as tx:
        restore_v15_budget_schema(tx)
        tx.execute("PRAGMA user_version=15")
    k = Kernel(directory, clock)
    try:
        view = k.root_budgets.inspect(actor)
        assert view["limits"] == before["limits"] and view["metrics"] == before["metrics"]
        assert view["source"]["kind"] == "legacy" and view["changes"] == []
        assert k.db.rows("PRAGMA user_version")[0]["user_version"] == SCHEMA_VERSION
    finally:
        k.close()


def test_grant_rejects_cross_root_basis_and_cross_root_plan(kernel, clock):
    first = paused_work(kernel)
    other = paused_work(kernel)
    plan = new_plan(kernel, clock)
    for basis, plan_id in ((other, None), (first, plan["id"])):
        with pytest.raises(Conflict, match="不属于"):
            kernel.root_budgets.change(
                first,
                BudgetGrant(
                    expected_revision=1,
                    request_id=str(uuid4()),
                    basis_activity_id=basis,
                    plan_id=plan_id,
                    amounts=AllowanceDelta(steps=1),
                    reason="不能给另一根工作修改额度",
                ),
            )
    assert kernel.root_budgets.inspect(first)["changes"] == []


async def test_known_usage_over_estimate_is_recorded_without_erasing_overrun(kernel):
    actor = configured(
        kernel,
        ScriptedProvider(ModelReply(text="完成但未返回计量", usage=None)),
        root_limit_micro_usd=5000,
    )
    await kernel.models.call(actor, "one", "planner", MESSAGES)
    kernel.activities.transition(actor, "completed")
    call = kernel.models.calls()[0]
    view = kernel.root_budgets.confirm_usage(
        call["id"],
        UsageConfirmation(
            request_id="actual-overrun",
            usage=Usage(input_tokens=10000, output_tokens=0),
            reason="核对实际记录，确实高于保守预留",
        ),
    )
    assert view["metrics"]["micro_usd"]["settled"] == 10000
    assert view["metrics"]["micro_usd"]["over_limit"] == 5000
    assert kernel.models.calls()[0]["status"] == "succeeded"
    with pytest.raises(Conflict, match="尚未结束"):
        grant(kernel, actor, micro_usd=5000)


async def test_usage_can_be_confirmed_after_forgetting_without_restoring_private_reply(kernel):
    from mkbot.memory.contracts import ManualMemory

    actor = configured(kernel, ScriptedProvider(ModelReply(text="秘密回复", usage=None)))
    memory = kernel.memory.create_manual(
        ManualMemory(kind="fact", subjects=["self"], content="秘密资料", scope=["@self"])
    )
    kernel.memory.select_refs(actor, [{"id": memory["id"], "revision": memory["revision"]}])
    await kernel.models.call(actor, "private", "planner", MESSAGES)
    call = kernel.models.calls()[0]
    kernel.memory.forget(memory["id"], memory["revision"])
    view = kernel.root_budgets.confirm_usage(
        call["id"],
        UsageConfirmation(
            request_id="redacted-bill",
            usage=Usage(input_tokens=10, output_tokens=5),
            reason="秘密费用说明",
        ),
    )
    saved = kernel.db.rows("SELECT status,response FROM model_calls WHERE id=?", (call["id"],))[0]
    assert saved["status"] == "invalidated" and saved["response"] is None
    assert view["metrics"]["micro_usd"]["settled"] == 20
    assert view["usage_reviews"][0]["redacted"] and "秘密" not in json.dumps(
        view, ensure_ascii=False
    )


async def test_grant_to_pending_child_shares_original_root_allowance_after_parent_finishes(kernel):
    provider = ScriptedProvider(answer("原活动结果"), answer("后续工作结果"))
    parent = configured(kernel, provider, root_call_limit=1)
    await kernel.models.call(parent, "first", "planner", MESSAGES)
    kernel.activities.transition(parent, "completed")
    child = kernel.activities.create(
        ActivityRequest(kind="task", goal="接回同一工作的后续部分", parent_id=parent)
    )
    grant(kernel, child["id"], model_attempts=1)
    kernel.activities.claim(child["id"])
    await kernel.models.call(child["id"], "next", "planner", MESSAGES)
    view = kernel.root_budgets.inspect(parent)
    assert view["root_status"] == "completed" and view["open_activity_count"] == 1
    assert view["metrics"]["model_attempts"]["used"] == view["limits"]["model_attempts"] == 2
    assert not kernel.db.rows("SELECT * FROM root_budgets WHERE root_id=?", (child["id"],))


def test_fractional_execution_time_is_not_rounded_away_when_reclaiming(kernel, clock):
    setting(kernel, "execution", max_seconds=1)
    actor = paused_work(kernel)
    saved = grant(kernel, actor, seconds=1)
    kernel.activities.claim(actor)
    kernel.agent._guard(actor)
    clock.advance(seconds=1.0004)
    kernel.agent._pause_clock(actor)
    kernel.activities.transition(actor, "paused")
    view = kernel.root_budgets.inspect(actor)
    assert view["metrics"]["seconds"]["used"] == pytest.approx(1.0004)
    with pytest.raises(Conflict, match="已经使用"):
        kernel.root_budgets.change(
            actor,
            BudgetReclaim(
                expected_revision=view["revision"],
                request_id="fractional",
                amounts=AllowanceDelta(seconds=1),
                reason="不能把已用小数秒舍去再收回",
            ),
            grant_id=saved["change_id"],
        )
    assert kernel.root_budgets.inspect(actor)["limits"]["seconds"] == 2
