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
