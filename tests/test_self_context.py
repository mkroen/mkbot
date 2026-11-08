import asyncio
import json
import sqlite3
from datetime import timedelta

import pytest
from conftest import restore_v13_plan_schema
from test_consolidation import result, setup
from test_model_gateway import ScriptedProvider
from test_scheduler import setting

from mkbot.channels.internal import ChatMessage
from mkbot.character.self_context import SelfContextQuery
from mkbot.domain.errors import AdmissionDenied, ContextInvalidated, StaleActivityContext
from mkbot.domain.models import ActivityRequest, SleepRequest, StrictModel
from mkbot.memory.contracts import MemoryProposal
from mkbot.models.contracts import ModelReply, ToolCall, Usage
from mkbot.plugins.contracts import Manifest, Plugin, Tool, ToolResult
from mkbot.runtime.kernel import Kernel
from mkbot.runtime.planning import PlanProposal
from mkbot.runtime.recovery import WorkResolution
from mkbot.storage.database import SCHEMA_VERSION, encode


def memory(kernel, content, *, scope=None, kind="experience", subjects=None, **options):
    source = kernel.memory.operator_source(content, scope=scope or ["@self"])
    return kernel.memory.propose(
        MemoryProposal(
            kind=kind,
            subjects=subjects or ["self"],
            content=content,
            tier="long",
            source_refs=[source],
            **options,
        ),
        operator=True,
    )


def activity(kernel, *, audience=None, goal="阅读本地文章", kind="reading", paused=True):
    item = kernel.activities.create(
        ActivityRequest(
            kind=kind,
            goal=goal,
            conversation_id=audience,
        )
    )
    kernel.activities.claim(item["id"])
    if paused:
        kernel.activities.transition(item["id"], "paused")
    return kernel.activities.get(item["id"])


def all_records(view):
    return [item for group in view["memories"].values() for item in group]


def own_fragment(messages):
    return next(
        json.loads(item.content.split("\n", 1)[1])
        for item in messages
        if item.content.startswith("角色自己的近况资料：")
    )


def test_management_and_audience_views_are_read_only_and_have_distinct_scopes(kernel):
    public = memory(kernel, "公开经历", scope=["*"])
    private = memory(kernel, "只在 Alice 会话中可用", scope=["private:alice"])
    internal = memory(kernel, "只供内部理解的经历")
    limited = memory(
        kernel, "可理解但只可对 Alice 表达", scope=["*"], disclosure_scope=["private:alice"]
    )
    memory(
        kernel, "Bob 的偏好不是自己的兴趣", subjects=["test/bob"], kind="preference", scope=["*"]
    )
    before = kernel.db.connection.total_changes
    total = kernel.self_context.inspect(SelfContextQuery())
    alice = kernel.self_context.inspect(SelfContextQuery(audience="private:alice"))
    bob = kernel.self_context.inspect(SelfContextQuery(audience="private:bob"))
    own = kernel.self_context.inspect(SelfContextQuery(audience="@self"))
    assert {item["id"] for item in all_records(total)} == {
        item["id"] for item in (public, private, internal, limited)
    }
    assert {item["id"] for item in all_records(alice)} == {
        item["id"] for item in (public, private, limited)
    }
    assert [item["id"] for item in all_records(bob)] == [public["id"]]
    assert {item["id"] for item in all_records(own)} == {
        item["id"] for item in (public, internal, limited)
    }
    assert total["context_preview"] is None
    assert alice["context_preview"]["audience"] == "private:alice"
    assert kernel.db.connection.total_changes == before
    assert kernel.db.rows("SELECT * FROM memory_selections") == []
    assert kernel.db.rows("SELECT * FROM activity_context_refs") == []


def test_temporary_state_expires_but_opinions_keep_their_original_dates(kernel, clock):
    state = memory(
        kernel, "今天在整理资料", kind="current_state", valid_until=clock.now() + timedelta(hours=1)
    )
    opinion = memory(kernel, "我目前认为安静阅读更适合自己", kind="opinion")
    clock.advance(seconds=3600)
    view = kernel.self_context.inspect(SelfContextQuery(audience="@self"))
    assert view["memories"]["current_state"] == []
    assert view["memories"]["perspective"][0]["id"] == opinion["id"]
    assert view["memories"]["perspective"][0]["occurred_at"] == opinion["occurred_at"]
    assert kernel.memory.get(state["id"])["valid_until"] == state["valid_until"]


