import asyncio
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from test_budget_renewal import grant
from test_conversation_history import invoke
from test_internal_chat import model
from test_model_gateway import ScriptedProvider, answer, configured
from test_plugin_lifecycle import switch
from test_reading import last_tool, send
from test_remote_jobs import (
    cancelled,
    finished,
    launch,
    on_change,
    printer,
    rest,
    serve_instance,
)
from test_remote_jobs import (
    installed_printer as installed_printer,
)
from test_remote_jobs import (
    peer as peer,
)
from test_scheduler import setting

from mkbot.domain.errors import AdmissionDenied, BudgetExceeded, Conflict
from mkbot.domain.models import ActivityRequest, SleepRequest
from mkbot.models.contracts import ToolCall
from mkbot.plugins.contracts import AcceptedJob, DeferredJob, JobPending
from mkbot.runtime.clock import ManualClock, timestamp
from mkbot.runtime.kernel import Kernel


def proof(query, until=None):
    return DeferredJob(
        remote_id=query.remote_id,
        request_key=query.request_key,
        outcome="deferred",
        deferred_until=until or query.until,
    )


def ledger(k, cid):
    return k.db.rows(
        "SELECT scope,state,actual FROM reservations WHERE id=? ORDER BY scope", (cid,)
    )


async def test_role_defers_only_own_orders_and_waits_for_the_other_conversation(kernel, clock):
    k, requests = kernel, []

    async def submit(ctx, _):
        return AcceptedJob(remote_id=ctx.activity_id)

    async def defer(q):
        requests.append(q)
        return proof(q)

    target = timestamp(clock.now() + timedelta(hours=2))
    chat_order, _, provider = await launch(
        k,
        printer(submit, defer=defer),
        invoke("printjob__run", {}),
        invoke(
            "life__sleep",
            {"earliest_wake_at": target, "latest_wake_at": target, "defer_own_orders": True},
        ),
    )
    own = k.activities.create(
        ActivityRequest(kind="plan", goal="为自己印一份记录", origin="autonomous")
    )
    assert (await k.agent.run(own["id"]))["status"] == "waiting"
    setting(k, "scheduler", enabled=True, autonomous_enabled=False)
    plan = k.activities.create(
        ActivityRequest(kind="plan", goal="决定今天的作息", origin="autonomous")
    )
    clock.advance(seconds=1)
    turn = await k.scheduler.step()
    assert turn["activity_id"] == plan["id"] and k.lifecycle.state()["phase"] == "winding_down"
    assert await k.remote_jobs.poll_due()
    assert [q.activity_id for q in requests] == [own["id"]]
    assert k.lifecycle.state()["phase"] == "winding_down"
    assert not await k.remote_jobs.poll_due()
    assert k.db.rows("SELECT state,target_at FROM remote_job_controls") == [
        {"state": "confirmed", "target_at": target}
    ]
    k.remote_jobs.receive(chat_order["result"]["remote_job"], finished(chat_order["activity_id"]))
    assert k.lifecycle.state()["phase"] == "sleeping" and not k.outbox.list()
    assert len(provider.requests) == 3


@pytest.mark.parametrize("confirmation", ["short", "expired", "covers"])
async def test_sleep_requires_authenticated_original_order_and_full_future_window(
    kernel, clock, confirmation
):
    k, commands = kernel, []

    async def submit(ctx, _):
        return AcceptedJob(remote_id="print-1")

    async def defer(q):
        commands.append(q)
        return AcceptedJob(remote_id=q.remote_id, poll_after_seconds=1)

    turn, _, provider = await launch(k, printer(submit, defer=defer))
    cid = turn["result"]["remote_job"]
    state = rest(k, clock)
    work, wake = state["work"][0]["id"], datetime.fromisoformat(state["wake_at"])
    with pytest.raises(Conflict):
        await k.remote_jobs.controls.request(work, wake + timedelta(seconds=1))
    assert not commands
    assert (await k.remote_jobs.controls.request(work, wake))["state"] == "pending"
    assert (await k.remote_jobs.controls.request(work, wake))["state"] == "pending" and len(
        commands
    ) == 1
    assert k.lifecycle.state()["phase"] == "winding_down"
    until = {
        "short": wake - timedelta(seconds=1),
        "expired": clock.now() - timedelta(seconds=1),
        "covers": wake,
    }[confirmation]
    confirmed = proof(commands[0], until)
    for wrong in ({"remote_id": "other"}, {"request_key": "unknown"}):
        with pytest.raises(Conflict):
            k.remote_jobs.receive(cid, confirmed.model_copy(update=wrong))
    assert k.lifecycle.state()["phase"] == "winding_down"
    assert k.remote_jobs.receive(cid, confirmed)["state"] == "confirmed"
    assert k.remote_jobs.receive(cid, confirmed)["state"] == "confirmed"
    with pytest.raises(Conflict):
        k.remote_jobs.receive(cid, proof(commands[0], wake + timedelta(hours=2)))
    assert k.lifecycle.state()["phase"] == (
        "sleeping" if confirmation == "covers" else "winding_down"
    )
    assert k.recovery.inspect(work)["work"]["status"] == "running"
    assert all(row["state"] == "reserved" for row in ledger(k, cid))
    assert len(provider.requests) == 1 and not k.outbox.list()


