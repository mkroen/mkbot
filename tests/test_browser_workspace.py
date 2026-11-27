import asyncio
import json
import os
import shutil
import subprocess
import sys
import time
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Condition, Event, Thread
from uuid import uuid4

import httpx
import pytest
from test_conversation_history import invoke
from test_internal_chat import model
from test_model_gateway import ScriptedProvider, answer
from test_plugin_lifecycle import switch
from test_reading import last_tool, send
from test_scheduler import enable, setting
from test_skill_discovery import open_card

from mkbot.api.app import create_app
from mkbot.browser.chromium import BrowserUnavailable
from mkbot.browser.service import (
    LEASE_SECONDS,
    BrowserClick,
    BrowserOpen,
    BrowserReview,
    BrowserRevision,
    BrowserTransfer,
)
from mkbot.domain.errors import AdmissionDenied, Conflict
from mkbot.domain.models import ActivityRequest
from mkbot.models.contracts import ToolCall
from mkbot.plugins.contracts import ToolOutcomeUnknown
from mkbot.runtime.kernel import Kernel


class Controls:
    def __init__(self):
        self.binding = None
        self.clicked = []
        self.after_dispatch = None

    def open(self, url, audience, visible):
        self.binding = url, audience, bool(visible)

    def close(self):
        self.binding = None

    def check(self):
        if not self.binding:
            raise BrowserUnavailable("浏览器窗口已关闭")

    def perform(self, action, observation, control, authorize):
        self.check()
        authorize()
        if action == "observe":
            return {
                "text": "测试页",
                "title": "试页",
                "controls": [{"control": 1, "label": "加一次"}],
            }
        self.clicked.append(control)
        if self.after_dispatch:
            self.after_dispatch()
        return {"clicked": True}


def configure(k, url="http://localhost/", **fields):
    return k.browser.configure(
        BrowserOpen(expected_revision=k.browser.status()["revision"], url=url, **fields)
    )


def transfer(k, owner, activity_id=None):
    return k.browser.transfer(
        BrowserTransfer(
            expected_revision=k.browser.status()["revision"], owner=owner, activity_id=activity_id
        )
    )


async def call(k, aid, name, args, *, key=None):
    return await k.plugins.execute(
        aid, key or str(uuid4()), ToolCall(id=str(uuid4()), name=name, arguments=args)
    )


async def actor(k, audience=None):
    aid = k.activities.create(
        ActivityRequest(kind="plan", goal="核对工作页", conversation_id=audience)
    )["id"]
    k.activities.claim(aid)
    cards = (await call(k, aid, "skills__search", {"query": "浏览器工作区"})).data
    edition = dict(cards["matches"])["browser"]
    assert (await call(k, aid, "skills__open", {"skill_id": "browser", "edition": edition})).ok
    return aid


def target(view, number=1):
    return {"revision": view["revision"], "observation": view["observation"], "control": number}


async def test_lease_expiry_reacquisition_pause_and_audience(kernel, clock):
    k = kernel
    driver = k.browser.driver = Controls()
    with pytest.raises(ValueError, match="具体会话"):
        await configure(k, audience="*")
    await configure(k)
    alice, bob, private = await actor(k), await actor(k), await actor(k, "private:else")
    assert not (await call(k, alice, "browser__observe", {})).ok
    await transfer(k, "free")
    original = (await call(k, alice, "browser__observe", {})).data
    assert not (await call(k, bob, "browser__observe", {})).ok
    assert not (await call(k, private, "browser__observe", {})).ok
    with pytest.raises(Conflict, match="受众"):
        await transfer(k, "activity", private)
    clock.advance(seconds=LEASE_SECONDS)
    assert not (await call(k, alice, "browser__click", target(original))).ok
    fresh = (await call(k, bob, "browser__observe", {})).data
    assert fresh["revision"] > original["revision"]
    assert not (await call(k, alice, "browser__click", target(fresh))).ok
    k.lifecycle.pause(True)
    with pytest.raises(AdmissionDenied):
        await call(k, bob, "browser__click", target(fresh))
    k.lifecycle.pause(False)
    k.scheduler.request_pause(bob)
    assert not (await call(k, bob, "browser__click", target(fresh))).ok
    renewed = (await call(k, alice, "browser__observe", {})).data
    assert (await call(k, alice, "browser__click", target(renewed), key="click-once")).ok
    assert (await call(k, alice, "browser__click", target(renewed), key="click-once")).ok
    assert not (await call(k, alice, "browser__click", target(renewed))).ok
    assert driver.clicked == [1]


