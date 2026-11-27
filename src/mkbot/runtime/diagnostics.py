"""保留网关当时的可见输入，以真实账本解释执行；不重新运行角色。"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from hashlib import sha256

from mkbot.assets.reading_list import HEADER as READING_LIST_HEADER
from mkbot.domain.errors import ContextInvalidated, NotFound, StaleActivityContext
from mkbot.memory.prompt import RECALL_HEADER
from mkbot.models.http_chat import ALLOWED_PARAMETERS
from mkbot.runtime import chat_media
from mkbot.runtime.clock import timestamp
from mkbot.runtime.diagnostic_contracts import DiagnosticSettings
from mkbot.runtime.idle_opportunities import HEADER as IDLE_HEADER
from mkbot.runtime.idle_opportunities import QUESTIONS
from mkbot.storage.database import encode

PARTS = {
    "reading_list": "自己留下的待读原件",
    "system": "角色与能力说明",
    "rules": "运行规则",
    "persona": "人格配置",
    "capabilities": "能力说明",
    "goal": "当前目标",
    "runtime": "当前时间、状态与额度",
    "outreach": "主动联系资料",
    "relationships": "人物关系与边界",
    "targets": "允许联系的对象",
    "plans": "目标与计划",
    "questions": "兴趣与问题",
    "self": "自我近况",
    "memory": "话题记忆",
    "memory_recall": "记忆选入与同源合并",
    "history": "已送达的历史回复",
    "conversation_summary": "早期会话节选与更正",
    "reading": "可用阅读资料",
    "idle_opportunity": "上次空闲安排与书架新线索",
    "conversation": "会话原始记录",
    "images": "图片引用",
    "vision_observation": "视觉模型识读",
    "audio_windows": "来信录音与原声范围",
    "hearing_observation": "听音模型识读",
    "media_observation": "图像与录音识读",
    "model_response": "此前模型的可见返回",
    "tool_result": "工具结果",
    "confirmed_tools": "恢复时保留的工具回执",
    "compacted_tools": "压缩后的工具回执",
    "external_input": "外部调用提供的消息",
    "maintenance": "记忆整理资料",
    "tools": "可调用工具定义",
}
PREFIXES = (
    ("运行状态资料：", "runtime"),
    ("主动联系的目标会话资料：", "outreach"),
    ("当前受众的人物资料：", "relationships"),
    ("outreach_targets（", "targets"),
    ("当前受众可用的目标与进度资料：", "plans"),
    (QUESTIONS, "questions"),
    (IDLE_HEADER, "idle_opportunity"),
    (READING_LIST_HEADER, "reading_list"),
    ("角色自己的近况资料：", "self"),
    ("可用于当前会话的记忆资料", "memory"),
    (RECALL_HEADER, "memory_recall"),
    ("当前受众可用的人物关系与边界资料：", "relationships"),
    ("角色此前已确认送达的回复资料", "history"),
    ("较早会话的历史节选", "conversation_summary"),
    ("当前受众有可查找和继续阅读的文件。", "reading"),
    ("当前受众已提供阅读资料。", "reading"),
    ("当前会话的最近记录：", "conversation"),
    ("本轮提供的图片，顺序如下：", "images"),
    ("本轮录音", "audio_windows"),
)


def visible_message(message):
    return message.model_dump(mode="json", exclude={"reasoning_content"})


def digest(value):
    return sha256(encode(value).encode()).hexdigest()


def without_reasoning(value):
    if isinstance(value, dict):
        return {
            key: without_reasoning(item)
            for key, item in value.items()
            if key != "reasoning_content"
        }
    if isinstance(value, list):
        return [without_reasoning(item) for item in value]
    return value


class Diagnostics:
    def __init__(self, kernel):
        self.k, self.db, self.clock = kernel, kernel.db, kernel.clock

    def settings(self):
        return DiagnosticSettings.model_validate(self.k.config.get("diagnostics")["content"])

    def note_layout(self, activity, messages, *, system_parts=None):
        full_layout = self.settings().enabled
        if not full_layout and activity["kind"] not in ("chat", "idle", "plan_step"):
            return
        entries = []
        maintenance = activity["kind"] == self.k.consolidation.kind
        for index, message in enumerate(messages):
            if not full_layout and not (
                message.role == "user"
                and (
                    activity["kind"] == "chat"
                    and message.content.startswith(chat_media.RECORDS)
                    or activity["kind"] == "idle"
                    and message.content.startswith((IDLE_HEADER, QUESTIONS))
                    or activity["kind"] == "plan_step"
                    and message.content.startswith(READING_LIST_HEADER)
                )
            ):
                continue
            kind = (
                "maintenance"
                if maintenance
                else "system"
                if index == 0
                else "goal"
                if index == 1
                else next(
                    (kind for prefix, kind in PREFIXES if message.content.startswith(prefix)),
                    "external_input",
                )
            )
            entry = {"index": index, "kind": kind, "sha256": digest(visible_message(message))}
            if index == 0 and system_parts:
                entry["spans"] = system_parts
            entries.append(entry)
        with self.db.transaction() as tx:
            tx.execute(
                "INSERT INTO activity_prompt_layout VALUES(?,?,?) ON CONFLICT(activity_id) "
                "DO UPDATE SET layout=excluded.layout,updated_at=excluded.updated_at",
                (activity["id"], encode(entries), timestamp(self.clock.now())),
            )

    def note_message(self, activity_id, index, message, kind):
        with self.db.transaction() as tx:
            self.note_message_in(tx, activity_id, index, message, kind)

    def note_message_in(self, tx, activity_id, index, message, kind):
        if kind != "conversation" and not self.settings().enabled:
            return
        if kind not in PARTS:
            raise ValueError("未知的上下文分段类型")
        row = tx.execute(
            "SELECT layout FROM activity_prompt_layout WHERE activity_id=?", (activity_id,)
        ).fetchone()
        entries = json.loads(row[0]) if row else []
        old = next((item for item in entries if item["index"] == index), {})
        entries = [item for item in entries if item["index"] != index]
        entry = {"index": index, "kind": kind, "sha256": digest(visible_message(message))}
        if kind == "system" and old.get("spans"):
            spans = old["spans"]
            if spans[-1]["kind"] == "capabilities":
                spans[-1]["end"] = len(message.content)
                entry["spans"] = spans
        entries.append(entry)
        tx.execute(
            "INSERT INTO activity_prompt_layout VALUES(?,?,?) ON CONFLICT(activity_id) "
            "DO UPDATE SET layout=excluded.layout,updated_at=excluded.updated_at",
            (activity_id, encode(entries), timestamp(self.clock.now())),
        )

    def _remove_in(self, tx, call_id, status, reason):
        tx.execute(
            "UPDATE model_input_snapshots SET status=?,payload=NULL,provenance=NULL,stored_bytes=0,"
            "removed_at=?,removal_reason=? WHERE call_id=?",
            (status, timestamp(self.clock.now()), reason, call_id),
        )

    def prune_in(self, tx):
        settings = self.settings()
        now = self.clock.now()
        rows = tx.execute(
            "SELECT call_id,captured_at,expires_at,stored_bytes FROM model_input_snapshots "
            "WHERE payload IS NOT NULL ORDER BY captured_at DESC,rowid DESC"
        ).fetchall()
        retained, total = 0, 0
        for row in rows:
            deadline = min(
                datetime.fromisoformat(row["expires_at"]),
                datetime.fromisoformat(row["captured_at"])
                + timedelta(hours=settings.retention_hours),
            )
            tx.execute(
                "UPDATE model_input_snapshots SET expires_at=? WHERE call_id=?",
                (timestamp(deadline), row["call_id"]),
            )
            if deadline <= now:
                self._remove_in(tx, row["call_id"], "expired", "输入快照已达到保留期限")
            elif (
                retained >= settings.max_snapshots
                or total + row["stored_bytes"] > settings.max_total_bytes
            ):
                self._remove_in(tx, row["call_id"], "evicted", "输入快照已按容量限制清理")
            else:
                retained += 1
                total += row["stored_bytes"]
        tx.execute(
            "DELETE FROM activity_prompt_layout WHERE updated_at<? AND NOT EXISTS "
            "(SELECT 1 FROM activities a WHERE a.id=activity_prompt_layout.activity_id AND "
            "a.status='running')",
            (timestamp(now - timedelta(hours=settings.retention_hours)),),
        )
        return {"retained_snapshots": retained, "stored_bytes": total}

    def storage(self):
        with self.db.transaction() as tx:
            totals = self.prune_in(tx)
            counts = {
                r[0]: r[1]
                for r in tx.execute(
                    "SELECT status,count(*) FROM model_input_snapshots GROUP BY status"
                )
            }
            return totals | {"states": counts, "config": self.k.config.get("diagnostics")}

    def _provenance_in(self, tx, activity_id, request):
        memories = []
        roots = {}
        material_refs = set()
        for row in tx.execute(
            "SELECT s.memory_id,s.revision,m.kind,m.confidence,m.use_scope,m.disclosure_scope,"
            "m.valid_until FROM memory_selections s JOIN memories m ON m.id=s.memory_id WHERE "
            "s.activity_id=?",
            (activity_id,),
        ):
            item = dict(row)
            item["use_scope"] = json.loads(item["use_scope"])
            item["disclosure_scope"] = json.loads(item["disclosure_scope"])
            item["source_roles"] = {}
            memories.append(item)
            for source in tx.execute(
                "SELECT s.id,s.kind,s.actor_id,s.independent,s.use_scope,s.disclosure_scope,e.role "
                "FROM memory_evidence e JOIN memory_sources s ON s.id=e.source_id WHERE "
                "e.memory_id=?",
                (row["memory_id"],),
            ):
                details = dict(source)
                item["source_roles"][source["id"]] = details.pop("role")
                roots[source["id"]] = details
                if source["independent"] and source["role"] != "scope":
                    material_refs.add(source["id"])
        for source in tx.execute(
            "SELECT s.id,s.kind,s.actor_id,s.independent,s.use_scope,s.disclosure_scope "
            "FROM activity_sources a JOIN memory_sources s ON s.id=a.source_id WHERE "
            "a.activity_id=?",
            (activity_id,),
        ):
            roots[source["id"]] = dict(source)
            if source["independent"]:
                material_refs.add(source["id"])
        independent = {self.k.memory.independent_key(roots[ref]) for ref in material_refs}
        for source in roots.values():
            del source["actor_id"]
            source["use_scope"] = json.loads(source["use_scope"])
            source["disclosure_scope"] = json.loads(source["disclosure_scope"])
        activities = [
            dict(r)
            for r in tx.execute(
                "SELECT source_activity_id,source_version,historical FROM "
                "activity_context_refs WHERE activity_id=?",
                (activity_id,),
            )
        ]

        def assets(inputs):
            items = []
            for asset_id in sorted({item.asset_id for item in inputs}):
                row = tx.execute(
                    "SELECT id,name,mime,size,sha256 FROM assets WHERE id=?", (asset_id,)
                ).fetchone()
                items.append(dict(row) if row else {"id": asset_id, "metadata_available": False})
            return items

        return {
            "memories": memories,
            "historical_memories": self._historical_memories(tx, activity_id),
            "sources": list(roots.values()),
            "activities": activities,
            "images": assets(image for message in request.messages for image in message.images),
            "audio": assets(clip for message in request.messages for clip in message.audio),
            "source_count": len(roots),
            "independent_source_count": len(independent),
            "scope_source_count": len(roots.keys() - material_refs),
        }

    @staticmethod
    def _historical_memories(tx, activity_id):
        return [
            dict(row)
            for row in tx.execute(
                "SELECT memory_id,revision FROM memory_selection_history WHERE activity_id=? "
                "ORDER BY memory_id,revision",
                (activity_id,),
            )
        ]

    def capture_in(self, tx, call_id, activity_id, request):
        # 与实际尝试落库使用同一事务，再核对一次来源，避免记录和发送已撤销的输入。
        self.k.memory._assert_context(tx, activity_id)
        self.k.scheduler.assert_context(activity_id)
        saved = self.k.config.get("diagnostics")
        settings = DiagnosticSettings.model_validate(saved["content"])
        now = self.clock.now()
        originals = request.model_dump(mode="json")
        layout = tx.execute(
            "SELECT layout FROM activity_prompt_layout WHERE activity_id=?", (activity_id,)
        ).fetchone()
        layout = {r["index"]: r for r in json.loads(layout[0])} if layout else {}
        messages = [visible_message(m) for m in request.messages]
        sections = []
        recall = None
        records = None
        idle_context = question_message = None
        pending_files = []
        for index, (message, raw) in enumerate(zip(request.messages, messages, strict=True)):
            annotation = layout.get(index)
            matched = annotation and annotation["sha256"] == digest(raw)
            kind = (
                annotation["kind"]
                if matched
                else "tool_result"
                if message.role == "tool"
                else "model_response"
                if message.role == "assistant"
                else "system"
                if message.role == "system"
                else "external_input"
            )
            section = {
                "index": index,
                "kind": kind,
                "label": PARTS[kind],
                "role": message.role,
                "characters": len(message.content),
                "utf8_bytes": len(message.content.encode()),
                "message_bytes": len(encode(raw).encode()),
                "images": len(message.images),
                "audio": len(message.audio),
                "tool_calls": len(message.tool_calls),
                "reasoning_omitted": bool(message.reasoning_content),
            }
            if matched and kind == "memory_recall":
                recall = json.loads(message.content.removeprefix(RECALL_HEADER))
            if matched and message.role == "user" and kind == "idle_opportunity":
                idle_context = json.loads(message.content.removeprefix(IDLE_HEADER))
                pending_files = idle_context.get("read_later", [])
            if matched and message.role == "user" and kind == "reading_list":
                pending_files = json.loads(message.content.removeprefix(READING_LIST_HEADER))
            if matched and message.role == "user" and kind == "questions":
                question_message = message.content
            if (
                matched
                and kind == "conversation"
                and message.content.startswith(chat_media.RECORDS)
            ):
                records = json.loads(message.content[len(chat_media.RECORDS) :])
            if matched and annotation.get("spans"):
                section["spans"] = annotation["spans"]
                section["span_unit"] = "unicode_codepoints"
            sections.append(section)
        tools = [t.model_dump(mode="json") for t in request.tools]
        metrics = {
            "messages": len(messages),
            "tools": len(tools),
            "images": sum(len(m.images) for m in request.messages),
            "audio": sum(len(m.audio) for m in request.messages),
            "text_characters": sum(len(m.content) for m in request.messages),
            "text_utf8_bytes": sum(len(m.content.encode()) for m in request.messages),
            "tool_schema_bytes": len(encode(tools).encode()),
            "request_bytes": len(encode(originals).encode()),
            "reasoning_omitted": any(m.reasoning_content for m in request.messages),
            "parameters_omitted": len(set(request.parameters) - ALLOWED_PARAMETERS),
        }
        payload = {
            "representation": "gateway_visible_request",
            "model": request.model,
            "messages": messages,
            "tools": tools,
            "max_output_tokens": request.max_output_tokens,
            "parameters": {
                key: value for key, value in request.parameters.items() if key in ALLOWED_PARAMETERS
            },
            "omissions": {
                "reasoning_content": metrics["reasoning_omitted"],
                "other_parameter_values": metrics["parameters_omitted"],
                "image_bytes": bool(metrics["images"]),
                "audio_bytes": bool(metrics["audio"]),
            },
        }
        if recall is not None:
            metrics["memory_recall"] = recall
        if idle_context is not None:
            questions = (
                json.loads(question_message.removeprefix(QUESTIONS)) if question_message else None
            )
            self.k.idle_opportunities.capture_in(tx, call_id, activity_id, idle_context, questions)
        if pending_files:
            self.k.reading_list.capture_in(tx, call_id, activity_id, pending_files)
        if records is not None:
            activity = tx.execute(
                "SELECT trigger_event_ids FROM activities WHERE id=? AND kind='chat'",
                (activity_id,),
            ).fetchone()
            if activity:
                metrics["assigned_media"] = chat_media.assigned_inputs(
                    records, request.messages, json.loads(activity[0])
                )
        provenance = self._provenance_in(tx, activity_id, request) if settings.enabled else None
        if provenance:
            metrics.update(
                {
                    key: provenance[key]
                    for key in ("source_count", "independent_source_count", "scope_source_count")
                }
            )
            metrics["selected_memories"] = len(provenance["memories"])
        data = encode(payload)
        prov = encode(provenance) if provenance is not None else None
        size = (
            len(data.encode())
            + (len(prov.encode()) if prov else 0)
            + len(encode(sections).encode())
        )
        status = "captured" if settings.enabled else "disabled"
        reason = "" if settings.enabled else "此次调用未启用输入快照"
        if settings.enabled and (
            size > settings.max_snapshot_bytes or size > settings.max_total_bytes
        ):
            status, reason = "oversize", "输入及来源信息超过诊断记录上限，未保留内容"
        if status != "captured":
            data = prov = None
            size = 0
        tx.execute(
            "INSERT INTO "
            "model_input_snapshots(call_id,activity_id,status,payload,sections,provenance,metrics,"
            "request_sha256,stored_bytes,config_revision,captured_at,expires_at,removal_reason) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                call_id,
                activity_id,
                status,
                data,
                encode(sections),
                prov,
                encode(metrics),
                digest(originals),
                size,
                saved["revision"],
                timestamp(now),
                timestamp(now + timedelta(hours=settings.retention_hours)),
                reason,
            ),
        )
        self.prune_in(tx)

    def calls(self, activity_id=None, offset=0, limit=50):
        with self.db.transaction() as tx:
            self.prune_in(tx)
            rows = tx.execute(
                "SELECT "
                "m.id,m.activity_id,m.request_key,m.role,m.provider,m.model,m.attempt,m.status,m.started_at,"
                "m.finished_at,m.error_kind,m.elapsed_ms,m.route_revision,s.status AS "
                "snapshot_status,s.metrics "
                "FROM model_calls m LEFT JOIN model_input_snapshots s ON s.call_id=m.id "
                "WHERE (? IS NULL OR m.activity_id=?) ORDER BY m.rowid DESC LIMIT ? OFFSET ?",
                (activity_id, activity_id, limit + 1, offset),
            ).fetchall()
            return {
                "items": [
                    dict(r)
                    | {
                        "snapshot_status": r["snapshot_status"] or "not_recorded",
                        "metrics": json.loads(r["metrics"]) if r["metrics"] else None,
                    }
                    for r in rows[:limit]
                ],
                "has_more": len(rows) > limit,
                "offset": offset,
            }

    def call_state(self, call_id):
        with self.db.transaction() as tx:
            self.prune_in(tx)
            row = tx.execute(
                "SELECT m.status,m.finished_at,m.usage,"
                "m.response IS NOT NULL AS response_available,"
                "EXISTS(SELECT 1 FROM context_invalidations i WHERE i.activity_id=m.activity_id) "
                "AS context_invalidated,s.status AS snapshot_status,s.removed_at "
                "FROM model_calls m "
                "LEFT JOIN model_input_snapshots s ON s.call_id=m.id WHERE m.id=?",
                (call_id,),
            ).fetchone()
            if not row:
                raise NotFound("模型调用不存在")
            return dict(row) | {
                "snapshot_status": row["snapshot_status"] or "not_recorded",
                "usage": json.loads(row["usage"]) if row["usage"] else None,
                "response_available": bool(row["response_available"]),
                "context_invalidated": bool(row["context_invalidated"]),
            }

    def call(self, call_id):
        with self.db.transaction() as tx:
            self.prune_in(tx)
            call = tx.execute("SELECT * FROM model_calls WHERE id=?", (call_id,)).fetchone()
            if not call:
                raise NotFound("模型调用不存在")
            snapshot = tx.execute(
                "SELECT * FROM model_input_snapshots WHERE call_id=?", (call_id,)
            ).fetchone()
            result = dict(call)
            started = tx.execute(
                "SELECT json_extract(data,'$.stream'),json_extract(data,'$.plugin_offer'),"
                "json_extract(data,'$.activity_config'),json_extract(data,'$.parent_tool_call_id') "
                "FROM audit WHERE entity_id=? "
                "AND event_type='model.started'",
                (call_id,),
            ).fetchone()
            result["stream"] = bool(started and started[0])
            result["activity_config"] = json.loads(started[2]) if started and started[2] else None
            parent = (
                tx.execute(
                    "SELECT id,tool FROM tool_calls WHERE id=? AND activity_id=?",
                    (started[3], call["activity_id"]),
                ).fetchone()
                if started and started[3]
                else None
            )
            result["parent_tool"] = dict(parent) if parent else None
            offer = json.loads(started[1]) if started and started[1] else None
            result["plugins"] = (
                {p["id"]: p for key in ("bindings", "methods") for p in offer.get(key, {}).values()}
                if offer
                else None
            )
            result["context_invalidated"] = bool(
                tx.execute(
                    "SELECT 1 FROM context_invalidations WHERE activity_id=?",
                    (call["activity_id"],),
                ).fetchone()
            )
            result["response_available"] = call["response"] is not None
            for key in ("usage", "prices"):
                result[key] = json.loads(result[key]) if result[key] else None
            reply = json.loads(result.pop("response")) if call["response"] else None
            if result["context_invalidated"]:
                reply = None
            if reply:
                reply.pop("reasoning_content", None)
            result["reply"] = reply
            if not snapshot:
                result["input"] = {
                    "status": "not_recorded",
                    "removal_reason": "该历史调用没有记录输入，不能用当前上下文回填",
                }
            else:
                result["input"] = {
                    key: snapshot[key]
                    for key in (
                        "status",
                        "request_sha256",
                        "config_revision",
                        "captured_at",
                        "expires_at",
                        "removed_at",
                        "removal_reason",
                        "stored_bytes",
                    )
                }
                for key in ("payload", "sections", "provenance", "metrics"):
                    result["input"][key] = json.loads(snapshot[key]) if snapshot[key] else None
            result["reservations"] = [
                dict(r)
                for r in tx.execute(
                    "SELECT scope,metric,reserved,actual,state FROM reservations WHERE id=?",
                    (call_id,),
                )
            ]
            return result

    def tool(self, tool_id):
        with self.db.read() as tx:
            row = tx.execute("SELECT * FROM tool_calls WHERE id=?", (tool_id,)).fetchone()
            if not row:
                raise NotFound("工具调用不存在")
            result = {
                key: row[key]
                for key in (
                    "id",
                    "activity_id",
                    "tool",
                    "status",
                    "effect",
                    "evidence_kind",
                    "work_id",
                    "started_at",
                    "finished_at",
                )
            }
            valid = not tx.execute(
                "SELECT 1 FROM context_invalidations WHERE activity_id=?", (row["activity_id"],)
            ).fetchone()
            for key in ("arguments", "result"):
                raw = row[key]
                result[key] = (
                    without_reasoning(json.loads(raw))
                    if valid and raw and len(raw.encode()) <= 256000
                    else None
                )
            omitted = [
                key
                for key in ("arguments", "result")
                if row[key] and len(row[key].encode()) > 256000
            ]
            result["content_status"] = (
                "redacted" if not valid else "partial" if omitted else "available"
            )
            result["omitted_fields"] = omitted
            result["plugin_binding"] = (
                json.loads(row["plugin_binding"]) if row["plugin_binding"] else None
            )
            result["source_ref"] = (
                "tool:" + tool_id
                if valid and row["evidence_kind"] != "none" and row["status"] == "succeeded"
                else None
            )
            return result

    def checkpoint(self, activity_id):
        activity = self.k.activities.get(activity_id)
        agent = activity["checkpoint"].get("agent", {})
        with self.db.read() as tx:
            invalid = tx.execute(
                "SELECT 1 FROM context_invalidations WHERE activity_id=?", (activity_id,)
            ).fetchone()
        messages = without_reasoning(agent.get("messages", [])) if not invalid else []
        size = len(encode(messages).encode())
        oversized = size > self.settings().max_snapshot_bytes
        if oversized:
            messages = []
        return {
            "representation": "saved_checkpoint",
            "activity_id": activity_id,
            "activity_version": activity["version"],
            "saved_at": activity["updated_at"],
            "available": bool(messages),
            "messages": messages,
            "status": "redacted"
            if invalid
            else "oversize"
            if oversized
            else "available"
            if messages
            else "missing",
            "message_bytes": size,
            "note": "这是原检查点保存的消息。"
            "它没有重新构建上下文，不能作为某次供应商请求的完整输入。",
        }

    def activities(self):
        return self.db.rows(
            "SELECT a.id,a.kind,a.status,a.created_at,a.conversation_id,"
            "CASE WHEN EXISTS(SELECT 1 FROM context_invalidations i WHERE i.activity_id=a.id) "
            "THEN '活动依据已失效' ELSE a.goal END AS goal "
            "FROM activities a ORDER BY a.created_at DESC,a.rowid DESC LIMIT 200"
        )

    def activity(self, activity_id):
        activity = self.k.activities.get(activity_id)
        with self.db.read() as tx:
            state = self.k.lifecycle.state()
            checkpoint = activity.pop("checkpoint")
            agent = checkpoint.get("agent", {})
            work = [
                dict(r)
                for r in tx.execute(
                    "SELECT id,kind,status,started_at,finished_at,detail FROM work WHERE "
                    "activity_id=? ORDER BY rowid",
                    (activity_id,),
                )
            ]
            tools = [
                dict(r)
                for r in tx.execute(
                    "SELECT id,tool,status,effect,evidence_kind,started_at,finished_at,work_id "
                    "FROM tool_calls WHERE activity_id=? ORDER BY rowid",
                    (activity_id,),
                )
            ]
            deliveries = [
                dict(r)
                for r in tx.execute(
                    "SELECT id,status,attempts,sent_at,error,conversation_id FROM deliveries "
                    "WHERE activity_id=? ORDER BY rowid",
                    (activity_id,),
                )
            ]
            jobs = tx.execute(
                "SELECT lane,status,reason FROM scheduler_jobs WHERE activity_id=?", (activity_id,)
            ).fetchone()
            decision = tx.execute(
                "SELECT kind,status,payload FROM activity_decisions WHERE activity_id=?",
                (activity_id,),
            ).fetchone()
            block = tx.execute(
                "SELECT * FROM root_budget_blocks WHERE activity_id=?", (activity_id,)
            ).fetchone()
            reviews = [
                json.loads(row[0])
                for row in tx.execute(
                    "SELECT data FROM audit WHERE event_type='inbox.reviewed' "
                    "AND json_extract(data,'$.activity_id')=? ORDER BY seq",
                    (activity_id,),
                )
            ]
            review = reviews[-1] if reviews else None
            plan = self.k.plans.get(activity_id) if activity["kind"] == "long_term_goal" else None
            children = [
                dict(r)
                for r in tx.execute(
                    "SELECT id,kind,status,CASE WHEN EXISTS(SELECT 1 FROM context_invalidations x "
                    "WHERE x.activity_id=activities.id) THEN '关联活动依据已失效' ELSE goal "
                    "END AS goal,"
                    "due_at FROM activities WHERE parent_id=? "
                    "ORDER BY rowid DESC LIMIT 50",
                    (activity_id,),
                )
            ]
            context = {"status": "valid"}
            try:
                self.k.memory._assert_context(tx, activity_id)
            except StaleActivityContext as exc:
                context = {
                    "status": "changed",
                    "owner_id": exc.owner_id,
                    "reason": str(exc),
                }
            except ContextInvalidated:
                context = {"status": "invalidated", "reason": "引用资料已失效或超出允许范围"}
            stopped = agent.get("stopped_reason")
            pending = [w for w in work if w["status"] in ("running", "unknown")]
            if any(w["status"] == "unknown" for w in pending):
                code, reason = "unknown_result", "存在结果未知的工作，需先核对原调用，不能盲目重放"
            elif pending:
                code, reason = "in_flight", "正在等待已开始的工作返回"
            elif context["status"] == "invalidated":
                code, reason = "context_invalidated", context["reason"]
            elif block and stopped == block["reason"] and activity["status"] == "paused":
                code, reason = "budget_blocked", stopped
            elif agent.get("refresh_pending"):
                code, reason = "refresh_pending", "刷新检查点已保存，等待重建本轮资料"
            elif context["status"] == "changed" and activity["status"] not in (
                "completed",
                "cancelled",
                "failed",
            ):
                code, reason = "refresh_required", context["reason"]
            elif activity["status"] in ("cancelled", "failed"):
                code, reason = activity["status"], "此活动已经结束"
            elif any(d["status"] in ("pending", "sending", "unknown") for d in deliveries):
                code, reason = "delivery_pending", "本轮已有投递记录，实际送达仍以回执为准"
            elif stopped and activity["status"] == "completed" and not agent.get("result"):
                code, reason = "reply_withdrawn", stopped
            elif activity["status"] == "completed":
                code, reason = "completed", "本轮已完成"
                if decision and decision["kind"] == "chat":
                    data = json.loads(decision["payload"])
                    if data.get("overrides"):
                        code, reason = "reviewed", "已逐项保存本批留言的决定和理由"
                    else:
                        code = data.get("decision", "completed")
                        reason = data.get("reason") or reason
                elif review:
                    code = review.get("decision", "completed")
                    reason = review.get("reason") or reason
            elif stopped:
                code, reason = "stopped", "上次停止原因：" + stopped
            elif plan and plan["blockers"]:
                code, reason = "plan_waiting", "；".join(plan["blockers"])
            elif state["paused"]:
                code, reason = "paused", "运行已暂停，等待管理者继续"
            elif state["phase"] == "sleeping":
                code, reason = "sleeping", "角色按作息休息，等待保存的唤醒时间"
            elif activity["due_at"] and activity["due_at"] > timestamp(self.clock.now()):
                code, reason = "scheduled", "尚未到保存的执行时间"
            elif jobs:
                code, reason = jobs["status"], jobs["reason"]
            else:
                code, reason = activity["status"], "记录中没有额外的停止原因"
            refs = {
                "historical_memories": self._historical_memories(tx, activity_id),
                "memories": [
                    dict(r)
                    for r in tx.execute(
                        "SELECT memory_id,revision FROM memory_selections WHERE activity_id=?",
                        (activity_id,),
                    )
                ],
                "sources": [
                    r[0]
                    for r in tx.execute(
                        "SELECT source_id FROM activity_sources WHERE activity_id=?", (activity_id,)
                    )
                ],
                "activities": [
                    dict(r)
                    for r in tx.execute(
                        "SELECT * FROM activity_context_refs WHERE activity_id=?", (activity_id,)
                    )
                ],
            }
            timeline = [
                dict(r) | {"data": without_reasoning(json.loads(r["data"]))}
                for r in tx.execute(
                    "SELECT seq,event_type,entity_id,data,occurred_at FROM audit WHERE entity_id=? "
                    "OR entity_id IN (SELECT id FROM model_calls WHERE activity_id=?) OR "
                    "entity_id IN "
                    "(SELECT id FROM tool_calls WHERE activity_id=?) OR entity_id IN (SELECT "
                    "id FROM deliveries WHERE activity_id=?) "
                    "OR (event_type='inbox.reviewed' AND json_extract(data,'$.activity_id')=?) "
                    "ORDER BY seq DESC LIMIT 100",
                    (activity_id, activity_id, activity_id, activity_id, activity_id),
                )
            ]
            if context["status"] == "invalidated":
                activity["goal"] = "活动依据已失效"
                stopped = None
                review = None
                reviews = []
                decision = None
                for item in work:
                    item["detail"] = ""
                for item in deliveries:
                    item["error"] = ""
                for item in timeline:
                    item["data"] = {"content_hidden": True}
                for item in children:
                    item["goal"] = "关联活动"
                if jobs:
                    jobs = dict(jobs) | {"reason": "活动依据已失效"}
        return {
            "activity": activity,
            "diagnosis": {"code": code, "reason": reason, "based_on": "persisted_state"},
            "context": context,
            "last_stop_reason": stopped,
            "scheduler": dict(jobs) if jobs else None,
            "decision": {
                "kind": decision["kind"],
                "status": decision["status"],
                "data": json.loads(decision["payload"]),
            }
            if decision
            else None,
            "last_budget_block": dict(block) if block else None,
            "work": work,
            "tools": tools,
            "deliveries": deliveries,
            "current_references": refs,
            "model_calls": self.calls(activity_id),
            "timeline": list(reversed(timeline)),
            "checkpoint_summary": {
                "decision": agent.get("decision"),
                "tool_compaction": agent.get("tool_compaction"),
                "context_refreshes": agent.get("context_refreshes", 0),
                "has_pending_result": agent.get("pending") is not None,
                "refresh_pending": agent.get("refresh_pending", False),
            },
            "lifecycle": {"phase": state["phase"], "paused": state["paused"]},
            "inbox_review": review,
            "inbox_reviews": reviews,
            "children": children,
            "is_plan_container": plan is not None,
        }
