"""远端作业绑定原工具调用。提交、只读查询和最终回执各自有明确的持久边界。"""

import asyncio
import hashlib
import json
import secrets
from contextlib import suppress
from datetime import datetime, timedelta

from mkbot.accounting.budgets import Charge
from mkbot.domain.errors import (
    BudgetExceeded,
    Conflict,
    ContextInvalidated,
    NotFound,
)
from mkbot.models.contracts import GatewaySettings
from mkbot.plugins.context import JobCallback
from mkbot.plugins.contracts import (
    AcceptedJob,
    DeferredJob,
    JobPending,
    JobQuery,
    JobReceipt,
    PluginOfferChanged,
    ToolOutcomeUnknown,
    ToolRejected,
    ToolResult,
)
from mkbot.plugins.job_controls import JobControls
from mkbot.runtime.clock import timestamp
from mkbot.runtime.lifecycle import audit
from mkbot.storage.database import encode


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


class RemoteJobs:
    def __init__(self, kernel):
        self.k, self.db, self.clock = kernel, kernel.db, kernel.clock
        self.controls = JobControls(self)
        self.changed = asyncio.Event()
        self._runner = None
        with self.db.transaction() as tx:
            tx.execute("UPDATE remote_jobs SET state='unknown' WHERE state='submitting'")
            interrupted = tx.execute(
                "SELECT a.root_id,max(io.deadline) AS deadline FROM ("
                "SELECT call_id,next_poll_at AS deadline FROM remote_jobs WHERE state='polling' "
                "UNION ALL SELECT call_id,deadline_at FROM remote_job_controls "
                "WHERE state='sending') io JOIN tool_calls t ON t.id=io.call_id "
                "JOIN activities a ON a.id=t.activity_id GROUP BY a.root_id"
            ).fetchall()
            tx.execute("UPDATE remote_jobs SET state='waiting' WHERE state='polling'")
            tx.execute(
                "UPDATE remote_jobs SET next_poll_at=max(coalesce(deferred_until,''),"
                "min(next_poll_at,c.due)) FROM (SELECT call_id,min(check_at) AS due "
                "FROM remote_job_controls GROUP BY call_id) c WHERE remote_jobs.call_id=c.call_id "
                "AND remote_jobs.state='waiting' AND c.due IS NOT NULL"
            )
            tx.execute(
                "UPDATE remote_jobs SET state='waiting',"
                "next_poll_at=max(coalesce(deferred_until,''),?) "
                "WHERE state IN ('waiting','held') AND can_poll=1 "
                "AND remote_id IS NOT NULL AND call_id IN "
                "(SELECT call_id FROM remote_job_controls WHERE state='sending')",
                (timestamp(self.clock.now()),),
            )
            tx.execute("UPDATE remote_job_controls SET state='unknown' WHERE state='sending'")
            for row in interrupted:
                self._release_clock_in(
                    tx, row["root_id"], at=min(row["deadline"], timestamp(self.clock.now()))
                )

    @staticmethod
    def _row(tx, call_id):
        row = tx.execute(
            "SELECT j.*,t.work_id,t.activity_id,t.tool,t.invocation_key,t.plugin_binding,"
            "a.root_id,a.conversation_id FROM remote_jobs j JOIN tool_calls t ON t.id=j.call_id "
            "JOIN activities a ON a.id=t.activity_id WHERE j.call_id=?",
            (call_id,),
        ).fetchone()
        if not row:
            raise NotFound("远端作业不存在")
        return row

    def prepare_in(self, tx, call_id, activity_id, options):
        policy = self.k.config.get("models")
        settings = GatewaySettings.model_validate(policy["content"])
        scopes = self.k.budgets.scopes_in(tx, activity_id, settings, policy)
        self.k.budgets.reserve_in(
            tx, call_id, [Charge(scope, "micro_usd", options.reserve_micro_usd) for scope in scopes]
        )
        token = secrets.token_urlsafe(32)
        tx.execute(
            "INSERT INTO remote_jobs(call_id,token_hash,state,can_poll,can_defer) "
            "VALUES(?,?,'submitting',?,?)",
            (call_id, digest(token), options.poll is not None, options.defer is not None),
        )
        return JobCallback(f"/callbacks/plugin-jobs/{call_id}", token)

    def authorized(self, call_id, token):
        with self.db.read() as tx:
            row = tx.execute(
                "SELECT token_hash FROM remote_jobs WHERE call_id=?", (call_id,)
            ).fetchone()
            return bool(row and secrets.compare_digest(row[0], digest(token)))

    @staticmethod
    def _original_result(tx, row):
        call = tx.execute("SELECT result FROM tool_calls WHERE id=?", (row["call_id"],)).fetchone()
        if not call[0]:
            raise ContextInvalidated("远端回执所引用的资料已失效")
        return ToolResult.model_validate_json(call[0])

    async def submit(self, call_id, tool, context, arguments):
        try:
            async with asyncio.timeout(tool.timeout_seconds):
                response = await tool.handler(context, arguments)
            if isinstance(response, JobReceipt):
                self.receive(call_id, response, source="submission")
            elif not isinstance(response, AcceptedJob):
                raise ValueError("远端工具需要返回受理编号或最终回执")
        except BaseException as exc:
            with self.db.transaction() as tx:
                row = self._row(tx, call_id)
                # 供应商可能已在提交连接中断前通过回调交付结果。
                if row["outcome"]:
                    if isinstance(exc, asyncio.CancelledError):
                        raise
                    return self._original_result(tx, row)
                if isinstance(exc, ToolRejected):
                    result = ToolResult(ok=False, error="服务已确认没有提交远端作业")
                    self._charge_in(tx, row, 0)
                    self._finish_in(tx, row, "failed", result, True)
                    tx.execute(
                        "UPDATE remote_jobs SET state='rejected',outcome='failed',"
                        "cost_micro_usd=0 WHERE call_id=?",
                        (call_id,),
                    )
                    return result
                self.k.budgets.settle_in(tx, call_id, None)
                tx.execute("UPDATE remote_jobs SET state='unknown' WHERE call_id=?", (call_id,))
                tx.execute("UPDATE tool_calls SET status='unknown' WHERE id=?", (call_id,))
                self.k.lifecycle.finish_work_in(
                    tx, row["work_id"], "unknown", detail="提交结果未知，可核对原订单或等待回调"
                )
            if isinstance(exc, asyncio.CancelledError):
                raise
            raise ToolOutcomeUnknown("提交连接中断或缺少可核对的受理编号，等待原作业回执") from None
        with self.db.transaction() as tx:
            row = self._row(tx, call_id)
            if row["remote_hash"] and row["remote_hash"] != digest(response.remote_id):
                raise Conflict("受理编号与已收到的回执不符")
            if row["outcome"]:
                return self._original_result(tx, row)
            due = timestamp(self.clock.now() + timedelta(seconds=response.poll_after_seconds))
            valid = self.k.recovery._context_valid(tx, row["activity_id"], tool_receipt=True)
            tx.execute(
                "UPDATE remote_jobs SET state=?,remote_id=?,remote_hash=?,next_poll_at=? "
                "WHERE call_id=?",
                (
                    "waiting" if valid else "held",
                    response.remote_id if valid else None,
                    digest(response.remote_id),
                    due if valid and row["can_poll"] else None,
                    call_id,
                ),
            )
            now = timestamp(self.clock.now())
            tx.execute(
                "UPDATE work SET detail='远端已接单，等待完成回执' WHERE id=?", (row["work_id"],)
            )
            tx.execute(
                "UPDATE activities SET status='waiting',version=version+1,updated_at=? "
                "WHERE id=? AND status='running'",
                (now, row["activity_id"]),
            )
            tx.execute(
                "UPDATE scheduler_jobs SET status='waiting',reason='等待远端作业回执',updated_at=? "
                "WHERE activity_id=? AND status='running'",
                (now, row["activity_id"]),
            )
            self.k.agent._pause_clock_in(tx, row["root_id"])
            if valid and row["can_defer"]:
                self.k.lifecycle.queue_sleep_deferrals_in(tx)
            audit(tx, "remote_job.accepted", call_id, {}, now)
        self.k.notify()
        raise JobPending(call_id)

    def wait_for(self, activity_id):
        rows = self.db.rows(
            "SELECT j.call_id,w.detail FROM remote_jobs j JOIN tool_calls t ON t.id=j.call_id "
            "JOIN work w ON w.id=t.work_id WHERE t.activity_id=? "
            "AND j.state IN ('waiting','polling','held','received')",
            (activity_id,),
        )
        if rows:
            return {
                "status": "waiting",
                "remote_job": rows[0]["call_id"],
                "reason": rows[0]["detail"],
            }
        return None

    def _charge_in(self, tx, row, cost):
        if cost is None and row["cost_micro_usd"] is not None:
            return
        charges = (
            None
            if cost is None
            else [
                Charge(r["scope"], "micro_usd", cost)
                for r in tx.execute("SELECT scope FROM reservations WHERE id=?", (row["call_id"],))
            ]
        )
        self.k.budgets.settle_in(tx, row["call_id"], charges)

    def receive(self, call_id, receipt, *, source="callback"):
        with self.db.transaction() as tx:
            status = self.receive_in(tx, self._row(tx, call_id), receipt, source=source)
        self.k.notify()
        return status

    def receive_in(self, tx, row, receipt, *, source):
        call_id = row["call_id"]
        remote_hash = digest(receipt.remote_id)
        if row["remote_hash"] and row["remote_hash"] != remote_hash:
            raise Conflict("回执不是原远端订单")
        if isinstance(receipt, DeferredJob):
            return self.controls.confirm_in(tx, row, receipt, source)
        fingerprint = digest(encode([receipt.outcome, receipt.result.model_dump(mode="json")]))
        if row["outcome"] and row["receipt_hash"] != fingerprint:
            raise Conflict("原作业已有不同的最终回执")
        if (
            receipt.cost_micro_usd is not None
            and row["cost_micro_usd"] is not None
            and receipt.cost_micro_usd != row["cost_micro_usd"]
        ):
            raise Conflict("原订单已有不同的实收金额")
        sleeping = tx.execute("SELECT phase='sleeping' FROM characters WHERE id='main'").fetchone()[
            0
        ]
        staged = sleeping or row["state"] == "received" or row["charge_pending"]
        if not staged:
            self._charge_in(tx, row, receipt.cost_micro_usd)
        if receipt.cost_micro_usd is not None and row["cost_micro_usd"] is None:
            tx.execute(
                "UPDATE remote_jobs SET cost_micro_usd=?,charge_pending=? WHERE call_id=?",
                (receipt.cost_micro_usd, bool(staged), call_id),
            )
            audit(
                tx,
                "remote_job.cost_reported" if staged else "remote_job.charged",
                call_id,
                {"micro_usd": receipt.cost_micro_usd, "source": source},
                timestamp(self.clock.now()),
            )
        if row["outcome"]:
            return {"outcome": row["outcome"], "duplicate": True}
        valid = self.k.recovery._context_valid(tx, row["activity_id"], tool_receipt=True)
        tx.execute(
            "UPDATE remote_jobs SET state=?,remote_id=?,remote_hash=?,"
            "receipt_hash=?,outcome=?,receipt_source=?,next_poll_at=NULL,sleep_result=? "
            "WHERE call_id=?",
            (
                "received" if staged else "finished",
                receipt.remote_id if valid else None,
                remote_hash,
                fingerprint,
                receipt.outcome,
                source,
                receipt.result.model_dump_json() if staged and valid else None,
                call_id,
            ),
        )
        tx.execute(
            "UPDATE remote_job_controls SET state='finished',check_at=NULL WHERE call_id=?",
            (call_id,),
        )
        if staged:
            self._release_clock_in(tx, row["root_id"])
            tx.execute(
                "UPDATE work SET detail='睡眠中收到原单回执，醒后核对' WHERE id=?",
                (row["work_id"],),
            )
            audit(
                tx,
                "remote_job.received_asleep",
                call_id,
                {"outcome": receipt.outcome},
                timestamp(self.clock.now()),
            )
        else:
            self._finish_in(tx, row, receipt.outcome, receipt.result, valid)
        return {"outcome": receipt.outcome, "duplicate": False}

    def reconcile_received(self):
        with self.db.transaction() as tx:
            pending = tx.execute(
                "SELECT j.call_id FROM remote_jobs j JOIN characters c ON c.id='main' "
                "WHERE (j.state='received' OR j.charge_pending=1) "
                "AND c.phase!='sleeping' AND c.paused=0 "
                "ORDER BY j.rowid LIMIT 1"
            ).fetchone()
            if not pending:
                return False
            row = self._row(tx, pending[0])
            self._charge_in(tx, row, row["cost_micro_usd"])
            if row["charge_pending"]:
                tx.execute(
                    "UPDATE remote_jobs SET charge_pending=0 WHERE call_id=?", (row["call_id"],)
                )
                audit(
                    tx,
                    "remote_job.charged",
                    row["call_id"],
                    {"micro_usd": row["cost_micro_usd"], "source": "wake"},
                    timestamp(self.clock.now()),
                )
            if row["state"] == "received":
                valid = row["sleep_result"] is not None and self.k.recovery._context_valid(
                    tx, row["activity_id"], tool_receipt=True
                )
                result = ToolResult.model_validate_json(row["sleep_result"]) if valid else None
                tx.execute(
                    "UPDATE remote_jobs SET state='finished',sleep_result=NULL WHERE call_id=?",
                    (row["call_id"],),
                )
                self._finish_in(tx, row, row["outcome"], result, valid)
        self.k.notify()
        return True

    def _finish_in(self, tx, row, outcome, result, valid):
        now, aid = timestamp(self.clock.now()), row["activity_id"]
        tx.execute(
            "UPDATE tool_calls SET status=?,result=?,finished_at=? WHERE id=?",
            (
                outcome if valid else "invalidated",
                result.model_dump_json() if valid else None,
                now,
                row["call_id"],
            ),
        )
        if row["state"] != "submitting":
            tx.execute(
                "UPDATE activities SET status='paused',version=version+1,updated_at=? "
                "WHERE id=? AND status IN ('waiting','running','interrupted')",
                (now, aid),
            )
            tx.execute(
                "UPDATE scheduler_jobs SET status=CASE WHEN ? AND NOT EXISTS(SELECT 1 FROM "
                "activities WHERE id=? AND pause_requested=1) THEN 'ready' ELSE 'held' END,"
                "reason=?,updated_at=? WHERE activity_id=? AND (status IN ('waiting','running') "
                "OR (status='held' AND ?='unknown'))",
                (
                    valid,
                    aid,
                    "已收到原作业回执" if valid else "原作业依据已失效",
                    now,
                    aid,
                    row["state"],
                ),
            )
        self.k.lifecycle.finish_work_in(tx, row["work_id"], outcome, detail="已核对远端作业回执")
        self._release_clock_in(tx, row["root_id"])
        audit(
            tx,
            "remote_job.finished",
            row["call_id"],
            {"outcome": outcome, "context_valid": valid},
            now,
        )

    def next_at(self):
        return self.db.rows(
            "SELECT min(due) AS due FROM (SELECT next_poll_at AS due FROM remote_jobs "
            "WHERE state='waiting' UNION ALL SELECT requested_at FROM remote_job_controls "
            "WHERE state='queued' UNION ALL SELECT ? FROM remote_jobs "
            "WHERE state='received' OR charge_pending=1),"
            "characters c WHERE c.id='main' AND c.paused=0 AND c.phase!='sleeping'",
            (timestamp(self.clock.now()),),
        )[0]["due"]

    def _hold_in(self, tx, row, reason):
        tx.execute(
            "UPDATE remote_jobs SET state='held',next_poll_at=NULL WHERE call_id=?",
            (row["call_id"],),
        )
        tx.execute("UPDATE work SET detail=? WHERE id=?", (reason, row["work_id"]))
        self._release_clock_in(tx, row["root_id"])

    def _release_clock_in(self, tx, root, *, at=None):
        if not tx.execute(
            "SELECT 1 FROM activities WHERE root_id=? AND status='running'", (root,)
        ).fetchone():
            self.k.agent._pause_clock_in(tx, root, at=at)

    def retry(self, work_id):
        with self.db.transaction() as tx:
            changed = tx.execute(
                "UPDATE remote_jobs SET state='waiting',"
                "next_poll_at=max(coalesce(deferred_until,''),?) WHERE state='held' "
                "AND can_poll=1 AND remote_id IS NOT NULL AND call_id IN "
                "(SELECT id FROM tool_calls WHERE work_id=?)",
                (timestamp(self.clock.now()), work_id),
            ).rowcount
            if not changed:
                raise Conflict("仅可重新查询已暂停轮询且有原订单号的作业")
        self.k.notify()
        return {"scheduled": True}

    def _pinned_tool(self, row):
        self.k.plugins.assert_caller(
            json.loads(row["plugin_binding"]), row["conversation_id"] or "@self"
        )
        return self.k.plugins.tools[row["tool"]][1]

    def _start_io_in(self, tx, row, tool, step_key):
        root, budgets = row["root_id"], self.k.root_budgets
        budgets.start_clock_in(tx, root)
        limits = budgets.limits_in(tx, root)
        timeout = min(tool.timeout_seconds, budgets.seconds_left_in(tx, root, limits["seconds"]))
        budgets.charge_step_in(tx, root, step_key, limits["steps"])
        return timeout

    async def cancel(self, work_id):
        return await self.controls.request(work_id)

    async def poll_due(self):
        if self.reconcile_received() or await self.controls.run_queued():
            return True
        now = timestamp(self.clock.now())
        with self.db.transaction() as tx:
            due = tx.execute(
                "SELECT call_id FROM remote_jobs,characters c WHERE state='waiting' "
                "AND next_poll_at<=? AND c.id='main' AND c.paused=0 AND c.phase!='sleeping' "
                "ORDER BY next_poll_at,call_id LIMIT 1",
                (now,),
            ).fetchone()
            if not due:
                return False
            row = self._row(tx, due[0])
            aid, cid, root = row["activity_id"], row["call_id"], row["root_id"]
            if not self.k.recovery._context_valid(tx, aid, tool_receipt=True):
                self._hold_in(tx, row, "原活动依据已失效，等待原回执")
                return True
            try:
                tool = self._pinned_tool(row)
                attempt = row["polls"] + 1
                timeout = self._start_io_in(tx, row, tool, f"{cid}:poll:{attempt}")
            except PluginOfferChanged:
                self._hold_in(tx, row, "原插件或依赖已变更，等待原订单回执")
                return True
            except BudgetExceeded as exc:
                self.k.root_budgets.record_block_in(tx, aid, exc)
                self._hold_in(tx, row, str(exc))
                return True
            tx.execute(
                "UPDATE remote_jobs SET state='polling',polls=polls+1,next_poll_at=? "
                "WHERE call_id=?",
                (timestamp(self.clock.now() + timedelta(seconds=timeout)), cid),
            )
            tx.execute("UPDATE remote_job_controls SET check_at=NULL WHERE call_id=?", (cid,))
            audit(tx, "remote_job.poll", cid, {"attempt": attempt}, now)
        query = JobQuery(aid, root, row["invocation_key"], row["remote_id"])
        try:
            async with asyncio.timeout(timeout):
                response = await tool.remote_job.poll(query)
            if (
                not isinstance(response, (AcceptedJob, DeferredJob, JobReceipt))
                or response.remote_id != query.remote_id
            ):
                raise ValueError("查询未返回原订单的状态")
            if isinstance(response, (JobReceipt, DeferredJob)):
                self.receive(cid, response, source="poll")
                if isinstance(response, DeferredJob):
                    self._defer_poll(row, 30, "等待服务更新原订单状态")
                return True
            delay, detail = response.poll_after_seconds, "远端仍在执行，等待下次查询"
        except (Exception, asyncio.CancelledError) as exc:
            delay = min(300, 5 * 2 ** min(attempt - 1, 6))
            self._defer_poll(row, delay, "查询未取得原作业回执，按原订单退避")
            if isinstance(exc, asyncio.CancelledError):
                raise
            return True
        self._defer_poll(row, delay, detail)
        return True

    def _defer_poll(self, row, delay, detail):
        due = timestamp(self.clock.now() + timedelta(seconds=delay))
        with self.db.transaction() as tx:
            changed = tx.execute(
                "UPDATE remote_jobs SET state='waiting',next_poll_at=max(coalesce(deferred_until,"
                "''),min(?,coalesce((SELECT min(check_at) FROM remote_job_controls "
                "WHERE call_id=remote_jobs.call_id),?))) "
                "WHERE call_id=? AND state='polling' AND polls=?",
                (due, due, row["call_id"], row["polls"] + 1),
            ).rowcount
            if changed:
                tx.execute("UPDATE work SET detail=? WHERE id=?", (detail, row["work_id"]))
            self._release_clock_in(tx, row["root_id"])
        if changed:
            self.k.notify()

    def stop(self):
        if self._runner:
            self._runner.cancel()

    async def run(self):
        self._runner = asyncio.current_task()
        try:
            await self._run()
        finally:
            self._runner = None

    async def _run(self):
        while not self.k._stopped:
            self.changed.clear()
            if await self.poll_due():
                continue
            due = self.next_at()
            delay = (
                max(0.05, (datetime.fromisoformat(due) - self.clock.now()).total_seconds())
                if due
                else None
            )
            with suppress(TimeoutError):
                await asyncio.wait_for(self.changed.wait(), timeout=delay)
