import json
import sqlite3
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from conftest import restore_v13_plan_schema
from pydantic import ValidationError
from test_model_gateway import MESSAGES, ScriptedProvider, answer, configured
from test_scheduler import setting

from mkbot.channels.internal import ChatMessage
from mkbot.character.body import AwakeOverride, BodyAdjustment
from mkbot.character.rhythm import BodySettings, local_instant, windows
from mkbot.domain.errors import AdmissionDenied, Conflict
from mkbot.domain.models import (
    ActivityRequest,
    InboundEvent,
    ReviewDecision,
    SleepRequest,
    StrictModel,
)
from mkbot.models.contracts import ModelReply, ProviderError, ToolCall, Usage
from mkbot.plugins.contracts import Manifest, Plugin, Tool, ToolResult
from mkbot.runtime.clock import timestamp
from mkbot.runtime.kernel import Kernel
from mkbot.storage.database import SCHEMA_VERSION


def adjust(kernel, energy=80, social_load=0, reason="本地状态测试"):
    return kernel.body.adjust(
        BodyAdjustment(
            expected_revision=kernel.body.inspect()["edit_revision"],
            energy=energy,
            social_load=social_load,
            reason=reason,
        )
    )


def test_body_reading_is_pure_and_time_projection_does_not_accumulate_twice(kernel, clock):
    clock.advance(seconds=3600)
    before = kernel.db.connection.total_changes
    for _ in range(10):
        view = kernel.body.inspect()
        assert view["state"]["energy"] == 77
        assert view["state"]["social_load"] == 0
    assert kernel.db.connection.total_changes == before
    kernel.body.sync()
    assert kernel.body.inspect()["state"]["energy"] == 77
    assert kernel.db.rows("SELECT * FROM model_calls") == []


def test_sleep_recovers_energy_and_pause_is_not_sleep(kernel, clock):
    adjust(kernel, energy=30, social_load=50)
    wake = clock.now() + timedelta(hours=2)
    kernel.lifecycle.request_sleep(SleepRequest(earliest_wake_at=wake, latest_wake_at=wake))
    kernel.lifecycle.pause(True)
    clock.advance(seconds=3600)
    view = kernel.body.inspect()
    assert view["state"]["energy"] == 42 and view["state"]["social_load"] == 38
    assert kernel.lifecycle.state()["paused"]
    kernel.lifecycle.pause(False)
    kernel.lifecycle.wake()
    kernel.lifecycle.finish_waking()
    kernel.body.sync()
    kernel.lifecycle.pause(True)
    clock.advance(seconds=3600)
    assert kernel.body.inspect()["state"]["energy"] == 39
    assert kernel.lifecycle.state()["phase"] == "awake"


def test_configuration_changes_apply_from_their_recorded_time(kernel, clock):
    clock.advance(seconds=3600)
    setting(kernel, "body", awake_energy_per_hour=6)
    clock.advance(seconds=3600)
    assert kernel.body.inspect()["state"]["energy"] == 71
    setting(kernel, "body", enabled=False)
    clock.advance(seconds=3600)
    assert kernel.body.inspect()["state"]["energy"] == 71
    setting(kernel, "body", enabled=True)
    clock.advance(seconds=3600)
    assert kernel.body.inspect()["state"]["energy"] == 65


def test_manual_adjustment_revision_is_not_changed_by_time_advancement(kernel, clock):
    version = kernel.body.inspect()["edit_revision"]
    clock.advance(seconds=100)
    kernel.body.sync()
    kernel.body.adjust(
        BodyAdjustment(expected_revision=version, energy=40, social_load=20, reason="人工设置")
    )
    with pytest.raises(Conflict):
        kernel.body.adjust(
            BodyAdjustment(expected_revision=version, energy=80, social_load=0, reason="旧版本")
        )


@pytest.mark.parametrize(
    "changes",
    [
        {"timezone": "Invalid/Nowhere"},
        {"sleep_time": "25:00"},
        {"sleep_time": "08:00", "wake_time": "08:00"},
        {"sleep_time": "09:00", "wake_time": "08:30", "wake_window_minutes": 60},
        {"fatigue_sleep_enabled": True, "nap_minutes": 10, "minimum_sleep_minutes": 30},
    ],
)
def test_invalid_rhythm_configuration_is_rejected(changes):
    with pytest.raises(ValidationError):
        BodySettings(**changes)


