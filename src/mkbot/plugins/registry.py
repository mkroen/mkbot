"""带持久回执的能力调用；插件不另起后台循环。"""

import asyncio
import hashlib
import json
from uuid import uuid4

from pydantic import ValidationError

from mkbot.domain.errors import (
    AdmissionDenied,
    BudgetExceeded,
    Conflict,
    ContextInvalidated,
    NoProgress,
    NotFound,
    ObsoleteChatRequest,
    StaleActivityContext,
)
from mkbot.models.contracts import ModelUnavailable, ToolCall
from mkbot.models.gateway import ModelGateway
from mkbot.plugins.catalog import PluginCatalog
from mkbot.plugins.context import PluginContext
from mkbot.plugins.contracts import PluginOfferChanged, ToolOutcomeUnknown, ToolRejected, ToolResult
from mkbot.runtime.clock import timestamp
from mkbot.runtime.lifecycle import Lifecycle, audit
from mkbot.runtime.scheduling import ChatChoice
from mkbot.storage.database import encode


class PluginRegistry(PluginCatalog):
    def __init__(self, lifecycle: Lifecycle, models: ModelGateway) -> None:
        super().__init__(lifecycle.db, lifecycle.clock)
        self.lifecycle, self.models = lifecycle, models
        self.memory = None
        self.context_validator = None
        self.remote_jobs = None
        with self.db.transaction() as tx:
            tx.execute(
                "UPDATE tool_calls SET status='unknown' WHERE status='running' AND NOT EXISTS "
                "(SELECT 1 FROM remote_jobs j WHERE j.call_id=tool_calls.id "
                "AND j.state IN ('waiting','polling','held','received'))"
            )

    async def execute(self, activity_id: str, key: str, call: ToolCall) -> ToolResult:
        if not key or len(key) > 200:
            raise ValueError("工具调用需要稳定且有限长度的键")
        fingerprint = hashlib.sha256(
            encode({"name": call.name, "args": call.arguments}).encode()
        ).hexdigest()
        with self.db.transaction() as tx:
            self.lifecycle.check_admission(tx, activity_id)
            if self.context_validator:
                self.context_validator(activity_id)
            item = tx.execute("SELECT * FROM activities WHERE id=?", (activity_id,)).fetchone()
            if item["kind"] == "outreach" and call.name != "outreach__decide":
                return ToolResult(ok=False, error="主动联系评估仅使用 outreach__decide")
            if item["kind"] == "memory_consolidation":
                return ToolResult(ok=False, error="记忆整理不使用插件")
            row = tx.execute(
                "SELECT * FROM tool_calls WHERE activity_id=? AND invocation_key=?",
                (activity_id, key),
            ).fetchone()
            if row:
                if row["fingerprint"] != fingerprint:
                    raise Conflict("同一工具调用键不能变更操作或参数")
                if row["status"] in ("running", "unknown"):
                    raise ToolOutcomeUnknown("工具尚在执行或结果未知，不能重复执行")
                if row["status"] == "invalidated":
                    raise ContextInvalidated("工具结果引用的旧记忆已失效")
                result = ToolResult.model_validate_json(row["result"])
                if row["status"] == "failed":
                    saved = tx.execute(
                        "SELECT json_extract(data,'$.execution_stop') FROM audit "
                        "WHERE entity_id=? AND event_type='tool.finished'",
                        (row["id"],),
                    ).fetchone()
                    if saved and saved[0]:
                        cause = json.loads(saved[0])
                        if cause.pop("kind") == "budget":
                            raise BudgetExceeded(result.error, **cause)
                        raise NoProgress(result.error)
                return result

            agent = json.loads(item["checkpoint"]).get("agent", {})
            offer = agent.get("plugin_offer")
            pin = offer["bindings"].get(call.name) if offer else None
            entry = self.tools.get(call.name)
            uncertain = offer and (
                offer.get("legacy") or call.name in offer.get("unverified_tools", ())
            )
            if offer and not pin and not uncertain:
                return ToolResult(ok=False, error="此工具未在当前请求中提供")
            if not entry and not pin and not agent.get("pending"):
                raise NotFound("模型请求了不存在的能力")
            audience = item["conversation_id"] or "@self"
            states = self._states(tx, audience)
            pid = pin["id"] if pin else entry[0].manifest.id if entry else None
            current = states.get(pid, {})
            binding = current.get("binding")
            reason = ""
            if agent.get("pending") and (not offer or uncertain):
                reason = "旧模型决定没有保存插件版本，请根据新的工具清单重新选择"
            elif not entry or not binding:
                reason = current.get("reason") or (
                    "插件已停用" if current.get("status") == "disabled" else "插件或工具已移除"
                )
            elif pin and pin != binding:
                reason = "插件或依赖的版本、启用修订已变化，请根据新的工具清单重新选择"
            elif offer and any(
                states.get(owner, {}).get("binding") != required
                for owner, required in offer.get("methods", {}).items()
            ):
                reason = "本次决定采用的方法说明已变化，请根据新的说明重新选择"
            elif (
                offer
                and offer.get("focus")
                and offer["focus"]
                != self.offer(activity_id=activity_id, loaded=agent.get("loaded_plugins", [])).get(
                    "focus"
                )
            ):
                reason = "本次活动选用的方法页已变化，请重新选择"
            elif (
                not pin
                and call.name
                not in self.offer(activity_id=activity_id, loaded=agent.get("loaded_plugins", []))[
                    "bindings"
                ]
            ):
                return ToolResult(ok=False, error="此工具未在当前请求中提供")
            if reason:
                result = ToolResult(ok=False, error="调用尚未执行。" + reason)
                call_id = str(uuid4())
                now = timestamp(self.clock.now())
                work_id = self.lifecycle.start_work_in(tx, "tool", activity_id)
                tx.execute(
                    "INSERT INTO tool_calls(id,activity_id,invocation_key,fingerprint,tool,work_id,"
                    "status,started_at,finished_at,result,arguments,plugin_binding) "
                    "VALUES(?,?,?,?,?,?,'cancelled',?,?,?,?,?)",
                    (
                        call_id,
                        activity_id,
                        key,
                        fingerprint,
                        call.name,
                        work_id,
                        now,
                        now,
                        result.model_dump_json(),
                        encode(call.arguments),
                        encode(pin) if pin else None,
                    ),
                )
                audit(tx, "tool.not_started", call_id, {"tool": call.name, "reason": reason}, now)
                self.lifecycle.finish_work_in(tx, work_id, "cancelled", detail=reason)
                return result
            plugin, tool = entry
            if (
                offer
                and call.name in ("life__wait_until", "life__sleep")
                and "read_later" in call.arguments
                and not offer.get("reading_list")
            ):
                return ToolResult(ok=False, error="本次活动没有收到待读选择入口")
            if (
                tool.arguments is ChatChoice
                and offer
                and not offer.get("grouped_review")
                and "overrides" in call.arguments
            ):
                return ToolResult(ok=False, error="工具参数与定义不符，请修正参数")
            try:
                arguments = tool.arguments.model_validate(call.arguments)
            except ValidationError:
                return ToolResult(ok=False, error="工具参数与定义不符，请修正参数")
            if tool.effect == "external":
                # 刷新后即使模型另起调用键请求原动作，也只返回此前核实过的回执标识。
                for receipt in tx.execute(
                    "SELECT t.id,t.arguments FROM activities a,"
                    "json_each(a.checkpoint,'$.agent.confirmed_external_calls') c "
                    "JOIN tool_calls t ON t.id=c.value WHERE a.id=? AND t.activity_id=a.id "
                    "AND t.tool=? AND t.status='succeeded'",
                    (activity_id, call.name),
                ):
                    if receipt["arguments"] and json.loads(
                        receipt["arguments"]
                    ) == arguments.model_dump(mode="json"):
                        return ToolResult(
                            data={"already_executed": True, "original_call_id": receipt["id"]}
                        )
            call_id = str(uuid4())
            now = timestamp(self.clock.now())
            work_id = self.lifecycle.start_work_in(tx, "tool", activity_id)
            tx.execute(
                "INSERT INTO tool_calls(id,activity_id,invocation_key,fingerprint,tool,work_id,"
                "status,started_at,evidence_kind,arguments,effect,plugin_binding) "
                "VALUES(?,?,?,?,?,?,'running',?,?,?,?,?)",
                (
                    call_id,
                    activity_id,
                    key,
                    fingerprint,
                    call.name,
                    work_id,
                    now,
                    tool.evidence_kind,
                    arguments.model_dump_json(),
                    tool.effect,
                    encode(binding),
                ),
            )
            audit(
                tx,
                "tool.started",
                call_id,
                {"tool": call.name, "activity_id": activity_id, "plugin": binding},
                now,
            )
            callback = (
                self.remote_jobs.prepare_in(tx, call_id, activity_id, tool.remote_job)
                if tool.remote_job
                else None
            )

        def caller():
            with self.db.read() as tx:
                active = tx.execute(
                    "SELECT 1 FROM tool_calls t JOIN work w ON w.id=t.work_id "
                    "LEFT JOIN remote_jobs j ON j.call_id=t.id WHERE t.id=? AND t.status='running' "
                    "AND w.status='running' AND (j.call_id IS NULL OR j.state='submitting')",
                    (call_id,),
                ).fetchone()
                if not active:
                    raise AdmissionDenied("本次工具调用已结束，请由原活动决定是否继续")
                self.assert_caller(binding, audience, (offer or {}).get("methods"))
                return call_id

        context = PluginContext(
            plugin.manifest.id,
            activity_id,
            item["root_id"],
            item["conversation_id"],
            key,
            self.db,
            self.clock,
            self.models,
            self.memory,
            caller,
            callback,
        )
        if tool.remote_job:
            return await self.remote_jobs.submit(call_id, tool, context, arguments)
        result = None
        try:
            async with asyncio.timeout(tool.timeout_seconds):
                result = ToolResult.model_validate(await tool.handler(context, arguments))
                if len(result.model_dump_json().encode()) > 64_000:
                    raise ValueError("工具结果超过大小限制")
                if self.context_validator:
                    self.context_validator(activity_id)
        except (StaleActivityContext, ObsoleteChatRequest):
            if result is not None:
                self._finish(call_id, work_id, "succeeded" if result.ok else "failed", result)
                raise
            if tool.effect == "read_only":
                self._finish(
                    call_id, work_id, "failed", ToolResult(ok=False, error="近况变化，读取未完成")
                )
                raise
            self._finish(call_id, work_id, "unknown", None)
            raise ToolOutcomeUnknown("工具执行中近况发生变化，请先核对实际结果") from None
        except ContextInvalidated:
            self._finish(call_id, work_id, "invalidated", None)
            raise
        except ToolRejected:
            result = ToolResult(ok=False, error="工具已确认此次操作未执行")
            self._finish(call_id, work_id, "failed", result)
        except PluginOfferChanged as exc:
            if tool.effect != "read_only":
                self._finish(call_id, work_id, "unknown", None)
                raise ToolOutcomeUnknown(f"{exc}，请核对已开始的工作") from None
            result = ToolResult(ok=False, error=str(exc))
            self._finish(call_id, work_id, "failed", result)
        except (BudgetExceeded, NoProgress) as exc:
            if tool.effect != "read_only":
                self._finish(call_id, work_id, "unknown", None)
                raise ToolOutcomeUnknown(f"{exc}，请先核对工具已产生的结果") from None
            cause = {"kind": "no_progress"}
            if isinstance(exc, BudgetExceeded):
                cause = {
                    "kind": "budget",
                    "scope": exc.scope,
                    "metric": exc.metric,
                    "limit": exc.limit,
                    "used": exc.used,
                    "requested": exc.requested,
                }
            self._finish(
                call_id,
                work_id,
                "failed",
                ToolResult(ok=False, error=str(exc)),
                execution_stop=cause,
            )
            raise
        except ModelUnavailable:
            self._finish(call_id, work_id, "unknown", None)
            raise ToolOutcomeUnknown("插件中的模型调用未完成，需要核对后继续") from None
        except BaseException as exc:
            if tool.effect != "read_only":
                self._finish(call_id, work_id, "unknown", None)
                if isinstance(exc, asyncio.CancelledError):
                    raise
                raise ToolOutcomeUnknown("工具中断，外部结果待核对") from None
            result = ToolResult(ok=False, error="工具读取失败")
            self._finish(call_id, work_id, "failed", result)
            if isinstance(exc, asyncio.CancelledError):
                raise
        else:
            self._finish(call_id, work_id, "succeeded" if result.ok else "failed", result)
        return result

    def _finish(
        self,
        call_id: str,
        work_id: str,
        status: str,
        result: ToolResult | None,
        *,
        execution_stop=None,
    ) -> None:
        now = timestamp(self.clock.now())
        with self.db.transaction() as tx:
            tx.execute(
                "UPDATE tool_calls SET status=?,result=?,finished_at=? WHERE id=?",
                (status, result.model_dump_json() if result else None, now, call_id),
            )
            detail = {"status": status}
            if execution_stop:
                detail["execution_stop"] = execution_stop
            audit(tx, "tool.finished", call_id, detail, now)
            self.lifecycle.finish_work_in(
                tx, work_id, "failed" if status == "invalidated" else status
            )
