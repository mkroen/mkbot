"""把当前来信的 OneBot record 解析为能按时间读取的本机会话附件。"""

import asyncio
import json
from pathlib import Path

import httpx

from mkbot.assets.service import MAX_FILE_BYTES
from mkbot.channels.media import verified_audio
from mkbot_channel_onebot.protocol import api_call, media_bytes


def _shared_file(directory, value):
    if not directory or not isinstance(value, str) or not value:
        raise ValueError("平台返回本机文件时需要配置语音共享目录")
    root = Path(directory)
    candidate = root / value
    if ".." in Path(value).parts or not candidate.is_relative_to(root):
        raise ValueError("平台语音文件不在配置的共享目录")
    path = candidate.resolve()
    if not path.is_relative_to(root.resolve()) or not path.is_file():
        raise ValueError("共享目录中的语音文件不可用")
    with path.open("rb") as stream:
        raw = stream.read(MAX_FILE_BYTES + 1)
    if not raw or len(raw) > MAX_FILE_BYTES:
        raise ValueError("语音为空或超过 20 MiB")
    return verified_audio(raw)


def _platform_name(value):
    # get_record 的 file 是平台收到的文件名。URL 和本机路径不能作为转换委托转交。
    return (
        bool(value.strip())
        and len(value) <= 4096
        and value not in (".", "..")
        and not any(ord(c) < 32 or c in ":/\\" for c in value)
    )


async def fetch_record(client, settings, locator, check, verify_account):
    data = json.loads(locator)
    file = data["file"]
    transport = ("http://", "https://", "base64://")
    direct = file if file.startswith(transport) else data.get("url")

    async def download(address):
        check()
        raw = await media_bytes(client, settings, address, MAX_FILE_BYTES, "语音")
        return await asyncio.to_thread(verified_audio, raw)

    if isinstance(direct, str) and direct.startswith(transport):
        try:
            return await download(direct)
        except (ValueError, httpx.HTTPError):
            if not _platform_name(file):
                raise
    if not _platform_name(file):
        raise ValueError("语音缺少可读取的地址或平台文件标识")
    check()
    await verify_account()
    check()
    result = await api_call(
        client,
        settings,
        "get_record",
        {"file": file, "out_format": "wav"},
        limit=4 * ((MAX_FILE_BYTES + 2) // 3) + 65536,
    )
    check()
    if isinstance(result.get("base64"), str) and result["base64"]:
        return await download("base64://" + result["base64"].removeprefix("base64://"))
    path = result.get("file")
    for address in (result.get("url"), path):
        if isinstance(address, str) and address.startswith(transport):
            try:
                return await download(address)
            except (ValueError, httpx.HTTPError):
                if not settings.record_directory or address == path:
                    raise
    check()
    return await asyncio.to_thread(_shared_file, settings.record_directory, path)
