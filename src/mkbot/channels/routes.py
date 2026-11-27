"""已建立的渠道会话，以及主动联系所用的受众身份。"""

from mkbot.domain.errors import NotFound

_TITLE = (
    "coalesce(c.title,r.channel||' '"
    "||(CASE r.kind WHEN 'group' THEN '群 ' ELSE '私聊 ' END)"
    "||r.peer||' · 账号 '||r.account)"
)


def conversations(db):
    return db.rows(
        "SELECT r.*," + _TITLE + " AS title FROM channel_routes r "
        "LEFT JOIN chat_conversations c ON c.id=r.id ORDER BY r.channel,title,r.id"
    )


def contact_targets(db):
    return db.rows(
        "SELECT t.*," + _TITLE + " AS title FROM outreach_targets t "
        "JOIN channel_routes r ON r.id=t.conversation_id "
        "LEFT JOIN chat_conversations c ON c.id=r.id "
        "ORDER BY t.updated_at DESC,t.conversation_id"
    )


def known_route(tx, conversation):
    row = tx.execute("SELECT * FROM channel_routes WHERE id=?", (conversation,)).fetchone()
    if not row:
        raise NotFound("找不到已建立的渠道会话")
    return row


def recipient(route):
    if route["channel"] == "internal":
        return "internal-console/operator"
    if route["kind"] == "private":
        return f"{route['channel']}-{route['account']}/{route['peer']}"
    return None
