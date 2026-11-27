"""角色状态与工作准入共用 SQLite 写事务，避免入睡检查与新工作启动竞态。"""

import json
import random
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Any, Literal
from uuid import uuid4

from mkbot.domain.errors import AdmissionDenied, Conflict, NotFound
from mkbot.domain.models import Phase, SleepRequest
from mkbot.runtime.clock import Clock, timestamp
from mkbot.storage.database import Database, encode

WorkOutcome = Literal["succeeded", "failed", "cancelled", "unknown"]


def audit(tx: sqlite3.Connection, event: str, entity: str, data: dict[str, Any], now: str) -> None:
    tx.execute(
        "INSERT INTO audit(event_type,entity_id,data,occurred_at) VALUES(?,?,?,?)",
        (event, entity, encode(data), now),
    )


def check_admission_in(tx: sqlite3.Connection, activity_id: str | None = None) -> None:
    state = tx.execute("SELECT phase,paused FROM characters WHERE id='main'").fetchone()
    if state["paused"] or state["phase"] == Phase.SLEEPING:
        raise AdmissionDenied("角色已暂停或正在睡眠")
    if activity_id:
        activity = tx.execute("SELECT status FROM activities WHERE id=?", (activity_id,)).fetchone()
        if not activity or activity["status"] != "running":
            raise AdmissionDenied("活动未在执行状态")
    if state["phase"] == Phase.WINDING_DOWN and activity_id is None:
        raise AdmissionDenied("正在收尾，暂不接取新的工作")


