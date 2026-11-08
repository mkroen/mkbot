"""可由管理接口与运行时明确处理的领域错误。"""


class MkbotError(Exception):
    """已知运行错误；message 不应包含凭据。"""


class NotFound(MkbotError):
    pass


class ContextInvalidated(MkbotError):
    """上下文引用已失效，旧生成结果不能继续执行或对外发送。"""


class StaleActivityContext(ContextInvalidated):
    """活动进度改变，需要刷新资料；已经确认的执行结果仍然成立。"""

    def __init__(self, owner_id: str):
        super().__init__("引用的活动近况已变化，需要更新上下文后继续")
        self.owner_id = owner_id


class ActivityYield(MkbotError):
    """当前安全边界需要让出前台，已完成的模型和工具结果仍然有效。"""


class Conflict(MkbotError):
    pass


class AdmissionDenied(MkbotError):
    pass


class BudgetExceeded(AdmissionDenied):
    pass


class UnsupportedSchema(MkbotError):
    pass
