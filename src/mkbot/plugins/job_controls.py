"""在原订单上申请取消或延期。申请、服务端确认和最终结果分别持久化。"""

import asyncio
from datetime import datetime, timedelta
from uuid import uuid4

from mkbot.domain.errors import (
    AdmissionDenied,
    BudgetExceeded,
    Conflict,
    ContextInvalidated,
    NotFound,
)
from mkbot.plugins.contracts import (
    AcceptedJob,
    DeferredJob,
    JobCancellation,
    JobDeferral,
    JobReceipt,
    PluginOfferChanged,
    ToolRejected,
)
from mkbot.runtime.clock import timestamp
from mkbot.runtime.lifecycle import audit


class JobControls:
    def __init__(self, jobs):
        self.jobs, self.k, self.db, self.clock = jobs, jobs.k, jobs.db, jobs.clock

    @staticmethod
    def _final(row):
        return {
            "state": "received" if row["state"] == "received" else "finished",
            "outcome": row["outcome"],
        }

    @staticmethod
    def _status(control, row):
        result = {"state": control["state"], "outcome": None}
        if control["confirmed_until"]:
            result["deferred_until"] = row["deferred_until"]
        return result

    def _tool(self, tx, row, kind, target):
        if row["state"] not in ("waiting", "polling", "held") or not row["remote_id"]:
            raise Conflict("仅可对已受理并保存原订单号的作业提出申请")
        state = tx.execute("SELECT phase,paused,wake_at FROM characters WHERE id='main'").fetchone()
        if state["paused"] or state["phase"] == "sleeping":
            raise AdmissionDenied("角色已暂停或正在睡眠")
        if kind == "defer":
            if (
                state["phase"] != "winding_down"
                or target != state["wake_at"]
                or target <= timestamp(self.clock.now())
            ):
                raise Conflict("本次唤醒计划已变化，请刷新后核对延期时间")
            if tx.execute(
                "SELECT 1 FROM remote_job_controls WHERE call_id=? AND kind='cancel' "
                "AND state!='declined'",
                (row["call_id"],),
            ).fetchone():
                raise Conflict("原订单正在等待取消结果")
        if not self.k.recovery._context_valid(tx, row["activity_id"], tool_receipt=True):
            raise ContextInvalidated("原活动依据已失效，等待原回执")
        tool = self.jobs._pinned_tool(row)
        if not tool.remote_job or not getattr(tool.remote_job, kind):
            raise Conflict(
                "原插件未提供取消订单的入口" if kind == "cancel" else "原插件未提供延期入口"
            )
        return tool

    def info(self, call_id):
        with self.db.read() as tx:
            row = self.jobs._row(tx, call_id)
            life = tx.execute("SELECT phase,wake_at FROM characters WHERE id='main'").fetchone()
            target = life["wake_at"] if life["phase"] == "winding_down" else None
            result = {"defer_target": target, "deferred_until": row["deferred_until"]}
            for kind, label in (("cancel", "cancellation"), ("defer", "deferral")):
                control = tx.execute(
                    "SELECT state,requested_at,target_at,confirmed_until FROM remote_job_controls "
                    "WHERE call_id=? AND kind=? ORDER BY (target_at=?) DESC,rowid DESC LIMIT 1",
                    (call_id, kind, target or ""),
                ).fetchone()
                result[label] = dict(control) if control else None
                available = not control or control["state"] in ("queued", "blocked")
                if kind == "defer":
                    available = bool(
                        target
                        and row["can_defer"]
                        and (row["deferred_until"] or "") < target
                        and (available or control["target_at"] != target)
                    )
                if available:
                    try:
                        self._tool(tx, row, kind, target)
                    except (AdmissionDenied, Conflict, ContextInvalidated, PluginOfferChanged):
                        available = False
                result["can_request_" + kind] = available
            return result

    async def run_queued(self):
        rows = self.db.rows(
            "SELECT t.work_id,c.target_at,c.request_key FROM remote_job_controls c "
            "JOIN tool_calls t ON t.id=c.call_id JOIN characters b ON b.id='main' "
            "WHERE c.state='queued' AND b.phase!='sleeping' AND b.paused=0 "
            "ORDER BY c.requested_at,c.rowid LIMIT 1"
        )
        if not rows:
            return False
        row = rows[0]
        await self.request(
            row["work_id"], datetime.fromisoformat(row["target_at"]), queued=row["request_key"]
        )
        return True

    async def request(self, work_id, until=None, *, queued=None):
        kind, target = ("defer", timestamp(until)) if until else ("cancel", "")
        blocked = None
        with self.db.transaction() as tx:
            call = tx.execute("SELECT id FROM tool_calls WHERE work_id=?", (work_id,)).fetchone()
            if not call:
                raise NotFound("此工作没有远端订单")
            cid = call[0]
            row = self.jobs._row(tx, cid)
            if row["outcome"]:
                return self._final(row)
            control = tx.execute(
                "SELECT * FROM remote_job_controls WHERE call_id=? AND kind=? AND target_at=?",
                (cid, kind, target),
            ).fetchone()
            if control and control["state"] not in ("queued", "blocked"):
                return self._status(control, row)
            if queued and (
                not control or control["request_key"] != queued or control["state"] != "queued"
            ):
                return {"state": "obsolete", "outcome": None}
            if target and (row["deferred_until"] or "") >= target:
                if control:
                    tx.execute(
                        "UPDATE remote_job_controls SET state='covered' WHERE request_key=?",
                        (control["request_key"],),
                    )
                return {
                    "state": "confirmed",
                    "outcome": None,
                    "deferred_until": row["deferred_until"],
                }
            key = control["request_key"] if control else str(uuid4())
            now = self.clock.now()
            try:
                tool = self._tool(tx, row, kind, target)
                step = f"{cid}:cancel" if kind == "cancel" else f"{cid}:defer:{key}"
                timeout = self.jobs._start_io_in(tx, row, tool, step)
            except (AdmissionDenied, Conflict, ContextInvalidated, PluginOfferChanged) as exc:
                blocked = exc
                if isinstance(exc, BudgetExceeded):
                    self.k.root_budgets.record_block_in(tx, row["activity_id"], exc)
                    if row["state"] != "polling":
                        self.jobs._hold_in(tx, row, str(exc))
                if control:
                    tx.execute(
                        "UPDATE remote_job_controls SET state='blocked' WHERE request_key=?", (key,)
                    )
            else:
                tx.execute(
                    "INSERT INTO remote_job_controls(request_key,call_id,kind,target_at,state,"
                    "requested_at,deadline_at) VALUES(?,?,?,?,'sending',?,?) "
                    "ON CONFLICT(request_key) DO UPDATE SET state='sending',"
                    "deadline_at=excluded.deadline_at",
                    (
                        key,
                        cid,
                        kind,
                        target,
                        timestamp(now),
                        timestamp(now + timedelta(seconds=timeout)),
                    ),
                )
                audit(
                    tx,
                    f"remote_job.{kind}_requested",
                    cid,
                    {"until": target} if target else {},
                    timestamp(now),
                )
        if blocked:
            if queued:
                return {"state": "blocked", "outcome": None}
            raise blocked
        args = (row["activity_id"], row["root_id"], row["invocation_key"], row["remote_id"], key)
        query = JobDeferral(*args, until) if until else JobCancellation(*args)
        self.k.notify()
        try:
            async with asyncio.timeout(timeout):
                response = await getattr(tool.remote_job, kind)(query)
            if (
                not isinstance(response, (AcceptedJob, DeferredJob, JobReceipt))
                or response.remote_id != query.remote_id
            ):
                raise ValueError("申请未返回原订单状态")
            if isinstance(response, DeferredJob):
                if response.request_key != key or kind != "defer":
                    raise Conflict("延期回执与本次申请不符")
                return self.jobs.receive(cid, response, source=kind)
            if isinstance(response, JobReceipt):
                self.jobs.receive(cid, response, source=kind)
                with self.db.read() as tx:
                    return self._final(self.jobs._row(tx, cid))
            return self._returned(cid, key, "pending", response.poll_after_seconds)
        except ToolRejected:
            return self._returned(cid, key, "declined")
        except asyncio.CancelledError:
            self._returned(cid, key, "unknown")
            raise
        except Exception:
            return self._returned(cid, key, "unknown")

    def _returned(self, cid, key, state, delay=5):
        with self.db.transaction() as tx:
            row = self.jobs._row(tx, cid)
            if row["outcome"]:
                return self._final(row)
            control = tx.execute(
                "SELECT * FROM remote_job_controls WHERE request_key=?", (key,)
            ).fetchone()
            if control["state"] != "sending":
                return self._status(control, row)
            due = max(
                row["deferred_until"] or "", timestamp(self.clock.now() + timedelta(seconds=delay))
            )
            tx.execute(
                "UPDATE remote_job_controls SET state=?,check_at=? WHERE request_key=?",
                (state, due if row["can_poll"] else None, key),
            )
            tx.execute(
                "UPDATE remote_jobs SET state='waiting',"
                "next_poll_at=min(coalesce(next_poll_at,?),?) WHERE call_id=? "
                "AND state IN ('waiting','held') AND can_poll=1 "
                "AND remote_id IS NOT NULL",
                (due, due, cid),
            )
            self.jobs._release_clock_in(tx, row["root_id"])
            audit(
                tx,
                f"remote_job.{control['kind']}_response",
                cid,
                {"state": state},
                timestamp(self.clock.now()),
            )
        self.k.notify()
        return {"state": state, "outcome": None}

    def confirm_in(self, tx, row, receipt, source):
        cid, until = row["call_id"], timestamp(receipt.deferred_until)
        control = tx.execute(
            "SELECT * FROM remote_job_controls WHERE request_key=? AND call_id=? AND kind='defer'",
            (receipt.request_key, cid),
        ).fetchone()
        if not control or control["state"] in ("queued", "blocked", "covered", "declined"):
            raise Conflict("没有匹配的已发送延期申请")
        if control["confirmed_until"] and control["confirmed_until"] != until:
            raise Conflict("同一申请已有不同的延期回执")
        if row["outcome"]:
            return self._final(row)
        if control["confirmed_until"]:
            return self._status(control, row)
        effective = max(row["deferred_until"] or "", until)
        now = timestamp(self.clock.now())
        tx.execute(
            "UPDATE remote_job_controls SET state='confirmed',confirmed_until=?,check_at=NULL "
            "WHERE request_key=?",
            (until, receipt.request_key),
        )
        valid = self.k.recovery._context_valid(tx, row["activity_id"], tool_receipt=True)
        tx.execute(
            "UPDATE remote_jobs SET deferred_until=?,state=?,next_poll_at=? WHERE call_id=?",
            (
                effective,
                "waiting" if valid else "held",
                max(now, effective) if valid and row["remote_id"] and row["can_poll"] else None,
                cid,
            ),
        )
        tx.execute("UPDATE work SET detail='服务已确认原单延期' WHERE id=?", (row["work_id"],))
        self.jobs._release_clock_in(tx, row["root_id"])
        audit(tx, "remote_job.deferred", cid, {"until": until, "source": source}, now)
        self.k.lifecycle.try_sleep(tx)
        return {"state": "confirmed", "outcome": None, "deferred_until": effective}