def test_zone_conversion_handles_repeated_and_skipped_local_times():
    zone = ZoneInfo("America/New_York")
    early = local_instant(date(2026, 11, 1), "01:30", zone, later=False)
    late = local_instant(date(2026, 11, 1), "01:30", zone, later=True)
    assert late - early == timedelta(hours=1)
    shifted = local_instant(date(2026, 3, 8), "02:30", zone, later=True)
    assert shifted.astimezone(zone).strftime("%H:%M") == "03:00"
    future = windows(datetime(2026, 11, 1, tzinfo=UTC), BodySettings(timezone="America/New_York"))
    assert all(item["latest"] - item["earliest"] == timedelta(minutes=30) for item in future)


async def test_circadian_clock_runs_without_model_scheduler_and_preserves_saved_wake(kernel, clock):
    setting(
        kernel,
        "body",
        circadian_enabled=True,
        sleep_time="09:01",
        wake_time="10:00",
        wake_window_minutes=5,
    )
    assert not kernel.scheduler.settings().enabled
    assert kernel.scheduler.next_at() == timestamp(clock.now() + timedelta(minutes=1))
    clock.advance(seconds=60)
    assert (await kernel.scheduler.step())["status"] == "waiting"
    state = kernel.lifecycle.state()
    assert state["phase"] == "sleeping"
    assert state["sleep_plan"]["timezone"] == "Asia/Shanghai"
    wake = state["wake_at"]
    setting(kernel, "body", wake_time="11:00")
    await kernel.scheduler.step()
    assert kernel.lifecycle.state()["wake_at"] == wake
    assert kernel.db.rows("SELECT * FROM model_calls") == []


async def test_new_messages_during_sleep_do_not_wake_or_start_cognition(kernel, clock):
    setting(kernel, "body", circadian_enabled=True, sleep_time="08:59", wake_time="10:00")
    await kernel.scheduler.step()
    selected = kernel.lifecycle.state()["wake_at"]
    conversation = kernel.chat.create("睡眠收件")
    kernel.chat.send(conversation["id"], ChatMessage(request_id="sleep", text="醒着吗？"))
    for _ in range(3):
        clock.advance(seconds=20)
        await kernel.scheduler.step()
    assert kernel.lifecycle.state()["wake_at"] == selected
    assert kernel.db.rows("SELECT * FROM model_calls") == []
    assert kernel.db.rows("SELECT * FROM memory_consolidation_jobs") == []
    assert kernel.outbox.list() == []


async def test_recent_conversation_has_quiet_time_but_arrivals_cannot_postpone_forever(
    kernel, clock
):
    setting(
        kernel,
        "body",
        circadian_enabled=True,
        sleep_time="09:00",
        wake_time="10:00",
        maximum_delay_minutes=3,
        chat_quiet_seconds=120,
    )
    conversation = kernel.chat.create("睡前留言")
    # 模拟外部原始接收，只测试收尾判定，不派发该会话。
    for index in range(4):
        kernel.inbox.receive(
            InboundEvent(
                source="internal",
                external_id=str(index),
                conversation_id=conversation["id"],
                sender_id="user",
                text="新的留言",
                occurred_at=clock.now(),
            )
        )
        if index < 3:
            assert not kernel.body.tick()
            clock.advance(seconds=60)
    assert kernel.body.tick()
    assert kernel.lifecycle.state()["phase"] == "sleeping"


async def test_unknown_work_blocks_sleep_and_keeps_failure_distinct(kernel):
    setting(kernel, "body", circadian_enabled=True, sleep_time="08:59", wake_time="10:00")
    work = kernel.lifecycle.start_work("tool")
    kernel.lifecycle.finish_work(work, "unknown")
    await kernel.scheduler.step()
    state = kernel.lifecycle.state()
    assert state["phase"] == "winding_down" and state["health"] == "degraded"
    assert kernel.scheduler.next_at() is None
    kernel.lifecycle.finish_work(work, "failed", detail="已核对结束")
    assert kernel.lifecycle.state()["phase"] == "sleeping"


async def test_too_short_remaining_auto_sleep_window_is_skipped_after_work_finishes(kernel, clock):
    setting(
        kernel,
        "body",
        circadian_enabled=True,
        sleep_time="08:59",
        wake_time="10:00",
        wake_window_minutes=0,
    )
    work = kernel.lifecycle.start_work("tool")
    await kernel.scheduler.step()
    assert kernel.lifecycle.state()["phase"] == "winding_down"
    clock.advance(seconds=45 * 60)
    kernel.lifecycle.finish_work(work, "succeeded")
    assert kernel.lifecycle.state()["phase"] == "awake"
    await kernel.scheduler.step()
    assert kernel.lifecycle.state()["phase"] == "awake"
    assert datetime.fromisoformat(kernel.scheduler.next_at()) > clock.now() + timedelta(hours=20)


