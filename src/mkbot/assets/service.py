from __future__ import annotations

import base64
import hashlib
import io
import mimetypes
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

from PIL import Image, UnidentifiedImageError

from mkbot.domain.errors import Conflict, ContextInvalidated, NotFound
from mkbot.runtime.clock import timestamp

if TYPE_CHECKING:
    from mkbot.runtime.kernel import Kernel

MAX_FILE_BYTES = 20 * 1024 * 1024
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


class AssetService:
    def __init__(self, kernel: Kernel, root: Path) -> None:
        self.k, self.db, self.root = kernel, kernel.db, root.resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def store(self, conversation_id: str, name: str, data: bytes) -> dict:
        name = name.replace("\\", "/").rsplit("/", 1)[-1]
        name = "".join(c for c in name if ord(c) >= 32).strip()[:200] or "attachment"
        if not data or len(data) > MAX_FILE_BYTES:
            raise ValueError("附件不能为空，单个文件最大 20 MiB")
        mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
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
        if kind == "file":
            if mime.startswith("audio/"):
                kind = "audio"
            elif mime.startswith("video/"):
                kind = "video"
            elif Path(name).suffix.lower() in TEXT_SUFFIXES:
                kind = "text"
                mime = "text/plain"
            else:
                mime = "application/octet-stream"
        asset_id = str(uuid4())
        location = self.root / asset_id
        location.write_bytes(data)
        try:
            with self.db.transaction() as tx:
                tx.execute(
                    "INSERT INTO assets(id,conversation_id,name,mime,kind,size,"
                    "sha256,vision,created_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?)",
                    (
                        asset_id,
                        conversation_id,
                        name,
                        mime,
                        kind,
                        len(data),
                        hashlib.sha256(data).hexdigest(),
                        int(vision),
                        timestamp(self.k.clock.now()),
                    ),
                )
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
        item = self.get(asset_id, conversation_id)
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

    def describe(self, asset_id: str, conversation_id: str) -> dict:
        item = self.get(asset_id, conversation_id)
        result = {key: item[key] for key in ("id", "name", "mime", "kind", "size", "vision")}
        result["model_access"] = (
            "image" if item["vision"] else "text" if item["kind"] == "text" else "metadata"
        )
        return result

    def for_context(self, activity_id: str, asset_id: str) -> dict:
        activity = self.k.activities.get(activity_id)
        item = self.get(asset_id, activity["conversation_id"] or "@self")
        if not item["source_ref"]:
            raise Conflict("附件尚未关联到已发送的消息")
        self.k.memory.select_sources(activity_id, [item["source_ref"]])
        result = self.describe(asset_id, item["conversation_id"])
        if item["kind"] == "text":
            raw = self.read(asset_id, item["conversation_id"])
            encodings = (
                ["utf-32"]
                if raw.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff"))
                else ["utf-16"]
                if raw.startswith((b"\xff\xfe", b"\xfe\xff"))
                else ["utf-8-sig", "gb18030"]
            )
            for encoding in encodings:
                try:
                    text = raw.decode(encoding)
                except UnicodeDecodeError:
                    continue
                result.update(
                    excerpt=text[:16_000], truncated=len(text) > 16_000, encoding=encoding
                )
                break
            else:
                result.update(
                    model_access="metadata", encoding_error="文本编码无法识别，请使用 UTF-8"
                )
        return result

    def image_data_url(self, activity_id: str, image) -> str:
        item = self.for_context(activity_id, image.asset_id)
        if not item["vision"]:
            raise ValueError("该附件不支持模型图片输入；动态图仅保留预览")
        data = self.read(image.asset_id)
        return f"data:{item['mime']};base64," + base64.b64encode(data).decode("ascii")
