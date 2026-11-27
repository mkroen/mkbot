"""主动联系的对象许可、打扰限制和明确决策。"""

from datetime import datetime
from typing import Annotated, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, field_validator, model_validator

from mkbot.domain.models import StrictModel, utc
from mkbot.memory.contracts import MemoryRef


class OutreachSettings(StrictModel):
    enabled: bool = False
    max_pending: int = Field(default=20, ge=1, le=100)
    max_candidates_per_root: int = Field(default=2, ge=1, le=10)
    max_candidates_daily: int = Field(default=12, ge=1, le=100)
    max_contacts_daily: int = Field(default=4, ge=1, le=30)
    same_content_daily_targets: int = Field(default=1, ge=1, le=5)
    candidate_ttl_hours: int = Field(default=24, ge=1, le=168)
    duplicate_days: int = Field(default=14, ge=1, le=90)
    max_reviews: int = Field(default=2, ge=1, le=5)


class ContactPolicy(StrictModel):
    expected_revision: int = Field(ge=0)
    enabled: bool = False
    label: str = Field(min_length=1, max_length=120)
    allow_shares: bool = True
    allow_check_ins: bool = False
    timezone: str = "Asia/Shanghai"
    quiet_enabled: bool = True
    quiet_start_hour: int = Field(default=22, ge=0, le=23)
    quiet_end_hour: int = Field(default=8, ge=0, le=23)
    minimum_interval_hours: float = Field(default=24, ge=1, le=720)
    max_daily: int = Field(default=1, ge=1, le=10)
    after_message_minutes: int = Field(default=30, ge=0, le=1440)
    topics: str = Field(default="", max_length=1500)

    @field_validator("timezone")
    @classmethod
    def valid_zone(cls, value):
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("请使用有效的 IANA 时区") from None
        return value

    @model_validator(mode="after")
    def meaningful(self):
        if not self.label.strip():
            raise ValueError("请填写联系对象名称")
        if self.quiet_enabled and self.quiet_start_hour == self.quiet_end_hour:
            raise ValueError("安静时段的开始和结束不能相同；全天可联系请关闭安静时段")
        return self


class OutreachProposal(StrictModel):
    conversation_id: str = Field(min_length=1, max_length=200)
    kind: Literal["share", "check_in"] = "share"
    memories: list[MemoryRef] = Field(default_factory=list, max_length=3)
    rationale: str = Field(min_length=1, max_length=1500)
    not_before: datetime | None = None
    expires_at: datetime | None = None

    _utc = field_validator("not_before", "expires_at")(lambda value: utc(value) if value else None)

    @model_validator(mode="after")
    def meaningful(self):
        if not self.rationale.strip():
            raise ValueError("请说明为何值得联系这个对象")
        if self.kind == "share" and not self.memories:
            raise ValueError("分享需要提供已登记且允许向目标会话表达的资料")
        if self.kind == "check_in" and self.memories:
            raise ValueError("带具体资料的联系请使用分享")
        if len({r.id for r in self.memories}) != len(self.memories):
            raise ValueError("不能重复引用同一资料")
        return self


class ManualOutreach(OutreachProposal):
    request_id: str = Field(min_length=1, max_length=100)


class OutreachDecision(StrictModel):
    decision: Literal["send", "skip", "defer"]
    reason: str = Field(min_length=1, max_length=1500)
    text: str = Field(default="", max_length=6000)
    revisit_at: datetime | None = None
    same_as: dict[str, Annotated[int, Field(ge=1, le=6)]] = Field(
        default_factory=dict, max_length=3, description="本次资料 ID 对应意思完全相同的对照陈述编号"
    )

    _utc = field_validator("revisit_at")(lambda value: utc(value) if value else None)

    @model_validator(mode="after")
    def consistent(self):
        if not self.reason.strip():
            raise ValueError("请说明联系、放弃或暂缓的理由")
        if (self.decision == "send") != bool(self.text.strip()):
            raise ValueError("仅发送决定需要消息正文")
        if (self.decision == "defer") != (self.revisit_at is not None):
            raise ValueError("仅暂缓决定需要下次评估时间")
        return self


class OutreachControl(StrictModel):
    expected_revision: int = Field(ge=1)
    reason: str = Field(min_length=1, max_length=1000)
