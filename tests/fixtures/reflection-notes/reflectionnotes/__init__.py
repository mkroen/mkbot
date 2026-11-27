"""用于验收的校对插件，每次按上一轮的校对结果决定是否再读一遍。"""

from pydantic import Field

from mkbot.domain.models import StrictModel
from mkbot.models.contracts import Message
from mkbot.plugins.contracts import Manifest, Plugin, Tool, ToolResult


class Draft(StrictModel):
    text: str = Field(min_length=1, max_length=200)


async def review(ctx, draft):
    # 独立的测试上限允许在旧版上复现次数，同时保持用例本身有限。
    key = "read-0"
    for turn in range(8):
        result = await ctx.model(
            key, [Message(role="user", content=draft.text)], role="proofreader"
        )
        if result.text == "请复读原回执":
            continue
        if result.text == "请再校对一次":
            key = f"read-{turn + 1}"
        else:
            return ToolResult(data={"review": result.text, "reads": turn + 1})
    return ToolResult(data={"review": result.text, "reads": 8})


async def compare(ctx, draft):
    return ToolResult(data={"original": draft.text, "next": "review"})


def build():
    return Plugin(
        Manifest(id="reflectionnotes", name="稿件校对", version="1.0", description="复核短稿"),
        (
            Tool("review", "检查稿件并按校对意见复读", Draft, review),
            Tool("compare", "返回对照原句", Draft, compare),
        ),
    )