def test_old_experiences_leave_recent_view_without_erasing_stable_interests(kernel, clock):
    memory(kernel, "读过一份笔记")
    interest = memory(kernel, "喜欢天文", kind="preference")
    clock.advance(seconds=8 * 86400)
    view = kernel.self_context.inspect(SelfContextQuery(audience="@self", days=7))
    assert view["memories"]["experience"] == []
    assert view["memories"]["interest"][0]["id"] == interest["id"]
    history = kernel.self_context.inspect(SelfContextQuery(audience="@self", days=30))
    assert len(history["memories"]["experience"]) == 1


def test_context_reserves_shared_memory_budget_and_does_not_repeat_self_records(kernel):
    for kind, content in [
        ("experience", "读过木星笔记"),
        ("opinion", "喜欢慢慢理解资料"),
        ("preference", "对天文感兴趣"),
    ]:
        memory(kernel, content, kind=kind, scope=["*"])
    other = memory(
        kernel, "Alice 喜欢钢琴", subjects=["test/alice"], kind="preference", scope=["*"]
    )
    setting(kernel, "memory", context_max_items=3, context_max_chars=3000)
    item = activity(kernel, audience="private:alice", goal="聊聊 Alice 的钢琴偏好", paused=False)
    messages = kernel.context.build(item)
    own = own_fragment(messages)
    general = next(
        json.loads(message.content.split("\n", 1)[1])
        for message in messages
        if message.content.startswith("可用于当前会话的记忆资料")
    )
    records = own["memories"] + general
    assert 0 < len(own["memories"]) <= 2
    assert len(records) <= 3
    assert len({row["id"] for row in records}) == len(records)
    assert sum(len(encode(row)) for row in records) <= 3000
    assert any(row["id"] == other["id"] for row in general)
    assert len(encode(own)) <= kernel.self_context.settings().max_context_chars


def test_model_audience_comes_from_persisted_activity_and_not_a_supplied_dict(kernel):
    secret = memory(kernel, "Bob 的私人谈话中的自身经历", scope=["private:bob"])
    own = memory(kernel, "Alice 会话中的自身经历", scope=["private:alice"])
    item = activity(kernel, audience="private:alice", paused=False)
    view = kernel.self_context.for_activity(item | {"conversation_id": "private:bob"})
    assert view["audience"] == "private:alice"
    assert any(row["id"] == own["id"] for row in view["memories"])
    assert all(row["id"] != secret["id"] for row in view["memories"])


def test_sleep_allows_management_reading_but_no_runtime_self_context(kernel, clock):
    memory(kernel, "清醒时保存的经历")
    item = kernel.activities.create(ActivityRequest(kind="reading", goal="以后继续读"))
    wake = clock.now() + timedelta(hours=8)
    kernel.lifecycle.request_sleep(SleepRequest(earliest_wake_at=wake, latest_wake_at=wake))
    assert kernel.self_context.inspect(SelfContextQuery())["state"]["phase"] == "sleeping"
    with pytest.raises(AdmissionDenied):
        kernel.self_context.for_activity(item)
    assert kernel.db.rows("SELECT * FROM memory_selections") == []


async def test_activity_intent_and_successful_observation_remain_distinct(kernel):
    class Arguments(StrictModel):
        pass

    async def read(context, arguments):
        return ToolResult(data={"position": 1, "observation": "实际只读到了第一段"})

    kernel.plugins.register(
        Plugin(
            Manifest(id="reading", name="本地阅读", version="1", description="观察测试"),
            (Tool("read", "读一段", Arguments, read, evidence_kind="observation"),),
        )
    )
    source = activity(kernel, goal="读完全文并整理看法", paused=False)
    await kernel.plugins.execute(
        source["id"],
        "first",
        ToolCall(
            id="first",
            name="reading__read",
            arguments={},
        ),
    )
    kernel.activities.transition(source["id"], "paused")
    target = activity(kernel, kind="idle", goal="查看自己的近况", paused=False)
    view = kernel.self_context.for_activity(target)
    work = next(row for row in view["activities"] if row["id"] == source["id"])
    assert work["goal_is_intent"] and work["status"] == "paused"
    assert "第一段" in work["confirmed_observations"][0]["result_excerpt"]
    assert kernel.memory.list() == []
    assert work["confirmed_observations"][0]["source_ref"] in kernel.memory.source_references(
        target["id"]
    )
    assert (
        kernel.db.rows(
            "SELECT historical FROM activity_context_refs WHERE activity_id=?", (target["id"],)
        )[0]["historical"]
        == 0
    )


