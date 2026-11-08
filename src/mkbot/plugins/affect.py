"""在原有主会话中提出感受，不建立额外的情绪评估模型循环。"""

from mkbot.character.affect import AffectProposal
from mkbot.domain.errors import AdmissionDenied, Conflict, NotFound
from mkbot.plugins.contracts import Manifest, Plugin, Tool, ToolResult


def affect_plugin(affect) -> Plugin:
    async def reflect(context, arguments):
        try:
            return ToolResult(data=affect.propose(context.activity_id, arguments))
        except (AdmissionDenied, Conflict, NotFound, ValueError) as exc:
            return ToolResult(ok=False, error=str(exc))

    return Plugin(
        Manifest(
            id="affect",
            name="感受与好奇",
            version="0.1.0",
            description="在真实经历引起变化时，记录有依据、会逐渐平复的短暂感受。",
            instructions="无需每轮评估情绪。只有本轮真实留言或成功工具观察"
            "引起新的感受时才用 reflect。"
            "signal 可选 encouraged（鼓舞）、disappointed（失落）、"
            "unsettled（不安）、reassured（安心）、"
            "intrigued（好奇）、satisfied（问题得到满足）；intensity 为 slight 或 moderate。"
            "运行时决定有限幅度，完成并确认必要投递后生效；"
            "不得凭想象的经历、自己的回答、API 故障或反复回忆刷数值。"
            "引用本轮提供的 event: 或 tool: 来源编号。"
            "感受是主观判断，不改变事实、关系分数、权限或预算。",
        ),
        (
            Tool(
                "reflect",
                "根据本轮真实来源提出一次短暂感受变化。",
                AffectProposal,
                reflect,
                effect="local",
            ),
        ),
    )
