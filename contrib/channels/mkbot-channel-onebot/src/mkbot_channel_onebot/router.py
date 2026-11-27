"""外部渠道的签名收件入口和需管理令牌的投递核对接口。"""

import json
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import Field

from mkbot.domain.errors import Conflict
from mkbot.domain.models import StrictModel
from mkbot.runtime.kernel import Kernel
from mkbot_channel_onebot.inbox import receive
from mkbot_channel_onebot.protocol import MAX_EVENT_BYTES, verify_signature


class MessageLookup(StrictModel):
    message_id: int = Field(strict=True, ge=-(2**31), le=2**31 - 1)


def create_onebot_router(kernel_dependency):
    router = APIRouter()
    KernelDependency = Annotated[Kernel, Depends(kernel_dependency)]

    @router.post("/channels/onebot/events", status_code=204)
    async def event(request: Request):
        k = request.app.state.kernel
        settings, revision = k.channels.get("onebot").config()
        if not settings.enabled:
            raise HTTPException(503, "渠道尚未启用")
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > MAX_EVENT_BYTES:
                raise HTTPException(413, "渠道事件过大")
            raw.extend(chunk)
        if not verify_signature(settings, raw, request.headers.get("x-signature")):
            raise HTTPException(401, "渠道签名无效")
        if header := request.headers.get("x-self-id"):
            if header != settings.self_id:
                raise HTTPException(403, "渠道账号与配置不符")
        if k.channels.get("onebot").config()[1] != revision:
            raise Conflict("渠道配置已变化，请重新上报")
        try:
            packet = json.loads(raw)
        except (ValueError, RecursionError):
            raise HTTPException(422, "渠道事件 JSON 无效") from None
        receive(k, settings, packet)
        return Response(status_code=204)

    @router.get("/api/channels/onebot")
    async def status(k: KernelDependency):
        return k.channels.get("onebot").status()

    @router.post("/api/channels/onebot/deliveries/{did}/lookup")
    async def lookup(did: str, request: MessageLookup, k: KernelDependency):
        return await k.channels.get("onebot").lookup(did, request.message_id)

    @router.post("/api/channels/onebot/deliveries/{did}/retry")
    async def retry(did: str, k: KernelDependency):
        return k.channels.get("onebot").retry(did)

    return router
