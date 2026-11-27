"""从选定来信的审阅、执行与投递记录还原处理经过。"""

import json

from mkbot.channels.chat_quotes import message_allowed_in
from mkbot.domain.errors import Conflict, ContextInvalidated, NotFound
from mkbot.runtime import chat_media
from mkbot.runtime.activities import step_position
from mkbot.runtime.chat_attention import plan_wait_in


def _context_visible(k, tx, activity):
    try:
        k.memory._assert_context(tx, activity)
    except (Conflict, ContextInvalidated, NotFound):
        return False
    return True


def _resumption(tx, actor, shift_seq):
    dispatch = tx.execute(
        "SELECT seq,occurred_at FROM audit WHERE entity_id=? AND event_type='scheduler.dispatched' "
        "AND seq>? ORDER BY seq LIMIT 1",
        (actor, shift_seq),
    ).fetchone()
    if not dispatch:
        return {"status": "waiting", "dispatched_at": None, "progress": None}
    following = tx.execute(
        "SELECT min(seq) FROM audit WHERE entity_id=? AND event_type='scheduler.attention_shift' "
        "AND seq>?",
        (actor, dispatch["seq"]),
    ).fetchone()[0]
    # 同一虚拟时刻也可能有多次切换。只看原活动在下一次让出之前确认的第一步。
    row = tx.execute(
        """SELECT * FROM (
            SELECT a.seq,a.occurred_at,'model' AS kind,m.request_key AS step,NULL AS tool
              FROM model_calls m JOIN audit a ON a.entity_id=m.id AND a.event_type='model.finished'
             WHERE m.activity_id=:actor AND m.operation='chat'
               AND m.request_key LIKE :model_key AND json_extract(a.data,'$.status')='succeeded'
            UNION ALL
            SELECT a.seq,a.occurred_at,'tool',t.invocation_key,t.tool
              FROM tool_calls t JOIN audit a ON a.entity_id=t.id AND a.event_type='tool.finished'
              JOIN work w ON w.id=t.work_id
             WHERE t.activity_id=:actor AND t.invocation_key LIKE :tool_key
               AND t.status='succeeded' AND w.status='succeeded' AND json_extract(t.result,'$.ok')=1
            UNION ALL
            SELECT a.seq,a.occurred_at,'finish',NULL,NULL FROM audit a WHERE a.entity_id=:actor
              AND (a.event_type='memory.consolidation_completed' OR (
                  a.event_type='activity.transition' AND json_extract(a.data,'$.status')='completed'
                  AND json_extract(a.data,'$.step_key') LIKE :final_key))
        ) WHERE seq>:start AND (:end IS NULL OR seq<:end) ORDER BY seq LIMIT 1""",
        {
            "actor": actor,
            "start": dispatch["seq"],
            "end": following,
            "model_key": actor + ":decision:%",
            "tool_key": actor + ":tool:%",
            "final_key": actor + ":final%",
        },
    ).fetchone()
    progress = None
    if row:
        progress = (step_position(actor, row["step"]) or {"kind": row["kind"]}) | {
            "at": row["occurred_at"],
            "tool": row["tool"],
        }
    return {
        "status": "confirmed" if progress else "yielded_again" if following else "dispatched",
        "dispatched_at": dispatch["occurred_at"],
        "progress": progress,
    }


def _attention(k, tx, event, trace, readable):
    actor = trace["interrupted_activity"] or trace["retained_activity"] or trace["busy_activity"]
    if not actor:
        return None
    row = tx.execute(
        "SELECT kind,goal,status,conversation_id FROM activities WHERE id=?", (actor,)
    ).fetchone()
    if not row:
        return None
    visible = (
        readable
        and row["conversation_id"] in (None, event["conversation_id"])
        and _context_visible(k, tx, actor)
    )
    interrupted = bool(trace["interrupted_activity"])
    data = {
        "activity_id": actor,
        "activity_kind": row["kind"],
        "activity_status": row["status"],
        "goal": row["goal"][:180] if visible else None,
        "finished_before_review": trace["finished_before_review"],
        "interrupted": interrupted,
    }
    if readable and trace["retained_activity"] == actor:
        wait = plan_wait_in(tx, event["id"], actor)
        data["plan_first"] = {"at": wait["at"], "reviewed_at": event["reviewed_at"]}
        if visible:
            data["plan_first"].update(
                {
                    key: wait[key]
                    for key in ("normally_eligible_at", "plan_deadline", "reconsider_at")
                }
            )
    if not interrupted:
        return data
    position = json.loads(trace["saved_position"]) if trace["saved_position"] else None
    if position and not visible:
        position.pop("tool", None)
    resume = _resumption(tx, actor, trace["shift_sequence"])
    if not visible and resume["progress"]:
        resume["progress"].pop("tool", None)
    if not visible and trace["precedence"] == "wait_elapsed":
        trace = trace | {"eligible_at": None}
    return (
        data
        | {
            key: trace[key]
            for key in (
                "attention_reason",
                "waiting_since",
                "eligible_at",
                "shifted_at",
                "relationship_shortened",
                "commitment_shortened",
                "commitment_deadline",
            )
        }
        | {
            "position": position,
            "resume": resume,
            "precedence": trace["precedence"] if readable else None,
        }
    )


