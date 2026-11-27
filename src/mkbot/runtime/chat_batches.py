"""在同一会话内领取来信。平台收件序号用于排队，平台时间只作为消息资料。"""

import json

from mkbot.runtime.scheduling import ChatChoice

ADDRESSED = (
    "((e.kind='private' OR json_extract(e.payload,'$.directed')=1) "
    "AND coalesce(json_extract(e.payload,'$.attention'),'direct')!='ordinary')"
)

# 网页留言可能被后来的直接来信越过；未审的另一批来信不自动拼进当前对话。
WEB_ASSIGNED_OR_REVIEWED = """(NOT :internal OR i.status!='pending' OR i.review_count>0
    OR e.id IN (SELECT value FROM json_each(:triggers)))"""

UNCLAIMED = """
    FROM events e JOIN inbox i ON i.event_id=e.id
    LEFT JOIN inbox_leases l ON l.event_id=e.id
    WHERE e.conversation_id=:chat AND l.event_id IS NULL
        AND (i.status='pending' OR (i.status='deferred' AND i.revisit_at<=:now))
        AND (:cutoff IS NULL OR e.rowid<=:cutoff)
"""


def reply_event_ids_in(tx, activity_id, *, applied_only=False):
    row = tx.execute(
        "SELECT a.trigger_event_ids,d.payload FROM activities a LEFT JOIN activity_decisions d "
        "ON d.activity_id=a.id AND d.kind='chat' AND (d.status='applied' OR "
        "(d.status='pending' AND NOT ?)) WHERE a.id=?",
        (applied_only, activity_id),
    ).fetchone()
    if not row:
        return []
    assigned = json.loads(row["trigger_event_ids"])
    payload = json.loads(row["payload"]) if row["payload"] else {}
    if not payload.get("overrides"):
        return assigned
    reviews = ChatChoice.model_validate(payload).reviews(assigned)
    replied = {key for group in reviews if group.decision == "reply" for key in group.event_ids}
    return [key for key in assigned if key in replied]


def next_chat(jobs, candidates, prefer_ordinary):
    """两类均就绪时轮流服务。已领取的重试与新来信共用同一个定向队列。"""
    addressed = [r for r in (*jobs, *candidates) if r["first_addressed"] is not None]
    if prefer_ordinary or not addressed:
        for job in jobs:
            if job["first_addressed"] is None:
                return job, False
        ordinary = [
            r
            for r in candidates
            if r["first_addressed"] is None
            or (not r["private"] and r["first_event"] != r["first_addressed"])
        ]
        if ordinary:
            return min(ordinary, key=lambda r: (-r["ordinary_score"], r["first_event"])), False
        if addressed:
            # 没有普通来信占用这一轮时可恢复原活动，或按等待、关系和承诺分配。
            # 下一次聊天机会仍交给收件最早的定向请求。
            return (jobs[0] if jobs else candidates[0]), True
    if addressed:
        return min(addressed, key=lambda r: r["first_addressed"]), True
    return None, False


def internal_batch(tx, chat, now, cutoff, limit, addressed):
    rows = tx.execute(
        "SELECT e.id FROM events e JOIN inbox i ON e.id=i.event_id "
        "LEFT JOIN inbox_leases l ON l.event_id=e.id WHERE e.conversation_id=? "
        "AND l.event_id IS NULL AND (i.status='pending' OR "
        "(i.status='deferred' AND i.revisit_at<=?)) "
        f"AND e.rowid<=coalesce(?,e.rowid) AND coalesce({ADDRESSED},0)=? "
        "ORDER BY e.received_at,e.rowid LIMIT ?",
        (chat, now, cutoff, addressed, 1 if cutoff is None else limit),
    ).fetchall()
    return [row["id"] for row in rows], None


def external_batch(tx, chat, now, cutoff, limit, prefer_addressed, ordinary_anchor=None):
    args = {"chat": chat, "now": now, "cutoff": cutoff, "limit": limit}
    fields = f"SELECT e.id,e.rowid AS seq,e.source,e.sender_id,e.kind,{ADDRESSED} AS addressed "
    anchor = None
    if prefer_addressed:
        anchor = tx.execute(
            fields + UNCLAIMED + f" AND {ADDRESSED} ORDER BY e.rowid LIMIT 1", args
        ).fetchone()
    if anchor is None:
        rows = tx.execute(fields + UNCLAIMED + " ORDER BY e.rowid LIMIT :limit", args).fetchall()
        if not rows or not rows[0]["addressed"]:
            ids = []
            for row in rows:
                if row["addressed"]:
                    break  # 不能把另一人的明确请求顺带按本批闲聊处置。
                ids.append(row["id"])
            if ordinary_anchor and ordinary_anchor not in ids:
                trigger = tx.execute(
                    fields + UNCLAIMED + f" AND e.id=:trigger AND NOT coalesce({ADDRESSED},0)",
                    args | {"trigger": ordinary_anchor},
                ).fetchone()
                if trigger:
                    ids = [*ids[: limit - 1], ordinary_anchor]
            return ids, []
        anchor = rows[0]

    # 领取该请求及随后同一人的补充，或平台明确引用该请求的来信。
    # 一批装不下时额外保留最近四条的只读出处，下一轮仍可领取它们。
    args.update(
        seq=anchor["seq"],
        source=anchor["source"],
        sender=anchor["sender_id"],
        ref="event:" + anchor["id"],
    )
    related = (
        UNCLAIMED
        + """
        AND e.rowid>=:seq AND ((e.source=:source AND e.sender_id=:sender)
            OR json_extract(e.payload,'$.reply_to')=:ref)
    """
    )
    rows = tx.execute(
        "SELECT e.id,e.rowid AS seq " + related + " ORDER BY e.rowid LIMIT :limit+1", args
    ).fetchall()
    ids = [r["id"] for r in rows[:limit]]
    if len(rows) <= limit:
        if anchor["kind"] == "private" and len(ids) < limit:
            # 先留位置给同一人的问题及后续补充，余位合看问题之前积压的普通/表情来信。
            faces = tx.execute(
                "SELECT e.id "
                + UNCLAIMED
                + " AND e.rowid<:seq AND e.source=:source AND e.sender_id=:sender "
                "AND json_extract(e.payload,'$.attention')='ordinary' "
                "ORDER BY e.rowid LIMIT :remaining",
                args | {"remaining": limit - len(ids)},
            )
            ids.extend(r["id"] for r in faces)
        return ids, []
    followups = tx.execute(
        "SELECT e.id " + related + " AND e.rowid>=:overflow AND NOT EXISTS "
        "(SELECT 1 FROM memory_suppression s WHERE s.source_id='event:'||e.id) "
        "ORDER BY e.rowid DESC LIMIT 4",
        args | {"overflow": rows[limit]["seq"]},
    ).fetchall()
    return ids, [r["id"] for r in followups]