async def test_manual_exact_alarm_is_not_delayed_to_the_rhythm_window(kernel, clock):
    setting(kernel, "body", circadian_enabled=True, sleep_time="08:59", wake_time="10:00")
    exact = clock.now() + timedelta(minutes=5)
    kernel.lifecycle.request_sleep(SleepRequest(earliest_wake_at=exact, latest_wake_at=exact))
    clock.advance(seconds=300)
    await kernel.scheduler.step()
    assert kernel.lifecycle.state()["phase"] == "awake"
    assert kernel.body.inspect()["state"]["minimum_awake_until"] > timestamp(clock.now())
    assert kernel.db.rows("SELECT * FROM model_calls") == []


async def test_keep_awake_override_wakes_and_can_rearm_the_current_window(kernel, clock):
    setting(
        kernel,
        "body",
        circadian_enabled=True,
        sleep_time="08:00",
        wake_time="12:00",
        minimum_awake_minutes=1,
    )
    await kernel.scheduler.step()
    assert kernel.lifecycle.state()["phase"] == "sleeping"
    view = kernel.body.keep_awake(
        AwakeOverride(expected_revision=kernel.body.inspect()["edit_revision"], minutes=10)
    )
    await kernel.scheduler.step()
    assert kernel.lifecycle.state()["phase"] == "awake"
    assert view["state"]["keep_awake_until"] == timestamp(clock.now() + timedelta(minutes=10))
    clock.advance(seconds=600)
    await kernel.scheduler.step()
    assert kernel.lifecycle.state()["phase"] == "sleeping"


def test_keep_awake_does_not_remove_operational_pause(kernel):
    kernel.lifecycle.pause(True)
    with pytest.raises(AdmissionDenied):
        kernel.body.keep_awake(AwakeOverride(expected_revision=1, minutes=60))
    assert kernel.lifecycle.state()["paused"]


async def test_fatigue_nap_is_bounded_by_daily_limit_and_checks_next_day(kernel, clock):
    setting(
        kernel,
        "body",
        fatigue_sleep_enabled=True,
        nap_daily_limit=1,
        minimum_awake_minutes=1,
        nap_minutes=30,
        minimum_sleep_minutes=10,
        sleep_recovery_per_hour=0,
    )
    adjust(kernel, energy=5)
    clock.advance(seconds=60)
    await kernel.scheduler.step()
    assert kernel.lifecycle.state()["phase"] == "sleeping"
    clock.advance(seconds=30 * 60)
    await kernel.scheduler.step()
    assert kernel.lifecycle.state()["phase"] == "awake"
    assert kernel.body.peek()[0]["nap_count"] == 1
    assert kernel.scheduler.next_at().startswith("2026-11-07T00:00:00")


async def test_social_load_counts_actual_reviewed_inputs_once_and_ignores_admin_review(
    kernel, clock
):
    provider = ScriptedProvider(answer("收到"))
    configured(kernel, provider)
    conversation = kernel.chat.create("社交负荷")
    kernel.chat.send(conversation["id"], ChatMessage(request_id="first", text="一起聊聊"))
    await kernel.scheduler.step()
    first = kernel.body.inspect()["state"]["social_load"]
    assert first == pytest.approx(0.8, abs=0.05)
    for _ in range(4):
        kernel.body.inspect()
        kernel.body.sync()
    assert kernel.body.inspect()["state"]["social_load"] == first
    event = kernel.inbox.receive(
        InboundEvent(
            source="test",
            external_id="manual",
            conversation_id="private:test",
            sender_id="user",
            text="管理员处理",
            occurred_at=clock.now(),
        )
    )
    kernel.inbox.resolve(
        ReviewDecision(event_ids=[event["id"]], decision="no_reply", reason="内部备注")
    )
    kernel.body.sync()
    assert kernel.body.inspect()["state"]["social_load"] == first
    clock.advance(seconds=3600)
    assert kernel.body.inspect()["state"]["social_load"] == 0


