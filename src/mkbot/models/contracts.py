"""供应商适配器只完成一次请求；重试与预算归 Gateway 所有。"""

from collections.abc import Callable
from decimal import ROUND_CEILING, Decimal
from typing import Annotated, Any, Literal, Protocol
from urllib.parse import urlsplit

from pydantic import Field, PrivateAttr, field_validator, model_validator

from mkbot.domain.errors import MkbotError
from mkbot.domain.models import StrictModel

MAX_LOGICAL_BYTES = 256_000
MAX_MESSAGES = 200


class ModelInputTooLarge(ValueError):
    pass


class ToolCall(StrictModel):
    id: str = Field(min_length=1, max_length=200)
    name: str = Field(min_length=1, max_length=120)
    arguments: dict[str, Any]


class ImageInput(StrictModel):
    asset_id: str = Field(min_length=1, max_length=80)
    detail: Literal["auto", "low", "high"] = "auto"
    page: int | None = Field(default=None, ge=1)
    frame_ms: int | None = Field(default=None, ge=0, lt=86_400_000)


class AudioInput(StrictModel):
    asset_id: str = Field(min_length=1, max_length=80)
    start_ms: int = Field(default=0, ge=0, lt=2**31)


class Message(StrictModel):
    role: Literal["system", "user", "assistant", "tool"]
    content: str = Field(default="", max_length=200_000)
    tool_call_id: str | None = None
    tool_calls: list[ToolCall] = Field(default_factory=list, max_length=16)
    reasoning_content: str | None = Field(default=None, max_length=200_000)
    images: list[ImageInput] = Field(default_factory=list, max_length=4)
    audio: list[AudioInput] = Field(default_factory=list, max_length=4)

    @model_validator(mode="after")
    def image_role(self):
        if (self.images or self.audio) and self.role != "user":
            raise ValueError("多模态输入必须属于用户资料消息")
        return self


class ToolDefinition(StrictModel):
    name: str = Field(min_length=1, max_length=120)
    description: str = Field(min_length=1, max_length=4000)
    parameters: dict[str, Any]


class ProviderRequest(StrictModel):
    model: str
    _on_provider_request_id: Callable[[str], None] | None = PrivateAttr(default=None)

    def record_provider_request_id(self, value: str | None) -> None:
        """适配器可交回本次请求的供应商编号。回调仅在本地有效，不进入请求或检查点。"""
        if self._on_provider_request_id and isinstance(value, str) and 0 < len(value) <= 200:
            if value.isascii() and all(c.isalnum() or c in "._:/-+" for c in value):
                self._on_provider_request_id(value)


class ModelRequest(ProviderRequest):
    messages: list[Message] = Field(min_length=1, max_length=MAX_MESSAGES)
    tools: list[ToolDefinition] = Field(default_factory=list, max_length=50)
    max_output_tokens: int = Field(default=1024, ge=1, le=32768)
    parameters: dict[str, Any] = Field(default_factory=dict)
    # The provider serializes this separately using its audio output protocol.
    audio_output_voice: str | None = Field(default=None, exclude=True, min_length=1, max_length=80)


class EmbeddingRequest(ProviderRequest):
    input: list[str] = Field(min_length=1, max_length=17)


class Usage(StrictModel):
    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    cached_input_tokens: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def valid_cache(self):
        if self.cached_input_tokens > self.input_tokens:
            raise ValueError("缓存输入不能超过总输入")
        return self


class ModelReply(StrictModel):
    text: str = Field(default="", max_length=200_000)
    tool_calls: list[ToolCall] = Field(default_factory=list, max_length=16)
    usage: Usage | None = None
    served_model: str | None = None
    finish_reason: str | None = None
    reasoning_content: str | None = Field(default=None, max_length=200_000)
    # Audio lives in the playback cache, never in the durable completion or agent checkpoint.
    audio_wave: bytes = Field(default=b"", max_length=8 * 1024 * 1024, exclude=True)


