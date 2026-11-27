"""OneBot v11 HTTP 的消息段、账号配置和有界读写。"""

import asyncio
import base64
import hashlib
import hmac
import json
import os
import re
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from pydantic import Field, field_validator, model_validator

from mkbot.actions.outbox import DeliveryRejected
from mkbot.assets.service import MAX_IMAGE_BYTES, MAX_IMAGES
from mkbot.channels.media import origin, read_limited
from mkbot.domain.errors import Conflict
from mkbot.domain.models import StrictModel
from mkbot.storage.database import encode

MAX_EVENT_BYTES = 8 * 1024 * 1024
MAX_RECORDS = 4
_CQ = re.compile(r"\[CQ:(\w+)((?:,\w+=[^,\[\]]*)*)\]")
_ENV = r"^[A-Za-z_][A-Za-z_0-9]{0,127}$"


class OneBotSettings(StrictModel):
    enabled: bool = False
    self_id: str = Field(default="", max_length=20, pattern=r"^(?:[1-9][0-9]*|)$")
    api_url: str = Field(default="http://127.0.0.1:5700", max_length=2000)
    secret_env: str = Field(default="MKBOT_ONEBOT_SECRET", pattern=_ENV)
    token_env: str = Field(default="MKBOT_ONEBOT_TOKEN", pattern=r"^(?:[A-Za-z_]\w{0,127}|)$")
    media_origins: list[str] = Field(default_factory=list, max_length=32)
    record_directory: str = Field(default="", max_length=2000)
    timeout_seconds: float = Field(default=8, ge=0.1, le=30, allow_inf_nan=False)

    @field_validator("api_url")
    @classmethod
    def api_base(cls, value):
        origin(value)
        if urlsplit(value).query:
            raise ValueError("API 地址不能带查询参数")
        return value.rstrip("/")

    @field_validator("media_origins")
    @classmethod
    def origins(cls, values):
        for value in values:
            origin(value)
            if len(value) > 2000 or urlsplit(value).path not in ("", "/") or urlsplit(value).query:
                raise ValueError("媒体来源只填写协议、主机和端口")
        return list(dict.fromkeys(value.rstrip("/") for value in values))

    @field_validator("record_directory")
    @classmethod
    def shared_record_directory(cls, value):
        value = value.strip()
        if value and (not Path(value).is_absolute() or any(ord(c) < 32 for c in value)):
            raise ValueError("语音共享目录需要填写本机绝对路径")
        return value

    @model_validator(mode="after")
    def account(self):
        if self.enabled or self.self_id:
            platform_id(self.self_id)
        return self


def platform_id(value, *, message=False):
    if type(value) is str and re.fullmatch(r"-?[0-9]{1,19}", value):
        value = int(value)
    lo, hi = (-(2**31), 2**31 - 1) if message else (1, 2**63 - 1)
    if type(value) is not int or not lo <= value <= hi:
        raise ValueError("平台编号无效")
    return value


def verify_signature(settings, raw, signature):
    secret = os.environ.get(settings.secret_env)
    if not settings.enabled or not secret:
        return False
    expected = "sha1=" + hmac.new(secret.encode(), raw, hashlib.sha1).hexdigest()
    return bool(signature and signature.isascii() and hmac.compare_digest(expected, signature))


def _unescape(text, *, parameter=False):
    if parameter:
        text = text.replace("&#44;", ",")
    return text.replace("&#91;", "[").replace("&#93;", "]").replace("&amp;", "&")


def segment(kind, **data):
    return {"type": kind, "data": data}


def segments(value):
    if isinstance(value, str):
        result, end = [], 0
        for match in _CQ.finditer(value):
            if match.start() > end:
                result.append(segment("text", text=_unescape(value[end : match.start()])))
            params = dict(
                (key, _unescape(val, parameter=True))
                for key, val in (p.split("=", 1) for p in match[2].split(",")[1:])
            )
            result.append(segment(match[1], **params))
            end = match.end()
        if end < len(value):
            result.append(segment("text", text=_unescape(value[end:])))
    elif isinstance(value, list):
        result = value
    else:
        raise ValueError("消息须为 OneBot 消息段或 CQ 字符串")
    if len(result) > 1000:
        raise ValueError("消息段过多")
    for item in result:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("type"), str)
            or not re.fullmatch(r"[A-Za-z0-9_\-]{1,64}", item["type"])
            or not isinstance(item.get("data"), dict)
        ):
            raise ValueError("消息段格式无效")
    return result


def digest(data):
    return hashlib.sha256(data).hexdigest()


def proof(parts):
    return digest(encode(parts).encode())


def image_locator(data):
    file, url = data.get("file"), data.get("url")
    if not isinstance(file, str) or not isinstance(url, (str, type(None))):
        raise ValueError("图片消息段缺少文件标识")
    if file.startswith(("base64://", "https://", "http://")):
        return file
    return url or ""


