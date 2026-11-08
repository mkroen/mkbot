from mkbot.character.curiosity_contracts import LearningRecord, QuestionProposal, QuestionPursuit
from mkbot.domain.errors import AdmissionDenied, Conflict, NotFound
from mkbot.plugins.contracts import Manifest, Plugin, Tool, ToolResult


def curiosity_plugin(service):
    async def open_question(context, request):
        try:
            item = service.open(
                request, activity_id=context.activity_id, key=context.invocation_key
            )
            return ToolResult(
                data={
                    key: item.get(key)
                    for key in ("id", "revision", "question", "state", "duplicate")
                }
            )
        except (AdmissionDenied, Conflict, NotFound, ValueError) as exc:
            return ToolResult(ok=False, error=str(exc))

    async def pursue(context, request):
        try:
            return ToolResult(data=service.pursue(context.activity_id, request))
        except (AdmissionDenied, Conflict, NotFound, ValueError) as exc:
            return ToolResult(ok=False, error=str(exc))

    async def record(context, request):
        try:
            return ToolResult(
                data=service.record(context.activity_id, request, key=context.invocation_key)
            )
        except (AdmissionDenied, Conflict, NotFound, ValueError) as exc:
            return ToolResult(ok=False, error=str(exc))

    return Plugin(
        Manifest(
            id="curiosity",
            name="兴趣与问题",
            version="0.1.0",
            description="保存想继续了解的问题，沿已有计划探索，并记录有来源的收获。",
            instructions="open 可以从真实观察、self 兴趣记忆、persona 初始兴趣或自发想法提"
            "出具体问题；"
            "自发问题只是意图，不能成为答案证据。提供具体 next_step，可给未来 due_at；"
            "不设时间只保存问题，之后空闲时用 pursue 安排已有问题。已有问题不要改名重建。"
            "计划执行仍可用普通工具阅读、实践和报告阶段进度；最终用 record 区分 finding、pe"
            "rspective、practice、unresolved。"
            "record 是本轮终止决定，来源只能是实际读到的原文、记忆版本或成功观察；practice "
            "要有工具观察或产物。"
            "resolves_question 表示你判断本问题已有结论，不是框架证明事实正确。没有资料或能"
            "力时选择 unresolved 并暂停，"
            "不能反复安排同一步或把笔记保存当成外部观察。新观察引出的后续问题可在本轮结束前"
            " open，沿用当前根预算。"
            "收获按原范围进入自身记忆；不自动增加兴趣分数或改写稳定人格。",
        ),
        (
            Tool(
                "open",
                "登记一个值得继续探索的问题，复用相同范围内的已有记录。",
                QuestionProposal,
                open_question,
                effect="local",
            ),
            Tool(
                "pursue",
                "为本轮读过的未结束问题安排具体下一步，保留原根和累计额度。",
                QuestionPursuit,
                pursue,
                effect="local",
            ),
            Tool(
                "record",
                "结束当前问题探索轮次，提交有来源的收获或未解决原因。",
                LearningRecord,
                record,
                effect="local",
            ),
        ),
    )