async def test_handoff_rejects_queued_click_and_drains_already_dispatched_click(kernel):
    k = kernel
    driver = k.browser.driver = Controls()
    await configure(k)
    a, b = await actor(k), await actor(k)
    await transfer(k, "activity", a)
    view = (await call(k, a, "browser__observe", {})).data
    entered, release = Event(), Event()

    def in_flight():
        entered.set()
        assert release.wait(8)

    driver.after_dispatch = in_flight
    dispatched = asyncio.create_task(call(k, a, "browser__click", target(view)))
    try:
        assert await asyncio.to_thread(entered.wait, 4)
        old = asyncio.create_task(call(k, a, "browser__click", target(view)))
        await asyncio.sleep(0)
        assert [v["state"] for v in k.browser.status()["actions"]] == ["queued", "applying"]
        giving = asyncio.create_task(transfer(k, "activity", b))
        await asyncio.sleep(0)
        assert k.browser.status()["state"] == "switching" and not giving.done()
    finally:
        release.set()
    assert (await dispatched).ok and not (await old).ok
    assert (await giving)["owner"] == b
    assert driver.clicked == [1]
    assert not (await call(k, a, "browser__click", target(view))).ok
    fresh = (await call(k, b, "browser__observe", {})).data
    assert (await call(k, b, "browser__click", target(fresh))).ok and driver.clicked == [1, 1]
    rows = k.browser.status()["actions"]
    assert [(r["actor"], r["state"]) for r in rows] == [
        (b, "succeeded"),
        (a, "rejected"),
        (a, "succeeded"),
    ]


async def test_disconnected_click_is_unknown_and_never_resent(tmp_path, clock):
    instance = tmp_path / "fault"
    with closing(Kernel(instance, clock)) as k:
        driver = k.browser.driver = Controls()
        await configure(k)
        aid = await actor(k)
        await transfer(k, "activity", aid)
        view = (await call(k, aid, "browser__observe", {})).data

        def broken():
            raise BrowserUnavailable("浏览器连接中断")

        driver.after_dispatch = broken
        with pytest.raises(ToolOutcomeUnknown):
            await call(k, aid, "browser__click", target(view), key="lost")
        assert k.browser.status()["state"] == "offline" and k.lifecycle.state()["phase"] == "awake"
        assert k.browser.status()["actions"][0]["state"] == "unknown" and driver.clicked == [1]
        assert k.lifecycle.state()["work"][0]["status"] == "unknown"
    with closing(Kernel(instance, clock)) as k:
        k.browser.driver = Controls()
        await transfer(k, "operator")
        assert not k.browser.driver.clicked
        assert k.browser.status()["actions"][0]["state"] == "unknown"
        assert k.lifecycle.state()["work"][0]["status"] == "unknown"
        work = k.lifecycle.state()["work"][0]["id"]
        saved = k.recovery.inspect(work)["record"]["browser_action"]
        k.browser.review(saved["id"], BrowserReview(clicked=True, detail="页面计数已增加一次"))
        assert k.recovery.inspect(work)["work"]["status"] == "succeeded"
        assert k.browser.status()["actions"][0]["state"] == "succeeded"
        assert not k.browser.driver.clicked


async def test_old_operator_click_can_be_reviewed_after_newer_clicks(kernel):
    k = kernel
    driver = k.browser.driver = Controls()
    await configure(k)
    attempt = BrowserClick(**target(await k.browser.observe()))

    def disconnect():
        raise BrowserUnavailable("窗口连接中断")

    driver.after_dispatch = disconnect
    with pytest.raises(ToolOutcomeUnknown):
        await k.browser.click(None, attempt, operator_key="original")
    driver.after_dispatch = None
    await configure(k)
    for index in range(16):
        button = BrowserClick(**target(await k.browser.observe()))
        await k.browser.click(None, button, operator_key=str(index))
    status = k.browser.status()
    assert status["pending_reviews"] == 1
    old = next(r for r in status["actions"] if r["state"] == "unknown")
    with pytest.raises(ValueError, match="核对依据"):
        BrowserReview(clicked=True, detail="   ")
    status = k.browser.review(old["id"], BrowserReview(clicked=True, detail="页面记录了首次点击"))
    assert status["pending_reviews"] == 0
    assert (await k.browser.click(None, attempt, operator_key="original"))["receipt"] == old["id"]
    assert len(driver.clicked) == 17


