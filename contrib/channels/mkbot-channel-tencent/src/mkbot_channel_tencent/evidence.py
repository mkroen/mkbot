"""按官方 Bot 账号核对实际收件、被动回复和连接检查。"""

from mkbot.domain.errors import Conflict
from mkbot.runtime.clock import timestamp

EVENTS = {
    "C2C_MESSAGE_CREATE": "private",
    "GROUP_AT_MESSAGE_CREATE": "group",
    "GROUP_MESSAGE_CREATE": "group",
}


def install(tx):
    # 早期适配器将私聊、群提及、全量群事件分别保存为 private、group/true、group/false。
    if "event_type" not in {r["name"] for r in tx.execute("PRAGMA table_info(tencent_messages)")}:
        tx.execute("ALTER TABLE tencent_messages ADD COLUMN event_type TEXT")
        tx.execute(
            """UPDATE tencent_messages SET event_type=(
               SELECT CASE WHEN e.kind='private' THEN 'C2C_MESSAGE_CREATE'
                   WHEN e.kind='group' AND json_type(e.payload,'$.directed')='true'
                       THEN 'GROUP_AT_MESSAGE_CREATE'
                   WHEN e.kind='group' AND json_type(e.payload,'$.directed')='false'
                       THEN 'GROUP_MESSAGE_CREATE' END FROM events e WHERE e.id=event_id)"""
        )
    tx.execute(
        "CREATE TABLE IF NOT EXISTS tencent_connection_checks("
        "account TEXT NOT NULL,secret_env TEXT NOT NULL,kind TEXT NOT NULL,state TEXT NOT NULL,"
        "checked_at TEXT NOT NULL,detail TEXT NOT NULL,PRIMARY KEY(account,secret_env,kind))"
    )
    tx.execute(
        "CREATE INDEX IF NOT EXISTS channel_account_routes ON channel_routes(channel,account)"
    )
    tx.execute(
        "CREATE INDEX IF NOT EXISTS delivery_route_updated "
        "ON deliveries(conversation_id,updated_at)"
    )


def save_check(adapter, cfg, revision, kind, state, detail=""):
    with adapter.k.db.transaction() as tx:
        if adapter.config()[1] != revision:
            raise Conflict("腾讯账号配置已变化，请刷新")
        tx.execute(
            "INSERT INTO tencent_connection_checks VALUES(?,?,?,?,?,?) "
            "ON CONFLICT(account,secret_env,kind) DO UPDATE SET state=excluded.state,"
            "checked_at=excluded.checked_at,detail=excluded.detail",
            (cfg.app_id, cfg.secret_env, kind, state, timestamp(adapter.k.clock.now()), detail),
        )


def connection_checks(tx, cfg):
    return {
        row["kind"]: {key: row[key] for key in ("state", "checked_at", "detail")}
        for row in tx.execute(
            "SELECT * FROM tencent_connection_checks WHERE account=? AND secret_env=?",
            (cfg.app_id, cfg.secret_env),
        )
    }


# SQLite otherwise starts a filtered page at the global status index, visiting other accounts.
_DELIVERIES = """
    SELECT d.id,d.work_id,d.rowid AS ordering,d.status,d.error,d.updated_at,r.kind,r.peer,
           b.event_id,m.event_type,m.message_id AS reply_to,b.seq,
           CASE WHEN json_type(d.receipt,'$.message_id')='text'
                THEN substr(json_extract(d.receipt,'$.message_id'),1,512) END AS message_id,
           CASE WHEN s.event_type IS NOT NULL AND json_extract(s.data,'$.origin')='tencent_api'
                     AND d.status='sent' AND json_extract(d.receipt,'$.channel')='tencent'
                     AND ((json_extract(d.receipt,'$.reply_to')=m.message_id
                           AND json_extract(d.receipt,'$.seq')=b.seq)
                          OR json_extract(d.receipt,'$.proactive')=1)
                     AND json_type(d.receipt,'$.message_id')='text'
                     AND length(json_extract(d.receipt,'$.message_id'))>0 THEN 'platform'
                WHEN json_extract(s.data,'$.origin')='operator' THEN 'operator'
                WHEN d.status='sent' THEN 'historical' END AS confirmation
      FROM channel_routes r CROSS JOIN deliveries d ON d.conversation_id=r.id
      LEFT JOIN tencent_replies b ON b.delivery_id=d.id
      LEFT JOIN tencent_messages m ON m.event_id=b.event_id AND m.route=r.id
      LEFT JOIN audit s ON s.seq=(SELECT max(a.seq) FROM audit a
          WHERE a.entity_id=d.id AND a.event_type='delivery.settled')
     WHERE r.channel='tencent' AND r.account=:account
"""


def account_records(tx, account, view, offset, limit):
    params = {"account": account, "limit": limit + 1, "offset": offset}
    where = {"all": "1", "issues": "status IN ('unknown','failed')", "sent": "status='sent'"}[view]
    rows = tx.execute(
        f"SELECT * FROM ({_DELIVERIES}) WHERE {where} ORDER BY updated_at DESC,ordering DESC "
        "LIMIT :limit OFFSET :offset",
        params,
    ).fetchall()
    recent = [{key: row[key] for key in row.keys() if key != "ordering"} for row in rows[:limit]]
    scenarios = {t: {"event_type": t, "count": 0, "incoming": None, "reply": None} for t in EVENTS}
    for row in tx.execute(
        """SELECT * FROM (
           SELECT m.event_type,m.event_id,m.message_id,r.peer,e.received_at,
                  count(*) OVER(PARTITION BY m.event_type) AS n,
                  row_number() OVER(PARTITION BY m.event_type ORDER BY e.received_at DESC,
                                    e.rowid DESC) AS rank
             FROM channel_routes r JOIN tencent_messages m ON m.route=r.id
             JOIN events e ON e.id=m.event_id WHERE r.channel='tencent' AND r.account=:account
           ) WHERE rank=1""",
        params,
    ):
        if row["event_type"] in scenarios:
            item = scenarios[row["event_type"]]
            item["count"] = row["n"]
            item["incoming"] = {
                key: row[key] for key in ("event_id", "message_id", "peer", "received_at")
            }
    for row in tx.execute(
        "SELECT * FROM (SELECT *,row_number() OVER(PARTITION BY event_type ORDER BY "
        f"updated_at DESC,ordering DESC) AS rank FROM ({_DELIVERIES}) "
        "WHERE confirmation='platform') WHERE rank=1",
        params,
    ):
        if row["event_type"] in scenarios:
            scenarios[row["event_type"]]["reply"] = {
                key: row[key]
                for key in ("id", "event_id", "reply_to", "message_id", "updated_at", "peer")
            }
    return {
        "scenarios": list(scenarios.values()),
        "deliveries": recent,
        "page": {"view": view, "offset": offset, "limit": limit, "has_more": len(rows) > limit},
    }
