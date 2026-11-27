import asyncio
import subprocess
import sys
from contextlib import closing
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from test_conversation_history import message
from test_internal_chat import model
from test_memory_fusion import sections
from test_model_gateway import ScriptedProvider, answer
from test_scheduler import choice, enable, setting
from test_scheduler_pressure import put
from test_semantic_memory import FERRY, NOISE, QUERY, SECRET, configure_vectors, note
from test_semantic_memory import vector_site as vector_site

from mkbot.api.app import create_app
from mkbot.domain.errors import Conflict
from mkbot.domain.models import SleepRequest
from mkbot.memory.contracts import MemoryEdit
from mkbot.models.contracts import Endpoint
from mkbot.models.embeddings import HTTPEmbeddingProvider
from mkbot.runtime.clock import timestamp
from mkbot.runtime.kernel import Kernel


def background(k, site, *audiences, **changes):
    setting(k, "scheduler", enabled=True, autonomous_enabled=False, run_plans=False)
    configure_vectors(
        k, site, background_audiences=audiences, background_interval_seconds=10, **changes
    )


def batches(k):
    return k.db.rows(
        "SELECT a.* FROM activities a JOIN memory_index_batches b "
        "ON b.activity_id=a.id ORDER BY b.rowid"
    )


async def test_idle_backfill_serves_first_paraphrase_with_original_source(
    kernel, clock, vector_site
):
    k = kernel
    chat = k.chat.create("查船期")["id"]
    original = note(k, chat, FERRY)
    texts = [FERRY] + [f"{NOISE} {i}" for i in range(8)]
    for text in texts[1:]:
        note(k, chat, text)
    note(k, "private:other", SECRET)
    seen = []

    async def reply():
        seen.extend(sections(provider.requests[-1].messages))
        return answer(FERRY)

    provider = ScriptedProvider(reply)
    model(k, provider)
    background(k, vector_site, chat, batch_size=2)
    for start in range(0, len(texts), 2):
        result = await k.scheduler.step()
        assert result["status"] == "memory_index" and result["result"]["status"] == "completed"
        assert vector_site.requests[-1]["input"] == texts[start : start + 2]
        assert (await k.scheduler.step())["status"] == "waiting"
        clock.advance(seconds=10)
    assert len(vector_site.requests) == 5
    assert k.memory_index.next_at() is None
    assert [row["origin"] for row in batches(k)] == ["maintenance"] * 5
    used = {
        row["metric"]: row["settled"]
        for row in k.budgets.usage()
        if row["scope"].startswith("maintenance-day:")
    }
    assert used == {"micro_usd": 35, "model_attempts": 5}
    assert not k.memory.search(audience=chat, query=QUERY)
    message(k, chat, QUERY)
    result = await k.scheduler.step()
    assert result["result"]["status"] == "completed", result
    assert [r["id"] for r in seen] == [original["id"]]
    assert k.memory.get(original["id"])["source_refs"] == original["source_refs"]
    assert [m["text"] for m in k.chat.snapshot(chat)["messages"] if m["role"] == "assistant"] == [
        FERRY
    ]
    assert [r["input"] for r in vector_site.requests[5:]] == [[QUERY]]
    assert not k.db.rows("SELECT * FROM memory_query_vectors")


async def test_sleeping_backlog_and_due_timer_restart_prioritize_addressed_chat(
    tmp_path, clock, vector_site
):
    directory = tmp_path / "rest"
    wake = clock.now() + timedelta(hours=7)
    with closing(Kernel(directory, clock)) as k:
        provider = ScriptedProvider(choice())
        enable(k, provider, max_batch_events=1, debounce_seconds=0)
        background(k, vector_site, "@self")
        note(k, "@self", FERRY)
        assert k.memory_index.next_at() == timestamp(clock.now())
        k.lifecycle.request_sleep(SleepRequest(earliest_wake_at=wake, latest_wake_at=wake))
        with k.db.transaction() as tx:
            for i in range(1200):
                put(k, tx, f"group:{i % 8}", "闲聊", "reader")
            addressed = put(k, tx, "group:3", "请确认预约", "asker", addressed=True)
            for i in range(6):
                put(k, tx, "group:3", f"预约附注 {i}", "asker")
        assert (await k.scheduler.step())["next_at"] == timestamp(wake)
        assert await k.memory_index.step() is None
        assert k.memory_index.next_at() is None
    clock.advance(seconds=7 * 3600 - 1)
    with closing(Kernel(directory, clock)) as k:
        k.models.register("primary", provider)
        assert (await k.scheduler.step())["next_at"] == timestamp(wake)
        assert await k.memory_index.step() is None
        for table in (
            "work",
            "model_calls",
            "reservations",
            "memory_vectors",
            "activities",
            "memory_uses",
        ):
            assert not k.db.rows(f"SELECT 1 FROM {table} LIMIT 1")
        assert not vector_site.requests and not provider.requests
        clock.advance(seconds=1)
        first = await k.scheduler.step()
        assert addressed in k.activities.get(first["activity_id"])["trigger_event_ids"]
        assert not batches(k) and not vector_site.requests
        assert len(provider.requests) == 1 and FERRY not in str(provider.requests)