def test_admin_adjustment_reason_never_enters_model_state(kernel):
    adjust(kernel, energy=35, reason="只给管理员看的内部说明")
    assert "内部说明" not in json.dumps(kernel.body.summary(), ensure_ascii=False)
    assert "内部说明" in kernel.body.inspect()["history"][0]["detail"]


async def test_new_logical_model_decisions_get_current_time_but_existing_requests_are_reused(
    kernel, clock
):
    provider = ScriptedProvider(ProviderError("timeout"), answer("done"))
    target = configured(kernel, provider)
    original = await kernel.agent.run(target)
    assert original["status"] == "blocked"
    # 时间变化不篡改已发出请求。先核对已知的原始返回，继续复用该结果。
    from mkbot.runtime.recovery import WorkResolution

    clock.advance(seconds=86400)
    work = kernel.lifecycle.state()["work"][0]
    kernel.recovery.resolve(
        work["id"],
        WorkResolution(outcome="succeeded", detail="取得原响应", model_reply=answer("original")),
    )
    resumed = await kernel.agent.run(target)
    assert resumed["result"]["text"] == "original" and len(provider.requests) == 1
    fresh = kernel.activities.create(ActivityRequest(kind="chat", goal="新的一轮"))
    await kernel.agent.run(fresh["id"])
    status = next(
        json.loads(item.content.split("\n", 1)[1])
        for item in provider.requests[-1].messages
        if item.content.startswith("运行状态资料：")
    )
    assert status["now"] == timestamp(clock.now())
    assert status["body"]["timezone"] == "Asia/Shanghai"


async def test_background_work_yields_at_bedtime_without_running_pending_tool_calls(kernel, clock):
    calls = 0

    class Arguments(StrictModel):
        pass

    async def execute(context, arguments):
        nonlocal calls
        calls += 1
        return ToolResult(data={"done": True})

    kernel.plugins.register(
        Plugin(
            Manifest(id="probe", name="安全边界测试", version="1", description="本地执行计数"),
            (Tool("execute", "执行一步", Arguments, execute, effect="local"),),
        )
    )

    async def late_reply():
        clock.advance(seconds=120)
        return ModelReply(
            tool_calls=[ToolCall(id="one", name="probe__execute", arguments={})],
            usage=Usage(input_tokens=10, output_tokens=5),
        )

    provider = ScriptedProvider(late_reply, answer("醒来后继续"))
    target = configured(kernel, provider)
    with kernel.db.transaction() as tx:
        tx.execute("UPDATE activities SET kind='reading' WHERE id=?", (target,))
    setting(
        kernel,
        "body",
        circadian_enabled=True,
        sleep_time="09:01",
        wake_time="10:00",
        maximum_delay_minutes=0,
    )
    result = await kernel.agent.run(target)
    assert result["yielded"] == "rest" and result["status"] == "paused"
    kernel.body.tick()
    assert kernel.lifecycle.state()["phase"] == "sleeping"
    assert len(provider.requests) == 1 and calls == 0
    wake = datetime.fromisoformat(kernel.lifecycle.state()["wake_at"])
    clock.advance(seconds=(wake - clock.now()).total_seconds())
    kernel.lifecycle.tick()
    kernel.lifecycle.finish_waking()
    kernel.body.sync()
    assert (await kernel.agent.run(target))["status"] == "completed"
    assert calls == 1 and len(provider.requests) == 2
    state = next(
        json.loads(message.content.split("\n", 1)[1])
        for message in provider.requests[-1].messages
        if message.content.startswith("运行状态资料：")
    )
    assert state["now"] == timestamp(clock.now())


async def test_recorded_model_effort_is_counted_once(kernel):
    target = configured(kernel, ScriptedProvider(answer()))
    await kernel.models.call(target, "known", "planner", MESSAGES)
    with kernel.db.transaction() as tx:
        tx.execute("UPDATE model_calls SET elapsed_ms=120000 WHERE activity_id=?", (target,))
    assert kernel.body.inspect()["state"]["energy"] == pytest.approx(79.4)
    for _ in range(3):
        kernel.body.sync()
        assert kernel.body.inspect()["state"]["energy"] == pytest.approx(79.4)
    assert len(kernel.db.rows("SELECT * FROM body_effects WHERE kind='model'")) == 1


