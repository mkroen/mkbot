"""来源是事实依据，活跃度是召回信号；二者不会互相替代。"""

from __future__ import annotations

import hashlib
import json
import math
from collections import defaultdict
from datetime import datetime, timedelta
from uuid import uuid4

from mkbot.assets.model_media import IMAGE_FORMAT
from mkbot.assets.reading import PASSAGE_FORMAT
from mkbot.domain.errors import (
    Conflict,
    ContextInvalidated,
    NotFound,
    StaleActivityContext,
    StaleMemoryContext,
)
from mkbot.memory.contracts import (
    ManualMemory,
    MemoryEdit,
    MemoryProposal,
    MemoryRef,
    MemorySettings,
)
from mkbot.memory.dependencies import MemoryDependencies
from mkbot.memory.retrieval import fact_signature, match, terms
from mkbot.runtime.activities import stored_event_ids
from mkbot.runtime.clock import timestamp
from mkbot.runtime.lifecycle import Lifecycle, audit
from mkbot.storage.config import ConfigStore
from mkbot.storage.database import encode, redact_inbox_reviews


def allows(scope: list[str], audience: str) -> bool:
    return "*" in scope or audience in scope


def subset(proposed: list[str], original: list[str]) -> bool:
    return "*" in original or ("*" not in proposed and set(proposed) <= set(original))


def intersection(scopes: list[list[str]]) -> list[str]:
    current = {"*"}
    for scope in scopes:
        if "*" in current:
            current = set(scope)
        elif "*" not in scope:
            current &= set(scope)
    if not current:
        raise Conflict("这些来源没有共同可用范围，请分别保存")
    return sorted(current)


