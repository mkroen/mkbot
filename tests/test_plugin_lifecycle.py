import asyncio
import json
import sqlite3
import sys
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import httpx
import pytest
from pydantic import ValidationError
from test_conversation_history import invoke
from test_internal_chat import model
from test_model_gateway import ScriptedProvider, answer, configured
from test_reading import last_tool, send

from mkbot.domain.errors import Conflict
from mkbot.domain.models import StrictModel
from mkbot.models.contracts import Message, ProviderError, ToolCall
from mkbot.plugins.contracts import Manifest, Plugin, Tool, ToolResult
from mkbot.runtime.kernel import Kernel
from mkbot.runtime.recovery import WorkResolution


class NoArguments(StrictModel):
    pass


def plugin(pid, version="1", *, requires=None, handler=None, external=False):
    async def observe(context, arguments):
        return ToolResult(data={"version": version})

    return Plugin(
        Manifest(
            id=pid,
            name=pid,
            version=version,
            description=f"{pid} 的能力 {version}",
            instructions=f"{pid} 的方法 {version}",
            requires=requires or {},
        ),
        (
            Tool(
                "run",
                "执行当前方法",
                NoArguments,
                handler or observe,
                effect="external" if external else "read_only",
            ),
        ),
    )


def item(k, pid):
    return next(r for r in k.plugins.catalog() if r["id"] == pid)


def switch(k, pid, active):
    return k.plugins.set_enabled(pid, active, item(k, pid)["revision"])


