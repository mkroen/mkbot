"""核对候选与现有记忆的依据，由管理员决定哪些记录继续有效。"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Literal
from uuid import uuid4

from pydantic import Field, model_validator

from mkbot.domain.errors import Conflict, NotFound
from mkbot.domain.models import StrictModel
from mkbot.memory.consolidation_contracts import MemoryComparison
from mkbot.memory.contracts import MemoryProposal, MemoryRef
from mkbot.memory.retrieval import match, terms
from mkbot.memory.service import intersection
from mkbot.runtime.clock import timestamp
from mkbot.runtime.lifecycle import audit
from mkbot.storage.database import encode

if TYPE_CHECKING:
    from mkbot.runtime.kernel import Kernel


class ReviewRequest(StrictModel):
    candidate_id: str = Field(min_length=1, max_length=100)
    candidate_revision: int = Field(ge=1)
    existing_id: str = Field(min_length=1, max_length=100)
    existing_revision: int = Field(ge=1)
    additional_existing: list[MemoryRef] = Field(default_factory=list)
    relation: Literal["equivalent", "conflict", "update"] = "conflict"
    reason: str = Field(min_length=1, max_length=1000)


class ReviewVersions(StrictModel):
    expected_revision: int = Field(ge=1)
    candidate_revision: int = Field(ge=1)
    existing_revision: int = Field(ge=1)


class ReviewResolution(ReviewVersions):
    decision: Literal["keep_existing", "keep_both", "replace", "merge"]
    reason: str = Field(min_length=1, max_length=1000)
    merged_content: str | None = Field(default=None, max_length=8000)
    additional_existing: list[MemoryRef] = Field(default_factory=list)
    retain_ids: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def explanation(self):
        if not self.reason.strip():
            raise ValueError("处理记忆分歧需要说明依据")
        if self.decision == "merge" and not (self.merged_content or "").strip():
            raise ValueError("合并时需要填写核实后的完整记忆")
        return self


class ReviewReopen(ReviewVersions):
    """重新核对原先自动判定同义的两条记录。"""


class ReviewCurrentComparison(ReviewVersions):
    existing_id: str | None = None
    current_id: str = Field(min_length=1, max_length=100)
    current_revision: int = Field(ge=1)


class MemoryReview:
    def __init__(self, kernel: Kernel) -> None:
        self.k, self.db, self.clock = kernel, kernel.db, kernel.clock

    def _specialized(self, tx, memory_id: str) -> bool:
        return bool(
            tx.execute(
                "SELECT 1 FROM relationship_changes WHERE memory_id=? UNION ALL "
                "SELECT 1 FROM affect_changes WHERE memory_id=? LIMIT 1",
                (memory_id, memory_id),
            ).fetchone()
        )

    def comparisons(self, activity: dict, sources: list[dict], settings) -> list[dict]:
        if (
            not settings.compare_existing
            or not settings.comparison_max_items
            or not settings.comparison_max_chars
        ):
            return []
        audience = activity["conversation_id"] or "@self"
        subjects = {"self"} | {item.get("subject_id") for item in sources if item.get("subject_id")}
        query = "\n".join(item.get("text") or encode(item.get("result", {})) for item in sources)
        query_terms = terms(query)
        with self.db.transaction() as tx:
            prior = {item["id"] for item in self.k.memory.references(activity["id"])}
            rows = []
            for key in tx.execute(
                "SELECT id,rowid AS sequence FROM memories "
                "WHERE status='active' AND tier IN ('recent','long')"
            ):
                row = self.k.memory._row(tx, key["id"])
                if (
                    not set(row["subjects"]) <= subjects
                    or self._specialized(tx, row["id"])
                    or not self.k.memory._usable(row, audience, review_hold=False)
                ):
                    continue
                score = match(row["content"], query, query_terms)["relevance"]
                rows.append((score, row["importance"], row["occurred_at"], key["sequence"], row))
            rows.sort(key=lambda item: item[:4], reverse=True)
            selected, size = [], 0
            for *_, row in rows:
                item = self.k.memory.context_item(row)
                item.pop("source_refs")
                item["under_review"] = not self.k.memory._usable(row, audience)
                length = len(encode(item))
                if size + length > settings.comparison_max_chars:
                    continue
                self.k.memory._assert_context(
                    tx, activity["id"], [{"id": row["id"], "revision": row["revision"]}]
                )
                tx.execute(
                    "INSERT OR IGNORE INTO memory_comparisons"
                    "(activity_id,memory_id,revision,scope_only) VALUES(?,?,?,?)",
                    (activity["id"], row["id"], row["revision"], int(row["id"] not in prior)),
                )
                tx.execute(
                    "INSERT OR IGNORE INTO memory_selections(activity_id,memory_id,revision) "
                    "VALUES(?,?,?)",
                    (activity["id"], row["id"], row["revision"]),
                )
                selected.append(item)
                size += length
                if len(selected) >= settings.comparison_max_items:
                    break
            return selected

    def scope_only_ids(self, tx, activity_id: str) -> set[str]:
        return {
            row[0]
            for row in tx.execute(
                "SELECT memory_id FROM memory_comparisons WHERE activity_id=? AND scope_only=1",
                (activity_id,),
            )
        }

    def validate_comparison(
        self, activity_id: str, comparison: MemoryComparison, subjects: list[str], kind: str
    ) -> None:
        with self.db.transaction() as tx:
            supplied = tx.execute(
                "SELECT revision FROM memory_comparisons WHERE activity_id=? AND memory_id=?",
                (activity_id, comparison.memory_id),
            ).fetchone()
            if not supplied or supplied[0] != comparison.revision:
                raise ValueError("只能比较本批提供的记忆及版本")
            existing = self.k.memory._row(tx, comparison.memory_id)
            if existing["revision"] != comparison.revision or existing["status"] != "active":
                raise Conflict("比较的旧记忆已经变化")
            if existing["subjects"] != subjects:
                raise ValueError("关联比较必须是同一人物集合")

    def _members(self, tx, key: str) -> list[dict]:
        membership = tx.execute(
            "SELECT review_id FROM memory_review_members WHERE member_id=?", (key,)
        ).fetchone()
        root = membership[0] if membership else key
        rows = tx.execute(
            "SELECT r.*,coalesce(m.retained,0) AS retained FROM memory_reviews r "
            "LEFT JOIN memory_review_members m ON m.member_id=r.id "
            "WHERE r.id IN (SELECT ? UNION ALL SELECT member_id FROM memory_review_members "
            "WHERE review_id=?) ORDER BY r.id!=?,r.rowid",
            (root, root, root),
        ).fetchall()
        if not rows:
            raise NotFound("记忆核对记录不存在")
        return [dict(row) for row in rows]

    def open_in(
        self,
        tx,
        candidate_id: str,
        comparisons: list[MemoryComparison],
        *,
        activity_id: str | None,
        auto_deduplicate: bool,
        append_to: str | None = None,
        prepare_candidate: bool = False,
    ) -> dict:
        members = self._members(tx, append_to) if append_to else []
        ids = [r["existing_id"] for r in members] + [c.memory_id for c in comparisons]
        if not comparisons or candidate_id in ids or len(ids) != len(set(ids)):
            raise ValueError("请选择不同的旧记录，每条记忆只能列入一次")
        candidate = self.k.memory._row(tx, candidate_id)
        records = [self.k.memory._row(tx, c.memory_id) for c in comparisons]
        for old, comparison in zip(records, comparisons, strict=True):
            if old["revision"] != comparison.revision or old["status"] != "active":
                raise Conflict("旧记忆版本或状态已经变化")
            if candidate["subjects"] != old["subjects"]:
                raise ValueError("比较双方需要相同人物")
            if self._specialized(tx, old["id"]):
                raise Conflict("人物关系和感受依据请在相应管理页面调整")
        if prepare_candidate:
            self._prepare_candidate(tx, candidate, records)
            candidate = self.k.memory._row(tx, candidate_id)
        opened = [
            self._open_pair(
                tx,
                candidate,
                old,
                comparison,
                activity_id=activity_id,
                auto_deduplicate=auto_deduplicate and len(ids) == 1,
            )
            for old, comparison in zip(records, comparisons, strict=True)
        ]
        if len(ids) == 1:
            return opened[0]
        root = members[0]["id"] if members else opened[0]["id"]
        tx.executemany(
            "INSERT OR IGNORE INTO memory_review_members(member_id,review_id) VALUES(?,?)",
            [(row["id"], root) for row in [*members, *opened]],
        )
        if members:
            tx.execute(
                "UPDATE memory_reviews SET revision=?,candidate_revision="
                "(SELECT revision FROM memories WHERE id=?) WHERE id IN "
                "(SELECT member_id FROM memory_review_members WHERE review_id=?)",
                (members[0]["revision"] + 1, candidate_id, root),
            )
            audit(
                tx,
                "memory.review_extended",
                root,
                {"added": [c.memory_id for c in comparisons]},
                timestamp(self.clock.now()),
            )
        return {"id": root, "status": "pending"}

    def _open_pair(
        self,
        tx,
        candidate: dict,
        existing: dict,
        comparison: MemoryComparison,
        *,
        activity_id: str | None,
        auto_deduplicate: bool,
    ) -> dict:
        candidate_id = candidate["id"]
        same = all(
            candidate[key] == existing[key]
            for key in ("kind", "use_scope", "disclosure_scope", "valid_until", "confidence")
        )
        duplicate = (
            auto_deduplicate
            and comparison.relation == "equivalent"
            and same
            and (
                candidate["kind"] != "experience"
                or candidate["occurred_at"] == existing["occurred_at"]
            )
            and self.k.memory._usable(
                existing,
                self.k.memory._audience(tx, activity_id)
                if activity_id
                else existing["origin_scope"],
            )
        )
        now, key = timestamp(self.clock.now()), str(uuid4())
        if duplicate:
            tx.execute(
                "UPDATE memories SET status='superseded',superseded_by=?,"
                "revision=revision+1,updated_at=? WHERE id=?",
                (existing["id"], now, candidate_id),
            )
            self.k.memory._version(tx, candidate_id)
        tx.execute(
            "INSERT INTO memory_reviews(id,activity_id,candidate_id,candidate_revision,"
            "existing_id,existing_revision,relation,reason,status,created_at,"
            "resolved_at,result_id) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                key,
                activity_id,
                candidate_id,
                candidate["revision"] + int(duplicate),
                existing["id"],
                existing["revision"],
                comparison.relation,
                comparison.reason,
                "deduplicated" if duplicate else "pending",
                now,
                now if duplicate else None,
                existing["id"] if duplicate else None,
            ),
        )
        audit(
            tx,
            "memory.review_opened",
            key,
            {"relation": comparison.relation, "automatic_duplicate": duplicate},
            now,
        )
        return {"id": key, "status": "deduplicated" if duplicate else "pending"}

    def _proposal_basis(self, tx, row: dict, compared: dict[str, dict]) -> tuple:
        attributes = (
            "kind",
            "subjects",
            "content",
            "tier",
            "origin_scope",
            "use_scope",
            "disclosure_scope",
            "confidence",
            "importance",
            "occurred_at",
            "valid_from",
            "valid_until",
        )
        # 范围快照名含本条候选的编号，其父记录、版本和角色才是实际依据。
        prefix = f"scope:{row['id']}:"
        # 已读旧项原先可能只是随上下文带入的范围来源。明确列作比较后，
        # 同一约束会用该旧项的版本快照表示。合并时实际保留每个比较父项。
        comparison_scopes = {key for old in compared.values() for key in old["source_refs"]}
        comparison_scopes.update(
            f"{prefix}{old['id']}:{old['revision']}" for old in compared.values()
        )
        sources = {
            (key.startswith(prefix), key.removeprefix(prefix), role)
            for key, role in row["source_roles"].items()
            if role != "scope" or key not in comparison_scopes
        }
        parents = {
            tuple(parent)
            for parent in tx.execute(
                "SELECT parent_id,kind FROM memory_derivations WHERE child_id=?", (row["id"],)
            )
            if parent["kind"] != "scope" or parent["parent_id"] not in compared
        }
        return tuple(row[name] for name in attributes), sources, parents

    def _matching_update(self, tx, fresh, previous, records):
        matches = []
        requested = set(records)
        for review in previous:
            members = self._members(tx, review["id"])
            compared = dict(records)
            for member in members:
                key = member["existing_id"]
                old = compared.get(key) or self.k.memory._row(tx, key)
                if (
                    member["relation"] != "update"
                    or old["status"] != "active"
                    or member["existing_revision"] != old["revision"]
                ):
                    break
                compared[key] = old
            else:
                prior = self.k.memory._row(tx, review["candidate_id"])
                if self._proposal_basis(tx, prior, compared) != self._proposal_basis(
                    tx, fresh, compared
                ):
                    continue
                existing = {m["existing_id"] for m in members}
                matches.append((review["id"], prior, requested - existing))
        covered = [m for m in matches if not m[2]]
        choices = covered or matches
        if len(choices) > 1:
            raise Conflict("同一陈述已有多项待核对记录，请先核实原来的核对项")
        return choices[0] if choices else None

    def propose_update(
        self, activity_id: str | None, proposal: MemoryProposal, *, operator: bool = False
    ) -> dict:
        with self.db.transaction() as tx:
            refs = [
                MemoryRef(id=proposal.supersedes, revision=proposal.expected_revision),
                *proposal.additional_updates,
            ]
            selected = {}
            if activity_id:
                self.k.lifecycle.check_admission(tx, activity_id)
                self.k.memory._assert_context(tx, activity_id)
                selected = {r["id"]: r["revision"] for r in self.k.memory.references(activity_id)}
            records = {}
            old_evidence = set()
            for ref in refs:
                existing = self.k.memory._row(tx, ref.id)
                if existing["revision"] != ref.revision or (
                    not operator and selected.get(ref.id) != ref.revision
                ):
                    raise Conflict("更新只能关联本活动实际读过的记忆及版本，请先召回核对")
                if self._specialized(tx, ref.id):
                    raise Conflict("人物关系和感受记录请使用对应能力调整")
                old_evidence.update(existing["evidence_refs"])
                records[ref.id] = existing
            explicit_roots = set()
            for ref in proposal.source_refs:
                roots = (
                    self.k.memory._row(tx, ref[7:])["evidence_refs"]
                    if ref.startswith("memory:")
                    else [ref]
                )
                explicit_roots.update(self.k.memory.independent_roots_in(tx, roots))
            new_roots = explicit_roots - self.k.memory.independent_roots_in(tx, old_evidence)
            if not new_roots:
                raise Conflict("更新需要新的独立陈述，不能只改写旧记忆")
            previous = tx.execute(
                "SELECT r.id,r.candidate_id FROM memory_reviews r "
                "JOIN memories c ON c.id=r.candidate_id "
                "WHERE r.activity_id=? AND r.status='pending' AND c.status='pending' "
                "AND r.candidate_revision=c.revision AND c.kind=? AND c.subjects=? AND c.content=? "
                "AND r.id NOT IN (SELECT member_id FROM memory_review_members "
                "WHERE member_id!=review_id) "
                "ORDER BY r.rowid",
                (activity_id, proposal.kind, encode(proposal.subjects), proposal.content),
            ).fetchall()
            if previous:
                tx.execute("SAVEPOINT pending_proposal")
            scope_only = self.k.memory._descendants(tx, set(records), include_scope=False)
            candidate_id = self.k.memory._propose(
                tx,
                proposal.model_copy(
                    update={
                        "supersedes": None,
                        "expected_revision": None,
                        "additional_updates": [],
                    }
                ),
                activity_id=activity_id,
                operator=operator,
                pending=True,
                scope_only_ids=scope_only,
                scope_only_sources=old_evidence,
            )
            append_to = None
            if previous:
                match = self._matching_update(
                    tx, self.k.memory._row(tx, candidate_id), previous, records
                )
                if match:
                    append_to, prior, missing = match
                    tx.execute("ROLLBACK TO pending_proposal")
                    tx.execute("RELEASE pending_proposal")
                    if not missing:
                        return prior | {"review_id": append_to}
                    candidate_id = prior["id"]
                    refs = [r for r in refs if r.id in missing]
                else:
                    tx.execute("RELEASE pending_proposal")
            opened = self.open_in(
                tx,
                candidate_id,
                [
                    MemoryComparison(
                        memory_id=ref.id,
                        revision=ref.revision,
                        relation="update",
                        reason="主会话提出新的陈述，建议更新已有记忆",
                    )
                    for ref in refs
                ],
                activity_id=activity_id,
                auto_deduplicate=False,
                append_to=append_to,
                prepare_candidate=operator or append_to is not None,
            )
        self.k.notify()
        return self.k.memory.get(candidate_id) | {"review_id": opened["id"]}

    def _current_replacement(self, tx, candidate: dict, existing: dict) -> dict | None:
        if candidate["status"] != "pending" or existing["status"] != "superseded":
            return None
        now = timestamp(self.clock.now())
        if candidate["valid_from"] > now or (
            candidate["valid_until"] and candidate["valid_until"] <= now
        ):
            return None
        # 多次更正可以跨过多个旧版本。UNION 也能终止不完整历史中的环。
        row = tx.execute(
            "WITH RECURSIVE chain(id,status,next_id) AS ("
            "SELECT id,status,superseded_by FROM memories WHERE id=? UNION "
            "SELECT m.id,m.status,m.superseded_by FROM memories m JOIN chain c ON m.id=c.next_id "
            "WHERE c.status='superseded') SELECT id FROM chain WHERE status='active'",
            (existing["id"],),
        ).fetchone()
        if row is None:
            return None
        current = self.k.memory._row(tx, row["id"])
        if (
            current["subjects"] != candidate["subjects"]
            or current["valid_from"] > now
            or (current["valid_until"] and current["valid_until"] <= now)
            or self._specialized(tx, current["id"])
            or current["id"] in self.k.memory._descendants(tx, [candidate["id"]])
        ):
            return None
        try:
            intersection([candidate["use_scope"], current["use_scope"]])
            intersection([candidate["disclosure_scope"], current["disclosure_scope"]])
        except Conflict:
            return None
        return current

    def detail(self, key: str) -> dict:
        with self.db.transaction() as tx:
            members = self._members(tx, key)
            item = members[0]
            candidate = self.k.memory._row(tx, item["candidate_id"])
            records = [self.k.memory._row(tx, m["existing_id"]) for m in members]
            stale = item["status"] == "pending" and (
                candidate["revision"] != item["candidate_revision"]
                or candidate["status"] != "pending"
                or any(
                    old["revision"] != member["existing_revision"] or old["status"] != "active"
                    for member, old in zip(members, records, strict=True)
                )
            )
            private_cleared = any(
                record["status"] == "forgotten" for record in [candidate, *records]
            )
            if private_cleared:
                item["reason"] = item["resolution_reason"] = ""
            targets = []
            for member, old in zip(members, records, strict=True):
                targets.append(
                    {
                        "memory": old,
                        "existing_revision": member["existing_revision"],
                        "relation": member["relation"],
                        "reason": "" if private_cleared else member["reason"],
                        "retained": bool(member["retained"]),
                        "current_replacement": self._current_replacement(tx, candidate, old)
                        if stale
                        else None,
                        "comparison_history": []
                        if private_cleared
                        else [
                            dict(previous)
                            for previous in tx.execute(
                                "SELECT v.memory_id,v.revision,a.occurred_at, "
                                "substr(json_extract(v.snapshot,'$.content'),1,200) AS content "
                                "FROM audit a JOIN memory_versions v "
                                "ON v.memory_id=json_extract(a.data,'$.previous_id') "
                                "AND v.revision=json_extract(a.data,'$.previous_revision') "
                                "JOIN memories m ON m.id=v.memory_id "
                                "WHERE a.entity_id=? AND a.event_type='memory.review_retargeted' "
                                "AND m.status!='forgotten' ORDER BY a.seq",
                                (member["id"],),
                            )
                        ],
                    }
                )
            old_ids = [old["id"] for old in records]
            if item["status"] == "keep_existing":
                result_ids = old_ids
            else:
                result_ids = [item["result_id"]] if item["result_id"] else []
                result_ids.extend(t["memory"]["id"] for t in targets if t["retained"])
            if item["status"] == "keep_both":
                result_ids = [*old_ids, candidate["id"]]
            return item | {
                "candidate": candidate,
                "existing": records[0],
                "targets": targets,
                "result_ids": result_ids,
                "stale": stale,
                "current_replacement": targets[0]["current_replacement"],
                "comparison_history": targets[0]["comparison_history"],
                "result": self.k.memory._row(tx, item["result_id"]) if item["result_id"] else None,
            }

    def list(self, status: str = "pending", offset: int = 0) -> dict:
        rows = self.db.rows(
            "SELECT id FROM memory_reviews WHERE (?='all' OR status=?) AND id NOT IN "
            "(SELECT member_id FROM memory_review_members WHERE member_id!=review_id) "
            "ORDER BY created_at DESC,rowid DESC LIMIT 30 OFFSET ?",
            (status, status, offset),
        )
        return {
            "items": [self.detail(row["id"]) for row in rows],
            "pending_count": self.db.rows(
                "SELECT count(*) AS n FROM memory_reviews WHERE status='pending' AND id NOT IN "
                "(SELECT member_id FROM memory_review_members WHERE member_id!=review_id)"
            )[0]["n"],
        }

    def _valid_candidate(self, tx, row: dict) -> None:
        now = timestamp(self.clock.now())
        if (
            row["status"] != "pending"
            or row["valid_from"] > now
            or (row["valid_until"] and row["valid_until"] <= now)
        ):
            raise Conflict("候选已失效或到期，只能保留旧记录并关闭核对")
        for ref in row["source_refs"]:
            self.k.memory._source(tx, ref)

    def retire_in(
        self,
        tx,
        roots: list[str],
        result_id: str | None,
        *,
        retain=(),
        reason="记忆已按核对结果更新",
    ) -> set[str]:
        affected = self.k.memory._descendants(tx, roots, include_scope=False)
        if affected.intersection(retain):
            raise Conflict("单独保留的旧记忆依赖即将替换的内容，请核对它的来源")
        if result_id in affected:
            raise Conflict("新记录仍依赖旧内容，请改为人工核实后合并")
        now = timestamp(self.clock.now())
        for key in affected:
            old = self.k.memory._row(tx, key)
            if old["status"] == "forgotten":
                continue
            tx.execute(
                "UPDATE memories SET status='superseded',superseded_by=?,"
                "revision=revision+1,updated_at=? WHERE id=?",
                (result_id, now, key),
            )
            self.k.memory._version(tx, key)
        self.k.memory._invalidate(tx, affected, reason, privacy=False)
        return affected

    def _merged(self, tx, records: list[dict], content: str) -> str:
        candidate = records[0]
        if any(row["kind"] != candidate["kind"] for row in records):
            raise Conflict("不同类别不能直接合并，请保留旧记录或采用候选")
        use = intersection([row["use_scope"] for row in records])
        disclosure = intersection([row["disclosure_scope"] for row in records])
        expiry = min((row["valid_until"] for row in records if row["valid_until"]), default=None)
        source = self.k.memory._operator_source(tx, content, scope=use)
        refs = sorted({source} | {ref for row in records for ref in row["source_refs"]})
        if len(refs) > 50:
            raise Conflict("合并来源超过单条上限，请先缩小核对范围")
        result_id = self.k.memory._propose(
            tx,
            MemoryProposal(
                kind=candidate["kind"],
                subjects=candidate["subjects"],
                content=content,
                tier="long" if any(row["tier"] == "long" for row in records) else "recent",
                source_refs=refs,
                use_scope=use,
                disclosure_scope=disclosure,
                valid_until=datetime.fromisoformat(expiry) if expiry else None,
                importance=max(row["importance"] for row in records),
            ),
            operator=True,
            scope_only_sources={ref for row in records for ref in row["scope_refs"]}
            - {ref for row in records for ref in row["evidence_refs"]},
        )
        tx.execute("UPDATE memories SET confidence='operator' WHERE id=?", (result_id,))
        # 人工重新核实后的文本保留每条旧记录的隐私与遗忘依赖。
        tx.executemany(
            "INSERT INTO memory_derivations(parent_id,child_id,kind) VALUES(?,?,'scope')",
            [(row["id"], result_id) for row in records],
        )
        tx.execute("DELETE FROM memory_versions WHERE memory_id=? AND revision=1", (result_id,))
        self.k.memory._version(tx, result_id)
        return result_id

    def resolve(self, key: str, request: ReviewResolution) -> dict:
        now = timestamp(self.clock.now())
        with self.db.transaction() as tx:
            members = self._members(tx, key)
            review = members[0]
            if review["status"] != "pending" or review["revision"] != request.expected_revision:
                raise Conflict("该核对已处理或版本变化，请重新读取")
            candidate = self.k.memory._row(tx, review["candidate_id"])
            records = [self.k.memory._row(tx, row["existing_id"]) for row in members]
            versions = {ref.id: ref.revision for ref in request.additional_existing}
            if (
                candidate["revision"] != request.candidate_revision
                or records[0]["revision"] != request.existing_revision
                or len(versions) != len(request.additional_existing)
                or versions != {row["id"]: row["revision"] for row in records[1:]}
            ):
                raise Conflict("候选或旧记忆发生变化，请重新查看全部当前记录及版本")
            old_ids = [row["id"] for row in records]
            retain = set(request.retain_ids)
            if retain and (
                request.decision not in ("replace", "merge") or not retain < set(old_ids)
            ):
                raise ValueError("采用或合并候选时可以逐条保留例外，全部保留请选分别保留")
            affected = [row for row in records if row["id"] not in retain]
            result_id = None
            if request.decision == "keep_existing":
                result_id = old_ids[0] if len(records) == 1 else None
                if candidate["status"] == "pending":
                    self.retire_in(tx, [candidate["id"]], result_id, retain=old_ids)
            else:
                self._valid_candidate(tx, candidate)
                if any(row["status"] != "active" for row in affected):
                    raise Conflict("旧记录已被处理，请重新读取核对并查看可用的当前记录")
                if request.decision == "merge":
                    merged = [candidate, *affected]
                    result_id = self._merged(tx, merged, request.merged_content.strip())
                    self.retire_in(tx, [row["id"] for row in merged], result_id, retain=retain)
                else:
                    if request.decision == "replace":
                        result_id = candidate["id"]
                        self.retire_in(
                            tx, [row["id"] for row in affected], result_id, retain=retain
                        )
                    tx.execute(
                        "UPDATE memories SET status='active',revision=revision+1,"
                        "updated_at=? WHERE id=?",
                        (now, candidate["id"]),
                    )
                    self.k.memory._version(tx, candidate["id"])
            explanation = request.reason.strip()
            if any(row["status"] == "forgotten" for row in [candidate, *records]):
                explanation = ""
            for member in members:
                tx.execute(
                    "UPDATE memory_reviews SET status=?,revision=revision+1,resolved_at=?,"
                    "resolution_reason=?,result_id=?,candidate_revision="
                    "(SELECT revision FROM memories WHERE id=candidate_id),existing_revision="
                    "(SELECT revision FROM memories WHERE id=existing_id) WHERE id=?",
                    (request.decision, now, explanation, result_id, member["id"]),
                )
                if member["existing_id"] in retain:
                    tx.execute(
                        "UPDATE memory_review_members SET retained=1 WHERE member_id=?",
                        (member["id"],),
                    )
            self.k.memory._maintain(tx)
            audit(
                tx,
                "memory.review_resolved",
                review["id"],
                {
                    "decision": request.decision,
                    "result_id": result_id,
                    "existing_id": old_ids[0],
                    "existing_ids": old_ids,
                    "retained_ids": sorted(retain),
                    "candidate_id": candidate["id"],
                },
                now,
            )
        self.k.notify()
        return self.detail(key)

    def reopen(self, key: str, request: ReviewReopen) -> dict:
        with self.db.transaction() as tx:
            review = tx.execute("SELECT * FROM memory_reviews WHERE id=?", (key,)).fetchone()
            if (
                not review
                or review["status"] != "deduplicated"
                or review["revision"] != request.expected_revision
            ):
                raise Conflict("只能重新核对尚未被其他操作修改的自动去重记录")
            candidate = self.k.memory._row(tx, review["candidate_id"])
            existing = self.k.memory._row(tx, review["existing_id"])
            if (
                candidate["revision"] != request.candidate_revision
                or existing["revision"] != request.existing_revision
                or candidate["status"] != "superseded"
                or candidate["superseded_by"] != existing["id"]
                or existing["status"] != "active"
            ):
                raise Conflict("关联记忆已变化，请重新读取当前版本")
            now = timestamp(self.clock.now())
            if candidate["valid_until"] and candidate["valid_until"] <= now:
                raise Conflict("候选已经到期，不能恢复为当前记忆")
            for ref in candidate["source_refs"]:
                self.k.memory._source(tx, ref)
            use = intersection([candidate["use_scope"], existing["use_scope"]])
            disclosure = intersection([candidate["disclosure_scope"], existing["disclosure_scope"]])
            source = self.k.memory._scope_dependency(tx, existing, candidate["id"])
            tx.execute(
                "INSERT OR IGNORE INTO memory_evidence(memory_id,source_id,role) "
                "VALUES(?,?,'scope')",
                (candidate["id"], source["id"]),
            )
            tx.execute(
                "UPDATE memories SET status='pending',superseded_by=NULL,use_scope=?,"
                "disclosure_scope=?,revision=revision+1,updated_at=? WHERE id=?",
                (encode(use), encode(disclosure), now, candidate["id"]),
            )
            self.k.memory._version(tx, candidate["id"])
            if use != candidate["use_scope"] or disclosure != candidate["disclosure_scope"]:
                self.k.memory._invalidate(
                    tx,
                    self.k.memory._descendants(tx, [candidate["id"]]),
                    "重新核对后共享范围已修改",
                )
            tx.execute(
                "UPDATE memory_reviews SET status='pending',relation='conflict',"
                "revision=revision+1,"
                "candidate_revision=?,existing_revision=?,resolved_at=NULL,result_id=NULL,"
                "resolution_reason='管理员重新打开自动去重判定，"
                "原比较理由仅供参考。' WHERE id=?",
                (candidate["revision"] + 1, existing["revision"], key),
            )
            audit(tx, "memory.review_reopened", key, {}, now)
        self.k.notify()
        return self.detail(key)

    def compare_current(self, key: str, request: ReviewCurrentComparison) -> dict:
        with self.db.transaction() as tx:
            members = self._members(tx, key)
            review = (
                members[0]
                if request.existing_id is None
                else next((m for m in members if m["existing_id"] == request.existing_id), None)
            )
            if not review:
                raise Conflict("要重新比较的记录已经变化，请重新读取")
            if review["status"] != "pending" or review["revision"] != request.expected_revision:
                raise Conflict("这项核对已更新，请重新读取")
            candidate = self.k.memory._row(tx, review["candidate_id"])
            existing = self.k.memory._row(tx, review["existing_id"])
            current = self._current_replacement(tx, candidate, existing)
            if (
                not current
                or candidate["revision"] != request.candidate_revision
                or existing["revision"] != request.existing_revision
                or current["id"] != request.current_id
                or current["revision"] != request.current_revision
            ):
                raise Conflict("候选或当前有效记录已有变化，请重新读取")
            self._valid_candidate(tx, candidate)
            if any(m["existing_id"] == current["id"] for m in members):
                raise Conflict("当前有效记录已经列在本次核对中，可单独保留旧项并处理当前项")
            self._prepare_candidate(tx, candidate, [current])
            tx.execute(
                "UPDATE memory_reviews SET existing_id=?,existing_revision=? WHERE id=?",
                (current["id"], current["revision"], review["id"]),
            )
            tx.executemany(
                "UPDATE memory_reviews SET candidate_revision=?,revision=revision+1 WHERE id=?",
                [(candidate["revision"] + 1, m["id"]) for m in members],
            )
            audit(
                tx,
                "memory.review_retargeted",
                review["id"],
                {
                    "previous_id": existing["id"],
                    "previous_revision": review["existing_revision"],
                    "current_id": current["id"],
                    "current_revision": current["revision"],
                },
                timestamp(self.clock.now()),
            )
        self.k.notify()
        return self.detail(key)

    def _prepare_candidate(self, tx, candidate: dict, records: list[dict]) -> None:
        affected = self.k.memory._descendants(tx, [candidate["id"]])
        if any(old["id"] in affected for old in records):
            raise Conflict("旧记录依赖候选，不能反向建立比较依赖；请调整候选与旧记录顺序")
        use = intersection([candidate["use_scope"], *(old["use_scope"] for old in records)])
        disclosure = intersection(
            [candidate["disclosure_scope"], *(old["disclosure_scope"] for old in records)]
        )
        for old in records:
            source = self.k.memory._scope_dependency(tx, old, candidate["id"])
            tx.execute(
                "INSERT OR IGNORE INTO memory_evidence(memory_id,source_id,role) "
                "VALUES(?,?,'scope')",
                (candidate["id"], source["id"]),
            )
            tx.execute(
                "INSERT OR IGNORE INTO memory_derivations(parent_id,child_id,kind) "
                "VALUES(?,?,'scope')",
                (old["id"], candidate["id"]),
            )
        now = timestamp(self.clock.now())
        for child in affected - {candidate["id"]}:
            if self.k.memory._row(tx, child)["status"] == "forgotten":
                continue
            tx.execute(
                "UPDATE memories SET status='superseded',revision=revision+1,"
                "updated_at=? WHERE id=?",
                (now, child),
            )
            self.k.memory._version(tx, child)
        tx.execute(
            "UPDATE memories SET status='pending',use_scope=?,disclosure_scope=?,"
            "revision=revision+1,updated_at=? WHERE id=?",
            (encode(use), encode(disclosure), now, candidate["id"]),
        )
        self.k.memory._version(tx, candidate["id"])
        narrowed = use != candidate["use_scope"] or disclosure != candidate["disclosure_scope"]
        self.k.memory._invalidate(tx, affected, "记忆已进入人工核对", privacy=narrowed)

    def create(self, request: ReviewRequest) -> dict:
        refs = [
            MemoryRef(id=request.existing_id, revision=request.existing_revision),
            *request.additional_existing,
        ]
        if not request.reason.strip() or request.candidate_id in {r.id for r in refs}:
            raise ValueError("请选择不同记录并说明核对理由")
        with self.db.transaction() as tx:
            candidate = self.k.memory._row(tx, request.candidate_id)
            if self._specialized(tx, candidate["id"]):
                raise Conflict("人物关系和感受依据请在相应管理页面调整")
            if candidate["revision"] != request.candidate_revision:
                raise Conflict("候选版本已经变化，请重新读取")
            pending = None
            if candidate["status"] == "pending":
                pending = tx.execute(
                    "SELECT id,activity_id FROM memory_reviews WHERE candidate_id=? "
                    "AND status='pending' AND id NOT IN (SELECT member_id "
                    "FROM memory_review_members WHERE member_id!=review_id)",
                    (candidate["id"],),
                ).fetchone()
                self._valid_candidate(tx, candidate)
            if candidate["status"] != "active" and not pending:
                raise Conflict("请选择当前有效的候选或已有的待核对候选")
            review = self.open_in(
                tx,
                candidate["id"],
                [
                    MemoryComparison(
                        memory_id=ref.id,
                        revision=ref.revision,
                        relation=request.relation,
                        reason=request.reason,
                    )
                    for ref in refs
                ],
                activity_id=pending["activity_id"] if pending else None,
                auto_deduplicate=False,
                append_to=pending["id"] if pending else None,
                prepare_candidate=True,
            )
        self.k.notify()
        return self.detail(review["id"])
