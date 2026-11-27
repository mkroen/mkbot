"""Socket 另一端保存实际消息和图片，并能在保存以后切断响应连接。"""

import asyncio
import base64
import copy
import hmac
import json
import socket
import threading
from contextlib import closing
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient
from mkbot_channel_onebot.inbox import prepare_images, receive
from mkbot_channel_onebot.protocol import OneBotSettings, segment
from test_internal_chat import model, png
from test_memory import remember
from test_model_gateway import ScriptedProvider
from test_outreach import decision, proposal
from test_scheduler import choice, enable, setting

from mkbot.api.app import create_app
from mkbot.domain.errors import AdmissionDenied, Conflict, NotFound
from mkbot.domain.models import SleepRequest
from mkbot.runtime.clock import timestamp
from mkbot.runtime.kernel import Kernel
from mkbot.runtime.outreach_contracts import ContactPolicy, OutreachControl

ACCOUNT = "19001"
PEER = 21001
ADMIN = "onebot-local-test-manager"
SECRET = b"local-fixture-signature"
TOKEN = "local-fixture-action-token"


@pytest.fixture
def platform(clock, monkeypatch):
    monkeypatch.setenv("MKBOT_ONEBOT_SECRET", SECRET.decode())
    monkeypatch.setenv("MKBOT_ONEBOT_TOKEN", TOKEN)
    peer = SimpleNamespace(
        account=int(ACCOUNT),
        mode="ok",
        posts=[],
        requests=[],
        records={},
        conversions=[],
        voice_files={},
        media={},
        last=1000,
        clock=clock,
        release=threading.Event(),
        waiting=threading.Event(),
    )

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def respond(self, code, body, mime):
            self.send_response(code)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def envelope(self, data, *, status="ok", code=0):
            self.respond(
                200,
                json.dumps({"status": status, "retcode": code, "data": data}).encode(),
                "application/json",
            )

        def do_GET(self):
            key = self.path.split("?")[0]
            peer.requests.append(("GET", key, self.headers.get("Authorization")))
            if peer.mode == "hold_image":
                peer.waiting.set()
                peer.release.wait(timeout=5)
            if key == "/redirect":
                self.send_response(302)
                self.send_header("Location", peer.url + "/forbidden")
                self.end_headers()
            elif key in peer.media:
                self.respond(200, peer.media[key], "image/png")
            else:
                self.respond(404, b"", "text/plain")

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            auth = self.headers.get("Authorization")
            peer.requests.append(("POST", self.path, auth))
            if auth != "Bearer " + TOKEN:
                return self.respond(403, b"", "text/plain")
            if self.path == "/get_login_info":
                if peer.mode == "login_outage":
                    return self.respond(503, b"", "text/plain")
                if peer.mode == "hold_login":
                    peer.waiting.set()
                    peer.release.wait(timeout=5)
                return self.envelope({"user_id": peer.account})
            if self.path == "/get_msg":
                data = peer.records.get(body["message_id"])
                return (
                    self.envelope(data) if data else self.envelope(None, status="failed", code=100)
                )
            if self.path == "/get_record":
                peer.conversions.append(body)
                if peer.mode == "hold_record":
                    peer.waiting.set()
                    peer.release.wait(timeout=5)
                record = peer.voice_files.get(body["file"])
                if record and body["out_format"] == "wav":
                    return self.envelope(record)
                return self.envelope(None, status="failed", code=100)
            if self.path not in ("/send_group_msg", "/send_private_msg"):
                return self.respond(404, b"", "text/plain")
            if peer.mode == "reject":
                return self.envelope(None, status="failed", code=100)
            peer.last += 1
            mid = peer.last
            group = self.path == "/send_group_msg"
            peer.posts.append((self.path, body))
            stored = copy.deepcopy(body["message"])
            for i, item in enumerate(stored):
                if item["type"] == "image":
                    data = base64.b64decode(
                        item["data"]["file"].removeprefix("base64://"), validate=True
                    )
                    key = f"/media/{mid}-{i}"
                    peer.media[key] = data
                    item["data"] = {"file": key.rsplit("/", 1)[1], "url": peer.url + key}
            peer.records[mid] = {
                "message_id": mid,
                "message_type": "group" if group else "private",
                "group_id" if group else "target_id": body["group_id" if group else "user_id"],
                "time": int(clock.now().timestamp()),
                "sender": {"user_id": peer.account},
                "message": stored,
            }
            if peer.mode == "disconnect":
                self.connection.shutdown(socket.SHUT_RDWR)
                self.close_connection = True
                return
            if peer.mode == "timeout":
                peer.release.wait(timeout=3)
                self.close_connection = True
                return
            if peer.mode == "async":
                return self.envelope(None, status="async", code=1)
            if peer.mode == "missing":
                return self.envelope({"message_id": True})
            if peer.mode == "error":
                return self.respond(503, b"", "text/plain")
            return self.envelope({"message_id": mid})

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        peer.url = "http://127.0.0.1:" + str(server.server_port)
        worker = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )
        worker.start()
        try:
            yield peer
        finally:
            server.shutdown()
            worker.join(timeout=3)


