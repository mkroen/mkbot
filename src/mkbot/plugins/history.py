from pydantic import Field, model_validator

from mkbot.character.relationships import valid_person
from mkbot.domain.errors import NotFound
from mkbot.domain.models import StrictModel
from mkbot.plugins.contracts import Manifest, Plugin, Tool, ToolResult


class HistorySearch(StrictModel):
    query: str = Field(
        default="", max_length=300, description="话题关键词。指定发言人时可留空，按最近发言翻页。"
    )
    subject_id: str | None = Field(
        default=None,
        max_length=250,
        description="来信中的完整 subject_id，例如平台/用户号。只查此人在本会话的发言。",
    )
    offset: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def search_terms(self):
        if self.subject_id is not None:
            valid_person(self.subject_id)
        elif not self.query.strip():
            raise ValueError("请输入关键词或来信中的发言人 ID")
        return self


class HistoryRead(StrictModel):
    source_ref: str = Field(min_length=1, max_length=250)
    offset: int = Field(default=0, ge=0)
    fact_offset: int = Field(default=0, ge=0)


def history_plugin(history) -> Plugin:
    async def search(context, arguments):
        try:
            return ToolResult(
                data=history.find(
                    context.activity_id,
                    arguments.query,
                    offset=arguments.offset,
                    subject_id=arguments.subject_id,
                )
            )
        except NotFound as exc:
            return ToolResult(ok=False, error=str(exc))

    async def read(context, arguments):
        try:
            return ToolResult(
                data=history.read(
                    context.activity_id,
                    arguments.source_ref,
                    arguments.offset,
                    arguments.fact_offset,
                )
            )
        except NotFound as exc:
            return ToolResult(ok=False, error=str(exc))

    return Plugin(
        Manifest(
            id="history",
            name="会话历史",
            version="0.2.0",
            description="按话题找回当前会话的原话与已送达回复，也可按发言人回读原话。",
            instructions="需要核对旧约定、指代或被省略的正文时先搜索话题，再按 source_ref 阅读。"
            "群里有人问自己此前说过什么时，用该条来信的 subject_id 查其原话。"
            "只给 subject_id 可按时间回看。"
            "more 表示还有命中项，next_offset 可用于翻页。offset 按字符计。"
            "含多项更正时，可用 next_fact_offset 从字符 0 读取下一组记录。"
            "current_memories 的更正依据见各自的 source_refs。来信的 subject_id 标识当时的发言人。"
            "有 truncated 标记的条目只展示了部分原话或条件。"
            "片段是有时间的历史记录，当前事实以 current_memories 和有效承诺条款为准。"
            "以前的回复只说明当时说过什么；读取不会产生新的独立证据。",
        ),
        (
            Tool("search", "在本轮可见的会话内按关键词或发言人回读。", HistorySearch, search),
            Tool("read", "按来源和字符偏移读取本会话的原文或适用的更正。", HistoryRead, read),
        ),
        on_demand=True,
    )
