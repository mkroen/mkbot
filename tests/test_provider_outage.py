import asyncio
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from test_model_gateway import MESSAGES, PRICES, ScriptedProvider, answer, configured
from test_scheduler import choice, enable, receive, setting
from test_scheduler_pressure import put

from mkbot.accounting.renewal_contracts import UsageConfirmation
from mkbot.api.app import create_app
from mkbot.domain.errors import Conflict
from mkbot.domain.models import ActivityRequest, SleepRequest
from mkbot.models.contracts import GatewaySettings, ModelUnavailable, ProviderError, Usage
from mkbot.runtime.kernel import Kernel


class Peer:
    def __init__(self, *, known=True, error="unavailable"):
        self.known, self.error = known, error
        self.ready = False
        self.requests = []

    async def complete(self, request):
        self.requests.append(request)
        if not self.ready:
            usage = Usage(input_tokens=0, output_tokens=0) if self.known else None
            raise ProviderError(self.error, usage=usage)
        return choice("reply", text="服务恢复后收到这批留言")


def configure(k, primary, backup, **settings):
    enable(k, primary, debounce_seconds=0, conversation_cooldown_seconds=0)
    k.models.register("backup", backup)
    routes = [
        {"provider": name, "model": "scripted", "prices": PRICES} for name in ("primary", "backup")
    ]
    setting(k, "models", roles={"planner": routes}, **settings)


def count(k, table):
    return k.db.rows(f"SELECT count(*) AS n FROM {table}")[0]["n"]


@pytest.mark.parametrize("known", [True, False])
async def test_two_hour_outage_bounds_chat_jobs_and_recovers_on_real_demand(
    tmp_path, clock, known, request
):
    path = tmp_path / "outage"
    primary, backup = Peer(known=known), Peer(known=known)
    k = Kernel(path, clock)
    try:
        configure(k, primary, backup)
        for minute in range(120):
            if minute == 60:
                k.close()
                k = Kernel(path, clock)
                k.models.register("primary", primary)
                k.models.register("backup", backup)
            with k.db.transaction() as tx:
                for room in range(6):
                    put(
                        k,
                        tx,
                        f"group:{room}",
                        f"本机留言 {minute}",
                        "reader",
                        addressed=minute % 15 == 0,
                    )
            for _ in range(3):
                await k.scheduler.step()
                clock.advance(seconds=20)
        assert count(k, "inbox") == 720 and count(k, "deliveries") == 0
        assert count(k, "scheduler_jobs") <= 22
        calls = len(primary.requests) + len(backup.requests)
        assert 6 < calls <= 22
        request.node.user_properties.extend(
            [("jobs_at_two_hours", count(k, "scheduler_jobs")), ("attempts_at_two_hours", calls)]
        )
        assert k.db.rows("SELECT max(attempt) AS n FROM model_calls")[0]["n"] <= 3
        assert k.db.rows("SELECT count(*) AS n FROM inbox WHERE status='pending'")[0]["n"] == 720
        if not known:
            assert any(
                r["reserved"] > 0 for r in k.budgets.usage() if r["scope"].startswith("day:")
            )
        backup.ready = True
        for minutes in range(150):
            await k.scheduler.step()
            if count(k, "deliveries"):
                request.node.user_properties.append(("minutes_until_reply", minutes))
                break
            clock.advance(seconds=60)
        assert count(k, "deliveries") == 1
        assert count(k, "inbox") == 720
        sent = k.db.rows("SELECT activity_id FROM deliveries")[0]["activity_id"]
        k.scheduler.finish(sent)
        assert count(k, "deliveries") == 1
        assert k.db.rows("SELECT count(*) AS n FROM inbox WHERE decision='reply'")[0]["n"] > 0
    finally:
        k.close()


