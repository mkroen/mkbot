"""把兴趣、未解决的问题、计划和有来源的收获连接起来。"""

from __future__ import annotations

import json
import sqlite3
import unicodedata
from datetime import timedelta
from hashlib import sha256
from uuid import uuid4

from mkbot.assets.model_media import IMAGE_FORMAT
from mkbot.character.curiosity_contracts import CuriositySettings
from mkbot.character.curiosity_revision import (
    original_observations_in,
    perspectives_in,
    previous_in,
    reading_names_in,
    revision_basis_in,
)
from mkbot.domain.errors import AdmissionDenied, Conflict, ContextInvalidated, NotFound
from mkbot.memory.contracts import MemoryProposal
from mkbot.memory.retrieval import match, normalize, terms
from mkbot.memory.service import allows
from mkbot.runtime.clock import timestamp
from mkbot.runtime.lifecycle import audit
from mkbot.runtime.planning import ManualPlan, PlanEdit, PlanOutcome, PlanProposal
from mkbot.storage.database import encode


class Curiosity:
    memory_kinds = {"finding": "fact", "perspective": "opinion", "practice": "experience"}
    learning_kinds = ("fact", "opinion", "inference", "experience")

    def __init__(self, kernel):
        self.k, self.db, self.clock = kernel, kernel.db, kernel.clock

    def settings(self):
        return CuriositySettings.model_validate(self.k.config.get("curiosity")["content"])

    def resource_page(self, audience, purpose, query, offset, *, selected_id=None):
        kinds = ("preference",) if purpose == "interest" else self.learning_kinds
        size = 12
        with self.db.read() as tx:
            rows = self.k.memory.ranked_in(tx, audience, query, subjects=["self"], kinds=kinds)
            end = offset + size
            selected = None
            if selected_id:
                try:
                    record = self.k.memory._row(tx, selected_id, audience=audience)
                except NotFound:
                    record = None
                if (
                    record
                    and record["kind"] in kinds
                    and "self" in record["subjects"]
                    and record["tier"] in ("recent", "long")
                    and self.k.memory._usable(record, audience)
                ):
                    selected = self.k.memory.context_item(record)
            return {
                "items": [self.k.memory.context_item(row) for row in rows[offset:end]],
                "selected": selected,
                "total": len(rows),
                "offset": offset,
                "previous_offset": max(0, offset - size) if offset else None,
                "next_offset": end if end < len(rows) else None,
            }

    @staticmethod
    def _row(tx, question_id):
        row = tx.execute(
            "SELECT * FROM curiosity_questions WHERE plan_id=?", (question_id,)
        ).fetchone()
        if not row:
            raise NotFound("探索问题不存在")
        return dict(row)

    @staticmethod
    def _fingerprint(request):
        data = request.model_dump(mode="json")
        for optional in ("revises_perspective", "initial_perspective"):
            if data.get(optional) is None:
                data.pop(optional, None)
        return sha256(encode(data).encode()).hexdigest()

    def _key(self, request, activity_id, key):
        raw = (
            activity_id + ":" + key
            if activity_id and key
            else "operator:" + getattr(request, "request_id", "")
        )
        if raw == "operator:" or len(raw) > 300:
            raise ValueError("登记问题需要稳定的调用编号")
        return "curiosity:" + sha256(raw.encode()).hexdigest()

    def _basis_in(self, tx, request, audience, activity_id):
        selected = (
            {(r["id"], r["revision"]) for r in self.k.memory.references(activity_id)}
            if activity_id
            else set()
        )
        if request.interest:
            memory = self.k.memory._row(tx, request.interest.id)
            if (
                memory["revision"] != request.interest.revision
                or memory["kind"] != "preference"
                or "self" not in memory["subjects"]
                or not self.k.memory._usable(memory, audience)
            ):
                raise Conflict("兴趣需要当前受众可用的自身偏好记录")
            if activity_id and (memory["id"], memory["revision"]) not in selected:
                raise Conflict("请先读取实际的兴趣记录")
        persona = self.k.config.for_activity(activity_id, "persona")
        if request.persona_interest and request.persona_interest not in persona["content"].get(
            "interests", []
        ):
            raise Conflict("初始兴趣应来自当前人格配置")
        for ref in request.source_refs:
            if ref.startswith("memory:"):
                memory = self.k.memory._row(tx, ref[7:])
                if not self.k.memory._usable(memory, audience):
                    raise Conflict("问题来源不属于当前受众")
                if activity_id and (memory["id"], memory["revision"]) not in selected:
                    raise Conflict("请先读取问题的来源记录")
            else:
                source = self.k.memory._source(tx, ref)
                if not allows(source["use_scope"], audience) or (
                    audience != "@self" and not allows(source["disclosure_scope"], audience)
                ):
                    raise Conflict("问题来源不允许用于当前会话")
                if activity_id and ref not in self.k.memory.source_references(activity_id):
                    raise Conflict("只能引用本轮实际读取的原始来源")
        kind = (
            "interest"
            if request.interest
            else "persona"
            if request.persona_interest
            else "observation"
            if request.source_refs
            else "spontaneous"
            if activity_id
            else "operator"
        )
        return kind, persona["revision"] if request.persona_interest else None

    def _attach_basis_in(self, tx, plan_id, request):
        if request.interest:
            tx.execute(
                "INSERT OR IGNORE INTO memory_selections(activity_id,memory_id,revision) VA"
                "LUES(?,?,?)",
                (plan_id, request.interest.id, request.interest.revision),
            )
        for ref in request.source_refs:
            if ref.startswith("memory:"):
                memory = self.k.memory._row(tx, ref[7:])
                tx.execute(
                    "INSERT OR IGNORE INTO memory_selections(activity_id,memory_id,revision"
                    ") VALUES(?,?,?)",
                    (plan_id, memory["id"], memory["revision"]),
                )
            else:
                tx.execute("INSERT OR IGNORE INTO activity_sources VALUES(?,?)", (plan_id, ref))
        self.k.memory._inherit_activity_scope_in(tx, plan_id, plan_id)

    def open(self, request, *, activity_id=None, key=None):
        if activity_id:
            self.k.assert_context(activity_id)
            if not self.settings().enabled:
                raise AdmissionDenied("自主问题功能已关闭")
        audience = (
            self.k.activities.get(activity_id)["conversation_id"]
            if activity_id
            else request.conversation_id
        )
        request_key, fingerprint = self._key(request, activity_id, key), self._fingerprint(request)
        question_key = sha256(
            encode(
                [
                    audience,
                    " ".join(unicodedata.normalize("NFKC", request.question).casefold().split()),
                ]
            ).encode()
        ).hexdigest()
        with self.db.transaction() as tx:
            if activity_id:
                self.k.lifecycle.check_admission(tx, activity_id)
            existing = tx.execute(
                "SELECT * FROM curiosity_open_keys WHERE request_key=?", (request_key,)
            ).fetchone()
            if existing:
                if existing["fingerprint"] != fingerprint:
                    raise Conflict("同一登记编号不能改写问题")
                self._select_in(tx, existing["question_id"], activity_id) if activity_id else None
                return self.get(existing["question_id"])
            duplicate = tx.execute(
                "SELECT q.plan_id FROM curiosity_questions q JOIN activities a ON a.id=q.plan_id "
                "WHERE q.question_key=? AND a.status NOT IN ('cancelled','failed') "
                "AND NOT EXISTS (SELECT 1 FROM context_invalidations x WHERE x.activity_id=a.id) "
                "ORDER BY q.rowid DESC LIMIT 1",
                (question_key,),
            ).fetchone()
            if duplicate:
                self.k.memory._assert_context(tx, duplicate[0])
                tx.execute(
                    "INSERT INTO curiosity_open_keys VALUES(?,?,?)",
                    (request_key, fingerprint, duplicate[0]),
                )
                if activity_id:
                    self._select_in(tx, duplicate[0], activity_id)
                return self.get(duplicate[0]) | {"duplicate": True}

        def attach(tx, plan_id):
            settings, now = self.settings(), timestamp(self.clock.now())
            if (
                tx.execute(
                    "SELECT count(*) FROM curiosity_questions q JOIN activities a ON a.id=q"
                    ".plan_id "
                    "WHERE a.status NOT IN ('completed','cancelled','failed')"
                ).fetchone()[0]
                >= settings.max_open_questions
            ):
                raise AdmissionDenied("未结束的问题已到上限，请先继续或放下已有问题")
            if (
                tx.execute(
                    "SELECT count(*) FROM curiosity_questions WHERE created_at>?",
                    (timestamp(self.clock.now() - timedelta(days=1)),),
                ).fetchone()[0]
                >= settings.max_new_daily
            ):
                raise AdmissionDenied("24 小时新增问题已到上限")
            if tx.execute(
                "SELECT 1 FROM curiosity_questions q JOIN activities a ON a.id=q.plan_id "
                "WHERE question_key=? AND a.status NOT IN ('cancelled','failed') AND NOT EXISTS "
                "(SELECT 1 FROM context_invalidations x WHERE x.activity_id=a.id)",
                (question_key,),
            ).fetchone():
                raise Conflict("已有相同问题，请刷新后继续原问题")
            kind, persona_revision = self._basis_in(tx, request, audience or "@self", activity_id)
            parent = (
                tx.execute(
                    "SELECT r.plan_id FROM plan_runs r JOIN curiosity_questions q ON q.plan"
                    "_id=r.plan_id "
                    "WHERE r.activity_id=?",
                    (activity_id,),
                ).fetchone()
                if activity_id
                else None
            )
            tx.execute(
                "INSERT INTO curiosity_questions(plan_id,question_key,reason,interest_id,in"
                "terest_revision,basis_kind,"
                "basis_refs,persona_interest,persona_revision,parent_question_id,created_at"
                ",updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    plan_id,
                    question_key,
                    request.reason,
                    request.interest.id if request.interest else None,
                    request.interest.revision if request.interest else None,
                    kind,
                    encode(request.source_refs),
                    request.persona_interest,
                    persona_revision,
                    parent[0] if parent else None,
                    now,
                    now,
                ),
            )
            tx.execute(
                "INSERT INTO curiosity_open_keys VALUES(?,?,?)", (request_key, fingerprint, plan_id)
            )
            self._attach_basis_in(tx, plan_id, request)
            if initial := getattr(request, "initial_perspective", None):
                refs = original_observations_in(self.k.memory, tx, activity_id, request.source_refs)
                if not refs:
                    raise Conflict("随问题保存初步判断需要引用本轮阅读原始资料的回执")
                memory_id = self.k.memory._propose(
                    tx,
                    MemoryProposal(
                        kind="opinion",
                        subjects=["self"],
                        content=initial,
                        tier="long",
                        source_refs=refs,
                    ),
                    activity_id=activity_id,
                    pending=True,
                )
                tx.execute(
                    """INSERT INTO curiosity_updates(id,question_id,activity_id,request_key,
                       fingerprint,
                       question_revision,kind,memory_id,memory_revision,resolves,status,origin,created_at)
                       VALUES(?,?,?,?,?,1,'perspective',?,1,0,'pending','character',?)""",
                    (str(uuid4()), plan_id, activity_id, request_key, fingerprint, memory_id, now),
                )
            audit(
                tx,
                "curiosity.opened",
                plan_id,
                {"basis_kind": kind, "parent_question": parent[0] if parent else None},
                now,
            )

        fields = dict(
            goal=request.question,
            next_step=request.next_step,
            due_at=request.due_at,
            priority=self.settings().default_priority,
            acceptance_criteria="记录有来源的发现、观点或实践；未解决时明确暂停。",
        )
        plan_request = (
            PlanProposal(**fields)
            if activity_id
            else ManualPlan(**fields, conversation_id=audience)
        )
        try:
            plan = self.k.plans.create(
                plan_request, activity_id=activity_id, key=request_key, on_create=attach
            )
        except sqlite3.IntegrityError as exc:
            raise Conflict("问题登记已变化，请用原请求编号重新读取") from exc
        return self.get(plan["id"])

    def _memory_view(self, tx, memory_id, revision, audience, *, historical=False):
        if not memory_id:
            return None
        memory = self.k.memory._row(tx, memory_id, audience=audience)
        valid = memory["revision"] == revision and self.k.memory._usable(memory, audience)
        historical = (
            historical
            and memory["status"] == "superseded"
            and memory["revision"] == revision + 1
            and self.k.memory.visible_at_present(memory, audience)
        )
        return {
            "id": memory_id,
            "revision": revision,
            "valid": valid,
            "historical": historical,
            "current_revision": memory["revision"],
            "content": memory["content"]
            if valid or historical
            else "等待本轮完成后确认"
            if memory["status"] == "pending"
            else "记录已变化或失效，请核对",
            "kind": memory["kind"],
            "confidence": memory["confidence"],
            "source_refs": memory["source_refs"] if valid else [],
            "evidence_refs": memory["evidence_refs"] if valid or historical else [],
            "scope_refs": memory["scope_refs"] if valid else [],
            "valid_until": memory["valid_until"],
        }

    def get(self, question_id):
        with self.db.read() as tx:
            row = self._row(tx, question_id)
            plan = self.k.plans.get(question_id)
            audience = plan["conversation_id"] or "@self"
            valid = True
            try:
                self.k.memory._assert_context(tx, question_id)
            except ContextInvalidated:
                valid = False
            resolution = self._memory_view(
                tx, row["resolution_memory_id"], row["resolution_memory_revision"], audience
            )
            pending = tx.execute(
                "SELECT 1 FROM curiosity_updates WHERE question_id=? AND status='pending'",
                (question_id,),
            ).fetchone()
            state = (
                "invalidated"
                if not valid
                else "needs_review"
                if resolution and not resolution["valid"]
                else "resolved"
                if resolution
                else "dropped"
                if plan["status"] in ("cancelled", "failed")
                else "pending_record"
                if pending
                else "awaiting_record"
                if plan["status"] == "completed"
                else "paused"
                if plan["status"] == "paused"
                else "scheduled"
                if plan["due_at"]
                else "open"
            )
            updates = []
            for update in tx.execute(
                """SELECT u.*,p.memory_id AS revises_memory_id,
                          p.memory_revision AS revises_revision,r.observation_refs,
                          (SELECT CASE WHEN n.memory_id IS NULL THEN 'withdrawn' ELSE 'revised' END
                           FROM curiosity_revisions h JOIN curiosity_updates n ON n.id=h.update_id
                           WHERE h.previous_update_id=u.id AND n.status='applied') AS change
                   FROM curiosity_updates u LEFT JOIN curiosity_revisions r ON r.update_id=u.id
                   LEFT JOIN curiosity_updates p ON p.id=r.previous_update_id
                   WHERE u.question_id=? ORDER BY u.rowid DESC LIMIT 30""",
                (question_id,),
            ):
                item = dict(update)
                item["observation_refs"] = (
                    json.loads(item["observation_refs"] or "[]")
                    if valid and item["status"] == "applied"
                    else []
                )
                if item["revises_memory_id"] and valid and item["status"] == "applied":
                    item["previous_perspective"] = self._memory_view(
                        tx,
                        item["revises_memory_id"],
                        item["revises_revision"],
                        audience,
                        historical=True,
                    )
                    if item["previous_perspective"]["historical"]:
                        item["source_names"] = reading_names_in(
                            tx,
                            [
                                *item["previous_perspective"]["evidence_refs"],
                                *item["observation_refs"],
                            ],
                        )
                item["memory"] = self._memory_view(
                    tx,
                    item["memory_id"],
                    item["memory_revision"],
                    audience,
                    historical=bool(valid and item["change"]),
                )
                updates.append(item)
            return row | {
                "id": question_id,
                "question": plan["goal"],
                "state": state,
                "audience": audience,
                "basis_refs": json.loads(row["basis_refs"]),
                "interest": self._memory_view(
                    tx, row["interest_id"], row["interest_revision"], audience
                )
                if valid
                else None,
                "plan": plan,
                "resolution": resolution,
                "updates": updates,
                "children": [
                    dict(r)
                    for r in tx.execute(
                        "SELECT q.plan_id AS id,a.goal AS question,a.status FROM curiosity_"
                        "questions q JOIN "
                        "activities a ON a.id=q.plan_id WHERE q.parent_question_id=? ORDER "
                        "BY q.rowid",
                        (question_id,),
                    )
                ],
            }

    def list(self, audience=None):
        return [
            self.get(r["plan_id"])
            for r in self.db.rows(
                "SELECT q.plan_id FROM curiosity_questions q JOIN activities a ON a.id=q.plan_id "
                "WHERE (? IS NULL OR coalesce(a.conversation_id,'@self')=?) "
                "ORDER BY a.status IN ('completed','cancelled','failed'),q.updated_at DESC,"
                "q.rowid DESC LIMIT 100",
                (audience, audience),
            )
        ]

    def _select_in(self, tx, question_id, activity_id):
        question = self._row(tx, question_id)
        source = tx.execute(
            "SELECT version,conversation_id FROM activities WHERE id=?", (question_id,)
        ).fetchone()
        target = tx.execute(
            "SELECT conversation_id,parent_id FROM activities WHERE id=?", (activity_id,)
        ).fetchone()
        if source["conversation_id"] != target["conversation_id"]:
            raise Conflict("问题不属于当前会话范围")
        if target["parent_id"] != question_id:
            self.k.memory.select_activity_in(tx, question_id, activity_id, source["version"])
        else:
            self.k.memory._inherit_activity_scope_in(tx, question_id, activity_id)
        if question["resolution_memory_id"]:
            memory = self.k.memory._row(tx, question["resolution_memory_id"])
            if memory["revision"] == question[
                "resolution_memory_revision"
            ] and self.k.memory._usable(memory, source["conversation_id"] or "@self"):
                tx.execute(
                    "INSERT OR IGNORE INTO memory_selections(activity_id,memory_id,revision"
                    ") VALUES(?,?,?)",
                    (activity_id, memory["id"], memory["revision"]),
                )
        tx.execute(
            "INSERT INTO curiosity_selections VALUES(?,?,?,0) ON CONFLICT(activity_id,question_id) "
            "DO UPDATE SET revision=excluded.revision,historical=0",
            (activity_id, question_id, question["revision"]),
        )

    @staticmethod
    def _reading_location(passage, ref):
        reading = {
            "source_ref": ref,
            "asset_id": passage["asset_id"],
            "name": passage["name"][:100],
        }
        if passage["format"] == IMAGE_FORMAT:
            return reading | {"reading_format": "image"}
        reading.update(start=passage["start"], end=passage["end"])
        if passage.get("audio"):
            reading["audio_ms"] = passage["audio"]["start_ms"]
        return reading

    @classmethod
    def _previous_readings(cls, refs, passages):
        """给原问题的执行轮次提供可回读的位置和节选，沿用提问时的来源依赖。"""
        readings = []
        for ref in refs:
            if not (passage := passages.get(ref)):
                continue
            reading = cls._reading_location(passage, ref)
            if passage["format"] == IMAGE_FORMAT:
                reading["observation"] = passage["observation"][:200]
            else:
                reading["excerpt"] = passage["text"][:200]
            if passage.get("pdf_page"):
                reading["page"] = passage["pdf_page"]["number"]
            readings.append(reading)
            if len(readings) == 2:
                break
        return readings

    def context(self, activity_id, *, preferred=()):
        settings = self.settings()
        if not settings.enabled or not settings.context_questions:
            return None
        activity = self.k.activities.get(activity_id)
        selected = []
        show_additions = (
            activity["conversation_id"] is None
            and activity["origin"] == "autonomous"
            and activity["kind"] in ("idle", "plan_step")
        )
        remaining = max(0, settings.context_chars - 500)
        with self.db.transaction() as tx:
            self.k.lifecycle.check_admission(tx, activity_id)
            items = self.list(activity["conversation_id"] or "@self")
            if not items:
                return None
            items.sort(key=lambda x: (x["id"] != activity["parent_id"], x["id"] not in preferred))
            references = {
                item["id"]: list(
                    dict.fromkeys(
                        [*item["basis_refs"], *(item["interest"] or {}).get("evidence_refs", [])]
                    )
                )
                for item in items
            }
            passages = self.k.reading.referenced_passages_in(
                tx,
                activity_id,
                {ref for refs in references.values() for ref in refs if ref.startswith("tool:")},
            )
            for item in items:
                refs = references[item["id"]]
                if item["state"] == "invalidated" or any(
                    ref in passages and passages[ref] is None for ref in item["basis_refs"]
                ):
                    continue
                view = {
                    key: item[key]
                    for key in (
                        "id",
                        "revision",
                        "state",
                        "basis_kind",
                        "persona_interest",
                        "parent_question_id",
                    )
                }
                view.update(
                    question=item["question"][:500],
                    reason=item["reason"][:300],
                    plan_version=item["plan"]["version"],
                    next_step=item["plan"]["next_step"][:500],
                    due_at=item["plan"]["due_at"],
                    progress=item["plan"]["progress"][:600],
                    resolution=None,
                )
                if resolution := item["resolution"]:
                    view["resolution"] = {
                        key: value
                        for key, value in resolution.items()
                        if key not in ("evidence_refs", "scope_refs")
                    } | {
                        "content": resolution["content"][:700],
                        "source_refs": resolution["evidence_refs"],
                    }
                size = len(encode(view))
                if len(selected) >= settings.context_questions or size > remaining:
                    continue
                try:
                    self._select_in(tx, item["id"], activity_id)
                    if item["id"] == activity["parent_id"]:
                        for prior in perspectives_in(tx, item["id"]):
                            prior_memory = self.k.memory._row(
                                tx, prior["memory_id"], audience=item["audience"]
                            )
                            if not self.k.memory._usable(prior_memory, item["audience"]):
                                continue
                            perspective = {
                                "id": prior_memory["id"],
                                "revision": prior_memory["revision"],
                                "statement": prior_memory["content"][:650],
                                "source_refs": prior_memory["evidence_refs"][:8],
                            }
                            new_size = len(encode(view | {"previous_perspective": perspective}))
                            if new_size <= remaining:
                                self.k.memory._select_refs_in(
                                    tx,
                                    activity_id,
                                    [
                                        {
                                            "id": prior_memory["id"],
                                            "revision": prior_memory["revision"],
                                        }
                                    ],
                                )
                                self.k.memory.select_sources_in(
                                    tx, activity_id, perspective["source_refs"]
                                )
                                view["previous_perspective"] = perspective
                                size = new_size
                            break
                        for reading in self._previous_readings(refs, passages):
                            previous = [*view.get("previous_readings", []), reading]
                            new_size = len(encode(view | {"previous_readings": previous}))
                            if new_size <= remaining:
                                self.k.memory.select_sources_in(
                                    tx, activity_id, [reading["source_ref"]]
                                )
                                view["previous_readings"] = previous
                                size = new_size
                    if (
                        show_additions
                        and item["state"] in ("open", "scheduled", "paused")
                        and (activity["kind"] == "idle" or item["id"] == activity["parent_id"])
                        and any(passages.get(ref) for ref in refs)
                    ):
                        for row in self.k.reading.additions_in(
                            tx,
                            activity_id,
                            item["id"],
                            since=item["created_at"],
                            event_type="curiosity.opened",
                            event_owner=item["id"],
                        ):
                            entries = [
                                *view.get("new_files_since_question", []),
                                {"asset_id": row["id"], "name": row["name"][:100]},
                            ]
                            new_size = len(encode(view | {"new_files_since_question": entries}))
                            if new_size > remaining:
                                break
                            self.k.memory.select_sources_in(tx, activity_id, [row["source_ref"]])
                            view["new_files_since_question"] = entries
                            size = new_size
                        if "new_files_since_question" in view:
                            show_additions = False
                except ContextInvalidated:
                    continue
                remaining -= size
                selected.append(view)
        reading_hint = ""
        if any(item.get("previous_perspective") for item in selected):
            reading_hint = (
                "previous_perspective 是我在这个问题上的阶段性判断。若本轮新读的另一份原始资料"
                "推翻旧判断，在 curiosity__record 的 revises_perspective 填旧 id 和 revision，"
                "并引用新资料的阅读回执。只能撤回、尚无新答案时选 unresolved。"
            )
        if any(item.get("previous_readings") for item in selected):
            reading_hint += (
                "已有段落与看图观察可用其 source_ref 引用。比较材料时，在收获中保留各自出处。"
            )
        if any(item.get("new_files_since_question") for item in selected):
            reading_hint += "新入架文件只提供名称，核对内容可用 reader__read。"
        return {
            "items": selected,
            "has_more": len(selected) < len(items),
            "instruction": "问题表示想了解的方向，不表示已掌握。用已有问题继续，避免重复建"
            "同名问题。"
            "计划执行时用 curiosity__record 区分发现、观点、实践和未解决；只有来源支持的记"
            "录才是收获。"
            "学习结果的来源和语义正确性需要分别判断，不因完成计划就宣称事实已被证明。"
            + reading_hint,
        }

    def _question_matches_in(self, tx, activity_id, query):
        words = terms(query)

        def relevance(text):
            if not words:
                return float(query in normalize(text))
            return match(text, query, words)["relevance"]

        rows = tx.execute(
            """SELECT q.plan_id AS id,q.revision,q.reason,q.persona_interest,q.basis_refs,
                      a.goal AS question,a.version AS plan_version,p.progress,p.next_step,
                      CASE WHEN a.status='paused' THEN 'paused' WHEN a.due_at IS NOT NULL
                           THEN 'scheduled' ELSE 'open' END AS state
               FROM curiosity_questions q JOIN activities a ON a.id=q.plan_id
               JOIN activity_plans p ON p.activity_id=a.id
               WHERE coalesce(a.conversation_id,'@self')=? AND q.resolution_memory_id IS NULL
               AND a.status NOT IN ('completed','cancelled','failed')
               AND NOT EXISTS (SELECT 1 FROM curiosity_updates u WHERE u.question_id=q.plan_id
                               AND u.status='pending')
               ORDER BY q.updated_at DESC,q.rowid DESC""",
            (self.k.memory._audience(tx, activity_id),),
        )
        questions = []
        for row in rows:
            try:
                self.k.memory._assert_context(tx, row["id"])
            except ContextInvalidated:
                continue
            questions.append((row, json.loads(row["basis_refs"])))
        passages = self.k.reading.referenced_passages_in(
            tx,
            activity_id,
            {ref for _, refs in questions for ref in refs if ref.startswith("tool:")},
        )
        fields = ("question", "reason", "next_step", "progress", "persona_interest")
        ranked = []
        for row, refs in questions:
            # 旧轮次看不到后来才收到的附件，问题标题本身也可能含有原文。
            cited = [(ref, passages[ref]) for ref in refs if ref in passages]
            if any(passage is None for _, passage in cited):
                continue
            score = relevance("\n".join(row[field] for field in fields))
            reading = None
            if cited:
                readings = [
                    (relevance(p["name"] + "\n" + (p.get("observation") or p["text"])), ref, p)
                    for ref, p in cited
                ]
                weight, ref, passage = max(readings, key=lambda item: item[0])
                score = max(score, weight)
                reading = self._reading_location(passage, ref)
            if score:
                ranked.append((score, row, reading))
        return sorted(ranked, key=lambda item: item[0], reverse=True)

    def recall(self, activity_id, query):
        """用新线索找回同一受众尚未解决的问题，阅读位置取自提问时引用的原段。"""
        query = normalize(query)
        if not query:
            raise ValueError("请给出想查找的线索")
        settings = self.settings()
        if not settings.enabled:
            raise AdmissionDenied("自主问题功能已关闭")
        result = {"items": [], "has_more": False}
        with self.db.transaction() as tx:
            self.k.lifecycle.check_admission(tx, activity_id)
            self.k.assert_context_in(tx, activity_id)
            if not settings.context_questions:
                return result
            ranked = self._question_matches_in(tx, activity_id, query)
            remaining = settings.context_chars - len(encode(result))
            for _, row, reading in ranked:
                if len(result["items"]) >= settings.context_questions:
                    break
                view = {key: row[key] for key in ("id", "revision", "plan_version", "state")}
                view["question"] = row["question"][:400]
                if reading:
                    view["reading"] = reading
                while view["question"] and len(encode(view)) + 1 > remaining:
                    view["question"] = view["question"][: len(view["question"]) // 2]
                if not view["question"]:
                    continue
                self._select_in(tx, row["id"], activity_id)
                result["items"].append(view)
                remaining -= len(encode(view)) + 1
            result["has_more"] = len(result["items"]) < len(ranked)
        return result

    def _edit_request(self, plan, **changes):
        fields = {
            key: plan[key]
            for key in (
                "goal",
                "next_step",
                "progress",
                "due_at",
                "deadline_at",
                "priority",
                "acceptance_criteria",
                "completion_mode",
                "depends_on",
            )
        }
        return PlanEdit(
            **(fields | {"expected_version": plan["version"], "status": plan["status"]} | changes)
        )

    def _conditions(self, tx, activity_id):
        refs = set(self.k.memory.source_references(activity_id))
        for selected in self.k.memory.references(activity_id):
            refs.update(self.k.memory._row(tx, selected["id"])["source_refs"])
        actual = []
        for ref in refs:
            try:
                if self.k.memory._source(tx, ref)["independent"]:
                    actual.append(ref)
            except (Conflict, NotFound):
                continue
        return {
            "sources": sorted(actual),
            "model_revision": self.k.config.for_activity(activity_id, "models")["revision"],
            "capabilities": [[p["id"], p["version"], p["tools"]] for p in self.k.plugins.catalog()],
        }

    def pursue(self, activity_id, request, *, on_schedule=None, requested_at=None):
        self.k.assert_context(activity_id)
        if not self.settings().enabled:
            raise AdmissionDenied("自主问题功能已关闭")
        item = self.get(request.question_id)
        if (
            item["revision"] != request.expected_revision
            or item["plan"]["version"] != request.expected_plan_version
        ):
            raise Conflict("问题或计划版本已变化")
        if item["state"] not in ("open", "paused", "scheduled"):
            raise Conflict("此问题需要核对或已经结束，不能重新开启原执行")
        self.k.plans._validate_due(request.due_at, model=True, now=requested_at)
        if not request.next_step.strip():
            raise ValueError("请给出具体下一步")

        def attach(tx, plan_id):
            if not tx.execute(
                "SELECT 1 FROM curiosity_selections WHERE activity_id=? AND question_id=? A"
                "ND revision=? "
                "AND historical=0",
                (activity_id, plan_id, request.expected_revision),
            ).fetchone():
                raise Conflict("只能安排本轮已读取的问题")
            previous = tx.execute(
                "SELECT attempt_step,conditions FROM curiosity_updates WHERE question_id=? "
                "AND status='applied' AND kind='unresolved' ORDER BY rowid DESC LIMIT 1",
                (plan_id,),
            ).fetchone()
            if previous and previous["attempt_step"].strip() == request.next_step.strip():
                old = json.loads(previous["conditions"])
                current = self._conditions(tx, activity_id)
                if (
                    current["model_revision"] == old.get("model_revision")
                    and current["capabilities"] == old.get("capabilities")
                    and not self.k.reading.has_new_sources_in(
                        tx, current["sources"], old.get("sources", [])
                    )
                ):
                    raise Conflict("上轮已说明尚未解决；没有新资料或能力变化时，不重复安排同一步")
            tx.execute(
                "UPDATE activity_context_refs SET historical=1 WHERE activity_id=? AND sour"
                "ce_activity_id=?",
                (activity_id, plan_id),
            )
            self.k.memory.inherit_context_in(tx, activity_id, plan_id)
            self.k.memory._inherit_activity_scope_in(tx, activity_id, plan_id)
            if on_schedule:
                on_schedule(tx, plan_id)
            audit(
                tx,
                "curiosity.scheduled",
                plan_id,
                {"activity_id": activity_id},
                timestamp(self.clock.now()),
            )

        self.k.plans.edit(
            request.question_id,
            self._edit_request(
                item["plan"], status="waiting", next_step=request.next_step, due_at=request.due_at
            ),
            on_edit=attach,
        )
        return {"id": request.question_id, "scheduled": True, "root_id": item["plan"]["root_id"]}

    def _evidence_in(self, tx, activity_id, refs, kind):
        selected = {r["id"]: r["revision"] for r in self.k.memory.references(activity_id)}
        sources = set(self.k.memory.source_references(activity_id))
        practice = False
        for ref in refs:
            if ref.startswith("memory:"):
                memory = self.k.memory._row(tx, ref[7:])
                if selected.get(memory["id"]) != memory["revision"]:
                    raise Conflict("收获只能引用本轮实际读取的记忆版本")
                if not self.k.memory._usable(memory, self.k.memory._audience(tx, activity_id)):
                    raise Conflict("收获依据已失效")
            else:
                if ref not in sources:
                    raise Conflict("收获只能引用本轮实际读取的原文或成功观察")
                source = self.k.memory._source(tx, ref)
                if not source["independent"]:
                    raise Conflict("问题、计划和自身回复不能单独证明已经学会")
                if (
                    kind != "unresolved"
                    and ref.startswith("operator:")
                    and tx.execute(
                        """SELECT 1 FROM assets f JOIN audit b ON b.entity_id=f.id
                       AND b.event_type='reading.added' WHERE f.source_ref=? LIMIT 1""",
                        (ref,),
                    ).fetchone()
                ):
                    raise Conflict("这条书架记录只说明文件已经上架。请打开原件并引用阅读回执。")
                if ref.startswith("tool:"):
                    practice = True
        if kind == "practice" and not practice:
            raise Conflict("实践记录需要成功的工具观察或产物回执")

    def record(self, activity_id, request, *, key):
        fingerprint = self._fingerprint(request)
        invocation = activity_id + ":" + key
        mode = (
            "completed" if request.resolves_question else "continue" if request.due_at else "pause"
        )
        plan = self.k.plans.get(request.question_id)
        outcome = PlanOutcome(
            decision=mode,
            result=request.statement[:2000],
            progress=request.statement,
            next_step=request.next_step,
            due_at=request.due_at,
            delivery_text=request.delivery_text,
            evidence_refs=[ref for ref in request.source_refs if ref.startswith("tool:")]
            if "evidence" in plan["completion_mode"]
            else [],
        )

        def attach(tx, plan_id):
            if plan_id != request.question_id:
                raise Conflict("只能记录当前正在探索的问题")
            question = self._row(tx, plan_id)
            if question["revision"] != request.expected_revision:
                raise Conflict("问题版本已变化，请重新读取")
            existing = tx.execute(
                "SELECT * FROM curiosity_updates WHERE request_key=?", (invocation,)
            ).fetchone()
            if existing:
                if existing["fingerprint"] != fingerprint:
                    raise Conflict("同一次收获记录不能变更内容")
                return
            self._evidence_in(tx, activity_id, request.source_refs, request.kind)
            revision = (
                revision_basis_in(self.k.memory, tx, activity_id, request)
                if request.revises_perspective
                else None
            )
            for previous in tx.execute(
                "SELECT * FROM curiosity_updates WHERE activity_id=? AND question_id=? "
                "AND status='pending'",
                (activity_id, plan_id),
            ).fetchall():
                self._discard_in(tx, previous)
            memory_id = None
            if request.kind != "unresolved":
                memory_id = self.k.memory._propose(
                    tx,
                    MemoryProposal(
                        kind=self.memory_kinds[request.kind],
                        subjects=["self"],
                        content=request.statement,
                        tier="long",
                        source_refs=request.source_refs,
                        valid_until=request.valid_until,
                    ),
                    activity_id=activity_id,
                    pending=True,
                    scope_only_ids=self.k.memory._descendants(
                        tx, [revision.memory_id], include_scope=False
                    )
                    if revision
                    else None,
                )
            update_id = str(uuid4())
            tx.execute(
                "INSERT INTO curiosity_updates(id,question_id,activity_id,request_key,finge"
                "rprint,question_revision,"
                "kind,note,memory_id,memory_revision,resolves,status,origin,created_at) VAL"
                "UES(?,?,?,?,?,?,?,?,?,?,?,'pending','character',?)",
                (
                    update_id,
                    plan_id,
                    activity_id,
                    invocation,
                    fingerprint,
                    question["revision"],
                    request.kind,
                    request.statement if request.kind == "unresolved" else "",
                    memory_id,
                    1 if memory_id else None,
                    int(request.resolves_question),
                    timestamp(self.clock.now()),
                ),
            )
            if revision:
                tx.execute(
                    "INSERT INTO curiosity_revisions(update_id,previous_update_id,observation_refs)"
                    " VALUES(?,?,?)",
                    (update_id, revision.update_id, encode(revision.observations)),
                )
            tx.execute(
                "UPDATE curiosity_updates SET attempt_step=?,conditions=? WHERE id=?",
                (plan["next_step"], encode(self._conditions(tx, activity_id)), update_id),
            )

        result = self.k.plans.choose(activity_id, outcome, on_choose=attach)
        return result | {"question_id": request.question_id, "record_status": "pending"}

    def _discard_in(self, tx, update):
        tx.execute("UPDATE curiosity_updates SET status='discarded' WHERE id=?", (update["id"],))
        if update["memory_id"]:
            memory = self.k.memory._row(tx, update["memory_id"])
            if memory["status"] == "pending":
                tx.execute(
                    "UPDATE memories SET status='superseded',revision=revision+1,updated_at"
                    "=? WHERE id=?",
                    (timestamp(self.clock.now()), memory["id"]),
                )
                self.k.memory._version(tx, memory["id"])

    def finish_in(self, tx, activity_id):
        state = self.k.lifecycle.state()
        if state["paused"] or state["phase"] == "sleeping":
            return
        for update in tx.execute(
            """SELECT u.*,EXISTS(SELECT 1 FROM curiosity_open_keys k
               WHERE k.request_key=u.request_key AND k.question_id=u.question_id) AS at_open
               FROM curiosity_updates u
               WHERE u.activity_id=? AND u.status='pending'""",
            (activity_id,),
        ).fetchall():
            question = self._row(tx, update["question_id"])
            activity = tx.execute("SELECT * FROM activities WHERE id=?", (activity_id,)).fetchone()
            plan = tx.execute(
                "SELECT * FROM activities WHERE id=?", (update["question_id"],)
            ).fetchone()
            invalid = (
                activity["status"] in ("cancelled", "failed")
                or question["revision"] != update["question_revision"]
            )
            try:
                self.k.memory._assert_context(tx, activity_id)
            except ContextInvalidated:
                invalid = True
            memory = self.k.memory._row(tx, update["memory_id"]) if update["memory_id"] else None
            prior = previous_in(tx, update["id"])
            if prior:
                old = self.k.memory._row(tx, prior["memory_id"])
                if old["revision"] != prior["memory_revision"] or not self.k.memory._usable(
                    old, plan["conversation_id"] or "@self"
                ):
                    invalid = True
            if memory and (
                memory["status"] != "pending"
                or memory["revision"] != update["memory_revision"]
                or memory["valid_until"]
                and memory["valid_until"] <= timestamp(self.clock.now())
            ):
                invalid = True
            if invalid:
                self._discard_in(tx, update)
                continue
            if (
                activity["status"] != "completed"
                or not update["at_open"]
                and not tx.execute(
                    "SELECT 1 FROM plan_runs WHERE activity_id=? AND applied=1", (activity_id,)
                ).fetchone()
            ):
                continue
            if update["resolves"] and plan["status"] != "completed":
                fulfillment = tx.execute(
                    "SELECT fulfillment_delivery_id FROM activity_plans WHERE activity_id=?",
                    (plan["id"],),
                ).fetchone()[0]
                if plan["status"] == "waiting" and fulfillment:
                    continue
                self._discard_in(tx, update)
                continue
            now = timestamp(self.clock.now())
            if prior:
                retired = self.k.memory_review.retire_in(
                    tx,
                    [prior["memory_id"]],
                    update["memory_id"],
                    reason="角色已根据新读到的资料修正阶段性观点",
                )
                # 本轮计划刚继承了阅读上下文。旧观点继续约束遗忘，但不再是后续执行的当前依据。
                self.k.memory.retire_stale_references_in(tx, plan["id"], only=retired)
            if memory:
                tx.execute(
                    "UPDATE memories SET status='active',revision=revision+1,updated_at=? W"
                    "HERE id=?",
                    (now, memory["id"]),
                )
                self.k.memory._version(tx, memory["id"])
                tx.execute(
                    "UPDATE curiosity_updates SET memory_revision=? WHERE id=?",
                    (memory["revision"] + 1, update["id"]),
                )
            tx.execute(
                "UPDATE curiosity_updates SET status='applied',applied_at=? WHERE id=?",
                (now, update["id"]),
            )
            tx.execute(
                "UPDATE curiosity_questions SET revision=revision+1,updated_at=?,"
                "resolution_memory_id=CASE WHEN ? THEN ? ELSE resolution_memory_id END,"
                "resolution_memory_revision=CASE WHEN ? THEN ? ELSE resolution_memory_revis"
                "ion END WHERE plan_id=?",
                (
                    now,
                    update["resolves"],
                    update["memory_id"],
                    update["resolves"],
                    memory["revision"] + 1 if memory else None,
                    update["question_id"],
                ),
            )
            audit(
                tx,
                "curiosity.recorded",
                update["question_id"],
                {
                    "kind": update["kind"],
                    "resolves": bool(update["resolves"]),
                    "memory_id": update["memory_id"],
                },
                now,
            )

    def reconcile(self):
        with self.db.transaction() as tx:
            for row in tx.execute(
                "SELECT DISTINCT activity_id FROM curiosity_updates WHERE status='pending' "
                "AND activity_id IS NOT NULL"
            ).fetchall():
                self.finish_in(tx, row[0])

    def blocker_in(self, tx, plan_id):
        row = tx.execute(
            "SELECT p.creator_id FROM curiosity_questions q JOIN activity_plans p ON p.acti"
            "vity_id=q.plan_id WHERE q.plan_id=?",
            (plan_id,),
        ).fetchone()
        if not row:
            return None
        if (
            row["creator_id"]
            and tx.execute(
                "SELECT status FROM activities WHERE id=?", (row["creator_id"],)
            ).fetchone()[0]
            != "completed"
        ):
            return "等待提出问题的本轮活动正常收尾"
        if tx.execute(
            "SELECT 1 FROM curiosity_updates WHERE question_id=? AND status='pending'", (plan_id,)
        ).fetchone():
            return "等待本轮收获确认落库"
        return None

    def control(self, question_id, request):
        item = self.get(question_id)
        if item["plan"]["version"] != request.expected_plan_version:
            raise Conflict("问题计划已变化，请刷新")
        if not request.reason.strip():
            raise ValueError("请说明暂停或放下的原因")

        def record_control(tx, plan_id):
            question = self._row(tx, plan_id)
            now = timestamp(self.clock.now())
            tx.execute(
                "INSERT INTO curiosity_updates(id,question_id,request_key,fingerprint,quest"
                "ion_revision,"
                "kind,note,status,origin,created_at,applied_at) VALUES(?,?,?,?,?,'control',"
                "?,'applied','operator',?,?)",
                (
                    str(uuid4()),
                    plan_id,
                    "operator:" + str(uuid4()),
                    self._fingerprint(request),
                    question["revision"],
                    request.reason,
                    now,
                    now,
                ),
            )
            tx.execute(
                "UPDATE curiosity_questions SET revision=revision+1,updated_at=? WHERE plan_id=?",
                (now, plan_id),
            )
            audit(tx, "curiosity.managed", plan_id, {"decision": request.decision}, now)

        self.k.plans.edit(
            question_id,
            self._edit_request(
                item["plan"],
                status="paused" if request.decision == "pause" else "cancelled",
                due_at=None,
            ),
            on_edit=record_control,
        )
        return self.get(question_id)

    def attach_memory(self, question_id, request):
        item = self.get(question_id)
        with self.db.read() as tx:
            if tx.execute(
                "SELECT 1 FROM curiosity_updates WHERE question_id=? AND kind='manual' "
                "AND fingerprint=? AND origin='operator'",
                (question_id, self._fingerprint(request)),
            ).fetchone():
                return item
        if not request.reason.strip():
            raise ValueError("请说明人工核对的依据")

        def attach(tx, plan_id):
            current = self._row(tx, plan_id)
            if current["revision"] != request.expected_revision:
                raise Conflict("问题记录版本已变化")
            self.k.memory._assert_context(tx, plan_id)
            memory = self.k.memory._row(tx, request.memory.id)
            if (
                memory["revision"] != request.memory.revision
                or "self" not in memory["subjects"]
                or not self.k.memory._usable(memory, item["audience"])
            ):
                raise Conflict("请选择当前范围内有效的自身收获记录")
            if memory["kind"] not in self.learning_kinds:
                raise Conflict("兴趣或临时状态本身不能作为问题的答案")
            now = timestamp(self.clock.now())
            tx.execute(
                "INSERT INTO curiosity_updates(id,question_id,request_key,fingerprint,quest"
                "ion_revision,kind,note,memory_id,"
                "memory_revision,resolves,status,origin,created_at,applied_at) VALUES(?,?,?"
                ",?,?,'manual',?,?,?,1,'applied','operator',?,?)",
                (
                    str(uuid4()),
                    plan_id,
                    "operator:" + str(uuid4()),
                    self._fingerprint(request),
                    current["revision"],
                    request.reason,
                    memory["id"],
                    memory["revision"],
                    now,
                    now,
                ),
            )
            tx.execute(
                "UPDATE curiosity_questions SET resolution_memory_id=?,resolution_memory_re"
                "vision=?,revision=revision+1,updated_at=? WHERE plan_id=?",
                (memory["id"], memory["revision"], now, plan_id),
            )
            audit(tx, "curiosity.manual_record", plan_id, {"memory_id": memory["id"]}, now)

        if item["plan"]["version"] != request.expected_plan_version:
            raise Conflict("目标版本已变化")
        if item["plan"]["status"] == "completed":
            with self.db.transaction() as tx:
                attach(tx, question_id)
        else:
            self.k.plans.edit(
                question_id,
                self._edit_request(
                    item["plan"],
                    status="completed",
                    next_step="",
                    due_at=None,
                    completion_note=request.reason,
                    completion_receipt=request.completion_receipt,
                ),
                on_edit=attach,
            )
        self.k.notify()
        return self.get(question_id)
