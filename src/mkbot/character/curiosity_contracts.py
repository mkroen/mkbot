"""问题是探索意图；收获保留事实、观点和实践的区别。"""

from datetime import datetime
from typing import Literal

from pydantic import Field, field_validator, model_validator

from mkbot.domain.models import StrictModel, utc
from mkbot.memory.contracts import MemoryRef


class CuriositySettings(StrictModel):
    enabled: bool = True
    max_open_questions: int = Field(default=20, ge=1, le=100)
    max_new_daily: int = Field(default=8, ge=1, le=50)
    context_questions: int = Field(default=4, ge=0, le=10)
    context_chars: int = Field(default=4000, ge=500, le=12000)
    default_priority: int = Field(default=-30, ge=-100, le=0)


class QuestionProposal(StrictModel):
    question: str = Field(min_length=1, max_length=1500)
    reason: str = Field(min_length=1, max_length=1500)
    next_step: str = Field(min_length=1, max_length=1500)
    due_at: datetime | None = None
    interest: MemoryRef | None = None
    persona_interest: str = Field(default="", max_length=500)
    source_refs: list[str] = Field(default_factory=list, max_length=8)

    _utc = field_validator("due_at")(lambda value: utc(value) if value else None)

    @field_validator("question", "reason", "next_step")
    @classmethod
    def nonblank(cls, value):
        if not value.strip():
            raise ValueError("问题、起因和下一步不能空白")
        return value.strip()


class ManualQuestion(QuestionProposal):
    request_id: str = Field(min_length=1, max_length=100)
    conversation_id: str | None = Field(default=None, min_length=1, max_length=200)


class CharacterQuestion(QuestionProposal):
    initial_perspective: str | None = Field(
        default=None,
        min_length=1,
        max_length=1500,
        description="待核实的初步判断，可留空。在 source_refs 引用本轮原始资料阅读回执。",
    )

    @field_validator("initial_perspective")
    @classmethod
    def strip_perspective(cls, value):
        if value is not None and not value.strip():
            raise ValueError("初步观点不能为空白")
        return value.strip() if value else value


class QuestionPursuit(StrictModel):
    question_id: str = Field(min_length=1, max_length=100)
    expected_revision: int = Field(ge=1)
    expected_plan_version: int = Field(ge=1)
    next_step: str = Field(min_length=1, max_length=1500)
    due_at: datetime

    _utc = field_validator("due_at")(utc)


class LearningRecord(StrictModel):
    question_id: str = Field(min_length=1, max_length=100)
    expected_revision: int = Field(ge=1)
    kind: Literal["finding", "perspective", "practice", "unresolved"]
    statement: str = Field(min_length=1, max_length=3000)
    source_refs: list[str] = Field(default_factory=list, max_length=10)
    revises_perspective: MemoryRef | None = Field(
        default=None,
        description="新读到的原始资料改变了同一问题的阶段性观点时，填写旧观点的 id 和 revision。",
    )
    resolves_question: bool = False
    next_step: str = Field(default="", max_length=1500)
    due_at: datetime | None = None
    valid_until: datetime | None = None
    delivery_text: str = Field(default="", max_length=6000)

    _utc = field_validator("due_at", "valid_until")(lambda value: utc(value) if value else None)

    @model_validator(mode="after")
    def consistent(self):
        if not self.statement.strip():
            raise ValueError("请说明实际收获或尚未解决的原因")
        if self.kind != "unresolved" and not self.source_refs:
            raise ValueError("收获需要实际读到的资料或成功观察，问题本身不是答案来源")
        if self.revises_perspective and (self.kind == "practice" or not self.source_refs):
            raise ValueError("修正观点时请引用新读到的原始资料，登记新的发现、观点或尚无定论")
        if self.kind == "unresolved" and (self.resolves_question or self.due_at):
            raise ValueError("尚无结论时保留问题并暂停，等待新信息再安排")
        if self.resolves_question and (self.next_step or self.due_at):
            raise ValueError("本问题解决后，后续问题应单独登记")
        if self.due_at and not self.next_step.strip():
            raise ValueError("继续探索需要具体下一步")
        return self


class ManualLearning(StrictModel):
    expected_revision: int = Field(ge=1)
    expected_plan_version: int = Field(ge=1)
    memory: MemoryRef
    reason: str = Field(min_length=1, max_length=1500)
    completion_receipt: str = Field(default="", max_length=2000)


class QuestionControl(StrictModel):
    expected_plan_version: int = Field(ge=1)
    decision: Literal["pause", "drop"]
    reason: str = Field(min_length=1, max_length=1500)
