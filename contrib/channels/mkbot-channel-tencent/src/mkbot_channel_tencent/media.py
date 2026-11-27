"""官方 QQ 附件随签名事件登记，角色审阅原会话时才取原件。"""

import asyncio
from collections import Counter
from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import parse_qsl, urlsplit

import httpx

from mkbot.assets import speech
from mkbot.assets.service import IMAGE_TYPES, MAX_FILE_BYTES, MAX_IMAGE_BYTES, MAX_IMAGES
from mkbot.channels.media import origin, read_limited, verified_audio
from mkbot.domain.errors import Conflict, ContextInvalidated
from mkbot.storage.database import encode

if TYPE_CHECKING:
    from mkbot_channel_tencent.channel import TencentChannel

DEFAULT_ORIGIN = "https://multimedia.nt.qq.com.cn"
NAMES = {
    "image": "来信图片",
    "audio": "来信语音",
    "pdf": "来信 PDF",
    "video": "来信视频",
    "file": "来信附件",
}
LEGACY_NOTICE = "[腾讯官方渠道收到附件，当前仅接入文字，附件内容无法读取。]"


def install(tx):
    tx.execute(
        "CREATE TABLE IF NOT EXISTS tencent_media_pending("
        "event_id TEXT NOT NULL REFERENCES tencent_messages(event_id),ordinal INTEGER NOT NULL,"
        "kind TEXT NOT NULL,locator TEXT NOT NULL,PRIMARY KEY(event_id,ordinal))"
    )
    # 审阅结束（含手动跳过与过期）或来源被遗忘时，连同签名下载地址一起释放。
    tx.execute("""CREATE TRIGGER IF NOT EXISTS tencent_close_media AFTER UPDATE OF status ON inbox
        WHEN NEW.status IN ('reviewed','ignored') BEGIN
        DELETE FROM tencent_media_pending WHERE event_id=NEW.event_id; END""")
    tx.execute("""CREATE TRIGGER IF NOT EXISTS tencent_forget_media
        AFTER INSERT ON memory_suppression
        WHEN NEW.source_id LIKE 'event:%' AND EXISTS(
          SELECT 1 FROM tencent_messages WHERE event_id=substr(NEW.source_id,7)) BEGIN
        UPDATE events SET payload=json_set(payload,'$.attachments',json('[]'))
            WHERE id=substr(NEW.source_id,7);
        DELETE FROM tencent_media_pending WHERE event_id=substr(NEW.source_id,7); END""")
    tx.execute("""CREATE TRIGGER IF NOT EXISTS tencent_release_media
        AFTER DELETE ON tencent_media_pending
        BEGIN UPDATE events SET payload=json_set(payload,
            '$.attachments['||OLD.ordinal||'].media_state','unavailable',
            '$.attachments['||OLD.ordinal||'].notice','审阅已结束，未取得原件')
            WHERE id=OLD.event_id
            AND json_extract(payload,'$.attachments['||OLD.ordinal||'].media_state')='pending';
        END""")


def _url(value):
    if not isinstance(value, str) or not value or len(value) > 16384:
        return ""
    if value.startswith("//"):
        value = "https:" + value
    try:
        if origin(value)[0] == "https":
            return value
    except (ValueError, UnicodeError):
        pass
    return ""


def _identity(address):
    if not address:
        return ""
    parts = urlsplit(address)
    params = parse_qsl(parts.query, keep_blank_values=True)
    if any(k == "fileid" and v for k, v in params):
        # 腾讯可以为同一 fileid 更新 rkey。保留其他坐标以区分同名的不同原件。
        return [parts.netloc, parts.path, sorted((k, v) for k, v in params if k != "rkey")]
    return address


def _values(data, field):
    # 并行消息可以嵌套。父元素已提供的字段优先；引用、转发和卡片中的材料不属于本次提交。
    stack = [data]
    while stack:
        part = stack.pop()
        value = part.get(field)
        if value:
            yield value
        elif part.get("message_type") == 101 and isinstance(part.get("msg_elements"), list):
            stack.extend(
                child
                for child in reversed(part["msg_elements"])
                if isinstance(child, dict) and child.get("message_type", 0) not in (3, 102, 103)
            )


