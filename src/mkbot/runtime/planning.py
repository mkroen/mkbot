"""长期目标保存在活动中；计划只补充进度，不另立一套任务状态。"""

from datetime import datetime
from typing import Literal

from pydantic import Field, field_validator, model_validator

from mkbot.domain.models import StrictModel, utc


class PlanProposal(StrictModel):
    goal: str = Field(min_length=1, max_length=2000)
    next_step: str = Field(min_length=1, max_length=2000)
    due_at: datetime | None = None
    deadline_at: datetime | None = None
    priority: int = Field(default=0, ge=-100, le=100)
    depends_on: list[str] = Field(default_factory=list, max_length=10)
    acceptance_criteria: str = Field(default="", max_length=2000)
    completion_mode: Literal["reported", "evidence", "delivered", "delivered_evidence"] = "reported"

    _utc = field_validator("due_at", "deadline_at")(lambda value: utc(value) if value else None)

    @field_validator("depends_on")
    @classmethod
    def unique_dependencies(cls, value):
        if len(set(value)) != len(value) or any(not x.strip() or len(x) > 200 for x in value):
            raise ValueError("前置目标编号不能为空、重复或过长")
        return value

    @field_validator("goal")
    @classmethod
    def nonblank(cls, value):
        if not value.strip():
            raise ValueError("目标不能为空白")
        return value.strip()

    @model_validator(mode="after")
    def next_action(self):
        if getattr(self, "status", "waiting") == "waiting" and not self.next_step.strip():
            raise ValueError("待继续的目标需要明确下一步")
        return self


class ManualPlan(PlanProposal):
    conversation_id: str | None = Field(default=None, min_length=1, max_length=200)
    beneficiary_id: str | None = Field(default=None, pattern=r"^[^/\s]+/[^\s]+$", max_length=200)
    commitment_note: str = Field(default="", max_length=2000)


class PlanPromise(PlanProposal):
    beneficiary_id: str = Field(pattern=r"^[^/\s]+/[^\s]+$", max_length=200)
    deadline_at: datetime
    acceptance_criteria: str = Field(min_length=1, max_length=2000)
    completion_mode: Literal["delivered", "delivered_evidence"] = "delivered"


class PlanEdit(PlanProposal):
    next_step: str = Field(default="", max_length=2000)
    expected_version: int = Field(ge=1)
    progress: str = Field(default="", max_length=4000)
    status: Literal["waiting", "paused", "completed", "cancelled"] = "waiting"
    beneficiary_id: str | None = Field(default=None, pattern=r"^[^/\s]+/[^\s]+$", max_length=200)
    commitment_note: str = Field(default="", max_length=2000)
    completion_note: str = Field(default="", max_length=2000)
    completion_receipt: str = Field(default="", max_length=2000)

    @model_validator(mode="after")
    def consistent(self):
        if self.status != "waiting" and self.due_at is not None:
            raise ValueError("只有待执行的目标可以设置下次时间")
        return self


class PlanContinue(StrictModel):
    expected_version: int = Field(ge=1)


class PersonalSchedule(StrictModel):
    plan_id: str = Field(min_length=1, max_length=100)
    expected_version: int = Field(ge=1)
    reason: str = Field(min_length=1, max_length=500, description="这次为什么选它")
    resume_from: str | None = Field(
        default=None,
        pattern=r"^tool:[^\s]+$",
        max_length=200,
        description="接回自己暂缓的计划时，填写本轮获得的新观察或产物的 tool: 回执",
    )
    next_step: str | None = Field(
        default=None,
        min_length=1,
        max_length=2000,
        description="自己暂缓的计划缺少下一步或因新依据需要调整时填写",
    )
    finish_idle: bool | None = Field(
        default=None,
        description="排期后结束本轮并保持清醒。接回暂缓计划时默认结束，若还要做别的事填 false",
    )
    compared_plan_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=100,
        description="确实一起考虑过的另一项个人计划。其原安排继续有效。",
    )
    due_at: datetime | None = Field(default=None, description="执行时间。留空则尽早接着做。")

    _utc = field_validator("due_at")(lambda value: utc(value) if value else None)

    @model_validator(mode="after")
    def valid_choice(self):
        if not self.reason.strip() or self.plan_id == self.compared_plan_id:
            raise ValueError("请说明选择理由，比较对象须为另一项计划")
        if self.next_step is not None and not self.next_step.strip():
            raise ValueError("请写明要接着做的事")
        return self


class PlanOutcome(StrictModel):
    decision: Literal["continue", "pause", "completed", "cancelled"]
    result: str = Field(min_length=1, max_length=2000)
    progress: str = Field(min_length=1, max_length=4000)
    next_step: str = Field(default="", max_length=2000)
    due_at: datetime | None = None
    evidence_refs: list[str] = Field(default_factory=list, max_length=10)
    delivery_text: str = Field(default="", max_length=6000)

    _utc = field_validator("due_at")(lambda value: utc(value) if value else None)

    @model_validator(mode="after")
    def consistent(self):
        if not self.result.strip() or not self.progress.strip():
            raise ValueError("请说明本轮实际结果和累计进度")
        if self.decision == "continue":
            if self.due_at is None or not self.next_step.strip():
                raise ValueError("继续目标需要明确的下一步和执行时间")
        elif self.due_at is not None:
            raise ValueError("仅继续目标可以设置执行时间")
        return self
