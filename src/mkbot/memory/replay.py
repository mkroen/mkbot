"""用隔离临时实例回放召回与已保存的整理输出；不连接任何模型服务。"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

from pydantic import Field, field_validator, model_validator

from mkbot.domain.models import InboundEvent, ReviewDecision, StrictModel, utc
from mkbot.memory.contracts import MemoryKind, MemoryProposal, valid_scope
from mkbot.models.contracts import ModelReply, Usage
from mkbot.runtime.clock import ManualClock, timestamp
from mkbot.runtime.kernel import Kernel

DEFAULT_SUITE = Path(__file__).with_name("replay_cases.json")


class FixtureMemory(StrictModel):
    key: str = Field(min_length=1, max_length=80)
    content: str = Field(min_length=1, max_length=8000)
    subjects: list[str] = Field(
        default_factory=lambda: ["replay/alice"], min_length=1, max_length=20
    )
    scope: list[str] = Field(default_factory=lambda: ["private:alice"])
    source: str | None = Field(default=None, min_length=1, max_length=80)
    kind: MemoryKind = "preference"
    tier: Literal["recent", "long"] = "long"
    importance: float = Field(default=0.5, ge=0, le=1)
    age_hours: float = Field(default=0, ge=0, le=87600)
    lifetime_hours: float | None = Field(default=None, gt=0, le=87600)

    _scope = field_validator("scope")(valid_scope)

    @model_validator(mode="after")
    def temporary(self):
        if self.kind == "current_state" and self.lifetime_hours is None:
            raise ValueError("临时记忆回放需要 lifetime_hours")
        return self


class RetrievalCase(StrictModel):
    id: str = Field(min_length=1, max_length=100)
    description: str = Field(default="", max_length=500)
    audience: str = "private:alice"
    query: str = Field(default="", max_length=3000)
    subjects: list[str] | None = None
    limit: int = Field(default=3, ge=1, le=100)
    memories: list[FixtureMemory] = Field(min_length=1, max_length=200)
    forget: list[str] = Field(default_factory=list)
    expected: list[str] = Field(default_factory=list)
    forbidden: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def references(self):
        keys = [item.key for item in self.memories]
        if len(keys) != len(set(keys)) or not set(
            self.expected + self.forget + self.forbidden
        ) <= set(keys):
            raise ValueError("回放记忆编号必须唯一，预期与遗忘必须引用已声明编号")
        if len(self.expected) != len(set(self.expected)) or set(self.expected) & set(
            self.forbidden
        ):
            raise ValueError("预期结果不能重复或同时列为禁止返回")
        return self


class FixtureInput(StrictModel):
    key: str = Field(min_length=1, max_length=80)
    text: str = Field(min_length=1, max_length=8000)
    sender: str = Field(default="alice", min_length=1, max_length=120)


class ExpectedMemory(StrictModel):
    content: str
    kind: MemoryKind = "preference"
    subjects: list[str] = Field(default_factory=lambda: ["replay/alice"])
    confidence: str | None = None
    valid_until: datetime | None = None
    scope: list[str] | None = None

    @field_validator("valid_until")
    @classmethod
    def aware(cls, value):
        return utc(value) if value else None


class ConsolidationCase(StrictModel):
    id: str = Field(min_length=1, max_length=100)
    description: str = Field(default="", max_length=500)
    audience: str = "private:alice"
    conversation_kind: Literal["private", "group"] = "private"
    inputs: list[FixtureInput] = Field(min_length=1, max_length=24)
    memories: list[FixtureMemory] = Field(default_factory=list, max_length=100)
    response: dict | str
    expected: list[ExpectedMemory] = Field(default_factory=list, max_length=120)
    expected_status: Literal["completed", "paused"] = "completed"
    expected_duplicates: int | None = Field(default=None, ge=0, le=20)
    expected_reviews: list[dict] = Field(default_factory=list, max_length=20)
    expected_recallable_contents: list[str] | None = None

    @model_validator(mode="after")
    def unique_ids(self):
        for values in ([item.key for item in self.inputs], [item.key for item in self.memories]):
            if len(values) != len(set(values)):
                raise ValueError("回放来源或记忆编号重复")
        return self


class ReplaySuite(StrictModel):
    version: Literal[1] = 1
    name: str = Field(min_length=1, max_length=120)
    as_of: datetime
    retrieval: list[RetrievalCase] = Field(default_factory=list, max_length=100)
    consolidation: list[ConsolidationCase] = Field(default_factory=list, max_length=100)

    _time = field_validator("as_of")(utc)

    @model_validator(mode="after")
    def cases(self):
        ids = [case.id for case in [*self.retrieval, *self.consolidation]]
        if not ids or len(ids) != len(set(ids)):
            raise ValueError("回放需要至少一个场景，场景编号不能重复")
        return self


def load_suite(path: Path | None = None) -> ReplaySuite:
    path = path or DEFAULT_SUITE
    if path.stat().st_size > 5 * 1024 * 1024:
        raise ValueError("回放文件不能超过 5 MiB")
    return ReplaySuite.model_validate_json(path.read_text(encoding="utf-8-sig"))


def _seed(kernel: Kernel, records: list[FixtureMemory], as_of: datetime) -> dict[str, str]:
    groups = {}
    for item in records:
        key = item.source or item.key
        group = groups.setdefault(key, {"scope": item.scope, "age": item.age_hours, "contents": []})
        if item.scope != group["scope"] or item.age_hours != group["age"]:
            raise ValueError("同一回放来源必须使用相同范围与发生时间")
        group["contents"].append(item.content)
    sources, memories = {}, {}
    for item in sorted(records, key=lambda item: -item.age_hours):
        at = as_of - timedelta(hours=item.age_hours)
        kernel.clock.advance(seconds=(at - kernel.clock.now()).total_seconds())
        group_key = item.source or item.key
        with kernel.db.transaction() as tx:
            if group_key not in sources:
                sources[group_key] = kernel.memory._operator_source(
                    tx,
                    "回放人工资料：\n" + "\n".join(groups[group_key]["contents"]),
                    scope=item.scope,
                )
            memories[item.key] = kernel.memory._propose(
                tx,
                MemoryProposal(
                    content=item.content,
                    subjects=item.subjects,
                    kind=item.kind,
                    tier=item.tier,
                    importance=item.importance,
                    source_refs=[sources[group_key]],
                    valid_until=at + timedelta(hours=item.lifetime_hours)
                    if item.lifetime_hours
                    else None,
                ),
                operator=True,
            )
    kernel.clock.advance(seconds=(as_of - kernel.clock.now()).total_seconds())
    return memories


def _case_kernel(path: Path, memories: list[FixtureMemory], as_of: datetime) -> Kernel:
    oldest = max((item.age_hours for item in memories), default=0)
    return Kernel(path, ManualClock(as_of - timedelta(hours=oldest)))


def _retrieval(case: RetrievalCase, path: Path, as_of: datetime) -> dict:
    kernel = _case_kernel(path, case.memories, as_of)
    try:
        keys = _seed(kernel, case.memories, as_of)
        for key in case.forget:
            record = kernel.memory.get(keys[key])
            kernel.memory.forget(record["id"], record["revision"])
        inverse = {value: key for key, value in keys.items()}
        result = kernel.memory.search(
            audience=case.audience, query=case.query, subjects=case.subjects, limit=case.limit
        )
        returned = [inverse[item["id"]] for item in result]
        missing = sorted(set(case.expected) - set(returned))
        unexpected = sorted(set(returned) - set(case.expected))
        forbidden = sorted(set(returned) & set(case.forbidden))
        first_hit = next(
            (index + 1 for index, key in enumerate(returned) if key in case.expected), None
        )
        return {
            "id": case.id,
            "description": case.description,
            "passed": not missing and not unexpected,
            "returned": returned,
            "missing": missing,
            "unexpected": unexpected,
            "forbidden_returns": forbidden,
            "reciprocal_rank": 1 / first_hit if first_hit else 0,
            "matched_terms": {
                inverse[item["id"]]: item["recall_explanation"]["matched_terms"] for item in result
            },
        }
    finally:
        kernel.close()


class FrozenProvider:
    def __init__(self, text: str) -> None:
        self.text, self.calls = text, 0

    async def complete(self, request):
        self.calls += 1
        if self.calls > 1:
            raise ValueError("冻结输出回放只允许一次模型入口调用")
        return ModelReply(text=self.text, usage=Usage(input_tokens=0, output_tokens=0))


async def _consolidation(case: ConsolidationCase, path: Path, as_of: datetime) -> dict:
    kernel = _case_kernel(path, case.memories, as_of)
    try:
        seeded = _seed(kernel, case.memories, as_of)
        sources = {}
        for item in case.inputs:
            event = kernel.inbox.receive(
                InboundEvent(
                    source="replay",
                    external_id=item.key,
                    conversation_id=case.audience,
                    sender_id=item.sender,
                    conversation_kind=case.conversation_kind,
                    text=item.text,
                    occurred_at=kernel.clock.now(),
                )
            )
            kernel.inbox.resolve(
                ReviewDecision(event_ids=[event["id"]], decision="no_reply", reason="离线回放")
            )
            sources["$" + item.key] = "event:" + event["id"]
        if isinstance(case.response, dict):
            response = json.loads(json.dumps(case.response))
            candidates = response.get("memories", [])
            for memory in candidates if isinstance(candidates, list) else []:
                if isinstance(memory, dict) and isinstance(memory.get("comparison"), dict):
                    related = memory["comparison"].get("memory_id")
                    if isinstance(related, str) and related.startswith("$memory:"):
                        memory["comparison"]["memory_id"] = seeded.get(related[8:], related)
                if isinstance(memory, dict) and isinstance(memory.get("source_refs"), list):
                    memory["source_refs"] = [
                        sources.get(ref, ref) if isinstance(ref, str) else ref
                        for ref in memory["source_refs"]
                    ]
            text = json.dumps(response, ensure_ascii=False)
        else:
            text = case.response
        provider = FrozenProvider(text)
        kernel.models.register("frozen_replay", provider)
        config = kernel.config.get("models")
        kernel.config.put(
            "models",
            config["content"]
            | {
                "roles": {
                    "planner": [
                        {
                            "provider": "frozen_replay",
                            "model": "saved-output",
                            "prices": {"input_usd_per_million": "0", "output_usd_per_million": "0"},
                        }
                    ]
                }
            },
            config["revision"],
        )
        job = kernel.consolidation.request(case.audience)
        result = await kernel.scheduler.step()
        status = result.get("result", {}).get("status", result["status"])
        records = kernel.memory.list(status="active")
        expected_signatures = {
            (item.content, item.kind, tuple(sorted(item.subjects))) for item in case.expected
        }
        actual_signatures = {
            (item["content"], item["kind"], tuple(item["subjects"])) for item in records
        }
        attribute_errors = [
            item.content
            for item in case.expected
            if not any(
                row["content"] == item.content
                and row["kind"] == item.kind
                and row["subjects"] == sorted(item.subjects)
                and (not item.confidence or row["confidence"] == item.confidence)
                and row["valid_until"]
                == (timestamp(item.valid_until) if item.valid_until else None)
                and row["use_scope"] == sorted(item.scope or [case.audience])
                and row["disclosure_scope"] == sorted(item.scope or [case.audience])
                for row in records
            )
        ]
        summary = kernel.consolidation.detail(job["activity_id"])
        reviews = [
            {
                "relation": item["relation"],
                "status": item["status"],
                "candidate_content": item["candidate"]["content"],
                "existing_content": item["existing"]["content"],
            }
            for item in (kernel.memory_review.detail(ref["id"]) for ref in summary["reviews"])
        ]
        recallable = sorted(
            item["content"] for item in kernel.memory.search(audience=case.audience)
        )
        passed = (
            status == case.expected_status
            and actual_signatures == expected_signatures
            and len(records) == len(case.expected)
            and not attribute_errors
            and provider.calls == 1
            and not kernel.outbox.list()
            and reviews == case.expected_reviews
            and (
                case.expected_recallable_contents is None
                or recallable == sorted(case.expected_recallable_contents)
            )
            and (
                case.expected_duplicates is None
                or summary["duplicate_count"] == case.expected_duplicates
            )
        )
        return {
            "id": case.id,
            "description": case.description,
            "passed": passed,
            "status": status,
            "expected_status": case.expected_status,
            "saved": [
                {
                    key: row[key]
                    for key in (
                        "content",
                        "kind",
                        "subjects",
                        "confidence",
                        "valid_until",
                        "use_scope",
                        "disclosure_scope",
                    )
                }
                for row in records
            ],
            "missing": sorted(expected_signatures - actual_signatures),
            "unexpected": sorted(actual_signatures - expected_signatures),
            "attribute_errors": attribute_errors,
            "duplicates": summary["duplicate_count"],
            "reviews": reviews,
            "recallable_contents": recallable,
            "frozen_provider_calls": provider.calls,
        }
    finally:
        kernel.close()


async def run_suite(suite: ReplaySuite) -> dict:
    retrieval, consolidation = [], []
    with TemporaryDirectory(prefix="mkbot-memory-replay-") as directory:
        root = Path(directory)
        for index, case in enumerate(suite.retrieval):
            try:
                retrieval.append(_retrieval(case, root / f"retrieval-{index}", suite.as_of))
            except Exception as exc:
                retrieval.append(
                    {"id": case.id, "passed": False, "error": f"{type(exc).__name__}: {exc}"}
                )
        for index, case in enumerate(suite.consolidation):
            try:
                consolidation.append(
                    await _consolidation(case, root / f"consolidation-{index}", suite.as_of)
                )
            except Exception as exc:
                consolidation.append(
                    {"id": case.id, "passed": False, "error": f"{type(exc).__name__}: {exc}"}
                )
    cases = retrieval + consolidation
    return {
        "suite": suite.name,
        "version": suite.version,
        "mode": "offline_frozen_outputs",
        "real_model_calls": 0,
        "cases": len(cases),
        "passed": sum(item["passed"] for item in cases),
        "failed": sum(not item["passed"] for item in cases),
        "retrieval": retrieval,
        "consolidation": consolidation,
        "limitations": "冻结输出回放验证召回、标注结果及运行约束；"
        "不代表真实模型的提炼能力或语义核实。",
    }
