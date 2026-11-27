import json
import os
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import Field

from mkbot.domain.models import StrictModel
from mkbot.runtime.kernel import Kernel
from mkbot_channel_tencent.evidence import save_check


class CredentialCheck(StrictModel):
    expected_revision: int = Field(ge=1)


def create_tencent_router(kernel_dependency):
    router = APIRouter()
    KernelDependency = Annotated[Kernel, Depends(kernel_dependency)]

    @router.get("/api/channels/tencent")
    async def status(
        k: KernelDependency,
        view: Literal["all", "sent", "issues"] = "all",
        offset: int = Query(0, ge=0),
        limit: int = Query(30, ge=1, le=100),
    ):
        return k.channels.get("tencent").status(view, offset, limit)

    @router.post("/api/channels/tencent/check-credentials")
    async def check_credentials(check: CredentialCheck, k: KernelDependency):
        return await k.channels.get("tencent").check_credentials(check.expected_revision)

    @router.post("/channels/tencent/events")
    async def event(request: Request):
        adapter = request.app.state.kernel.channels.get("tencent")
        cfg, revision = adapter.config()
        secret = os.environ.get(cfg.secret_env)
        if not cfg.enabled or not secret:
            raise HTTPException(503, "腾讯渠道尚未启用或缺少 AppSecret")
        if request.headers.get("x-bot-appid") != cfg.app_id:
            raise HTTPException(403, "腾讯机器人 AppID 不符")
        try:
            from cryptography.exceptions import InvalidSignature
            from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        except ImportError:
            raise HTTPException(503, "请安装 tencent 扩展以验证官方回调") from None
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > 1024 * 1024:
                raise HTTPException(413, "腾讯回调过大")
            raw.extend(chunk)
        seed = secret.encode()
        key = Ed25519PrivateKey.from_private_bytes((seed * 32)[:32])
        try:
            packet = json.loads(raw)
            if not isinstance(packet, dict) or type(packet.get("op")) is not int:
                raise ValueError("回调格式无效")
            signed = (
                "x-signature-timestamp" in request.headers
                or "x-signature-ed25519" in request.headers
            )
            if packet["op"] != 13 or signed:
                try:
                    ts = request.headers["x-signature-timestamp"].encode("ascii")
                    signature = bytes.fromhex(request.headers["x-signature-ed25519"])
                    key.public_key().verify(signature, ts + raw)
                except (InvalidSignature, KeyError, ValueError, UnicodeError):
                    raise HTTPException(401, "腾讯回调签名无效") from None
            if packet["op"] == 13:
                data = packet["d"]
                if not isinstance(data, dict) or not all(
                    isinstance(data.get(k), str) and 0 < len(data[k]) <= 256
                    for k in ("event_ts", "plain_token")
                ):
                    raise ValueError("回调验证参数无效")
                stamp, nonce = data["event_ts"], data["plain_token"]
                # 官方地址校验使用独立的不透明 challenge。此路径只签发校验应答。
                if not signed and (
                    not stamp.isascii()
                    or not stamp.isdecimal()
                    or not nonce.isprintable()
                    or "{" in nonce
                    or "}" in nonce
                ):
                    raise ValueError("回调验证参数无效")
                sign = key.sign((stamp + nonce).encode()).hex()
                save_check(adapter, cfg, revision, "callback", "answered")
                return {"plain_token": nonce, "signature": sign}
            if packet["op"] == 0:
                adapter.receive(cfg, revision, packet)
                return {"op": 12, "d": 0}
            if packet["op"] == 1:
                sequence = packet.get("d")
                if type(sequence) is not int or not 0 <= sequence <= 0xFFFFFFFF:
                    raise ValueError("无效的心跳序号")
                return {"op": 11, "d": sequence}
            return Response(status_code=204)
        except (KeyError, ValueError, RecursionError):
            raise HTTPException(422, "腾讯回调参数无效") from None

    return router