def test_sleep_and_selected_wake_survive_restart(tmp_path, clock):
    directory = tmp_path / "body-restart"
    first = Kernel(directory, clock)
    setting(first, "body", circadian_enabled=True, sleep_time="08:59", wake_time="10:00")
    first.body.tick()
    selected = first.lifecycle.state()["wake_at"]
    first.close()
    clock.advance(seconds=600)
    recovered = Kernel(directory, clock)
    try:
        assert recovered.lifecycle.state()["wake_at"] == selected
        assert recovered.body.inspect()["state"]["energy"] == 82
        assert recovered.models.calls() == []
    finally:
        recovered.close()


def test_v10_upgrade_initializes_without_replaying_past_effects(tmp_path, clock):
    directory = tmp_path / "legacy-body"
    first = Kernel(directory, clock)
    before = first.config.get("persona")
    path = first.db.path
    first.close()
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
        connection.execute("DELETE FROM config_revisions WHERE name='body'")
        connection.execute("PRAGMA user_version=10")
    clock.advance(seconds=86400)
    recovered = Kernel(directory, clock)
    try:
        assert recovered.db.rows("PRAGMA user_version")[0]["user_version"] == SCHEMA_VERSION
        assert recovered.config.get("persona") == before
        assert recovered.body.inspect()["state"]["energy"] == 80
        assert recovered.body.inspect()["history"] == []
    finally:
        recovered.close()


def test_clock_rollback_does_not_repeat_effects_and_can_be_rebased_by_admin(
    kernel, clock, monkeypatch
):
    initial = clock.now()
    clock.advance(seconds=3600)
    kernel.body.sync()
    monkeypatch.setattr(clock, "now", lambda: initial)
    assert kernel.body.inspect()["clock_adjusted"]
    assert kernel.body.next_at() == timestamp(clock.now() + timedelta(hours=1))
    adjust(kernel, energy=77)
    assert not kernel.body.inspect()["clock_adjusted"]
    monkeypatch.setattr(clock, "now", lambda: initial + timedelta(hours=1))
    assert kernel.body.inspect()["state"]["energy"] == 74


async def test_equal_minimum_nap_duration_tolerates_local_processing_delay(
    kernel, clock, monkeypatch
):
    setting(
        kernel,
        "body",
        fatigue_sleep_enabled=True,
        nap_minutes=30,
        minimum_sleep_minutes=30,
        minimum_awake_minutes=1,
    )
    adjust(kernel, energy=10)
    clock.advance(seconds=60)
    original = kernel.lifecycle.request_sleep_in

    def slightly_late(tx, request, **kwargs):
        clock.advance(seconds=0.1)
        return original(tx, request, **kwargs)

    monkeypatch.setattr(kernel.lifecycle, "request_sleep_in", slightly_late)
    assert kernel.body.tick()
    assert kernel.lifecycle.state()["phase"] == "sleeping"


async def test_low_energy_slows_autonomy_without_blocking_explicit_chat(kernel, clock):
    provider = ScriptedProvider(answer(""), answer("前台仍可处理"))
    setup_activity = configured(kernel, provider)
    kernel.activities.transition(setup_activity, "completed")
    setting(kernel, "scheduler", enabled=True, idle_interval_seconds=60)
    setting(
        kernel, "body", awake_energy_per_hour=0, model_energy_per_minute=0, idle_slowdown_factor=2
    )
    clock.advance(seconds=1800)
    adjust(kernel, energy=10, social_load=90)
    result = await kernel.scheduler.step()
    assert result["result"]["status"] == "completed"
    assert "优先考虑" in kernel.activities.get(result["activity_id"])["goal"]
    next_idle = kernel.db.rows("SELECT next_idle_at FROM scheduler_state")[0]["next_idle_at"]
    assert next_idle == timestamp(clock.now() + timedelta(seconds=120))
    conversation = kernel.chat.create("低精力前台")
    kernel.chat.send(conversation["id"], ChatMessage(request_id="front", text="可以帮忙吗？"))
    clock.advance(seconds=2)
    assert (await kernel.scheduler.step())["result"]["status"] == "completed"
    assert kernel.chat.snapshot(conversation["id"])["messages"][-1]["text"] == "前台仍可处理"


async def test_operational_pause_holds_automatic_rhythm_without_changing_phase(kernel):
    setting(kernel, "body", circadian_enabled=True, sleep_time="08:59", wake_time="10:00")
    kernel.lifecycle.pause(True)
    assert not kernel.body.tick()
    assert kernel.scheduler.next_at() is None
    assert kernel.lifecycle.state()["phase"] == "awake"
    kernel.lifecycle.pause(False)
    await kernel.scheduler.step()
    assert kernel.lifecycle.state()["phase"] == "sleeping"
