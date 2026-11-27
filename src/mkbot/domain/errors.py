"""可由管理接口与运行时明确处理的领域错误。"""


class MkbotError(Exception):
    """已知运行错误；message 不应包含凭据。"""


class NotFound(MkbotError):
    pass


class ContextInvalidated(MkbotError):
    """上下文引用已失效，旧生成结果不能继续执行或对外发送。"""


class StaleActivityContext(ContextInvalidated):
    """活动进度改变，需要刷新资料；已经确认的执行结果仍然成立。"""

    def __init__(self, owner_id: str, reason: str = "引用的活动近况已变化，需要更新上下文后继续"):
        super().__init__(reason)
        self.owner_id = owner_id


class StaleMemoryContext(StaleActivityContext):
    def __init__(self, owner_id: str):
        super().__init__(owner_id, "引用的记忆已更正或到期，需要刷新资料后继续")


class ObsoleteChatRequest(ContextInvalidated):
    """原聊天请求已过期、被接管或有更新的来信。已确认的操作仍是历史。"""

    def __init__(self, reason: str, *, expired: bool = False):
        super().__init__(reason)
        self.expired = expired


class ActivityYield(MkbotError):
    """当前安全边界需要让出前台，已完成的模型和工具结果仍然有效。"""


class Conflict(MkbotError):
    pass


class AdmissionDenied(MkbotError):
    pass


class NoProgress(AdmissionDenied):
    """在同一任务中反复使用相同的结果。"""


class BudgetExceeded(AdmissionDenied):
    def __init__(
        self, message="额度不足", *, scope=None, metric=None, limit=None, used=None, requested=None
    ):
        super().__init__(message)
        self.scope, self.metric = scope, metric
        self.limit, self.used, self.requested = limit, used, requested


class UnsupportedSchema(MkbotError):
    pass
