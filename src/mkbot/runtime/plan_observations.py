"""角色在空闲时为一个计划选定的观察。回执的归属、内容和后续引用按原记录核对。"""

import json

from mkbot.assets.model_media import IMAGE_FORMAT
from mkbot.assets.reading import PASSAGE_FORMAT, receipt_location
from mkbot.domain.errors import ContextInvalidated, NotFound
from mkbot.runtime.tool_history import EXCERPT_CHARS
from mkbot.storage.database import encode


def available_in(k, tx, tool_id, receiver):
    """原资料和工具回执须仍可供当前私人活动使用。"""
    row = tx.execute(
        """SELECT t.*,json_extract(t.result,'$.data.name') AS source_name,
                  NULL AS plan_id FROM tool_calls t
           JOIN work w ON w.id=t.work_id AND w.status='succeeded'
           JOIN activities idle ON idle.id=t.activity_id AND idle.kind='idle'
               AND idle.origin='autonomous' AND idle.conversation_id IS NULL
           JOIN activities target ON target.id=? AND target.conversation_id IS NULL
           JOIN activity_sources selected ON selected.activity_id=idle.id
               AND selected.source_id='tool:'||t.id
           JOIN memory_sources src ON src.id=selected.source_id
           WHERE t.id=? AND t.status='succeeded' AND json_extract(t.result,'$.ok')=1
             AND t.evidence_kind IN ('observation','artifact')
             AND EXISTS(SELECT 1 FROM json_each(src.use_scope) WHERE value IN ('@self','*'))
             AND NOT EXISTS(SELECT 1 FROM memory_suppression WHERE source_id='tool:'||t.id)""",
        (receiver, tool_id),
    ).fetchone()
    if not row:
        return None
    try:
        k.memory._assert_context(
            tx, row["activity_id"], activity_versions=False, allow_stale_memories=True
        )
        if row["tool"] in ("reader__read", "reader__cite"):
            ref = "tool:" + row["id"]
            if not k.reading.referenced_passages_in(tx, receiver, [ref], historical=True).get(ref):
                return None
    except (ContextInvalidated, NotFound):
        return None
    return row


def reference(row):
    return {
        "source_ref": "tool:" + row["id"],
        "name": row["source_name"] or row["tool"],
        **receipt_location(row["tool"], row["result"]),
    }


def recent_in(k, tx, previous, receiver):
    """上一次休息前亲历的、还没有被选给某项目标的最近三笔观察。"""
    rows = tx.execute(
        """SELECT o.source_tool FROM observations_before_rest o WHERE o.activity_id=?
           AND NOT EXISTS(SELECT 1 FROM personal_plan_resumptions b
                          WHERE b.source_tool=o.source_tool)
           GROUP BY o.source_tool ORDER BY max(o.observed_seq) DESC""",
        (previous,),
    )
    items = []
    for (tool_id,) in rows:
        if row := available_in(k, tx, tool_id, receiver):
            items.append(reference(row) | {"observation": excerpt(row, limit=500)})
            if len(items) == 3:
                break
    k.memory.select_sources_in(tx, receiver, [item["source_ref"] for item in items])
    return items


def recalled_in(tx, call_id, tool_id):
    return (
        tx.execute(
            """SELECT 1 FROM idle_input_observations h JOIN idle_opportunity_inputs i USING(call_id)
           JOIN observations_before_rest o ON o.activity_id=i.previous_activity_id
               AND o.source_tool=h.source_tool WHERE h.call_id=? AND h.source_tool=?""",
            (call_id, tool_id),
        ).fetchone()
        is not None
    )


def history_in(k, tx, activity_id):
    rows = tx.execute(
        """SELECT h.source_tool FROM idle_input_observations h JOIN model_calls m ON m.id=h.call_id
           JOIN work w ON w.id=m.work_id AND w.status='succeeded'
           JOIN idle_opportunity_inputs i ON i.call_id=h.call_id
           JOIN observations_before_rest o ON o.source_tool=h.source_tool
               AND o.activity_id=i.previous_activity_id
           WHERE m.activity_id=? AND m.status='succeeded' GROUP BY h.source_tool
           ORDER BY min(h.rowid)""",
        (activity_id,),
    )
    return [reference(row) for (tool,) in rows if (row := available_in(k, tx, tool, activity_id))]


def source_in(k, tx, schedule_id, receiver):
    """只有排期时实际选给目标的本轮观察或休息前回执才能随计划交接。"""
    selected = tx.execute(
        """SELECT b.source_tool,s.call_id,t.activity_id!=choice.activity_id AS before_rest
           FROM personal_plan_resumptions b JOIN personal_schedules s ON s.tool_id=b.schedule_id
           JOIN tool_calls choice ON choice.id=s.tool_id AND choice.tool='plans__schedule'
           JOIN work cw ON cw.id=choice.work_id AND cw.status='succeeded'
           JOIN model_calls m ON m.id=s.call_id AND m.activity_id=choice.activity_id
           JOIN work mw ON mw.id=m.work_id AND mw.status='succeeded'
           JOIN tool_calls t ON t.id=b.source_tool
           JOIN activity_sources picked ON picked.activity_id=choice.activity_id
               AND picked.source_id='tool:'||t.id
           WHERE s.tool_id=? AND m.status='succeeded' AND choice.status='succeeded'
               AND json_extract(choice.result,'$.ok')=1""",
        (schedule_id,),
    ).fetchone()
    if not selected:
        return None
    if selected["before_rest"] and not recalled_in(
        tx, selected["call_id"], selected["source_tool"]
    ):
        return None
    return available_in(k, tx, selected["source_tool"], receiver)


def evidence_in(k, tx, plan_id, source_ref, run_id):
    """指定的执行轮次可首次引用。之后同一目标可沿用它已经正式登记的回执。"""
    rows = tx.execute(
        """SELECT s.tool_id FROM personal_plan_resumptions b
           JOIN personal_schedules s ON s.tool_id=b.schedule_id
           JOIN plan_runs run ON run.activity_id=s.run_id AND run.plan_id=s.plan_id
           WHERE s.plan_id IN (SELECT :plan UNION SELECT a.id FROM plan_dependencies d
                   JOIN activities a ON a.id=d.prerequisite_id WHERE d.plan_id=:plan
                     AND a.status='completed' AND d.snapshot_version=a.version)
             AND b.source_tool=substr(:ref,6)
             AND ((s.plan_id=:plan AND run.activity_id=:receiver) OR EXISTS(
                 SELECT 1 FROM plan_evidence e WHERE e.plan_id=s.plan_id AND e.source_id=:ref))
           ORDER BY (run.activity_id=:receiver) DESC,s.rowid DESC""",
        {"plan": plan_id, "ref": source_ref, "receiver": run_id},
    )
    for row in rows:
        if source := source_in(k, tx, row["tool_id"], run_id or plan_id):
            return source
    return None


def excerpt(tool, *, limit=EXCERPT_CHARS):
    data = json.loads(tool["result"])["data"]
    if tool["tool"] in ("reader__read", "reader__cite") and data.get("format") == PASSAGE_FORMAT:
        kind = "录音转写" if data.get("audio") else "扫描页转写" if data.get("ocr") else "原文"
        text = data["text"]
    elif tool["tool"] == "reader__read" and data.get("format") == IMAGE_FORMAT:
        kind, text = "视觉模型观察", data["observation"]
    else:
        kind, text = "工具结果", encode(data)
    return {"kind": kind, "text": text[:limit], "truncated": len(text) > limit}