async def test_only_one_half_open_request_even_with_spare_model_slots(kernel, clock):
    k = kernel
    started, release = asyncio.Event(), asyncio.Event()

    async def slow():
        started.set()
        await release.wait()
        return answer()

    p = ScriptedProvider(ProviderError("unavailable"), slow, answer())
    actor = configured(k, p, circuit_threshold=1, circuit_probe_limit=1, max_concurrency=8)
    with pytest.raises(ModelUnavailable):
        await k.models.call(actor, "initial", "planner", MESSAGES)
    other = k.activities.create(ActivityRequest(kind="chat", goal="独立请求"))["id"]
    k.activities.claim(other)
    clock.advance(seconds=60)
    probe = asyncio.create_task(k.models.call(actor, "initial", "planner", MESSAGES))
    await asyncio.wait_for(started.wait(), 2)
    try:
        with pytest.raises(ModelUnavailable) as stopped:
            await k.models.call(other, "independent", "planner", MESSAGES)
        assert stopped.value.wait_for_routes and stopped.value.retry_at is None
        assert len(p.requests) == 2
        state = k.scheduler.state()["model_availability"]["providers"][0]
        assert state["status"] == "probing" and state["probes"] == 1
        assert datetime.fromisoformat(state["open_until"]) >= clock.now() + timedelta(seconds=120)
        settings = GatewaySettings.model_validate(k.config.get("models")["content"])
        with pytest.raises(Conflict):
            k.models.circuits.allow_one("primary", state["incident"], state["probes"], settings)
    finally:
        release.set()
        await probe
    assert k.scheduler.state()["model_availability"]["providers"][0]["status"] == "ready"
    await k.models.call(other, "independent", "planner", MESSAGES)
    assert len(p.requests) == 3


async def test_zero_daily_limit_keeps_one_reviewable_job_while_new_groups_arrive(kernel, clock):
    k = kernel
    p = Peer()
    enable(k, p, debounce_seconds=0)
    setting(k, "models", daily_limit_micro_usd=0)
    receive(k, "第一个请求", "group:0", conversation_kind="group")
    actor = (await k.scheduler.step())["activity_id"]
    for i in range(1, 65):
        receive(k, "新的来信", f"group:{i}", conversation_kind="group")
        clock.advance(seconds=2)
        await k.scheduler.step()
    assert count(k, "inbox") == 65 and count(k, "scheduler_jobs") == 1
    assert k.scheduler.jobs()[0]["status"] == "held" and not p.requests
    assert k.scheduler.state()["model_availability"]["held_at_zero_budget"] == 1
    setting(k, "models", daily_limit_micro_usd=1_000_000)
    p.ready = True
    k.scheduler.resume(actor)
    assert (await k.scheduler.step())["activity_id"] == actor
    assert len(p.requests) == 1


async def test_expired_leased_batch_is_not_sent_when_service_recovers(kernel, clock):
    k = kernel
    p = Peer()
    enable(k, p, debounce_seconds=0, max_message_age_hours=1)
    setting(k, "models", circuit_threshold=1)
    event = receive(k, "有时效的请求")
    actor = (await k.scheduler.step())["activity_id"]
    assert k.scheduler.jobs()[0]["model_wait"] == "routes"
    clock.advance(seconds=7200)
    p.ready = True
    await k.scheduler.step()
    assert (
        k.db.rows("SELECT decision FROM inbox WHERE event_id=?", (event,))[0]["decision"]
        == "expired"
    )
    assert (
        k.scheduler.jobs()[0]["status"] == "held" and k.scheduler.jobs()[0]["activity_id"] == actor
    )
    assert len(p.requests) == 1 and count(k, "deliveries") == 0


