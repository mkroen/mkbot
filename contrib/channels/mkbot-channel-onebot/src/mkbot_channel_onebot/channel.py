"""OneBot v11 HTTP 投递。领取、平台确认和本地结算分别持久化。"""

import asyncio
import base64
import json
import sqlite3
from datetime import datetime, timedelta

import httpx

from mkbot.actions.outbox import DeliveryRejected
from mkbot.assets.service import MAX_IMAGE_BYTES, MAX_IMAGES
from mkbot.domain.errors import AdmissionDenied, Conflict, ContextInvalidated, NotFound
from mkbot.runtime.chat_batches import reply_event_ids_in
from mkbot.runtime.clock import timestamp
from mkbot.runtime.lifecycle import audit
from mkbot.runtime.outreach_contracts import OutreachControl
from mkbot.storage.database import encode
from mkbot_channel_onebot.protocol import (
    OneBotSettings,
    RemoteUnavailable,
    api_call,
    client_for,
    digest,
    image_bytes,
    image_locator,
    login,
    platform_id,
    proof,
    segment,
    segments,
)


class OneBotChannel:
    id = config_key = "onebot"
    title = "OneBot v11 HTTP"
    settings_type = OneBotSettings
    receives = ("text", "image", "audio", "face", "recall")
    sends = ("text", "image")
    status_path = "/api/channels/onebot"

    def incoming_media(self, event_id, ordinal, activity_id, kind, revision):
        from mkbot_channel_onebot.inbox import OneBotMedia

        return OneBotMedia(self, event_id, ordinal, activity_id, kind, revision)

    @staticmethod
    def router(kernel_dependency):
        from mkbot_channel_onebot.router import create_onebot_router

        return create_onebot_router(kernel_dependency)

    def __init__(self, kernel):
        self.k, self.db = kernel, kernel.db
        self.changed = asyncio.Event()
        self._dispatch = asyncio.Lock()
        with kernel.db.transaction() as tx:
            tx.execute(
                "CREATE TABLE IF NOT EXISTS onebot_events ("
                "event_id TEXT PRIMARY KEY REFERENCES events(id),"
                "route_id TEXT NOT NULL REFERENCES channel_routes(id),"
                "message_id INTEGER NOT NULL,fingerprint TEXT NOT NULL,"
                "reply_to INTEGER,reply_source TEXT,"
                "standalone_face INTEGER NOT NULL DEFAULT 0 CHECK(standalone_face IN (0,1)),"
                "UNIQUE(route_id,message_id))"
            )
            tx.execute(
                "CREATE INDEX IF NOT EXISTS onebot_private_faces ON onebot_events"
                "(route_id,event_id) WHERE standalone_face=1"
            )
            tx.execute(
                "CREATE TABLE IF NOT EXISTS onebot_media ("
                "event_id TEXT NOT NULL REFERENCES onebot_events(event_id),"
                "ordinal INTEGER NOT NULL,"
                "kind TEXT NOT NULL DEFAULT 'image' CHECK(kind IN ('image','record')),"
                "locator TEXT,state TEXT NOT NULL,asset_id TEXT REFERENCES assets(id),"
                "detail TEXT NOT NULL DEFAULT '',PRIMARY KEY(event_id,ordinal))"
            )
            tx.execute(
                "CREATE TABLE IF NOT EXISTS onebot_attempts ("
                "work_id TEXT PRIMARY KEY REFERENCES work(id),"
                "delivery_id TEXT NOT NULL REFERENCES deliveries(id),"
                "route_id TEXT NOT NULL REFERENCES channel_routes(id),"
                "fingerprint TEXT NOT NULL,started_at TEXT NOT NULL,"
                "message_id INTEGER,confirmed_by TEXT,confirmed_at TEXT,"
                "UNIQUE(route_id,message_id))"
            )
            tx.execute(
                "CREATE INDEX IF NOT EXISTS onebot_attempt_delivery ON onebot_attempts(delivery_id)"
            )
            tx.execute(
                "CREATE TABLE IF NOT EXISTS onebot_api_wait ("
                "id INTEGER PRIMARY KEY CHECK(id=1),revision INTEGER NOT NULL,"
                "due_at TEXT NOT NULL,detail TEXT NOT NULL)"
            )
            tx.execute(
                "CREATE TABLE IF NOT EXISTS onebot_recalls ("
                "route_id TEXT NOT NULL,message_id INTEGER NOT NULL,sender_id TEXT NOT NULL,"
                "recalled_at INTEGER NOT NULL,operator_id TEXT NOT NULL,"
                "event_id TEXT UNIQUE REFERENCES onebot_events(event_id),"
                "PRIMARY KEY(route_id,message_id,sender_id))"
            )

    def resolve_attachments_in(self, tx, audience, event_id, attachments):
        if not any(
            isinstance(item, dict) and ("onebot_record" in item or "onebot_image" in item)
            for item in attachments
        ):
            return attachments
        from mkbot_channel_onebot.inbox import stored_attachments_in

        return stored_attachments_in(tx, audience, event_id, attachments)

    def on_source_forgotten_in(self, tx, source_id):
        if source_id.startswith("event:"):
            tx.execute(
                "UPDATE onebot_media SET state='withdrawn',locator=NULL,asset_id=NULL "
                "WHERE event_id=?",
                (source_id[6:],),
            )

    def on_events_finalized_in(self, tx, event_ids):
        tx.execute(
            "UPDATE onebot_media SET state='unavailable',locator=NULL "
            "WHERE event_id IN (SELECT value FROM json_each(?)) AND kind='record' "
            "AND state='pending'",
            (encode(list(event_ids)),),
        )

    def inbox_voice_records_in(self, tx, event_ids):
        rows = tx.execute(
            "SELECT m.event_id,CASE "
            "WHEN m.state='pending' AND m.detail!='' THEN 'retry' "
            "WHEN m.state!='ready' THEN m.state "
            "WHEN EXISTS (SELECT 1 FROM audio_transcripts t WHERE t.asset_id=m.asset_id "
            "AND json_array_length(t.body,'$.segments')>0) THEN 'transcribed' "
            "WHEN EXISTS (SELECT 1 FROM audio_transcripts t WHERE t.asset_id=m.asset_id) "
            "THEN 'no_speech' ELSE 'ready' END AS voice_state FROM onebot_media m "
            "WHERE m.kind='record' AND m.event_id IN (SELECT value FROM json_each(?)) "
            "ORDER BY m.event_id,m.ordinal",
            (encode(list(event_ids)),),
        ).fetchall()
        grouped = {}
        for row in rows:
            grouped.setdefault(row["event_id"], []).append(row["voice_state"])
        return grouped

    def config(self):
        cfg = self.k.config.get("onebot")
        return OneBotSettings.model_validate(cfg["content"]), cfg["revision"]

    async def prepare(self, activity):
        from mkbot_channel_onebot.inbox import prepare_media

        await prepare_media(self.k, activity)

    def outreach_block(self, route):
        settings, _ = self.config()
        if not settings.enabled or settings.self_id != route["account"]:
            return "等待原渠道账号启用"
        return None

    def _outgoing(self, tx, delivery, route):
        payload = json.loads(delivery["payload"])
        text, attachments = payload.get("text", ""), payload.get("attachments", [])
        if not isinstance(text, str) or not isinstance(attachments, list):
            raise ValueError("渠道正文或附件格式无效")
        parts, identity = [], []
        if delivery["activity_id"]:
            quoted = tx.execute(
                "SELECT message_id FROM onebot_events WHERE route_id=? AND event_id IN "
                "(SELECT value FROM json_each(?)) ORDER BY standalone_face,rowid DESC LIMIT 1",
                (route["id"], encode(reply_event_ids_in(tx, delivery["activity_id"]))),
            ).fetchone()
            if quoted:
                parts.append(segment("reply", id=str(quoted[0])))
                identity.append(["reply", quoted[0]])
        if text:
            parts.append(segment("text", text=text))
            identity.append(["text", text])
        if attachments:
            if not delivery["activity_id"] or len(attachments) > MAX_IMAGES:
                raise ValueError("附件需要本次活动的来源，单条消息最多四张图片")
            allowed = self.k.assets.reply_attachments(delivery["activity_id"], route["id"])
            if attachments != allowed:
                raise ContextInvalidated("待投递图片与本次活动的附件回执不符")
            for item in allowed:
                data = self.k.assets.read(item["id"], route["id"])
                parts.append(
                    segment("image", file="base64://" + base64.b64encode(data).decode("ascii"))
                )
                identity.append(["image", digest(data)])
        if not text and not attachments:
            raise ValueError("渠道消息没有可投递的内容")
        return parts, proof(identity)

    def _next(self, config, revision):
        now = timestamp(self.k.clock.now())
        earliest = None
        with self.db.read() as tx:
            for candidate in tx.execute(
                "SELECT * FROM (SELECT r.*,d.id AS delivery_id,d.rowid AS seq,u.request_id,"
                "max(coalesce(w.due_at,''),coalesce(b.due_at,'')) AS due FROM deliveries d "
                "JOIN channel_routes r ON r.id=d.conversation_id "
                "LEFT JOIN outreach_runs u ON u.activity_id=d.activity_id "
                "LEFT JOIN channel_waits w ON w.delivery_id=d.id AND w.revision=? "
                "LEFT JOIN onebot_api_wait b ON b.revision=? "
                "WHERE r.channel='onebot' AND r.account=? AND d.status='pending') "
                "ORDER BY CASE WHEN due<=? THEN '' ELSE due END,seq",
                (revision, revision, config.self_id, now),
            ):
                row = dict(candidate)
                if row["request_id"]:
                    request = self.k.outreach._request(tx, row["request_id"])
                    ready, _ = self.k.outreach._ready_at(tx, request)
                    if ready is None:
                        continue
                    if ready > self.k.clock.now():
                        row["due"] = max(row["due"], timestamp(ready))
                if row["due"] <= now:
                    return row
                if earliest is None or row["due"] < earliest["due"]:
                    earliest = row
        return earliest

    def _defer(self, did, revision, detail):
        due = timestamp(self.k.clock.now() + timedelta(seconds=30))
        with self.db.transaction() as tx:
            tx.execute(
                "INSERT OR REPLACE INTO channel_waits SELECT id,?,?,? FROM deliveries "
                "WHERE id=? AND status='pending'",
                (revision, due, detail, did),
            )

    async def verify_account(self, client, config, revision):
        """自动投递和录音转换共用账号冷却，旧配置的探测不能改变新账号状态。"""
        wait = self.db.rows(
            "SELECT detail FROM onebot_api_wait WHERE revision=? AND due_at>?",
            (revision, timestamp(self.k.clock.now())),
        )
        if wait:
            raise RemoteUnavailable(wait[0]["detail"])
        try:
            await login(client, config)
        except (httpx.HTTPError, RemoteUnavailable, DeliveryRejected, Conflict, ValueError) as exc:
            detail = (
                type(exc).__name__ if isinstance(exc, (httpx.HTTPError, ValueError)) else str(exc)
            )
            due = timestamp(self.k.clock.now() + timedelta(seconds=30))
            with self.db.transaction() as tx:
                if self.config()[1] == revision:
                    tx.execute(
                        "INSERT OR REPLACE INTO onebot_api_wait VALUES(1,?,?,?)",
                        (revision, due, detail),
                    )
            raise
        with self.db.transaction() as tx:
            tx.execute("DELETE FROM onebot_api_wait WHERE revision=?", (revision,))

    def _cancel_draft(self, did, reason):
        now = timestamp(self.k.clock.now())
        with self.db.transaction() as tx:
            if tx.execute(
                "UPDATE deliveries SET status='cancelled',error=?,updated_at=? "
                "WHERE id=? AND status='pending'",
                (reason, now, did),
            ).rowcount:
                audit(tx, "delivery.cancelled", did, {"reason": reason}, now)
                self.k.lifecycle.try_sleep(tx)
        self.k.notify()

    def _record(self, did, work, mid, method):
        now = timestamp(self.k.clock.now())
        try:
            with self.db.transaction() as tx:
                row = tx.execute(
                    "SELECT a.* FROM onebot_attempts a JOIN deliveries d ON d.id=a.delivery_id "
                    "WHERE a.work_id=d.work_id AND d.id=? AND a.work_id=? "
                    "AND d.status IN ('sending','unknown','sent')",
                    (did, work),
                ).fetchone()
                if not row or (row["message_id"] is not None and row["message_id"] != mid):
                    raise Conflict("该消息编号与原发送尝试不符")
                if row["message_id"] is None:
                    tx.execute(
                        "UPDATE onebot_attempts SET message_id=?,confirmed_by=?,confirmed_at=? "
                        "WHERE work_id=?",
                        (mid, method, now, work),
                    )
        except sqlite3.IntegrityError:
            raise Conflict("此会话的平台回执已属于另一条投递") from None

    def _settle_recorded(self, did, work):
        row = self.db.rows(
            "SELECT a.*,r.account,r.kind,r.peer FROM onebot_attempts a JOIN channel_routes r "
            "ON r.id=a.route_id WHERE a.work_id=? AND a.delivery_id=? AND a.message_id IS NOT NULL",
            (work, did),
        )[0]
        receipt = {
            "channel": "onebot",
            **{
                key: row[key]
                for key in (
                    "account",
                    "kind",
                    "peer",
                    "message_id",
                    "work_id",
                    "confirmed_by",
                    "confirmed_at",
                )
            },
        }
        return self.k.outbox.settle(did, "sent", receipt=receipt, expected_work=work)

    def recover(self):
        for row in self.db.rows(
            "SELECT d.id,d.work_id FROM deliveries d JOIN onebot_attempts a ON a.work_id=d.work_id "
            "WHERE d.status IN ('unknown','sending') AND a.message_id IS NOT NULL"
        ):
            self._settle_recorded(row["id"], row["work_id"])

    async def dispatch_once(self):
        async with self._dispatch:
            config, revision = self.config()
            state = self.k.lifecycle.state()
            if not config.enabled or state["paused"] or state["phase"] == "sleeping":
                return None
            route = self._next(config, revision)
            if not route or route["due"] > timestamp(self.k.clock.now()):
                return None
            did, message = route["delivery_id"], []

            def bind(tx, delivery, work):
                if self.config()[1] != revision:
                    raise AdmissionDenied("渠道配置已变化")
                parts, fingerprint = self._outgoing(tx, delivery, route)
                message.extend(parts)
                tx.execute(
                    "INSERT INTO onebot_attempts"
                    "(work_id,delivery_id,route_id,fingerprint,started_at) "
                    "VALUES(?,?,?,?,?)",
                    (work, did, route["id"], fingerprint, timestamp(self.k.clock.now())),
                )
                tx.execute("DELETE FROM channel_waits WHERE delivery_id=?", (did,))

            async with client_for(config) as client:
                try:
                    await self.verify_account(client, config, revision)
                except (
                    httpx.HTTPError,
                    RemoteUnavailable,
                    DeliveryRejected,
                    Conflict,
                    ValueError,
                ):
                    return self.k.outbox.get(did)
                try:
                    claimed = self.k.outbox.claim(did, on_claim=bind)
                except AdmissionDenied as exc:
                    self._defer(did, revision, str(exc))
                    return self.k.outbox.get(did)
                except (ValueError, ContextInvalidated, Conflict, NotFound) as exc:
                    self._cancel_draft(did, str(exc))
                    return self.k.outbox.get(did)
                work = claimed["work_id"]
                kind = route["kind"]
                params = {
                    "user_id" if kind == "private" else "group_id": int(route["peer"]),
                    "message": message,
                }
                try:
                    data = await api_call(client, config, "send_" + kind + "_msg", params)
                    mid = platform_id(data.get("message_id"), message=True)
                    self._record(did, work, mid, "send")
                except DeliveryRejected as exc:
                    return self.k.outbox.settle(did, "failed", error=str(exc), expected_work=work)
                except asyncio.CancelledError:
                    self.k.outbox.settle(
                        did, "unknown", error="等待渠道回执时中断", expected_work=work
                    )
                    raise
                except (httpx.HTTPError, RemoteUnavailable, Conflict, ValueError) as exc:
                    detail = (
                        "连接中断，平台接收结果未知"
                        if isinstance(exc, httpx.HTTPError)
                        else str(exc)
                    )
                    return self.k.outbox.settle(did, "unknown", error=detail, expected_work=work)
                return self._settle_recorded(did, work)

    def next_wait(self):
        settings, revision = self.config()
        state = self.k.lifecycle.state()
        if not settings.enabled or state["paused"] or state["phase"] == "sleeping":
            return None
        next_row = self._next(settings, revision)
        if not next_row:
            return None
        if not next_row["due"]:
            return 0
        return max(
            0, (datetime.fromisoformat(next_row["due"]) - self.k.clock.now()).total_seconds()
        )

    async def run(self):
        while not self.k._stopped:
            self.changed.clear()
            if await self.dispatch_once() is not None:
                continue
            if not self.k._stopped:
                try:
                    await asyncio.wait_for(self.changed.wait(), timeout=self.next_wait())
                except TimeoutError:
                    pass

    async def lookup(self, did, message_id):
        mid = platform_id(message_id, message=True)
        rows = self.db.rows(
            "SELECT a.*,d.status,r.kind,r.peer,r.account FROM deliveries d JOIN onebot_attempts a "
            "ON a.work_id=d.work_id JOIN channel_routes r ON r.id=a.route_id WHERE d.id=?",
            (did,),
        )
        if not rows:
            raise NotFound("找不到渠道发送尝试")
        attempt = rows[0]
        if attempt["message_id"] == mid and attempt["status"] in ("unknown", "sent"):
            return self._settle_recorded(did, attempt["work_id"])
        if attempt["status"] != "unknown":
            raise Conflict("只能核对仍然未知的原投递")
        config, revision = self.config()
        if not config.enabled or config.self_id != attempt["account"]:
            raise Conflict("请连接原发送账号后再核对")
        try:
            async with client_for(config) as client:
                await login(client, config)
                record = await api_call(
                    client,
                    config,
                    "get_msg",
                    {"message_id": mid},
                    limit=4 * ((MAX_IMAGE_BYTES + 2) // 3) * MAX_IMAGES + 512_000,
                )
                kind = attempt["kind"]
                destination = record.get("group_id" if kind == "group" else "target_id")
                sender = record.get("sender")
                moment = record.get("time")
                if (
                    not isinstance(sender, dict)
                    or str(platform_id(sender.get("user_id"))) != config.self_id
                    or record.get("message_type") != kind
                    or platform_id(record.get("message_id"), message=True) != mid
                    or str(platform_id(destination)) != attempt["peer"]
                    or type(moment) is not int
                    or not int(datetime.fromisoformat(attempt["started_at"]).timestamp())
                    <= moment
                    <= int(self.k.clock.now().timestamp())
                ):
                    raise Conflict("平台记录的账号、会话、编号或发送时间与原尝试不符")
                identity = []
                parts = segments(record.get("message"))
                if sum(item["type"] == "image" for item in parts) > MAX_IMAGES:
                    raise Conflict("平台记录的图片数量与原尝试不符")
                for item in parts:
                    seg, data = item["type"], item["data"]
                    if seg == "image":
                        value = digest(await image_bytes(client, config, image_locator(data)))
                    elif seg == "reply":
                        value = platform_id(data.get("id"), message=True)
                    elif seg == "text" and isinstance(data.get("text"), str):
                        value = data["text"]
                    else:
                        raise Conflict("平台记录含有无法核对的消息段")
                    identity.append([seg, value])
        except (ValueError, httpx.HTTPError, RemoteUnavailable, DeliveryRejected):
            raise Conflict("平台未提供完整可核对的消息记录") from None
        if self.config()[1] != revision or proof(identity) != attempt["fingerprint"]:
            raise Conflict("渠道配置或消息内容与原尝试不符")
        if self.db.rows(
            "SELECT 1 FROM onebot_attempts a JOIN deliveries d ON d.work_id=a.work_id "
            "WHERE a.route_id=? AND a.fingerprint=? AND a.work_id!=? AND a.message_id IS NULL "
            "AND d.status IN ('unknown','sending') AND unixepoch(a.started_at)<=?",
            (attempt["route_id"], attempt["fingerprint"], attempt["work_id"], moment),
        ):
            raise Conflict("同一会话存在相同内容的其他未知尝试，无法区分原投递")
        self._record(did, attempt["work_id"], mid, "operator_id+get_msg")
        return self._settle_recorded(did, attempt["work_id"])

    def retry(self, did):
        if not self.db.rows("SELECT 1 FROM onebot_attempts WHERE delivery_id=?", (did,)):
            raise NotFound("找不到渠道发送尝试")
        delivery = self.k.outbox.get(did)
        if delivery["status"] != "failed":
            raise AdmissionDenied("只能重试已确认失败的原投递")
        self.k.outreach.tick()
        contact = self.db.rows(
            "SELECT id,revision FROM outreach_requests WHERE delivery_id=?", (did,)
        )
        plan = self.db.rows(
            "SELECT plan_id FROM plan_changes WHERE notice_delivery_id=? UNION "
            "SELECT activity_id FROM activity_plans WHERE ? IN "
            "(announcement_delivery_id,fulfillment_delivery_id) UNION "
            "SELECT plan_id FROM plan_runs WHERE activity_id=?",
            (did, did, delivery["activity_id"]),
        )
        if contact:
            row = contact[0]
            self.k.outreach.retry(
                row["id"],
                OutreachControl(
                    expected_revision=row["revision"], reason="管理者在消息渠道重试原投递"
                ),
            )
        elif plan:
            self.k.plans.retry_delivery(plan[0]["plan_id"], did)
        else:
            self.k.outbox.retry(did)
        self.k.notify()
        return self.k.outbox.get(did)

    def _account_health(self, config):
        enabled = config["content"]["enabled"]
        if enabled:
            waits = self.db.rows(
                "SELECT detail AS reason,due_at AS retry_at FROM onebot_api_wait WHERE revision=?",
                (config["revision"],),
            )
            if waits:
                wait = waits[0]
                cooling = wait["retry_at"] > timestamp(self.k.clock.now())
                return wait | {"state": "cooldown" if cooling else "retry_due"}
        return {"state": "clear" if enabled else "disabled", "reason": None, "retry_at": None}

    def status(self):
        with self.db.read():
            config = self.k.config.get("onebot")
            deliveries = self.db.rows(
                "SELECT d.id,d.status,d.attempts,d.error,r.kind,r.peer,r.account,r.id AS route_id,"
                "a.message_id,a.confirmed_by,coalesce(b.detail,w.detail) AS waiting_reason,"
                "coalesce(b.due_at,w.due_at) AS due_at "
                "FROM deliveries d JOIN channel_routes r ON r.id=d.conversation_id "
                "LEFT JOIN onebot_attempts a ON a.work_id=d.work_id LEFT JOIN channel_waits w "
                "ON w.delivery_id=d.id AND d.status='pending' AND w.revision=? "
                "LEFT JOIN onebot_api_wait b ON b.revision=? "
                "AND d.status='pending' AND r.account=? "
                "WHERE r.channel='onebot' ORDER BY d.rowid DESC LIMIT 100",
                (config["revision"], config["revision"], config["content"]["self_id"]),
            )
            sent = [row for row in deliveries if row["status"] == "sent"]
            citations = self.k.reading.citations(
                sorted({row["route_id"] for row in sent}), [row["id"] for row in sent]
            )
            for row in deliveries:
                row["voice_quotes"] = [
                    source
                    for source in citations.get("delivery:" + row["id"], [])
                    if source["quoted"] and source.get("audio")
                ]
            return {
                "config": config,
                "health": self._account_health(config),
                "conversations": self.db.rows(
                    "SELECT id,account,kind,peer FROM channel_routes WHERE channel='onebot' "
                    "ORDER BY rowid DESC LIMIT 200"
                ),
                "deliveries": deliveries,
            }