def message_text(data):
    texts = list(_values(data, "content"))
    if not all(isinstance(v, str) for v in texts):
        raise ValueError("腾讯消息缺少有效文字")
    return "\n".join(texts)


def attachments(data):
    public, pending, identities = [], [], []
    parts = [
        item
        for value in _values(data, "attachments")
        for item in (value if isinstance(value, list) else [None])
    ]
    if len(parts) > 100:
        raise ValueError("一条来信最多接收 100 个附件")
    for index, item in enumerate(parts):
        part = item if isinstance(item, dict) else {}
        mime = str(part.get("content_type", "")).split(";", 1)[0].strip().lower()
        filename = str(part.get("filename", ""))
        raw = _url(part.get("url"))
        locator = raw
        if mime in IMAGE_TYPES.values():
            kind = "image"
        elif mime == "voice" or mime in speech.MIME_TYPES:
            kind = "audio"
            locator = _url(part.get("voice_wav_url")) or raw
        elif mime == "application/pdf" or (mime == "file" and filename.lower().endswith(".pdf")):
            kind = "pdf"
        else:
            kind = "video" if mime.startswith("video/") else "file"
            locator = ""
        descriptor = {"kind": kind, "name": NAMES[kind], "media_state": "pending"}
        if locator:
            pending.append((index, kind, locator))
        else:
            descriptor.update(
                media_state="unavailable",
                notice=(
                    "当前无法读取这种附件格式"
                    if kind in ("video", "file")
                    else "平台未提供可读取的 HTTPS 原件"
                ),
            )
        public.append(descriptor)
        identities.append(
            [kind, mime, filename, part.get("size"), _identity(raw), _identity(locator)]
        )
    return public, pending, identities


def enqueue(tx, event_id, pending, *, replay=False):
    if replay:
        # 已处理的序号没有待取行。重放只为仍待处理的同一附件更新临时地址。
        tx.executemany(
            "UPDATE tencent_media_pending SET locator=? WHERE event_id=? AND ordinal=? AND kind=?",
            [(url, event_id, i, kind) for i, kind, url in pending],
        )
    else:
        tx.executemany(
            "INSERT INTO tencent_media_pending VALUES(?,?,?,?)",
            [(event_id, i, kind, url) for i, kind, url in pending],
        )


@dataclass
class Incoming:
    adapter: "TencentChannel"
    activity_id: str
    revision: int
    event_id: str
    ordinal: int
    media_type: str
    locator: str

    def source_in(self, tx, conversation_id):
        config, revision = self.adapter.config()
        if revision != self.revision or not config.enabled:
            raise ContextInvalidated("腾讯账号设置已变化")
        source = "event:" + self.event_id
        if not tx.execute(
            """SELECT 1 FROM tencent_media_pending p
               JOIN tencent_messages m ON m.event_id=p.event_id
               JOIN channel_routes r ON r.id=m.route JOIN inbox i ON i.event_id=p.event_id
               WHERE r.id=? AND r.account=? AND r.channel='tencent' AND p.event_id=? AND p.ordinal=?
               AND p.locator=? AND p.kind=? AND i.status IN ('pending','deferred')
               AND NOT EXISTS(SELECT 1 FROM memory_suppression WHERE source_id=?)""",
            (
                conversation_id,
                config.app_id,
                self.event_id,
                self.ordinal,
                self.locator,
                self.media_type,
                source,
            ),
        ).fetchone():
            raise ContextInvalidated("腾讯原消息或附件已变化")
        self.adapter.k.lifecycle.check_admission(tx, self.activity_id)
        return source

    def _finish(self, tx, **values):
        descriptor = {"kind": self.media_type, "name": NAMES[self.media_type], **values}
        tx.execute(
            "UPDATE events SET payload=json_set(payload,?,json(?)) WHERE id=?",
            (f"$.attachments[{self.ordinal}]", encode(descriptor), self.event_id),
        )
        tx.execute(
            "DELETE FROM tencent_media_pending WHERE event_id=? AND ordinal=?",
            (self.event_id, self.ordinal),
        )

    def attach_in(self, tx, asset_id):
        media = tx.execute("SELECT mime,size FROM assets WHERE id=?", (asset_id,)).fetchone()
        self._finish(tx, id=asset_id, media_state="ready", **dict(media))

    def unavailable(self, conversation, message):
        with self.adapter.k.db.transaction() as tx:
            self.source_in(tx, conversation)
            self._finish(tx, media_state="unavailable", notice=message)

    def retry_later(self, conversation):
        with self.adapter.k.db.transaction() as tx:
            self.source_in(tx, conversation)
            tx.execute(
                "UPDATE events SET payload=json_set(payload,?,?) WHERE id=?",
                (
                    f"$.attachments[{self.ordinal}].notice",
                    "媒体暂未取到，下次审阅可重取",
                    self.event_id,
                ),
            )


