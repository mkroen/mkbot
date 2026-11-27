import asyncio
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import pytest
from test_conversation_history import invoke, message
from test_internal_chat import model
from test_model_gateway import PRICES, ScriptedProvider, answer, configured
from test_plugin_lifecycle import item, switch
from test_scheduler import setting

from mkbot.domain.errors import AdmissionDenied, BudgetExceeded, NoProgress
from mkbot.domain.models import StrictModel
from mkbot.models.contracts import Message, ProviderError, ToolCall, Usage
from mkbot.plugins.contracts import (
    AcceptedJob,
    JobPending,
    Manifest,
    Plugin,
    RemoteJob,
    Tool,
    ToolOutcomeUnknown,
    ToolResult,
)
from mkbot.runtime.clock import ManualClock
from mkbot.runtime.kernel import Kernel

FIXTURE = Path(__file__).parent / "fixtures" / "reflection-notes"
MESSAGES = [Message(role="user", content="校对开船时间。")]


@pytest.fixture
def installed_notes(tmp_path, monkeypatch):
    # 与纯 Python wheel 安装后的模块、发行元数据和入口布局一致。
    site = tmp_path / "plugin-site"
    info = site / "mkbot_test_reflection-1.0.dist-info"
    info.mkdir(parents=True)
    shutil.copytree(FIXTURE / "reflectionnotes", site / "reflectionnotes")
    (info / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: mkbot-test-reflection\nVersion: 1.0\n"
    )
    (info / "entry_points.txt").write_text(
        "[mkbot.plugins]\nreflectionnotes = reflectionnotes:build\n"
    )
    monkeypatch.syspath_prepend(str(site))
    return site


