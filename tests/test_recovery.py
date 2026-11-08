import pytest
from test_model_gateway import MESSAGES, ScriptedProvider, answer, configured
from test_scheduler import enable

from mkbot.domain.errors import Conflict, ContextInvalidated
from mkbot.domain.models import ActivityRequest, StrictModel
from mkbot.models.contracts import ModelReply, ModelUnavailable, ProviderError, ToolCall, Usage
from mkbot.plugins.contracts import Manifest, Plugin, Tool, ToolResult
from mkbot.runtime.recovery import WorkResolution


async def test_tool_receipt_recovery_resumes_without_repeating_external_action(kernel, clock):
    calls = []

    class Arguments(StrictModel):
        pass

    async def external(context, arguments):
        calls.append(context.invocation_key)
        raise TimeoutError

    kernel.plugins.register(
        Plugin(
            Manifest(id="external", name="外部操作", version="1", description="核对外部回执"),
            (Tool("send", "外部操作", Arguments, external, effect="external"),),
        )
    )
    provider = ScriptedProvider(
        ModelReply(tool_calls=[ToolCall(id="one", name="external__send", arguments={})]),
        answer("已依据真实回执继续"),
    )
    activity = configured(kernel, provider)
    assert (await kernel.agent.run(activity))["status"] == "blocked"
    work = kernel.lifecycle.state()["work"][0]
    clock.advance(seconds=86400)
    kernel.recovery.resolve(
        work["id"],
        WorkResolution(
            outcome="succeeded",
            detail="已从外部服务取得原回执",
            tool_result=ToolResult(data={"receipt_id": "external-1"}),
        ),
    )
    assert kernel.lifecycle.state()["work"] == []
    result = await kernel.agent.run(activity)
    assert result["status"] == "completed"
    assert len(calls) == 1
    assert len(provider.requests) == 2
    assert kernel.activities.get(activity)["steps"] == 4


async def test_model_result_recovery_uses_original_price_and_does_not_request_again(kernel):
    provider = ScriptedProvider(ProviderError("timeout"))
    activity = configured(kernel, provider)
    assert (await kernel.agent.run(activity))["status"] == "blocked"
    work = kernel.lifecycle.state()["work"][0]
    snapshot = kernel.config.get("models")
    snapshot["content"]["roles"]["planner"][0]["prices"]["input_usd_per_million"] = "9"
    kernel.config.put("models", snapshot["content"], snapshot["revision"])
    kernel.recovery.resolve(
        work["id"],
        WorkResolution(outcome="succeeded", detail="供应商回执与用量已取回", model_reply=answer()),
    )
    assert (await kernel.agent.run(activity))["status"] == "completed"
    assert len(provider.requests) == 1
    assert kernel.models.calls()[0]["calculated_micro_usd"] == 20
    assert all(row["reserved"] == 0 for row in kernel.budgets.usage())


async def test_recovery_discards_result_when_its_context_was_forgotten(kernel):
    activity = configured(kernel, ScriptedProvider(ProviderError("timeout")))
    assert (await kernel.agent.run(activity))["status"] == "blocked"
    work = kernel.lifecycle.state()["work"][0]
    kernel.memory.invalidate_context(activity, "原上下文已被遗忘")
    result = kernel.recovery.resolve(
        work["id"],
        WorkResolution(outcome="succeeded", detail="取得旧回执", model_reply=answer("旧资料")),
    )
    assert not result["context_valid"]
    call = kernel.db.rows("SELECT * FROM model_calls")[0]
    assert call["status"] == "invalidated" and call["response"] is None
    assert kernel.models.calls()[0]["calculated_micro_usd"] == 20
    assert kernel.lifecycle.state()["work"] == []
    with pytest.raises(ContextInvalidated):
        await kernel.agent.run(activity)


async def test_recovery_budget_conflict_rolls_back_call_and_work_changes(kernel):
    known = Usage(input_tokens=20, output_tokens=5)
    activity = configured(kernel, ScriptedProvider(ProviderError("timeout", usage=known)))
    with pytest.raises(ModelUnavailable):
        await kernel.models.call(activity, "one", "planner", MESSAGES)
    work = kernel.lifecycle.state()["work"][0]
    before = kernel.budgets.usage()
    with pytest.raises(Conflict):
        kernel.recovery.resolve(
            work["id"],
            WorkResolution(
                outcome="failed",
                detail="不能改写已确认用量",
                usage=Usage(input_tokens=1, output_tokens=0),
            ),
        )
    assert kernel.models.calls()[0]["status"] == "unknown"
    assert kernel.lifecycle.state()["work"][0]["status"] == "unknown"
    assert kernel.budgets.usage() == before
    kernel.recovery.resolve(work["id"], WorkResolution(outcome="failed", detail="沿用已知用量"))
    assert kernel.models.calls()[0]["usage"] == known.model_dump(mode="json")
    assert kernel.budgets.usage() == before


def test_delivery_cannot_be_resolved_without_updating_its_receipt(kernel):
    item = kernel.outbox.enqueue("one", "private:alice", {"text": "一次投递"})
    kernel.outbox.claim(item["id"])
    kernel.outbox.settle(item["id"], "unknown")
    work = kernel.lifecycle.state()["work"][0]
    assert kernel.recovery.inspect(work["id"])["resolution_kind"] == "delivery"
    with pytest.raises(Conflict, match="投递回执"):
        kernel.recovery.resolve(
            work["id"], WorkResolution(outcome="succeeded", detail="缺少投递回执")
        )
    assert kernel.outbox.get(item["id"])["status"] == "unknown"
    assert kernel.lifecycle.state()["work"][0]["status"] == "unknown"


async def test_operator_paused_activity_waits_until_explicitly_resumed(kernel, clock):
    provider = ScriptedProvider(answer())
    enable(kernel, provider)
    activity = kernel.activities.create(ActivityRequest(kind="plan", goal="管理员暂停的阅读"))
    kernel.scheduler._adopt_plans()
    kernel.activities.claim(activity["id"])
    kernel.activities.transition(activity["id"], "paused", operator=True)
    clock.advance(seconds=86400)
    assert (await kernel.scheduler.step())["status"] == "waiting"
    assert provider.requests == []
    kernel.scheduler.resume(activity["id"])
    assert (await kernel.scheduler.step())["result"]["status"] == "completed"
    assert len(provider.requests) == 1


async def test_auth_failure_stays_held_until_configuration_is_saved(kernel, clock):
    provider = ScriptedProvider(ProviderError("auth"))
    activity = configured(kernel, provider)
    with pytest.raises(ModelUnavailable) as first:
        await kernel.models.call(activity, "one", "planner", MESSAGES)
    assert first.value.retry_at is None
    clock.advance(seconds=86400)
    other = kernel.activities.create(ActivityRequest(kind="chat", goal="另一个请求"))["id"]
    kernel.activities.claim(other)
    with pytest.raises(ModelUnavailable) as second:
        await kernel.models.call(other, "two", "planner", MESSAGES)
    assert second.value.retry_at is None
    assert len(provider.requests) == 1


async def test_expired_backoff_does_not_spin_while_provider_is_still_in_cooldown(kernel, clock):
    activity = configured(kernel, ScriptedProvider(ProviderError("quota")))
    with pytest.raises(ModelUnavailable):
        await kernel.models.call(activity, "one", "planner", MESSAGES)
    clock.advance(seconds=11)
    with pytest.raises(ModelUnavailable) as error:
        await kernel.models.call(activity, "one", "planner", MESSAGES)
    assert error.value.retry_at > clock.now().isoformat()
