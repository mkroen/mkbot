"""管理入口仅调用核心服务，不复制状态转换或任务调度逻辑。"""

import asyncio
import os
import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import quote

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.staticfiles import StaticFiles
from pydantic import Field, TypeAdapter

from mkbot import __version__
from mkbot.accounting.renewal_contracts import (
    BudgetGrant,
    BudgetReclaim,
    RenewalPolicy,
    UsageConfirmation,
)
from mkbot.accounting.statistics import overview
from mkbot.api.backups import create_backup_router
from mkbot.api.browser import create_browser_router
from mkbot.api.channels import create_channel_router
from mkbot.api.chat import create_chat_router, uploaded_bytes
from mkbot.api.live import create_live_router
from mkbot.browser.policy import BrowserSettings
from mkbot.channels.adapters import installed_adapters
from mkbot.channels.routes import known_route
from mkbot.character.affect import AffectAdjustment, AffectSettings
from mkbot.character.body import AwakeOverride, BodyAdjustment
from mkbot.character.curiosity_contracts import (
    CuriositySettings,
    ManualLearning,
    ManualQuestion,
    QuestionControl,
)
from mkbot.character.journal import JournalResolve, JournalWrite, NoteKind, NoteStatus
from mkbot.character.relationships import RelationshipEdit, RelationshipSettings
from mkbot.character.rhythm import BodySettings
from mkbot.character.self_context import SelfContextQuery, SelfContextSettings
from mkbot.domain.errors import AdmissionDenied, Conflict, MkbotError, NotFound
from mkbot.domain.models import (
    ActivityRequest,
    InboundEvent,
    ReviewDecision,
    SleepRequest,
    StrictModel,
)
from mkbot.memory.consolidation_contracts import ConsolidationRequest, ConsolidationSettings
from mkbot.memory.contracts import ManualMemory, MemoryEdit, MemorySettings
from mkbot.memory.review import (
    ReviewCurrentComparison,
    ReviewReopen,
    ReviewRequest,
    ReviewResolution,
)
from mkbot.models.contracts import GatewaySettings
from mkbot.plugins.contracts import (
    DeferralRequest,
    DeferredJob,
    JobReceipt,
    MethodSave,
    PluginSwitch,
)
from mkbot.plugins.mcp import McpSettings
from mkbot.runtime.agent import ExecutionSettings
from mkbot.runtime.clock import Clock
from mkbot.runtime.commitment_contracts import CommitmentFeedback, ManualCommitmentFollowup
from mkbot.runtime.diagnostic_contracts import DiagnosticSettings
from mkbot.runtime.inbox_handling import message_handling
from mkbot.runtime.kernel import Kernel
from mkbot.runtime.outreach_contracts import (
    ContactPolicy,
    ManualOutreach,
    OutreachControl,
    OutreachSettings,
)
from mkbot.runtime.plan_change_contracts import (
    ManualPlanChange,
    PlanChangeResponse,
    PlanChangeWithdrawal,
)
from mkbot.runtime.planning import ManualPlan, PlanContinue, PlanEdit
from mkbot.runtime.recovery import WorkResolution
from mkbot.runtime.scheduling import SchedulerSettings


class ConfigUpdate(StrictModel):
    expected_revision: int = Field(ge=0)
    content: dict[str, Any]


class RestoreRevision(StrictModel):
    revision: int = Field(ge=1)
    expected_revision: int = Field(ge=1)


class CircuitAllowance(StrictModel):
    provider: str = Field(min_length=1, max_length=80)
    operation: Literal["chat", "embedding", "speech"] = "chat"
    incident: str = Field(min_length=1, max_length=64)
    probes: int = Field(ge=0, le=2**63 - 1)
    revision: int = Field(ge=1)


def validate_config(name, content, adapter_types=None):
    models = {
        "models": GatewaySettings,
        "execution": ExecutionSettings,
        "renewal": RenewalPolicy,
        "memory": MemorySettings,
        "scheduler": SchedulerSettings,
        "relationships": RelationshipSettings,
        "curiosity": CuriositySettings,
        "outreach": OutreachSettings,
        "consolidation": ConsolidationSettings,
        "self_context": SelfContextSettings,
        "body": BodySettings,
        "affect": AffectSettings,
        "diagnostics": DiagnosticSettings,
        "browser": BrowserSettings,
        "mcp": McpSettings,
    }
    if name not in models:
        for adapter in installed_adapters() if adapter_types is None else adapter_types:
            if adapter.config_key == name:
                return adapter.settings_type.model_validate(content).model_dump(mode="json")
    model = models.get(name)
    return model.model_validate(content).model_dump(mode="json") if model else content


class ActivityTransition(StrictModel):
    status: Literal["paused", "waiting", "completed", "cancelled", "failed"]


class CheckpointUpdate(StrictModel):
    expected_version: int = Field(ge=1)
    data: dict[str, Any]


class DeliveryResolution(StrictModel):
    status: Literal["sent", "failed"]
    receipt: dict | None = None
    detail: str = Field(min_length=1, max_length=1000)


class BudgetLimit(StrictModel):
    scope: str = Field(min_length=1, max_length=120)
    metric: str = Field(min_length=1, max_length=80)
    limit: int = Field(ge=0)


class MemoryQuery(StrictModel):
    audience: str = Field(min_length=1, max_length=200)
    query: str = Field(default="", max_length=1000)
    subjects: list[str] | None = Field(default=None, max_length=20)


class ProfileQuery(StrictModel):
    subject: str = Field(min_length=1, max_length=250)
    audience: str = Field(min_length=1, max_length=200)


class SourceForget(StrictModel):
    expected_impact: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class MemoryForget(SourceForget):
    expected_revision: int = Field(ge=1)


