import asyncio
import json
import sqlite3
from datetime import timedelta
from uuid import uuid4

import pytest
from conftest import restore_v13_plan_schema
from test_model_gateway import PRICES, ScriptedProvider
from test_scheduler import setting

from mkbot.channels.internal import ChatMessage
from mkbot.domain.errors import AdmissionDenied, Conflict
from mkbot.domain.models import (
    ActivityRequest,
    InboundEvent,
    ReviewDecision,
    SleepRequest,
    StrictModel,
)
from mkbot.memory.contracts import MemoryProposal
from mkbot.models.contracts import ModelReply, ProviderError, ToolCall, Usage
from mkbot.plugins.contracts import Manifest, Plugin, Tool, ToolResult
from mkbot.runtime.clock import timestamp
from mkbot.runtime.kernel import Kernel
from mkbot.runtime.recovery import WorkResolution
from mkbot.storage.database import SCHEMA_VERSION


def reviewed(kernel, text="我喜欢天文", audience="private:alice", sender="alice"):
    event = kernel.inbox.receive(
        InboundEvent(
            source="test",
            external_id=str(uuid4()),
            conversation_id=audience,
            sender_id=sender,
            text=text,
            occurred_at=kernel.clock.now(),
        )
    )
    kernel.inbox.resolve(
        ReviewDecision(event_ids=[event["id"]], decision="no_reply", reason="已审阅")
    )
    return "event:" + event["id"]


def setup(kernel, provider, **settings):
    kernel.models.register("primary", provider)
    setting(
        kernel,
        "models",
        roles={"planner": [{"provider": "primary", "model": "memory-test", "prices": PRICES}]},
    )
    setting(
        kernel,
        "consolidation",
        **({"enabled": True, "minimum_sources": 1, "quiet_seconds": 0} | settings),
    )


def result(source, subject="test/alice", content="喜欢天文", **overrides):
    candidate = {
        "kind": "preference",
        "subjects": [subject],
        "content": content,
        "tier": "long",
        "source_refs": [source],
    } | overrides
    return ModelReply(
        text=json.dumps({"memories": [candidate]}, ensure_ascii=False),
        usage=Usage(input_tokens=30, output_tokens=20),
    )


async def test_automatic_consolidation_uses_shared_runtime_and_never_sends_a_reply(kernel):
    source = reviewed(kernel)
    provider = ScriptedProvider(result(source))
    setup(kernel, provider)
    dispatched = await kernel.scheduler.step()
    assert dispatched["result"]["status"] == "completed"
    assert not kernel.scheduler.settings().enabled
    assert len(provider.requests) == 1 and provider.requests[0].tools == []
    memory = kernel.memory.list()[0]
    assert memory["content"] == "喜欢天文"
    assert memory["subjects"] == ["test/alice"]
    assert memory["use_scope"] == memory["disclosure_scope"] == ["private:alice"]
    assert memory["confidence"] == "self_report"
    assert kernel.outbox.list() == []
    assert any(row["scope"].startswith("maintenance-day:") for row in kernel.budgets.usage())
    assert kernel.consolidation.overview()["jobs"][0]["created_count"] == 1
    assert (await kernel.scheduler.step())["status"] == "waiting"
    assert kernel.scheduler.next_at() is None


async def test_private_sources_are_batched_separately(kernel, clock):
    alice = reviewed(kernel, "Alice 的私人偏好")
    bob = reviewed(kernel, "Bob 的私人经历", "private:bob", "bob")
    provider = ScriptedProvider(result(alice), result(bob, "test/bob", "喜欢安静"))
    setup(kernel, provider)
    await kernel.scheduler.step()
    clock.advance(seconds=2)
    await kernel.scheduler.step()
    payloads = [json.loads(call.messages[-1].content) for call in provider.requests]
    assert {payload["audience"] for payload in payloads} == {"private:alice", "private:bob"}
    assert all(len(payload["sources"]) == 1 for payload in payloads)
    for payload in payloads:
        assert all(source["audience"] == payload["audience"] for source in payload["sources"])


async def test_no_automatic_processing_when_disabled_but_manual_batch_is_available(kernel):
    source = reviewed(kernel)
    provider = ScriptedProvider(result(source))
    setup(kernel, provider)
    setting(kernel, "consolidation", enabled=False)
    assert (await kernel.scheduler.step())["status"] == "waiting"
    assert kernel.consolidation.overview()["jobs"] == []
    job = kernel.consolidation.request("private:alice")
    assert job["manual"]
    assert (await kernel.scheduler.step())["result"]["status"] == "completed"
    assert len(provider.requests) == 1


