"""按本会话实际收件和送达记录挑选引用。引用只保存原件标识。"""

import json

from mkbot.domain.errors import Conflict, ContextInvalidated, NotFound
from mkbot.memory.service import allows


def _rows(tx, audience, *, query="", before=None, ref=None):
    # 两类消息在同一微秒内也可能交错到达。游标使用原回执顺序，不随新来信移动。
    event_filter = " AND e.id=:key" if ref else ""
    delivery_filter = " AND d.id=:key" if ref else ""
    sql = f"""
        WITH transcript(ref,at,seq,payload,owner) AS (
            SELECT 'event:'||e.id,e.received_at,(SELECT min(seq) FROM audit WHERE
                entity_id=e.id AND event_type='inbox.received'),e.payload,NULL
            FROM events e JOIN inbox i ON i.event_id=e.id
            WHERE e.conversation_id=:chat AND i.status!='ignored'{event_filter}
            UNION ALL
            SELECT 'delivery:'||d.id,coalesce(d.sent_at,d.updated_at),
                (SELECT max(seq) FROM audit WHERE entity_id=d.id AND
                (event_type='delivery.local_sent' OR (event_type='delivery.settled'
                    AND json_extract(data,'$.status')='sent'))),d.payload,d.activity_id
            FROM deliveries d WHERE d.conversation_id=:chat AND d.status='sent'{delivery_filter}
        ), entries AS (
            SELECT *,at||'/'||printf('%020d',coalesce(seq,0))||'/'||ref AS cursor,
                CASE WHEN json_type(payload,'$.text')='text' THEN json_extract(payload,'$.text')
                    ELSE '' END AS body FROM transcript
        )
        SELECT ref,at,owner,cursor,body,CASE WHEN json_type(payload,'$.attachments')='array'
            THEN json_extract(payload,'$.attachments') END AS attachments
        FROM entries WHERE (:ref IS NULL OR ref=:ref) AND (:before IS NULL OR cursor<:before)
            AND NOT EXISTS (SELECT 1 FROM memory_suppression WHERE source_id=ref)
            AND (:query='' OR instr(lower(body),lower(:query))
                OR json_array_length(payload,'$.attachments')>0
                OR EXISTS (SELECT 1 FROM memory_evidence WHERE source_id=ref AND role!='scope'))
        ORDER BY cursor DESC
    """
    return tx.execute(
        sql,
        {
            "chat": audience,
            "key": ref.partition(":")[2] if ref else None,
            "ref": ref,
            "before": before,
            # SQLite lower 只处理 ASCII。有大小写的非 ASCII 查询须按可见正文匹配。
            "query": query if query.isascii() or query.lower() == query.upper() else "",
        },
    )


def _source_allowed(tx, ref, audience):
    if tx.execute("SELECT 1 FROM memory_suppression WHERE source_id=?", (ref,)).fetchone():
        return False
    scope = tx.execute(
        "SELECT use_scope,disclosure_scope FROM memory_sources WHERE id=?", (ref,)
    ).fetchone()
    return not scope or all(allows(json.loads(value), audience) for value in scope)


def message_allowed_in(kernel, tx, audience, ref, owner):
    if not _source_allowed(tx, ref, audience):
        return False
    if owner:
        try:
            kernel.memory._assert_context(tx, owner)
        except (Conflict, ContextInvalidated, NotFound):
            return False
    return True


def _attachments(kernel, tx, audience, ref, items, activity_id=None):
    if ref.startswith("event:"):
        items = kernel.channels.resolve_attachments_in(
            tx, audience, ref.removeprefix("event:"), items
        )
    available = []
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            continue
        try:
            if item["id"].startswith("shared-") and ref.startswith("delivery:"):
                source, descriptor = item["source_ref"], item
            else:
                asset = kernel.assets.readable_asset(item["id"], audience)
                source = asset["source_ref"]
                if not source or (ref.startswith("event:") and source != ref):
                    continue
                descriptor = kernel.assets.describe(item["id"], audience)
                if source.startswith("tool:"):
                    descriptor.update(
                        {key: item[key] for key in ("project_id", "version") if key in item}
                    )
            if not _source_allowed(tx, source, audience):
                continue
            if activity_id:
                kernel.memory.select_sources_in(tx, activity_id, [source])
            available.append(descriptor)
        except (NotFound, Conflict):
            continue
    return available


def _preview(kernel, tx, audience, row, query, *, full=False):
    ref, body = row["ref"], row["body"]
    if not message_allowed_in(kernel, tx, audience, ref, row["owner"]):
        return None
    revised = False
    try:
        if ref.startswith("event:"):
            facts, revised, _ = kernel.memory.history_event_facts_in(tx, audience, ref, limit=None)
            if revised:
                body = " · ".join(f["content"] for f in facts)
    except (Conflict, ContextInvalidated, NotFound):
        return None
    files = (
        []
        if revised
        else _attachments(kernel, tx, audience, ref, json.loads(row["attachments"] or "[]"))
    )
    names = [item["name"] for item in files]
    if not body.strip() and not names:
        return None
    position = body.lower().find(query.lower())
    if position < 0 and not any(query.lower() in name.lower() for name in names):
        return None
    start = max(0, min(position - 35, len(body) - 160))
    excerpt = (
        ("…" if start else "")
        + body[start : start + 160]
        + ("…" if start + 160 < len(body) else "")
    )
    return {
        "source_ref": ref,
        "role": "user" if ref.startswith("event:") else "assistant",
        "at": row["at"],
        "text": body if full else excerpt,
        "attachment_names": names,
        "revised": revised,
    }


def options_in(kernel, tx, audience, *, query="", before=None, limit=20):
    query = query.strip()
    items, last = [], None
    for row in _rows(tx, audience, query=query, before=before):
        item = _preview(kernel, tx, audience, row, query)
        if item is None:
            continue
        if len(items) == limit:
            return {"items": items, "next_before": last}
        items.append(item)
        last = row["cursor"]
    return {"items": items, "next_before": None}


def preview_in(kernel, tx, audience, ref, *, full=False):
    row = _rows(tx, audience, ref=ref).fetchone()
    return _preview(kernel, tx, audience, row, "", full=full) if row else None


def source_files(kernel, audience, ref, activity_id):
    with kernel.db.transaction() as tx:
        row = _rows(tx, audience, ref=ref).fetchone()
        return (
            _attachments(
                kernel, tx, audience, ref, json.loads(row["attachments"] or "[]"), activity_id
            )
            if row
            else []
        )