def _memories(k, tx, event, review, readable, offset, limit):
    result = {
        "items": [],
        "offset": offset,
        "has_more": False,
        "available": bool(review and readable),
    }
    if not result["available"]:
        return result
    visible = 0
    # 重审可能沿用根预算。确认归本轮提交，旧回执还需排除同根其他轮次的相同用途。
    for row in tx.execute(
        """SELECT s.memory_id,s.revision,s.claimed_purpose,u.used_at FROM memory_selections s
              JOIN activities a ON a.id=s.activity_id
              LEFT JOIN memory_use_triggers t ON t.root_id=a.root_id AND t.memory_id=s.memory_id
                  AND t.revision=s.revision AND t.trigger_source_id=?
              LEFT JOIN memory_uses u ON u.memory_id=t.memory_id
                  AND u.revision=t.revision AND u.root_id=t.root_id AND u.purpose=s.claimed_purpose
                  AND EXISTS (
                    SELECT 1 FROM audit c WHERE c.entity_id=s.activity_id
                      AND c.event_type='memory.use_committed' AND c.occurred_at=u.used_at
                      AND (s.memory_id IN (SELECT value FROM json_each(c.data,'$.confirmed_ids'))
                        OR (json_type(c.data,'$.confirmed_ids') IS NULL AND NOT EXISTS (
                            SELECT 1 FROM memory_selections other
                            JOIN activities b ON b.id=other.activity_id
                            WHERE b.root_id=a.root_id AND b.id!=a.id
                              AND other.memory_id=s.memory_id AND other.revision=s.revision
                              AND other.claimed_purpose=u.purpose))))
             WHERE s.activity_id=?
             ORDER BY (s.claimed_purpose IS NOT NULL AND u.used_at IS NOT NULL) DESC,
                      (s.claimed_purpose IS NOT NULL) DESC,s.rowid""",
        ("event:" + event["id"], review["id"]),
    ):
        memory = k.memory._row(tx, row["memory_id"], audience=event["conversation_id"])
        if memory["revision"] != row["revision"] or not k.memory._usable(
            memory, event["conversation_id"]
        ):
            continue
        visible += 1
        if visible <= offset:
            continue
        if len(result["items"]) == limit:
            result["has_more"] = True
            break
        result["items"].append(
            {
                "id": memory["id"],
                "tier": memory["tier"],
                "content": memory["content"],
                "use": "confirmed"
                if row["claimed_purpose"] and row["used_at"]
                else "claimed"
                if row["claimed_purpose"]
                else "selected",
                "purpose": row["claimed_purpose"],
            }
        )
    return result


def _deliveries(k, tx, event, readable):
    # 旧版通过该消息已作出的 reply 决定及该轮最终投递指针核对，不能取同批任意投递。
    rows = tx.execute(
        """WITH linked(id,activity) AS (
            SELECT json_extract(data,'$.delivery_id'),json_extract(data,'$.activity_id')
              FROM audit WHERE entity_id=:event AND event_type='inbox.reply_linked'
            UNION
            SELECT json_extract(a.checkpoint,'$.agent.result.delivery_id'),a.id FROM inbox i
              JOIN activities a ON a.id=i.review_activity_id
                  AND a.conversation_id=:chat AND a.kind='chat'
             WHERE i.event_id=:event AND i.decision='reply' AND i.event_id IN
                   (SELECT value FROM json_each(a.trigger_event_ids))
        ) SELECT d.id,d.activity_id,d.status,d.attempts,d.sent_at,d.updated_at,
                 json_extract(d.receipt,'$.channel') AS channel,
                 json_extract(d.receipt,'$.message_id') AS message_id,
                 substr(json_extract(d.payload,'$.text'),1,501) AS preview,count(*) OVER() AS count
            FROM linked l JOIN deliveries d ON d.id=l.id AND d.activity_id=l.activity
           WHERE d.conversation_id=:chat ORDER BY d.rowid DESC LIMIT 8""",
        {"event": event["id"], "chat": event["conversation_id"]},
    ).fetchall()
    items = []
    for r in rows:
        item = {key: r[key] for key in ("id", "status", "attempts", "sent_at", "updated_at")}
        if (
            r["status"] == "sent"
            and readable
            and message_allowed_in(
                k, tx, event["conversation_id"], "delivery:" + r["id"], r["activity_id"]
            )
        ):
            text = r["preview"]
            if isinstance(text, str):
                item["text"] = text[:500] + ("…" if len(text) > 500 else "")
            if r["channel"]:
                item["channel"] = r["channel"]
                if isinstance(r["message_id"], (str, int)):
                    item["message_id"] = str(r["message_id"])[:200]
        items.append(item)
    return {"items": items, "total": rows[0]["count"] if rows else 0}


