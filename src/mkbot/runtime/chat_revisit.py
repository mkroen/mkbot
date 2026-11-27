"""重新审阅群消息时冻结本群已收到的更新及已送达的回复。"""

from mkbot.storage.database import encode

# 各读入口先限定 conversation_id。延伸的事件必须同为这群的公开消息且来自原渠道。
WITHIN_REVISIT = """(e.rowid<=:revisit_edge AND e.kind='group'
                     AND e.source IN (SELECT value FROM json_each(:revisit_sources)))"""


def event_bindings(window):
    return {
        "revisit_edge": window["edge"] if window else 0,
        "revisit_sources": encode(window["sources"] if window else []),
    }


def capture_in(tx, conversation, ids, cutoff, now):
    targets = {"chat": conversation, "ids": encode(ids), "now": now}
    sources = [
        r[0]
        for r in tx.execute(
            """SELECT DISTINCT e.source FROM inbox i JOIN events e ON e.id=i.event_id
           WHERE e.id IN (SELECT value FROM json_each(:ids)) AND e.conversation_id=:chat
           AND e.kind='group' AND i.status='deferred' AND i.revisit_at<=:now ORDER BY e.source""",
            targets,
        )
    ]
    audit_seq = None
    if cutoff is not None:
        boundary = tx.execute(
            """SELECT e.received_at,a.seq FROM events e LEFT JOIN audit a ON a.entity_id=e.id
               AND a.event_type='inbox.received' WHERE e.rowid=?""",
            (cutoff,),
        ).fetchone()
        if not boundary:
            return None
        now, audit_seq = boundary[0], boundary[1] or 0
    # 同一时刻，原请求可能先于公告被审阅。只带回确实使用过这条公告的
    # 复查活动在本群已送达的回复。公告仍需独立决定是否有新的问题要回答。
    receipts = [
        "delivery:" + r[0]
        for r in tx.execute(
            """SELECT d.id FROM events e
               JOIN activity_sources s ON s.source_id='event:'||e.id
               JOIN activities a ON a.id=s.activity_id AND a.conversation_id=:chat
               JOIN deliveries d ON d.activity_id=a.id AND d.conversation_id=:chat
               JOIN audit sent ON sent.entity_id=d.id AND sent.event_type='delivery.settled'
               WHERE e.id IN (SELECT value FROM json_each(:ids)) AND e.conversation_id=:chat
               AND e.kind='group' AND e.source IN
                   (SELECT value FROM json_each(a.checkpoint,'$.group_revisit.sources'))
               AND e.rowid<=json_extract(a.checkpoint,'$.group_revisit.edge')
               AND e.rowid>(SELECT max(rowid) FROM events WHERE id IN
                            (SELECT value FROM json_each(a.trigger_event_ids)))
               AND d.status='sent' AND json_extract(sent.data,'$.status')='sent'
               AND NOT EXISTS (SELECT 1 FROM memory_suppression
                               WHERE source_id IN ('event:'||e.id,'delivery:'||d.id))
               AND (:cutoff IS NULL OR sent.seq<=:cutoff)
               GROUP BY d.id ORDER BY max(sent.seq) DESC LIMIT 8""",
            targets | {"cutoff": audit_seq},
        )
    ]
    if not sources and not receipts:
        return None
    edge = tx.execute(
        """SELECT coalesce(max(e.rowid),0) FROM events e
           WHERE e.conversation_id=? AND e.kind='group'
           AND e.source IN (SELECT value FROM json_each(?)) AND (? IS NULL OR e.rowid<=?)""",
        (conversation, encode(sources), cutoff, cutoff),
    ).fetchone()[0]
    if sources and audit_seq is None:
        audit_seq = tx.execute("SELECT coalesce(max(seq),0) FROM audit").fetchone()[0]
    return {
        "edge": edge,
        "audit": audit_seq or 0,
        "at": now if sources else None,
        "sources": sources,
        "receipts": receipts,
    }