def test_work_and_plans_do_not_cross_private_audiences_or_disappear_when_old(kernel, clock):
    source = activity(kernel, audience="private:alice", goal="尚未完成的私人工作")
    clock.advance(seconds=40 * 86400)
    internal = kernel.self_context.inspect(SelfContextQuery(audience="@self"))
    bob = kernel.self_context.inspect(SelfContextQuery(audience="private:bob"))
    alice = kernel.self_context.inspect(SelfContextQuery(audience="private:alice"))
    assert internal["activities"] == bob["activities"] == []
    assert alice["activities"][0]["id"] == source["id"]
    kernel.activities.transition(source["id"], "completed")
    clock.advance(seconds=8 * 86400)
    assert (
        kernel.self_context.inspect(SelfContextQuery(audience="private:alice"))["activities"] == []
    )


async def test_changed_work_snapshot_discards_inflight_reply_and_keeps_usage(kernel):
    source = activity(kernel)
    started, release = asyncio.Event(), asyncio.Event()

    async def delayed():
        started.set()
        await release.wait()
        return ModelReply(text="使用旧进度的回复", usage=Usage(input_tokens=10, output_tokens=5))

    provider = ScriptedProvider(
        delayed, ModelReply(text="使用更新后的进度", usage=Usage(input_tokens=10, output_tokens=5))
    )
    setup(kernel, provider, enabled=False)
    target = activity(kernel, kind="idle", goal="决定下一步", paused=False)
    task = asyncio.create_task(kernel.agent.run(target["id"]))
    await started.wait()
    kernel.activities.checkpoint(source["id"], source["version"], {"page": 2})
    release.set()
    outcome = await task
    call = next(row for row in kernel.models.calls() if row["status"] == "invalidated")
    assert call["status"] == "invalidated" and call["calculated_micro_usd"] > 0
    assert outcome["status"] == "completed"
    assert kernel.activities.get(target["id"])["checkpoint"]["agent"]["context_refreshes"] == 1
    assert kernel.outbox.list() == []
    assert len(provider.requests) == 2


@pytest.mark.parametrize("change_during", ["model", "tool"])
async def test_refreshing_changed_work_keeps_confirmed_tool_receipts_and_never_replays_them(
    kernel,
    change_during,
):
    class Arguments(StrictModel):
        pass

    source = activity(kernel)
    executions = 0

    def change_progress():
        kernel.activities.checkpoint(source["id"], source["version"], {"page": 2})

    async def execute(context, arguments):
        nonlocal executions
        executions += 1
        if change_during == "tool":
            change_progress()
        return ToolResult(data={"receipt": "confirmed-once"})

    async def stale_reply():
        change_progress()
        return ModelReply(text="基于旧近况的回复", usage=Usage(input_tokens=10, output_tokens=5))

    kernel.plugins.register(
        Plugin(
            Manifest(
                id="receipt", name="回执测试", version="1", description="真实完成的本地模拟动作"
            ),
            (
                Tool(
                    "execute",
                    "执行一次",
                    Arguments,
                    execute,
                    effect="external",
                    evidence_kind="artifact",
                ),
            ),
        )
    )
    replies = [ModelReply(tool_calls=[ToolCall(id="once", name="receipt__execute", arguments={})])]
    if change_during == "model":
        replies.append(stale_reply)
    replies.append(ModelReply(text="根据新近况继续，已有动作保留。"))
    provider = ScriptedProvider(*replies)
    setup(kernel, provider, enabled=False)
    target = activity(kernel, kind="idle", goal="完成一次动作并整理近况", paused=False)
    outcome = await kernel.agent.run(target["id"])
    assert outcome["status"] == "completed"
    assert executions == 1
    tool = kernel.db.rows("SELECT * FROM tool_calls WHERE activity_id=?", (target["id"],))[0]
    assert tool["status"] == "succeeded" and "confirmed-once" in tool["result"]
    assert any("confirmed-once" in item.content for item in provider.requests[-1].messages)
    assert kernel.activities.get(target["id"])["checkpoint"]["agent"]["context_refreshes"] == 1
    assert len(provider.requests) == (3 if change_during == "model" else 2)


