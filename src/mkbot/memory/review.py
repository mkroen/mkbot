"""语义比较产生可核对的候选，管理员决定保留、替换或有依据地合并。"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Literal
from uuid import uuid4

from pydantic import Field, model_validator

from mkbot.domain.errors import Conflict, NotFound
from mkbot.domain.models import StrictModel
from mkbot.memory.consolidation_contracts import MemoryComparison
from mkbot.memory.contracts import MemoryProposal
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
    relation: Literal["equivalent", "conflict", "update"] = "conflict"
    reason: str = Field(min_length=1, max_length=1000)


class ReviewResolution(StrictModel):
    expected_revision: int = Field(ge=1)
    candidate_revision: int = Field(ge=1)
    existing_revision: int = Field(ge=1)
    decision: Literal["keep_existing", "replace", "merge"]
    reason: str = Field(min_length=1, max_length=1000)
    merged_content: str | None = Field(default=None, max_length=8000)

    @model_validator(mode="after")
    def explanation(self):
        if not self.reason.strip():
            raise ValueError("处理记忆分歧需要说明依据")
        if self.decision == "merge" and not (self.merged_content or "").strip():
            raise ValueError("合并时需要填写核实后的完整记忆")
        return self


class ReviewReopen(StrictModel):
    expected_revision: int = Field(ge=1)
    candidate_revision: int = Field(ge=1)
    existing_revision: int = Field(ge=1)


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

    def open_in(
        self,
        tx,
        candidate_id: str,
        comparison: MemoryComparison,
        *,
        activity_id: str | None,
        auto_deduplicate: bool,
    ) -> dict:
        candidate = self.k.memory._row(tx, candidate_id)
        existing = self.k.memory._row(tx, comparison.memory_id)
        if existing["revision"] != comparison.revision or existing["status"] != "active":
            raise Conflict("旧记忆版本或状态已经变化")
        if candidate["subjects"] != existing["subjects"]:
            raise ValueError("比较双方需要相同人物")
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

    def propose_update(self, activity_id: str, proposal: MemoryProposal) -> dict:
        with self.db.transaction() as tx:
            self.k.lifecycle.check_admission(tx, activity_id)
            self.k.memory._assert_context(tx, activity_id)
            existing = self.k.memory._row(tx, proposal.supersedes)
            selected = {ref["id"]: ref["revision"] for ref in self.k.memory.references(activity_id)}
            if (
                selected.get(existing["id"]) != proposal.expected_revision
                or existing["revision"] != proposal.expected_revision
            ):
                raise Conflict("更新只能关联本活动实际读过的记忆及版本，请先召回核对")
            if self._specialized(tx, existing["id"]):
                raise Conflict("人物关系和感受记录请使用对应能力调整")
            explicit_roots = set()
            for ref in proposal.source_refs:
                roots = (
                    self.k.memory._row(tx, ref[7:])["evidence_refs"]
                    if ref.startswith("memory:")
                    else [ref]
                )
                explicit_roots.update(
                    key for key in roots if self.k.memory._source(tx, key)["independent"]
                )
            if not explicit_roots - set(existing["evidence_refs"]):
                raise Conflict("更新需要新的独立陈述，不能只改写旧记忆")
            for item in tx.execute(
                "SELECT id,candidate_id FROM memory_reviews WHERE activity_id=? AND existing_id=?",
                (activity_id, existing["id"]),
            ):
                candidate = self.k.memory._row(tx, item["candidate_id"])
                if (
                    candidate["status"] == "pending"
                    and candidate["kind"] == proposal.kind
                    and candidate["subjects"] == proposal.subjects
                    and candidate["content"] == proposal.content
                    and set(proposal.source_refs) <= set(candidate["source_refs"])
                ):
                    return candidate | {"review_id": item["id"]}
            scope_only = self.k.memory._descendants(
                tx, [existing["id"]], include_scope=False
            ) & set(selected)
            candidate_id = self.k.memory._propose(
                tx,
                proposal.model_copy(update={"supersedes": None, "expected_revision": None}),
                activity_id=activity_id,
                pending=True,
                scope_only_ids=scope_only,
            )
            opened = self.open_in(
                tx,
                candidate_id,
                MemoryComparison(
                    memory_id=existing["id"],
                    revision=existing["revision"],
                    relation="update",
                    reason="主会话提出新的陈述，建议更新已有记忆",
                ),
                activity_id=activity_id,
                auto_deduplicate=False,
            )
        return self.k.memory.get(candidate_id) | {"review_id": opened["id"]}

    def detail(self, key: str) -> dict:
        with self.db.transaction() as tx:
            row = tx.execute("SELECT * FROM memory_reviews WHERE id=?", (key,)).fetchone()
            if not row:
                raise NotFound("记忆核对记录不存在")
            item = dict(row)
            candidate = self.k.memory._row(tx, item["candidate_id"])
            existing = self.k.memory._row(tx, item["existing_id"])
            stale = item["status"] == "pending" and (
                candidate["revision"] != item["candidate_revision"]
                or existing["revision"] != item["existing_revision"]
                or candidate["status"] != "pending"
            )
            private_cleared = any(
                record["status"] == "forgotten" for record in (candidate, existing)
            )
            if private_cleared:
                item["reason"] = item["resolution_reason"] = ""
            return item | {
                "candidate": candidate,
                "existing": existing,
                "stale": stale,
                "result": self.k.memory._row(tx, item["result_id"]) if item["result_id"] else None,
            }

    def list(self, status: str = "pending", offset: int = 0) -> dict:
        rows = self.db.rows(
            "SELECT id FROM memory_reviews WHERE (?='all' OR status=?) "
            "ORDER BY created_at DESC,rowid DESC LIMIT 30 OFFSET ?",
            (status, status, offset),
        )
        return {
            "items": [self.detail(row["id"]) for row in rows],
            "pending_count": self.db.rows(
                "SELECT count(*) AS n FROM memory_reviews WHERE status='pending'"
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

    def _retire(self, tx, roots: list[str], result_id: str) -> None:
        affected = self.k.memory._descendants(tx, roots, include_scope=False)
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
        self.k.memory._invalidate(tx, affected, "记忆已按核对结果更新")

    def resolve(self, key: str, request: ReviewResolution) -> dict:
        now = timestamp(self.clock.now())
        with self.db.transaction() as tx:
            review = tx.execute("SELECT * FROM memory_reviews WHERE id=?", (key,)).fetchone()
            if not review:
                raise NotFound("记忆核对不存在")
            if review["status"] != "pending" or review["revision"] != request.expected_revision:
                raise Conflict("该核对已处理或版本变化，请重新读取")
            candidate = self.k.memory._row(tx, review["candidate_id"])
            existing = self.k.memory._row(tx, review["existing_id"])
            if (
                candidate["revision"] != request.candidate_revision
                or existing["revision"] != request.existing_revision
            ):
                raise Conflict("候选或旧记忆发生变化，请重新查看当前内容")
            if request.decision == "keep_existing":
                result_id = existing["id"]
                if candidate["status"] == "pending":
                    self._retire(tx, [candidate["id"]], result_id)
            else:
                self._valid_candidate(tx, candidate)
                if existing["status"] != "active":
                    raise Conflict("旧记录已被处理，请保留旧记录关闭此核对，再选择当前有效记录")
                if request.decision == "replace":
                    result_id = candidate["id"]
                    self._retire(tx, [existing["id"]], result_id)
                    tx.execute(
                        "UPDATE memories SET status='active',revision=revision+1,"
                        "updated_at=? WHERE id=?",
                        (now, result_id),
                    )
                    self.k.memory._version(tx, result_id)
                else:
                    if candidate["kind"] != existing["kind"]:
                        raise Conflict("不同类别不能直接合并，请保留旧记录或采用候选")
                    use = intersection([candidate["use_scope"], existing["use_scope"]])
                    disclosure = intersection(
                        [candidate["disclosure_scope"], existing["disclosure_scope"]]
                    )
                    expiry = min(
                        (
                            item["valid_until"]
                            for item in (candidate, existing)
                            if item["valid_until"]
                        ),
                        default=None,
                    )
                    content = request.merged_content.strip()
                    source = self.k.memory._operator_source(tx, content, scope=use)
                    refs = sorted(
                        set(candidate["source_refs"] + existing["source_refs"] + [source])
                    )
                    if len(refs) > 50:
                        raise Conflict("合并来源超过单条上限，请先缩小核对范围")
                    result_id = self.k.memory._propose(
                        tx,
                        MemoryProposal(
                            kind=candidate["kind"],
                            subjects=candidate["subjects"],
                            content=content,
                            tier="long"
                            if "long" in (candidate["tier"], existing["tier"])
                            else "recent",
                            source_refs=refs,
                            use_scope=use,
                            disclosure_scope=disclosure,
                            valid_until=datetime.fromisoformat(expiry) if expiry else None,
                            importance=max(candidate["importance"], existing["importance"]),
                        ),
                        operator=True,
                        scope_only_sources=(
                            set(candidate["scope_refs"]) | set(existing["scope_refs"])
                        )
                        - set(candidate["evidence_refs"])
                        - set(existing["evidence_refs"]),
                    )
                    tx.execute("UPDATE memories SET confidence='operator' WHERE id=?", (result_id,))
                    # 人工重新核实后的文本不再依赖旧版本内容，隐私与遗忘依赖继续保留。
                    tx.executemany(
                        "INSERT INTO memory_derivations(parent_id,child_id,kind) "
                        "VALUES(?,?,'scope')",
                        [(candidate["id"], result_id), (existing["id"], result_id)],
                    )
                    # _propose 已保存首版，更新为实际人工来源标签。
                    tx.execute(
                        "DELETE FROM memory_versions WHERE memory_id=? AND revision=1", (result_id,)
                    )
                    self.k.memory._version(tx, result_id)
                    self._retire(tx, [candidate["id"], existing["id"]], result_id)
            candidate = self.k.memory._row(tx, candidate["id"])
            existing = self.k.memory._row(tx, existing["id"])
            tx.execute(
                "UPDATE memory_reviews SET status=?,revision=revision+1,resolved_at=?,"
                "resolution_reason=?,result_id=?,candidate_revision=?,existing_revision=? "
                "WHERE id=?",
                (
                    request.decision,
                    now,
                    request.reason.strip(),
                    result_id,
                    candidate["revision"],
                    existing["revision"],
                    key,
                ),
            )
            self.k.memory._maintain(tx)
            audit(
                tx,
                "memory.review_resolved",
                key,
                {"decision": request.decision, "result_id": result_id},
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

    def create(self, request: ReviewRequest) -> dict:
        if not request.reason.strip() or request.candidate_id == request.existing_id:
            raise ValueError("请选择不同记录并说明核对理由")
        with self.db.transaction() as tx:
            candidate = self.k.memory._row(tx, request.candidate_id)
            existing = self.k.memory._row(tx, request.existing_id)
            if any(self._specialized(tx, item["id"]) for item in (candidate, existing)):
                raise Conflict("人物关系和感受依据请在相应管理页面调整")
            if (
                candidate["revision"] != request.candidate_revision
                or existing["revision"] != request.existing_revision
                or candidate["status"] != "active"
                or existing["status"] != "active"
            ):
                raise Conflict("需要两条当前有效、版本一致的记忆")
            if existing["id"] in self.k.memory._descendants(tx, [candidate["id"]]):
                raise Conflict("旧记录依赖候选，不能反向建立比较依赖；请调整候选与旧记录顺序")
            use = intersection([candidate["use_scope"], existing["use_scope"]])
            disclosure = intersection([candidate["disclosure_scope"], existing["disclosure_scope"]])
            source = self.k.memory._scope_dependency(tx, existing, candidate["id"])
            tx.execute(
                "INSERT OR IGNORE INTO memory_evidence(memory_id,source_id,role) "
                "VALUES(?,?,'scope')",
                (candidate["id"], source["id"]),
            )
            tx.execute(
                "INSERT OR IGNORE INTO memory_derivations(parent_id,child_id,kind) "
                "VALUES(?,?,'scope')",
                (existing["id"], candidate["id"]),
            )
            affected = self.k.memory._descendants(tx, [candidate["id"]])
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
            self.k.memory._invalidate(tx, affected, "记忆已进入人工核对")
            review = self.open_in(
                tx,
                candidate["id"],
                MemoryComparison(
                    memory_id=existing["id"],
                    revision=existing["revision"],
                    relation=request.relation,
                    reason=request.reason,
                ),
                activity_id=None,
                auto_deduplicate=False,
            )
        self.k.notify()
        return self.detail(review["id"])
