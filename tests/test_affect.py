import json
import sqlite3
from datetime import timedelta

import pytest
from conftest import restore_v13_plan_schema
from test_memory import activity, event
from test_model_gateway import ScriptedProvider, answer, configured
from test_scheduler import setting

from mkbot.character.affect import AffectAdjustment, AffectProposal
from mkbot.domain.errors import AdmissionDenied, Conflict, ContextInvalidated
from mkbot.domain.models import SleepRequest
from mkbot.memory.contracts import MemoryEdit
from mkbot.models.contracts import ModelReply, ToolCall, Usage
from mkbot.runtime.kernel import Kernel
from mkbot.storage.database import SCHEMA_VERSION


def proposal(source, **values):
    return AffectProposal(
        signal="intrigued",
        reason="对刚听到的主题产生兴趣",
        source_refs=["event:" + source],
        **values,
    )


def propose(kernel, clock, **values):
    source = event(kernel, clock)
    current = activity(kernel, triggers=[source])
    item = kernel.affect.propose(current, proposal(source, **values))
    return current, source, item


def finish(kernel, current, *, reply=False):
    delivery = (
        kernel.outbox.enqueue(
            "reply:" + current, "private:alice", {"text": "收到"}, activity_id=current
        )
        if reply
        else None
    )
    row = kernel.activities.get(current)
    kernel.activities.checkpoint(
        current,
        row["version"],
        {
            "agent": {
                "result": {
                    "text": "收到" if reply else "",
                    "delivery_id": delivery["id"] if delivery else None,
                }
            }
        },
    )
    kernel.activities.transition(current, "completed")
    kernel.affect.commit(current)
    return delivery


def manual(kernel, **values):
    return kernel.affect.adjust(
        AffectAdjustment(
            expected_revision=kernel.affect.inspect()["edit_revision"],
            valence=20,
            tension=30,
            curiosity=70,
            reason="管理员提供的测试基准",
            **values,
        )
    )


def test_pending_waits_for_real_delivery_and_reads_never_reapply(kernel, clock):
    current, _, _ = propose(kernel, clock)
    delivery = finish(kernel, current, reply=True)
    assert kernel.affect.inspect()["scores"]["curiosity"] == 40
    kernel.outbox.claim(delivery["id"])
    kernel.outbox.settle(delivery["id"], "sent", receipt={"id": "delivered"})
    for _ in range(5):
        kernel.affect.commit(current)
        assert kernel.affect.inspect()["scores"]["curiosity"] == 44
    assert kernel.models.calls() == []


def test_no_reply_can_record_feeling_and_time_brings_it_back_to_baseline(kernel, clock):
    current, _, _ = propose(kernel, clock)
    finish(kernel, current)
    before = kernel.db.rows("SELECT * FROM affect_changes")
    clock.advance(seconds=4 * 3600)
    assert kernel.affect.inspect()["scores"]["curiosity"] == 42
    clock.advance(seconds=20 * 3600)
    assert kernel.affect.inspect()["scores"]["curiosity"] == 40
    assert kernel.db.rows("SELECT * FROM affect_changes") == before
    assert kernel.outbox.list() == []


def test_private_feelings_and_manual_baselines_have_scoped_context_and_forgetting(kernel, clock):
    current, source, _ = propose(kernel, clock)
    finish(kernel, current)
    public = activity(kernel, "group:friends")
    own = activity(kernel)
    assert kernel.affect.context(public)["scores"]["curiosity"] == 40
    assert kernel.memory.references(public) == []
    assert kernel.affect.context(own)["scores"]["curiosity"] == 44
    assert kernel.memory.references(own)
    record = kernel.affect.inspect()["history"][0]
    kernel.memory.forget(record["memory_id"], record["memory_revision"])
    with pytest.raises(ContextInvalidated):
        kernel.assert_context(own)
    assert kernel.affect.inspect()["scores"]["curiosity"] == 40
    manual(kernel, scope=["private:alice"])
    assert kernel.affect.inspect("group:friends")["scores"]["curiosity"] == 40
    assert kernel.affect.inspect("private:alice")["scores"]["curiosity"] == 70