class MemoryService:
    def __init__(self, lifecycle: Lifecycle, config: ConfigStore) -> None:
        self.semantic = None
        self.on_change = lambda: None
        self.on_invalidate = None
        self.on_stale_drafts = None
        self.on_source_forgotten_in = None
        self.forget_sources_in = self.suppress_sources_in
        self.review_service = None
        self.lifecycle, self.db, self.clock, self.config = (
            lifecycle,
            lifecycle.db,
            lifecycle.clock,
            config,
        )
        self.dependencies = MemoryDependencies(self)

    def settings(self) -> MemorySettings:
        return MemorySettings.model_validate(self.config.get("memory")["content"])

    def _row(self, tx, memory_id: str, *, audience: str | None = None) -> dict:
        row = tx.execute("SELECT * FROM memories WHERE id=?", (memory_id,)).fetchone()
        if not row:
            raise NotFound("记忆不存在")
        result = dict(row)
        for key in ("subjects", "use_scope", "disclosure_scope"):
            result[key] = json.loads(result[key])
        sql = (
            "SELECT e.source_id,e.role,s.independent FROM memory_evidence e "
            "JOIN memory_sources s ON s.id=e.source_id WHERE e.memory_id=?"
        )
        params = [memory_id]
        if audience is not None:
            # 授权共享摘要不会修改原件的范围。管理、派生与遗忘继续读取完整依赖。
            sql += (
                " AND NOT EXISTS (SELECT 1 FROM memory_suppression WHERE source_id=s.id)"
                " AND EXISTS (SELECT 1 FROM json_each(s.use_scope) WHERE value IN ('*',?))"
                " AND (?='@self' OR EXISTS (SELECT 1 FROM json_each(s.disclosure_scope)"
                " WHERE value IN ('*',?)))"
            )
            params.extend([audience, audience, audience])
        sources = tx.execute(sql + " ORDER BY e.source_id", params).fetchall()
        result["source_refs"] = [r["source_id"] for r in sources]
        result["source_roles"] = {r["source_id"]: r["role"] for r in sources}
        result["evidence_refs"] = [
            r["source_id"] for r in sources if r["role"] != "scope" and r["independent"]
        ]
        result["scope_refs"] = [
            r["source_id"] for r in sources if r["role"] == "scope" or not r["independent"]
        ]
        return result

    @staticmethod
    def validity(row, now):
        if row["status"] != "active":
            return row["status"]
        if row["valid_until"] and row["valid_until"] <= now:
            return "expired"
        return "upcoming" if row["valid_from"] > now else "current"

    def _for_display(self, row, settings, now):
        return row | {
            "current_activation": self._activation(row, settings),
            "validity": self.validity(row, now),
        }

    def get(self, memory_id: str, *, audience: str | None = None) -> dict:
        with self.db.read() as tx:
            row = self._row(tx, memory_id, audience=audience)
            if audience is not None and not self._usable(row, audience):
                raise NotFound("记忆不存在")
            return self._for_display(row, self.settings(), timestamp(self.clock.now()))

    def list(
        self,
        limit: int = 200,
        *,
        offset: int = 0,
        subject: str | None = None,
        tier: str | None = None,
        status: str | None = None,
    ) -> list[dict]:
        conditions, parameters = [], []
        now = timestamp(self.clock.now())
        validity = {
            "current": ("valid_from<=? AND (valid_until IS NULL OR valid_until>?)", (now, now)),
            "expired": ("valid_until<=?", (now,)),
            "upcoming": ("valid_from>?", (now,)),
        }
        if status in validity:
            time_filter, values = validity[status]
            conditions.append(time_filter)
            parameters.extend(values)
            status = "active"
        if subject:
            conditions.append("EXISTS (SELECT 1 FROM json_each(subjects) WHERE value=?)")
            parameters.append(subject)
        for field, value in (("tier", tier), ("status", status)):
            if value:
                conditions.append(f"{field}=?")
                parameters.append(value)
        where = " WHERE " + " AND ".join(conditions) if conditions else ""
        with self.db.transaction() as tx:
            ids = [
                r[0]
                for r in tx.execute(
                    "SELECT id FROM memories"
                    + where
                    + " ORDER BY created_at DESC,rowid DESC LIMIT ? OFFSET ?",
                    (*parameters, max(1, min(limit, 1000)), max(0, offset)),
                )
            ]
            settings = self.settings()
            return [self._for_display(self._row(tx, key), settings, now) for key in ids]

    def history(self, memory_id: str) -> list[dict]:
        self.get(memory_id)
        return [
            json.loads(r["snapshot"])
            for r in self.db.rows(
                "SELECT snapshot FROM memory_versions WHERE memory_id=? ORDER BY revision",
                (memory_id,),
            )
        ]

    def _version(self, tx, memory_id: str) -> None:
        row = self._row(tx, memory_id)
        tx.execute(
            "INSERT INTO memory_versions VALUES(?,?,?,?)",
            (memory_id, row["revision"], encode(row), timestamp(self.clock.now())),
        )

    def operator_source(self, content: str, *, scope: list[str], actor_id: str = "operator") -> str:
        with self.db.transaction() as tx:
            return self._operator_source(tx, content, scope=scope, actor_id=actor_id)

    def _operator_source(
        self, tx, content: str, *, scope: list[str], actor_id: str = "operator"
    ) -> str:
        from mkbot.memory.contracts import valid_scope

        scope = valid_scope(scope)
        if not content or len(content) > 8000:
            raise ValueError("手动来源内容为空或过长")
        source_id = "operator:" + str(uuid4())
        now = timestamp(self.clock.now())
        tx.execute(
            "INSERT INTO memory_sources VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                source_id,
                "operator",
                actor_id,
                None,
                encode(scope),
                encode(scope),
                now,
                1,
                content,
                now,
            ),
        )
        return source_id

    def _source(self, tx, source_id: str) -> dict:
        if tx.execute(
            "SELECT 1 FROM memory_suppression WHERE source_id=?", (source_id,)
        ).fetchone():
            raise Conflict("该来源已被遗忘，禁止从旧来源重新提炼")
        row = tx.execute("SELECT * FROM memory_sources WHERE id=?", (source_id,)).fetchone()
        if not row:
            now = timestamp(self.clock.now())
            if source_id.startswith("event:"):
                event = tx.execute(
                    "SELECT e.*,i.status FROM events e JOIN inbox i ON e.id=i.event_id "
                    "WHERE "
                    "e.id=?",
                    (source_id[6:],),
                ).fetchone()
                if not event or event["status"] == "ignored":
                    raise NotFound("事件来源不存在或属于自身回声")
                scope = (
                    ["*"]
                    if event["kind"] == "group" and self.settings().share_group_memories
                    else [event["conversation_id"]]
                )
                row = (
                    source_id,
                    "event",
                    f"{event['source']}/{event['sender_id']}",
                    event["conversation_id"],
                    encode(scope),
                    encode(scope),
                    event["occurred_at"],
                    1,
                    None,
                    now,
                )
            elif source_id.startswith("tool:"):
                tool = tx.execute(
                    "SELECT t.*,a.conversation_id FROM tool_calls t JOIN activities a ON "
                    "a.id=t.activity_id WHERE t.id=?",
                    (source_id[5:],),
                ).fetchone()
                if not tool or tool["status"] != "succeeded" or tool["evidence_kind"] == "none":
                    raise NotFound("没有成功的工具回执作为来源")
                public_web_tools = (
                    "browser__goto",
                    "browser__search",
                    "browser__scroll",
                    "browser__back",
                    "browser__observe",
                    "browser__capture",
                )
                scope = (
                    ["*"]
                    if tool["conversation_id"] is None
                    and tool["tool"] in public_web_tools
                    and self.settings().share_autonomous_web_memories
                    else [tool["conversation_id"] or "@self"]
                )
                reporter = "self"
                if tool["tool"] in ("reader__read", "reader__cite"):
                    # 每段保有自己的原文定位；同一份文件仍只构成一个独立来源。
                    passage = json.loads(tool["result"])["data"]
                    if passage.get("format") in (PASSAGE_FORMAT, IMAGE_FORMAT):
                        reporter = "document:" + passage["sha256"]
                # 工具回执证明工具报告了结果，不自动证明报告内容是真实世界事实。
                row = (
                    source_id,
                    "tool_report",
                    reporter,
                    tool["conversation_id"],
                    encode(scope),
                    encode(scope),
                    tool["finished_at"],
                    1,
                    None,
                    now,
                )
            else:
                raise NotFound("来源不存在")
            tx.execute("INSERT INTO memory_sources VALUES(?,?,?,?,?,?,?,?,?,?)", row)
            row = tx.execute("SELECT * FROM memory_sources WHERE id=?", (source_id,)).fetchone()
        return dict(row) | {
            "use_scope": json.loads(row["use_scope"]),
            "disclosure_scope": json.loads(row["disclosure_scope"]),
        }

    def independent_roots_in(self, tx, refs) -> set[str]:
        roots = set()
        for ref in refs:
            source = self._source(tx, ref)
            if source["independent"]:
                roots.add(self.independent_key(source))
        return roots

    @staticmethod
    def independent_key(source):
        if source["kind"] == "tool_report" and source["actor_id"].startswith("document:"):
            return source["actor_id"]
        return source["id"]

    def _audience(self, tx, activity_id: str) -> str:
        row = tx.execute(
            "SELECT conversation_id FROM activities WHERE id=?", (activity_id,)
        ).fetchone()
        if not row:
            raise NotFound("活动不存在")
        return row[0] or "@self"

    def visible_at_present(self, row: dict, audience: str) -> bool:
        now = timestamp(self.clock.now())
        return (
            row["valid_from"] <= now
            and (row["valid_until"] is None or row["valid_until"] > now)
            and allows(row["use_scope"], audience)
            and (audience == "@self" or allows(row["disclosure_scope"], audience))
        )

    def _usable(self, row: dict, audience: str, *, review_hold: bool = True) -> bool:
        valid = row["status"] == "active" and self.visible_at_present(row, audience)
        if not valid or not review_hold or row["kind"] == "boundary":
            return valid
        return not self._review_holds(row, audience)

    def _review_holds(self, row: dict, audience: str) -> set[str]:
        now = timestamp(self.clock.now())
        # 有分歧的候选仅影响能看见候选的受众，不能泄露另一私聊是否提出了更正。
        held = self.db.rows(
            "WITH RECURSIVE ancestors(id) AS (SELECT ? UNION SELECT d.parent_id "
            "FROM memory_derivations d JOIN ancestors a ON d.child_id=a.id WHERE d.kind='content') "
            "SELECT r.id,r.revision FROM memory_reviews r JOIN memories c ON c.id=r.candidate_id "
            "JOIN memories e ON e.id=r.existing_id WHERE r.status='pending' "
            "AND r.relation IN ('conflict','update') AND r.existing_id IN ancestors "
            "AND e.status='active' AND e.revision=r.existing_revision "
            "AND c.status='pending' AND c.revision=r.candidate_revision "
            "AND c.valid_from<=? AND (c.valid_until IS NULL OR c.valid_until>?) "
            "AND EXISTS(SELECT 1 FROM json_each(c.use_scope) WHERE value IN ('*',?)) "
            "AND (?='@self' OR EXISTS(SELECT 1 FROM json_each(c.disclosure_scope) "
            "WHERE value IN ('*',?)))",
            (row["id"], now, now, audience, audience, audience),
        )
        return {item["id"] + ":" + str(item["revision"]) for item in held}

    def acknowledge_review_holds_in(self, tx, activity_id: str) -> None:
        audience = self._audience(tx, activity_id)
        for ref in self.references(activity_id):
            row = self._row(tx, ref["id"])
            held = self._review_holds(row, audience)
            if not held:
                continue
            tx.execute(
                "INSERT INTO memory_comparisons(activity_id,memory_id,revision,scope_only,"
                "acknowledged_holds) VALUES(?,?,?,1,?) ON CONFLICT(activity_id,memory_id) "
                "DO UPDATE SET acknowledged_holds=excluded.acknowledged_holds,scope_only=1",
                (activity_id, ref["id"], ref["revision"], encode(sorted(held))),
            )
            tx.execute(
                "UPDATE memory_selections SET claimed_purpose=NULL "
                "WHERE activity_id=? AND memory_id=?",
                (activity_id, ref["id"]),
            )

    def reviews_in_context(self, activity_id: str) -> bool:
        with self.db.transaction() as tx:
            audience = self._audience(tx, activity_id)
            return any(
                self._review_holds(self._row(tx, ref["id"]), audience)
                for ref in self.references(activity_id)
            )

    def _scope_dependency(self, tx, parent: dict, child_id: str) -> dict:
        key = f"scope:{child_id}:{parent['id']}:{parent['revision']}"
        tx.execute(
            "INSERT OR IGNORE INTO memory_sources VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                key,
                "context",
                "self",
                None,
                encode(parent["use_scope"]),
                encode(parent["disclosure_scope"]),
                parent["occurred_at"],
                0,
                None,
                timestamp(self.clock.now()),
            ),
        )
        return self._source(tx, key)

    def propose(
        self, proposal: MemoryProposal, *, activity_id: str | None = None, operator: bool = False
    ) -> dict:
        if proposal.supersedes and (not operator or proposal.additional_updates):
            if not operator and not activity_id:
                raise ValueError("记忆提议需要真实活动")
            if self.review_service is None:
                raise Conflict("记忆核对服务尚未装配")
            return self.review_service.propose_update(activity_id, proposal, operator=operator)
        with self.db.transaction() as tx:
            memory_id = self._propose(tx, proposal, activity_id=activity_id, operator=operator)
        self.on_change()
        return self.get(memory_id)

    def create_manual(self, request: ManualMemory) -> dict:
        with self.db.transaction() as tx:
            source_id = self._operator_source(tx, request.content, scope=request.scope)
            proposal = MemoryProposal(
                **request.model_dump(exclude={"scope"}), source_refs=[source_id]
            )
            memory_id = self._propose(tx, proposal, operator=True)
        self.on_change()
        return self.get(memory_id)

    def _propose(
        self,
        tx,
        proposal: MemoryProposal,
        *,
        activity_id: str | None = None,
        operator: bool = False,
        pending: bool = False,
        scope_only_ids: set[str] | None = None,
        scope_only_sources: set[str] | None = None,
    ) -> str:
        if not operator and not activity_id:
            raise ValueError("记忆提议需要真实活动或操作者身份")
        now = timestamp(self.clock.now())
        if proposal.valid_until and timestamp(proposal.valid_until) <= now:
            raise ValueError("新记忆的有效期已经结束")
        memory_id = str(uuid4())
        audience = self._audience(tx, activity_id) if activity_id else "@self"
        scope_only_ids = set(scope_only_ids or [])
        scope_only_sources = set(scope_only_sources or [])
        if activity_id:
            for item in tx.execute(
                "SELECT memory_id FROM memory_comparisons WHERE activity_id=? AND scope_only=1",
                (activity_id,),
            ):
                parent = self._row(tx, item[0])
                if self._review_holds(parent, audience):
                    scope_only_ids.add(parent["id"])
        if not operator:
            self.lifecycle.check_admission(tx, activity_id)
        activity_origin = None
        if activity_id:
            act_row = tx.execute(
                "SELECT origin FROM activities WHERE id=?", (activity_id,)
            ).fetchone()
            activity_origin = act_row["origin"] if act_row else None
        roots, parents, scope_parents, use_scopes, disclosure_scopes = {}, [], [], [], []
        explicit_all_public_web = bool(proposal.source_refs)
        has_restricted_operator_context = False
        context_use_scopes: list[list[str]] = []
        context_disclosure_scopes: list[list[str]] = []
        source_roles = {}

        def register(source, role):
            key = source["id"]
            roots[key] = source
            order = {"scope": 0, "legacy": 1, "content": 2}
            if key not in source_roles or order[role] > order[source_roles[key]]:
                source_roles[key] = role

        explicit_evidence = set()
        refs = set(proposal.source_refs)
        if not operator:
            self._assert_context(tx, activity_id)
            # 模型不能只引用一条公开资料，洗掉实际上下文中的私人来源。
            refs.update(self.source_references(activity_id))
            current = {ref["id"] for ref in self.references(activity_id)}
            refs.update("memory:" + key for key in current)
            # 旧输入仍约束可披露范围，不能作为新事实、事件时间或有效期的依据。
            for parent in self._historical_parents_in(tx, activity_id):
                if parent["id"] in current:
                    continue
                if "memory:" + parent["id"] in refs:
                    raise Conflict("历史记忆已退出当前资料，不能作为新事实依据")
                use_scopes.append(parent["use_scope"])
                disclosure_scopes.append(parent["disclosure_scope"])
                context_use_scopes.append(parent["use_scope"])
                context_disclosure_scopes.append(parent["disclosure_scope"])
                if (
                    parent["disclosure_scope"] != ["*"]
                    and tx.execute(
                        "SELECT 1 FROM memory_evidence e JOIN memory_sources s "
                        "ON s.id=e.source_id WHERE e.memory_id=? AND s.actor_id='operator' "
                        "AND s.disclosure_scope!='[\"*\"]' LIMIT 1",
                        (parent["id"],),
                    ).fetchone()
                ):
                    has_restricted_operator_context = True
                scope_parents.append(parent)
                register(self._scope_dependency(tx, parent, memory_id), "scope")
        reading_refs = [ref[5:] for ref in refs if ref.startswith("tool:")]
        if reading_refs:
            # 即使从旧回执人工建立记忆，原资料仍约束用途和遗忘。
            receipts = tx.execute(
                "SELECT id,json_extract(result,'$.data.origin_ref') AS origin FROM tool_calls "
                "WHERE tool IN ('reader__read','reader__cite') AND status='succeeded' AND "
                "json_extract(result,'$.data.format') IN (?,?) AND id IN "
                "(SELECT value FROM json_each(?))",
                (PASSAGE_FORMAT, IMAGE_FORMAT, encode(reading_refs)),
            ).fetchall()
            if receipts and not operator:
                seen = set(self.source_references(activity_id))
                if any(
                    "tool:" + r["id"] in proposal.source_refs and "tool:" + r["id"] not in seen
                    for r in receipts
                ):
                    raise Conflict("只能引用本次活动实际读取的段落回执")
            refs.update(r["origin"] for r in receipts)
        for ref in sorted(refs):
            if ref.startswith("memory:"):
                parent = self._row(tx, ref[7:])
                if not self._usable(parent, audience, review_hold=False) and not operator:
                    raise Conflict("派生记忆来源不在当前可用范围")
                if parent["status"] != "active":
                    raise Conflict("不能从失效记忆生成新的记录")
                if parent["valid_until"] and parent["valid_until"] <= now:
                    raise Conflict("不能从已过期记忆生成新的记录")
                use_scopes.append(parent["use_scope"])
                disclosure_scopes.append(parent["disclosure_scope"])
                explicit = ref in proposal.source_refs and parent["id"] not in scope_only_ids
                if not explicit:
                    context_use_scopes.append(parent["use_scope"])
                    context_disclosure_scopes.append(parent["disclosure_scope"])
                    scope_parents.append(parent)
                    if parent["id"] in scope_only_ids:
                        register(self._scope_dependency(tx, parent, memory_id), "scope")
                        continue
                else:
                    explicit_all_public_web = False
                    parents.append(parent)
                for root in parent["source_refs"]:
                    root_source = self._source(tx, root)
                    register(
                        root_source,
                        parent["source_roles"][root] if explicit else "scope",
                    )
                    if (
                        not explicit
                        and root_source["actor_id"] == "operator"
                        and root_source["disclosure_scope"] != ["*"]
                    ):
                        has_restricted_operator_context = True
                    if explicit and root in parent["evidence_refs"]:
                        explicit_evidence.add(root)
            else:
                source = self._source(tx, ref)
                explicit = ref in proposal.source_refs and ref not in scope_only_sources
                register(source, "content" if explicit and source["independent"] else "scope")
                use_scopes.append(source["use_scope"])
                disclosure_scopes.append(source["disclosure_scope"])
                if explicit and source["independent"]:
                    explicit_evidence.add(ref)
                    if not (
                        ref.startswith("tool:")
                        and source["kind"] == "tool_report"
                        and source["use_scope"] == ["*"]
                        and source["disclosure_scope"] == ["*"]
                    ):
                        explicit_all_public_web = False
                else:
                    if ref in proposal.source_refs:
                        explicit_all_public_web = False
                    context_use_scopes.append(source["use_scope"])
                    context_disclosure_scopes.append(source["disclosure_scope"])
                    if source["actor_id"] == "operator" and source["disclosure_scope"] != ["*"]:
                        has_restricted_operator_context = True
        public_self_web = (
            audience == "@self"
            and not operator
            and activity_origin == "autonomous"
            and self.settings().share_autonomous_web_memories
            and explicit_all_public_web
            and not has_restricted_operator_context
            and all(
                set(scope) <= {"*", "@self"}
                for scope in context_use_scopes + context_disclosure_scopes
            )
        )
        if public_self_web:
            inherited_use = ["*"]
            inherited_disclosure = ["*"]
        else:
            inherited_use = intersection(use_scopes)
            if audience == "@self" and allows(inherited_use, "@self"):
                # @self 不向外表达；已经允许内部理解的资料可收紧为仅内部保存。
                disclosure_scopes = [
                    ["*"] if "*" in scope else sorted(set(scope) | {"@self"})
                    for scope in disclosure_scopes
                ]
            inherited_disclosure = intersection(disclosure_scopes)
        use_scope = proposal.use_scope or inherited_use
        disclosure_scope = proposal.disclosure_scope or inherited_disclosure
        if not subset(use_scope, inherited_use) or not subset(
            disclosure_scope, inherited_disclosure
        ):
            raise Conflict("新提议不能扩大来源范围；显式共享请通过管理编辑")
        if not operator and (
            not allows(use_scope, audience)
            or (audience != "@self" and not allows(disclosure_scope, audience))
        ):
            raise Conflict("来源不允许用于当前会话")
        if not explicit_evidence:
            raise Conflict("记忆需要明确的独立来源，活动范围不能作为事实证据")
        evidence = {
            key: source
            for key, source in roots.items()
            if source_roles[key] != "scope" and source["independent"]
        }
        kinds = {source["kind"] for source in evidence.values()}
        actors = {source["actor_id"] for source in evidence.values()}
        confidence = (
            "inferred"
            if proposal.kind in ("opinion", "inference")
            else (
                "operator"
                if kinds == {"operator"}
                else "tool_report"
                if kinds == {"tool_report"}
                else "self_report"
                if len(proposal.subjects) == 1 and actors == set(proposal.subjects)
                else "third_party"
            )
        )
        # 摘要只继承证据状态，不能把模型推断洗成本人确认。
        if any(parent["confidence"] == "inferred" for parent in parents):
            confidence = "inferred"
        elif any(parent["confidence"] == "operator" for parent in parents):
            confidence = "operator"
        occurred = max(source["occurred_at"] for source in evidence.values())
        origin = next(iter(evidence.values()))["conversation_id"] or "@self"
        expiries = [parent["valid_until"] for parent in parents if parent["valid_until"]]
        if proposal.valid_until:
            expiries.append(timestamp(proposal.valid_until))
        valid_until = min(expiries) if expiries else None
        tx.execute(
            "INSERT INTO "
            "memories(id,kind,subjects,content,tier,origin_scope,use_scope,disclosure_scope,"
            "confidence,importance,occurred_at,valid_from,valid_until,activation_at,created_at,upd"
            "ated_at,status) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                memory_id,
                proposal.kind,
                encode(proposal.subjects),
                proposal.content,
                proposal.tier,
                origin,
                encode(use_scope),
                encode(disclosure_scope),
                confidence,
                proposal.importance,
                occurred,
                occurred,
                valid_until,
                now,
                now,
                now,
                "pending" if pending else "active",
            ),
        )
        tx.executemany(
            "INSERT INTO memory_evidence(memory_id,source_id,role) VALUES(?,?,?)",
            [(memory_id, source, source_roles[source]) for source in roots],
        )
        tx.executemany(
            "INSERT INTO memory_derivations(parent_id,child_id) VALUES(?,?)",
            [(parent["id"], memory_id) for parent in parents],
        )
        tx.executemany(
            "INSERT INTO memory_derivations(parent_id,child_id,kind) VALUES(?,?,'scope')",
            [(parent["id"], memory_id) for parent in scope_parents],
        )
        if proposal.supersedes:
            old = self._row(tx, proposal.supersedes)
            old_content = self._descendants(tx, [old["id"]], include_scope=False)
            if any(parent["id"] in old_content for parent in parents):
                raise Conflict("新记录仍依赖旧内容，请通过核对合并，不能同时替代自己的依据")
            if old["revision"] != proposal.expected_revision or old["status"] != "active":
                raise Conflict("待替代记忆的版本或状态已变化")
            if (
                old["subjects"] != proposal.subjects
                or confidence not in ("self_report", "operator")
                or occurred < old["occurred_at"]
            ):
                raise Conflict("替代需要同一人物的较新本人陈述或人工核实")
            if not operator and not self._usable(old, audience):
                raise Conflict("不能替代当前范围外的记忆")
            tx.execute(
                "UPDATE memories SET "
                "status='superseded',superseded_by=?,revision=revision+1,updated_at=? "
                "WHERE id=?",
                (memory_id, now, old["id"]),
            )
            descendants = self._descendants(tx, [old["id"]], include_scope=False)
            for child in descendants - {old["id"]}:
                tx.execute(
                    "UPDATE memories SET "
                    "status='superseded',revision=revision+1,updated_at=? "
                    "WHERE id=?",
                    (now, child),
                )
                self._version(tx, child)
            self._version(tx, old["id"])
            self._invalidate(tx, descendants, "记忆已被更正或替代", privacy=False)
        self._version(tx, memory_id)
        audit(
            tx,
            "memory.created",
            memory_id,
            {"kind": proposal.kind, "root_sources": len(roots)},
            now,
        )
        self._maintain(tx)
        return memory_id

    def _descendants(
        self, tx, ids: list[str] | set[str], *, include_scope: bool = True
    ) -> set[str]:
        found, pending = set(ids), list(ids)
        while pending:
            parent = pending.pop()
            for row in tx.execute(
                "SELECT child_id FROM memory_derivations "
                "WHERE parent_id=? AND (? OR kind='content')",
                (parent, int(include_scope)),
            ):
                if row[0] not in found:
                    found.add(row[0])
                    pending.append(row[0])
        return found

    def readers_in(self, tx, ids: set[str], *, history: bool) -> set[str]:
        keys = encode(sorted(ids))
        readers = {
            row[0]
            for row in tx.execute(
                "SELECT DISTINCT activity_id FROM memory_selections WHERE memory_id IN "
                "(SELECT value FROM json_each(?))",
                (keys,),
            )
        }
        if history:
            readers.update(
                row[0]
                for row in tx.execute(
                    "SELECT DISTINCT activity_id FROM memory_selection_history WHERE memory_id IN "
                    "(SELECT value FROM json_each(?))",
                    (keys,),
                )
            )
        return readers

    def _invalidate(self, tx, ids: set[str], reason: str, *, privacy: bool = True) -> None:
        for memory_id in ids:
            tx.execute(
                "UPDATE curiosity_updates SET note='',attempt_step='',conditions='{}' "
                "WHERE memory_id=?",
                (memory_id,),
            )
            tx.execute(
                "UPDATE curiosity_questions SET revision=revision+1 WHERE resolution_memory_id=?",
                (memory_id,),
            )
        if self.on_invalidate:
            self.on_invalidate(tx, ids)
        affected = self.readers_in(tx, ids, history=privacy)
        for memory_id in ids:
            for row in tx.execute(
                "SELECT plugin,scope,key FROM plugin_memory_refs WHERE memory_id=? "
                "UNION SELECT plugin,scope,key FROM plugin_memory_history WHERE ? AND memory_id=?",
                (memory_id, privacy, memory_id),
            ).fetchall():
                tx.execute(
                    "DELETE FROM plugin_values WHERE plugin=? AND scope=? AND key=?", tuple(row)
                )
                tx.execute(
                    "DELETE FROM plugin_memory_refs WHERE plugin=? AND scope=? AND key=?",
                    tuple(row),
                )
                tx.execute(
                    "DELETE FROM plugin_source_refs WHERE plugin=? AND scope=? AND key=?",
                    tuple(row),
                )
        if privacy:
            self._invalidate_activities(tx, affected, reason)
        else:
            grants = self._activity_products_in(
                tx, self.readers_in(tx, ids, history=True), include_web=False
            )
            if grants:
                self.suppress_sources_in(tx, grants, reason=reason)
            if self.on_stale_drafts:
                for activity_id in affected:
                    self.on_stale_drafts(tx, activity_id, reason)

    @staticmethod
    def _activity_products_in(tx, authors, *, include_web=True):
        """活动留下的可再次作为记忆来源的网页版本。"""
        if not authors or not include_web:
            return set()
        sql = """WITH authors(id) AS (SELECT value FROM json_each(?))
            SELECT p.id FROM web_pages p JOIN tool_calls t ON t.id=p.first_call
            WHERE p.body IS NOT NULL AND t.activity_id IN authors"""
        return {r[0] for r in tx.execute(sql, (encode(sorted(authors)),))}

    def _redact_commitment_feedback(self, tx, *, source_id=None, plan_id=None):
        for row in tx.execute(
            "SELECT id,plan_id FROM commitment_feedback WHERE redacted=0 AND "
            "(source_ref=? OR plan_id=?)",
            (source_id, plan_id),
        ).fetchall():
            tx.execute("UPDATE commitment_feedback SET note='',redacted=1 WHERE id=?", (row["id"],))
            tx.execute(
                "UPDATE activity_plans SET feedback_revision=feedback_revision+1 "
                "WHERE activity_id=? "
                "OR activity_id IN (SELECT plan_id FROM commitment_feedback WHERE resolved_by=?)",
                (row["plan_id"], row["id"]),
            )

    def _activity_closure_in(self, tx, affected: set[str]) -> set[str]:
        pending = list(affected)
        affected = set(affected)
        while pending:
            source = pending.pop()
            for row in tx.execute(
                "SELECT activity_id FROM activity_context_refs WHERE source_activity_id=? "
                "UNION SELECT id FROM activities WHERE parent_id=?",
                (source, source),
            ).fetchall():
                if row[0] not in affected:
                    affected.add(row[0])
                    pending.append(row[0])
        return affected

    def _invalidate_activities(self, tx, affected: set[str], reason: str) -> None:
        now = timestamp(self.clock.now())
        affected = self._activity_closure_in(tx, affected)
        products = self._activity_products_in(tx, affected)
        if products:
            self.suppress_sources_in(tx, products, reason=reason)
        for activity_id in affected:
            tx.execute(
                "UPDATE model_input_snapshots SET status='redacted',payload=NULL,provenance=NULL,"
                "metrics=json_remove(metrics,'$.assigned_media'),"
                "stored_bytes=0,removed_at=?,removal_reason='引用资料失效，输入快照已清理' "
                "WHERE activity_id=?",
                (now, activity_id),
            )
            tx.execute("DELETE FROM activity_prompt_layout WHERE activity_id=?", (activity_id,))
            tx.execute("DELETE FROM idle_input_plans WHERE plan_id=?", (activity_id,))
            tx.execute(
                "DELETE FROM reading_list_inputs WHERE call_id IN "
                "(SELECT id FROM model_calls WHERE activity_id=?)",
                (activity_id,),
            )
            tx.execute(
                "DELETE FROM idle_opportunity_inputs WHERE call_id IN "
                "(SELECT id FROM model_calls WHERE activity_id=?)",
                (activity_id,),
            )
            tx.execute(
                "UPDATE browser_actions SET detail='',document=NULL,base_sha=NULL,target_sha=NULL "
                "WHERE actor=?",
                (activity_id,),
            )
            tx.execute(
                "UPDATE remote_jobs SET remote_id=NULL,review_detail=NULL,next_poll_at=NULL,"
                "sleep_result=NULL,state=CASE WHEN state "
                "IN ('waiting','polling') THEN 'held' ELSE state END WHERE call_id IN "
                "(SELECT id FROM tool_calls WHERE activity_id=?)",
                (activity_id,),
            )
            tx.execute(
                "UPDATE curiosity_questions SET reason='',persona_interest='',basis_refs='[]',"
                "revision=revision+1 WHERE plan_id=?",
                (activity_id,),
            )
            tx.execute(
                "UPDATE curiosity_updates SET note='',attempt_step='',conditions='{}',"
                "status=CASE WHEN status='pending' THE"
                "N 'discarded' "
                "ELSE status END WHERE activity_id=? OR question_id=?",
                (activity_id, activity_id),
            )
            tx.execute(
                "UPDATE curiosity_revisions SET observation_refs='[]' WHERE update_id IN "
                "(SELECT id FROM curiosity_updates WHERE activity_id=? OR question_id=?)",
                (activity_id, activity_id),
            )
            tx.execute("DELETE FROM outreach_claim_matches WHERE activity_id=?", (activity_id,))
            tx.execute(
                "UPDATE outreach_runs SET comparison_refs='[]' WHERE activity_id=?", (activity_id,)
            )
            tx.execute(
                "UPDATE outreach_requests SET rationale='',decision_reason='',merged_into=NULL,"
                "status='invalidated',"
                "last_reason='引用资料已失效',revision=revision+1 "
                "WHERE activity_id=? OR creator_id=?",
                (activity_id, activity_id),
            )
            self._redact_commitment_feedback(tx, plan_id=activity_id)
            tx.execute(
                "INSERT OR REPLACE INTO context_invalidations VALUES(?,?,?)",
                (activity_id, reason, now),
            )
            redact_inbox_reviews(tx, activity_id)
            tx.execute(
                "UPDATE activities SET checkpoint='{}',version=version+1,updated_at=? WHERE id=?",
                (now, activity_id),
            )
            tx.execute(
                "UPDATE activity_plans SET next_step='依据已失效，请重新评估',"
                "progress='',last_result='',acceptance_criteria='',beneficiary_id=NULL,"
                "commitment_note='',announcement_text='',completion_note='',completion_receipt='' "
                "WHERE activity_id=?",
                (activity_id,),
            )
            tx.execute(
                "UPDATE plan_changes SET previous_terms='{}',proposed_terms='{}',reason='',"
                "notice_text='',response_note='',status='invalidated',revision=revision+1 "
                "WHERE plan_id=? OR creator_id=? OR notice_activity_id=?",
                (activity_id, activity_id, activity_id),
            )
            tx.execute(
                "UPDATE root_budget_changes SET reason='',redacted=1 WHERE root_id IN "
                "(SELECT root_id FROM activities WHERE id=?)",
                (activity_id,),
            )
            tx.execute(
                "UPDATE model_usage_reviews SET reason='',redacted=1 WHERE call_id IN "
                "(SELECT m.id FROM model_calls m JOIN activities a ON a.id=m.activity_id "
                "WHERE a.root_id=(SELECT root_id FROM activities WHERE id=?))",
                (activity_id,),
            )
            tx.execute(
                "UPDATE root_budget_blocks SET reason='原活动依据已失效' WHERE activity_id=?",
                (activity_id,),
            )
            tx.execute(
                "UPDATE activities SET goal='目标依据已失效',due_at=NULL,status=CASE WHEN "
                "kind='long_term_goal' AND status NOT IN ('completed','cancelled','failed') "
                "THEN 'paused' ELSE status END WHERE id=? "
                "AND kind IN ('long_term_goal','plan_step')",
                (activity_id,),
            )
            tx.execute(
                "UPDATE activity_decisions SET payload='{}',status='invalidated' WHERE "
                "activity_id=?",
                (activity_id,),
            )
            tx.execute(
                "UPDATE model_calls SET response=NULL,provider_request_id=NULL,status=CASE WHEN "
                "status='succeeded' THEN "
                "'invalidated' ELSE status END WHERE activity_id=?",
                (activity_id,),
            )
            tx.execute(
                "UPDATE tool_calls SET result=NULL,arguments=NULL,status=CASE WHEN status IN "
                "('succeeded','failed') THEN 'invalidated' ELSE status END WHERE "
                "activity_id=?",
                (activity_id,),
            )
            tx.execute(
                "UPDATE deliveries SET payload='{}',status=CASE WHEN status='pending' THEN "
                "'cancelled' ELSE status END,error=?,updated_at=? WHERE activity_id=?",
                (reason, now, activity_id),
            )
            audit(tx, "context.invalidated", activity_id, {"reason": reason}, now)

    def _edit_plan_in(self, tx, memory_id: str, edit: MemoryEdit):
        old = self._row(tx, memory_id)
        if old["revision"] != edit.expected_revision or old["status"] != "active":
            raise Conflict("记忆版本已变化或不再有效")
        for field in ("use_scope", "disclosure_scope"):
            value = getattr(edit, field)
            if value and not subset(value, old[field]) and not edit.allow_wider_sharing:
                raise Conflict("扩大共享范围需要明确启用 allow_wider_sharing")
        values = {
            key: value
            for key, value in edit.model_dump(exclude_unset=True).items()
            if key not in ("expected_revision", "allow_wider_sharing")
            and (timestamp(value) if key == "valid_until" and value else value) != old[key]
        }
        if old["kind"] == "current_state" and "valid_until" in values:
            if values["valid_until"] is None:
                raise ValueError("临时近况不能清空有效期")
        sharing_changed = any(key in values for key in ("use_scope", "disclosure_scope"))
        if not values:
            affected = set()
        elif set(values) <= {"tier", "importance"}:
            affected = {memory_id}
        else:
            affected = self._descendants(tx, [memory_id], include_scope=sharing_changed)
        return old, values, affected, sharing_changed

    def revise(self, memory_id: str, edit: MemoryEdit) -> dict:
        now = timestamp(self.clock.now())
        with self.db.transaction() as tx:
            old, values, affected, sharing_changed = self._edit_plan_in(tx, memory_id, edit)
            if not values:
                return old
            for key, value in values.items():
                if key in ("use_scope", "disclosure_scope"):
                    value = encode(value)
                if key == "valid_until":
                    value = timestamp(value) if value else None
                tx.execute(f"UPDATE memories SET {key}=? WHERE id=?", (value, memory_id))
            if "content" in values and values["content"] != old["content"]:
                # 人工改写仍保留原根来源与修订链，但不再标成用户本人原始陈述。
                tx.execute("UPDATE memories SET confidence='operator' WHERE id=?", (memory_id,))
            tx.execute(
                "UPDATE memories SET revision=revision+1,updated_at=? WHERE id=?", (now, memory_id)
            )
            # 旧派生摘要不能在父事实改变后继续冒充当前事实。
            for child in affected - {memory_id}:
                tx.execute(
                    "UPDATE memories SET "
                    "status='superseded',revision=revision+1,updated_at=? "
                    "WHERE id=?",
                    (now, child),
                )
                self._version(tx, child)
            self._version(tx, memory_id)
            self._invalidate(
                tx,
                affected,
                "记忆共享规则已修改" if sharing_changed else "记忆已更新",
                privacy=sharing_changed,
            )
            audit(
                tx,
                "memory.revised",
                memory_id,
                {"revision": old["revision"] + 1, "sharing_override": edit.allow_wider_sharing},
                now,
            )
            self._maintain(tx)
        self.on_change()
        return self.get(memory_id)

    def _suppression_scope_in(self, tx, suppressed, memory_ids):
        suppressed = set(suppressed)
        # 活动还能把原资料变成网页版本、分享给其他会话的作品，继而形成新的记忆。
        while True:
            keys = (encode(sorted(suppressed)),)
            direct = set(memory_ids)
            direct.update(
                r[0]
                for r in tx.execute(
                    "SELECT memory_id FROM memory_evidence "
                    "WHERE source_id IN (SELECT value FROM json_each(?))",
                    keys,
                )
            )
            descendants = self._descendants(tx, direct)
            affected = {
                r[0]
                for r in tx.execute(
                    "SELECT id FROM memories WHERE status!='forgotten' "
                    "AND id IN (SELECT value FROM json_each(?))",
                    (encode(sorted(descendants)),),
                )
            }
            readers = self.readers_in(tx, affected, history=True)
            readers.update(
                r[0]
                for r in tx.execute(
                    "SELECT activity_id FROM activity_sources "
                    "WHERE source_id IN (SELECT value FROM json_each(?))",
                    keys,
                )
            )
            products = self._activity_products_in(tx, self._activity_closure_in(tx, readers))
            if products <= suppressed:
                return suppressed, affected
            suppressed.update(products)

    def suppress_sources_in(self, tx, suppressed, *, memory_ids=(), reason=None):
        """隔离已撤回的来源，并清理依赖这些来源的记忆、活动和插件记录。"""
        now = timestamp(self.clock.now())
        suppressed, affected = self._suppression_scope_in(tx, suppressed, memory_ids)
        raw_activities = set()
        for table in ("pdf_transcripts", "audio_transcripts"):
            tx.execute(
                f"DELETE FROM {table} WHERE asset_id IN "
                "(SELECT id FROM assets WHERE source_ref IN (SELECT value FROM json_each(?)))",
                (encode(sorted(suppressed)),),
            )
        for source in suppressed:
            tx.execute("INSERT OR IGNORE INTO memory_suppression VALUES(?,?)", (source, now))
            if source.startswith("web:"):
                tx.execute(
                    "UPDATE web_pages SET body=NULL,url=NULL,name=NULL WHERE id=?", (source,)
                )
            if self.on_source_forgotten_in:
                self.on_source_forgotten_in(tx, source)
            tx.execute("UPDATE memory_sources SET content=NULL WHERE id=?", (source,))
            self._redact_commitment_feedback(tx, source_id=source)
            raw_activities.update(
                row[0]
                for row in tx.execute(
                    "SELECT activity_id FROM activity_sources WHERE source_id=?", (source,)
                )
            )
            for row in tx.execute(
                "SELECT plugin,scope,key FROM plugin_source_refs WHERE source_id=?", (source,)
            ).fetchall():
                for table in ("plugin_values", "plugin_source_refs", "plugin_memory_refs"):
                    tx.execute(
                        f"DELETE FROM {table} WHERE plugin=? AND scope=? AND key=?", tuple(row)
                    )
        self._invalidate(tx, affected, reason or "引用的记忆已被遗忘")
        self._invalidate_activities(tx, raw_activities, reason or "引用的原始来源已被遗忘")
        for key in affected:
            tx.execute(
                "WITH direct(id) AS (SELECT id FROM memory_reviews "
                "WHERE candidate_id=? OR existing_id=? OR result_id=?), "
                "groups(id) AS (SELECT review_id FROM memory_review_members "
                "WHERE member_id IN direct) "
                "UPDATE memory_reviews SET reason='',resolution_reason='' WHERE id IN direct "
                "OR id IN (SELECT member_id FROM memory_review_members WHERE review_id IN groups)",
                (key, key, key),
            )
            tx.execute(
                "UPDATE memories SET "
                "content='',subjects='[]',status='forgotten',revision=revision+1,activation=0,"
                "last_used_at=NULL,protected_until=NULL,updated_at=? WHERE id=?",
                (now, key),
            )
            tx.execute("DELETE FROM memory_versions WHERE memory_id=?", (key,))
            tx.execute("DELETE FROM memory_uses WHERE memory_id=?", (key,))
            tx.execute("DELETE FROM memory_use_triggers WHERE memory_id=?", (key,))
            tx.execute(
                "UPDATE memory_selections SET claimed_purpose=NULL WHERE memory_id=?", (key,)
            )
            self._version(tx, key)
        return affected

    @staticmethod
    def _impact_key(sources, affected):
        return hashlib.sha256(encode([sorted(sources), sorted(affected)]).encode()).hexdigest()

    def forget(
        self, memory_id: str, expected_revision: int, expected_impact: str | None = None
    ) -> dict:
        now = timestamp(self.clock.now())
        with self.db.transaction() as tx:
            item = self._row(tx, memory_id)
            if item["status"] == "forgotten":
                raise Conflict("这条记忆已遗忘")
            if item["revision"] != expected_revision:
                raise Conflict("记忆版本已变化")
            suppressed = item["source_refs"]
            if expected_impact is not None:
                sources, affected = self._suppression_scope_in(tx, suppressed, [memory_id])
                if self._impact_key(sources, affected) != expected_impact:
                    raise Conflict("涉及的来源或记忆已变化，请核对后再次确认")
            affected = self.forget_sources_in(
                tx, suppressed, memory_ids=[memory_id], reason="引用的记忆已被遗忘"
            )
            audit(
                tx,
                "memory.forgotten",
                memory_id,
                {"affected_count": len(affected), "suppressed_sources": len(suppressed)},
                now,
            )
        self.on_change()
        return {
            "affected_ids": sorted(affected),
            "source_reextraction_blocked": True,
            "original_chat_retained": True,
        }

    def forget_preview(self, memory_id: str, offset=0, limit=4) -> dict:
        with self.db.read() as tx:
            item = self._row(tx, memory_id)
            if item["status"] == "forgotten":
                raise Conflict("这条记忆已遗忘")
            suppressed = item["source_refs"]
            sources, affected = self._suppression_scope_in(tx, suppressed, [memory_id])
            return {
                "id": memory_id,
                "expected_revision": item["revision"],
                "expected_impact": self._impact_key(sources, affected),
                "affected_ids": sorted(affected),
                "source_count": len(sources),
                "context_source_count": len(item["scope_refs"]),
                "excerpt": item["content"][:161],
                "incoming": self.dependencies.incoming_forget_preview_in(
                    tx, memory_id, offset, limit
                ),
                "original_chat_retained": True,
                "source_reextraction_blocked": True,
            }

    def _activation(self, row: dict, settings: MemorySettings) -> float:
        elapsed = max(
            0, (self.clock.now() - datetime.fromisoformat(row["activation_at"])).total_seconds()
        )
        return row["activation"] * math.pow(2, -elapsed / (settings.half_life_hours * 3600))

    def _maintain(self, tx) -> None:
        settings, now = self.settings(), timestamp(self.clock.now())
        tx.execute(
            "UPDATE memories SET bucket='fifo',protected_until=NULL WHERE tier='recent' "
            "AND "
            "bucket='protected' AND protected_until<=?",
            (now,),
        )
        tx.execute(
            "UPDATE memories SET tier='archived',bucket='fifo',protected_until=NULL WHERE "
            "tier='recent' AND valid_until<=?",
            (now,),
        )
        for bucket, total, per_scope in (
            ("protected", settings.protected_capacity, settings.protected_per_scope),
            ("fifo", settings.recent_capacity, settings.recent_per_scope),
        ):
            while True:
                rows = tx.execute(
                    "SELECT id,origin_scope FROM memories WHERE status='active' AND "
                    "tier='recent' "
                    "AND bucket=? ORDER BY created_at,rowid",
                    (bucket,),
                ).fetchall()
                counts = {}
                for row in rows:
                    counts[row["origin_scope"]] = counts.get(row["origin_scope"], 0) + 1
                crowded = {scope for scope, count in counts.items() if count > per_scope}
                if not crowded and len(rows) <= total:
                    break
                if not crowded:
                    largest = max(counts.values())
                    crowded = {scope for scope, count in counts.items() if count == largest}
                victim = next(row for row in rows if row["origin_scope"] in crowded)
                tx.execute(
                    "UPDATE memories SET tier=?,bucket='fifo',protected_until=NULL WHERE id=?",
                    ("recent" if bucket == "protected" else "archived", victim["id"]),
                )

    def maintain(self, activity_id: str | None = None) -> None:
        with self.db.transaction() as tx:
            self.lifecycle.check_admission(tx, activity_id)
            self._maintain(tx)

    def ranked_in(
        self,
        tx,
        audience,
        query,
        *,
        subjects=None,
        kinds=None,
        exclude_ids=None,
        refresh_ids=None,
        activity_id=None,
    ):
        settings = self.settings()
        prepared = (
            self.semantic.query_in(tx, activity_id, query, subjects, audience=audience)
            if self.semantic
            else None
        )
        excluded = set(exclude_ids or [])
        query_terms = terms(query)
        preferred = set()
        if refresh_ids:
            # 查询词可能只匹配旧表述。沿实际替代关系查找新版本，后续仍经过受众、
            # 有效期、待核对状态与上下文容量的常规检查。
            preferred = {
                r[0]
                for r in tx.execute(
                    "WITH RECURSIVE updated(id) AS (SELECT value FROM json_each(?) UNION "
                    "SELECT m.superseded_by FROM memories m JOIN updated u ON m.id=u.id "
                    "WHERE m.status='superseded' AND m.superseded_by IS NOT NULL "
                    "AND EXISTS (SELECT 1 FROM json_each(m.use_scope) WHERE value IN ('*',?)) "
                    "AND (?='@self' OR EXISTS (SELECT 1 FROM json_each(m.disclosure_scope) "
                    "WHERE value IN ('*',?)))) SELECT id FROM updated",
                    (encode(refresh_ids), audience, audience, audience),
                )
            }
        candidates = []
        sql = (
            "SELECT id,rowid AS sequence FROM memories "
            "WHERE status='active' AND tier IN ('recent','long')"
        )
        params = ()
        if kinds is not None:
            sql += " AND kind IN (SELECT value FROM json_each(?))"
            params = (encode(kinds),)
        for source in tx.execute(sql, params):
            if source[0] in excluded:
                continue
            row = self._row(tx, source[0], audience=audience)
            if not self._usable(row, audience) or (
                subjects and not set(subjects) & set(row["subjects"])
            ):
                continue
            explanation = match(row["content"], query, query_terms)
            similarity = self.semantic.similarity_in(tx, prepared, row) if prepared else None
            if (
                row["id"] not in preferred
                and query.strip()
                and not explanation["matched_terms"]
                and similarity is None
            ):
                continue
            activation = self._activation(row, settings)
            row["recall_score"] = explanation["relevance"]
            row["recall_explanation"] = explanation | {
                "mode": "refresh"
                if row["id"] in preferred
                else "query"
                if query.strip()
                else "browse"
            }
            row["current_activation"] = activation
            if similarity is not None:
                row["recall_score"] = max(row["recall_score"], similarity * 100)
                row["recall_explanation"]["semantic_similarity"] = similarity
                if row["id"] not in preferred:
                    row["recall_explanation"]["mode"] = (
                        "hybrid" if explanation["matched_terms"] else "semantic"
                    )
            row["_recall_sequence"] = source["sequence"]
            candidates.append(row)
        candidates.sort(
            key=lambda r: (
                r["id"] in preferred,
                r["recall_score"],
                r["importance"],
                r["current_activation"],
                r["tier"] == "long",
                r["occurred_at"],
                r["_recall_sequence"],
            ),
            reverse=True,
        )
        return candidates

    def search(
        self,
        *,
        audience: str,
        query: str = "",
        subjects: list[str] | None = None,
        activity_id: str | None = None,
        select: bool = False,
        limit: int | None = None,
        max_chars: int | None = None,
        exclude_ids: list[str] | None = None,
        refresh_ids: list[str] | None = None,
    ) -> list[dict]:
        settings = self.settings()
        limit = min(
            settings.context_max_items if limit is None else limit, settings.context_max_items
        )
        capacity = min(
            settings.context_max_chars if max_chars is None else max_chars,
            settings.context_max_chars,
        )
        if limit <= 0 or capacity <= 0:
            return []
        with self.db.transaction() as tx:
            if select:
                if not activity_id or audience != self._audience(tx, activity_id):
                    raise Conflict("选入上下文必须绑定实际活动与受众")
                self.lifecycle.check_admission(tx, activity_id)
                self._assert_context(tx, activity_id)
            candidates = self.ranked_in(
                tx,
                audience,
                query,
                subjects=subjects,
                exclude_ids=exclude_ids,
                refresh_ids=refresh_ids if select else None,
                activity_id=activity_id,
            )
            selected, evidence_by_fact, size = [], {}, 0
            for row in candidates:
                sources = self.independent_roots_in(tx, row["evidence_refs"])
                # 一条消息可包含多个不同事实。同源只消除完全相同的记录，
                # 独立证据数量与使用强化继续由根来源账本计算。
                signature = fact_signature(row)
                if signature in evidence_by_fact and sources <= evidence_by_fact[signature]:
                    continue
                payload_size = len(encode(self.context_item(row)))
                if size + payload_size > capacity:
                    continue
                selected.append(row)
                row.pop("_recall_sequence")
                evidence_by_fact.setdefault(signature, set()).update(sources)
                size += payload_size
                if select:
                    tx.execute(
                        "INSERT OR IGNORE INTO "
                        "memory_selections(activity_id,memory_id,revision) "
                        "VALUES(?,?,?)",
                        (activity_id, row["id"], row["revision"]),
                    )
                if len(selected) >= limit:
                    break
            return selected

    @staticmethod
    def context_item(row: dict) -> dict:
        item = {
            key: row[key]
            for key in (
                "id",
                "revision",
                "kind",
                "subjects",
                "content",
                "confidence",
                "occurred_at",
                "valid_until",
                "source_refs",
            )
        }
        # 范围依赖保留在服务端，不作为可引用的独立事实来源提供给模型。
        item["source_refs"] = [
            key
            for key in row.get("evidence_refs", row["source_refs"])
            if not key.startswith(("activity:", "delivery:", "scope:"))
        ]
        return item

    def profile(self, subject: str, audience: str) -> dict:
        with self.db.transaction() as tx:
            rows = tx.execute(
                "SELECT id FROM memories WHERE status='active' AND tier='long' "
                "AND EXISTS (SELECT 1 FROM json_each(subjects) WHERE value=?) "
                "ORDER BY occurred_at DESC,rowid DESC",
                (subject,),
            ).fetchall()
            facts = [self._row(tx, row["id"], audience=audience) for row in rows]
            facts = [row for row in facts if self._usable(row, audience)]
            independent = self.independent_roots_in(
                tx, {ref for row in facts for ref in row["evidence_refs"]}
            )
        return {
            "subject": subject,
            "audience": audience,
            "items": [self.context_item(row) for row in facts],
            "independent_sources": len(independent),
        }

    def references(self, activity_id: str) -> list[dict]:
        return [
            {"id": row["memory_id"], "revision": row["revision"]}
            for row in self.db.rows(
                "SELECT memory_id,revision FROM memory_selections WHERE activity_id=? "
                "ORDER BY "
                "memory_id,revision",
                (activity_id,),
            )
        ]

    def retire_stale_references_in(self, tx, activity_id: str, *, only=None) -> list[str]:
        now = timestamp(self.clock.now())
        filter_ids = encode(sorted(only)) if only is not None else None
        retired = tx.execute(
            "DELETE FROM memory_selections AS s WHERE s.activity_id=? "
            "AND (? IS NULL OR s.memory_id IN (SELECT value FROM json_each(?))) AND EXISTS "
            "(SELECT 1 FROM memories m WHERE m.id=s.memory_id AND "
            "(s.revision!=m.revision OR m.status!='active' OR m.valid_from>? OR m.valid_until<=?)) "
            "RETURNING activity_id,memory_id,revision",
            (activity_id, filter_ids, filter_ids, now, now),
        ).fetchall()
        tx.executemany("INSERT OR IGNORE INTO memory_selection_history VALUES(?,?,?)", retired)
        tx.executemany(
            "DELETE FROM memory_comparisons WHERE activity_id=? AND memory_id=? AND revision=?",
            retired,
        )
        return sorted({r["memory_id"] for r in retired})

    def _historical_parents_in(self, tx, activity_id: str) -> list[dict]:
        # 共享范围的修改会在同一事务使所有历史读者失效。这里只使用范围与标识。
        return [
            dict(row)
            | {
                "use_scope": json.loads(row["use_scope"]),
                "disclosure_scope": json.loads(row["disclosure_scope"]),
            }
            for row in tx.execute(
                "SELECT m.id,m.use_scope,m.disclosure_scope,m.occurred_at,max(h.revision) "
                "AS revision FROM memory_selection_history h JOIN memories m ON m.id=h.memory_id "
                "WHERE h.activity_id=? GROUP BY m.id",
                (activity_id,),
            )
        ]

    def source_references(self, activity_id: str) -> list[str]:
        return [
            row["source_id"]
            for row in self.db.rows(
                "SELECT source_id FROM activity_sources WHERE activity_id=? ORDER BY source_id",
                (activity_id,),
            )
        ]

    def select_sources(self, activity_id: str, source_refs: list[str]) -> None:
        """原始上下文也有来源依赖，尚未提炼为记忆时同样响应遗忘。"""
        with self.db.transaction() as tx:
            self.select_sources_in(tx, activity_id, source_refs)

    def select_sources_in(
        self, tx, activity_id: str, source_refs: list[str], *, activity_versions: bool = True
    ) -> None:
        self.lifecycle.check_admission(tx, activity_id)
        self._assert_context(tx, activity_id, activity_versions=activity_versions)
        audience = self._audience(tx, activity_id)
        for source_id in set(source_refs):
            source = self._source(tx, source_id)
            if not allows(source["use_scope"], audience) or (
                audience != "@self" and not allows(source["disclosure_scope"], audience)
            ):
                raise Conflict("原始资料不允许用于当前活动")
            tx.execute(
                "INSERT OR IGNORE INTO activity_sources VALUES(?,?)", (activity_id, source_id)
            )

    def _assert_context(
        self,
        tx,
        activity_id: str,
        refs: list[dict] | None = None,
        *,
        activity_versions: bool = True,
        allow_stale_memories: bool = False,
    ) -> None:
        if getattr(self, "outreach_validator", None):
            self.outreach_validator(tx, activity_id, versions=activity_versions)
        if tx.execute(
            "WITH RECURSIVE lineage(id) AS (SELECT ? UNION SELECT a.parent_id FROM activities a "
            "JOIN lineage l ON a.id=l.id WHERE a.parent_id IS NOT NULL) "
            "SELECT 1 FROM context_invalidations x JOIN lineage l ON x.activity_id=l.id LIMIT 1",
            (activity_id,),
        ).fetchone():
            raise ContextInvalidated("当前活动引用的记忆已失效，需要新活动重新构建上下文")
        if tx.execute(
            "SELECT 1 FROM activity_sources a JOIN memory_suppression s "
            "ON a.source_id=s.source_id WHERE a.activity_id=?",
            (activity_id,),
        ).fetchone():
            raise ContextInvalidated("当前活动包含已遗忘的原始资料")
        audience = self._audience(tx, activity_id)
        if tx.execute(
            """SELECT 1 FROM activity_sources a JOIN memory_sources s ON s.id=a.source_id
               WHERE a.activity_id=:activity AND (NOT EXISTS
                   (SELECT 1 FROM json_each(s.use_scope) WHERE value IN ('*',:audience))
                   OR (:audience!='@self' AND NOT EXISTS
                   (SELECT 1 FROM json_each(s.disclosure_scope) WHERE value IN ('*',:audience))))
               LIMIT 1""",
            {"activity": activity_id, "audience": audience},
        ).fetchone():
            raise ContextInvalidated("活动中的原始资料已超出当前使用范围")
        if tx.execute(
            "WITH RECURSIVE lineage(id) AS (SELECT ? UNION SELECT p.parent_id FROM activities p "
            "JOIN lineage l ON p.id=l.id WHERE p.parent_id IS NOT NULL) "
            "SELECT 1 FROM activity_context_refs r JOIN lineage l ON l.id=r.activity_id "
            "JOIN activities a ON a.id=r.source_activity_id "
            "WHERE EXISTS (SELECT 1 FROM context_invalidations x WHERE x.activity_id=a.id) LIMIT 1",
            (activity_id,),
        ).fetchone():
            raise ContextInvalidated("引用的活动近况已变化或失效，需要重新构建上下文")
        if refs is None:
            refs = self.references(activity_id)
        for raw in refs:
            ref = MemoryRef.model_validate(raw)
            row = self._row(tx, ref.id)
            if (
                row["status"] == "forgotten"
                or not allows(row["use_scope"], audience)
                or (audience != "@self" and not allows(row["disclosure_scope"], audience))
            ):
                raise ContextInvalidated("记忆已遗忘或受众范围已变化")
            if row["revision"] != ref.revision or not self._usable(
                row, audience, review_hold=False
            ):
                if allow_stale_memories:
                    continue
                raise StaleMemoryContext(activity_id)
            if (
                activity_versions
                and not self._usable(row, audience)
                and not tx.execute(
                    "SELECT 1 FROM memory_consolidation_jobs WHERE activity_id=?", (activity_id,)
                ).fetchone()
            ):
                acknowledged = tx.execute(
                    "SELECT acknowledged_holds FROM memory_comparisons WHERE activity_id=? "
                    "AND memory_id=? AND revision=?",
                    (activity_id, row["id"], row["revision"]),
                ).fetchone()
                if not acknowledged or not self._review_holds(row, audience) <= set(
                    json.loads(acknowledged[0])
                ):
                    raise StaleActivityContext(activity_id)
        if activity_versions:
            if tx.execute(
                "SELECT 1 FROM curiosity_selections s JOIN curiosity_questions q ON q.plan_"
                "id=s.question_id "
                "WHERE s.activity_id=? AND s.historical=0 AND s.revision!=q.revision LIMIT 1",
                (activity_id,),
            ).fetchone():
                raise StaleActivityContext(activity_id)
            if tx.execute(
                "SELECT 1 FROM activity_commitment_refs r JOIN activity_plans p "
                "ON p.activity_id=r.plan_id "
                "WHERE r.activity_id=? AND r.historical=0 AND "
                "(r.terms_revision!=p.terms_revision OR "
                "r.feedback_revision!=p.feedback_revision) LIMIT 1",
                (activity_id,),
            ).fetchone():
                raise StaleActivityContext(activity_id)
            stale = tx.execute(
                "WITH RECURSIVE lineage(id) AS (SELECT ? UNION SELECT p.parent_id "
                "FROM activities p "
                "JOIN lineage l ON p.id=l.id WHERE p.parent_id IS NOT NULL) "
                "SELECT r.activity_id FROM activity_context_refs r JOIN lineage l "
                "ON l.id=r.activity_id JOIN activities a ON a.id=r.source_activity_id "
                "WHERE r.historical=0 AND a.version!=r.source_version LIMIT 1",
                (activity_id,),
            ).fetchone()
            if stale:
                raise StaleActivityContext(stale[0])

    def assert_context(
        self,
        activity_id: str,
        refs: list[dict] | None = None,
        *,
        activity_versions: bool = True,
        allow_stale_memories: bool = False,
    ) -> None:
        with self.db.transaction() as tx:
            self._assert_context(
                tx,
                activity_id,
                refs,
                activity_versions=activity_versions,
                allow_stale_memories=allow_stale_memories,
            )

    def select_refs(self, activity_id: str, refs: list[dict]) -> None:
        with self.db.transaction() as tx:
            self.lifecycle.check_admission(tx, activity_id)
            self._select_refs_in(tx, activity_id, refs)

    def _select_refs_in(self, tx, activity_id: str, refs: list[dict]) -> None:
        self._assert_context(tx, activity_id, refs)
        tx.executemany(
            "INSERT OR IGNORE INTO memory_selections(activity_id,memory_id,revision) VALUES(?,?,?)",
            [(activity_id, ref["id"], ref["revision"]) for ref in refs],
        )

    def _current_history_fact(self, tx, memory_id, audience):
        row = self._row(tx, memory_id, audience=audience)
        visited = set()
        while row["status"] == "superseded" and row["superseded_by"]:
            if (
                row["id"] in visited
                or not allows(row["use_scope"], audience)
                or not allows(row["disclosure_scope"], audience)
            ):
                return None
            visited.add(row["id"])
            row = self._row(tx, row["superseded_by"], audience=audience)
        return row if self._usable(row, audience) else None

    def bind_history_event_in(self, tx, activity_id: str, source_ref: str, fact_offset: int):
        """选入旧原话时一并绑定事实版本。已有修订时只返回仍适用的当前记录。"""
        self.select_sources_in(tx, activity_id, [source_ref])
        audience = self._audience(tx, activity_id)
        selected, show_current, next_page = self.history_event_facts_in(
            tx, audience, source_ref, fact_offset
        )
        if selected:
            refs = [{"id": row["id"], "revision": row["revision"]} for row in selected]
            self._select_refs_in(tx, activity_id, refs)
        return [self.context_item(row) for row in selected] if show_current else [], next_page

    def history_event_facts_in(self, tx, audience, source_ref, fact_offset=0, *, limit=4):
        """查明一段原话在该会话的当前说法。仅供预览时不登记使用或读者。"""
        linked = tx.execute(
            "SELECT memory_id FROM memory_evidence WHERE source_id=? AND role!='scope' "
            "ORDER BY memory_id",
            (source_ref,),
        )
        selected, seen = [], set()
        next_page, revised = None, False
        for link in linked:
            row = self._current_history_fact(tx, link[0], audience)
            if row is None:
                # 原话可能混有过期、待核对或越权的事实，只能展示其他有效条目。
                revised = True
                continue
            revised |= row["id"] != link[0] or row["revision"] != 1
            if row["id"] in seen:
                continue
            seen.add(row["id"])
            if len(seen) <= fact_offset:
                continue
            if len(selected) == limit:
                next_page = fact_offset + len(selected)
                break
            selected.append(row)
        if not selected and (revised or fact_offset):
            raise NotFound("该段材料已不可用")
        return selected, bool(revised or fact_offset or next_page or len(selected) > 4), next_page

    def invalidate_context(self, activity_id: str, reason: str) -> None:
        with self.db.transaction() as tx:
            self._invalidate_activities(tx, {activity_id}, reason)

    def inherit_context_in(
        self, tx, source_id: str, target_id: str, *, output: bool = False
    ) -> None:
        """派生计划和后续执行继承实际读过的全部资料，不能重新指定可见范围。"""
        self._assert_context(tx, source_id)
        if source_id == target_id:
            return
        checkpoint = json.loads(
            tx.execute(
                "SELECT checkpoint FROM activities WHERE id=?",
                (source_id,),
            ).fetchone()[0]
        ).get("agent", {})
        if (output or (isinstance(checkpoint, dict) and checkpoint.get("messages"))) and not (
            isinstance(checkpoint, dict) and checkpoint.get("scope_provenance")
        ):
            # 旧检查点没有完整的意图来源标记，历史材料按原会话保守继承。
            self._inherit_activity_scope_in(tx, source_id, target_id)
        audience = self._audience(tx, target_id)
        references = self.references(source_id)
        sources = self.source_references(source_id)
        for ref in references:
            item = self._row(tx, ref["id"])
            if item["revision"] != ref["revision"] or not self._usable(item, audience):
                raise ContextInvalidated("目标的记忆依据不允许用于当前会话")
        for item in self._historical_parents_in(tx, source_id):
            if not allows(item["use_scope"], audience) or (
                audience != "@self" and not allows(item["disclosure_scope"], audience)
            ):
                raise ContextInvalidated("原活动接触过的资料不允许用于当前会话")
        for source in sources:
            item = self._source(tx, source)
            if not allows(item["use_scope"], audience) or (
                audience != "@self" and not allows(item["disclosure_scope"], audience)
            ):
                raise ContextInvalidated("目标的来源不允许用于当前会话")
        # 全部校验后再写，调用方跳过无效候选时不会留下半份依赖。
        tx.execute(
            "INSERT OR IGNORE INTO memory_selection_history "
            "SELECT ?,memory_id,revision FROM memory_selection_history WHERE activity_id=?",
            (target_id, source_id),
        )
        tx.executemany(
            "INSERT OR IGNORE INTO memory_selections(activity_id,memory_id,revision) VALUES(?,?,?)",
            [(target_id, ref["id"], ref["revision"]) for ref in references],
        )
        tx.executemany(
            "INSERT OR IGNORE INTO activity_sources VALUES(?,?)",
            [(target_id, source) for source in sources],
        )
        for ref in tx.execute(
            "SELECT source_activity_id,source_version FROM activity_context_refs "
            "WHERE activity_id=?",
            (source_id,),
        ).fetchall():
            if ref["source_activity_id"] == target_id:
                continue
            tx.execute(
                "INSERT OR IGNORE INTO activity_context_refs VALUES(?,?,?,1)",
                (target_id, ref["source_activity_id"], ref["source_version"]),
            )

        tx.execute(
            "INSERT OR IGNORE INTO activity_commitment_refs "
            "SELECT ?,plan_id,terms_revision,feedback_revision,1 FROM activity_commitment_refs "
            "WHERE activity_id=? AND plan_id!=?",
            (target_id, source_id, target_id),
        )

        tx.execute(
            "INSERT OR IGNORE INTO curiosity_selections SELECT ?,question_id,revision,1 "
            "FROM curiosity_selections WHERE activity_id=? AND question_id!=?",
            (target_id, source_id, target_id),
        )

    def select_activity_in(self, tx, source_id: str, target_id: str, version: int) -> None:
        """工作近况是带版本的状态资料；复制依赖但不把意图登记为独立事实来源。"""
        if source_id == target_id:
            raise Conflict("活动不能引用自己的近况快照")
        source = tx.execute("SELECT * FROM activities WHERE id=?", (source_id,)).fetchone()
        target = tx.execute("SELECT * FROM activities WHERE id=?", (target_id,)).fetchone()
        if not source or not target:
            raise NotFound("活动不存在")
        if source["version"] != version or source["conversation_id"] != target["conversation_id"]:
            raise ContextInvalidated("活动近况的版本或受众不匹配")
        existing = tx.execute(
            "SELECT source_version,historical FROM activity_context_refs "
            "WHERE activity_id=? AND source_activity_id=?",
            (target_id, source_id),
        ).fetchone()
        if existing and not existing["historical"] and existing["source_version"] != version:
            raise ContextInvalidated("本轮选入的活动近况已经变化")
        self.inherit_context_in(tx, source_id, target_id)
        self.select_activity_scope_in(tx, source_id, target_id)
        tx.execute(
            "INSERT INTO activity_context_refs VALUES(?,?,?,0) "
            "ON CONFLICT(activity_id,source_activity_id) DO UPDATE SET "
            "source_version=excluded.source_version,historical=0",
            (target_id, source_id, version),
        )

    def select_activity_scope_in(self, tx, source_id: str, target_id: str) -> None:
        """意图和进度限制派生范围及遗忘传播，但不能伪装成独立事实证据。"""
        self.lifecycle.check_admission(tx, target_id)
        self._inherit_activity_scope_in(tx, source_id, target_id)

    def _inherit_activity_scope_in(self, tx, source_id: str, target_id: str) -> None:
        """保存已确认的同受众范围依赖，也可用于尚未运行的持久目标。"""
        self._assert_context(tx, source_id, activity_versions=False)
        self._assert_context(tx, target_id, activity_versions=False)
        source = tx.execute("SELECT * FROM activities WHERE id=?", (source_id,)).fetchone()
        if not source or self._audience(tx, target_id) != (source["conversation_id"] or "@self"):
            raise ContextInvalidated("活动意图不属于当前受众")
        key = "activity:" + source_id
        if tx.execute("SELECT 1 FROM memory_suppression WHERE source_id=?", (key,)).fetchone():
            raise ContextInvalidated("活动来源已被遗忘，不能通过更新进度重新引入")
        scope = encode([source["conversation_id"] or "@self"])
        tx.execute(
            "INSERT OR IGNORE INTO memory_sources VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                key,
                "context",
                "operator" if source["origin"] == "operator" else "self",
                source["conversation_id"],
                scope,
                scope,
                source["created_at"],
                0,
                None,
                timestamp(self.clock.now()),
            ),
        )
        tx.execute("INSERT OR IGNORE INTO activity_sources VALUES(?,?)", (target_id, key))
        # 让范围来源的遗忘同时到达拥有该目标的活动，不随版本变化换一个根来源。
        tx.execute("INSERT OR IGNORE INTO activity_sources VALUES(?,?)", (source_id, key))

    def select_delivery_scope_in(self, tx, delivery_id: str, target_id: str) -> None:
        row = tx.execute("SELECT * FROM deliveries WHERE id=?", (delivery_id,)).fetchone()
        if (
            not row
            or row["status"] != "sent"
            or row["conversation_id"] != self._audience(tx, target_id)
        ):
            raise ContextInvalidated("历史回复不属于当前会话或尚未确认发送")
        key = "delivery:" + delivery_id
        if tx.execute("SELECT 1 FROM memory_suppression WHERE source_id=?", (key,)).fetchone():
            raise ContextInvalidated("历史回复来源已被遗忘")
        scope = encode([row["conversation_id"]])
        tx.execute(
            "INSERT OR IGNORE INTO memory_sources VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                key,
                "context",
                "self",
                row["conversation_id"],
                scope,
                scope,
                row["sent_at"] or row["updated_at"],
                0,
                None,
                timestamp(self.clock.now()),
            ),
        )
        self.select_sources_in(tx, target_id, [key])

    def claim_use(self, activity_id: str, memory_ids: list[str], purpose: str) -> None:
        if not purpose or len(purpose) > 500:
            raise ValueError("使用记忆需要简短用途")
        with self.db.transaction() as tx:
            self.lifecycle.check_admission(tx, activity_id)
            self._assert_context(tx, activity_id)
            for key in set(memory_ids):
                changed = tx.execute(
                    "UPDATE memory_selections SET claimed_purpose=? WHERE activity_id=? "
                    "AND "
                    "memory_id=?",
                    (purpose, activity_id, key),
                ).rowcount
                if not changed:
                    raise Conflict("只能标记本轮实际选入上下文的记忆")

    def _available_use_triggers_in(self, tx, row, root_id, triggers):
        roots = self.independent_roots_in(tx, row["evidence_refs"])
        refs = set(row["evidence_refs"])
        documents = [root for root in roots if root.startswith("document:")]
        if documents:
            refs.update(
                r[0]
                for r in tx.execute(
                    "SELECT id FROM memory_sources WHERE kind='tool_report' AND actor_id IN "
                    "(SELECT value FROM json_each(?))",
                    (encode(documents),),
                )
            )
        by_trigger, in_root = defaultdict(set), set()
        for earlier in tx.execute(
            "SELECT DISTINCT t.root_id,t.trigger_source_id,s.id,s.kind,s.actor_id "
            "FROM memory_evidence e JOIN memory_sources s ON s.id=e.source_id "
            "JOIN memory_use_triggers t ON t.memory_id=e.memory_id WHERE e.source_id IN "
            "(SELECT value FROM json_each(?)) AND s.independent AND e.role!='scope' AND "
            "(t.root_id=? OR t.trigger_source_id IN (SELECT value FROM json_each(?)))",
            (encode(sorted(refs)), root_id, encode(triggers)),
        ):
            basis = self.independent_key(earlier)
            by_trigger[earlier["trigger_source_id"]].add(basis)
            if earlier["root_id"] == root_id:
                in_root.add(basis)
        return [
            trigger
            for trigger in triggers
            if trigger not in row["source_refs"] and roots - in_root - by_trigger[trigger]
        ]

    def commit_uses(self, activity_id: str) -> int:
        settings, now = self.settings(), timestamp(self.clock.now())
        with self.db.transaction() as tx:
            state = tx.execute("SELECT phase,paused FROM characters WHERE id='main'").fetchone()
            if state["phase"] == "sleeping" or state["paused"]:
                return 0
            self._assert_context(tx, activity_id)
            activity = tx.execute("SELECT * FROM activities WHERE id=?", (activity_id,)).fetchone()
            delivered = tx.execute(
                "SELECT 1 FROM deliveries WHERE activity_id=? AND status='sent'", (activity_id,)
            ).fetchone()
            result = json.loads(activity["checkpoint"]).get("agent", {}).get("result")
            if activity["conversation_id"] and not delivered:
                return 0
            if not activity["conversation_id"] and (
                activity["status"] != "completed" or not result
            ):
                return 0
            triggers = []
            for event_id in stored_event_ids(self.db, activity):
                source = self._source(tx, "event:" + event_id)
                if (
                    source["conversation_id"] == activity["conversation_id"]
                    and source["independent"]
                ):
                    triggers.append(source["id"])
            if not triggers:
                return 0
            applied = 0
            confirmed_ids = []
            for selection in tx.execute(
                "SELECT s.* FROM memory_selections s WHERE s.activity_id=? AND s.claimed_purpose "
                "IS NOT NULL ORDER BY EXISTS(SELECT 1 FROM memory_derivations d WHERE "
                "d.child_id=s.memory_id AND d.kind='content'),s.rowid",
                (activity_id,),
            ).fetchall():
                row = self._row(tx, selection["memory_id"])
                already = tx.execute(
                    "SELECT 1 FROM memory_uses WHERE memory_id=? AND revision=? AND root_id=?",
                    (row["id"], row["revision"], activity["root_id"]),
                ).fetchone()
                if already:
                    continue
                available = self._available_use_triggers_in(tx, row, activity["root_id"], triggers)
                if not available:
                    continue
                since = timestamp(self.clock.now() - timedelta(hours=24))
                paid = tx.execute(
                    "SELECT coalesce(sum(reward),0) FROM memory_uses WHERE memory_id=? AND "
                    "used_at>=?",
                    (row["id"], since),
                ).fetchone()[0]
                activation = self._activation(row, settings)
                reward = max(
                    0,
                    min(
                        settings.use_reward,
                        settings.daily_reward_limit - paid,
                        settings.activation_cap - activation,
                    ),
                )
                tx.execute(
                    "INSERT INTO memory_uses VALUES(?,?,?,?,?,?,?)",
                    (
                        row["id"],
                        row["revision"],
                        activity["root_id"],
                        available[0],
                        selection["claimed_purpose"],
                        reward,
                        now,
                    ),
                )
                confirmed_ids.append(row["id"])
                # 一批输入整体消耗，即使今天已达强化上限，也不能明天重放刷分。
                tx.executemany(
                    "INSERT OR IGNORE INTO memory_use_triggers VALUES(?,?,?,?)",
                    [
                        (row["id"], row["revision"], source, activity["root_id"])
                        for source in triggers
                    ],
                )
                if reward == 0:
                    continue
                until = timestamp(self.clock.now() + timedelta(hours=settings.protected_hours))
                if row["valid_until"]:
                    until = min(until, row["valid_until"])
                tx.execute(
                    "UPDATE memories SET "
                    "activation=?,activation_at=?,last_used_at=?,bucket=CASE "
                    "WHEN tier='recent' THEN 'protected' ELSE bucket "
                    "END,protected_until=? WHERE "
                    "id=?",
                    (activation + reward, now, now, until, row["id"]),
                )
                applied += 1
            self._maintain(tx)
            audit(
                tx,
                "memory.use_committed",
                activity_id,
                {"rewards": applied, "confirmed_ids": confirmed_ids},
                now,
            )
            return applied