def _chat_calls(tx, activity_id, trigger_index):
    rows = tx.execute(
        """SELECT m.id AS call_id,m.request_key,m.attempt,m.status,m.role,m.model,
                  json_extract(m.response,'$.served_model') AS served_model,
                  json_extract(s.metrics,:source_path) AS source_inputs,
                  json_extract(s.metrics,'$.images') AS images,
                  json_extract(s.metrics,'$.audio') AS audio,count(*) OVER () AS total
           FROM model_calls m LEFT JOIN model_input_snapshots s ON s.call_id=m.id
           WHERE m.activity_id=:aid AND m.operation='chat'
             AND m.request_key GLOB :prefix||'[0-9]*'
             AND substr(m.request_key,length(:prefix)+1) NOT GLOB '*[^0-9]*'
           ORDER BY m.rowid DESC LIMIT 6""",
        {
            "aid": activity_id,
            "prefix": activity_id + ":decision:",
            "source_path": f"$.assigned_media[{trigger_index}]",
        },
    ).fetchall()
    items = []
    for row in rows:
        item = {
            key: row[key]
            for key in ("call_id", "attempt", "status", "role", "model", "served_model")
        }
        position = step_position(activity_id, row["request_key"])
        item["round"] = position["round"] if position else None
        item["source_inputs"] = json.loads(row["source_inputs"]) if row["source_inputs"] else None
        item["batch_inputs"] = (
            {"images": row["images"], "audio": row["audio"]} if row["images"] is not None else None
        )
        items.append(item)
    return {"items": items, "total": rows[0]["total"] if rows else 0}


def message_handling(k, event_id, memory_offset=0, memory_limit=5):
    with k.db.read() as tx:
        event = tx.execute(
            """SELECT e.id,e.conversation_id,i.status,i.decision,i.reviewed_at,i.revisit_at,
                      i.review_activity_id,i.reason,l.activity_id AS lease,
                      i.recalled_at IS NOT NULL AS recalled
               FROM events e JOIN inbox i ON i.event_id=e.id
               LEFT JOIN inbox_leases l ON l.event_id=e.id WHERE e.id=?""",
            (event_id,),
        ).fetchone()
        if not event:
            raise NotFound("来信不存在")
        trace = k.inbox.traces_in(tx, [event_id])[event_id]
        readable = not event["recalled"] and message_allowed_in(
            k, tx, event["conversation_id"], "event:" + event_id, None
        )
        review = tx.execute(
            "SELECT a.id,a.status,json_array_length(trigger_event_ids) AS batch_size,"
            "src.key AS trigger_index,"
            "CASE WHEN j.status IN ('held','waiting') THEN "
            "json_extract(checkpoint,'$.agent.stopped_reason') END AS stopped_reason "
            "FROM activities a LEFT JOIN scheduler_jobs j ON j.activity_id=a.id "
            "JOIN json_each(a.trigger_event_ids) src "
            "WHERE a.id=? AND a.kind='chat' AND a.conversation_id=? AND src.value=?",
            (trace["review_activity"], event["conversation_id"], event_id),
        ).fetchone()
        review_visible = readable and bool(review) and _context_visible(k, tx, review["id"])
        review_data = dict(review) if review else None
        if review_data:
            del review_data["trigger_index"]
        if review_data and not review_visible:
            review_data["stopped_reason"] = None
        reason_visible = review_visible
        if (
            event["review_activity_id"] != trace["review_activity"]
            or not event["review_activity_id"]
        ):
            reason_visible = readable and (
                not event["review_activity_id"]
                or _context_visible(k, tx, event["review_activity_id"])
            )
        readings = chat_media.receipts_in(tx, review["id"], event_id) if review_visible else []
        return {
            "event_id": event_id,
            "status": event["status"],
            "decision": event["decision"],
            "reason": event["reason"] if reason_visible else None,
            "reviewed_at": event["reviewed_at"],
            "revisit_at": event["revisit_at"],
            "review": review_data,
            "reviewing": bool(event["lease"]),
            "chat_calls": (
                _chat_calls(tx, review["id"], review["trigger_index"])
                if review_visible
                else {"items": [], "total": 0}
            ),
            "media_readings": readings,
            "vision": next(
                (item for item in readings if item["kind"] in ("vision", "audiovisual")), None
            ),
            "attention": _attention(k, tx, event, trace, readable),
            "memory": _memories(k, tx, event, review, review_visible, memory_offset, memory_limit),
            "deliveries": _deliveries(k, tx, event, readable),
        }
