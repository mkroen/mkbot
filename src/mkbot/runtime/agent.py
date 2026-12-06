"""有界的主会话循环。模型负责选能力，运行时保存决策、工具结果与最终行动。"""

import hashlib
import json
from collections.abc import Callable
from datetime import datetime
from typing import TYPE_CHECKING

from pydantic import Field

from mkbot.assets.model_media import chat_media_routing
from mkbot.assets.speech import AudioDecodeError
from mkbot.domain.errors import (
    ActivityYield,
    AdmissionDenied,
    BudgetExceeded,
    Conflict,
    ContextInvalidated,
    NoProgress,
    NotFound,
    ObsoleteChatRequest,
    StaleActivityContext,
    StaleMemoryContext,
)
from mkbot.domain.models import StrictModel
from mkbot.models.contracts import (
    Message,
    ModelInputTooLarge,
    ModelOutputTruncated,
    ModelReply,
    ModelUnavailable,
    ToolDefinition,
    task_role,
)
from mkbot.plugins.contracts import JobPending, PluginOfferChanged, ToolOutcomeUnknown, ToolResult
from mkbot.plugins.discovery import frozen_offer
from mkbot.runtime import chat_media, plan_reading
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
    runtime_refresh_interval_seconds: int = Field(default=600, ge=0, le=3600)


def _runtime_needs_refresh(prev: dict, fresh: dict, interval_seconds: int) -> bool:
    """仅在关键状态变化、进入收尾预算阈值或超过间隔时刷新头部状态，以保活 KV Cache。"""
    if interval_seconds == 0:
        return True
    if (
        prev.get("phase") != fresh.get("phase")
        or prev.get("memory_under_review") != fresh.get("memory_under_review")
        or prev.get("body", {}).get("keep_awake_until")
        != fresh.get("body", {}).get("keep_awake_until")
        or prev.get("body", {}).get("tired") != fresh.get("body", {}).get("tired")
    ):
        return True
    prev_metrics = (prev.get("execution_budget") or {}).get("metrics") or {}
    fresh_metrics = (fresh.get("execution_budget") or {}).get("metrics") or {}
    for metric, threshold in (("steps", 3), ("seconds", 60), ("model_attempts", 2)):
        old_rem = (prev_metrics.get(metric) or {}).get("remaining")
        new_rem = (fresh_metrics.get(metric) or {}).get("remaining")
        crossed = old_rem is None or old_rem > threshold
        if new_rem is not None and new_rem <= threshold and crossed:
            return True
    try:
        elapsed = (
            datetime.fromisoformat(fresh["now"]) - datetime.fromisoformat(prev["now"])
        ).total_seconds()
    except (KeyError, TypeError, ValueError):
        return True
    return elapsed >= interval_seconds


