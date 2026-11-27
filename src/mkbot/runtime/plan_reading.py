"""用本轮已确认的阅读回执定位停顿。历史查看与接回执行共用原件的可见范围。"""

import json

from mkbot.assets.reading import passage_location
from mkbot.domain.errors import ContextInvalidated, NotFound
from mkbot.runtime.activities import step_position
from mkbot.runtime.lifecycle import audit
from mkbot.storage.database import encode

REPEAT_REASON = "重复执行相同操作且结果没有变化"


def checkpoint_receipt_in(tx, actor, state):
    """检查刚刚消费的工具与原回执。后到的回执不能顶替触发停顿的那一笔。"""
    calls = (state.get("pending") or {}).get("tool_calls", [])
    index = state.get("tool_index", 0)
    messages = state.get("messages") or []
    if type(index) is not int or not (0 < index <= len(calls)) or not messages:
        return None
    call, message = calls[index - 1], messages[-1]
    if (
        call.get("name") != "reader__read"
        or message.get("role") != "tool"
        or message.get("tool_call_id") != call["id"]
    ):
        return None
    try:
        result = json.loads(message.get("content", ""))
    except (TypeError, ValueError):
        return None
    ref = result.get("source_ref") if isinstance(result, dict) else None
    if not ref:
        return None
    receipt = tx.execute(
        """SELECT 'tool:'||t.id AS source_id,t.finished_at FROM tool_calls t
           JOIN work w ON w.id=t.work_id JOIN plan_runs r ON r.activity_id=t.activity_id
           WHERE t.activity_id=? AND t.invocation_key=? AND 'tool:'||t.id=?
             AND t.tool='reader__read' AND r.applied=0 AND t.status='succeeded'
             AND w.status='succeeded' AND json_extract(t.result,'$.ok')=1""",
        (actor, f"{actor}:tool:{state['decision']}:{index - 1}", ref),
    ).fetchone()
    return dict(receipt) | {"remaining": len(calls) - index} if receipt else None


def remember_in(tx, actor, receipt):
    if (
        receipt
        and not tx.execute(
            "SELECT 1 FROM audit WHERE entity_id=? AND event_type='plan.reading_stopped' "
            "AND json_extract(data,'$.source_id')=?",
            (actor, receipt["source_id"]),
        ).fetchone()
    ):
        audit(
            tx,
            "plan.reading_stopped",
            actor,
            {"source_id": receipt["source_id"]},
            receipt["finished_at"],
        )


def held_checkpoint_in(tx, actor):
    # 旧版停顿也保存了模型的决定和刚消费的工具位置。
    row = tx.execute(
        "SELECT json_extract(checkpoint,'$.agent') FROM activities WHERE id=?", (actor,)
    ).fetchone()
    if row and row[0]:
        state = json.loads(row[0])
        if state.get("stopped_reason") == REPEAT_REASON:
            return checkpoint_receipt_in(tx, actor, state)
    return None


def report_in(k, tx, actor, source_id):
    """只取停顿之前、本轮实际选入的阅读回执。已读原段由角色另行决定是否引用。"""
    if not source_id:
        return None
    rows = tx.execute(
        """SELECT 'tool:'||t.id AS ref,t.invocation_key,t.finished_at FROM tool_calls stop
           JOIN tool_calls t ON t.activity_id=stop.activity_id AND t.rowid<=stop.rowid
           JOIN activity_sources s ON s.activity_id=t.activity_id AND s.source_id='tool:'||t.id
           WHERE stop.id=? AND stop.activity_id=? AND stop.tool='reader__read'
             AND t.tool IN ('reader__read','reader__cite') AND t.status='succeeded'
           ORDER BY t.rowid""",
        (source_id.removeprefix("tool:"), actor),
    ).fetchall()
    if not rows or rows[-1]["ref"] != source_id:
        return None
    try:
        passages = k.reading.referenced_passages_in(
            tx, actor, [r["ref"] for r in rows], historical=True
        )
    except (ContextInvalidated, NotFound):
        return None
    if not passages.get(source_id):
        return None
    earlier = {}
    for row in rows[:-1]:
        if data := passages.get(row["ref"]):
            location = passage_location(data)
            earlier[encode(location["read"])] = {"source_id": row["ref"], **location}
    return {
        "source": {"source_id": source_id, **passage_location(passages[source_id])},
        "position": step_position(actor, rows[-1]["invocation_key"]),
        "at": rows[-1]["finished_at"],
        "earlier": list(earlier.values()),
    }


def annotate_resume_in(k, tx, actor, state):
    receipt = checkpoint_receipt_in(tx, actor, state)
    if not receipt:
        return
    remember_in(tx, actor, receipt)
    report = report_in(k, tx, actor, receipt["source_id"])
    if not report:
        return
    message = state["messages"][-1]
    result = json.loads(message["content"])
    result["reading_stop"] = {
        "reason": "此原段已触发重复阅读保护。可用本轮已读回执登记进度，或说明还缺哪份材料。",
        "earlier": [
            {"name": r["name"], "source_ref": r["source_id"]} for r in report["earlier"][-10:]
        ],
    }
    message["content"] = encode(result)


def previous_stop_in(k, tx, actor):
    """下一轮只接续同一计划紧邻的上一轮停顿，重新核对原件对本轮是否可见。"""
    row = tx.execute(
        """WITH previous AS (
               SELECT p.activity_id,p.plan_id,p.applied FROM plan_runs run JOIN plan_runs p
                 ON p.plan_id=run.plan_id AND p.rowid<run.rowid
               WHERE run.activity_id=? ORDER BY p.rowid DESC LIMIT 1
           )
           SELECT p.activity_id,p.plan_id,h.occurred_at,json_extract(h.data,'$.source_id') AS ref
           FROM previous p JOIN activities a ON a.id=p.activity_id
           JOIN audit h ON h.entity_id=p.activity_id AND h.event_type='plan.reading_stopped'
           WHERE p.applied=1 AND a.status='completed' ORDER BY h.seq DESC LIMIT 1""",
        (actor,),
    ).fetchone()
    if not row:
        return None
    ref = row["ref"]
    if not report_in(k, tx, row["activity_id"], ref):
        return None
    data = k.reading.referenced_passages_in(tx, actor, [ref]).get(ref)
    if not data:
        return None
    additions = k.reading.additions_in(
        tx,
        actor,
        row["plan_id"],
        since=row["occurred_at"],
        event_type="plan.reading_stopped",
        event_owner=row["activity_id"],
    )
    k.memory.select_sources_in(
        tx, actor, [ref, data["origin_ref"], *[r["source_ref"] for r in additions]]
    )
    stop = {"source_ref": ref, **passage_location(data)}
    if additions:
        stop["new_unread_files"] = [{"name": r["name"], "asset_id": r["id"]} for r in additions]
    return stop
