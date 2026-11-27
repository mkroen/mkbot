from __future__ import annotations

import base64
import hashlib
import io
import mimetypes
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

from PIL import Image, UnidentifiedImageError

from mkbot.assets import speech, video
from mkbot.assets.office import office_mime
from mkbot.assets.pdf import PdfReader, is_pdf
from mkbot.assets.text import HTML_SUFFIXES, decode_text, reading_text
from mkbot.assets.word import WORD_MIME, WordDocument, is_word
from mkbot.assets.workbook import WORKBOOK_MIME, WorkbookDocument, is_workbook
from mkbot.domain.errors import Conflict, ContextInvalidated, NotFound
from mkbot.runtime.clock import timestamp
from mkbot.runtime.lifecycle import audit

if TYPE_CHECKING:
    from mkbot.runtime.kernel import Kernel

MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_VIDEO_BYTES = 50 * 1024 * 1024
MAX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_IMAGES = 4
IMAGE_TYPES = {"PNG": "image/png", "JPEG": "image/jpeg", "WEBP": "image/webp", "GIF": "image/gif"}
TEXT_SUFFIXES = {
    ".txt",
    ".md",
    ".json",
    ".csv",
    ".tsv",
    ".py",
    ".js",
    ".yaml",
    ".yml",
    ".toml",
    ".log",
}


def readable_text(kind: str, name: str) -> bool:
    return kind == "text" or (kind == "file" and Path(name).suffix.lower() in HTML_SUFFIXES)


def document_format(name, mime):
    if is_pdf(name, mime):
        return "pdf"
    if is_word(name, mime):
        return "docx"
    if is_workbook(name, mime):
        return "xlsx"
    if speech.container(name, mime):
        return "audio"
    return None


def current_reader_access(attachment: dict) -> dict:
    kind = attachment.get("kind")
    fmt = (
        document_format(attachment["name"], attachment.get("mime"))
        if kind in ("audio", "video", "file")
        else None
    )
    if fmt and (kind == "file" or fmt == "audio"):
        return attachment | {"model_access": "reader", "reading_format": fmt}
    return attachment