async def test_sent_history_survives_later_progress_but_forgetting_still_propagates(kernel):
    conversation = kernel.chat.create("自我近况与历史")
    source = activity(kernel, audience=conversation["id"])
    provider = ScriptedProvider(ModelReply(text="我当时正在处理这份阅读任务。"))
    setup(kernel, provider, enabled=False)
    kernel.chat.send(conversation["id"], ChatMessage(request_id="first", text="最近在做什么？"))
    result = await kernel.scheduler.step()
    target = result["activity_id"]
    assert kernel.outbox.list()[0]["status"] == "sent"
    assert (
        kernel.db.rows(
            "SELECT historical FROM activity_context_refs WHERE activity_id=?", (target,)
        )[0]["historical"]
        == 1
    )
    kernel.activities.checkpoint(source["id"], source["version"], {"page": 2})
    kernel.memory.assert_context(target)
    next_turn = activity(kernel, audience=conversation["id"], kind="chat", paused=False)
    context = kernel.context.build(next_turn)
    assert any("我当时正在处理这份阅读任务" in row.content for row in context)
    kernel.memory.invalidate_context(source["id"], "来源被遗忘")
    assert kernel.activities.get(target)["checkpoint"] == {}
    assert kernel.outbox.list()[0]["payload"] == {}
    with pytest.raises(ContextInvalidated):
        kernel.memory.assert_context(next_turn["id"])


@pytest.mark.parametrize("creator_finished", [False, True])
def test_derived_plan_distinguishes_unfinished_decision_from_completed_history(
    kernel, creator_finished
):
    source = activity(kernel)
    creator = activity(kernel, kind="idle", goal="安排之后的工作", paused=False)
    kernel.context.build(creator)
    plan = kernel.plans.create(
        PlanProposal(goal="明天读下一篇", next_step="选择一篇文章"),
        activity_id=creator["id"],
        key="plan",
    )
    kernel.activities.transition(creator["id"], "completed" if creator_finished else "paused")
    kernel.activities.checkpoint(source["id"], source["version"], {"page": 2})
    if creator_finished:
        kernel.memory.assert_context(plan["id"])
        kernel.scheduler._reconcile()
        assert kernel.plans.get(plan["id"])["goal"] == "明天读下一篇"
    else:
        with pytest.raises(ContextInvalidated):
            kernel.memory.assert_context(plan["id"])
        kernel.scheduler._reconcile()
        assert kernel.plans.get(plan["id"])["goal"] == "明天读下一篇"
        assert kernel.db.rows("SELECT * FROM context_invalidations") == []


def test_disabled_self_context_keeps_management_access_without_injection(kernel):
    memory(kernel, "保留下来的经历")
    setting(kernel, "self_context", enabled=False)
    item = activity(kernel, paused=False)
    assert kernel.self_context.for_activity(item) is None
    assert len(all_records(kernel.self_context.inspect(SelfContextQuery()))) == 1


def test_small_context_reports_omitted_records_without_truncating_memories(kernel):
    memory(kernel, "很长的真实记录" * 200)
    activity(kernel, goal="尚未完成的任务")
    setting(kernel, "self_context", max_context_chars=1000, max_activities=0)
    target = activity(kernel, kind="idle", paused=False)
    snapshot = kernel.self_context.for_activity(target)
    assert snapshot["memories"] == snapshot["activities"] == []
    assert snapshot["more_memories_available"] and snapshot["more_activities_available"]
    assert len(encode(snapshot)) <= 1000
    assert kernel.memory.references(target["id"]) == []
    assert kernel.db.rows("SELECT * FROM activity_context_refs") == []


