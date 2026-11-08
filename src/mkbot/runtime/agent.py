"""有界的主会话循环。模型负责选能力，运行时保存决策、工具结果与最终行动。"""

import hashlib
import json
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from pydantic import Field

from mkbot.domain.errors import (
    ActivityYield,
    AdmissionDenied,
    BudgetExceeded,
    Conflict,
    ContextInvalidated,
    NotFound,
    StaleActivityContext,
)
from mkbot.domain.models import StrictModel
from mkbot.models.contracts import Message, ModelReply, ModelUnavailable
from mkbot.plugins.contracts import ToolOutcomeUnknown, ToolResult
from mkbot.runtime.clock import timestamp
from mkbot.runtime.lifecycle import audit
from mkbot.storage.database import encode

if TYPE_CHECKING:
    from mkbot.runtime.kernel import Kernel


class ExecutionSettings(StrictModel):
    max_steps: int = Field(default=16, ge=1, le=100)
    max_no_progress: int = Field(default=2, ge=1, le=5)
    max_seconds: int = Field(default=600, ge=1, le=3600)
    max_output_tokens: int = Field(default=1024, ge=1, le=8192)
    max_context_refreshes: int = Field(default=2, ge=0, le=10)


class AgentLoop:
    def __init__(self, kernel: "Kernel") -> None:
        self.kernel = kernel
        self._running: set[str] = set()
        self._yield_check: Callable[[], str | None] | None = None

    @property
    def busy(self) -> bool:
        return bool(self._running)

    def _guard(self, activity_id: str) -> tuple[str, ExecutionSettings]:
        k = self.kernel
        activity = k.activities.get(activity_id)
        root = activity["root_id"]
        now = k.clock.now()
        with k.db.transaction() as tx:
            allowance = k.root_budgets.ensure_in(tx, root)
            settings = ExecutionSettings.model_validate(allowance["execution_settings"])
            tx.execute(
                "INSERT OR IGNORE INTO run_guards(root_id,limits,deadline_at,started_at) "
                "VALUES(?,?,?,?)",
                (
                    root,
                    settings.model_dump_json(),
                    timestamp(now + timedelta(seconds=allowance["limits"]["seconds"])),
                    timestamp(now),
                ),
            )
            row = tx.execute("SELECT * FROM run_guards WHERE root_id=?", (root,)).fetchone()
            if row["paused_at"]:
                # 已确认释放前台的等待不消耗执行时限；原额度与累计步骤仍保持。
                waited = max(timedelta(0), now - datetime.fromisoformat(row["paused_at"]))
                tx.execute(
                    "UPDATE run_guards SET deadline_at=?,paused_at=NULL WHERE root_id=?",
                    (timestamp(datetime.fromisoformat(row["deadline_at"]) + waited), root),
                )
        return root, ExecutionSettings.model_validate_json(row["limits"])

    def _pause_clock(self, activity_id: str) -> None:
        root = self.kernel.activities.get(activity_id)["root_id"]
        with self.kernel.db.transaction() as tx:
            tx.execute(
                "UPDATE run_guards SET paused_at=coalesce(paused_at,?) WHERE root_id=?",
                (timestamp(self.kernel.clock.now()), root),
            )

    def _step(self, activity_id: str, root: str, key: str, settings: ExecutionSettings) -> None:
        k = self.kernel
        k.assert_context(activity_id)
        if k.db.rows("SELECT pause_requested FROM activities WHERE id=?", (activity_id,))[0][
            "pause_requested"
        ]:
            raise ActivityYield("activity_pause")
        if k.body.should_rest(activity_id):
            raise ActivityYield("rest")
        if self._yield_check:
            reason = self._yield_check()
            if reason:
                raise ActivityYield(reason)
        with k.db.transaction() as tx:
            k.lifecycle.check_admission(tx, activity_id)
            guard = tx.execute(
                "SELECT deadline_at FROM run_guards WHERE root_id=?", (root,)
            ).fetchone()
            limits = k.root_budgets.limits_in(tx, root)
            if guard["deadline_at"] <= timestamp(k.clock.now()):
                raise BudgetExceeded(
                    "该轮活动已到持续时间上限",
                    scope="root:" + root,
                    metric="seconds",
                    limit=limits["seconds"],
                    used=limits["seconds"]
                    + (
                        k.clock.now() - datetime.fromisoformat(guard["deadline_at"])
                    ).total_seconds(),
                    requested=0,
                )
            seen = tx.execute(
                "SELECT 1 FROM run_steps WHERE root_id=? AND step_key=?", (root, key)
            ).fetchone()
            if seen:
                return
            steps = tx.execute("SELECT steps FROM activities WHERE id=?", (root,)).fetchone()[0]
            if steps >= limits["steps"]:
                raise BudgetExceeded(
                    "该轮活动累计执行步骤已达上限",
                    scope="root:" + root,
                    metric="steps",
                    limit=limits["steps"],
                    used=steps,
                    requested=1,
                )
            tx.execute("INSERT INTO run_steps VALUES(?,?)", (root, key))
            tx.execute("UPDATE activities SET steps=steps+1 WHERE id=?", (root,))

    def _progress(self, root: str, signature: str) -> int:
        with self.kernel.db.transaction() as tx:
            tx.execute(
                "INSERT INTO run_progress VALUES(?,?,1) ON CONFLICT(root_id,fingerprint) "
                "DO UPDATE SET occurrences=occurrences+1",
                (root, signature),
            )
            return tx.execute(
                "SELECT occurrences FROM run_progress WHERE root_id=? AND fingerprint=?",
                (root, signature),
            ).fetchone()[0]

    def _initial_context(self, activity: dict) -> list[Message]:
        return self.kernel.context.build(activity)

    def _update_runtime_header(self, activity: dict, state: dict, key: str) -> None:
        k = self.kernel
        if k.db.rows(
            "SELECT 1 FROM model_calls WHERE activity_id=? AND request_key=?", (activity["id"], key)
        ):
            return
        if activity["kind"] == k.consolidation.kind:
            for message in state["messages"]:
                if message["role"] != "user":
                    continue
                try:
                    payload = json.loads(message["content"])
                except ValueError:
                    continue
                if isinstance(payload, dict) and "sources" in payload and "now" in payload:
                    payload["now"] = timestamp(k.clock.now())
                    message["content"] = encode(payload)
                    break
        else:
            replacement = Message(
                role="user", content="运行状态资料：\n" + encode(k.context.runtime_state(activity))
            ).model_dump(mode="json")
            for index, message in enumerate(state["messages"]):
                if (
                    index >= 2
                    and message["role"] == "user"
                    and message["content"].startswith("运行状态资料：\n")
                ):
                    state["messages"][index] = replacement
                    k.diagnostics.note_message(
                        activity["id"], index, Message.model_validate(replacement), "runtime"
                    )
                    break
            else:
                state["messages"].append(replacement)
                k.diagnostics.note_message(
                    activity["id"],
                    len(state["messages"]) - 1,
                    Message.model_validate(replacement),
                    "runtime",
                )
        self._save(activity["id"], state)

    def _save(self, activity_id: str, state: dict, *, allow_stale: bool = False) -> None:
        self.kernel.memory.assert_context(activity_id, activity_versions=not allow_stale)
        self.kernel.scheduler.assert_context(activity_id)
        activity = self.kernel.activities.get(activity_id)
        checkpoint = activity["checkpoint"] | {"agent": state}
        self.kernel.activities.checkpoint(activity_id, activity["version"], checkpoint)

    def _stop(self, activity_id: str, state: dict, reason: str, *, retry_at=None) -> dict:
        k = self.kernel
        state["stopped_reason"] = reason
        self._save(activity_id, state, allow_stale=True)
        self._pause_clock(activity_id)
        unresolved = k.db.rows(
            "SELECT 1 FROM work WHERE activity_id=? AND status IN ('running','unknown')",
            (activity_id,),
        )
        if unresolved:
            return {"status": "blocked", "reason": reason}
        if retry_at:
            with k.db.transaction() as tx:
                tx.execute("UPDATE activities SET due_at=? WHERE id=?", (retry_at, activity_id))
        status = "waiting" if retry_at else "paused"
        k.activities.transition(activity_id, status)
        return {"status": status, "reason": reason, "retry_at": retry_at}

    def _begin_refresh(self, activity_id: str, state: dict, settings: ExecutionSettings) -> dict:
        k, now = self.kernel, timestamp(self.kernel.clock.now())
        activity = k.activities.get(activity_id)
        with k.db.transaction() as tx:
            k.lifecycle.check_admission(tx, activity_id)
            k.memory._assert_context(tx, activity_id, activity_versions=False)
            k.memory.acknowledge_review_holds_in(tx, activity_id)
            if tx.execute(
                "SELECT 1 FROM work WHERE activity_id=? AND status IN ('running','unknown')",
                (activity_id,),
            ).fetchone():
                raise AdmissionDenied("请先核对实际执行结果，再更新活动近况")
            guard = tx.execute(
                "SELECT context_refreshes FROM run_guards WHERE root_id=?", (activity["root_id"],)
            ).fetchone()
            limit = k.root_budgets.limits_in(tx, activity["root_id"])["context_refreshes"]
            if guard[0] >= limit:
                raise BudgetExceeded(
                    "该根活动的近况刷新次数已达上限，请核对后另行安排",
                    scope="root:" + activity["root_id"],
                    metric="context_refreshes",
                    limit=limit,
                    used=guard[0],
                    requested=1,
                )
            updated = state | {
                "decision": state["decision"] + 1,
                "pending": None,
                "tool_index": 0,
                "result": None,
                "refresh_pending": True,
                "context_refreshes": guard[0] + 1,
            }
            # 标记与退役旧快照同时落库；中断后必须先完成重建，不能重放旧决策。
            tx.execute(
                "UPDATE activities SET checkpoint=?,version=version+1,updated_at=? WHERE id=?",
                (encode(activity["checkpoint"] | {"agent": updated}), now, activity_id),
            )
            tx.execute(
                "UPDATE run_guards SET context_refreshes=context_refreshes+1 WHERE root_id=?",
                (activity["root_id"],),
            )
            tx.execute(
                "UPDATE activity_context_refs SET historical=1 WHERE activity_id=?", (activity_id,)
            )
            tx.execute(
                "UPDATE activity_commitment_refs SET historical=1 WHERE activity_id=?",
                (activity_id,),
            )
            tx.execute(
                "UPDATE curiosity_selections SET historical=1 WHERE activity_id=?", (activity_id,)
            )
            tx.execute(
                "UPDATE activity_decisions SET status='invalidated',payload='{}' "
                "WHERE activity_id=? AND status='pending'",
                (activity_id,),
            )
            tx.execute(
                "UPDATE deliveries SET status='cancelled',payload='{}',"
                "error='近况已更新，旧草稿撤销',updated_at=? "
                "WHERE activity_id=? AND status='pending'",
                (now, activity_id),
            )
            audit(tx, "context.refresh_started", activity_id, {"count": guard[0] + 1}, now)
        return updated

    def _finish_refresh(self, activity_id: str, state: dict) -> dict:
        k = self.kernel
        messages = self._initial_context(k.activities.get(activity_id))
        calls = k.db.rows(
            "SELECT id,tool,status,result,arguments,evidence_kind,effect FROM tool_calls "
            "WHERE activity_id=? AND status IN ('succeeded','failed','cancelled') ORDER BY rowid",
            (activity_id,),
        )
        receipts, sources = [], []
        for call in calls:
            record = {
                "call_id": call["id"],
                "tool": call["tool"],
                "status": call["status"],
                "effect": call["effect"],
                "arguments_excerpt": "",
                "result_excerpt": "",
                "details_omitted": True,
            }
            if call["status"] == "succeeded" and call["evidence_kind"] != "none":
                record["source_ref"] = "tool:" + call["id"]
                sources.append(record["source_ref"])
            receipts.append(record)
        remaining = 32000 - len(encode(receipts))
        if remaining < 0:
            raise BudgetExceeded("已完成动作的回执目录过大，请核对后拆分后续工作")
        for record, call in zip(receipts, calls, strict=True):
            for name, maximum in (("arguments", 1000), ("result", 4000)):
                text = call[name] or ""
                excerpt = text[: max(0, min(maximum, remaining // 2))]
                record[name + "_excerpt"] = excerpt
                remaining -= len(encode(excerpt))
            record["details_omitted"] = (
                call["arguments"] is None
                or call["result"] is None
                or record["arguments_excerpt"] != (call["arguments"] or "")
                or record["result_excerpt"] != (call["result"] or "")
            )
        if receipts:
            messages.append(
                Message(
                    role="user",
                    content="本轮已经确认的工具执行回执。成功的外部动作不要重做；节选不代表完整结果。"
                    "未应用的旧终止决定已撤销，请结合新近况重新选择下一步。\n" + encode(receipts),
                )
            )
            k.diagnostics.note_message(
                activity_id, len(messages) - 1, messages[-1], "confirmed_tools"
            )
        k.memory.select_sources(activity_id, sources)
        updated = state | {
            "messages": [item.model_dump(mode="json") for item in messages],
            "refresh_pending": False,
            "scope_provenance": 1,
        }
        self._save(activity_id, updated)
        return updated

    async def run(
        self, activity_id: str, *, yield_check: Callable[[], str | None] | None = None
    ) -> dict:
        if self._running:
            raise Conflict("主会话已有活动在运行")
        self._running.add(activity_id)
        self._yield_check = yield_check
        try:
            return await self._run(activity_id)
        finally:
            self._running.remove(activity_id)
            self._yield_check = None
            self.kernel.notify()

    def _complete(
        self, activity: dict, state: dict, root: str, settings: ExecutionSettings, text: str
    ) -> dict:
        k, activity_id = self.kernel, activity["id"]
        if activity["kind"] == "outreach":
            decision = k.scheduler.decision(activity_id)
            if not decision or decision["kind"] != "outreach":
                return self._stop(activity_id, state, "主动联系需要明确的发送、暂缓或放弃决定")
        self._step(activity_id, root, f"{activity_id}:final", settings)
        if activity["kind"] == k.consolidation.kind:
            try:
                return k.consolidation.complete(activity, state, text)
            except (ValueError, Conflict) as exc:
                return self._stop(activity_id, state, "记忆整理未通过校验：" + str(exc))
        if text.strip() and activity["conversation_id"]:
            action_key = f"agent:{activity_id}:final"
            if state.get("context_refreshes"):
                action_key += f":refresh:{state['context_refreshes']}"
            delivery = k.outbox.enqueue(
                action_key,
                activity["conversation_id"],
                k.outreach.payload(activity_id, text)
                or k.plans.delivery_payload(activity_id, text),
                activity_id=activity_id,
            )
            state["result"] = {"text": text, "delivery_id": delivery["id"]}
        else:
            state["result"] = {"text": text, "delivery_id": None}
        self._save(activity_id, state)
        self._pause_clock(activity_id)
        k.activities.transition(activity_id, "completed")
        if not activity["conversation_id"]:
            k.memory.commit_uses(activity_id)
        k.scheduler.finish(activity_id)
        k.relationships.commit(activity_id)
        k.affect.commit(activity_id)
        return {"status": "completed", "result": state["result"]}

    async def _run(self, activity_id: str) -> dict:
        k = self.kernel
        activity = k.activities.get(activity_id)
        stale = None
        try:
            k.assert_context(activity_id)
        except StaleActivityContext as exc:
            if exc.owner_id != activity_id:
                raise AdmissionDenied("请先恢复创建该活动的原活动，再继续此活动") from None
            stale = exc
        if activity["status"] == "completed":
            return {
                "status": "completed",
                "result": activity["checkpoint"].get("agent", {}).get("result"),
            }
        if k.db.rows(
            "SELECT 1 FROM work WHERE activity_id=? AND status IN ('running','unknown') LIMIT 1",
            (activity_id,),
        ):
            raise AdmissionDenied("请先完成或核对原活动的工作，再继续这一轮")
        if activity["status"] != "running":
            activity = k.activities.claim(activity_id)
        root, settings = self._guard(activity_id)
        state = activity["checkpoint"].get("agent")
        if state and state.get("messages") and not state.get("scope_provenance"):
            with k.db.transaction() as tx:
                k.memory.select_activity_scope_in(tx, activity_id, activity_id)
            state["scope_provenance"] = 1
            self._save(activity_id, state, allow_stale=True)
        if not state or (not state.get("messages") and not state.get("refresh_pending")):
            state = state or {
                "messages": [],
                "decision": 0,
                "pending": None,
                "tool_index": 0,
                "result": None,
            }
            try:
                if stale:
                    state = self._begin_refresh(activity_id, state, settings)
                else:
                    state["messages"] = [
                        m.model_dump(mode="json") for m in self._initial_context(activity)
                    ]
                    state["scope_provenance"] = 1
                    self._save(activity_id, state)
            except StaleActivityContext as exc:
                if exc.owner_id != activity_id:
                    return self._stop(activity_id, state, "请先恢复创建该活动的原活动")
                try:
                    state = self._begin_refresh(activity_id, state, settings)
                except AdmissionDenied as blocked:
                    if isinstance(blocked, BudgetExceeded):
                        k.root_budgets.record_block(activity_id, blocked)
                    return self._stop(activity_id, state, str(blocked))
            except (BudgetExceeded, ContextInvalidated) as exc:
                if isinstance(exc, BudgetExceeded):
                    k.root_budgets.record_block(activity_id, exc)
                if isinstance(exc, ContextInvalidated):
                    k.memory.invalidate_context(activity_id, str(exc))
                self._pause_clock(activity_id)
                k.activities.transition(activity_id, "paused")
                return {"status": "paused", "reason": str(exc)}
        if "stopped_reason" in state:
            state.pop("stopped_reason")
            self._save(activity_id, state, allow_stale=True)
        while True:
            try:
                if state.get("refresh_pending"):
                    state = self._finish_refresh(activity_id, state)
                decision = k.scheduler.decision(activity_id)
                if decision:
                    text = (
                        decision["data"].get("delivery_text", "")
                        if decision["kind"] == "plan"
                        else decision["data"].get("text", "")
                    )
                    return self._complete(activity, state, root, settings, text)
                if state["pending"] is None:
                    key = f"{activity_id}:decision:{state['decision']}"
                    self._step(activity_id, root, key, settings)
                    self._update_runtime_header(activity, state, key)
                    memory_job = activity["kind"] == k.consolidation.kind
                    memory_settings = (
                        k.consolidation.job_settings(activity_id) if memory_job else None
                    )
                    reply = await k.models.call(
                        activity_id,
                        key,
                        memory_settings.model_role if memory_settings else "planner",
                        [Message.model_validate(m) for m in state["messages"]],
                        tools=[] if memory_job else k.plugins.definitions(activity["kind"]),
                        max_output_tokens=memory_settings.max_output_tokens
                        if memory_settings
                        else settings.max_output_tokens,
                    )
                    state["pending"] = reply.model_dump(mode="json")
                    state["tool_index"] = 0
                    self._save(activity_id, state)
                reply = ModelReply.model_validate(state["pending"])
                if activity["kind"] == k.consolidation.kind and reply.tool_calls:
                    return self._stop(
                        activity_id, state, "记忆整理不执行工具，请返回约定的 JSON 结果"
                    )
                if not reply.tool_calls:
                    return self._complete(activity, state, root, settings, reply.text)
                if state["tool_index"] == 0:
                    # 每轮 assistant tool_calls 仅写一次；重启可由末条角色辨认。
                    expected = Message(
                        role="assistant",
                        content=reply.text,
                        tool_calls=reply.tool_calls,
                        reasoning_content=reply.reasoning_content,
                    ).model_dump(mode="json")
                    if state["messages"][-1] != expected:
                        state["messages"].append(expected)
                        self._save(activity_id, state)
                for index in range(state["tool_index"], len(reply.tool_calls)):
                    call = reply.tool_calls[index]
                    key = f"{activity_id}:tool:{state['decision']}:{index}"
                    self._step(activity_id, root, key, settings)
                    try:
                        result = await k.plugins.execute(activity_id, key, call)
                    except NotFound:
                        result = ToolResult(ok=False, error="此能力不存在，请从工具列表选择")
                    content = result.model_dump(mode="json")
                    receipts = k.db.rows(
                        "SELECT id,evidence_kind FROM tool_calls WHERE activity_id=? "
                        "AND invocation_key=? AND status='succeeded' AND evidence_kind!='none'",
                        (activity_id, key),
                    )
                    if receipts:
                        reference = "tool:" + receipts[0]["id"]
                        k.memory.select_sources(activity_id, [reference])
                        content |= {
                            "source_ref": reference,
                            "evidence_kind": receipts[0]["evidence_kind"],
                        }
                    state["messages"].append(
                        Message(
                            role="tool", tool_call_id=call.id, content=encode(content)
                        ).model_dump(mode="json")
                    )
                    state["tool_index"] = index + 1
                    if k.scheduler.decision(activity_id):
                        self._save(activity_id, state)
                        break
                    signature = hashlib.sha256(
                        encode(
                            {
                                "name": call.name,
                                "args": call.arguments,
                                "result": result.model_dump(mode="json"),
                            }
                        ).encode()
                    ).hexdigest()
                    count = self._progress(root, signature)
                    if count >= settings.max_no_progress:
                        return self._stop(activity_id, state, "重复执行相同操作且结果没有变化")
                    self._save(activity_id, state)
                state["pending"] = None
                state["decision"] += 1
                self._save(activity_id, state)
            except ActivityYield as exc:
                reason = (
                    "已保存进度，等待休息后继续" if str(exc) == "rest" else "在安全边界让出前台"
                )
                result = self._stop(activity_id, state, reason)
                return result | {"yielded": str(exc)}
            except StaleActivityContext as exc:
                if exc.owner_id != activity_id:
                    return self._stop(
                        activity_id, state, "创建活动的近况需要先更新，请先恢复原活动"
                    )
                try:
                    state = self._begin_refresh(activity_id, state, settings)
                except (BudgetExceeded, AdmissionDenied) as blocked:
                    if isinstance(blocked, BudgetExceeded):
                        k.root_budgets.record_block(activity_id, blocked)
                    return self._stop(activity_id, state, str(blocked))
            except ContextInvalidated as exc:
                k.memory.invalidate_context(activity_id, str(exc))
                if not k.db.rows(
                    "SELECT 1 FROM work WHERE activity_id=? AND status IN ('running','unknown')",
                    (activity_id,),
                ):
                    k.activities.transition(activity_id, "paused")
                return {"status": "paused", "reason": str(exc)}
            except ModelUnavailable as exc:
                return self._stop(activity_id, state, str(exc), retry_at=exc.retry_at)
            except (BudgetExceeded, AdmissionDenied, ToolOutcomeUnknown, NotFound) as exc:
                if isinstance(exc, BudgetExceeded):
                    k.root_budgets.record_block(activity_id, exc)
                return self._stop(activity_id, state, str(exc))
            except Exception:
                with k.db.transaction() as tx:
                    audit(
                        tx,
                        "agent.error",
                        activity_id,
                        {"reason": "unhandled_error"},
                        timestamp(k.clock.now()),
                    )
                self._stop(activity_id, state, "执行出现未处理异常，请查看运行记录")
                raise