async def test_sleep_performs_no_discovery_or_model_processing(kernel, clock):
    source = reviewed(kernel)
    provider = ScriptedProvider(result(source))
    setup(kernel, provider)
    wake = clock.now() + timedelta(hours=1)
    kernel.lifecycle.request_sleep(SleepRequest(earliest_wake_at=wake, latest_wake_at=wake))
    assert (await kernel.scheduler.step())["status"] == "waiting"
    assert kernel.db.rows("SELECT * FROM memory_consolidation_sources") == []
    assert provider.requests == []
    with pytest.raises(AdmissionDenied):
        kernel.consolidation.request("private:alice")
    clock.advance(seconds=3600)
    await kernel.scheduler.step()
    clock.advance(seconds=2)
    await kernel.scheduler.step()
    assert len(provider.requests) == 1


async def test_invalid_result_is_atomic_and_retry_keeps_the_same_root(kernel, clock):
    source = reviewed(kernel)
    invalid = ModelReply(
        text=json.dumps(
            {
                "memories": [
                    {
                        "kind": "preference",
                        "subjects": ["test/alice"],
                        "content": "有效候选",
                        "source_refs": [source],
                    },
                    {
                        "kind": "fact",
                        "subjects": ["test/unknown"],
                        "content": "伪造人物",
                        "source_refs": [source],
                    },
                ]
            }
        ),
        usage=Usage(input_tokens=10, output_tokens=10),
    )
    provider = ScriptedProvider(invalid, result(source))
    setup(kernel, provider)
    first = await kernel.scheduler.step()
    job = kernel.consolidation.overview()["jobs"][0]
    assert job["scheduler_status"] == "held"
    assert kernel.memory.list() == []
    clock.advance(seconds=86400)
    kernel.consolidation.retry(job["activity_id"])
    second = await kernel.scheduler.step()
    assert first["activity_id"] == second["activity_id"]
    assert second["result"]["status"] == "completed"
    assert len(provider.requests) == 2
    assert len(kernel.consolidation.overview()["jobs"]) == 1
    assert kernel.consolidation.detail(job["activity_id"])["attempts"] == 2
    assert len(kernel.memory.list()) == 1


async def test_pending_batch_survives_restart_and_is_consumed_once(tmp_path, clock):
    directory = tmp_path / "memory-job"
    first = Kernel(directory, clock)
    source = reviewed(first)
    setup(first, ScriptedProvider())
    job = first.consolidation.request("private:alice")
    first.close()
    recovered = Kernel(directory, clock)
    try:
        provider = ScriptedProvider(result(source))
        recovered.models.register("primary", provider)
        assert (await recovered.scheduler.step())["result"]["status"] == "completed"
        assert recovered.consolidation.detail(job["activity_id"])["created_count"] == 1
        clock.advance(seconds=1000)
        assert (await recovered.scheduler.step())["status"] == "waiting"
        assert len(provider.requests) == 1
    finally:
        recovered.close()


async def test_unknown_result_reconciliation_reuses_the_original_model_response(kernel):
    source = reviewed(kernel)
    provider = ScriptedProvider(ProviderError("timeout"))
    setup(kernel, provider)
    first = await kernel.scheduler.step()
    assert first["result"]["status"] == "blocked"
    work = kernel.lifecycle.state()["work"][0]
    kernel.recovery.resolve(
        work["id"],
        WorkResolution(
            outcome="succeeded",
            detail="取得原模型回执",
            model_reply=result(source),
        ),
    )
    kernel.clock.advance(seconds=2)
    kernel.consolidation.retry(first["activity_id"])
    assert (await kernel.scheduler.step())["result"]["status"] == "completed"
    assert len(provider.requests) == 1


async def test_forgetting_while_model_runs_discards_result_and_keeps_accounting(kernel):
    source = reviewed(kernel)
    old = kernel.memory.propose(
        MemoryProposal(
            kind="preference", subjects=["test/alice"], content="待遗忘资料", source_refs=[source]
        ),
        operator=True,
    )
    entered, release = asyncio.Event(), asyncio.Event()

    async def delayed():
        entered.set()
        await release.wait()
        return result(source)

    provider = ScriptedProvider(delayed)
    setup(kernel, provider)
    task = asyncio.create_task(kernel.scheduler.step())
    await entered.wait()
    kernel.memory.forget(old["id"], old["revision"])
    release.set()
    await task
    assert all(item["status"] == "forgotten" for item in kernel.memory.list())
    assert kernel.models.calls()[0]["status"] == "invalidated"
    assert kernel.models.calls()[0]["calculated_micro_usd"] > 0
    assert kernel.consolidation.overview()["jobs"][0]["status"] == "invalidated"
    assert kernel.consolidation.source(source)["redacted"]


