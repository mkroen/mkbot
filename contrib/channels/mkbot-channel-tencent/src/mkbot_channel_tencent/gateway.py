"""腾讯官方 QQ Bot WebSocket Gateway 客户端（Hello / Identify / Heartbeat / Resume）。"""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import suppress

from mkbot.domain.errors import Conflict
from mkbot_channel_tencent import evidence

logger = logging.getLogger(__name__)

INTENT_GROUP_AND_C2C = 1 << 25


class TencentGateway:
    """维持官方 QQ Bot WebSocket 长连接，免公网 HTTPS 回调接收 C2C/群消息事件。"""

    def __init__(self, adapter) -> None:
        self.adapter = adapter
        self.session_id: str | None = None
        self.last_seq: int | None = None
        self._session_revision: int | None = None

    async def _fetch_url(self, client, token: str) -> str:
        from mkbot_channel_tencent.channel import API_BASE

        resp = await client.get(
            API_BASE + "/gateway",
            headers={"Authorization": "QQBot " + token},
        )
        resp.raise_for_status()
        url = (resp.json() or {}).get("url")
        if not isinstance(url, str) or not url.startswith(("ws://", "wss://")):
            raise ValueError("腾讯未返回有效的 WebSocket 网关地址")
        return url

    async def _heartbeat(self, ws, interval_ms: int, stop: asyncio.Event) -> None:
        interval = max(5.0, min(interval_ms / 1000.0, 120.0))
        while not stop.is_set() and not self.adapter.k._stopped:
            try:
                await asyncio.wait_for(stop.wait(), timeout=interval)
                return
            except TimeoutError:
                pass
            await ws.send(json.dumps({"op": 1, "d": self.last_seq}))

    async def _session(self, cfg, revision: int, ws_connect) -> None:
        async with self.adapter._client() as client:
            token = await self.adapter._access_token(client, cfg, revision)
            ws_url = await self._fetch_url(client, token)
        if self._session_revision != revision:
            self.session_id = None
            self.last_seq = None
            self._session_revision = revision
        stop_hb = asyncio.Event()
        hb_task: asyncio.Task | None = None
        try:
            async with ws_connect(ws_url, ping_interval=None, close_timeout=5) as ws:
                while not self.adapter.k._stopped:
                    live_cfg, live_rev = self.adapter.config()
                    if (
                        live_rev != revision
                        or not live_cfg.enabled
                        or live_cfg.transport != "websocket"
                    ):
                        return
                    try:
                        raw = await asyncio.wait_for(ws.recv(), timeout=5.0)
                    except TimeoutError:
                        continue
                    packet = json.loads(raw)
                    if not isinstance(packet, dict):
                        continue
                    op = packet.get("op")
                    seq = packet.get("s")
                    if type(seq) is int:
                        self.last_seq = seq
                    if op == 10:
                        data = packet.get("d") or {}
                        interval_ms = int(data.get("heartbeat_interval", 45000))
                        if hb_task is not None:
                            stop_hb.set()
                            with suppress(Exception):
                                await hb_task
                        stop_hb = asyncio.Event()
                        hb_task = asyncio.create_task(
                            self._heartbeat(ws, interval_ms, stop_hb),
                            name="tencent-ws-heartbeat",
                        )
                        if self.session_id and self.last_seq is not None:
                            await ws.send(
                                json.dumps(
                                    {
                                        "op": 6,
                                        "d": {
                                            "token": "QQBot " + token,
                                            "session_id": self.session_id,
                                            "seq": self.last_seq,
                                        },
                                    }
                                )
                            )
                        else:
                            await ws.send(
                                json.dumps(
                                    {
                                        "op": 2,
                                        "d": {
                                            "token": "QQBot " + token,
                                            "intents": cfg.intents,
                                            "shard": [0, 1],
                                            "properties": {
                                                "$os": "linux",
                                                "$browser": "mkbot",
                                                "$device": "mkbot",
                                            },
                                        },
                                    }
                                )
                            )
                    elif op == 0:
                        self._handle_dispatch(cfg, revision, packet)
                    elif op == 7:
                        logger.info("腾讯 WebSocket 网关要求重连")
                        return
                    elif op == 9:
                        logger.warning("腾讯 WebSocket 会话失效，将重新鉴权")
                        self.session_id = None
                        self.last_seq = None
                        self.adapter.token = None
                        return
        finally:
            stop_hb.set()
            if hb_task is not None:
                hb_task.cancel()
                with suppress(BaseException):
                    await hb_task

    def _handle_dispatch(self, cfg, revision: int, packet: dict) -> None:
        event_type = packet.get("t")
        data = packet.get("d") if isinstance(packet.get("d"), dict) else {}
        if event_type == "READY":
            sid = data.get("session_id")
            if isinstance(sid, str) and sid:
                self.session_id = sid
            with suppress(Conflict):
                evidence.save_check(
                    self.adapter,
                    cfg,
                    revision,
                    "gateway",
                    "connected",
                    f"session={(self.session_id or '')[:16]}",
                )
        elif event_type == "RESUMED":
            with suppress(Conflict):
                evidence.save_check(self.adapter, cfg, revision, "gateway", "connected", "resumed")
        elif event_type in evidence.EVENTS:
            try:
                self.adapter.receive(cfg, revision, packet)
            except (Conflict, ValueError) as exc:
                logger.warning("忽略腾讯事件 %s: %s", event_type, exc)
        elif event_type in ("FRIEND_ADD", "C2C_MSG_RECEIVE"):
            with suppress(Conflict, ValueError):
                self.adapter.register_c2c_peer(cfg, revision, data)

    async def run(self, ws_connect=None) -> None:
        backoff = 2.0
        while not self.adapter.k._stopped:
            cfg, revision = self.adapter.config()
            if not cfg.enabled or cfg.transport != "websocket" or not cfg.app_id:
                self.adapter.changed.clear()
                with suppress(TimeoutError):
                    await asyncio.wait_for(self.adapter.changed.wait(), timeout=2.0)
                backoff = 2.0
                continue
            connect_fn = ws_connect
            if connect_fn is None:
                try:
                    import websockets

                    connect_fn = websockets.connect
                except ImportError:
                    with suppress(Conflict):
                        evidence.save_check(
                            self.adapter,
                            cfg,
                            revision,
                            "gateway",
                            "failed",
                            "缺少 websockets 依赖，请安装 mkbot-channel-tencent",
                        )
                    self.adapter.changed.clear()
                    with suppress(TimeoutError):
                        await asyncio.wait_for(self.adapter.changed.wait(), timeout=30.0)
                    continue
            try:
                await self._session(cfg, revision, connect_fn)
                backoff = 2.0
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                reason = f"{type(exc).__name__}: {str(exc)[:120]}"
                logger.warning("腾讯 WebSocket 网关断开，%.0fs 后重连: %s", backoff, reason)
                with suppress(Conflict):
                    evidence.save_check(
                        self.adapter, cfg, revision, "gateway", "disconnected", reason
                    )
                with suppress(TimeoutError):
                    await asyncio.wait_for(self.adapter.changed.wait(), timeout=backoff)
                backoff = min(backoff * 2.0, 30.0)
