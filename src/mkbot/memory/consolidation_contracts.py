from datetime import datetime
from typing import Literal

from pydantic import Field, field_validator, model_validator

from mkbot.domain.models import StrictModel, utc
from mkbot.memory.contracts import MemoryKind


class ConsolidationSettings(StrictModel):
    enabled: bool = False
    model_role: str = Field(default="planner", min_length=1, max_length=80)
    minimum_sources: int = Field(default=4, ge=1, le=50)
    quiet_seconds: int = Field(default=60, ge=0, le=3600)
    maximum_wait_seconds: int = Field(default=300, ge=1, le=86400)
    max_batch_sources: int = Field(default=24, ge=1, le=50)
    max_input_chars: int = Field(default=20000, ge=2000, le=60000)
    max_records: int = Field(default=8, ge=1, le=20)
    max_output_tokens: int = Field(default=3072, ge=256, le=8192)
    lookback_days: int = Field(default=7, ge=1, le=90)
    max_jobs_per_day: int = Field(default=8, ge=1, le=100)
    max_job_runs: int = Field(default=3, ge=1, le=6)
    temporary_max_hours: int = Field(default=168, ge=1, le=8760)
    compare_existing: bool = True
    comparison_max_items: int = Field(default=12, ge=0, le=30)
    comparison_max_chars: int = Field(default=6000, ge=0, le=20000)
    auto_deduplicate: bool = True

    @model_validator(mode="after")
    def batch_limits(self):
        if self.minimum_sources > self.max_batch_sources:
            raise ValueError("触发数量不能超过单批来源上限")
        if self.quiet_seconds > self.maximum_wait_seconds:
            raise ValueError("安静等待不能超过最长等待")
        return self


class MemoryComparison(StrictModel):
    memory_id: str = Field(min_length=1, max_length=100)
    revision: int = Field(ge=1)
    relation: Literal["equivalent", "conflict", "update"]
    reason: str = Field(min_length=1, max_length=1000)

    @field_validator("reason")
    @classmethod
    def explanation(cls, value):
        if not value.strip():
            raise ValueError("比较需要具体理由")
        return value.strip()


class ConsolidationCandidate(StrictModel):
    kind: MemoryKind
    subjects: list[str] = Field(min_length=1, max_length=10)
    content: str = Field(min_length=1, max_length=2000)
    tier: Literal["recent", "long"] = "long"
    source_refs: list[str] = Field(min_length=1, max_length=50)
    importance: float = Field(default=0.5, ge=0, le=1)
    valid_until: datetime | None = None
    comparison: MemoryComparison | None = None
    comparisons: list[MemoryComparison] = Field(default_factory=list)

    @property
    def targets(self) -> list[MemoryComparison]:
        return [self.comparison] if self.comparison else self.comparisons

    @field_validator("subjects", "source_refs")
    @classmethod
    def unique_values(cls, values):
        if any(not value.strip() or len(value) > 250 for value in values):
            raise ValueError("人物或来源标识无效")
        return sorted(set(values))

    @field_validator("valid_until")
    @classmethod
    def aware(cls, value):
        return utc(value) if value else None

    @model_validator(mode="after")
    def grounded_state(self):
        ids = [item.memory_id for item in self.targets]
        if (self.comparison and self.comparisons) or len(ids) != len(set(ids)):
            raise ValueError("请在同一比较清单中逐条列出不同的旧记忆")
        if not self.content.strip():
            raise ValueError("记忆内容不能为空")
        if self.kind == "current_state" and self.valid_until is None:
            raise ValueError("临时近况必须注明有效期")
        if "self" in self.subjects and self.kind not in ("experience", "opinion", "inference"):
            raise ValueError("自我整理仅记录有依据的经历、观点或推断，不自动改写稳定人格")
        return self


class ConsolidationResult(StrictModel):
    memories: list[ConsolidationCandidate] = Field(default_factory=list, max_length=20)
    reason: str = Field(default="", max_length=500)


class ConsolidationRequest(StrictModel):
    audience: str = Field(min_length=1, max_length=200)
