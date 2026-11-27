"""计划元数据、到期执行与收尾。每轮执行继承原活动根，不刷新预算。"""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from mkbot.domain.errors import (
    AdmissionDenied,
    BudgetExceeded,
    Conflict,
    ContextInvalidated,
    NotFound,
    StaleActivityContext,
)
from mkbot.domain.models import ActivityRequest
from mkbot.memory.retrieval import match, terms
from mkbot.runtime import plan_reading
from mkbot.runtime.clock import timestamp
from mkbot.runtime.lifecycle import audit
from mkbot.runtime.personal_plans import PersonalPlans
from mkbot.runtime.plan_changes import PlanChanges
from mkbot.runtime.plan_followup import PlanFollowup
from mkbot.runtime.planning import ManualPlan, PlanEdit, PlanOutcome, PlanPromise, PlanProposal
from mkbot.runtime.scheduling import SchedulerSettings
from mkbot.storage.database import encode

if TYPE_CHECKING:
    from mkbot.runtime.kernel import Kernel

PLAN_EXCERPT_CHARS = 500


def _plan_excerpt(text, query, words):
    width = PLAN_EXCERPT_CHARS
    last = len(text) - width
    start = 0
    if words:
        # 窗口相互重叠，跨越切点的交付标准仍能连贯呈现。等分时沿用原文靠前的部分。
        offsets = [*range(0, last, width // 2), last]
        start = max(
            offsets,
            key=lambda offset: match(text[offset : offset + width], query, words)["relevance"],
        )
    return ("…" if start else "") + text[start : start + width] + ("…" if start < last else "")


class PlanService:
    def __init__(self, kernel: Kernel) -> None:
        self.k, self.db, self.clock = kernel, kernel.db, kernel.clock
        self.followup = PlanFollowup(kernel)
        self.changes = PlanChanges(kernel)
        self.personal = PersonalPlans(kernel)

    def settings(self) -> SchedulerSettings:
        return SchedulerSettings.model_validate(self.k.config.get("scheduler")["content"])

    def get(self, plan_id: str) -> dict:
        with self.db.read() as tx:
            rows = self.db.rows("SELECT * FROM activity_plans WHERE activity_id=?", (plan_id,))
            if not rows:
                raise NotFound("目标不存在")
            runs = self.db.rows(
                "SELECT a.id,a.status,a.due_at,a.created_at,j.status AS scheduler_status,j.reason "
                "FROM plan_runs r JOIN activities a ON a.id=r.activity_id "
                "LEFT JOIN scheduler_jobs j ON j.activity_id=a.id WHERE r.plan_id=? "
                "ORDER BY a.rowid DESC",
                (plan_id,),
            )
            return (
                self.k.activities.get(plan_id)
                | rows[0]
                | {"runs": runs}
                | self.followup.details_in(tx, plan_id)
                | {"feedback": self.k.commitments.details_in(tx, plan_id)}
            )

    def list(self) -> list[dict]:
        return [
            self.get(row["activity_id"])
            for row in self.db.rows(
                "SELECT p.activity_id FROM activity_plans p "
                "JOIN activities a ON a.id=p.activity_id "
                "ORDER BY a.updated_at DESC,a.rowid DESC LIMIT 200"
            )
        ]

    def _validate_due(self, due_at, *, model: bool, now=None) -> None:
        if due_at is None:
            return
        minimum = (now or self.clock.now()) + timedelta(
            seconds=self.settings().minimum_plan_interval_seconds if model else 0
        )
        if due_at < minimum:
            raise Conflict("下一步执行时间过早，请保留计划间隔")

    def _restore_promise_in(self, tx, plan_id, activity_id, request):
        item = self.get(plan_id)
        if item["status"] not in ("waiting", "paused") or not item["announcement_text"]:
            raise Conflict("原承诺已结束或依据失效，不能再次告知")
        if (
            request.goal != item["goal"]
            or request.acceptance_criteria != item["acceptance_criteria"]
            or request.beneficiary_id != item["beneficiary_id"]
            or request.completion_mode != item["completion_mode"]
            or timestamp(request.deadline_at) != item["deadline_at"]
        ):
            raise Conflict("本轮已有未告知承诺，请沿用原约定；不能重新建一份不同的承诺")
        if request.deadline_at <= self.clock.now():
            raise Conflict("尚未告知的承诺已超过原截止时间，需要取消后重新约定")
        receipt = item["announcement"]
        if receipt and receipt["status"] in ("sent", "sending", "unknown", "failed"):
            raise Conflict("原承诺已有发送记录，请核对或重试原投递，不能重新生成告知")
        self.k.memory.inherit_context_in(tx, activity_id, plan_id)
        if receipt and receipt["status"] == "cancelled":
            tx.execute(
                "UPDATE activity_plans SET announcement_delivery_id=NULL WHERE activity_id=?",
                (plan_id,),
            )
        self.k.scheduler._store_decision_in(
            tx, activity_id, "promise", {"text": item["announcement_text"], "plan_id": plan_id}
        )
        return self.get(plan_id)

    def create(
        self,
        request: PlanProposal,
        *,
        activity_id: str | None = None,
        key: str | None = None,
        on_create=None,
    ) -> dict:
        settings = self.settings()
        is_promise = isinstance(request, PlanPromise)
        if is_promise and not activity_id:
            raise Conflict("角色承诺必须来自实际对话；人工登记请使用手动目标入口")
        if activity_id:
            self.k.assert_context(activity_id)
            if not key or len(key) > 200:
                raise ValueError("创建目标需要稳定的工具调用键")
        with self.db.transaction() as tx:
            if activity_id:
                self.k.lifecycle.check_admission(tx, activity_id)
                found = tx.execute(
                    "SELECT activity_id FROM activity_plans WHERE creator_id=? AND creation_key=?",
                    (activity_id, key),
                ).fetchone()
                if found:
                    if is_promise:
                        return self._restore_promise_in(tx, found[0], activity_id, request)
                    return self.get(found[0])
                if is_promise:
                    pending = tx.execute(
                        "SELECT p.activity_id FROM activity_plans p "
                        "JOIN activities a ON a.id=p.activity_id WHERE p.creator_id=? "
                        "AND p.announcement_text!='' AND a.status IN ('waiting','paused')",
                        (activity_id,),
                    ).fetchone()
                    if pending:
                        return self._restore_promise_in(tx, pending[0], activity_id, request)
            self._validate_due(request.due_at, model=bool(activity_id))
            count = tx.execute(
                "SELECT count(*) FROM activity_plans p JOIN activities a ON a.id=p.activity_id "
                "WHERE a.status NOT IN ('completed','cancelled','failed')"
            ).fetchone()[0]
            if count >= settings.max_open_plans:
                raise AdmissionDenied("未结束目标数量已到上限，请先收尾已有目标")
            conversation = request.conversation_id if isinstance(request, ManualPlan) else None
            if activity_id:
                parent = tx.execute(
                    "SELECT * FROM activities WHERE id=?", (activity_id,)
                ).fetchone()
                conversation = parent["conversation_id"]
                count = tx.execute(
                    "SELECT count(*) FROM activity_plans p JOIN activities a ON a.id=p.activity_id "
                    "WHERE a.root_id=?",
                    (parent["root_id"],),
                ).fetchone()[0]
                if count >= settings.max_plans_per_root:
                    raise AdmissionDenied("此根活动创建的目标已到上限，取消目标不会恢复此额度")
            data, dependencies = self.followup.validate_in(tx, request, conversation)
            if (
                isinstance(request, ManualPlan)
                and data["beneficiary_id"]
                and not data["commitment_note"].strip()
            ):
                raise Conflict("人工登记承诺需要说明实际约定，不能仅填一个人物编号")
            if is_promise:
                if not tx.execute(
                    "SELECT 1 FROM scheduler_jobs j JOIN inbox_leases l ON "
                    "l.activity_id=j.activity_id "
                    "JOIN events e ON e.id=l.event_id WHERE j.activity_id=? AND j.lane='chat' "
                    "AND e.source||'/'||e.sender_id=? AND e.conversation_id=?",
                    (activity_id, request.beneficiary_id, conversation),
                ).fetchone():
                    raise Conflict("只能向本轮实际参与对话的人作出承诺")
                due_at = request.due_at or self.clock.now() + timedelta(
                    seconds=settings.minimum_plan_interval_seconds
                )
                if request.deadline_at <= self.clock.now() or request.deadline_at < due_at:
                    raise Conflict("新承诺的截止时间必须在未来，且不早于首次跟进")
                request = request.model_copy(update={"due_at": due_at})
            plan_id = self.k.activities.create_in(
                tx,
                ActivityRequest(
                    kind="long_term_goal",
                    goal=request.goal,
                    origin="autonomous" if activity_id else "operator",
                    conversation_id=conversation,
                    parent_id=activity_id,
                    due_at=request.due_at,
                    priority=request.priority,
                ),
            )
            tx.execute("UPDATE activities SET status='waiting' WHERE id=?", (plan_id,))
            tx.execute(
                "INSERT INTO activity_plans(activity_id,next_step,creator_id,creation_key) "
                "VALUES(?,?,?,?)",
                (plan_id, request.next_step, activity_id, key),
            )
            self.followup.save_in(tx, plan_id, data, dependencies)
            if activity_id:
                self.k.memory.inherit_context_in(tx, activity_id, plan_id)
            if is_promise:
                zone = self.k.body.settings().timezone
                deadline = request.deadline_at.astimezone(ZoneInfo(zone))
                introduction = (
                    "我答应你："
                    if request.beneficiary_id == "internal-console/operator"
                    else f"我答应 {request.beneficiary_id.split('/', 1)[1]}："
                )
                text = (
                    f"{introduction}{request.goal}\n"
                    f"交付标准：{request.acceptance_criteria}\n"
                    f"截止时间：{deadline:%Y-%m-%d %H:%M:%S}（{zone}，UTC{deadline:%z}）"
                )
                tx.execute(
                    "UPDATE activity_plans SET announcement_text=? WHERE activity_id=?",
                    (text, plan_id),
                )
                self.k.scheduler._store_decision_in(
                    tx, activity_id, "promise", {"text": text, "plan_id": plan_id}
                )
            if on_create:
                on_create(tx, plan_id)
            audit(
                tx,
                "plan.created",
                plan_id,
                {"creator_id": activity_id},
                timestamp(self.clock.now()),
            )
        self.k.notify()
        return self.get(plan_id)

    def edit(self, plan_id: str, request: PlanEdit, *, on_edit=None) -> dict:
        self.reconcile()
        now = timestamp(self.clock.now())
        with self.db.transaction() as tx:
            item = self.get(plan_id)
            if item["version"] != request.expected_version:
                raise Conflict("目标版本已变化，请刷新后编辑")
            if request.due_at and timestamp(request.due_at) != item["due_at"]:
                self._validate_due(request.due_at, model=False)
            if item["status"] in ("completed", "cancelled", "failed"):
                raise Conflict("已结束目标不能重新开启")
            if (
                request.goal != item["goal"]
                and tx.execute(
                    "SELECT 1 FROM curiosity_questions WHERE plan_id=?", (plan_id,)
                ).fetchone()
            ):
                raise Conflict("探索问题不能通过改名替换；请保留原记录并登记新的问题")
            if tx.execute(
                "SELECT 1 FROM plan_runs WHERE plan_id=? AND applied=0", (plan_id,)
            ).fetchone():
                raise Conflict("该目标还有未收尾的执行，请先完成或核对该轮活动")
            if (
                request.status != "cancelled"
                and tx.execute(
                    "SELECT 1 FROM plan_changes WHERE plan_id=? AND status IN "
                    "('pending','cancelling')",
                    (plan_id,),
                ).fetchone()
            ):
                raise Conflict("承诺变更尚未结束，请先处理或撤回提议")
            invalidated = tx.execute(
                "SELECT 1 FROM context_invalidations WHERE activity_id=?", (plan_id,)
            ).fetchone()
            if invalidated:
                if request.status != "cancelled":
                    raise Conflict("目标依据已失效，只能取消；请根据有效资料重新建立目标")
                # 取消不能把已清除的私人资料写回来。
                request = request.model_copy(
                    update={
                        "goal": item["goal"],
                        "next_step": item["next_step"],
                        "progress": "",
                        "completion_note": "",
                        "completion_receipt": "",
                    }
                )
                data = {key: item[key] for key in self.followup.metadata}
                dependencies = item["depends_on"]
            else:
                data, dependencies = self.followup.validate_in(
                    tx, request, item["conversation_id"], plan_id=plan_id, previous=item
                )
            if (
                data["beneficiary_id"]
                and not item["announcement_text"]
                and not data["commitment_note"].strip()
            ):
                raise Conflict("人工登记承诺需要说明实际约定")
            if item["fulfillment_delivery_id"] and request.status not in ("cancelled", "completed"):
                raise Conflict("本目标已有交付，请先核对或重试原投递；不能重做一轮来替代回执")
            self.followup.save_in(tx, plan_id, data, dependencies)
            if request.status == "completed":
                if any(d["blocker"] for d in self.followup.dependencies_in(tx, plan_id)):
                    raise Conflict("前置目标尚未满足，不能确认完成")
                if self.followup.blockers_in(tx, plan_id):
                    raise Conflict("仍有未核对的告知或投递，不能用人工完成覆盖未知结果")
                if data["completion_mode"] != "reported" and not request.completion_note.strip():
                    raise Conflict("人工确认完成需要填写核实依据")
                if (
                    "delivered" in data["completion_mode"]
                    and not request.completion_receipt.strip()
                ):
                    raise Conflict("人工确认交付需要填写外部回执或对方确认记录")
                self.followup.inherit_dependencies_in(tx, plan_id)
            if request.status == "cancelled":
                self.changes.close_for_plan_in(tx, plan_id, "管理员取消原目标")
                # 尚未发送的草稿可以确定取消；已在途或未知的发送仍须按原回执核对。
                tx.execute(
                    "UPDATE deliveries SET status='cancelled',updated_at=? WHERE status='pending' "
                    "AND (id IN (?,?) OR activity_id IN (SELECT activity_id FROM "
                    "plan_runs WHERE plan_id=?))",
                    (
                        now,
                        item["announcement_delivery_id"],
                        item["fulfillment_delivery_id"],
                        plan_id,
                    ),
                )
            tx.execute(
                "UPDATE activities SET "
                "goal=?,status=?,due_at=?,version=version+1,updated_at=?,priority=? "
                "WHERE id=?",
                (
                    request.goal,
                    request.status,
                    timestamp(request.due_at) if request.due_at else None,
                    now,
                    request.priority
                    if "priority" in request.model_fields_set
                    else item["priority"],
                    plan_id,
                ),
            )
            tx.execute(
                "UPDATE activity_plans SET "
                "next_step=?,progress=?,completion_note=?,completion_receipt=?,"
                "progress_terms_revision=CASE WHEN progress!=? THEN terms_revision "
                "ELSE progress_terms_revision END WHERE activity_id=?",
                (
                    request.next_step,
                    request.progress,
                    request.completion_note,
                    request.completion_receipt,
                    request.progress,
                    plan_id,
                ),
            )
            if on_edit:
                on_edit(tx, plan_id)
            audit(tx, "plan.edited", plan_id, {"status": request.status}, now)
        self.k.notify()
        return self.get(plan_id)

    @staticmethod
    def _quoted_plans(tx, audience, delivery_ids):
        cited = {}
        if delivery_ids:
            for row in tx.execute(
                "SELECT d.id,coalesce(p.activity_id,c.plan_id,r.plan_id) AS plan_id "
                "FROM deliveries d LEFT JOIN activity_plans p "
                "ON d.id=p.announcement_delivery_id OR d.id=p.fulfillment_delivery_id "
                "LEFT JOIN plan_changes c ON c.notice_delivery_id=d.id "
                "LEFT JOIN plan_runs r ON r.activity_id=d.activity_id "
                "AND r.plan_id=json_extract(d.payload,'$.plan_progress_id') "
                "WHERE d.conversation_id=? AND d.status='sent' "
                "AND d.id IN (SELECT value FROM json_each(?)) "
                "ORDER BY d.rowid",
                (audience, encode(delivery_ids)),
            ):
                if row["plan_id"]:
                    cited.setdefault(row["plan_id"], []).append("delivery:" + row["id"])
        return cited

    @staticmethod
    def _context_candidates(tx, activity_id, audience, query, words, cited):
        rows = tx.execute(
            "SELECT a.id,a.goal,p.acceptance_criteria,p.next_step,p.beneficiary_id,"
            "a.id IN (SELECT plan_id FROM plan_runs WHERE activity_id=?) AS own_run "
            "FROM activity_plans p JOIN activities a ON a.id=p.activity_id "
            "WHERE a.conversation_id IS ? AND a.status IN ('waiting','paused') AND "
            "NOT EXISTS (SELECT 1 FROM context_invalidations c WHERE c.activity_id=a.id) "
            "ORDER BY own_run DESC,a.updated_at DESC,a.rowid DESC",
            (activity_id, audience),
        )
        if not words and not cited:
            return rows
        senders = {
            row[0]
            for row in tx.execute(
                "SELECT DISTINCT e.source||'/'||e.sender_id FROM inbox_leases l "
                "JOIN events e ON e.id=l.event_id "
                "WHERE l.activity_id=? AND e.conversation_id=? AND NOT EXISTS "
                "(SELECT 1 FROM memory_suppression WHERE source_id='event:'||e.id)",
                (activity_id, audience),
            )
        }

        def relevance(row):
            text = "\n".join((row["goal"], row["acceptance_criteria"], row["next_step"]))
            score = match(text, query, words)["relevance"]
            return (
                row["own_run"],
                row["id"] in cited,
                score,
                bool(score and row["beneficiary_id"] in senders),
            )

        return sorted(rows, key=relevance, reverse=True)

    def context(
        self, activity_id: str, *, query: str = "", quoted_deliveries=(), preferred=()
    ) -> list[dict]:
        """自己的目标进入自己的空闲上下文；私聊计划仅在原会话中出现。"""
        with self.db.transaction() as tx:
            self.k.lifecycle.check_admission(tx, activity_id)
            audience = tx.execute(
                "SELECT conversation_id FROM activities WHERE id=?", (activity_id,)
            ).fetchone()[0]
            cited = self._quoted_plans(tx, audience, quoted_deliveries)
            words = terms(query)
            result = []
            candidates = self._context_candidates(tx, activity_id, audience, query, words, cited)
            if preferred:
                candidates = sorted(candidates, key=lambda row: row["id"] not in preferred)
            for row in candidates:
                if len(result) == 5:
                    break
                try:
                    self.k.memory.inherit_context_in(tx, row["id"], activity_id)
                    self.k.memory.select_activity_scope_in(tx, row["id"], activity_id)
                except ContextInvalidated:
                    continue
                details = self.get(row["id"])
                result.append(
                    {
                        key: details[key]
                        for key in (
                            "id",
                            "version",
                            "terms_revision",
                            "progress_terms_revision",
                            "goal",
                            "status",
                            "due_at",
                            "next_step",
                            "progress",
                            "last_result",
                            "deadline_at",
                            "priority",
                            "acceptance_criteria",
                            "completion_mode",
                            "beneficiary_id",
                            "blockers",
                            "overdue",
                            "evidence",
                            "announcement",
                            "fulfillment",
                            "notices",
                        )
                    }
                )
                # 前置结果仅在已正式选入后可复用，未完成的前置文字不进入资料上下文。
                result[-1]["prerequisites"] = [
                    {
                        "id": d["id"],
                        "version": d["snapshot_version"],
                        "goal": d["goal"][:400],
                        "progress": d["progress"][:800],
                        "last_result": d["last_result"][:800],
                    }
                    for d in details["dependencies"]
                    if d["snapshot_version"] is not None and not d["blocker"]
                ][:3]
                entry = result[-1]
                if row["own_run"]:
                    if choice := self.personal.for_run_in(tx, activity_id):
                        entry["scheduling_choice"] = choice
                    if entry["terms_revision"] == entry["progress_terms_revision"] and (
                        stop := plan_reading.previous_stop_in(self.k, tx, activity_id)
                    ):
                        entry["previous_reading_stop"] = stop
                if row["id"] in cited:
                    entry["quoted_sources"] = cited[row["id"]]
                question = tx.execute(
                    "SELECT revision FROM curiosity_questions WHERE plan_id=?", (row["id"],)
                ).fetchone()
                if question:
                    entry["curiosity"] = {
                        "question_id": row["id"],
                        "revision": question[0],
                        "finish_with": "curiosity__record",
                    }
                entry["changes"] = self.changes.context_in(tx, row["id"])
                entry["execution_budget"] = self.k.root_budgets.runtime(row["id"])
                entry["prerequisites_omitted"] = len(details["dependencies"]) > len(
                    entry["prerequisites"]
                )
                entry["evidence"] = entry["evidence"][-10:]
                if not row["own_run"]:
                    for source in entry["evidence"]:
                        source.pop("read", None)
                        source.pop("name", None)
                for name in ("announcement", "fulfillment"):
                    if entry[name]:
                        entry[name] = {key: entry[name][key] for key in ("id", "status", "sent_at")}
                entry["notices"] = [
                    {key: notice[key] for key in ("id", "status", "sent_at")}
                    for notice in entry["notices"][-3:]
                ]
                # 保留当前执行目标的完整标准；其他目标只提供摘要，避免待办堆积撑大主会话。
                if not tx.execute(
                    "SELECT 1 FROM plan_runs WHERE activity_id=? AND plan_id=?",
                    (activity_id, row["id"]),
                ).fetchone():
                    for name in (
                        "goal",
                        "next_step",
                        "progress",
                        "last_result",
                        "acceptance_criteria",
                    ):
                        if len(entry[name]) > PLAN_EXCERPT_CHARS:
                            entry[name] = _plan_excerpt(entry[name], query, words)
                            entry["summary_truncated"] = True
            return result

    def schedule_next(self, plan_id: str, expected_version: int) -> dict:
        """管理者明确安排下一轮；仍沿用目标编辑和原调度约束。"""
        item = self.get(plan_id)
        return self.edit(
            plan_id,
            PlanEdit(
                goal=item["goal"],
                next_step=item["next_step"],
                progress=item["progress"],
                status="waiting",
                expected_version=expected_version,
                due_at=self.clock.now() + timedelta(seconds=1),
            ),
        )

    def next_at(self) -> str | None:
        with self.db.read() as tx:
            for row in tx.execute(
                "SELECT a.id,a.due_at FROM activity_plans p JOIN activities a ON "
                "a.id=p.activity_id "
                "WHERE a.status='waiting' AND a.due_at IS NOT NULL AND NOT EXISTS "
                "(SELECT 1 FROM plan_runs r WHERE r.plan_id=a.id AND r.applied=0) ORDER BY a.due_at"
            ).fetchall():
                if not self.followup.blockers_in(tx, row["id"]):
                    return row["due_at"]
        return None

    def dispatch_due(self) -> None:
        now = timestamp(self.clock.now())
        settings = self.settings()
        with self.db.transaction() as tx:
            self.k.lifecycle.check_admission(tx)
            if (
                self.k.lifecycle.state()["phase"] != "awake"
                or not settings.enabled
                or not settings.run_plans
            ):
                return
            rows = tx.execute(
                "SELECT a.*,p.next_step FROM activity_plans p "
                "JOIN activities a ON a.id=p.activity_id "
                "WHERE a.status='waiting' AND a.due_at<=? AND NOT EXISTS "
                "(SELECT 1 FROM plan_runs r WHERE r.plan_id=a.id AND r.applied=0)",
                (now,),
            ).fetchall()
            for row in rows:
                if self.followup.blockers_in(tx, row["id"]):
                    continue
                reason = None
                if tx.execute(
                    "SELECT 1 FROM work w JOIN activities a ON a.id=w.activity_id "
                    "WHERE a.root_id=? AND w.status IN ('running','unknown')",
                    (row["root_id"],),
                ).fetchone():
                    reason = "同一根活动尚有在途或未知结果，请先核对后重新安排"
                try:
                    self.k.memory._assert_context(tx, row["id"])
                    self.followup.inherit_dependencies_in(tx, row["id"])
                except ContextInvalidated:
                    reason = "目标依据已变化，等待核对"
                runs = tx.execute(
                    "SELECT count(*) FROM plan_runs WHERE plan_id=?", (row["id"],)
                ).fetchone()[0]
                run_limit = self.k.root_budgets.ensure_plan_in(
                    tx, row["id"], settings.max_runs_per_plan
                )
                if runs >= run_limit:
                    reason = "此目标的执行轮数已到上限"
                    self.k.root_budgets.record_block_in(
                        tx,
                        row["id"],
                        BudgetExceeded(
                            reason,
                            scope="plan:" + row["id"],
                            metric="plan_runs",
                            limit=run_limit,
                            used=runs,
                            requested=1,
                        ),
                    )
                if reason:
                    tx.execute(
                        "UPDATE activities SET status='paused',due_at=NULL,version=version+1,"
                        "updated_at=? WHERE id=?",
                        (now, row["id"]),
                    )
                    tx.execute(
                        "UPDATE activity_plans SET last_result=? WHERE activity_id=?",
                        (reason, row["id"]),
                    )
                    audit(tx, "plan.held", row["id"], {"reason": reason}, now)
                    continue
                child = self.k.activities.create_in(
                    tx,
                    ActivityRequest(
                        kind="plan_step",
                        goal="推进已有目标：" + row["goal"],
                        origin="autonomous",
                        conversation_id=row["conversation_id"],
                        parent_id=row["id"],
                        priority=row["priority"],
                    ),
                )
                self.k.memory.inherit_context_in(tx, row["id"], child)
                tx.execute(
                    "INSERT INTO plan_runs(activity_id,plan_id) VALUES(?,?)", (child, row["id"])
                )
                tx.execute(
                    "UPDATE personal_schedules SET run_id=? WHERE plan_id=? AND planned_version=?",
                    (child, row["id"], row["version"]),
                )
                tx.execute(
                    "UPDATE activities SET due_at=NULL,version=version+1,updated_at=? WHERE id=?",
                    (now, row["id"]),
                )
                audit(
                    tx, "plan.dispatched", row["id"], {"activity_id": child, "run": runs + 1}, now
                )

    def choose(self, activity_id: str, outcome: PlanOutcome, *, on_choose=None) -> dict:
        self._validate_due(outcome.due_at, model=True)
        self.k.assert_context(activity_id)
        with self.db.transaction() as tx:
            row = tx.execute(
                "SELECT plan_id FROM plan_runs WHERE activity_id=? AND applied=0", (activity_id,)
            ).fetchone()
            if not row:
                raise Conflict("只能在当前目标的执行活动中保存进度")
            plan_id = row["plan_id"]
            plan = self.get(plan_id)
            if tx.execute(
                "SELECT 1 FROM plan_changes WHERE plan_id=? AND status IN ('pending','cancelling')",
                (plan_id,),
            ).fetchone():
                raise Conflict("本承诺正在变更，需先处理原提议")
            if any(d["blocker"] for d in plan["dependencies"]):
                raise Conflict("前置目标发生变化，需要先核对")
            if outcome.delivery_text.strip() and not plan["conversation_id"]:
                raise Conflict("内部目标没有可以发送进展的会话。请省略 delivery_text，保存本轮记录")
            self.followup.record_evidence_in(tx, plan_id, activity_id, outcome.evidence_refs)
            if outcome.decision == "completed":
                if (
                    not on_choose
                    and tx.execute(
                        "SELECT 1 FROM curiosity_questions WHERE plan_id=?", (plan_id,)
                    ).fetchone()
                ):
                    raise Conflict("探索问题请使用 curiosity__record 保存有来源的收获后结束")
                if "evidence" in plan["completion_mode"] and not any(
                    e["valid"] for e in self.followup.evidence_summary_in(tx, plan_id)
                ):
                    raise Conflict("本目标需要成功工具观察或产物回执，不能仅报告完成")
                if "delivered" in plan["completion_mode"] and not outcome.delivery_text.strip():
                    raise Conflict("需要填写实际交付给原会话的内容，并等待发送回执")
            if (
                plan["beneficiary_id"]
                and outcome.due_at
                and plan["deadline_at"]
                and timestamp(outcome.due_at) > plan["deadline_at"]
                and not outcome.delivery_text.strip()
            ):
                raise Conflict(
                    "承诺将在截止时间后跟进，需要同时告知对方实际进度；截止时间不会自动改写"
                )
            if on_choose:
                on_choose(tx, plan_id)
            self.k.scheduler._store_decision_in(
                tx, activity_id, "plan", outcome.model_dump(mode="json")
            )
        return {"accepted": True, "end_activity": True}

    def delivery_payload(self, activity_id: str, text: str) -> dict:
        payload = {"text": text}
        decision = self.k.scheduler.decision(activity_id)
        if decision and decision["kind"] == "promise":
            payload["plan_announcement_id"] = decision["data"]["plan_id"]
        elif decision and decision["kind"] == "plan_change":
            change = self.changes.get(decision["data"]["change_id"])
            if change["creator_id"] != activity_id or change["status"] not in (
                "pending",
                "cancelling",
            ):
                raise Conflict("本轮承诺变更已经结束，不能发送旧提议")
            payload["plan_change_id"] = change["id"]
        elif decision and decision["kind"] == "plan":
            row = self.db.rows("SELECT plan_id FROM plan_runs WHERE activity_id=?", (activity_id,))[
                0
            ]
            name = (
                "plan_fulfillment_id"
                if decision["data"]["decision"] == "completed"
                else "plan_progress_id"
            )
            payload[name] = row["plan_id"]
        return payload

    def finish_in(self, tx, activity_id: str, outcome: PlanOutcome | None) -> bool | None:
        row = tx.execute(
            "SELECT * FROM plan_runs WHERE activity_id=? AND applied=0", (activity_id,)
        ).fetchone()
        if not row:
            return
        plan_id, now = row["plan_id"], timestamp(self.clock.now())
        valid = True
        if outcome:
            try:
                self.k.memory._assert_context(tx, plan_id)
                self.k.memory.inherit_context_in(tx, activity_id, plan_id)
            except StaleActivityContext:
                outcome, valid = None, False
            except ContextInvalidated:
                self.k.memory._invalidate_activities(
                    tx, {activity_id, plan_id}, "目标收尾时发现依据已失效"
                )
                outcome, valid = None, False
        if outcome:
            previous = tx.execute(
                "SELECT * FROM activity_plans WHERE activity_id=?", (plan_id,)
            ).fetchone()
            status = {"continue": "waiting", "pause": "paused"}.get(
                outcome.decision, outcome.decision
            )
            due = timestamp(outcome.due_at) if outcome.due_at else None
            if due and due <= now:
                status, due = "paused", None
            unchanged = (
                outcome.decision == "continue"
                and outcome.progress.strip() == previous["progress"].strip()
                and outcome.next_step.strip() == previous["next_step"].strip()
            )
            result = outcome.result
            if outcome.decision == "completed" and "delivered" in previous["completion_mode"]:
                delivery = tx.execute(
                    "SELECT id FROM deliveries WHERE activity_id=? AND "
                    "json_extract(payload,'$.plan_fulfillment_id')=? "
                    "AND json_extract(payload,'$.text')=? AND status!='cancelled' "
                    "ORDER BY rowid DESC LIMIT 1",
                    (activity_id, plan_id, outcome.delivery_text),
                ).fetchone()
                status, due = "waiting" if delivery else "paused", None
                if delivery:
                    tx.execute(
                        "UPDATE activity_plans SET fulfillment_delivery_id=? WHERE activity_id=?",
                        (delivery[0], plan_id),
                    )
                else:
                    result += "\n没有可核对的交付，等待人工检查本轮执行。"
                    valid = False
            if unchanged:
                status, due = "paused", None
                result += "\n进度和下一步均未变化，已停止自动重复安排。"
            tx.execute(
                "UPDATE activity_plans SET next_step=?,progress=?,last_result=?,"
                "progress_terms_revision=terms_revision "
                "WHERE activity_id=?",
                (outcome.next_step, outcome.progress, result, plan_id),
            )
        else:
            status, due = "paused", None
            tx.execute(
                "UPDATE activity_plans SET last_result=? WHERE activity_id=?",
                ("本轮已结束但未提交有效的下一步，等待安排", plan_id),
            )
        tx.execute(
            "UPDATE activities SET status=?,due_at=?,version=version+1,updated_at=? WHERE id=?",
            (status, due, now, plan_id),
        )
        tx.execute("UPDATE plan_runs SET applied=1 WHERE activity_id=?", (activity_id,))
        audit(tx, "plan.progressed", plan_id, {"activity_id": activity_id, "status": status}, now)
        return valid

    def reconcile(self) -> None:
        with self.db.transaction() as tx:
            for row in tx.execute(
                "SELECT r.activity_id FROM plan_runs r JOIN activities a ON a.id=r.activity_id "
                "WHERE r.applied=0 AND a.status IN ('cancelled','failed')"
            ).fetchall():
                self.finish_in(tx, row[0], None)
            self.changes.reconcile_in(tx)
            self.followup.reconcile_in(tx)

    def retry_delivery(self, plan_id: str, delivery_id: str) -> dict:
        if self.changes.retry(plan_id, delivery_id):
            return self.get(plan_id)
        item = self.get(plan_id)
        delivery = self.k.outbox.get(delivery_id)
        if delivery_id not in (item["announcement_delivery_id"], item["fulfillment_delivery_id"]):
            if not any(run["id"] == delivery["activity_id"] for run in item["runs"]):
                raise Conflict("投递不属于此目标")
        if item["status"] in ("completed", "cancelled", "failed"):
            raise Conflict("已结束目标不能重新发送")
        self.k.assert_context(delivery["activity_id"])
        self.k.outbox.retry(delivery_id)
        self.k.notify()
        return self.get(plan_id)
