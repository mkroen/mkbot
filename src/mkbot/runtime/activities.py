"""活动检查点和状态转换，未来目标不会占用正在执行的工作槽位。"""

from __future__ import annotations

import json
from typing import Any
from uuid import uuid4

from mkbot.domain.errors import AdmissionDenied, Conflict, NotFound
from mkbot.domain.models import ActivityRequest
from mkbot.runtime.clock import timestamp
from mkbot.runtime.lifecycle import Lifecycle, audit
from mkbot.storage.database import encode


def step_position(activity: str, key: str | None) -> dict | None:
    """将运行时步骤键还原为从一开始的轮次、工具序号。"""
    if not key or not key.startswith(activity + ":"):
        return None
    parts = key[len(activity) + 1 :].split(":")

    def numbered(values):
        return all(p.isascii() and p.isdecimal() and len(p) <= 9 for p in values)

    if parts == ["final"] or (
        parts[:2] == ["final", "refresh"] and len(parts) == 3 and numbered(parts[2:])
    ):
        return {"kind": "finish"}
    if not numbered(parts[1:]):
        return None
    if len(parts) == 2 and parts[0] == "decision":
        return {"kind": "model", "round": int(parts[1]) + 1}
    if len(parts) == 3 and parts[0] == "tool":
        return {"kind": "tool", "round": int(parts[1]) + 1, "index": int(parts[2]) + 1}
    return None


def handoff_position(tx, activity, key):
    position = step_position(activity, key)
    if position and position["kind"] == "tool":
        path = f"$.agent.pending.tool_calls[{position['index'] - 1}].name"
        name = tx.execute(
            "SELECT json_extract(checkpoint,?) FROM activities WHERE id=?", (path, activity)
        ).fetchone()[0]
        if name:
            position["tool"] = name
    return position


def _ordered_event_ids(tx, conversation_id, ids):
    if not ids:
        return []
    rows = tx.execute(
        "SELECT id FROM events WHERE conversation_id=? AND id IN "
        "(SELECT value FROM json_each(?)) ORDER BY received_at,rowid",
        (conversation_id, encode(ids)),
    ).fetchall()
    if len(rows) != len(set(ids)):
        raise Conflict("触发事件必须属于活动所在会话")
    return [row["id"] for row in rows]


def stored_event_ids(db, activity):
    ids = json.loads(activity["trigger_event_ids"])
    if len(ids) < 2:
        return ids
    # 早期活动按 UUID 排序。读取时从原始收件记录恢复顺序，保留旧检查点和调用快照。
    with db.read() as tx:
        return _ordered_event_ids(tx, activity["conversation_id"], ids)


