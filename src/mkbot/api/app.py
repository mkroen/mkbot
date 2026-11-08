"""管理入口仅调用核心服务，不复制状态转换或任务调度逻辑。"""

import asyncio
import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.staticfiles import StaticFiles
from pydantic import Field

from mkbot import __version__
from mkbot.accounting.renewal_contracts import (
    BudgetGrant,
    BudgetReclaim,
    RenewalPolicy,
    UsageConfirmation,
)
from mkbot.accounting.statistics import overview
from mkbot.api.chat import create_chat_router
from mkbot.character.affect import AffectAdjustment, AffectSettings
from mkbot.character.body import AwakeOverride, BodyAdjustment
from mkbot.character.curiosity_contracts import (
    CuriositySettings,
    ManualLearning,
    ManualQuestion,
    QuestionControl,
)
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
from mkbot.memory.review import ReviewReopen, ReviewRequest, ReviewResolution
from mkbot.models.contracts import GatewaySettings
from mkbot.runtime.agent import ExecutionSettings
from mkbot.runtime.clock import Clock
from mkbot.runtime.commitment_contracts import CommitmentFeedback, ManualCommitmentFollowup
from mkbot.runtime.diagnostic_contracts import DiagnosticSettings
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


class MemoryForget(StrictModel):
    expected_revision: int = Field(ge=1)


