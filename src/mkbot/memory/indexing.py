"""在没有前台工作时按受众预建索引。每个批次保留原活动、修订号和调用回执。"""

import asyncio
import json
from datetime import datetime, timedelta

from mkbot.domain.errors import AdmissionDenied, BudgetExceeded, Conflict, MkbotError
from mkbot.domain.models import ActivityRequest
from mkbot.memory.semantic import MAX_INPUT_BYTES
from mkbot.models.contracts import GatewaySettings, ModelUnavailable
from mkbot.models.embedding_gateway import MissingEmbeddingAdapter
from mkbot.runtime.clock import timestamp
from mkbot.runtime.lifecycle import audit
from mkbot.storage.database import encode

_BATCH = (
    "SELECT b.*,a.status,a.version,a.updated_at,a.due_at,coalesce(a.conversation_id,'@self') "
    "AS audience FROM memory_index_batches b JOIN activities a ON a.id=b.activity_id "
)
_UNFINISHED = " WHERE a.kind='memory_index' AND a.status NOT IN ('completed','failed','cancelled') "
_SCOPE = (
    "m.tier IN ('recent','long') AND EXISTS(SELECT 1 FROM json_each(m.use_scope) "
    "WHERE value IN ('*',:audience)) AND (:audience='@self' OR EXISTS "
    "(SELECT 1 FROM json_each(m.disclosure_scope) WHERE value IN ('*',:audience)))"
)


