"""用同一发信人的收件时间、关系和本群承诺分配注意力。"""

import json
from datetime import datetime, timedelta

from mkbot.runtime.activities import handoff_position
from mkbot.runtime.chat_batches import ADDRESSED
from mkbot.runtime.clock import timestamp
from mkbot.runtime.lifecycle import audit
from mkbot.storage.database import encode


def finishing_deadline(db, activity_id, now, grace):
    """只有当前执行轮次进入截止前的最后一个普通等待窗口时，才比较双方期限。"""
    if not activity_id or not grace:
        return None
    rows = db.rows(
        "SELECT p.deadline_at FROM plan_runs r JOIN activity_plans p ON p.activity_id=r.plan_id "
        "JOIN activities a ON a.id=r.plan_id "
        "WHERE r.activity_id=? AND r.applied=0 AND a.status='waiting' "
        "AND p.deadline_at>? AND p.deadline_at<=?",
        (activity_id, timestamp(now), timestamp(now + timedelta(seconds=grace))),
    )
    return datetime.fromisoformat(rows[0]["deadline_at"]) if rows else None


def continuing_work(jobs, now):
    """只给下一项实际可续做的工作比较期限。全新计划先遵循平时的收件次序。"""
    for job in jobs:
        if job["lane"] == "chat" or (job["due_at"] and job["due_at"] > now):
            continue
        if job["status"] == "yielded" or job["activity_status"] == "interrupted":
            return job["activity_id"]
        break
    return None


def plan_wait_in(tx, event_id, activity_id):
    row = tx.execute(
        "SELECT occurred_at,data FROM audit WHERE entity_id=? "
        "AND event_type='inbox.plan_first' "
        "AND json_extract(data,'$.activity_id')=? ORDER BY seq DESC LIMIT 1",
        (event_id, activity_id),
    ).fetchone()
    return (json.loads(row["data"]) | {"at": row["occurred_at"]}) if row else None


def _record_plan_waits(db, activity_id, candidates, now):
    waits = [wait for row in candidates for wait in row.get("plan_waits", ())]
    if not waits:
        return
    with db.transaction() as tx:
        for seq, data in waits:
            if not data["normally_eligible_at"] <= now < data["reconsider_at"]:
                continue
            tx.execute(
                "INSERT INTO audit(event_type,entity_id,data,occurred_at) "
                "SELECT 'inbox.plan_first',e.id,?,? FROM events e JOIN inbox i ON i.event_id=e.id "
                "WHERE e.rowid=? AND (i.status='pending' OR "
                "(i.status='deferred' AND i.revisit_at<=?)) AND NOT EXISTS "
                "(SELECT 1 FROM inbox_leases l WHERE l.event_id=e.id) AND NOT EXISTS "
                "(SELECT 1 FROM audit h WHERE h.entity_id=e.id AND h.event_type='inbox.plan_first' "
                "AND json_extract(h.data,'$.activity_id')=?)",
                (encode({"activity_id": activity_id, **data}), now, seq, now, activity_id),
            )


def handoff_for_chat(db, activity_id, step, candidates, now):
    for row in candidates:
        if row["interrupt_at"] > now:
            continue
        with db.transaction() as tx:
            event = tx.execute(
                "SELECT e.id FROM events e JOIN inbox i ON i.event_id=e.id "
                "WHERE e.rowid=? AND e.conversation_id=? AND (i.status='pending' OR "
                "(i.status='deferred' AND i.revisit_at<=?)) AND NOT EXISTS "
                "(SELECT 1 FROM inbox_leases l WHERE l.event_id=e.id)",
                (row["interrupt_seq"], row["conversation_id"], now),
            ).fetchone()
            if not event:
                continue
            event_id = event["id"]
            detail = {
                "reason": row["interrupt_reason"],
                "position": handoff_position(tx, activity_id, step),
                "waiting_since": row["waiting_since"],
                "eligible_at": row["interrupt_at"],
                "relationship_shortened": row["relationship_shortened"],
                "commitment_shortened": row["commitment_shortened"],
                "commitment_deadline": row["commitment_deadline"],
            }
            if row["precedence"]:
                detail["precedence"] = row["precedence"]
            elif wait := plan_wait_in(tx, event_id, activity_id):
                if wait["reconsider_at"] <= now:
                    detail["eligible_at"] = max(detail["eligible_at"], wait["reconsider_at"])
                    detail["precedence"] = "wait_elapsed"
            audit(
                tx,
                "scheduler.attention_shift",
                activity_id,
                detail | {"conversation_id": row["conversation_id"], "event_id": event_id},
                now,
            )
            audit(
                tx, "inbox.attention_received", event_id, detail | {"activity_id": activity_id}, now
            )
            return True
    _record_plan_waits(db, activity_id, candidates, now)
    return False


