import asyncio
import json
import os
import socket
import sqlite3
import subprocess
import sys
from contextlib import asynccontextmanager, closing
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace

import httpx
import pytest
import uvicorn
from test_budget_renewal import grant
from test_conversation_history import invoke
from test_internal_chat import model
from test_model_gateway import MESSAGES, ScriptedProvider, answer, configured
from test_plugin_lifecycle import NoArguments, switch
from test_reading import last_tool, send
from test_scheduler import setting

from mkbot.api.app import create_app
from mkbot.domain.errors import BudgetExceeded, Conflict, ContextInvalidated
from mkbot.domain.models import ActivityRequest, SleepRequest
from mkbot.models.contracts import ToolCall
from mkbot.plugins.contracts import (
    AcceptedJob,
    JobPending,
    JobReceipt,
    Manifest,
    Plugin,
    RemoteJob,
    Tool,
    ToolRejected,
    ToolResult,
)
from mkbot.runtime.clock import timestamp
from mkbot.runtime.kernel import Kernel
from mkbot.runtime.recovery import WorkResolution


def printer(submit, poll=None, cost=70, *, cancel=None, defer=None):
    return Plugin(
        Manifest(id="printjob", name="远端打印", version="1", description="提交耗时打印订单"),
        (
            Tool(
                "run",
                "提交打印",
                NoArguments,
                submit,
                effect="external",
                remote_job=RemoteJob(poll=poll, reserve_micro_usd=cost, cancel=cancel, defer=defer),
            ),
        ),
    )


def finished(remote_id="print-1", cost=29):
    return JobReceipt(
        remote_id=remote_id,
        outcome="succeeded",
        result=ToolResult(data={"receipt": "printed-1"}),
        cost_micro_usd=cost,
    )


def cancelled(remote_id="print-1", cost=3):
    return JobReceipt(
        remote_id=remote_id,
        outcome="cancelled",
        result=ToolResult(ok=False, error="打印服务已取消原单"),
        cost_micro_usd=cost,
    )


def rest(k, clock):
    wake = clock.now() + timedelta(hours=1)
    return k.lifecycle.request_sleep(SleepRequest(earliest_wake_at=wake, latest_wake_at=wake))


@pytest.fixture
def peer():
    service = SimpleNamespace(
        posts=[],
        queries=[],
        done=False,
        fail_once=False,
        cancels=[],
        receipt=None,
        cancel_seen=Event(),
        release_cancel=Event(),
        hold_cancel=False,
        defers=[],
        deferred_receipt=None,
        pending_defer=False,
        defer_seen=Event(),
        release_defer=Event(),
        hold_defer=False,
    )

    class Handler(BaseHTTPRequestHandler):
        def respond(self, status, data):
            body = json.dumps(data).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path == "/jobs/print-1/defer":
                key = self.headers["Idempotency-Key"]
                if not service.posts or body.get("original_invocation") != service.posts[0][0]:
                    self.respond(409, {})
                    return
                service.defers.append((self.path, key, body))
                service.deferred_receipt = {
                    "remote_id": "print-1",
                    "outcome": "deferred",
                    "request_key": key,
                    "deferred_until": body["until"],
                }
                service.defer_seen.set()
                if service.hold_defer:
                    service.release_defer.wait(30)
                try:
                    if service.pending_defer:
                        self.respond(202, {"remote_id": "print-1", "poll_after_seconds": 5})
                    else:
                        self.respond(200, service.deferred_receipt)
                except OSError:
                    pass
                return
            if self.path == "/jobs/print-1/cancel":
                if not service.posts or body.get("original_invocation") != service.posts[0][0]:
                    self.respond(409, {})
                    return
                service.cancels.append((self.path, self.headers["Idempotency-Key"], body))
                service.receipt = finished() if service.done else cancelled()
                service.cancel_seen.set()
                if service.hold_cancel:
                    service.release_cancel.wait(15)
                try:
                    self.respond(200, service.receipt.model_dump())
                except OSError:
                    pass  # 客户端进程可能在服务执行取消后退出。
                return
            if self.path != "/jobs":
                self.respond(404, {})
                return
            service.posts.append((self.headers["Idempotency-Key"], body))
            self.respond(202, {"remote_id": "print-1", "poll_after_seconds": 5})

        def do_GET(self):
            service.queries.append((self.path, self.headers["Idempotency-Key"]))
            if service.fail_once:
                service.fail_once = False
                self.respond(503, {})
            elif service.receipt:
                self.respond(200, service.receipt.model_dump())
            elif service.done:
                self.respond(200, finished().model_dump())
            elif service.deferred_receipt:
                self.respond(200, service.deferred_receipt)
            else:
                self.respond(202, {"remote_id": "print-1", "poll_after_seconds": 12})

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        service.url = f"http://127.0.0.1:{server.server_port}/jobs"
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        worker.start()
        try:
            yield service
        finally:
            server.shutdown()
            worker.join()


