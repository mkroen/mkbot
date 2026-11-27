"""撤回过时草稿，并在原聊天请求仍有效时恢复同一轮活动。"""

import json
from datetime import timedelta

from mkbot.domain.errors import Conflict, NotFound, ObsoleteChatRequest
from mkbot.domain.models import ReviewDecision
from mkbot.runtime.chat_batches import reply_event_ids_in
from mkbot.runtime.chat_revisit import WITHIN_REVISIT, event_bindings
from mkbot.runtime.clock import timestamp
from mkbot.runtime.lifecycle import audit
from mkbot.storage.database import encode

# 旧版本只持久化了这两种硬遗忘原因；普通更正和渠道撤回各有自己的处理回执。
LEGACY_FORGET_REASONS = ("引用的记忆已被遗忘", "引用的原始来源已被遗忘")


class ChatRecovery:
    def __init__(self, kernel):
        self.k = kernel

    @staticmethod
    def _incoming_in(tx, event_id):
        row = tx.execute(
            "SELECT e.kind,i.status,EXISTS(SELECT 1 FROM memory_suppression "
            "WHERE source_id='event:'||e.id) AS forgotten FROM events e "
            "JOIN inbox i ON i.event_id=e.id WHERE e.id=?",
            (event_id,),
        ).fetchone()
        if not row:
            raise NotFound("来信不存在")
        if row["kind"] not in ("private", "group") or (
            row["status"] == "ignored" and not row["forgotten"]
        ):
            raise Conflict("请选择一条人物发来的留言")
        return row

    def event_memories(self, event_id, offset=0, limit=10):
        """只展示以这条原话为内容依据的记录，而非同一轮偶然读到的材料。"""
        now = timestamp(self.k.clock.now())
        with self.k.db.read() as tx:
            row = self._incoming_in(tx, event_id)
            records = (
                []
                if row["forgotten"]
                else tx.execute(
                    """SELECT m.id,m.kind,m.tier,m.content,m.status,m.valid_from,m.valid_until
                   FROM memory_evidence e JOIN memories m ON m.id=e.memory_id
                   WHERE e.source_id=? AND e.role!='scope' AND m.status!='forgotten'
                   ORDER BY m.created_at DESC,m.rowid DESC LIMIT ? OFFSET ?""",
                    ("event:" + event_id, limit + 1, offset),
                ).fetchall()
            )
            return {
                "event_id": event_id,
                "forgotten": bool(row["forgotten"]),
                "items": [
                    dict(r) | {"validity": self.k.memory.validity(r, now)} for r in records[:limit]
                ],
                "has_more": len(records) > limit,
            }

    def forget_event(self, event_id):
        """操作者按原始来信遗忘，范围沿这条来源向后传播。"""
        source = "event:" + event_id
        reason = "操作者已让角色忘记这条来信"
        now = timestamp(self.k.clock.now())
        with self.k.db.transaction() as tx:
            row = self._incoming_in(tx, event_id)
            seen = bool(row["forgotten"])
            if seen and row["status"] == "ignored":
                return {
                    "event_id": event_id,
                    "source_ref": source,
                    "forgotten": True,
                    "already_forgotten": True,
                }
            if not seen:
                self.k.memory._source(tx, source)
            self.recall_source_in(tx, event_id, reason)
            audit(tx, "inbox.source_forgotten", event_id, {}, now)
        self.k.notify()
        return {
            "event_id": event_id,
            "source_ref": source,
            "forgotten": True,
            "already_forgotten": seen,
        }

    def recall_source_in(self, tx, event_id, reason):
        """按来信编号处理渠道撤回和操作者的单条遗忘。"""
        return self.forget_sources_in(tx, ["event:" + event_id], reason=reason)

    def recover_forgotten(self):
        """接回旧版本从记忆页遗忘后遗留在收件箱中的请求。"""
        with self.k.db.transaction() as tx:
            if not tx.execute("SELECT 1 FROM memory_suppression LIMIT 1").fetchone():
                return
            sources = [
                r[0]
                for r in tx.execute(
                    "SELECT s.source_id FROM memory_suppression s "
                    "JOIN inbox i ON i.event_id=substr(s.source_id,7) "
                    "WHERE s.source_id LIKE 'event:%' AND i.status!='ignored'"
                )
            ]
            self.forget_sources_in(tx, sources, reason="来信来源已被遗忘", repair=True)

    @staticmethod
    def _forget_batches_in(tx, repair):
        """遗忘前保留批次的归属和对外操作状态，之后只接回仍可重做的请求。"""
        legacy = ""
        if repair:
            # 老版本可能已撤下整批草稿。只有因该次失效而取消的投递才可恢复，
            # 已送达、结果待核对和发生过外部操作的活动仍按原回执处理。
            legacy = """ UNION SELECT d.activity_id FROM deliveries d
                JOIN context_invalidations c ON c.activity_id=d.activity_id AND c.reason=d.error
                WHERE c.reason IN (?,?) AND d.status='cancelled' AND d.attempts=0
                AND EXISTS(SELECT 1 FROM audit link
                    WHERE link.event_type='inbox.reply_linked' AND link.entity_id IN
                      (SELECT event_id FROM inbox WHERE review_activity_id=d.activity_id)
                    AND json_extract(link.data,'$.delivery_id')=d.id)
                AND NOT EXISTS(SELECT 1 FROM audit h WHERE
                    (h.entity_id=d.id AND h.event_type='delivery.cancelled') OR
                    (h.entity_id=d.activity_id AND h.event_type='delivery.stale_drafts_withdrawn'
                     AND d.id IN (SELECT value FROM json_each(h.data,'$.deliveries'))))
                AND EXISTS(SELECT 1 FROM inbox i
                    WHERE i.review_activity_id=d.activity_id AND i.status='reviewed'
                    AND i.decision='reply')"""
        return tx.execute(
            "WITH active(id) AS (SELECT activity_id FROM inbox_leases UNION SELECT activity_id "
            f"FROM deliveries WHERE status='pending' AND activity_id IS NOT NULL{legacy}) "
            "SELECT a.id,a.root_id,a.trigger_event_ids,c.reason AS previous_reason,"
            "EXISTS(SELECT 1 FROM deliveries d "
            "WHERE d.activity_id=a.id AND d.status IN ('sending','unknown','sent')) OR EXISTS("
            "SELECT 1 FROM tool_calls t WHERE t.activity_id=a.id AND coalesce(t.effect,'external')"
            "='external' AND t.status!='failed') OR EXISTS(SELECT 1 FROM activity_decisions d "
            "WHERE d.activity_id=a.id AND d.kind!='chat') AS acted "
            "FROM active JOIN activities a ON a.id=active.id "
            "JOIN scheduler_jobs j ON j.activity_id=a.id AND j.lane='chat' "
            "LEFT JOIN context_invalidations c ON c.activity_id=a.id",
            LEGACY_FORGET_REASONS if repair else (),
        ).fetchall()

    def forget_sources_in(self, tx, sources, *, memory_ids=(), reason, repair=False):
        event_ids = {ref[6:] for ref in sources if ref.startswith("event:")}
        encoded = encode(sorted(sources))
        batches = self._forget_batches_in(tx, repair)
        # 保留已审阅的实际决定。遗忘的请求退出队列，同批仍有效的来信才能独立接回。
        if event_ids:
            tx.execute(
                "UPDATE inbox SET status='ignored',decision=CASE WHEN status='reviewed' "
                "THEN decision END,reason=CASE WHEN status='reviewed' THEN reason ELSE ? END,"
                "revisit_at=NULL,recovery_root_id=NULL WHERE status!='ignored' "
                "AND event_id IN (SELECT value FROM json_each(?))",
                (reason, encode(sorted(event_ids))),
            )
        new = [
            r[0]
            for r in tx.execute(
                "SELECT value FROM json_each(?) WHERE NOT EXISTS "
                "(SELECT 1 FROM memory_suppression s WHERE s.source_id=value)",
                (encoded,),
            )
        ]
        affected = (
            self.k.memory.suppress_sources_in(tx, new, memory_ids=memory_ids, reason=reason)
            if new or memory_ids
            else set()
        )
        now = timestamp(self.k.clock.now())
        for batch in batches:
            aid = batch["id"]
            assigned = not event_ids.isdisjoint(json.loads(batch["trigger_event_ids"]))
            invalid = tx.execute(
                "SELECT 1 FROM context_invalidations WHERE activity_id=?", (aid,)
            ).fetchone()
            previous = batch["previous_reason"]
            lost_context = invalid and (
                previous is None or (repair and previous in LEGACY_FORGET_REASONS)
            )
            if not (assigned or lost_context):
                continue
            if not invalid:
                # 已领取、尚未生成首轮输入的聊天还没有来源使用记录。
                self.k.memory._invalidate_activities(tx, {aid}, reason)
            if batch["acted"]:
                self.close_leases_in(tx, aid, "no_reply", "原批次已有对外操作，请核对原回执")
            else:
                tx.execute(
                    "UPDATE inbox SET recovery_root_id=? WHERE status IN ('pending','deferred') "
                    "AND event_id IN (SELECT event_id FROM inbox_leases WHERE activity_id=?)",
                    (batch["root_id"], aid),
                )
                tx.execute("DELETE FROM inbox_leases WHERE activity_id=?", (aid,))
                tx.execute(
                    "UPDATE inbox SET status='pending',decision=NULL,reason=NULL,reviewed_at=NULL,"
                    "revisit_at=NULL,review_activity_id=NULL,recovery_root_id=? "
                    "WHERE review_activity_id=? AND status='reviewed' AND decision='reply'",
                    (batch["root_id"], aid),
                )
            if not self.finish_released_in(tx, aid):
                tx.execute(
                    "UPDATE scheduler_jobs SET status='held',reason=?,updated_at=? "
                    "WHERE activity_id=? AND status!='done'",
                    (reason, now, aid),
                )
        return affected

    def finish_released_in(self, tx, activity_id):
        """失效聊天交回所有来信后，等在途工作和投递有了结果再退出调度。"""
        row = tx.execute(
            """SELECT a.status,c.reason FROM scheduler_jobs j
               JOIN activities a ON a.id=j.activity_id
               JOIN context_invalidations c ON c.activity_id=a.id
               WHERE a.id=? AND j.lane='chat' AND j.status!='done'
                 AND NOT EXISTS(SELECT 1 FROM inbox_leases WHERE activity_id=a.id)
                 AND NOT EXISTS(SELECT 1 FROM work WHERE activity_id=a.id
                                AND status IN ('running','unknown'))
                 AND NOT EXISTS(SELECT 1 FROM deliveries WHERE activity_id=a.id
                                AND status IN ('pending','sending','unknown'))""",
            (activity_id,),
        ).fetchone()
        if not row:
            return None
        if row["status"] not in ("completed", "cancelled", "failed"):
            self.k.activities.transition_in(tx, activity_id, "cancelled")
        tx.execute("DELETE FROM scheduler_model_waits WHERE activity_id=?", (activity_id,))
        tx.execute(
            "UPDATE scheduler_jobs SET status='done',reason=?,updated_at=? WHERE activity_id=?",
            (row["reason"], timestamp(self.k.clock.now()), activity_id),
        )
        return row["reason"]

    def assert_request_in(self, tx, activity_id):
        activity = tx.execute(
            "SELECT a.conversation_id,a.trigger_event_ids,"
            "json_extract(a.checkpoint,'$.agent.recheck_through') AS recheck_through, "
            "json_extract(a.checkpoint,'$.group_revisit') AS revisit "
            "FROM activities a JOIN scheduler_jobs j "
            "ON j.activity_id=a.id WHERE a.id=? AND j.lane='chat'",
            (activity_id,),
        ).fetchone()
        if not activity:
            return
        rows = tx.execute(
            "SELECT e.id,e.rowid AS sequence,e.received_at,i.status,i.decision,"
            "i.review_activity_id,"
            "l.activity_id AS lease FROM events e JOIN inbox i ON i.event_id=e.id "
            "LEFT JOIN inbox_leases l ON l.event_id=e.id WHERE e.id IN "
            "(SELECT value FROM json_each(?)) AND e.conversation_id=?",
            (activity["trigger_event_ids"], activity["conversation_id"]),
        ).fetchall()
        if not rows or len(rows) != len(json.loads(activity["trigger_event_ids"])):
            raise ObsoleteChatRequest("原请求缺少可核对的来信")
        through = max(activity["recheck_through"] or 0, max(row["sequence"] for row in rows))
        # 已经分别结案或暂缓的来信保留原决定。完成收件审阅前崩溃时仍接回整批租约。
        targets = reply_event_ids_in(tx, activity_id, applied_only=True)
        target_set = set(targets)
        rows = [row for row in rows if row["id"] in target_set]
        if not rows:
            raise ObsoleteChatRequest("原批次没有待回复的来信")
        for row in rows:
            leased = row["lease"] == activity_id and row["status"] in ("pending", "deferred")
            reviewed = (
                row["lease"] is None
                and row["status"] == "reviewed"
                and row["decision"] == "reply"
                and row["review_activity_id"] == activity_id
            )
            if not leased and not reviewed:
                raise ObsoleteChatRequest("原请求已由其他入口处置")
        cutoff = self.k.clock.now() - timedelta(
            hours=self.k.scheduler.settings().max_message_age_hours
        )
        if min(row["received_at"] for row in rows) < timestamp(cutoff):
            raise ObsoleteChatRequest("原请求已超过收件时效", expired=True)
        if tx.execute(
            "SELECT 1 FROM events e JOIN inbox i ON i.event_id=e.id WHERE e.conversation_id=:chat "
            f"AND i.status!='ignored' AND e.rowid>:through AND NOT {WITHIN_REVISIT} "
            "AND NOT EXISTS (SELECT 1 FROM chat_batch_followups f "
            "WHERE f.activity_id=:activity AND f.event_id=e.id "
            "AND i.status IN ('pending','deferred') AND NOT EXISTS "
            "(SELECT 1 FROM inbox_leases l WHERE l.event_id=f.event_id)) LIMIT 1",
            event_bindings(json.loads(activity["revisit"]) if activity["revisit"] else None)
            | {"chat": activity["conversation_id"], "through": through, "activity": activity_id},
        ).fetchone():
            raise ObsoleteChatRequest("同一会话已有更新来信，旧请求等待核对")
        return targets, through

    def close_leases_in(self, tx, activity_id, decision, reason):
        leased = [
            r[0]
            for r in tx.execute(
                "SELECT l.event_id FROM inbox_leases l JOIN inbox i ON i.event_id=l.event_id "
                "WHERE l.activity_id=? AND i.status IN ('pending','deferred')",
                (activity_id,),
            )
        ]
        if leased:
            self.k.inbox.resolve_in(
                tx,
                ReviewDecision(event_ids=leased, decision=decision, reason=reason),
                activity_id=activity_id,
            )
        tx.execute("DELETE FROM inbox_leases WHERE activity_id=?", (activity_id,))

    def withdraw_in(self, tx, activity_id, reason):
        now = timestamp(self.k.clock.now())
        drafts = tx.execute(
            "UPDATE deliveries SET status='cancelled',payload='{}',error=?,updated_at=? "
            "WHERE activity_id=? AND status='pending' RETURNING id",
            (reason, now, activity_id),
        ).fetchall()
        if not drafts:
            return
        audit(
            tx,
            "delivery.stale_drafts_withdrawn",
            activity_id,
            {"deliveries": [r["id"] for r in drafts], "reason": reason},
            now,
        )
        activity = tx.execute(
            "SELECT a.* FROM activities a JOIN scheduler_jobs j ON j.activity_id=a.id "
            "WHERE a.id=? AND j.lane='chat' AND a.status='completed'",
            (activity_id,),
        ).fetchone()
        if not activity:
            return
        checkpoint = json.loads(activity["checkpoint"])
        agent = checkpoint.get("agent", {})
        result = agent.get("result") or {}
        if result.get("delivery_id") not in {row["id"] for row in drafts}:
            return
        # 计划告知、主动联系等由各自流程核对；仅重新领取原聊天回复。
        decision = tx.execute(
            "SELECT kind FROM activity_decisions WHERE activity_id=?", (activity_id,)
        ).fetchone()
        blocked = None
        disposition = "no_reply"
        if decision and decision["kind"] != "chat":
            blocked = "旧草稿已撤回，请在原目标中核对"
        elif tx.execute(
            "SELECT 1 FROM deliveries WHERE activity_id=? "
            "AND status IN ('sending','unknown','sent') "
            "UNION ALL SELECT 1 FROM work WHERE activity_id=? AND status IN ('running','unknown')",
            (activity_id, activity_id),
        ).fetchone():
            blocked = "已有投递或在途工作，请先核对实际结果"
        else:
            try:
                targets, through = self.assert_request_in(tx, activity_id)
            except ObsoleteChatRequest as exc:
                blocked = str(exc)
                disposition = "expired" if exc.expired else "no_reply"
                tx.execute(
                    "UPDATE inbox SET decision=?,reason=? WHERE review_activity_id=? "
                    "AND status='reviewed' AND decision='reply'",
                    (disposition, blocked, activity_id),
                )
        message = blocked or "旧草稿已撤回，等待在原请求中刷新资料"
        agent.update(result=None, pending=None, stopped_reason=message)
        if blocked:
            self.close_leases_in(tx, activity_id, disposition, blocked)
        else:
            # 即使在活动完成与收件收尾之间中断，已有租约也能幂等接回。
            pending_ids = encode(targets)
            tx.execute(
                "INSERT OR IGNORE INTO inbox_leases SELECT value,? FROM json_each(?)",
                (activity_id, pending_ids),
            )
            tx.execute(
                "UPDATE inbox SET status='pending',decision=NULL,reason=NULL,reviewed_at=NULL,"
                "revisit_at=NULL,review_activity_id=NULL WHERE review_activity_id=? AND "
                "event_id IN (SELECT value FROM json_each(?))",
                (activity_id, pending_ids),
            )
            if len(targets) < len(json.loads(activity["trigger_event_ids"])):
                tx.execute(
                    "UPDATE activities SET trigger_event_ids=? WHERE id=?",
                    (pending_ids, activity_id),
                )
                agent["recheck_through"] = through
            agent["recheck_request"] = True
        tx.execute(
            "UPDATE activity_decisions SET status='invalidated',payload='{}' "
            "WHERE activity_id=? AND kind='chat'",
            (activity_id,),
        )
        tx.execute(
            "UPDATE activities SET checkpoint=?,status=?,version=version+1,updated_at=? WHERE id=?",
            (encode(checkpoint), "completed" if blocked else "paused", now, activity_id),
        )
        tx.execute(
            "UPDATE scheduler_jobs SET status=?,reason=?,updated_at=? WHERE activity_id=?",
            ("done" if blocked else "ready", message, now, activity_id),
        )
        self.k.notify()
