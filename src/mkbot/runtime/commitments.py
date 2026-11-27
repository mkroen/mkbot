"""按人物回顾承诺、接收真实反馈，并在原根预算下继续修改。"""

from __future__ import annotations

from datetime import datetime, timedelta
from hashlib import sha256
from uuid import uuid4
from zoneinfo import ZoneInfo

from mkbot.domain.errors import AdmissionDenied, Conflict, ContextInvalidated, NotFound
from mkbot.domain.models import ActivityRequest, InboundEvent
from mkbot.runtime.clock import timestamp
from mkbot.runtime.lifecycle import audit
from mkbot.storage.database import encode

FEEDBACK_LABELS = {"received": "已收到", "satisfied": "满意", "needs_changes": "需要修改"}
TERMINAL = ("completed", "cancelled", "failed")


class Commitments:
    def __init__(self, kernel):
        self.k, self.db = kernel, kernel.db

    @staticmethod
    def _plan(tx, plan_id):
        row = tx.execute(
            "SELECT a.*,p.* FROM activities a JOIN activity_plans p ON p.activity_id=a.id "
            "WHERE a.id=?",
            (plan_id,),
        ).fetchone()
        if not row:
            raise NotFound("约定目标不存在")
        return dict(row)

    @staticmethod
    def _fingerprint(request):
        return sha256(encode(request.model_dump(mode="json")).encode()).hexdigest()

    @staticmethod
    def _valid(tx, row):
        return (
            row
            and not row["redacted"]
            and not tx.execute(
                "SELECT 1 FROM memory_suppression WHERE source_id=?", (row["source_ref"],)
            ).fetchone()
        )

    def _latest(self, tx, plan):
        return tx.execute(
            "SELECT * FROM commitment_feedback f WHERE plan_id=? AND terms_revision=? "
            "AND kind!='received' AND redacted=0 AND NOT EXISTS "
            "(SELECT 1 FROM memory_suppression s WHERE s.source_id=f.source_ref) "
            "ORDER BY revision DESC LIMIT 1",
            (plan["id"], plan["terms_revision"]),
        ).fetchone()

    def details_in(self, tx, plan_id):
        plan = self._plan(tx, plan_id)
        history = [
            dict(row)
            for row in tx.execute(
                "SELECT id,kind,note,actor_kind,source_ref,event_id,delivery_id,terms_revision,"
                "revision,created_at,redacted,resolved_by FROM commitment_feedback "
                "WHERE plan_id=? ORDER BY revision DESC LIMIT 20",
                (plan_id,),
            )
        ]
        latest = self._latest(tx, plan)
        resolved = (
            tx.execute(
                "SELECT * FROM commitment_feedback WHERE id=?", (latest["resolved_by"],)
            ).fetchone()
            if latest and latest["resolved_by"]
            else None
        )
        followups = [
            dict(row)
            for row in tx.execute(
                "SELECT r.plan_id,r.feedback_id,a.goal,a.status,a.conversation_id,a.version FROM "
                "commitment_followups r JOIN commitment_feedback f ON f.id=r.feedback_id "
                "JOIN activities a ON a.id=r.plan_id WHERE f.plan_id=? ORDER BY a.rowid DESC",
                (plan_id,),
            )
        ]
        for child in followups:
            try:
                self.k.memory._assert_context(tx, child["plan_id"])
                child["available"] = True
            except ContextInvalidated:
                child.update(goal="修改任务依据已失效", available=False)
        origin = tx.execute(
            "SELECT r.feedback_id,f.plan_id FROM commitment_followups r JOIN "
            "commitment_feedback f ON f.id=r.feedback_id WHERE r.plan_id=?",
            (plan_id,),
        ).fetchone()
        return {
            "revision": plan["feedback_revision"],
            "history": history,
            "current": dict(latest) if latest else None,
            "needs_changes": bool(
                latest and latest["kind"] == "needs_changes" and not self._valid(tx, resolved)
            ),
            "resolution": dict(resolved) if self._valid(tx, resolved) else None,
            "followups": followups,
            "followup_of": dict(origin) if origin else None,
        }

    def _summary_in(self, tx, plan):
        self.k.memory._assert_context(tx, plan["id"])
        receipt = self.k.plans.followup.receipt_in(tx, plan["fulfillment_delivery_id"])
        announcement = self.k.plans.followup.receipt_in(tx, plan["announcement_delivery_id"])
        feedback = self.details_in(tx, plan["id"])
        return {
            key: plan[key]
            for key in (
                "id",
                "goal",
                "status",
                "version",
                "conversation_id",
                "beneficiary_id",
                "deadline_at",
                "acceptance_criteria",
                "terms_revision",
                "feedback_revision",
            )
        } | {
            "announcement": announcement,
            "manually_registered": bool(plan["commitment_note"] and not plan["announcement_text"]),
            "fulfillment": receipt,
            "operator_completion": bool(plan["completion_receipt"]),
            "delivery_timing": ("late" if receipt["sent_at"] > plan["deadline_at"] else "on_time")
            if receipt and receipt["status"] == "sent" and plan["deadline_at"]
            else None,
            "overdue": bool(
                plan["deadline_at"]
                and plan["deadline_at"] < timestamp(self.k.clock.now())
                and plan["status"] not in TERMINAL
            ),
            "feedback": feedback,
        }

    def for_person_in(self, tx, subject, audience=None, *, limit=20):
        rows = tx.execute(
            "SELECT a.*,p.* FROM activity_plans p JOIN activities a ON a.id=p.activity_id "
            "WHERE p.beneficiary_id=? AND (? IS NULL OR a.conversation_id=?) "
            "ORDER BY EXISTS (SELECT 1 FROM commitment_feedback f WHERE f.plan_id=a.id "
            "AND f.terms_revision=p.terms_revision AND f.kind='needs_changes' AND f.redacted=0 "
            "AND NOT EXISTS (SELECT 1 FROM commitment_feedback newer WHERE newer.plan_id=a.id "
            "AND newer.terms_revision=p.terms_revision AND newer.kind!='received' "
            "AND newer.redacted=0 AND newer.revision>f.revision) "
            "AND NOT EXISTS (SELECT 1 FROM commitment_feedback resolved WHERE "
            "resolved.id=f.resolved_by AND resolved.redacted=0)) DESC,"
            "a.status NOT IN ('completed','cancelled','failed') DESC,a.updated_at DESC,"
            "a.rowid DESC LIMIT 100",
            (subject, audience, audience),
        ).fetchall()
        items = []
        for row in rows:
            try:
                items.append(self._summary_in(tx, dict(row)))
            except ContextInvalidated:
                continue
        items.sort(key=lambda x: (not x["feedback"]["needs_changes"], x["status"] in TERMINAL))
        return {"items": items[:limit], "has_more": len(items) > limit or len(rows) == 100}

    def select_in(self, tx, activity_id, plan_id, feedback_ids=(), followups=()):
        plan = self._plan(tx, plan_id)
        if plan["conversation_id"] != self.k.memory._audience(tx, activity_id):
            raise Conflict("约定不属于当前会话")
        parent = tx.execute(
            "SELECT parent_id FROM activities WHERE id=?", (activity_id,)
        ).fetchone()[0]
        if plan_id != parent:
            self.k.memory.select_activity_in(tx, plan_id, activity_id, plan["version"])
        else:
            self.k.memory._inherit_activity_scope_in(tx, plan_id, activity_id)
        detail = self.details_in(tx, plan_id)
        refs = [
            r["source_ref"]
            for r in detail["history"]
            if r["id"] in feedback_ids and self._valid(tx, r)
        ]
        if detail["current"]:
            refs.append(detail["current"]["source_ref"])
        if detail["resolution"]:
            refs.append(detail["resolution"]["source_ref"])
        for child in followups:
            if child["available"] and child["plan_id"] not in (parent, activity_id):
                self.k.memory.select_activity_in(
                    tx, child["plan_id"], activity_id, child["version"]
                )
        self.k.memory.select_sources_in(tx, activity_id, list(dict.fromkeys(refs)))
        tx.execute(
            "INSERT INTO activity_commitment_refs VALUES(?,?,?,?,0) "
            "ON CONFLICT(activity_id,plan_id) DO UPDATE SET terms_revision=excluded.terms_revision,"
            "feedback_revision=excluded.feedback_revision,historical=0",
            (activity_id, plan_id, plan["terms_revision"], plan["feedback_revision"]),
        )

    def context_in(self, tx, activity_id, subject, budget):
        audience = self.k.memory._audience(tx, activity_id)
        data = self.for_person_in(tx, subject, audience, limit=20)
        items = []
        for item in data["items"]:
            feedback = item["feedback"]
            selected_feedback = {
                row["id"]: row for row in feedback["history"][:2] if not row["redacted"]
            }
            if feedback["current"]:
                selected_feedback[feedback["current"]["id"]] = feedback["current"]
            compact = {
                key: item[key]
                for key in (
                    "id",
                    "goal",
                    "status",
                    "version",
                    "terms_revision",
                    "feedback_revision",
                    "deadline_at",
                    "overdue",
                    "delivery_timing",
                    "operator_completion",
                )
            }
            compact.update(
                goal=item["goal"][:300],
                acceptance_criteria=item["acceptance_criteria"][:300],
                announcement_status=(item["announcement"] or {}).get("status")
                or ("operator_registered" if item["manually_registered"] else "not_sent"),
                delivery_status=(item["fulfillment"] or {}).get("status"),
                feedback=[
                    {key: row[key] for key in ("id", "kind", "actor_kind", "source_ref")}
                    | {"note": row["note"][:400]}
                    for row in selected_feedback.values()
                ],
                needs_changes=feedback["needs_changes"],
                followups=[row | {"goal": row["goal"][:100]} for row in feedback["followups"][:3]],
                resolved_by=feedback["resolution"]["id"] if feedback["resolution"] else None,
            )
            size = len(encode(compact))
            if len(items) >= 3 or size > budget:
                continue
            self.select_in(tx, activity_id, item["id"], selected_feedback, compact["followups"])
            budget -= size
            items.append(compact)
        return {
            "items": items,
            "has_more": data["has_more"] or len(items) < len(data["items"]),
        }, budget

    def attention_terms(self, conversation, subject):
        """保留有效承诺的排队权重；最早的相关期限单独用于判断是否打断。"""
        with self.db.read() as tx:
            rows = tx.execute(
                """SELECT a.id,a.status,p.deadline_at FROM activity_plans p
                   JOIN activities a ON a.id=p.activity_id WHERE a.conversation_id=?
                   AND p.beneficiary_id=? AND (a.status NOT IN ('completed','failed','cancelled')
                   OR EXISTS (SELECT 1 FROM commitment_feedback f WHERE f.plan_id=a.id
                   AND f.kind='needs_changes' AND f.terms_revision=p.terms_revision
                   AND f.redacted=0))
                   ORDER BY p.deadline_at IS NULL,p.deadline_at,a.rowid""",
                (conversation, subject),
            )
            for plan in rows:
                try:
                    self.k.memory._assert_context(tx, plan["id"])
                except ContextInvalidated:
                    continue
                if (
                    plan["status"] not in TERMINAL
                    or self.details_in(tx, plan["id"])["needs_changes"]
                ):
                    return self.k.relationships.settings().commitment_bonus, plan["deadline_at"]
        return 0, None

    def attention(self, conversation, participants):
        return max(
            (
                self.attention_terms(conversation, p["source"] + "/" + p["sender"])[0]
                for p in participants
            ),
            default=0,
        )

    def respond(self, plan_id, request, *, conversation_id=None):
        self.k.plans.reconcile()
        with self.db.transaction() as tx:
            plan = self._plan(tx, plan_id)
            self.k.memory._assert_context(tx, plan_id)
            actor = "participant" if conversation_id else "operator"
            if conversation_id and (
                plan["conversation_id"] != conversation_id
                or plan["beneficiary_id"] != "internal-console/operator"
                or not tx.execute(
                    "SELECT 1 FROM chat_conversations WHERE id=?", (conversation_id,)
                ).fetchone()
            ):
                raise Conflict("只能在承诺的原会话由接收者反馈")
            if not conversation_id and not request.note:
                raise ValueError("人工登记反馈需要填写对方实际反馈的依据")
            fingerprint = self._fingerprint(request)
            existing = tx.execute(
                "SELECT * FROM commitment_feedback WHERE plan_id=? AND request_id=?",
                (plan_id, request.request_id),
            ).fetchone()
            if existing:
                if existing["fingerprint"] != fingerprint or existing["actor_kind"] != actor:
                    raise Conflict("同一反馈请求编号不能用于不同内容")
                return self.details_in(tx, plan_id)
            receipt = self.k.plans.followup.receipt_in(tx, plan["fulfillment_delivery_id"])
            if (
                not plan["beneficiary_id"]
                or plan["status"] != "completed"
                or (not receipt or receipt["status"] != "sent")
                and not (actor == "operator" and plan["completion_receipt"])
            ):
                raise Conflict("先核对实际交付；发送决定或运行完成不代表已经送达")
            if request.expected_terms_revision != plan["terms_revision"]:
                raise Conflict("约定版本已变化，请刷新")
            latest = (
                tx.execute(
                    "SELECT * FROM commitment_feedback WHERE plan_id=? AND terms_revision=? "
                    "AND kind=? AND redacted=0 ORDER BY revision DESC LIMIT 1",
                    (plan_id, plan["terms_revision"], request.kind),
                ).fetchone()
                if request.kind == "received"
                else self._latest(tx, plan)
            )
            if (
                latest
                and latest["kind"] == request.kind
                and latest["note"] == request.note
                and latest["actor_kind"] == actor
                and self._valid(tx, latest)
            ):
                return self.details_in(tx, plan_id)
            if request.expected_feedback_revision != plan["feedback_revision"]:
                raise Conflict("反馈已变化，请刷新后再提交")
            feedback_id, event_id = str(uuid4()), None
            text = (
                f"交付反馈：{FEEDBACK_LABELS[request.kind]}\n约定：{plan['goal']}\n"
                f"交付标准：{plan['acceptance_criteria']}\n约定版本：{plan['terms_revision']}"
                + (f"\n说明：{request.note}" if request.note else "")
            )
            if conversation_id:
                event_id = self.k.inbox.receive_in(
                    tx,
                    InboundEvent(
                        source="internal-console",
                        external_id="commitment-feedback:" + feedback_id,
                        sender_id="operator",
                        conversation_id=conversation_id,
                        text=text,
                        directed=True,
                        occurred_at=self.k.clock.now(),
                    ),
                )["id"]
                source = "event:" + event_id
                self.k.memory._source(tx, source)
            else:
                source = self.k.memory._operator_source(
                    tx, "管理员登记：" + text, scope=[plan["conversation_id"]]
                )
            now = timestamp(self.k.clock.now())
            tx.execute(
                "INSERT INTO commitment_feedback(id,plan_id,terms_revision,revision,kind,note,"
                "actor_kind,source_ref,event_id,delivery_id,request_id,fingerprint,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    feedback_id,
                    plan_id,
                    plan["terms_revision"],
                    plan["feedback_revision"] + 1,
                    request.kind,
                    request.note,
                    actor,
                    source,
                    event_id,
                    receipt["id"] if receipt else None,
                    request.request_id,
                    fingerprint,
                    now,
                ),
            )
            tx.execute(
                "UPDATE activity_plans SET feedback_revision=feedback_revision+1 "
                "WHERE activity_id=?",
                (plan_id,),
            )
            if request.kind != "received":
                self._cancel_obsolete_drafts_in(tx, plan_id, feedback_id)
            origin = tx.execute(
                "SELECT feedback_id FROM commitment_followups WHERE plan_id=?", (plan_id,)
            ).fetchone()
            if origin and request.kind != "received":
                tx.execute(
                    "UPDATE commitment_feedback SET resolved_by=? WHERE id=?",
                    (feedback_id if request.kind == "satisfied" else None, origin[0]),
                )
                tx.execute(
                    "UPDATE activity_plans SET feedback_revision=feedback_revision+1 "
                    "WHERE activity_id="
                    "(SELECT plan_id FROM commitment_feedback WHERE id=?)",
                    (origin[0],),
                )
            audit(
                tx,
                "commitment.feedback",
                plan_id,
                {"feedback_id": feedback_id, "kind": request.kind, "actor_kind": actor},
                now,
            )
        self.k.notify()
        with self.db.read() as tx:
            return self.details_in(tx, plan_id)

    def _cancel_obsolete_drafts_in(self, tx, plan_id, current_feedback_id):
        for row in tx.execute(
            "SELECT r.plan_id FROM commitment_followups r JOIN commitment_feedback f "
            "ON f.id=r.feedback_id JOIN activities a ON a.id=r.plan_id "
            "WHERE f.plan_id=? AND f.id!=? AND a.status NOT IN ('completed','cancelled','failed')",
            (plan_id, current_feedback_id),
        ).fetchall():
            child = row[0]
            tx.execute(
                "UPDATE deliveries SET status='cancelled',error='原修改反馈已变化，旧草稿撤销',"
                "updated_at=? WHERE status='pending' AND "
                "(json_extract(payload,'$.plan_announcement_id')=? OR "
                "json_extract(payload,'$.plan_progress_id')=? OR "
                "json_extract(payload,'$.plan_fulfillment_id')=?)",
                (timestamp(self.k.clock.now()), child, child, child),
            )
            tx.execute(
                "UPDATE activity_decisions SET status='invalidated',payload='{}' "
                "WHERE kind='promise' AND status='pending' AND json_extract(payload,'$.plan_id')=?",
                (child,),
            )

    def chat_action(self, delivery_id, conversation):
        with self.db.read() as tx:
            row = tx.execute(
                "SELECT activity_id FROM activity_plans WHERE fulfillment_delivery_id=?",
                (delivery_id,),
            ).fetchone()
            if not row:
                return None
            plan = self._plan(tx, row[0])
            if (
                plan["conversation_id"] != conversation
                or plan["beneficiary_id"] != "internal-console/operator"
            ):
                return None
            try:
                item = self._summary_in(tx, plan)
            except ContextInvalidated:
                return None
            item["can_respond"] = (
                plan["status"] == "completed" and item["fulfillment"]["status"] == "sent"
            )
            return item

    def follow_up(self, request, *, activity_id=None, key=None):
        key = (
            (activity_id + ":" + key)
            if activity_id and key
            else getattr(request, "request_id", None)
        )
        if not key or len(key) > 250:
            raise ValueError("修改任务需要稳定的请求编号")
        fingerprint = self._fingerprint(request)
        with self.db.transaction() as tx:
            feedback = tx.execute(
                "SELECT * FROM commitment_feedback WHERE id=?", (request.feedback_id,)
            ).fetchone()
            if not self._valid(tx, feedback):
                raise Conflict("反馈不存在或已失效")
            plan = self._plan(tx, feedback["plan_id"])
            self.k.memory._assert_context(tx, plan["id"])
            if activity_id:
                self.k.lifecycle.check_admission(tx, activity_id)
                self.k.memory._assert_context(tx, activity_id)
                if plan["conversation_id"] != self.k.memory._audience(tx, activity_id):
                    raise Conflict("不能在其他会话处理这份约定")
            existing = tx.execute(
                "SELECT * FROM commitment_followups WHERE feedback_id=? AND creation_key=?",
                (feedback["id"], key),
            ).fetchone()
            if existing:
                if existing["fingerprint"] != fingerprint:
                    raise Conflict("同一请求编号不能改写修改任务")
                child = self._plan(tx, existing["plan_id"])
                if activity_id:
                    self._restore_notice_in(tx, child, activity_id)
                return self.k.plans.get(child["id"])
            if activity_id:
                pending = tx.execute(
                    "SELECT plan_id FROM commitment_followups WHERE feedback_id=? AND creator_id=?",
                    (feedback["id"], activity_id),
                ).fetchone()
                if pending:
                    child = self._plan(tx, pending[0])
                    if any(
                        child[name] != getattr(request, name)
                        for name in ("goal", "next_step", "acceptance_criteria")
                    ):
                        raise Conflict("本轮已有修改任务，请沿用原修改内容")
                    self._restore_notice_in(tx, child, activity_id)
                    return self.k.plans.get(child["id"])
            detail = self.details_in(tx, plan["id"])
            if (
                not detail["needs_changes"]
                or detail["current"]["id"] != feedback["id"]
                or plan["feedback_revision"] != request.expected_feedback_revision
            ):
                raise Conflict("请使用当前尚待处理的修改反馈")
            if any(
                row["status"] not in ("cancelled", "failed")
                for row in detail["followups"]
                if row["feedback_id"] == feedback["id"]
            ):
                raise Conflict("这份反馈已有未结束或已交付的修改任务，请继续原任务或等待新的反馈")
            if (
                activity_id
                and not tx.execute(
                    "SELECT 1 FROM activity_commitment_refs WHERE activity_id=? AND plan_id=? "
                    "AND historical=0 AND feedback_revision=?",
                    (activity_id, plan["id"], plan["feedback_revision"]),
                ).fetchone()
            ):
                raise Conflict("只能跟进本轮已读取的约定反馈")
            settings = self.k.plans.settings()
            if (
                tx.execute(
                    "SELECT count(*) FROM activity_plans p JOIN activities a ON a.id=p.activity_id "
                    "WHERE a.status NOT IN ('completed','cancelled','failed')"
                ).fetchone()[0]
                >= settings.max_open_plans
            ):
                raise AdmissionDenied("未结束目标已达上限")
            if (
                tx.execute(
                    "SELECT count(*) FROM activity_plans p JOIN activities a ON a.id=p.activity_id "
                    "WHERE a.root_id=?",
                    (plan["root_id"],),
                ).fetchone()[0]
                >= settings.max_plans_per_root
            ):
                raise AdmissionDenied("原根活动创建的目标已达上限，修改任务不能刷新额度")
            due = request.due_at or self.k.clock.now() + timedelta(
                seconds=settings.minimum_plan_interval_seconds
            )
            self.k.plans._validate_due(due, model=bool(activity_id))
            child_id = self.k.activities.create_in(
                tx,
                ActivityRequest(
                    kind="long_term_goal",
                    goal=request.goal,
                    origin="autonomous" if activity_id else "operator",
                    parent_id=plan["id"],
                    conversation_id=plan["conversation_id"],
                    due_at=due,
                    priority=plan["priority"],
                ),
            )
            tx.execute("UPDATE activities SET status='waiting' WHERE id=?", (child_id,))
            zone = self.k.body.settings().timezone
            deadline = datetime.fromisoformat(plan["deadline_at"]).astimezone(ZoneInfo(zone))
            text = (
                f"我会继续修改：{request.goal}\n修改标准：{request.acceptance_criteria}\n"
                f"此前约定的截止时间：{deadline:%Y-%m-%d %H:%M:%S}（{zone}）。\n"
                "如需调整时间，我会另行和你确认。"
            )
            tx.execute(
                "INSERT INTO activity_plans(activity_id,next_step,creator_id,creation_key,"
                "deadline_at,acceptance_criteria,completion_mode,beneficiary_id,announcement_text,"
                "announcement_activity_id) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    child_id,
                    request.next_step,
                    activity_id,
                    key,
                    plan["deadline_at"],
                    request.acceptance_criteria,
                    plan["completion_mode"],
                    plan["beneficiary_id"],
                    text,
                    activity_id,
                ),
            )
            tx.execute(
                "INSERT INTO commitment_followups VALUES(?,?,?,?,?)",
                (child_id, feedback["id"], activity_id, key, fingerprint),
            )
            self.k.memory.inherit_context_in(tx, plan["id"], child_id)
            self.k.memory._inherit_activity_scope_in(tx, plan["id"], child_id)
            if activity_id:
                self.k.memory.inherit_context_in(tx, activity_id, child_id)
            tx.execute(
                "INSERT OR IGNORE INTO activity_sources VALUES(?,?)",
                (child_id, feedback["source_ref"]),
            )
            tx.execute(
                "UPDATE activity_plans SET feedback_revision=feedback_revision+1 "
                "WHERE activity_id=?",
                (plan["id"],),
            )
            if activity_id:
                tx.execute(
                    "UPDATE activity_commitment_refs SET feedback_revision=feedback_revision+1 "
                    "WHERE activity_id=? AND plan_id=?",
                    (activity_id, plan["id"]),
                )
                self.k.scheduler._store_decision_in(
                    tx, activity_id, "promise", {"text": text, "plan_id": child_id}
                )
            audit(
                tx,
                "commitment.followup",
                child_id,
                {"feedback_id": feedback["id"], "root_id": plan["root_id"]},
                timestamp(self.k.clock.now()),
            )
        self.k.notify()
        return self.k.plans.get(child_id)

    def _restore_notice_in(self, tx, child, activity_id):
        self.k.memory._assert_context(tx, child["id"])
        if self.blocker_in(tx, child["id"]):
            raise Conflict("原修改反馈已变化，请核对原任务")
        receipt = self.k.plans.followup.receipt_in(tx, child["announcement_delivery_id"])
        if child["status"] in TERMINAL or receipt and receipt["status"] != "cancelled":
            raise Conflict("原修改任务已有告知或已结束，请查看原任务和原投递")
        self.k.memory.inherit_context_in(tx, activity_id, child["id"])
        tx.execute(
            "UPDATE activity_plans SET announcement_delivery_id=NULL WHERE activity_id=?",
            (child["id"],),
        )
        self.k.scheduler._store_decision_in(
            tx, activity_id, "promise", {"text": child["announcement_text"], "plan_id": child["id"]}
        )

    def blocker_in(self, tx, plan_id):
        row = tx.execute(
            "SELECT f.* FROM commitment_followups r JOIN commitment_feedback f "
            "ON f.id=r.feedback_id WHERE r.plan_id=?",
            (plan_id,),
        ).fetchone()
        if not row:
            return None
        latest = self._latest(tx, self._plan(tx, row["plan_id"]))
        if not self._valid(tx, row) or not latest or latest["id"] != row["id"]:
            return "原修改请求已被新反馈替代或失效，请核对后取消或重新安排"
        return None

    def next_at(self):
        rows = self.db.rows(
            "SELECT p.activity_id FROM activity_plans p JOIN commitment_followups r "
            "ON r.plan_id=p.activity_id JOIN activities a ON a.id=p.activity_id "
            "WHERE r.creator_id IS NULL AND p.announcement_activity_id IS NULL "
            "AND a.status='waiting' AND NOT EXISTS (SELECT 1 FROM context_invalidations x "
            "WHERE x.activity_id=a.id)"
        )
        with self.db.read() as tx:
            if any(not self.blocker_in(tx, row["activity_id"]) for row in rows):
                return timestamp(self.k.clock.now())
        return None

    def tick(self):
        state = self.k.lifecycle.state()
        if state["phase"] != "awake" or state["paused"]:
            return
        with self.db.transaction() as tx:
            rows = tx.execute(
                "SELECT p.activity_id FROM activity_plans p JOIN commitment_followups r "
                "ON r.plan_id=p.activity_id JOIN activities a ON a.id=p.activity_id "
                "WHERE r.creator_id IS NULL AND p.announcement_activity_id IS NULL "
                "AND a.status='waiting'"
            ).fetchall()
            for row in rows:
                plan = self._plan(tx, row[0])
                if self.blocker_in(tx, plan["id"]):
                    continue
                try:
                    self.k.memory._assert_context(tx, plan["id"])
                except ContextInvalidated:
                    continue
                notice = self.k.activities.create_in(
                    tx,
                    ActivityRequest(
                        kind="plan_notice",
                        goal="告知修改跟进",
                        origin="operator",
                        parent_id=plan["id"],
                        conversation_id=plan["conversation_id"],
                    ),
                )
                self.k.memory.inherit_context_in(tx, plan["id"], notice)
                self.k.memory._inherit_activity_scope_in(tx, plan["id"], notice)
                tx.execute("UPDATE activities SET status='running' WHERE id=?", (notice,))
                delivery = self.k.outbox._enqueue_in(
                    tx,
                    "commitment-followup:" + plan["id"],
                    plan["conversation_id"],
                    {"text": plan["announcement_text"], "plan_announcement_id": plan["id"]},
                    notice,
                    self.k.memory.references(notice),
                )
                tx.execute(
                    "UPDATE activities SET status='completed',version=version+1 WHERE id=?",
                    (notice,),
                )
                tx.execute(
                    "UPDATE activity_plans SET announcement_activity_id=?,"
                    "announcement_delivery_id=? "
                    "WHERE activity_id=?",
                    (notice, delivery, plan["id"]),
                )