def create_app(data_dir: Path, token: str, *, clock: Clock | None = None) -> FastAPI:
    if len(token) < 16:
        raise ValueError("管理令牌至少需要 16 个字符")
    memory_replay_lock = asyncio.Lock()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        kernel = Kernel(data_dir, clock)
        app.state.kernel = kernel
        timer = asyncio.create_task(kernel.run_timers(), name="mkbot-clock")
        try:
            yield
        finally:
            kernel.stop()
            try:
                await timer
            finally:
                kernel.close()

    app = FastAPI(title="mkbot", version=__version__, lifespan=lifespan)
    bearer = HTTPBearer(auto_error=False)

    async def authorize(
        credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    ) -> None:
        if credentials is None or not secrets.compare_digest(credentials.credentials, token):
            raise HTTPException(401, "管理令牌无效", headers={"WWW-Authenticate": "Bearer"})

    async def kernel(request: Request, _: Annotated[None, Depends(authorize)]) -> Kernel:
        return request.app.state.kernel

    # 保持即时求值，FastAPI 的局部依赖类型不使用 postponed annotations。
    KernelDependency = Annotated[Kernel, Depends(kernel)]
    app.include_router(create_chat_router(kernel))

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
    async def health():
        return {"status": "ok", "version": __version__}

    @app.get("/api/status")
    async def status(k: KernelDependency):
        return k.lifecycle.state() | {
            "app_version": __version__,
            "inbox_counts": k.db.rows("SELECT status,count(*) AS count FROM inbox GROUP BY status"),
            "activity_counts": k.db.rows(
                "SELECT status,count(*) AS count FROM activities GROUP BY status"
            ),
        }

    @app.get("/api/scheduler")
    async def scheduler(k: KernelDependency):
        return k.scheduler.state()

    @app.get("/api/statistics")
    async def statistics(k: KernelDependency, hours: int = Query(default=24)):
        if hours not in (24, 168, 720):
            raise ValueError("统计范围支持 24 小时、7 天或 30 天")
        return overview(k.db, k.clock, hours)

    @app.post("/api/scheduler/{activity_id}/resume")
    async def resume_scheduled_activity(activity_id: str, k: KernelDependency):
        return k.scheduler.resume(activity_id)

    @app.get("/api/inbox")
    async def inbox(k: KernelDependency):
        return k.inbox.list()

    @app.post("/api/inbox", status_code=201)
    async def receive(event: InboundEvent, k: KernelDependency):
        result = k.inbox.receive(event)
        k.notify()
        return result

    @app.post("/api/inbox/review")
    async def review(decision: ReviewDecision, k: KernelDependency):
        k.inbox.resolve(decision)
        k.notify()
        return {"ok": True}

    @app.post("/api/lifecycle/sleep")
    async def sleep(request: SleepRequest, k: KernelDependency):
        result = k.lifecycle.request_sleep(request)
        k.notify()
        return result

    @app.post("/api/lifecycle/wake")
    async def wake(k: KernelDependency):
        result = k.lifecycle.wake()
        k.notify()
        return result

    @app.post("/api/lifecycle/awake")
    async def awake(k: KernelDependency):
        k.lifecycle.finish_waking()
        k.notify()
        return k.lifecycle.state()

    @app.post("/api/lifecycle/pause")
    async def pause(k: KernelDependency):
        result = k.lifecycle.pause(True)
        k.notify()
        return result

    @app.post("/api/lifecycle/resume")
    async def resume(k: KernelDependency):
        result = k.lifecycle.pause(False)
        k.notify()
        return result

    @app.get("/api/activities")
    async def activities(k: KernelDependency):
        return k.activities.list()

    @app.get("/api/plans")
    async def plans(k: KernelDependency):
        return k.plans.list()

    @app.get("/api/people")
    async def people(
        k: KernelDependency,
        query: str = Query(default="", max_length=120),
        offset: int = Query(default=0, ge=0),
    ):
        return k.relationships.list(query, offset)

    @app.get("/api/people/{subject:path}")
    async def person(
        subject: str,
        k: KernelDependency,
        audience: str | None = Query(default=None, max_length=200),
    ):
        return k.relationships.get(subject, audience)

    @app.put("/api/people/{subject:path}")
    async def edit_person(subject: str, request: RelationshipEdit, k: KernelDependency):
        return k.relationships.edit(subject, request)

    @app.post("/api/plans", status_code=201)
    async def create_plan(request: ManualPlan, k: KernelDependency):
        return k.plans.create(request)

    @app.get("/api/plans/{plan_id}")
    async def plan_detail(plan_id: str, k: KernelDependency):
        return k.plans.get(plan_id)

    @app.put("/api/plans/{plan_id}")
    async def edit_plan(plan_id: str, request: PlanEdit, k: KernelDependency):
        return k.plans.edit(plan_id, request)

    @app.post("/api/plans/{plan_id}/feedback")
    async def commitment_feedback(plan_id: str, request: CommitmentFeedback, k: KernelDependency):
        return k.commitments.respond(plan_id, request)

    @app.post("/api/commitment-followups", status_code=201)
    async def commitment_followup(request: ManualCommitmentFollowup, k: KernelDependency):
        return k.commitments.follow_up(request)

    @app.post("/api/plans/{plan_id}/schedule-next")
    async def schedule_plan(plan_id: str, request: PlanContinue, k: KernelDependency):
        return k.plans.schedule_next(plan_id, request.expected_version)

    @app.post("/api/plans/{plan_id}/deliveries/{delivery_id}/retry")
    async def retry_plan_delivery(plan_id: str, delivery_id: str, k: KernelDependency):
        return k.plans.retry_delivery(plan_id, delivery_id)

    @app.post("/api/plan-changes", status_code=201)
    async def propose_plan_change(request: ManualPlanChange, k: KernelDependency):
        return k.plans.changes.propose(request)

    @app.get("/api/plan-changes/{change_id}")
    async def plan_change(change_id: str, k: KernelDependency):
        return k.plans.changes.get(change_id)

    @app.post("/api/plan-changes/{change_id}/response")
    async def respond_plan_change(change_id: str, request: PlanChangeResponse, k: KernelDependency):
        return k.plans.changes.respond(change_id, request)

    @app.post("/api/plan-changes/{change_id}/withdraw")
    async def withdraw_plan_change(
        change_id: str, request: PlanChangeWithdrawal, k: KernelDependency
    ):
        return k.plans.changes.withdraw(change_id, request)

    @app.post("/api/activities/{activity_id}/run")
    async def run_activity(activity_id: str, k: KernelDependency):
        if k.activities.get(activity_id)["kind"] == k.consolidation.kind:
            raise Conflict("请从记忆整理入口继续该批次")
        try:
            return await k.agent.run(activity_id)
        finally:
            k.notify()

    @app.get("/api/plugins")
    async def plugins(k: KernelDependency):
        return k.plugins.catalog()

    @app.get("/api/curiosity")
    async def curiosity(k: KernelDependency, audience: str | None = None):
        k.curiosity.reconcile()
        return {
            "questions": k.curiosity.list(audience),
            "config": k.config.get("curiosity"),
            "persona": k.config.get("persona"),
        }

    @app.post("/api/curiosity", status_code=201)
    async def open_question(request: ManualQuestion, k: KernelDependency):
        return k.curiosity.open(request)

    @app.get("/api/curiosity-resources")
    async def curiosity_resources(k: KernelDependency, audience: str = "@self"):
        return [
            k.memory.context_item(row)
            for row in k.memory.search(
                audience=audience, subjects=["self"], limit=50, max_chars=30000
            )
        ]

    @app.get("/api/curiosity/{question_id}")
    async def question(question_id: str, k: KernelDependency):
        return k.curiosity.get(question_id)

    @app.post("/api/curiosity/{question_id}/record")
    async def record_learning(question_id: str, request: ManualLearning, k: KernelDependency):
        return k.curiosity.attach_memory(question_id, request)

    @app.post("/api/curiosity/{question_id}/control")
    async def control_question(question_id: str, request: QuestionControl, k: KernelDependency):
        return k.curiosity.control(question_id, request)

    @app.get("/api/outreach")
    async def outreach(k: KernelDependency):
        k.outreach.tick()
        return {
            "targets": k.outreach.targets(),
            "requests": k.outreach.list(),
            "config": k.config.get("outreach"),
        }

    @app.put("/api/outreach/targets/{conversation_id:path}")
    async def outreach_target(conversation_id: str, request: ContactPolicy, k: KernelDependency):
        return k.outreach.edit_target(conversation_id, request)

    @app.get("/api/outreach/sources")
    async def outreach_sources(conversation_id: str, k: KernelDependency, query: str = ""):
        k.chat.get(conversation_id)
        return [
            k.memory.context_item(row)
            for row in k.memory.search(
                audience=conversation_id, query=query, limit=50, max_chars=30000
            )
        ]

    @app.post("/api/outreach", status_code=201)
    async def propose_outreach(request: ManualOutreach, k: KernelDependency):
        return k.outreach.propose(request)

    @app.post("/api/outreach/{request_id}/cancel")
    async def cancel_outreach(request_id: str, request: OutreachControl, k: KernelDependency):
        return k.outreach.cancel(request_id, request)

    @app.post("/api/outreach/{request_id}/retry")
    async def retry_outreach(request_id: str, request: OutreachControl, k: KernelDependency):
        return k.outreach.retry(request_id, request)

    @app.get("/api/memory")
    async def memories(
        k: KernelDependency,
        limit: int = Query(default=100, ge=1, le=500),
        offset: int = Query(default=0, ge=0),
        subject: str | None = None,
        tier: Literal["recent", "long", "archived"] | None = None,
        status: Literal["active", "superseded", "forgotten"] | None = None,
    ):
        return k.memory.list(limit, offset=offset, subject=subject, tier=tier, status=status)

    @app.post("/api/memory", status_code=201)
    async def create_memory(request: ManualMemory, k: KernelDependency):
        return k.memory.create_manual(request)

    @app.post("/api/memory/search")
    async def search_memories(request: MemoryQuery, k: KernelDependency):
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
    async def memory_profile(request: ProfileQuery, k: KernelDependency):
        return k.memory.profile(request.subject, request.audience)

    @app.get("/api/memory-reviews")
    async def memory_reviews(
        k: KernelDependency,
        status: Literal["pending", "all"] = "pending",
        offset: int = Query(default=0, ge=0),
    ):
        return k.memory_review.list(status, offset)

    @app.post("/api/memory-reviews", status_code=201)
    async def create_review(request: ReviewRequest, k: KernelDependency):
        return k.memory_review.create(request)

    @app.get("/api/memory-reviews/{review_id}")
    async def memory_review(review_id: str, k: KernelDependency):
        return k.memory_review.detail(review_id)

    @app.post("/api/memory-reviews/{review_id}/resolve")
    async def resolve_review(review_id: str, request: ReviewResolution, k: KernelDependency):
        return k.memory_review.resolve(review_id, request)

    @app.post("/api/memory-reviews/{review_id}/reopen")
    async def reopen_review(review_id: str, request: ReviewReopen, k: KernelDependency):
        return k.memory_review.reopen(review_id, request)

    @app.get("/api/memory-consolidation")
    async def consolidation(k: KernelDependency):
        return k.consolidation.overview()

    @app.post("/api/character/self-context")
    async def self_context(request: SelfContextQuery, k: KernelDependency):
        return k.self_context.inspect(request)

    @app.get("/api/character/body")
    async def body(k: KernelDependency):
        return k.body.inspect() | {"runtime": await status(k)}

    @app.get("/api/character/affect")
    async def affect(
        k: KernelDependency,
        audience: str | None = Query(default=None, min_length=1, max_length=200),
    ):
        return k.affect.inspect(audience)

    @app.post("/api/character/affect/adjust")
    async def adjust_affect(request: AffectAdjustment, k: KernelDependency):
        return k.affect.adjust(request)

    @app.post("/api/character/body/adjust")
    async def adjust_body(request: BodyAdjustment, k: KernelDependency):
        return k.body.adjust(request)

    @app.post("/api/character/body/keep-awake")
    async def keep_awake(request: AwakeOverride, k: KernelDependency):
        return k.body.keep_awake(request)

    @app.post("/api/memory-consolidation", status_code=201)
    async def request_consolidation(request: ConsolidationRequest, k: KernelDependency):
        return k.consolidation.request(request.audience)

    @app.get("/api/memory-consolidation/{activity_id}")
    async def consolidation_detail(activity_id: str, k: KernelDependency):
        return k.consolidation.detail(activity_id)

    @app.post("/api/memory-consolidation/{activity_id}/retry")
    async def retry_consolidation(activity_id: str, k: KernelDependency):
        return k.consolidation.retry(activity_id)

    @app.get("/api/memory-sources/{source_ref:path}")
    async def memory_source(source_ref: str, k: KernelDependency):
        return k.consolidation.source(source_ref)

    @app.get("/api/memory/{memory_id}")
    async def memory_detail(memory_id: str, k: KernelDependency):
        return k.memory.get(memory_id)

    @app.get("/api/memory/{memory_id}/history")
    async def memory_history(memory_id: str, k: KernelDependency):
        return k.memory.history(memory_id)

    @app.get("/api/memory/{memory_id}/forget-preview")
    async def memory_forget_preview(memory_id: str, k: KernelDependency):
        return k.memory.forget_preview(memory_id)

    @app.get("/api/memory/{memory_id}/dependencies")
    async def memory_dependencies(memory_id: str, k: KernelDependency):
        return k.memory.dependencies.inspect(memory_id)

    @app.post("/api/memory/{memory_id}/edit-preview")
    async def memory_edit_preview(memory_id: str, request: MemoryEdit, k: KernelDependency):
        return k.memory.dependencies.preview_edit(memory_id, request)

    @app.put("/api/memory/{memory_id}")
    async def edit_memory(memory_id: str, request: MemoryEdit, k: KernelDependency):
        return k.memory.revise(memory_id, request)

    @app.post("/api/memory/{memory_id}/forget")
    async def forget_memory(memory_id: str, request: MemoryForget, k: KernelDependency):
        return k.memory.forget(memory_id, request.expected_revision)

    @app.post("/api/activities", status_code=201)
    async def create_activity(request: ActivityRequest, k: KernelDependency):
        result = k.activities.create(request)
        k.notify()
        return result

    @app.post("/api/activities/{activity_id}/claim")
    async def claim_activity(activity_id: str, k: KernelDependency):
        return k.activities.claim(activity_id)

    @app.post("/api/activities/{activity_id}/transition")
    async def transition_activity(
        activity_id: str, request: ActivityTransition, k: KernelDependency
    ):
        result = k.activities.transition(activity_id, request.status, operator=True)
        k.notify()
        return result

    @app.put("/api/activities/{activity_id}/checkpoint")
    async def checkpoint(activity_id: str, request: CheckpointUpdate, k: KernelDependency):
        return k.activities.checkpoint(activity_id, request.expected_version, request.data)

    @app.get("/api/work/{work_id}")
    async def inspect_work(work_id: str, k: KernelDependency):
        return k.recovery.inspect(work_id)

    @app.post("/api/work/{work_id}/resolve")
    async def resolve_work(work_id: str, request: WorkResolution, k: KernelDependency):
        return k.recovery.resolve(work_id, request)

    @app.get("/api/deliveries")
    async def deliveries(k: KernelDependency):
        return k.outbox.list()

    @app.post("/api/deliveries/{delivery_id}/reconcile")
    async def reconcile_delivery(
        delivery_id: str, request: DeliveryResolution, k: KernelDependency
    ):
        if k.outbox.get(delivery_id)["status"] != "unknown":
            raise Conflict("只能核对状态未知的投递")
        result = k.outbox.settle(
            delivery_id, request.status, receipt=request.receipt, error=request.detail
        )
        k.notify()
        return result

    @app.get("/api/audit")
    async def audit_log(k: KernelDependency):
        return k.audit()

    @app.get("/api/config/{name}")
    async def config(name: str, k: KernelDependency):
        return k.config.get(name)

    @app.put("/api/config/{name}")
    async def update_config(name: str, request: ConfigUpdate, k: KernelDependency):
        if name == "models":
            request.content = GatewaySettings.model_validate(request.content).model_dump(
                mode="json"
            )
        if name == "execution":
            request.content = ExecutionSettings.model_validate(request.content).model_dump(
                mode="json"
            )
        if name == "renewal":
            request.content = RenewalPolicy.model_validate(request.content).model_dump(mode="json")
        if name == "memory":
            request.content = MemorySettings.model_validate(request.content).model_dump(mode="json")
        if name == "scheduler":
            request.content = SchedulerSettings.model_validate(request.content).model_dump(
                mode="json"
            )
        if name == "relationships":
            request.content = RelationshipSettings.model_validate(request.content).model_dump(
                mode="json"
            )
        if name == "curiosity":
            request.content = CuriositySettings.model_validate(request.content).model_dump(
                mode="json"
            )
        if name == "outreach":
            request.content = OutreachSettings.model_validate(request.content).model_dump(
                mode="json"
            )
        if name == "consolidation":
            request.content = ConsolidationSettings.model_validate(request.content).model_dump(
                mode="json"
            )
        if name == "self_context":
            request.content = SelfContextSettings.model_validate(request.content).model_dump(
                mode="json"
            )
        if name == "body":
            request.content = BodySettings.model_validate(request.content).model_dump(mode="json")
        if name == "affect":
            request.content = AffectSettings.model_validate(request.content).model_dump(mode="json")
        if name == "diagnostics":
            request.content = DiagnosticSettings.model_validate(request.content).model_dump(
                mode="json"
            )
        result = k.config.put(name, request.content, request.expected_revision)
        k.notify()
        return result

    @app.get("/api/model-calls")
    async def model_calls(k: KernelDependency):
        return k.models.calls()

    @app.get("/api/diagnostics")
    async def diagnostics(k: KernelDependency):
        return k.diagnostics.storage()

    @app.get("/api/diagnostics/calls")
    async def diagnostic_calls(
        k: KernelDependency,
        activity_id: str | None = None,
        offset: int = Query(default=0, ge=0),
        limit: int = Query(default=50, ge=1, le=100),
    ):
        return k.diagnostics.calls(activity_id, offset, limit)

    @app.get("/api/diagnostics/calls/{call_id}")
    async def diagnostic_call(call_id: str, k: KernelDependency):
        return k.diagnostics.call(call_id)

    @app.get("/api/diagnostics/calls/{call_id}/state")
    async def diagnostic_call_state(call_id: str, k: KernelDependency):
        return k.diagnostics.call_state(call_id)

    @app.get("/api/diagnostics/activities")
    async def diagnostic_activities(k: KernelDependency):
        return k.diagnostics.activities()

    @app.get("/api/diagnostics/activities/{activity_id}")
    async def diagnostic_activity(activity_id: str, k: KernelDependency):
        return k.diagnostics.activity(activity_id)

    @app.get("/api/diagnostics/activities/{activity_id}/checkpoint")
    async def diagnostic_checkpoint(activity_id: str, k: KernelDependency):
        return k.diagnostics.checkpoint(activity_id)

    @app.get("/api/diagnostics/tools/{tool_id}")
    async def diagnostic_tool(tool_id: str, k: KernelDependency):
        return k.diagnostics.tool(tool_id)

    @app.get("/api/config/{name}/history")
    async def config_history(name: str, k: KernelDependency):
        return k.config.history(name)

    @app.get("/api/usage")
    async def usage(k: KernelDependency):
        return k.budgets.usage()

    @app.put("/api/usage/limits")
    async def budget_limit(request: BudgetLimit, k: KernelDependency):
        if request.scope.startswith(("root:", "day:", "autonomous-day:", "maintenance-day:")):
            raise Conflict("根额度请从续期入口变更；共享每日限额请修改模型配置")
        k.budgets.configure(request.scope, request.metric, request.limit)
        return k.budgets.usage()

    @app.get("/api/root-budgets")
    async def root_budgets(k: KernelDependency):
        return k.root_budgets.list()

    @app.get("/api/root-budgets/{root_id}")
    async def root_budget(root_id: str, k: KernelDependency):
        return k.root_budgets.inspect(root_id)

    @app.post("/api/root-budgets/{root_id}/grants", status_code=201)
    async def grant_budget(root_id: str, request: BudgetGrant, k: KernelDependency):
        return k.root_budgets.change(root_id, request)

    @app.post("/api/root-budgets/{root_id}/grants/{grant_id}/reclaim")
    async def reclaim_budget(
        root_id: str, grant_id: str, request: BudgetReclaim, k: KernelDependency
    ):
        return k.root_budgets.change(root_id, request, grant_id=grant_id)

    @app.post("/api/model-calls/{call_id}/usage")
    async def confirm_model_usage(call_id: str, request: UsageConfirmation, k: KernelDependency):
        return k.root_budgets.confirm_usage(call_id, request)

    static = Path(__file__).parent / "static"
    app.mount("/static", StaticFiles(directory=static), name="static")

    @app.get("/", include_in_schema=False)
    async def index():
        return FileResponse(static / "index.html")

    return app
