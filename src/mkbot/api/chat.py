"""内部聊天 HTTP 接口；认证与核心服务复用管理应用的依赖。"""

import asyncio
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response, StreamingResponse
from pydantic import Field

from mkbot.assets import video
from mkbot.assets.service import MAX_FILE_BYTES, MAX_VIDEO_BYTES
from mkbot.assets.synthesis import VoiceUnavailable
from mkbot.channels.internal import ChatMessage, ConversationEdit, chat_route_summary
from mkbot.channels.reply_speech import speech_route
from mkbot.domain.errors import NotFound
from mkbot.domain.models import StrictModel
from mkbot.models.contracts import ModelUnavailable
from mkbot.runtime.commitment_contracts import CommitmentFeedback
from mkbot.runtime.kernel import Kernel
from mkbot.runtime.plan_change_contracts import PlanChangeResponse


class NewConversation(StrictModel):
    title: str = Field(default="新对话", max_length=100)


async def uploaded_bytes(
    request: Request, limit=MAX_FILE_BYTES, error="单个附件最大 20 MiB"
) -> bytes:
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > limit:
            raise HTTPException(413, error)
        data.extend(chunk)
    return bytes(data)


def create_chat_router(kernel_dependency) -> APIRouter:
    router = APIRouter(prefix="/api/chat")
    KernelDependency = Annotated[Kernel, Depends(kernel_dependency)]

    @router.get("/route")
    def route(k: KernelDependency, response: Response):
        response.headers["Cache-Control"] = "private, no-store"
        return chat_route_summary(k.config.get("models")["content"])

    @router.get("/conversations")
    def conversations(k: KernelDependency):
        return k.chat.list()

    @router.post("/conversations", status_code=201)
    def create(request: NewConversation, k: KernelDependency):
        return k.chat.create(request.title)

    @router.get("/conversations/{conversation_id}")
    def conversation(
        conversation_id: str,
        k: KernelDependency,
        response: Response,
        limit: int = Query(default=100, ge=1, le=500),
        quote: str | None = Query(default=None, max_length=250),
        speech: str | None = Query(default=None, max_length=250, pattern=r"^delivery:[^\s/]+$"),
    ):
        response.headers["Cache-Control"] = "private, no-store"
        return k.chat.snapshot(conversation_id, limit=limit, quote=quote, speech=speech)

    @router.post("/conversations/{conversation_id}/replies/{delivery_id}/speech")
    async def spoken_reply(
        conversation_id: str,
        delivery_id: str,
        k: KernelDependency,
        start: int = Query(default=0, ge=0),
        version: str | None = Query(default=None, pattern=r"^[0-9a-f]{64}$"),
        playback: str | None = Query(default=None, pattern=r"^[A-Za-z0-9_-]{1,80}$"),
    ):
        route = speech_route(k.config.get("models")["content"])
        try:
            if route:
                audio, end, total, current = await k.chat.model_speech.render(
                    conversation_id, delivery_id, route, start, version, playback
                )
            else:
                audio, end, total, current = await asyncio.to_thread(
                    k.chat.spoken_reply, conversation_id, delivery_id, start=start, version=version
                )
        except (VoiceUnavailable, ModelUnavailable) as exc:
            raise HTTPException(503, str(exc)) from exc
        return Response(
            audio,
            media_type="audio/wav",
            headers={
                "Cache-Control": "private, no-store",
                "X-Speech-Start": str(start),
                "X-Speech-End": str(end),
                "X-Speech-Total": str(total),
                "X-Speech-Version": current,
                "X-Speech-Origin": "model" if route else "plugin",
            },
        )

    @router.get("/conversations/{conversation_id}/quote-options")
    def quote_options(
        conversation_id: str,
        k: KernelDependency,
        response: Response,
        query: str = Query(default="", max_length=200),
        before: str | None = Query(default=None, max_length=350),
        limit: int = Query(default=20, ge=1, le=50),
    ):
        response.headers["Cache-Control"] = "private, no-store"
        return k.chat.quote_options(conversation_id, query=query, before=before, limit=limit)

    @router.get("/conversations/{conversation_id}/quote-options/{source_ref}")
    def quote_original(
        conversation_id: str, source_ref: str, k: KernelDependency, response: Response
    ):
        response.headers["Cache-Control"] = "private, no-store"
        return k.chat.quote_original(conversation_id, source_ref)

    @router.get("/conversations/{conversation_id}/stream")
    def stream(conversation_id: str, k: KernelDependency):
        k.chat.get(conversation_id)
        return StreamingResponse(
            k.chat.previews.events(conversation_id),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    @router.put("/conversations/{conversation_id}")
    def edit(conversation_id: str, request: ConversationEdit, k: KernelDependency):
        return k.chat.edit(conversation_id, request)

    @router.post("/conversations/{conversation_id}/messages", status_code=201)
    def send(conversation_id: str, request: ChatMessage, k: KernelDependency):
        return k.chat.send(conversation_id, request)

    @router.post("/conversations/{conversation_id}/plan-changes/{change_id}/response")
    def respond_change(
        conversation_id: str, change_id: str, request: PlanChangeResponse, k: KernelDependency
    ):
        k.chat.get(conversation_id)
        return k.plans.changes.respond(change_id, request, conversation_id=conversation_id)

    @router.post("/conversations/{conversation_id}/commitments/{plan_id}/feedback")
    def feedback(
        conversation_id: str, plan_id: str, request: CommitmentFeedback, k: KernelDependency
    ):
        k.chat.get(conversation_id)
        return k.commitments.respond(plan_id, request, conversation_id=conversation_id)

    @router.post("/conversations/{conversation_id}/assets", status_code=201)
    async def upload(
        conversation_id: str,
        request: Request,
        k: KernelDependency,
        name: str = Query(max_length=250),
    ):
        k.chat.get(conversation_id)
        limit = MAX_VIDEO_BYTES if video.is_video(name) else MAX_FILE_BYTES
        msg = "单个视频最大 50 MiB" if limit == MAX_VIDEO_BYTES else "单个附件最大 20 MiB"
        data = await uploaded_bytes(request, limit=limit, error=msg)
        return k.assets.describe(k.assets.store(conversation_id, name, data)["id"], conversation_id)

    @router.get("/conversations/{conversation_id}/assets/{asset_id}")
    def asset(
        conversation_id: str,
        asset_id: str,
        k: KernelDependency,
        inline: bool = Query(default=False),
    ):
        k.chat.get(conversation_id)
        from urllib.parse import quote

        item = k.assets.get(asset_id, conversation_id)
        disposition = (
            "inline" if inline and item["kind"] in ("image", "audio", "video") else "attachment"
        )
        return Response(
            k.assets.read(asset_id, conversation_id),
            media_type=item["mime"],
            headers={
                "Content-Disposition": f"{disposition}; filename*=UTF-8''" + quote(item["name"])
            },
        )

    def activity_in_conversation(k, conversation_id, activity_id):
        k.chat.get(conversation_id)
        item = k.activities.get(activity_id)
        if item["conversation_id"] != conversation_id:
            raise NotFound("活动不属于当前内部会话")

    @router.post("/conversations/{conversation_id}/activities/{activity_id}/resume")
    def resume(conversation_id: str, activity_id: str, k: KernelDependency):
        activity_in_conversation(k, conversation_id, activity_id)
        return k.scheduler.resume(activity_id)

    @router.post("/conversations/{conversation_id}/activities/{activity_id}/pause")
    def pause(conversation_id: str, activity_id: str, k: KernelDependency):
        activity_in_conversation(k, conversation_id, activity_id)
        return k.scheduler.request_pause(activity_id)

    return router
