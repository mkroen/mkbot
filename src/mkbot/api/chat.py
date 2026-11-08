"""内部聊天 HTTP 接口；认证与核心服务复用管理应用的依赖。"""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import Field

from mkbot.assets.service import MAX_FILE_BYTES
from mkbot.channels.internal import ChatMessage, ConversationEdit
from mkbot.domain.errors import NotFound
from mkbot.domain.models import StrictModel
from mkbot.runtime.commitment_contracts import CommitmentFeedback
from mkbot.runtime.kernel import Kernel
from mkbot.runtime.plan_change_contracts import PlanChangeResponse


class NewConversation(StrictModel):
    title: str = Field(default="新对话", max_length=100)


def create_chat_router(kernel_dependency) -> APIRouter:
    router = APIRouter(prefix="/api/chat")
    KernelDependency = Annotated[Kernel, Depends(kernel_dependency)]

    @router.get("/conversations")
    async def conversations(k: KernelDependency):
        return k.chat.list()

    @router.post("/conversations", status_code=201)
    async def create(request: NewConversation, k: KernelDependency):
        return k.chat.create(request.title)

    @router.get("/conversations/{conversation_id}")
    async def conversation(
        conversation_id: str, k: KernelDependency, limit: int = Query(default=100, ge=1, le=500)
    ):
        return k.chat.snapshot(conversation_id, limit=limit)

    @router.put("/conversations/{conversation_id}")
    async def edit(conversation_id: str, request: ConversationEdit, k: KernelDependency):
        return k.chat.edit(conversation_id, request)

    @router.post("/conversations/{conversation_id}/messages", status_code=201)
    async def send(conversation_id: str, request: ChatMessage, k: KernelDependency):
        return k.chat.send(conversation_id, request)

    @router.post("/conversations/{conversation_id}/plan-changes/{change_id}/response")
    async def respond_change(
        conversation_id: str, change_id: str, request: PlanChangeResponse, k: KernelDependency
    ):
        k.chat.get(conversation_id)
        return k.plans.changes.respond(change_id, request, conversation_id=conversation_id)

    @router.post("/conversations/{conversation_id}/commitments/{plan_id}/feedback")
    async def feedback(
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
        data = bytearray()
        async for chunk in request.stream():
            if len(data) + len(chunk) > MAX_FILE_BYTES:
                raise HTTPException(413, "单个附件最大 20 MiB")
            data.extend(chunk)
        return k.assets.describe(
            k.assets.store(conversation_id, name, bytes(data))["id"], conversation_id
        )

    @router.get("/conversations/{conversation_id}/assets/{asset_id}")
    async def asset(conversation_id: str, asset_id: str, k: KernelDependency):
        k.chat.get(conversation_id)
        item = k.assets.get(asset_id, conversation_id)
        from urllib.parse import quote

        return Response(
            k.assets.read(asset_id, conversation_id),
            media_type=item["mime"],
            headers={"Content-Disposition": "attachment; filename*=UTF-8''" + quote(item["name"])},
        )

    def activity_in_conversation(k, conversation_id, activity_id):
        k.chat.get(conversation_id)
        item = k.activities.get(activity_id)
        if item["conversation_id"] != conversation_id:
            raise NotFound("活动不属于当前内部会话")

    @router.post("/conversations/{conversation_id}/activities/{activity_id}/resume")
    async def resume(conversation_id: str, activity_id: str, k: KernelDependency):
        activity_in_conversation(k, conversation_id, activity_id)
        return k.scheduler.resume(activity_id)

    @router.post("/conversations/{conversation_id}/activities/{activity_id}/pause")
    async def pause(conversation_id: str, activity_id: str, k: KernelDependency):
        activity_in_conversation(k, conversation_id, activity_id)
        return k.scheduler.request_pause(activity_id)

    return router
