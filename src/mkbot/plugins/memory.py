from pydantic import Field

from mkbot.domain.errors import Conflict, NotFound
from mkbot.domain.models import StrictModel
from mkbot.memory.contracts import MemoryProposal
from mkbot.memory.service import MemoryService
from mkbot.plugins.context import PluginContext
from mkbot.plugins.contracts import Manifest, Plugin, Tool, ToolResult


class Recall(StrictModel):
    query: str = Field(default="", max_length=1000)
    subjects: list[str] | None = Field(default=None, max_length=20)


class UseMemory(StrictModel):
    memory_ids: list[str] = Field(min_length=1, max_length=20)
    purpose: str = Field(min_length=1, max_length=500)


async def recall(context: PluginContext, arguments: Recall) -> ToolResult:
    return ToolResult(
        data={
            "items": [
                MemoryService.context_item(row)
                for row in await context.recall_semantic(arguments.query, arguments.subjects)
            ]
        }
    )


async def remember(context: PluginContext, arguments: MemoryProposal) -> ToolResult:
    try:
        item = context.remember(arguments)
    except (Conflict, NotFound, ValueError) as exc:
        # 来源/范围拒绝发生在事务中，已知没有未确认的外部副作用。
        return ToolResult(ok=False, error=str(exc))
    return ToolResult(
        data={
            "id": item["id"],
            "revision": item["revision"],
            "confidence": item["confidence"],
            "status": item["status"],
            "review_id": item.get("review_id"),
        }
    )


async def mark_use(context: PluginContext, arguments: UseMemory) -> ToolResult:
    try:
        context.used_memory(arguments.memory_ids, arguments.purpose)
    except (Conflict, NotFound, ValueError) as exc:
        return ToolResult(ok=False, error=str(exc))
    return ToolResult(data={"usage_claim_saved": True})


def memory_plugin() -> Plugin:
    return Plugin(
        Manifest(
            id="memory",
            name="角色记忆",
            version="0.1.0",
            description="按当前会话范围回想人物偏好、共同经历和自己的长期兴趣；保存有来源的事实或观点。",
            instructions="对方明确请你记住或更正时，先用 memory__remember 保存，再结束聊天。"
            "把这条来信的 source_ref、subject_id 作为依据。已保存或待核对以工具回执为准。"
            "只使用提供的 source_ref 或 memory:记忆ID 作为依据，不编造来源。"
            "人物 ID 使用来源中的 subject_id，角色自身用 self。"
            "偏好、边界与重要经历可存 long；临时近况用 current_state 并设有效期。"
            "派生摘要不是新证据。同一来源的不同条目不代表多次独立确认。"
            "关键词召回没有结果时表示本次未找到依据；可以调整问题或按人物查找，不要补造往事。"
            "更新已经读过的记录可填 supersedes 和 expected_revision；需要新的独立来源。"
            "同一陈述更正多项时，在 additional_updates 逐条填写其余旧记忆的 id 和 revision。"
            "更新提议进入记忆核对，status=pending 表示尚未采用，不要声称已经替换旧事实。"
            "用 mark_used 登记直接影响本轮决定或回答的记忆，写明具体作用。"
            "浏览过、比较后排除、对决定没有影响的条目不登记，答复里也无需列举。"
            "读取不会增加可信度。无需记住每句闲聊。",
        ),
        (
            Tool("recall", "在当前允许范围内查找相关记忆。", Recall, recall),
            Tool(
                "remember",
                "提议保存带真实来源的记忆；范围自动继承来源。",
                MemoryProposal,
                remember,
                effect="local",
            ),
            Tool(
                "mark_used",
                "只登记对本轮结果有具体作用的记忆和用途。排除无关条目和仅浏览过的条目。"
                "完成后由运行时按回执核对并有限强化。",
                UseMemory,
                mark_use,
                effect="local",
            ),
        ),
    )