@pytest.mark.parametrize("change", ["disable", "budget", "unbind", "cancel"])
async def test_queued_effect_rechecks_all_authority_at_dispatch(kernel, clock, change):
    k = kernel
    driver = k.browser.driver = Controls()
    await configure(k)
    setting(k, "execution", max_seconds=3)
    aid = await actor(k)
    await transfer(k, "activity", aid)
    with k.db.transaction() as tx:
        k.root_budgets.start_clock_in(tx, aid)
    view = (await call(k, aid, "browser__observe", {})).data
    entered, release = Event(), Event()

    def wait_before_send():
        entered.set()
        assert release.wait(8)

    barrier = k.browser._submit(wait_before_send)
    changing = None
    try:
        assert await asyncio.to_thread(entered.wait, 4)
        click = asyncio.create_task(call(k, aid, "browser__click", target(view)))
        await asyncio.sleep(0)
        assert k.browser.status()["actions"][0]["state"] == "queued"
        if change == "disable":
            switch(k, "browser", False)
        elif change == "budget":
            clock.advance(seconds=4)
        elif change == "cancel":
            click.cancel()
            with pytest.raises(asyncio.CancelledError):
                await click
        else:
            changing = asyncio.create_task(
                k.browser.unbind(BrowserRevision(expected_revision=view["revision"]))
            )
            await asyncio.sleep(0)
    finally:
        release.set()
    await barrier
    if change != "cancel":
        assert not (await click).ok
    if changing:
        assert (await changing)["state"] == "closed"
    await k.browser._submit(lambda: None)
    assert not driver.clicked and k.browser.status()["actions"][0]["state"] == "rejected"
    if change == "cancel":
        [work] = k.db.rows(
            "SELECT w.status FROM work w JOIN tool_calls t ON t.work_id=w.id "
            "WHERE t.activity_id=? AND t.tool='browser__click'",
            (aid,),
        )
        assert work["status"] == "failed"


async def test_cancelled_caller_receives_the_dispatched_click_result_without_a_restart(kernel):
    k = kernel
    driver = k.browser.driver = Controls()
    await configure(k)
    aid = await actor(k)
    await transfer(k, "activity", aid)
    view = (await call(k, aid, "browser__observe", {})).data
    dispatched, release = Event(), Event()

    def await_acknowledgment():
        dispatched.set()
        assert release.wait(8)

    driver.after_dispatch = await_acknowledgment
    click = asyncio.create_task(
        call(k, aid, "browser__click", target(view), key="ack-after-cancel")
    )
    try:
        assert await asyncio.to_thread(dispatched.wait, 4)
        click.cancel()
        with pytest.raises(asyncio.CancelledError):
            await click
        [tool] = k.db.rows("SELECT work_id FROM tool_calls WHERE invocation_key='ack-after-cancel'")
        assert k.recovery.inspect(tool["work_id"])["work"]["status"] == "unknown"
    finally:
        release.set()
    await k.browser._submit(lambda: None)
    assert k.recovery.inspect(tool["work_id"])["work"]["status"] == "succeeded"
    k.activities.claim(aid)
    assert (await call(k, aid, "browser__click", target(view), key="ack-after-cancel")).ok
    assert driver.clicked == [1]


async def leave_browser_call(path, phase, url):
    path = Path(path)
    k = Kernel(path)
    if url == "fixture":
        k.browser.driver = Controls()
    await configure(k, "http://localhost/" if url == "fixture" else url)
    aid = await actor(k)
    await transfer(k, "activity", aid)
    view = (await call(k, aid, "browser__observe", {})).data
    original = k.browser.driver.perform

    def perform(action, observation, control, authorize):
        if phase == "queued":
            os._exit(42)
        result = original(action, observation, control, authorize)
        if url != "fixture":
            until = time.monotonic() + 5
            with httpx.Client(trust_env=False) as client:
                while not client.get(url + "events").json():
                    if time.monotonic() >= until:
                        raise AssertionError("测试网站没有收到点击")
                    time.sleep(0.05)
        (path / "effect").write_text("1", encoding="utf-8")
        if phase == "applying":
            os._exit(42)
        return result

    k.browser.driver.perform = perform
    # Both records are durable here, before the higher-level tool call completes.
    k.plugins._finish = lambda *args: os._exit(42)
    await call(k, aid, "browser__click", target(view), key="interrupted")
    raise AssertionError("子进程应在指定的执行边界退出")