class Lifecycle:
    def __init__(self, db: Database, clock: Clock, *, name: str = "mkbot") -> None:
        self.db, self.clock = db, clock
        with db.transaction() as tx:
            tx.execute(
                "INSERT OR IGNORE INTO characters(id,name,self_id,updated_at) VALUES(?,?,?,?)",
                ("main", name, "mkbot", timestamp(clock.now())),
            )

    def state(self) -> dict[str, Any]:
        result = self.db.rows("SELECT * FROM characters WHERE id='main'")[0]
        result["paused"] = bool(result["paused"])
        if result["sleep_plan"]:
            with self.db.read() as tx:
                result["sleep_plan"] = self.sleep_details_in(tx, json.loads(result["sleep_plan"]))
        result["work"] = self.db.rows(
            "SELECT w.*,j.state AS remote_state,j.next_poll_at,j.polls AS remote_polls,"
            "c.state AS cancellation_state,j.deferred_until,"
            "(j.outcome IS NULL AND j.deferred_until>?) AS remote_deferred "
            "FROM work w LEFT JOIN tool_calls t "
            "ON t.work_id=w.id LEFT JOIN remote_jobs j ON j.call_id=t.id "
            "LEFT JOIN remote_job_controls c ON c.call_id=j.call_id AND c.kind='cancel' "
            "WHERE w.status IN ('running','unknown') ORDER BY w.started_at",
            (timestamp(self.clock.now()),),
        )
        result["health"] = (
            "degraded" if any(w["status"] == "unknown" for w in result["work"]) else "healthy"
        )
        return result

    def check_admission(self, tx: sqlite3.Connection, activity_id: str | None = None) -> None:
        check_admission_in(tx, activity_id)

    def request_sleep(self, request: SleepRequest, *, fraction: float | None = None) -> dict:
        with self.db.transaction() as tx:
            self.request_sleep_in(tx, request, fraction=fraction)
        return self.state()

    @staticmethod
    def sleep_details_in(tx, plan):
        owner = plan.get("decision_activity_id")
        if not owner:
            return plan
        row = tx.execute(
            """SELECT json_extract(d.payload,'$.reason') AS reason FROM activity_decisions d
               WHERE d.activity_id=? AND d.kind='sleep' AND d.status IN ('pending','applied')
               AND NOT EXISTS (SELECT 1 FROM context_invalidations x
                               WHERE x.activity_id=d.activity_id)""",
            (owner,),
        ).fetchone()
        return plan | {"reason": row["reason"] if row else "入睡依据已清理"}

    def request_sleep_in(
        self,
        tx: sqlite3.Connection,
        request: SleepRequest,
        *,
        fraction: float | None = None,
        origin: str = "requested",
        timezone: str = "UTC",
        minimum_seconds: int = 0,
        cycle_key: str | None = None,
        decision_activity_id: str | None = None,
    ) -> None:
        """作息变更和调用方的终止决定使用同一事务，重启不重复应用旧决定。"""
        now = self.clock.now()
        if request.earliest_wake_at <= now:
            raise ValueError("唤醒时间必须在未来")
        fraction = random.random() if fraction is None else fraction
        if not 0 <= fraction <= 1:
            raise ValueError("唤醒窗口选择值须在 0 到 1 之间")
        duration = request.latest_wake_at - request.earliest_wake_at
        wake_at = request.earliest_wake_at + timedelta(seconds=duration.total_seconds() * fraction)
        plan = request.model_dump(mode="json") | {
            "selected_wake_at": timestamp(wake_at),
            "origin": origin,
            "timezone": timezone,
            "minimum_seconds": minimum_seconds,
            "cycle_key": cycle_key,
        }
        if decision_activity_id:
            plan.pop("reason")
            plan["decision_activity_id"] = decision_activity_id
        state = tx.execute("SELECT * FROM characters WHERE id='main'").fetchone()
        if state["paused"] or state["phase"] != Phase.AWAKE:
            raise Conflict("仅清醒且未暂停时可以提出新的睡眠计划")
        tx.execute(
            "UPDATE characters SET phase=?,sleep_plan=?,wake_at=?,"
            "version=version+1,updated_at=? WHERE id='main'",
            (Phase.WINDING_DOWN, encode(plan), timestamp(wake_at), timestamp(now)),
        )
        audit(tx, "sleep.requested", "main", plan, timestamp(now))
        if request.defer_own_orders:
            self.queue_sleep_deferrals_in(tx)
        self.try_sleep(tx)

    def queue_sleep_deferrals_in(self, tx):
        """只为本次作息中角色自己的自主订单登记申请，网络操作由作业计时器接管。"""
        tx.execute(
            "INSERT INTO remote_job_controls(request_key,call_id,kind,target_at,state,requested_at)"
            " SELECT lower(hex(randomblob(16))),j.call_id,'defer',c.wake_at,'queued',? "
            "FROM remote_jobs j JOIN tool_calls t ON t.id=j.call_id "
            "JOIN activities a ON a.id=t.activity_id JOIN characters c ON c.id='main' "
            "WHERE c.phase='winding_down' AND json_extract(c.sleep_plan,'$.defer_own_orders')=1 "
            "AND j.can_defer=1 AND j.remote_id IS NOT NULL AND j.outcome IS NULL "
            "AND coalesce(j.deferred_until,'')<c.wake_at AND a.conversation_id IS NULL "
            "AND a.origin IN ('autonomous','maintenance') "
            "ON CONFLICT(call_id,kind,target_at) DO NOTHING",
            (timestamp(self.clock.now()),),
        )

    def try_sleep(self, tx: sqlite3.Connection) -> bool:
        state = tx.execute("SELECT * FROM characters WHERE id='main'").fetchone()
        if state["paused"] or state["phase"] != Phase.WINDING_DOWN:
            return False
        occupied = tx.execute(
            "SELECT (SELECT count(*) FROM work w WHERE w.status IN ('running','unknown') "
            "AND NOT (w.status='running' AND EXISTS(SELECT 1 FROM tool_calls t JOIN remote_jobs j "
            "ON j.call_id=t.id WHERE t.work_id=w.id AND j.outcome IS NULL AND j.deferred_until>=? "
            "AND j.deferred_until>?))) + "
            "(SELECT count(*) FROM activities WHERE status='running') + "
            "(SELECT count(*) FROM deliveries WHERE status IN "
            "('pending','sending','unknown'))",
            (state["wake_at"], timestamp(self.clock.now())),
        ).fetchone()[0]
        if occupied:
            return False
        now = timestamp(self.clock.now())
        plan = json.loads(state["sleep_plan"])
        remaining = (datetime.fromisoformat(state["wake_at"]) - self.clock.now()).total_seconds()
        if remaining + 1 < plan.get("minimum_seconds", 0) or state["wake_at"] <= now:
            tx.execute(
                "UPDATE characters SET phase='awake',sleep_plan=NULL,wake_at=NULL,"
                "version=version+1,updated_at=? WHERE id='main'",
                (now,),
            )
            audit(tx, "sleep.window_missed", "main", {}, now)
            return False
        plan["sleep_started_at"] = now
        tx.execute(
            "UPDATE characters SET phase='sleeping',sleep_plan=?,version=version+1,"
            "updated_at=? WHERE id='main'",
            (encode(plan), now),
        )
        audit(tx, "sleep.entered", "main", plan, now)
        return True

    def tick(self) -> bool:
        """只推进确定性的作息状态；不执行模型或把积压任务全部补跑。"""
        now = timestamp(self.clock.now())
        with self.db.transaction() as tx:
            state = tx.execute("SELECT * FROM characters WHERE id='main'").fetchone()
            if state["paused"]:
                return False
            if state["phase"] == Phase.SLEEPING and state["wake_at"] <= now:
                self._wake(tx, "timer", now)
                return True
            return self.try_sleep(tx)

    def _wake(self, tx: sqlite3.Connection, reason: str, now: str) -> None:
        tx.execute(
            "UPDATE characters SET phase='waking',sleep_plan=NULL,wake_at=NULL,"
            "version=version+1,updated_at=? WHERE id='main'",
            (now,),
        )
        audit(tx, "sleep.waking", "main", {"reason": reason}, now)

    def wake(self) -> dict:
        with self.db.transaction() as tx:
            state = tx.execute("SELECT * FROM characters WHERE id='main'").fetchone()
            if state["paused"]:
                raise AdmissionDenied("请先解除运维暂停")
            if state["phase"] in (Phase.SLEEPING, Phase.WINDING_DOWN):
                self._wake(tx, "operator", timestamp(self.clock.now()))
        return self.state()

    def finish_waking(self) -> None:
        now = timestamp(self.clock.now())
        with self.db.transaction() as tx:
            changed = tx.execute(
                "UPDATE characters SET phase='awake',version=version+1,updated_at=? "
                "WHERE id='main' AND phase='waking' AND paused=0",
                (now,),
            ).rowcount
            if changed:
                audit(tx, "sleep.awake", "main", {}, now)

    def pause(self, paused: bool) -> dict:
        with self.db.transaction() as tx:
            tx.execute(
                "UPDATE characters SET paused=?,version=version+1,updated_at=? WHERE id='main'",
                (int(paused), timestamp(self.clock.now())),
            )
            audit(tx, "runtime.pause", "main", {"paused": paused}, timestamp(self.clock.now()))
        if not paused:
            self.tick()
        return self.state()

    def start_work(self, kind: str, activity_id: str | None = None) -> str:
        with self.db.transaction() as tx:
            return self.start_work_in(tx, kind, activity_id)

    def start_work_in(self, tx, kind: str, activity_id: str | None = None) -> str:
        work_id = str(uuid4())
        now = timestamp(self.clock.now())
        self.check_admission(tx, activity_id)
        tx.execute(
            "INSERT INTO work(id,activity_id,kind,status,started_at) VALUES(?,?,?,'running',?)",
            (work_id, activity_id, kind, now),
        )
        audit(tx, "work.started", work_id, {"kind": kind, "activity_id": activity_id}, now)
        return work_id

    def finish_work(self, work_id: str, outcome: WorkOutcome, *, detail: str = "") -> None:
        with self.db.transaction() as tx:
            self.finish_work_in(tx, work_id, outcome, detail=detail)

    def finish_work_in(self, tx, work_id: str, outcome: WorkOutcome, *, detail: str = "") -> None:
        if outcome not in ("succeeded", "failed", "cancelled", "unknown"):
            raise ValueError("未知的工作结果")
        now = timestamp(self.clock.now())
        row = tx.execute("SELECT * FROM work WHERE id=?", (work_id,)).fetchone()
        if not row:
            raise NotFound("工作不存在")
        if row["status"] not in ("running", "unknown"):
            if row["status"] == outcome:
                return
            raise Conflict("已经结束的工作不能改写结果")
        tx.execute(
            "UPDATE work SET status=?,detail=?,finished_at=? WHERE id=?",
            (outcome, detail, now, work_id),
        )
        audit(tx, "work.finished", work_id, {"outcome": outcome, "detail": detail}, now)
        self.try_sleep(tx)

    @asynccontextmanager
    async def work(self, kind: str, activity_id: str | None = None) -> AsyncIterator[str]:
        work_id = self.start_work(kind, activity_id)
        try:
            yield work_id
        except BaseException:
            # 外部工具可能已经执行；交给结果核对而非假定远端停止。
            outcome = "unknown" if kind in ("tool", "delivery") else "failed"
            self.finish_work(work_id, outcome, detail="执行被异常中断")
            raise
        else:
            self.finish_work(work_id, "succeeded")

    def recover(self) -> None:
        """进程重启只核对持久状态，未知副作用不自动重试。"""
        now = timestamp(self.clock.now())
        with self.db.transaction() as tx:
            # 向量查询只读。没有同时提交到本机的向量不能使用，供应商的实际用量另行核对。
            incomplete = (
                "SELECT id FROM model_calls WHERE operation='embedding' AND status='running'"
            )
            tx.execute(
                f"UPDATE reservations SET state='unknown' WHERE id IN ({incomplete}) "
                "AND state='reserved'"
            )
            tx.execute(
                "UPDATE work SET status='failed',detail='未收到向量，使用关键词',finished_at=? "
                "WHERE id IN (SELECT work_id FROM model_calls WHERE operation='embedding' "
                "AND status='running')",
                (now,),
            )
            tx.execute(
                "UPDATE model_calls SET status='failed',error_kind='interrupted',finished_at=? "
                "WHERE operation='embedding' AND status='running'",
                (now,),
            )
            changed = tx.execute(
                "UPDATE work SET status='unknown',detail='进程中断，等待结果核对' "
                "WHERE status='running' AND NOT EXISTS (SELECT 1 FROM remote_jobs j "
                "JOIN tool_calls t ON t.id=j.call_id WHERE t.work_id=work.id "
                "AND j.state IN ('waiting','polling','held','received'))"
            ).rowcount
            tx.execute(
                "UPDATE deliveries SET status='unknown',error='进程中断，需核对回执',updated_at=? "
                "WHERE status='sending'",
                (now,),
            )
            tx.execute(
                "UPDATE activities SET status='interrupted',version=version+1,updated_at=? "
                "WHERE status='running'",
                (now,),
            )
            if changed:
                tx.execute("UPDATE characters SET health='degraded' WHERE id='main'")
            audit(tx, "runtime.recovered", "main", {"unknown_work": changed}, now)
        self.tick()

    def next_wake_at(self) -> datetime | None:
        state = self.state()
        if state["paused"] or state["phase"] != Phase.SLEEPING:
            return None
        return datetime.fromisoformat(state["wake_at"])