def config(peer):
    return OneBotSettings(
        enabled=True, self_id=ACCOUNT, api_url=peer.url, media_origins=[peer.url], timeout_seconds=2
    )


def connect(k, peer):
    setting(k, "onebot", **config(peer).model_dump())


@pytest.mark.parametrize("socket_timeout", [False, True])
async def test_group_outage_and_timeout_survive_restart_and_send_one_recovered_reply(
    tmp_path, clock, platform, socket_timeout
):
    seen = []
    ready = False
    release = threading.Event()

    class Models(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            model = payload["model"]
            seen.append(model)
            if model == "backup" and not ready and socket_timeout:
                release.wait(timeout=4)
                return
            code = 503 if model == "primary" else 200 if ready else 408
            reply = {
                "choices": [{"message": {"content": "服务恢复后，这条群消息已收到"}}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 7},
            }
            data = json.dumps(reply if code == 200 else {}).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    directory = tmp_path / "outage-peer"
    with ThreadingHTTPServer(("127.0.0.1", 0), Models) as models:
        thread = threading.Thread(
            target=models.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )
        thread.start()
        k = Kernel(directory, clock)
        try:
            connect(k, platform)
            setting(k, "scheduler", enabled=True, autonomous_enabled=False, debounce_seconds=0)
            endpoints = {
                provider: {"base_url": f"http://127.0.0.1:{models.server_port}/v1"}
                for provider in ("primary", "backup")
            }
            prices = {"input_usd_per_million": "1", "output_usd_per_million": "2"}
            setting(
                k,
                "models",
                providers=endpoints,
                circuit_threshold=1,
                timeout_seconds=1,
                roles={
                    "planner": [{"provider": p, "model": p, "prices": prices} for p in endpoints]
                },
            )
            receive_at(k, platform, group=61001, mid=1, body="早先的请求")
            original = (await k.scheduler.step())["activity_id"]
            release.set()
            assert seen == ["primary", "backup"] and not platform.posts
            unknown = k.db.rows(
                "SELECT id FROM model_calls WHERE activity_id=? AND status='unknown'", (original,)
            )[0]["id"]
            k.close()
            k = Kernel(directory, clock)
            for i in range(10):
                receive_at(k, platform, group=61002, mid=i + 2, body=f"本群来信 {i}")
                await k.scheduler.step()
                assert await k.onebot.dispatch_once() is None
            assert seen == ["primary", "backup"] and not platform.posts
            ready = True
            clock.advance(seconds=61)
            recovered = await k.scheduler.step()
            assert (
                recovered["activity_id"] != original
                and recovered["result"]["status"] == "completed"
            )
            await asyncio.gather(k.onebot.dispatch_once(), k.onebot.dispatch_once())
            assert (
                k.db.rows("SELECT status FROM model_calls WHERE id=?", (unknown,))[0]["status"]
                == "unknown"
            )
            assert len(platform.posts) == 1 and platform.posts[0][1]["group_id"] == 61002
            assert any(
                s["data"].get("text") == "服务恢复后，这条群消息已收到"
                for s in platform.posts[0][1]["message"]
            )
            k.close()
            k = Kernel(directory, clock)
            assert await k.onebot.dispatch_once() is None and len(platform.posts) == 1
        finally:
            release.set()
            k.close()
            models.shutdown()
            thread.join()


def packet(clock, body="来信", *, group=None, mid=-7, sender=PEER, **extra):
    event = dict(
        post_type="message",
        message_type="private" if group is None else "group",
        self_id=int(ACCOUNT),
        user_id=sender,
        time=int(clock.now().timestamp()),
        message_id=mid,
        message=body,
    )
    if group is not None:
        event["group_id"] = group
    return event | extra


def signed(event):
    raw = json.dumps(event, ensure_ascii=False).encode()
    return {
        "content": raw,
        "headers": {
            "X-Signature": "sha1=" + hmac.new(SECRET, raw, "sha1").hexdigest(),
            "Content-Type": "application/json",
            "X-Self-ID": ACCOUNT,
        },
    }


def receive_at(k, peer, **fields):
    event = packet(k.clock, **fields)
    receive(k, config(peer), event)
    route = f"onebot:{ACCOUNT}:" + (
        "group:" + str(event["group_id"])
        if "group_id" in event
        else "private:" + str(event["user_id"])
    )
    return route


def test_signature_scope_retries_and_self_echo_across_restart(tmp_path, clock, platform):
    path = tmp_path / "channel"
    headers = {"Authorization": "Bearer " + ADMIN}
    url = "/channels/onebot/events"
    image = segment("image", file="stable-file", url=platform.url + "/media/logo?key=old")
    first = packet(clock, [segment("at", qq=ACCOUNT), image], group=31)
    with TestClient(create_app(path, ADMIN, clock=clock)) as client:
        assert client.post(url, **signed(first)).status_code == 503
        update = {"expected_revision": 1, "content": config(platform).model_dump()}
        assert client.put("/api/config/onebot", headers=headers, json=update).status_code == 200
        assert client.get("/api/channels/onebot").status_code == 401
        assert client.post(url, json=first, headers=headers).status_code == 401
        forged = signed(first)
        forged["content"] += b" "
        assert client.post(url, **forged).status_code == 401
        wrong = signed(first)
        wrong["headers"]["X-Self-ID"] = "999"
        assert client.post(url, **wrong).status_code == 403
        assert client.post(url, **signed(first | {"self_id": 999})).status_code == 422
        for item in [
            first,
            first,
            packet(clock, "[CQ:at,qq=all] 昨天 &#91;CQ:face,id=1&#93;", group=32),
            packet(clock),
            packet(clock, group=31, mid=-8, sender=int(ACCOUNT)),
            packet(clock, post_type="meta_event"),
        ]:
            res = client.post(url, **signed(item))
            assert (res.status_code, res.content) == (204, b""), res.text
        assert client.post(url, **signed(first | {"message": "冲突"})).status_code == 409
    with TestClient(create_app(path, ADMIN, clock=clock)) as client:
        image["data"]["url"] = platform.url + "/media/logo?key=new"
        assert client.post(url, **signed(first)).status_code == 204
        k = client.app.state.kernel
        inbox = k.inbox.list()
        assert len(inbox) == 4 and sum(x["status"] == "ignored" for x in inbox) == 1
        routes = client.get("/api/channels/conversations", headers=headers).json()
        assert {(r["kind"], r["peer"]) for r in routes if r["channel"] == "onebot"} == {
            ("private", str(PEER)),
            ("group", "31"),
            ("group", "32"),
        }
        direct = {
            r["conversation_id"]: r["payload"]["directed"]
            for r in inbox
            if r["status"] != "ignored"
        }
        assert sorted(direct.values()) == [False, True, True]
        assert all(
            row["sender_id"] == str(PEER) and row["source"] == "onebot-" + ACCOUNT
            for row in inbox
            if row["status"] != "ignored"
        )
        group32 = next(r for r in inbox if r["conversation_id"].endswith("group:32"))
        assert group32["payload"]["text"] == "@全体成员 昨天 [CQ:face,id=1]"
        assert "key=" not in json.dumps(inbox) and not k.models.calls() and not platform.requests
        assert not k.db.rows("SELECT * FROM chat_conversations WHERE id LIKE 'onebot:%'")


async def test_socket_webhook_drives_worker_and_only_quotes_own_conversation(
    tmp_path, clock, platform
):
    app = create_app(tmp_path / "live", ADMIN, clock=clock)
    ready, delivered = asyncio.Event(), asyncio.Event()

    class Server(uvicorn.Server):
        async def startup(self, sockets=None):
            await super().startup(sockets)
            ready.set()

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        server = Server(uvicorn.Config(app, log_level="error", lifespan="on"))
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            await asyncio.wait_for(ready.wait(), 8)
            k = app.state.kernel

            def on_sent(activity_id):
                k.on_sent(activity_id)
                delivered.set()

            k.outbox.on_sent = on_sent
            provider = ScriptedProvider(choice("reply", text="[CQ:at,qq=all] 是文字"))
            enable(k, provider, debounce_seconds=0, conversation_cooldown_seconds=0)
            connect(k, platform)
            addr = "http://127.0.0.1:" + str(sock.getsockname()[1])
            async with httpx.AsyncClient(base_url=addr, trust_env=False) as client:

                async def send(event):
                    return await client.post("/channels/onebot/events", **signed(event))

                event = packet(clock, "群里找你 [CQ:at,qq=19001]", group=35, mid=-14)
                result = await asyncio.gather(*(send(event) for _ in range(6)))
                assert [r.status_code for r in result] == [204] * 6
                await asyncio.wait_for(delivered.wait(), 6)
                assert len(provider.requests) == len(k.inbox.list()) == len(platform.posts) == 1
                [delivery] = k.outbox.list()
                mid = delivery["receipt"]["message_id"]
                assert platform.posts[0] == (
                    "/send_group_msg",
                    {
                        "group_id": 35,
                        "message": [
                            segment("reply", id="-14"),
                            segment("text", text="[CQ:at,qq=all] 是文字"),
                        ],
                    },
                )
                setting(k, "scheduler", enabled=False)
                for group in (35, 36):
                    assert (
                        await send(packet(clock, f"[CQ:reply,id={mid}] 后续", group=group, mid=88))
                    ).status_code == 204
                replies = {
                    r["conversation_id"]: r["payload"]["directed"]
                    for r in k.inbox.list()
                    if r["external_id"].endswith(":88")
                }
                assert replies == {
                    f"onebot:{ACCOUNT}:group:35": True,
                    f"onebot:{ACCOUNT}:group:36": False,
                }
        finally:
            server.should_exit = True
            await asyncio.wait_for(task, 8)


async def test_sleep_defers_media_and_model_then_attaches_verified_bytes_to_original_scope(
    kernel, platform, clock
):
    connect(kernel, platform)
    provider = ScriptedProvider(choice("reply", text="看到了图片"))
    setting(kernel, "scheduler", enabled=True, debounce_seconds=0, autonomous_enabled=False)
    model(kernel, provider, vision=True)
    raw = platform.media["/media/incoming"] = png()
    kernel.lifecycle.request_sleep(
        SleepRequest(
            earliest_wake_at=clock.now() + timedelta(hours=1),
            latest_wake_at=clock.now() + timedelta(hours=2),
        )
    )
    cid = receive_at(
        kernel, platform, body=[segment("image", file="in", url=platform.url + "/media/incoming")]
    )
    await kernel.scheduler.step()
    assert not platform.requests and not provider.requests and not kernel.outbox.list()
    kernel.lifecycle.wake()
    for _ in range(3):
        await kernel.scheduler.step()
        if provider.requests:
            break
        clock.advance(seconds=3)
    assert len(provider.requests) == 1
    image_ids = [img.asset_id for msg in provider.requests[0].messages for img in msg.images]
    [saved] = kernel.db.rows("SELECT * FROM onebot_media")
    assert (
        saved["state"] == "ready" and saved["locator"] is None and image_ids == [saved["asset_id"]]
    )
    assert kernel.assets.read(saved["asset_id"], cid) == raw
    with pytest.raises(NotFound):
        kernel.assets.read(saved["asset_id"], f"onebot:{ACCOUNT}:group:21")
    assert [r for r in platform.requests if r[0] == "GET"] == [("GET", "/media/incoming", None)]
    result = await kernel.onebot.dispatch_once()
    assert result["status"] == "sent" and result["receipt"]["kind"] == "private"
    assert platform.posts[0][0] == "/send_private_msg" and platform.posts[0][1]["user_id"] == PEER
    with kernel.db.transaction() as tx:
        kernel.memory.suppress_sources_in(tx, ["event:" + saved["event_id"]])
    with pytest.raises(NotFound):
        kernel.assets.read(saved["asset_id"], cid)
    assert kernel.db.rows("SELECT state,locator,asset_id FROM onebot_media") == [
        {"state": "withdrawn", "asset_id": None, "locator": None}
    ]


async def test_only_allowed_media_content_is_loaded_without_forwarding_token(kernel, platform):
    connect(kernel, platform)
    provider = ScriptedProvider(choice())
    setting(kernel, "scheduler", enabled=True, debounce_seconds=0, autonomous_enabled=False)
    model(kernel, provider, vision=True)
    received = [
        {"file": "opaque", "url": "http://unconfigured.invalid/x"},
        {"file": "redirect", "url": platform.url + "/redirect"},
        {"file": "base64://" + base64.b64encode(b"not an image").decode()},
        {"file": "base64://" + base64.b64encode(png()).decode()},
    ]
    receive_at(kernel, platform, body=[segment("image", **part) for part in received])
    assert (await kernel.scheduler.step())["result"]["status"] == "completed"
    assert [
        r["state"] for r in kernel.db.rows("SELECT state FROM onebot_media ORDER BY ordinal")
    ] == ["unavailable", "unavailable", "unavailable", "ready"]
    assert platform.requests == [("GET", "/redirect", None)]
    assert len([img for msg in provider.requests[0].messages for img in msg.images]) == 1
    assert "unconfigured.invalid" not in str(provider.requests)


@pytest.mark.parametrize("change", ["forget", "disable"])
async def test_withdrawal_during_download_stops_remaining_images(kernel, platform, change):
    connect(kernel, platform)
    platform.media["/image"] = png()
    image = segment("image", file="one", url=platform.url + "/image")
    cid = receive_at(kernel, platform, body=[image, image])
    activity = kernel.activities.claim(kernel.scheduler._claim_batch(cid))
    platform.mode = "hold_image"
    reading = asyncio.create_task(prepare_images(kernel, activity))
    try:
        assert await asyncio.to_thread(platform.waiting.wait, 3)
        if change == "forget":
            memory = remember(
                kernel,
                activity["trigger_event_ids"][0],
                kind="experience",
                text="对方发来图片",
                subjects=[f"onebot-{ACCOUNT}/{PEER}"],
            )
            kernel.memory.forget(memory["id"], memory["revision"])
        else:
            setting(kernel, "onebot", enabled=False)
    finally:
        platform.release.set()
        await reading
    assert platform.requests == [("GET", "/image", None)]
    assert not kernel.db.rows("SELECT * FROM assets")


@pytest.mark.parametrize("mode", ["disconnect", "timeout", "async", "missing", "error"])
async def test_ambiguous_response_reopens_only_original_work_via_platform_id(
    tmp_path, clock, platform, mode
):
    path = tmp_path / mode
    with closing(Kernel(path, clock)) as k:
        connect(k, platform)
        if mode == "timeout":
            setting(k, "onebot", timeout_seconds=0.25)
        route = receive_at(k, platform)
        did = k.outbox.enqueue("reply", route, {"text": "回信"})["id"]
        platform.mode = mode
        result = await k.onebot.dispatch_once()
        platform.release.set()
        assert (result["status"], result["attempts"]) == ("unknown", 1)
        with pytest.raises(AdmissionDenied):
            k.outbox.retry(did)
        work = result["work_id"]
    with closing(Kernel(path, clock)) as k:
        assert await k.onebot.dispatch_once() is None
        before = copy.deepcopy(platform.records[platform.last])
        for patch in [
            {"target_id": PEER + 1},
            {"sender": {"user_id": 33}},
            {"message_id": 4},
            {"message_type": "group"},
            {"time": before["time"] - 1},
            {"message": [segment("text", text="另一条内容")]},
            {"target_id": None},
        ]:
            platform.records[platform.last] = before | patch
            with pytest.raises(Conflict):
                await k.onebot.lookup(did, platform.last)
            assert k.outbox.get(did)["status"] == "unknown"
        platform.records[platform.last] = before
        item = await k.onebot.lookup(did, platform.last)
        assert (item["status"], item["work_id"], item["attempts"]) == ("sent", work, 1)
        assert item["receipt"]["confirmed_by"] == "operator_id+get_msg"
        assert (await k.onebot.lookup(did, platform.last))["receipt"] == item["receipt"]
        assert len(platform.posts) == 1


async def test_crash_after_durable_ack_settles_without_network_after_restart(
    tmp_path, clock, platform, monkeypatch
):
    path = tmp_path / "journal"
    with closing(Kernel(path, clock)) as k:
        connect(k, platform)
        did = k.outbox.enqueue("journal", receive_at(k, platform, group=71), {"text": "收据"})["id"]

        def stop(*args):
            raise RuntimeError("模拟进程退出")

        monkeypatch.setattr(k.onebot, "_settle_recorded", stop)
        with pytest.raises(RuntimeError, match="模拟"):
            await k.onebot.dispatch_once()
        assert k.outbox.get(did)["status"] == "sending"
        setting(k, "onebot", enabled=False)
        before = len(platform.requests)
    for _ in range(2):
        with closing(Kernel(path, clock)) as k:
            assert k.outbox.get(did)["receipt"]["message_id"] == platform.last
            assert k.outbox.get(did)["attempts"] == 1
            assert not await k.onebot.dispatch_once()
            assert (
                len(
                    [
                        r
                        for r in k.audit()
                        if r["event_type"] == "delivery.settled" and r["entity_id"] == did
                    ]
                )
                == 1
            )
    assert len(platform.requests) == before and len(platform.posts) == 1


async def test_original_account_preflight_and_only_proven_rejection_retries(
    kernel, platform, clock
):
    connect(kernel, platform)
    cid = receive_at(kernel, platform)
    did = kernel.outbox.enqueue("check-login", cid, {"text": "一条内容"})["id"]
    platform.account += 1
    assert (await kernel.onebot.dispatch_once())["attempts"] == 0
    assert await kernel.onebot.dispatch_once() is None and not platform.posts
    assert kernel.onebot.status()["deliveries"][0]["waiting_reason"]
    platform.account = int(ACCOUNT)
    platform.mode = "reject"
    clock.advance(seconds=31)
    failed = await kernel.onebot.dispatch_once()
    assert failed["status"] == "failed" and failed["attempts"] == 1
    platform.mode = "ok"
    assert await kernel.onebot.dispatch_once() is None
    kernel.onebot.retry(did)
    results = await asyncio.gather(kernel.onebot.dispatch_once(), kernel.onebot.dispatch_once())
    assert sorted(r["status"] for r in results if r) == ["sent"]
    assert kernel.outbox.get(did)["attempts"] == 2 and len(platform.posts) == 1
    assert len(kernel.db.rows("SELECT * FROM onebot_attempts WHERE delivery_id=?", (did,))) == 2


async def test_identical_unconfirmed_attempts_cannot_consume_each_others_receipt(kernel, platform):
    connect(kernel, platform)
    cid = receive_at(kernel, platform)
    platform.mode = "disconnect"
    one, two = [kernel.outbox.enqueue(str(i), cid, {"text": "相同"})["id"] for i in range(2)]
    await kernel.onebot.dispatch_once()
    await kernel.onebot.dispatch_once()
    with pytest.raises(Conflict, match="无法区分"):
        await kernel.onebot.lookup(one, platform.last)
    assert [kernel.outbox.get(x)["status"] for x in (one, two)] == ["unknown", "unknown"]


async def test_login_backoff_covers_new_deliveries_and_reopen(tmp_path, clock, platform):
    path = tmp_path / "offline"
    with closing(Kernel(path, clock)) as k:
        connect(k, platform)
        route = receive_at(k, platform)
        platform.account += 1
        for i in range(3):
            k.outbox.enqueue(f"queue-{i}", route, {"text": str(i)})
            await k.onebot.dispatch_once()
        assert len(platform.requests) == 1 and not platform.posts
    with closing(Kernel(path, clock)) as k:
        assert await k.onebot.dispatch_once() is None
        assert k.onebot.next_wait() == 30
        platform.account = int(ACCOUNT)
        clock.advance(seconds=31)
        for _ in range(3):
            assert (await k.onebot.dispatch_once())["status"] == "sent"
        assert [params["message"][0]["data"]["text"] for _, params in platform.posts] == [
            "0",
            "1",
            "2",
        ]
        assert k.onebot.next_wait() is None


@pytest.mark.parametrize("wake_seconds", [20, 80], ids=["wake-before-retry", "retry-during-sleep"])
async def test_account_outage_survives_sleep_and_restart_until_original_reply_is_checked(
    tmp_path, clock, platform, wake_seconds
):
    path = tmp_path / "sleeping-channel"
    provider = ScriptedProvider(choice(), decision(), choice("reply", text="醒来后看到留言了"))
    with closing(Kernel(path, clock)) as k:
        connect(k, platform)
        route = receive_at(k, platform, body="第一次联系", mid=80)
        enable(k, provider, debounce_seconds=0, conversation_cooldown_seconds=0)
        setting(k, "outreach", enabled=True)
        await k.scheduler.step()
        k.outreach.edit_target(
            route,
            ContactPolicy(
                expected_revision=0,
                enabled=True,
                label="测试私聊",
                quiet_enabled=False,
                after_message_minutes=0,
                allow_check_ins=True,
            ),
        )
        request = k.outreach.propose(proposal(k, route))
        await k.agent.run(request["activity_id"])
        draft = k.outreach.get(request["id"])
        platform.mode = "login_outage"
        assert (await k.onebot.dispatch_once())["status"] == "pending"
        failed_at = clock.now()
        retry_at = failed_at + timedelta(seconds=30)
        waiting = {"state": "cooldown", "reason": "渠道 HTTP 503", "retry_at": timestamp(retry_at)}
        assert k.onebot.status()["health"] == waiting
        k.outreach.cancel(
            draft["id"], OutreachControl(expected_revision=draft["revision"], reason="撤回问候")
        )
        [withdrawn] = k.onebot.status()["deliveries"]
        assert (withdrawn["status"], withdrawn["attempts"], withdrawn["due_at"]) == (
            "cancelled",
            0,
            None,
        )
        wake = failed_at + timedelta(seconds=wake_seconds)
        state = k.lifecycle.request_sleep(SleepRequest(earliest_wake_at=wake, latest_wake_at=wake))
        assert state["phase"] == "sleeping" and state["wake_at"] == timestamp(wake)
        receive_at(k, platform, body="请在醒来后回复", mid=81)
        await k.scheduler.step()
        assert await k.onebot.dispatch_once() is None
        assert len(provider.requests) == 2 and len(platform.requests) == 1

    clock.advance(seconds=wake_seconds - 1)
    with closing(Kernel(path, clock)) as k:
        k.models.register("primary", provider)
        state = k.lifecycle.state()
        assert state["phase"] == "sleeping" and state["wake_at"] == timestamp(wake)
        before_wake = "cooldown" if clock.now() < retry_at else "retry_due"
        assert k.onebot.status()["health"] == waiting | {"state": before_wake}
        await k.scheduler.step()
        assert k.onebot.next_wait() is None and await k.onebot.dispatch_once() is None
        assert len(provider.requests) == 2 and len(platform.requests) == 1
        clock.advance(seconds=1)
        await k.scheduler.step()
        assert k.lifecycle.state()["phase"] == "awake"
        assert any(
            row["event_type"] == "sleep.waking" and row["occurred_at"] == timestamp(wake)
            for row in k.audit()
        )
        [pending] = [row for row in k.outbox.list() if row["status"] == "pending"]
        assert len(provider.requests) == 3
        if wake < retry_at:
            assert await k.onebot.dispatch_once() is None and len(platform.requests) == 1
            clock.advance(seconds=(retry_at - clock.now()).total_seconds())
        assert k.onebot.status()["health"] == waiting | {"state": "retry_due"}
        assert (await k.onebot.dispatch_once())["attempts"] == 0
        next_try = clock.now() + timedelta(seconds=30)
        assert k.onebot.status()["health"] == waiting | {"retry_at": timestamp(next_try)}
        assert len(platform.requests) == 2 and not platform.posts
        platform.mode = "disconnect"
        clock.advance(seconds=30)
        ambiguous = await k.onebot.dispatch_once()
        assert (ambiguous["id"], ambiguous["status"]) == (pending["id"], "unknown")
        assert k.onebot.status()["health"] == {"state": "clear", "reason": None, "retry_at": None}
        assert len(platform.posts) == 1
        original_mid = platform.last

    with closing(Kernel(path, clock)) as k:
        assert await k.onebot.dispatch_once() is None
        settled = await k.onebot.lookup(pending["id"], original_mid)
        assert settled["status"] == "sent" and settled["receipt"]["message_id"] == original_mid
        assert [action for _, action, _ in platform.requests] == [
            "/get_login_info",
            "/get_login_info",
            "/get_login_info",
            "/send_private_msg",
            "/get_login_info",
            "/get_msg",
        ]
        assert len(platform.posts) == 1 and len(provider.requests) == 3


async def test_operator_health_uses_current_channel_settings_and_never_probes(kernel, platform):
    k = kernel
    assert k.onebot.status()["health"] == {"state": "disabled", "reason": None, "retry_at": None}
    connect(k, platform)
    route = receive_at(k, platform)
    k.outbox.enqueue("current-account", route, {"text": "保留原会话"})
    platform.account += 1
    await k.onebot.dispatch_once()
    assert k.onebot.status()["health"]["reason"] == "渠道登录账号与配置不符"
    setting(k, "onebot", enabled=False)
    assert k.onebot.status()["health"] == {"state": "disabled", "reason": None, "retry_at": None}
    setting(k, "onebot", enabled=True, self_id=str(platform.account))
    snapshot = k.onebot.status()
    assert snapshot["health"] == {"state": "clear", "reason": None, "retry_at": None}
    assert snapshot["deliveries"][0]["account"] == ACCOUNT
    assert snapshot["deliveries"][0]["waiting_reason"] is None
    assert await k.onebot.dispatch_once() is None and len(platform.requests) == 1


async def test_native_quote_reads_original_with_history_scope_and_suppression(kernel, platform):
    connect(kernel, platform)
    provider = ScriptedProvider(choice(), choice(), choice())
    enable(kernel, provider)
    receive_at(kernel, platform, body="另一个私聊的约定", mid=4)
    group = receive_at(kernel, platform, group=112, body="群里约定周一见", mid=3)
    receive_at(kernel, platform, group=112, body="[CQ:reply,id=4] 什么约定", mid=5)
    receive_at(kernel, platform, group=112, body="[CQ:reply,id=3] 几点见", mid=6)
    aid = kernel.scheduler._claim_batch(group)
    assert (await kernel.agent.run(aid))["status"] == "completed"

    def recent():
        body = next(
            m.content
            for m in provider.requests[-1].messages
            if m.content.startswith("当前会话的最近记录")
        )
        return {r["text"].strip(): r for r in json.loads(body.split("\n", 1)[1])}

    context = recent()
    assert "quoted_message" not in context["什么约定"]
    quote = context["几点见"]["quoted_message"]
    assert quote["text"] == "群里约定周一见"
    assert "另一个私聊的约定" not in str(provider.requests[-1])
    with kernel.db.transaction() as tx:
        kernel.memory.suppress_sources_in(tx, [quote["source_ref"]])
    receive_at(kernel, platform, group=112, body="[CQ:reply,id=3] 再确认", mid=7)
    assert (await kernel.agent.run(kernel.scheduler._claim_batch(group)))["status"] == "completed"
    assert "quoted_message" not in recent()["再确认"]


async def test_signed_group_mention_reads_a_peers_quoted_cancellation_after_eighty_posts(
    tmp_path, clock, platform
):
    path = tmp_path / "signed-group"
    with TestClient(create_app(path, ADMIN, clock=clock)) as client:
        connect(client.app.state.kernel, platform)
        events = [packet(clock, "[CQ:at,qq=all] 普通公告", group=71, mid=i) for i in range(1, 81)]
        request = packet(clock, f"[CQ:at,qq={ACCOUNT}] 请预约", group=71, mid=81, sender=PEER + 1)
        cancel = packet(clock, "[CQ:reply,id=81] 已取消预约", group=71, mid=82, sender=PEER + 2)
        events.extend(
            [request, cancel, cancel, packet(clock, "另一群的同号消息", group=72, mid=81)]
        )
        for event in events:
            assert client.post("/channels/onebot/events", **signed(event)).status_code == 204
    with closing(Kernel(path, clock)) as k:
        provider = ScriptedProvider(choice())
        enable(k, provider, max_batch_events=1)
        clock.advance(seconds=3)
        result = await k.scheduler.step()
        assert result["result"]["status"] == "completed"
        message = next(
            m.content
            for m in provider.requests[0].messages
            if m.content.startswith("当前会话的最近记录")
        )
        seen = json.loads(message.split("\n", 1)[1])
        assert [r["text"].strip() for r in seen if r["assigned"]] == [f"@{ACCOUNT} 请预约"]
        assert [r["text"].strip() for r in seen if r.get("read_only_followup")] == ["已取消预约"]
        assert "另一群的同号消息" not in str(provider.requests[0])
        assert k.db.rows("SELECT count(*) AS n FROM inbox") == [{"n": 83}]
        assert k.db.rows("SELECT count(*) AS n FROM inbox WHERE status='reviewed'") == [{"n": 1}]
        assert not k.outbox.list() and not platform.posts


async def test_reworded_share_cannot_broadcast_to_a_second_group_while_first_receipt_is_unknown(
    tmp_path, clock, platform
):
    from test_outreach import configure
    from test_outreach_duplicates import sources

    from mkbot.domain.models import ReviewDecision

    path = tmp_path / "share-groups"
    with closing(Kernel(path, clock)) as k:
        connect(k, platform)
        groups = []
        for group in (501, 502):
            cid = receive_at(k, platform, group=group, mid=group)
            arrival = k.db.rows("SELECT id FROM events WHERE conversation_id=?", (cid,))[0]["id"]
            k.inbox.resolve(
                ReviewDecision(event_ids=[arrival], decision="no_reply", reason="建立测试会话")
            )
            k.outreach.edit_target(
                cid,
                ContactPolicy(
                    expected_revision=0,
                    enabled=True,
                    label=f"观测群 {group}",
                    quiet_enabled=False,
                    after_message_minutes=0,
                    minimum_interval_hours=1,
                    max_daily=3,
                ),
            )
            groups.append(cid)
        original, recap, _, moon = sources(k)
        peer = ScriptedProvider(
            decision(text="木星本周可见"),
            decision(text="这星期能看到木星"),
            decision(text="周六拍摄月球"),
        )
        configure(k, peer)
        requests = []
        for cid, record in zip(
            (groups[0], groups[1], groups[1]), (original, recap, moon), strict=True
        ):
            item = k.outreach.propose(
                proposal(k, cid, record, expires_at=clock.now() + timedelta(days=3))
            )
            assert (await k.agent.run(item["activity_id"]))["status"] == "completed"
            requests.append(item["id"])
        platform.mode = "disconnect"
        lost = await k.onebot.dispatch_once()
        assert lost["status"] == "unknown" and len(platform.posts) == 1
        original_mid = platform.last
    with closing(Kernel(path, clock)) as k:
        platform.mode = "ok"
        assert "同一分享事项" in k.outreach.get(requests[1])["waiting_reason"]
        assert (await k.onebot.dispatch_once())["status"] == "sent"
        assert [(p["group_id"], p["message"][0]["data"]["text"]) for _, p in platform.posts] == [
            (501, "木星本周可见"),
            (502, "周六拍摄月球"),
        ]
        before = len(platform.requests)
        assert await k.onebot.dispatch_once() is None and k.onebot.next_wait() is None
        assert len(platform.requests) == before
        receipt = await k.onebot.lookup(lost["id"], original_mid)
        assert receipt["status"] == "sent" and receipt["attempts"] == 1
        clock.advance(seconds=86399)
        before = len(platform.requests)
        assert k.onebot.next_wait() == 1 and await k.onebot.dispatch_once() is None
        assert (
            len(platform.requests) == before
            and k.outreach.get(requests[1])["delivery"]["attempts"] == 0
        )
        assert len(platform.posts) == 2
        clock.advance(seconds=1)
        assert (await k.onebot.dispatch_once())["status"] == "sent"
        assert platform.posts[-1][1]["group_id"] == 502
        assert platform.posts[-1][1]["message"][0]["data"]["text"] == "这星期能看到木星"
        assert await k.onebot.dispatch_once() is None and len(platform.posts) == 3
