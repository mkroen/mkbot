"""可解释的日常状态与作息。数值推进不调用模型，不混入私人审阅理由。"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import TYPE_CHECKING
from uuid import uuid4
from zoneinfo import ZoneInfo

from pydantic import Field

from mkbot.character.rhythm import BodySettings, windows
from mkbot.domain.errors import AdmissionDenied, Conflict
from mkbot.domain.models import SleepRequest, StrictModel
from mkbot.runtime.clock import timestamp
from mkbot.runtime.lifecycle import audit
from mkbot.storage.database import encode

if TYPE_CHECKING:
    from mkbot.runtime.kernel import Kernel


class BodyAdjustment(StrictModel):
    expected_revision: int = Field(ge=1)
    energy: float = Field(ge=0, le=100)
    social_load: float = Field(ge=0, le=100)
    reason: str = Field(min_length=1, max_length=500)


class AwakeOverride(StrictModel):
    expected_revision: int = Field(ge=1)
    minutes: int = Field(default=60, ge=0, le=1440)


class BodyService:
    phase_events = {
        "sleep.requested": "winding_down",
        "sleep.entered": "sleeping",
        "sleep.waking": "waking",
        "sleep.awake": "awake",
        "sleep.window_missed": "awake",
    }

    def __init__(self, kernel: Kernel) -> None:
        self.k, self.db, self.clock = kernel, kernel.db, kernel.clock
        now = timestamp(self.clock.now())
        with self.db.transaction() as tx:
            phase = tx.execute("SELECT phase,sleep_plan FROM characters WHERE id='main'").fetchone()
            state = {
                "energy": 80.0,
                "social_load": 0.0,
                "as_of": now,
                "phase": phase["phase"],
                "awake_since": now,
                "minimum_awake_until": None,
                "keep_awake_until": None,
                "last_cycle": None,
                "nap_day": None,
                "nap_count": 0,
                "next_nap_after": None,
                "config_revision": self.k.config.get("body")["revision"],
                "audit_cursor": tx.execute("SELECT coalesce(max(seq),0) FROM audit").fetchone()[0],
                "last_reason": "使用初始状态，尚未反推历史活动",
            }
            tx.execute(
                "INSERT OR IGNORE INTO body_state(id,state) VALUES('main',?)", (encode(state),)
            )

    def settings(self) -> BodySettings:
        return BodySettings.model_validate(self.k.config.get("body")["content"])

    @staticmethod
    def _limit(value: float) -> float:
        return min(100.0, max(0.0, value))

    def _advance(self, state: dict, at: datetime, settings: BodySettings) -> None:
        start = datetime.fromisoformat(state["as_of"])
        if at <= start:
            return
        hours = (at - start).total_seconds() / 3600
        if settings.enabled:
            rate = (
                settings.sleep_recovery_per_hour
                if state["phase"] == "sleeping"
                else -settings.awake_energy_per_hour
            )
            state["energy"] = self._limit(state["energy"] + rate * hours)
            state["social_load"] = self._limit(
                state["social_load"] - settings.social_recovery_per_hour * hours
            )
        state["as_of"] = timestamp(at)

    def _project(self, tx) -> tuple[dict, int, list[dict]]:
        record = tx.execute("SELECT * FROM body_state WHERE id='main'").fetchone()
        state = json.loads(record["state"])
        config = self.k.config.get("body", state["config_revision"])
        settings = BodySettings.model_validate(config["content"])
        latest = tx.execute("SELECT coalesce(max(seq),0) FROM audit").fetchone()[0]
        events = tx.execute(
            "SELECT seq,event_type,entity_id,data,occurred_at FROM audit WHERE seq>? AND seq<=? "
            "AND (event_type IN ('sleep.requested','sleep.entered','sleep.waking','sleep.awake',"
            "'sleep.window_missed','model.finished','model.reconciled','tool.finished','tool.reconciled',"
            "'inbox.reviewed') OR (event_type='config.changed' AND entity_id='body')) ORDER BY seq",
            (state["audit_cursor"], latest),
        ).fetchall()
        effects, seen = [], set()

        def effect(key, kind, at, energy, social, detail, unmeasured=False):
            if (
                key in seen
                or tx.execute("SELECT 1 FROM body_effects WHERE key=?", (key,)).fetchone()
            ):
                return
            seen.add(key)
            energy = energy if settings.enabled else 0.0
            social = social if settings.enabled else 0.0
            previous_energy, previous_social = state["energy"], state["social_load"]
            state["energy"] = self._limit(previous_energy + energy)
            state["social_load"] = self._limit(previous_social + social)
            effects.append(
                {
                    "key": key,
                    "kind": kind,
                    "occurred_at": at,
                    "energy_delta": state["energy"] - previous_energy,
                    "social_delta": state["social_load"] - previous_social,
                    "unmeasured": int(unmeasured),
                    "detail": detail,
                    "config_revision": state["config_revision"],
                }
            )
            state["last_reason"] = detail

        for event in events:
            at = min(datetime.fromisoformat(event["occurred_at"]), self.clock.now())
            self._advance(state, at, settings)
            kind = event["event_type"]
            data = json.loads(event["data"])
            if kind == "config.changed":
                config = self.k.config.get("body", data["revision"])
                settings = BodySettings.model_validate(config["content"])
                state["config_revision"] = config["revision"]
                state["last_reason"] = "日常状态规则已更新"
            elif kind in self.phase_events:
                previous = state["phase"]
                state["phase"] = self.phase_events[kind]
                if kind == "sleep.entered":
                    active = self._window(at, settings)
                    if data.get("cycle_key"):
                        state["last_cycle"] = data["cycle_key"]
                    elif settings.circadian_enabled and active:
                        state["last_cycle"] = active["key"]
                    state["last_reason"] = "已经入睡，精力按休息时长恢复"
                elif kind == "sleep.waking":
                    state["awake_since"] = timestamp(at)
                    state["minimum_awake_until"] = timestamp(
                        at + timedelta(minutes=settings.minimum_awake_minutes)
                    )
                    state["next_nap_after"] = timestamp(
                        at + timedelta(minutes=settings.nap_cooldown_minutes)
                    )
                    active = self._window(at, settings)
                    if previous == "sleeping" and settings.circadian_enabled and active:
                        state["last_cycle"] = active["key"]
                    state["last_reason"] = "已醒来，保留最短清醒时间"
                elif kind == "sleep.window_missed":
                    state["last_reason"] = "错过原休息窗口，继续保持清醒"
            elif kind.startswith("model."):
                call = tx.execute(
                    "SELECT elapsed_ms FROM model_calls WHERE id=?", (event["entity_id"],)
                ).fetchone()
                if call:
                    elapsed = call[0]
                    cost = (
                        0
                        if elapsed is None
                        else min(3600, max(0, elapsed / 1000))
                        / 60
                        * settings.model_energy_per_minute
                    )
                    effect(
                        "model:" + event["entity_id"],
                        "model",
                        event["occurred_at"],
                        -cost,
                        0,
                        "按已记录的模型执行时长计算额外消耗"
                        if elapsed is not None
                        else "模型耗时未知，未估算额外消耗",
                        elapsed is None,
                    )
            elif kind.startswith("tool."):
                effect(
                    "tool:" + event["entity_id"],
                    "tool",
                    event["occurred_at"],
                    -settings.tool_energy_cost,
                    0,
                    "记录一次工具执行的额外消耗",
                )
            elif (
                kind == "inbox.reviewed"
                and data.get("activity_id")
                and data.get("decision") in ("reply", "no_reply")
            ):
                acted = tx.execute(
                    "SELECT 1 FROM activities a WHERE a.id=? AND a.status='completed' AND EXISTS "
                    "(SELECT 1 FROM model_calls m WHERE m.activity_id=a.id "
                    "AND m.status IN ('succeeded','invalidated'))",
                    (data["activity_id"],),
                ).fetchone()
                if acted:
                    for event_id in data["event_ids"]:
                        if tx.execute(
                            "SELECT 1 FROM events WHERE id=? AND kind IN ('private','group')",
                            (event_id,),
                        ).fetchone():
                            effect(
                                "input:" + event_id,
                                "interaction",
                                event["occurred_at"],
                                0,
                                settings.input_social_cost,
                                "审阅一条新的社交输入",
                            )
        self._advance(state, self.clock.now(), settings)
        state["audit_cursor"] = latest
        return state, record["edit_revision"], effects

    def _sync_in(self, tx) -> tuple[dict, int]:
        state, revision, effects = self._project(tx)
        tx.execute("UPDATE body_state SET state=? WHERE id='main'", (encode(state),))
        tx.executemany(
            "INSERT OR IGNORE INTO body_effects VALUES(?,?,?,?,?,?,?,?)",
            [
                tuple(
                    item[key]
                    for key in (
                        "key",
                        "kind",
                        "occurred_at",
                        "energy_delta",
                        "social_delta",
                        "unmeasured",
                        "detail",
                        "config_revision",
                    )
                )
                for item in effects
            ],
        )
        return state, revision

    def sync(self) -> dict:
        with self.db.transaction() as tx:
            state, _ = self._sync_in(tx)
        return state

    def peek(self) -> tuple[dict, int]:
        with self.db.transaction() as tx:
            state, revision, _ = self._project(tx)
        return state, revision

    @staticmethod
    def _window(now: datetime, settings: BodySettings) -> dict | None:
        return next(
            (item for item in windows(now, settings) if item["start"] <= now < item["earliest"]),
            None,
        )

    def _quiet_until(self, settings: BodySettings) -> datetime | None:
        scheduler = self.k.config.get("scheduler")["content"]
        external = scheduler.get("enabled", False) and scheduler.get("chat_enabled", True)
        rows = self.db.rows(
            "SELECT max(at) AS at FROM (SELECT e.received_at AS at FROM events e JOIN inbox i "
            "ON i.event_id=e.id WHERE i.status!='ignored' AND (? OR EXISTS "
            "(SELECT 1 FROM chat_conversations c WHERE c.id=e.conversation_id)) "
            "UNION ALL SELECT sent_at AS at FROM deliveries WHERE status='sent')",
            (external,),
        )
        return (
            datetime.fromisoformat(rows[0]["at"]) + timedelta(seconds=settings.chat_quiet_seconds)
            if rows[0]["at"]
            else None
        )

    def _decision(self, state: dict, now: datetime) -> dict:
        settings = self.settings()
        phase = self.k.lifecycle.state()
        if phase["paused"] or phase["phase"] != "awake":
            return {"due_at": None, "kind": None, "reason": "等待清醒或恢复运行"}
        if state["as_of"] > timestamp(now):
            return {
                "due_at": state["as_of"],
                "kind": "check",
                "reason": "等待状态时钟对齐，或由管理员重新校准",
            }
        barriers = [
            datetime.fromisoformat(state[key])
            for key in ("minimum_awake_until", "keep_awake_until")
            if state.get(key)
        ]
        earliest = max([now, *barriers])
        quiet = self._quiet_until(settings)
        active = self._window(now, settings)
        candidates = []
        if settings.circadian_enabled:
            for window in windows(now, settings):
                if window["earliest"] <= now or state["last_cycle"] == window["key"]:
                    continue
                due = max(window["start"], earliest)
                if quiet and quiet > due:
                    due = max(
                        earliest,
                        min(
                            quiet,
                            window["start"] + timedelta(minutes=settings.maximum_delay_minutes),
                        ),
                    )
                if (
                    due + timedelta(minutes=settings.minimum_sleep_minutes, seconds=-1)
                    > window["earliest"]
                ):
                    continue
                candidates.append(
                    {
                        "due_at": timestamp(due),
                        "kind": "circadian",
                        "reason": "到达配置的作息时间",
                        "window": window,
                    }
                )
                break
        if (
            settings.enabled
            and settings.fatigue_sleep_enabled
            and settings.nap_daily_limit
            and not (settings.circadian_enabled and active)
        ):
            day = now.date().isoformat()
            used = state["nap_count"] if state["nap_day"] == day else 0
            if used >= settings.nap_daily_limit:
                candidates.append(
                    {
                        "due_at": timestamp(
                            (now + timedelta(days=1)).replace(
                                hour=0, minute=0, second=0, microsecond=0
                            )
                        ),
                        "kind": "check",
                        "reason": "今日自动小睡已达上限，下一 UTC 日再检查",
                    }
                )
            if used < settings.nap_daily_limit:
                due = earliest
                if state.get("next_nap_after"):
                    due = max(due, datetime.fromisoformat(state["next_nap_after"]))
                due = max(
                    due,
                    datetime.fromisoformat(state["awake_since"])
                    + timedelta(minutes=settings.minimum_awake_minutes),
                )
                if quiet:
                    due = max(due, quiet)
                if state["energy"] > settings.fatigue_threshold:
                    if not settings.awake_energy_per_hour:
                        due = None
                    else:
                        due = max(
                            due,
                            now
                            + timedelta(
                                hours=(state["energy"] - settings.fatigue_threshold)
                                / settings.awake_energy_per_hour
                            ),
                        )
                if due:
                    candidates.append(
                        {
                            "due_at": timestamp(due),
                            "kind": "fatigue",
                            "reason": "精力偏低，安排短暂休息",
                        }
                    )
        return (
            min(candidates, key=lambda item: item["due_at"])
            if candidates
            else {"due_at": None, "kind": None, "reason": "等待下一次作息或状态变化"}
        )

    def next_at(self) -> str | None:
        state, _ = self.peek()
        return self._decision(state, self.clock.now())["due_at"]

    def should_rest(self, activity_id: str) -> bool:
        item = self.k.activities.get(activity_id)
        if item["kind"] == "chat":
            return False
        state, _ = self.peek()
        decision = self._decision(state, self.clock.now())
        return bool(
            decision["kind"] in ("circadian", "fatigue")
            and decision["due_at"]
            and decision["due_at"] <= timestamp(self.clock.now())
        )

    def tick(self) -> bool:
        with self.db.transaction() as tx:
            state, _ = self._sync_in(tx)
            now = self.clock.now()
            decision = self._decision(state, now)
            if (
                not decision["due_at"]
                or decision["due_at"] > timestamp(now)
                or decision["kind"] == "check"
            ):
                return False
            settings = self.settings()
            if decision["kind"] == "circadian":
                window = decision["window"]
                request = SleepRequest(
                    earliest_wake_at=window["earliest"],
                    latest_wake_at=window["latest"],
                    reason=decision["reason"],
                )
                state["last_cycle"] = window["key"]
            else:
                wake = now + timedelta(minutes=settings.nap_minutes)
                request = SleepRequest(
                    earliest_wake_at=wake, latest_wake_at=wake, reason=decision["reason"]
                )
                state["nap_count"] = (
                    state["nap_count"] + 1 if state["nap_day"] == now.date().isoformat() else 1
                )
                state["nap_day"] = now.date().isoformat()
                state["next_nap_after"] = timestamp(
                    wake + timedelta(minutes=settings.nap_cooldown_minutes)
                )
            tx.execute("UPDATE body_state SET state=? WHERE id='main'", (encode(state),))
            self.k.lifecycle.request_sleep_in(
                tx,
                request,
                origin=decision["kind"],
                timezone=settings.timezone,
                minimum_seconds=settings.minimum_sleep_minutes * 60,
                cycle_key=state["last_cycle"] if decision["kind"] == "circadian" else None,
            )
            self._sync_in(tx)
        return True

    def idle_multiplier(self) -> float:
        state, _ = self.peek()
        settings = self.settings()
        if settings.enabled and (
            state["energy"] <= settings.idle_energy_threshold
            or state["social_load"] >= settings.idle_social_threshold
        ):
            return settings.idle_slowdown_factor
        return 1.0

    def summary(self) -> dict:
        state, _ = self.peek()
        settings = self.settings()
        now = self.clock.now()
        return {
            "enabled": settings.enabled,
            "as_of": timestamp(now),
            "local_time": now.astimezone(ZoneInfo(settings.timezone)).isoformat(),
            "timezone": settings.timezone,
            "energy": round(state["energy"], 1) if settings.enabled else None,
            "social_load": round(state["social_load"], 1) if settings.enabled else None,
            "rest_recommended": settings.enabled
            and (
                state["energy"] <= settings.idle_energy_threshold
                or state["social_load"] >= settings.idle_social_threshold
            ),
            "circadian_enabled": settings.circadian_enabled,
        }

    def inspect(self) -> dict:
        state, revision = self.peek()
        now = self.clock.now()
        decision = self._decision(state, now)
        available = windows(now, self.settings())
        upcoming = decision.get("window") or next(
            (
                item
                for item in available
                if item["earliest"] > now and item["key"] != state["last_cycle"]
            ),
            None,
        )
        history = self.db.rows(
            "SELECT kind,occurred_at,energy_delta,social_delta,unmeasured,detail FROM body_effects "
            "ORDER BY occurred_at DESC,rowid DESC LIMIT 50"
        )
        current = self.k.lifecycle.state()
        return {
            "state": state
            | {"energy": round(state["energy"], 1), "social_load": round(state["social_load"], 1)},
            "edit_revision": revision,
            "settings": self.k.config.get("body"),
            "summary": self.summary(),
            "next_check_at": current["wake_at"]
            if current["phase"] == "sleeping" and not current["paused"]
            else decision["due_at"],
            "reason": "等待已保存的唤醒时刻"
            if current["phase"] == "sleeping" and not current["paused"]
            else decision["reason"],
            "history": history,
            "window": {
                key: timestamp(value) if isinstance(value, datetime) else value
                for key, value in upcoming.items()
            }
            if upcoming
            else None,
            "sleep_plan": current["sleep_plan"],
            "lifecycle": {key: current[key] for key in ("phase", "paused", "health", "wake_at")},
            "clock_adjusted": state["as_of"] > timestamp(now),
        }

    def adjust(self, request: BodyAdjustment) -> dict:
        if not request.reason.strip():
            raise ValueError("请填写调整依据")
        now = timestamp(self.clock.now())
        with self.db.transaction() as tx:
            state, revision = self._sync_in(tx)
            if revision != request.expected_revision:
                raise Conflict("状态已被其他管理操作调整，请刷新后重试")
            tx.execute(
                "INSERT INTO body_effects VALUES(?,?,?,?,?,?,?,?)",
                (
                    "manual:" + str(uuid4()),
                    "manual",
                    now,
                    request.energy - state["energy"],
                    request.social_load - state["social_load"],
                    0,
                    request.reason.strip(),
                    state["config_revision"],
                ),
            )
            state |= {
                "energy": request.energy,
                "social_load": request.social_load,
                "last_reason": "管理员调整了日常状态",
            }
            if state["as_of"] > now:
                state["as_of"] = now
                state["awake_since"] = now
            tx.execute(
                "UPDATE body_state SET state=?,edit_revision=edit_revision+1 WHERE id='main'",
                (encode(state),),
            )
            audit(tx, "body.adjusted", "main", {"revision": revision + 1}, now)
        self.k.notify()
        return self.inspect()

    def keep_awake(self, request: AwakeOverride) -> dict:
        now = self.clock.now()
        with self.db.transaction() as tx:
            state, revision = self._sync_in(tx)
            if revision != request.expected_revision:
                raise Conflict("管理状态已变化，请刷新后重试")
            current = tx.execute("SELECT phase,paused FROM characters WHERE id='main'").fetchone()
            if current["paused"]:
                raise AdmissionDenied("请先解除运维暂停")
            if request.minutes and current["phase"] in ("sleeping", "winding_down"):
                self.k.lifecycle._wake(tx, "operator", timestamp(now))
                state, _ = self._sync_in(tx)
            state["keep_awake_until"] = (
                timestamp(now + timedelta(minutes=request.minutes)) if request.minutes else None
            )
            state["last_cycle"] = None
            state["last_reason"] = "管理员临时调整了清醒安排"
            tx.execute(
                "UPDATE body_state SET state=?,edit_revision=edit_revision+1 WHERE id='main'",
                (encode(state),),
            )
            audit(
                tx,
                "body.awake_override",
                "main",
                {"until": state["keep_awake_until"]},
                timestamp(now),
            )
        self.k.notify()
        return self.inspect()
