"""从本会话已接收的来信和确实送达的回复选取旧片段，不另存摘要正文。"""

from __future__ import annotations

import json
from string import ascii_lowercase, ascii_uppercase

from mkbot.domain.errors import Conflict, ContextInvalidated, NotFound
from mkbot.memory.retrieval import normalize, terms
from mkbot.runtime.chat_batches import WEB_ASSIGNED_OR_REVIEWED
from mkbot.runtime.chat_revisit import WITHIN_REVISIT, event_bindings
from mkbot.storage.database import encode

# 使用接收顺序划定来信边界，外部平台的消息时钟可能滞后。两类记录
# 在同一时刻发生时，以事务内的审计顺序判断某次回复当时是否已经送达。
EVENTS = f"""
    SELECT 'event:'||e.id AS ref,e.received_at AS seen,e.rowid AS ordinal,
        coalesce((SELECT seq FROM audit WHERE entity_id=e.id AND event_type='inbox.received'),0)
            AS audit_seq,json_extract(e.payload,'$.text') AS body,
        e.source||'/'||e.sender_id AS subject_id
    FROM events e JOIN inbox i ON i.event_id=e.id
    WHERE e.conversation_id=:audience AND i.status!='ignored'
        AND (:boundary IS NULL OR e.rowid<=:boundary OR {WITHIN_REVISIT} OR EXISTS
            (SELECT 1 FROM chat_batch_followups f
             WHERE f.activity_id=:activity AND f.event_id=e.id))
        AND NOT EXISTS (SELECT 1 FROM memory_suppression WHERE source_id='event:'||e.id)
"""
REPLIES = """
    SELECT 'delivery:'||d.id AS ref,d.sent_at AS seen,d.rowid AS ordinal,
        coalesce((SELECT max(seq) FROM audit WHERE entity_id=d.id AND
            (event_type='delivery.local_sent' OR
             (event_type='delivery.settled' AND json_extract(data,'$.status')='sent'))),0)
            AS audit_seq,json_extract(d.payload,'$.text') AS body,NULL AS subject_id
    FROM deliveries d WHERE d.conversation_id=:audience AND d.status='sent'
        AND (d.activity_id IS NULL OR d.activity_id!=:activity)
        AND NOT EXISTS (SELECT 1 FROM memory_suppression WHERE source_id='delivery:'||d.id)
"""
REPLY_BOUNDARY = """
    SELECT * FROM replies WHERE (:boundary IS NULL OR
        CASE WHEN audit_seq>0 AND :audit>0 THEN audit_seq<:audit ELSE seen<:at END
        OR ref IN (SELECT value FROM json_each(:linked_replies))
        OR (:revisit_at IS NOT NULL AND CASE WHEN audit_seq>0 AND :revisit_audit>0
            THEN audit_seq<=:revisit_audit ELSE seen<:revisit_at END))
"""
CHANGES = (
    "更正",
    "改到",
    "改成",
    "改为",
    "取消",
    "改期",
    "纠正",
    "correction",
    "reschedul",
    "cancel",
)
PROMISES = ("约好", "约定", "答应", "承诺", "说定", "我会", "promise", "agreed")
HISTORY_HEADER = "较早会话的历史节选（按接收或送达顺序）：\n"
ASCII_LOWER = str.maketrans(ascii_uppercase, ascii_lowercase)
HIT_ORDER = "hits DESC,seen DESC,audit_seq DESC,ordinal DESC,ref"


def _hits(bindings, name, words):
    expressions = []
    for index, word in enumerate(words):
        key = f"{name}{index}"
        bindings[key] = word
        expressions.append(f"(instr(lower(body),:{key})>0)")
    return " + ".join(expressions) or "0"


def _topic_terms(query):
    words = terms(query)
    return words if len(words) <= 24 else words[:12] + words[-12:]


