"""根活动额度的固定基准、人工增减与用量核对；不重置执行事实。"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta
from uuid import uuid4

from mkbot.accounting.budgets import Charge
from mkbot.accounting.renewal_contracts import BudgetGrant, RenewalPolicy
from mkbot.domain.errors import (
    AdmissionDenied,
    BudgetExceeded,
    Conflict,
    ContextInvalidated,
    NotFound,
)
from mkbot.models.contracts import GatewaySettings, Prices
from mkbot.runtime.agent import ExecutionSettings
from mkbot.runtime.clock import timestamp
from mkbot.runtime.lifecycle import audit
from mkbot.runtime.scheduling import SchedulerSettings
from mkbot.storage.database import encode


class RootBudgets:
    metrics = ("steps", "seconds", "context_refreshes", "model_attempts", "micro_usd")

    def __init__(self, kernel):
        self.k, self.db, self.clock = kernel, kernel.db, kernel.clock
        with self.db.transaction() as tx:
            for row in tx.execute(
                "SELECT a.id FROM activities a WHERE a.id=a.root_id AND "
                "NOT EXISTS(SELECT 1 FROM root_budgets b WHERE b.root_id=a.id) AND "
                "(EXISTS(SELECT 1 FROM run_guards g WHERE g.root_id=a.id) OR "
                "EXISTS(SELECT 1 FROM budget_limits b WHERE b.scope='root:'||a.id) OR "
                "EXISTS(SELECT 1 FROM plan_runs r JOIN activities p ON "
                "p.id=r.plan_id WHERE p.root_id=a.id))"
            ).fetchall():
                self.ensure_in(tx, row[0], legacy=True)
            default = SchedulerSettings.model_validate(
                self.k.config.get("scheduler")["content"]
            ).max_runs_per_plan
            tx.execute(
                "UPDATE activity_plans SET run_limit_base=? WHERE run_limit_base IS "
                "NULL AND EXISTS(SELECT 1 FROM plan_runs r WHERE "
                "r.plan_id=activity_plans.activity_id)",
                (default,),
            )

    def ensure_in(self, tx, root_id, *, legacy=False, models_snapshot=None):
        row = tx.execute("SELECT * FROM root_budgets WHERE root_id=?", (root_id,)).fetchone()
        if row:
            return dict(row) | {
                "limits": json.loads(row["limits"]),
                "base_limits": json.loads(row["base_limits"]),
                "execution_settings": json.loads(row["execution_settings"]),
            }
        root = tx.execute(
            "SELECT * FROM activities WHERE id=? AND root_id=id", (root_id,)
        ).fetchone()
        if not root:
            raise NotFound("根活动不存在")
        execution = self.k.config.get("execution")
        models = models_snapshot or self.k.config.get("models")
        guard = tx.execute("SELECT limits FROM run_guards WHERE root_id=?", (root_id,)).fetchone()
        settings = (
            ExecutionSettings.model_validate_json(guard[0])
            if guard
            else ExecutionSettings.model_validate(execution["content"])
        )
        gateway = GatewaySettings.model_validate(models["content"])
        values = {
            "steps": settings.max_steps,
            "seconds": settings.max_seconds,
            "context_refreshes": settings.max_context_refreshes,
            "model_attempts": gateway.root_call_limit,
            "micro_usd": gateway.root_limit_micro_usd,
        }
        for metric in ("model_attempts", "micro_usd"):
            saved = tx.execute(
                "SELECT limit_value FROM budget_limits WHERE scope=? AND metric=?",
                ("root:" + root_id, metric),
            ).fetchone()
            if saved:
                values[metric] = saved[0]
            else:
                tx.execute(
                    "INSERT INTO budget_limits VALUES(?,?,?)",
                    ("root:" + root_id, metric, values[metric]),
                )
        source = {
            "kind": "legacy" if legacy else "initial",
            "execution": "persisted_guard" if guard else execution["revision"],
            "models_revision": models["revision"],
            "money_limits": "persisted_limits_or_current_defaults",
        }
        tx.execute(
            "INSERT INTO root_budgets(root_id,base_limits,limits,execution_settings,"
            "source,created_at) VALUES(?,?,?,?,?,?)",
            (
                root_id,
                encode(values),
                encode(values),
                settings.model_dump_json(),
                encode(source),
                timestamp(self.clock.now()),
            ),
        )
        audit(
            tx,
            "budget.root_initialized",
            root_id,
            {"legacy": legacy, "limits": values},
            timestamp(self.clock.now()),
        )
        return self.ensure_in(tx, root_id)

    def ensure(self, root_id, *, models_snapshot=None):
        with self.db.transaction() as tx:
            return self.ensure_in(tx, root_id, models_snapshot=models_snapshot)

    def limits_in(self, tx, root_id):
        row = tx.execute("SELECT limits FROM root_budgets WHERE root_id=?", (root_id,)).fetchone()
        if not row:
            return self.ensure_in(tx, root_id)["limits"]
        return json.loads(row[0])

    def start_clock_in(self, tx, root):
        now = self.clock.now()
        allowance = self.ensure_in(tx, root)
        tx.execute(
            "INSERT OR IGNORE INTO run_guards(root_id,limits,deadline_at,started_at) "
            "VALUES(?,?,?,?)",
            (
                root,
                encode(allowance["execution_settings"]),
                timestamp(now + timedelta(seconds=allowance["limits"]["seconds"])),
                timestamp(now),
            ),
        )
        guard = tx.execute("SELECT * FROM run_guards WHERE root_id=?", (root,)).fetchone()
        if guard["paused_at"]:
            waited = max(timedelta(0), now - datetime.fromisoformat(guard["paused_at"]))
            tx.execute(
                "UPDATE run_guards SET deadline_at=?,paused_at=NULL WHERE root_id=?",
                (timestamp(datetime.fromisoformat(guard["deadline_at"]) + waited), root),
            )
        return ExecutionSettings.model_validate_json(guard["limits"])

    def seconds_left_in(self, tx, root, limit):
        deadline = tx.execute(
            "SELECT deadline_at FROM run_guards WHERE root_id=?", (root,)
        ).fetchone()[0]
        remaining = (datetime.fromisoformat(deadline) - self.clock.now()).total_seconds()
        if remaining <= 0:
            raise BudgetExceeded(
                "该轮活动已到持续时间上限",
                scope="root:" + root,
                metric="seconds",
                limit=limit,
                used=limit - remaining,
                requested=0,
            )
        return remaining

    @staticmethod
    def count_result_in(tx, root, fingerprint, limit):
        return tx.execute(
            "INSERT INTO run_progress VALUES(?,?,1) ON CONFLICT(root_id,fingerprint) "
            "DO UPDATE SET occurrences=min(occurrences+1,?) RETURNING occurrences",
            (root, fingerprint, limit),
        ).fetchone()[0]

    def charge_step_in(self, tx, root, key, limit):
        if tx.execute(
            "SELECT 1 FROM run_steps WHERE root_id=? AND step_key=?", (root, key)
        ).fetchone():
            return
        steps = tx.execute("SELECT steps FROM activities WHERE id=?", (root,)).fetchone()[0]
        if steps >= limit:
            raise BudgetExceeded(
                "该轮活动累计执行步骤已达上限",
                scope="root:" + root,
                metric="steps",
                limit=limit,
                used=steps,
                requested=1,
            )
        tx.execute("INSERT INTO run_steps VALUES(?,?)", (root, key))
        tx.execute("UPDATE activities SET steps=steps+1 WHERE id=?", (root,))

    def ensure_plan_in(self, tx, plan_id, default):
        row = tx.execute(
            "SELECT p.run_limit_base,a.root_id FROM activity_plans p JOIN activities "
            "a ON a.id=p.activity_id WHERE p.activity_id=?",
            (plan_id,),
        ).fetchone()
        if not row:
            raise NotFound("目标不存在")
        self.ensure_in(tx, row["root_id"])
        if row["run_limit_base"] is None:
            tx.execute(
                "UPDATE activity_plans SET run_limit_base=? WHERE activity_id=?", (default, plan_id)
            )
        return self.plan_limit_in(tx, plan_id)

    @staticmethod
    def plan_limit_in(tx, plan_id):
        row = tx.execute(
            "SELECT run_limit_base FROM activity_plans WHERE activity_id=?", (plan_id,)
        ).fetchone()
        if not row or row[0] is None:
            return None
        added = tx.execute(
            "SELECT coalesce(sum(json_extract(delta,'$.plan_runs')),0) FROM "
            "root_budget_changes WHERE plan_id=?",
            (plan_id,),
        ).fetchone()[0]
        return row[0] + added

    def _usage_in(self, tx, root_id, limits):
        result = {metric: {"settled": 0, "reserved": 0, "unknown": 0} for metric in self.metrics}
        result["steps"]["settled"] = tx.execute(
            "SELECT steps FROM activities WHERE id=?", (root_id,)
        ).fetchone()[0]
        guard = tx.execute("SELECT * FROM run_guards WHERE root_id=?", (root_id,)).fetchone()
        if guard:
            reference = (
                datetime.fromisoformat(guard["paused_at"])
                if guard["paused_at"]
                else self.clock.now()
            )
            remaining = datetime.fromisoformat(guard["deadline_at"]) - reference
            elapsed = max(timedelta(0), timedelta(seconds=limits["seconds"]) - remaining)
            # 收回额度的判断保留微秒精度；显示层可以取舍小数，账本不能先向下舍入用量。
            result["seconds"]["settled"] = elapsed.total_seconds()
            result["context_refreshes"]["settled"] = guard["context_refreshes"]
        for row in tx.execute(
            "SELECT metric,coalesce(sum(CASE WHEN state='settled' THEN actual ELSE 0 "
            "END),0) AS settled,coalesce(sum(CASE WHEN state IN ('reserved',"
            "'unknown') THEN reserved ELSE 0 END),0) AS reserved,coalesce(sum(CASE "
            "WHEN state='unknown' THEN reserved ELSE 0 END),0) AS unknown FROM "
            "reservations WHERE scope=? GROUP BY metric",
            ("root:" + root_id,),
        ):
            if row["metric"] in result:
                result[row["metric"]] = {
                    key: row[key] for key in ("settled", "reserved", "unknown")
                }
        for metric, data in result.items():
            data["used"] = data["settled"] + data["reserved"]
            data["limit"] = limits[metric]
            data["remaining"] = max(0, limits[metric] - data["used"])
            data["over_limit"] = max(0, data["used"] - limits[metric])
        return result

    def _valid_context_in(self, tx, activity_id):
        try:
            self.k.memory._assert_context(
                tx, activity_id, activity_versions=False, allow_stale_memories=True
            )
            return True
        except ContextInvalidated:
            return False

    @staticmethod
    def _change_view(row):
        result = {key: row[key] for key in row.keys() if key != "fingerprint"}
        for key in ("delta", "before_limits", "after_limits", "usage_snapshot"):
            result[key] = json.loads(result[key])
        return result

    def inspect(self, root_id):
        with self.db.read() as tx:
            root = tx.execute(
                "SELECT * FROM activities WHERE id=? AND root_id=id", (root_id,)
            ).fetchone()
            if not root:
                raise NotFound("根活动不存在")
            row = tx.execute("SELECT * FROM root_budgets WHERE root_id=?", (root_id,)).fetchone()
            if not row:
                return {
                    "root_id": root_id,
                    "initialized": False,
                    "revision": 0,
                    "goal": root["goal"]
                    if self._valid_context_in(tx, root_id)
                    else "依据需核对的工作",
                    "message": "尚未开始执行；初始额度将在首次执行时保存",
                }
            limits = json.loads(row["limits"])
            members = []
            for activity in tx.execute(
                "SELECT a.id,a.kind,a.status,a.goal,a.conversation_id,"
                "coalesce(json_extract(a.checkpoint,'$.agent.stopped_reason'),j.reason) "
                "AS reason,j.status AS "
                "scheduler_status FROM activities a LEFT JOIN scheduler_jobs j ON "
                "j.activity_id=a.id WHERE a.root_id=? ORDER BY a.created_at DESC,"
                "a.rowid DESC LIMIT 100",
                (root_id,),
            ).fetchall():
                valid = self._valid_context_in(tx, activity["id"])
                members.append(
                    dict(activity)
                    | {
                        "context_valid": valid,
                        "goal": activity["goal"] if valid else "依据需核对的工作",
                        "reason": activity["reason"] if valid else "原活动依据已失效",
                    }
                )
            plans = []
            for plan in tx.execute(
                "SELECT p.activity_id,p.run_limit_base,p.next_step,a.version,a.status,"
                "a.goal,a.due_at "
                "FROM "
                "activity_plans p JOIN activities a ON a.id=p.activity_id WHERE a.root_id=?",
                (root_id,),
            ).fetchall():
                cap = self.plan_limit_in(tx, plan["activity_id"])
                used = tx.execute(
                    "SELECT count(*) FROM plan_runs WHERE plan_id=?", (plan["activity_id"],)
                ).fetchone()[0]
                plans.append(
                    dict(plan)
                    | {
                        "limit": cap,
                        "used": used,
                        "remaining": max(0, cap - used) if cap is not None else None,
                        "can_schedule": bool(
                            cap is not None
                            and used < cap
                            and plan["status"] in ("waiting", "paused")
                            and (plan["status"] == "paused" or plan["due_at"] is None)
                            and plan["next_step"].strip()
                            and self._valid_context_in(tx, plan["activity_id"])
                            and not self.k.plans.followup.blockers_in(tx, plan["activity_id"])
                            and not tx.execute(
                                "SELECT 1 FROM plan_runs WHERE plan_id=? AND applied=0",
                                (plan["activity_id"],),
                            ).fetchone()
                        ),
                        "goal": plan["goal"]
                        if self._valid_context_in(tx, plan["activity_id"])
                        else "依据需核对的目标",
                    }
                )
            unknown_usage = []
            for call in tx.execute(
                "SELECT m.id,m.activity_id,m.provider,m.model,m.status,m.started_at,"
                "w.status AS work_status,(SELECT reserved FROM reservations r "
                "WHERE r.id=m.id AND r.scope='root:'||a.root_id AND r.metric='micro_usd') "
                "AS estimated_micro_usd FROM model_calls m JOIN activities a ON "
                "a.id=m.activity_id JOIN work w ON w.id=m.work_id WHERE a.root_id=? "
                "AND m.usage IS NULL ORDER BY m.rowid DESC LIMIT 50",
                (root_id,),
            ).fetchall():
                unknown_usage.append(
                    dict(call)
                    | {
                        "can_confirm": call["status"] in ("succeeded", "failed", "invalidated")
                        and call["work_status"] not in ("running", "unknown")
                    }
                )
            return {
                "root_id": root_id,
                "initialized": True,
                "root_status": root["status"],
                "open_activity_count": tx.execute(
                    "SELECT count(*) FROM activities WHERE root_id=? "
                    "AND status NOT IN ('completed','cancelled','failed')",
                    (root_id,),
                ).fetchone()[0],
                "revision": row["revision"],
                "base_limits": json.loads(row["base_limits"]),
                "limits": limits,
                "source": json.loads(row["source"]),
                "created_at": row["created_at"],
                "goal": root["goal"] if self._valid_context_in(tx, root_id) else "依据需核对的工作",
                "metrics": self._usage_in(tx, root_id, limits),
                "model_failures": self.k.models.root_failures_in(tx, root_id),
                "members": members,
                "executing_count": tx.execute(
                    "SELECT count(*) FROM activities WHERE root_id=? AND status='running'",
                    (root_id,),
                ).fetchone()[0],
                "plans": plans,
                "scheduler": {
                    key: self.k.config.get("scheduler")["content"].get(key, True)
                    for key in ("enabled", "run_plans")
                },
                "lifecycle": {key: self.k.lifecycle.state()[key] for key in ("phase", "paused")},
                "unknown_usage": unknown_usage,
                "unresolved_work": [
                    dict(work)
                    for work in tx.execute(
                        "SELECT w.id,w.activity_id,w.kind,w.status,EXISTS(SELECT 1 FROM "
                        "tool_calls t JOIN remote_jobs j ON j.call_id=t.id WHERE t.work_id=w.id "
                        "AND j.remote_id IS NOT NULL AND j.state='held' AND w.status='running' "
                        "AND NOT EXISTS(SELECT 1 FROM remote_job_controls c "
                        "WHERE c.call_id=j.call_id AND c.state='sending')) "
                        "AS held_order FROM work w JOIN activities a ON a.id=w.activity_id "
                        "WHERE a.root_id=? AND "
                        "w.status IN ('running','unknown')",
                        (root_id,),
                    )
                ],
                "changes": [
                    self._change_view(change)
                    for change in tx.execute(
                        "SELECT * FROM root_budget_changes WHERE root_id=? ORDER BY "
                        "rowid DESC LIMIT 200",
                        (root_id,),
                    )
                ],
                "blocks": [
                    dict(block)
                    for block in tx.execute(
                        "SELECT * FROM root_budget_blocks WHERE root_id=? ORDER BY "
                        "created_at DESC LIMIT 30",
                        (root_id,),
                    )
                ],
                "usage_reviews": [
                    {key: review[key] for key in review.keys() if key != "fingerprint"}
                    | {"usage": json.loads(review["usage"])}
                    for review in tx.execute(
                        "SELECT u.*,(SELECT actual FROM reservations r WHERE r.id=m.id "
                        "AND r.scope='root:'||a.root_id AND r.metric='micro_usd') "
                        "AS cost_micro_usd "
                        "FROM model_usage_reviews u JOIN model_calls m ON "
                        "m.id=u.call_id JOIN activities a ON a.id=m.activity_id "
                        "WHERE a.root_id=? ORDER BY u.created_at DESC LIMIT 50",
                        (root_id,),
                    )
                ],
            }

    def list(self):
        with self.db.read() as tx:
            result = []
            for row in tx.execute(
                "SELECT b.root_id,b.revision,b.created_at,a.goal,a.status FROM "
                "root_budgets b JOIN activities a ON a.id=b.root_id ORDER BY (SELECT "
                "max(updated_at) FROM activities x WHERE x.root_id=b.root_id) DESC LIMIT 100"
            ).fetchall():
                result.append(
                    dict(row)
                    | {
                        "goal": row["goal"]
                        if self._valid_context_in(tx, row["root_id"])
                        else "依据需核对的工作"
                    }
                )
            return result

    def runtime(self, activity_id):
        with self.db.read() as tx:
            row = tx.execute(
                "SELECT b.* FROM root_budgets b JOIN activities a ON "
                "a.root_id=b.root_id WHERE a.id=?",
                (activity_id,),
            ).fetchone()
            if not row:
                return None
            limits = json.loads(row["limits"])
            summary = {
                "revision": row["revision"],
                "metrics": self._usage_in(tx, row["root_id"], limits),
                "shared_daily_limits_also_apply": True,
                "renewal_requires_operator": True,
            }
            failures = self.k.models.root_failures_in(tx, row["root_id"])
            if failures["failed"] or failures["unknown"]:
                summary["model_failures"] = failures
            return summary

    @staticmethod
    def _quiescent_in(tx, root_id, *, grant=False):
        if (
            tx.execute(
                "SELECT 1 FROM activities WHERE root_id=? AND status='running'", (root_id,)
            ).fetchone()
            or tx.execute(
                "SELECT 1 FROM work w JOIN activities a ON a.id=w.activity_id WHERE "
                "a.root_id=? AND w.status IN ('running','unknown') AND NOT (? AND "
                "w.status='running' AND EXISTS (SELECT 1 FROM tool_calls t JOIN remote_jobs j "
                "ON j.call_id=t.id WHERE t.work_id=w.id AND j.state='held' "
                "AND j.remote_id IS NOT NULL AND NOT EXISTS(SELECT 1 FROM "
                "remote_job_controls c WHERE c.call_id=j.call_id AND c.state='sending')))",
                (root_id, grant),
            ).fetchone()
        ):
            raise AdmissionDenied("请先暂停同一根活动的执行，并核对在途或未知工作，再变更额度")

    def change(self, root_id, request, *, grant_id=None):
        if not request.reason.strip():
            raise ValueError("请说明追加或收回额度的实际依据")
        kind = "reclaim" if grant_id else "grant"
        signature = hashlib.sha256(
            encode(
                {
                    "kind": kind,
                    "grant_id": grant_id,
                    **request.model_dump(mode="json", exclude={"expected_revision"}),
                }
            ).encode()
        ).hexdigest()
        with self.db.transaction() as tx:
            existing = tx.execute(
                "SELECT * FROM root_budget_changes WHERE root_id=? AND request_id=?",
                (root_id, request.request_id),
            ).fetchone()
            if existing:
                if existing["fingerprint"] != signature:
                    raise Conflict("同一额度请求编号不能修改内容")
                return self.inspect(root_id) | {"change_id": existing["id"]}
            row = tx.execute("SELECT * FROM root_budgets WHERE root_id=?", (root_id,)).fetchone()
            if not row:
                raise Conflict("此工作尚未建立执行额度，请先开始执行或调整新工作的默认配置")
            if row["revision"] != request.expected_revision:
                raise Conflict("额度版本已变化，请刷新后操作")
            self._quiescent_in(tx, root_id, grant=not grant_id)
            original = None
            if grant_id:
                original = tx.execute(
                    "SELECT * FROM root_budget_changes WHERE id=? AND root_id=? AND kind='grant'",
                    (grant_id, root_id),
                ).fetchone()
                if not original:
                    raise NotFound("追加记录不存在或不属于此根活动")
                basis_id, plan_id = original["basis_activity_id"], original["plan_id"]
            else:
                if not isinstance(request, BudgetGrant):
                    raise ValueError("追加额度需要明确依据活动")
                basis_id, plan_id = request.basis_activity_id, request.plan_id
            basis = tx.execute(
                "SELECT * FROM activities WHERE id=? AND root_id=?", (basis_id, root_id)
            ).fetchone()
            if not basis:
                raise Conflict("依据活动不属于此根活动")
            valid = self._valid_context_in(tx, basis_id)
            if not grant_id and (
                not valid or basis["status"] in ("completed", "cancelled", "failed")
            ):
                raise Conflict("追加额度需要尚未结束且来源仍有效的实际工作")
            amounts = request.amounts.model_dump()
            if (
                plan_id
                and not tx.execute(
                    "SELECT 1 FROM activities a JOIN activity_plans p ON "
                    "p.activity_id=a.id WHERE a.id=? AND a.root_id=?",
                    (plan_id, root_id),
                ).fetchone()
            ):
                raise Conflict("目标不属于此根活动")
            before = json.loads(row["limits"])
            base = json.loads(row["base_limits"])
            after = dict(before)
            usage = self._usage_in(tx, root_id, before)
            policy_config = self.k.config.get("renewal")
            policy = RenewalPolicy.model_validate(policy_config["content"])
            if (
                not grant_id
                and tx.execute(
                    "SELECT count(*) FROM root_budget_changes WHERE root_id=? AND kind='grant'",
                    (root_id,),
                ).fetchone()[0]
                >= policy.max_grants_per_root
            ):
                raise AdmissionDenied("此根活动已达到人工追加次数上限")
            if amounts["plan_runs"]:
                plan = tx.execute(
                    "SELECT a.status,p.run_limit_base FROM activities a JOIN "
                    "activity_plans p ON p.activity_id=a.id WHERE a.id=? AND a.root_id=?",
                    (plan_id, root_id),
                ).fetchone()
                if not plan or plan["run_limit_base"] is None:
                    raise Conflict("追加轮数需要本根中已经开始执行的明确目标")
                if not grant_id and plan["status"] in ("completed", "cancelled", "failed"):
                    raise Conflict("已结束目标不能追加执行轮数")
                before["plan_runs"] = self.plan_limit_in(tx, plan_id)
                used_runs = tx.execute(
                    "SELECT count(*) FROM plan_runs WHERE plan_id=?", (plan_id,)
                ).fetchone()[0]
                usage["plan_runs"] = {
                    "used": used_runs,
                    "limit": before["plan_runs"],
                    "remaining": max(0, before["plan_runs"] - used_runs),
                }
                if grant_id:
                    if amounts["plan_runs"] > max(0, before["plan_runs"] - used_runs):
                        raise Conflict("不能收回已经使用的目标执行轮数")
                elif (
                    before["plan_runs"] + amounts["plan_runs"] - plan["run_limit_base"]
                    > policy.max_extra_plan_runs
                ):
                    raise AdmissionDenied("此目标的追加轮数超过续期规则上限")
                after["plan_runs"] = (
                    before["plan_runs"] + (-1 if grant_id else 1) * amounts["plan_runs"]
                )
            if grant_id:
                original_amounts = json.loads(original["delta"])
                returned = {key: 0 for key in amounts}
                for prior in tx.execute(
                    "SELECT delta FROM root_budget_changes WHERE grant_id=?", (grant_id,)
                ):
                    for key, value in json.loads(prior[0]).items():
                        returned[key] -= value
                if any(amounts[key] > original_amounts[key] - returned[key] for key in amounts):
                    raise Conflict("收回量超过该笔追加尚未收回的额度")
            for metric in self.metrics:
                if grant_id:
                    if amounts[metric] > usage[metric]["remaining"]:
                        raise Conflict("不能收回已经使用或仍被预留的额度：" + metric)
                elif amounts[metric] and before[metric] + amounts[metric] - base[metric] > getattr(
                    policy, "max_extra_" + metric
                ):
                    raise AdmissionDenied("追加累计额度超过续期规则上限：" + metric)
                after[metric] = before[metric] + (-1 if grant_id else 1) * amounts[metric]
            delta = {key: (-1 if grant_id else 1) * value for key, value in amounts.items()}
            change_id, now = str(uuid4()), timestamp(self.clock.now())
            note = request.reason if valid else "原依据已失效，管理者收回剩余可用额度"
            tx.execute(
                "INSERT INTO root_budget_changes(id,root_id,basis_activity_id,kind,"
                "request_id,fingerprint,grant_id,plan_id,delta,before_limits,"
                "after_limits,usage_snapshot,reason,redacted,policy_revision,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    change_id,
                    root_id,
                    basis_id,
                    kind,
                    request.request_id,
                    signature,
                    grant_id,
                    plan_id,
                    encode(delta),
                    encode(before),
                    encode(after),
                    encode(usage),
                    note,
                    int(not valid),
                    policy_config["revision"],
                    now,
                ),
            )
            tx.execute(
                "UPDATE root_budgets SET limits=?,revision=revision+1 WHERE root_id=?",
                (encode({key: after[key] for key in self.metrics}), root_id),
            )
            for metric in ("micro_usd", "model_attempts"):
                tx.execute(
                    "UPDATE budget_limits SET limit_value=? WHERE scope=? AND metric=?",
                    (after[metric], "root:" + root_id, metric),
                )
            guard = tx.execute(
                "SELECT deadline_at FROM run_guards WHERE root_id=?", (root_id,)
            ).fetchone()
            if guard and delta["seconds"]:
                tx.execute(
                    "UPDATE run_guards SET deadline_at=? WHERE root_id=?",
                    (
                        timestamp(
                            datetime.fromisoformat(guard[0]) + timedelta(seconds=delta["seconds"])
                        ),
                        root_id,
                    ),
                )
            audit(
                tx,
                "budget." + kind,
                change_id,
                {"root_id": root_id, "basis_activity_id": basis_id, "delta": delta},
                now,
            )
        self.k.notify()
        return self.inspect(root_id) | {"change_id": change_id}

    def record_block_in(self, tx, activity_id, error):
        root = tx.execute("SELECT root_id FROM activities WHERE id=?", (activity_id,)).fetchone()
        if not root:
            return
        tx.execute(
            "INSERT INTO root_budget_blocks VALUES(?,?,?,?,?,?,?,?,?) ON "
            "CONFLICT(activity_id) DO UPDATE SET scope=excluded.scope,"
            "metric=excluded.metric,limit_value=excluded.limit_value,"
            "used=excluded.used,requested=excluded.requested,reason=excluded.reason,"
            "created_at=excluded.created_at",
            (
                activity_id,
                root[0],
                getattr(error, "scope", None),
                getattr(error, "metric", None),
                getattr(error, "limit", None),
                getattr(error, "used", None),
                getattr(error, "requested", None),
                str(error),
                timestamp(self.clock.now()),
            ),
        )

    def record_block(self, activity_id, error):
        with self.db.transaction() as tx:
            self.record_block_in(tx, activity_id, error)

    def confirm_usage(self, call_id, request):
        now = timestamp(self.clock.now())
        signature = hashlib.sha256(request.model_dump_json().encode()).hexdigest()
        with self.db.transaction() as tx:
            call = tx.execute(
                "SELECT m.*,w.status AS work_status,a.root_id FROM model_calls m "
                "JOIN work w ON w.id=m.work_id JOIN activities a ON "
                "a.id=m.activity_id WHERE m.id=?",
                (call_id,),
            ).fetchone()
            if not call:
                raise NotFound("模型调用不存在")
            old = tx.execute(
                "SELECT * FROM model_usage_reviews WHERE call_id=?", (call_id,)
            ).fetchone()
            if old:
                if old["request_id"] != request.request_id or old["fingerprint"] != signature:
                    raise Conflict("已核对的用量不能再次改写")
                return self.inspect(call["root_id"])
            if call["status"] in ("running", "unknown") or call["work_status"] in (
                "running",
                "unknown",
            ):
                raise Conflict("请先核对实际执行结果，再登记用量")
            if call["usage"]:
                raise Conflict("此调用已有确认用量，不能覆盖原结算")
            reservations = tx.execute(
                "SELECT * FROM reservations WHERE id=?", (call_id,)
            ).fetchall()
            cost = Prices.model_validate_json(call["prices"]).cost(request.usage)
            self.k.budgets.settle_in(
                tx,
                call_id,
                [
                    Charge(
                        row["scope"],
                        row["metric"],
                        cost if row["metric"] == "micro_usd" else row["reserved"],
                    )
                    for row in reservations
                ],
            )
            tx.execute(
                "UPDATE model_calls SET usage=?,usage_source='usage_review',response=CASE "
                "WHEN response IS NOT NULL THEN json_set(response,'$.usage',json(?)) "
                "ELSE NULL END WHERE id=?",
                (request.usage.model_dump_json(), request.usage.model_dump_json(), call_id),
            )
            valid = self._valid_context_in(tx, call["activity_id"])
            note = request.reason if valid else "核对模型用量；原活动依据已失效，文字说明不再保存"
            tx.execute(
                "INSERT INTO model_usage_reviews VALUES(?,?,?,?,?,?,?)",
                (
                    call_id,
                    request.request_id,
                    signature,
                    request.usage.model_dump_json(),
                    note,
                    int(not valid),
                    now,
                ),
            )
            audit(
                tx,
                "budget.usage_confirmed",
                call_id,
                {"cost_micro_usd": cost, "root_id": call["root_id"]},
                now,
            )
        self.k.notify()
        return self.inspect(call["root_id"])
