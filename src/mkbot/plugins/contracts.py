"""插件提供能力描述、专业提示词与类型化入口，主会话自行决定何时使用。"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Any, Literal

from packaging.specifiers import InvalidSpecifier, SpecifierSet
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from mkbot.domain.errors import MkbotError
from mkbot.domain.models import StrictModel, utc


class DynamicArgs(BaseModel):
    """用于 MCP 等由外部 JSON Schema 描述参数的动态工具。"""

    model_config = ConfigDict(extra="allow")


PluginId = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{1,39}$")]


class Manifest(StrictModel):
    id: PluginId
    name: str = Field(min_length=1, max_length=80)
    version: str = Field(min_length=1, max_length=40)
    description: str = Field(min_length=1, max_length=3000)
    instructions: str = Field(default="", max_length=12000)
    when_to_use: str = Field(default="", max_length=500)
    audience: str = Field(default="*", min_length=1, max_length=200)
    source_note: str = Field(default="", max_length=300)
    requires: dict[PluginId, Annotated[str, Field(max_length=120)]] = Field(
        default_factory=dict, max_length=40
    )

    @field_validator("requires")
    @classmethod
    def valid_requirements(cls, value):
        for spec in value.values():
            try:
                SpecifierSet(spec)
            except InvalidSpecifier as exc:
                raise ValueError("依赖版本应使用 PEP 440 约束，空字符串接受任意版本") from exc
        return value


class PluginSwitch(StrictModel):
    enabled: bool
    expected_revision: int = Field(ge=1)


class MethodDefinition(Manifest):
    instructions: str = Field(min_length=1, max_length=12000)
    when_to_use: str = Field(min_length=1, max_length=500)
    audience: str = Field(default="@self", min_length=1, max_length=200)
    source_note: str = Field(default="管理者编写", min_length=1, max_length=300)

    @field_validator(
        "name", "version", "description", "when_to_use", "audience", "source_note", mode="before"
    )
    @classmethod
    def trim_card(cls, value):
        return value.strip() if isinstance(value, str) else value

    @field_validator("instructions")
    @classmethod
    def nonempty_method(cls, value):
        if not value.strip():
            raise ValueError("方法正文不能为空")
        return value


class MethodSave(StrictModel):
    expected_revision: int = Field(ge=0)
    method: MethodDefinition


class ToolResult(StrictModel):
    ok: bool = True
    data: dict[str, Any] = Field(default_factory=dict)
    error: str | None = Field(default=None, max_length=2000)


JobId = Annotated[str, Field(min_length=1, max_length=200, pattern=r"^\S+$")]
JobCost = Annotated[int, Field(ge=0, le=2**53 - 1, strict=True)]


class AcceptedJob(StrictModel):
    remote_id: JobId
    poll_after_seconds: int = Field(default=30, ge=1, le=86400)


class DeferralRequest(StrictModel):
    until: datetime

    _utc = field_validator("until")(utc)


class DeferredJob(StrictModel):
    """服务确认原单已暂停，到期后由服务沿原单继续。"""

    remote_id: JobId
    request_key: JobId
    outcome: Literal["deferred"]
    deferred_until: datetime

    _utc = field_validator("deferred_until")(utc)


class JobReceipt(StrictModel):
    remote_id: JobId
    outcome: Literal["succeeded", "failed", "cancelled"]
    result: ToolResult
    cost_micro_usd: JobCost | None = None

    @model_validator(mode="after")
    def verified_outcome(self):
        if self.result.ok != (self.outcome == "succeeded"):
            raise ValueError("回执状态与实际工具结果不一致")
        if len(self.result.model_dump_json().encode()) > 64_000:
            raise ValueError("工具回执超过大小限制")
        return self


@dataclass(frozen=True, slots=True)
class JobQuery:
    activity_id: str
    root_id: str
    invocation_key: str
    remote_id: str


@dataclass(frozen=True, slots=True)
class JobCancellation(JobQuery):
    request_key: str


@dataclass(frozen=True, slots=True)
class JobDeferral(JobQuery):
    request_key: str
    until: datetime


@dataclass(frozen=True, slots=True)
class RemoteJob:
    poll: Callable[[JobQuery], Awaitable[AcceptedJob | DeferredJob | JobReceipt]] | None = None
    reserve_micro_usd: int = 0
    cancel: Callable[[JobCancellation], Awaitable[AcceptedJob | JobReceipt]] | None = None
    service_scope: str | None = None
    defer: Callable[[JobDeferral], Awaitable[AcceptedJob | DeferredJob | JobReceipt]] | None = None


class JobPending(MkbotError):
    """远端已受理，此处让出前台，原工具步骤等待真实回执。"""


class ToolOutcomeUnknown(MkbotError):
    pass


class PluginOfferChanged(MkbotError):
    """实际发出模型尝试前，同一次决定的工具或方法已经变化。"""


class ToolRejected(Exception):
    """插件已确认此次操作没有外部副作用时使用。"""


@dataclass(frozen=True, slots=True)
class Tool:
    name: str
    description: str
    arguments: type[BaseModel]
    handler: Callable[[Any, Any], Awaitable[ToolResult | AcceptedJob | JobReceipt]]
    effect: Literal["read_only", "local", "external"] = "read_only"
    timeout_seconds: float = 30
    evidence_kind: Literal["none", "observation", "artifact"] = "none"
    remote_job: RemoteJob | None = None
    raw_schema: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class Plugin:
    manifest: Manifest
    tools: tuple[Tool, ...]
    on_demand: bool = False
    # 网页对已送达文字的本地朗读，返回一个 WAV 片段。
    read_aloud: Callable[[str], bytes] | None = None
