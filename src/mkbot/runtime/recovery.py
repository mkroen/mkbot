"""人工核对真实结果时，同步调用回执、费用与活动状态，不重放未知副作用。"""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

from pydantic import Field

from mkbot.accounting.budgets import Charge
from mkbot.domain.errors import Conflict, ContextInvalidated, NotFound
from mkbot.domain.models import StrictModel
from mkbot.models.contracts import ModelReply, Prices, Usage
from mkbot.plugins.contracts import ToolResult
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
                "SELECT id,provider,model,status,request_key FROM model_calls WHERE work_id=?",
            ),
            ("tool", "SELECT id,tool,status,invocation_key FROM tool_calls WHERE work_id=?"),
            ("delivery", "SELECT id,conversation_id,status FROM deliveries WHERE work_id=?"),
        ):
            records = self.db.rows(query, (work_id,))
            if records:
                return {"work": rows[0], "resolution_kind": kind, "record": records[0]}
        return {"work": rows[0], "resolution_kind": "work", "record": None}

    def _context_valid(self, tx, activity_id: str | None, *, tool_receipt: bool = False) -> bool:
        if not activity_id:
            return True
        try:
            self.k.memory._assert_context(tx, activity_id, activity_versions=not tool_receipt)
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
        if request.outcome == "succeeded" and request.model_reply is None:
            raise ValueError("确认模型调用成功时需要提供实际返回的完整结果")
        if request.outcome != "succeeded" and request.model_reply is not None:
            raise ValueError("失败或取消的模型调用不能提交成功结果")
        reply = request.model_reply
        usage = request.usage
        if reply and reply.usage:
            if usage is not None and usage != reply.usage:
                raise ValueError("结果内的用量与另行填写的用量不一致")
            usage = reply.usage
        if usage is None and call["usage"]:
            usage = Usage.model_validate_json(call["usage"])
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
        status = "invalidated" if not valid else "succeeded" if reply else "failed"
        tx.execute(
            "UPDATE model_calls SET status=?,response=?,usage=?,finished_at=?,retry_at=NULL "
            "WHERE id=?",
            (
                status,
                reply.model_dump_json() if reply and valid else None,
                usage.model_dump_json() if usage else None,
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
        status = "invalidated" if not valid else "succeeded" if result.ok else "failed"
        tx.execute(
            "UPDATE tool_calls SET status=?,result=?,finished_at=? WHERE id=?",
            (status, result.model_dump_json() if valid else None, now, call["id"]),
        )
        audit(tx, "tool.reconciled", call["id"], {"status": status}, now)