class MemoryIndex:
    def __init__(self, kernel):
        self.k = kernel
        self.semantic = kernel.memory.semantic
        self.gateway = self.semantic.gateway

    def _active(self, tx):
        return tx.execute(_BATCH + _UNFINISHED + "ORDER BY b.rowid LIMIT 1").fetchone()

    def _pending(self, tx, binding, audience, limit):
        now = timestamp(self.k.clock.now())
        records, size = [], 0
        for source in tx.execute(
            "SELECT m.id,m.revision FROM memories m WHERE m.status='active' AND "
            + _SCOPE
            + " AND m.valid_from<=:now AND (m.valid_until IS NULL OR m.valid_until>:now) "
            "AND NOT EXISTS (SELECT 1 FROM memory_vectors v WHERE v.memory_id=m.id "
            "AND v.revision=m.revision AND v.space=:space) ORDER BY m.rowid",
            {"audience": audience, "space": binding.space, "now": now},
        ):
            row = self.semantic.record_in(tx, audience, source["id"], source["revision"])
            if row is None:
                continue
            length = len(row["content"].encode("utf-8"))
            if size + length <= MAX_INPUT_BYTES:
                records.append(row)
                size += length
            if len(records) >= limit:
                break
        return records

    def _records(self, tx, batch):
        refs = json.loads(batch["refs"])
        records = [
            self.semantic.record_in(tx, batch["audience"], mid, revision) for mid, revision in refs
        ]
        if not all(records):
            return [], "原记忆的修订、受众或有效期已变化"
        covered = all(
            tx.execute(
                "SELECT 1 FROM memory_vectors WHERE memory_id=? AND revision=? AND space=?",
                (mid, revision, batch["space"]),
            ).fetchone()
            for mid, revision in refs
        )
        return ([] if covered else records), ""

    @staticmethod
    def _authorized(binding, batch):
        return bool(
            binding
            and binding.space == batch["space"]
            and batch["audience"] in binding.route.background_audiences
        )

    def _plan(self, tx, binding, *, take=False):
        """读出一个可执行批次或下一次期限。没有资料时由配置和记忆变更通知唤起。"""
        now = timestamp(self.k.clock.now())
        batch = self._active(tx)
        if batch and batch["status"] == "running":
            return None
        if batch:
            audience = batch["audience"]
            if not self._authorized(binding, batch):
                return now, batch, audience, [], "后台索引受众或模型路由已撤回"
            records, reason = self._records(tx, batch)
            if not records:
                return now, batch, audience, [], reason
            if batch["status"] == "paused":
                return None
            if not self.gateway.current(self.gateway.binding(batch["activity_id"])):
                return now, batch, audience, records, "原模型端点配置已变化，请核对后继续原批次"
            due = batch["due_at"] or now
        else:
            if not binding or not binding.route.background_audiences:
                return None
            audiences = binding.route.background_audiences
            last = tx.execute(_BATCH + "ORDER BY b.rowid DESC LIMIT 1").fetchone()
            due = now
            if last:
                due = timestamp(
                    datetime.fromisoformat(last["updated_at"])
                    + timedelta(seconds=binding.route.background_interval_seconds)
                )
                if last["audience"] in audiences:
                    pivot = audiences.index(last["audience"]) + 1
                    audiences = audiences[pivot:] + audiences[:pivot]
            for audience in audiences:
                limit = binding.route.batch_size if take else 1
                records = self._pending(tx, binding, audience, limit)
                if records:
                    break
            else:
                # 将来生效的记录和有期限的冲突候选可无需新来信而改变索引资格。
                dates = []
                for audience in audiences:
                    date = tx.execute(
                        "SELECT min(CASE WHEN m.status='active' THEN m.valid_from "
                        "ELSE m.valid_until END) FROM memories m WHERE "
                        + _SCOPE
                        + " AND ((m.status='active' AND m.valid_from>:now) OR "
                        "(m.status='pending' AND m.valid_until>:now))",
                        {"now": now, "audience": audience},
                    ).fetchone()[0]
                    if date:
                        dates.append(date)
                return (min(dates), None, None, [], "") if dates else None
        settings = GatewaySettings.model_validate(self.k.config.get("models")["content"])
        revision = (
            self.gateway.binding(batch["activity_id"]).revision if batch else binding.revision
        )
        route = self.gateway.availability(binding.route.provider, revision, settings)
        if route["status"] == "cooldown":
            due = max(due, route["open_until"])
        elif route["status"] not in ("ready", "probe"):
            return None
        return max(now, due), batch, audience, records, ""

    def _awake(self):
        state = self.k.lifecycle.state()
        return (
            self.k.scheduler.settings().enabled
            and not state["paused"]
            and state["phase"] == "awake"
        )

    def _enabled_or_active(self):
        live = self.gateway.binding()
        return bool(
            (live and live.route.background_audiences)
            or self.k.db.rows(
                "SELECT 1 FROM activities a JOIN memory_index_batches b ON b.activity_id=a.id"
                + _UNFINISHED
                + " LIMIT 1"
            )
        )

    def next_at(self):
        if self.semantic.lock.locked() or not self._enabled_or_active() or not self._awake():
            return None
        with self.k.db.read() as tx:
            if tx.execute("SELECT 1 FROM activities WHERE status='running' LIMIT 1").fetchone():
                return None
            plan = self._plan(tx, self.gateway.binding())
            return plan[0] if plan else None

    def _settle(self, tx, aid, status, reason, due=None):
        now = timestamp(self.k.clock.now())
        tx.execute("UPDATE memory_index_batches SET reason=? WHERE activity_id=?", (reason, aid))
        tx.execute("UPDATE activities SET due_at=? WHERE id=?", (due, aid))
        tx.execute(
            "UPDATE run_guards SET paused_at=coalesce(paused_at,?) WHERE root_id=?", (now, aid)
        )
        self.k.activities.transition_in(tx, aid, status)
        audit(
            tx, "memory.index_batch", aid, {"status": status, "reason": reason, "due_at": due}, now
        )
        return {
            "status": "memory_index",
            "activity_id": aid,
            "result": {"status": status, "reason": reason},
        }

    @staticmethod
    def _last_call(tx, aid):
        return tx.execute(
            "SELECT id,status,error_kind,retry_at,attempt,started_at,finished_at FROM model_calls "
            "WHERE activity_id=? AND operation='embedding' ORDER BY rowid DESC LIMIT 1",
            (aid,),
        ).fetchone()

    def _failure(self, tx, batch, error):
        aid = batch["activity_id"]
        now = self.k.clock.now()
        live = self.gateway.binding()
        if not self._authorized(live, batch):
            return self._settle(tx, aid, "cancelled", "后台索引授权已撤回")
        records, reason = self._records(tx, batch)
        if not records:
            return self._settle(
                tx, aid, "cancelled" if reason else "completed", reason or "资料已建立索引"
            )
        if isinstance(error, MissingEmbeddingAdapter):
            return self._settle(tx, aid, "paused", str(error))
        if isinstance(error, BudgetExceeded):
            daily = (error.scope or "").startswith(("day:", "maintenance-day:"))
            if daily and error.limit:
                next_day = (now + timedelta(days=1)).replace(
                    hour=0, minute=0, second=0, microsecond=0
                )
                return self._settle(tx, aid, "waiting", str(error), timestamp(next_day))
            return self._settle(tx, aid, "paused", str(error))
        last = self._last_call(tx, aid)
        if last:
            if last["status"] == "succeeded":
                return self._settle(tx, aid, "completed", "向量和实际回执已保存")
            if (
                last["error_kind"] in ("timeout", "interrupted")
                and last["id"] != batch["retry_receipt"]
            ):
                return self._settle(tx, aid, "paused", "未收到向量，原请求用量待核对")
            settings = self.k.config.get("models")["content"]
            if last["attempt"] >= settings.get("max_attempts", 3):
                return self._settle(tx, aid, "paused", "本批已达模型尝试上限")
            if last["status"] == "invalidated" or last["error_kind"] in (
                "auth",
                "invalid_request",
                "invalid_response",
            ):
                return self._settle(tx, aid, "paused", "请先核对向量模型配置及原调用")
        elif isinstance(error, ModelUnavailable) and not (error.wait_for_routes or error.retry_at):
            return self._settle(tx, aid, "paused", str(error))
        due = timestamp(now + timedelta(seconds=live.route.background_interval_seconds))
        if last and last["retry_at"]:
            due = max(due, last["retry_at"])
        if isinstance(error, ModelUnavailable) and error.retry_at:
            due = max(due, error.retry_at)
        return self._settle(tx, aid, "waiting", str(error), due)

    def recover(self):
        with self.k.db.transaction() as tx:
            batch = self._active(tx)
            if not batch or batch["status"] != "interrupted":
                return
            aid = batch["activity_id"]
            last = self._last_call(tx, aid)
            # 停机期间不占执行时间。缺失回执的请求最多计至本次 HTTP 超时。
            claimed = tx.execute(
                "SELECT occurred_at FROM audit WHERE entity_id=? AND event_type='activity.claimed' "
                "ORDER BY seq DESC LIMIT 1",
                (aid,),
            ).fetchone()[0]
            stopped = claimed
            if last and last["started_at"] >= claimed:
                if last["error_kind"] == "interrupted":
                    config = GatewaySettings.model_validate(
                        self.k.config.for_activity(aid, "models")["content"]
                    )
                    timeout = min(config.embedding.timeout_seconds, config.timeout_seconds)
                    deadline = datetime.fromisoformat(last["started_at"]) + timedelta(
                        seconds=timeout
                    )
                    stopped = timestamp(min(deadline, self.k.clock.now()))
                else:
                    stopped = last["finished_at"] or claimed
            tx.execute(
                "UPDATE run_guards SET paused_at=coalesce(paused_at,?) WHERE root_id=?",
                (stopped, aid),
            )
            if last and last["status"] == "succeeded":
                self._settle(tx, aid, "completed", "重启后核对到原成功回执")
            else:
                self._failure(tx, batch, ModelUnavailable("沿原批次等待恢复", wait_for_routes=True))

    def _foreground(self):
        k = self.k
        admission = k.scheduler.chat_admission.snapshot()
        return (
            k.agent.busy
            or k.scheduler._candidates(runnable_only=True, admission=admission, rank=False)
            or k.scheduler._ready_jobs(admission, chat_only=True)
        )

    async def step(self):
        if self.semantic.lock.locked() or not self._enabled_or_active() or not self._awake():
            return None
        k = self.k
        async with self.semantic.lock:
            with k.db.transaction() as tx:
                if tx.execute("SELECT 1 FROM activities WHERE status='running' LIMIT 1").fetchone():
                    return None
                live = self.gateway.binding()
                plan = self._plan(tx, live, take=True)
                if not plan or plan[0] > timestamp(k.clock.now()):
                    return None
                _, batch, audience, records, reason = plan
                if batch and records and reason:
                    return self._settle(tx, batch["activity_id"], "paused", reason)
                if batch and not records:
                    return self._settle(
                        tx,
                        batch["activity_id"],
                        "cancelled" if reason else "completed",
                        reason or "资料已建立索引",
                    )
                if not records or self._foreground():
                    return None
                if batch:
                    aid = batch["activity_id"]
                else:
                    aid = k.activities.create_in(
                        tx,
                        ActivityRequest(
                            kind="memory_index",
                            goal="为可见记忆建立向量索引",
                            origin="maintenance",
                            conversation_id=None if audience == "@self" else audience,
                        ),
                    )
                    refs = [(r["id"], r["revision"]) for r in records]
                    tx.execute(
                        "INSERT INTO memory_index_batches(activity_id,space,refs) VALUES(?,?,?)",
                        (aid, live.space, encode(refs)),
                    )
                    k.config._bind_activity_in(tx, aid)
                k.activities.claim_in(tx, aid)
                binding = self.gateway.binding(aid)
                batch = self._active(tx)
            try:
                with k.db.transaction() as tx:
                    limits = k.root_budgets.start_clock_in(tx, aid)
                    k.root_budgets.charge_step_in(tx, aid, "memory-index", limits.max_steps)

                def authorization(tx):
                    if not self._authorized(self.gateway.binding(), batch):
                        raise AdmissionDenied("后台索引授权已撤回")

                def dispatch(tx):
                    if not self._awake() or self._foreground():
                        raise ModelUnavailable("等待清醒且没有前台工作", wait_for_routes=True)

                def stored(tx, count):
                    tx.execute(
                        "UPDATE memory_index_batches SET indexed=? WHERE activity_id=?",
                        (count, aid),
                    )

                await self.semantic.encode(
                    aid,
                    binding,
                    audience,
                    records,
                    "memory-index",
                    check=authorization,
                    dispatch_check=dispatch,
                    indexed=stored,
                    retry_receipt=batch["retry_receipt"],
                )
            except (MkbotError, asyncio.CancelledError) as error:
                with k.db.transaction() as tx:
                    result = self._failure(tx, batch, error)
                if isinstance(error, asyncio.CancelledError):
                    raise
                return result
            with k.db.transaction() as tx:
                return self._settle(tx, aid, "completed", "已核对本批向量回执")

    def _resume_block(self, live, batch, last):
        if batch["status"] != "paused" or not self._authorized(live, batch):
            return "当前批次无法继续"
        if not self.gateway.supported(live):
            return "请先恢复向量适配器"
        settings = GatewaySettings.model_validate(self.k.config.get("models")["content"])
        if last and last["attempt"] >= settings.max_attempts:
            return "本批已达模型尝试上限，请先核对额度和尝试配置"
        if self.gateway.availability(live.route.provider, live.revision, settings)["status"] in (
            "auth",
            "configuration",
        ):
            return "请先修正向量模型配置，再核对原批次"
        return None

    def resume(self, aid, version):
        with self.k.db.transaction() as tx:
            batch = self._active(tx)
            if not batch or batch["activity_id"] != aid or batch["version"] != version:
                raise Conflict("索引批次已变化，请刷新后核对")
            live = self.gateway.binding()
            last = self._last_call(tx, aid)
            blocked = self._resume_block(live, batch, last)
            if blocked:
                raise Conflict(blocked)
            if last and (
                last["status"] == "invalidated" or last["error_kind"] in ("timeout", "interrupted")
            ):
                tx.execute(
                    "UPDATE memory_index_batches SET retry_receipt=? WHERE activity_id=?",
                    (last["id"], aid),
                )
            self.k.config.adopt_routes_in(tx, aid, live.revision)
            due = timestamp(self.k.clock.now())
            if last and last["finished_at"]:
                earliest = datetime.fromisoformat(last["finished_at"]) + timedelta(
                    seconds=live.route.background_interval_seconds
                )
                due = max(due, timestamp(earliest), last["retry_at"] or "")
            self._settle(tx, aid, "waiting", "管理员已核对，等待本批调度", due)
        self.k.notify()
        return self.status()

    def status(self):
        live = self.gateway.binding()
        audiences = live.route.background_audiences if live else []
        with self.k.db.read() as tx:
            batch = tx.execute(_BATCH + "ORDER BY b.rowid DESC LIMIT 1").fetchone()
            latest = None
            if batch:
                call = self._last_call(tx, batch["activity_id"])
                latest = {
                    k: batch[k]
                    for k in (
                        "activity_id",
                        "audience",
                        "status",
                        "reason",
                        "version",
                        "due_at",
                        "indexed",
                    )
                }
                latest.update(
                    records=len(json.loads(batch["refs"])), attempt=dict(call) if call else None
                )
                latest["can_resume"] = self._resume_block(live, batch, call) is None
            identifiers = audiences + ([batch["audience"]] if batch else [])
            names = (
                dict(
                    tx.execute(
                        "SELECT id,title FROM chat_conversations "
                        "WHERE id IN (SELECT value FROM json_each(?))",
                        (encode(identifiers),),
                    )
                )
                if identifiers
                else {}
            )
            count = (
                tx.execute(
                    "SELECT count(*) FROM memory_vectors WHERE space=?", (live.space,)
                ).fetchone()[0]
                if live
                else 0
            )
        return {
            "audiences": audiences,
            "audience_names": names,
            "indexed": count,
            "batch_size": live.route.batch_size if live else None,
            "interval_seconds": live.route.background_interval_seconds if live else None,
            "latest": latest,
        }
