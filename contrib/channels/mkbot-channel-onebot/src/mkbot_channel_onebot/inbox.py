"""已签名的渠道事件入库，角色开始处理该批留言时才读取图片和语音。"""

from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from typing import TYPE_CHECKING

import httpx

from mkbot.actions.outbox import DeliveryRejected
from mkbot.assets.service import MAX_IMAGES
from mkbot.domain.errors import Conflict, ContextInvalidated
from mkbot.domain.models import InboundEvent
from mkbot.runtime.clock import timestamp
from mkbot.runtime.lifecycle import audit
from mkbot.storage.database import encode
from mkbot_channel_onebot.protocol import (
    RemoteUnavailable,
    client_for,
    image_bytes,
    native_message,
    platform_id,
    proof,
    standalone_face,
)
from mkbot_channel_onebot.records import fetch_record

if TYPE_CHECKING:
    from mkbot_channel_onebot.channel import OneBotChannel


@dataclass(frozen=True)
class OneBotMedia:
    channel: "OneBotChannel"
    event_id: str
    ordinal: int
    activity_id: str
    kind: str
    revision: int | None

    @property
    def media_type(self):
        return "audio" if self.kind == "record" else self.kind

    def source_in(self, tx, conversation_id):
        if self.revision is not None and self.channel.config()[1] != self.revision:
            raise ContextInvalidated("渠道设置已变化")
        self.channel.k.lifecycle.check_admission(tx, self.activity_id)
        source = "event:" + self.event_id
        allowed = tx.execute(
            "SELECT 1 FROM onebot_media m JOIN onebot_events e ON e.event_id=m.event_id "
            "WHERE e.route_id=? AND m.event_id=? AND m.ordinal=? AND m.kind=? "
            "AND m.state='pending' AND NOT EXISTS "
            "(SELECT 1 FROM memory_suppression WHERE source_id=?)",
            (conversation_id, self.event_id, self.ordinal, self.kind, source),
        ).fetchone()
        if not allowed:
            raise ContextInvalidated("附件已处理或来信已撤回")
        return source

    def attach_in(self, tx, asset_id):
        tx.execute(
            "UPDATE onebot_media SET asset_id=?,state='ready',locator=NULL "
            "WHERE event_id=? AND ordinal=?",
            (asset_id, self.event_id, self.ordinal),
        )


def stored_attachments_in(tx, audience, event_id, attachments):
    """只读已经落库的原件。引用和重启后回读都不重新向平台取件。"""
    rows = tx.execute(
        "SELECT m.kind,m.ordinal,m.state,m.asset_id FROM onebot_media m "
        "JOIN onebot_events e ON e.event_id=m.event_id WHERE e.route_id=? AND m.event_id=?",
        (audience, event_id),
    )
    stored = {(r["kind"], r["ordinal"]): r for r in rows}
    files = []
    for item in attachments:
        if not isinstance(item, dict):
            continue
        kind = "record" if "onebot_record" in item else "image"
        ordinal = item.get("onebot_" + kind)
        row = stored.get((kind, ordinal)) if type(ordinal) is int else None
        if item.get("id") or not row:
            files.append(item)
        elif row["state"] == "ready":
            files.append({"id": row["asset_id"]})
        elif kind == "record" and row["state"] in ("pending", "unavailable"):
            files.append(
                {
                    "name": "QQ语音",
                    "kind": "audio",
                    "media_state": row["state"],
                    "notice": "尚未取得可读录音，无法判断语音内容。",
                }
            )
        else:
            files.append(item)
    return files


def _event_time(packet):
    seconds = packet.get("time")
    if type(seconds) is not int or not 0 <= seconds <= 253402300799:
        raise ValueError("事件时间无效")
    return seconds