@pytest.mark.parametrize("wake_early", [True, False])
async def test_original_http_order_honors_confirmed_release_after_early_wake_or_restart(
    tmp_path, clock, installed_printer, peer, wake_early
):
    path = tmp_path / "original"
    with closing(Kernel(path, clock)) as k:
        switch(k, "printjob", True)
        chat = k.chat.create("印周报")["id"]
        model(k, ScriptedProvider(invoke("printjob__run", {"text": "周报"})))
        send(k, chat, "请印，成品再回复")
        turn = await k.scheduler.step()
        cid, aid = turn["result"]["remote_job"], turn["activity_id"]
        state = rest(k, clock)
        wake, work = datetime.fromisoformat(state["wake_at"]), state["work"][0]["id"]
        assert (await k.remote_jobs.controls.request(work, wake))["state"] == "confirmed"
        assert k.lifecycle.state()["phase"] == "sleeping" and not await k.remote_jobs.poll_due()
    clock.advance(seconds=100)
    with closing(Kernel(path, clock)) as k:
        assert k.lifecycle.state()["phase"] == "sleeping" and k.remote_jobs.next_at() is None
        if wake_early:
            k.lifecycle.wake()
            k.lifecycle.finish_waking()
            assert not await k.remote_jobs.poll_due() and not peer.queries
            assert k.remote_jobs.next_at() == timestamp(wake)
        clock.advance(seconds=3500)
        k.lifecycle.tick()
        k.lifecycle.finish_waking()
        peer.done = True
        resumed = ScriptedProvider(answer("周报已印好"))
        k.models.register("primary", resumed)
        assert await k.remote_jobs.poll_due()
        assert (await k.scheduler.step())["activity_id"] == aid
        assert last_tool(resumed) == finished().result.model_dump()
        assert [
            m["text"] for m in k.chat.snapshot(chat)["messages"] if m["role"] == "assistant"
        ] == ["周报已印好"]
        assert len(peer.posts) == len(peer.defers) == len(peer.queries) == 1
        assert peer.posts[0][0] == peer.defers[0][2]["original_invocation"] == peer.queries[0][1]
        assert k.root_budgets.inspect(aid)["metrics"]["seconds"]["used"] == 0
        assert all(row["actual"] == 29 for row in ledger(k, cid))


