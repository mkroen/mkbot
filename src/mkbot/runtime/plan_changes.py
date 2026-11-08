"""承诺变更历史和明确回应；发送成功与对方接受分别记账。"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

from mkbot.domain.errors import AdmissionDenied, Conflict, ContextInvalidated, NotFound
from mkbot.domain.models import ActivityRequest, InboundEvent
from mkbot.runtime.clock import timestamp
from mkbot.runtime.lifecycle import audit
from mkbot.runtime.plan_change_contracts import ManualPlanChange
from mkbot.runtime.planning import PlanOutcome
from mkbot.storage.database import encode


class PlanChanges:
    def __init__(self, kernel):
        self.k, self.db, self.clock = kernel, kernel.db, kernel.clock

    @staticmethod
    def _row(tx, change_id):
        row = tx.execute("SELECT * FROM plan_changes WHERE id=?", (change_id,)).fetchone()
        if not row:
            raise NotFound("承诺变更不存在")
        return row

    @staticmethod
    def _plan(tx, plan_id):
        row = tx.execute(
            "SELECT a.*,p.* FROM activities a JOIN activity_plans p ON "
            "p.activity_id=a.id WHERE a.id=?",
            (plan_id,),
        ).fetchone()
        if not row:
            raise NotFound("目标不存在")
        return row

    def get(self, change_id):
        with self.db.read() as tx:
            row = self._row(tx, change_id)
            return dict(row) | {
                "previous_terms": json.loads(row["previous_terms"]),
                "proposed_terms": json.loads(row["proposed_terms"]),
                "notice": self.k.plans.followup.receipt_in(tx, row["notice_delivery_id"]),
            }

    def chat_action(self, delivery_id, conversation_id):
        with self.db.read() as tx:
            row = tx.execute(
                "SELECT c.*,a.status AS plan_status,p.beneficiary_id,p.terms_revision "
                "FROM plan_changes c JOIN activities a ON a.id=c.plan_id "
                "JOIN activity_plans p ON p.activity_id=c.plan_id "
                "WHERE c.notice_delivery_id=? AND a.conversation_id=?",
                (delivery_id, conversation_id),
            ).fetchone()
            if not row:
                return None
            return {
                "id": row["id"],
                "kind": row["kind"],
                "status": row["status"],
                "revision": row["revision"],
                "resolution_kind": row["resolution_kind"],
                "expires_at": row["expires_at"],
                "can_respond": bool(
                    row["status"] == "pending"
                    and row["kind"] == "reschedule"
                    and row["plan_status"] not in ("completed", "cancelled", "failed")
                    and row["beneficiary_id"] == "internal-console/operator"
                    and row["base_terms_revision"] == row["terms_revision"]
                    and row["expires_at"] > timestamp(self.clock.now())
                ),
            }

    def list_in(self, tx, plan_id):
        return [
            self.get(row[0])
            for row in tx.execute(
                "SELECT id FROM plan_changes WHERE plan_id=? ORDER BY rowid DESC LIMIT 20",
                (plan_id,),
            ).fetchall()
        ]

    def context_in(self, tx, plan_id):
        return [
            {
                "id": row["id"],
                "kind": row["kind"],
                "status": row["status"],
                "revision": row["revision"],
                "base_terms_revision": row["base_terms_revision"],
                "proposed_terms": json.loads(row["proposed_terms"]),
                "reason": row["reason"][:600],
                "expires_at": row["expires_at"],
                "resolution_kind": row["resolution_kind"],
                "response_event_id": row["response_event_id"],
            }
            for row in tx.execute(
                "SELECT * FROM plan_changes WHERE plan_id=? ORDER BY rowid DESC LIMIT 3", (plan_id,)
            ).fetchall()
        ]

    def run_outcome(self, activity_id, change_id):
        with self.db.read() as tx:
            row = self._row(tx, change_id)
            if not tx.execute(
                "SELECT 1 FROM plan_runs WHERE activity_id=? AND plan_id=?",
                (activity_id, row["plan_id"]),
            ).fetchone():
                return None
            plan = self._plan(tx, row["plan_id"])
            return PlanOutcome(
                decision="pause",
                result="本轮提出承诺变更：" + row["reason"][:1000],
                progress=plan["progress"] or "等待处理本轮提出的承诺变更",
                next_step=plan["next_step"],
            )

    def _touch(self, tx, plan_id, status, *, activity_id=None):
        tx.execute(
            "UPDATE activities SET status=?,due_at=NULL,version=version+1,updated_at=? WHERE id=?",
            (status, timestamp(self.clock.now()), plan_id),
        )
        if activity_id:
            # 本轮明确修改了目标；输出引用变更时的历史快照，仍沿原范围与遗忘依赖。
            tx.execute(
                "UPDATE activity_context_refs SET historical=1 WHERE activity_id=? "
                "AND source_activity_id=?",
                (activity_id, plan_id),
            )

    def _text(self, plan, proposal, change_id):
        recipient = plan["beneficiary_id"].split("/", 1)[1]
        internal = plan["beneficiary_id"] == "internal-console/operator"
        if proposal["kind"] == "cancel":
            introduction = "我需要说明一下：" if internal else f"给 {recipient} 的说明："
            return (
                f"{introduction}我停止继续这项约定：{plan['goal']}。\n"
                f"原因：{proposal['reason']}\n"
                "已完成的结果保留；这条说明不表示你已经同意取消。"
            )
        zone = self.k.body.settings().timezone
        due = datetime.fromisoformat(proposal["deadline_at"]).astimezone(ZoneInfo(zone))
        old = datetime.fromisoformat(plan["deadline_at"]).astimezone(ZoneInfo(zone))
        introduction = "我想调整之前的约定：" if internal else f"{recipient}，我想调整之前的约定："
        return (
            f"{introduction}{plan['goal']}。\n"
            f"原截止：{old:%Y-%m-%d %H:%M:%S}（{zone}）\n"
            f"原因：{proposal['reason']}\n提议改为：{proposal['goal']}\n"
            f"交付标准：{proposal['acceptance_criteria']}\n"
            f"新截止：{due:%Y-%m-%d %H:%M:%S}（{zone}，UTC{due:%z}）\n"
            "在你明确接受前，原约定保持记录，我会暂停自动推进。你可以接受或拒绝这项提议。"
        )

    def _store_model_decision(self, tx, row, activity_id):
        delivery = self.k.plans.followup.receipt_in(tx, row["notice_delivery_id"])
        if delivery and delivery["status"] in ("sent", "sending", "unknown", "failed"):
            raise Conflict("变更已有投递记录，请核对或重试原投递")
        if delivery and delivery["status"] == "cancelled":
            tx.execute("UPDATE plan_changes SET notice_delivery_id=NULL WHERE id=?", (row["id"],))
        self.k.scheduler._store_decision_in(
            tx,
            activity_id,
            "plan_change",
            {
                "change_id": row["id"],
                "text": row["notice_text"],
            },
        )

    def propose(self, request, *, activity_id=None, key=None):
        self.k.plans.reconcile()
        if activity_id:
            self.k.assert_context(activity_id)
            if not key:
                raise ValueError("模型变更需要稳定调用键")
        elif not isinstance(request, ManualPlanChange):
            raise ValueError("人工变更需要请求编号")
        signature = hashlib.sha256(
            encode(
                request.model_dump(mode="json", exclude={"expected_version", "request_id"})
            ).encode()
        ).hexdigest()
        creation_key = (
            f"activity:{activity_id}:{key}" if activity_id else "operator:" + request.request_id
        )
        now = timestamp(self.clock.now())
        with self.db.transaction() as tx:
            old = tx.execute(
                "SELECT * FROM plan_changes WHERE plan_id=? AND creation_key=?",
                (request.plan_id, creation_key),
            ).fetchone()
            if old:
                if old["request_fingerprint"] != signature:
                    raise Conflict("同一变更请求编号不能提交不同内容")
                if activity_id and old["status"] in ("pending", "cancelling"):
                    self._store_model_decision(tx, old, activity_id)
                self.k.notify()
                return self.get(old["id"])
            pending = tx.execute(
                "SELECT * FROM plan_changes WHERE plan_id=? AND status='pending'",
                (request.plan_id,),
            ).fetchone()
            if pending:
                if (
                    activity_id
                    and pending["creator_id"] == activity_id
                    and pending["request_fingerprint"] == signature
                ):
                    self._store_model_decision(tx, pending, activity_id)
                    return self.get(pending["id"])
                raise Conflict("已有改约等待处理，请先回应或撤回原提议")
            plan = self._plan(tx, request.plan_id)
            if plan["version"] != request.expected_version:
                raise Conflict("目标版本已变化，请刷新后提出变更")
            self.k.memory._assert_context(tx, request.plan_id)
            if not plan["beneficiary_id"] or not plan["conversation_id"]:
                raise Conflict("变更入口用于已有明确对象的承诺")
            if plan["announcement_text"]:
                receipt = self.k.plans.followup.receipt_in(tx, plan["announcement_delivery_id"])
                if not receipt or receipt["status"] != "sent":
                    raise Conflict("原承诺尚未确认告知，请先处理原告知记录")
            if plan["status"] in ("completed", "failed") or (
                plan["status"] == "cancelled" and request.kind != "cancel"
            ):
                raise Conflict("已结束的目标不能改约")
            if request.kind == "reschedule" and plan["fulfillment_delivery_id"]:
                raise Conflict("已有成果投递，请先核对原交付，不能用改约绕过回执")
            if tx.execute(
                "SELECT 1 FROM plan_changes WHERE plan_id=? AND kind='cancel' AND "
                "base_terms_revision=? AND status!='invalidated'",
                (request.plan_id, plan["terms_revision"]),
            ).fetchone():
                raise Conflict("本版承诺已有取消说明，请处理原记录")
            if tx.execute(
                "SELECT 1 FROM plan_runs WHERE plan_id=? AND applied=0 AND "
                "activity_id!=coalesce(?,'')",
                (request.plan_id, activity_id),
            ).fetchone():
                raise Conflict("目标还有未收尾执行，请先完成或核对原轮次")
            if tx.execute(
                "SELECT 1 FROM work w JOIN activities a ON a.id=w.activity_id WHERE "
                "a.root_id=? AND (w.status='unknown' OR (w.status='running' AND "
                "w.activity_id!=coalesce(?,'')))",
                (plan["root_id"], activity_id),
            ).fetchone():
                raise Conflict("原根活动仍有在途或未知工作，请先核对")
            if (
                request.kind == "reschedule"
                and tx.execute(
                    "SELECT 1 FROM deliveries d JOIN plan_runs r ON "
                    "r.activity_id=d.activity_id WHERE r.plan_id=? AND d.status IN "
                    "('pending','sending','unknown')",
                    (request.plan_id,),
                ).fetchone()
            ):
                raise Conflict("原进展消息尚未确认，请先处理原投递")
            if request.kind == "reschedule" and (
                tx.execute(
                    "SELECT count(*) FROM plan_changes WHERE plan_id=?", (request.plan_id,)
                ).fetchone()[0]
                >= 16
            ):
                raise AdmissionDenied("此目标的变更记录已达 16 次，不能用反复改约延长执行")
            if activity_id:
                self.k.lifecycle.check_admission(tx, activity_id)
                source = tx.execute(
                    "SELECT conversation_id FROM activities WHERE id=?", (activity_id,)
                ).fetchone()
                selected = tx.execute(
                    "SELECT 1 FROM activity_sources WHERE activity_id=? AND source_id=?",
                    (activity_id, "activity:" + request.plan_id),
                ).fetchone()
                own_run = tx.execute(
                    "SELECT 1 FROM plan_runs WHERE activity_id=? AND plan_id=? AND applied=0",
                    (activity_id, request.plan_id),
                ).fetchone()
                if (
                    tx.execute(
                        "SELECT 1 FROM plan_runs WHERE activity_id=?", (activity_id,)
                    ).fetchone()
                    and not own_run
                ):
                    raise Conflict("目标执行轮次只能变更自身承诺")
                if source[0] != plan["conversation_id"] or not (selected or own_run):
                    raise Conflict("只能变更本轮实际选入、同一会话的承诺")
            proposed = {"kind": request.kind, "reason": request.reason}
            expires = None
            if request.kind == "reschedule":
                self.k.plans._validate_due(request.due_at, model=bool(activity_id))
                minimum = self.clock.now() + timedelta(
                    seconds=self.k.plans.settings().minimum_plan_interval_seconds
                )
                if request.deadline_at < max(minimum, request.due_at or minimum):
                    raise Conflict("新的截止时间须在未来并容纳下一次执行")
                expires = request.expires_at or min(
                    request.deadline_at, self.clock.now() + timedelta(hours=24)
                )
                if expires <= self.clock.now() or expires > request.deadline_at:
                    raise Conflict("回应期限必须在未来且不晚于新的截止时间")
                proposed |= {
                    "goal": request.goal or plan["goal"],
                    "acceptance_criteria": request.acceptance_criteria
                    or plan["acceptance_criteria"],
                    "deadline_at": timestamp(request.deadline_at),
                    "next_step": request.next_step,
                    "due_at": timestamp(request.due_at) if request.due_at else None,
                }
            change_id = str(uuid4())
            status = (
                "pending"
                if request.kind == "reschedule"
                else "cancelling"
                if activity_id
                else "cancelled"
            )
            previous = {
                name: plan[name]
                for name in (
                    "goal",
                    "acceptance_criteria",
                    "deadline_at",
                    "terms_revision",
                    "next_step",
                    "due_at",
                    "status",
                )
            }
            text = self._text(plan, proposed, change_id)
            tx.execute(
                "INSERT INTO "
                "plan_changes(id,plan_id,kind,status,base_terms_revision,"
                "previous_terms,proposed_terms,reason,notice_text,creator_id,"
                "creation_key,request_fingerprint,created_at,expires_at,resolved_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    change_id,
                    request.plan_id,
                    request.kind,
                    status,
                    plan["terms_revision"],
                    encode(previous),
                    encode(proposed),
                    request.reason,
                    text,
                    activity_id,
                    creation_key,
                    signature,
                    now,
                    timestamp(expires) if expires else None,
                    now if status == "cancelled" else None,
                ),
            )
            if activity_id:
                self.k.memory.inherit_context_in(tx, activity_id, request.plan_id)
                self._store_model_decision(tx, self._row(tx, change_id), activity_id)
            self._touch(
                tx,
                request.plan_id,
                "cancelled" if status == "cancelled" else "paused",
                activity_id=activity_id,
            )
            if request.kind == "cancel":
                self.cancel_old_drafts_in(tx, request.plan_id)
            audit(
                tx,
                "plan.change_proposed",
                change_id,
                {"plan_id": request.plan_id, "kind": request.kind},
                now,
            )
        self.k.notify()
        self.tick()
        return self.get(change_id)

    def cancel_old_drafts_in(self, tx, plan_id):
        tx.execute(
            "UPDATE deliveries SET status='cancelled',updated_at=? WHERE "
            "status='pending' AND activity_id IN (SELECT activity_id FROM plan_runs "
            "WHERE plan_id=?)",
            (timestamp(self.clock.now()), plan_id),
        )

    def _send_operator_in(self, tx, row):
        plan = self._plan(tx, row["plan_id"])
        self.k.memory._assert_context(tx, plan["id"])
        notice = self.k.activities.create_in(
            tx,
            ActivityRequest(
                kind="plan_notice",
                goal="告知承诺变更",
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
            "plan-change:" + row["id"],
            plan["conversation_id"],
            {"text": row["notice_text"], "plan_change_id": row["id"]},
            notice,
            self.k.memory.references(notice),
        )
        tx.execute(
            "UPDATE activities SET status='completed',version=version+1,updated_at=? WHERE id=?",
            (timestamp(self.clock.now()), notice),
        )
        tx.execute(
            "UPDATE plan_changes SET notice_activity_id=?,notice_delivery_id=? WHERE id=?",
            (notice, delivery, row["id"]),
        )

    def reconcile_in(self, tx):
        for row in tx.execute(
            "SELECT c.*,a.status AS creator_status FROM plan_changes c LEFT JOIN "
            "activities a ON a.id=c.creator_id WHERE c.creator_id IS NOT NULL AND "
            "(c.status IN ('pending','cancelling') OR "
            "(c.status='cancelled' AND c.notice_delivery_id IS NULL))"
        ).fetchall():
            if not row["notice_delivery_id"]:
                delivery = tx.execute(
                    "SELECT id FROM deliveries WHERE activity_id=? AND "
                    "json_extract(payload,'$.plan_change_id')=? AND "
                    "json_extract(payload,'$.text')=? AND status!='cancelled' ORDER "
                    "BY rowid DESC LIMIT 1",
                    (row["creator_id"], row["id"], row["notice_text"]),
                ).fetchone()
                if delivery:
                    tx.execute(
                        "UPDATE plan_changes SET "
                        "notice_activity_id=?,notice_delivery_id=? WHERE id=?",
                        (row["creator_id"], delivery[0], row["id"]),
                    )
            if row["status"] == "cancelling" and row["creator_status"] == "completed":
                self._touch(tx, row["plan_id"], "cancelled")
                tx.execute(
                    "UPDATE plan_changes SET "
                    "status='cancelled',resolved_at=?,revision=revision+1 WHERE id=?",
                    (timestamp(self.clock.now()), row["id"]),
                )
            elif row["creator_status"] in ("cancelled", "failed") and row["status"] in (
                "pending",
                "cancelling",
            ):
                self._close_in(tx, row, "withdrawn", "提出变更的执行未正常结束，请重新核对")

    def tick(self):
        now = timestamp(self.clock.now())
        with self.db.transaction() as tx:
            for row in tx.execute(
                "SELECT * FROM plan_changes WHERE status='pending' AND expires_at<=?", (now,)
            ).fetchall():
                self._close_in(tx, row, "expired", "回应期限已过，原约定未改变")
            state = tx.execute("SELECT * FROM characters WHERE id='main'").fetchone()
            if state["paused"] or state["phase"] != "awake":
                return
            for row in tx.execute(
                "SELECT * FROM plan_changes WHERE creator_id IS NULL AND "
                "notice_delivery_id IS NULL AND status IN ('pending','cancelled')"
            ).fetchall():
                tx.execute("SAVEPOINT plan_notice")
                try:
                    self._send_operator_in(tx, row)
                except ContextInvalidated:
                    tx.execute("ROLLBACK TO plan_notice")
                    tx.execute("RELEASE plan_notice")
                    self._close_in(tx, row, "invalidated", "变更依据已失效")
                else:
                    tx.execute("RELEASE plan_notice")
            self.reconcile_in(tx)

    def next_at(self):
        if self.db.rows(
            "SELECT 1 FROM plan_changes WHERE creator_id IS NULL AND "
            "notice_delivery_id IS NULL AND status IN ('pending','cancelled') LIMIT 1"
        ):
            return timestamp(self.clock.now())
        rows = self.db.rows(
            "SELECT min(expires_at) AS due FROM plan_changes WHERE status='pending'"
        )
        return rows[0]["due"]

    def _close_in(self, tx, row, status, note):
        now = timestamp(self.clock.now())
        tx.execute(
            "UPDATE plan_changes SET "
            "status=?,response_note=?,resolved_at=?,revision=revision+1 WHERE id=?",
            (status, note, now, row["id"]),
        )
        tx.execute(
            "UPDATE deliveries SET status='cancelled',updated_at=? WHERE id=? AND status='pending'",
            (now, row["notice_delivery_id"]),
        )
        tx.execute(
            "UPDATE deliveries SET status='cancelled',updated_at=? WHERE "
            "status='pending' AND json_extract(payload,'$.plan_change_id')=?",
            (now, row["id"]),
        )
        tx.execute(
            "UPDATE activity_decisions SET status='invalidated' WHERE activity_id=? "
            "AND kind='plan_change' AND json_extract(payload,'$.change_id')=? AND status='pending'",
            (row["creator_id"], row["id"]),
        )
        plan = self._plan(tx, row["plan_id"])
        if plan["status"] not in ("completed", "cancelled", "failed"):
            self._touch(tx, row["plan_id"], "paused")
            creator = tx.execute(
                "SELECT status FROM activities WHERE id=?", (row["creator_id"],)
            ).fetchone()
            if creator and creator[0] not in ("completed", "cancelled", "failed"):
                # 管理者可能在终止工具返回、旧回复排队之前撤回提议。
                # 令原活动走受限刷新，保留实际工具回执而丢弃过时的发送决定。
                tx.execute(
                    "INSERT INTO activity_context_refs VALUES(?,?,?,0) "
                    "ON CONFLICT(activity_id,source_activity_id) DO UPDATE SET "
                    "source_version=excluded.source_version,historical=0",
                    (row["creator_id"], row["plan_id"], plan["version"]),
                )
        audit(tx, "plan.change_closed", row["id"], {"status": status}, now)

    def close_for_plan_in(self, tx, plan_id, reason):
        for row in tx.execute(
            "SELECT * FROM plan_changes WHERE plan_id=? AND status IN ('pending','cancelling')",
            (plan_id,),
        ).fetchall():
            self._close_in(tx, row, "withdrawn", reason)

    def withdraw(self, change_id, request):
        with self.db.transaction() as tx:
            row = self._row(tx, change_id)
            if row["status"] != "pending" or row["revision"] != request.expected_revision:
                raise Conflict("变更状态或版本已变化")
            if not request.reason.strip():
                raise ValueError("撤回需要说明原因")
            self._close_in(tx, row, "withdrawn", request.reason)
        self.k.notify()
        return self.get(change_id)

    def respond(self, change_id, request, *, conversation_id=None):
        self.tick()
        now = timestamp(self.clock.now())
        with self.db.transaction() as tx:
            row = self._row(tx, change_id)
            plan = self._plan(tx, row["plan_id"])
            method = "internal_action" if conversation_id else "operator"
            actor = "internal-console/operator" if conversation_id else "operator"
            if conversation_id and (
                conversation_id != plan["conversation_id"]
                or plan["beneficiary_id"] != actor
                or not tx.execute(
                    "SELECT 1 FROM chat_conversations WHERE id=?", (conversation_id,)
                ).fetchone()
            ):
                raise Conflict("此变更不属于当前内部会话的参与者")
            if not conversation_id and not request.note.strip():
                raise ValueError("人工登记回应需要填写对方实际回应的依据")
            target = "accepted" if request.decision == "accept" else "rejected"
            if (
                row["status"] == target
                and row["resolution_kind"] == method
                and row["response_actor"] == actor
                and row["response_note"] == request.note
            ):
                return self.get(change_id)
            if row["status"] != "pending" or row["revision"] != request.expected_revision:
                raise Conflict("变更状态或版本已变化，请刷新后回应")
            self.k.memory._assert_context(tx, row["plan_id"])
            if row["base_terms_revision"] != plan["terms_revision"] or plan["status"] in (
                "completed",
                "cancelled",
                "failed",
            ):
                raise Conflict("原约定版本或目标状态已变化")
            receipt = self.k.plans.followup.receipt_in(tx, row["notice_delivery_id"])
            if not receipt or receipt["status"] != "sent":
                raise Conflict("提议尚未确认送达，不能把发送决定当作对方接受")
            self._close_in(tx, row, target, request.note)
            event_id = None
            proposed = json.loads(row["proposed_terms"])
            if conversation_id:
                zone = self.k.body.settings().timezone
                deadline = datetime.fromisoformat(proposed["deadline_at"]).astimezone(
                    ZoneInfo(zone)
                )
                choice = "接受改约并继续" if request.decision == "accept" else "拒绝改约提议"
                text = (
                    f"{choice}：{proposed['goal']}\n"
                    f"交付标准：{proposed['acceptance_criteria']}\n"
                    f"提议截止：{deadline:%Y-%m-%d %H:%M:%S}（{zone}，UTC{deadline:%z}）"
                )
                if request.decision == "reject":
                    text += "\n原约定保持，等待重新安排。"
                event_id = self.k.inbox.receive_in(
                    tx,
                    InboundEvent(
                        source="internal-console",
                        external_id="plan-change:" + change_id + ":" + request.decision,
                        sender_id="operator",
                        conversation_id=conversation_id,
                        text=text,
                        directed=True,
                        occurred_at=self.clock.now(),
                    ),
                )["id"]
                source_id = "event:" + event_id
                self.k.memory._source(tx, source_id)
            else:
                source_id = self.k.memory._operator_source(
                    tx, request.note, scope=[plan["conversation_id"]]
                )
            tx.execute(
                "INSERT OR IGNORE INTO activity_sources VALUES(?,?)", (row["plan_id"], source_id)
            )
            tx.execute(
                "UPDATE plan_changes SET "
                "resolution_kind=?,response_actor=?,response_event_id=? WHERE id=?",
                (method, actor, event_id, change_id),
            )
            if request.decision == "accept":
                minimum = self.clock.now() + timedelta(
                    seconds=self.k.plans.settings().minimum_plan_interval_seconds
                )
                due = max(
                    minimum,
                    datetime.fromisoformat(proposed["due_at"]) if proposed["due_at"] else minimum,
                )
                if timestamp(due) > proposed["deadline_at"]:
                    raise Conflict("新的截止已无法容纳下一轮，请重新约定")
                tx.execute(
                    "UPDATE activities SET "
                    "goal=?,status='waiting',due_at=?,version=version+1,updated_at=? WHERE id=?",
                    (proposed["goal"], timestamp(due), now, row["plan_id"]),
                )
                tx.execute(
                    "UPDATE activity_plans SET "
                    "deadline_at=?,acceptance_criteria=?,next_step=?,"
                    "terms_revision=terms_revision+1,completion_note='',"
                    "completion_receipt='' WHERE activity_id=?",
                    (
                        proposed["deadline_at"],
                        proposed["acceptance_criteria"],
                        proposed["next_step"],
                        row["plan_id"],
                    ),
                )
            audit(
                tx,
                "plan.change_response",
                change_id,
                {"decision": request.decision, "method": method, "event_id": event_id},
                now,
            )
        self.k.notify()
        return self.get(change_id)

    def retry(self, plan_id, delivery_id):
        rows = self.db.rows(
            "SELECT id,status FROM plan_changes WHERE plan_id=? AND notice_delivery_id=?",
            (plan_id, delivery_id),
        )
        if not rows:
            return False
        if rows[0]["status"] not in ("pending", "cancelled"):
            raise Conflict("已结束的变更提议不能重新发送")
        delivery = self.k.outbox.get(delivery_id)
        self.k.assert_context(delivery["activity_id"])
        self.k.outbox.retry(delivery_id)
        self.k.notify()
        return True
