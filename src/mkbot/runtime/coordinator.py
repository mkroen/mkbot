"""每个角色只有一个调度所有者；等待事件和持久期限，不轮询模型。"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from mkbot.domain.errors import (
    AdmissionDenied,
    Conflict,
    ContextInvalidated,
    NotFound,
    ObsoleteChatRequest,
    StaleActivityContext,
)
from mkbot.domain.models import ActivityRequest, ReviewDecision, SleepRequest
from mkbot.models.contracts import task_role
from mkbot.runtime import plan_reading
from mkbot.runtime.chat_admission import ChatAdmission
from mkbot.runtime.chat_attention import (
    continuing_work,
    finishing_deadline,
    handoff_for_chat,
    pending_conversations,
    rank_conversation,
)
from mkbot.runtime.chat_batches import ADDRESSED, external_batch, internal_batch, next_chat
from mkbot.runtime.chat_recovery import ChatRecovery
from mkbot.runtime.chat_revisit import capture_in as capture_group_revisit
from mkbot.runtime.clock import timestamp
from mkbot.runtime.lifecycle import audit
from mkbot.runtime.planning import PlanOutcome
from mkbot.runtime.scheduling import ChatChoice, IdleWait, SchedulerSettings
from mkbot.storage.database import encode

if TYPE_CHECKING:
    from mkbot.runtime.kernel import Kernel


class Coordinator:
    def __init__(self, kernel: Kernel) -> None:
        self.k = kernel
        self.db, self.clock = kernel.db, kernel.clock
        self.replies = ChatRecovery(kernel)
        self.chat_admission = ChatAdmission(kernel)
        self.busy = False
        now = timestamp(self.clock.now())
        with self.db.transaction() as tx:
            tx.execute(
                "INSERT OR IGNORE INTO "
                "scheduler_state(id,next_idle_at,idle_day,updated_at) "
                "VALUES('main',?,?,?)",
                (
                    timestamp(
                        self.clock.now() + timedelta(seconds=self.settings().idle_interval_seconds)
                    ),
                    self.clock.now().date().isoformat(),
                    now,
                ),
            )
            # 已落库的步骤可以继续；未确认的远端请求留给核对，不重发。
            tx.execute(
                "UPDATE scheduler_jobs SET status=CASE WHEN EXISTS "
                "(SELECT 1 FROM work w WHERE w.activity_id=scheduler_jobs.activity_id "
                "AND w.status='unknown') THEN 'held' ELSE 'ready' END,updated_at=? "
                "WHERE status='running'",
                (now,),
            )

    def settings(self) -> SchedulerSettings:
        return SchedulerSettings.model_validate(self.k.config.get("scheduler")["content"])

    def state(self) -> dict:
        row = self.db.rows("SELECT * FROM scheduler_state WHERE id='main'")[0]
        admission = self.chat_admission.snapshot()
        return row | {
            "busy": self.busy,
            "idle_started_today": row["idle_started"]
            if row["idle_day"] == self.clock.now().date().isoformat()
            else 0,
            "settings": self.settings().model_dump(),
            "jobs": self.jobs(),
            "next_at": self.next_at(admission),
            "model_availability": self.chat_admission.public(admission),
            "memory_index": self.k.memory_index.status(),
        }

    def jobs(self) -> list[dict]:
        rows = self.db.rows(
            "SELECT j.*,a.goal,a.conversation_id,a.status AS activity_status,a.due_at,"
            "w.kind AS model_wait,b.models_revision,(SELECT max(revision) FROM config_revisions "
            "WHERE name='models') "
            "AS current_models_revision,(SELECT json_set(data,'$.at',occurred_at) FROM audit "
            "WHERE entity_id=j.activity_id AND event_type='scheduler.attention_shift' "
            "ORDER BY seq DESC LIMIT 1) AS last_attention_shift "
            "FROM scheduler_jobs j JOIN activities a ON a.id=j.activity_id "
            "LEFT JOIN activity_config_versions b ON b.activity_id=j.activity_id "
            "LEFT JOIN scheduler_model_waits w ON w.activity_id=j.activity_id "
            "ORDER BY j.created_at DESC,j.rowid DESC LIMIT 100"
        )
        for row in rows:
            if row["last_attention_shift"]:
                row["last_attention_shift"] = json.loads(row["last_attention_shift"])
        return rows

    def _reason(self, text: str) -> None:
        with self.db.transaction() as tx:
            tx.execute(
                "UPDATE scheduler_state SET last_reason=?,updated_at=? "
                "WHERE id='main' AND last_reason!=?",
                (text, timestamp(self.clock.now()), text),
            )

    def assert_context(self, activity_id: str) -> None:
        rows = self.db.rows(
            "SELECT j.*,a.trigger_event_ids,json_extract(a.checkpoint,'$.agent.recheck_request') "
            "AS recheck FROM scheduler_jobs j JOIN activities a ON a.id=j.activity_id "
            "WHERE j.activity_id=?",
            (activity_id,),
        )
        if not rows or rows[0]["lane"] != "chat":
            return
        job = rows[0]
        if job["recheck"] and (
            job["status"] != "done"
            or self.db.rows(
                "SELECT 1 FROM deliveries WHERE activity_id=? AND status='pending'", (activity_id,)
            )
        ):
            with self.db.read() as tx:
                self.replies.assert_request_in(tx, activity_id)
        if job["status"] == "done":
            return
        stale = self.db.rows(
            "SELECT 1 FROM json_each(?) e LEFT JOIN inbox_leases l ON l.event_id=e.value "
            "LEFT JOIN inbox i ON i.event_id=e.value WHERE l.activity_id IS NOT ? "
            "OR i.status NOT IN ('pending','deferred') LIMIT 1",
            (job["trigger_event_ids"], activity_id),
        )
        if stale:
            raise ObsoleteChatRequest("本批留言已由其他入口处置，需要重新检查上下文")

    def decision(self, activity_id: str) -> dict | None:
        rows = self.db.rows(
            "SELECT kind,payload FROM activity_decisions WHERE activity_id=? AND status='pending'",
            (activity_id,),
        )
        return {"kind": rows[0]["kind"], "data": json.loads(rows[0]["payload"])} if rows else None

    def _store_rest(self, activity_id, kind, request, invocation_key):
        self.k.assert_context(activity_id)
        payload = request.model_dump(mode="json", exclude_none=True)
        with self.db.transaction() as tx:
            self._store_decision_in(tx, activity_id, kind, payload)
            if "read_later" in payload:
                self.k.reading_list.choose_in(
                    tx, activity_id, invocation_key, kind, payload["read_later"]
                )
        return {"accepted": True, "end_activity": True}

    def _store_decision_in(self, tx, activity_id: str, kind: str, payload: dict) -> None:
        self.k.lifecycle.check_admission(tx, activity_id)
        existing = tx.execute(
            "SELECT * FROM activity_decisions WHERE activity_id=?", (activity_id,)
        ).fetchone()
        if existing and existing["status"] == "invalidated":
            tx.execute("DELETE FROM reading_list_choices WHERE activity_id=?", (activity_id,))
            tx.execute(
                "UPDATE activity_decisions SET kind=?,payload=?,status='pending',created_at=? "
                "WHERE activity_id=?",
                (kind, encode(payload), timestamp(self.clock.now()), activity_id),
            )
        elif existing:
            if existing["kind"] != kind or existing["payload"] != encode(payload):
                raise Conflict("本轮已经选择终止决定，不能再改写为另一种行动")
        else:
            tx.execute(
                "INSERT INTO activity_decisions(activity_id,kind,payload,created_at) "
                "VALUES(?,?,?,?)",
                (activity_id, kind, encode(payload), timestamp(self.clock.now())),
            )

    def choose_chat(self, activity_id: str, choice: ChatChoice) -> dict:
        with self.db.transaction() as tx:
            self.k.assert_context_in(tx, activity_id)
            counts = dict(
                tx.execute(
                    "SELECT i.event_id,i.review_count FROM inbox i JOIN inbox_leases l "
                    "ON i.event_id=l.event_id JOIN scheduler_jobs j ON j.activity_id=l.activity_id "
                    "WHERE l.activity_id=? AND j.lane='chat'",
                    (activity_id,),
                )
            )
            if not counts:
                raise Conflict("此工具只能处置调度器分配给当前活动的留言")
            reviews = choice.reviews(list(counts))
            settings = self.settings()
            earliest = self.clock.now() + timedelta(seconds=settings.minimum_defer_seconds)
            for review in reviews:
                if review.decision == "defer":
                    if review.revisit_at < earliest:
                        raise ValueError("再次评估时间过近，请留出配置要求的等待间隔")
                    if any(counts[key] >= settings.max_deferrals for key in review.event_ids):
                        raise Conflict("所选留言已达暂缓次数上限，请明确选择是否回复")
            payload = choice.model_dump(
                mode="json", exclude=set() if choice.overrides else {"overrides"}
            )
            self._store_decision_in(tx, activity_id, "chat", payload)
        return {"accepted": True, "end_activity": True}

    def choose_wait(self, activity_id: str, wait: IdleWait, *, invocation_key=None) -> dict:
        self._internal_activity(activity_id)
        if wait.until < self.clock.now() + timedelta(seconds=self.settings().idle_interval_seconds):
            raise ValueError("等待时间必须达到空闲活动的最小间隔")
        return self._store_rest(activity_id, "wait", wait, invocation_key)

    def choose_sleep(self, activity_id: str, request: SleepRequest, *, invocation_key=None) -> dict:
        self._internal_activity(activity_id)
        now = self.clock.now()
        if request.earliest_wake_at <= now:
            raise ValueError("唤醒时间必须在未来")
        if self.k.lifecycle.state()["phase"] != "awake":
            raise Conflict("只有清醒时可以决定休息")
        body_view = self.k.body.inspect()
        body_state = body_view["state"]
        now_iso = timestamp(now)
        keep_awake = body_state.get("keep_awake_until")
        if keep_awake and keep_awake > now_iso:
            raise Conflict("当前处于人工保持清醒时段，暂不入睡，可改为等待或继续其他活动")
        body_cfg = self.k.body.settings()
        if body_cfg.circadian_enabled:
            from mkbot.character.rhythm import windows

            near_bedtime = any(
                w["start"] - timedelta(minutes=30) <= now < w["earliest"]
                for w in windows(now, body_cfg)
            )
            min_awake = body_state.get("minimum_awake_until")
            if not near_bedtime and min_awake and min_awake > now_iso:
                raise Conflict("刚醒不久（还在最短清醒时段内），暂不入睡，可继续活动或自然结束本轮")
            energy = float(body_state.get("energy", 100.0))
            short_nap = request.earliest_wake_at - now <= timedelta(
                minutes=body_cfg.nap_minutes + 30
            )
            if (
                not near_bedtime
                and energy > body_cfg.idle_energy_threshold
                and not (short_nap and energy <= 50.0)
            ):
                raise Conflict(
                    f"当前精力还很充足（{energy:.0f}），离设定就寝时间（{body_cfg.sleep_time}）"
                    "还早，先不用提前睡大觉，可以继续自由活动或自然结束本轮"
                )
        return self._store_rest(activity_id, "sleep", request, invocation_key)

    def _internal_activity(self, activity_id: str) -> None:
        if self.k.activities.get(activity_id)["conversation_id"]:
            raise Conflict("作息由角色自己的活动决定，不能在他人的聊天里改写")

    def _candidates(
        self,
        *,
        runnable_only: bool = False,
        admission=None,
        for_timer=False,
        rank=True,
        working_activity=None,
    ) -> list[dict]:
        """仅用元数据排序；不同人的私聊原文不会进入统一调度 Prompt。"""
        settings, now = self.settings(), self.clock.now()
        intake = timestamp(now)
        if runnable_only:
            admission = admission or self.chat_admission.snapshot()
            intake = admission["intake_at"]
            if intake is None or (not for_timer and intake > timestamp(now)):
                return []
        rows = pending_conversations(
            self.db,
            timestamp(now),
            not runnable_only or (settings.enabled and settings.chat_enabled),
        )
        if runnable_only:
            rows = [row for row in rows if row["conversation_id"] not in admission["conversations"]]
        if not rank:
            return rows
        relationships = {}
        deadline = (
            finishing_deadline(self.db, working_activity, now, settings.ordinary_interrupt_seconds)
            if rows
            else None
        )
        for row in rows:
            oldest, newest = (
                datetime.fromisoformat(row["oldest"]),
                datetime.fromisoformat(row["newest"]),
            )
            ready = min(
                newest + timedelta(seconds=settings.debounce_seconds),
                oldest + timedelta(seconds=settings.max_batch_wait_seconds),
            )
            if row["deferred"]:
                ready = min(ready, now)
            previous = self.db.rows(
                "SELECT max(j.created_at) AS latest FROM scheduler_jobs j JOIN "
                "activities a "
                "ON a.id=j.activity_id WHERE j.lane='chat' AND a.conversation_id=?",
                (row["conversation_id"],),
            )[0]["latest"]
            if row["internal"]:
                ready = newest
            elif previous:
                ready = max(
                    ready,
                    datetime.fromisoformat(previous)
                    + timedelta(seconds=settings.conversation_cooldown_seconds),
                )
            row["ready_at"] = max(timestamp(ready), intake) if runnable_only else timestamp(ready)
            rank_conversation(
                self.k, row, now, settings.ordinary_interrupt_seconds, relationships, deadline
            )
        return sorted(rows, key=lambda row: (-row["score"], row["oldest"], row["conversation_id"]))

    def _claim_batch(
        self, conversation_id: str, *, prefer_addressed: bool = True, ordinary_seq=None
    ) -> str:
        now = timestamp(self.clock.now())
        with self.db.transaction() as tx:
            self.k.lifecycle.check_admission(tx)
            internal = tx.execute(
                "SELECT 1 FROM chat_conversations WHERE id=?", (conversation_id,)
            ).fetchone()
            cutoff = tx.execute(
                "SELECT wake_cutoff FROM scheduler_state WHERE id='main'"
            ).fetchone()[0]
            limit = self.settings().max_batch_events
            parent, followups = None, []
            anchor = None
            if internal:
                ids, parent = internal_batch(
                    tx, conversation_id, now, cutoff, limit, prefer_addressed
                )
            else:
                if ordinary_seq is not None:
                    trigger = tx.execute(
                        "SELECT id FROM events WHERE rowid=? AND conversation_id=?",
                        (ordinary_seq, conversation_id),
                    ).fetchone()
                    anchor = trigger[0] if trigger else None
                ids, followups = external_batch(
                    tx, conversation_id, now, cutoff, limit, prefer_addressed, anchor
                )
            if not ids:
                raise Conflict("当前会话已没有可接取的留言")
            # 撤回后重新审阅的留言沿用已花费的额度，新来信仍有自己的预算。
            roots = dict(
                tx.execute(
                    "SELECT event_id,recovery_root_id FROM inbox WHERE event_id IN "
                    "(SELECT value FROM json_each(?)) AND recovery_root_id IS NOT NULL",
                    (encode(ids),),
                )
            )
            budget_root = roots.get(anchor if anchor in ids else ids[0])
            if roots:
                ids = [event_id for event_id in ids if roots.get(event_id) == budget_root]
            revisit = (
                None if internal else capture_group_revisit(tx, conversation_id, ids, cutoff, now)
            )
            activity_id = self.k.activities.create_in(
                tx,
                ActivityRequest(
                    kind="chat",
                    origin="user",
                    parent_id=parent,
                    conversation_id=conversation_id,
                    trigger_event_ids=ids,
                    goal=(
                        "处理本次内部聊天请求，结合已送达的历史回复、人物资料和附件保持连续对话。"
                        "图片只依据本轮实际提供的图像判断；非图像附件按可读取内容和元信息区分。"
                        "需要回复时完成请求并回复，也可使用 life__review 保存明确决定。"
                        + (
                            "合并审阅醒来前本会话的留言，考虑后续更正和取消。"
                            if len(ids) > 1
                            else ""
                        )
                    )
                    if internal
                    else (
                        "查看本次分配的留言，结合当前会话、人物记忆与关系边界、时效与后续取消情况，"
                        "选择回复、不回复、暂缓或过期。无需逐句回应；用 life__review 保存明确决定。"
                        + (
                            "这次到期复看原请求。核对本群的新消息及已送达的回复。"
                            "若已有答复解决了原请求，可结案并说明依据。"
                            if revisit and revisit["sources"]
                            else ""
                        )
                        + (
                            "此前复查群里另一条请求时已经读到本批来信，并向本群送达了回复。"
                            "对照已送达的原文，已经答过的内容无需重复，有新问题再答。"
                            if revisit and revisit["receipts"]
                            else ""
                        )
                        + (
                            "标为 read_only_followup 的是领取时最近的补充，最多四条，"
                            "用于判断原请求是否仍有效，审阅决定只覆盖 assigned 留言。"
                            if followups
                            else ""
                        )
                    ),
                ),
                budget_root=budget_root,
            )
            if revisit:
                tx.execute(
                    "UPDATE activities SET checkpoint="
                    "json_set(checkpoint,'$.group_revisit',json(?)) WHERE id=?",
                    (encode(revisit), activity_id),
                )
            tx.executemany(
                "INSERT INTO inbox_leases VALUES(?,?)", [(key, activity_id) for key in ids]
            )
            tx.executemany(
                "INSERT INTO chat_batch_followups(activity_id,event_id) VALUES(?,?)",
                [(activity_id, key) for key in followups],
            )
            tx.execute(
                "INSERT INTO scheduler_jobs VALUES(?,'chat','ready',?,?,?)",
                (activity_id, "收到新的会话留言", now, now),
            )
            audit(
                tx,
                "scheduler.batch_claimed",
                activity_id,
                {"count": len(ids), "read_only_followups": len(followups)},
                now,
            )
        return activity_id

    def _expire_and_wake(self) -> None:
        now = timestamp(self.clock.now())
        cutoff = timestamp(
            self.clock.now() - timedelta(hours=self.settings().max_message_age_hours)
        )
        with self.db.transaction() as tx:
            expired = tx.execute(
                "UPDATE inbox SET status='reviewed',decision='expired',reason='超过收件保留时效',"
                "reviewed_at=? WHERE status IN ('pending','deferred') AND event_id IN "
                "(SELECT e.id FROM events e LEFT JOIN inbox_leases l ON l.event_id=e.id "
                "WHERE e.received_at<? AND (l.event_id IS NULL OR EXISTS (SELECT 1 FROM "
                "scheduler_model_waits w JOIN scheduler_jobs j ON j.activity_id=w.activity_id "
                "WHERE w.activity_id=l.activity_id AND j.status='waiting')) AND (? OR EXISTS "
                "(SELECT 1 FROM chat_conversations c WHERE c.id=e.conversation_id)))",
                (now, cutoff, self.settings().enabled and self.settings().chat_enabled),
            ).rowcount
            if expired:
                expired_ids = [
                    r[0]
                    for r in tx.execute(
                        "SELECT event_id FROM inbox WHERE decision='expired' AND reviewed_at=?",
                        (now,),
                    )
                ]
                self.k.channels.on_events_finalized_in(tx, expired_ids)
                audit(tx, "scheduler.messages_expired", "main", {"count": expired}, now)
                # 延迟的提示可能含有已过期的批次成员。保留账本，恢复后先核对原请求。
                tx.execute(
                    "UPDATE scheduler_jobs SET status='held',reason='原批次中有来信已过期',"
                    "updated_at=? WHERE status='waiting' AND activity_id IN (SELECT l.activity_id "
                    "FROM inbox_leases l JOIN scheduler_model_waits w "
                    "ON w.activity_id=l.activity_id "
                    "JOIN inbox i ON i.event_id=l.event_id WHERE i.status='reviewed' "
                    "AND i.decision='expired')",
                    (now,),
                )
            phase = tx.execute("SELECT phase FROM characters WHERE id='main'").fetchone()[0]
            state = tx.execute("SELECT wake_cutoff FROM scheduler_state WHERE id='main'").fetchone()
            if phase == "waking" and state[0] is None:
                last = tx.execute("SELECT coalesce(max(rowid),0) FROM events").fetchone()[0]
                tx.execute("UPDATE scheduler_state SET wake_cutoff=? WHERE id='main'", (last,))
            elif phase != "waking" and state[0] is not None:
                tx.execute("UPDATE scheduler_state SET wake_cutoff=NULL WHERE id='main'")
        self._finish_waking()

    def _finish_waking(self) -> None:
        if self.k.lifecycle.state()["phase"] != "waking":
            return
        cutoff = self.db.rows("SELECT wake_cutoff FROM scheduler_state WHERE id='main'")[0][
            "wake_cutoff"
        ]
        if cutoff is None:
            return
        pending = self.db.rows(
            "SELECT 1 FROM events e JOIN inbox i ON i.event_id=e.id "
            "LEFT JOIN inbox_leases l ON l.event_id=e.id "
            "LEFT JOIN scheduler_jobs j ON j.activity_id=l.activity_id WHERE e.rowid<=? "
            "AND (i.status='pending' OR (i.status='deferred' AND i.revisit_at<=?)) "
            "AND (j.status IS NULL OR j.status NOT IN ('held','done')) "
            "AND (? OR EXISTS (SELECT 1 FROM chat_conversations c "
            "WHERE c.id=e.conversation_id)) LIMIT 1",
            (
                cutoff,
                timestamp(self.clock.now()),
                self.settings().enabled and self.settings().chat_enabled,
            ),
        )
        if not pending:
            self.k.lifecycle.finish_waking()
            with self.db.transaction() as tx:
                tx.execute("UPDATE scheduler_state SET wake_cutoff=NULL WHERE id='main'")

    def finish(self, activity_id: str) -> None:
        """终止决定在活动完成后落地；崩溃后可按同一活动幂等补齐。"""
        now = timestamp(self.clock.now())
        with self.db.transaction() as tx:
            activity = self.k.activities.get(activity_id)
            if activity["status"] != "completed":
                return
            decision = self.decision(activity_id)
            jobs = self.db.rows("SELECT * FROM scheduler_jobs WHERE activity_id=?", (activity_id,))
            if (not jobs and not decision) or (jobs and jobs[0]["status"] == "done"):
                return
            try:
                # 完成检查点可能来自上次启动。只有依据仍有效才能提交计划、收件及作息决定。
                self.k.memory._assert_context(tx, activity_id, activity_versions=False)
                self.assert_context(activity_id)
            except ContextInvalidated as exc:
                reason = str(exc)
                if isinstance(exc, (StaleActivityContext, ObsoleteChatRequest)):
                    self.replies.withdraw_in(tx, activity_id, reason)
                else:
                    self.k.memory._invalidate_activities(tx, {activity_id}, reason)
                if self.k.activities.get(activity_id)["status"] != "completed":
                    return
                self.k.plans.finish_in(tx, activity_id, None)
                self.replies.close_leases_in(tx, activity_id, "no_reply", reason)
                tx.execute(
                    "UPDATE activity_decisions SET status='invalidated',payload='{}' "
                    "WHERE activity_id=? AND status='pending'",
                    (activity_id,),
                )
                tx.execute(
                    "UPDATE scheduler_jobs SET status='done',reason=?,updated_at=? "
                    "WHERE activity_id=?",
                    (reason, now, activity_id),
                )
                audit(tx, "scheduler.decision_obsolete", activity_id, {"reason": reason}, now)
                return
            plan_valid = self.k.plans.finish_in(
                tx,
                activity_id,
                PlanOutcome.model_validate(decision["data"])
                if decision and decision["kind"] == "plan"
                else self.k.plans.changes.run_outcome(activity_id, decision["data"]["change_id"])
                if decision and decision["kind"] == "plan_change"
                else None,
            )
            self.k.outreach.finish_in(tx, activity_id)
            self.k.curiosity.finish_in(tx, activity_id)
            if jobs and jobs[0]["lane"] == "chat":
                ids = [
                    row[0]
                    for row in tx.execute(
                        "SELECT event_id FROM inbox_leases WHERE activity_id=?", (activity_id,)
                    )
                ]
                if ids:
                    result = activity["checkpoint"].get("agent", {}).get("result") or {}
                    if decision and decision["kind"] == "chat":
                        choice = ChatChoice.model_validate(decision["data"])
                        reviews = choice.reviews(ids)
                    else:
                        replied = bool(result.get("delivery_id"))
                        reviews = [
                            ReviewDecision(
                                event_ids=ids,
                                decision="reply" if replied else "no_reply",
                                reason="主会话给出最终回复" if replied else "主会话选择不回复",
                            )
                        ]
                    for review in reviews:
                        self.k.inbox.resolve_in(
                            tx,
                            review,
                            activity_id=activity_id,
                            delivery_id=result.get("delivery_id"),
                        )
                    tx.execute("DELETE FROM inbox_leases WHERE activity_id=?", (activity_id,))
            if decision and decision["kind"] == "wait":
                until = IdleWait.model_validate(decision["data"]).until
                tx.execute(
                    "UPDATE scheduler_state SET next_idle_at=max(next_idle_at,?) WHERE id='main'",
                    (timestamp(until),),
                )
            elif not decision or decision["kind"] != "sleep":
                tx.execute(
                    "UPDATE scheduler_state SET next_idle_at=max(next_idle_at,?) WHERE id='main'",
                    (
                        timestamp(
                            self.clock.now()
                            + timedelta(seconds=self.settings().idle_interval_seconds)
                        ),
                    ),
                )
            decision_status = "invalidated" if plan_valid is False else "applied"
            if decision and decision["kind"] == "sleep":
                request = SleepRequest.model_validate(
                    {key: value for key, value in decision["data"].items() if key != "read_later"}
                )
                state = tx.execute("SELECT * FROM characters WHERE id='main'").fetchone()
                if (
                    state["phase"] == "awake"
                    and not state["paused"]
                    and request.earliest_wake_at > self.clock.now()
                ):
                    self.k.lifecycle.request_sleep_in(tx, request, decision_activity_id=activity_id)
                else:
                    decision_status = "invalidated"
                    audit(tx, "scheduler.sleep_obsolete", activity_id, {}, now)
            if decision:
                tx.execute(
                    "UPDATE activity_decisions SET status=? WHERE activity_id=?",
                    (decision_status, activity_id),
                )
                if decision_status == "applied" and decision["kind"] in ("wait", "sleep"):
                    self.k.reading_list.apply_in(tx, activity_id)
            tx.execute(
                "UPDATE scheduler_jobs SET status='done',updated_at=? WHERE activity_id=?",
                (now, activity_id),
            )
            self.k.plans.changes.reconcile_in(tx)
            self.k.plans.followup.reconcile_in(tx)
        self._finish_waking()

    def _reconcile(self) -> None:
        self.k.curiosity.reconcile()
        self.k.consolidation.reconcile()
        self.k.relationships.reconcile()
        self.k.affect.reconcile()
        self.k.plans.reconcile()
        for row in self.db.rows(
            "SELECT j.*,a.status AS activity_status,c.activity_id IS NOT NULL AS invalid "
            "FROM scheduler_jobs j JOIN activities a ON a.id=j.activity_id "
            "LEFT JOIN context_invalidations c ON c.activity_id=j.activity_id "
            "WHERE j.status!='done'"
        ):
            if row["lane"] == "chat" and row["invalid"]:
                with self.db.transaction() as tx:
                    if self.replies.finish_released_in(tx, row["activity_id"]):
                        continue
            if row["activity_status"] == "completed":
                self.finish(row["activity_id"])
            elif row["activity_status"] in ("cancelled", "failed"):
                with self.db.transaction() as tx:
                    ids = [
                        r[0]
                        for r in tx.execute(
                            "SELECT l.event_id FROM inbox_leases l JOIN inbox i "
                            "ON i.event_id=l.event_id WHERE l.activity_id=? "
                            "AND i.status IN ('pending','deferred')",
                            (row["activity_id"],),
                        )
                    ]
                    if ids:
                        self.k.inbox.resolve_in(
                            tx,
                            ReviewDecision(
                                event_ids=ids,
                                decision="no_reply",
                                reason="关联活动已取消或终止",
                            ),
                        )
                    tx.execute(
                        "DELETE FROM inbox_leases WHERE activity_id=?", (row["activity_id"],)
                    )
                    tx.execute(
                        "UPDATE scheduler_jobs SET status='done',updated_at=? WHERE activity_id=?",
                        (timestamp(self.clock.now()), row["activity_id"]),
                    )

    def _scheduled_jobs(self, admission=None, *, chat_only=False) -> list[dict]:
        settings = self.settings()
        waking = self.k.lifecycle.state()["phase"] == "waking"
        rows = self.db.rows(
            "SELECT j.*,a.due_at,a.priority,a.status AS activity_status,"
            "(SELECT min(e.rowid) FROM events e WHERE e.id "
            f"IN (SELECT value FROM json_each(a.trigger_event_ids)) AND {ADDRESSED}) "
            "AS first_addressed,EXISTS(SELECT 1 FROM chat_conversations c "
            "WHERE c.id=a.conversation_id) AS internal FROM scheduler_jobs j "
            "JOIN activities a ON a.id=j.activity_id "
            "WHERE j.status IN ('ready','yielded','waiting') "
            "AND a.status IN ('queued','paused','waiting','interrupted') AND NOT EXISTS "
            "(SELECT 1 FROM work w WHERE w.activity_id=a.id AND w.status IN "
            "('running','unknown')) "
            "AND (?=0 OR j.lane='chat') ORDER BY a.priority DESC,j.created_at,j.rowid",
            (chat_only,),
        )
        waits = (admission or self.chat_admission.snapshot())["job_due"]
        for row in rows:
            if row["activity_id"] in waits:
                row["due_at"] = waits[row["activity_id"]]
        return [
            row
            for row in rows
            if (
                row["lane"] == "chat"
                and (row["internal"] or (settings.enabled and settings.chat_enabled))
                and (row["activity_id"] not in waits or row["due_at"] is not None)
            )
            or (
                settings.enabled
                and not waking
                and (
                    (row["lane"] == "plan" and settings.run_plans)
                    or (row["lane"] == "idle" and settings.autonomous_enabled)
                    or (row["lane"] == "outreach" and self.k.outreach.allowed(row["activity_id"]))
                )
            )
            or (
                row["lane"] == "memory"
                and not waking
                and self.k.consolidation.allowed(row["activity_id"])
            )
        ]

    def _ready_jobs(self, admission=None, *, chat_only=False) -> list[dict]:
        jobs = self._scheduled_jobs(admission, chat_only=chat_only)
        now = timestamp(self.clock.now())
        return [row for row in jobs if not row["due_at"] or row["due_at"] <= now]

    def _adopt_plans(self) -> None:
        if not self.settings().run_plans or self.k.lifecycle.state()["phase"] != "awake":
            return
        self.k.plans.dispatch_due()
        now = timestamp(self.clock.now())
        with self.db.transaction() as tx:
            tx.execute(
                "INSERT OR IGNORE INTO scheduler_jobs SELECT "
                "a.id,'plan','ready','已有计划到期',?,? "
                "FROM activities a WHERE a.status='queued' AND a.kind NOT IN ('chat','outreach') "
                "AND NOT EXISTS (SELECT 1 FROM memory_index_batches b WHERE b.activity_id=a.id) "
                "AND (a.due_at IS NULL OR a.due_at<=?)",
                (now, now, now),
            )

    def _can_idle(self) -> bool:
        settings = self.settings()
        if (
            not settings.enabled
            or not settings.autonomous_enabled
            or not settings.idle_max_runs_per_day
        ):
            return False
        if self.k.lifecycle.state()["phase"] != "awake":
            return False
        return not self.db.rows(
            "SELECT 1 FROM scheduler_jobs WHERE status IN "
            "('held','waiting','ready','yielded','running') "
            "AND lane!='outreach' "
            "AND (lane!='memory' OR (status!='held' AND EXISTS "
            "(SELECT 1 FROM memory_consolidation_jobs m "
            "WHERE m.activity_id=scheduler_jobs.activity_id "
            "AND (m.manual=1 OR ?)))) "
            "UNION ALL SELECT 1 FROM work WHERE status IN ('running','unknown') "
            "UNION ALL SELECT 1 FROM activities WHERE status='running' "
            "UNION ALL SELECT 1 FROM deliveries WHERE status IN "
            "('pending','sending','unknown') LIMIT 1",
            (self.k.consolidation.settings().enabled,),
        )

    def _start_idle(self) -> str | None:
        if not self._can_idle():
            return None
        now, settings = timestamp(self.clock.now()), self.settings()
        multiplier = self.k.body.idle_multiplier()
        with self.db.transaction() as tx:
            state = tx.execute("SELECT * FROM scheduler_state WHERE id='main'").fetchone()
            day = self.clock.now().date().isoformat()
            used = state["idle_started"] if state["idle_day"] == day else 0
            if state["next_idle_at"] > now or used >= settings.idle_max_runs_per_day:
                return None
            self.k.lifecycle.check_admission(tx)
            activity_id = self.k.activities.create_in(
                tx,
                ActivityRequest(
                    kind="idle",
                    goal=(
                        "当前状态倾向休息或安静活动，请优先考虑等待、休息或轻量任务。\n"
                        if multiplier > 1
                        else ""
                    )
                    + settings.idle_goal,
                    origin="autonomous",
                ),
            )
            tx.execute(
                "INSERT INTO scheduler_jobs VALUES(?,'idle','ready','清醒时的空闲机会',?,?)",
                (activity_id, now, now),
            )
            tx.execute(
                "UPDATE scheduler_state SET "
                "idle_day=?,idle_started=?,next_idle_at=?,updated_at=? WHERE id='main'",
                (
                    day,
                    used + 1,
                    timestamp(
                        self.clock.now()
                        + timedelta(seconds=settings.idle_interval_seconds * multiplier)
                    ),
                    now,
                ),
            )
        return activity_id

    def next_at(self, admission=None) -> str | None:
        phase = self.k.lifecycle.state()
        if phase["paused"]:
            return None
        if phase["phase"] == "sleeping":
            return phase["wake_at"]
        settings = self.settings()
        body_due = self.k.body.next_at()
        change_due = self.k.plans.changes.next_at()
        commitment_due = self.k.commitments.next_at()
        outreach_due = self.k.outreach.next_at()
        if (
            not settings.enabled
            and not self.k.chat.has_work()
            and not self.k.consolidation.has_work()
        ) or phase["phase"] == "winding_down":
            dates = [date for date in (body_due, change_due, commitment_due, outreach_due) if date]
            return min(dates) if dates and phase["phase"] != "winding_down" else None
        due = [body_due] if body_due else []
        if change_due:
            due.append(change_due)
        if commitment_due:
            due.append(commitment_due)
        if outreach_due:
            due.append(outreach_due)
        admission = admission or self.chat_admission.snapshot()
        now = self.clock.now()
        jobs = self._scheduled_jobs(admission)
        resuming = continuing_work(jobs, timestamp(now))
        candidates = self._candidates(
            runnable_only=True, admission=admission, for_timer=True, working_activity=resuming
        )
        if settings.chat_enabled or self.k.chat.has_work():
            due.extend(row["ready_at"] for row in candidates)
            deferred = self.db.rows(
                "SELECT min(i.revisit_at) AS due FROM inbox i LEFT JOIN inbox_leases l "
                "ON l.event_id=i.event_id "
                "JOIN events e ON e.id=i.event_id "
                "WHERE i.status='deferred' AND l.event_id IS NULL AND i.revisit_at>? "
                "AND (? OR EXISTS(SELECT 1 FROM chat_conversations c "
                "WHERE c.id=e.conversation_id))",
                (timestamp(now), settings.enabled and settings.chat_enabled),
            )[0]["due"]
            if deferred:
                due.append(deferred)
        pending_chats = (
            candidates
            and admission["intake_at"] <= timestamp(now)
            and (not resuming or any(r["interrupt_at"] <= timestamp(now) for r in candidates))
        )
        for row in jobs:
            if row["lane"] != "chat" and pending_chats:
                continue
            due.append(row["due_at"] or timestamp(now))
        if not pending_chats and phase["phase"] == "awake":
            memory_due = self.k.consolidation.next_at()
            if memory_due:
                due.append(memory_due)
            index_due = self.k.memory_index.next_at() if settings.enabled else None
            if index_due:
                due.append(index_due)
        if (
            settings.enabled
            and settings.run_plans
            and phase["phase"] == "awake"
            and not pending_chats
        ):
            plan_due = self.k.plans.next_at()
            if plan_due:
                due.append(plan_due)
            future = self.db.rows(
                "SELECT min(coalesce(a.due_at,?)) AS due FROM activities a "
                "LEFT JOIN scheduler_jobs j ON j.activity_id=a.id "
                "WHERE a.status='queued' AND a.kind NOT IN ('chat','outreach') AND "
                "j.activity_id IS NULL AND NOT EXISTS "
                "(SELECT 1 FROM memory_index_batches b WHERE b.activity_id=a.id)",
                (timestamp(now),),
            )[0]["due"]
            if future:
                due.append(future)
        state = self.db.rows("SELECT * FROM scheduler_state WHERE id='main'")[0]
        if not candidates and self._can_idle():
            next_idle = state["next_idle_at"]
            if (
                state["idle_day"] == now.date().isoformat()
                and state["idle_started"] >= settings.idle_max_runs_per_day
            ):
                next_idle = max(
                    next_idle,
                    timestamp(
                        (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
                    ),
                )
            due.append(next_idle)
        if not due:
            return None
        selected = min(due)
        if state["next_dispatch_at"]:
            selected = max(selected, state["next_dispatch_at"])
        return selected

    def resume(self, activity_id: str, *, models_revision: int | None = None) -> dict:
        kind = self.k.activities.get(activity_id)["kind"]
        if kind == self.k.consolidation.kind:
            return self.k.consolidation.retry(activity_id, models_revision=models_revision)
        try:
            self.k.assert_context(activity_id)
        except StaleActivityContext as exc:
            if exc.owner_id != activity_id:
                raise AdmissionDenied("请先恢复创建该活动的原活动，再继续此活动") from None
        with self.db.transaction() as tx:
            self.k.activities.check_manual_control_in(tx, activity_id)
            self.resume_in(tx, activity_id)
            if models_revision is not None:
                self.k.config.adopt_routes_in(tx, activity_id, models_revision)
            elif (
                kind == "chat"
                and tx.execute(
                    "SELECT 1 FROM activity_config_versions b WHERE b.activity_id=? AND NOT EXISTS "
                    "(SELECT 1 FROM model_calls m WHERE m.activity_id=b.activity_id)",
                    (activity_id,),
                ).fetchone()
            ):
                # 空白实例的首条聊天可在补齐路由后接回。已有路由仍需显式切换。
                bound = self.k.config.for_activity(activity_id, "models")["content"]
                current = self.k.config.get("models")
                latest = current["content"]
                if not bound.get("roles", {}).get(task_role(bound, "chat")) and latest.get(
                    "roles", {}
                ).get(task_role(latest, "chat")):
                    self.k.config.adopt_routes_in(tx, activity_id, current["revision"])
        self.k.notify()
        return {"activity_id": activity_id, "status": "ready"}

    def resume_in(self, tx, activity_id: str) -> None:
        row = tx.execute(
            "SELECT * FROM scheduler_jobs WHERE activity_id=?", (activity_id,)
        ).fetchone()
        if not row:
            raise NotFound("调度活动不存在")
        resource_wait = (
            row["status"] == "waiting"
            and tx.execute(
                "SELECT 1 FROM scheduler_model_waits WHERE activity_id=?", (activity_id,)
            ).fetchone()
        )
        if row["status"] != "held" and not resource_wait:
            raise Conflict("仅需要人工处理的活动可以重新接回调度")
        activity = tx.execute("SELECT status FROM activities WHERE id=?", (activity_id,)).fetchone()
        if activity["status"] in ("completed", "cancelled", "failed"):
            raise Conflict("已结束的活动不能接回调度")
        if tx.execute(
            "SELECT 1 FROM work WHERE activity_id=? AND status IN ('running','unknown')",
            (activity_id,),
        ).fetchone():
            raise AdmissionDenied("请先核对未完成或未知的工作")
        tx.execute(
            "UPDATE activities SET status='paused',version=version+1,updated_at=? "
            "WHERE id=? AND status='running'",
            (timestamp(self.clock.now()), activity_id),
        )
        tx.execute("UPDATE activities SET pause_requested=0 WHERE id=?", (activity_id,))
        tx.execute(
            "UPDATE outreach_requests SET status='reviewing',revision=revision+1 WHERE "
            "activity_id=? "
            "AND status='held' AND delivery_id IS NULL",
            (activity_id,),
        )
        if row["reason"] == plan_reading.REPEAT_REASON:
            plan_reading.remember_in(
                tx, activity_id, plan_reading.held_checkpoint_in(tx, activity_id)
            )
        tx.execute(
            "UPDATE scheduler_jobs SET status='ready',reason='操作者请求继续',updated_at=? "
            "WHERE activity_id=?",
            (timestamp(self.clock.now()), activity_id),
        )

    def request_pause(self, activity_id: str) -> dict:
        item = self.k.activities.get(activity_id)
        if item["status"] != "running":
            return self.k.activities.transition(activity_id, "paused", operator=True)
        with self.db.transaction() as tx:
            if tx.execute(
                "SELECT 1 FROM work WHERE activity_id=? AND status='unknown'", (activity_id,)
            ).fetchone():
                raise AdmissionDenied("存在未知结果，请先在运行概览中核对")
            tx.execute("UPDATE activities SET pause_requested=1 WHERE id=?", (activity_id,))
            tx.execute(
                "UPDATE scheduler_jobs SET status='held',"
                "reason='等待安全边界暂停',updated_at=? WHERE activity_id=?",
                (timestamp(self.clock.now()), activity_id),
            )
            audit(tx, "activity.pause_requested", activity_id, {}, timestamp(self.clock.now()))
        self.k.notify()
        return {"id": activity_id, "status": "pause_requested"}

    async def step(self) -> dict:
        if self.busy or self.k.agent.busy:
            return {"status": "busy"}
        self.busy = True
        try:
            return await self._step()
        finally:
            self.busy = False

    async def _step(self) -> dict:
        self.k.outreach.tick()
        self.k.chat.deliver()
        if self.k.lifecycle.tick():
            self.k.notify()
        self.k.remote_jobs.reconcile_received()
        phase = self.k.lifecycle.state()
        if phase["phase"] == "waking" and not phase["paused"]:
            self._expire_and_wake()
        self.k.body.tick()
        self.k.plans.changes.tick()
        self.k.commitments.tick()
        self.k.chat.deliver()
        self.k.consolidation.discover()
        phase, settings = self.k.lifecycle.state(), self.settings()
        if (
            phase["paused"]
            or phase["phase"] in ("sleeping", "winding_down")
            or (
                not settings.enabled
                and not self.k.chat.has_work()
                and not self.k.consolidation.has_work()
            )
        ):
            reason = (
                "运行已暂停"
                if phase["paused"]
                else "按已保存计划休息，等待唤醒"
                if phase["phase"] == "sleeping"
                else "等待在途工作或待核对结果收尾"
                if phase["phase"] == "winding_down"
                else "自动调度未启用"
                if not settings.enabled
                else "等待作息或当前工作收尾"
            )
            self._reason(reason)
            return {"status": "waiting", "reason": reason, "next_at": self.next_at()}
        self._reconcile()
        if self.k.lifecycle.state()["phase"] in ("sleeping", "winding_down"):
            return {"status": "waiting", "next_at": self.next_at()}
        self._expire_and_wake()
        state = self.db.rows("SELECT * FROM scheduler_state WHERE id='main'")[0]
        if state["next_dispatch_at"] and state["next_dispatch_at"] > timestamp(self.clock.now()):
            return {"status": "waiting", "next_at": self.next_at()}
        if settings.enabled:
            self._adopt_plans()
            self.k.outreach.dispatch_due()
        self.k.consolidation.dispatch_due()
        admission = self.chat_admission.snapshot()
        jobs = self._ready_jobs(admission)
        chats = [row for row in jobs if row["lane"] == "chat"]
        background = [row for row in jobs if row["lane"] != "chat"]
        self.k.plans.personal.prefer_chosen(background)
        resuming = continuing_work(background, timestamp(self.clock.now()))
        pending = self._candidates(
            runnable_only=True, admission=admission, working_activity=resuming
        )
        # An available provider reports the instant it was checked as its earliest intake.
        now = timestamp(self.clock.now())
        candidates = [row for row in pending if row["ready_at"] <= now]
        yielding = resuming or any(job["status"] == "yielded" for job in background)
        if yielding:
            candidates = [row for row in candidates if row["interrupt_at"] <= now]
        fairness = bool(
            background and (chats or candidates) and state["chat_burst"] >= settings.max_chat_burst
        )
        if admission["all_degraded"] and chats:
            candidates = []
        chat, prefer_addressed = next_chat(chats, candidates, state["prefer_ordinary_chat"])
        if fairness:
            selected = background[0]["activity_id"]
        elif chat:
            selected = chat.get("activity_id") or self._claim_batch(
                chat["conversation_id"],
                prefer_addressed=prefer_addressed,
                ordinary_seq=chat["interrupt_seq"]
                if yielding and chat["first_addressed"] is None
                else None,
            )
        elif pending and (not background or any(row["interrupt_at"] <= now for row in pending)):
            selected = None
        elif background:
            selected = background[0]["activity_id"]
        else:
            indexed = await self.k.memory_index.step() if settings.enabled else None
            if indexed:
                self._reason(indexed["result"]["reason"])
                return indexed
            selected = self._start_idle()
        if not selected:
            self._reason("等待新留言、到期计划或下一次空闲机会")
            return {"status": "waiting", "next_at": self.next_at()}
        with self.db.transaction() as tx:
            job = tx.execute(
                "SELECT j.lane,c.id IS NOT NULL AS internal,(SELECT min(e.received_at) "
                "FROM events e WHERE e.id IN (SELECT value FROM json_each(a.trigger_event_ids)) "
                f"AND {ADDRESSED}) AS addressed_since FROM scheduler_jobs j "
                "JOIN activities a ON a.id=j.activity_id "
                "LEFT JOIN chat_conversations c ON c.id=a.conversation_id WHERE a.id=?",
                (selected,),
            ).fetchone()
            internal = bool(job["internal"])
            prefer_ordinary = state["prefer_ordinary_chat"]
            detail = {"lane": job["lane"]}
            if job["lane"] == "chat":
                addressed = job["addressed_since"] is not None
                prefer_ordinary = int(addressed and not prefer_ordinary)
                detail["addressed"] = addressed
                if addressed:
                    since = datetime.fromisoformat(job["addressed_since"])
                    detail["addressed_wait_seconds"] = max(
                        0, (self.clock.now() - since).total_seconds()
                    )
            tx.execute(
                "UPDATE scheduler_jobs SET status='running',updated_at=? WHERE activity_id=?",
                (now, selected),
            )
            tx.execute("DELETE FROM scheduler_model_waits WHERE activity_id=?", (selected,))
            tx.execute(
                "UPDATE scheduler_state SET "
                "chat_burst=?,prefer_ordinary_chat=?,next_dispatch_at=?,last_reason=?,updated_at=? "
                "WHERE id='main'",
                (
                    state["chat_burst"] + 1 if job["lane"] == "chat" else 0,
                    prefer_ordinary,
                    timestamp(
                        self.clock.now() + timedelta(seconds=settings.dispatch_interval_seconds)
                    ),
                    "正在处理留言" if job["lane"] == "chat" else "正在继续自己的活动",
                    now,
                ),
            )
            audit(tx, "scheduler.dispatched", selected, detail, now)
        boundaries = 0

        def should_yield(step_key: str) -> str | None:
            nonlocal boundaries
            boundaries += 1
            if self.k._stopped:
                return "shutdown"
            if self.k.lifecycle.state()["paused"]:
                return "operator_pause"
            if job["lane"] == "outreach" and not self.k.outreach.allowed(selected):
                return "new_messages"
            if job["lane"] == "memory" and not self.k.consolidation.allowed(selected):
                return "activity_pause"
            if not self.settings().enabled and not internal and job["lane"] != "memory":
                return "disabled"
            if job["lane"] != "chat" and (not fairness or boundaries > 1):
                candidates = self._candidates(runnable_only=True, working_activity=selected)
                if handoff_for_chat(
                    self.db, selected, step_key, candidates, timestamp(self.clock.now())
                ):
                    return "new_messages"
            return None

        try:
            result = await self.k.agent.run(selected, step_yield_check=should_yield)
            if result["status"] == "completed":
                self.finish(selected)
            elif (
                settings.auto_retire_exhausted_idle
                and job["lane"] == "idle"
                and result["status"] == "paused"
                and not result.get("remote_job")
                and not result.get("yielded")
                and result.get("stop_kind") in ("execution_limit", "no_progress")
            ):
                # 无在途外部副作用的自主独处活动触达步数/无进展上限时，自动归档以免饿死后续调度。
                retired_now = timestamp(self.clock.now())
                reason = result.get("reason", "空闲活动已达预算上限并自动结束")
                with self.db.transaction() as tx:
                    self.k.activities.transition_in(tx, selected, "cancelled")
                    tx.execute(
                        "UPDATE scheduler_jobs SET status='done',reason=?,updated_at=? "
                        "WHERE activity_id=?",
                        (reason, retired_now, selected),
                    )
                    audit(
                        tx,
                        "scheduler.idle_retired",
                        selected,
                        {
                            "stop_kind": result.get("stop_kind"),
                            "reason": result.get("reason", ""),
                        },
                        retired_now,
                    )
                result = result | {"status": "cancelled", "retired": True}
            elif not result.get("remote_job"):
                status = (
                    "held"
                    if result.get("yielded") == "activity_pause"
                    else "yielded"
                    if result.get("yielded")
                    else (
                        "waiting" if result.get("retry_at") or result.get("model_wait") else "held"
                    )
                )
                with self.db.transaction() as tx:
                    if result.get("model_wait") and job["lane"] == "chat":
                        tx.execute(
                            "INSERT OR REPLACE INTO scheduler_model_waits VALUES(?,?)",
                            (selected, result["model_wait"]),
                        )
                    tx.execute(
                        "UPDATE scheduler_jobs SET status=?,reason=?,updated_at=? WHERE "
                        "activity_id=?",
                        (
                            status,
                            result.get("reason", "等待继续"),
                            timestamp(self.clock.now()),
                            selected,
                        ),
                    )
        except Exception:
            with self.db.transaction() as tx:
                tx.execute(
                    "UPDATE scheduler_jobs SET "
                    "status='held',reason='运行中断，等待核对',updated_at=? WHERE activity_id=?",
                    (timestamp(self.clock.now()), selected),
                )
                audit(
                    tx,
                    "scheduler.error",
                    selected,
                    {"reason": "execution_failed"},
                    timestamp(self.clock.now()),
                )
            result = {"status": "held", "reason": "运行中断，等待核对"}
        if job["lane"] == "chat" and result["status"] in ("paused", "held", "blocked"):
            with self.db.transaction() as tx:
                retired = self.replies.finish_released_in(tx, selected)
            if retired:
                result = {"status": "cancelled", "reason": retired}
        self.k.chat.deliver()
        self.k.consolidation.discover()
        self.k.consolidation.reconcile()
        self._finish_waking()
        self.k.body.tick()
        self.k.notify()
        return {"status": "dispatched", "activity_id": selected, "result": result}

    async def run(self) -> None:
        while not self.k._stopped:
            self.k._changed.clear()
            result = await self.step()
            if self.k._stopped:
                break
            due = None if result["status"] == "busy" else self.next_at()
            timeout = (
                max(0.05, (datetime.fromisoformat(due) - self.clock.now()).total_seconds())
                if due
                else None
            )
            try:
                await asyncio.wait_for(self.k._changed.wait(), timeout=timeout)
            except TimeoutError:
                pass
