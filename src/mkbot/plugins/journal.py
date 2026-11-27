"""角色手记插件：记录随笔、思考、待续线索和给醒后自己的留言。"""

from __future__ import annotations

from typing import TYPE_CHECKING

from pydantic import Field

from mkbot.character.journal import JournalResolve, JournalWrite, NoteKind, NoteStatus
from mkbot.domain.errors import NotFound
from mkbot.domain.models import StrictModel
from mkbot.plugins.contracts import Manifest, Plugin, Tool, ToolResult

if TYPE_CHECKING:
    from mkbot.character.journal import JournalService


class JournalList(StrictModel):
    kind: NoteKind | None = None
    status: NoteStatus | None = None
    limit: int = Field(default=10, ge=1, le=30)


def journal_plugin(service: JournalService) -> Plugin:
    async def write(context, arguments: JournalWrite) -> ToolResult:
        if context.conversation_id is not None:
            return ToolResult(ok=False, error="私人手记仅用于角色自己的独处或自主活动")
        try:
            saved = service.write(arguments, activity_id=context.activity_id)
            return ToolResult(data=saved)
        except ValueError as exc:
            return ToolResult(ok=False, error=str(exc))

    async def list_notes(context, arguments: JournalList) -> ToolResult:
        if context.conversation_id is not None:
            return ToolResult(ok=False, error="私人手记仅用于角色自己的独处或自主活动")
        return ToolResult(
            data={
                "items": service.list(
                    kind=arguments.kind, status=arguments.status, limit=arguments.limit
                )
            }
        )

    async def resolve(context, arguments: JournalResolve) -> ToolResult:
        if context.conversation_id is not None:
            return ToolResult(ok=False, error="私人手记仅用于角色自己的独处或自主活动")
        try:
            return ToolResult(data=service.resolve(arguments))
        except NotFound as exc:
            return ToolResult(ok=False, error=str(exc))

    return Plugin(
        Manifest(
            id="journal",
            name="角色手记",
            version="1.0.0",
            description="在独处或休息前记录随笔、想法、未完线索与给醒后自己的留言。",
            when_to_use="想记下今天的感受、留一条醒后便签，或继续之前的个人探索时。",
            instructions=(
                "仅用于自己的私人思考和延续性记录；睡前可写一条 wakeup_note 提醒醒后的自己。"
            ),
        ),
        (
            Tool(
                "write",
                "写一条手记（diary/thought/thread/wakeup_note）。",
                JournalWrite,
                write,
                effect="local",
            ),
            Tool(
                "list",
                "翻看自己的手记、待续线索和醒后便签。",
                JournalList,
                list_notes,
            ),
            Tool(
                "resolve",
                "把已完成的待续线索或醒后便签标记为 done 或 archived。",
                JournalResolve,
                resolve,
                effect="local",
            ),
        ),
        on_demand=False,
    )