async def test_outage_keeps_one_batch_and_stops_at_limit_across_restart(
    tmp_path, clock, vector_site
):
    directory = tmp_path / "outage"
    with closing(Kernel(directory, clock)) as k:
        background(
            k,
            vector_site,
            "@self",
            batch_size=1,
            max_attempts=2,
            circuit_threshold=1,
            circuit_cooldown_seconds=25,
        )
        original = note(k, "@self", FERRY)
        note(k, "@self", NOISE)
        vector_site.code = 503
        aid = (await k.scheduler.step())["activity_id"]
        assert k.activities.get(aid)["status"] == "waiting"
        assert k.memory_index.next_at() == timestamp(clock.now() + timedelta(seconds=25))
    with closing(Kernel(directory, clock)) as k:
        clock.advance(seconds=24)
        assert (await k.scheduler.step())["status"] == "waiting"
        clock.advance(seconds=1)
        assert (await k.scheduler.step())["activity_id"] == aid
        assert k.activities.get(aid)["status"] == "paused"
        for _ in range(4):
            clock.advance(seconds=86400)
            assert (await k.scheduler.step())["status"] == "waiting"
        assert not k.memory_index.status()["latest"]["can_resume"]
        assert not k.memory_index.next_at() and len(batches(k)) == 1
        assert [r["input"] for r in vector_site.requests] == [[FERRY], [FERRY]]
        assert (
            k.memory.search(audience="@self", query="末班船")[0]["source_refs"]
            == original["source_refs"]
        )
        assert {r["activity_id"] for r in k.models.calls()} == {aid}


async def test_maintenance_day_budget_waits_on_original_batch_and_chat_can_run(
    kernel, clock, vector_site
):
    k = kernel
    chat = k.chat.create("日额度")["id"]
    model(k, ScriptedProvider(answer("收到。")))
    background(k, vector_site, "@self", batch_size=1, maintenance_daily_call_limit=1)
    for text in (FERRY, NOISE):
        note(k, "@self", text)
    await k.scheduler.step()
    clock.advance(seconds=10)
    aid = (await k.scheduler.step())["activity_id"]
    assert k.activities.get(aid)["status"] == "waiting"
    midnight = (clock.now() + timedelta(days=1)).replace(hour=0, minute=0, second=0)
    assert k.memory_index.next_at() == timestamp(midnight)
    assert (await k.scheduler.step())["status"] == "waiting"
    message(k, chat, "收到请回复")
    assert (await k.scheduler.step())["result"]["status"] == "completed"
    clock.advance(seconds=(midnight - clock.now()).total_seconds())
    assert (await k.scheduler.step())["activity_id"] == aid
    assert k.activities.get(aid)["status"] == "completed"
    assert len(batches(k)) == 2 and len(vector_site.requests) == 2


async def test_sleep_and_forget_while_embedding_saves_only_live_records(kernel, clock, vector_site):
    k = kernel
    background(k, vector_site, "@self")
    a, b = note(k, "@self", FERRY), note(k, "@self", NOISE)
    vector_site.release.clear()
    job = asyncio.create_task(k.scheduler.step())
    try:
        assert await asyncio.to_thread(vector_site.entered.wait, 5)
        k.memory.forget(a["id"], a["revision"])
        wake = clock.now() + timedelta(hours=3)
        assert (
            k.lifecycle.request_sleep(SleepRequest(earliest_wake_at=wake, latest_wake_at=wake))[
                "phase"
            ]
            == "winding_down"
        )
    finally:
        vector_site.release.set()
    assert (await job)["result"]["status"] == "completed"
    assert k.lifecycle.state()["phase"] == "sleeping"
    assert k.db.rows("SELECT memory_id FROM memory_vectors") == [{"memory_id": b["id"]}]
    assert k.memory_index.status()["latest"]["indexed"] == 1
    assert len(vector_site.requests) == 1


async def test_event_loop_wakes_on_new_memory_and_ignores_unconfigured_sources(
    kernel, vector_site, monkeypatch
):
    k = kernel
    background(k, vector_site)
    note(k, "private:other", SECRET)
    assert await k.memory_index.step() is None
    background(k, vector_site, "@self")
    assert k.memory_index.next_at() is None
    waiting, indexed = asyncio.Event(), asyncio.Event()
    step = k.scheduler.step

    async def observe():
        result = await step()
        if result["status"] == "waiting":
            waiting.set()
        if result["status"] == "memory_index":
            indexed.set()
        return result

    monkeypatch.setattr(k.scheduler, "step", observe)
    scheduler = asyncio.create_task(k.scheduler.run())
    try:
        await asyncio.wait_for(waiting.wait(), 5)
        note(k, "@self", FERRY)
        await asyncio.wait_for(indexed.wait(), 5)
        assert [r["input"] for r in vector_site.requests] == [[FERRY]]
        assert k.memory_index.next_at() is None
    finally:
        k._stopped = True
        k.notify()
        await scheduler


