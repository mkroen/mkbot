"""目标依赖、完成依据及交付回执。这里的检查不调用模型。"""

from __future__ import annotations

import json

from mkbot.assets.reading import receipt_location
from mkbot.domain.errors import Conflict, ContextInvalidated, NotFound
from mkbot.runtime import plan_observations, plan_reading
from mkbot.runtime.clock import timestamp
from mkbot.runtime.lifecycle import audit


class PlanFollowup:
    delivery_states = {
        "pending": "待发送",
        "sending": "发送中",
        "sent": "已送达",
        "failed": "确认失败，等待重试",
        "unknown": "结果未知，等待核对",
        "cancelled": "已取消发送",
    }
    metadata = (
        "deadline_at",
        "acceptance_criteria",
        "completion_mode",
        "beneficiary_id",
        "commitment_note",
    )

    def __init__(self, kernel):
        self.k = kernel

    def validate_in(self, tx, request, conversation, *, plan_id=None, previous=None):
        data = {name: getattr(request, name, None) for name in self.metadata}
        if previous is not None:
            for name in self.metadata:
                if name not in request.model_fields_set:
                    data[name] = previous[name]
        if data["deadline_at"] and not isinstance(data["deadline_at"], str):
            data["deadline_at"] = timestamp(data["deadline_at"])
        data["commitment_note"] = data["commitment_note"] or ""
        if data["beneficiary_id"]:
            if "completion_mode" not in request.model_fields_set and previous is None:
                data["completion_mode"] = "delivered"
            if (
                not conversation
                or not data["deadline_at"]
                or not data["acceptance_criteria"].strip()
            ):
                raise Conflict("承诺需要原会话、截止时间和明确的交付标准")
            if data["completion_mode"] not in ("delivered", "delivered_evidence"):
                raise Conflict("承诺必须核对交付回执")
        if data["completion_mode"] != "reported" and not data["acceptance_criteria"].strip():
            raise Conflict("需要填写完成标准，才能核对依据或交付")
        if "delivered" in data["completion_mode"] and not conversation:
            raise Conflict("交付目标需要指定原会话")
        if previous and (previous["announcement_text"] or previous["beneficiary_id"]):
            for name in (*self.metadata, "goal"):
                new = request.goal if name == "goal" else data[name]
                if new != previous[name]:
                    raise Conflict("已经登记对外宣布的承诺不能静默改约；可暂停或取消后重新约定")
        if (
            previous
            and tx.execute("SELECT 1 FROM plan_runs WHERE plan_id=?", (plan_id,)).fetchone()
            and data["completion_mode"] != previous["completion_mode"]
        ):
            raise Conflict("已有执行后不能降低或改写完成核对方式")
        dependencies = request.depends_on
        if previous is not None and "depends_on" not in request.model_fields_set:
            dependencies = [
                r[0]
                for r in tx.execute(
                    "SELECT prerequisite_id FROM plan_dependencies WHERE plan_id=?", (plan_id,)
                )
            ]
        for dependency in dependencies:
            other = tx.execute(
                "SELECT a.* FROM activity_plans p JOIN activities a ON "
                "a.id=p.activity_id WHERE a.id=?",
                (dependency,),
            ).fetchone()
            if not other or other["conversation_id"] != conversation:
                raise Conflict("前置目标不存在或不属于同一会话")
            if dependency == plan_id or (
                plan_id
                and tx.execute(
                    "WITH RECURSIVE ancestors(id) AS (SELECT ? UNION SELECT d.prerequisite_id "
                    "FROM plan_dependencies d JOIN ancestors a ON d.plan_id=a.id) "
                    "SELECT 1 FROM ancestors WHERE id=?",
                    (dependency, plan_id),
                ).fetchone()
            ):
                raise Conflict("目标依赖不能形成循环")
        return data, dependencies

    def save_in(self, tx, plan_id, data, dependencies):
        if data["beneficiary_id"]:
            self.k.relationships._ensure(tx, data["beneficiary_id"])
        assignments = ",".join(name + "=?" for name in self.metadata)
        tx.execute(
            f"UPDATE activity_plans SET {assignments} WHERE activity_id=?",
            (*[data[name] for name in self.metadata], plan_id),
        )
        previous = {
            r[0]: r[1]
            for r in tx.execute(
                "SELECT prerequisite_id,snapshot_version FROM plan_dependencies WHERE plan_id=?",
                (plan_id,),
            )
        }
        tx.execute("DELETE FROM plan_dependencies WHERE plan_id=?", (plan_id,))
        tx.executemany(
            "INSERT INTO plan_dependencies VALUES(?,?,?)",
            [(plan_id, key, previous.get(key)) for key in dependencies],
        )

    def dependencies_in(self, tx, plan_id):
        result = []
        for raw in tx.execute(
            "SELECT d.prerequisite_id AS id,d.snapshot_version,a.goal,a.status,a.version,"
            "p.progress,p.last_result FROM plan_dependencies d JOIN activities a "
            "ON a.id=d.prerequisite_id JOIN activity_plans p ON p.activity_id=a.id "
            "WHERE d.plan_id=? ORDER BY d.rowid",
            (plan_id,),
        ).fetchall():
            item, reason = dict(raw), ""
            if item["status"] != "completed":
                reason = (
                    "前置目标尚未完成"
                    if item["status"] not in ("cancelled", "failed")
                    else "前置目标已取消或失败"
                )
            elif tx.execute(
                "SELECT 1 FROM plan_runs WHERE plan_id=? AND applied=0", (item["id"],)
            ).fetchone():
                reason = "前置目标仍有未收尾的执行"
            elif (
                tx.execute(
                    "SELECT 1 FROM work w JOIN plan_runs r ON r.activity_id=w.activity_id "
                    "WHERE r.plan_id=? AND w.status IN ('running','unknown')",
                    (item["id"],),
                ).fetchone()
                or tx.execute(
                    "SELECT 1 FROM deliveries d JOIN plan_runs r ON r.activity_id=d.activity_id "
                    "WHERE r.plan_id=? AND d.status IN ('pending','sending','unknown')",
                    (item["id"],),
                ).fetchone()
            ):
                reason = "前置目标还有在途或未知结果"
            try:
                self.k.memory._assert_context(tx, item["id"])
            except ContextInvalidated:
                reason = "前置目标依据需核对"
                item.update(goal="依据需核对的前置目标", progress="", last_result="")
            if item["snapshot_version"] is not None and item["snapshot_version"] != item["version"]:
                reason = "已使用的前置目标版本发生变化"
            item["blocker"] = reason
            result.append(item)
        return result

    def blockers_in(self, tx, plan_id):
        item = tx.execute("SELECT * FROM activity_plans WHERE activity_id=?", (plan_id,)).fetchone()
        reasons = [d["blocker"] for d in self.dependencies_in(tx, plan_id) if d["blocker"]]
        if tx.execute(
            """SELECT 1 FROM personal_schedules s JOIN activities a ON a.id=s.plan_id
               JOIN tool_calls t ON t.id=s.tool_id JOIN work w ON w.id=t.work_id
               WHERE s.plan_id=? AND s.planned_version=a.version
               AND (t.status!='succeeded' OR w.status!='succeeded')""",
            (plan_id,),
        ).fetchone():
            reasons.append("个人排期的工具回执待核对")
        question_blocker = self.k.curiosity.blocker_in(tx, plan_id)
        if question_blocker:
            reasons.append(question_blocker)
        feedback_blocker = self.k.commitments.blocker_in(tx, plan_id)
        if feedback_blocker:
            reasons.append(feedback_blocker)
        if tx.execute(
            "SELECT 1 FROM plan_changes WHERE plan_id=? AND status IN ('pending','cancelling')",
            (plan_id,),
        ).fetchone():
            reasons.append("承诺变更尚未结束，原约定未被替换")
        if item["announcement_text"]:
            receipt = self.receipt_in(tx, item["announcement_delivery_id"])
            if not receipt or receipt["status"] != "sent":
                reasons.append(
                    "承诺尚未确认告知对方"
                    if not receipt
                    else "承诺告知：" + self.delivery_states[receipt["status"]]
                )
        if item["fulfillment_delivery_id"]:
            receipt = self.receipt_in(tx, item["fulfillment_delivery_id"])
            reasons.append(
                "交付待收尾"
                if receipt["status"] == "sent"
                else "交付：" + self.delivery_states[receipt["status"]]
            )
        if tx.execute(
            "SELECT 1 FROM deliveries d JOIN plan_runs r ON r.activity_id=d.activity_id "
            "WHERE r.plan_id=? AND d.id!=coalesce(?,'') "
            "AND d.status IN ('pending','sending','unknown')",
            (plan_id, item["fulfillment_delivery_id"]),
        ).fetchone():
            reasons.append("本目标已有待发送或结果未知的消息")
        return list(dict.fromkeys(reasons))

    @staticmethod
    def receipt_in(tx, delivery_id):
        if not delivery_id:
            return None
        row = tx.execute(
            "SELECT id,status,receipt,sent_at,error,attempts FROM deliveries WHERE id=?",
            (delivery_id,),
        ).fetchone()
        return dict(row) | {"receipt": json.loads(row["receipt"]) if row["receipt"] else None}

    def inherit_dependencies_in(self, tx, plan_id):
        for item in self.dependencies_in(tx, plan_id):
            if item["blocker"]:
                raise Conflict(item["blocker"])
            self.k.memory.inherit_context_in(tx, item["id"], plan_id)
            self.k.memory._inherit_activity_scope_in(tx, item["id"], plan_id)
            tx.execute(
                "INSERT OR REPLACE INTO activity_context_refs VALUES(?,?,?,1)",
                (plan_id, item["id"], item["version"]),
            )
            tx.execute(
                "UPDATE plan_dependencies SET snapshot_version=? WHERE plan_id=? AND "
                "prerequisite_id=?",
                (item["version"], plan_id, item["id"]),
            )

    def evidence_in(self, tx, plan_id, source_id, *, run_id=None):
        if not source_id.startswith("tool:"):
            raise Conflict("完成依据必须是成功工具观察或产物回执，计划文字不能作为完成证据")
        row = tx.execute(
            "SELECT t.*,r.plan_id FROM tool_calls t JOIN plan_runs r ON "
            "r.activity_id=t.activity_id JOIN work w ON w.id=t.work_id AND w.status='succeeded' "
            "WHERE t.id=?",
            (source_id[5:],),
        ).fetchone()
        if not row:
            received = plan_observations.evidence_in(self.k, tx, plan_id, source_id, run_id)
            if received:
                return received
        if not row or row["status"] != "succeeded" or row["evidence_kind"] == "none":
            raise Conflict("完成依据没有已确认的成功工具回执")
        if row["plan_id"] != plan_id:
            if not tx.execute(
                "SELECT 1 FROM plan_dependencies d JOIN activities a ON a.id=d.prerequisite_id "
                "WHERE d.plan_id=? AND d.prerequisite_id=? AND d.snapshot_version=a.version "
                "AND a.status='completed'",
                (plan_id, row["plan_id"]),
            ).fetchone():
                raise Conflict("不能使用其他目标的工具回执作为本目标的完成依据")
        self.k.memory._assert_context(tx, row["activity_id"])
        if tx.execute(
            "SELECT 1 FROM memory_suppression WHERE source_id=?", (source_id,)
        ).fetchone():
            raise Conflict("完成依据已被遗忘")
        return row

    def record_evidence_in(self, tx, plan_id, activity_id, references):
        for source_id in dict.fromkeys(references):
            row = self.evidence_in(tx, plan_id, source_id, run_id=activity_id)
            # 空闲时交来的观察已经在选定计划和分派执行时继承了使用范围。
            if row["plan_id"] is not None:
                self.k.memory.inherit_context_in(tx, row["activity_id"], activity_id)
            self.k.memory.select_sources_in(tx, activity_id, [source_id])
            version = tx.execute(
                "SELECT terms_revision FROM activity_plans WHERE activity_id=?", (plan_id,)
            ).fetchone()[0]
            tx.execute(
                "INSERT OR IGNORE INTO plan_evidence VALUES(?,?,?,?,?)",
                (plan_id, source_id, row["activity_id"], timestamp(self.k.clock.now()), version),
            )

    def evidence_summary_in(self, tx, plan_id):
        result = []
        version = tx.execute(
            "SELECT terms_revision FROM activity_plans WHERE activity_id=?", (plan_id,)
        ).fetchone()[0]
        for row in tx.execute(
            "SELECT * FROM plan_evidence WHERE plan_id=? ORDER BY recorded_at,source_id", (plan_id,)
        ).fetchall():
            try:
                tool = self.evidence_in(tx, plan_id, row["source_id"])
                result.append(
                    dict(row)
                    | {
                        "valid": row["terms_revision"] == version,
                        "source_valid": True,
                        "tool": tool["tool"],
                        "kind": tool["evidence_kind"],
                        **receipt_location(tool["tool"], tool["result"]),
                        "reason": ""
                        if row["terms_revision"] == version
                        else "属于旧版约定，原结果保留",
                    }
                )
            except (Conflict, ContextInvalidated, NotFound):
                result.append(dict(row) | {"valid": False})
        return result

    def history(self, plan_id):
        """按当轮已应用的决定查引用。同一份旧回执可能在多轮被再次引用。"""
        with self.k.db.read() as tx:
            if not tx.execute(
                "SELECT 1 FROM activity_plans WHERE activity_id=?", (plan_id,)
            ).fetchone():
                raise NotFound("目标不存在")
            evidence = {e["source_id"]: e for e in self.evidence_summary_in(tx, plan_id)}
            cited = set()
            runs = []
            for row in tx.execute(
                """SELECT a.id,a.status,a.created_at,j.status AS scheduler_status,j.reason,
                          (SELECT json_extract(data,'$.source_id') FROM audit
                           WHERE entity_id=a.id AND event_type='plan.reading_stopped'
                           ORDER BY seq DESC LIMIT 1) AS stopped_source,
                          EXISTS(SELECT 1 FROM context_invalidations x
                              WHERE x.activity_id IN (a.id,r.plan_id)) AS cleared,
                          d.payload,h.occurred_at AS decided_at,
                          json_extract(h.data,'$.status') AS plan_status
                   FROM plan_runs r JOIN activities a ON a.id=r.activity_id
                   LEFT JOIN scheduler_jobs j ON j.activity_id=a.id
                   LEFT JOIN activity_decisions d ON d.activity_id=a.id AND d.kind='plan'
                       AND d.status='applied' AND r.applied=1 AND a.status='completed'
                   LEFT JOIN audit h ON h.entity_id=r.plan_id AND h.event_type='plan.progressed'
                       AND json_extract(h.data,'$.activity_id')=a.id
                   WHERE r.plan_id=? ORDER BY a.rowid DESC""",
                (plan_id,),
            ):
                run = dict(row)
                payload = run.pop("payload")
                stopped_source = run.pop("stopped_source")
                if run.pop("cleared"):
                    run["redacted"] = True
                    run["reason"] = None
                elif payload and run["decided_at"]:
                    try:
                        self.k.memory._assert_context(tx, run["id"], activity_versions=False)
                    except (ContextInvalidated, NotFound):
                        run["redacted"] = True
                        run["reason"] = None
                    else:
                        decision = json.loads(payload)
                        refs = [
                            ref
                            for ref in dict.fromkeys(decision.get("evidence_refs", ()))
                            if ref in evidence
                        ]
                        run["outcome"] = {
                            key: decision.get(key, "")
                            for key in ("decision", "result", "progress", "next_step")
                        }
                        run["outcome"]["evidence"] = [evidence[ref] for ref in refs]
                        cited.update(refs)
                if not run.get("redacted"):
                    held = None
                    if (
                        run["scheduler_status"] == "held"
                        and run["reason"] == plan_reading.REPEAT_REASON
                    ):
                        held = plan_reading.held_checkpoint_in(tx, run["id"])
                    if held or stopped_source:
                        ref = held["source_id"] if held else stopped_source
                        stop = plan_reading.report_in(self.k, tx, run["id"], ref)
                        if stop:
                            stop["active"] = bool(held)
                            if held:
                                stop["remaining_tools"] = held["remaining"]
                            run["reading_stop"] = stop
                runs.append(run)
            return {
                "runs": runs,
                "other_evidence": [e for ref, e in evidence.items() if ref not in cited],
            }

    def details_in(self, tx, plan_id):
        item = tx.execute("SELECT * FROM activity_plans WHERE activity_id=?", (plan_id,)).fetchone()
        status = tx.execute("SELECT status FROM activities WHERE id=?", (plan_id,)).fetchone()[0]
        dependencies = self.dependencies_in(tx, plan_id)
        return {
            "depends_on": [d["id"] for d in dependencies],
            "dependencies": dependencies,
            "blockers": self.blockers_in(tx, plan_id)
            if status not in ("completed", "cancelled", "failed")
            else [],
            "overdue": bool(
                item["deadline_at"]
                and item["deadline_at"] < timestamp(self.k.clock.now())
                and status not in ("completed", "cancelled", "failed")
            ),
            "announcement": self.receipt_in(tx, item["announcement_delivery_id"]),
            "fulfillment": self.receipt_in(tx, item["fulfillment_delivery_id"]),
            "evidence": self.evidence_summary_in(tx, plan_id),
            "changes": self.k.plans.changes.list_in(tx, plan_id),
            "notices": [
                self.receipt_in(tx, row[0])
                for row in tx.execute(
                    "SELECT d.id FROM deliveries d JOIN plan_runs r ON r.activity_id=d.activity_id "
                    "WHERE r.plan_id=? AND json_extract(d.payload,'$.plan_progress_id')=? "
                    "ORDER BY d.rowid DESC LIMIT 10",
                    (plan_id, plan_id),
                )
            ],
        }

    def reconcile_in(self, tx):
        now = timestamp(self.k.clock.now())
        for item in tx.execute(
            "SELECT p.*,a.status,a.conversation_id FROM activity_plans p JOIN "
            "activities a ON a.id=p.activity_id"
        ).fetchall():
            if item["announcement_text"] and not item["announcement_delivery_id"]:
                row = tx.execute(
                    "SELECT id FROM deliveries WHERE activity_id=? AND conversation_id=? "
                    "AND json_extract(payload,'$.plan_announcement_id')=? "
                    "AND json_extract(payload,'$.text')=? AND status!='cancelled' "
                    "ORDER BY rowid DESC LIMIT 1",
                    (
                        item["announcement_activity_id"] or item["creator_id"],
                        item["conversation_id"],
                        item["activity_id"],
                        item["announcement_text"],
                    ),
                ).fetchone()
                if row:
                    tx.execute(
                        "UPDATE activity_plans SET announcement_delivery_id=? WHERE activity_id=?",
                        (row[0], item["activity_id"]),
                    )
            if item["status"] != "waiting" or not item["fulfillment_delivery_id"]:
                continue
            receipt = self.receipt_in(tx, item["fulfillment_delivery_id"])
            if receipt["status"] != "sent":
                continue
            try:
                self.k.memory._assert_context(tx, item["activity_id"])
                if any(d["blocker"] for d in self.dependencies_in(tx, item["activity_id"])):
                    continue
                if "evidence" in item["completion_mode"] and not any(
                    e["valid"] for e in self.evidence_summary_in(tx, item["activity_id"])
                ):
                    continue
            except ContextInvalidated:
                continue
            tx.execute(
                "UPDATE activities SET "
                "status='completed',due_at=NULL,version=version+1,updated_at=? WHERE id=?",
                (now, item["activity_id"]),
            )
            audit(tx, "plan.fulfilled", item["activity_id"], {"delivery_id": receipt["id"]}, now)