def _withdraw_in(kernel, tx, event_id, receipt):
    reason = "这条 QQ 来信已撤回"
    if not tx.execute(
        "UPDATE onebot_recalls SET event_id=? WHERE route_id=? AND message_id=? AND sender_id=? "
        "AND event_id IS NULL",
        (event_id, *receipt),
    ).rowcount:
        return False
    source = "event:" + event_id
    if not tx.execute("SELECT 1 FROM memory_sources WHERE id=?", (source,)).fetchone():
        kernel.memory._source(tx, source)
    tx.execute(
        "UPDATE inbox SET status='ignored',decision=NULL,reason=?,revisit_at=NULL,"
        "recovery_root_id=NULL WHERE event_id=?",
        (reason, event_id),
    )
    tx.execute(
        "UPDATE events SET payload=json_set(payload,'$.text','','$.attachments',json('[]'),"
        "'$.directed',json('false')) WHERE id=?",
        (event_id,),
    )
    recall_row = tx.execute(
        "SELECT recalled_at,operator_id FROM onebot_recalls WHERE event_id=?", (event_id,)
    ).fetchone()
    if recall_row:
        kernel.inbox.mark_recalled_in(
            tx, event_id, recall_row["recalled_at"], recall_row["operator_id"]
        )
    kernel.scheduler.replies.recall_source_in(tx, event_id, reason)
    audit(tx, "onebot.message_recalled", event_id, {}, timestamp(kernel.clock.now()))
    return True


def _receive_recall(kernel, settings, packet):
    sender = str(platform_id(packet.get("user_id")))
    group = packet["notice_type"] == "group_recall"
    operator = str(platform_id(packet.get("operator_id"))) if group else sender
    if sender == settings.self_id:
        return
    peer = str(platform_id(packet.get("group_id"))) if group else sender
    route = f"onebot:{settings.self_id}:{'group' if group else 'private'}:{peer}"
    mid = platform_id(packet.get("message_id"), message=True)
    seconds = _event_time(packet)
    with kernel.db.transaction() as tx:
        original = tx.execute(
            "SELECT e.id,e.sender_id,i.status,unixepoch(e.occurred_at) AS sent_at,"
            "EXISTS(SELECT 1 FROM memory_suppression WHERE source_id='event:'||e.id) AS forgotten "
            "FROM onebot_events m JOIN events e ON e.id=m.event_id JOIN inbox i ON i.event_id=e.id "
            "WHERE m.route_id=? AND m.message_id=?",
            (route, mid),
        ).fetchone()
        if original and (
            (original["status"] == "ignored" and not original["forgotten"])
            or sender != original["sender_id"]
            or seconds < original["sent_at"]
        ):
            return
        # 上报可能乱序。只保存渠道坐标，原消息到达时在入箱事务内再次核对。
        tx.execute(
            "INSERT INTO onebot_recalls(route_id,message_id,sender_id,recalled_at,operator_id) "
            "VALUES(?,?,?,?,?) ON CONFLICT(route_id,message_id,sender_id) DO UPDATE SET "
            "recalled_at=excluded.recalled_at,operator_id=excluded.operator_id "
            "WHERE onebot_recalls.event_id IS NULL "
            "AND excluded.recalled_at>onebot_recalls.recalled_at",
            (route, mid, sender, seconds, operator),
        )
        changed = original and _withdraw_in(kernel, tx, original["id"], (route, mid, sender))
    if changed:
        kernel.notify()


def _queue_media(tx, event_id, media):
    tx.executemany(
        "INSERT INTO onebot_media(event_id,ordinal,kind,locator,state) VALUES(?,?,?,?,'pending') "
        "ON CONFLICT(event_id,ordinal) DO UPDATE SET locator=excluded.locator,state='pending',"
        "detail='' WHERE onebot_media.kind=excluded.kind AND (onebot_media.state='pending' OR "
        "(onebot_media.kind='record' AND onebot_media.state='unavailable'))",
        [(event_id, ordinal, kind, locator) for kind, ordinal, locator in media],
    )