def abrupt(path, phase, url="fixture"):
    import mkbot

    paths = [Path(__file__).parent, Path(mkbot.__file__).resolve().parents[1]]
    env = os.environ | {"PYTHONPATH": os.pathsep.join(map(str, paths)), "PYTHONUTF8": "1"}
    command = (
        "import asyncio,sys; from test_browser_workspace import leave_browser_call; "
        "asyncio.run(leave_browser_call(*sys.argv[1:]))"
    )
    result = subprocess.run(
        [sys.executable, "-c", command, str(path), phase, url],
        env=env,
        cwd=path.parent,
        capture_output=True,
        encoding="utf-8",
        timeout=40,
    )
    assert result.returncode == 42, result.stderr


@pytest.mark.parametrize("phase", ["queued", "confirmed"])
def test_restart_reconciles_confirmed_receipt_or_never_dispatched_work(tmp_path, phase):
    path = tmp_path / "interrupted-write"
    abrupt(path, phase)
    reached_browser = phase == "confirmed"
    assert (path / "effect").exists() == reached_browser
    with closing(Kernel(path)) as k:
        work = k.db.rows("SELECT work_id FROM tool_calls WHERE invocation_key='interrupted'")[0]
        info = k.recovery.inspect(work["work_id"])
        assert info["work"]["status"] == ("succeeded" if reached_browser else "failed")
        assert info["record"]["browser_action"]["state"] == (
            "succeeded" if reached_browser else "rejected"
        )
        assert k.browser.worker is None


class WebsiteClicks(list):
    def __init__(self):
        super().__init__()
        self.changed = Condition()

    def record(self, path):
        with self.changed:
            self.append(path)
            self.changed.notify_all()

    def expect(self, expected):
        with self.changed:
            assert self.changed.wait_for(lambda: len(self) >= len(expected), timeout=4)
            assert self == expected


@pytest.fixture
def page_server():
    clicks = WebsiteClicks()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/events":
                body = json.dumps(clicks).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            body = """<!doctype html><meta charset="utf-8"><title>周刊校样</title>
            <h1>本周校样</h1><p id="total"></p>
            <button>校对甲稿</button><button>校对乙稿</button><button>管理员签收</button>
            <script>
            const total = document.querySelector('#total');
            const render = () => total.textContent =
                '本页完成 ' + (localStorage.count || 0) + ' 次';
            render();
            document.querySelectorAll('button').forEach((b,i)=>b.onclick=()=>{
              localStorage.count = Number(localStorage.count || 0) + 1; render();
              fetch('/clicked/'+(i+1),{method:'POST'});
            });
            </script>""".encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            clicks.record(self.path)
            self.send_response(204)
            self.end_headers()

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/", clicks
        finally:
            server.shutdown()
            thread.join()


@pytest.fixture
def chrome():
    pytest.importorskip("playwright.sync_api", reason="浏览器实操需要 browser 可选依赖")
    if not (
        shutil.which("google-chrome")
        or shutil.which("google-chrome-stable")
        or Path("C:/Program Files/Google/Chrome/Application/chrome.exe").exists()
        or Path("/Applications/Google Chrome.app").exists()
    ):
        pytest.skip("本机未安装 Chrome")


