from mkbot.domain.errors import AdmissionDenied, Conflict, ContextInvalidated, NotFound
from mkbot.plugins.contracts import Manifest, Plugin, Tool, ToolResult
from mkbot.runtime.outreach_contracts import OutreachDecision, OutreachProposal


def outreach_plugin(service):
    async def propose(context, arguments):
        try:
            item = service.propose(
                arguments, activity_id=context.activity_id, key=context.invocation_key
            )
            return ToolResult(
                data={
                    "id": item["id"],
                    "status": item["status"],
                    "duplicate": item.get("duplicate", False),
                }
            )
        except (AdmissionDenied, Conflict, ContextInvalidated, NotFound, ValueError) as exc:
            return ToolResult(ok=False, error=str(exc))

    async def decide(context, arguments):
        try:
            return ToolResult(data=service.decide(context.activity_id, arguments))
        except (AdmissionDenied, Conflict, NotFound, ValueError) as exc:
            return ToolResult(ok=False, error=str(exc))

    return Plugin(
        Manifest(
            id="outreach",
            name="主动联系与分享",
            version="0.3.0",
            description="提出有来源的分享或问候候选，按对象的许可与节奏重新评估后发送。",
            instructions="只向本轮 outreach_targets 提供的对象提出候选，不广播、不替对方开启许可。"
            "share 引用本轮真正读取且允许向目标会话表达的记忆版本；check_in 需要对象允许问候。"
            "rationale 说明为何适合此对象，仅用于内部管理追溯，不会直接发送或搬入其他会话。"
            "候选会在目标会话的独立上下文中重新判断，propose 不是已发送。"
            "outreach 活动仅用 decide 选择 send/skip/defer；没有值得分享的内容就跳过。"
            "comparison_statements 仅用于比较事项，语义相同的资料通过 same_as 指明对应编号。"
            "不要重复提出相同候选，或用新活动、改写内容绕过原预算和频率限制。",
        ),
        (
            Tool(
                "propose",
                "提出主动联系候选，稍后按目标会话重新判断。",
                OutreachProposal,
                propose,
                effect="local",
            ),
            Tool(
                "decide",
                "结束目标会话的联系评估：发送、放弃或有期限暂缓。",
                OutreachDecision,
                decide,
                effect="local",
            ),
        ),
    )