class ActivityService:
    def __init__(self, lifecycle: Lifecycle) -> None:
        self.lifecycle, self.db, self.clock = lifecycle, lifecycle.db, lifecycle.clock

    def create(self, request: ActivityRequest) -> dict:
        if request.kind == "memory_index":
            raise Conflict("后台索引由调度器按已配置的受众建立批次")
        if request.kind == "memory_consolidation":
            raise Conflict("记忆整理请通过整理入口创建")
        if request.kind == "long_term_goal":
            raise Conflict("长期目标请通过目标与计划入口创建")
        with self.db.transaction() as tx:
            activity_id = self.create_in(tx, request)
        return self.get(activity_id)

    def create_in(self, tx, request: ActivityRequest, *, budget_root: str | None = None) -> str:
        """由调度器在领取事件的同一事务中建立活动。"""
        activity_id, now = str(uuid4()), timestamp(self.clock.now())
        root_id = budget_root or activity_id
        triggers = _ordered_event_ids(tx, request.conversation_id, request.trigger_event_ids)
        if request.parent_id:
            parent = tx.execute(
                "SELECT root_id FROM activities WHERE id=?", (request.parent_id,)
            ).fetchone()
            if not parent:
                raise NotFound("父活动不存在")
            if budget_root and budget_root != parent["root_id"]:
                raise Conflict("重新审阅的预算与原任务不符")
            root_id = parent["root_id"]
        tx.execute(
            "INSERT INTO activities(id,root_id,parent_id,kind,goal,origin,conversation_id,"
            "priority,due_at,created_at,updated_at,trigger_event_ids) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                activity_id,
                root_id,
                request.parent_id,
                request.kind,
                request.goal,
                request.origin,
                request.conversation_id,
                request.priority,
                timestamp(request.due_at) if request.due_at else None,
                now,
                now,
                encode(triggers),
            ),
        )
        audit(tx, "activity.created", activity_id, {"root_id": root_id}, now)
        return activity_id

    def get(self, activity_id: str) -> dict:
        rows = self.db.rows("SELECT * FROM activities WHERE id=?", (activity_id,))
        if not rows:
            raise NotFound("活动不存在")
        return rows[0] | {
            "checkpoint": json.loads(rows[0]["checkpoint"]),
            "trigger_event_ids": stored_event_ids(self.db, rows[0]),
        }

    def list(self) -> list[dict]:
        return [
            row
            | {
                "checkpoint": json.loads(row["checkpoint"]),
                "trigger_event_ids": stored_event_ids(self.db, row),
            }
            for row in self.db.rows("SELECT * FROM activities ORDER BY created_at DESC LIMIT 200")
        ]

    @staticmethod
    def check_manual_control_in(tx, activity_id):
        if tx.execute(
            "SELECT 1 FROM memory_index_batches WHERE activity_id=?", (activity_id,)
        ).fetchone():
            raise Conflict("请在运行调度中核对原索引批次")

    def claim_in(self, tx, activity_id: str) -> None:
        now = timestamp(self.clock.now())
        self._not_plan(tx, activity_id)
        self.lifecycle.check_admission(tx)
        item = tx.execute("SELECT * FROM activities WHERE id=?", (activity_id,)).fetchone()
        if not item:
            raise NotFound("活动不存在")
        if item["status"] not in ("queued", "waiting", "paused", "interrupted"):
            raise Conflict("当前活动不能接取")
        if item["due_at"] and item["due_at"] > now:
            raise AdmissionDenied("活动尚未到执行时间")
        unresolved = tx.execute(
            "SELECT count(*) FROM work WHERE activity_id=? AND status IN ('running','unknown')",
            (activity_id,),
        ).fetchone()[0]
        if unresolved:
            raise AdmissionDenied("旧工作尚未完成或核对，不能重跑活动")
        tx.execute(
            "UPDATE activities SET status='running',pause_requested=0,"
            "version=version+1,updated_at=? WHERE id=?",
            (now, activity_id),
        )
        audit(tx, "activity.claimed", activity_id, {}, now)

    def claim(self, activity_id: str) -> dict:
        with self.db.transaction() as tx:
            self.check_manual_control_in(tx, activity_id)
            self.claim_in(tx, activity_id)
        return self.get(activity_id)

    def checkpoint(self, activity_id: str, expected_version: int, data: dict[str, Any]) -> dict:
        with self.db.transaction() as tx:
            self.check_manual_control_in(tx, activity_id)
            self.checkpoint_in(tx, activity_id, expected_version, data)
        return self.get(activity_id)

    def checkpoint_in(self, tx, activity_id, expected_version, data):
        now = timestamp(self.clock.now())
        self._not_plan(tx, activity_id)
        changed = tx.execute(
            "UPDATE activities SET checkpoint=?,version=version+1,updated_at=? "
            "WHERE id=? AND version=? AND status IN ('running','waiting','paused')",
            (encode(data), now, activity_id, expected_version),
        ).rowcount
        if not changed:
            raise Conflict("活动版本已变化或当前状态不允许写检查点")
        audit(tx, "activity.checkpoint", activity_id, {"version": expected_version + 1}, now)

    def transition(self, activity_id: str, status: str, *, operator: bool = False) -> dict:
        with self.db.transaction() as tx:
            self.check_manual_control_in(tx, activity_id)
            self.transition_in(tx, activity_id, status, operator=operator)
        return self.get(activity_id)

    def transition_in(
        self,
        tx,
        activity_id: str,
        status: str,
        *,
        operator: bool = False,
        final_step: str | None = None,
    ) -> None:
        if status not in ("paused", "waiting", "completed", "cancelled", "failed"):
            raise ValueError("不允许的活动状态转换")
        now = timestamp(self.clock.now())
        self._not_plan(tx, activity_id)
        item = tx.execute("SELECT * FROM activities WHERE id=?", (activity_id,)).fetchone()
        if not item:
            raise NotFound("活动不存在")
        if item["status"] in ("completed", "cancelled", "failed"):
            if item["status"] == status:
                return
            raise Conflict("已结束的活动不能重新改写状态")
        if item["kind"] == "memory_consolidation" and status == "completed":
            raise Conflict("记忆整理必须提交经过校验的结果，不能手动标记完成")
        unresolved = tx.execute(
            "SELECT count(*) FROM work WHERE activity_id=? AND status IN ('running','unknown')",
            (activity_id,),
        ).fetchone()[0]
        if unresolved:
            raise AdmissionDenied("请先完成或核对正在执行的工作")
        tx.execute(
            "UPDATE activities SET status=?,version=version+1,updated_at=? WHERE id=?",
            (status, now, activity_id),
        )
        if operator and status in ("paused", "waiting"):
            tx.execute(
                "UPDATE scheduler_jobs SET status='held',reason='操作者暂停活动',updated_at=? "
                "WHERE activity_id=? AND status!='done'",
                (now, activity_id),
            )
            tx.execute(
                "UPDATE run_guards SET paused_at=coalesce(paused_at,?) WHERE root_id=? "
                "AND NOT EXISTS (SELECT 1 FROM activities WHERE root_id=? AND status='running')",
                (now, item["root_id"], item["root_id"]),
            )
        detail = {"status": status}
        if final_step:
            detail["step_key"] = final_step
        audit(tx, "activity.transition", activity_id, detail, now)
        if status in ("completed", "cancelled", "failed"):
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
        self.lifecycle.try_sleep(tx)

    def _not_plan(self, tx, activity_id: str) -> None:
        if tx.execute(
            "SELECT 1 FROM activity_plans WHERE activity_id=?", (activity_id,)
        ).fetchone():
            raise Conflict("目标容器不能作为单轮活动运行，请使用目标与计划入口")

    def step(self, activity_id: str, *, max_steps: int) -> int:
        """派生任务和恢复后的活动累计同一个根活动步骤额度。"""
        if max_steps < 1:
            raise ValueError("最大步骤数必须为正数")
        with self.db.transaction() as tx:
            self.lifecycle.check_admission(tx, activity_id)
            item = tx.execute(
                "SELECT root_id FROM activities WHERE id=?", (activity_id,)
            ).fetchone()
            root = tx.execute(
                "SELECT steps FROM activities WHERE id=?", (item["root_id"],)
            ).fetchone()
            if root["steps"] >= max_steps:
                raise AdmissionDenied("活动累计步骤已达到上限")
            tx.execute("UPDATE activities SET steps=steps+1 WHERE id=?", (item["root_id"],))
            return root["steps"] + 1