async def test_new_chat_before_network_yields_without_opening_work(
    kernel, clock, vector_site, monkeypatch
):
    k = kernel
    chat = k.chat.create("临时来信")["id"]
    model(k, ScriptedProvider(answer("收到。")))
    background(k, vector_site, "@self")
    note(k, "@self", FERRY)
    original = k.models._start

    def receive_first(*args, **kwargs):
        monkeypatch.setattr(k.models, "_start", original)
        message(k, chat, "请先回复")
        return original(*args, **kwargs)

    monkeypatch.setattr(k.models, "_start", receive_first)
    aid = (await k.scheduler.step())["activity_id"]
    assert k.activities.get(aid)["status"] == "waiting"
    assert not vector_site.requests and not k.db.rows("SELECT * FROM work")
    assert not k.db.rows("SELECT * FROM reservations")
    assert (await k.scheduler.step())["result"]["status"] == "completed"
    clock.advance(seconds=10)
    assert (await k.scheduler.step())["activity_id"] == aid
    assert [r["input"] for r in vector_site.requests] == [[FERRY]]


async def test_scope_revocation_during_dispatch_then_revision_and_round_robin(
    kernel, clock, vector_site, monkeypatch
):
    k = kernel
    background(k, vector_site, "conv:a", "conv:b", batch_size=1)
    a = note(k, "conv:a", FERRY)
    b = note(k, "conv:b", NOISE)
    original = k.models._start

    def withdraw(*args, **kwargs):
        monkeypatch.setattr(k.models, "_start", original)
        background(k, vector_site, "conv:b", batch_size=1)
        return original(*args, **kwargs)

    monkeypatch.setattr(k.models, "_start", withdraw)
    assert (await k.scheduler.step())["result"]["status"] == "cancelled"
    assert not vector_site.requests and not k.db.rows("SELECT * FROM reservations")
    background(k, vector_site, "conv:a", "conv:b", batch_size=1)
    clock.advance(seconds=10)
    await k.scheduler.step()
    clock.advance(seconds=10)
    await k.scheduler.step()
    k.memory.revise(b["id"], MemoryEdit(expected_revision=b["revision"], content="周五盘点。"))
    clock.advance(seconds=10)
    await k.scheduler.step()
    assert [r["input"] for r in vector_site.requests] == [[NOISE], [FERRY], ["周五盘点。"]]
    assert k.db.rows("SELECT memory_id,revision FROM memory_vectors ORDER BY revision") == [
        {"memory_id": a["id"], "revision": 1},
        {"memory_id": b["id"], "revision": 2},
    ]


# 子进程只打开父进程配置好的独立测试实例，三个退出点分别在准入、HTTP 收件和结果提交处。
CHILD = """
import asyncio, os, sys
from datetime import datetime
from pathlib import Path
from mkbot.runtime.clock import ManualClock
from mkbot.runtime.kernel import Kernel
k = Kernel(Path(sys.argv[1]), ManualClock(datetime.fromisoformat(sys.argv[2])))
point = sys.argv[3]
if point == 'reserving':
    reserve = k.budgets.reserve_in
    def stop_after_reserve(*args):
        reserve(*args)
        os._exit(42)
    k.budgets.reserve_in = stop_after_reserve
if point == 'stored':
    encode = k.memory.semantic.encode
    async def stop_after_store(*args, **kwargs):
        await encode(*args, **kwargs)
        os._exit(42)
    k.memory.semantic.encode = stop_after_store
asyncio.run(k.scheduler.step())
"""