async def test_quiet_window_and_batch_quota_leave_unprocessed_sources_pending(kernel, clock):
    first = reviewed(kernel)
    provider = ScriptedProvider(result(first), ModelReply(text='{"memories":[]}'))
    setup(
        kernel,
        provider,
        minimum_sources=2,
        quiet_seconds=10,
        maximum_wait_seconds=30,
        max_batch_sources=2,
        max_jobs_per_day=1,
    )
    await kernel.scheduler.step()
    assert kernel.scheduler.next_at() == timestamp(clock.now() + timedelta(seconds=30))
    clock.advance(seconds=5)
    reviewed(kernel, "我喜欢星图")
    await kernel.scheduler.step()
    assert kernel.scheduler.next_at() == timestamp(clock.now() + timedelta(seconds=10))
    clock.advance(seconds=10)
    await kernel.scheduler.step()
    assert len(provider.requests) == 1
    third = reviewed(kernel, "新的一次交流")
    clock.advance(seconds=40)
    await kernel.scheduler.step()
    assert len(provider.requests) == 1
    assert kernel.consolidation.overview()["pending"][0]["count"] == 1
    assert kernel.scheduler.next_at().startswith("2026-11-07T00:00:00")
    with pytest.raises(Conflict, match="上限"):
        kernel.consolidation.request("private:alice")
    clock.advance(seconds=86400)
    await kernel.scheduler.step()
    assert len(provider.requests) == 2
    assert (
        kernel.db.rows(
            "SELECT status FROM memory_consolidation_sources WHERE source_ref=?", (third,)
        )[0]["status"]
        == "done"
    )


async def test_oversized_source_is_visible_and_reconsidered_after_configuration_change(
    kernel, clock
):
    large = reviewed(kernel, "长资料" * 1400)
    small = reviewed(kernel)
    provider = ScriptedProvider(result(small), result(large, content="另一条偏好"))
    setup(kernel, provider, max_input_chars=2000)
    await kernel.scheduler.step()
    assert kernel.consolidation.overview()["pending"] == [
        {"audience": "private:alice", "status": "oversized", "count": 1}
    ]
    assert kernel.scheduler.next_at() is None
    setting(kernel, "consolidation", max_input_chars=8000)
    clock.advance(seconds=2)
    await kernel.scheduler.step()
    assert len(provider.requests) == 2
    assert kernel.consolidation.overview()["pending"] == []


async def test_duplicate_candidates_preserve_operator_memory_without_reinforcement(kernel):
    source = reviewed(kernel)
    operator = kernel.memory.operator_source("喜欢天文", scope=["private:alice"])
    old = kernel.memory.propose(
        MemoryProposal(
            kind="preference",
            subjects=["test/alice"],
            content="喜欢天文",
            tier="long",
            source_refs=[operator],
        ),
        operator=True,
    )
    candidate = json.loads(result(source).text)["memories"][0]
    provider = ScriptedProvider(ModelReply(text=json.dumps({"memories": [candidate, candidate]})))
    setup(kernel, provider)
    await kernel.scheduler.step()
    assert len(kernel.memory.list()) == 1
    assert kernel.memory.get(old["id"]) == old
    job = kernel.consolidation.overview()["jobs"][0]
    assert (job["created_count"], job["duplicate_count"]) == (0, 2)
    assert job["outputs"] == [{"memory_id": old["id"], "created": 0}]


@pytest.mark.parametrize(
    "override",
    [
        {"source_refs": ["event:invented"]},
        {"use_scope": ["*"]},
        {"kind": "current_state"},
        {"kind": "current_state", "valid_until": "2030-01-01T00:00:00Z"},
        {"subjects": ["self"], "kind": "preference"},
    ],
)
async def test_untrusted_candidates_cannot_bypass_source_scope_or_state_rules(kernel, override):
    source = reviewed(kernel)
    provider = ScriptedProvider(result(source, **override))
    setup(kernel, provider)
    await kernel.scheduler.step()
    assert kernel.memory.list() == []
    assert kernel.consolidation.overview()["jobs"][0]["scheduler_status"] == "held"
    assert (await kernel.scheduler.step())["status"] == "waiting"
    assert len(provider.requests) == 1