@pytest.fixture
def installed_printer(peer, tmp_path, monkeypatch):
    import tomllib

    example = Path(__file__).resolve().parents[1] / "examples/remote-printer"
    project = tomllib.loads((example / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    info = tmp_path / "site" / f"mkbot_example_printer-{project['version']}.dist-info"
    info.mkdir(parents=True)
    (info / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: {project['name']}\nVersion: {project['version']}\n"
    )
    entry = project["entry-points"]["mkbot.plugins"]["printjob"]
    (info / "entry_points.txt").write_text(f"[mkbot.plugins]\nprintjob = {entry}\n")
    monkeypatch.syspath_prepend(str(example / "src"))
    monkeypatch.syspath_prepend(str(info.parent))
    monkeypatch.setenv("MKBOT_PRINTER_JOBS_URL", peer.url)
    monkeypatch.setenv("MKBOT_PRINTER_CALLBACK_BASE", "http://fixture")
    return info.parent, example / "src"


def callback_client(k, path):
    app = create_app(path, "isolated-test-admin-token", clock=k.clock)
    app.state.kernel = k
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture")


@pytest.mark.parametrize("complete_by", ["callback", "poll"])
async def test_chat_tracks_one_remote_order_across_restart_and_replayed_callback(
    tmp_path, clock, peer, installed_printer, complete_by
):
    path = tmp_path / "remote"
    with closing(Kernel(path, clock)) as k:
        switch(k, "printjob", True)
        chat = k.chat.create("排印")["id"]
        provider = ScriptedProvider(
            invoke("printjob__run", {"text": "日程"}), answer("另一会话的答复")
        )
        model(k, provider)
        send(k, chat, "印制这次的作品，用成品回执告诉我结果")
        turn = await k.scheduler.step()
        aid = turn["activity_id"]
        assert turn["result"]["status"] == "waiting", turn
        key, submitted = peer.posts[0]
        assert submitted["root"] == aid
        assert k.activities.get(aid)["status"] == "waiting"
        assert (await k.agent.run(aid))["status"] == "waiting"
        assert not k.outbox.list()
        (call,) = k.db.rows("SELECT * FROM tool_calls WHERE activity_id=?", (aid,))
        clock.advance(seconds=4)
        assert not await k.remote_jobs.poll_due()
        clock.advance(seconds=1)
        assert await k.remote_jobs.poll_due()
        assert k.remote_jobs.next_at() == timestamp(clock.now() + timedelta(seconds=12))
        assert len(provider.requests) == 1
        other = k.chat.create("另一段交流")["id"]
        send(k, other, "你好")
        assert (await k.scheduler.step())["result"]["status"] == "completed"
        assert k.chat.snapshot(other)["messages"][-1]["text"] == "另一会话的答复"
    with closing(Kernel(path, clock)) as k:
        after = ScriptedProvider(answer("已印好，回执 printed-1"))
        k.models.register("primary", after)
        info = k.recovery.inspect(call["work_id"])
        assert info["work"]["status"] == "running"
        assert info["record"]["remote_job"]["polls"] == 1
        clock.advance(seconds=11)
        assert not await k.remote_jobs.poll_due()
        assert not after.requests
        clock.advance(seconds=1)
        peer.fail_once = True
        assert await k.remote_jobs.poll_due()
        assert k.remote_jobs.next_at() == timestamp(clock.now() + timedelta(seconds=10))
        if complete_by == "poll":
            clock.advance(seconds=10)
            peer.done = True
            assert await k.remote_jobs.poll_due()
        body = finished().model_dump(mode="json")
        headers = {"Authorization": "Bearer " + submitted["token"]}
        async with callback_client(k, path) as client:
            assert (await client.post(submitted["callback"], json=body)).status_code == 401
            assert (
                await client.post(
                    submitted["callback"], headers=headers, json=body | {"remote_id": "wrong"}
                )
            ).status_code == 409
            deliveries = await asyncio.gather(
                *(client.post(submitted["callback"], headers=headers, json=body) for _ in range(5))
            )
            assert all(r.status_code == 200 for r in deliveries)
            assert sum(not r.json()["duplicate"] for r in deliveries) == int(
                complete_by == "callback"
            )
            assert (
                await client.post(
                    submitted["callback"], headers=headers, json=body | {"cost_micro_usd": 99}
                )
            ).status_code == 409
        assert k.remote_jobs.next_at() is None and not after.requests
        turn = await k.scheduler.step()
        assert turn["activity_id"] == aid and turn["result"]["status"] == "completed", turn
        assert len(after.requests) == 1 and last_tool(after)["data"] == {"receipt": "printed-1"}
        assert k.chat.snapshot(chat)["messages"][-1]["text"] == "已印好，回执 printed-1"
        assert len([m for m in k.chat.snapshot(chat)["messages"] if m["role"] == "assistant"]) == 1
        assert len(peer.posts) == 1 and peer.queries == [("/jobs/print-1", key)] * (
            3 if complete_by == "poll" else 2
        )
        assert k.db.rows(
            "SELECT count(*) AS n FROM audit WHERE event_type='remote_job.finished' "
            "AND entity_id=?",
            (call["id"],),
        ) == [{"n": 1}]
        charges = k.db.rows(
            "SELECT scope,reserved,actual,state FROM reservations WHERE id=?", (call["id"],)
        )
        assert {r["scope"] for r in charges} == {
            "root:" + aid,
            "day:" + clock.now().date().isoformat(),
        }
        assert all(
            r["reserved"] == 70 and r["state"] == "settled" and r["actual"] == 29 for r in charges
        )
        assert all(
            submitted["token"] not in str(r)
            for r in [k.plugins.catalog(), k.models.calls(), k.recovery.inspect(call["work_id"])]
        )


async def launch(k, plugin, *responses):
    k.plugins.register(plugin)
    chat = k.chat.create("核对成品")["id"]
    provider = ScriptedProvider(invoke("printjob__run", {}), *responses)
    model(k, provider)
    send(k, chat, "委托印制，完成后回复")
    turn = await k.scheduler.step()
    return turn, chat, provider


@pytest.mark.parametrize("complete_first", [False, True])
async def test_operator_requests_one_cancellation_and_original_receipt_decides_sleep(
    kernel, clock, complete_first
):
    k = kernel
    entered, release = asyncio.Event(), asyncio.Event()
    requests, callbacks = [], []

    async def submit(ctx, _):
        callbacks.append(ctx.job_callback)
        return AcceptedJob(remote_id="print-1")

    async def cancel(q):
        requests.append(q)
        entered.set()
        await release.wait()
        # 取消答复可能晚于服务已经交付的成品。
        return cancelled() if complete_first else AcceptedJob(remote_id=q.remote_id)

    turn, chat, provider = await launch(k, printer(submit, cancel=cancel), answer("已核对原单"))
    aid, cid = turn["activity_id"], turn["result"]["remote_job"]
    work = rest(k, clock)["work"][0]["id"]
    assert k.lifecycle.state()["phase"] == "winding_down"
    assert k.recovery.inspect(work)["record"]["remote_job"]["can_request_cancel"]
    steps = k.activities.get(aid)["steps"]
    async with callback_client(k, Path(".")) as client:
        url = f"/api/work/{work}/cancel-remote"
        admin = {"Authorization": "Bearer isolated-test-admin-token"}
        token = {"Authorization": "Bearer " + callbacks[0].token}
        assert (await client.post(url, headers=token)).status_code == 401
        first = asyncio.create_task(client.post(url, headers=admin))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            duplicates = await asyncio.gather(*(client.post(url, headers=admin) for _ in range(3)))
            assert [r.json()["state"] for r in duplicates] == ["sending"] * 3
            assert len(requests) == 1 and requests[0].remote_id == "print-1"
            op = k.db.rows("SELECT invocation_key FROM tool_calls WHERE id=?", (cid,))[0]
            assert requests[0].invocation_key == op["invocation_key"] != requests[0].request_key
            assert requests[0].activity_id == requests[0].root_id == aid
            assert k.activities.get(aid)["steps"] == steps + 1
            if complete_first:
                result = await client.post(
                    callbacks[0].path, headers=token, json=finished().model_dump()
                )
                assert result.status_code == 200 and k.lifecycle.state()["phase"] == "sleeping"
        finally:
            release.set()
            first_result = await first
        assert first_result.status_code == 200
        if complete_first:
            assert first_result.json() == {"state": "finished", "outcome": "succeeded"}
        else:
            assert first_result.json() == {"state": "pending", "outcome": None}
            info = k.recovery.inspect(work)
            assert info["work"]["status"] == "running"
            assert info["record"]["remote_job"]["cancellation"]["state"] == "pending"
            assert info["record"]["remote_job"]["cost_micro_usd"] is None
            assert k.lifecycle.state()["phase"] == "winding_down"
            assert (await client.post(url, headers=admin)).json()["state"] == "pending"
            assert (
                await client.post(callbacks[0].path, headers=token, json=cancelled().model_dump())
            ).status_code == 200
        receipt = finished() if complete_first else cancelled()
        repeat = await client.post(callbacks[0].path, headers=token, json=receipt.model_dump())
        assert repeat.json()["duplicate"] and len(requests) == 1
        assert (await client.post(url, headers=admin)).json() == {
            "state": "finished",
            "outcome": receipt.outcome,
        }
    assert k.lifecycle.state()["phase"] == "sleeping"
    await k.scheduler.step()
    assert len(provider.requests) == 1 and not k.outbox.list()
    saved = k.recovery.inspect(work)["record"]["remote_job"]
    assert (
        saved["receipt_source"] == "callback" and saved["cost_micro_usd"] == receipt.cost_micro_usd
    )
    clock.advance(seconds=3600)
    for _ in range(3):
        await k.scheduler.step()
        clock.advance(seconds=1)
    assert last_tool(provider) == receipt.result.model_dump()
    assert len([m for m in k.chat.snapshot(chat)["messages"] if m["role"] == "assistant"]) == 1


@pytest.mark.parametrize(
    ("response", "state"),
    [("wrong", "unknown"), ("disconnect", "unknown"), ("refused", "declined")],
)
async def test_unconfirmed_cancellation_keeps_work_and_reservation_until_original_query(
    kernel, clock, response, state
):
    k, sent = kernel, []

    async def submit(ctx, _):
        return AcceptedJob(remote_id="print-1", poll_after_seconds=100)

    async def cancel(q):
        sent.append(q)
        if response == "disconnect":
            raise httpx.ReadTimeout("connection lost")
        if response == "refused":
            raise ToolRejected("已经开始印制")
        return cancelled(remote_id="another-order")

    async def poll(q):
        return finished(q.remote_id)

    turn, _, _ = await launch(k, printer(submit, poll, cancel=cancel))
    work = rest(k, clock)["work"][0]["id"]
    assert (await k.remote_jobs.cancel(work))["state"] == state
    assert (await k.remote_jobs.cancel(work))["state"] == state and len(sent) == 1
    assert k.lifecycle.state()["phase"] == "winding_down"
    cid = turn["result"]["remote_job"]
    assert all(
        r["actual"] is None for r in k.db.rows("SELECT actual FROM reservations WHERE id=?", (cid,))
    )
    clock.advance(seconds=5)
    assert await k.remote_jobs.poll_due() and k.lifecycle.state()["phase"] == "sleeping"
    saved = k.recovery.inspect(work)["record"]["remote_job"]
    assert (saved["receipt_source"], saved["outcome"], saved["cost_micro_usd"]) == (
        "poll",
        "succeeded",
        29,
    )


async def test_cancellation_honors_operational_pause_and_original_step_allowance(kernel, clock):
    k, sent = kernel, []
    setting(k, "execution", max_steps=2)

    async def submit(ctx, _):
        return AcceptedJob(remote_id="print-1")

    async def cancel(q):
        sent.append(q)
        clock.advance(seconds=3)
        return cancelled(q.remote_id)

    turn, _, _ = await launch(k, printer(submit, cancel=cancel))
    aid = turn["activity_id"]
    work = rest(k, clock)["work"][0]["id"]
    k.lifecycle.pause(True)
    async with callback_client(k, Path(".")) as client:
        assert (
            await client.post(
                f"/api/work/{work}/cancel-remote",
                headers={"Authorization": "Bearer isolated-test-admin-token"},
            )
        ).status_code == 423
    k.lifecycle.pause(False)
    with pytest.raises(BudgetExceeded):
        await k.remote_jobs.cancel(work)
    assert k.root_budgets.inspect(aid)["blocks"][0]["metric"] == "steps"
    assert not sent and k.recovery.inspect(work)["record"]["remote_job"]["cancellation"] is None
    grant(k, aid, steps=1)
    clock.advance(seconds=100)
    assert await k.remote_jobs.cancel(work) == {"state": "finished", "outcome": "cancelled"}
    assert k.root_budgets.inspect(aid)["metrics"]["seconds"]["used"] == 3
    assert len(sent) == 1 and k.lifecycle.state()["phase"] == "sleeping"


@pytest.mark.parametrize("cancel_returns_first", [False, True])
async def test_concurrent_poll_and_cancel_share_active_time_and_keep_earlier_check(
    kernel, clock, cancel_returns_first
):
    k = kernel
    polling, sending = asyncio.Event(), asyncio.Event()
    finish_poll, finish_cancel = asyncio.Event(), asyncio.Event()

    async def submit(ctx, _):
        return AcceptedJob(remote_id="print-1", poll_after_seconds=1)

    async def poll(q):
        if polling.is_set():
            return cancelled(q.remote_id)
        polling.set()
        await finish_poll.wait()
        return AcceptedJob(remote_id=q.remote_id, poll_after_seconds=700)

    async def cancel(q):
        sending.set()
        await finish_cancel.wait()
        return AcceptedJob(remote_id=q.remote_id, poll_after_seconds=5)

    turn, _, _ = await launch(k, printer(submit, poll, cancel=cancel))
    work = rest(k, clock)["work"][0]["id"]
    clock.advance(seconds=1)
    query = asyncio.create_task(k.remote_jobs.poll_due())
    await asyncio.wait_for(polling.wait(), 2)
    request = asyncio.create_task(k.remote_jobs.cancel(work))
    try:
        await asyncio.wait_for(sending.wait(), 2)
        clock.advance(seconds=2)
        if cancel_returns_first:
            finish_cancel.set()
            await request
            due = clock.now() + timedelta(seconds=5)
            clock.advance(seconds=3)
            finish_poll.set()
        else:
            finish_poll.set()
            await query
            clock.advance(seconds=3)
            due = clock.now() + timedelta(seconds=5)
            finish_cancel.set()
    finally:
        finish_poll.set()
        finish_cancel.set()
        await asyncio.gather(query, request)
    assert k.lifecycle.state()["phase"] == "winding_down"
    assert k.remote_jobs.next_at() == timestamp(due)
    clock.advance(seconds=5)
    assert k.root_budgets.inspect(turn["activity_id"])["metrics"]["seconds"]["used"] == 5
    assert await k.remote_jobs.poll_due() and k.lifecycle.state()["phase"] == "sleeping"


async def test_changed_provider_cannot_receive_previous_orders_cancellation(
    tmp_path, clock, peer, installed_printer, monkeypatch
):
    from mkbot.plugins.contracts import PluginOfferChanged

    path = tmp_path / "provider"
    with closing(Kernel(path, clock)) as k:
        switch(k, "printjob", True)
        chat = k.chat.create("排版")["id"]
        model(k, ScriptedProvider(invoke("printjob__run", {"text": "原单"})))
        send(k, chat, "印制")
        turn = await k.scheduler.step()
        cid = turn["result"]["remote_job"]
        work = rest(k, clock)["work"][0]["id"]
    monkeypatch.setenv("MKBOT_PRINTER_JOBS_URL", peer.url + "/another-account")
    with closing(Kernel(path, clock)) as k:
        assert not k.recovery.inspect(work)["record"]["remote_job"]["can_request_cancel"]
        with pytest.raises(PluginOfferChanged):
            await k.remote_jobs.cancel(work)
        clock.advance(seconds=5)
        assert await k.remote_jobs.poll_due() and not peer.queries and not peer.cancels
        assert not k.remote_jobs.receive(cid, finished())["duplicate"]
        assert k.recovery.inspect(work)["work"]["status"] == "succeeded"
        assert k.lifecycle.state()["phase"] == "sleeping" and len(peer.posts) == 1


@pytest.mark.parametrize("disconnect", [False, True])
async def test_final_callback_can_arrive_before_the_submit_response(kernel, disconnect):
    posts = []

    async def submit(ctx, _):
        posts.append(ctx.invocation_key)
        async with callback_client(kernel, Path(".")) as client:
            r = await client.post(
                ctx.job_callback.path,
                headers={"Authorization": "Bearer " + ctx.job_callback.token},
                json=finished().model_dump(),
            )
            assert r.status_code == 200
        if disconnect:
            raise httpx.ReadError("connection lost after acceptance")
        return AcceptedJob(remote_id="print-1")

    turn, chat, provider = await launch(kernel, printer(submit), answer("印好了"))
    assert turn["result"]["status"] == "completed", turn
    assert len(posts) == 1 and len(provider.requests) == 2
    assert kernel.chat.snapshot(chat)["messages"][-1]["text"] == "印好了"
    assert last_tool(provider)["data"] == {"receipt": "printed-1"}
    assert kernel.remote_jobs.next_at() is None


async def test_failed_submit_survives_restart_and_late_receipt_wakes_original_activity(
    tmp_path, clock
):
    path = tmp_path / "disconnected"
    callbacks = []

    async def lost(ctx, _):
        callbacks.append(ctx.job_callback)
        raise httpx.ReadError("远端已接单，响应丢失")

    with closing(Kernel(path, clock)) as k:
        turn, chat, provider = await launch(k, printer(lost))
        aid = turn["activity_id"]
        assert turn["result"]["status"] == "blocked" and len(provider.requests) == 1
        clock.advance(seconds=24)
        await k.scheduler.step()
        assert len(callbacks) == 1 and not await k.remote_jobs.poll_due()
    with closing(Kernel(path, clock)) as k:
        after = ScriptedProvider(answer("拿到了原单"))
        k.models.register("primary", after)
        assert k.lifecycle.state()["work"][0]["status"] == "unknown"
        async with callback_client(k, path) as client:
            reply = await client.post(
                callbacks[0].path,
                headers={"Authorization": "Bearer " + callbacks[0].token},
                json=finished().model_dump(),
            )
            assert reply.status_code == 200
        assert (await k.scheduler.step())["activity_id"] == aid
        assert k.chat.snapshot(chat)["messages"][-1]["text"] == "拿到了原单"
        assert len(callbacks) == 1 and len(after.requests) == 1


async def test_root_poll_budget_survives_retries_and_can_be_renewed_without_resubmission(
    kernel, clock
):
    k = kernel
    setting(k, "execution", max_steps=4)
    sent = []
    queries = []

    async def submit(ctx, _):
        sent.append(ctx.invocation_key)
        return AcceptedJob(remote_id="print-1", poll_after_seconds=1)

    async def poll(q):
        assert not hasattr(q, "model")
        queries.append((q.root_id, q.invocation_key))
        if len(queries) < 3:
            raise httpx.ReadTimeout("对端正在维护")
        return finished()

    turn, chat, provider = await launch(k, printer(submit, poll), answer("原单已完成"))
    aid = turn["activity_id"]
    work = k.lifecycle.state()["work"][0]["id"]
    for seconds in (1, 5, 10):
        clock.advance(seconds=seconds)
        assert await k.remote_jobs.poll_due()
    root = k.root_budgets.inspect(aid)
    assert root["metrics"]["steps"]["used"] == 4 and k.remote_jobs.next_at() is None
    assert len(provider.requests) == 1 and queries == [(aid, sent[0])] * 2
    assert k.recovery.inspect(work)["record"]["remote_job"]["state"] == "held"
    grant(k, aid, steps=3)
    k.remote_jobs.retry(work)
    assert await k.remote_jobs.poll_due()
    assert (await k.scheduler.step())["result"]["status"] == "completed"
    assert k.chat.snapshot(chat)["messages"][-1]["text"] == "原单已完成"
    assert len(sent) == 1 and len(queries) == 3 and len(provider.requests) == 2
    assert k.root_budgets.inspect(aid)["metrics"]["steps"]["used"] == 7


async def test_remote_fee_and_nested_model_share_root_and_daily_limits(kernel):
    k = kernel
    attempts = []

    async def submit(ctx, _):
        attempts.append(ctx.root_id)
        with pytest.raises(BudgetExceeded) as exc:
            await ctx.model("expert", MESSAGES)
        assert exc.value.scope == "root:" + ctx.root_id
        return finished(cost=60)

    k.plugins.register(printer(submit, cost=90))
    provider = ScriptedProvider()
    aid = configured(k, provider, root_limit_micro_usd=100)
    call = ToolCall(id="p", name="printjob__run", arguments={})
    assert (await k.plugins.execute(aid, "order-1", call)).ok
    assert (await k.plugins.execute(aid, "order-1", call)).ok
    with pytest.raises(BudgetExceeded) as exc:
        await k.plugins.execute(aid, "order-2", call)
    assert exc.value.scope == "root:" + aid and not provider.requests
    assert attempts == [aid] and k.root_budgets.inspect(aid)["metrics"]["micro_usd"]["used"] == 60
    assert len(k.db.rows("SELECT * FROM remote_jobs")) == 1 and not k.lifecycle.state()["work"]
    setting(k, "models", daily_limit_micro_usd=100)
    other = k.activities.create(ActivityRequest(kind="task", goal="第二项工作"))
    k.activities.claim(other["id"])
    with pytest.raises(BudgetExceeded) as daily:
        await k.plugins.execute(other["id"], "third", call)
    assert daily.value.scope.startswith("day:") and attempts == [aid]


async def test_poll_and_callback_race_during_winding_down_only_wakes_after_sleep(kernel, clock):
    k = kernel
    entered, release = asyncio.Event(), asyncio.Event()

    async def submit(ctx, _):
        return AcceptedJob(remote_id="print-1", poll_after_seconds=1)

    async def poll(q):
        entered.set()
        await release.wait()
        return AcceptedJob(remote_id=q.remote_id, poll_after_seconds=1)

    turn, chat, provider = await launch(k, printer(submit, poll), answer("醒来后收到的成品回执"))
    cid = turn["result"]["remote_job"]
    k.lifecycle.request_sleep(
        SleepRequest(
            earliest_wake_at=clock.now() + timedelta(hours=1),
            latest_wake_at=clock.now() + timedelta(hours=1),
        )
    )
    assert k.lifecycle.state()["phase"] == "winding_down"
    clock.advance(seconds=1)
    active = asyncio.create_task(k.remote_jobs.poll_due())
    try:
        await asyncio.wait_for(entered.wait(), 2)
        assert not await k.remote_jobs.poll_due()
        assert not k.remote_jobs.receive(cid, finished(cost=None))["duplicate"]
        assert k.lifecycle.state()["phase"] == "sleeping"
        assert k.remote_jobs.receive(cid, finished(cost=29))["duplicate"]
        assert k.db.rows("SELECT DISTINCT state,actual FROM reservations WHERE id=?", (cid,)) == [
            {"state": "unknown", "actual": None}
        ]
        await k.scheduler.step()
        assert len(provider.requests) == 1 and not k.outbox.list()
    finally:
        release.set()
        await active
    assert k.remote_jobs.next_at() is None
    clock.advance(seconds=3600)
    for _ in range(3):
        await k.scheduler.step()
        clock.advance(seconds=2)
    assert k.chat.snapshot(chat)["messages"][-1]["text"] == "醒来后收到的成品回执"
    assert last_tool(provider)["data"] == {"receipt": "printed-1"}
    assert k.db.rows("SELECT DISTINCT state,actual FROM reservations WHERE id=?", (cid,)) == [
        {"state": "settled", "actual": 29}
    ]


async def test_disabled_plugin_cannot_poll_but_original_receipt_remains_verifiable(kernel, clock):
    k = kernel

    async def submit(ctx, _):
        return AcceptedJob(remote_id="print-1", poll_after_seconds=1)

    async def poll(q):
        pytest.fail("已停用的旧代码不能查询远端")

    turn, _, provider = await launch(k, printer(submit, poll), answer("原订单已核对"))
    work = k.lifecycle.state()["work"][0]["id"]
    switch(k, "printjob", False)
    clock.advance(seconds=2)
    assert await k.remote_jobs.poll_due()
    assert k.remote_jobs.next_at() is None
    info = k.recovery.inspect(work)["record"]["remote_job"]
    assert info["state"] == "held" and info["polls"] == 0
    resolution = WorkResolution(
        outcome="succeeded",
        detail="打印服务由管理员核对",
        tool_result=finished().result,
        remote_id="print-1",
        cost_micro_usd=29,
    )
    with pytest.raises(Conflict):
        k.recovery.resolve(work, resolution.model_copy(update={"remote_id": "other"}))
    assert not k.recovery.resolve(work, resolution)["duplicate"]
    assert k.recovery.resolve(work, resolution)["duplicate"]
    saved = k.recovery.inspect(work)["record"]["remote_job"]
    assert saved["receipt_source"] == "operator" and saved["review_detail"] == resolution.detail
    assert (await k.scheduler.step())["activity_id"] == turn["activity_id"]
    assert "printjob__run" not in {t.name for t in provider.requests[-1].tools}


async def test_poll_spends_active_root_time_but_waiting_for_due_time_does_not(kernel, clock):
    k = kernel
    setting(k, "execution", max_seconds=4)
    submits, queries = [], []

    async def submit(ctx, _):
        submits.append(ctx.invocation_key)
        return AcceptedJob(remote_id="print-1", poll_after_seconds=900)

    async def poll(query):
        queries.append(query.invocation_key)
        if len(queries) == 1:
            clock.advance(seconds=4)
            return AcceptedJob(remote_id="print-1", poll_after_seconds=700)
        return finished()

    turn, _, provider = await launch(k, printer(submit, poll), answer("完成"))
    aid = turn["activity_id"]
    clock.advance(seconds=900)
    assert k.root_budgets.inspect(aid)["metrics"]["seconds"]["used"] == 0
    await k.remote_jobs.poll_due()
    clock.advance(seconds=700)
    await k.remote_jobs.poll_due()
    root = k.root_budgets.inspect(aid)
    assert root["metrics"]["seconds"]["used"] == 4
    assert root["blocks"][0]["metric"] == "seconds"
    assert len(queries) == len(submits) == len(provider.requests) == 1
    grant(k, aid, seconds=8)
    k.remote_jobs.retry(k.lifecycle.state()["work"][0]["id"])
    await k.remote_jobs.poll_due()
    assert (await k.scheduler.step())["result"]["status"] == "completed"


async def test_stopping_runtime_cancels_only_outstanding_query_and_keeps_order(kernel, clock):
    k = kernel
    entered = asyncio.Event()

    async def submit(ctx, _):
        return AcceptedJob(remote_id="print-1", poll_after_seconds=1)

    async def poll(q):
        entered.set()
        await asyncio.Event().wait()

    turn, _, provider = await launch(k, printer(submit, poll))
    clock.advance(seconds=1)
    timers = asyncio.create_task(k.run_timers())
    await asyncio.wait_for(entered.wait(), 2)
    k.stop()
    await asyncio.wait_for(timers, 2)
    info = k.recovery.inspect(k.lifecycle.state()["work"][0]["id"])
    job = info["record"]["remote_job"]
    assert job["state"] == "waiting" and job["polls"] == 1 and job["remote_id"] == "print-1"
    assert info["work"]["status"] == "running" and len(provider.requests) == 1
    assert k.activities.get(turn["activity_id"])["status"] == "waiting"


async def test_late_receipt_for_forgotten_context_settles_cost_without_restoring_content(kernel):
    from test_outreach import source

    k = kernel

    async def submit(ctx, _):
        return AcceptedJob(remote_id="private-order-1")

    async def cancel(_):
        pytest.fail("已遗忘的原单不能再发往服务")

    k.plugins.register(printer(submit, cancel=cancel))
    aid = configured(k, ScriptedProvider())
    private = source(k, "只用于这次工作的资料")
    k.memory.select_refs(aid, [{"id": private["id"], "revision": 1}])
    with pytest.raises(JobPending) as exc:
        await k.plugins.execute(
            aid, "order-key", ToolCall(id="p", name="printjob__run", arguments={})
        )
    cid = str(exc.value)
    k.memory.forget(private["id"], 1)
    work = k.db.rows("SELECT work_id FROM tool_calls WHERE id=?", (cid,))[0]["work_id"]
    assert not k.recovery.inspect(work)["record"]["remote_job"]["can_request_cancel"]
    with pytest.raises(Conflict, match="原订单号"):
        await k.remote_jobs.cancel(work)
    receipt = JobReceipt(
        remote_id="private-order-1",
        outcome="succeeded",
        result=ToolResult(data={"text": "应随依据清除的内容"}),
        cost_micro_usd=9,
    )
    assert not k.remote_jobs.receive(cid, receipt)["duplicate"]
    assert k.remote_jobs.receive(cid, receipt)["duplicate"]
    assert k.db.rows("SELECT result,status FROM tool_calls WHERE id=?", (cid,)) == [
        {"result": None, "status": "invalidated"}
    ]
    assert k.db.rows(
        "SELECT remote_id,cost_micro_usd FROM remote_jobs WHERE call_id=?", (cid,)
    ) == [{"remote_id": None, "cost_micro_usd": 9}]
    with pytest.raises(ContextInvalidated):
        await k.agent.run(aid)
    assert not k.outbox.list()


async def test_rejection_releases_fees_and_cancelled_job_returns_its_real_outcome(kernel):
    k = kernel
    keys = []

    async def submit(ctx, _):
        keys.append(ctx.invocation_key)
        if len(keys) == 1:
            raise ToolRejected("未提交")
        return JobReceipt(
            remote_id="print-1",
            outcome="cancelled",
            result=ToolResult(ok=False, error="原订单由委托人取消"),
            cost_micro_usd=4,
        )

    k.plugins.register(printer(submit))
    aid = configured(k, ScriptedProvider())
    op = ToolCall(id="p", name="printjob__run", arguments={})
    assert not (await k.plugins.execute(aid, "rejected", op)).ok
    cancelled = await k.plugins.execute(aid, "accepted", op)
    assert not cancelled.ok and "取消" in cancelled.error
    assert (await k.plugins.execute(aid, "accepted", op)) == cancelled
    assert keys == ["rejected", "accepted"]
    assert k.root_budgets.inspect(aid)["metrics"]["micro_usd"]["used"] == 4
    assert [r["status"] for r in k.db.rows("SELECT status FROM work ORDER BY rowid")] == [
        "failed",
        "cancelled",
    ]


@asynccontextmanager
async def serve_instance(path, clock, port):
    ready = asyncio.Event()
    app = create_app(path, "isolated-test-admin-token", clock=clock)

    class Server(uvicorn.Server):
        async def startup(self, sockets=None):
            await super().startup(sockets)
            ready.set()

    server = Server(uvicorn.Config(app, log_level="error", lifespan="on"))
    with socket.socket() as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", port))
        sock.listen()
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            await asyncio.wait_for(ready.wait(), 8)
            yield app.state.kernel, sock.getsockname()[1]
        finally:
            server.should_exit = True
            await asyncio.wait_for(task, 8)


def on_change(k, predicate):
    event = asyncio.Event()
    previous = k.notify

    def observe():
        previous()
        if predicate():
            event.set()

    k.notify = observe
    return event


async def process_phase(path, phase):
    from datetime import UTC, datetime

    from mkbot.runtime.clock import ManualClock

    clock = ManualClock(datetime(2026, 11, 6, 1, tzinfo=UTC))
    with closing(Kernel(Path(path), clock)) as k:
        if phase in ("submit", "cancel"):
            switch(k, "printjob", True)
            planned = ScriptedProvider(invoke("printjob__run", {"text": "跨进程原单"}))
            model(k, planned)
            chat = k.chat.create("印制周刊")["id"]
            send(k, chat, "等成品回执")
            turn = await k.scheduler.step()
            assert turn["result"]["status"] == "waiting" and len(planned.requests) == 1
            print(json.dumps({"activity": turn["activity_id"], "pid": os.getpid()}), flush=True)
            if phase == "cancel":
                work = rest(k, clock)["work"][0]["id"]
                await k.remote_jobs.cancel(work)
                raise AssertionError("父进程应在服务返回取消回执前中断此进程")
            os._exit(0)  # 模拟已持久化受理、尚未查询时进程消失，跳过所有关闭回调。
        resumed = ScriptedProvider(answer("原订单已核对"))
        k.models.register("primary", resumed)
        if phase == "recover-cancel":
            work = k.lifecycle.state()["work"][0]["id"]
            assert k.lifecycle.state()["phase"] == "winding_down"
            assert await k.remote_jobs.cancel(work) == {"state": "unknown", "outcome": None}
        clock.advance(seconds=5)
        assert await k.remote_jobs.poll_due()
        assert not resumed.requests
        if phase == "recover-cancel":
            assert k.lifecycle.state()["phase"] == "sleeping"
            assert k.recovery.inspect(work)["record"]["remote_job"]["cost_micro_usd"] == 3
            await k.scheduler.step()
            assert not resumed.requests and not k.outbox.list()
            clock.advance(seconds=3600)
            k.lifecycle.tick()
            k.lifecycle.finish_waking()
        turn = await k.scheduler.step()
        assert turn["result"]["status"] == "completed" and len(resumed.requests) == 1
        receipt = cancelled() if phase == "recover-cancel" else finished()
        assert last_tool(resumed) == receipt.result.model_dump()
        assert len([d for d in k.outbox.list() if d["status"] == "sent"]) == 1
        print(json.dumps({"activity": turn["activity_id"], "pid": os.getpid()}))


@pytest.mark.parametrize("cancel_in_flight", [False, True], ids=["pending", "cancel-in-flight"])
def test_new_python_process_resumes_accepted_job_after_abrupt_exit(
    tmp_path, peer, installed_printer, cancel_in_flight
):
    import mkbot

    path = tmp_path / "process"
    paths = [Path(__file__).parent, *installed_printer, Path(mkbot.__file__).resolve().parents[1]]
    env = os.environ | {"PYTHONPATH": os.pathsep.join(str(p) for p in paths), "PYTHONUTF8": "1"}
    command = (
        "import asyncio,sys; from test_remote_jobs import process_phase; "
        "asyncio.run(process_phase(*sys.argv[1:]))"
    )

    def run(phase):
        result = subprocess.run(
            [sys.executable, "-c", command, str(path), phase],
            env=env,
            cwd=tmp_path,
            capture_output=True,
            encoding="utf-8",
            timeout=30,
        )
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)

    if cancel_in_flight:
        peer.hold_cancel = True
        with subprocess.Popen(
            [sys.executable, "-c", command, str(path), "cancel"],
            env=env,
            cwd=tmp_path,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding="utf-8",
        ) as child:
            try:
                assert peer.cancel_seen.wait(15), "本机对端未收到取消申请"
                assert peer.receipt.outcome == "cancelled"
                with closing(sqlite3.connect(path / "mkbot.sqlite3")) as conn:
                    assert (
                        conn.execute(
                            "SELECT state FROM remote_job_controls WHERE kind='cancel'"
                        ).fetchone()[0]
                        == "sending"
                    )
                    assert (
                        conn.execute("SELECT phase FROM characters").fetchone()[0] == "winding_down"
                    )
                child.kill()
                out, err = child.communicate(timeout=10)
                assert child.returncode and "Traceback" not in err
                start = json.loads(out)
            finally:
                if child.poll() is None:
                    child.kill()
                peer.release_cancel.set()
        finish = run("recover-cancel")
        cancel_path, key, payload = peer.cancels[0]
        assert cancel_path == "/jobs/print-1/cancel" and key != peer.posts[0][0]
        assert payload == {"original_invocation": peer.posts[0][0]} and len(peer.cancels) == 1
    else:
        start = run("submit")
        assert len(peer.posts) == 1 and not peer.queries
        peer.done = True
        finish = run("resume")
    assert start["pid"] != finish["pid"] and start["activity"] == finish["activity"]
    assert len(peer.posts) == len(peer.queries) == 1 and peer.posts[0][0] == peer.queries[0][1]


@pytest.mark.parametrize("already_printed", [False, True])
async def test_live_admin_cancels_one_http_order_and_winds_down_on_actual_status(
    tmp_path, clock, peer, installed_printer, already_printed
):
    async with serve_instance(tmp_path / "http-cancel", clock, 0) as (k, port):
        switch(k, "printjob", True)
        planned = ScriptedProvider(invoke("printjob__run", {"text": "周报"}))
        model(k, planned)
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}",
            trust_env=False,
            headers={"Authorization": "Bearer isolated-test-admin-token"},
        ) as client:
            chat = (await client.post("/api/chat/conversations", json={})).json()["id"]
            accepted = on_change(k, lambda: k.remote_jobs.next_at() is not None)
            message = await client.post(
                f"/api/chat/conversations/{chat}/messages",
                json={"request_id": "edition", "text": "请印周报"},
            )
            assert message.status_code == 201
            await asyncio.wait_for(accepted.wait(), 5)
            wake = timestamp(clock.now() + timedelta(hours=1))
            state = (
                await client.post(
                    "/api/lifecycle/sleep",
                    json={
                        "earliest_wake_at": wake,
                        "latest_wake_at": wake,
                    },
                )
            ).json()
            assert state["phase"] == "winding_down"
            route = "/api/work/" + state["work"][0]["id"]
            peer.done = already_printed
            result = await client.post(route + "/cancel-remote")
            expected = finished() if already_printed else cancelled()
            assert result.json() == {"state": "finished", "outcome": expected.outcome}
            assert (await client.post(route + "/cancel-remote")).json() == result.json()
            record = (await client.get(route)).json()["record"]["remote_job"]
            assert (record["receipt_source"], record["cost_micro_usd"]) == (
                "cancel",
                expected.cost_micro_usd,
            )
            assert (await client.get("/api/status")).json()["phase"] == "sleeping"
            assert len(planned.requests) == len(peer.cancels) == len(peer.posts) == 1
            assert not peer.queries and not k.outbox.list()