def pending_conversations(db, now, include_external):
    # 同一人的多条普通发言只需一个队首；调度不读取消息正文。
    return db.rows(
        f"""WITH eligible AS (
            SELECT e.rowid AS seq,e.conversation_id AS chat,e.received_at AS at,e.source,
                e.sender_id AS sender,e.kind='private' AS private,
                json_extract(e.payload,'$.directed') AS directed,
                coalesce({ADDRESSED},0) AS addressed,
                c.id IS NOT NULL AS internal,i.status='deferred' AS deferred
            FROM events e JOIN inbox i ON i.event_id=e.id
            LEFT JOIN inbox_leases l ON l.event_id=e.id
            LEFT JOIN chat_conversations c ON c.id=e.conversation_id
            WHERE l.event_id IS NULL AND (i.status='pending' OR
                (i.status='deferred' AND i.revisit_at<=?)) AND (? OR c.id IS NOT NULL)
                AND e.rowid<=coalesce(
                    (SELECT wake_cutoff FROM scheduler_state WHERE id='main'),e.rowid)
        ), senders AS (
            SELECT chat,source,sender,internal AND addressed AS web_request,
                min(at) AS oldest,max(at) AS newest,min(seq) AS first,
                min(seq) FILTER (WHERE addressed) AS request,
                min(seq) FILTER (WHERE NOT addressed) AS ordinary,
                max(private) AS private,max(directed) AS directed,max(internal) AS internal,
                max(deferred) AS deferred,count(*) AS n FROM eligible
                GROUP BY chat,source,sender,web_request
        ), batches AS (SELECT chat AS conversation_id,min(oldest) AS oldest,max(newest) AS newest,
            min(first) AS first_event,min(request) AS first_addressed,
            max(private) AS private,max(directed) AS directed,max(internal) AS internal,
            max(deferred) AS deferred,sum(n) AS count,json_group_array(json_object(
                'source',source,'sender',sender,'request',request,'ordinary',ordinary,
                'ordinary_at',(SELECT received_at FROM events WHERE rowid=ordinary)))
                AS participants
            FROM senders GROUP BY chat,web_request)
            SELECT b.*,e.received_at AS addressed_since FROM batches b
            LEFT JOIN events e ON e.rowid=b.first_addressed""",
        (now, include_external),
    )


def rank_conversation(k, row, now, grace, relationships, work_deadline=None):
    ordinary_score = float("-inf")
    ordinary_trigger = None
    addressed_weights = (0, 0)
    for person in json.loads(row.pop("participants")):
        key = person["source"], person["sender"]
        if key not in relationships:
            relationships[key] = k.relationships.attention([person])
        relationship = relationships[key]
        commitment, deadline = k.commitments.attention_terms(row["conversation_id"], "/".join(key))
        bonus = relationship + commitment
        if person["request"] is not None and person["request"] == row["first_addressed"]:
            addressed_weights = (relationship, commitment)
        if person["ordinary"] is None:
            continue
        since = datetime.fromisoformat(person["ordinary_at"])
        ordinary_score = max(ordinary_score, max(0, (now - since).total_seconds()) / 60 + bonus)
        delay = max(grace / 2, grace - relationship * 30)
        ordinary_due = since + timedelta(seconds=delay)
        due = ordinary_due
        promise_due = datetime.fromisoformat(deadline) if deadline and commitment else None
        if promise_due:
            # 临近始于截止前一个普通等待窗口。到那时才可因约定缩短等待。
            near_at = promise_due - timedelta(seconds=grace)
            expedited = since + timedelta(seconds=max(grace / 2, grace - bonus * 30))
            due = min(ordinary_due, max(near_at, expedited))
        normally_due = due
        prior_promise = bool(work_deadline and promise_due and promise_due <= work_deadline)
        if work_deadline and not prior_promise:
            due = max(due, min(work_deadline, due + timedelta(seconds=grace)))
            if normally_due <= now < due:
                row.setdefault("plan_waits", []).append(
                    (
                        person["ordinary"],
                        {
                            "normally_eligible_at": timestamp(normally_due),
                            "reconsider_at": timestamp(due),
                            "plan_deadline": timestamp(work_deadline),
                        },
                    )
                )
        candidate = (timestamp(due), person["ordinary"])
        if ordinary_trigger is None or candidate < ordinary_trigger:
            ordinary_trigger = candidate
            row.update(
                interrupt_at=candidate[0],
                interrupt_seq=candidate[1],
                waiting_since=person["ordinary_at"],
                interrupt_reason="关系或承诺缩短等待"
                if delay < grace or normally_due < ordinary_due
                else "普通来信已等待",
                relationship_bonus=relationship,
                commitment_bonus=commitment,
                relationship_shortened=bool(relationship and delay < grace),
                commitment_shortened=normally_due < ordinary_due,
                commitment_deadline=deadline
                if normally_due < ordinary_due or prior_promise
                else None,
                precedence="commitment" if prior_promise else None,
            )
    row["ordinary_score"] = ordinary_score if ordinary_trigger else 0
    if row["first_addressed"] is not None:
        since = row["addressed_since"]
        row.update(
            interrupt_at=since,
            interrupt_seq=row["first_addressed"],
            waiting_since=since,
            interrupt_reason="定向来信",
            relationship_bonus=addressed_weights[0],
            commitment_bonus=addressed_weights[1],
            relationship_shortened=False,
            commitment_shortened=False,
            commitment_deadline=None,
            precedence="addressed" if work_deadline else None,
        )
        priority = 100 if row["directed"] else 80
        row["score"] = (
            priority
            + max(0, (now - datetime.fromisoformat(since)).total_seconds()) / 60
            + sum(addressed_weights)
        )
    else:
        row["score"] = 20 + row["ordinary_score"]