def create_app(
    data_dir: Path,
    token: str,
    *,
    clock: Clock | None = None,
    channel_adapters=None,
    admin_password: str | None = None,
    watch_password: str | None = None,
    auth_disabled: bool | None = None,
) -> FastAPI:
    adapters = tuple(installed_adapters() if channel_adapters is None else channel_adapters)
    resolved_auth_disabled = (
        bool(auth_disabled)
        if auth_disabled is not None
        else (os.environ.get("MKBOT_DISABLE_AUTH") or "").strip().lower()
        in ("1", "true", "yes", "on")
    )
    resolved_admin_password = (
        admin_password
        if admin_password is not None
        else (os.environ.get("MKBOT_ADMIN_PASSWORD") or "").strip() or None
    )
    resolved_watch_password = (
        watch_password
        if watch_password is not None
        else (os.environ.get("MKBOT_WATCH_PASSWORD") or "").strip() or resolved_admin_password
    )

    def validate(name, content):
        return validate_config(name, content, adapters)

    if len(token) < 16:
        raise ValueError("管理令牌至少需要 16 个字符")
    memory_replay_lock = asyncio.Lock()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        kernel = Kernel(data_dir, clock, channel_adapters=adapters)
        app.state.kernel = kernel
        await kernel.mcp.sync_enabled()
        timer = asyncio.create_task(kernel.run_timers(), name="mkbot-clock")
        try:
            yield
        finally:
            kernel.stop()
            try:
                await timer
            finally:
                await asyncio.to_thread(kernel.close)

    app = FastAPI(title="mkbot", version=__version__, lifespan=lifespan)
    bearer = HTTPBearer(auto_error=False)

    async def authorize(
        credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    ) -> None:
        if resolved_auth_disabled:
            return None
        if credentials is None:
            raise HTTPException(401, "密码或管理令牌无效", headers={"WWW-Authenticate": "Bearer"})
        supplied = credentials.credentials
        ok = secrets.compare_digest(supplied, token)
        if not ok and resolved_admin_password:
            ok = secrets.compare_digest(supplied, resolved_admin_password)
        if not ok:
            raise HTTPException(401, "密码或管理令牌无效", headers={"WWW-Authenticate": "Bearer"})

    async def kernel(request: Request, _: Annotated[None, Depends(authorize)]) -> Kernel:
        return request.app.state.kernel

    async def authorize_watch(
        credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    ) -> None:
        if resolved_auth_disabled:
            return None
        if credentials is None:
            raise HTTPException(401, "密码或令牌无效", headers={"WWW-Authenticate": "Bearer"})
        supplied = credentials.credentials
        ok = secrets.compare_digest(supplied, token)
        if not ok and resolved_admin_password:
            ok = secrets.compare_digest(supplied, resolved_admin_password)
        if not ok and resolved_watch_password:
            ok = secrets.compare_digest(supplied, resolved_watch_password)
        if not ok:
            raise HTTPException(401, "密码或令牌无效", headers={"WWW-Authenticate": "Bearer"})

    async def watch_kernel(
        request: Request, _: Annotated[None, Depends(authorize_watch)]
    ) -> Kernel:
        return request.app.state.kernel

    # 保持即时求值，FastAPI 的局部依赖类型不使用 postponed annotations。
    KernelDependency = Annotated[Kernel, Depends(kernel)]
    app.include_router(create_chat_router(kernel))
    app.include_router(create_channel_router(kernel, adapters))
    app.include_router(create_browser_router(kernel, preview_dependency=watch_kernel))
    app.include_router(create_backup_router(kernel))
    app.include_router(create_live_router(watch_kernel))

    job_receipt = TypeAdapter(JobReceipt | DeferredJob)

    @app.post("/callbacks/plugin-jobs/{call_id}")
    async def remote_receipt(
        call_id: str,
        request: Request,
        credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    ):
        jobs = request.app.state.kernel.remote_jobs
        if credentials is None or not jobs.authorized(call_id, credentials.credentials):
            raise HTTPException(401, "原作业回调凭据无效")
        data = bytearray()
        async for chunk in request.stream():
            if len(data) + len(chunk) > 80_000:
                raise HTTPException(413, "远端回执超过大小限制")
            data.extend(chunk)
        try:
            receipt = job_receipt.validate_json(bytes(data))
        except ValueError:
            raise HTTPException(422, "请提供原订单的最终回执或带申请编号的延期确认") from None
        return jobs.receive(call_id, receipt)

    @app.exception_handler(MkbotError)
    async def domain_error(_: Request, exc: MkbotError):
        code = 404 if isinstance(exc, NotFound) else 409
        if isinstance(exc, AdmissionDenied):
            code = 423
        return JSONResponse({"detail": str(exc), "error": type(exc).__name__}, status_code=code)

    @app.exception_handler(ValueError)
    async def invalid_value(_: Request, exc: ValueError):
        return JSONResponse({"detail": str(exc)}, status_code=422)

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; "
            "img-src 'self' data: blob:; media-src 'self' blob:; "
            "frame-ancestors 'none'; base-uri 'self'; form-action "
            "'self'"
        )
        return response

    @app.get("/healthz")
    def health():
        return {
            "status": "ok",
            "version": __version__,
            "auth_required": not resolved_auth_disabled,
        }

    @app.get("/api/status")
    def status(k: KernelDependency):
        restored = k.db.rows(
            "SELECT json_extract(data,'$.point') AS point,json_extract(data,'$.mode') AS mode,"
            "json_extract(data,'$.saved_at') AS saved_at FROM audit WHERE entity_id='main' "
            "AND event_type='backup.restored' ORDER BY seq DESC LIMIT 1"
        )
        return k.lifecycle.state() | {
            "app_version": __version__,
            "restored_from": restored[0] if restored else None,
            "inbox_counts": k.db.rows("SELECT status,count(*) AS count FROM inbox GROUP BY status"),
            "activity_counts": k.db.rows(
                "SELECT status,count(*) AS count FROM activities GROUP BY status"
            ),
        }

    @app.get("/api/scheduler")
    def scheduler(k: KernelDependency):
        return k.scheduler.state()

    @app.get("/api/scheduler/idle-opportunities")
    def idle_opportunities(
        k: KernelDependency,
        before: int | None = Query(default=None, ge=1),
        limit: int = Query(default=6, ge=1, le=40),
    ):
        return k.idle_opportunities.list(before=before, limit=limit)

    @app.post("/api/model-circuits/allow-one")
    def allow_model_probe(request: CircuitAllowance, k: KernelDependency):
        with k.db.read():
            config = k.config.get("models")
            if config["revision"] != request.revision:
                raise Conflict("模型配置已变更，请刷新后核对")
            settings = GatewaySettings.model_validate(config["content"])
            configured = {r.provider for routes in settings.roles.values() for r in routes}
            if request.operation == "embedding":
                configured = {settings.embedding.provider} if settings.embedding else set()
            elif request.operation == "speech":
                configured = {
                    r.provider
                    for r in settings.roles.get(settings.task_roles.get("speech"), [])
                    if r.supports_audio_output
                }
            if request.provider not in configured:
                raise NotFound("供应商已移出当前路由")
            state = k.models.circuits.states(
                [request.provider], request.revision, settings, operation=request.operation
            )[request.provider]
            if state["status"] == "auth":
                raise Conflict("请先修正供应商凭据并保存模型配置")
            k.models.circuits.allow_one(
                request.provider,
                request.incident,
                request.probes,
                settings,
                operation=request.operation,
            )
        k.notify()
        return k.scheduler.state()["model_availability"]

    @app.get("/api/statistics")
    def statistics(k: KernelDependency, hours: int = Query(default=24)):
        if hours not in (24, 168, 720):
            raise ValueError("统计范围支持 24 小时、7 天或 30 天")
        return overview(k.db, k.clock, hours)

    @app.post("/api/scheduler/{activity_id}/resume")
    def resume_scheduled_activity(
        activity_id: str, k: KernelDependency, models_revision: int | None = Query(None, ge=1)
    ):
        return k.scheduler.resume(activity_id, models_revision=models_revision)

    @app.post("/api/memory-index/{activity_id}/resume")
    def resume_memory_index(
        activity_id: str, k: KernelDependency, expected_version: int = Query(ge=1)
    ):
        return k.memory_index.resume(activity_id, expected_version)

    @app.get("/api/inbox")
    def inbox(k: KernelDependency):
        return k.inbox.list()

    @app.get("/api/inbox/page")
    def inbox_page(
        k: KernelDependency,
        status: Literal["auto", "all", "pending", "deferred", "reviewed", "ignored"] = "auto",
        query: str = Query("", max_length=200),
        offset: int = Query(0, ge=0),
        limit: int = Query(25, ge=1, le=100),
        anchor: str | None = Query(None, min_length=1, max_length=128),
    ):
        return k.inbox.page(status, query, offset, limit, anchor=anchor)

    @app.post("/api/inbox", status_code=201)
    def receive(event: InboundEvent, k: KernelDependency):
        result = k.inbox.receive(event)
        k.notify()
        return result

    @app.get("/api/inbox/{event_id}/handling")
    def inbox_handling(
        event_id: str,
        response: Response,
        k: KernelDependency,
        memory_offset: int = Query(0, ge=0),
        memory_limit: int = Query(5, ge=1, le=30),
    ):
        response.headers["Cache-Control"] = "private, no-store"
        return message_handling(k, event_id, memory_offset, memory_limit)

    @app.get("/api/inbox/{event_id}/attachments/{asset_id}")
    def inbox_attachment(event_id: str, asset_id: str, k: KernelDependency):
        name, mime, data = k.assets.inbox_original(event_id, asset_id)
        return Response(
            data,
            media_type=mime,
            headers={"Content-Disposition": "attachment; filename*=UTF-8''" + quote(name)},
        )

    @app.post("/api/inbox/review")
    def review(decision: ReviewDecision, k: KernelDependency):
        k.inbox.resolve(decision)
        k.notify()
        return {"ok": True}

    @app.post("/api/inbox/{event_id}/forget")
    def forget_incoming(event_id: str, k: KernelDependency):
        return k.scheduler.replies.forget_event(event_id)

    @app.get("/api/inbox/{event_id}/memories")
    def incoming_memories(
        event_id: str,
        k: KernelDependency,
        offset: int = Query(0, ge=0),
        limit: int = Query(10, ge=1, le=50),
    ):
        return k.scheduler.replies.event_memories(event_id, offset, limit)

    @app.post("/api/lifecycle/sleep")
    def sleep(request: SleepRequest, k: KernelDependency):
        result = k.lifecycle.request_sleep(request)
        k.notify()
        return result

    @app.post("/api/lifecycle/wake")
    def wake(k: KernelDependency):
        result = k.lifecycle.wake()
        k.notify()
        return result

    @app.post("/api/lifecycle/awake")
    def awake(k: KernelDependency):
        k.lifecycle.finish_waking()
        k.notify()
        return k.lifecycle.state()

    def _trigger_pause_unload() -> None:
        raw = (os.environ.get("MKBOT_PAUSE_UNLOAD_URL") or "").strip()
        if not raw:
            return
        from urllib.parse import urlsplit

        parsed = urlsplit(raw)
        if parsed.scheme != "http" or parsed.hostname not in ("127.0.0.1", "localhost", "::1"):
            return

        import threading
        import urllib.request

        def _worker() -> None:
            try:
                req = urllib.request.Request(raw, data=b"", method="POST")
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                with opener.open(req, timeout=20):
                    pass
            except Exception:
                pass

        threading.Thread(target=_worker, name="mkbot-pause-unload", daemon=True).start()

    @app.post("/api/lifecycle/pause")
    def pause(k: KernelDependency):
        result = k.lifecycle.pause(True)
        k.notify()
        _trigger_pause_unload()
        return result

    @app.post("/api/lifecycle/resume")
    def resume(k: KernelDependency):
        result = k.lifecycle.pause(False)
        k.notify()
        return result

    @app.get("/api/activities")
    def activities(k: KernelDependency):
        return k.activities.list()

    @app.get("/api/plans")
    def plans(k: KernelDependency):
        return k.plans.list()

    @app.get("/api/people")
    def people(
        k: KernelDependency,
        query: str = Query(default="", max_length=120),
        offset: int = Query(default=0, ge=0),
    ):
        return k.relationships.list(query, offset)

    @app.get("/api/people/{subject:path}")
    def person(
        subject: str,
        k: KernelDependency,
        audience: str | None = Query(default=None, max_length=200),
        before: str | None = Query(default=None, min_length=1, max_length=120),
    ):
        return k.relationships.get(subject, audience, before=before)

    @app.put("/api/people/{subject:path}")
    def edit_person(subject: str, request: RelationshipEdit, k: KernelDependency):
        return k.relationships.edit(subject, request)

    @app.get("/api/relationship-changes/{change_id}/sources")
    def relationship_sources(
        change_id: str,
        k: KernelDependency,
        audience: str | None = Query(default=None, max_length=200),
    ):
        return k.relationships.sources(change_id, audience)

    @app.post("/api/plans", status_code=201)
    def create_plan(request: ManualPlan, k: KernelDependency):
        return k.plans.create(request)

    @app.get("/api/plans/{plan_id}")
    def plan_detail(plan_id: str, k: KernelDependency):
        return k.plans.get(plan_id)

    @app.get("/api/plans/{plan_id}/history")
    def plan_history(plan_id: str, k: KernelDependency):
        return k.plans.followup.history(plan_id)

    @app.put("/api/plans/{plan_id}")
    def edit_plan(plan_id: str, request: PlanEdit, k: KernelDependency):
        return k.plans.edit(plan_id, request)

    @app.post("/api/plans/{plan_id}/feedback")
    def commitment_feedback(plan_id: str, request: CommitmentFeedback, k: KernelDependency):
        return k.commitments.respond(plan_id, request)

    @app.post("/api/commitment-followups", status_code=201)
    def commitment_followup(request: ManualCommitmentFollowup, k: KernelDependency):
        return k.commitments.follow_up(request)

    @app.post("/api/plans/{plan_id}/schedule-next")
    def schedule_plan(plan_id: str, request: PlanContinue, k: KernelDependency):
        return k.plans.schedule_next(plan_id, request.expected_version)

    @app.post("/api/plans/{plan_id}/deliveries/{delivery_id}/retry")
    def retry_plan_delivery(plan_id: str, delivery_id: str, k: KernelDependency):
        return k.plans.retry_delivery(plan_id, delivery_id)

    @app.post("/api/plan-changes", status_code=201)
    def propose_plan_change(request: ManualPlanChange, k: KernelDependency):
        return k.plans.changes.propose(request)

    @app.get("/api/plan-changes/{change_id}")
    def plan_change(change_id: str, k: KernelDependency):
        return k.plans.changes.get(change_id)

    @app.post("/api/plan-changes/{change_id}/response")
    def respond_plan_change(change_id: str, request: PlanChangeResponse, k: KernelDependency):
        return k.plans.changes.respond(change_id, request)

    @app.post("/api/plan-changes/{change_id}/withdraw")
    def withdraw_plan_change(change_id: str, request: PlanChangeWithdrawal, k: KernelDependency):
        return k.plans.changes.withdraw(change_id, request)

    @app.post("/api/activities/{activity_id}/run")
    async def run_activity(
        activity_id: str, k: KernelDependency, models_revision: int | None = Query(None, ge=1)
    ):
        if k.activities.get(activity_id)["kind"] == k.consolidation.kind:
            raise Conflict("请从记忆整理入口继续该批次")
        with k.db.read() as tx:
            k.activities.check_manual_control_in(tx, activity_id)
        if models_revision is not None:
            with k.db.transaction() as tx:
                k.config.adopt_routes_in(tx, activity_id, models_revision)
        try:
            return await k.agent.run(activity_id)
        finally:
            k.notify()

    @app.get("/api/plugins")
    def plugins(k: KernelDependency):
        return k.plugins.catalog()

    @app.get("/api/mcp/servers")
    def mcp_servers(k: KernelDependency):
        return k.mcp.servers()

    @app.post("/api/mcp/servers/{name}/sync")
    async def mcp_sync(name: str, k: KernelDependency):
        return await k.mcp.sync_server(name)

    @app.put("/api/plugins/{plugin_id}")
    def switch_plugin(plugin_id: str, request: PluginSwitch, k: KernelDependency):
        return k.plugins.set_enabled(plugin_id, request.enabled, request.expected_revision)

    @app.get("/api/skill-methods")
    def method_heads(k: KernelDependency):
        return k.plugins.method_heads()

    @app.put("/api/skill-methods/{plugin_id}")
    def save_method(plugin_id: str, request: MethodSave, k: KernelDependency):
        if plugin_id != request.method.id:
            raise ValueError("方法标识与请求路径不一致")
        return k.plugins.save_method(request.method, request.expected_revision)

    @app.get("/api/skill-methods/{plugin_id}/versions")
    def method_versions(plugin_id: str, k: KernelDependency, summary: bool = False):
        return k.plugins.method_versions(plugin_id, summary=summary)

    @app.get("/api/skill-methods/{plugin_id}/compare")
    def compare_method(
        plugin_id: str,
        k: KernelDependency,
        from_revision: int = Query(ge=1),
        to_revision: int = Query(ge=1),
        offset: int = Query(0, ge=0),
        limit: int = Query(50, ge=1, le=100),
        for_restore: bool = False,
    ):
        return k.plugins.compare_method(
            plugin_id, from_revision, to_revision, offset, limit, for_restore=for_restore
        )

    @app.post("/api/skill-methods/{plugin_id}/restore")
    def restore_method(plugin_id: str, request: RestoreRevision, k: KernelDependency):
        return k.plugins.restore_method(plugin_id, request.revision, request.expected_revision)

    @app.get("/api/reading/materials")
    def personal_materials(k: KernelDependency, offset: int = Query(default=0, ge=0, le=2**31 - 1)):
        return k.reading.personal(offset)

    @app.post("/api/reading/materials", status_code=201)
    async def import_material(
        request: Request, k: KernelDependency, name: str = Query(max_length=250)
    ):
        item = await asyncio.to_thread(
            k.assets.store, "@self", name, await uploaded_bytes(request), personal_reading=True
        )
        return k.assets.describe(item["id"], "@self")

    @app.get("/api/reading/materials/{asset_id}/forget-preview")
    def personal_material_forget_preview(asset_id: str, k: KernelDependency):
        return k.reading.forget_preview(asset_id)

    @app.post("/api/reading/materials/{asset_id}/forget")
    def forget_personal_material(asset_id: str, request: SourceForget, k: KernelDependency):
        return k.reading.forget_personal(asset_id, request.expected_impact)

    @app.get("/api/journal")
    def journal_list(
        k: KernelDependency,
        kind: NoteKind | None = None,
        status: NoteStatus | None = None,
        limit: int = Query(default=20, ge=1, le=100),
    ):
        return k.journal.list(kind=kind, status=status, limit=limit)

    @app.post("/api/journal", status_code=201)
    def journal_write(request: JournalWrite, k: KernelDependency):
        return k.journal.write(request)

    @app.post("/api/journal/{note_id}/resolve")
    def journal_resolve(note_id: str, request: JournalResolve, k: KernelDependency):
        if request.note_id != note_id:
            raise ValueError("手记编号与路径不一致")
        return k.journal.resolve(request)

    @app.delete("/api/journal/{note_id}")
    def journal_delete(note_id: str, k: KernelDependency):
        return k.journal.delete(note_id)

    @app.get("/api/curiosity")
    def curiosity(k: KernelDependency, audience: str | None = None):
        k.curiosity.reconcile()
        return {
            "questions": k.curiosity.list(audience),
            "config": k.config.get("curiosity"),
            "persona": k.config.get("persona"),
        }

    @app.post("/api/curiosity", status_code=201)
    def open_question(request: ManualQuestion, k: KernelDependency):
        return k.curiosity.open(request)

    @app.get("/api/curiosity-resources")
    def curiosity_resources(k: KernelDependency, audience: str = "@self"):
        return [
            k.memory.context_item(row)
            for row in k.memory.search(
                audience=audience, subjects=["self"], limit=50, max_chars=30000
            )
        ]

    @app.get("/api/curiosity-resources/page")
    def curiosity_resource_page(
        k: KernelDependency,
        purpose: Literal["interest", "learning"],
        audience: Annotated[str, Query(min_length=1, max_length=200)] = "@self",
        query: Annotated[str, Query(max_length=200)] = "",
        offset: Annotated[int, Query(ge=0)] = 0,
        selected_id: Annotated[str | None, Query(min_length=1, max_length=100)] = None,
    ):
        return k.curiosity.resource_page(audience, purpose, query, offset, selected_id=selected_id)

    @app.get("/api/curiosity/{question_id}")
    def question(question_id: str, k: KernelDependency):
        return k.curiosity.get(question_id)

    @app.post("/api/curiosity/{question_id}/record")
    def record_learning(question_id: str, request: ManualLearning, k: KernelDependency):
        return k.curiosity.attach_memory(question_id, request)

    @app.post("/api/curiosity/{question_id}/control")
    def control_question(question_id: str, request: QuestionControl, k: KernelDependency):
        return k.curiosity.control(question_id, request)

    @app.get("/api/outreach")
    def outreach(k: KernelDependency):
        k.outreach.tick()
        return {
            "targets": k.outreach.targets(),
            "requests": k.outreach.list(),
            "config": k.config.get("outreach"),
        }

    @app.get("/api/outreach/targets")
    def outreach_targets(k: KernelDependency):
        return k.outreach.targets()

    @app.put("/api/outreach/targets/{conversation_id:path}")
    def outreach_target(conversation_id: str, request: ContactPolicy, k: KernelDependency):
        return k.outreach.edit_target(conversation_id, request)

    @app.get("/api/outreach/sources")
    def outreach_sources(conversation_id: str, k: KernelDependency, query: str = ""):
        with k.db.read() as tx:
            known_route(tx, conversation_id)
        return [
            k.memory.context_item(row)
            for row in k.memory.search(
                audience=conversation_id, query=query, limit=50, max_chars=30000
            )
        ]

    @app.post("/api/outreach", status_code=201)
    def propose_outreach(request: ManualOutreach, k: KernelDependency):
        return k.outreach.propose(request)

    @app.post("/api/outreach/{request_id}/cancel")
    def cancel_outreach(request_id: str, request: OutreachControl, k: KernelDependency):
        return k.outreach.cancel(request_id, request)

    @app.post("/api/outreach/{request_id}/retry")
    def retry_outreach(request_id: str, request: OutreachControl, k: KernelDependency):
        return k.outreach.retry(request_id, request)

    @app.get("/api/memory")
    def memories(
        k: KernelDependency,
        limit: int = Query(default=100, ge=1, le=500),
        offset: int = Query(default=0, ge=0),
        subject: str | None = None,
        tier: Literal["recent", "long", "archived"] | None = None,
        status: Literal["active", "current", "upcoming", "expired", "superseded", "forgotten"]
        | None = None,
    ):
        return k.memory.list(limit, offset=offset, subject=subject, tier=tier, status=status)

    @app.post("/api/memory", status_code=201)
    def create_memory(request: ManualMemory, k: KernelDependency):
        return k.memory.create_manual(request)

    @app.post("/api/memory/search")
    def search_memories(request: MemoryQuery, k: KernelDependency):
        return k.memory.search(**request.model_dump())

    @app.post("/api/memory/replay")
    async def memory_replay(k: KernelDependency):
        from mkbot.memory.replay import load_suite, run_suite

        if memory_replay_lock.locked():
            raise Conflict("已有内置记忆回放正在运行，请等待本次结果")
        async with memory_replay_lock:
            worker = asyncio.create_task(
                asyncio.to_thread(lambda: asyncio.run(run_suite(load_suite())))
            )
            try:
                return await asyncio.shield(worker)
            except asyncio.CancelledError:
                await worker
                raise

    @app.post("/api/memory/profile")
    def memory_profile(request: ProfileQuery, k: KernelDependency):
        return k.memory.profile(request.subject, request.audience)

    @app.get("/api/memory-reviews")
    def memory_reviews(
        k: KernelDependency,
        status: Literal["pending", "all"] = "pending",
        offset: int = Query(default=0, ge=0),
    ):
        return k.memory_review.list(status, offset)

    @app.post("/api/memory-reviews", status_code=201)
    def create_review(request: ReviewRequest, k: KernelDependency):
        return k.memory_review.create(request)

    @app.get("/api/memory-reviews/{review_id}")
    def memory_review(review_id: str, k: KernelDependency):
        return k.memory_review.detail(review_id)

    @app.post("/api/memory-reviews/{review_id}/resolve")
    def resolve_review(review_id: str, request: ReviewResolution, k: KernelDependency):
        return k.memory_review.resolve(review_id, request)

    @app.post("/api/memory-reviews/{review_id}/reopen")
    def reopen_review(review_id: str, request: ReviewReopen, k: KernelDependency):
        return k.memory_review.reopen(review_id, request)

    @app.post("/api/memory-reviews/{review_id}/compare-current")
    def compare_current(review_id: str, request: ReviewCurrentComparison, k: KernelDependency):
        return k.memory_review.compare_current(review_id, request)

    @app.get("/api/memory-consolidation")
    def consolidation(k: KernelDependency):
        return k.consolidation.overview()

    @app.post("/api/character/self-context")
    def self_context(request: SelfContextQuery, k: KernelDependency):
        return k.self_context.inspect(request)

    @app.get("/api/character/body")
    def body(k: KernelDependency):
        return k.body.inspect() | {"runtime": status(k)}

    @app.get("/api/character/affect")
    def affect(
        k: KernelDependency,
        audience: str | None = Query(default=None, min_length=1, max_length=200),
    ):
        return k.affect.inspect(audience)

    @app.post("/api/character/affect/adjust")
    def adjust_affect(request: AffectAdjustment, k: KernelDependency):
        return k.affect.adjust(request)

    @app.post("/api/character/body/adjust")
    def adjust_body(request: BodyAdjustment, k: KernelDependency):
        return k.body.adjust(request)

    @app.post("/api/character/body/keep-awake")
    def keep_awake(request: AwakeOverride, k: KernelDependency):
        return k.body.keep_awake(request)

    @app.post("/api/memory-consolidation", status_code=201)
    def request_consolidation(request: ConsolidationRequest, k: KernelDependency):
        return k.consolidation.request(request.audience)

    @app.get("/api/memory-consolidation/{activity_id}")
    def consolidation_detail(activity_id: str, k: KernelDependency):
        return k.consolidation.detail(activity_id)

    @app.post("/api/memory-consolidation/{activity_id}/retry")
    def retry_consolidation(activity_id: str, k: KernelDependency):
        return k.consolidation.retry(activity_id)

    @app.get("/api/memory-sources/{source_ref:path}")
    def memory_source(source_ref: str, k: KernelDependency):
        return k.consolidation.source(source_ref)

    @app.get("/api/reading/pdf-page/{source_ref}")
    def pdf_source_preview(source_ref: str, k: KernelDependency):
        return Response(
            k.reading.pdf_preview(source_ref),
            media_type="image/png",
            headers={"Cache-Control": "private, no-store"},
        )

    @app.get("/api/reading/image/{source_ref}")
    def shelf_image_preview(source_ref: str, k: KernelDependency):
        mime, raw = k.reading.image_preview(source_ref)
        return Response(raw, media_type=mime, headers={"Cache-Control": "private, no-store"})

    @app.get("/api/reading/word-context/{source_ref}")
    def word_source_context(source_ref: str, response: Response, k: KernelDependency):
        response.headers["Cache-Control"] = "private, no-store"
        return k.reading.word_context(source_ref)

    @app.get("/api/reading/audio-clip/{source_ref}")
    def audio_source_clip(source_ref: str, k: KernelDependency):
        return Response(
            k.reading.audio_clip(source_ref),
            media_type="audio/wav",
            headers={"Cache-Control": "private, no-store"},
        )

    @app.get("/api/reading/workbook-context/{source_ref}")
    def workbook_source_context(source_ref: str, response: Response, k: KernelDependency):
        response.headers["Cache-Control"] = "no-store"
        return k.reading.workbook_context(source_ref)

    @app.get("/api/originals/{owner_kind}/{owner_id}/{source_ref:path}")
    def scoped_original(
        owner_kind: Literal["memory", "activity"],
        owner_id: str,
        source_ref: str,
        k: KernelDependency,
        response: Response,
        audience: str = Query(min_length=1, max_length=200),
        revision: int = Query(ge=1),
        view: Literal[
            "source", "pdf-page", "image", "word-context", "workbook-context", "audio-clip"
        ] = "source",
    ):
        headers = {"Cache-Control": "private, no-store"}
        response.headers.update(headers)

        def check_access():
            with k.db.read() as tx:
                if owner_kind == "activity":
                    k.self_context.check_observation_in(
                        tx, owner_id, revision, audience, source_ref
                    )
                    return
                row = k.memory._row(tx, owner_id, audience=audience)
                if (
                    revision != row["revision"]
                    or source_ref not in row["source_refs"]
                    or not k.memory._usable(row, audience)
                ):
                    raise NotFound("这个范围内没有该原文")

        check_access()
        if view == "pdf-page":
            result = pdf_source_preview(source_ref, k)
        elif view == "image":
            result = shelf_image_preview(source_ref, k)
        elif view == "audio-clip":
            result = audio_source_clip(source_ref, k)
        elif view == "word-context":
            result = k.reading.word_context(source_ref)
        elif view == "workbook-context":
            result = k.reading.workbook_context(source_ref)
        else:
            result = k.consolidation.source(source_ref)
            if result.get("redacted"):
                raise NotFound("这个范围内没有该原文")
            if result["kind"] == "user_statement":
                result = {
                    key: result[key]
                    for key in (
                        "source_ref",
                        "kind",
                        "subject_id",
                        "audience",
                        "occurred_at",
                        "text",
                        "attachments",
                    )
                }
        # 原件还原与文档渲染期间允许其他活动继续，发送前再核对本次受众与版本。
        check_access()
        return result

    @app.get("/api/memory/{memory_id}")
    def memory_detail(
        memory_id: str,
        k: KernelDependency,
        audience: str | None = Query(default=None, min_length=1, max_length=200),
    ):
        return k.memory.get(memory_id, audience=audience)

    @app.get("/api/memory/{memory_id}/history")
    def memory_history(memory_id: str, k: KernelDependency):
        return k.memory.history(memory_id)

    @app.get("/api/memory/{memory_id}/forget-preview")
    def memory_forget_preview(
        memory_id: str,
        k: KernelDependency,
        offset: int = Query(default=0, ge=0),
        limit: int = Query(default=4, ge=1, le=25),
    ):
        return k.memory.forget_preview(memory_id, offset, limit)

    @app.get("/api/memory/{memory_id}/dependencies")
    def memory_dependencies(memory_id: str, k: KernelDependency):
        return k.memory.dependencies.inspect(memory_id)

    @app.post("/api/memory/{memory_id}/edit-preview")
    def memory_edit_preview(memory_id: str, request: MemoryEdit, k: KernelDependency):
        return k.memory.dependencies.preview_edit(memory_id, request)

    @app.put("/api/memory/{memory_id}")
    def edit_memory(memory_id: str, request: MemoryEdit, k: KernelDependency):
        return k.memory.revise(memory_id, request)

    @app.post("/api/memory/{memory_id}/forget")
    def forget_memory(memory_id: str, request: MemoryForget, k: KernelDependency):
        return k.memory.forget(memory_id, request.expected_revision, request.expected_impact)

    @app.post("/api/activities", status_code=201)
    def create_activity(request: ActivityRequest, k: KernelDependency):
        result = k.activities.create(request)
        k.notify()
        return result

    @app.post("/api/activities/{activity_id}/claim")
    def claim_activity(activity_id: str, k: KernelDependency):
        return k.activities.claim(activity_id)

    @app.post("/api/activities/{activity_id}/transition")
    def transition_activity(activity_id: str, request: ActivityTransition, k: KernelDependency):
        result = k.activities.transition(activity_id, request.status, operator=True)
        k.notify()
        return result

    @app.put("/api/activities/{activity_id}/checkpoint")
    def checkpoint(activity_id: str, request: CheckpointUpdate, k: KernelDependency):
        return k.activities.checkpoint(activity_id, request.expected_version, request.data)

    @app.get("/api/work/{work_id}")
    def inspect_work(work_id: str, k: KernelDependency):
        return k.recovery.inspect(work_id)

    @app.post("/api/work/{work_id}/resolve")
    def resolve_work(work_id: str, request: WorkResolution, k: KernelDependency):
        return k.recovery.resolve(work_id, request)

    @app.post("/api/work/{work_id}/poll")
    def retry_remote_query(work_id: str, k: KernelDependency):
        return k.remote_jobs.retry(work_id)

    @app.post("/api/work/{work_id}/cancel-remote")
    async def cancel_remote_order(work_id: str, k: KernelDependency):
        return await k.remote_jobs.cancel(work_id)

    @app.post("/api/work/{work_id}/defer-remote")
    async def defer_remote_order(work_id: str, request: DeferralRequest, k: KernelDependency):
        return await k.remote_jobs.controls.request(work_id, request.until)

    @app.get("/api/deliveries")
    def deliveries(k: KernelDependency):
        return k.outbox.list()

    @app.post("/api/deliveries/{delivery_id}/reconcile")
    def reconcile_delivery(delivery_id: str, request: DeliveryResolution, k: KernelDependency):
        if k.outbox.get(delivery_id)["status"] != "unknown":
            raise Conflict("只能核对状态未知的投递")
        result = k.outbox.settle(
            delivery_id,
            request.status,
            receipt=request.receipt,
            error=request.detail,
            origin="operator",
        )
        k.notify()
        return result

    @app.get("/api/audit")
    def audit_log(k: KernelDependency):
        return k.audit()

    @app.get("/api/config")
    def config_heads(k: KernelDependency):
        return k.config.heads()

    @app.get("/api/config/{name}")
    def config(name: str, k: KernelDependency, revision: int | None = Query(None, ge=1)):
        return k.config.get(name, revision)

    @app.get("/api/config/{name}/compare")
    def compare_config(
        name: str,
        k: KernelDependency,
        from_revision: int = Query(ge=1),
        to_revision: int = Query(ge=1),
        offset: int = Query(0, ge=0),
        limit: int = Query(50, ge=1, le=100),
        for_restore: bool = False,
    ):
        return k.config.compare(
            name,
            from_revision,
            to_revision,
            offset,
            limit,
            normalize=(lambda body: validate(name, body)) if for_restore else None,
        )

    @app.post("/api/config/{name}/restore")
    def restore_config(name: str, request: RestoreRevision, k: KernelDependency):
        result = k.config.restore(name, request.revision, request.expected_revision, validate)
        k.notify()
        return result

    @app.put("/api/config/{name}")
    def update_config(name: str, request: ConfigUpdate, k: KernelDependency):
        result = k.config.put(name, validate(name, request.content), request.expected_revision)
        k.notify()
        return result

    @app.get("/api/model-calls")
    def model_calls(k: KernelDependency):
        return k.models.calls()

    @app.get("/api/diagnostics")
    def diagnostics(k: KernelDependency):
        return k.diagnostics.storage()

    @app.get("/api/diagnostics/calls")
    def diagnostic_calls(
        k: KernelDependency,
        activity_id: str | None = None,
        offset: int = Query(default=0, ge=0),
        limit: int = Query(default=50, ge=1, le=100),
    ):
        return k.diagnostics.calls(activity_id, offset, limit)

    @app.get("/api/diagnostics/calls/{call_id}")
    def diagnostic_call(call_id: str, k: KernelDependency):
        return k.diagnostics.call(call_id)

    @app.get("/api/diagnostics/calls/{call_id}/state")
    def diagnostic_call_state(call_id: str, k: KernelDependency):
        return k.diagnostics.call_state(call_id)

    @app.get("/api/diagnostics/activities")
    def diagnostic_activities(k: KernelDependency):
        return k.diagnostics.activities()

    @app.get("/api/diagnostics/activities/{activity_id}")
    def diagnostic_activity(activity_id: str, k: KernelDependency):
        return k.diagnostics.activity(activity_id)

    @app.get("/api/diagnostics/activities/{activity_id}/checkpoint")
    def diagnostic_checkpoint(activity_id: str, k: KernelDependency):
        return k.diagnostics.checkpoint(activity_id)

    @app.get("/api/diagnostics/tools/{tool_id}")
    def diagnostic_tool(tool_id: str, k: KernelDependency):
        return k.diagnostics.tool(tool_id)

    @app.get("/api/config/{name}/history")
    def config_history(name: str, k: KernelDependency):
        return k.config.history(name)

    @app.get("/api/usage")
    def usage(k: KernelDependency):
        return k.budgets.usage()

    @app.put("/api/usage/limits")
    def budget_limit(request: BudgetLimit, k: KernelDependency):
        if request.scope.startswith(("root:", "day:", "autonomous-day:", "maintenance-day:")):
            raise Conflict("根额度请从续期入口变更；共享每日限额请修改模型配置")
        k.budgets.configure(request.scope, request.metric, request.limit)
        return k.budgets.usage()

    @app.get("/api/root-budgets")
    def root_budgets(k: KernelDependency):
        return k.root_budgets.list()

    @app.get("/api/root-budgets/{root_id}")
    def root_budget(root_id: str, k: KernelDependency):
        return k.root_budgets.inspect(root_id)

    @app.post("/api/root-budgets/{root_id}/grants", status_code=201)
    def grant_budget(root_id: str, request: BudgetGrant, k: KernelDependency):
        return k.root_budgets.change(root_id, request)

    @app.post("/api/root-budgets/{root_id}/grants/{grant_id}/reclaim")
    def reclaim_budget(root_id: str, grant_id: str, request: BudgetReclaim, k: KernelDependency):
        return k.root_budgets.change(root_id, request, grant_id=grant_id)

    @app.post("/api/model-calls/{call_id}/usage")
    def confirm_model_usage(call_id: str, request: UsageConfirmation, k: KernelDependency):
        return k.root_budgets.confirm_usage(call_id, request)

    static = Path(__file__).parent / "static"
    app.mount("/static", StaticFiles(directory=static), name="static")

    @app.get("/", include_in_schema=False)
    @app.get("/admin", include_in_schema=False)
    def index():
        return FileResponse(static / "index.html")

    @app.get("/live", include_in_schema=False)
    def live_page():
        return FileResponse(static / "watch.html")

    @app.get("/console", include_in_schema=False)
    def console_page():
        return FileResponse(static / "console" / "index.html")

    @app.get("/watch", include_in_schema=False)
    def watch_redirect():
        return RedirectResponse(url="/live", status_code=307)

    return app