def receive(kernel, settings, packet):
    if not isinstance(packet, dict) or str(platform_id(packet.get("self_id"))) != settings.self_id:
        raise ValueError("事件不属于当前渠道账号")
    if packet.get("post_type") == "notice" and packet.get("notice_type") in (
        "friend_recall",
        "group_recall",
    ):
        return _receive_recall(kernel, settings, packet)
    if packet.get("post_type") != "message":
        return
    kind, account = packet.get("message_type"), settings.self_id
    if kind not in ("private", "group"):
        raise ValueError("消息未标明私聊或群聊")
    sender = str(platform_id(packet.get("user_id")))
    if sender == account and kind == "private":
        return  # 私聊的自身回显没有可靠的收件人字段。
    peer = str(platform_id(packet.get("group_id"))) if kind == "group" else sender
    mid = platform_id(packet.get("message_id"), message=True)
    seconds = _event_time(packet)
    text, parts, media, reply, mentioned = native_message(packet.get("message"), account)
    if len(text) > 100_000:
        raise ValueError("消息文字过长")
    route = f"onebot:{account}:{kind}:{peer}"
    fingerprint = proof([sender, seconds, parts])
    is_face = kind == "private" and standalone_face(parts)
    attachments = (
        [{"onebot_" + typ: ordinal} for typ, ordinal, _ in media] if sender != account else []
    )
    with kernel.db.transaction() as tx:
        existing = tx.execute(
            "SELECT fingerprint,event_id,standalone_face FROM onebot_events "
            "WHERE route_id=? AND message_id=?",
            (route, mid),
        ).fetchone()
        if existing:
            old_record = False
            if fingerprint != existing["fingerprint"]:
                if any(typ == "record" for typ, _, _ in media):
                    legacy = native_message(packet["message"], account, legacy_records=True)[1]
                    old_record = proof([sender, seconds, legacy]) == existing["fingerprint"]
                if not old_record:
                    raise Conflict("同一会话的平台消息编号对应不同内容")
            event_id = existing["event_id"]
            if (
                attachments
                and any(typ == "record" for typ, _, _ in media)
                and tx.execute(
                    "SELECT 1 FROM inbox WHERE event_id=? AND status IN ('pending','deferred') "
                    "AND (?=0 OR review_activity_id IS NULL) "
                    "AND NOT EXISTS (SELECT 1 FROM inbox_leases WHERE event_id=?) "
                    "AND NOT EXISTS (SELECT 1 FROM memory_suppression WHERE source_id='event:'||?)",
                    (event_id, old_record, event_id, event_id),
                ).fetchone()
            ):
                if old_record:
                    tx.execute(
                        "UPDATE events SET payload=json_set(payload,'$.text',?,"
                        "'$.attachments',json(?)) WHERE id=?",
                        (text, encode(attachments), event_id),
                    )
                    tx.execute(
                        "UPDATE onebot_events SET fingerprint=? WHERE event_id=?",
                        (fingerprint, event_id),
                    )
                _queue_media(tx, event_id, media)
            if is_face and not existing["standalone_face"]:
                # 旧包的指纹还原不了自定义表情字段。渠道重放时可据原生消息段补认。
                tx.execute(
                    "UPDATE onebot_events SET standalone_face=1 WHERE event_id=? "
                    "AND EXISTS (SELECT 1 FROM inbox i WHERE i.event_id=onebot_events.event_id "
                    "AND i.status IN ('pending','deferred')) AND NOT EXISTS "
                    "(SELECT 1 FROM inbox_leases l WHERE l.event_id=onebot_events.event_id)",
                    (existing["event_id"],),
                )
            return
        quoted = []
        if reply is not None:
            quoted = tx.execute(
                "SELECT 'delivery:'||d.id FROM onebot_attempts a JOIN deliveries d "
                "ON d.work_id=a.work_id WHERE a.route_id=? AND a.message_id=? AND d.status='sent' "
                "UNION ALL SELECT 'event:'||e.event_id FROM onebot_events e JOIN inbox i "
                "ON i.event_id=e.event_id WHERE e.route_id=? AND e.message_id=? "
                "AND i.status!='ignored'",
                (route, reply, route, reply),
            ).fetchall()
        source = quoted[0][0] if len(quoted) == 1 else None
        tx.execute(
            "INSERT OR IGNORE INTO channel_routes VALUES(?,'onebot',?,?,?)",
            (route, account, kind, peer),
        )
        event = InboundEvent(
            source="onebot-" + account,
            external_id=f"{kind}:{peer}:{mid}",
            sender_id=sender,
            conversation_id=route,
            conversation_kind=kind,
            text=text,
            directed=kind == "private"
            or mentioned
            or bool(source and source.startswith("delivery:")),
            occurred_at=datetime.fromtimestamp(seconds, UTC),
            attachments=attachments,
        )
        stored = kernel.inbox.receive_in(
            tx, event, self_echo=sender == account, reply_to=source, ordinary=is_face
        )
        if stored["duplicate"]:
            raise Conflict("该平台事件编号已被其他入口占用")
        tx.execute(
            "INSERT INTO onebot_events(event_id,route_id,message_id,fingerprint,reply_to,"
            "reply_source,standalone_face) VALUES(?,?,?,?,?,?,?)",
            (stored["id"], route, mid, fingerprint, reply, source, is_face),
        )
        if stored["status"] != "ignored":
            _queue_media(tx, stored["id"], media)
            if tx.execute(
                "SELECT 1 FROM onebot_recalls WHERE route_id=? AND message_id=? "
                "AND sender_id=? AND recalled_at>=?",
                (route, mid, sender, seconds),
            ).fetchone():
                _withdraw_in(kernel, tx, stored["id"], (route, mid, sender))
    kernel.notify()


