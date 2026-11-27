"""分段读取受众可用的资料，用已确认的工具回执还原阅读位置。"""

import json
from itertools import groupby

from mkbot.assets import ocr, speech, web
from mkbot.assets.model_media import (
    IMAGE_FORMAT,
    IMAGE_QUESTION,
    ImageRead,
    MediaRead,
    observation_fields,
)
from mkbot.assets.pdf import ScanRequired
from mkbot.assets.service import document_format
from mkbot.assets.text import ReadingSection, reading_text
from mkbot.assets.word import WORD_MIME, WordDocument
from mkbot.assets.workbook import WORKBOOK_MIME, WorkbookDocument
from mkbot.domain.errors import Conflict, ContextInvalidated, NotFound
from mkbot.models.contracts import ModelReply
from mkbot.runtime.chat_revisit import WITHIN_REVISIT, event_bindings
from mkbot.runtime.clock import timestamp
from mkbot.runtime.lifecycle import audit

READING_HEADER = "当前受众已提供阅读资料。"
LEGACY_READING_HEADER = "当前受众有可查找和继续阅读的文件。"
PASSAGE_FORMAT = "mkbot.reading.v1"
PAGE_CHARS = 2400
LIST_SIZE = 10

AUDIO_FILTER = " OR ".join(
    [f"lower(a.name) LIKE '%{ext}'" for ext in speech.EXTENSIONS]
    + [f"a.mime='{mime}'" for mime in speech.MIME_TYPES]
)
MATERIALS = f"""
FROM (
    SELECT a.id,a.name,a.size,a.sha256,a.source_ref,a.conversation_id,a.created_at,a.mime,
           a.rowid AS seq,NULL AS url,NULL AS version,a.vision
    FROM assets a LEFT JOIN events e ON e.id=substr(a.source_ref,7) AND a.source_ref LIKE 'event:%'
    LEFT JOIN inbox i ON i.event_id=e.id
    WHERE a.conversation_id=:audience AND (a.kind='text'
          OR (:audience='@self' AND a.kind='image' AND a.vision=1) OR (a.kind='file' AND
          (lower(a.name) LIKE '%.html' OR lower(a.name) LIKE '%.htm'
           OR lower(a.name) LIKE '%.pdf' OR a.mime='application/pdf'
           OR lower(a.name) LIKE '%.docx' OR a.mime='{WORD_MIME}'
           OR lower(a.name) LIKE '%.xlsx' OR a.mime='{WORKBOOK_MIME}'))
           OR (a.kind IN ('file','audio','video') AND ({AUDIO_FILTER})))
    AND ((e.conversation_id=:audience AND i.status!='ignored'
          AND (:edge IS NULL OR e.rowid<=:edge OR {WITHIN_REVISIT}))
         OR (:audience='@self' AND EXISTS (SELECT 1 FROM memory_sources m
             WHERE m.id=a.source_ref AND m.kind='operator')))
    UNION ALL
    SELECT p.id,p.name,p.size,p.sha256,p.id,p.audience,p.created_at,NULL,p.rowid,p.url,p.version,0
    FROM web_pages p WHERE p.audience=:audience AND p.body IS NOT NULL
    AND (:edge IS NULL OR EXISTS (SELECT 1 FROM web_captures c
                                  WHERE c.page_id=p.id AND c.event_edge<=:edge))
) f LEFT JOIN memory_sources s ON s.id=f.source_ref
WHERE NOT EXISTS (SELECT 1 FROM memory_suppression WHERE source_id=f.source_ref)
AND (s.id IS NULL OR (EXISTS (SELECT 1 FROM json_each(s.use_scope) WHERE value IN ('*',:audience))
     AND (:audience='@self' OR EXISTS (SELECT 1 FROM json_each(s.disclosure_scope)
                                      WHERE value IN ('*',:audience)))))
"""

UNOPENED = """
    AND NOT EXISTS (SELECT 1 FROM personal_read_receipts r WHERE r.asset_id=f.id)
"""


def _covered_end(position, ranges):
    """从给定位置合并相邻或重叠的已读区间，区间按起点排列。"""
    for start, end in ranges:
        if start > position:
            break
        position = max(position, end)
    return position


def receipt_location(tool, result):
    """从读过的原件回执生成可直接重读的位置，不复制原文或模型的判断。"""
    if tool not in ("reader__read", "reader__cite") or not result:
        return {}
    return passage_location(json.loads(result).get("data") or {})


def passage_location(data):
    if data.get("format") not in (PASSAGE_FORMAT, IMAGE_FORMAT):
        return {}
    read = {"asset_id": data["asset_id"]}
    if data.get("start") is not None:
        read["offset"] = data["start"]
    if page := data.get("pdf_page"):
        read["page"] = page["number"]
        if "ocr" in data:
            read["ocr"] = True
    if audio := data.get("audio"):
        read["audio_ms"] = audio["start_ms"]
    if word := data.get("word_location"):
        read["word"] = {
            key: word[key] for key in ("paragraph", "table", "row", "column") if key in word
        }
    if cell := data.get("sheet_location"):
        read["workbook"] = {"sheet": cell["sheet"], "cell": cell["cell"]}
    if data.get("question"):
        read["image_question"] = data["question"]
    return {"name": data["name"], "read": read}