def test_conflicting_distribution_entry_points_are_visible_without_loading_either(
    tmp_path, clock, monkeypatch
):
    for dist in ("first", "second"):
        folder = tmp_path / f"{dist}-1.dist-info"
        folder.mkdir()
        (folder / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {dist}\nVersion: 1\n")
        (folder / "entry_points.txt").write_text(f"[mkbot.plugins]\ncolliding = {dist}:build\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    with closing(Kernel(tmp_path / "instance", clock)) as k:
        conflict = item(k, "colliding")
        assert conflict["status"] == "blocked" and "多个发行包" in conflict["reason"]
        assert conflict["revision"] is None and not conflict["tools"]
        assert "memory__recall" in k.plugins.offer()["bindings"]


async def test_installed_entry_point_stays_unimported_until_enabled_and_upgrades_across_restart(
    tmp_path, clock, monkeypatch
):
    site = tmp_path / "site"
    info = site / "garden_skill-1.dist-info"
    info.mkdir(parents=True)
    monkeypatch.syspath_prepend(str(site))

    def deploy(version):
        name = f"garden_release_{version}"
        (info / "METADATA").write_text(
            "Metadata-Version: 2.1\nName: garden-skill\n"
            f"Version: {version}\nSummary: Garden records\n",
            encoding="utf-8",
        )
        (info / "entry_points.txt").write_text(
            f"[mkbot.plugins]\ngarden = {name}:build\n", encoding="utf-8"
        )
        (site / f"{name}.py").write_text(
            "from mkbot.plugins.contracts import Plugin, Manifest, Tool, ToolResult\n"
            "from mkbot.domain.models import StrictModel\n"
            "class Args(StrictModel): pass\n"
            f"async def grow(ctx, args): return ToolResult(data={{'release': '{version}'}})\n"
            f"def build(): return Plugin(Manifest(id='garden', name='Garden', version='{version}', "
            "description='A garden tool', requires={'notebook':'>=0.1'}), "
            "(Tool('grow','Read the garden record',Args,grow),))\n",
            encoding="utf-8",
        )
        return name

    path = tmp_path / "instance"
    one = deploy("1")
    with closing(Kernel(path, clock)) as k:
        candidate = item(k, "garden")
        assert candidate["source"] == "package:garden-skill" and not candidate["enabled"]
        assert one not in sys.modules and "garden__grow" not in k.plugins.offer()["bindings"]
        assert switch(k, "garden", True)["status"] == "active"
        aid = configured(k, ScriptedProvider())
        call = ToolCall(id="g", name="garden__grow", arguments={})
        assert (await k.plugins.execute(aid, "previous", call)).data == {"release": "1"}
    two = deploy("2")
    with closing(Kernel(path, clock)) as k:
        assert item(k, "garden")["version"] == "2" and two in sys.modules
        k.activities.claim(aid)
        assert (await k.plugins.execute(aid, "previous", call)).data == {"release": "1"}
        assert (await k.plugins.execute(aid, "fresh", call)).data == {"release": "2"}
        switch(k, "notebook", False)
        assert item(k, "garden")["status"] == "blocked"
        assert "garden__grow" not in k.plugins.offer()["bindings"]
        assert not (await k.plugins.execute(aid, "blocked", call)).ok
        switch(k, "garden", False)
    three = deploy("3")
    with closing(Kernel(path, clock)) as k:
        assert item(k, "garden")["status"] == "disabled" and three not in sys.modules
        (info / "entry_points.txt").write_text(
            "[mkbot.plugins]\ngarden = missing_entry:build\n", encoding="utf-8"
        )
    with closing(Kernel(path, clock)) as k:
        with pytest.raises(Conflict, match="加载"):
            switch(k, "garden", True)
        assert "ModuleNotFoundError" in item(k, "garden")["reason"]
        assert "memory__recall" in k.plugins.offer()["bindings"]


async def test_restart_after_model_receipt_reuses_decision_and_rejects_withdrawn_tool(
    tmp_path, clock, monkeypatch
):
    path = tmp_path / "before-tools"
    with closing(Kernel(path, clock)) as k:
        aid = configured(
            k, ScriptedProvider(invoke("notebook__write", {"key": "x", "text": "原请求"}))
        )
        original = k.agent._save

        def crash(key, state, **kwargs):
            if state.get("pending"):
                raise SystemExit
            return original(key, state, **kwargs)

        monkeypatch.setattr(k.agent, "_save", crash)
        with pytest.raises(SystemExit):
            await k.agent.run(aid)
        assert k.db.rows("SELECT status FROM model_calls") == [{"status": "succeeded"}]
        assert not k.db.rows("SELECT * FROM tool_calls")
    with closing(Kernel(path, clock)) as k:
        switch(k, "notebook", False)
        provider = ScriptedProvider(answer())
        k.models.register("primary", provider)
        assert (await k.agent.run(aid))["status"] == "completed"
        assert len(provider.requests) == 1 and not last_tool(provider)["ok"]
        assert not k.db.rows("SELECT * FROM plugin_values")
        assert len(k.models.calls()) == 2


async def test_disabling_reader_between_model_and_tool_withdraws_schema_and_never_reads(
    tmp_path, clock
):
    path = tmp_path / "reader"
    with closing(Kernel(path, clock)) as k:
        chat = k.chat.create()["id"]
        asset = k.assets.store(chat, "日志.md", b"a" * 4000)
        send(k, chat, "请阅读文件最后一段", asset)

        async def disable():
            assert "reader__read" in {t.name for t in provider.requests[0].tools}
            assert "[分段阅读]" in provider.requests[0].messages[0].content
            switch(k, "reader", False)
            return invoke("reader__read", {"asset_id": asset["id"]})

        provider = ScriptedProvider(disable, answer("阅读已停用。"))
        model(k, provider)
        assert (await k.scheduler.step())["result"]["status"] == "completed"
        assert not last_tool(provider)["ok"] and "尚未执行" in last_tool(provider)["error"]
        request = provider.requests[1]
        assert not any(t.name.startswith("reader__") for t in request.tools)
        assert "[分段阅读]" not in request.messages[0].content
        attempts = k.db.rows("SELECT id FROM model_calls ORDER BY rowid")
        assert k.diagnostics.call(attempts[0]["id"])["plugins"]["reader"]["revision"] == 1
        assert "reader" not in k.diagnostics.call(attempts[1]["id"])["plugins"]
        receipt = k.db.rows("SELECT id,work_id FROM tool_calls WHERE status='cancelled'")[0]
        saved = k.diagnostics.tool(receipt["id"])
        assert saved["plugin_binding"]["revision"] == 1 and not saved["source_ref"]
        assert k.recovery.inspect(receipt["work_id"])["work"]["status"] == "cancelled"
        assert not k.db.rows("SELECT id FROM tool_calls WHERE status='succeeded'")
    with closing(Kernel(path, clock)) as k:
        assert item(k, "reader")["status"] == "disabled"
        assert k.diagnostics.tool(receipt["id"])["plugin_binding"] == saved["plugin_binding"]
        assert switch(k, "reader", True)["revision"] == 3
        assert "reader__read" in k.plugins.offer("chat", loaded=["reader"])["bindings"]


def test_transitive_dependencies_versions_missing_nodes_and_cycles(kernel):
    k = kernel
    k.plugins.register(plugin("leaf", requires={"middle": ">=1"}))
    k.plugins.register(plugin("middle", requires={"base": ">=1,<2"}))
    assert item(k, "leaf")["status"] == "blocked" and "base" in item(k, "leaf")["reason"]
    k.plugins.register(plugin("base"))
    pin = k.plugins.offer()["bindings"]["leaf__run"]
    assert pin["dependencies"] == {"base": ["1", 1], "middle": ["1", 1]}
    switch(k, "base", False)
    assert "leaf__run" not in k.plugins.offer()["bindings"]
    assert "[middle]" not in k.plugins.offer()["instructions"]
    switch(k, "base", True)
    k.plugins.upgrade(plugin("base", "2"), item(k, "base")["revision"])
    assert "需要 base" in item(k, "leaf")["reason"]
    k.plugins.upgrade(plugin("middle", "2", requires={"base": ">=2"}), 1)
    assert k.plugins.offer()["bindings"]["leaf__run"]["dependencies"]["base"] == ["2", 4]
    with pytest.raises(Conflict):
        k.plugins.upgrade(plugin("middle", "3"), 1)
    k.plugins.register(plugin("cycle_a", requires={"cycle_b": ""}))
    k.plugins.register(plugin("cycle_b", requires={"cycle_a": ""}))
    assert "循环" in item(k, "cycle_a")["reason"] and item(k, "cycle_b")["status"] == "blocked"
    assert "leaf__run" in k.plugins.offer()["bindings"]
    with pytest.raises(ValidationError):
        plugin("invalid", requires={"base": "oops"})


@pytest.mark.parametrize("change", ["upgrade", "toggle_dependency", "replace_method"])
async def test_old_decision_cannot_run_new_code_or_revived_dependency(kernel, change):
    k = kernel
    calls = []

    async def effect(context, args):
        calls.append(context.invocation_key)
        return ToolResult(data={"real": True})

    k.plugins.register(plugin("base"))
    k.plugins.register(plugin("expert", handler=effect, requires={"base": ">=1"}))
    method = Plugin(Manifest(id="method", name="方法", version="1", description="旧方法"), ())
    k.plugins.register(method)

    async def update():
        if change == "upgrade":
            k.plugins.upgrade(plugin("expert", "2", handler=effect, requires={"base": ">=1"}), 1)
        elif change == "toggle_dependency":
            switch(k, "base", False)
            switch(k, "base", True)
        else:
            k.plugins.upgrade(Plugin(method.manifest.model_copy(update={"version": "2"}), ()), 1)
        return invoke("expert__run", {})

    provider = ScriptedProvider(update, invoke("expert__run", {}), answer())
    aid = configured(k, provider)
    assert (await k.agent.run(aid))["status"] == "completed"
    receipts = k.db.rows("SELECT status,plugin_binding FROM tool_calls ORDER BY rowid")
    assert [r["status"] for r in receipts] == ["cancelled", "succeeded"]
    assert len(calls) == 1 and "尚未执行" in provider.requests[1].messages[-1].content
    assert json.loads(receipts[0]["plugin_binding"])["version"] == "1"


async def test_running_old_handler_finishes_with_original_version_after_upgrade(kernel):
    k, entered, release = kernel, asyncio.Event(), asyncio.Event()
    calls = []

    async def delayed(context, arguments):
        calls.append(context.invocation_key)
        entered.set()
        await release.wait()
        return ToolResult(data={"receipt": "original-v1"})

    k.plugins.register(plugin("printjob", handler=delayed, external=True))
    aid = configured(k, ScriptedProvider())
    call = ToolCall(id="once", name="printjob__run", arguments={})
    running = asyncio.create_task(k.plugins.execute(aid, "old", call))
    await asyncio.wait_for(entered.wait(), 5)
    try:
        switch(k, "printjob", False)
        k.plugins.upgrade(plugin("printjob", "2"), 2)
        job = item(k, "printjob")["work"][0]
        assert job["status"] == "running" and job["binding"]["version"] == "1"
    finally:
        release.set()
    assert (await running).data == {"receipt": "original-v1"}
    assert (await k.plugins.execute(aid, "old", call)).data == {"receipt": "original-v1"}
    assert calls == ["old"] and item(k, "printjob")["work"] == []
    assert k.recovery.inspect(job["work_id"])["record"]["plugin_binding"]["version"] == "1"


@pytest.fixture
def printer():
    receipts = {}
    submissions = []

    class Printer(BaseHTTPRequestHandler):
        def do_POST(self):
            key = self.headers["Idempotency-Key"]
            submissions.append(key)
            receipts[key] = {"receipt": f"printer-{len(submissions)}"}
            self.close_connection = True  # 服务端已受理，在客户端收到回执前断线。

        def do_GET(self):
            body = json.dumps(receipts[self.headers["Idempotency-Key"]]).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Printer) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/jobs", submissions
        finally:
            server.shutdown()
            thread.join()


async def test_absent_package_does_not_reissue_unknown_job_after_restart(tmp_path, clock, printer):
    path = tmp_path / "jobs"
    url, submitted = printer

    async def submit(context, arguments):
        async with httpx.AsyncClient(trust_env=False) as client:
            response = await client.post(url, headers={"Idempotency-Key": context.invocation_key})
            return ToolResult(data=response.json())

    with closing(Kernel(path, clock)) as k:
        k.plugins.register(plugin("printjob", handler=submit, external=True))
        aid = configured(k, ScriptedProvider(invoke("printjob__run", {})))
        assert (await k.agent.run(aid))["status"] == "blocked"
        switch(k, "printjob", False)
        job = item(k, "printjob")["work"][0]
    with closing(Kernel(path, clock)) as k:
        assert item(k, "printjob")["status"] == "missing"
        assert item(k, "printjob")["work"][0]["status"] == "unknown"
        key = k.recovery.inspect(job["work_id"])["record"]["invocation_key"]
        async with httpx.AsyncClient(trust_env=False) as client:
            receipt = (await client.get(url, headers={"Idempotency-Key": key})).json()
        k.recovery.resolve(
            job["work_id"],
            WorkResolution(
                outcome="succeeded",
                detail="取回原作业的收件号",
                tool_result=ToolResult(data=receipt),
            ),
        )
        provider = ScriptedProvider(answer("原作业已确认"))
        k.models.register("primary", provider)
        assert (await k.agent.run(aid))["status"] == "completed"
        assert last_tool(provider)["data"] == receipt == {"receipt": "printer-1"}
        assert "printjob__run" not in {t.name for t in provider.requests[0].tools}
        assert len(submitted) == 1 and len(k.db.rows("SELECT * FROM tool_calls")) == 1


async def test_binding_change_after_failed_attempt_gets_fresh_schema_and_preserves_budget(
    kernel, clock
):
    k = kernel
    provider = ScriptedProvider(ProviderError("server"), answer())
    aid = configured(k, provider)
    first = await k.agent.run(aid)
    assert first["status"] in ("paused", "waiting")
    switch(k, "notebook", False)
    clock.advance(seconds=30)
    assert (await k.agent.run(aid))["status"] == "completed"
    assert len(provider.requests) == 2
    assert "[随手记]" in provider.requests[0].messages[0].content
    assert "[随手记]" not in provider.requests[1].messages[0].content
    assert "notebook__write" not in {t.name for t in provider.requests[1].tools}
    assert [
        r["request_key"]
        for r in k.db.rows(
            "SELECT request_key FROM model_calls WHERE activity_id=? ORDER BY rowid", (aid,)
        )
    ] == [f"{aid}:decision:0", f"{aid}:decision:1"]
    assert len(k.db.rows("SELECT * FROM run_steps WHERE root_id=?", (aid,))) == 3


async def test_failed_tool_start_rolls_back_work_and_no_handler_runs(kernel):
    k = kernel
    aid = configured(k, ScriptedProvider())
    with k.db.transaction() as tx:
        tx.execute(
            "CREATE TRIGGER fail_plugin BEFORE INSERT ON tool_calls BEGIN "
            "SELECT RAISE(ABORT,'injected write fault'); END"
        )
    with pytest.raises(sqlite3.IntegrityError):
        await k.plugins.execute(
            aid,
            "once",
            ToolCall(
                id="write", name="notebook__write", arguments={"key": "draft", "text": "不能写入"}
            ),
        )
    assert not k.db.rows("SELECT * FROM work WHERE kind='tool'")
    assert not k.db.rows("SELECT * FROM plugin_values")


async def test_disabled_dependency_blocks_new_nested_model_spending(kernel):
    k = kernel
    entered, release = asyncio.Event(), asyncio.Event()

    async def delayed(context, args):
        entered.set()
        await release.wait()
        await context.model("next", [Message(role="user", content="下一次读取")])
        return ToolResult()

    k.plugins.register(plugin("nested", requires={"reader": ">=0.1"}, handler=delayed))
    provider = ScriptedProvider(answer())
    aid = configured(k, provider)
    task = asyncio.create_task(
        k.plugins.execute(aid, "one", ToolCall(id="job", name="nested__run", arguments={}))
    )
    await asyncio.wait_for(entered.wait(), 5)
    try:
        switch(k, "reader", False)
    finally:
        release.set()
    result = await task
    assert not result.ok and "依赖已变更" in result.error and provider.requests == []
    assert k.models.calls() == [] and not k.db.rows("SELECT id FROM reservations")


async def test_fallback_provider_only_receives_tools_still_enabled_at_dispatch(kernel, clock):
    k = kernel

    async def disable_while_waiting():
        switch(k, "notebook", False)
        raise ProviderError("server")

    primary = ScriptedProvider(disable_while_waiting, ProviderError("server"))
    backup = ScriptedProvider(answer("使用新清单"))
    aid = configured(k, primary, backup)
    result = await k.agent.run(aid)
    if result["status"] in ("waiting", "paused"):
        clock.advance(seconds=30)
        result = await k.agent.run(aid)
    assert result["status"] == "completed" and len(backup.requests) == 1
    assert "notebook__write" in {t.name for t in primary.requests[0].tools}
    assert "notebook__write" not in {t.name for t in backup.requests[0].tools}
    assert "[随手记]" not in backup.requests[0].messages[0].content