def test_duplicate_root_and_source_cannot_farm_state_even_after_daily_reset(kernel, clock):
    current, source, item = propose(kernel, clock)
    assert kernel.affect.propose(current, proposal(source))["id"] == item["id"]
    finish(kernel, current)
    clock.advance(seconds=86400)
    replay = activity(kernel, triggers=[source])
    with pytest.raises(Conflict, match="来源已经"):
        kernel.affect.propose(replay, proposal(source))


def test_daily_absolute_change_cap_and_zero_effects_cannot_be_replayed(kernel, clock):
    setting(kernel, "affect", daily_change_limit=5)
    for _ in range(3):
        current, _, _ = propose(kernel, clock)
        finish(kernel, current)
    assert kernel.affect.inspect()["scores"]["curiosity"] == 45
    assert [r["curiosity"] for r in kernel.db.rows("SELECT * FROM affect_changes")] == [4, 1, 0]
    assert len(kernel.affect.inspect()["evidence"]) == 2


@pytest.mark.parametrize(
    "ref",
    [
        "memory:invented",
        "activity:invented",
        "delivery:invented",
        "tool:invented",
        "event:invented",
    ],
)
def test_only_actual_assigned_inputs_or_tool_observations_are_accepted(kernel, ref):
    current = activity(kernel)
    with pytest.raises(Conflict):
        kernel.affect.propose(
            current, AffectProposal(signal="encouraged", reason="没有真实来源", source_refs=[ref])
        )
    assert kernel.db.rows("SELECT * FROM affect_changes") == []


def test_manual_revision_discards_stale_proposal_and_conflict_preserves_current_state(
    kernel, clock
):
    current, _, _ = propose(kernel, clock)
    manual(kernel, scope=["private:alice"])
    finish(kernel, current)
    assert kernel.affect.inspect()["scores"]["curiosity"] == 70
    assert kernel.affect.inspect()["history"][-1]["status"] == "discarded"
    with pytest.raises(Conflict):
        kernel.affect.adjust(
            AffectAdjustment(
                expected_revision=1, valence=0, tension=0, curiosity=0, reason="旧页面"
            )
        )


def test_later_private_baseline_cannot_erase_public_baseline(kernel):
    manual(kernel, scope=["*"])
    kernel.affect.adjust(
        AffectAdjustment(
            expected_revision=2,
            valence=-20,
            tension=80,
            curiosity=10,
            reason="私下的校准",
            scope=["private:alice"],
        )
    )
    assert kernel.affect.inspect("group:friends")["scores"]["curiosity"] == 70
    assert kernel.affect.inspect("private:alice")["scores"]["curiosity"] == 10


def test_short_manual_override_expiry_does_not_resurrect_older_baseline(kernel, clock):
    manual(kernel)
    setting(kernel, "affect", duration_hours=1)
    kernel.affect.adjust(
        AffectAdjustment(expected_revision=2, valence=0, tension=0, curiosity=10, reason="临时校准")
    )
    clock.advance(seconds=7200)
    assert kernel.affect.inspect()["scores"]["curiosity"] == 40


def test_clock_rollback_cannot_strengthen_a_previously_accounted_feeling(
    kernel, clock, monkeypatch
):
    current, _, _ = propose(kernel, clock)
    finish(kernel, current)
    clock.advance(seconds=4 * 3600)
    kernel.body.sync()
    assert kernel.affect.inspect()["scores"]["curiosity"] == 42
    earlier = clock.now() - timedelta(hours=2)
    monkeypatch.setattr(clock, "now", lambda: earlier)
    assert kernel.affect.inspect()["scores"]["curiosity"] == 42


async def test_successful_tool_observation_can_drive_curiosity_but_another_activity_cannot(kernel):
    from mkbot.domain.models import StrictModel
    from mkbot.plugins.contracts import Manifest, Plugin, Tool, ToolResult

    class Arguments(StrictModel):
        pass

    async def read(context, arguments):
        return ToolResult(data={"text": "一段新资料"})

    kernel.plugins.register(
        Plugin(
            Manifest(id="reading", name="阅读", version="1", description="本地观察"),
            (Tool("read", "阅读", Arguments, read, evidence_kind="observation"),),
        )
    )
    current = activity(kernel)
    await kernel.plugins.execute(
        current, "reading", ToolCall(id="read", name="reading__read", arguments={})
    )
    ref = "tool:" + kernel.db.rows("SELECT id FROM tool_calls")[0]["id"]
    change = AffectProposal(signal="intrigued", reason="对真实资料产生兴趣", source_refs=[ref])
    other = activity(kernel)
    with pytest.raises(Conflict):
        kernel.affect.propose(other, change)
    kernel.affect.propose(current, change)
    finish(kernel, current)
    assert kernel.affect.inspect()["scores"]["curiosity"] == 44


