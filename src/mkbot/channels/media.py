"""渠道读取 HTTP 媒体与识别可解码录音的共用入口。"""

from urllib.parse import urlsplit

import httpx

from mkbot.assets import speech


def origin(value):
    parts = urlsplit(value)
    try:
        url = httpx.URL(value)
    except httpx.InvalidURL:
        raise ValueError("HTTP 地址无效") from None
    if (
        parts.scheme not in ("http", "https")
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or parts.fragment
        or "\\" in value
        or any(ord(c) < 33 for c in value)
    ):
        raise ValueError("请提供完整的 HTTP(S) 地址")
    port = parts.port if parts.port is not None else (443 if parts.scheme == "https" else 80)
    return (url.scheme, url.raw_host, port)


async def read_limited(response, limit):
    buf = bytearray()
    async for block in response.aiter_bytes(chunk_size=65536):
        if len(buf) + len(block) > limit:
            raise ValueError("远端响应超过大小上限")
        buf.extend(block)
    return bytes(buf)


def verified_audio(raw):
    if raw.startswith(b"RIFF") and raw[8:12] == b"WAVE":
        suffix = "wav"
    elif raw.startswith(b"OggS"):
        suffix = "ogg"
    elif raw.startswith(b"fLaC"):
        suffix = "flac"
    elif raw.startswith((b"#!AMR\n", b"#!AMR-WB\n")):
        suffix = "amr"
    elif raw[4:8] == b"ftyp":
        suffix = "m4a"
    elif raw.startswith(b"\x1a\x45\xdf\xa3"):
        suffix = "weba"
    elif raw.startswith(b"ID3"):
        suffix = "mp3"
    elif len(raw) >= 2 and raw[0] == 255 and raw[1] & 0xE0 == 0xE0:
        suffix = "aac" if raw[1] & 0xF6 == 0xF0 else "mp3"
    else:
        raise ValueError("语音格式需要平台转换")
    name = "QQ语音." + suffix
    speech.decode(raw, speech.container(name, None), 0)
    return name, raw