class ReadingService:
    def __init__(self, kernel):
        self.k = kernel

    def input_asset(self, activity_id, asset_id, fmt):
        with self.k.db.transaction() as tx:
            item = self._select(tx, activity_id, asset_id, self._access(tx, activity_id))
            if item["url"] or item["vision"] or document_format(item["name"], item["mime"]) != fmt:
                raise ValueError("原文件格式与请求的模型输入不符")
            return item

    def _access(self, tx, activity_id):
        self.k.assert_context_in(tx, activity_id)
        self.k.lifecycle.check_admission(tx, activity_id)
        return self._scope_in(tx, activity_id)

    @staticmethod
    def _scope_in(tx, activity_id):
        row = tx.execute(
            "SELECT coalesce(conversation_id,'@self') AS audience,root_id,kind,origin,"
            "trigger_event_ids,json_extract(checkpoint,'$.group_revisit') AS revisit "
            "FROM activities WHERE id=?",
            (activity_id,),
        ).fetchone()
        edge = None
        if json.loads(row["trigger_event_ids"]):
            edge = tx.execute(
                "SELECT coalesce(max(rowid),-1) FROM events WHERE conversation_id=? AND id IN "
                "(SELECT value FROM json_each(?))",
                (row["audience"], row["trigger_event_ids"]),
            ).fetchone()[0]
        return event_bindings(json.loads(row["revisit"]) if row["revisit"] else None) | {
            "audience": row["audience"],
            "edge": edge,
            "root": row["root_id"],
            "chat": row["kind"] == "chat" and row["origin"] == "user",
        }

    def available(self, activity):
        if activity["kind"] == "outreach" or activity["origin"] == "maintenance":
            return False
        with self.k.db.read() as tx:
            scope = self._access(tx, activity["id"])
            return tx.execute("SELECT 1 " + MATERIALS + " LIMIT 1", scope).fetchone() is not None

    def capture_in(self, tx, context, page):
        scope = self._access(tx, context.activity_id)
        edge = scope["edge"]
        if edge is None:
            edge = tx.execute(
                "SELECT coalesce(max(rowid),0) FROM events WHERE conversation_id=?",
                (scope["audience"],),
            ).fetchone()[0]
        result = web.record_capture(tx, context, page, edge, timestamp(self.k.clock.now()))
        self.k.memory.select_sources_in(tx, context.activity_id, [result["asset_id"]])
        return result

    def captured(self, activity_id):
        return bool(
            self.k.db.rows(
                "SELECT 1 FROM tool_calls t JOIN web_captures c ON t.id=c.call_id "
                "JOIN web_pages p ON p.id=c.page_id WHERE t.activity_id=? AND t.status='succeeded' "
                "AND p.body IS NOT NULL LIMIT 1",
                (activity_id,),
            )
        )

    @staticmethod
    def _rows(tx, scope, query, offset):
        return tx.execute(
            "SELECT f.id,f.name,f.size,f.source_ref,f.url,f.version,f.created_at,f.mime,f.vision "
            + MATERIALS
            + "AND instr(lower(f.name),lower(:query))>0 ORDER BY f.created_at DESC,f.seq DESC,f.id "
            "LIMIT :limit OFFSET :offset",
            scope | {"query": query, "limit": LIST_SIZE + 1, "offset": offset},
        ).fetchall()

    def personal(self, offset):
        with self.k.db.read() as tx:
            rows = self._rows(
                tx, event_bindings(None) | {"audience": "@self", "edge": None}, "", offset
            )
        return {"items": [self._entry(r) for r in rows[:LIST_SIZE]], "more": len(rows) > LIST_SIZE}

    def _personal_forget_in(self, tx, asset_id):
        row = tx.execute(
            "SELECT f.* " + MATERIALS + " AND f.id=:id "
            "AND (f.url IS NOT NULL OR f.source_ref LIKE 'operator:%')",
            event_bindings(None) | {"audience": "@self", "edge": None, "id": asset_id},
        ).fetchone()
        if row:
            return dict(row)
        if tx.execute(
            """SELECT 1 FROM memory_suppression s WHERE s.source_id IN (
               SELECT a.source_ref FROM assets a JOIN memory_sources src ON src.id=a.source_ref
                   WHERE a.id=:id AND a.conversation_id='@self' AND src.kind='operator'
               UNION ALL SELECT p.id FROM web_pages p WHERE p.id=:id AND p.audience='@self')
               LIMIT 1""",
            {"id": asset_id},
        ).fetchone():
            return None
        raise NotFound("自用书架中找不到这份资料")

    def _forget_impact_in(self, tx, item):
        memory = self.k.memory
        sources, affected = memory._suppression_scope_in(tx, [item["source_ref"]], ())
        return {"memory_count": len(affected), "impact": memory._impact_key(sources, affected)}

    def forget_preview(self, asset_id):
        with self.k.db.read() as tx:
            item = self._personal_forget_in(tx, asset_id)
            if item is None:
                return {"id": asset_id, "forgotten": True}
            sample = ""
            if item["url"] or not (item["vision"] or document_format(item["name"], item["mime"])):
                try:
                    sample = self._section(item, 0, None).text[:240]
                except (OSError, ValueError, ContextInvalidated, NotFound):
                    pass  # 原件读取失败时仍可按文件摘要核对并遗忘。
            return (
                self._forget_impact_in(tx, item)
                | {key: item[key] for key in ("id", "name", "size", "sha256", "created_at")}
                | {"excerpt": sample, "forgotten": False}
            )

    def forget_personal(self, asset_id, expected_impact=None):
        with self.k.db.transaction() as tx:
            item = self._personal_forget_in(tx, asset_id)
            if item is None:
                return {"id": asset_id, "forgotten": True, "already_forgotten": True}
            if expected_impact and self._forget_impact_in(tx, item)["impact"] != expected_impact:
                raise Conflict("这份原件涉及的来源或记忆已变化，请重新核对")
            affected = self.k.memory.forget_sources_in(
                tx, [item["source_ref"]], reason="角色已忘记这份书架原件"
            )
            audit(
                tx,
                "reading.material_forgotten",
                asset_id,
                {"memories": len(affected)},
                timestamp(self.k.clock.now()),
            )
        self.k.memory.on_change()
        return {"id": asset_id, "forgotten": True, "already_forgotten": False}

    def idle_files_in(self, tx, activity_id, listed):
        if "reader" not in self.k.plugins.active_in(tx, "@self"):
            return []
        scope = self._access(tx, activity_id)
        if scope["audience"] != "@self":
            return []
        confirmed = tx.execute(
            """SELECT i.call_id FROM idle_opportunity_inputs i JOIN model_calls m ON m.id=i.call_id
               WHERE m.activity_id=? AND m.status='succeeded' ORDER BY m.rowid LIMIT 1""",
            (activity_id,),
        ).fetchone()
        if confirmed:
            rows = tx.execute(
                "SELECT f.id,f.name,f.source_ref "
                + MATERIALS
                + """ AND f.id IN (SELECT asset_id FROM idle_input_files
                                   WHERE call_id=:call AND via='shelf')
                      AND f.id NOT IN (SELECT value FROM json_each(:listed))
                      ORDER BY f.created_at,f.seq,f.id""",
                scope | {"listed": json.dumps(listed), "call": confirmed[0]},
            ).fetchall()
        else:
            rows = self._unseen_idle_files_in(tx, scope, listed)
        self.k.memory.select_sources_in(tx, activity_id, [row["source_ref"] for row in rows])
        return [{"asset_id": row["id"], "name": row["name"][:100]} for row in rows]

    @staticmethod
    def _unseen_idle_files_in(tx, scope, listed):
        return tx.execute(
            "SELECT f.id,f.name,f.source_ref "
            + MATERIALS
            + """
               AND EXISTS (SELECT 1 FROM audit b WHERE b.entity_id=f.id
                           AND b.event_type='reading.added')
               AND f.id NOT IN (SELECT value FROM json_each(:listed))
               AND NOT EXISTS (SELECT 1 FROM idle_input_files h JOIN model_calls m ON m.id=h.call_id
                               WHERE h.asset_id=f.id AND m.status='succeeded')
               """
            + UNOPENED
            + " ORDER BY f.created_at,f.seq,f.id LIMIT 3",
            scope | {"listed": json.dumps(listed)},
        ).fetchall()

    @staticmethod
    def personal_image_in(tx, source_ref):
        return tx.execute(
            "SELECT f.* " + MATERIALS + "AND f.vision=1 AND f.source_ref=:source",
            event_bindings(None) | {"audience": "@self", "edge": None, "source": source_ref},
        ).fetchone()

    def additions_in(self, tx, activity_id, plan_id, *, since, event_type, event_owner):
        """只列出指定事件后加入个人书架、且该计划尚未成功打开的文件。"""
        scope = self._access(tx, activity_id)
        if scope["audience"] != "@self" or "reader" not in self.k.plugins.active_in(tx, "@self"):
            return []
        return tx.execute(
            "SELECT f.id,f.name,f.source_ref "
            + MATERIALS
            + """ AND f.url IS NULL AND (f.created_at>:opened OR (f.created_at=:opened AND
                 (SELECT seq FROM audit WHERE event_type='reading.added' AND entity_id=f.id)>
                 (SELECT max(seq) FROM audit WHERE event_type=:event AND entity_id=:owner)))
              AND NOT EXISTS (SELECT 1 FROM plan_runs p
                  JOIN tool_calls t ON t.activity_id=p.activity_id
                  JOIN work w ON w.id=t.work_id WHERE p.plan_id=:plan AND w.status='succeeded'
                  AND t.tool IN ('reader__read','reader__cite') AND t.status='succeeded'
                  AND json_extract(t.result,'$.ok')=1
                  AND json_extract(t.result,'$.data.asset_id')=f.id)
              ORDER BY f.created_at DESC,f.seq DESC LIMIT 3""",
            scope | {"opened": since, "plan": plan_id, "event": event_type, "owner": event_owner},
        ).fetchall()

    @staticmethod
    def _entry(row):
        item = {key: row[key] for key in ("id", "name", "size", "source_ref")}
        if row["url"] is not None:
            item["web_page"] = web.provenance(row)
        elif row["vision"]:
            item["reading_format"] = "image"
        elif fmt := document_format(row["name"], row["mime"]):
            item["reading_format"] = fmt
        return item

    @staticmethod
    def _ranges(tx, scope, asset_id, *, scanned=False, audio=False):
        # 重新读一页、跳读末尾或两个标签同时读同一页，都不能跳过中间尚未确认的段落。
        return tx.execute(
            "SELECT json_extract(t.result,'$.data.start') AS start,"
            "json_extract(t.result,'$.data.end') AS end,"
            "json_extract(t.result,'$.data.pdf_page.number') AS page,"
            "json_extract(t.result,'$.data.pdf_page.count') AS pages,"
            "json_extract(t.result,'$.data.audio.start_ms') AS ms,"
            "json_extract(t.result,'$.data.audio.more') AS more,"
            "json_extract(t.result,'$.data.total_characters') AS length FROM tool_calls t "
            "JOIN activities a ON a.id=t.activity_id "
            "WHERE t.tool='reader__read' AND t.status='succeeded' AND t.result IS NOT NULL "
            "AND json_extract(t.result,'$.data.format')=:format "
            "AND coalesce(json_type(t.result,'$.data.ocr')='object',0)=:scanned "
            "AND coalesce(json_type(t.result,'$.data.audio')='object',0)=:audio "
            "AND (NOT :audio OR EXISTS(SELECT 1 FROM audio_transcript_reads ar "
            "WHERE ar.call_id=t.id AND ar.asset_id=:asset "
            "AND ar.start_ms=json_extract(t.result,'$.data.audio.start_ms') "
            "AND ar.start=json_extract(t.result,'$.data.start'))) "
            "AND json_extract(t.arguments,'$.asset_id')=:asset "
            "AND coalesce(a.conversation_id,'@self')=:audience AND "
            "((:chat AND a.kind='chat' AND a.origin='user') OR (NOT :chat AND a.root_id=:root)) "
            "AND NOT EXISTS (SELECT 1 FROM context_invalidations WHERE activity_id=a.id) "
            "AND NOT EXISTS (SELECT 1 FROM memory_suppression WHERE source_id='tool:'||t.id) "
            "ORDER BY CASE WHEN :scanned THEN page WHEN :audio THEN ms ELSE 0 END,start,end",
            scope
            | {"asset": asset_id, "format": PASSAGE_FORMAT, "scanned": scanned, "audio": audio},
        )

    def _position(self, tx, scope, asset_id):
        rows = self._ranges(tx, scope, asset_id, scanned=False)
        return _covered_end(0, ((r["start"], r["end"]) for r in rows))

    def _ocr_position(self, tx, scope, asset_id):
        number = 1
        rows = self._ranges(tx, scope, asset_id, scanned=True)
        for page, ranges in groupby(rows, key=lambda r: r["page"]):
            if page != number:
                break
            intervals = list(ranges)
            end = _covered_end(0, ((r["start"], r["end"]) for r in intervals))
            if end < intervals[0]["length"]:
                return {"page": number, "offset": end}
            if number == intervals[0]["pages"]:
                return {"page": None, "offset": 0}
            number += 1
        return {"page": number, "offset": 0}

    def _audio_position(self, tx, scope, asset_id):
        position = 0
        rows = self._ranges(tx, scope, asset_id, audio=True)
        for ms, group in groupby(rows, key=lambda r: r["ms"]):
            if ms != position:
                break
            ranges = list(group)
            end = _covered_end(0, ((r["start"], r["end"]) for r in ranges))
            if end < ranges[0]["length"]:
                return {"audio_ms": ms, "offset": end}
            if not ranges[0]["more"]:
                return {"audio_ms": None, "offset": 0}
            position += speech.WINDOW_MS
        return {"audio_ms": position, "offset": 0}

    def catalog(self, activity_id, query, offset):
        with self.k.db.transaction() as tx:
            scope = self._access(tx, activity_id)
            rows = self._rows(tx, scope, query, offset)
            visible = rows[:LIST_SIZE]
            self.k.memory.select_sources_in(tx, activity_id, [r["source_ref"] for r in visible])
            items = []
            for row in visible:
                item = self._entry(row)
                if not row["vision"]:
                    item["position"] = self._position(tx, scope, row["id"])
                if item.get("reading_format") == "pdf":
                    item["ocr_position"] = self._ocr_position(tx, scope, row["id"])
                if item.get("reading_format") == "audio":
                    item["audio_position"] = self._audio_position(tx, scope, row["id"])
                items.append(item)
            return {
                "items": items,
                "next_offset": offset + LIST_SIZE if len(rows) > LIST_SIZE else None,
            }

    def referenced_passages_in(self, tx, activity_id, refs, *, historical=False):
        """已引用的阅读回执映射到原段；本轮不可见的原段保留为 None。"""
        if not refs:
            return {}
        if historical:
            self.k.memory._assert_context(
                tx, activity_id, activity_versions=False, allow_stale_memories=True
            )
            scope = self._scope_in(tx, activity_id)
        else:
            scope = self._access(tx, activity_id)
        rows = tx.execute(
            "SELECT ref.value, CASE WHEN w.status='succeeded' "
            "AND coalesce(a.conversation_id,'@self')=:audience "
            "AND NOT EXISTS (SELECT 1 FROM memory_suppression WHERE source_id=ref.value) "
            "AND NOT EXISTS "
            "(SELECT 1 FROM context_invalidations WHERE activity_id=t.activity_id) "
            "AND EXISTS (SELECT 1 "
            + MATERIALS
            + " AND f.id=json_extract(t.result,'$.data.asset_id')"
            " AND f.source_ref=json_extract(t.result,'$.data.origin_ref')) "
            "THEN json_extract(t.result,'$.data') END FROM json_each(:refs) ref "
            "JOIN tool_calls t ON t.id=substr(ref.value,6) JOIN activities a ON a.id=t.activity_id "
            "LEFT JOIN work w ON w.id=t.work_id "
            "WHERE ref.value LIKE 'tool:%' AND t.tool IN ('reader__read','reader__cite') "
            "AND t.status='succeeded' AND "
            "json_extract(t.result,'$.data.format') IN (:passage,:image)",
            scope
            | {"refs": json.dumps(sorted(refs)), "passage": PASSAGE_FORMAT, "image": IMAGE_FORMAT},
        )
        return {ref: json.loads(passage) if passage is not None else None for ref, passage in rows}

    @staticmethod
    def question_repetitions_in(tx, activity_id, key):
        """探索轮次须重新选取阅读材料。用本轮已确认的回执识别重读，跨重启沿用。"""
        row = tx.execute(
            """SELECT (SELECT count(*) FROM tool_calls prior WHERE prior.activity_id=t.activity_id
                       AND prior.status='succeeded' AND prior.tool=t.tool
                       AND prior.arguments=t.arguments AND (prior.result=t.result OR
                           (json_extract(t.result,'$.data.format')=?
                            AND json_extract(prior.result,'$.data.format')=?
                            AND json_extract(prior.result,'$.data.observation')=
                                json_extract(t.result,'$.data.observation'))))
               FROM tool_calls t JOIN plan_runs r ON r.activity_id=t.activity_id
               JOIN curiosity_questions q ON q.plan_id=r.plan_id
               WHERE t.activity_id=? AND t.invocation_key=? AND t.status='succeeded'""",
            (IMAGE_FORMAT, IMAGE_FORMAT, activity_id, key),
        ).fetchone()
        return row[0] if row else None

    def first_plan_recheck_in(self, tx, activity_id, key):
        """有新依据接回的计划可以复核已引用的原段，每轮每段一次。"""
        run = tx.execute(
            """SELECT 'tool:'||t.id AS current,s.plan_id,'tool:'||b.source_tool AS basis
               FROM personal_schedules s JOIN personal_plan_resumptions b ON b.schedule_id=s.tool_id
               JOIN tool_calls choice ON choice.id=s.tool_id JOIN work cw ON cw.id=choice.work_id
               JOIN tool_calls t ON t.activity_id=s.run_id JOIN work w ON w.id=t.work_id
               WHERE s.run_id=? AND t.invocation_key=? AND t.tool='reader__read'
                 AND t.status='succeeded' AND w.status='succeeded'
                 AND choice.status='succeeded' AND cw.status='succeeded'
                 AND (json_extract(t.result,'$.data.format')=? AND
                      json_extract(t.result,'$.data.end')>json_extract(t.result,'$.data.start')
                      OR json_extract(t.result,'$.data.format')=?)""",
            (activity_id, key, PASSAGE_FORMAT, IMAGE_FORMAT),
        ).fetchone()
        if not run:
            return False
        originals = {run["basis"]}
        originals.update(
            row[0]
            for row in tx.execute(
                """SELECT e.source_id FROM plan_evidence e JOIN activity_plans p
                   ON p.activity_id=e.plan_id AND p.terms_revision=e.terms_revision
                   WHERE e.plan_id=?""",
                (run["plan_id"],),
            )
        )
        visible = self.referenced_passages_in(tx, activity_id, originals)
        current = [run["current"]]
        if self.has_new_sources_in(tx, current, [ref for ref, data in visible.items() if data]):
            return False
        earlier = [
            row[0]
            for row in tx.execute(
                """SELECT 'tool:'||id FROM tool_calls WHERE activity_id=?
                   AND invocation_key!=? AND tool IN ('reader__read','reader__cite')
                   AND status='succeeded'""",
                (activity_id, key),
            )
        ]
        return self.has_new_sources_in(tx, current, earlier)

    @staticmethod
    def has_new_sources_in(tx, sources, previous):
        """比较失败探索前后的实际来源，同一原件的不同回执按已读字符范围核对。"""
        previous = set(previous)
        added = set(sources) - previous
        if not added or any(not ref.startswith("tool:") for ref in added):
            return bool(added)
        refs = sorted(ref for ref in previous | added if ref.startswith("tool:"))
        rows = tx.execute(
            """SELECT ref.value,json_extract(t.result,'$.data.asset_id') AS asset,
                      json_extract(t.result,'$.data.sha256') AS digest,
                      json_extract(t.result,'$.data.start') AS start,
                      json_extract(t.result,'$.data.end') AS end,
                      CASE WHEN json_type(t.result,'$.data.ocr')='object'
                           THEN json_extract(t.result,'$.data.pdf_page.number') END AS scan_page,
                      json_extract(t.result,'$.data.audio.start_ms') AS audio_ms,
                      json_extract(t.result,'$.data.format') AS format
               FROM json_each(?) ref JOIN tool_calls t ON t.id=substr(ref.value,6)
               WHERE t.tool IN ('reader__read','reader__cite') AND t.status='succeeded'
                 AND json_extract(t.result,'$.data.format') IN (?,?) ORDER BY start,end""",
            (json.dumps(refs), PASSAGE_FORMAT, IMAGE_FORMAT),
        )
        observed = {}
        incoming = {}
        for ref, asset, digest, start, end, scan_page, audio_ms, fmt in rows:
            if fmt == IMAGE_FORMAT:
                # 整图没有段落。相同原图的多次观察仍属于同一份材料。
                edition, start, end = ("image", digest), 0, 1
            else:
                edition = (asset, digest, scan_page, audio_ms)
            if ref in previous:
                observed.setdefault(edition, []).append((start, end))
            else:
                incoming[ref] = (edition, start, end)
        if added - incoming.keys():
            return True
        return any(
            _covered_end(start, observed.get(edition, ())) < end
            for edition, start, end in incoming.values()
        )

    def _select(self, tx, activity_id, asset_id, scope):
        row = tx.execute(
            "SELECT f.* " + MATERIALS + "AND f.id=:asset", scope | {"asset": asset_id}
        ).fetchone()
        if row is None:
            raise NotFound("这次活动没有可读的这份资料")
        self.k.memory.select_sources_in(tx, activity_id, [row["source_ref"]])
        return dict(row)

    def workbook(self, activity_id, asset_id, sheet, query, offset):
        with self.k.db.transaction() as tx:
            item = self._select(tx, activity_id, asset_id, self._access(tx, activity_id))
        if (
            item["url"] is not None
            or item["vision"]
            or document_format(item["name"], item["mime"]) != "xlsx"
        ):
            raise ValueError("工作表目录适用于 XLSX 工作簿")
        raw = self.k.assets.read(asset_id, item["conversation_id"])
        return WorkbookDocument(raw).browse(sheet, query, offset)

    def read(
        self,
        activity_id,
        asset_id,
        offset,
        page=None,
        word=None,
        workbook=None,
        *,
        scan=False,
        audio_ms=None,
        image_question=None,
        invocation_key=None,
        model_media=None,
        local_fallback=True,
        transcript=None,
    ):
        with self.k.db.transaction() as tx:
            scope = self._access(tx, activity_id)
            item = self._select(tx, activity_id, asset_id, scope)
            if item["vision"]:
                if (
                    scan
                    or offset not in (None, 0)
                    or any(value is not None for value in (page, word, workbook, audio_ms))
                ):
                    raise ValueError("图片按整张查看，请用 image_question 指定想核对的内容")
                role = (model_media or {}).get("image")
                if not role:
                    raise ValueError("当前视觉模型组没有可接收原图的路由")
                return ImageRead(asset_id, image_question or IMAGE_QUESTION, role)
            if image_question is not None:
                raise ValueError("image_question 只适用于书架上的静态图片")
            audio = not item["url"] and document_format(item["name"], item["mime"]) == "audio"
            if audio:
                if scan or any(value is not None for value in (page, word, workbook)):
                    raise ValueError("录音请用 audio_ms 指定听写时间")
                if audio_ms is None:
                    position = self._audio_position(tx, scope, asset_id)
                    audio_ms = position["audio_ms"]
                    if audio_ms is None:
                        raise ValueError("录音已听写到末尾，可指定 audio_ms 回听")
                    if offset is None:
                        offset = position["offset"]
            elif audio_ms is not None:
                raise ValueError("按时间听写适用于录音附件")
            start = offset
            if (
                not audio
                and not scan
                and offset is None
                and page is None
                and word is None
                and workbook is None
            ):
                start = self._position(tx, scope, asset_id)
        if audio:
            return self._read_audio(
                activity_id,
                item,
                scope,
                audio_ms,
                offset,
                invocation_key,
                (model_media or {}).get("audio"),
                local_fallback,
                transcript,
            )
        if not scan:
            try:
                return self.passage(item, start, page, word, workbook)
            except ScanRequired:
                pass
        if word or workbook or document_format(item["name"], item["mime"]) != "pdf" or item["url"]:
            raise ValueError("按页 OCR 适用于 PDF 附件")
        return self._read_scan(
            activity_id,
            item,
            scope,
            page,
            offset,
            invocation_key,
            (model_media or {}).get("pdf"),
            local_fallback,
            transcript,
        )

    def image_observation(self, activity_id, invocation_key):
        with self.k.db.transaction() as tx:
            call = tx.execute(
                "SELECT * FROM tool_calls WHERE activity_id=? AND invocation_key=? "
                "AND tool='reader__read' AND status='running'",
                (activity_id, invocation_key),
            ).fetchone()
            if not call:
                raise ContextInvalidated("这次看图调用已结束")
            args = json.loads(call["arguments"])
            item = self._select(tx, activity_id, args["asset_id"], self._access(tx, activity_id))
            return self._image_receipt(tx, call, item, args)

    def _image_receipt(self, tx, call, item, args):
        original = self.personal_image_in(tx, item["source_ref"])
        if not original or original["id"] != args["asset_id"]:
            raise NotFound("书架原图已不可用")
        self.k.assets.read(original["id"], "@self")
        row = tx.execute(
            """SELECT m.id,m.role,m.model,m.response FROM model_calls m
               JOIN audit a ON a.entity_id=m.id AND a.event_type='model.started'
               JOIN work w ON w.id=m.work_id AND w.status='succeeded'
               WHERE m.activity_id=? AND m.status='succeeded' AND m.operation='chat'
               AND json_extract(a.data,'$.parent_tool_call_id')=?""",
            (call["activity_id"], call["id"]),
        ).fetchone()
        if not row:
            raise ValueError("没有本次看图已确认的模型回执")
        reply = ModelReply.model_validate_json(row["response"])
        fields = observation_fields(reply, {"observation"})
        if fields is None:
            raise ValueError("视觉模型未返回完整的观察记录")
        observation = fields["observation"].strip()
        if not observation:
            raise ValueError("视觉模型未辨认出可记录的内容")
        if len(observation) > 4000:
            raise ValueError("视觉观察超过 4000 字，请缩小核对范围")
        return {
            "format": IMAGE_FORMAT,
            "asset_id": original["id"],
            "name": original["name"],
            "origin_ref": original["source_ref"],
            "sha256": original["sha256"],
            "question": args.get("image_question") or IMAGE_QUESTION,
            "observation": observation,
            "model_call_id": row["id"],
            "role": row["role"],
            "model": row["model"],
            "served_model": reply.served_model,
        }

    def _read_audio(
        self, activity_id, item, scope, ms, offset, invocation_key, role, local_fallback, transcript
    ):
        asset_id = item["id"]
        if type(ms) is not int or not 0 <= ms < 2**31:
            raise ValueError("录音时间超出范围")
        start_ms = ms // speech.WINDOW_MS * speech.WINDOW_MS
        raw = self.k.assets.read(asset_id, scope["audience"])
        with self.k.db.read() as tx:
            section = speech.section_in(tx, asset_id, start_ms)
        observation = None
        if section is None:
            fmt = speech.container(item["name"], item["mime"])
            if role and transcript is None:
                return MediaRead("audio", asset_id, start_ms, offset, role)
            if transcript is not None:
                observation = speech.model_transcript(raw, fmt, start_ms, *transcript)
            elif local_fallback:
                observation = speech.transcribe(raw, fmt, start_ms)
            else:
                raise ValueError("当前模型无法听取录音，阅读插件的本机听写未启用")
        with self.k.db.transaction() as tx:
            current = self._select(tx, activity_id, asset_id, self._access(tx, activity_id))
            if (current["source_ref"], current["sha256"]) != (item["source_ref"], item["sha256"]):
                raise ContextInvalidated("听写期间录音来源已变化")
            self.k.assets.read(asset_id, current["conversation_id"])
            if invocation_key is not None:
                call = tx.execute(
                    "SELECT id FROM tool_calls WHERE activity_id=? AND invocation_key=? "
                    "AND tool='reader__read' AND status='running'",
                    (activity_id, invocation_key),
                ).fetchone()
                if not call:
                    raise ContextInvalidated("这次听写调用已结束")
            if observation is not None:
                speech.save_in(tx, asset_id, observation)
            section = speech.section_in(tx, asset_id, start_ms)
            if section is None or ms >= section.audio["end_ms"]:
                raise ValueError("指定的时间超出录音范围")
            result = self._excerpt(item, offset, section)
            if invocation_key is not None:
                location = (asset_id, start_ms, result["start"])
                bound = tx.execute(
                    "SELECT asset_id,start_ms,start FROM audio_transcript_reads WHERE call_id=?",
                    (call["id"],),
                ).fetchone()
                if bound and tuple(bound) != location:
                    raise ContextInvalidated("这次听写调用已绑定其他片段")
                if not bound:
                    tx.execute(
                        "INSERT INTO audio_transcript_reads(call_id,asset_id,start_ms,start) "
                        "VALUES(?,?,?,?)",
                        (call["id"], *location),
                    )
            return result

    def _read_scan(
        self,
        activity_id,
        item,
        scope,
        page,
        offset,
        invocation_key,
        role,
        local_fallback,
        transcript,
    ):
        asset_id = item["id"]
        raw = self.k.assets.read(asset_id, scope["audience"])
        count = self.k.assets.pdf.page_count(raw)
        with self.k.db.read() as tx:
            if page is None:
                bookmark = self._ocr_position(tx, scope, asset_id)
                page = bookmark["page"]
                if offset is None:
                    offset = bookmark["offset"]
            if page is None:
                raise ValueError("PDF 已逐页识读完毕，可指定 page 回读原页")
            if not 1 <= page <= count:
                raise ValueError(f"PDF 共 {count} 页，页码超出范围")
            cached = ocr.section_in(tx, asset_id, page, count)
        observation = None
        if cached is None:
            if role and transcript is None:
                return MediaRead("pdf", asset_id, page, offset, role)
            if transcript is not None:
                text, model = transcript
                observation = ("视觉模型 " + model, "", text)
            elif local_fallback:
                observation = ocr.recognize(self.k.assets.pdf.preview(raw, page, pixels=2048))
            else:
                raise ValueError("当前模型无法查看扫描页，阅读插件的本机 OCR 未启用")
        with self.k.db.transaction() as tx:
            # 识别可能跨过撤回、睡眠或工具超时。按当下的活动和原消息重新取件。
            self._select(tx, activity_id, asset_id, self._access(tx, activity_id))
            if invocation_key is not None:
                call = tx.execute(
                    "SELECT t.id,r.asset_id,r.page,r.start FROM tool_calls t "
                    "LEFT JOIN pdf_transcript_reads r ON r.call_id=t.id "
                    "WHERE t.activity_id=? AND t.invocation_key=? "
                    "AND t.tool='reader__read' AND t.status='running'",
                    (activity_id, invocation_key),
                ).fetchone()
                if not call:
                    raise ContextInvalidated("这次阅读调用已结束")
                if call["asset_id"] is not None:
                    if (call["asset_id"], call["page"], call["start"]) != (
                        asset_id,
                        page,
                        offset or 0,
                    ):
                        raise ContextInvalidated("这次阅读调用已经绑定了其他阅读位置")
            if observation is not None:
                ocr.save_in(tx, asset_id, page, observation)
            section = ocr.section_in(tx, asset_id, page, count)
            if section is None:
                raise ContextInvalidated("原页转写已清理")
            result = self._excerpt(item, offset, section)
            if invocation_key is not None and call["asset_id"] is None:
                tx.execute(
                    "INSERT INTO pdf_transcript_reads(call_id,asset_id,page,start) VALUES(?,?,?,?)",
                    (call["id"], asset_id, page, result["start"]),
                )
            return result

    def _material(self, asset_id, audience):
        if asset_id.startswith("web:"):
            with self.k.db.read() as tx:
                return web.material(tx, asset_id, audience)
        return self.k.assets.get(asset_id, audience)

    def _section(self, item, start, page=None, word=None, workbook=None):
        fmt = (
            None if item.get("url") is not None else document_format(item["name"], item.get("mime"))
        )
        if workbook is not None and (page is not None or word is not None or fmt != "xlsx"):
            raise ValueError("工作表和 A1 坐标只适用于 XLSX 工作簿")
        if word is not None and (page is not None or fmt != "docx"):
            raise ValueError("段落和单元格定位只适用于 Word 文档")
        if item.get("url") is not None:
            with self.k.db.read() as tx:
                text, encoding = web.verified_text(tx, item)
        else:
            raw = self.k.assets.read(item["id"], item["conversation_id"])
            if fmt == "pdf":
                return self.k.assets.pdf.section(raw, item["sha256"], start, page)
            if fmt == "docx":
                if page is not None:
                    raise ValueError("Word 文档请按段落或单元格查阅")
                return WordDocument(raw).section(start, word)
            if fmt == "xlsx":
                if page is not None:
                    raise ValueError("XLSX 工作簿请按工作表和单元格查阅")
                return WorkbookDocument(raw).section(start, workbook)
            if fmt == "audio":
                raise ValueError("录音需要有本次听写的回执")
            text, encoding = reading_text(item["name"], raw)
        if page is not None:
            raise ValueError("按页码查阅适用于 PDF 文件")
        return ReadingSection(text, encoding, 0, len(text))

    def passage(self, item, start, page=None, word=None, workbook=None):
        section = self._section(item, start, page, word, workbook)
        return self._excerpt(item, start, section)

    def resume_after(self, item, passage):
        """已读回执的下一个位置，使用 reader__read 接受的坐标。"""
        if passage.get("format") != PASSAGE_FORMAT:
            return None
        offset = passage["next_offset"]
        if audio := passage.get("audio"):
            if offset is not None:
                return {"audio_ms": audio["start_ms"], "offset": offset}
            following = passage["next_audio_ms"]
            return {"audio_ms": following, "offset": 0} if following is not None else None
        if page := passage.get("pdf_page"):
            number = page["number"]
            if "ocr" in passage:
                if offset is not None:
                    return {"ocr": True, "page": number, "offset": offset}
                return {"ocr": True, "page": number + 1} if number < page["count"] else None
            # 文字层的全文位置会越过纯图页。仅用已读页的实际边界确定下一物理页。
            section = self._section(item, passage["start"], page=number)
            if passage["end"] == section.start + len(section.text):
                return {"page": number + 1} if number < page["count"] else None
            return {"page": number, "offset": offset}
        return {"offset": offset} if offset is not None else None

    @staticmethod
    def _excerpt(item, start, section):
        text = section.text
        if start is None:
            start = section.start
        local = start - section.start
        empty = bool(section.ocr or section.audio) and not text and local == 0
        if not text.strip() and not empty:
            raise ValueError("文件没有可阅读的正文")
        if not empty and not 0 <= local < len(text):
            raise ValueError("阅读位置已到末尾或超出正文，可指定较早的 offset 回读")
        stop = min(local + PAGE_CHARS, len(text))
        if stop < len(text):
            split = text.rfind("\n", local + PAGE_CHARS // 2, stop)
            if split >= 0:
                stop = split + 1
        first = text.count("\n", 0, local) + 1
        excerpt = text[local:stop]
        end = section.start + stop
        result = {
            "format": PASSAGE_FORMAT,
            "asset_id": item["id"],
            "name": item["name"],
            "origin_ref": item["source_ref"],
            "sha256": item["sha256"],
            "encoding": section.encoding,
            "start": start,
            "end": end,
            "total_characters": section.total,
            "next_offset": end if end < section.total else None,
            "first_line": first,
            "last_line": first + excerpt.count("\n") - int(excerpt.endswith("\n")),
            "text": excerpt,
        }
        if section.pdf_page:
            result["pdf_page"] = section.pdf_page
        if section.ocr:
            result["ocr"] = section.ocr
            page = section.pdf_page
            result["next_page"] = (
                page["number"] + 1
                if end == section.total and page["number"] < page["count"]
                else None
            )
            if empty:
                result["notice"] = "本页 OCR 没有识别到文字，可查看原页。"
        if section.audio:
            result["audio"] = speech.location(section, local, stop)
            result["next_audio_ms"] = (
                section.audio["end_ms"] if section.audio["more"] and end == section.total else None
            )
            if empty:
                result["notice"] = "这段录音未识别到话语，可回听原声。"
        if section.word_location:
            result["word_location"] = section.word_location
        if section.sheet_location:
            result["sheet_location"] = section.sheet_location
        if item.get("url") is not None:
            result["web_page"] = web.provenance(item)
        return result

    def verify_receipt(self, tx, call, data):
        activity = self.k.activities.get(call["activity_id"])
        args = json.loads(call["arguments"])
        if call["tool"] == "reader__cite":
            if data != self._quote_in(tx, call["activity_id"], **args):
                raise ValueError("引文与已经读取的原段不符")
            return
        item = self._material(args["asset_id"], activity["conversation_id"] or "@self")
        selected = tx.execute(
            "SELECT 1 FROM activity_sources WHERE activity_id=? AND source_id=?",
            (activity["id"], item["source_ref"]),
        ).fetchone()
        if item.get("vision") or data.get("format") == IMAGE_FORMAT:
            if not selected or data != self._image_receipt(tx, call, item, args):
                raise ValueError("看图回执与本次模型对原图的观察不符")
            return
        if (
            (not item.get("url") and document_format(item["name"], item.get("mime")) == "audio")
            or "audio" in data
            or args.get("audio_ms") is not None
        ):
            bound = tx.execute(
                "SELECT start_ms,start FROM audio_transcript_reads WHERE call_id=? AND asset_id=?",
                (call["id"], item["id"]),
            ).fetchone()
            ms = args.get("audio_ms")
            if not selected or not bound or args.get("offset") not in (None, bound["start"]):
                raise ValueError("没有本次听写的录音片段")
            self.k.assets.read(item["id"], item["conversation_id"])
            section = speech.section_in(tx, item["id"], bound["start_ms"])
            if (
                section is None
                or (ms is not None and not bound["start_ms"] <= ms < section.audio["end_ms"])
                or data != self._excerpt(item, bound["start"], section)
            ):
                raise ValueError("阅读回执与录音听写不符")
            return
        binding = tx.execute(
            "SELECT page,start FROM pdf_transcript_reads WHERE call_id=? AND asset_id=?",
            (call["id"], item["id"]),
        ).fetchone()
        if binding or data.get("ocr") or args.get("ocr"):
            if (
                not selected
                or not binding
                or args.get("page") not in (None, binding["page"])
                or args.get("offset") not in (None, binding["start"])
            ):
                raise ValueError("没有本次阅读已识别的原页")
            raw = self.k.assets.read(item["id"], item["conversation_id"])
            count = self.k.assets.pdf.page_count(raw)
            section = ocr.section_in(tx, item["id"], binding["page"], count)
            if section is None or data != self._excerpt(item, binding["start"], section):
                raise ValueError("阅读回执与原页的 OCR 转写不符")
            return
        start = data.get("start")
        page = args.get("page")
        word = args.get("word")
        if word is not None:
            word = {key: value for key, value in word.items() if value is not None}
        workbook = args.get("workbook")
        requested_start = (
            args.get("offset") if any(x is not None for x in (page, word, workbook)) else start
        )
        if (
            not selected
            or type(start) is not int
            or args.get("offset") not in (None, start)
            or data != self.passage(item, requested_start, page, word, workbook)
        ):
            raise ValueError("阅读回执与原活动实际接触的资料或原文位置不符")

    def cite(self, activity_id, source_ref, quote, offset):
        with self.k.db.transaction() as tx:
            self._access(tx, activity_id)
            data = self._quote_in(tx, activity_id, source_ref, quote, offset)
            self.k.memory.select_sources_in(tx, activity_id, [source_ref, data["origin_ref"]])
            return data

    def _quote_in(self, tx, activity_id, source_ref, quote, offset=None):
        row = tx.execute(
            "SELECT t.result,a.conversation_id FROM tool_calls t "
            "JOIN activities a ON a.id=t.activity_id "
            "WHERE t.id=? AND t.activity_id=? AND t.tool='reader__read' AND t.status='succeeded' "
            "AND json_extract(t.result,'$.data.format')=? AND NOT EXISTS "
            "(SELECT 1 FROM memory_suppression WHERE source_id='tool:'||t.id)",
            (source_ref.removeprefix("tool:"), activity_id, PASSAGE_FORMAT),
        ).fetchone()
        if not row or not source_ref.startswith("tool:"):
            raise NotFound("请先在本轮读取需要引用的段落")
        page = json.loads(row["result"])["data"]
        verified = self.original(page, row["conversation_id"] or "@self")
        if not verified.get("reading", {}).get("original_verified"):
            raise ValueError("原文件已失效或无法核对")
        text = verified["text"]
        pos = text.find(quote) if offset is None else offset - page["start"]
        if not quote.strip() or pos < 0 or not text.startswith(quote, pos):
            raise ValueError("这段已读原文中没有完全匹配的引文")
        if offset is None and text.find(quote, pos + 1) != -1:
            raise ValueError("本段中多处出现同样文字，请补充原文件的字符起点 offset")
        start = page["start"] + pos
        first = page["first_line"] + text.count("\n", 0, pos)
        location = {}
        if "audio" in page:
            section = speech.section_in(tx, page["asset_id"], page["audio"]["start_ms"])
            location = {
                "audio": speech.location(section, start, start + len(quote)),
                "next_audio_ms": None,
            }
        return page | {
            "start": start,
            "end": start + len(quote),
            "text": quote,
            "first_line": first,
            "last_line": first + quote.count("\n") - int(quote.endswith("\n")),
            "quoted_from": source_ref,
            "next_offset": None,
            **({"next_page": None} if "ocr" in page else {}),
            **location,
        }

    def image_source(self, source_ref, receipt=None):
        with self.k.db.read() as tx:
            item = self.personal_image_in(tx, source_ref)
            if not item:
                return {"redacted": True} if receipt else {}
            if receipt and (
                receipt["asset_id"] != item["id"] or receipt["sha256"] != item["sha256"]
            ):
                return {"redacted": True}
            try:
                self.k.assets.read(item["id"], "@self")
                verified = True
            except (NotFound, ContextInvalidated):
                verified = False
            return {
                "text": receipt["observation"] if receipt else item["name"],
                "reading": {
                    "name": item["name"],
                    "sha256": item["sha256"],
                    "image": True,
                    "asset_id": item["id"],
                    "original_verified": verified,
                },
            }

    def image_preview(self, source_ref):
        with self.k.db.read():
            source = self._verified_source(source_ref, "image", "原图")
            item = self.k.assets.get(source["reading"]["asset_id"], "@self")
            return item["mime"], self.k.assets.read(item["id"], "@self")

    def original(self, passage, audience):
        if passage.get("format") == IMAGE_FORMAT:
            if audience != "@self":
                return {"redacted": True}
            return self.image_source(passage["origin_ref"], passage)
        metadata = {
            key: passage[key]
            for key in ("name", "start", "end", "first_line", "last_line", "sha256")
        }
        if "web_page" in passage:
            metadata["web_page"] = passage["web_page"]
        if "pdf_page" in passage:
            metadata["pdf_page"] = passage["pdf_page"]
        if "ocr" in passage:
            metadata["ocr"] = passage["ocr"]
        if "audio" in passage:
            metadata["audio"] = passage["audio"]
        if "word_location" in passage:
            metadata["word_location"] = passage["word_location"]
        if "sheet_location" in passage:
            metadata["sheet_location"] = passage["sheet_location"]
        with self.k.db.read() as tx:
            if (
                "web_page" in metadata
                and not tx.execute(
                    "SELECT 1 FROM web_pages WHERE id=? AND audience=? AND body IS NOT NULL",
                    (passage["asset_id"], audience),
                ).fetchone()
            ):
                return {"redacted": True}
            if tx.execute(
                "SELECT 1 FROM memory_suppression WHERE source_id=?", (passage["origin_ref"],)
            ).fetchone():
                return {"redacted": True}
            try:
                item = self._material(passage["asset_id"], audience)
                if (
                    item["source_ref"] != passage["origin_ref"]
                    or item["sha256"] != passage["sha256"]
                    or item["name"] != passage["name"]
                ):
                    raise ValueError("资料版本与回执不符")
                if item.get("url") is not None and web.provenance(item) != passage.get("web_page"):
                    raise ValueError("网页出处与回执不符")
                if "audio" in passage:
                    self.k.assets.read(item["id"], audience)
                    audio = passage["audio"]
                    if not isinstance(audio, dict) or type(audio.get("start_ms")) is not int:
                        raise ValueError("录音回执缺少时间")
                    section = speech.section_in(tx, item["id"], audio["start_ms"])
                    if (
                        section is None
                        or speech.location(section, passage["start"], passage["end"]) != audio
                    ):
                        raise ValueError("保存的录音转写与阅读回执不符")
                elif "ocr" in passage:
                    raw = self.k.assets.read(item["id"], audience)
                    count = self.k.assets.pdf.page_count(raw)
                    pdf_page = passage.get("pdf_page")
                    if not isinstance(pdf_page, dict) or type(pdf_page.get("number")) is not int:
                        raise ValueError("转写缺少物理页码")
                    number = pdf_page["number"]
                    section = ocr.section_in(tx, item["id"], number, count)
                    if section is None or section.ocr != passage["ocr"]:
                        raise ValueError("保存的 OCR 转写与阅读回执不符")
                else:
                    section = self._section(item, passage["start"])
                begin, end = passage["start"] - section.start, passage["end"] - section.start
                excerpt = section.text[begin:end]
                first_line = section.text.count("\n", 0, begin) + 1
                last_line = first_line + excerpt.count("\n") - int(excerpt.endswith("\n"))
                if (
                    section.pdf_page == passage.get("pdf_page")
                    and section.word_location == passage.get("word_location")
                    and section.sheet_location == passage.get("sheet_location")
                    and (
                        0 <= begin < end <= len(section.text)
                        or (
                            (section.ocr or section.audio)
                            and not section.text
                            and begin == end == 0
                        )
                    )
                    and excerpt == passage["text"]
                    and (first_line, last_line) == (passage["first_line"], passage["last_line"])
                ):
                    return {"text": excerpt, "reading": metadata | {"original_verified": True}}
            except (NotFound, ContextInvalidated, ValueError):
                pass
        return {"text": passage["text"], "reading": metadata | {"original_verified": False}}

    def _verified_source(self, source_ref, key, label):
        source = self.k.consolidation.source(source_ref)
        reading = source.get("reading", {})
        if not reading.get(key):
            raise NotFound(f"这份来源没有可查看的{label}")
        if not reading["original_verified"]:
            raise Conflict(f"{label}已无法核对")
        return source

    def pdf_preview(self, source_ref):
        source = self._verified_source(source_ref, "pdf_page", " PDF 原页")
        passage = source["result"]["data"]
        raw = self.k.assets.read(passage["asset_id"], source["audience"])
        image = self.k.assets.pdf.preview(raw, passage["pdf_page"]["number"])
        self._verified_source(source_ref, "pdf_page", " PDF 原页")
        return image

    def audio_clip(self, source_ref):
        source = self._verified_source(source_ref, "audio", "原声片段")
        passage = source["result"]["data"]
        item = self.k.assets.get(passage["asset_id"], source["audience"])
        raw = self.k.assets.read(item["id"], source["audience"])
        try:
            clip = speech.clip(raw, speech.container(item["name"], item["mime"]), passage["audio"])
        except ValueError as exc:
            raise Conflict(str(exc)) from exc
        self._verified_source(source_ref, "audio", "原声片段")
        return clip

    def _document_context(self, source_ref, key, label, document):
        source = self._verified_source(source_ref, key, label)
        passage = source["result"]["data"]
        raw = self.k.assets.read(passage["asset_id"], source["audience"])
        context = document(raw).context(passage["start"], passage["end"])
        self._verified_source(source_ref, key, label)
        return context

    def word_context(self, source_ref):
        return self._document_context(source_ref, "word_location", " Word 原段", WordDocument)

    def workbook_context(self, source_ref):
        return self._document_context(source_ref, "sheet_location", "工作表原格", WorkbookDocument)

    def citations(self, conversation_id: str | list[str], delivery_ids):
        if not delivery_ids:
            return {}
        rows = self.k.db.rows(
            "SELECT t.id,d.id AS delivery_id,t.tool,json_extract(t.result,'$.data.name') AS name,"
            "json_extract(t.result,'$.data.start') AS start,"
            "json_extract(t.result,'$.data.end') AS end, "
            "json_extract(t.result,'$.data.web_page.version') AS version,"
            "json_extract(t.result,'$.data.pdf_page.number') AS page,"
            "json_extract(t.result,'$.data.pdf_page.start') AS page_start,"
            "json_extract(t.result,'$.data.ocr.engine') AS ocr_engine,"
            "json_extract(t.result,'$.data.audio') AS audio,"
            "json_extract(t.result,'$.data.word_location') AS word_location,"
            "json_extract(t.result,'$.data.sheet_location') AS sheet_location "
            "FROM deliveries d JOIN activities a ON a.id=d.activity_id "
            "JOIN tool_calls t ON t.activity_id=a.id "
            "JOIN audit queued ON queued.entity_id=d.id AND queued.event_type='delivery.queued' "
            "WHERE t.tool IN ('reader__read','reader__cite') AND t.status='succeeded' "
            "AND json_extract(t.result,'$.data.format')=? "
            "AND d.conversation_id IN (SELECT value FROM json_each(?)) "
            "AND a.conversation_id=d.conversation_id "
            "AND d.id IN (SELECT value FROM json_each(?)) AND EXISTS (SELECT 1 FROM audit done "
            "WHERE done.entity_id=t.id AND done.event_type IN ('tool.finished','tool.reconciled') "
            "AND json_extract(done.data,'$.status')='succeeded' AND done.seq<queued.seq) "
            "AND NOT EXISTS (SELECT 1 FROM context_invalidations WHERE activity_id=a.id) "
            "AND NOT EXISTS (SELECT 1 FROM memory_suppression WHERE source_id='tool:'||t.id) "
            "ORDER BY t.rowid",
            (
                PASSAGE_FORMAT,
                json.dumps(
                    [conversation_id] if isinstance(conversation_id, str) else conversation_id
                ),
                json.dumps(delivery_ids),
            ),
        )
        by_delivery = {}
        for row in rows:
            by_delivery.setdefault("delivery:" + row["delivery_id"], []).append(
                {
                    "source_ref": "tool:" + row["id"],
                    "name": row["name"],
                    "quoted": row["tool"] == "reader__cite",
                    "start": row["start"],
                    "end": row["end"],
                }
                | ({"version": row["version"]} if row["version"] is not None else {})
                | ({"ocr": row["ocr_engine"]} if row["ocr_engine"] else {})
                | ({"audio": json.loads(row["audio"])} if row["audio"] else {})
                | (
                    {"word_location": json.loads(row["word_location"])}
                    if row["word_location"]
                    else {}
                )
                | (
                    {"sheet_location": json.loads(row["sheet_location"])}
                    if row["sheet_location"]
                    else {}
                )
                | (
                    {"page": row["page"], "page_start": row["page_start"]}
                    if row["page"] is not None
                    else {}
                )
            )
        return by_delivery
