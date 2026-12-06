"""所有模型用途共用路由、预算、尝试账本和熔断，缓存只在同一活动内复用。"""

import asyncio
import hashlib
import json
import time
from collections.abc import Callable
from datetime import timedelta
from functools import partial
from uuid import uuid4

from mkbot.accounting.budgets import BudgetManager, Charge
from mkbot.domain.errors import (
    AdmissionDenied,
    BudgetExceeded,
    Conflict,
    MkbotError,
    NoProgress,
    NotFound,
)
from mkbot.models.circuits import ModelCircuits
from mkbot.models.contracts import (
    MAX_LOGICAL_BYTES,
    MAX_MESSAGES,
    EmbeddingRequest,
    GatewaySettings,
    Message,
    ModelInputTooLarge,
    ModelOutputTruncated,
    ModelReply,
    ModelRequest,
    ModelUnavailable,
    Prices,
    Provider,
    ProviderError,
    Route,
    ToolDefinition,
    Usage,
    task_role,
)
from mkbot.models.embedding_gateway import EmbeddingGateway
from mkbot.models.gemini_chat import GeminiProvider
from mkbot.models.http_chat import ChatCompletionProvider
from mkbot.models.speech_output import check_transcript, validate_wave
from mkbot.runtime.clock import timestamp
from mkbot.runtime.lifecycle import Lifecycle, audit
from mkbot.storage.config import ConfigStore
from mkbot.storage.database import encode


def logical_request_bytes(role, messages, tools, max_output_tokens, *, speech_voice=None):
    records = []
    for message in messages:
        record = message.model_dump(mode="json", exclude={"audio", "images"})
        if message.images:
            record["images"] = [image.model_dump(exclude_none=True) for image in message.images]
        if message.audio:
            record["audio"] = [clip.model_dump() for clip in message.audio]
        records.append(record)
    return encode(
        {
            "role": role,
            "messages": records,
            "tools": tools,
            "max_output_tokens": max_output_tokens,
            **({"speech_voice": speech_voice} if speech_voice else {}),
        }
    ).encode()


def _route_messages(messages: list[Message], route: Route) -> list[Message]:
    if route.include_reasoning_in_history:
        return messages
    return [
        m.model_copy(update={"reasoning_content": None})
        if m.role == "assistant" and m.reasoning_content is not None
        else m
        for m in messages
    ]


def _route_exceeds_context(
    role: str,
    route_messages: list[Message],
    tool_specs: list[dict],
    max_output_tokens: int,
    route: Route,
    *,
    speech_voice: str | None = None,
) -> bool:
    if route.max_context_tokens is None:
        return False
    available_tokens = max(512, route.max_context_tokens - max_output_tokens)
    byte_cap = int(available_tokens * 2.2)
    size = len(
        logical_request_bytes(
            role, route_messages, tool_specs, max_output_tokens, speech_voice=speech_voice
        )
    )
    return size > byte_cap