async def test_group_candidate_cannot_attribute_another_speakers_source_to_someone_else(kernel):
    alice = reviewed(kernel, audience="group:test")
    reviewed(kernel, "我是 Bob", "group:test", "bob")
    provider = ScriptedProvider(result(alice, subject="test/bob"))
    setup(kernel, provider)
    await kernel.scheduler.step()
    assert kernel.memory.list() == []
    assert "人物" in kernel.consolidation.overview()["jobs"][0]["reason"]


async def test_consolidation_never_executes_model_requested_tools_and_retry_is_bounded(
    kernel, clock
):
    reviewed(kernel)
    provider = ScriptedProvider(
        *[
            ModelReply(tool_calls=[ToolCall(id="call", name="notebook__save", arguments={})])
            for _ in range(2)
        ]
    )
    setup(kernel, provider, max_job_runs=2)
    await kernel.scheduler.step()
    job = kernel.consolidation.overview()["jobs"][0]
    kernel.consolidation.retry(job["activity_id"])
    clock.advance(seconds=2)
    await kernel.scheduler.step()
    with pytest.raises(Conflict, match="次数"):
        kernel.consolidation.retry(job["activity_id"])
    assert kernel.db.rows("SELECT * FROM tool_calls") == []
    assert len(provider.requests) == 2
    assert kernel.consolidation.detail(job["activity_id"])["attempts"] == 2


async def test_maintenance_budget_exhaustion_does_not_block_internal_chat(kernel, clock):
    source = reviewed(kernel)
    provider = ScriptedProvider(result(source), ModelReply(text="前台仍然可以聊天"))
    setup(kernel, provider)
    setting(kernel, "models", maintenance_daily_call_limit=1)
    await kernel.scheduler.step()
    clock.advance(seconds=2)
    reviewed(kernel, "第二次来源")
    await kernel.scheduler.step()
    assert len(provider.requests) == 1
    assert kernel.consolidation.overview()["jobs"][0]["scheduler_status"] == "held"
    conversation = kernel.chat.create("预算隔离")
    kernel.chat.send(conversation["id"], ChatMessage(request_id="foreground", text="你好"))
    clock.advance(seconds=2)
    await kernel.scheduler.step()
    assert len(provider.requests) == 2
    assert any(item["status"] == "sent" for item in kernel.outbox.list())


async def test_queued_forgotten_source_is_invalidated_without_calling_model(kernel):
    source = reviewed(kernel)
    memory = kernel.memory.propose(
        MemoryProposal(
            kind="preference", subjects=["test/alice"], content="待遗忘", source_refs=[source]
        ),
        operator=True,
    )
    provider = ScriptedProvider()
    setup(kernel, provider)
    job = kernel.consolidation.request("private:alice")
    kernel.memory.forget(memory["id"], memory["revision"])
    await kernel.scheduler.step()
    assert provider.requests == []
    assert kernel.consolidation.detail(job["activity_id"])["status"] == "invalidated"
    assert kernel.consolidation.source(source)["redacted"]


async def test_successful_tool_observation_forms_scoped_self_experience(kernel):
    class Arguments(StrictModel):
        pass

    async def observe(context, arguments):
        return ToolResult(data={"observation": "已读完本地的天文笔记"})

    kernel.plugins.register(
        Plugin(
            Manifest(id="reading", name="阅读测试", version="1", description="本地观察"),
            (Tool("read", "阅读笔记", Arguments, observe, evidence_kind="observation"),),
        )
    )
    activity = kernel.activities.create(ActivityRequest(kind="read", goal="阅读本地资料"))
    kernel.activities.claim(activity["id"])
    await kernel.plugins.execute(
        activity["id"],
        "read",
        ToolCall(
            id="read",
            name="reading__read",
            arguments={},
        ),
    )
    kernel.activities.transition(activity["id"], "completed")
    source = "tool:" + kernel.db.rows("SELECT id FROM tool_calls")[0]["id"]
    provider = ScriptedProvider(
        result(
            source,
            subject="self",
            kind="experience",
            content="读完了本地天文笔记",
        )
    )
    setup(kernel, provider)
    await kernel.scheduler.step()
    memory = kernel.memory.list()[0]
    assert memory["subjects"] == ["self"]
    assert memory["use_scope"] == ["@self"]
    assert memory["confidence"] == "tool_report"
    assert source in memory["source_refs"]
    assert kernel.outbox.list() == []