async def test_real_chrome_rejects_old_clicks_and_preserves_human_ownership_after_restart(
    tmp_path, clock, chrome, page_server, monkeypatch
):
    url, clicks = page_server
    path = tmp_path / "real"
    token = "browser-workspace-test-token"

    def client(k):
        app = create_app(path, token, clock=clock)
        app.state.kernel = k
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://mkbot",
            headers={"Authorization": "Bearer " + token},
        )

    with closing(Kernel(path, clock)) as k:
        async with client(k) as admin:
            assert (
                await admin.post(
                    "/api/browser/open",
                    headers={"Authorization": "Bearer wrong"},
                    json={"expected_revision": 0, "url": url},
                )
            ).status_code == 401
            response = await admin.post(
                "/api/browser/open", json={"expected_revision": 0, "url": url}
            )
            assert response.status_code == 200, response.text
            a, b = await actor(k), await actor(k)
            await transfer(k, "activity", a)
            prior = (await call(k, a, "browser__observe", {})).data
            assert [x["label"] for x in prior["controls"]] == ["校对甲稿", "校对乙稿", "管理员签收"]
            ready, release = Event(), Event()
            perform = k.browser.driver.perform

            def before_dispatch(action, observation, control, authorize):
                def guard():
                    if action == "click":
                        ready.set()
                        assert release.wait(8)
                    return authorize()

                return perform(action, observation, control, guard)

            monkeypatch.setattr(k.browser.driver, "perform", before_dispatch)
            old = asyncio.create_task(call(k, a, "browser__click", target(prior)))
            try:
                assert await asyncio.to_thread(ready.wait, 4)
                giving = asyncio.create_task(transfer(k, "activity", b))
                await asyncio.sleep(0)
                assert k.browser.status()["state"] == "switching"
            finally:
                release.set()
            assert not (await old).ok and (await giving)["owner"] == b
            assert not clicks
            view = (await call(k, b, "browser__observe", {})).data
            assert (await call(k, b, "browser__click", target(view, 2))).ok
            fresh = (await call(k, b, "browser__observe", {})).data
            assert "本页完成 1 次" in fresh["text"]
            takeover = await admin.post(
                "/api/browser/control",
                json={"expected_revision": fresh["revision"], "owner": "operator"},
            )
            assert takeover.status_code == 200
            assert not (await call(k, b, "browser__click", target(fresh, 2))).ok
            stale = (await admin.post("/api/browser/observe")).json()
            await k.browser._submit(
                lambda: k.browser.driver.page.locator("button").first.evaluate(
                    "button => button.replaceWith(button.cloneNode(true))"
                )
            )
            replaced = await admin.post(
                "/api/browser/click", json=target(stale) | {"request_id": "replaced"}
            )
            assert replaced.status_code == 409
            await asyncio.to_thread(clicks.expect, ["/clicked/2"])
            human = (await admin.post("/api/browser/observe")).json()
            body = target(human, 3) | {"request_id": "review"}
            receipt = (await admin.post("/api/browser/click", json=body)).json()
            assert (
                receipt["clicked"]
                and (await admin.post("/api/browser/click", json=body)).json() == receipt
            )
            assert "本页完成 2 次" in (await admin.post("/api/browser/observe")).json()["text"]
            await asyncio.to_thread(clicks.expect, ["/clicked/2", "/clicked/3"])
    with closing(Kernel(path, clock)) as k:
        async with client(k) as admin:
            assert k.browser.status()["owner"] == "operator"
            assert (
                await admin.post(
                    "/api/browser/click", json=target(human, 3) | {"request_id": "old-view"}
                )
            ).status_code == 409
            assert "本页完成 2 次" in (await admin.post("/api/browser/observe")).json()["text"]
            assert (await admin.post("/api/browser/click", json=body)).json() == receipt
            assert clicks == ["/clicked/2", "/clicked/3"]
            await k.browser._submit(k.browser.driver.page.close)
            failure = await admin.post("/api/browser/observe")
            assert failure.status_code == 409 and k.browser.status()["state"] == "offline"
            assert k.lifecycle.state()["phase"] == "awake"
            await configure(k, url, audience="private:second")
            assert "本页完成 0 次" in (await admin.post("/api/browser/observe")).json()["text"]
            await k.browser._submit(
                k.browser.driver.page.goto, "data:text/html,<h1>unrelated-page-fixture</h1>"
            )
            outside = await admin.post("/api/browser/observe")
            assert outside.status_code == 409 and "unrelated-page-fixture" not in outside.text
            assert (
                await admin.post(
                    "/api/browser/close", json={"expected_revision": k.browser.status()["revision"]}
                )
            ).json()["state"] == "closed"


