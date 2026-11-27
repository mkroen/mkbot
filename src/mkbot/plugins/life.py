"""角色通过普通能力入口提交决定，生命周期和收件状态仍由内核落实。"""

from typing import TYPE_CHECKING

from mkbot.domain.errors import Conflict, NotFound
from mkbot.plugins.contracts import Manifest, Plugin, Tool, ToolResult
from mkbot.runtime.scheduling import ChatChoice, IdleSleep, IdleWait

if TYPE_CHECKING:
    from mkbot.runtime.coordinator import Coordinator


def life_plugin(coordinator: "Coordinator") -> Plugin:
    def handler(method, *, uses_reading_list=False):
        async def invoke(context, arguments):
            try:
                options = {"invocation_key": context.invocation_key} if uses_reading_list else {}
                return ToolResult(data=method(context.activity_id, arguments, **options))
            except (Conflict, NotFound, ValueError) as exc:
                return ToolResult(ok=False, error=str(exc))

        return invoke

    return Plugin(
        Manifest(
            id="life",
            name="日常安排",
            version="0.4.0",
            description="对分配的留言选择是否回应；在自己的活动结束时决定等待或睡觉。",
            instructions="对分配的留言用 review 选择 reply/no_reply/defer/expired。"
            "留意取消、解决和时效。"
            "暂缓需要 revisit_at，回复正文填在 text，本批只发送一次。"
            "自己的活动可以用 wait_until 等待，或 sleep 保存明确唤醒窗口。"
            "这些决定会结束本轮，不能在同一轮后面追加其他工具。",
        ),
        (
            Tool(
                "review",
                "审阅本批留言，按需分别决定回复、暂缓、过期或无需回复。",
                ChatChoice,
                handler(coordinator.choose_chat),
                effect="local",
            ),
            Tool(
                "wait_until",
                "结束自己的本轮活动，等待到指定时间再考虑空闲行动。",
                IdleWait,
                handler(coordinator.choose_wait, uses_reading_list=True),
                effect="local",
            ),
            Tool(
                "sleep",
                "结束本轮并提出睡眠计划。可选 defer_own_orders "
                "为自己的自主订单申请延期到醒时，等待服务确认。",
                IdleSleep,
                handler(coordinator.choose_sleep, uses_reading_list=True),
                effect="local",
            ),
        ),
    )