async def test_http_worker_reopens_the_same_order_without_a_model_or_manual_tick(
    tmp_path, clock, peer, installed_printer, monkeypatch
):
    path = tmp_path / "live"
    async with serve_instance(path, clock, 0) as (k, port):
        base = f"http://127.0.0.1:{port}"
        monkeypatch.setenv("MKBOT_PRINTER_CALLBACK_BASE", base)
        async with httpx.AsyncClient(base_url=base, trust_env=False) as client:
            admin = {"Authorization": "Bearer isolated-test-admin-token"}
            switch(k, "printjob", True)
            before = ScriptedProvider(invoke("printjob__run", {"text": "一份周刊"}))
            model(k, before)
            chat = (await client.post("/api/chat/conversations", headers=admin, json={})).json()[
                "id"
            ]
            route = f"/api/chat/conversations/{chat}"
            accepted = on_change(k, lambda: k.remote_jobs.next_at() is not None)
            sent = await client.post(
                route + "/messages",
                headers=admin,
                json={"request_id": "live-order", "text": "请印一份周刊"},
            )
            assert sent.status_code == 201, sent.text
            await asyncio.wait_for(accepted.wait(), 6)
            assert len(peer.posts) == len(before.requests) == 1
    async with (
        serve_instance(path, clock, port) as (k, _),
        httpx.AsyncClient(base_url=base, trust_env=False) as client,
    ):
        after = ScriptedProvider(answer("周刊已印好"))
        k.models.register("primary", after)
        queried = on_change(
            k,
            lambda: (
                len(peer.queries) == 1
                and k.remote_jobs.next_at() == timestamp(clock.now() + timedelta(seconds=12))
            ),
        )
        delivered = on_change(k, lambda: any(d["status"] == "sent" for d in k.outbox.list()))
        clock.advance(seconds=5)
        k.notify()
        await asyncio.wait_for(queried.wait(), 6)
        assert not after.requests and not k.outbox.list()
        key, order = peer.posts[0]
        assert peer.queries == [("/jobs/print-1", key)]
        token = {"Authorization": "Bearer " + order["token"]}
        assert (await client.get("/api/plugins", headers=token)).status_code == 401
        assert (
            await client.post(order["callback"], headers=admin, json=finished().model_dump())
        ).status_code == 401
        receipts = await asyncio.gather(
            *(
                client.post(order["callback"], headers=token, json=finished().model_dump())
                for _ in range(4)
            )
        )
        assert [r.status_code for r in receipts] == [200] * 4
        assert sum(not r.json()["duplicate"] for r in receipts) == 1
        await asyncio.wait_for(delivered.wait(), 6)
        messages = (await client.get(route, headers=admin)).json()["messages"]
        assert [m["text"] for m in messages if m["role"] == "assistant"] == ["周刊已印好"]
        assert len(peer.posts) == len(peer.queries) == len(after.requests) == 1