@pytest.mark.parametrize("point", ["reserving", "accepted", "stored"])
def test_process_loss_keeps_original_root_and_requires_proof_before_retry(
    tmp_path, clock, vector_site, point
):
    directory = tmp_path / point
    with closing(Kernel(directory, clock)) as k:
        background(k, vector_site, "@self", timeout=30)
        source = note(k, "@self", FERRY)
    if point == "accepted":
        vector_site.release.clear()
    with subprocess.Popen(
        [sys.executable, "-X", "utf8", "-c", CHILD, str(directory), clock.now().isoformat(), point],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as proc:
        try:
            if point == "accepted":
                assert vector_site.entered.wait(12), proc.poll()
                proc.kill()
            _, error = proc.communicate(timeout=15)
            if point != "accepted":
                assert proc.returncode == 42, error.decode(errors="replace")
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
            vector_site.release.set()
    clock.advance(seconds=2 * 86400)
    with closing(Kernel(directory, clock)) as k:
        [original] = batches(k)
        aid = original["id"]
        assert not k.db.rows("SELECT * FROM work WHERE status IN ('running','unknown')")
        assert (
            k.memory.search(audience="@self", query="末班船")[0]["source_refs"]
            == source["source_refs"]
        )
        if point == "stored":
            assert original["status"] == "completed" and len(k.models.calls()) == 1
        elif point == "reserving":
            assert original["status"] == "waiting" and not k.models.calls()
            assert not k.db.rows("SELECT * FROM reservations") and not vector_site.requests
        else:
            [lost] = k.models.calls()
            assert original["status"] == "paused" and lost["error_kind"] == "interrupted"
            clock.advance(seconds=20)
            for _ in range(3):
                assert asyncio.run(k.scheduler.step())["status"] == "waiting"
            assert len(vector_site.requests) == 1
            k.memory_index.resume(aid, original["version"])
            with pytest.raises(Conflict):
                k.memory_index.resume(aid, original["version"])
        clock.advance(seconds=10)
        asyncio.run(k.scheduler.step())
        assert len(batches(k)) == 1 and k.activities.get(aid)["status"] == "completed"
        assert [r["input"] for r in vector_site.requests] == [[FERRY]] * (
            2 if point == "accepted" else 1
        )
        calls = k.models.calls()
        assert {c["activity_id"] for c in calls} == {aid}
        assert len({c["request_key"] for c in calls}) == 1
        if point == "accepted":
            assert k.db.rows(
                "SELECT DISTINCT state FROM reservations WHERE id=? AND metric='micro_usd'",
                (lost["id"],),
            ) == [{"state": "unknown"}]
        assert k.db.rows("SELECT memory_id FROM memory_vectors") == [{"memory_id": source["id"]}]


async def test_missing_adapter_after_restart_suspends_retries_until_restored(
    tmp_path, clock, vector_site
):
    directory = tmp_path / "adapter"
    adapter = HTTPEmbeddingProvider(Endpoint(base_url=vector_site.url))
    with closing(Kernel(directory, clock)) as k:
        background(k, vector_site, "@self")
        setting(k, "models", providers={})
        k.models.register("vector", adapter)
        note(k, "@self", FERRY)
        vector_site.code = 503
        aid = (await k.scheduler.step())["activity_id"]
    with closing(Kernel(directory, clock)) as k:
        clock.advance(seconds=60)
        assert (await k.scheduler.step())["result"]["status"] == "paused"
        batch = k.memory_index.status()["latest"]
        assert not batch["can_resume"] and not k.memory_index.next_at()
        assert len(vector_site.requests) == 1
        k.models.register("vector", adapter)
        vector_site.code = 200
        k.memory_index.resume(aid, batch["version"])
        assert (await k.scheduler.step())["result"]["status"] == "completed"
        assert len(vector_site.requests) == 2 and len(batches(k)) == 1


def test_api_retries_auth_error_on_fixed_route_with_original_version(tmp_path, clock, vector_site):
    directory = tmp_path / "api"
    with closing(Kernel(directory, clock)) as k:
        background(k, vector_site, "@self")
        note(k, "@self", FERRY)
        vector_site.code = 401
        aid = asyncio.run(k.scheduler.step())["activity_id"]
        assert k.activities.get(aid)["status"] == "paused"
        assert not k.memory_index.status()["latest"]["can_resume"]
        # 保存修正后的配置，维持相同向量空间，沿原活动恢复。
        old_revision = k.config.get("models")["revision"]
        setting(k, "models", timeout_seconds=22)
        vector_site.code = 200
    app = create_app(directory, "test-memory-index-token", clock=clock)
    with TestClient(app) as client:
        assert client.get("/api/scheduler").status_code == 401
        client.headers["Authorization"] = "Bearer test-memory-index-token"
        batch = client.get("/api/scheduler").json()["memory_index"]["latest"]
        path = f"/api/memory-index/{aid}/resume?expected_version={batch['version']}"
        assert (
            client.post(f"/api/activities/{aid}/run?models_revision={old_revision + 1}").status_code
            == 409
        )
        assert app.state.kernel.config.for_activity(aid, "models")["revision"] == old_revision
        assert client.post(path).status_code == 200
        assert client.post(path).status_code == 409
        assert app.state.kernel.config.for_activity(aid, "models")["revision"] == old_revision + 1
    with closing(Kernel(directory, clock)) as k:
        clock.advance(seconds=10)
        assert asyncio.run(k.scheduler.step())["activity_id"] == aid
        assert [c["attempt"] for c in k.models.calls()] == [2, 1]
        assert len(batches(k)) == 1 and k.activities.get(aid)["status"] == "completed"
