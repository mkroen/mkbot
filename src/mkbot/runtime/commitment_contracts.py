"""交付反馈由接收者或有依据的管理员登记，角色不能替对方确认。"""

from datetime import datetime
from typing import Literal

from pydantic import Field, field_validator, model_validator

from mkbot.domain.models import StrictModel, utc


class CommitmentFeedback(StrictModel):
    expected_terms_revision: int = Field(ge=1)
    expected_feedback_revision: int = Field(ge=0)
    request_id: str = Field(min_length=1, max_length=100)
    kind: Literal["received", "satisfied", "needs_changes"]
    note: str = Field(default="", max_length=2000)

    @model_validator(mode="after")
    def meaningful(self):
        self.note = self.note.strip()
        if not self.request_id.strip() or (self.kind == "needs_changes" and not self.note):
            raise ValueError("需要稳定的请求编号；请求修改时请说明具体内容")
        return self


class CommitmentFollowup(StrictModel):
    feedback_id: str = Field(min_length=1, max_length=100)
    expected_feedback_revision: int = Field(ge=1)
    goal: str = Field(min_length=1, max_length=2000)
    next_step: str = Field(min_length=1, max_length=2000)
    acceptance_criteria: str = Field(min_length=1, max_length=2000)
    due_at: datetime | None = None

    _utc = field_validator("due_at")(lambda value: utc(value) if value else None)

    @field_validator("goal", "next_step", "acceptance_criteria")
    @classmethod
    def nonblank(cls, value):
        if not value.strip():
            raise ValueError("修改目标、下一步和交付标准不能为空白")
        return value.strip()


class ManualCommitmentFollowup(CommitmentFollowup):
    request_id: str = Field(min_length=1, max_length=100)