async def test_late_http_receipts_only_enter_storage_until_wake_and_reconcile_once_after_restart(
    tmp_path, clock, installed_printer, peer
):
    path = tmp_path / "sleeping-callbacks"
    peer.pending_defer = True
    async with serve_instance(path, clock, 0) as (k, port):
        base = f"http://127.0.0.1:{port}"
        admin = {"Authorization": "Bearer isolated-test-admin-token"}
        async with httpx.AsyncClient(base_url=base, trust_env=False) as client:
            switch(k, "printjob", True)
            planned = ScriptedProvider(invoke("printjob__run", {"text": "一期周刊"}))
            model(k, planned)
            chat = (await client.post("/api/chat/conversations", headers=admin, json={})).json()[
                "id"
            ]
            accepted = on_change(k, lambda: bool(k.remote_jobs.next_at()))
            await client.post(
                f"/api/chat/conversations/{chat}/messages",
                headers=admin,
                json={"request_id": "sleep-order", "text": "周刊印好后回我"},
            )
            await asyncio.wait_for(accepted.wait(), 6)
            wake = timestamp(clock.now() + timedelta(hours=1))
            life = await client.post(
                "/api/lifecycle/sleep",
                headers=admin,
                json={"earliest_wake_at": wake, "latest_wake_at": wake, "defer_own_orders": True},
            )
            work = life.json()["work"][0]["id"]
            route = f"/api/work/{work}"
            info = (await client.get(route, headers=admin)).json()
            aid, cid = info["work"]["activity_id"], info["record"]["id"]
            assert info["record"]["remote_job"]["can_request_defer"] and not peer.defers
            issued = await client.post(route + "/defer-remote", headers=admin, json={"until": wake})
            assert (
                issued.json()["state"] == "pending"
                and k.lifecycle.state()["phase"] == "winding_down"
            )
            assert len(peer.defers) == 1
            submission = peer.posts[0][1]
            callback = "/callbacks/plugin-jobs/" + cid
            auth = {"Authorization": "Bearer " + submission["token"]}
            assert (
                await client.post(callback, headers=admin, json=peer.deferred_receipt)
            ).status_code == 401
            assert (await client.post(callback, headers=auth, json=peer.deferred_receipt)).json()[
                "state"
            ] == "confirmed"
            assert k.lifecycle.state()["phase"] == "sleeping"
            prior = k.activities.get(aid)["steps"]
            receipts = await asyncio.gather(
                *(
                    client.post(callback, headers=auth, json=finished(cost=None).model_dump())
                    for _ in range(5)
                )
            )
            assert (
                all(r.status_code == 200 for r in receipts)
                and sum(not r.json()["duplicate"] for r in receipts) == 1
            )
            assert (await client.post(callback, headers=auth, json=finished().model_dump())).json()[
                "duplicate"
            ]
            assert (
                await client.post(callback, headers=auth, json=finished(cost=99).model_dump())
            ).status_code == 409
            assert (
                await client.post(callback, headers=auth, json=cancelled().model_dump())
            ).status_code == 409
            await client.post(callback, headers=auth, json=peer.deferred_receipt)
            assert not await k.remote_jobs.poll_due()
            info = (await client.get(route, headers=admin)).json()
            assert info["work"]["status"] == info["record"]["status"] == "running"
            assert info["record"]["remote_job"]["state"] == "received"
            assert (
                k.db.rows("SELECT status FROM scheduler_jobs WHERE activity_id=?", (aid,))[0][
                    "status"
                ]
                == "waiting"
            )
            assert all(x["state"] == "reserved" and x["actual"] is None for x in ledger(k, cid))
            assert len(planned.requests) == 1 and not k.outbox.list() and not peer.queries
            assert k.activities.get(aid)["steps"] == prior
    clock.advance(seconds=90)
    async with serve_instance(path, clock, port) as (k, _):
        assert k.lifecycle.state()["phase"] == "sleeping" and not await k.remote_jobs.poll_due()
        resumed = ScriptedProvider(answer("周刊已印好"))
        k.models.register("primary", resumed)
        delivered = on_change(k, lambda: any(d["status"] == "sent" for d in k.outbox.list()))
        assert k.db.rows("SELECT result,status FROM tool_calls WHERE id=?", (cid,)) == [
            {"result": None, "status": "running"}
        ]
        clock.advance(seconds=3510)
        k.notify()
        await asyncio.wait_for(delivered.wait(), 8)
        assert len(resumed.requests) == 1 and last_tool(resumed) == finished().result.model_dump()
        assert all(x["state"] == "settled" and x["actual"] == 29 for x in ledger(k, cid))
        assert k.db.rows("SELECT sleep_result,state FROM remote_jobs WHERE call_id=?", (cid,)) == [
            {"sleep_result": None, "state": "finished"}
        ]
        assert k.db.rows(
            "SELECT count(*) AS n FROM audit WHERE entity_id=? "
            "AND event_type='remote_job.finished'",
            (cid,),
        ) == [{"n": 1}]
        assert len(k.outbox.list()) == len(peer.posts) == len(peer.defers) == 1 and not peer.queries


