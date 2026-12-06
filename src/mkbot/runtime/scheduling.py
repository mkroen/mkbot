"""调度参数与角色可提交的终止决策；执行约束不来自提示词。"""

from datetime import datetime
from typing import Annotated, Literal

from pydantic import Field, field_validator, model_validator

from mkbot.domain.models import ReviewDecision, SleepRequest, StrictModel, utc


class SchedulerSettings(StrictModel):
    enabled: bool = False
    chat_enabled: bool = True
    autonomous_enabled: bool = True
    run_plans: bool = True
    debounce_seconds: float = Field(default=2, ge=0, le=30)
    max_batch_wait_seconds: float = Field(default=10, ge=1, le=120)
    max_batch_events: int = Field(default=80, ge=1, le=200)
    conversation_cooldown_seconds: float = Field(default=10, ge=0, le=600)
    ordinary_interrupt_seconds: int = Field(default=180, ge=0, le=3600)
    dispatch_interval_seconds: float = Field(default=1, ge=0.1, le=60)
    max_message_age_hours: float = Field(default=48, gt=0, le=720)
    max_deferrals: int = Field(default=2, ge=0, le=10)
    minimum_defer_seconds: int = Field(default=60, ge=1, le=86400)
    idle_interval_seconds: int = Field(default=1800, ge=60, le=86400)
    idle_max_runs_per_day: int = Field(default=24, ge=0, le=1000)
    auto_retire_exhausted_idle: bool = True
    max_chat_burst: int = Field(default=4, ge=1, le=100)
    max_open_plans: int = Field(default=20, ge=1, le=200)
    max_plans_per_root: int = Field(default=4, ge=1, le=20)
    max_runs_per_plan: int = Field(default=8, ge=1, le=100)
    minimum_plan_interval_seconds: int = Field(default=60, ge=1, le=86400)
    reply_split_enabled: bool = False
    reply_split_max_bubbles: int = Field(default=3, ge=1, le=4)
    reply_split_min_chars: int = Field(default=24, ge=10, le=200)
    idle_goal: str = Field(
        default="根据自己的兴趣、经历和未完成计划，选择现在想做的事。"
        "可以使用技能，也可以等待或休息；没有新进展时不要反复自问自答。",
        min_length=1,
        max_length=4000,
    )


class ChatDisposition(StrictModel):
    decision: Literal["reply", "no_reply", "defer", "expired"]
    reason: str = Field(min_length=1, max_length=500)
    revisit_at: datetime | None = None

    @field_validator("revisit_at")
    @classmethod
    def aware(cls, value):
        return utc(value) if value else None

    @model_validator(mode="after")
    def revisit_time(self):
        if self.decision == "defer" and self.revisit_at is None:
            raise ValueError("暂缓必须给出明确的再次评估时间")
        if self.decision != "defer" and self.revisit_at is not None:
            raise ValueError("只有暂缓决定可以设置再次评估时间")
        return self

    def review(self, ids: list[str]) -> ReviewDecision:
        return ReviewDecision(
            event_ids=ids, decision=self.decision, reason=self.reason, revisit_at=self.revisit_at
        )


class MessageDisposition(ChatDisposition):
    source_refs: list[str] = Field(
        min_length=1, max_length=200, description="本批来信的 source_ref"
    )


class SingleChatChoice(ChatDisposition):
    text: str = Field(default="", max_length=8000)


class ChatChoice(SingleChatChoice):
    overrides: list[MessageDisposition] = Field(
        default_factory=list,
        max_length=200,
        description="按 assigned 来信的 source_refs 分别决定，其余沿用顶层决定。"
        "全部回复共用顶层 text。",
    )

    @model_validator(mode="after")
    def consistent_text(self):
        if not self.overrides:
            self._check_text(self.decision == "reply")
        return self

    def _check_text(self, replied: bool) -> None:
        if replied and not self.text.strip():
            raise ValueError("选择回复时需要填写回复内容")
        if not replied and self.text:
            raise ValueError("不回复的决定不能附带发送内容")

    def reviews(self, assigned: list[str]) -> list[ReviewDecision]:
        remaining = dict.fromkeys(assigned)
        reviews = []
        for group in self.overrides:
            ids = []
            for ref in group.source_refs:
                event_id = ref.removeprefix("event:")
                if not ref.startswith("event:") or event_id not in remaining:
                    raise ValueError("每条单独处置的来信必须来自本批 assigned 留言，且只能列一次")
                del remaining[event_id]
                ids.append(event_id)
            reviews.append(group.review(ids))
        if remaining:
            reviews.insert(0, self.review(list(remaining)))
        self._check_text(any(review.decision == "reply" for review in reviews))
        return reviews


class ReadingChoice(StrictModel):
    read_later: list[Annotated[str, Field(min_length=1, max_length=80)]] | None = Field(
        default=None,
        max_length=3,
        description="醒后要读的最多三份个人书架文件。用 asset_id 留下未读原件，或从本轮"
        "最近读到的段落续读。也可填本轮 reader__read 的 tool: 来源，指定从哪一段之后继续。"
        "省略保留现有清单，空清单放下安排。",
    )


class IdleSleep(SleepRequest, ReadingChoice):
    pass


class IdleWait(ReadingChoice):
    until: datetime
    reason: str = Field(min_length=1, max_length=500)

    _utc = field_validator("until")(utc)