class ModelGateway:
    def __init__(self, lifecycle: Lifecycle, config: ConfigStore, budgets: BudgetManager) -> None:
        self.lifecycle, self.db, self.clock = lifecycle, lifecycle.db, lifecycle.clock
        self.config, self.budgets = config, budgets
        self.circuits = ModelCircuits(self.db, self.clock)
        self.notify = None
        self.providers: dict[str, Provider] = {}
        self.context_validator = None
        self.decision_offer = None
        self.image_loader = None
        self.audio_loader = None
        self.input_capture = None
        self.chat_previews = None
        self._lock = asyncio.Lock()
        self.embeddings = EmbeddingGateway(self)
        with self.db.transaction() as tx:
            tx.execute("UPDATE model_calls SET status='unknown' WHERE status='running'")

    def register(self, name: str, provider: Provider) -> None:
        if name in self.providers:
            raise Conflict(f"模型供应商 {name} 已注册")
        self.providers[name] = provider

    def _history(self, activity_id: str, key: str) -> list[dict]:
        return self.db.rows(
            "SELECT * FROM model_calls WHERE activity_id=? AND request_key=? ORDER BY attempt",
            (activity_id, key),
        )

    def root_failures_in(self, tx, activity_id, operation="chat"):
        # 失败事实一直保留。仅同一逻辑请求的后续尝试能取代它的等待时间。
        row = tx.execute(
            "SELECT count(*) FILTER (WHERE m.status='failed') AS failed,"
            "count(*) FILTER (WHERE m.status='unknown') AS unknown,"
            "max(CASE WHEN m.operation=? AND m.status='failed' AND m.retry_at>? "
            "AND NOT EXISTS (SELECT 1 "
            "FROM model_calls n WHERE n.activity_id=m.activity_id AND n.request_key=m.request_key "
            "AND n.attempt>m.attempt) THEN m.retry_at END) AS retry_at "
            "FROM model_calls m JOIN activities a ON a.id=m.activity_id WHERE a.root_id="
            "(SELECT root_id FROM activities WHERE id=?) AND m.status IN ('failed','unknown')",
            (operation, timestamp(self.clock.now()), activity_id),
        ).fetchone()
        return dict(row)

    async def call(
        self,
        activity_id: str,
        key: str,
        role: str,
        messages: list[Message],
        *,
        activity_kind: str | None = None,
        tools: list[ToolDefinition] | None = None,
        max_output_tokens: int = 1024,
        preview_chat: bool = False,
        before_attempt: Callable[[], dict] | None = None,
        plugin_caller: Callable[[], str] | None = None,
        speech_voice: str | None = None,
        validate_source: Callable[[], None] | None = None,
    ) -> ModelReply:
        if not key or len(key) > 200:
            raise ValueError("模型调用需要稳定且有限长度的请求键")
        if plugin_caller:
            # 即使只读已保存的回执，也给工具超时、暂停和交还前台的通知一次运行机会。
            await asyncio.sleep(0)
            plugin_caller()
        messages = [message.model_copy(deep=True) for message in messages]
        tools = [tool.model_copy(deep=True) for tool in tools] if tools else []
        snapshot = self.config.for_activity(activity_id, "models")
        settings = GatewaySettings.model_validate(snapshot["content"])
        if activity_kind:
            role = task_role(snapshot["content"], activity_kind, role)
        endpoints = settings.providers
        routes = settings.roles.get(role)
        if not routes:
            raise NotFound(f"尚未配置模型用途 {role}")
        operation = "speech" if speech_voice else "chat"
        if speech_voice:
            routes = [route for route in routes if route.supports_audio_output]
            if not routes:
                raise NotFound("当前路由没有音频输出能力")
        images = [image for message in messages for image in message.images]
        clips = [clip for message in messages for clip in message.audio]
        if len(clips) > 4:
            raise ValueError("单次模型请求最多包含 4 段录音")
        if len(images) > 4:
            raise ValueError("单次模型请求最多包含 4 张图片")
        if images:
            routes = [route for route in routes if route.supports_images]
            if not routes:
                raise NotFound("当前模型路由未启用图片输入，请在模型配置中设置 supports_images")
            if self.image_loader is None:
                raise NotFound("图片附件服务尚未配置")
        if clips:
            routes = [route for route in routes if route.supports_audio]
            if not routes or self.audio_loader is None:
                raise NotFound("当前模型路由无法接收本次录音输入")
        image_urls = {
            (image.asset_id, image.page): await asyncio.to_thread(
                self.image_loader, activity_id, image
            )
            for image in images
        }
        audio_data = {
            (clip.asset_id, clip.start_ms): await asyncio.to_thread(
                self.audio_loader, activity_id, clip
            )
            for clip in clips
        }
        tool_specs = [t.model_dump(mode="json") for t in tools]
        encoded = logical_request_bytes(
            role, messages, tool_specs, max_output_tokens, speech_voice=speech_voice
        )
        if len(messages) > MAX_MESSAGES or len(encoded) > MAX_LOGICAL_BYTES:
            raise ModelInputTooLarge("单次模型上下文超过本地大小限制")
        if (
            all(route.max_context_tokens is not None for route in routes)
            and not self._history(activity_id, key)
            and all(
                _route_exceeds_context(
                    role,
                    _route_messages(messages, route),
                    tool_specs,
                    max_output_tokens,
                    route,
                    speech_voice=speech_voice,
                )
                for route in routes
            )
        ):
            raise ModelInputTooLarge("单次模型上下文超过当前路由窗口限制")
        fingerprint = hashlib.sha256(encoded).hexdigest()

        def same_request(row):
            if row["fingerprint"] == fingerprint:
                return True
            if not (
                activity_kind
                and row["status"] == "failed"
                and row["role"] != role
                and row["route_revision"] != snapshot["revision"]
            ):
                return False
            # 管理者给已暂停的活动换了任务组。原输入必须逐字一致，尝试次数继续累计。
            previous = logical_request_bytes(
                row["role"], messages, tool_specs, max_output_tokens, speech_voice=speech_voice
            )
            return hashlib.sha256(previous).hexdigest() == row["fingerprint"]

        # 路由与价格属于本次活动，预算、并发和实际端点授权在尝试前检查。
        providers = dict(self.providers)
        for name, endpoint in settings.providers.items():
            provider_cls = (
                GeminiProvider if endpoint.protocol == "google_gemini" else ChatCompletionProvider
            )
            providers[name] = provider_cls(
                endpoint,
                image_loader=lambda image: image_urls[image.asset_id, image.page],
                audio_loader=lambda clip: audio_data[clip.asset_id, clip.start_ms],
            )
        for route in routes:
            if route.provider not in providers:
                raise NotFound(f"尚未注册供应商适配器 {route.provider}")
            if (
                route.stream
                and not speech_voice
                and not callable(getattr(providers[route.provider], "complete_stream", None))
            ):
                raise NotFound(f"供应商适配器 {route.provider} 尚未实现流式协议")
        auth_blocked = set()
        speech_error = None
        output_truncated = False
        for route in routes:
            route_messages = _route_messages(messages, route)
            request = ModelRequest(
                model=route.model,
                messages=route_messages,
                tools=tools or [],
                max_output_tokens=max_output_tokens,
                parameters=route.parameters,
                audio_output_voice=speech_voice,
            )
            async with self._lock:
                if self.context_validator:
                    self.context_validator(activity_id)
                with self.db.transaction() as tx:
                    self.lifecycle.check_admission(tx, activity_id)
                with self.db.read():
                    if validate_source:
                        validate_source()
                    parent_tool_call_id = plugin_caller() if plugin_caller else None
                    history = self._history(activity_id, key)
                    if not all(same_request(row) for row in history):
                        raise Conflict("相同模型请求键不能变更上下文")
                    if history and history[-1]["status"] == "succeeded":
                        if speech_voice:
                            raise Conflict("这次播放的音频已释放，请重新打开朗读")
                        if plugin_caller:
                            self._check_plugin_replay(activity_id, history[-1]["id"])
                        return ModelReply.model_validate_json(history[-1]["response"])
                if any(row["status"] in ("running", "unknown") for row in history):
                    raise ModelUnavailable("相同模型请求仍在执行或结果未知，需先核对")
                live = self.config.get("models")
                settings = GatewaySettings.model_validate(live["content"])
                if endpoints.get(route.provider) != settings.providers.get(route.provider):
                    raise ModelUnavailable("该模型端点或凭据配置已变更，请使用当前路由继续")
                if len(history) >= settings.max_attempts:
                    raise ModelUnavailable("该请求的累计尝试次数已达上限")
                if (
                    history
                    and history[-1]["error_kind"] == "invalid_request"
                    and history[-1]["route_revision"] == snapshot["revision"]
                ):
                    raise ModelUnavailable("请求配置需要修正，暂不自动重试")
                # 一次调度内仍可走备用服务。换请求键、派生子活动或换路由都沿用根活动的退避。
                if route is routes[0]:
                    with self.db.read() as tx:
                        retry_at = self.root_failures_in(tx, activity_id, operation)["retry_at"]
                    if retry_at:
                        raise ModelUnavailable(
                            "尚未到再次调用时间", retry_at=retry_at, wait_for_routes=True
                        )
                circuit = self.circuits.states(
                    [route.provider], snapshot["revision"], settings, operation=operation
                )[route.provider]
                if circuit["status"] == "auth":
                    auth_blocked.add(route.provider)
                if circuit["status"] not in ("ready", "probe"):
                    continue
                active = self.db.rows(
                    "SELECT count(*) AS n FROM model_calls WHERE status='running'"
                )[0]["n"]
                if active >= settings.max_concurrency:
                    raise ModelUnavailable(
                        "模型并发槽已占用",
                        retry_at=timestamp(self.clock.now() + timedelta(seconds=1)),
                    )
                with self.db.read():
                    plugins = before_attempt() if before_attempt else None
                    if parent_tool_call_id:
                        plugins = {"bindings": {}, "methods": {}}
                    elif plugins is None and self.decision_offer and not speech_voice:
                        plugins = self.decision_offer(activity_id, key, request)
                    timeout = settings.timeout_seconds

                    def guard_dispatch(tx):
                        nonlocal timeout
                        if validate_source:
                            validate_source()
                        if plugin_caller:
                            plugin_caller()
                            _, _, remaining = self._plugin_allowance_in(tx, activity_id, key=key)
                            timeout = min(timeout, remaining)

                    attempt_id, work_id, scopes = self._start(
                        activity_id,
                        key,
                        role,
                        fingerprint,
                        route,
                        request,
                        settings,
                        snapshot["revision"],
                        len(history) + 1,
                        plugins,
                        live,
                        probe=circuit["status"] == "probe",
                        dispatch_guard=guard_dispatch if plugin_caller or validate_source else None,
                        parent_tool_call_id=parent_tool_call_id,
                    )
            started = time.monotonic()
            request._on_provider_request_id = partial(self._provider_receipt, attempt_id)
            try:
                async with asyncio.timeout(timeout):
                    provider = providers[route.provider]
                    if route.stream and not speech_voice:
                        if preview_chat and self.chat_previews is not None:
                            self.chat_previews.begin(attempt_id, activity_id)
                        reply = await provider.complete_stream(
                            request,
                            partial(self._stream_update, attempt_id),
                        )
                    else:
                        reply = await provider.complete(request)
                    reply = ModelReply.model_validate(reply)
                    if speech_voice and not reply.audio_wave:
                        raise ProviderError("missing_audio", usage=reply.usage)
                    if speech_voice and route.provider not in settings.providers:
                        check_transcript(reply.text, messages[-1].content, reply.usage)
                        try:
                            audio = validate_wave(reply.audio_wave)
                        except ValueError:
                            raise ProviderError("invalid_response", usage=reply.usage) from None
                        reply = ModelReply(
                            audio_wave=audio,
                            usage=reply.usage,
                            served_model=reply.served_model,
                            finish_reason="stop",
                        )
            except (TimeoutError, asyncio.CancelledError) as exc:
                self._finish(
                    attempt_id,
                    work_id,
                    scopes,
                    route,
                    None,
                    "unknown",
                    "timeout",
                    started,
                    settings,
                )
                if isinstance(exc, asyncio.CancelledError):
                    raise
                raise ModelUnavailable("模型请求超时，用量与结果待核对") from None
            except ProviderError as exc:
                status = "unknown" if exc.kind == "timeout" else "failed"
                self._finish(
                    attempt_id,
                    work_id,
                    scopes,
                    route,
                    exc.usage,
                    status,
                    exc.kind,
                    started,
                    settings,
                    retry_after=exc.retry_after_seconds,
                )
                if exc.kind == "auth":
                    auth_blocked.add(route.provider)
                if speech_voice and exc.kind in (
                    "missing_audio",
                    "speech_mismatch",
                    "invalid_response",
                ):
                    speech_error = {
                        "missing_audio": "模型只返回了文字，没有可播放的音频",
                        "speech_mismatch": "模型返回的语音转录与原回复不符",
                        "invalid_response": "模型未返回完整可播放的 WAV",
                    }[exc.kind]
                    if route is routes[-1] or len(history) + 1 >= settings.max_attempts:
                        raise ModelUnavailable(speech_error) from None
                if speech_voice and exc.kind == "timeout":
                    raise ModelUnavailable("语音模型请求超时，用量与结果待核对") from None
                if exc.kind == "output_truncated":
                    output_truncated = True
                    continue
                if exc.kind in ("invalid_request", "timeout"):
                    raise ModelUnavailable(f"模型调用停止：{exc.kind}") from None
                continue
            except Exception:
                self._finish(
                    attempt_id,
                    work_id,
                    scopes,
                    route,
                    None,
                    "unknown",
                    "adapter_error",
                    started,
                    settings,
                )
                raise ModelUnavailable("适配器未确认结果，需核对该次调用") from None
            else:
                with self.db.read():
                    try:
                        if self.context_validator:
                            self.context_validator(activity_id)
                        if validate_source:
                            validate_source()
                        if plugin_caller:
                            plugin_caller()
                    except MkbotError:
                        self._finish(
                            attempt_id,
                            work_id,
                            scopes,
                            route,
                            reply.usage,
                            "invalidated",
                            "context_invalidated",
                            started,
                            settings,
                        )
                        raise
                    self._finish(
                        attempt_id,
                        work_id,
                        scopes,
                        route,
                        reply.usage,
                        "succeeded",
                        None,
                        started,
                        settings,
                        reply=reply,
                    )
                return reply
            finally:
                request._on_provider_request_id = None
                if route.stream and not speech_voice and self.chat_previews is not None:
                    self.chat_previews.end(attempt_id)
        if speech_error:
            raise ModelUnavailable(speech_error)
        if output_truncated:
            raise ModelOutputTruncated("模型输出达到长度上限被截断，已保留账本")
        history = self._history(activity_id, key)
        if len(history) >= settings.max_attempts:
            raise ModelUnavailable("该请求的累计尝试次数已达上限")
        if {route.provider for route in routes} <= auth_blocked:
            raise ModelUnavailable("可用供应商的凭据需要修正并保存模型配置后再继续")
        now = timestamp(self.clock.now())
        states = self.circuits.states(
            [r.provider for r in routes], snapshot["revision"], settings, operation=operation
        )
        available = self.circuits.admission(states, now)
        delay = history[-1]["retry_at"] if history else None
        if available != now:
            retry_at = max(available, delay or now) if available else None
            raise ModelUnavailable(
                "模型路由正在等待恢复，已保留原请求", retry_at=retry_at, wait_for_routes=True
            )
        retry_at = delay if delay and delay > now else None
        raise ModelUnavailable(
            "可用路由均未完成请求", retry_at=retry_at, wait_for_routes=bool(retry_at)
        )

    def _provider_receipt(self, attempt_id, identifier):
        with self.db.transaction() as tx:
            tx.execute(
                "UPDATE model_calls SET provider_request_id=? WHERE id=? AND status='running' "
                "AND provider_request_id IS NULL AND NOT EXISTS "
                "(SELECT 1 FROM context_invalidations WHERE activity_id=model_calls.activity_id)",
                (identifier, attempt_id),
            )

    def _stream_update(self, attempt_id, text, usage):
        if usage is not None:
            # 总量尾帧可以先于 [DONE] 到达；即使此处停机也能沿原账本核对。
            with self.db.transaction() as tx:
                tx.execute(
                    "UPDATE model_calls SET usage=?,usage_source='adapter' "
                    "WHERE id=? AND status='running' AND usage IS NULL",
                    (usage.model_dump_json(), attempt_id),
                )
        if self.chat_previews is not None:
            self.chat_previews.update(attempt_id, text)

    def _plugin_allowance_in(self, tx, activity_id, *, key=None):
        activity = tx.execute(
            "SELECT a.root_id,a.pause_requested,c.phase FROM activities a "
            "JOIN characters c ON c.id='main' WHERE a.id=?",
            (activity_id,),
        ).fetchone()
        if activity["pause_requested"] or activity["phase"] == "winding_down":
            raise AdmissionDenied("活动正在让出执行机会，暂缓插件的下一次模型调用")
        root = activity["root_id"]
        budgets = self.budgets.roots
        execution = budgets.start_clock_in(tx, root)
        limits = budgets.limits_in(tx, root)
        remaining = budgets.seconds_left_in(tx, root, limits["seconds"])
        if key is not None:
            budgets.charge_step_in(tx, root, f"{activity_id}:{key}", limits["steps"])
        return root, execution, remaining

    def _check_plugin_replay(self, activity_id, receipt):
        with self.db.transaction() as tx:
            root, execution, _ = self._plugin_allowance_in(tx, activity_id)
            limit = execution.max_no_progress
            reads = self.budgets.roots.count_result_in(tx, root, f"model-receipt:{receipt}", limit)
        if reads >= limit:
            raise NoProgress("插件反复读取同一次模型调用的回执，已达到无进展上限")

    def _start(
        self,
        activity_id,
        key,
        role,
        fingerprint,
        route,
        request,
        settings,
        revision,
        attempt,
        plugins=None,
        policy_snapshot=None,
        *,
        probe=False,
        dispatch_guard=None,
        parent_tool_call_id=None,
    ):
        with self.db.transaction() as tx:
            scopes = self.budgets.scopes_in(tx, activity_id, settings, policy_snapshot)
        # UTF-8 字节数加余量是保守预估，不把它冒充供应商 token 用量。
        upper_input = len(request.model_dump_json().encode()) + 1024
        embedding = isinstance(request, EmbeddingRequest)
        operation = "embedding" if embedding else "speech" if request.audio_output_voice else "chat"
        if not embedding:
            upper_input += sum(len(m.images) for m in request.messages) * route.image_input_tokens
            upper_input += sum(len(m.audio) for m in request.messages) * route.audio_input_tokens
        estimate = route.prices.cost(
            Usage(
                input_tokens=upper_input,
                output_tokens=0 if embedding else request.max_output_tokens,
            )
        )
        charges = [Charge(scope, "micro_usd", estimate) for scope in scopes]
        charges.append(Charge(scopes[1], "model_attempts", 1))
        if len(scopes) > 2:
            charges.append(Charge(scopes[2], "model_attempts", 1))
        attempt_id = str(uuid4())
        try:
            with self.db.transaction() as tx:
                if dispatch_guard:
                    dispatch_guard(tx)
                work_id = self.lifecycle.start_work_in(tx, "model", activity_id)
                self.budgets.reserve_in(tx, attempt_id, charges)
                if probe:
                    self.circuits.start_probe_in(
                        tx, route.provider, settings, self.clock.now(), operation=operation
                    )
                tx.execute(
                    "INSERT INTO model_calls(id,activity_id,request_key,fingerprint,role,"
                    "route_revision,provider,model,attempt,work_id,status,prices,"
                    "started_at,operation) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        attempt_id,
                        activity_id,
                        key,
                        fingerprint,
                        role,
                        revision,
                        route.provider,
                        route.model,
                        attempt,
                        work_id,
                        "running",
                        route.prices.model_dump_json(),
                        timestamp(self.clock.now()),
                        operation,
                    ),
                )
                binding = tx.execute(
                    "SELECT persona_revision,models_revision FROM activity_config_versions "
                    "WHERE activity_id=?",
                    (activity_id,),
                ).fetchone()
                audit(
                    tx,
                    "model.started",
                    attempt_id,
                    {
                        "role": role,
                        "circuit_probe": probe,
                        "provider": route.provider,
                        "model": route.model,
                        "attempt": attempt,
                        "route_revision": revision,
                        "activity_config": dict(binding) if binding else None,
                        "stream": operation == "chat" and route.stream,
                        "plugin_offer": plugins,
                        **(
                            {"parent_tool_call_id": parent_tool_call_id}
                            if parent_tool_call_id
                            else {}
                        ),
                    },
                    timestamp(self.clock.now()),
                )
                if self.input_capture and operation == "chat":
                    self.input_capture(tx, attempt_id, activity_id, request)
        except BudgetExceeded as exc:
            self.budgets.roots.record_block(activity_id, exc)
            raise
        return attempt_id, work_id, scopes

    def _finish(
        self,
        attempt_id,
        work_id,
        scopes,
        route: Route,
        usage: Usage | None,
        status,
        error_kind,
        started,
        settings,
        *,
        reply=None,
        retry_after=None,
        on_success=None,
    ):
        now = timestamp(self.clock.now())
        retry_at = None
        if status == "failed" and error_kind not in ("auth", "invalid_request", "output_truncated"):
            delay = max(1, min(retry_after or 10, 3600))
            retry_at = timestamp(self.clock.now() + timedelta(seconds=delay))
        with self.db.transaction() as tx:
            if on_success:
                on_success(tx)
            attempt = tx.execute(
                "SELECT usage,operation FROM model_calls WHERE id=?", (attempt_id,)
            ).fetchone()
            if attempt["usage"]:
                usage = Usage.model_validate_json(attempt["usage"])
            actual = None
            if usage is not None:
                actual = [Charge(scope, "micro_usd", route.prices.cost(usage)) for scope in scopes]
                actual.append(Charge(scopes[1], "model_attempts", 1))
                if len(scopes) > 2:
                    actual.append(Charge(scopes[2], "model_attempts", 1))
            self.budgets.settle_in(tx, attempt_id, actual)
            tx.execute(
                "UPDATE model_calls SET "
                "status=?,error_kind=?,response=?,usage=?,usage_source=?,finished_at=?,"
                "elapsed_ms=?,retry_at=? WHERE id=?",
                (
                    status,
                    error_kind,
                    reply.model_dump_json() if reply else None,
                    usage.model_dump_json() if usage else None,
                    "adapter" if usage is not None else None,
                    now,
                    round((time.monotonic() - started) * 1000),
                    retry_at,
                    attempt_id,
                ),
            )
            self.circuits.finish_in(
                tx,
                route.provider,
                attempt_id,
                status,
                error_kind,
                settings,
                self.clock.now(),
                retry_after,
                operation=attempt["operation"],
            )
            audit(
                tx,
                "model.finished",
                attempt_id,
                {"status": status, "error_kind": error_kind, "usage_known": usage is not None},
                now,
            )
            self.lifecycle.finish_work_in(
                tx,
                work_id,
                "failed" if status == "invalidated" else status,
                detail=error_kind or "",
            )
        if self.notify:
            self.notify()

    def calls(self, limit: int = 100) -> list[dict]:
        rows = self.db.rows(
            "SELECT "
            "id,activity_id,request_key,role,operation,route_revision,provider,model,attempt,status,"
            "error_kind,usage,prices,started_at,finished_at,elapsed_ms,retry_at,provider_request_id,"
            "(SELECT a.kind FROM activities a WHERE a.id=model_calls.activity_id) AS activity_kind,"
            "json_extract(response,'$.served_model') AS served_model,"
            "coalesce((SELECT json_extract(data,'$.stream') FROM audit "
            "WHERE entity_id=model_calls.id AND event_type='model.started'),0) AS stream,"
            "(SELECT min(reserved) FROM reservations WHERE id=model_calls.id "
            "AND metric='micro_usd') AS estimated_micro_usd "
            "FROM model_calls ORDER BY started_at DESC,rowid DESC LIMIT ?",
            (max(1, min(limit, 500)),),
        )
        return [
            row
            | {
                "usage": json.loads(row["usage"]) if row["usage"] else None,
                "prices": json.loads(row["prices"]),
                "calculated_micro_usd": Prices.model_validate_json(row["prices"]).cost(
                    Usage.model_validate_json(row["usage"])
                )
                if row["usage"]
                else None,
            }
            for row in rows
        ]
