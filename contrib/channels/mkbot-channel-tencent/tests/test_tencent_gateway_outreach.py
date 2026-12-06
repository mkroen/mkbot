"""腾讯官方 QQ Bot WebSocket Gateway 长连接与 C2C 主动消息离线测试。"""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager, closing

import httpx
from test_scheduler import setting

from mkbot.runtime.kernel import Kernel

SECRET = "local-only-ws-secret"
TOKEN = "local-only-ws-token"


class FakeWebSocket:
    def __init__(self, incoming: list[dict], sent: list[dict], stop_after: callable):
        self._incoming = list(incoming)
        self.sent = sent
        self._stop_after = stop_after

    async def send(self, payload: str) -> None:
        self.sent.append(json.loads(payload))

    async def recv(self) -> str:
        if not self._incoming:
            self._stop_after()
            await asyncio.sleep(0.05)
            raise TimeoutError
        return json.dumps(self._incoming.pop(0), ensure_ascii=False)


async def test_tencent_websocket_gateway_identify_friend_add_and_c2c_message(
    tmp_path, clock, monkeypatch
):
    """WebSocket 网关完成 Hello -> Identify -> READY -> FRIEND_ADD -> C2C_MESSAGE_CREATE 全链路。"""
    monkeypatch.setenv("MKBOT_TENCENT_SECRET", SECRET)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/app/getAppAccessToken":
            return httpx.Response(200, json={"access_token": TOKEN, "expires_in": 7200})
        if request.url.path == "/gateway":
            assert request.headers["Authorization"] == "QQBot " + TOKEN
            return httpx.Response(200, json={"url": "wss://mock.qq.invalid/websocket"})
        return httpx.Response(404)

    monkeypatch.setattr("mkbot_channel_tencent.channel.API_BASE", "https://mock.qq.invalid")
    with closing(Kernel(tmp_path, clock)) as k:
        adapter = k.channels.get("tencent")
        adapter.transport = httpx.MockTransport(handler)
        setting(
            k,
            "tencent",
            enabled=True,
            app_id="101",
            transport="websocket",
            allow_outreach=True,
        )
        sent: list[dict] = []
        incoming = [
            {"op": 10, "d": {"heartbeat_interval": 45000}},
            {"op": 0, "s": 1, "t": "READY", "d": {"session_id": "sess-xyz-123"}},
            {"op": 0, "s": 2, "t": "FRIEND_ADD", "d": {"openid": "OPENID_USER_1"}},
            {
                "op": 0,
                "s": 3,
                "t": "C2C_MESSAGE_CREATE",
                "d": {
                    "id": "ws-msg-1",
                    "timestamp": clock.now().isoformat(),
                    "author": {"user_openid": "OPENID_USER_1"},
                    "content": "千夜子你好呀",
                },
            },
        ]

        @asynccontextmanager
        async def fake_connect(url, **kwargs):
            assert url == "wss://mock.qq.invalid/websocket"
            yield FakeWebSocket(incoming, sent, lambda: setattr(k, "_stopped", True))

        await adapter.gateway.run(ws_connect=fake_connect)

        assert sent and sent[0]["op"] == 2
        assert sent[0]["d"]["token"] == "QQBot " + TOKEN
        assert sent[0]["d"]["intents"] == 1 << 25
        status = adapter.status()
        assert status["connection"]["transport"] == "websocket"
        assert status["connection"]["allow_outreach"] is True
        assert status["connection"]["gateway"]["state"] == "connected"
        routes = k.db.rows("SELECT id FROM channel_routes WHERE channel='tencent'")
        assert routes == [{"id": "tencent:101:private:OPENID_USER_1"}]
        inbox = k.inbox.list()
        assert len(inbox) == 1 and inbox[0]["payload"]["text"] == "千夜子你好呀"