async def prepare_media(kernel, activity):
    settings, revision = kernel.channels.get("onebot").config()
    if not settings.enabled or not activity["trigger_event_ids"]:
        return
    rows = kernel.db.rows(
        "SELECT m.event_id,m.ordinal,m.kind FROM onebot_media m "
        "JOIN onebot_events e ON e.event_id=m.event_id JOIN channel_routes r ON r.id=e.route_id "
        "WHERE e.route_id=? AND r.account=? AND m.state='pending' "
        "AND NOT EXISTS(SELECT 1 FROM memory_suppression WHERE source_id='event:'||e.event_id) "
        "AND e.event_id IN (SELECT value FROM json_each(?)) "
        "ORDER BY e.rowid DESC,m.ordinal",
        (
            activity["conversation_id"],
            settings.self_id,
            encode(activity["trigger_event_ids"]),
        ),
    )
    if not rows:
        return
    async with client_for(settings) as client:
        verify_account = partial(
            kernel.channels.get("onebot").verify_account, client, settings, revision
        )
        image_count = 0
        for row in rows:
            key = (row["event_id"], row["ordinal"])
            is_record = row["kind"] == "record"
            if not is_record:
                if image_count >= MAX_IMAGES:
                    continue
                image_count += 1

            pending = kernel.db.rows(
                "SELECT locator FROM onebot_media WHERE event_id=? AND ordinal=? "
                "AND state='pending'",
                key,
            )
            if not pending:
                continue
            locator = pending[0]["locator"]

            def check(key=key, locator=locator):
                with kernel.db.read() as tx:
                    if (
                        kernel.channels.get("onebot").config()[1] != revision
                        or not tx.execute(
                            "SELECT 1 FROM onebot_media WHERE event_id=? AND ordinal=? "
                            "AND state='pending' AND locator=?",
                            (*key, locator),
                        ).fetchone()
                    ):
                        raise ContextInvalidated("来信或渠道设置已变化")
                    kernel.lifecycle.check_admission(tx, activity["id"])

            try:
                check()
                if is_record:
                    name, raw = await fetch_record(client, settings, locator, check, verify_account)
                else:
                    name, raw = "来信图片.png", await image_bytes(client, settings, locator)
                check()
                kernel.assets.store(
                    activity["conversation_id"],
                    name,
                    raw,
                    channel_media=kernel.channels.get("onebot").incoming_media(
                        *key, activity["id"], row["kind"], revision
                    ),
                )
            except (
                ValueError,
                OSError,
                httpx.HTTPError,
                ContextInvalidated,
                Conflict,
                RemoteUnavailable,
                DeliveryRejected,
            ) as exc:
                with kernel.db.transaction() as tx:
                    if kernel.channels.get("onebot").config()[1] != revision:
                        return
                    retry = is_record and isinstance(exc, (RemoteUnavailable, httpx.TransportError))
                    tx.execute(
                        "UPDATE onebot_media SET state=?,detail=?,"
                        "locator=CASE WHEN ? THEN locator END "
                        "WHERE event_id=? AND ordinal=? AND state='pending' AND locator=?",
                        (
                            "pending" if retry else "unavailable",
                            type(exc).__name__,
                            retry,
                            *key,
                            locator,
                        ),
                    )


# 保留原来的图片准备入口，已有调用也沿用相同的批次与撤回检查。
prepare_images = prepare_media
