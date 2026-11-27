"""持久收件与审阅决策。入站路径不会调用模型。"""

from __future__ import annotations

import json
from collections import OrderedDict
from uuid import uuid4

from mkbot.domain.errors import Conflict, NotFound
from mkbot.domain.models import InboundEvent, ReviewDecision
from mkbot.runtime.clock import timestamp
from mkbot.runtime.lifecycle import Lifecycle, audit
from mkbot.storage.database import encode

_INBOX = (
    "FROM inbox i JOIN events e ON e.id=i.event_id "
    "LEFT JOIN chat_conversations c ON c.id=e.conversation_id "
)
_SEARCH = (
    "instr(lower(coalesce(c.title,'')||' '||e.conversation_id||' '||e.sender_id||' '||"
    "CASE WHEN i.recalled_at IS NULL THEN coalesce(json_extract(e.payload,'$.text'),'') "
    "ELSE '' END),lower(?))>0"
)


class InboxService:
    def __init__(self, lifecycle: Lifecycle) -> None:
        self.lifecycle, self.db, self.clock = lifecycle, lifecycle.db, lifecycle.clock
        self.on_change = None
        self.on_events_finalized_in = None
        self.voice_records_in = None

    def mark_recalled_in(
        self, tx, event_id: str, recalled_at: int | str, recalled_by: str | None = None
    ) -> None:
        tx.execute(
            "UPDATE inbox SET recalled_at=?,recalled_by=? WHERE event_id=?",
            (recalled_at, recalled_by, event_id),
        )

    def receive(self, event: InboundEvent) -> dict:
        with self.db.transaction() as tx:
            result = self.receive_in(tx, event)
        if self.on_change and not result["duplicate"]:
            self.on_change()
        return result

    def receive_in(
        self, tx, event: InboundEvent, *, self_echo=False, reply_to=None, ordinary=False
    ) -> dict:
        """允许渠道在同一事务中关联附件和会话；提交后由调用方通知调度器。"""
        now = timestamp(self.clock.now())
        data = event.model_dump(mode="json")
        if reply_to is not None:
            data["reply_to"] = reply_to
        if ordinary:
            data["attention"] = "ordinary"
        payload = encode(data)
        previous = tx.execute(
            "SELECT id,payload FROM events WHERE source=? AND external_id=?",
            (event.source, event.external_id),
        ).fetchone()
        if previous:
            if previous["payload"] != payload:
                raise Conflict("同一平台事件 ID 对应不同内容")
            return {"id": previous["id"], "duplicate": True}
        event_id = str(uuid4())
        tx.execute(
            "INSERT INTO events VALUES(?,?,?,?,?,?,?,?,?)",
            (
                event_id,
                event.source,
                event.external_id,
                event.conversation_id,
                event.sender_id,
                event.conversation_kind,
                payload,
                timestamp(event.occurred_at),
                now,
            ),
        )
        self_id = tx.execute("SELECT self_id FROM characters WHERE id='main'").fetchone()[0]
        status = "ignored" if self_echo or event.sender_id == self_id else "pending"
        tx.execute("INSERT INTO inbox(event_id,status) VALUES(?,?)", (event_id, status))
        arrival = {"status": status}
        if status == "pending" and (ordinary or event.conversation_kind == "group"):
            busy = tx.execute(
                "SELECT activity_id FROM scheduler_jobs "
                "WHERE status='running' AND lane!='chat' LIMIT 1"
            ).fetchone()
            if busy:
                arrival["busy_activity"] = busy[0]
        audit(tx, "inbox.received", event_id, arrival, now)
        return {"id": event_id, "duplicate": False, "status": status}

    def list(self, *, limit: int = 100, offset=0, status="", query="") -> list[dict]:
        limit = max(1, min(limit, 500))
        with self.db.read() as tx:
            rows = [
                dict(row)
                for row in tx.execute(
                    "SELECT e.*,i.status,i.decision,i.reason,i.reviewed_at,i.revisit_at,"
                    "EXISTS(SELECT 1 FROM memory_suppression s WHERE s.source_id='event:'||e.id) "
                    "AS source_forgotten,"
                    "i.recalled_at AS qq_recalled_at,i.recalled_by AS qq_recall_operator,"
                    "c.title AS chat_title,route.channel,route.peer "
                    f"{_INBOX}LEFT JOIN channel_routes route ON route.id=e.conversation_id "
                    f"WHERE (?='' OR i.status=?) AND (?='' OR {_SEARCH}) "
                    "ORDER BY e.received_at DESC,e.rowid DESC LIMIT ? OFFSET ?",
                    (status, status, query, query, limit, max(0, offset)),
                ).fetchall()
            ]
            voices = (
                self.voice_records_in(tx, [row["id"] for row in rows])
                if self.voice_records_in and rows
                else {}
            )
        return [
            row
            | {
                "payload": json.loads(row["payload"]),
                "voice_records": voices.get(row["id"], []),
            }
            for row in rows
        ]

    def page(self, status, query, offset, limit, *, anchor=None):
        query = query.strip()
        with self.db.transaction() as tx:
            if anchor:
                entry = tx.execute(
                    "SELECT e.received_at,e.rowid FROM inbox i JOIN events e ON e.id=i.event_id "
                    "WHERE i.event_id=?",
                    (anchor,),
                ).fetchone()
                if entry is None:
                    raise NotFound("未找到这条来信")
                status, query = "all", ""
                preceding = tx.execute(
                    "SELECT count(*) FROM events e JOIN inbox i ON i.event_id=e.id "
                    "WHERE (e.received_at,e.rowid)>(?,?)",
                    tuple(entry),
                ).fetchone()[0]
                offset = preceding // limit * limit
            if query:
                counts = dict(
                    tx.execute(
                        f"SELECT i.status,count(*) {_INBOX}WHERE {_SEARCH} GROUP BY i.status",
                        (query,),
                    )
                )
            else:
                counts = dict(tx.execute("SELECT status,count(*) FROM inbox GROUP BY status"))
            counts["all"] = sum(counts.values())
            if status == "auto":
                status = "pending" if counts.get("pending") else "all"
            rows = self.list(
                limit=limit + 1,
                offset=offset,
                status="" if status == "all" else status,
                query=query,
            )
            items = rows[:limit]
            traces = self.traces_in(tx, [r["id"] for r in items])
            for row in items:
                if row["qq_recalled_at"] is not None:
                    row["payload"] = {"text": ""}
                elif trace := traces.get(row["id"]):
                    if (
                        trace["review_activity"]
                        or trace["interrupted_activity"]
                        or trace["busy_activity"]
                        or trace["retained_activity"]
                    ):
                        row["handling"] = {
                            key: value
                            for key, value in trace.items()
                            if key not in {"event_id", "shift_sequence", "saved_position"}
                        }
            return {
                "items": items,
                "counts": counts,
                "status": status,
                "has_more": len(rows) > limit,
                "offset": offset,
            }

    @staticmethod
    def traces_in(tx, event_ids):
        return {
            row["event_id"]: dict(row)
            for row in tx.execute(
                """SELECT i.event_id, coalesce(l.activity_id,i.review_activity_id)
                          AS review_activity, json_extract(s.data,'$.activity_id')
                          AS interrupted_activity, json_extract(s.data,'$.reason')
                          AS attention_reason, s.occurred_at AS shifted_at, s.seq AS shift_sequence,
                          json_extract(s.data,'$.position') AS saved_position,
                          CASE WHEN json_extract(s.data,'$.precedence') IS NOT 'wait_elapsed'
                              OR owner.conversation_id IS NULL
                              OR owner.conversation_id=e.conversation_id
                              THEN json_extract(s.data,'$.eligible_at') END AS eligible_at,
                          json_extract(s.data,'$.waiting_since') AS waiting_since,
                          json_extract(s.data,'$.relationship_shortened')
                              AS relationship_shortened,
                          json_extract(s.data,'$.commitment_shortened') AS commitment_shortened,
                          json_extract(s.data,'$.commitment_deadline') AS commitment_deadline,
                          json_extract(s.data,'$.precedence') AS precedence,
                          json_extract(w.data,'$.activity_id') AS retained_activity,
                          json_extract(arr.data,'$.busy_activity') AS busy_activity,
                          (SELECT done.occurred_at FROM audit done
                           WHERE done.entity_id=coalesce(json_extract(s.data,'$.activity_id'),
                                json_extract(w.data,'$.activity_id'),json_extract(arr.data,'$.busy_activity'))
                           AND done.event_type='activity.transition'
                           AND json_extract(done.data,'$.status')='completed'
                           AND done.seq>arr.seq AND done.seq<(
                               SELECT min(d.seq) FROM activities a
                               JOIN audit d ON d.entity_id=a.id
                               WHERE a.conversation_id=e.conversation_id AND a.kind='chat'
                               AND d.event_type='scheduler.dispatched' AND d.seq>arr.seq
                               AND i.event_id IN
                                   (SELECT value FROM json_each(a.trigger_event_ids)))
                           ORDER BY done.seq LIMIT 1) AS finished_before_review,
                          (SELECT n.occurred_at FROM audit n
                           WHERE n.entity_id=json_extract(s.data,'$.activity_id')
                           AND n.event_type='scheduler.dispatched' AND n.seq>s.seq
                           ORDER BY n.seq LIMIT 1) AS redispatched_at
                   FROM inbox i JOIN events e ON e.id=i.event_id
                   LEFT JOIN inbox_leases l ON l.event_id=i.event_id
                   LEFT JOIN audit arr ON arr.entity_id=i.event_id
                       AND arr.event_type='inbox.received'
                   LEFT JOIN audit s ON s.seq=(SELECT max(seq) FROM audit
                       WHERE entity_id=i.event_id AND event_type='inbox.attention_received')
                   LEFT JOIN activities owner ON owner.id=json_extract(s.data,'$.activity_id')
                   LEFT JOIN audit w ON w.seq=(SELECT max(seq) FROM audit
                       WHERE entity_id=i.event_id AND event_type='inbox.plan_first')
                   WHERE i.event_id IN (SELECT value FROM json_each(?))""",
                (encode(event_ids),),
            )
        }

    def batches(self, *, limit: int = 100) -> list[dict]:
        """每个会话独立成批，不把不同私聊混入一个 Prompt。"""
        limit = max(1, min(limit, 500))
        rows = self.db.rows(
            "SELECT e.* FROM inbox i JOIN events e ON e.id=i.event_id "
            "WHERE i.status='pending' OR (i.status='deferred' AND i.revisit_at<=?) "
            "ORDER BY e.received_at,e.rowid LIMIT ?",
            (timestamp(self.clock.now()), limit),
        )
        groups: OrderedDict[str, list[dict]] = OrderedDict()
        for row in rows:
            groups.setdefault(row["conversation_id"], []).append(
                row | {"payload": json.loads(row["payload"])}
            )
        return [{"conversation_id": key, "events": events} for key, events in groups.items()]

    def resolve(self, decision: ReviewDecision) -> None:
        now = timestamp(self.clock.now())
        if decision.revisit_at and timestamp(decision.revisit_at) <= now:
            raise ValueError("再评估时间必须在未来")
        with self.db.transaction() as tx:
            self.lifecycle.check_admission(tx)
            self.resolve_in(tx, decision)

    def resolve_in(
        self,
        tx,
        decision: ReviewDecision,
        *,
        activity_id: str | None = None,
        delivery_id: str | None = None,
    ) -> None:
        """保存已产生的决策，调用方负责活动归属和准入。"""
        now = timestamp(self.clock.now())
        ids = list(dict.fromkeys(decision.event_ids))
        placeholders = ",".join("?" for _ in ids)
        rows = tx.execute(
            f"SELECT i.*,e.conversation_id FROM inbox i JOIN events e ON e.id=i.event_id "
            f"WHERE event_id IN ({placeholders})",
            ids,
        ).fetchall()
        if len(rows) != len(ids) or len({r["conversation_id"] for r in rows}) != 1:
            raise Conflict("审阅对象不存在或跨越了不同会话")
        if any(r["status"] not in ("pending", "deferred") for r in rows):
            raise Conflict("部分留言已完成审阅")
        tx.executemany(
            "UPDATE inbox SET "
            "status=?,decision=?,reason=?,reviewed_at=?,revisit_at=?,review_activity_id=?,"
            "review_count=review_count+1 "
            "WHERE event_id=?",
            [
                (
                    "deferred" if decision.decision == "defer" else "reviewed",
                    decision.decision,
                    decision.reason,
                    now,
                    timestamp(decision.revisit_at) if decision.revisit_at else None,
                    activity_id,
                    event_id,
                )
                for event_id in ids
            ],
        )
        if activity_id is None:
            tx.executemany("DELETE FROM inbox_leases WHERE event_id=?", [(key,) for key in ids])
        if activity_id and delivery_id and decision.decision == "reply":
            if not tx.execute(
                "SELECT 1 FROM deliveries WHERE id=? AND activity_id=? AND conversation_id=?",
                (delivery_id, activity_id, rows[0]["conversation_id"]),
            ).fetchone():
                raise Conflict("聊天回复的投递记录与本轮审阅不符")
            for key in ids:
                audit(
                    tx,
                    "inbox.reply_linked",
                    key,
                    {"activity_id": activity_id, "delivery_id": delivery_id},
                    now,
                )
        if decision.decision != "defer" and self.on_events_finalized_in:
            self.on_events_finalized_in(tx, ids)
        audit(
            tx,
            "inbox.reviewed",
            ids[0],
            decision.model_dump(mode="json") | {"activity_id": activity_id},
            now,
        )