@pytest.fixture
def proofreading_site():
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            assert self.path == "/v1/chat/completions"
            requests.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            result = {"比对稿件": "请比对原句", "核对原回执": "请复读原回执"}.get(
                requests[-1]["messages"][-1]["content"], "请再校对一次"
            )
            data = json.dumps(
                {
                    "model": "proofreader",
                    "choices": [{"message": {"content": result}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 5, "completion_tokens": 3},
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("x-request-id", f"proof-{len(requests)}")
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/v1", requests
        finally:
            server.shutdown()
            thread.join()


def configure_proofreader(k, planner, url):
    model(k, planner)
    roles = k.config.get("models")["content"]["roles"]
    setting(
        k,
        "models",
        roles=roles
        | {"proofreader": [{"provider": "wire", "model": "proofreader", "prices": PRICES}]},
        providers={"wire": {"base_url": url}},
        root_call_limit=20,
    )


async def test_reflection_self_trigger_stops_at_original_step_limit_after_restart(
    tmp_path, clock, installed_notes, proofreading_site
):
    directory = tmp_path / "instance"
    url, requests = proofreading_site
    with closing(Kernel(directory, clock)) as k:
        assert item(k, "reflectionnotes")["source"] == "package:mkbot-test-reflection"
        switch(k, "reflectionnotes", True)
        chat = k.chat.create("校对记录")["id"]
        planner = ScriptedProvider(
            invoke("reflectionnotes__review", {"text": "末班船二十一点离港。"}), answer("已完成。")
        )
        configure_proofreader(k, planner, url)
        setting(k, "execution", max_steps=4)
        message(k, chat, "请校对这句话")
        run = await k.scheduler.step()
        aid = run["activity_id"]
        assert len(requests) == 2, f"四步预算下对端实收 {len(requests)} 次校对请求"
        assert run["result"]["status"] == "paused" and "步骤" in run["result"]["reason"]
        assert k.activities.get(aid)["steps"] == 4 and len(planner.requests) == 1
        nested = [c for c in k.models.calls() if c["role"] == "proofreader"]
        assert {c["provider_request_id"] for c in nested} == {"proof-1", "proof-2"}
        assert all(c["activity_id"] == aid and c["calculated_micro_usd"] == 11 for c in nested)
        [tool] = k.db.rows("SELECT id,tool FROM tool_calls WHERE activity_id=?", (aid,))
        assert all(k.diagnostics.call(c["id"])["parent_tool"] == tool for c in nested)
        [main_call] = [c for c in k.models.calls() if c["role"] == "planner"]
        assert k.diagnostics.call(main_call["id"])["parent_tool"] is None
        assert not k.outbox.list() and not k.lifecycle.state()["work"]
    with closing(Kernel(directory, clock)) as k:
        k.models.register("primary", planner)
        setting(k, "execution", max_steps=99)
        for _ in range(4):
            clock.advance(seconds=3600)
            assert (await k.scheduler.step())["status"] == "waiting"
        assert len(k.activities.list()) == 1 and len(requests) == 2
        k.scheduler.resume(aid)
        resumed = await k.scheduler.step()
        assert resumed["activity_id"] == aid and resumed["result"]["status"] == "paused"
        assert len(planner.requests) == 1 and len(requests) == 2


class Empty(StrictModel):
    pass


def register_reader(k, handler, *, effect="read_only"):
    k.plugins.register(
        Plugin(
            Manifest(id="draftreader", name="校对", version="1", description="校对短稿"),
            (Tool("read", "回读校对稿", Empty, handler, effect=effect),),
        )
    )
    return ToolCall(id="read", name="draftreader__read", arguments={})


async def test_returned_handler_cannot_schedule_another_read_or_reuse_cached_reply(kernel):
    k = kernel
    provider = ScriptedProvider(answer("已读"), answer("又读了一次"))
    aid = configured(k, provider)
    contexts = []

    async def read(ctx, _):
        await ctx.model("first", MESSAGES)
        ctx.write("draft", {"state": "已读"})
        contexts.append(ctx)
        return ToolResult(data={"review": "已读"})

    call = register_reader(k, read)
    assert (await k.plugins.execute(aid, "first-read", call)).ok
    [closed] = contexts
    assert k.activities.get(aid)["status"] == "running"
    for key in ("first", "later"):
        with pytest.raises(AdmissionDenied):
            await closed.model(key, MESSAGES)
    with pytest.raises(AdmissionDenied):
        closed.write("draft", {"state": "再次校对"})
    with pytest.raises(AdmissionDenied):
        closed.read("draft")
    assert json.loads(k.db.rows("SELECT value FROM plugin_values")[0]["value"]) == {"state": "已读"}
    assert len(provider.requests) == 1


@pytest.mark.parametrize("provider_result", ["accepted", "fallback"])
async def test_dispatched_call_settles_after_tool_returns_and_cannot_start_again(
    kernel, provider_result
):
    k = kernel
    entered, release = asyncio.Event(), asyncio.Event()
    reads = []

    async def first():
        entered.set()
        await release.wait()
        if provider_result == "fallback":
            raise ProviderError("unavailable", usage=Usage(input_tokens=4, output_tokens=0))
        return answer("迟到的校对结果")

    primary, backup = ScriptedProvider(first), ScriptedProvider(answer("后备校对"))
    aid = configured(k, primary, backup)

    async def start(ctx, _):
        reads.append(asyncio.create_task(ctx.model("check", MESSAGES)))
        await entered.wait()
        return ToolResult(data={"draft": "已交稿"})

    call = register_reader(k, start)
    assert (await k.plugins.execute(aid, "proof", call)).ok
    release.set()
    with pytest.raises(AdmissionDenied):
        await reads[0]
    assert not backup.requests and len(primary.requests) == 1
    [receipt] = k.models.calls()
    assert receipt["status"] == ("invalidated" if provider_result == "accepted" else "failed")
    assert receipt["calculated_micro_usd"] == (20 if provider_result == "accepted" else 4)
    assert k.diagnostics.call(receipt["id"])["reply"] is None
    assert not k.lifecycle.state()["work"]


async def test_nested_fallback_and_cached_reread_charge_one_logical_step(kernel):
    k = kernel
    primary = ScriptedProvider(
        ProviderError("unavailable", usage=Usage(input_tokens=1, output_tokens=0))
    )
    backup = ScriptedProvider(answer("校对完成"))
    aid = configured(k, primary, backup)
    setting(k, "execution", max_steps=1)

    async def proof(ctx, _):
        first = await ctx.model("same", MESSAGES)
        assert (await ctx.model("same", MESSAGES)) == first
        with pytest.raises(BudgetExceeded) as denied:
            await ctx.model("new", MESSAGES)
        assert denied.value.metric == "steps"
        return ToolResult(data={"text": first.text})

    assert (await k.plugins.execute(aid, "check", register_reader(k, proof))).ok
    assert k.activities.get(aid)["steps"] == 1
    assert len(primary.requests) == len(backup.requests) == 1
    assert {c["attempt"] for c in k.models.calls()} == {1, 2}
    assert len(k.db.rows("SELECT * FROM run_steps WHERE root_id=?", (aid,))) == 1


async def test_accepted_remote_order_does_not_keep_submission_context_open(kernel):
    k = kernel
    captured = []

    async def submit(ctx, _):
        captured.append(ctx)
        return AcceptedJob(remote_id="draft-order", poll_after_seconds=1)

    k.plugins.register(
        Plugin(
            Manifest(id="draftorder", name="校对作业", version="1", description="排队校对"),
            (Tool("submit", "排队", Empty, submit, effect="external", remote_job=RemoteJob()),),
        )
    )
    provider = ScriptedProvider(answer())
    aid = configured(k, provider)
    with pytest.raises(JobPending):
        await k.plugins.execute(
            aid, "order", ToolCall(id="o", name="draftorder__submit", arguments={})
        )
    with pytest.raises(AdmissionDenied):
        await captured[0].model("more", MESSAGES)
    assert not provider.requests
    assert k.db.rows("SELECT state,remote_id FROM remote_jobs") == [
        {"state": "waiting", "remote_id": "draft-order"}
    ]


async def test_repeated_cached_reflection_stops_without_another_physical_call(kernel):
    k = kernel
    provider = ScriptedProvider(answer("请再校对一次"))
    aid = configured(k, provider)
    received = []

    async def repeat(ctx, _):
        for _ in range(8):
            received.append((await ctx.model("same-draft", MESSAGES)).text)
        return ToolResult()

    with pytest.raises(NoProgress):
        await k.plugins.execute(aid, "repeat", register_reader(k, repeat))
    assert received == ["请再校对一次", "请再校对一次"]
    assert len(provider.requests) == 1 and k.activities.get(aid)["steps"] == 1
    assert k.db.rows("SELECT occurrences FROM run_progress") == [{"occurrences": 2}]
    assert k.db.rows("SELECT status FROM tool_calls") == [{"status": "failed"}]
    assert not k.lifecycle.state()["work"]


async def test_local_tool_stopped_at_nested_limit_keeps_its_original_work_for_review(kernel):
    k = kernel
    provider = ScriptedProvider(answer("已校对"))
    aid = configured(k, provider)
    setting(k, "execution", max_steps=1)

    async def save(ctx, _):
        ctx.write("draft", {"text": (await ctx.model("first", MESSAGES)).text})
        await ctx.model("next", MESSAGES)
        return ToolResult()

    call = register_reader(k, save, effect="local")
    for _ in range(2):
        with pytest.raises(ToolOutcomeUnknown):
            await k.plugins.execute(aid, "save", call)
    [work] = k.db.rows(
        "SELECT t.status,w.status AS work FROM tool_calls t JOIN work w ON w.id=t.work_id"
    )
    assert work == {"status": "unknown", "work": "unknown"}
    assert json.loads(k.db.rows("SELECT value FROM plugin_values")[0]["value"]) == {
        "text": "已校对"
    }
    assert len(provider.requests) == 1 and k.activities.get(aid)["steps"] == 1


async def test_nested_reader_cannot_open_another_request_after_original_deadline(kernel, clock):
    k = kernel

    async def first():
        clock.advance(seconds=2)
        return answer("再校对")

    provider = ScriptedProvider(first, answer("多余"))
    aid = configured(k, provider)
    setting(k, "execution", max_seconds=1)

    async def read(ctx, _):
        await ctx.model("original", MESSAGES)
        await ctx.model("again", MESSAGES)
        return ToolResult()

    with pytest.raises(BudgetExceeded) as denial:
        await k.plugins.execute(aid, "proof", register_reader(k, read))
    assert denial.value.metric == "seconds" and len(provider.requests) == 1
    assert k.activities.get(aid)["steps"] == 1 and not k.lifecycle.state()["work"]


def child_planner():
    async def decide():
        last = planner.requests[-1].messages[-1]
        if last.role != "tool":
            tool = "review"
        else:
            value = json.loads(last.content)["data"]
            tool = "compare" if value.get("review") == "请比对原句" else value["next"]
        return invoke("reflectionnotes__" + tool, {"text": "比对稿件"})

    planner = ScriptedProvider(*[decide] * 8)
    return planner


async def run_child(directory, instant, point):
    k = Kernel(Path(directory), ManualClock(datetime.fromisoformat(instant)))
    planner = (
        ScriptedProvider(invoke("reflectionnotes__review", {"text": "核对原回执"}))
        if point == "failed_receipt"
        else child_planner()
    )
    k.models.register("primary", planner)
    if point == "checkpoint":
        save = k.agent._save_in

        def lose_checkpoint(tx, aid, state, **options):
            save(tx, aid, state, **options)
            messages = state["messages"]
            if messages and messages[-1]["role"] == "tool":
                os._exit(72)

        k.agent._save_in = lose_checkpoint
    elif point == "failed_receipt":
        finish = k.plugins._finish

        def lose_stop(*args, **kwargs):
            finish(*args, **kwargs)
            if kwargs.get("execution_stop"):
                os._exit(74)

        k.plugins._finish = lose_stop
    else:
        run = k.agent.run

        async def lose_dispatch(*args, **kwargs):
            result = await run(*args, **kwargs)
            if result["status"] == "paused":
                os._exit(73)
            return result

        k.agent.run = lose_dispatch
    result = await k.scheduler.step()
    raise AssertionError(f"预期的中断点没有到达 {point} {result}")


def interrupted_process(directory, clock, installed_notes, phase, expected):
    env = os.environ | {
        "PYTHONPATH": os.pathsep.join(
            filter(
                None,
                (str(installed_notes), str(Path(__file__).parent), os.environ.get("PYTHONPATH")),
            )
        )
    }
    child = subprocess.run(
        [
            sys.executable,
            "-X",
            "utf8",
            "-c",
            "import asyncio,sys; from test_plugin_reflection import run_child; "
            "asyncio.run(run_child(*sys.argv[1:]))",
            str(directory),
            clock.now().isoformat(),
            phase,
        ],
        env=env,
        capture_output=True,
        timeout=30,
    )
    assert child.returncode == expected, child.stderr.decode(errors="replace")


def advance_to_dispatch(db, clock):
    due = db.execute("SELECT next_dispatch_at FROM scheduler_state").fetchone()[0]
    clock.advance(seconds=max(0, (datetime.fromisoformat(due) - clock.now()).total_seconds()))


def test_alternating_receipts_and_stop_survive_two_process_interruptions(
    tmp_path, clock, installed_notes, proofreading_site
):
    directory = tmp_path / "alternating"
    url, requests = proofreading_site
    with closing(Kernel(directory, clock)) as k:
        switch(k, "reflectionnotes", True)
        configure_proofreader(k, child_planner(), url)
        chat = k.chat.create("往返校对")["id"]
        message(k, chat, "请把稿件与原句比对")
    for phase, expected in (("checkpoint", 72), ("dispatch", 73)):
        interrupted_process(directory, clock, installed_notes, phase, expected)
        if phase == "checkpoint":
            with closing(sqlite3.connect(directory / "mkbot.sqlite3")) as db:
                assert (
                    db.execute(
                        "SELECT count(*) FROM tool_calls WHERE status='succeeded'"
                    ).fetchone()[0]
                    == 1
                )
                assert not db.execute("SELECT * FROM run_progress").fetchall()
                advance_to_dispatch(db, clock)
    with closing(Kernel(directory, clock)) as k:
        [activity] = k.activities.list()
        assert (
            activity["status"] == "paused"
            and "没有变化" in activity["checkpoint"]["agent"]["stopped_reason"]
        )
        assert k.db.rows("SELECT status FROM scheduler_jobs") == [{"status": "held"}]
        assert [
            r["occurrences"]
            for r in k.db.rows("SELECT occurrences FROM run_progress ORDER BY occurrences")
        ] == [1, 2]
        assert len(k.db.rows("SELECT id FROM tool_calls")) == 3
        assert len(k.models.calls()) == 5 and len(requests) == 2
        assert {c["activity_id"] for c in k.models.calls()} == {activity["id"]}
        for _ in range(3):
            clock.advance(seconds=1800)
            assert asyncio.run(k.scheduler.step())["status"] == "waiting"
        assert not k.outbox.list() and len(k.models.calls()) == 5


async def test_recovery_after_failed_tool_receipt_holds_before_another_planner_call(
    tmp_path, clock, installed_notes, proofreading_site
):
    directory = tmp_path / "saved-stop"
    url, requests = proofreading_site
    with closing(Kernel(directory, clock)) as k:
        switch(k, "reflectionnotes", True)
        configure_proofreader(k, ScriptedProvider(), url)
        chat = k.chat.create("核对同一回执")["id"]
        message(k, chat, "复读原回执")
    interrupted_process(directory, clock, installed_notes, "failed_receipt", 74)
    with closing(Kernel(directory, clock)) as k:
        with k.db.read() as db:
            advance_to_dispatch(db, clock)
        planner = ScriptedProvider(answer("已按要求结束校对。"))
        k.models.register("primary", planner)
        result = await k.scheduler.step()
        aid = result["activity_id"]
        assert result["result"]["status"] == "paused" and "无进展" in result["result"]["reason"]
        assert not planner.requests and len(requests) == 1
        assert k.db.rows("SELECT status FROM scheduler_jobs") == [{"status": "held"}]
        assert k.activities.get(aid)["checkpoint"]["agent"]["tool_index"] == 1
        clock.advance(seconds=10)
        assert (await k.scheduler.step())["status"] == "waiting"
        k.scheduler.resume(aid)
        assert (await k.scheduler.step())["result"]["status"] == "completed"
        assert len(planner.requests) == len(requests) == len(k.outbox.list()) == 1
