"""腾讯官方 QQ Bot 的来信、被动/主动文字与图片回复。OpenID 始终属于当前 AppID。"""

import asyncio
import base64
import hashlib
import json
import os
import re
from datetime import datetime, timedelta
from time import monotonic
from typing import Literal
from urllib.parse import urlsplit

import httpx
from pydantic import Field, field_validator, model_validator

from mkbot.assets.service import MAX_IMAGES
from mkbot.channels.media import origin
from mkbot.domain.errors import AdmissionDenied, Conflict, ContextInvalidated, NotFound
from mkbot.domain.models import InboundEvent, StrictModel
from mkbot.runtime.chat_batches import reply_event_ids_in
from mkbot.runtime.clock import timestamp
from mkbot.storage.database import encode
from mkbot_channel_tencent import evidence
from mkbot_channel_tencent import media as tencent_media
from mkbot_channel_tencent.gateway import INTENT_GROUP_AND_C2C, TencentGateway

API_BASE = "https://api.bot.qq.com"
TOKEN_URL = "https://bots.qq.com/app/getAppAccessToken"
PASSIVE_REPLY_LIMIT = 4
PASSIVE_DIRECT_WINDOW_PRIVATE = timedelta(minutes=55)
PASSIVE_CACHE_WINDOW_PRIVATE = timedelta(minutes=30)
PASSIVE_CACHE_WINDOW_GROUP = timedelta(minutes=5)


class TencentSettings(StrictModel):
    enabled: bool = False
    app_id: str = Field(default="", pattern=r"^(?:[0-9]{1,32})?$")
    secret_env: str = Field(default="MKBOT_TENCENT_SECRET", pattern=r"^[A-Z][A-Z0-9_]{0,99}$")
    transport: Literal["webhook", "websocket"] = "webhook"
    allow_outreach: bool = False
    intents: int = Field(default=INTENT_GROUP_AND_C2C, ge=0)
    bubble_delay_seconds: float = Field(default=0.0, ge=0.0, le=10.0)
    media_origins: list[str] = Field(
        default_factory=lambda: [tencent_media.DEFAULT_ORIGIN], max_length=32
    )

    @field_validator("media_origins")
    @classmethod
    def allowed_origins(cls, values):
        for value in values:
            if (
                len(value) > 2000
                or origin(value)[0] != "https"
                or urlsplit(value).path not in ("", "/")
                or urlsplit(value).query
            ):
                raise ValueError("腾讯媒体来源须填写 HTTPS 协议、主机和可选端口")
        return list(dict.fromkeys(value.rstrip("/") for value in values))

    @model_validator(mode="after")
    def enabled_account(self):
        if self.enabled and not self.app_id:
            raise ValueError("启用前请填写腾讯机器人 AppID")
        return self


def openid(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,96}", value):
        raise ValueError("消息缺少有效 OpenID")
    return value


