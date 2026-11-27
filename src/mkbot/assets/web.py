"""同一受众和网址的网页版本。一次事务保存正文、来源和本次浏览的回执。"""

import hashlib
from uuid import uuid4

from mkbot.domain.errors import Conflict, ContextInvalidated, NotFound
from mkbot.storage.database import encode

MAX_WEB_BYTES = 1024 * 1024


def record_capture(tx, context, page, edge, now):
    audience = context.conversation_id or "@self"
    body = page["text"].replace("\r\n", "\n").replace("\r", "\n")
    raw = body.encode("utf-8")
    if not body.strip() or len(raw) > MAX_WEB_BYTES:
        raise ValueError("网页需要有可见正文，单个版本最多 1 MiB")
    url, name = page["url"], page["title"].strip() or "未命名网页"
    sha = hashlib.sha256(raw).hexdigest()
    url_key = hashlib.sha256(url.encode()).hexdigest()
    edition = hashlib.sha256(encode([name, sha]).encode()).hexdigest()
    call_id = tx.execute(
        "SELECT id FROM tool_calls WHERE activity_id=? AND invocation_key=? AND status='running'",
        (context.activity_id, context.invocation_key),
    ).fetchone()[0]
    old = tx.execute(
        "SELECT id,body IS NULL AS withdrawn FROM web_pages "
        "WHERE audience=? AND url_key=? AND edition_key=?",
        (audience, url_key, edition),
    ).fetchone()
    if old:
        if old["withdrawn"]:
            raise Conflict("这份网页版本已被遗忘")
        page_id = old["id"]
    else:
        page_id = "web:" + str(uuid4())
        scope = encode([audience])
        tx.execute(
            "INSERT INTO memory_sources VALUES(?,'web_page','browser',?,?,?,?,0,NULL,?)",
            (page_id, context.conversation_id, scope, scope, now, now),
        )
        tx.execute(
            "INSERT INTO web_pages(id,audience,url_key,edition_key,version,url,name,body,sha256,"
            "size,characters,created_at,first_call) SELECT ?,?,?,?,coalesce(max(version),0)+1,"
            "?,?,?,?,?,?,?,? FROM web_pages WHERE audience=? AND url_key=?",
            (
                page_id,
                audience,
                url_key,
                edition,
                url,
                name,
                body,
                sha,
                len(raw),
                len(body),
                now,
                call_id,
                audience,
                url_key,
            ),
        )
    tx.execute("INSERT INTO web_captures VALUES(?,?,?)", (call_id, page_id, edge))
    return capture_receipt(tx, call_id)


def capture_receipt(tx, call_id, *, verify=False):
    row = tx.execute(
        "SELECT p.id,p.name,p.sha256,p.characters,p.url,p.version,p.created_at,"
        "p.audience AS conversation_id "
        "FROM web_captures c JOIN web_pages p ON p.id=c.page_id "
        "WHERE c.call_id=? AND p.body IS NOT NULL",
        (call_id,),
    ).fetchone()
    if row is None:
        raise NotFound("这次浏览没有可核对的网页版本")
    if verify:
        verified_text(tx, row)
    return {
        "asset_id": row["id"],
        "name": row["name"],
        "sha256": row["sha256"],
        "total_characters": row["characters"],
        "web_page": provenance(row),
    }


def provenance(row):
    return {"url": row["url"], "version": row["version"], "captured_at": row["created_at"]}


def material(tx, page_id, audience):
    row = tx.execute(
        "SELECT id,id AS source_ref,audience AS conversation_id,name,sha256,url,version,created_at "
        "FROM web_pages WHERE id=? AND audience=? AND body IS NOT NULL",
        (page_id, audience),
    ).fetchone()
    if not row:
        raise NotFound("网页版本不存在或不属于当前受众")
    return dict(row)


def verified_text(tx, item):
    row = tx.execute(
        "SELECT body FROM web_pages WHERE id=? AND audience=?",
        (item["id"], item["conversation_id"]),
    ).fetchone()
    if not row or row[0] is None:
        raise NotFound("网页版本已失效")
    if hashlib.sha256(row[0].encode()).hexdigest() != item["sha256"]:
        raise ContextInvalidated("保存的网页正文与版本摘要不符")
    return row[0], "utf-8"