def test_exhausted_circuit_waits_for_one_reviewed_allowance_across_restart(
    tmp_path, clock, monkeypatch
):
    path = tmp_path / "incident"
    k = Kernel(path, clock)
    p = Peer()
    actor = configured(k, p, circuit_threshold=1, circuit_probe_limit=1)
    with pytest.raises(ModelUnavailable):
        asyncio.run(k.models.call(actor, "first", "planner", MESSAGES))
    clock.advance(seconds=60)
    with pytest.raises(ModelUnavailable):
        asyncio.run(k.models.call(actor, "first", "planner", MESSAGES))
    k.activities.transition(actor, "paused")
    k.close()

    async def manual_ticks(self):
        pass

    monkeypatch.setattr(Kernel, "run_timers", manual_ticks)
    with TestClient(create_app(path, "local-test-outage-admin", clock=clock)) as client:
        k = client.app.state.kernel
        k.models.register("primary", p)
        setting(k, "scheduler", enabled=True, autonomous_enabled=False, debounce_seconds=0)
        for i in range(48):
            receive(k, "独立来信", f"group:{i}", conversation_kind="group")
            clock.advance(seconds=600)
            asyncio.run(k.scheduler.step())
        assert count(k, "scheduler_jobs") == 0 and count(k, "inbox") == 48 and len(p.requests) == 2
        headers = {"Authorization": "Bearer local-test-outage-admin"}
        state = client.get("/api/scheduler", headers=headers).json()["model_availability"]
        (row,) = state["providers"]
        assert row["status"] == "exhausted" and state["intake_at"] is None
        cmd = {
            "provider": "primary",
            "incident": row["incident"],
            "probes": 1,
            "revision": state["revision"],
        }
        route = "/api/model-circuits/allow-one"
        assert client.post(route, json=cmd).status_code == 401
        assert (
            client.post(route, json=cmd | {"incident": "old"}, headers=headers).status_code == 409
        )
        for _ in range(2):
            allowed = client.post(route, json=cmd, headers=headers)
            assert allowed.status_code == 200 and allowed.json()["providers"][0]["limit"] == 2
        assert len(p.requests) == 2 and count(k, "deliveries") == 0
        # 一次授权只供下一次真实来信使用。清醒但没有调度机会时不会发请求。
        wake = clock.now() + timedelta(hours=1)
        k.lifecycle.request_sleep(SleepRequest(earliest_wake_at=wake, latest_wake_at=wake))
        for _ in range(6):
            clock.advance(seconds=60)
            asyncio.run(k.scheduler.step())
        assert len(p.requests) == 2
        p.ready = True
        clock.advance(seconds=3600)
        asyncio.run(k.scheduler.step())
        assert len(p.requests) == 3 and count(k, "deliveries") == 1
        assert client.post(route, json=cmd, headers=headers).status_code == 409
        assert len(k.db.rows("SELECT * FROM audit WHERE event_type='model.probe_allowed'")) == 1


@pytest.mark.parametrize("release", ["usage", "new_day"])
async def test_daily_shortfall_merges_future_messages_and_retries_original_job(
    tmp_path, clock, release
):
    path = tmp_path / "reservations"
    k = Kernel(path, clock)
    p = Peer(known=False)
    try:
        actor = configured(k, p)
        with pytest.raises(ModelUnavailable):
            await k.models.call(actor, "missing-usage", "planner", MESSAGES)
        existing = k.models.calls()[0]
        held = next(r for r in k.budgets.usage() if r["scope"].startswith("day:"))["reserved"]
        # Put the confirmed unknown charge immediately below the amount needed for this chat.
        setting(k, "models", daily_limit_micro_usd=1)
        setting(
            k,
            "scheduler",
            enabled=True,
            autonomous_enabled=False,
            debounce_seconds=0,
            conversation_cooldown_seconds=0,
        )
        receive(k)
        first = (await k.scheduler.step())["activity_id"]
        blocked = k.db.rows(
            "SELECT requested FROM root_budget_blocks WHERE activity_id=?", (first,)
        )[0]["requested"]
        setting(k, "models", daily_limit_micro_usd=int(blocked + held // 2))
        k.close()
        k = Kernel(path, clock)
        k.models.register("primary", p)
        p.ready = True
        for i in range(18):
            receive(k, f"后续留言 {i}")
            clock.advance(seconds=3)
            await k.scheduler.step()
        assert len(p.requests) == 1 and count(k, "scheduler_jobs") == 1
        assert k.scheduler.state()["model_availability"]["waiting_for_day_budget"] == 1
        if release == "usage":
            k.root_budgets.confirm_usage(
                existing["id"],
                UsageConfirmation(
                    request_id="usage-check",
                    reason="已核对本机回执",
                    usage=Usage(input_tokens=0, output_tokens=0),
                ),
            )
        else:
            clock.advance(seconds=86400)
        result = await k.scheduler.step()
        assert result["activity_id"] == first and result["result"]["status"] == "completed", result
        assert len(p.requests) == 2 and count(k, "deliveries") == 1
        if release == "new_day":
            assert any(
                r["reserved"] == held for r in k.budgets.usage() if r["scope"].startswith("day:")
            )
    finally:
        k.close()