def native_message(value, account, *, legacy_records=False):
    text, identity, media = [], [], []
    images = records = 0
    reply, mentioned = None, False
    for item in segments(value):
        kind, data = item["type"], item["data"]
        if kind == "text":
            body = data.get("text")
            if not isinstance(body, str):
                raise ValueError("文字消息段格式无效")
            text.append(body)
            identity.append([kind, body])
        elif kind == "at":
            target = str(data.get("qq", ""))
            if target != "all":
                target = str(platform_id(target))
            mentioned |= target == account
            text.append("@全体成员" if target == "all" else "@" + target)
            identity.append([kind, target])
        elif kind == "reply":
            reply = platform_id(data.get("id"), message=True)
            identity.append([kind, reply])
        elif kind == "image":
            locator = image_locator(data)
            file = data["file"]
            # 对端可给同一文件续签 URL。用原始文件标识去重，不向角色暴露定位符。
            identity.append([kind, digest((file or locator).encode())])
            if images < MAX_IMAGES:
                media.append(("image", images, locator))
                images += 1
            text.append("[图片]")
        elif kind == "record" and not legacy_records:
            file, url = data.get("file"), data.get("url")
            if not isinstance(file, str) or not file or not isinstance(url, (str, type(None))):
                raise ValueError("语音消息段缺少文件标识或地址无效")
            identity.append([kind, proof([file, str(data.get("magic", "0"))])])
            if records < MAX_RECORDS:
                # 旧版已为前四张图片分配固定序号。混合来信重放时保留这些原附件。
                media.append(("record", MAX_IMAGES + records, encode({"file": file, "url": url})))
                records += 1
            text.append("[语音]")
        else:
            identity.append([kind, proof(data)])
            label = kind
            if kind == "face":
                face_id = data.get("id")
                if isinstance(face_id, (int, str)) and re.fullmatch(r"[0-9]{1,19}", str(face_id)):
                    label = f"QQ表情 {face_id}"
            text.append("[" + label + "]")
    return "".join(text), identity, media, reply, mentioned


def standalone_face(parts):
    return any(kind == "face" for kind, _ in parts) and all(
        kind == "face" or (kind == "text" and not value.strip()) for kind, value in parts
    )


def restore_private_faces(tx):
    # 旧库只有显示文字和整包指纹。普通文字也可以恰好写成 “[QQ表情 14]”。
    rows = tx.execute(
        "SELECT q.event_id,q.fingerprint,e.sender_id,unixepoch(e.occurred_at) AS seconds,"
        "json_extract(e.payload,'$.text') AS body FROM onebot_events q "
        "JOIN events e ON e.id=q.event_id JOIN inbox i ON i.event_id=e.id "
        "WHERE e.kind='private' AND q.reply_to IS NULL AND i.status IN ('pending','deferred') "
        "AND NOT EXISTS (SELECT 1 FROM inbox_leases l WHERE l.event_id=e.id) "
        "AND json_extract(e.payload,'$.text') LIKE '[QQ表情 %]'"
    )
    verified = []
    for event_id, fingerprint, sender, seconds, body in rows:
        match = re.fullmatch(r"\[QQ表情 ([0-9]{1,19})\]", body)
        if match and any(
            proof([sender, seconds, [["face", proof({"id": value})]]]) == fingerprint
            for value in (match[1], int(match[1]))
        ):
            verified.append((event_id,))
    tx.executemany("UPDATE onebot_events SET standalone_face=1 WHERE event_id=?", verified)


class RemoteUnavailable(Exception):
    """当前响应不足以判定远端副作用。"""


async def api_call(client, settings, action, params, *, limit=64 * 1024):
    token = os.environ.get(settings.token_env, "") if settings.token_env else ""
    if settings.token_env and not token:
        raise RemoteUnavailable("渠道访问令牌尚未设置")
    headers = {"Authorization": "Bearer " + token} if token else {}
    try:
        async with asyncio.timeout(settings.timeout_seconds):
            async with client.stream(
                "POST", settings.api_url + "/" + action, json=params, headers=headers
            ) as res:
                if res.status_code != 200:
                    raise RemoteUnavailable(f"渠道 HTTP {res.status_code}")
                envelope = json.loads(await read_limited(res, limit))
    except (ValueError, RecursionError):
        raise RemoteUnavailable("渠道返回的 JSON 无效或过大") from None
    except TimeoutError:
        raise RemoteUnavailable("等待平台响应超时") from None
    if not isinstance(envelope, dict) or type(envelope.get("retcode")) is not int:
        raise RemoteUnavailable("渠道缺少有效回执")
    status, code = envelope.get("status"), envelope["retcode"]
    if status == "failed" and code not in (0, 1):
        raise DeliveryRejected(f"平台拒绝请求（{code}）")
    if status != "ok" or code != 0 or not isinstance(envelope.get("data"), dict):
        raise RemoteUnavailable("平台尚未给出可核对的成功回执")
    return envelope["data"]


async def media_bytes(client, settings, locator, limit, label):
    if locator.startswith("base64://"):
        encoded = locator[9:]
        if len(encoded) > 4 * ((limit + 2) // 3):
            raise ValueError(f"{label}超过大小上限")
        raw = base64.b64decode(encoded, validate=True)
        if not raw or len(raw) > limit:
            raise ValueError(f"{label}为空或超过大小上限")
        return raw
    if not locator or origin(locator) not in {origin(v) for v in settings.media_origins}:
        raise ValueError(f"{label}缺少可读取的内容或来源未经配置")
    try:
        async with asyncio.timeout(settings.timeout_seconds):
            async with client.stream("GET", locator) as res:
                if res.status_code != 200:
                    raise ValueError(f"{label}服务 HTTP {res.status_code}")
                return await read_limited(res, limit)
    except TimeoutError:
        raise ValueError(f"读取{label}超时") from None


async def image_bytes(client, settings, locator):
    return await media_bytes(client, settings, locator, MAX_IMAGE_BYTES, "图片")


def client_for(settings):
    return httpx.AsyncClient(
        trust_env=False, follow_redirects=False, timeout=settings.timeout_seconds
    )


async def login(client, settings):
    data = await api_call(client, settings, "get_login_info", {})
    if str(platform_id(data.get("user_id"))) != settings.self_id:
        raise Conflict("渠道登录账号与配置不符")
