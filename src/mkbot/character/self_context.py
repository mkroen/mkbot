"""从持久记录构建角色近况；意图、观察和记忆各自保留类型与来源。"""

from __future__ import annotations

from datetime import timedelta
from itertools import islice, zip_longest
from typing import TYPE_CHECKING

from pydantic import Field

from mkbot.domain.errors import ContextInvalidated, NotFound
from mkbot.domain.models import StrictModel
from mkbot.runtime.clock import timestamp
from mkbot.storage.database import encode

if TYPE_CHECKING:
    from mkbot.runtime.kernel import Kernel


class SelfContextSettings(StrictModel):
    enabled: bool = True
    recent_days: int = Field(default=7, ge=1, le=90)
    max_memories: int = Field(default=4, ge=0, le=12)
    max_activities: int = Field(default=3, ge=0, le=10)
    max_context_chars: int = Field(default=6000, ge=1000, le=20000)


class SelfContextQuery(StrictModel):
    # None 仅供管理总览；模型入口总是从实际活动读取受众。
    audience: str | None = Field(default=None, min_length=1, max_length=200)
    days: int = Field(default=7, ge=1, le=90)


class SelfContextService:
    kinds_by_category = {
        "current_state": ("current_state",),
        "experience": ("experience",),
        "perspective": ("opinion", "inference"),
        "interest": ("preference",),
        "fact": ("fact", "boundary"),
    }
    categories = tuple(kinds_by_category)

    def __init__(self, kernel: Kernel) -> None:
        self.k, self.db, self.clock = kernel, kernel.db, kernel.clock

    def settings(self) -> SelfContextSettings:
        return SelfContextSettings.model_validate(self.k.config.get("self_context")["content"])

    @classmethod
    def category(cls, kind: str) -> str:
        return next((key for key, kinds in cls.kinds_by_category.items() if kind in kinds), "fact")

    def state(self) -> dict:
        state = self.k.lifecycle.state()
        return {key: state[key] for key in ("phase", "paused", "health", "wake_at")} | {
            "body": self.k.body.summary()
        }

    def _memories(self, audience: str | None, days: int) -> list[dict]:
        now = timestamp(self.clock.now())
        since = timestamp(self.clock.now() - timedelta(days=days))
        conditions = [
            "status='active'",
            "tier IN ('recent','long')",
            "valid_from<=?",
            "(valid_until IS NULL OR valid_until>?)",
            "EXISTS(SELECT 1 FROM json_each(subjects) WHERE value='self')",
            "(kind!='experience' OR occurred_at>=?)",
        ]
        args = [now, now, since]
        if audience is not None:
            conditions.append("EXISTS(SELECT 1 FROM json_each(use_scope) WHERE value IN ('*',?))")
            args.append(audience)
            if audience != "@self":
                conditions.append(
                    "EXISTS(SELECT 1 FROM json_each(disclosure_scope) WHERE value IN ('*',?))"
                )
                args.append(audience)
        sql = (
            "SELECT id FROM memories WHERE "
            + " AND ".join(conditions)
            + " AND kind IN (SELECT value FROM json_each(?))"
            + " ORDER BY occurred_at DESC,importance DESC,rowid DESC"
        )
        with self.db.read() as tx:

            def eligible(kinds):
                for found in tx.execute(sql, [*args, encode(kinds)]):
                    row = self.k.memory._row(tx, found["id"], audience=audience)
                    if audience is None or self.k.memory._usable(row, audience):
                        yield row

            # 各类按发生时间轮流提供有效记录，再使用同一个总上限。
            streams = [eligible(kinds) for kinds in self.kinds_by_category.values()]
            ordered = (
                item for batch in zip_longest(*streams) for item in batch if item is not None
            )
            return list(islice(ordered, 101))

    def _valid_activity(self, activity_id: str, *, allow_stale: bool = False) -> bool:
        try:
            self.k.memory.assert_context(activity_id, activity_versions=not allow_stale)
        except ContextInvalidated:
            return False
        return True

    @staticmethod
    def _last_observation(tx, activity_id):
        return tx.execute(
            "SELECT id,tool,result,finished_at FROM tool_calls t WHERE activity_id=? "
            "AND status='succeeded' AND evidence_kind!='none' AND result IS NOT NULL "
            "AND NOT EXISTS (SELECT 1 FROM memory_suppression WHERE source_id='tool:'||t.id) "
            "ORDER BY finished_at DESC,rowid DESC LIMIT 1",
            (activity_id,),
        ).fetchone()

    def check_observation_in(self, tx, activity_id, version, audience, source_ref):
        activity = tx.execute(
            "SELECT 1 FROM activities WHERE id=? AND version=? AND coalesce(conversation_id,"
            "'@self')=? AND kind NOT IN ('chat','long_term_goal','memory_consolidation') "
            "AND origin!='maintenance'",
            (activity_id, version, audience),
        ).fetchone()
        current = self._last_observation(tx, activity_id) if activity else None
        if not current or "tool:" + current["id"] != source_ref:
            raise NotFound("这个范围内没有该项观察")
        try:
            self.k.memory._assert_context(tx, activity_id)
        except ContextInvalidated:
            raise NotFound("这个范围内没有该项观察") from None

    def _activity_item(self, row: dict, audience: str | None) -> dict:
        stale = not self._valid_activity(row["id"])
        with self.db.read() as tx:
            item = self._last_observation(tx, row["id"]) if audience is None or not stale else None
        observed = []
        if item is not None:
            observed.append(
                {
                    "source_ref": "tool:" + item["id"],
                    "tool": item["tool"],
                    "observed_at": item["finished_at"],
                    "result_excerpt": item["result"][:1200],
                    "truncated": len(item["result"]) > 1200,
                }
            )
        unresolved = self.db.rows(
            "SELECT count(*) AS n FROM work WHERE activity_id=? "
            "AND status IN ('running','unknown')",
            (row["id"],),
        )[0]["n"]
        return {
            "id": row["id"],
            "version": row["version"],
            "kind": row["kind"],
            "audience": row["conversation_id"] or "@self",
            "status": row["status"],
            "goal": row["goal"][:400],
            "goal_truncated": len(row["goal"]) > 400,
            "goal_is_intent": True,
            "steps": row["steps"],
            "updated_at": row["updated_at"],
            "due_at": row["due_at"],
            "unresolved_work": unresolved,
            "context_stale": stale,
            "confirmed_observations": observed,
        }

    def _activities(
        self,
        audience: str | None,
        days: int,
        current: dict | None = None,
        *,
        allow_stale: bool = False,
    ) -> list[dict]:
        conditions = [
            "a.kind NOT IN ('chat','long_term_goal','memory_consolidation')",
            "a.origin!='maintenance'",
            "NOT EXISTS(SELECT 1 FROM context_invalidations x WHERE x.activity_id=a.id)",
            "(a.status NOT IN ('completed','cancelled','failed') OR a.updated_at>=?)",
        ]
        args = [timestamp(self.clock.now() - timedelta(days=days))]
        if audience is not None:
            conditions.append("coalesce(a.conversation_id,'@self')=?")
            args.append(audience)
        if current:
            conditions.append("a.root_id!=?")
            args.append(current["root_id"])
        rows = self.db.rows(
            "SELECT a.* FROM activities a WHERE "
            + " AND ".join(conditions)
            + " ORDER BY a.status IN ('completed','cancelled','failed'),a.updated_at DESC,"
            "a.rowid DESC LIMIT 101",
            tuple(args),
        )
        return [
            self._activity_item(row, audience)
            for row in rows
            if self._valid_activity(row["id"], allow_stale=allow_stale)
        ]

    def _plans(self, audience: str | None) -> list[dict]:
        rows = self.db.rows(
            "SELECT a.id,a.goal,a.status,a.due_at,a.conversation_id,a.version,"
            "p.next_step,p.progress "
            "FROM activity_plans p JOIN activities a ON a.id=p.activity_id "
            "WHERE a.status IN ('waiting','paused') AND (? IS NULL OR "
            "coalesce(a.conversation_id,'@self')=?) ORDER BY a.due_at IS NULL,"
            "a.due_at,a.rowid LIMIT 100",
            (audience, audience),
        )
        return [
            row
            | {
                "audience": row["conversation_id"] or "@self",
                "progress_is_reported": True,
                "context_stale": not self._valid_activity(row["id"]),
            }
            for row in rows
            if self._valid_activity(row["id"], allow_stale=True)
        ]

    def _pack(
        self, audience: str, current: dict | None = None, *, candidates_for_prompt=None
    ) -> dict:
        settings, memory_settings = self.settings(), self.k.memory.settings()
        result = {
            "snapshot_at": timestamp(self.clock.now()),
            "audience": audience,
            "enabled": settings.enabled,
            "state": self.state(),
            "memories": [],
            "activities": [],
            "more_memories_available": False,
            "more_activities_available": False,
        }
        if not settings.enabled:
            return result
        candidates = self._memories(audience, settings.recent_days)
        # 留出普通话题召回的名额和字符额度，不把每轮上下文都占成自传。
        maximum = min(settings.max_memories, max(0, memory_settings.context_max_items - 1))
        memory_cap = min(memory_settings.context_max_chars // 2, settings.max_context_chars // 2)
        used = 0
        for row in candidates[:100]:
            item = self.k.memory.context_item(row)
            if candidates_for_prompt is not None and maximum:
                candidates_for_prompt.append(item)
            if len(result["memories"]) >= maximum:
                continue
            size = len(encode(item))
            if used + size > memory_cap:
                continue
            result["memories"].append(item)
            if len(encode(result)) > settings.max_context_chars:
                result["memories"].pop()
                continue
            used += size
        work = self._activities(audience, settings.recent_days, current)
        for item in work:
            if len(result["activities"]) >= settings.max_activities:
                break
            result["activities"].append(item)
            if len(encode(result)) > settings.max_context_chars:
                result["activities"].pop()
        result["more_memories_available"] = len(candidates) > len(result["memories"])
        result["more_activities_available"] = len(work) > len(result["activities"])
        return result

    def for_activity(self, activity: dict, *, candidates_for_prompt=None) -> dict | None:
        if not self.settings().enabled:
            return None
        activity = self.k.activities.get(activity["id"])
        with self.db.transaction() as tx:
            self.k.lifecycle.check_admission(tx, activity["id"])
        result = self._pack(
            activity["conversation_id"] or "@self",
            activity,
            candidates_for_prompt=candidates_for_prompt,
        )
        references = [
            {"id": item["id"], "revision": item["revision"]}
            for item in result["memories"]
            if candidates_for_prompt is None
        ]
        with self.db.transaction() as tx:
            self.k.lifecycle.check_admission(tx, activity["id"])
            self.k.memory._assert_context(tx, activity["id"], references)
            tx.executemany(
                "INSERT OR IGNORE INTO memory_selections(activity_id,memory_id,revision) "
                "VALUES(?,?,?)",
                [(activity["id"], ref["id"], ref["revision"]) for ref in references],
            )
            for item in result["activities"]:
                self.k.memory.select_activity_in(tx, item["id"], activity["id"], item["version"])
                self.k.memory.select_sources_in(
                    tx,
                    activity["id"],
                    [observation["source_ref"] for observation in item["confirmed_observations"]],
                )
        return result

    def inspect(self, query: SelfContextQuery) -> dict:
        """管理读取与预览不会选入上下文、强化记忆或发起模型调用。"""
        memories = self._memories(query.audience, query.days)
        activities = self._activities(query.audience, query.days, allow_stale=True)
        plans = self._plans(query.audience)
        groups = {key: [] for key in self.categories}
        for row in memories[:100]:
            groups[self.category(row["kind"])].append(row)
        return {
            "as_of": timestamp(self.clock.now()),
            "audience": query.audience,
            "mode": "management" if query.audience is None else "audience",
            "persona": self.k.config.get("persona"),
            "state": self.state(),
            "memories": groups,
            "activities": activities[:100],
            "plans": plans,
            "has_more": len(memories) > 100 or len(activities) > 100,
            "settings": self.settings().model_dump(mode="json"),
            "context_preview": self._pack(query.audience) if query.audience is not None else None,
        }
