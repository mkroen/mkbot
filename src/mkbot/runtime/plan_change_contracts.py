"""承诺变更的提议、明确回应和管理入口。"""

from datetime import datetime
from typing import Literal

from pydantic import Field, field_validator, model_validator

from mkbot.domain.models import StrictModel, utc


class PlanChangeProposal(StrictModel):
    plan_id: str = Field(min_length=1, max_length=200)
    expected_version: int = Field(ge=1)
    kind: Literal["reschedule", "cancel"]
    reason: str = Field(min_length=1, max_length=2000)
    goal: str | None = Field(default=None, min_length=1, max_length=2000)
    acceptance_criteria: str | None = Field(default=None, min_length=1, max_length=2000)
    deadline_at: datetime | None = None
    next_step: str = Field(default="", max_length=2000)
    due_at: datetime | None = None
    expires_at: datetime | None = None

    _utc = field_validator("deadline_at", "due_at", "expires_at")(
        lambda value: utc(value) if value else None
    )

    @model_validator(mode="after")
    def consistent(self):
        if not self.reason.strip():
            raise ValueError("请说明变更原因")
        if self.kind == "reschedule":
            if not self.deadline_at or not self.next_step.strip():
                raise ValueError("改约需要新的截止时间和下一步")
            if self.goal is not None and not self.goal.strip():
                raise ValueError("新目标不能为空白")
            if self.acceptance_criteria is not None and not self.acceptance_criteria.strip():
                raise ValueError("新标准不能为空白")
        elif any(
            (
                self.goal,
                self.acceptance_criteria,
                self.deadline_at,
                self.next_step,
                self.due_at,
                self.expires_at,
            )
        ):
            raise ValueError("取消告知不接受新的目标、标准或时间")
        return self


class ManualPlanChange(PlanChangeProposal):
    request_id: str = Field(min_length=1, max_length=80)


class PlanChangeResponse(StrictModel):
    expected_revision: int = Field(ge=1)
    decision: Literal["accept", "reject"]
    note: str = Field(default="", max_length=2000)


class PlanChangeWithdrawal(StrictModel):
    expected_revision: int = Field(ge=1)
    reason: str = Field(min_length=1, max_length=2000)