def _excerpt(text, query, width):
    if len(text) <= width:
        return 0, None
    # 与 SQLite lower 保持相同的字符位置，Unicode 大小写映射可能改变长度。
    folded = text.translate(ASCII_LOWER)
    for word in [
        query.strip().lower(),
        *sorted(terms(query), key=len, reverse=True),
        *CHANGES,
        *PROMISES,
    ]:
        if word and (position := folded.find(word)) >= 0:
            start = max(0, min(len(text) - width, position - width // 3))
            return start, {"start": position, "end": min(position + len(word), start + width)}
    return 0, None


def _slice(body, query, width, offset):
    start, match = (
        _excerpt(body, query, width) if offset is None else (min(offset, len(body)), None)
    )
    end = min(start + width, len(body))
    result = {
        "text": body[start:end],
        "offset": start,
        "length": len(body),
        "next_offset": end if end < len(body) else None,
        "truncated": start > 0 or end < len(body),
    }
    if match:
        result["match"] = match
    return result


class ConversationHistory:
    def __init__(self, kernel):
        self.k = kernel

    def _bindings(self, tx, activity_id):
        self.k.lifecycle.check_admission(tx, activity_id)
        self.k.assert_context_in(tx, activity_id)
        activity = tx.execute(
            "SELECT a.conversation_id,a.trigger_event_ids,"
            "json_extract(a.checkpoint,'$.group_revisit') AS revisit, "
            "a.kind='chat' AND c.id IS NOT NULL AS internal FROM activities a "
            "LEFT JOIN chat_conversations c ON c.id=a.conversation_id WHERE a.id=?",
            (activity_id,),
        ).fetchone()
        if not activity or not activity["conversation_id"]:
            raise NotFound("当前活动没有可读的会话历史")
        edge = tx.execute(
            "SELECT e.rowid,e.received_at,(SELECT seq FROM audit WHERE entity_id=e.id "
            "AND event_type='inbox.received') AS seq FROM events e WHERE e.conversation_id=? "
            "AND e.id IN (SELECT value FROM json_each(?)) ORDER BY e.rowid DESC LIMIT 1",
            (activity["conversation_id"], activity["trigger_event_ids"]),
        ).fetchone()
        if not edge and json.loads(activity["trigger_event_ids"]):
            raise NotFound("本次来信的历史边界不可用")
        window = json.loads(activity["revisit"]) if activity["revisit"] else None
        return event_bindings(window) | {
            "revisit_at": window["at"] if window else None,
            "revisit_audit": window["audit"] if window else 0,
            "linked_replies": encode(window.get("receipts", []) if window else []),
            "activity": activity_id,
            "triggers": activity["trigger_event_ids"],
            "internal": activity["internal"],
            "audience": activity["conversation_id"],
            "boundary": edge[0] if edge else None,
            "at": edge[1] if edge else None,
            "audit": edge[2] if edge else None,
        }

    def _item(self, tx, activity_id, ref, query, width, offset, fact_offset, covered):
        kind, key = ref.split(":", 1)
        if kind == "event":
            row = tx.execute(
                "SELECT source||'/'||sender_id AS subject,occurred_at,received_at,"
                "json_extract(payload,'$.text') AS body FROM events WHERE id=?",
                (key,),
            ).fetchone()
            item = {
                "role": "user",
                "source_ref": ref,
                "subject_id": row["subject"],
                "occurred_at": row["occurred_at"],
                "received_at": row["received_at"],
            }
            if covered:
                # 原话可能有只在此处出现的代号或线索。命中这些词时仍保留原节选及更正。
                visible = normalize("\n".join(memory["content"] for memory in covered))
                original = normalize(row["body"])
                if all(word not in original or word in visible for word in terms(query)):
                    self.k.memory.select_sources_in(tx, activity_id, [ref])
                    return item | {
                        "visible_memory_ids": [memory["id"] for memory in covered[:4]],
                        "visible_memory_count": len(covered),
                    }
            current, next_fact = self.k.memory.bind_history_event_in(
                tx, activity_id, ref, fact_offset
            )
            if current:
                for fact in current:
                    excerpt = _slice(fact["content"], query, width // len(current), offset)
                    fact["content"] = excerpt.pop("text")
                    if excerpt["truncated"]:
                        fact.update(excerpt)
                    for field in ("source_refs", "subjects"):
                        if len(fact[field]) > 4:
                            fact[field + "_count"] = len(fact[field])
                            fact[field] = fact[field][:4]
                return item | {
                    "current_memories": current,
                    "next_fact_offset": next_fact,
                    "next_offset": next(
                        (m["next_offset"] for m in current if m.get("next_offset") is not None),
                        None,
                    ),
                }
        else:
            if fact_offset:
                raise NotFound("该回复没有更多关联事实")
            row = tx.execute(
                "SELECT activity_id,sent_at,coalesce(json_extract(payload,'$.text'),'') AS body "
                "FROM deliveries WHERE id=?",
                (key,),
            ).fetchone()
            if row["activity_id"]:
                self.k.memory.inherit_context_in(tx, row["activity_id"], activity_id, output=True)
            self.k.memory.select_delivery_scope_in(tx, key, activity_id)
            item = {"role": "assistant", "source_ref": ref, "sent_at": row["sent_at"]}
        return item | _slice(row["body"], query, width, offset)

    def _select(
        self,
        tx,
        activity_id,
        ref,
        query,
        width,
        *,
        offset=None,
        fact_offset=0,
        keep=True,
        covered=None,
    ):
        # 某个旧回复的多个依赖必须一起通过。翻页跳过的材料以及超出容量的
        # 候选都不能污染本轮的遗忘、共享和记忆使用记录。
        tx.execute("SAVEPOINT history_item")
        try:
            item = self._item(tx, activity_id, ref, query, width, offset, fact_offset, covered)
            if not keep:
                tx.execute("ROLLBACK TO history_item")
            return item
        except (Conflict, ContextInvalidated, NotFound):
            tx.execute("ROLLBACK TO history_item")
            return None
        finally:
            tx.execute("RELEASE history_item")

    def recent_replies(self, activity_id):
        with self.k.db.transaction() as tx:
            bindings = self._bindings(tx, activity_id)
            rows = tx.execute(
                f"WITH replies AS ({REPLIES}) {REPLY_BOUNDARY} AND body!='' "
                "ORDER BY seen DESC,ordinal DESC LIMIT 20",
                bindings,
            )
            result, size = [], 0
            for row in rows:
                # 先按实际编码后的大小试选，避免将没有发给模型的回复登记为依赖。
                tx.execute("SAVEPOINT history_size")
                item = self._select(tx, activity_id, row["ref"], "", 4000, offset=0)
                if item:
                    size += len(encode(item).encode())
                if size > 48_000:
                    tx.execute("ROLLBACK TO history_size")
                tx.execute("RELEASE history_size")
                if size > 48_000:
                    break
                if item:
                    result.append(item)
            return list(reversed(result))

    def _speaker_matches(self, tx, bindings, queries, covered):
        # 只优先两位参与者各一条可读原话，其余位置仍按原有话题、更正与约定分配。
        keywords = {}
        for subject, query in queries.items():
            weights = dict.fromkeys(_topic_terms(query), 1)
            phrase = query.strip().lower()
            if 0 < len(phrase) <= 3000:
                weights[phrase] = weights.get(phrase, 0) + 30
            if weights:
                keywords[subject] = weights
        if not keywords:
            return {}
        rows = tx.execute(
            f"""WITH transcript AS ({EVENTS}), scored AS (
                SELECT t.*,(SELECT sum(word.value) FROM json_each(s.value) word
                    WHERE instr(lower(t.body),word.key)>0) AS hits
                FROM transcript t JOIN json_each(:speakers) s ON s.key=t.subject_id
                WHERE t.body!='' AND t.ref NOT IN (SELECT value FROM json_each(:excluded)))
                SELECT ref,subject_id FROM scored WHERE hits>0 ORDER BY {HIT_ORDER}""",
            bindings | {"speakers": encode(keywords)},
        )
        found, remaining = {}, set(keywords)
        for row in rows:
            subject, ref = row["subject_id"], row["ref"]
            if subject not in remaining:
                continue
            # 试选时沿用实际阅读的更正和共享规则，不登记尚未出现在节选中的来源。
            item = self._select(
                tx,
                bindings["activity"],
                ref,
                queries[subject],
                400,
                keep=False,
                covered=covered.get(ref) if covered else None,
            )
            if item is not None:
                found[ref] = queries[subject]
                remaining.remove(subject)
                if not remaining or len(found) == 2:
                    break
        return found

    def find(
        self,
        activity_id,
        query,
        *,
        subject_id=None,
        exclude=None,
        offset=0,
        limit=6,
        covered=None,
        speaker_queries=None,
    ):
        """按话题或发言人回读。自动节选兼顾本批发言人的原话、全会话的更正与约定。"""
        with self.k.db.transaction() as tx:
            bindings = self._bindings(tx, activity_id)
            automatic = exclude is not None
            bindings["excluded"] = encode(exclude or [])
            hits = _hits(bindings, "term", _topic_terms(query))
            if query.strip():
                hits += " + 30 * " + _hits(bindings, "phrase", [query.strip().lower()])
            events = EVENTS + (f" AND {WEB_ASSIGNED_OR_REVIEWED}" if automatic else "")
            transcript = f"{events} UNION ALL {REPLY_BOUNDARY}"
            if subject_id is not None:
                bindings["source"], _, bindings["sender"] = subject_id.partition("/")
                transcript = events + " AND e.source=:source AND e.sender_id=:sender"
            scored = (
                f"SELECT *,({hits}) AS hits FROM transcript WHERE body!='' "
                "AND ref NOT IN (SELECT value FROM json_each(:excluded))"
            )
            lanes = "0"
            hit_order = HIT_ORDER
            preferred = {}
            if automatic:
                speaker_hit = "0"
                if speaker_queries:
                    preferred = self._speaker_matches(tx, bindings, speaker_queries, covered)
                    bindings["preferred"] = encode(list(preferred))
                    speaker_hit = "(ref IN (SELECT value FROM json_each(:preferred)))"
                    hit_order = f"{speaker_hit} DESC,{hit_order}"
                changes = _hits(bindings, "change", CHANGES)
                promises = _hits(bindings, "promise", PROMISES)
                lanes = (
                    f"CASE WHEN ({changes})>0 THEN 1 WHEN hits>0 OR {speaker_hit} THEN 0 "
                    f"WHEN ({promises})>0 THEN 2 ELSE 3 END"
                )
            require_hit = not automatic and (query.strip() or subject_id is None)
            sql = f"""
                WITH replies AS ({REPLIES}), transcript AS ({transcript}), scored AS ({scored}),
                lanes AS (SELECT ref,seen,audit_seq,ordinal,hits,{lanes} AS lane FROM scored
                    {"WHERE hits>0" if require_hit else ""}),
                ranked AS (SELECT *,row_number() OVER (
                    PARTITION BY lane ORDER BY {hit_order}) AS n FROM lanes)
                SELECT ref,seen,audit_seq,ordinal FROM ranked ORDER BY
                    (n-1)/(CASE lane WHEN 0 THEN 3 WHEN 1 THEN 2 ELSE 1 END),lane,n
            """
            results, more, skipped = [], False, 0
            for row in tx.execute(sql, bindings):
                keep = skipped >= offset and len(results) < limit
                item = self._select(
                    tx,
                    activity_id,
                    row["ref"],
                    preferred.get(row["ref"], query),
                    400,
                    keep=keep,
                    covered=covered.get(row["ref"]) if automatic and covered else None,
                )
                if item is None:
                    continue
                if skipped < offset:
                    skipped += 1
                elif keep:
                    results.append(((row["seen"], row["audit_seq"], row["ordinal"]), item))
                else:
                    more = True
                    break
            if automatic:
                results.sort(key=lambda entry: entry[0])
            return {
                "items": [item for _, item in results],
                "more": more,
                "next_offset": offset + len(results) if more and not automatic else None,
            }

    def read(self, activity_id, source_ref, offset=0, fact_offset=0, *, width=2000):
        kind, _, key = source_ref.partition(":")
        with self.k.db.transaction() as tx:
            bindings = self._bindings(tx, activity_id) | {"key": key}
            if kind == "event":
                sql = EVENTS + " AND e.id=:key"
            elif kind == "delivery":
                sql = (
                    f"WITH replies AS ({REPLIES} AND d.id=:key) {REPLY_BOUNDARY}"
                    " AND (body!='' OR EXISTS (SELECT 1 FROM deliveries WHERE id=:key "
                    "AND json_array_length(payload,'$.attachments')>0))"
                )
            else:
                raise NotFound("没有可读的会话来源")
            if tx.execute(sql, bindings).fetchone():
                item = self._select(
                    tx, activity_id, source_ref, "", width, offset=offset, fact_offset=fact_offset
                )
                if item:
                    return item
            raise NotFound("没有可读的会话来源")