class AssetService:
    def __init__(self, kernel: Kernel, root: Path) -> None:
        self.k, self.db, self.root = kernel, kernel.db, root.resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.pdf = PdfReader()

    def store(
        self,
        conversation_id: str,
        name: str,
        data: bytes,
        *,
        personal_reading=False,
        tool_call=None,
        channel_image=None,
        channel_media=None,
    ) -> dict:
        if channel_image:
            channel_media = (*channel_image, "image", None)
        if isinstance(channel_media, tuple):
            channel_media = self.k.channels.media_binding(conversation_id, channel_media)
        name = name.replace("\\", "/").rsplit("/", 1)[-1]
        name = "".join(c for c in name if ord(c) >= 32).strip()[:200] or "attachment"
        mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
        limit = MAX_VIDEO_BYTES if video.is_video(name, mime) else MAX_FILE_BYTES
        if not data or len(data) > limit:
            raise ValueError(
                "视频文件最大 50 MiB"
                if limit == MAX_VIDEO_BYTES
                else "附件不能为空，单个文件最大 20 MiB"
            )
        kind, vision = "file", False
        try:
            with Image.open(io.BytesIO(data)) as image:
                if image.format in IMAGE_TYPES:
                    if len(data) > MAX_IMAGE_BYTES or image.width * image.height > 20_000_000:
                        raise ValueError("图片最大 5 MiB，像素总数最多 2000 万")
                    mime, kind = IMAGE_TYPES[image.format], "image"
                    vision = not getattr(image, "is_animated", False)
                    image.verify()
        except (UnidentifiedImageError, OSError, SyntaxError, Image.DecompressionBombError):
            if mime in IMAGE_TYPES.values():
                raise ValueError("图片格式无效；请使用 PNG、JPEG、WEBP 或 GIF") from None
        if channel_media and channel_media.media_type == "image" and kind != "image":
            raise ValueError("渠道附件缺少可验证的图片内容")
        if kind == "image" and channel_media and not Path(name).suffix:
            name += mimetypes.guess_extension(mime) or ""
        if kind == "file":
            if is_pdf(name) or data.startswith(b"%PDF-"):
                mime = "application/pdf"
            elif is_word(name):
                mime = WORD_MIME
            elif is_workbook(name):
                mime = WORKBOOK_MIME
            elif (office := office_mime(data)) in (WORD_MIME, WORKBOOK_MIME):
                mime = office
            elif mime.startswith("audio/"):
                kind = "audio"
            elif video.is_video(name, mime):
                kind = "video"
                mime = video.video_mime(name, mime)
            elif Path(name).suffix.lower() in TEXT_SUFFIXES:
                kind = "text"
                mime = "text/plain"
            else:
                mime = "application/octet-stream"
        if channel_media and channel_media.media_type == "audio":
            if kind == "image" or not speech.container(name, mime):
                raise ValueError("渠道附件缺少可读的语音内容")
            kind = "audio"
        digest = hashlib.sha256(data).hexdigest()
        if personal_reading:
            if conversation_id != "@self":
                raise ValueError("自用阅读资料须存入角色内部")
            if kind == "image":
                if not vision:
                    raise ValueError("书架只支持静态图片，请从动图选取一帧")
            elif kind == "file" and is_pdf(name, mime):
                self.pdf.page_count(data)
            elif kind == "file" and is_word(name, mime):
                WordDocument(data)
            elif kind == "file" and is_workbook(name, mime):
                WorkbookDocument(data)
            elif kind in ("file", "audio", "video") and (fmt := speech.container(name, mime)):
                speech.decode(data, fmt, 0)
            elif not readable_text(kind, name) or not reading_text(name, data)[0].strip():
                raise ValueError(
                    "请提供静态图片、有正文的文本、Markdown、HTML 快照、PDF、Word、XLSX 或录音"
                )
        asset_id = str(uuid4())
        location = self.root / asset_id
        location.write_bytes(data)
        try:
            with self.db.transaction() as tx:
                source = (
                    self.k.memory._operator_source(
                        tx, f"提供自用阅读资料《{name}》，文件 SHA-256 {digest}", scope=["@self"]
                    )
                    if personal_reading
                    else None
                )
                if tool_call:
                    call = tx.execute(
                        "SELECT t.id FROM tool_calls t JOIN activities a ON a.id=t.activity_id "
                        "WHERE t.activity_id=? AND t.invocation_key=? "
                        "AND t.status='running' AND COALESCE(a.conversation_id,'@self')=?",
                        (*tool_call, conversation_id),
                    ).fetchone()
                    if not call:
                        raise Conflict("找不到当前活动正在执行的工具调用")
                    source = "tool:" + call["id"]
                if channel_media:
                    source = channel_media.source_in(tx, conversation_id)
                tx.execute(
                    "INSERT INTO assets(id,conversation_id,name,mime,kind,size,"
                    "sha256,vision,created_at,source_ref) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (
                        asset_id,
                        conversation_id,
                        name,
                        mime,
                        kind,
                        len(data),
                        digest,
                        int(vision),
                        timestamp(self.k.clock.now()),
                        source,
                    ),
                )
                if personal_reading:
                    audit(tx, "reading.added", asset_id, {}, timestamp(self.k.clock.now()))
                if channel_media:
                    channel_media.attach_in(tx, asset_id)
        except BaseException:
            location.unlink(missing_ok=True)
            raise
        return self.get(asset_id, conversation_id)

    def get(self, asset_id: str, conversation_id: str | None = None) -> dict:
        rows = self.db.rows("SELECT * FROM assets WHERE id=?", (asset_id,))
        if not rows or (
            conversation_id is not None and rows[0]["conversation_id"] != conversation_id
        ):
            raise NotFound("附件不存在或不属于当前会话")
        return rows[0] | {"vision": bool(rows[0]["vision"])}

    def read(self, asset_id: str, conversation_id: str | None = None) -> bytes:
        return self._bytes(self.readable_asset(asset_id, conversation_id))

    def inbox_original(self, event_id, asset_id):
        with self.db.read() as tx:
            row = tx.execute(
                """SELECT f.* FROM events e JOIN inbox i ON i.event_id=e.id
                   JOIN assets f ON f.id=? AND f.conversation_id=e.conversation_id
                   WHERE e.id=? AND f.source_ref='event:'||e.id AND i.status!='ignored'
                   AND EXISTS(SELECT 1 FROM json_each(e.payload,'$.attachments') a
                              WHERE json_extract(a.value,'$.id')=f.id)
                   AND NOT EXISTS(SELECT 1 FROM memory_suppression WHERE source_id=f.source_ref)""",
                (asset_id, event_id),
            ).fetchone()
            if row is None:
                raise NotFound("未找到属于这条来信的可用原件")
            return row["name"], row["mime"], self._bytes(row)

    def readable_asset(self, asset_id: str, conversation_id: str | None = None) -> dict:
        item = self.get(asset_id, conversation_id)
        if (item["source_ref"] or "").startswith("event:") and self.db.rows(
            "SELECT 1 FROM memory_suppression s JOIN events e ON s.source_id='event:'||e.id "
            "JOIN channel_routes r ON r.id=e.conversation_id "
            "WHERE s.source_id=? AND r.channel!='internal'",
            (item["source_ref"],),
        ):
            raise NotFound("附件来源已撤回")
        if (item["source_ref"] or "").startswith("tool:") and not self.db.rows(
            "SELECT 1 FROM tool_calls t WHERE t.id=? AND t.status='succeeded' "
            "AND json_extract(t.result,'$.data.asset_id')=? "
            "AND json_extract(t.result,'$.data.sha256')=? "
            "AND NOT EXISTS (SELECT 1 FROM context_invalidations WHERE activity_id=t.activity_id) "
            "AND NOT EXISTS (SELECT 1 FROM memory_suppression WHERE source_id=?)",
            (item["source_ref"][5:], asset_id, item["sha256"], item["source_ref"]),
        ):
            raise NotFound("作品的执行回执不可用")
        return item

    def _bytes(self, item):
        location = (self.root / item["id"]).resolve()
        if location.parent != self.root:
            raise Conflict("附件路径无效")
        try:
            data = location.read_bytes()
        except OSError:
            raise NotFound("附件文件不可用") from None
        if len(data) != item["size"] or hashlib.sha256(data).hexdigest() != item["sha256"]:
            raise ContextInvalidated("附件内容已变化，请重新上传")
        return data

    def reply_attachments(self, activity_id: str, audience: str) -> list[dict]:
        """收集本活动中由工具生成且声明附带回复的附件。"""
        rows = self.db.rows(
            "SELECT f.id,f.source_ref FROM assets f JOIN tool_calls t "
            "ON f.source_ref='tool:'||t.id WHERE t.activity_id=? AND f.conversation_id=? "
            "AND t.status='succeeded' "
            "AND json_extract(t.arguments,'$.attach_to_reply')=1 "
            "AND json_extract(t.result,'$.data.asset_id')=f.id "
            "AND NOT EXISTS (SELECT 1 FROM context_invalidations WHERE activity_id=t.activity_id) "
            "AND NOT EXISTS (SELECT 1 FROM memory_suppression WHERE source_id=f.source_ref) "
            "ORDER BY t.rowid",
            (activity_id, audience),
        )
        attachments = []
        for row in rows:
            self.read(row["id"], audience)
            attachments.append(
                self.describe(row["id"], audience) | {"source_ref": row["source_ref"]}
            )
        return attachments

    def delivered_attachments(self, audience: str, items: list) -> list[dict]:
        visible = []
        for item in items:
            if not isinstance(item, dict) or not isinstance(item.get("id"), str):
                continue
            try:
                self.readable_asset(item["id"], audience)
            except (NotFound, Conflict, ContextInvalidated):
                continue
            visible.append(item)
        return visible

    def describe(self, asset_id: str, conversation_id: str) -> dict:
        item = self.get(asset_id, conversation_id)
        result = {key: item[key] for key in ("id", "name", "mime", "kind", "size", "vision")}
        readable = readable_text(item["kind"], item["name"])
        result["model_access"] = (
            "image"
            if item["vision"]
            else "video"
            if item["kind"] == "video"
            else "text"
            if readable
            else "metadata"
        )
        return current_reader_access(result)

    def for_context(self, activity_id: str, asset_id: str) -> dict:
        activity = self.k.activities.get(activity_id)
        item = self.get(asset_id, activity["conversation_id"] or "@self")
        if not item["source_ref"]:
            raise Conflict("附件尚未关联到已发送的消息")
        self.k.memory.select_sources(activity_id, [item["source_ref"]])
        result = self.describe(asset_id, item["conversation_id"])
        if item["kind"] == "video":
            raw = self.read(asset_id, item["conversation_id"])
            try:
                meta = video.probe(raw, item["name"])
                result["video_meta"] = meta
                result["video_frames_ms"] = video.sample_timestamps(meta["duration_ms"])
            except ValueError as exc:
                result["model_access"] = "metadata"
                result["video_error"] = str(exc)
            return result
        if result["model_access"] == "text":
            if Path(item["name"]).suffix.lower() in HTML_SUFFIXES:
                # 快照正文只通过阅读工具返回；聊天资料保留文件名与可读入口。
                return result | {"reading_format": "html_snapshot"}
            raw = self.read(asset_id, item["conversation_id"])
            try:
                text, encoding = decode_text(raw)
                result.update(
                    model_access="text",
                    excerpt=text[:16_000],
                    truncated=len(text) > 16_000,
                    encoding=encoding,
                )
            except ValueError as exc:
                result.update(model_access="metadata", encoding_error=str(exc))
        return result

    def image_data_url(self, activity_id: str, image) -> str:
        if image.frame_ms is not None:
            activity = self.k.activities.get(activity_id)
            item = self.get(image.asset_id, activity["conversation_id"] or "@self")
            if item["kind"] != "video":
                raise ValueError("只有视频附件支持按时间截取画面帧")
            raw = self.read(image.asset_id, item["conversation_id"])
            frame = video.extract_frame(raw, item["name"], image.frame_ms)
            return "data:image/jpeg;base64," + base64.b64encode(frame).decode("ascii")
        if image.page is not None:
            item = self.k.reading.input_asset(activity_id, image.asset_id, "pdf")
            source = self.read(image.asset_id, item["conversation_id"])
            pixels = self.pdf.preview(source, image.page, pixels=1536)
            return "data:image/png;base64," + base64.b64encode(pixels).decode("ascii")
        item = self.for_context(activity_id, image.asset_id)
        if not item["vision"]:
            raise ValueError("该附件不支持模型图片输入；动态图仅保留预览")
        data = self.read(image.asset_id)
        return f"data:{item['mime']};base64," + base64.b64encode(data).decode("ascii")

    def audio_data(self, activity_id, clip):
        item = self.k.reading.input_asset(activity_id, clip.asset_id, "audio")
        raw = self.read(clip.asset_id, item["conversation_id"])
        try:
            pcm, _ = speech.decode(raw, speech.container(item["name"], item["mime"]), clip.start_ms)
        except ValueError:
            raise speech.AudioDecodeError(clip.asset_id) from None
        return base64.b64encode(speech.wav_bytes(pcm)).decode("ascii")
