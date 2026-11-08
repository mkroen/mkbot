"""有来源、受众和衰减的短暂感受；不从技术故障或重复反思推导情绪。"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Literal
from uuid import uuid4

from pydantic import Field, field_validator

from mkbot.domain.errors import AdmissionDenied, Conflict, ContextInvalidated
from mkbot.domain.models import StrictModel
from mkbot.memory.contracts import MemoryProposal, valid_scope
from mkbot.runtime.clock import timestamp
from mkbot.runtime.lifecycle import audit
from mkbot.storage.database import encode

if TYPE_CHECKING:
    from mkbot.runtime.kernel import Kernel

AXES = ("valence", "tension", "curiosity")
SIGNALS = {
    "encouraged": (4, -2, 0),
    "disappointed": (-4, 2, 0),
    "unsettled": (-2, 4, 0),
    "reassured": (2, -4, 0),
    "intrigued": (0, 0, 4),
    "satisfied": (2, -2, -4),
}
LABELS = {
    "encouraged": "受到鼓舞",
    "disappointed": "有些失落",
    "unsettled": "感到不安",
    "reassured": "感到安心",
    "intrigued": "产生好奇",
    "satisfied": "问题得到满足",
}


class AffectSettings(StrictModel):
    enabled: bool = True
    automatic_updates: bool = True
    baseline_valence: float = Field(default=0, ge=-100, le=100)
    baseline_tension: float = Field(default=10, ge=0, le=100)
    baseline_curiosity: float = Field(default=40, ge=0, le=100)
    daily_change_limit: float = Field(default=24, ge=0, le=100)
    half_life_hours: float = Field(default=4, ge=0.25, le=48)
    duration_hours: float = Field(default=24, ge=1, le=168)
    max_context_changes: int = Field(default=12, ge=1, le=30)


class AffectProposal(StrictModel):
    signal: Literal[
        "encouraged", "disappointed", "unsettled", "reassured", "intrigued", "satisfied"
    ]
    intensity: Literal["slight", "moderate"] = "slight"
    reason: str = Field(min_length=1, max_length=1000)
    source_refs: list[str] = Field(min_length=1, max_length=8)

    @field_validator("source_refs")
    @classmethod
    def sources(cls, values):
        return MemoryProposal.unique_ids(values)


class AffectAdjustment(StrictModel):
    expected_revision: int = Field(ge=1)
    valence: float = Field(ge=-100, le=100)
    tension: float = Field(ge=0, le=100)
    curiosity: float = Field(ge=0, le=100)
    reason: str = Field(min_length=1, max_length=1000)
    scope: list[str] = Field(default_factory=lambda: ["@self"])

    _scope = field_validator("scope")(valid_scope)


class AffectService:
    def __init__(self, kernel: Kernel) -> None:
        self.k, self.db, self.clock = kernel, kernel.db, kernel.clock
        with self.db.transaction() as tx:
            tx.execute("INSERT OR IGNORE INTO affect_state VALUES('main',1)")

    def settings(self) -> AffectSettings:
        return AffectSettings.model_validate(self.k.config.get("affect")["content"])

    def _revision(self, tx) -> int:
        return tx.execute("SELECT edit_revision FROM affect_state WHERE id='main'").fetchone()[0]

    def _view(self, tx, audience: str | None) -> dict:
        settings = self.settings()
        now = self.clock.now()
        # 与日常状态已经记账的时间保持一致；系统时钟回拨不能让旧感受变强。
        saved = tx.execute("SELECT state FROM body_state WHERE id='main'").fetchone()
        if saved:
            now = max(now, datetime.fromisoformat(json.loads(saved[0])["as_of"]))
        rows = tx.execute(
            "SELECT a.*,a.rowid AS sequence FROM affect_changes a WHERE status='applied' "
            "AND (expires_at>? OR kind='baseline') ORDER BY a.rowid DESC",
            (timestamp(now),),
        ).fetchall()
        visible = []
        for row in rows:
            memory = self.k.memory._row(tx, row["memory_id"])
            valid = (
                memory["status"] == "active"
                and memory["revision"] == row["memory_revision"]
                and memory["valid_from"] <= timestamp(now)
                and (not memory["valid_until"] or memory["valid_until"] > timestamp(now))
            )
            if valid and (audience is None or self.k.memory._usable(memory, audience)):
                visible.append((row, memory))
        baseline = next((row["sequence"] for row, _ in visible if row["kind"] == "baseline"), 0)
        eligible = [
            (row, memory)
            for row, memory in visible
            if row["sequence"] >= baseline
            and (row["kind"] == "baseline" or any(row[axis] for axis in AXES))
        ]
        base = next((item for item in eligible if item[0]["kind"] == "baseline"), None)
        selected = [item for item in eligible if item[0]["kind"] != "baseline"][
            : settings.max_context_changes - bool(base)
        ]
        if base:
            selected.append(base)
        scores = {axis: getattr(settings, "baseline_" + axis) for axis in AXES}
        refs, evidence = [], []
        # 先应用可见人工基准，再累计后续感受；只计算实际带入的有界依据。
        if settings.enabled:
            for row, memory in reversed(selected):
                hours = max(
                    0, (now - datetime.fromisoformat(row["created_at"])).total_seconds() / 3600
                )
                weight = (
                    0.5 ** (hours / row["half_life_hours"])
                    if row["expires_at"] > timestamp(now)
                    else 0
                )
                for axis in AXES:
                    delta = row[axis]
                    if row["kind"] == "baseline":
                        delta -= getattr(settings, "baseline_" + axis)
                    scores[axis] += delta * weight
                refs.append({"id": memory["id"], "revision": memory["revision"]})
                evidence.append(
                    {
                        "memory_id": memory["id"],
                        "at": row["created_at"],
                        "expires_at": row["expires_at"],
                        "kind": row["kind"],
                        "signal": row["signal"],
                        "weight": round(weight, 3),
                    }
                )
        scores = {
            axis: round(max(-100 if axis == "valence" else 0, min(100, value)), 1)
            for axis, value in scores.items()
        }
        return {
            "enabled": settings.enabled,
            "as_of": timestamp(now),
            "audience": audience,
            "scores": scores,
            "evidence": evidence,
            "refs": refs,
            "more_available": len(eligible) > len(selected),
        }

    @staticmethod
    def guidance(scores: dict, body: dict) -> list[str]:
        result = ["先判断请求、承诺和时效，再决定回应；关系与感受不能代替内容判断。"]
        if body.get("rest_recommended") or scores["tension"] >= 60:
            result.append("当前适合放缓节奏、简洁回应和轻量活动；仍认真处理明确求助。")
        if scores["valence"] <= -20:
            result.append("可以自然表达平静或低落，但不要迁怒他人，也不据此改变人物评价。")
        elif scores["valence"] >= 20:
            result.append("可以更轻快地交流，仍尊重对方话题和相处边界。")
        if (
            scores["curiosity"] >= 60
            and not body.get("rest_recommended")
            and scores["tension"] < 60
        ):
            result.append("有空闲时可以从近期兴趣中选一个具体问题，利用已有能力做有限探索。")
        result.append("没有新信息时可以等待；感受不会扩大权限、共享范围或活动预算。")
        return result

    def context(self, activity_id: str) -> dict:
        with self.db.transaction() as tx:
            self.k.lifecycle.check_admission(tx, activity_id)
            audience = self.k.memory._audience(tx, activity_id)
            view = self._view(tx, audience)
            self.k.memory._assert_context(tx, activity_id, view["refs"])
            for ref in view.pop("refs"):
                tx.execute(
                    "INSERT OR IGNORE INTO memory_selections(activity_id,memory_id,revision) "
                    "VALUES(?,?,?)",
                    (activity_id, ref["id"], ref["revision"]),
                )
        view["guidance"] = (
            self.guidance(view["scores"], self.k.body.summary()) if view["enabled"] else []
        )
        return view

    def inspect(self, audience: str | None = None) -> dict:
        with self.db.transaction() as tx:
            view = self._view(tx, audience)
            view.pop("refs")
            history = []
            for row in tx.execute("SELECT * FROM affect_changes ORDER BY rowid DESC LIMIT 100"):
                memory = self.k.memory._row(tx, row["memory_id"])
                if audience is not None and not self.k.memory._usable(memory, audience):
                    continue
                valid = (
                    memory["status"] in ("active", "pending")
                    and memory["revision"] == row["memory_revision"]
                )
                history.append(
                    dict(row)
                    | {
                        "reason": memory["content"] if valid else "依据已失效",
                        "evidence_valid": valid,
                        "scope": memory["use_scope"],
                    }
                )
            revision = self._revision(tx)
        return view | {
            "history": history,
            "edit_revision": revision,
            "settings": self.k.config.get("affect"),
            "guidance": self.guidance(view["scores"], self.k.body.summary())
            if view["enabled"]
            else [],
        }

    def propose(self, activity_id: str, proposal: AffectProposal) -> dict:
        settings = self.settings()
        if not settings.enabled or not settings.automatic_updates:
            raise AdmissionDenied("自动感受记录已关闭")
        if not proposal.reason.strip():
            raise ValueError("请说明具体感受依据")
        self.k.assert_context(activity_id)
        now = timestamp(self.clock.now())
        with self.db.transaction() as tx:
            self.k.lifecycle.check_admission(tx, activity_id)
            activity = tx.execute("SELECT * FROM activities WHERE id=?", (activity_id,)).fetchone()
            existing = tx.execute(
                "SELECT id,status FROM affect_changes WHERE root_id=?", (activity["root_id"],)
            ).fetchone()
            if existing:
                return dict(existing) | {"duplicate": True}
            triggers = set(json.loads(activity["trigger_event_ids"]))
            for ref in proposal.source_refs:
                allowed = False
                if ref.startswith("event:") and ref[6:] in triggers:
                    allowed = bool(
                        tx.execute(
                            "SELECT 1 FROM events e JOIN inbox i ON i.event_id=e.id "
                            "WHERE e.id=? AND e.conversation_id IS ? AND i.status!='ignored'",
                            (ref[6:], activity["conversation_id"]),
                        ).fetchone()
                    )
                elif ref.startswith("tool:"):
                    allowed = bool(
                        tx.execute(
                            "SELECT 1 FROM tool_calls WHERE id=? AND activity_id=? "
                            "AND status='succeeded' AND evidence_kind!='none'",
                            (ref[5:], activity_id),
                        ).fetchone()
                    )
                if not allowed:
                    raise Conflict(
                        "感受需要本轮分配的真实留言或成功工具观察，不能只根据旧记忆反复变化"
                    )
                if tx.execute(
                    "SELECT 1 FROM affect_triggers WHERE source_ref=?", (ref,)
                ).fetchone():
                    raise Conflict("该来源已经用于感受记录，不能换根活动重复使用")
                self.k.memory._source(tx, ref)
                tx.execute("INSERT OR IGNORE INTO activity_sources VALUES(?,?)", (activity_id, ref))
            memory_id = self.k.memory._propose(
                tx,
                MemoryProposal(
                    kind="opinion",
                    subjects=["self"],
                    tier="recent",
                    source_refs=proposal.source_refs,
                    content=f"{now} 当时的短暂感受：{LABELS[proposal.signal]}。"
                    f"依据：{proposal.reason.strip()}。这是角色的感受判断，"
                    "不代表对他人或事情的事实结论。",
                ),
                activity_id=activity_id,
                pending=True,
            )
            delta = [
                value * (2 if proposal.intensity == "moderate" else 1)
                for value in SIGNALS[proposal.signal]
            ]
            key = str(uuid4())
            tx.execute(
                "INSERT INTO affect_changes(id,kind,memory_id,memory_revision,"
                "activity_id,root_id,status,"
                "signal,requested,manual_revision,created_at,expires_at,half_life_hours) "
                "VALUES(?,'delta',?,1,?,?,'pending',?,?,?,?,?,?)",
                (
                    key,
                    memory_id,
                    activity_id,
                    activity["root_id"],
                    proposal.signal,
                    encode(dict(zip(AXES, delta, strict=True))),
                    self._revision(tx),
                    now,
                    timestamp(self.clock.now() + timedelta(hours=settings.duration_hours)),
                    settings.half_life_hours,
                ),
            )
            tx.executemany(
                "INSERT INTO affect_triggers VALUES(?,?)",
                [(ref, key) for ref in proposal.source_refs],
            )
            audit(tx, "affect.proposed", key, {"signal": proposal.signal}, now)
        return {"id": key, "status": "pending"}

    def commit(self, activity_id: str) -> int:
        settings, now = self.settings(), timestamp(self.clock.now())
        with self.db.transaction() as tx:
            phase = tx.execute("SELECT phase,paused FROM characters WHERE id='main'").fetchone()
            if phase["paused"] or phase["phase"] == "sleeping":
                return 0
            rows = tx.execute(
                "SELECT * FROM affect_changes WHERE activity_id=? AND status='pending'",
                (activity_id,),
            ).fetchall()
            if not rows:
                return 0
            activity = tx.execute("SELECT * FROM activities WHERE id=?", (activity_id,)).fetchone()
            result = json.loads(activity["checkpoint"]).get("agent", {}).get("result")
            invalid = activity["status"] in ("cancelled", "failed")
            ready = activity["status"] == "completed" and result is not None
            try:
                self.k.memory._assert_context(tx, activity_id)
            except ContextInvalidated:
                invalid = True
            if not invalid and ready and result.get("delivery_id"):
                delivery = tx.execute(
                    "SELECT status FROM deliveries WHERE id=? AND activity_id=?",
                    (result["delivery_id"], activity_id),
                ).fetchone()
                if not delivery or delivery[0] in ("failed", "cancelled"):
                    invalid = True
                elif delivery[0] != "sent":
                    ready = False
            applied = 0
            for row in rows:
                memory = self.k.memory._row(tx, row["memory_id"])
                discard = (
                    invalid
                    or not settings.enabled
                    or not settings.automatic_updates
                    or row["manual_revision"] != self._revision(tx)
                    or row["expires_at"] <= now
                    or memory["status"] != "pending"
                    or memory["revision"] != row["memory_revision"]
                    or (memory["valid_until"] and memory["valid_until"] <= now)
                )
                if discard:
                    tx.execute(
                        "UPDATE affect_changes SET status='discarded' WHERE id=?", (row["id"],)
                    )
                    if memory["status"] == "pending":
                        tx.execute(
                            "UPDATE memories SET status='superseded',revision=revision+1,"
                            "updated_at=? WHERE id=?",
                            (now, memory["id"]),
                        )
                        self.k.memory._version(tx, memory["id"])
                    continue
                if not ready:
                    continue
                since = timestamp(self.clock.now() - timedelta(hours=24))
                used = tx.execute(
                    "SELECT coalesce(sum(abs(valence)),0) AS valence,"
                    "coalesce(sum(abs(tension)),0) AS tension,"
                    "coalesce(sum(abs(curiosity)),0) AS curiosity "
                    "FROM affect_changes WHERE kind='delta' AND status='applied' AND applied_at>=?",
                    (since,),
                ).fetchone()
                requested = json.loads(row["requested"])
                actual = {
                    axis: (1 if requested[axis] >= 0 else -1)
                    * min(abs(requested[axis]), max(0, settings.daily_change_limit - used[axis]))
                    for axis in AXES
                }
                tx.execute(
                    "UPDATE memories SET status='active',revision=revision+1,"
                    "updated_at=? WHERE id=?",
                    (now, memory["id"]),
                )
                self.k.memory._version(tx, memory["id"])
                tx.execute(
                    "UPDATE affect_changes SET status='applied',memory_revision=?,valence=?,"
                    "tension=?,curiosity=?,applied_at=? WHERE id=?",
                    (memory["revision"] + 1, *(actual[axis] for axis in AXES), now, row["id"]),
                )
                audit(tx, "affect.applied", row["id"], actual, now)
                applied += 1
            return applied

    def reconcile(self) -> None:
        for row in self.db.rows(
            "SELECT DISTINCT activity_id FROM affect_changes "
            "WHERE status='pending' AND activity_id IS NOT NULL"
        ):
            self.commit(row["activity_id"])

    def adjust(self, request: AffectAdjustment) -> dict:
        if not request.reason.strip():
            raise ValueError("请填写人工调整依据")
        settings, now = self.settings(), timestamp(self.clock.now())
        with self.db.transaction() as tx:
            revision = self._revision(tx)
            if revision != request.expected_revision:
                raise Conflict("感受基准已被其他管理操作调整，请刷新后重试")
            content = (
                f"{now} 管理员设定了当时的感受基准，说明：{request.reason.strip()}。"
                "这是人工设定，不是角色自主判断。"
            )
            source = self.k.memory._operator_source(tx, content, scope=request.scope)
            memory_id = self.k.memory._propose(
                tx,
                MemoryProposal(
                    kind="opinion",
                    subjects=["self"],
                    tier="recent",
                    content=content,
                    source_refs=[source],
                ),
                operator=True,
            )
            key = str(uuid4())
            tx.execute(
                "INSERT INTO affect_changes(id,kind,memory_id,memory_revision,status,"
                "signal,requested,manual_revision,"
                "valence,tension,curiosity,created_at,expires_at,half_life_hours,applied_at) "
                "VALUES(?,'baseline',?,1,'applied','manual','{}',?,?,?,?,?,?,?,?)",
                (
                    key,
                    memory_id,
                    revision + 1,
                    *(getattr(request, axis) for axis in AXES),
                    now,
                    timestamp(self.clock.now() + timedelta(hours=settings.duration_hours)),
                    settings.half_life_hours,
                    now,
                ),
            )
            tx.execute("UPDATE affect_state SET edit_revision=edit_revision+1 WHERE id='main'")
            audit(tx, "affect.adjusted", key, {"revision": revision + 1}, now)
        self.k.notify()
        return self.inspect()
