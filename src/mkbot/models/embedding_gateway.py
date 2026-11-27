"""可选的向量用途与聊天共用实际调用、费用、并发和供应商熔断账本。"""

import asyncio
import hashlib
import time
from dataclasses import dataclass
from functools import partial

from mkbot.domain.errors import Conflict, MkbotError
from mkbot.models.contracts import (
    EmbeddingRequest,
    EmbeddingRoute,
    Endpoint,
    GatewaySettings,
    ModelReply,
    ModelUnavailable,
    ProviderError,
)
from mkbot.models.embeddings import HTTPEmbeddingProvider
from mkbot.runtime.clock import timestamp
from mkbot.storage.database import encode


def fingerprint(value):
    return hashlib.sha256(encode(value).encode("utf-8")).hexdigest()


class MissingEmbeddingAdapter(ModelUnavailable):
    pass


@dataclass(frozen=True)
class EmbeddingBinding:
    route: EmbeddingRoute
    endpoint: Endpoint | None
    revision: int
    space: str


class EmbeddingGateway:
    def __init__(self, gateway):
        self.gateway = gateway

    def binding(self, activity_id=None):
        config = self.gateway.config
        saved = config.for_activity(activity_id, "models") if activity_id else config.get("models")
        raw = saved["content"].get("embedding")
        if not raw:
            return None
        route = EmbeddingRoute.model_validate(raw)
        definition = saved["content"].get("providers", {}).get(route.provider)
        endpoint = Endpoint.model_validate(definition) if definition else None
        space = fingerprint(
            [
                route.provider,
                endpoint.base_url if endpoint else None,
                route.model,
                route.index_version,
            ]
        )
        return EmbeddingBinding(route, endpoint, saved["revision"], space)

    def current(self, binding):
        live = self.binding()
        return bool(
            binding and live and live.space == binding.space and live.endpoint == binding.endpoint
        )

    def supported(self, binding):
        return bool(
            binding.endpoint
            or callable(getattr(self.gateway.providers.get(binding.route.provider), "embed", None))
        )

    def availability(self, provider, revision, settings):
        g = self.gateway
        state = g.circuits.states([provider], revision, settings, operation="embedding")[provider]
        latest = g.db.rows(
            "SELECT status,error_kind,retry_at FROM model_calls WHERE operation='embedding' "
            "AND provider=? AND route_revision=? ORDER BY rowid DESC LIMIT 1",
            (provider, revision),
        )
        if latest and latest[0]["status"] == "failed":
            last = latest[0]
            if last["error_kind"] == "invalid_request":
                return state | {"status": "configuration", "open_until": None}
            if state["status"] in ("ready", "probe", "cooldown") and last["retry_at"]:
                until = max(state["open_until"] or "", last["retry_at"])
                if until > timestamp(g.clock.now()):
                    return state | {"status": "cooldown", "open_until": until}
        return state

    async def run(
        self,
        activity_id,
        key,
        binding,
        texts,
        *,
        guard,
        store,
        leave_attempt=False,
        retry_receipt=None,
    ):
        g, route = self.gateway, binding.route
        request = EmbeddingRequest(model=route.model, input=texts)
        signature = fingerprint(request.model_dump())
        if not self.supported(binding):
            raise MissingEmbeddingAdapter("向量路由没有可用的适配器")
        provider = (
            HTTPEmbeddingProvider(binding.endpoint)
            if binding.endpoint
            else g.providers.get(route.provider)
        )
        async with g._lock:
            live = g.config.get("models")
            settings = GatewaySettings.model_validate(live["content"])
            timeout = min(route.timeout_seconds, settings.timeout_seconds)

            def before_dispatch(tx):
                nonlocal timeout
                remaining = guard(tx)
                if remaining is not None:
                    timeout = min(timeout, remaining)

            if not self.current(binding):
                raise ModelUnavailable("向量路由已变更")
            history = g._history(activity_id, key)
            if any(row["fingerprint"] != signature for row in history):
                raise Conflict("原向量请求的内容已变化")
            if history:
                last = history[-1]
                if last["status"] == "succeeded":
                    return
                if (
                    last["status"] not in ("failed", "invalidated")
                    or (
                        (
                            last["status"] == "invalidated"
                            or last["error_kind"] in ("timeout", "interrupted")
                        )
                        and last["id"] != retry_receipt
                    )
                    or len(history) >= settings.max_attempts
                ):
                    raise ModelUnavailable("原向量请求已停止重试")
            circuit = self.availability(route.provider, binding.revision, settings)
            if circuit["status"] not in ("ready", "probe"):
                raise ModelUnavailable("向量服务正在等待恢复", retry_at=circuit["open_until"])
            with g.db.transaction() as tx:
                guard(tx)
                if (
                    tx.execute(
                        "SELECT count(*) FROM model_calls WHERE status='running'"
                    ).fetchone()[0]
                    >= settings.max_concurrency
                ):
                    raise ModelUnavailable("模型并发槽已占用", wait_for_routes=True)
                if leave_attempt:
                    for scope in g.budgets.scopes_in(tx, activity_id, settings, live)[1:]:
                        limit = tx.execute(
                            "SELECT limit_value FROM budget_limits WHERE scope=? "
                            "AND metric='model_attempts'",
                            (scope,),
                        ).fetchone()[0]
                        if limit - g.budgets.spent_in(tx, scope, "model_attempts") < 2:
                            raise ModelUnavailable("保留最后一次模型调用给当前活动")
            attempt_id, work_id, scopes = g._start(
                activity_id,
                key,
                "memory_embedding",
                signature,
                route,
                request,
                settings,
                binding.revision,
                len(history) + 1,
                policy_snapshot=live,
                probe=circuit["status"] == "probe",
                dispatch_guard=before_dispatch,
            )
        started = time.monotonic()
        request._on_provider_request_id = partial(g._provider_receipt, attempt_id)
        finish = partial(
            g._finish, attempt_id, work_id, scopes, route, started=started, settings=settings
        )
        try:
            async with asyncio.timeout(timeout):
                result = await provider.embed(request)
        except (TimeoutError, asyncio.CancelledError) as exc:
            finish(None, "failed", "timeout")
            if isinstance(exc, asyncio.CancelledError):
                raise
            raise ModelUnavailable("向量请求超时，用量待核对") from None
        except ProviderError as exc:
            finish(exc.usage, "failed", exc.kind, retry_after=exc.retry_after_seconds)
            raise ModelUnavailable(f"向量服务未返回可用结果（{exc.kind}）") from None
        except Exception:
            finish(None, "failed", "adapter_error")
            raise ModelUnavailable("向量适配器中断") from None
        finally:
            request._on_provider_request_id = None

        def accept(tx):
            if not self.current(binding):
                raise ModelUnavailable("返回时向量路由已变更")
            store(tx, result)

        try:
            finish(
                result.usage,
                "succeeded",
                None,
                on_success=accept,
                reply=ModelReply(usage=result.usage, served_model=result.served_model),
            )
        except MkbotError:
            finish(result.usage, "invalidated", "context_invalidated")
            raise
        except (ValueError, TypeError, OverflowError):
            finish(result.usage, "failed", "invalid_response")
            raise ModelUnavailable("向量空间或返回数据不一致，请核对模型和索引版本") from None