async def test_real_chrome_process_loss_after_website_received_click(tmp_path, chrome, page_server):
    url, clicks = page_server
    path = tmp_path / "lost-browser"
    await asyncio.to_thread(abrupt, path, "applying", url)
    with closing(Kernel(path)) as k:
        [row] = k.browser.status()["actions"]
        assert row["state"] == "unknown" and clicks == ["/clicked/1"]
        [work] = k.lifecycle.state()["work"]
        assert work["status"] == "unknown" and work["activity_id"] == row["actor"]
        await transfer(k, "operator")
        await k.browser.observe()
        k.browser.review(row["id"], BrowserReview(clicked=True, detail="测试网站记录了一次校对"))
        assert k.recovery.inspect(work["id"])["work"]["status"] == "succeeded"
        assert clicks == ["/clicked/1"]


async def test_real_chrome_private_chat_interrupts_browsing_and_original_activity_resumes(
    tmp_path, clock, chrome, page_server
):
    url, clicks = page_server
    path = tmp_path / "interrupted-browser"
    with closing(Kernel(path, clock)) as k:
        chat = k.chat.create()["id"]
        await configure(k, url)
        await transfer(k, "free")

        async def choose():
            return open_card(provider, "browser")

        async def interrupt():
            page = last_tool(provider)["data"]
            assert "本周校样" in page["text"]
            send(k, chat, "现在方便吗？")
            return invoke("browser__click", target(page, 2))

        provider = ScriptedProvider(
            invoke("skills__search", {"query": "浏览器工作区"}),
            choose,
            invoke("browser__observe", {}),
            interrupt,
        )
        enable(k, provider, debounce_seconds=0)
        aid = k.activities.create(
            ActivityRequest(kind="plan", origin="autonomous", goal="在自用工作区校对乙稿")
        )["id"]
        turn = await k.scheduler.step()
        assert turn["activity_id"] == aid and turn["result"]["yielded"] == "new_messages"
        assert not clicks and not k.browser.status()["actions"]
        earlier_revision = k.browser.status()["revision"]
    with closing(Kernel(path, clock)) as k:

        async def greet():
            request = provider.requests[-1]
            assert "browser__click" not in {t.name for t in request.tools}
            assert "本周校样" not in "".join(m.content for m in request.messages)
            return answer("现在方便。")

        async def observe_again():
            refusal = last_tool(provider)
            assert not refusal["ok"] and "控制权已变化" in refusal["error"]
            return invoke("browser__observe", {})

        async def resume():
            page = last_tool(provider)["data"]
            assert page["revision"] > earlier_revision and "本页完成 0 次" in page["text"]
            return invoke("browser__click", target(page, 2))

        provider = ScriptedProvider(greet, observe_again, resume, answer("乙稿已校对。"))
        k.models.register("primary", provider)
        clock.advance(seconds=1)
        front = await k.scheduler.step()
        assert front["activity_id"] != aid and front["result"]["status"] == "completed"
        assert [
            m["text"] for m in k.chat.snapshot(chat)["messages"] if m["role"] == "assistant"
        ] == ["现在方便。"]
        clock.advance(seconds=1)
        back = await k.scheduler.step()
        assert back["activity_id"] == aid and back["result"]["status"] == "completed"
        assert [(r["actor"], r["state"]) for r in k.browser.status()["actions"]] == [
            (aid, "succeeded")
        ]
        await asyncio.to_thread(clicks.expect, ["/clicked/2"])


async def test_chat_discovers_browser_reads_page_and_uses_click_receipt(kernel):
    k = kernel
    driver = k.browser.driver = Controls()
    chat = k.chat.create("校样委托")["id"]
    await configure(k, audience=chat)
    await transfer(k, "free")

    async def choose():
        return open_card(provider, "browser")

    async def activate():
        view = last_tool(provider)["data"]
        return invoke("browser__click", target(view))

    provider = ScriptedProvider(
        invoke("skills__search", {"query": "浏览器工作区"}),
        choose,
        invoke("browser__observe", {}),
        activate,
        answer("已校对。"),
    )
    model(k, provider)
    send(k, chat, "请在工作区校对一次")
    turn = await k.scheduler.step()
    assert turn["result"]["status"] == "completed" and driver.clicked == [1]
    result = last_tool(provider)["data"]
    assert result["receipt"] == k.browser.status()["actions"][0]["id"]
    assert k.browser.status()["owner"] == turn["activity_id"] and len(k.outbox.list()) == 1