class TencentChannel:
    id = config_key = "tencent"
    title = "腾讯官方 QQ Bot"
    settings_type = TencentSettings
    receives = ("text", "image", "audio", "pdf")
    sends = ("text", "image")
    status_path = "/api/channels/tencent"

    def __init__(self, kernel):
        self.k = kernel
        self.changed = asyncio.Event()
        self.lock = asyncio.Lock()
        self.transport = None
        self.token = None
        self.retry_at = 0
        self.retry_revision = None
        self.wait_reason = ""
        self.gateway = TencentGateway(self)
        with kernel.db.transaction() as tx:
            tx.execute(
                "CREATE TABLE IF NOT EXISTS tencent_messages(event_id TEXT PRIMARY KEY "
                "REFERENCES events(id),route TEXT NOT NULL REFERENCES channel_routes(id),"
                "message_id TEXT NOT NULL,fingerprint TEXT NOT NULL,event_type TEXT,"
                "UNIQUE(route,message_id))"
            )
            tx.execute(
                "CREATE TABLE IF NOT EXISTS tencent_replies(delivery_id TEXT PRIMARY KEY "
                "REFERENCES deliveries(id),event_id TEXT NOT NULL "
                "REFERENCES tencent_messages(event_id),"
                "seq INTEGER NOT NULL,UNIQUE(event_id,seq))"
            )
            evidence.install(tx)
            tencent_media.install(tx)

    @staticmethod
    def router(kernel_dependency):
        from mkbot_channel_tencent.router import create_tencent_router

        return create_tencent_router(kernel_dependency)

    def config(self):
        row = self.k.config.get(self.config_key)
        return TencentSettings.model_validate(row["content"]), row["revision"]

    async def prepare(self, activity):
        await tencent_media.prepare(self, activity)

    def recover(self):
        """在途发送由公共 Outbox 的启动恢复标为待核对。"""

    def outreach_block(self, route):
        cfg, _ = self.config()
        if not cfg.enabled or cfg.app_id != route["account"]:
            return "等待原渠道账号启用"
        if not cfg.allow_outreach:
            return "此适配器当前只支持被动文字回复"
        return None

    def register_c2c_peer(self, settings, revision, data):
        peer = openid(data.get("openid") or data.get("user_openid") or "")
        route = f"tencent:{settings.app_id}:private:{peer}"
        with self.k.db.transaction() as tx:
            if self.config()[1] != revision:
                raise Conflict("腾讯渠道配置已变化")
            tx.execute(
                "INSERT OR IGNORE INTO channel_routes VALUES(?,'tencent',?,?,?)",
                (route, settings.app_id, "private", peer),
            )
        self.k.notify()
        return route

    def receive(self, settings, revision, packet):
        event_type = packet.get("t")
        if not isinstance(event_type, str):
            raise ValueError("腾讯事件类型无效")
        kind = evidence.EVENTS.get(event_type)
        if kind is None:
            return
        data = packet.get("d")
        if not isinstance(data, dict) or not isinstance(data.get("author"), dict):
            raise ValueError("腾讯消息缺少发件人")
        author = data["author"]
        sender = openid(
            author.get("member_openid" if kind == "group" else "user_openid") or author.get("id")
        )
        peer = openid(data.get("group_openid")) if kind == "group" else sender
        mid, body = data.get("id"), data.get("content", "")
        if not isinstance(mid, str) or not 0 < len(mid) <= 512 or not isinstance(body, str):
            raise ValueError("腾讯消息缺少有效编号或文字")
        body = tencent_media.message_text(data)
        media, pending, identities = tencent_media.attachments(data)
        if not body.strip() and not media:
            return
        when = datetime.fromisoformat(str(data.get("timestamp", "")))
        route = f"tencent:{settings.app_id}:{kind}:{peer}"
        stable = hashlib.sha256(encode([route, mid]).encode()).hexdigest()
        identity = [sender, body, identities] if media else [sender, body]
        fingerprint = hashlib.sha256(encode(identity).encode()).hexdigest()
        mentions = data.get("mentions")
        directed = event_type != "GROUP_MESSAGE_CREATE" or (
            isinstance(mentions, list)
            and any(
                isinstance(member, dict)
                and member.get("is_you") is True
                and member.get("scope") != "all"
                for member in mentions
            )
        )
        event = InboundEvent(
            source="tencent-" + settings.app_id,
            external_id=stable,
            conversation_id=route,
            conversation_kind=kind,
            sender_id=sender,
            text=body,
            attachments=media,
            occurred_at=when,
            directed=directed,
        )
        with self.k.db.transaction() as tx:
            if self.config()[1] != revision:
                raise Conflict("腾讯渠道配置已变化")
            existing = tx.execute(
                "SELECT event_id,fingerprint FROM tencent_messages WHERE route=? AND message_id=?",
                (route, mid),
            ).fetchone()
            if existing:
                eid = existing["event_id"]
                if existing["fingerprint"] in (fingerprint, "media-v1:" + fingerprint):
                    tencent_media.enqueue(tx, eid, pending, replay=True)
                    return
                old_text = data.get("content", "")
                if data.get("attachments"):
                    old_text = old_text.rstrip() + "\n" + tencent_media.LEGACY_NOTICE
                legacy = hashlib.sha256(encode([sender, old_text]).encode()).hexdigest()
                if not media or existing["fingerprint"] != legacy:
                    raise Conflict("原消息编号已绑定其他内容")
                if tx.execute(
                    "SELECT 1 FROM inbox WHERE event_id=? AND status IN ('pending','deferred') "
                    "AND review_activity_id IS NULL "
                    "AND NOT EXISTS(SELECT 1 FROM inbox_leases WHERE event_id=?) "
                    "AND NOT EXISTS(SELECT 1 FROM memory_suppression WHERE source_id='event:'||?)",
                    (eid, eid, eid),
                ).fetchone():
                    tx.execute(
                        "UPDATE events SET payload=json_set(payload,'$.text',?,"
                        "'$.attachments',json(?)) WHERE id=?",
                        (body, encode(media), eid),
                    )
                    tx.execute(
                        "UPDATE tencent_messages SET fingerprint=? WHERE event_id=?",
                        ("media-v1:" + fingerprint, eid),
                    )
                    tencent_media.enqueue(tx, eid, pending)
                return
            tx.execute(
                "INSERT OR IGNORE INTO channel_routes VALUES(?,'tencent',?,?,?)",
                (route, settings.app_id, kind, peer),
            )
            row = self.k.inbox.receive_in(tx, event)
            if row["duplicate"]:
                raise Conflict("腾讯消息编号已被使用")
            tx.execute(
                "INSERT INTO tencent_messages(event_id,route,message_id,fingerprint,event_type) "
                "VALUES(?,?,?,?,?)",
                (row["id"], route, mid, "media-v1:" + fingerprint, packet["t"]),
            )
            tencent_media.enqueue(tx, row["id"], pending)
        self.k.notify()

    def _client(self):
        return httpx.AsyncClient(
            transport=self.transport, timeout=10, trust_env=False, follow_redirects=False
        )

    async def _access_token(self, client, cfg, revision, *, fresh=False):
        if not fresh and self.token and self.token[0] == revision and self.token[2] > monotonic():
            return self.token[1]
        secret = os.environ.get(cfg.secret_env)
        failure = "尚未配置 AppSecret 环境变量"
        token_endpoint = (
            TOKEN_URL
            if API_BASE == "https://api.bot.qq.com"
            else API_BASE + "/app/getAppAccessToken"
        )
        if secret:
            try:
                response = await client.post(
                    token_endpoint,
                    json={"appId": cfg.app_id, "clientSecret": secret},
                )
                response.raise_for_status()
                data = response.json()
                token, lifetime = data["access_token"], int(data["expires_in"])
                if not isinstance(token, str) or not token.strip() or lifetime <= 0:
                    raise ValueError
            except httpx.HTTPStatusError as exc:
                failure = f"凭证接口返回 HTTP {exc.response.status_code}"
            except httpx.HTTPError:
                failure = "未能连接腾讯凭证接口"
            except (ValueError, KeyError, TypeError, OverflowError):
                failure = "腾讯未返回有效访问凭证"
            else:
                evidence.save_check(self, cfg, revision, "credential", "issued")
                self.token = revision, token, monotonic() + max(0, lifetime - 60)
                return token
        evidence.save_check(self, cfg, revision, "credential", "failed", failure)
        self.token = None
        raise ValueError(failure)

    async def check_credentials(self, expected_revision):
        async with self.lock:
            cfg, revision = self.config()
            if revision != expected_revision or not cfg.app_id:
                raise Conflict("请先保存当前 AppID 并刷新账号状态")
            async with self._client() as client:
                try:
                    await self._access_token(client, cfg, revision, fresh=True)
                except ValueError:
                    pass  # 结构化结果来自本次已记录的检查，响应体不携带凭证。
                else:
                    self.retry_at = 0
                    self.wait_reason = ""
                    self.changed.set()
            with self.k.db.read() as tx:
                if self.config()[1] != revision:
                    raise Conflict("腾讯账号配置已变化，请刷新")
                return evidence.connection_checks(tx, cfg)["credential"]

    def _allocate_passive_seq(self, tx, delivery_id, event_id, route, *, max_replies=None):
        existing = tx.execute(
            "SELECT m.message_id,r.seq FROM tencent_replies r JOIN tencent_messages m "
            "ON m.event_id=r.event_id WHERE r.delivery_id=? AND m.route=?",
            (delivery_id, route),
        ).fetchone()
        if existing:
            return existing["message_id"], existing["seq"]
        used = tx.execute(
            "SELECT coalesce(max(seq),0) FROM tencent_replies WHERE event_id=?",
            (event_id,),
        ).fetchone()[0]
        if max_replies is not None and used >= max_replies:
            return None
        tx.execute(
            "INSERT OR IGNORE INTO tencent_replies VALUES(?,?,?)",
            (delivery_id, event_id, used + 1),
        )
        bound = tx.execute(
            "SELECT m.message_id,r.seq FROM tencent_replies r JOIN tencent_messages m "
            "ON m.event_id=r.event_id WHERE r.delivery_id=? AND m.route=?",
            (delivery_id, route),
        ).fetchone()
        if not bound:
            raise Conflict("原投递无法定位腾讯来信")
        return bound["message_id"], bound["seq"]

    def _bind(self, tx, row, route, *, kind="private", allow_fallback=False):
        if not row["activity_id"]:
            raise ValueError("腾讯回复需要绑定一条已审阅的原消息")
        ids = reply_event_ids_in(tx, row["activity_id"])
        match = tx.execute(
            "SELECT m.event_id,m.message_id,e.received_at FROM json_each(?) j "
            "JOIN tencent_messages m ON m.event_id=j.value AND m.route=? "
            "JOIN events e ON e.id=m.event_id ORDER BY j.key LIMIT 1",
            (encode(ids), route),
        ).fetchone()
        if not match:
            raise ValueError("这次投递没有可供被动回复的腾讯来信")
        if allow_fallback:
            window = (
                PASSIVE_DIRECT_WINDOW_PRIVATE if kind == "private" else PASSIVE_CACHE_WINDOW_GROUP
            )
            cutoff = timestamp(self.k.clock.now() - window)
            if match["received_at"] < cutoff:
                return None
            return self._allocate_passive_seq(
                tx,
                row["id"],
                match["event_id"],
                route,
                max_replies=PASSIVE_REPLY_LIMIT,
            )
        return self._allocate_passive_seq(tx, row["id"], match["event_id"], route)

    def _bind_recent(self, tx, row, route, *, kind="private"):
        """对齐官方 openclaw-qqbot：单聊 30 分钟 / 群聊 5 分钟内优先复用未满 4 次的最近 msg_id。"""
        window = PASSIVE_CACHE_WINDOW_PRIVATE if kind == "private" else PASSIVE_CACHE_WINDOW_GROUP
        cutoff = timestamp(self.k.clock.now() - window)
        match = tx.execute(
            "SELECT m.event_id,m.message_id FROM tencent_messages m "
            "JOIN events e ON e.id=m.event_id "
            "WHERE m.route=? AND e.received_at>=? "
            "AND (SELECT coalesce(max(r.seq),0) FROM tencent_replies r "
            "WHERE r.event_id=m.event_id)<? "
            "ORDER BY e.received_at DESC,m.rowid DESC LIMIT 1",
            (route, cutoff, PASSIVE_REPLY_LIMIT),
        ).fetchone()
        if not match:
            return None
        return self._allocate_passive_seq(
            tx,
            row["id"],
            match["event_id"],
            route,
            max_replies=PASSIVE_REPLY_LIMIT,
        )

    async def _upload_image(self, client, token, kind, peer, data: bytes) -> str:
        resp = await client.post(
            f"{API_BASE}/v2/{kind}/{peer}/files",
            json={
                "file_type": 1,
                "file_data": base64.b64encode(data).decode("ascii"),
                "srv_send_msg": False,
            },
            headers={"Authorization": "QQBot " + token},
        )
        if resp.status_code in (401, 403):
            self.token = None
            raise PermissionError(f"腾讯拒绝上传图片（HTTP {resp.status_code}）")
        if not resp.is_success:
            code = None
            try:
                body = resp.json()
                if isinstance(body, dict) and isinstance(body.get("code"), int):
                    code = body["code"]
            except ValueError:
                pass
            suffix = f"，错误码 {code}" if code is not None else ""
            raise ValueError(f"腾讯图片上传失败（HTTP {resp.status_code}{suffix}）")
        body = resp.json()
        file_info = body.get("file_info") if isinstance(body, dict) else None
        if not isinstance(file_info, str) or not file_info.strip():
            raise ValueError("腾讯未返回有效的图片 file_info")
        return file_info

    async def dispatch_once(self):
        async with self.lock:
            cfg, revision = self.config()
            state = self.k.lifecycle.state()
            if not cfg.enabled or state["paused"] or state["phase"] == "sleeping":
                return None
            candidates = self.k.db.rows(
                "SELECT d.id,r.id AS route,r.kind,r.peer,u.request_id FROM deliveries d "
                "JOIN channel_routes r ON r.id=d.conversation_id "
                "LEFT JOIN outreach_runs u ON u.activity_id=d.activity_id "
                "WHERE r.channel='tencent' AND r.account=? "
                "AND d.status='pending' ORDER BY d.created_at,d.rowid",
                (cfg.app_id,),
            )
            if not candidates or (revision == self.retry_revision and self.retry_at > monotonic()):
                return None
            item = None
            with self.k.db.read() as tx:
                for candidate in candidates:
                    if candidate["request_id"]:
                        req = self.k.outreach._request(tx, candidate["request_id"])
                        ready, _ = self.k.outreach._ready_at(tx, req)
                        if ready is None or ready > self.k.clock.now():
                            continue
                    item = candidate
                    break
            if item is None:
                return None
            async with self._client() as client:
                try:
                    token = await self._access_token(client, cfg, revision)
                except Conflict:
                    return None
                except ValueError as exc:
                    self.retry_revision, self.retry_at = revision, monotonic() + 60
                    self.wait_reason = str(exc)
                    return None
                if self.config()[1] != revision:
                    return None
                self.wait_reason = ""
                send = {}
                images: list[bytes] = []
                text_body = ""
                error = ""
                proactive = False

                def bind(tx, row, work):
                    nonlocal error, proactive, text_body
                    try:
                        payload = json.loads(row["payload"])
                        raw_text = payload.get("text", "")
                        if raw_text is not None and not isinstance(raw_text, str):
                            raise ValueError("腾讯消息文本格式无效")
                        text_body = (raw_text or "").strip()
                        attachments = payload.get("attachments") or []
                        if attachments:
                            if not row["activity_id"] or len(attachments) > MAX_IMAGES:
                                raise ValueError("附件需要本次活动的来源，单条消息最多四张图片")
                            allowed = self.k.assets.reply_attachments(
                                row["activity_id"], item["route"]
                            )
                            if attachments != allowed:
                                raise ContextInvalidated("待投递图片与本次活动的附件回执不符")
                            for att in allowed:
                                images.append(self.k.assets.read(att["id"], item["route"]))
                        if not text_body and not images:
                            raise ValueError("腾讯消息缺少可投递的文字或图片")
                        bound = None
                        if item["request_id"]:
                            if not cfg.allow_outreach:
                                raise ValueError("腾讯渠道未启用主动消息发送")
                            bound = self._bind_recent(tx, row, item["route"], kind=item["kind"])
                            if bound is None:
                                proactive = True
                        else:
                            try:
                                bound = self._bind(
                                    tx,
                                    row,
                                    item["route"],
                                    kind=item["kind"],
                                    allow_fallback=cfg.allow_outreach,
                                )
                            except ValueError:
                                if not cfg.allow_outreach:
                                    raise
                                bound = self._bind_recent(tx, row, item["route"], kind=item["kind"])
                            if bound is None:
                                if not cfg.allow_outreach:
                                    raise ValueError("这次投递没有可供被动回复的腾讯来信")
                                proactive = True
                        if not images:
                            send.update(msg_type=0, content=payload["text"])
                        if bound is not None:
                            send.update(msg_id=bound[0], msg_seq=bound[1])
                    except ValueError as exc:
                        error = str(exc)

                try:
                    claimed = self.k.outbox.claim(item["id"], on_claim=bind)
                except (AdmissionDenied, ContextInvalidated, Conflict, NotFound):
                    return None

                def settle(status, **kwargs):
                    return self.k.outbox.settle(
                        item["id"], status, expected_work=claimed["work_id"], **kwargs
                    )

                if error:
                    return settle("failed", error=error)
                kind = "groups" if item["kind"] == "group" else "users"
                peer = openid(item["peer"])
                msg_url = f"{API_BASE}/v2/{kind}/{peer}/messages"
                headers = {"Authorization": "QQBot " + token}

                async def post_with_fallback(body: dict):
                    nonlocal proactive
                    resp = await client.post(msg_url, json=body, headers=headers)
                    if resp.status_code == 400 and "msg_id" in body and cfg.allow_outreach:
                        # 被动 msg_id 在平台侧过期或超限时，无感降级为主动消息重试一次。
                        fallback_body = {
                            k: v for k, v in body.items() if k not in ("msg_id", "msg_seq")
                        }
                        retry = await client.post(msg_url, json=fallback_body, headers=headers)
                        if retry.is_success:
                            proactive = True
                            with self.k.db.transaction() as tx:
                                tx.execute(
                                    "DELETE FROM tencent_replies WHERE delivery_id=?",
                                    (item["id"],),
                                )
                            return retry, fallback_body
                        return retry, fallback_body
                    return resp, body

                try:
                    if images:
                        last_result = None
                        last_body = None
                        sent_ids: list[str] = []
                        for idx, img_bytes in enumerate(images):
                            file_info = await self._upload_image(
                                client, token, kind, peer, img_bytes
                            )
                            img_body: dict = {
                                "msg_type": 7,
                                "content": text_body if idx == 0 else "",
                                "media": {"file_info": file_info},
                            }
                            if not proactive and "msg_id" in send:
                                seq = send["msg_seq"] + idx
                                if seq <= PASSIVE_REPLY_LIMIT or not cfg.allow_outreach:
                                    img_body["msg_id"] = send["msg_id"]
                                    img_body["msg_seq"] = seq
                                else:
                                    proactive = True
                            reply, used_body = await post_with_fallback(img_body)
                            if reply.status_code in (401, 403):
                                self.token = None
                                return settle(
                                    "failed" if not sent_ids else "unknown",
                                    error=f"腾讯拒绝本次图片消息（HTTP {reply.status_code}）",
                                )
                            if reply.status_code in (400, 429):
                                code = None
                                try:
                                    err_body = reply.json()
                                    if isinstance(err_body, dict) and isinstance(
                                        err_body.get("code"), int
                                    ):
                                        code = err_body["code"]
                                except ValueError:
                                    pass
                                suffix = f"，错误码 {code}" if code is not None else ""
                                return settle(
                                    "failed" if not sent_ids else "unknown",
                                    error=f"腾讯未受理本次消息（HTTP {reply.status_code}{suffix}）",
                                )
                            if not reply.is_success:
                                return settle(
                                    "unknown",
                                    error=f"平台返回 HTTP {reply.status_code}，需核对原发送",
                                )
                            parsed = reply.json()
                            if (
                                not isinstance(parsed, dict)
                                or not isinstance(parsed.get("id"), str)
                                or not parsed["id"].strip()
                                or len(parsed["id"]) > 512
                            ):
                                raise ValueError("缺少消息编号")
                            sent_ids.append(parsed["id"])
                            last_result = parsed
                            last_body = used_body
                        receipt = (
                            {
                                "channel": "tencent",
                                "message_id": last_result["id"],
                                "proactive": True,
                                **({"message_ids": sent_ids} if len(sent_ids) > 1 else {}),
                            }
                            if proactive or "msg_id" not in (last_body or {})
                            else {
                                "channel": "tencent",
                                "message_id": last_result["id"],
                                "reply_to": send["msg_id"],
                                "seq": send["msg_seq"],
                                **({"message_ids": sent_ids} if len(sent_ids) > 1 else {}),
                            }
                        )
                        return settle("sent", origin="tencent_api", receipt=receipt)

                    reply, used_body = await post_with_fallback(send)
                    if reply.status_code in (401, 403):
                        self.token = None
                        return settle(
                            "failed", error=f"腾讯拒绝本次回复（HTTP {reply.status_code}）"
                        )
                    if reply.status_code in (400, 429):
                        code = None
                        try:
                            body = reply.json()
                            if isinstance(body, dict) and isinstance(body.get("code"), int):
                                code = body["code"]
                        except ValueError:
                            pass
                        suffix = f"，错误码 {code}" if code is not None else ""
                        return settle(
                            "failed",
                            error=f"腾讯未受理本次消息（HTTP {reply.status_code}{suffix}）",
                        )
                    if not reply.is_success:
                        return settle(
                            "unknown", error=f"平台返回 HTTP {reply.status_code}，需核对原发送"
                        )
                    result = reply.json()
                    if (
                        not isinstance(result, dict)
                        or not isinstance(result.get("id"), str)
                        or not result["id"].strip()
                        or len(result["id"]) > 512
                    ):
                        raise ValueError("缺少消息编号")
                    receipt = (
                        {"channel": "tencent", "message_id": result["id"], "proactive": True}
                        if proactive or "msg_id" not in used_body
                        else {
                            "channel": "tencent",
                            "message_id": result["id"],
                            "reply_to": used_body["msg_id"],
                            "seq": used_body["msg_seq"],
                        }
                    )
                    return settle("sent", origin="tencent_api", receipt=receipt)
                except PermissionError as exc:
                    return settle("failed", error=str(exc))
                except asyncio.CancelledError:
                    settle("unknown", error="等待腾讯回执时中断")
                    raise
                except ValueError as exc:
                    if images and "图片" in str(exc):
                        return settle("failed", error=str(exc))
                    return settle("unknown", error="未取得有效腾讯回执，需核对原发送")
                except httpx.HTTPError:
                    return settle("unknown", error="未取得有效腾讯回执，需核对原发送")

    async def _dispatch_loop(self):
        while not self.k._stopped:
            self.changed.clear()
            sent = await self.dispatch_once()
            if sent is not None:
                if sent.get("status") == "sent" and not self.k._stopped:
                    cfg, _ = self.config()
                    if cfg.bubble_delay_seconds > 0:
                        has_more = bool(
                            self.k.db.rows(
                                "SELECT 1 FROM deliveries d JOIN channel_routes r "
                                "ON r.id=d.conversation_id WHERE r.channel='tencent' "
                                "AND r.account=? AND d.status='pending' LIMIT 1",
                                (cfg.app_id,),
                            )
                        )
                        if has_more:
                            await asyncio.sleep(cfg.bubble_delay_seconds)
                continue
            if not self.k._stopped:
                delay = self.retry_at - monotonic()
                try:
                    await asyncio.wait_for(self.changed.wait(), delay if delay > 0 else None)
                except TimeoutError:
                    pass

    async def run(self):
        await asyncio.gather(self._dispatch_loop(), self.gateway.run())

    def status(self, view="all", offset=0, limit=30):
        try:
            from cryptography.hazmat.primitives.asymmetric import ed25519

            signer = ed25519.Ed25519PrivateKey is not None
        except ImportError:
            signer = False
        with self.k.db.read() as tx:
            row = self.k.config.get(self.config_key)
            cfg = TencentSettings.model_validate(row["content"])
            checks = evidence.connection_checks(tx, cfg)
            scheduler = self.k.scheduler.settings()
            return {
                "config": row | {"content": cfg.model_dump(mode="json")},
                "wait_reason": self.wait_reason
                if cfg.enabled and self.retry_revision == row["revision"]
                else "",
                "connection": {
                    "secret_ready": bool(os.environ.get(cfg.secret_env)),
                    "signer_ready": signer,
                    "transport": cfg.transport,
                    "allow_outreach": cfg.allow_outreach,
                    "scheduler_enabled": scheduler.enabled and scheduler.chat_enabled,
                    "credential": checks.get("credential"),
                    "callback": checks.get("callback"),
                    "gateway": checks.get("gateway"),
                },
                **evidence.account_records(tx, cfg.app_id, view, offset, limit),
            }