def test_memory_correction_removes_old_scoring_contribution(kernel, clock):
    current, _, _ = propose(kernel, clock)
    finish(kernel, current)
    record = kernel.affect.inspect()["history"][0]
    kernel.memory.revise(
        record["memory_id"],
        MemoryEdit(expected_revision=record["memory_revision"], content="修正为历史陈述"),
    )
    assert kernel.affect.inspect()["scores"]["curiosity"] == 40


def test_sleep_pause_and_disabled_updates_do_not_commit_or_start_extra_work(kernel, clock):
    current, _, _ = propose(kernel, clock)
    kernel.lifecycle.pause(True)
    finish(kernel, current)
    assert kernel.affect.inspect()["scores"]["curiosity"] == 40
    kernel.lifecycle.pause(False)
    wake = clock.now() + timedelta(hours=1)
    kernel.lifecycle.request_sleep(SleepRequest(earliest_wake_at=wake, latest_wake_at=wake))
    kernel.affect.reconcile()
    assert kernel.affect.inspect()["scores"]["curiosity"] == 40
    with pytest.raises(AdmissionDenied):
        kernel.affect.context(current)
    assert kernel.models.calls() == []
    clock.advance(seconds=3600)
    kernel.lifecycle.tick()
    kernel.lifecycle.finish_waking()
    setting(kernel, "affect", automatic_updates=False)
    kernel.affect.reconcile()
    assert kernel.affect.inspect()["history"][0]["status"] == "discarded"


async def test_main_loop_tool_and_next_request_include_scoped_guidance(kernel, clock):
    source = event(kernel, clock)
    provider = ScriptedProvider(
        ModelReply(
            tool_calls=[
                ToolCall(
                    id="feeling", name="affect__reflect", arguments=proposal(source).model_dump()
                )
            ],
            usage=Usage(input_tokens=10, output_tokens=5),
        ),
        answer(""),
        answer("新的回应"),
    )
    configured(kernel, provider)
    current = activity(kernel, triggers=[source])
    assert (await kernel.agent.run(current))["status"] == "completed"
    assert kernel.affect.inspect()["scores"]["curiosity"] == 44
    following = activity(kernel)
    await kernel.agent.run(following)
    runtime = next(
        json.loads(m.content.split("\n", 1)[1])
        for m in provider.requests[-1].messages
        if m.content.startswith("运行状态资料：")
    )
    assert runtime["affect"]["scores"]["curiosity"] == 44
    assert any("明确求助" in text or "先判断" in text for text in runtime["affect"]["guidance"])
    assert len(provider.requests) == 3


def test_restart_preserves_decay_and_v11_migration_starts_without_invented_history(tmp_path, clock):
    directory = tmp_path / "affect"
    first = Kernel(directory, clock)
    manual(first)
    first.close()
    clock.advance(seconds=4 * 3600)
    recovered = Kernel(directory, clock)
    assert recovered.affect.inspect()["scores"]["curiosity"] == 55
    recovered.close()
    with sqlite3.connect(directory / "mkbot.sqlite3") as db:
        restore_v13_plan_schema(db)
        for table in ("affect_triggers", "affect_changes", "affect_state"):
            db.execute("DROP TABLE " + table)
        for table in ("memory_reviews", "memory_comparisons"):
            db.execute("DROP TABLE " + table)
        db.execute("DROP INDEX memory_derivations_child")
        db.execute("ALTER TABLE memory_derivations DROP COLUMN kind")
        db.execute("PRAGMA user_version=11")
    upgraded = Kernel(directory, clock)
    try:
        assert upgraded.db.rows("PRAGMA user_version")[0]["user_version"] == SCHEMA_VERSION
        assert upgraded.affect.inspect()["history"] == []
        assert upgraded.affect.inspect()["scores"]["curiosity"] == 40
    finally:
        upgraded.close()