def test_v9_upgrade_and_restart_preserve_self_memories_and_work(tmp_path, clock):
    directory = tmp_path / "legacy"
    old = Kernel(directory, clock)
    record = memory(old, "昨天读过天文笔记")
    task = activity(old)
    path = old.db.path
    old.close()
    with sqlite3.connect(path) as connection:
        restore_v13_plan_schema(connection)
        connection.execute("DROP TABLE memory_reviews")
        connection.execute("DROP TABLE memory_comparisons")
        connection.execute("DROP INDEX memory_derivations_child")
        connection.execute("ALTER TABLE memory_derivations DROP COLUMN kind")
        connection.execute("DROP TABLE affect_triggers")
        connection.execute("DROP TABLE affect_changes")
        connection.execute("DROP TABLE affect_state")
        connection.execute("DROP TABLE body_effects")
        connection.execute("DROP TABLE body_state")
        connection.execute("ALTER TABLE run_guards DROP COLUMN context_refreshes")
        connection.execute("ALTER TABLE tool_calls DROP COLUMN arguments")
        connection.execute("ALTER TABLE tool_calls DROP COLUMN effect")
        connection.execute("DROP TABLE activity_context_refs")
        connection.execute("DELETE FROM config_revisions WHERE name='self_context'")
        connection.execute("PRAGMA user_version=9")
    recovered = Kernel(directory, clock)
    try:
        assert recovered.db.rows("PRAGMA user_version")[0]["user_version"] == SCHEMA_VERSION
        view = recovered.self_context.inspect(SelfContextQuery(audience="@self"))
        assert view["memories"]["experience"][0]["id"] == record["id"]
        assert view["activities"][0]["id"] == task["id"]
        assert recovered.config.get("self_context")["content"]["enabled"]
    finally:
        recovered.close()


async def test_context_refresh_limit_is_cumulative_across_days_and_configuration_edits(
    kernel, clock
):
    source = activity(kernel)

    async def changed():
        current = kernel.activities.get(source["id"])
        kernel.activities.checkpoint(
            source["id"], current["version"], {"progress": current["version"]}
        )
        return ModelReply(text="旧近况", usage=Usage(input_tokens=10, output_tokens=5))

    provider = ScriptedProvider(changed, changed, changed)
    setup(kernel, provider, enabled=False)
    target = activity(kernel, kind="idle", paused=False)
    first = await kernel.agent.run(target["id"])
    assert first["status"] == "paused" and "刷新次数" in first["reason"]
    assert len(provider.requests) == 3
    clock.advance(seconds=86400)
    setting(kernel, "execution", max_context_refreshes=10)
    second = await kernel.agent.run(target["id"])
    assert "刷新次数" in second["reason"]
    assert len(provider.requests) == 3
    assert (
        kernel.db.rows(
            "SELECT context_refreshes FROM run_guards WHERE root_id=?", (target["root_id"],)
        )[0]["context_refreshes"]
        == 2
    )


async def test_refresh_checkpoint_survives_restart_without_reusing_old_response(
    tmp_path, clock, monkeypatch
):
    directory = tmp_path / "refresh-restart"
    first = Kernel(directory, clock)
    try:
        source = activity(first)

        async def changed():
            first.activities.checkpoint(source["id"], source["version"], {"page": 2})
            return ModelReply(text="旧回复", usage=Usage(input_tokens=10, output_tokens=5))

        setup(first, ScriptedProvider(changed), enabled=False)
        target = activity(first, kind="idle", paused=False)

        def interrupt_refresh(activity_id, state):
            raise RuntimeError("模拟写入刷新标记后中断")

        monkeypatch.setattr(first.agent, "_finish_refresh", interrupt_refresh)
        with pytest.raises(RuntimeError, match="中断"):
            await first.agent.run(target["id"])
        assert first.activities.get(target["id"])["checkpoint"]["agent"]["refresh_pending"]
    finally:
        first.close()
    second = Kernel(directory, clock)
    try:
        provider = ScriptedProvider(ModelReply(text="恢复后使用新进度"))
        second.models.register("primary", provider)
        outcome = await second.agent.run(target["id"])
        assert outcome["status"] == "completed" and len(provider.requests) == 1
        saved = second.activities.get(target["id"])["checkpoint"]["agent"]
        assert not saved["refresh_pending"] and saved["context_refreshes"] == 1
        assert saved["result"]["text"] == "恢复后使用新进度"
        assert len(second.models.calls()) == 2
    finally:
        second.close()


