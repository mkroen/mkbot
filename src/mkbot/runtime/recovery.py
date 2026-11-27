"""人工核对真实结果时，同步调用回执、费用与活动状态，不重放未知副作用。"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Literal

from pydantic import Field

from mkbot.accounting.budgets import Charge
from mkbot.assets.web import capture_receipt
from mkbot.domain.errors import Conflict, ContextInvalidated, NotFound
from mkbot.domain.models import StrictModel
from mkbot.models.contracts import ModelReply, Prices, Usage
from mkbot.plugins.contracts import JobCost, JobId, JobReceipt, ToolResult
from mkbot.runtime.clock import timestamp
from mkbot.runtime.lifecycle import audit

if TYPE_CHECKING:
    from mkbot.runtime.kernel import Kernel


class WorkResolution(StrictModel):
    outcome: Literal["succeeded", "failed", "cancelled"]
    detail: str = Field(min_length=1, max_length=1000)
    model_reply: ModelReply | None = None
    tool_result: ToolResult | None = None
    usage: Usage | None = None
    remote_id: JobId | None = None
    cost_micro_usd: JobCost | None = None


class RecoveryService:
    def __init__(self, kernel: Kernel) -> None:
        self.k, self.db, self.clock = kernel, kernel.db, kernel.clock

    def inspect(self, work_id: str) -> dict:
        rows = self.db.rows("SELECT * FROM work WHERE id=?", (work_id,))
        if not rows:
            raise NotFound("工作不存在")
        for kind, query in (
            (
                "model",
                "SELECT id,provider,model,status,request_key,usage,operation FROM model_calls "
                "WHERE work_id=?",
            ),
            (
                "tool",
                "SELECT id,tool,status,invocation_key,plugin_binding FROM tool_calls "
                "WHERE work_id=?",
            ),
            ("delivery", "SELECT id,conversation_id,status FROM deliveries WHERE work_id=?"),
        ):
            records = self.db.rows(query, (work_id,))
            if records:
                record = records[0]
                if kind == "model" and record["usage"]:
                    record["usage"] = Usage.model_validate_json(record["usage"]).model_dump()
                if kind == "tool" and record["plugin_binding"]:
                    record["plugin_binding"] = json.loads(record["plugin_binding"])
                if kind == "tool":
                    actions = self.db.rows(
                        "SELECT id,state,revision,observation,control,detail,kind,document,"
                        "base_sha,target_sha "
                        "FROM browser_actions WHERE id=?",
                        (record["id"],),
                    )
                    if actions:
                        record["browser_action"] = actions[0]
                    jobs = self.db.rows(
                        "SELECT state,remote_id,next_poll_at,polls,can_poll,outcome,cost_micro_usd,"
                        "receipt_source,review_detail,(SELECT max(reserved) FROM reservations "
                        "WHERE id=j.call_id) "
                        "AS reserved_micro_usd FROM remote_jobs j WHERE call_id=?",
                        (record["id"],),
                    )
                    if jobs:
                        record["remote_job"] = jobs[0] | self.k.remote_jobs.controls.info(
                            record["id"]
                        )
                return {"work": rows[0], "resolution_kind": kind, "record": record}
        return {"work": rows[0], "resolution_kind": "work", "record": None}

    def _context_valid(self, tx, activity_id: str | None, *, tool_receipt: bool = False) -> bool:
        if not activity_id:
            return True
        try:
            self.k.memory._assert_context(
                tx,
                activity_id,
                activity_versions=not tool_receipt,
                allow_stale_memories=tool_receipt,
            )
            if not tool_receipt:
                self.k.scheduler.assert_context(activity_id)
        except ContextInvalidated:
            return False
        return True

    def resolve(self, work_id: str, request: WorkResolution) -> dict:
        now = timestamp(self.clock.now())
        if not request.detail.strip():
            raise ValueError("请填写核对依据")
        with self.db.transaction() as tx:
            work = tx.execute("SELECT * FROM work WHERE id=?", (work_id,)).fetchone()
            if not work:
                raise NotFound("工作不存在")
            remote = tx.execute(
                "SELECT j.call_id FROM remote_jobs j JOIN tool_calls t ON t.id=j.call_id "
                "WHERE t.work_id=?",
                (work_id,),
            ).fetchone()
            if remote:
                if request.usage is not None or request.model_reply is not None:
                    raise ValueError("远端工具只接受原订单的费用与回执")
                row = self.k.remote_jobs._row(tx, remote["call_id"])
                if row["state"] == "submitting":
                    raise Conflict("工具尚在提交，等待受理或提交结果")
                receipt = JobReceipt(
                    remote_id=request.remote_id or row["remote_id"],
                    outcome=request.outcome,
                    result=request.tool_result or ToolResult(ok=False, error=request.detail),
                    cost_micro_usd=request.cost_micro_usd,
                )
                result = self.k.remote_jobs.receive_in(tx, row, receipt, source="operator")
                valid = self._context_valid(tx, work["activity_id"], tool_receipt=True)
                if valid:
                    tx.execute(
                        "UPDATE remote_jobs SET review_detail=coalesce(review_detail,?) "
                        "WHERE call_id=?",
                        (request.detail, row["call_id"]),
                    )
                self.k.notify()
                return {
                    "ok": True,
                    "activity_id": work["activity_id"],
                    "context_valid": valid,
                    **result,
                }
            if request.remote_id is not None or request.cost_micro_usd is not None:
                raise ValueError("此工作没有远端作业订单")
            if work["status"] != "unknown":
                raise Conflict("只能核对状态未知的工作")
            if tx.execute("SELECT 1 FROM deliveries WHERE work_id=?", (work_id,)).fetchone():
                raise Conflict("消息投递请通过投递回执入口核对，不能只改工作状态")
            model = tx.execute("SELECT * FROM model_calls WHERE work_id=?", (work_id,)).fetchone()
            tool = tx.execute("SELECT * FROM tool_calls WHERE work_id=?", (work_id,)).fetchone()
            valid = self._context_valid(tx, work["activity_id"], tool_receipt=bool(tool))
            if model:
                self._model(tx, model, request, valid, now)
            elif tool:
                self._tool(tx, tool, request, valid, now)
            elif any(
                value is not None
                for value in (request.model_reply, request.tool_result, request.usage)
            ):
                raise ValueError("这项工作没有对应的模型或工具调用")
            outcome = request.outcome if valid else "failed"
            tx.execute(
                "UPDATE work SET status=?,detail=?,finished_at=? WHERE id=?",
                (outcome, request.detail, now, work_id),
            )
            if work["activity_id"]:
                tx.execute(
                    "UPDATE activities SET status='paused',version=version+1,updated_at=? "
                    "WHERE id=? AND status='running' AND NOT EXISTS "
                    "(SELECT 1 FROM work WHERE activity_id=? AND status IN ('running','unknown'))",
                    (now, work["activity_id"], work["activity_id"]),
                )
            audit(
                tx,
                "work.reconciled",
                work_id,
                {"outcome": outcome, "detail": request.detail, "context_valid": valid},
                now,
            )
            self.k.lifecycle.try_sleep(tx)
        self.k.notify()
        return {"ok": True, "activity_id": work["activity_id"], "context_valid": valid}

    def _model(self, tx, call, request: WorkResolution, valid: bool, now: str) -> None:
        if call["status"] != "unknown":
            raise Conflict("模型调用不是待核对状态")
        if request.tool_result is not None:
            raise ValueError("模型调用不能提交工具结果")
        speech = call["operation"] == "speech"
        if speech and request.model_reply is not None:
            raise ValueError("网页语音只核对供应商回执依据与用量，旧音频无法恢复")
        if request.outcome == "succeeded" and request.model_reply is None and not speech:
            raise ValueError("确认模型调用成功时需要提供实际返回的完整结果")
        if request.outcome != "succeeded" and request.model_reply is not None:
            raise ValueError("失败或取消的模型调用不能提交成功结果")
        reply = request.model_reply
        usage = request.usage
        if reply and reply.usage:
            if usage is not None and usage != reply.usage:
                raise ValueError("结果内的用量与另行填写的用量不一致")
            usage = reply.usage
        usage_source = "work_review" if usage is not None else None
        if call["usage"]:
            reported = Usage.model_validate_json(call["usage"])
            if usage is not None and usage != reported:
                raise Conflict("此次请求已有供应商报告的用量")
            usage = reported
            usage_source = call["usage_source"] or "historical"
        reservations = tx.execute("SELECT * FROM reservations WHERE id=?", (call["id"],)).fetchall()
        actual = None
        if usage is not None:
            cost = Prices.model_validate_json(call["prices"]).cost(usage)
            actual = [
                Charge(
                    row["scope"],
                    row["metric"],
                    cost if row["metric"] == "micro_usd" else row["reserved"],
                )
                for row in reservations
            ]
        self.k.budgets.settle_in(tx, call["id"], actual)
        if reply:
            reply = reply.model_copy(update={"usage": usage})
        status = (
            "invalidated"
            if not valid
            else "succeeded"
            if request.outcome == "succeeded"
            else "failed"
        )
        tx.execute(
            "UPDATE model_calls SET status=?,response=?,usage=?,usage_source=?,finished_at=?,"
            "retry_at=NULL WHERE id=?",
            (
                status,
                reply.model_dump_json() if reply and valid else None,
                usage.model_dump_json() if usage else None,
                usage_source,
                now,
                call["id"],
            ),
        )
        audit(
            tx,
            "model.reconciled",
            call["id"],
            {"status": status, "usage_known": usage is not None},
            now,
        )

    def _tool(self, tx, call, request: WorkResolution, valid: bool, now: str) -> None:
        if call["status"] != "unknown":
            raise Conflict("工具调用不是待核对状态")
        if request.model_reply is not None or request.usage is not None:
            raise ValueError("工具回执不接受模型响应或模型用量")
        result = request.tool_result
        if request.outcome == "succeeded" and (result is None or not result.ok):
            raise ValueError("确认工具成功时需要提供 ok=true 的实际工具结果")
        if request.outcome != "succeeded":
            if result is not None and result.ok:
                raise ValueError("失败或取消的工具不能提交成功结果")
            result = result or ToolResult(ok=False, error=request.detail)
        if len(result.model_dump_json().encode()) > 64_000:
            raise ValueError("工具结果超过大小限制")
        browser = tx.execute("SELECT * FROM browser_actions WHERE id=?", (call["id"],)).fetchone()
        if browser:
            state = "succeeded" if request.outcome == "succeeded" else "rejected"
            if browser["state"] not in ("unknown", state):
                raise Conflict("核对结果与工作区中保存的操作记录不符")
            if state == "succeeded":
                result = ToolResult(data={"clicked": True, "receipt": browser["id"]})
            tx.execute(
                "UPDATE browser_actions SET state=?,detail=?,updated_at=? WHERE id=?",
                (state, request.detail if valid else "", now, call["id"]),
            )
        if valid and result.ok and call["tool"] in ("reader__read", "reader__cite"):
            self.k.reading.verify_receipt(tx, call, result.data)
        if valid and result.ok and call["tool"] == self.k.browser.capture_tool:
            if result.data != capture_receipt(tx, call["id"], verify=True):
                raise ValueError("网页版本与此次实际保存的回执不符")
        if valid and result.ok and call["tool"] in self.k.plugins.directory_tools.values():
            raise ValueError("此次目录操作没有已确认的完成回执。请取消原调用，在原活动重新选择。")
        status = "invalidated" if not valid else "succeeded" if result.ok else "failed"
        tx.execute(
            "UPDATE tool_calls SET status=?,result=?,finished_at=? WHERE id=?",
            (status, result.model_dump_json() if valid else None, now, call["id"]),
        )
        audit(tx, "tool.reconciled", call["id"], {"status": status}, now)