async def test_forgetting_after_sleeping_receipt_removes_content_and_wake_only_settles_cost(
    kernel, clock
):
    from test_outreach import source

    k = kernel

    async def submit(ctx, _):
        return AcceptedJob(remote_id="private-order")

    async def defer(q):
        return proof(q)

    k.plugins.register(printer(submit, defer=defer))
    aid = configured(k, ScriptedProvider())
    private = source(k, "仅在本次委托中使用的内容")
    k.memory.select_refs(aid, [{"id": private["id"], "revision": 1}])
    with pytest.raises(JobPending) as pending:
        await k.plugins.execute(
            aid, "original", ToolCall(id="p", name="printjob__run", arguments={})
        )
    cid = str(pending.value)
    state = rest(k, clock)
    await k.remote_jobs.controls.request(
        state["work"][0]["id"], datetime.fromisoformat(state["wake_at"])
    )
    assert k.lifecycle.state()["phase"] == "sleeping"
    receipt = finished("private-order")
    assert not k.remote_jobs.receive(cid, receipt)["duplicate"]
    assert k.db.rows("SELECT sleep_result FROM remote_jobs")[0]["sleep_result"]
    k.memory.forget(private["id"], 1)
    assert k.db.rows("SELECT sleep_result,remote_id FROM remote_jobs") == [
        {"sleep_result": None, "remote_id": None}
    ]
    assert k.remote_jobs.receive(cid, receipt)["duplicate"] and not await k.remote_jobs.poll_due()
    k.lifecycle.wake()
    assert k.remote_jobs.reconcile_received() and not k.remote_jobs.reconcile_received()
    assert k.db.rows("SELECT result,status FROM tool_calls WHERE id=?", (cid,)) == [
        {"result": None, "status": "invalidated"}
    ]
    assert all(x["actual"] == 29 for x in ledger(k, cid)) and not k.outbox.list()


async def test_deferral_checks_pause_before_dispatch_and_uses_original_allowance(kernel, clock):
    k, requests = kernel, []
    setting(k, "execution", max_steps=2)

    async def submit(ctx, _):
        return AcceptedJob(remote_id="print-1")

    async def defer(q):
        requests.append(q)
        clock.advance(seconds=2)
        return proof(q)

    turn, _, _ = await launch(k, printer(submit, defer=defer))
    aid, cid = turn["activity_id"], turn["result"]["remote_job"]
    state = rest(k, clock)
    work, wake = state["work"][0]["id"], datetime.fromisoformat(state["wake_at"])
    k.lifecycle.pause(True)
    with pytest.raises(AdmissionDenied):
        await k.remote_jobs.controls.request(work, wake)
    k.lifecycle.pause(False)
    with pytest.raises(BudgetExceeded):
        await k.remote_jobs.controls.request(work, wake)
    assert not requests and k.root_budgets.inspect(aid)["blocks"][0]["metric"] == "steps"
    assert not k.db.rows("SELECT * FROM remote_job_controls")
    grant(k, aid, steps=1)
    clock.advance(seconds=30)
    assert (await k.remote_jobs.controls.request(work, wake))["state"] == "confirmed"
    assert k.lifecycle.state()["phase"] == "sleeping"
    assert (await k.remote_jobs.controls.request(work, wake))["state"] == "confirmed"
    assert len(requests) == 1 and k.root_budgets.inspect(aid)["metrics"]["steps"]["used"] == 3
    assert k.root_budgets.inspect(aid)["metrics"]["seconds"]["used"] == 2
    assert all(r["state"] == "reserved" for r in ledger(k, cid))


async def test_old_poll_and_late_shorter_proof_cannot_shorten_new_deferral_or_reopen_finished_order(
    kernel, clock
):
    k, requests = kernel, []
    polling, release = asyncio.Event(), asyncio.Event()

    async def submit(ctx, _):
        return AcceptedJob(remote_id="print-1", poll_after_seconds=1)

    async def poll(q):
        polling.set()
        await release.wait()
        return AcceptedJob(remote_id=q.remote_id, poll_after_seconds=1)

    async def defer(q):
        requests.append(q)
        return AcceptedJob(remote_id=q.remote_id)

    turn, _, _ = await launch(k, printer(submit, poll, defer=defer))
    cid = turn["result"]["remote_job"]
    state = rest(k, clock)
    work, wake = state["work"][0]["id"], datetime.fromisoformat(state["wake_at"])
    clock.advance(seconds=1)
    attempt = asyncio.create_task(k.remote_jobs.poll_due())
    try:
        await asyncio.wait_for(polling.wait(), 2)
        await k.remote_jobs.controls.request(work, wake)
        k.lifecycle.wake()
        k.lifecycle.finish_waking()
        future = wake + timedelta(hours=1)
        k.lifecycle.request_sleep(SleepRequest(earliest_wake_at=future, latest_wake_at=future))
        await k.remote_jobs.controls.request(work, future)
        assert len({q.request_key for q in requests}) == 2
        assert k.remote_jobs.receive(cid, proof(requests[1]))["deferred_until"] == timestamp(future)
        assert k.remote_jobs.receive(cid, proof(requests[0]))["deferred_until"] == timestamp(future)
        assert k.remote_jobs.receive(cid, proof(requests[0]))["deferred_until"] == timestamp(future)
    finally:
        release.set()
        await attempt
    assert k.lifecycle.state()["phase"] == "sleeping" and k.remote_jobs.next_at() is None
    assert k.recovery.inspect(work)["record"]["remote_job"]["next_poll_at"] == timestamp(future)
    k.lifecycle.wake()
    assert not await k.remote_jobs.poll_due()
    assert not k.remote_jobs.receive(cid, finished())["duplicate"]
    assert k.remote_jobs.receive(cid, proof(requests[1])) == {
        "state": "finished",
        "outcome": "succeeded",
    }
    assert k.remote_jobs.next_at() is None