class AgentLoop:
    def __init__(self, kernel: "Kernel") -> None:
        self.kernel = kernel
        self._running: set[str] = set()
        self._yield_check: Callable[[str], str | None] | None = None

    @property
    def busy(self) -> bool:
        return bool(self._running)

    def _guard(self, activity_id: str) -> tuple[str, ExecutionSettings]:
        k = self.kernel
        activity = k.activities.get(activity_id)
        root = activity["root_id"]
        with k.db.transaction() as tx:
            return root, k.root_budgets.start_clock_in(tx, root)

    def _pause_clock(self, activity_id: str) -> None:
        root = self.kernel.activities.get(activity_id)["root_id"]
        with self.kernel.db.transaction() as tx:
            self._pause_clock_in(tx, root)

    def _pause_clock_in(self, tx, root: str, *, at=None) -> None:
        tx.execute(
            "UPDATE run_guards SET paused_at=coalesce(paused_at,?) WHERE root_id=? AND NOT EXISTS "
            "(SELECT 1 FROM remote_jobs j JOIN tool_calls t ON t.id=j.call_id JOIN activities a "
            "ON a.id=t.activity_id LEFT JOIN remote_job_controls c ON c.call_id=j.call_id "
            "WHERE a.root_id=? AND (j.state='polling' OR c.state='sending'))",
            (at or timestamp(self.kernel.clock.now()), root, root),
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
            reason = self._yield_check(key)
            if reason:
                raise ActivityYield(reason)
        with k.db.transaction() as tx:
            k.lifecycle.check_admission(tx, activity_id)
            limits = k.root_budgets.limits_in(tx, root)
            k.root_budgets.seconds_left_in(tx, root, limits["seconds"])
            k.root_budgets.charge_step_in(tx, root, key, limits["steps"])

    def _save_tool_progress(self, activity_id, state, root, signature, limit, *, reading_key=None):
        with self.kernel.db.transaction() as tx:
            count = (
                self.kernel.reading.question_repetitions_in(tx, activity_id, reading_key)
                if reading_key
                else None
            )
            recheck = False
            if count is None:
                count = self.kernel.root_budgets.count_result_in(tx, root, signature, limit)
                if count >= limit and reading_key:
                    recheck = self.kernel.reading.first_plan_recheck_in(
                        tx, activity_id, reading_key
                    )
            if count >= limit and not recheck:
                if reading_key:
                    plan_reading.remember_in(
                        tx, activity_id, plan_reading.checkpoint_receipt_in(tx, activity_id, state)
                    )
                return self._stop_in(
                    tx,
                    activity_id,
                    state,
                    plan_reading.REPEAT_REASON,
                    hold_job=True,
                    stop_kind="no_progress",
                )
            self._save_in(tx, activity_id, state)
            return None

    def _initial_context(self, activity: dict) -> list[Message]:
        return self.kernel.context.build(activity)

    def _restart_decision(self, aid, state, retry_at):
        # 已送出的请求不能改写指纹。沿用原活动的退避，再领取一个新的决定序号。
        if retry_at and retry_at > timestamp(self.kernel.clock.now()):
            raise ModelUnavailable("尚未到再次调用时间", retry_at=retry_at)
        state["decision"] += 1
        self._save(aid, state)

    async def _prepare_chat_media(self, activity, state, history, settings):
        k, aid, messages = self.kernel, activity["id"], state["messages"]
        cfg = k.config.for_activity(aid, "models")["content"]
        chat_routes = cfg.get("roles", {}).get(task_role(cfg, "chat"), [])
        if not chat_routes:
            return False
        mixed = chat_media_routing(cfg, images=True, audio=True)
        audio_update = chat_media.reconcile_audio(
            messages,
            bool(mixed.audio or any(r.get("supports_audio") for r in chat_routes)),
            activity["trigger_event_ids"],
        )
        can_see = bool(mixed.images or any(r.get("supports_images") for r in chat_routes))
        updates = (
            [audio_update] if audio_update else chat_media.reconcile_mixed_images(messages, can_see)
        )
        routes = chat_media_routing(
            cfg,
            images=any(m.get("images") for m in messages),
            audio=any(m.get("audio") for m in messages),
        )
        if not (updates or routes.images or routes.audio):
            return False
        if history:
            self._restart_decision(aid, state, history[0]["retry_at"])
            return True
        if not updates:
            updates = await chat_media.project(
                k,
                activity,
                messages,
                routes,
                settings.max_output_tokens,
                lambda step: self._step(aid, activity["root_id"], step, settings),
            )
        self._save_media_updates(aid, state, updates)
        return True

    def _save_media_updates(self, aid, state, updates):
        k, messages = self.kernel, state["messages"]
        with k.db.transaction() as tx:
            k.assert_context_in(tx, aid)
            for index, message, section in updates:
                entry = message.model_dump(mode="json")
                if index == len(messages):
                    messages.append(entry)
                else:
                    messages[index] = entry
                k.diagnostics.note_message_in(tx, aid, index, message, section)
            self._save_in(tx, aid, state)

    async def _decide(self, activity, state, key, settings, *, force_runtime_refresh: bool = False):
        k, aid, kind = self.kernel, activity["id"], activity["kind"]
        history = k.db.rows(
            "SELECT status,response,retry_at,(SELECT json_extract(data,'$.plugin_offer') "
            "FROM audit WHERE event_type='model.started' AND entity_id=model_calls.id) AS offer "
            "FROM model_calls WHERE activity_id=? "
            "AND request_key=? ORDER BY attempt DESC LIMIT 1",
            (aid, key),
        )
        previous = state.get("plugin_offer", {})
        if previous.get("decision") != state["decision"]:
            previous = {}
        if history and history[0]["status"] == "succeeded":
            # 决定已确认、工具尚未开始时重启。保留原模型选择与当时实际提供的版本。
            reply = ModelReply.model_validate_json(history[0]["response"])
            if not previous:
                state["plugin_offer"] = {
                    "decision": state["decision"],
                } | (
                    json.loads(history[0]["offer"])
                    if history[0]["offer"]
                    else {"bindings": {}, "legacy": True}
                )
        else:
            if history and history[0]["status"] in ("running", "unknown"):
                raise ModelUnavailable("原模型调用尚待核对")
            if kind == "chat" and await self._prepare_chat_media(
                activity, state, history, settings
            ):
                return False
            prompt = [Message.model_validate(m) for m in state["messages"]]
            loaded = k.context.loaded_plugins(prompt, kind, aid)
            offer = k.plugins.offer(kind, loaded=loaded, activity_id=aid)
            frozen = frozen_offer(offer)
            if history and frozen_offer(previous) != frozen:
                self._restart_decision(aid, state, history[0]["retry_at"])
                return False
            self._update_runtime_header(
                activity, state, key, settings, force_refresh=force_runtime_refresh
            )
            if kind != k.consolidation.kind and not history:
                system = state["messages"][0]
                prefix, marker, _ = system["content"].partition("\n可用能力：\n")
                if marker and system["content"] != prefix + marker + offer["instructions"]:
                    system["content"] = prefix + marker + offer["instructions"]
                    k.diagnostics.note_message(aid, 0, Message.model_validate(system), "system")
            state["loaded_plugins"] = loaded
            state["plugin_offer"] = {"decision": state["decision"], **frozen}
            self._save(aid, state)
            maintenance = (
                k.consolidation.job_settings(aid) if kind == k.consolidation.kind else None
            )
            try:
                reply = await k.models.call(
                    aid,
                    key,
                    maintenance.model_role if maintenance else "planner",
                    [Message.model_validate(m) for m in state["messages"]],
                    activity_kind=kind,
                    tools=[ToolDefinition.model_validate(t) for t in offer["tools"]],
                    max_output_tokens=maintenance.max_output_tokens
                    if maintenance
                    else settings.max_output_tokens,
                    preview_chat=kind == "chat" and activity["origin"] == "user",
                    before_attempt=lambda: k.plugins.assert_offer(kind, loaded, frozen, aid),
                )
            except PluginOfferChanged:
                return False
            except ModelOutputTruncated:
                with k.db.transaction() as tx:
                    updated = k.tool_history.compact_in(tx, aid, state)
                    if updated is None:
                        raise
                    updated["decision"] = state["decision"] + 1
                    self._save_in(tx, aid, updated)
                    info = updated["tool_compaction"]
                    audit(tx, "context.tools_compacted", aid, info, timestamp(k.clock.now()))
                    index = info["index"]
                    k.diagnostics.note_message_in(
                        tx,
                        aid,
                        index,
                        Message.model_validate(updated["messages"][index]),
                        "compacted_tools",
                    )
                state.update(updated)
                return False
            except (ModelInputTooLarge, BudgetExceeded) as exc:
                if isinstance(exc, BudgetExceeded) and (
                    exc.metric != "micro_usd"
                    or not exc.limit
                    or exc.used is None
                    or exc.used >= exc.limit
                ):
                    raise
                with k.db.transaction() as tx:
                    # 主路由可能刚刚失败，备用路由才因预留不足返回。已发出的请求必须保持原文。
                    if tx.execute(
                        "SELECT 1 FROM model_calls WHERE activity_id=? AND request_key=? LIMIT 1",
                        (aid, key),
                    ).fetchone():
                        raise
                    updated = k.tool_history.compact_in(tx, aid, state)
                    if updated is None:
                        raise
                    self._save_in(tx, aid, updated)
                    info = updated["tool_compaction"]
                    audit(tx, "context.tools_compacted", aid, info, timestamp(k.clock.now()))
                    index = info["index"]
                    k.diagnostics.note_message_in(
                        tx,
                        aid,
                        index,
                        Message.model_validate(updated["messages"][index]),
                        "compacted_tools",
                    )
                state.update(updated)
                return False
        state["pending"] = reply.model_dump(mode="json")
        state["tool_index"] = 0
        self._save(aid, state)
        return True

    def _update_runtime_header(
        self,
        activity: dict,
        state: dict,
        key: str,
        settings: ExecutionSettings | None = None,
        *,
        force_refresh: bool = False,
    ) -> None:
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
            fresh_state = k.context.runtime_state(activity)
            existing_index = next(
                (
                    index
                    for index, message in enumerate(state["messages"])
                    if index >= 2
                    and message["role"] == "user"
                    and message["content"].startswith("运行状态资料：\n")
                ),
                None,
            )
            if existing_index is not None and not force_refresh:
                has_turns = any(
                    m["role"] in ("assistant", "tool")
                    for m in state["messages"][existing_index + 1 :]
                )
                if has_turns:
                    interval = (
                        settings.runtime_refresh_interval_seconds
                        if settings is not None
                        else ExecutionSettings().runtime_refresh_interval_seconds
                    )
                    try:
                        prev_state = json.loads(
                            state["messages"][existing_index]["content"].split("\n", 1)[1]
                        )
                    except (ValueError, IndexError):
                        prev_state = None
                    if isinstance(prev_state, dict) and not _runtime_needs_refresh(
                        prev_state, fresh_state, interval
                    ):
                        return
            replacement = Message(
                role="user", content="运行状态资料：\n" + encode(fresh_state)
            ).model_dump(mode="json")
            if existing_index is not None:
                state["messages"][existing_index] = replacement
                k.diagnostics.note_message(
                    activity["id"], existing_index, Message.model_validate(replacement), "runtime"
                )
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
        with self.kernel.db.transaction() as tx:
            self._save_in(tx, activity_id, state, allow_stale=allow_stale)

    def _save_in(self, tx, activity_id: str, state: dict, *, allow_stale: bool = False) -> None:
        k = self.kernel
        k.memory._assert_context(
            tx, activity_id, activity_versions=not allow_stale, allow_stale_memories=allow_stale
        )
        k.scheduler.assert_context(activity_id)
        activity = k.activities.get(activity_id)
        k.activities.checkpoint_in(
            tx, activity_id, activity["version"], activity["checkpoint"] | {"agent": state}
        )

    def _stop(
        self,
        activity_id: str,
        state: dict,
        reason: str,
        *,
        retry_at=None,
        model_wait=None,
        hold_job=False,
        stop_kind: str | None = None,
    ) -> dict:
        k = self.kernel
        with k.db.transaction() as tx:
            return self._stop_in(
                tx,
                activity_id,
                state,
                reason,
                retry_at=retry_at,
                model_wait=model_wait,
                hold_job=hold_job,
                stop_kind=stop_kind,
            )

    def _stop_in(
        self,
        tx,
        activity_id,
        state,
        reason,
        *,
        retry_at=None,
        model_wait=None,
        hold_job=False,
        stop_kind: str | None = None,
    ):
        k = self.kernel
        state["stopped_reason"] = reason
        self._save_in(tx, activity_id, state, allow_stale=True)
        root = tx.execute("SELECT root_id FROM activities WHERE id=?", (activity_id,)).fetchone()[0]
        self._pause_clock_in(tx, root)
        if hold_job:
            tx.execute(
                "UPDATE scheduler_jobs SET status='held',reason=?,updated_at=? "
                "WHERE activity_id=? AND status='running'",
                (reason, timestamp(k.clock.now()), activity_id),
            )
        unresolved = tx.execute(
            "SELECT 1 FROM work WHERE activity_id=? AND status IN ('running','unknown')",
            (activity_id,),
        ).fetchone()
        if unresolved:
            return {"status": "blocked", "reason": reason}
        if retry_at:
            tx.execute("UPDATE activities SET due_at=? WHERE id=?", (retry_at, activity_id))
        status = "waiting" if retry_at or model_wait else "paused"
        k.activities.transition_in(tx, activity_id, status)
        result = {"status": status, "reason": reason, "retry_at": retry_at}
        if model_wait:
            result["model_wait"] = model_wait
        if stop_kind:
            result["stop_kind"] = stop_kind
        return result

    def _begin_refresh(self, activity_id: str, state: dict) -> dict:
        k, now = self.kernel, timestamp(self.kernel.clock.now())
        with k.db.transaction() as tx:
            activity = k.activities.get(activity_id)
            k.lifecycle.check_admission(tx, activity_id)
            k.memory._assert_context(
                tx, activity_id, activity_versions=False, allow_stale_memories=True
            )
            k.memory.acknowledge_review_holds_in(tx, activity_id)
            if tx.execute(
                "SELECT 1 FROM work WHERE activity_id=? AND status IN ('running','unknown')",
                (activity_id,),
            ).fetchone():
                raise AdmissionDenied("请先核对实际执行结果，再更新活动近况")
            retired = k.memory.retire_stale_references_in(tx, activity_id)
            if retired:
                tx.execute("DELETE FROM memory_query_vectors WHERE activity_id=?", (activity_id,))
            recheck = bool(retired) or state.get("recheck_request", False)
            if recheck:
                if tx.execute(
                    "SELECT 1 FROM deliveries WHERE activity_id=? "
                    "AND status IN ('sent','sending','unknown')",
                    (activity_id,),
                ).fetchone():
                    raise AdmissionDenied("本轮已有已送达或待确认的投递，请先核对回执")
                k.scheduler.replies.assert_request_in(tx, activity_id)
                plan = tx.execute(
                    "SELECT plan_id FROM plan_runs WHERE activity_id=?", (activity_id,)
                ).fetchone()
                if plan:
                    try:
                        k.memory._assert_context(tx, plan[0])
                    except StaleActivityContext:
                        raise AdmissionDenied("原目标的依据已变化，请先核对目标后继续") from None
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
                "messages": [],
                "decision": state["decision"] + 1,
                "pending": None,
                "tool_index": 0,
                "result": None,
                "refresh_pending": True,
                "refresh_memory_ids": sorted(
                    set(retired) | set(state.get("refresh_memory_ids", []))
                ),
                "recheck_request": recheck,
                "context_refreshes": guard[0] + 1,
            }
            # 标记与退役旧快照同时落库；中断后必须先完成重建，不能重放旧决策。
            if state.get("messages") and not state.get("scope_provenance"):
                k.memory.select_activity_scope_in(tx, activity_id, activity_id)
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
                "UPDATE outreach_runs SET comparison_refs=NULL WHERE activity_id=? AND applied=0",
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

    def _refresh_receipt_message(self, calls):
        receipts = []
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
            receipts.append(record)
        remaining = 32000 - len(encode(receipts))
        if remaining < 0:
            return None
        for record, call in zip(receipts, calls, strict=True):
            if call["tool"] in self.kernel.plugins.directory_tools.values():
                record["details_omitted"] = True
                continue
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
        return Message(
            role="user",
            content="本轮已经确认的工具执行回执。参数是当时的输入，可能含已更正或到期的假设。"
            "结果只说明当时实际发生的操作；请以重建后的资料判断当前事实。"
            "成功的外部动作不要重做；节选不代表完整结果。"
            "未应用的旧终止决定已撤销，请结合新近况重新选择下一步。\n" + encode(receipts),
        )

    def _finish_refresh(self, activity_id: str, state: dict) -> dict:
        k = self.kernel
        messages = self._initial_context(k.activities.get(activity_id))
        compacted = state.get("tool_compaction")
        fields = "id,tool,status,evidence_kind,effect"
        if not compacted:
            fields += ",substr(result,1,4001) AS result,substr(arguments,1,1001) AS arguments"
        calls = k.db.rows(
            f"SELECT {fields} FROM tool_calls WHERE activity_id=? "
            "AND status IN ('succeeded','failed','cancelled') ORDER BY rowid",
            (activity_id,),
        )
        kind = None
        first_compaction = False
        if compacted or calls:
            message = None if compacted else self._refresh_receipt_message(calls)
            if message is None:
                with k.db.read() as tx:
                    message, meta = k.tool_history.summary_in(tx, activity_id)
                if not compacted:
                    first_compaction = True
                    compacted = {"count": 1, "folded_exchanges": 0}
                state = state | {"tool_compaction": compacted | meta | {"index": len(messages)}}
                kind = "compacted_tools"
            else:
                kind = "confirmed_tools"
            messages.append(message)
        k.memory.select_sources(
            activity_id,
            [
                "tool:" + call["id"]
                for call in calls
                if call["status"] == "succeeded" and call["evidence_kind"] != "none"
            ],
        )
        updated = state | {
            "messages": [item.model_dump(mode="json") for item in messages],
            "refresh_pending": False,
            "confirmed_external_calls": [
                call["id"]
                for call in calls
                if call["status"] == "succeeded" and call["effect"] == "external"
            ],
            "scope_provenance": 1,
        }
        updated.pop("refresh_memory_ids", None)
        with k.db.transaction() as tx:
            self._save_in(tx, activity_id, updated)
            if kind:
                k.diagnostics.note_message_in(
                    tx, activity_id, len(messages) - 1, messages[-1], kind
                )
            if first_compaction:
                audit(
                    tx,
                    "context.tools_compacted",
                    activity_id,
                    updated["tool_compaction"],
                    timestamp(k.clock.now()),
                )
        return updated

    async def run(
        self,
        activity_id: str,
        *,
        yield_check: Callable[[], str | None] | None = None,
        step_yield_check: Callable[[str], str | None] | None = None,
    ) -> dict:
        if self._running:
            raise Conflict("主会话已有活动在运行")
        self._running.add(activity_id)
        self._yield_check = step_yield_check
        if yield_check is not None:
            self._yield_check = lambda _key: yield_check()
        try:
            return await self._run(activity_id)
        except ObsoleteChatRequest as exc:
            return self._hold_obsolete_chat(activity_id, str(exc))
        finally:
            self._running.remove(activity_id)
            self._yield_check = None
            self.kernel.notify()

    def _hold_obsolete_chat(self, activity_id: str, reason: str) -> dict:
        k = self.kernel
        self._pause_clock(activity_id)
        with k.db.transaction() as tx:
            k.scheduler.replies.withdraw_in(tx, activity_id, reason)
            tx.execute(
                "UPDATE activity_decisions SET status='invalidated',payload='{}' "
                "WHERE activity_id=? AND status='pending'",
                (activity_id,),
            )
            unresolved = tx.execute(
                "SELECT 1 FROM work WHERE activity_id=? AND status IN ('running','unknown')",
                (activity_id,),
            ).fetchone()
            tx.execute(
                "UPDATE activities SET checkpoint=json_set(checkpoint,'$.agent.stopped_reason',?,"
                "'$.agent.pending',NULL,'$.agent.result',NULL,'$.agent.recheck_request',1),"
                "status=CASE WHEN ? THEN status ELSE 'paused' END,version=version+1,updated_at=? "
                "WHERE id=? AND status NOT IN ('completed','cancelled','failed')",
                (reason, bool(unresolved), timestamp(k.clock.now()), activity_id),
            )
            audit(
                tx, "chat.refresh_held", activity_id, {"reason": reason}, timestamp(k.clock.now())
            )
        return {"status": "blocked" if unresolved else "paused", "reason": reason}

    def _complete(
        self, activity: dict, state: dict, root: str, settings: ExecutionSettings, text: str
    ) -> dict:
        k, activity_id = self.kernel, activity["id"]
        decision = k.scheduler.decision(activity_id)
        if activity["kind"] == "outreach":
            if not decision or decision["kind"] != "outreach":
                return self._stop(activity_id, state, "主动联系需要明确的发送、暂缓或放弃决定")
        final_key = f"{activity_id}:final"
        if state.get("context_refreshes"):
            final_key += f":refresh:{state['context_refreshes']}"
        self._step(activity_id, root, final_key, settings)
        if activity["kind"] == k.consolidation.kind:
            try:
                return k.consolidation.complete(activity, state, text)
            except (ValueError, Conflict) as exc:
                return self._stop(activity_id, state, "记忆整理未通过校验：" + str(exc))
        audience = activity["conversation_id"]
        attachments = (
            k.assets.reply_attachments(activity_id, audience)
            if audience and (not decision or text.strip())
            else []
        )
        if audience and (text.strip() or attachments):
            action_key = f"agent:{final_key}"
            sched_cfg = k.scheduler.settings()
            chunks = [text]
            if activity["kind"] == "chat" and sched_cfg.reply_split_enabled and text.strip():
                from mkbot.channels.splitter import split_reply

                chunks = split_reply(
                    text,
                    max_bubbles=sched_cfg.reply_split_max_bubbles,
                    min_chars=sched_cfg.reply_split_min_chars,
                ) or [text]
            delivery_ids = []
            for idx, chunk in enumerate(chunks):
                part_key = action_key if idx == 0 else f"{action_key}:part:{idx}"
                if idx == 0:
                    payload = k.outreach.payload(activity_id, chunk) or k.plans.delivery_payload(
                        activity_id, chunk
                    )
                    if attachments:
                        payload["attachments"] = attachments
                else:
                    payload = {"text": chunk}
                queued = k.outbox.enqueue(
                    part_key,
                    audience,
                    payload,
                    activity_id=activity_id,
                )
                delivery_ids.append(queued["id"])
            state["result"] = {
                "text": text,
                "delivery_id": delivery_ids[0],
                **({"delivery_ids": delivery_ids} if len(delivery_ids) > 1 else {}),
            }
        else:
            state["result"] = {"text": text, "delivery_id": None}
        # 旧草稿要么属于仍在运行的活动，要么属于有完整结果的已完成活动。
        with k.db.transaction() as tx:
            self._save_in(tx, activity_id, state)
            self._pause_clock_in(tx, root)
            k.activities.transition_in(tx, activity_id, "completed", final_step=final_key)
        if not activity["conversation_id"]:
            k.memory.commit_uses(activity_id)
        k.scheduler.finish(activity_id)
        k.relationships.commit(activity_id)
        k.affect.commit(activity_id)
        return {"status": "completed", "result": state["result"]}

    async def _run(self, activity_id: str) -> dict:
        k = self.kernel
        activity = k.activities.get(activity_id)
        if activity["kind"] == "memory_index":
            with k.db.read() as tx:
                k.activities.check_manual_control_in(tx, activity_id)
        stale = None
        try:
            k.assert_context(activity_id)
        except StaleActivityContext as exc:
            if exc.owner_id != activity_id:
                raise AdmissionDenied("请先恢复创建该活动的原活动，再继续此活动") from None
            stale = exc
        if activity["status"] == "completed":
            if isinstance(stale, StaleMemoryContext):
                return {"status": "completed", "result": None, "reason": str(stale)}
            return {
                "status": "completed",
                "result": activity["checkpoint"].get("agent", {}).get("result"),
            }
        if k.db.rows(
            "SELECT 1 FROM work WHERE activity_id=? AND status IN ('running','unknown') LIMIT 1",
            (activity_id,),
        ):
            waiting = k.remote_jobs.wait_for(activity_id)
            if waiting:
                return waiting
            raise AdmissionDenied("请先完成或核对原活动的工作，再继续这一轮")
        if activity["status"] != "running":
            activity = k.activities.claim(activity_id)
        k.config.bind_activity(activity_id)
        root, settings = self._guard(activity_id)
        await k.channels.prepare(activity)
        state = activity["checkpoint"].get("agent")
        if not stale and state and state.get("messages") and not state.get("scope_provenance"):
            with k.db.transaction() as tx:
                k.memory.select_activity_scope_in(tx, activity_id, activity_id)
            state["scope_provenance"] = 1
            self._save(activity_id, state, allow_stale=True)
        force_runtime_refresh = bool(state and state.get("messages"))
        if not state or (not state.get("messages") and not state.get("refresh_pending")):
            state = {
                "messages": [],
                "decision": 0,
                "pending": None,
                "tool_index": 0,
                "result": None,
            } | (state or {})
            try:
                if stale:
                    state = self._begin_refresh(activity_id, state)
                else:
                    await k.context.prepare_recall(activity)
                    state["messages"] = [
                        m.model_dump(mode="json") for m in self._initial_context(activity)
                    ]
                    state["scope_provenance"] = 1
                    self._save(activity_id, state)
            except StaleActivityContext as exc:
                if exc.owner_id != activity_id:
                    return self._stop(activity_id, state, "请先恢复创建该活动的原活动")
                try:
                    state = self._begin_refresh(activity_id, state)
                except AdmissionDenied as blocked:
                    if isinstance(blocked, BudgetExceeded):
                        k.root_budgets.record_block(activity_id, blocked)
                    return self._stop(activity_id, state, str(blocked))
            except ObsoleteChatRequest:
                raise
            except AdmissionDenied as exc:
                if isinstance(exc, BudgetExceeded):
                    k.root_budgets.record_block(activity_id, exc)
                return self._stop(activity_id, state, str(exc))
            except ContextInvalidated as exc:
                k.memory.invalidate_context(activity_id, str(exc))
                self._pause_clock(activity_id)
                k.activities.transition(activity_id, "paused")
                return {"status": "paused", "reason": str(exc)}
        if "stopped_reason" in state:
            with k.db.transaction() as tx:
                reason = state.pop("stopped_reason")
                if (
                    reason == plan_reading.REPEAT_REASON
                    and activity["kind"] == "plan_step"
                    and not stale
                ):
                    plan_reading.annotate_resume_in(k, tx, activity_id, state)
                self._save_in(tx, activity_id, state, allow_stale=True)
        while True:
            try:
                if state.get("refresh_pending"):
                    await k.context.prepare_recall(k.activities.get(activity_id))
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
                    try:
                        decided = await self._decide(
                            activity,
                            state,
                            key,
                            settings,
                            force_runtime_refresh=force_runtime_refresh,
                        )
                        force_runtime_refresh = False
                    except AudioDecodeError as exc:
                        if activity["kind"] != "chat":
                            raise NotFound(str(exc)) from None
                        updates = chat_media.without_undecodable_audio(state["messages"], exc)
                        if k.db.rows(
                            "SELECT 1 FROM model_calls WHERE activity_id=? AND request_key=?",
                            (activity_id, key),
                        ):
                            state["decision"] += 1
                        self._save_media_updates(activity_id, state, updates)
                        continue
                    if not decided:
                        continue
                reply = ModelReply.model_validate(state["pending"])
                if activity["kind"] == k.consolidation.kind and reply.tool_calls:
                    return self._stop(
                        activity_id, state, "记忆整理不执行工具，请返回约定的 JSON 结果"
                    )
                if not reply.tool_calls:
                    return self._complete(activity, state, root, settings, reply.text)
                offer = state.get("plugin_offer")
                if state["tool_index"] == 0 or not offer or offer.get("legacy"):
                    expected = Message(
                        role="assistant",
                        content=reply.text,
                        tool_calls=reply.tool_calls,
                        reasoning_content=reply.reasoning_content,
                    ).model_dump(mode="json")
                    if not offer or offer.get("legacy"):
                        recovered = k.context.recover_review_offer(activity, state, reply, expected)
                        if recovered:
                            state["plugin_offer"] = {"decision": state["decision"], **recovered}
                            self._save(activity_id, state)
                    # 每轮 assistant tool_calls 仅写一次；重启可由末条角色辨认。
                    if state["tool_index"] == 0 and state["messages"][-1] != expected:
                        state["messages"].append(expected)
                        self._save(activity_id, state)
                for index in range(state["tool_index"], len(reply.tool_calls)):
                    call = reply.tool_calls[index]
                    key = f"{activity_id}:tool:{state['decision']}:{index}"
                    self._step(activity_id, root, key, settings)
                    stop = None
                    try:
                        result = await k.plugins.execute(activity_id, key, call)
                    except (BudgetExceeded, NoProgress) as exc:
                        failed = k.db.rows(
                            "SELECT result FROM tool_calls WHERE activity_id=? "
                            "AND invocation_key=? AND status='failed'",
                            (activity_id, key),
                        )
                        if not failed:
                            raise
                        result = ToolResult.model_validate_json(failed[0]["result"])
                        stop = exc
                    except NotFound:
                        result = ToolResult(ok=False, error="此能力不存在，请从工具列表选择")
                    content = result.model_dump(mode="json")
                    if result.ok and call.name in k.plugins.directory_tools.values():
                        content = {"ok": True, "data": {"message": "目录已更新，见当前可用能力。"}}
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
                    if stop:
                        raise stop
                    if k.scheduler.decision(activity_id):
                        self._save(activity_id, state)
                        break
                    observed = {
                        "name": call.name,
                        "args": call.arguments,
                        "result": result.model_dump(mode="json"),
                    }
                    if call.name in k.plugins.directory_tools.values():
                        # 子活动必须重新选用目录中的方法。
                        observed["method_activity"] = activity_id
                    signature = hashlib.sha256(encode(observed).encode()).hexdigest()
                    reading = result.ok and (
                        call.name == "reader__read"
                        or call.name == "reader__list"
                        and result.data.get("items")
                    )
                    stopped = self._save_tool_progress(
                        activity_id,
                        state,
                        root,
                        signature,
                        settings.max_no_progress,
                        reading_key=key if reading else None,
                    )
                    if stopped:
                        return stopped
                state["pending"] = None
                state["decision"] += 1
                self._save(activity_id, state)
            except JobPending as exc:
                return {"status": "waiting", "remote_job": str(exc), "reason": "等待远端作业回执"}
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
                    state = self._begin_refresh(activity_id, state)
                except (BudgetExceeded, AdmissionDenied) as blocked:
                    if isinstance(blocked, BudgetExceeded):
                        k.root_budgets.record_block(activity_id, blocked)
                    return self._stop(activity_id, state, str(blocked))
            except ObsoleteChatRequest:
                raise
            except ContextInvalidated as exc:
                k.memory.invalidate_context(activity_id, str(exc))
                if not k.db.rows(
                    "SELECT 1 FROM work WHERE activity_id=? AND status IN ('running','unknown')",
                    (activity_id,),
                ):
                    k.activities.transition(activity_id, "paused")
                return {"status": "paused", "reason": str(exc)}
            except ModelUnavailable as exc:
                wait = "routes" if exc.wait_for_routes and activity["kind"] == "chat" else None
                return self._stop(
                    activity_id, state, str(exc), retry_at=exc.retry_at, model_wait=wait
                )
            except (
                BudgetExceeded,
                AdmissionDenied,
                ToolOutcomeUnknown,
                NotFound,
                ModelInputTooLarge,
            ) as exc:
                if isinstance(exc, BudgetExceeded):
                    k.root_budgets.record_block(activity_id, exc)
                    if (
                        activity["kind"] == "chat"
                        and exc.limit is not None
                        and exc.limit > 0
                        and (exc.scope or "").startswith("day:")
                        and exc.metric == "micro_usd"
                    ):
                        return self._stop(activity_id, state, str(exc), model_wait="daily")
                stop_kind = (
                    "execution_limit"
                    if isinstance(exc, BudgetExceeded) and exc.metric in ("steps", "seconds")
                    else "no_progress"
                    if isinstance(exc, NoProgress)
                    else None
                )
                return self._stop(
                    activity_id,
                    state,
                    str(exc),
                    hold_job=isinstance(exc, (BudgetExceeded, NoProgress)),
                    stop_kind=stop_kind,
                )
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