async def test_paused_run_keeps_same_model_response_and_resumes_once(kernel, clock):
    source = reviewed(kernel)
    entered, release = asyncio.Event(), asyncio.Event()

    async def delayed():
        entered.set()
        await release.wait()
        return result(source)

    provider = ScriptedProvider(delayed)
    setup(kernel, provider)
    task = asyncio.create_task(kernel.scheduler.step())
    await entered.wait()
    kernel.lifecycle.pause(True)
    release.set()
    await task
    assert kernel.memory.list() == []
    kernel.lifecycle.pause(False)
    clock.advance(seconds=2)
    await kernel.scheduler.step()
    assert len(kernel.memory.list()) == 1
    assert len(provider.requests) == 1


async def test_retry_checkpoint_counter_and_scheduler_change_are_atomic(kernel, monkeypatch):
    reviewed(kernel)
    setup(kernel, ScriptedProvider(ModelReply(text="无效的整理结果")))
    dispatched = await kernel.scheduler.step()
    activity_id = dispatched["activity_id"]
    before = kernel.activities.get(activity_id)
    job = kernel.consolidation.detail(activity_id)

    def fail_to_resume(tx, activity_id):
        raise RuntimeError("模拟重新接回调度时中断")

    monkeypatch.setattr(kernel.scheduler, "resume_in", fail_to_resume)
    with pytest.raises(RuntimeError, match="中断"):
        kernel.consolidation.retry(activity_id)
    assert kernel.activities.get(activity_id) == before
    assert kernel.consolidation.detail(activity_id) == job


def test_batch_cannot_be_manually_completed_and_duplicate_requests_keep_the_same_job(kernel):
    reviewed(kernel)
    first = kernel.consolidation.request("private:alice")
    second = kernel.consolidation.request("private:alice")
    assert first["activity_id"] == second["activity_id"]
    with pytest.raises(Conflict, match="校验"):
        kernel.activities.transition(first["activity_id"], "completed", operator=True)
    assert len(kernel.consolidation.overview()["jobs"]) == 1


async def test_recall_uses_current_message_topic_instead_of_the_generic_activity_goal(kernel):
    conversation = kernel.chat.create("当前话题召回")
    records = []
    for text, importance in [("喜欢研究木星和行星轨道", 0.1), ("喜欢咖啡与早餐", 1.0)]:
        source = kernel.memory.operator_source(text, scope=[conversation["id"]])
        records.append(
            kernel.memory.propose(
                MemoryProposal(
                    kind="preference",
                    subjects=["self"],
                    content=text,
                    tier="long",
                    importance=importance,
                    source_refs=[source],
                ),
                operator=True,
            )
        )
    setting(kernel, "memory", context_max_items=1)
    provider = ScriptedProvider(ModelReply(text="我们聊聊木星。"))
    setup(kernel, provider, enabled=False)
    kernel.chat.send(
        conversation["id"],
        ChatMessage(
            request_id="topic",
            text="今天想聊聊木星的行星轨道。",
        ),
    )
    dispatched = await kernel.scheduler.step()
    assert kernel.memory.references(dispatched["activity_id"]) == [
        {"id": records[0]["id"], "revision": records[0]["revision"]}
    ]
    assert len(provider.requests) == 1


def test_discovery_advances_past_previously_seen_sources(kernel):
    # 历史数量超过单轮扫描窗口时，旧引用不能挡住后面的新资料。
    for _ in range(505):
        reviewed(kernel)
    kernel.consolidation.discover(audience="private:alice", manual=True)
    assert len(kernel.db.rows("SELECT * FROM memory_consolidation_sources")) == 500
    kernel.consolidation.discover(audience="private:alice", manual=True)
    assert len(kernel.db.rows("SELECT * FROM memory_consolidation_sources")) == 505


def test_v8_migration_preserves_existing_records(tmp_path, clock):
    directory = tmp_path / "old-instance"
    old = Kernel(directory, clock)
    reviewed(old)
    before = old.config.get("persona")
    db_path = old.db.path
    old.close()
    connection = sqlite3.connect(db_path)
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
    for table in (
        "activity_context_refs",
        "memory_consolidation_outputs",
        "memory_consolidation_jobs",
        "memory_consolidation_sources",
    ):
        connection.execute(f"DROP TABLE {table}")
    connection.execute("PRAGMA user_version=8")
    connection.commit()
    connection.close()
    recovered = Kernel(directory, clock)
    try:
        assert recovered.db.rows("PRAGMA user_version")[0]["user_version"] == SCHEMA_VERSION
        assert recovered.config.get("persona") == before
        assert len(recovered.db.rows("SELECT * FROM events")) == 1
        assert recovered.consolidation.overview()["jobs"] == []
    finally:
        recovered.close()