class MediaUnavailable(ValueError):
    pass


async def _read(client, current, origins, kernel):
    endpoint = origin(current.locator)
    if endpoint not in origins:
        host = httpx.URL(current.locator).netloc.decode("ascii")
        raise MediaUnavailable("媒体来源未启用 · https://" + host)
    limit = MAX_IMAGE_BYTES if current.media_type == "image" else MAX_FILE_BYTES
    async with asyncio.timeout(12), client.stream("GET", current.locator) as response:
        if response.status_code in (401, 403, 429) or response.status_code >= 500:
            response.raise_for_status()
        if response.status_code != 200:
            raise MediaUnavailable(f"媒体服务返回 HTTP {response.status_code}")
        raw = await read_limited(response, limit)
    if current.media_type == "audio":
        return await asyncio.to_thread(verified_audio, raw)
    if current.media_type == "pdf":
        if not raw.startswith(b"%PDF-"):
            raise MediaUnavailable("平台返回的内容不是 PDF")
        await asyncio.to_thread(kernel.assets.pdf.page_count, raw)
        return "来信.pdf", raw
    return "来信图片", raw


async def _take_original(client, item, conversation, origins):
    kernel = item.adapter.k
    with kernel.db.read() as tx:
        item.source_in(tx, conversation)
    try:
        name, raw = await _read(client, item, origins, kernel)
        kernel.assets.store(conversation, name, raw, channel_media=item)
    except MediaUnavailable as error:
        item.unavailable(conversation, str(error))
    except (httpx.HTTPError, TimeoutError):
        item.retry_later(conversation)
    except (ValueError, OSError):
        item.unavailable(conversation, "未取得可验证的原件，无法判断附件内容")


async def prepare(adapter, activity):
    config, revision = adapter.config()
    if not config.enabled or not activity["trigger_event_ids"]:
        return
    conversation = activity["conversation_id"]
    kernel = adapter.k
    rows = kernel.db.rows(
        """SELECT p.* FROM tencent_media_pending p JOIN tencent_messages m ON m.event_id=p.event_id
           JOIN channel_routes r ON r.id=m.route JOIN events e ON e.id=m.event_id
           WHERE r.id=? AND r.account=? AND p.event_id IN (SELECT value FROM json_each(?))
           ORDER BY e.received_at DESC,e.rowid DESC,p.ordinal""",
        (conversation, config.app_id, encode(activity["trigger_event_ids"])),
    )
    if not rows:
        return
    counts = Counter()
    origins = {origin(v) for v in config.media_origins}
    async with adapter._client() as client:
        for row in rows:
            kind = row["kind"]
            if counts[kind] >= MAX_IMAGES:
                continue
            counts[kind] += 1
            item = Incoming(
                adapter,
                activity["id"],
                revision,
                row["event_id"],
                row["ordinal"],
                kind,
                row["locator"],
            )
            # 同一条验签回调可能在取件途中刷新 rkey。当前审阅可沿新地址再取一次。
            for _ in range(2):
                try:
                    await _take_original(client, item, conversation, origins)
                    break
                except Conflict:
                    break
                except ContextInvalidated:
                    renewed = kernel.db.rows(
                        "SELECT locator FROM tencent_media_pending WHERE event_id=? "
                        "AND ordinal=? AND kind=? AND locator!=?",
                        (item.event_id, item.ordinal, kind, item.locator),
                    )
                    if not renewed:
                        break
                    item.locator = renewed[0]["locator"]