# 空字符串只更新用量，None 撤回这次决定的文本预览（模型开始选择工具）。
StreamUpdate = Callable[[str | None, Usage | None], None]


class Prices(StrictModel):
    """每百万 token 的美元价；结果用整数 micro-USD 存储。本地免费模型默认为 0。"""

    input_usd_per_million: Decimal = Field(default=Decimal(0), ge=0, le=10000)
    output_usd_per_million: Decimal = Field(default=Decimal(0), ge=0, le=10000)
    cached_input_usd_per_million: Decimal | None = Field(default=None, ge=0, le=10000)

    def cost(self, usage: Usage) -> int:
        cached = self.cached_input_usd_per_million
        value = (
            (usage.input_tokens - usage.cached_input_tokens) * self.input_usd_per_million
            + usage.cached_input_tokens
            * (cached if cached is not None else self.input_usd_per_million)
            + usage.output_tokens * self.output_usd_per_million
        )
        return int(value.to_integral_value(rounding=ROUND_CEILING))


class ModelDestination(StrictModel):
    provider: str = Field(min_length=1, max_length=80)
    model: str = Field(min_length=1, max_length=200)
    prices: Prices = Field(default_factory=Prices)


class EmbeddingRoute(ModelDestination):
    index_version: str = Field(default="1", min_length=1, max_length=80)
    batch_size: int = Field(default=8, ge=1, le=16)
    min_similarity: float = Field(default=0.65, ge=0, le=1)
    timeout_seconds: float = Field(default=5, gt=0, le=60)
    background_audiences: list[str] = Field(default_factory=list, max_length=16)
    background_interval_seconds: int = Field(default=300, ge=1, le=86400)

    @field_validator("background_audiences")
    @classmethod
    def concrete_audiences(cls, values):
        if any(not s.strip() or s != s.strip() or s == "*" or len(s) > 200 for s in values):
            raise ValueError("后台索引需要具体的会话 ID 或 @self")
        return list(dict.fromkeys(values))


class Route(ModelDestination):
    parameters: dict[str, Any] = Field(default_factory=dict)
    supports_images: bool = False
    supports_audio: bool = False
    supports_audio_output: bool = False
    stream: bool = False
    image_input_tokens: int = Field(default=8192, ge=1, le=100_000)
    audio_input_tokens: int = Field(default=2048, ge=1, le=100_000)
    max_context_tokens: int | None = Field(default=None, ge=1024, le=2_000_000)
    include_reasoning_in_history: bool = True


class Endpoint(StrictModel):
    base_url: str
    protocol: Literal["openai_chat", "google_gemini"] = "openai_chat"
    api_key_env: str | None = Field(default=None, pattern=r"^[A-Z][A-Z0-9_]{0,99}$")
    token_limit_field: Literal["max_tokens", "max_completion_tokens"] = "max_tokens"
    proxy_url: str | None = None
    use_system_proxy: bool = False

    @field_validator("api_key_env", "proxy_url", mode="before")
    @classmethod
    def empty_as_none(cls, value):
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("base_url")
    @classmethod
    def safe_endpoint(cls, value: str) -> str:
        url = urlsplit(value)
        if (
            url.scheme not in ("http", "https")
            or not url.hostname
            or url.username
            or url.password
            or url.query
            or url.fragment
        ):
            raise ValueError("模型地址须为 http(s) 基础地址，不含凭据、查询参数或片段")
        return value.rstrip("/")

    @field_validator("proxy_url")
    @classmethod
    def safe_proxy(cls, value: str | None) -> str | None:
        if value is None:
            return None
        url = urlsplit(value)
        if url.scheme not in ("http", "https", "socks5", "socks5h") or not url.hostname:
            raise ValueError("代理地址须为 http(s):// 或 socks5:// 格式")
        return value.rstrip("/")


TaskPurpose = Literal[
    "chat", "idle", "plan", "outreach", "memory", "perception", "vision", "hearing", "speech"
]


