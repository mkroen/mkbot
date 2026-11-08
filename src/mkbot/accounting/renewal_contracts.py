"""管理者追加累计额度；不提供给角色的工具目录。"""

from pydantic import Field, model_validator

from mkbot.domain.models import StrictModel
from mkbot.models.contracts import Usage


class RenewalPolicy(StrictModel):
    max_extra_steps: int = Field(default=1000, ge=0, le=100000)
    max_extra_seconds: int = Field(default=36000, ge=0, le=864000)
    max_extra_context_refreshes: int = Field(default=40, ge=0, le=1000)
    max_extra_model_attempts: int = Field(default=200, ge=0, le=10000)
    max_extra_micro_usd: int = Field(default=10_000_000, ge=0, le=1_000_000_000)
    max_extra_plan_runs: int = Field(default=40, ge=0, le=1000)
    max_grants_per_root: int = Field(default=20, ge=0, le=1000)


class AllowanceDelta(StrictModel):
    steps: int = Field(default=0, ge=0, le=1000)
    seconds: int = Field(default=0, ge=0, le=36000)
    context_refreshes: int = Field(default=0, ge=0, le=40)
    model_attempts: int = Field(default=0, ge=0, le=200)
    micro_usd: int = Field(default=0, ge=0, le=10_000_000)
    plan_runs: int = Field(default=0, ge=0, le=100)

    @model_validator(mode="after")
    def positive(self):
        if not any(self.model_dump().values()):
            raise ValueError("至少需要一个非零额度")
        return self


class BudgetGrant(StrictModel):
    expected_revision: int = Field(ge=1)
    request_id: str = Field(min_length=1, max_length=80)
    basis_activity_id: str = Field(min_length=1, max_length=200)
    plan_id: str | None = Field(default=None, min_length=1, max_length=200)
    amounts: AllowanceDelta
    reason: str = Field(min_length=1, max_length=2000)


class BudgetReclaim(StrictModel):
    expected_revision: int = Field(ge=1)
    request_id: str = Field(min_length=1, max_length=80)
    amounts: AllowanceDelta
    reason: str = Field(min_length=1, max_length=2000)


class UsageConfirmation(StrictModel):
    request_id: str = Field(min_length=1, max_length=80)
    usage: Usage
    reason: str = Field(min_length=1, max_length=2000)

    @model_validator(mode="after")
    def bounded_usage(self):
        if max(self.usage.input_tokens, self.usage.output_tokens) > 1_000_000_000:
            raise ValueError("用量超出本地账本支持的单次范围")
        if not self.reason.strip():
            raise ValueError("请填写实际用量的核对依据")
        return self