async def test_unknown_tool_receipt_is_reconciled_before_refresh_without_reexecution(kernel):
    class Arguments(StrictModel):
        pass

    source = activity(kernel)
    executions = 0

    async def interrupted(context, arguments):
        nonlocal executions
        executions += 1
        kernel.activities.checkpoint(source["id"], source["version"], {"page": 2})
        raise StaleActivityContext(context.activity_id)

    kernel.plugins.register(
        Plugin(
            Manifest(
                id="external", name="未知回执测试", version="1", description="部分执行后需核对"
            ),
            (
                Tool(
                    "execute",
                    "执行动作",
                    Arguments,
                    interrupted,
                    effect="external",
                    evidence_kind="artifact",
                ),
            ),
        )
    )
    provider = ScriptedProvider(
        ModelReply(tool_calls=[ToolCall(id="one", name="external__execute", arguments={})]),
        ModelReply(text="已核对，按新近况结束。"),
    )
    setup(kernel, provider, enabled=False)
    target = activity(kernel, kind="idle", paused=False)
    assert (await kernel.agent.run(target["id"]))["status"] == "blocked"
    work = kernel.lifecycle.state()["work"][0]
    assert work["status"] == "unknown"
    with pytest.raises(AdmissionDenied):
        await kernel.agent.run(target["id"])
    kernel.recovery.resolve(
        work["id"],
        WorkResolution(
            outcome="succeeded",
            detail="取得原操作的实际回执",
            tool_result=ToolResult(data={"receipt": "original-confirmed"}),
        ),
    )
    assert (await kernel.agent.run(target["id"]))["status"] == "completed"
    assert executions == 1 and len(provider.requests) == 2
    assert any("original-confirmed" in item.content for item in provider.requests[-1].messages)


async def test_refresh_cancels_an_unsent_old_draft_and_sends_only_the_new_generation(
    kernel, monkeypatch
):
    conversation = kernel.chat.create("草稿更新测试")
    source = activity(kernel, audience=conversation["id"])
    provider = ScriptedProvider(ModelReply(text="旧进度回复"), ModelReply(text="更新后的回复"))
    setup(kernel, provider, enabled=False)
    enqueue = kernel.outbox.enqueue
    changed = False

    def race(*args, **kwargs):
        nonlocal changed
        item = enqueue(*args, **kwargs)
        if not changed:
            changed = True
            kernel.activities.checkpoint(source["id"], source["version"], {"page": 2})
        return item

    monkeypatch.setattr(kernel.outbox, "enqueue", race)
    kernel.chat.send(conversation["id"], ChatMessage(request_id="draft", text="现在进行到哪里？"))
    outcome = await kernel.scheduler.step()
    assert outcome["result"]["status"] == "completed"
    deliveries = kernel.outbox.list()
    assert len(deliveries) == 2
    assert {item["status"] for item in deliveries} == {"sent", "cancelled"}
    assert next(item for item in deliveries if item["status"] == "cancelled")["payload"] == {}
    messages = kernel.chat.snapshot(conversation["id"])["messages"]
    assert [item["text"] for item in messages if item["role"] == "assistant"] == ["更新后的回复"]


async def test_retry_rebuilds_an_initial_context_that_was_waiting_for_its_creator(kernel, clock):
    class Arguments(StrictModel):
        pass

    async def observe(context, arguments):
        return ToolResult(data={"observation": "已读取一段资料"})

    kernel.plugins.register(
        Plugin(
            Manifest(id="reading", name="阅读", version="1", description="上下文恢复测试"),
            (Tool("read", "阅读", Arguments, observe, evidence_kind="observation"),),
        )
    )
    source = activity(kernel)
    creator = activity(kernel, kind="idle", paused=False)
    kernel.context.build(creator)
    child = kernel.activities.create(
        ActivityRequest(
            kind="reading",
            goal="读取资料",
            parent_id=creator["id"],
        )
    )
    kernel.activities.claim(child["id"])
    await kernel.plugins.execute(
        child["id"], "read", ToolCall(id="read", name="reading__read", arguments={})
    )
    kernel.activities.transition(child["id"], "completed")
    kernel.activities.transition(creator["id"], "paused")
    kernel.activities.checkpoint(source["id"], source["version"], {"page": 2})
    reference = (
        "tool:"
        + kernel.db.rows("SELECT id FROM tool_calls WHERE activity_id=?", (child["id"],))[0]["id"]
    )
    provider = ScriptedProvider(
        result(reference, subject="self", kind="experience", content="读过一段资料")
    )
    setup(kernel, provider, enabled=False)
    job = kernel.consolidation.request("@self")
    first = await kernel.scheduler.step()
    assert first["result"]["status"] == "paused" and provider.requests == []
    assert kernel.consolidation.detail(job["activity_id"])["attempts"] == 0
    kernel.activities.transition(creator["id"], "completed")
    kernel.consolidation.retry(job["activity_id"])
    clock.advance(seconds=2)
    second = await kernel.scheduler.step()
    assert second["result"]["status"] == "completed"
    assert len(provider.requests) == 1
    assert kernel.consolidation.detail(job["activity_id"])["attempts"] == 1
    assert any(reference in message.content for message in provider.requests[0].messages)