def task_role(config: dict, kind: str, default: str = "planner") -> str:
    """Resolve the task in the activity's model revision, including legacy defaults."""
    purpose = {"plan_step": "plan", "memory_consolidation": "memory"}.get(kind, kind)
    return config.get("task_roles", {}).get(
        purpose, "perception" if kind == "perception" else default
    )


class GatewaySettings(StrictModel):
    providers: dict[str, Endpoint] = Field(default_factory=dict)
    roles: dict[str, list[Route]] = Field(default_factory=dict)
    task_roles: dict[TaskPurpose, Annotated[str, Field(min_length=1, max_length=80)]] = Field(
        default_factory=dict
    )
    embedding: EmbeddingRoute | None = None
    local_media_fallback: bool = True
    playback_plugin: str | None = Field(default="reader", pattern=r"^[a-z][a-z0-9_]{1,39}$")
    speech_voice: str = Field(default="alloy", pattern=r"^[a-zA-Z0-9_-]{1,80}$")
    max_attempts: int = Field(default=3, ge=1, le=6)
    timeout_seconds: float = Field(default=180, gt=0, le=600)
    max_concurrency: int = Field(default=1, ge=1, le=16)
    daily_limit_micro_usd: int = Field(default=1_000_000, ge=0)
    autonomous_daily_limit_micro_usd: int = Field(default=200_000, ge=0)
    autonomous_daily_call_limit: int = Field(default=100, ge=0, le=10000)
    maintenance_daily_limit_micro_usd: int = Field(default=100_000, ge=0)
    maintenance_daily_call_limit: int = Field(default=20, ge=0, le=10000)
    root_limit_micro_usd: int = Field(default=100_000, ge=0)
    root_call_limit: int = Field(default=12, ge=1, le=100)
    circuit_threshold: int = Field(default=3, ge=1, le=20)
    circuit_cooldown_seconds: int = Field(default=60, ge=1, le=3600)
    circuit_probe_limit: int = Field(default=8, ge=1, le=100)

    @model_validator(mode="after")
    def bounded_routes(self):
        if any(not routes or len(routes) > 6 for routes in self.roles.values()):
            raise ValueError("每种模型角色需要 1 至 6 条路由")
        for purpose, role in self.task_roles.items():
            if role not in self.roles:
                raise ValueError(f"任务 {purpose} 指定的路由组 {role} 尚未配置")
            if purpose == "vision" and not any(r.supports_images for r in self.roles[role]):
                raise ValueError("看图与扫描页需要一条声明了图片输入能力的路由")
            if purpose == "hearing" and not any(r.supports_audio for r in self.roles[role]):
                raise ValueError("听音与录音转写需要一条声明了音频输入能力的路由")
            if purpose == "speech" and not any(r.supports_audio_output for r in self.roles[role]):
                raise ValueError("网页语音需要一条声明了音频输出能力的路由")
        return self


class ProviderError(Exception):
    def __init__(
        self,
        kind: Literal[
            "rate_limit",
            "quota",
            "unavailable",
            "timeout",
            "auth",
            "invalid_request",
            "invalid_response",
            "output_truncated",
            "missing_audio",
            "speech_mismatch",
            "stream_interrupted",
        ],
        *,
        usage: Usage | None = None,
        retry_after_seconds: int | None = None,
    ) -> None:
        # 供应商返回正文可能包含密钥或私聊内容，不直接写入日志。
        super().__init__(kind)
        self.kind, self.usage, self.retry_after_seconds = kind, usage, retry_after_seconds


class ModelUnavailable(MkbotError):
    def __init__(
        self, reason: str, *, retry_at: str | None = None, wait_for_routes: bool = False
    ) -> None:
        super().__init__(reason)
        self.retry_at = retry_at
        self.wait_for_routes = wait_for_routes


class ModelOutputTruncated(ModelUnavailable):
    """模型因达到输出长度上限被截断；属于上下文或输出上限问题，不应熔断供应商。"""


class Provider(Protocol):
    async def complete(self, request: ModelRequest) -> ModelReply:
        """只发送一次请求，不做 SDK 隐式重试。"""
        ...