async def test_tencent_proactive_c2c_outreach_sends_without_msg_id(tmp_path, clock, monkeypatch):
    """开启 allow_outreach 后，outreach_block 放行且主动发送不带 msg_id 并记录平台确认回执。"""
    monkeypatch.setenv("MKBOT_TENCENT_SECRET", SECRET)
    sent_requests: list[tuple[str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        sent_requests.append((request.url.path, body))
        if request.url.path == "/app/getAppAccessToken":
            return httpx.Response(200, json={"access_token": TOKEN, "expires_in": 7200})
        if request.url.path == "/v2/users/OPENID_USER_2/messages":
            return httpx.Response(200, json={"id": "proactive-msg-99"})
        return httpx.Response(404)

    monkeypatch.setattr("mkbot_channel_tencent.channel.API_BASE", "https://mock.qq.invalid")
    with closing(Kernel(tmp_path, clock)) as k:
        adapter = k.channels.get("tencent")
        adapter.transport = httpx.MockTransport(handler)
        setting(
            k,
            "tencent",
            enabled=True,
            app_id="101",
            transport="websocket",
            allow_outreach=False,
        )
        route_id = adapter.register_c2c_peer(*adapter.config(), {"openid": "OPENID_USER_2"})
        route = {"id": route_id, "channel": "tencent", "account": "101", "kind": "private"}
        assert adapter.outreach_block(route) is not None

        setting(k, "tencent", allow_outreach=True)
        assert adapter.outreach_block(route) is None

        k.outbox.enqueue("proactive-1", route_id, {"text": "刚刷到一个超好笑的猫猫视频呀~"})
        delivered = await adapter.dispatch_once()
        assert delivered["status"] == "sent"
        assert sent_requests[-1] == (
            "/v2/users/OPENID_USER_2/messages",
            {"msg_type": 0, "content": "刚刷到一个超好笑的猫猫视频呀~"},
        )
        assert "msg_id" not in sent_requests[-1][1]
        history = adapter.status("sent")["deliveries"]
        assert history[0]["confirmation"] == "platform"
        assert history[0]["message_id"] == "proactive-msg-99"


async def test_tencent_multi_bubble_chat_reply_uses_incrementing_msg_seq(
    tmp_path, clock, monkeypatch
):
    """开启 reply_split_enabled 后，同一条 QQ 来信的 3 条分段气泡依次使用 msg_seq=1,2,3 发出。"""
    from test_model_gateway import ScriptedProvider
    from test_scheduler import choice, enable

    monkeypatch.setenv("MKBOT_TENCENT_SECRET", SECRET)
    sent_requests: list[tuple[str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        sent_requests.append((request.url.path, body))
        if request.url.path == "/app/getAppAccessToken":
            return httpx.Response(200, json={"access_token": TOKEN, "expires_in": 7200})
        if request.url.path == "/v2/users/OPENID_USER_3/messages":
            return httpx.Response(200, json={"id": f"reply-seq-{body.get('msg_seq')}"})
        return httpx.Response(404)

    monkeypatch.setattr("mkbot_channel_tencent.channel.API_BASE", "https://mock.qq.invalid")
    with closing(Kernel(tmp_path, clock)) as k:
        adapter = k.channels.get("tencent")
        adapter.transport = httpx.MockTransport(handler)
        setting(k, "tencent", enabled=True, app_id="101", transport="websocket")
        enable(
            k,
            ScriptedProvider(choice("reply", text="哇这么快！\n谢啦我待会儿去刷两眼B站")),
            debounce_seconds=0,
            conversation_cooldown_seconds=0,
        )
        setting(k, "scheduler", reply_split_enabled=True, reply_split_max_bubbles=3)
        adapter.receive(
            *adapter.config(),
            {
                "op": 0,
                "t": "C2C_MESSAGE_CREATE",
                "d": {
                    "id": "qq-in-msg-9",
                    "timestamp": clock.now().isoformat(),
                    "author": {"user_openid": "OPENID_USER_3"},
                    "content": "帮你登好B站啦",
                },
            },
        )
        turn = await k.scheduler.step()
        assert turn["result"]["status"] == "completed"
        d1 = await adapter.dispatch_once()
        d2 = await adapter.dispatch_once()
        assert d1["status"] == "sent" and d2["status"] == "sent"
        msg_calls = [b for p, b in sent_requests if p.endswith("/messages")]
        assert len(msg_calls) == 2
        assert [(b["msg_id"], b["msg_seq"], b["content"]) for b in msg_calls] == [
            ("qq-in-msg-9", 1, "哇这么快！"),
            ("qq-in-msg-9", 2, "谢啦我待会儿去刷两眼B站"),
        ]


async def test_tencent_outreach_reuses_recent_msg_id_within_30m_and_falls_back_after_4_or_expiry(
    tmp_path, clock, monkeypatch
):
    """单聊 30 分钟内且未满 4 次复用最近 msg_id，满 4 次或超时无感降级为主动推送。"""
    monkeypatch.setenv("MKBOT_TENCENT_SECRET", SECRET)
    sent_messages: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if request.url.path == "/app/getAppAccessToken":
            return httpx.Response(200, json={"access_token": TOKEN, "expires_in": 7200})
        if request.url.path == "/v2/users/OPENID_USER_4/messages":
            sent_messages.append(body)
            return httpx.Response(200, json={"id": f"m-{len(sent_messages)}"})
        return httpx.Response(404)

    monkeypatch.setattr("mkbot_channel_tencent.channel.API_BASE", "https://mock.qq.invalid")
    with closing(Kernel(tmp_path, clock)) as k:
        adapter = k.channels.get("tencent")
        adapter.transport = httpx.MockTransport(handler)
        setting(
            k,
            "tencent",
            enabled=True,
            app_id="101",
            transport="websocket",
            allow_outreach=True,
        )
        adapter.receive(
            *adapter.config(),
            {
                "op": 0,
                "t": "C2C_MESSAGE_CREATE",
                "d": {
                    "id": "recent-msg-1",
                    "timestamp": clock.now().isoformat(),
                    "author": {"user_openid": "OPENID_USER_4"},
                    "content": "在吗",
                },
            },
        )
        route = "tencent:101:private:OPENID_USER_4"
        # 1..4 次复用 recent-msg-1（被动通道），第 5 次满额后无感降级为主动消息（不带 msg_id）。
        for idx in range(1, 6):
            k.outbox.enqueue(f"share-{idx}", route, {"text": f"分享第 {idx} 条"})
            res = await adapter.dispatch_once()
            assert res["status"] == "sent"
        assert [(m.get("msg_id"), m.get("msg_seq")) for m in sent_messages[:4]] == [
            ("recent-msg-1", 1),
            ("recent-msg-1", 2),
            ("recent-msg-1", 3),
            ("recent-msg-1", 4),
        ]
        assert "msg_id" not in sent_messages[4] and "msg_seq" not in sent_messages[4]

        # 再收一条新来信后推进 31 分钟，超过 30 分钟缓存窗口应直接走主动消息。
        adapter.receive(
            *adapter.config(),
            {
                "op": 0,
                "t": "C2C_MESSAGE_CREATE",
                "d": {
                    "id": "recent-msg-2",
                    "timestamp": clock.now().isoformat(),
                    "author": {"user_openid": "OPENID_USER_4"},
                    "content": "晚点聊",
                },
            },
        )
        clock.advance(seconds=31 * 60)
        k.outbox.enqueue("share-after-31m", route, {"text": "半小时后刷到好玩的啦"})
        res = await adapter.dispatch_once()
        assert res["status"] == "sent"
        assert "msg_id" not in sent_messages[5]


async def test_tencent_passive_http_400_falls_back_to_proactive_transparently(
    tmp_path, clock, monkeypatch
):
    """被动 msg_id 被平台返回 400 拒绝时，开启 allow_outreach 后自动剥离 msg_id 重试主动消息。"""
    monkeypatch.setenv("MKBOT_TENCENT_SECRET", SECRET)
    attempts: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if request.url.path == "/app/getAppAccessToken":
            return httpx.Response(200, json={"access_token": TOKEN, "expires_in": 7200})
        if request.url.path == "/v2/users/OPENID_USER_5/messages":
            attempts.append(body)
            if "msg_id" in body:
                return httpx.Response(400, json={"code": 40034005, "message": "msg_id expired"})
            return httpx.Response(200, json={"id": "fallback-ok-1"})
        return httpx.Response(404)

    monkeypatch.setattr("mkbot_channel_tencent.channel.API_BASE", "https://mock.qq.invalid")
    with closing(Kernel(tmp_path, clock)) as k:
        adapter = k.channels.get("tencent")
        adapter.transport = httpx.MockTransport(handler)
        setting(
            k,
            "tencent",
            enabled=True,
            app_id="101",
            transport="websocket",
            allow_outreach=True,
        )
        adapter.receive(
            *adapter.config(),
            {
                "op": 0,
                "t": "C2C_MESSAGE_CREATE",
                "d": {
                    "id": "stale-msg-1",
                    "timestamp": clock.now().isoformat(),
                    "author": {"user_openid": "OPENID_USER_5"},
                    "content": "嗨",
                },
            },
        )
        k.outbox.enqueue("fb-1", "tencent:101:private:OPENID_USER_5", {"text": "自动降级成功"})
        res = await adapter.dispatch_once()
        assert res["status"] == "sent"
        assert len(attempts) == 2
        assert attempts[0].get("msg_id") == "stale-msg-1"
        assert "msg_id" not in attempts[1]
        history = adapter.status("sent")["deliveries"]
        assert history[0]["confirmation"] == "platform"
        assert history[0]["message_id"] == "fallback-ok-1"


async def test_tencent_outbound_image_uploads_base64_and_sends_msg_type_7(
    tmp_path, clock, monkeypatch
):
    """官方出站图片经 /v2/users/{openid}/files file_data 上传后再以 msg_type=7 发出。"""
    import base64
    import io

    from PIL import Image

    from mkbot.domain.models import ActivityRequest

    monkeypatch.setenv("MKBOT_TENCENT_SECRET", SECRET)
    upload_calls: list[dict] = []
    msg_calls: list[dict] = []
    buf = io.BytesIO()
    Image.new("RGB", (2, 2), (120, 180, 255)).save(buf, format="PNG")
    png_bytes = buf.getvalue()

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if request.url.path == "/app/getAppAccessToken":
            return httpx.Response(200, json={"access_token": TOKEN, "expires_in": 7200})
        if request.url.path == "/v2/users/OPENID_USER_6/files":
            upload_calls.append(body)
            return httpx.Response(200, json={"file_info": "FILE_INFO_ABC123"})
        if request.url.path == "/v2/users/OPENID_USER_6/messages":
            msg_calls.append(body)
            return httpx.Response(200, json={"id": "img-msg-1"})
        return httpx.Response(404)

    monkeypatch.setattr("mkbot_channel_tencent.channel.API_BASE", "https://mock.qq.invalid")
    with closing(Kernel(tmp_path, clock)) as k:
        adapter = k.channels.get("tencent")
        adapter.transport = httpx.MockTransport(handler)
        setting(
            k,
            "tencent",
            enabled=True,
            app_id="101",
            transport="websocket",
            allow_outreach=True,
        )
        route = adapter.register_c2c_peer(*adapter.config(), {"openid": "OPENID_USER_6"})
        act = k.activities.create(
            ActivityRequest(kind="chat", goal="发一张截图", origin="user", conversation_id=route)
        )
        k.activities.claim(act["id"])
        now = clock.now().isoformat()
        with k.db.transaction() as tx:
            tx.execute(
                "INSERT INTO work(id,activity_id,kind,status,detail,started_at,finished_at) "
                "VALUES(?,?,?,?,?,?,?)",
                ("w-img-1", act["id"], "tool", "completed", "", now, now),
            )
            tx.execute(
                "INSERT INTO tool_calls(id,activity_id,invocation_key,fingerprint,tool,work_id,"
                "status,result,started_at,finished_at,evidence_kind,arguments,effect) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "t-img-1",
                    act["id"],
                    "k-img",
                    "fp-img",
                    "browser__screenshot",
                    "w-img-1",
                    "running",
                    '{"ok":true,"data":{}}',
                    now,
                    now,
                    "read",
                    '{"attach_to_reply":true}',
                    "read_only",
                ),
            )
        saved = k.assets.store(route, "shot.png", png_bytes, tool_call=(act["id"], "k-img"))
        with k.db.transaction() as tx:
            tx.execute(
                "UPDATE tool_calls SET status='succeeded',result=? WHERE id='t-img-1'",
                (
                    json.dumps(
                        {"ok": True, "data": {"asset_id": saved["id"], "sha256": saved["sha256"]}}
                    ),
                ),
            )
        atts = k.assets.reply_attachments(act["id"], route)
        assert len(atts) == 1 and atts[0]["id"] == saved["id"]
        k.outbox.enqueue(
            "img-delivery-1",
            route,
            {"text": "你看这个页面超好玩", "attachments": atts},
            activity_id=act["id"],
        )
        res = await adapter.dispatch_once()
        assert res["status"] == "sent"
        assert len(upload_calls) == 1
        assert upload_calls[0] == {
            "file_type": 1,
            "file_data": base64.b64encode(png_bytes).decode("ascii"),
            "srv_send_msg": False,
        }
        assert len(msg_calls) == 1
        assert msg_calls[0] == {
            "msg_type": 7,
            "content": "你看这个页面超好玩",
            "media": {"file_info": "FILE_INFO_ABC123"},
        }
