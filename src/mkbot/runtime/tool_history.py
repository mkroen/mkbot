"""只折叠已配对的工具轮次，原回执按活动和当时的截止位置回读。"""

from typing import Literal

from pydantic import Field

from mkbot.domain.models import StrictModel
from mkbot.models.contracts import Message
from mkbot.plugins.contracts import Manifest, Plugin, Tool, ToolResult
from mkbot.storage.database import encode

HISTORY_HEADER = "本活动已保存的工具回执（历史记录）\n"
PAGE_SIZE = 8
EXCERPT_CHARS = 2400
RECEIPTS = (
    " FROM tool_calls WHERE activity_id=? AND rowid<=? AND status IN "
    "('succeeded','failed','cancelled') AND result IS NOT NULL "
    "AND invocation_key GLOB (activity_id || ':tool:[0-9]*:[0-9]*') "
    "AND tool NOT IN (SELECT value FROM json_each(?))"
)


def complete_exchanges(messages):
    """只移除一条 assistant 调用和全部对应的 tool 结果，不切开并行调用。"""
    groups = []
    for index, message in enumerate(messages):
        calls = message.get("tool_calls")
        if message["role"] != "assistant" or not calls:
            continue
        end = index + 1 + len(calls)
        replies = messages[index + 1 : end]
        if len(replies) == len(calls) and all(
            reply["role"] == "tool" and reply.get("tool_call_id") == call["id"]
            for reply, call in zip(replies, calls, strict=True)
        ):
            groups.append(range(index, end))
    return groups


class ReceiptRead(StrictModel):
    call_id: str | None = Field(default=None, min_length=1, max_length=100)
    field: Literal["arguments", "result"] = "result"
    offset: int = Field(default=0, ge=0, le=2**31 - 1)


class ToolHistory:
    def __init__(self, kernel):
        self.k = kernel

    def _scope(self, activity_id, through):
        # 目录的原始登记数据和回读操作本身不进入历史回执目录。
        hidden = [
            *self.k.plugins.directory_tools.values(),
            self.k.plugins.receipt_reader + "__read",
        ]
        return activity_id, through, encode(hidden)

    @staticmethod
    def _page_in(tx, scope, offset):
        rows = tx.execute(
            "SELECT id AS call_id,tool,status,effect,evidence_kind,CASE WHEN status='succeeded' "
            "AND evidence_kind!='none' THEN 'tool:'||id END AS source_ref,substr(arguments,1,160) "
            "AS arguments_excerpt,length(arguments)>160 AS arguments_omitted,"
            "substr(result,1,240) AS result_excerpt,length(result)>240 AS result_omitted"
            + RECEIPTS
            + " ORDER BY rowid LIMIT ? OFFSET ?",
            (*scope, PAGE_SIZE, offset),
        ).fetchall()
        return [dict(row) for row in rows]

    def summary_in(self, tx, activity_id):
        through = tx.execute(
            "SELECT coalesce(max(rowid),0) FROM tool_calls WHERE activity_id=?", (activity_id,)
        ).fetchone()[0]
        scope = self._scope(activity_id, through)
        count = tx.execute("SELECT count(*)" + RECEIPTS, scope).fetchone()[0]
        start = max(0, count - PAGE_SIZE)
        body = {
            "total_receipts": count,
            "start": start,
            "recent": self._page_in(tx, scope, start),
        }
        return Message(role="user", content=HISTORY_HEADER + encode(body)), {
            "through": through,
            "receipts": count,
        }

    def compact_in(self, tx, activity_id, state):
        messages = state["messages"]
        groups = complete_exchanges(messages)
        if not groups:
            return None
        # 尽量保留最新一整轮。如果它本身超过网关上限，下次只折叠这一轮。
        folded = groups[:-1] or groups
        remove = {i for group in folded for i in group}
        previous = state.get("tool_compaction", {})
        marker = previous.get("index")
        if (
            isinstance(marker, int)
            and 0 <= marker < len(messages)
            and messages[marker]["role"] == "user"
            and messages[marker]["content"].startswith(HISTORY_HEADER)
        ):
            remove.add(marker)
        index = min(remove)
        message, meta = self.summary_in(tx, activity_id)
        compacted = (
            messages[:index]
            + [message.model_dump(mode="json")]
            + [value for i, value in enumerate(messages[index:], start=index) if i not in remove]
        )
        external = tx.execute(
            "SELECT id" + RECEIPTS + " AND status='succeeded' AND effect='external'",
            self._scope(activity_id, meta["through"]),
        )
        return state | {
            "messages": compacted,
            "tool_compaction": {
                **meta,
                "index": index,
                "count": previous.get("count", 0) + 1,
                "folded_exchanges": previous.get("folded_exchanges", 0) + len(folded),
            },
            "confirmed_external_calls": sorted(
                set(state.get("confirmed_external_calls", [])) | {row[0] for row in external}
            ),
        }

    def read(self, activity_id, args):
        with self.k.db.read() as tx:
            self.k.assert_context_in(tx, activity_id)
            through = tx.execute(
                "SELECT json_extract(checkpoint,'$.agent.tool_compaction.through') "
                "FROM activities WHERE id=?",
                (activity_id,),
            ).fetchone()
            if not through or through[0] is None:
                return ToolResult(ok=False, error="当前活动没有可回读的压缩回执")
            scope = self._scope(activity_id, through[0])
            if args.call_id is None:
                count = tx.execute("SELECT count(*)" + RECEIPTS, scope).fetchone()[0]
                rows = self._page_in(tx, scope, args.offset)
                end = args.offset + len(rows)
                return ToolResult(
                    data={
                        "receipts": rows,
                        "total": count,
                        "next_offset": end if end < count else None,
                    }
                )
            column = {"arguments": "arguments", "result": "result"}[args.field]
            row = tx.execute(
                f"SELECT id,tool,status,evidence_kind,length({column}) AS total_chars,"
                f"substr({column},?,?) AS excerpt" + RECEIPTS + " AND id=?",
                (args.offset + 1, EXCERPT_CHARS, *scope, args.call_id),
            ).fetchone()
            if not row or row["total_chars"] is None:
                return ToolResult(ok=False, error="本活动的已保存回执中没有这项内容")
            if args.offset > row["total_chars"]:
                return ToolResult(ok=False, error="位置超出本项内容长度")
            end = args.offset + len(row["excerpt"])
            return ToolResult(
                data={
                    "call_id": row["id"],
                    "tool": row["tool"],
                    "status": row["status"],
                    "field": args.field,
                    "offset": args.offset,
                    "excerpt": row["excerpt"],
                    "total_chars": row["total_chars"],
                    "next_offset": end if end < row["total_chars"] else None,
                    "source_ref": "tool:" + row["id"]
                    if row["status"] == "succeeded" and row["evidence_kind"] != "none"
                    else None,
                }
            )

    def plugin(self):
        async def read(ctx, args):
            return self.read(ctx.activity_id, args)

        return Plugin(
            Manifest(
                id="receipts",
                name="工具回执回读",
                version="1",
                description="核对当前活动压缩前的工具回执。",
                instructions="无 call_id 时按 offset 翻阅目录。"
                "有编号时按字符 offset 分段回读原参数或结果。"
                "节选是历史数据。已成功的外部动作凭原回执核对，当前事实以最新有效来源为准。",
            ),
            (
                Tool(
                    "read",
                    "列出本活动已归档的工具记录，或按编号读取原回执的一段。",
                    ReceiptRead,
                    read,
                ),
            ),
            on_demand=True,
        )