async def issue_before_crash(path):
    clock = ManualClock(datetime(2026, 11, 6, 1, tzinfo=UTC))
    with closing(Kernel(Path(path), clock)) as k:
        switch(k, "printjob", True)
        chat = k.chat.create("跨进程延期")["id"]
        model(k, ScriptedProvider(invoke("printjob__run", {"text": "周刊"})))
        send(k, chat, "印好后交付")
        turn = await k.scheduler.step()
        state = rest(k, clock)
        work = state["work"][0]["id"]
        print(
            json.dumps(
                {
                    "cid": turn["result"]["remote_job"],
                    "aid": turn["activity_id"],
                    "work": work,
                    "wake": state["wake_at"],
                }
            ),
            flush=True,
        )
        await k.remote_jobs.controls.request(work, datetime.fromisoformat(state["wake_at"]))
        raise AssertionError("测试应在服务返回延期凭据前中断客户端")


def test_killed_sender_recovers_deferral_by_original_http_lookup_only(
    tmp_path, peer, installed_printer
):
    import mkbot

    path = tmp_path / "lost-response"
    paths = [Path(__file__).parent, *installed_printer, Path(mkbot.__file__).resolve().parents[1]]
    env = os.environ | {"PYTHONPATH": os.pathsep.join(map(str, paths)), "PYTHONUTF8": "1"}
    command = (
        "import asyncio,sys; from test_remote_deferrals import issue_before_crash; "
        "asyncio.run(issue_before_crash(sys.argv[1]))"
    )
    peer.hold_defer = True
    with subprocess.Popen(
        [sys.executable, "-c", command, str(path)],
        cwd=tmp_path,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding="utf-8",
    ) as child:
        try:
            assert peer.defer_seen.wait(20)
            with closing(sqlite3.connect(path / "mkbot.sqlite3")) as db:
                assert db.execute("SELECT state FROM remote_job_controls").fetchone() == (
                    "sending",
                )
                assert db.execute("SELECT phase FROM characters").fetchone() == ("winding_down",)
            child.kill()
            out, err = child.communicate(timeout=10)
            assert child.returncode and "Traceback" not in err
            original = json.loads(out)
        finally:
            if child.poll() is None:
                child.kill()
            peer.release_defer.set()

    command = (
        "import asyncio,sys; from test_remote_deferrals import resume_after_crash; "
        "asyncio.run(resume_after_crash(*sys.argv[1:]))"
    )
    recovered = subprocess.run(
        [sys.executable, "-c", command, str(path), json.dumps(original)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        encoding="utf-8",
        timeout=35,
    )
    assert recovered.returncode == 0, recovered.stderr
    assert peer.queries == [("/jobs/print-1", peer.posts[0][0])]
    assert len(peer.defers) == len(peer.posts) == 1


async def resume_after_crash(path, initial):
    original = json.loads(initial)
    clock = ManualClock(datetime(2026, 11, 6, 1, tzinfo=UTC))
    with closing(Kernel(Path(path), clock)) as k:
        retry = await k.remote_jobs.controls.request(
            original["work"], datetime.fromisoformat(original["wake"])
        )
        assert retry["state"] == "unknown"
        assert await k.remote_jobs.poll_due() and k.lifecycle.state()["phase"] == "sleeping"
        assert not await k.remote_jobs.poll_due()
        k.remote_jobs.receive(original["cid"], finished())
    clock.advance(seconds=3600)
    with closing(Kernel(Path(path), clock)) as k:
        resumed = ScriptedProvider(answer("周刊已印好"))
        k.models.register("primary", resumed)
        turn = await k.scheduler.step()
        assert (
            turn["activity_id"] == original["aid"]
            and last_tool(resumed) == finished().result.model_dump()
        )
        assert len(resumed.requests) == len(k.outbox.list()) == 1
        assert all(x["actual"] == 29 for x in ledger(k, original["cid"]))
