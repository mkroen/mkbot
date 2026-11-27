"""投递与生成解耦。未知是否成功的发送不会自动重试。"""

from __future__ import annotations

import json
from contextlib import contextmanager
from typing import Any, Protocol
from uuid import uuid4

from mkbot.domain.errors import (
    AdmissionDenied,
    Conflict,
    NotFound,
    ObsoleteChatRequest,
    StaleMemoryContext,
)
from mkbot.runtime.clock import timestamp
from mkbot.runtime.lifecycle import Lifecycle, audit
from mkbot.storage.database import encode


class Sender(Protocol):
    async def send(self, conversation_id: str, payload: dict, action_key: str) -> dict: ...


class DeliveryRejected(Exception):
    """适配器能够证明请求未被平台接受时使用。"""


class Outbox:
    def __init__(self, lifecycle: Lifecycle, *, max_attempts: int = 3) -> None:
        self.lifecycle, self.db, self.clock = lifecycle, lifecycle.db, lifecycle.clock
        self.max_attempts = max_attempts
        self.validate_in = None
        self.on_stale_drafts = None
        self.context_provider = None
        self.on_sent = None
        self.before_send = None
        self.on_queued_in = None

    @staticmethod
    def _check_audience(tx, activity_id: str | None, conversation_id: str) -> None:
        if activity_id is None:
            return  # 操作者/适配器直接投递不复用角色上下文。
        row = tx.execute(
            "SELECT conversation_id FROM activities WHERE id=?", (activity_id,)
        ).fetchone()
        if not row:
            raise NotFound("投递活动不存在")
        if row[0] != conversation_id:
            raise Conflict("跨会话分享需要按目标受众新建活动，不能直接转发当前私聊上下文")

    def enqueue(
        self,
        action_key: str,
        conversation_id: str,
        payload: dict[str, Any],
        *,
        activity_id: str | None = None,
    ) -> dict:
        with self.db.transaction() as tx:
            refs = (
                self.context_provider(activity_id) if activity_id and self.context_provider else []
            )
            if activity_id and self.validate_in:
                self.validate_in(tx, activity_id, refs)
            delivery_id = self._enqueue_in(
                tx, action_key, conversation_id, payload, activity_id, refs
            )
        return self.get(delivery_id)

    def _enqueue_in(self, tx, action_key, conversation_id, payload, activity_id, refs) -> str:
        """内部事务入口；调用者须先在同一事务核对上下文和来源。"""
        if not action_key or not conversation_id:
            raise ValueError("投递需要行动 ID 与目标会话")
        content, now = encode(payload), timestamp(self.clock.now())
        self._check_audience(tx, activity_id, conversation_id)
        existing = tx.execute(
            "SELECT * FROM deliveries WHERE action_key=?", (action_key,)
        ).fetchone()
        if existing:
            if (
                existing["conversation_id"] != conversation_id
                or existing["payload"] != content
                or existing["activity_id"] != activity_id
            ):
                raise Conflict("同一行动 ID 不能对应不同投递")
            return existing["id"]
        self.lifecycle.check_admission(tx, activity_id)
        delivery_id = str(uuid4())
        tx.execute(
            "INSERT INTO deliveries(id,action_key,activity_id,conversation_id,payload,"
            "created_at,updated_at,memory_refs) VALUES(?,?,?,?,?,?,?,?)",
            (
                delivery_id,
                action_key,
                activity_id,
                conversation_id,
                content,
                now,
                now,
                encode(refs),
            ),
        )
        audit(tx, "delivery.queued", delivery_id, {"action_key": action_key}, now)
        if self.on_queued_in:
            self.on_queued_in(tx, delivery_id)
        return delivery_id

    def get(self, delivery_id: str) -> dict:
        rows = self.db.rows("SELECT * FROM deliveries WHERE id=?", (delivery_id,))
        if not rows:
            raise NotFound("投递不存在")
        row = rows[0]
        return row | {
            "payload": json.loads(row["payload"]),
            "receipt": json.loads(row["receipt"]) if row["receipt"] else None,
            "memory_refs": json.loads(row["memory_refs"]),
        }

    def list(self) -> list[dict]:
        return [
            self.get(row["id"])
            for row in self.db.rows("SELECT id FROM deliveries ORDER BY created_at DESC LIMIT 200")
        ]

    @contextmanager
    def _checked_delivery(self, delivery_id: str):
        try:
            with self.db.transaction() as tx:
                row = tx.execute("SELECT * FROM deliveries WHERE id=?", (delivery_id,)).fetchone()
                if not row:
                    raise NotFound("投递不存在")
                if (
                    row["activity_id"]
                    and self.validate_in
                    and row["status"] in ("pending", "failed", "cancelled")
                ):
                    self.validate_in(tx, row["activity_id"], json.loads(row["memory_refs"]))
                yield tx, row
        except (StaleMemoryContext, ObsoleteChatRequest) as exc:
            if self.on_stale_drafts:
                with self.db.transaction() as tx:
                    draft = tx.execute(
                        "SELECT activity_id FROM deliveries WHERE id=? AND status='pending'",
                        (delivery_id,),
                    ).fetchone()
                    if draft:
                        self.on_stale_drafts(tx, draft[0], str(exc))
            raise

    def claim(self, delivery_id: str, *, on_claim=None) -> dict:
        now, work_id = timestamp(self.clock.now()), str(uuid4())
        with self._checked_delivery(delivery_id) as (tx, row):
            self._check_audience(tx, row["activity_id"], row["conversation_id"])
            state = tx.execute("SELECT * FROM characters WHERE id='main'").fetchone()
            if state["paused"] or state["phase"] == "sleeping":
                raise AdmissionDenied("角色暂停或睡眠期间不能投递")
            # 已接取的投递属于收尾工作，可以在 winding_down 阶段完成。
            if row["status"] != "pending" or row["attempts"] >= self.max_attempts:
                raise AdmissionDenied("投递状态或累计次数不允许再次发送")
            if self.before_send:
                self.before_send(tx, row)
            tx.execute(
                "INSERT INTO work(id,activity_id,kind,status,started_at) "
                "VALUES(?,?,'delivery','running',?)",
                (work_id, row["activity_id"], now),
            )
            tx.execute(
                "UPDATE deliveries SET status='sending',work_id=?,attempts=attempts+1,updated_at=? "
                "WHERE id=?",
                (work_id, now, delivery_id),
            )
            audit(tx, "delivery.claimed", delivery_id, {"work_id": work_id}, now)
            if on_claim:
                on_claim(tx, row, work_id)
        return self.get(delivery_id)

    def settle(
        self,
        delivery_id: str,
        status: str,
        *,
        receipt: dict | None = None,
        error: str = "",
        expected_work: str | None = None,
        origin: str | None = None,
    ) -> dict:
        if status not in ("sent", "failed", "unknown"):
            raise ValueError("不允许的投递结果")
        if status == "sent" and not receipt:
            raise ValueError("成功投递需要可核对的回执")
        now = timestamp(self.clock.now())
        with self.db.transaction() as tx:
            row = tx.execute("SELECT * FROM deliveries WHERE id=?", (delivery_id,)).fetchone()
            if not row:
                raise NotFound("投递不存在")
            if expected_work is not None and row["work_id"] != expected_work:
                raise Conflict("回执不属于当前发送尝试")
            if row["status"] not in ("sending", "unknown"):
                if row["status"] == status and row["receipt"] == (
                    encode(receipt) if receipt else None
                ):
                    return self.get(delivery_id)
                raise Conflict("该投递不是待结算状态")
            tx.execute(
                "UPDATE deliveries SET status=?,receipt=?,error=?,updated_at=?,"
                "sent_at=CASE WHEN ?='sent' THEN coalesce(sent_at,?) ELSE sent_at END WHERE id=?",
                (
                    status,
                    encode(receipt) if receipt else None,
                    error,
                    now,
                    status,
                    now,
                    delivery_id,
                ),
            )
            work_status = {"sent": "succeeded", "failed": "failed", "unknown": "unknown"}[status]
            tx.execute(
                "UPDATE work SET status=?,detail=?,finished_at=? WHERE id=?",
                (work_status, error, now, row["work_id"]),
            )
            detail = {"status": status}
            if origin:
                detail["origin"] = origin
            audit(tx, "delivery.settled", delivery_id, detail, now)
            self.lifecycle.try_sleep(tx)
        if status == "sent" and row["activity_id"] and self.on_sent:
            # 回执已确定；记忆规则变更不能撤回平台已确认的发送。
            from mkbot.domain.errors import ContextInvalidated

            try:
                self.on_sent(row["activity_id"])
            except ContextInvalidated:
                pass
        return self.get(delivery_id)

    def retry(self, delivery_id: str) -> None:
        with self._checked_delivery(delivery_id) as (tx, row):
            self.lifecycle.check_admission(tx)
            if not row or row["status"] != "failed" or row["attempts"] >= self.max_attempts:
                raise AdmissionDenied("只能重试已确认失败且未超过上限的投递")
            tx.execute("UPDATE deliveries SET status='pending' WHERE id=?", (delivery_id,))
            audit(tx, "delivery.retry", delivery_id, {}, timestamp(self.clock.now()))

    def deliver_local(self, delivery_id: str) -> dict:
        """内部会话的可见消息与回执在同一事务提交，不产生远端未知副作用。"""
        now = timestamp(self.clock.now())
        with self._checked_delivery(delivery_id) as (tx, row):
            if not tx.execute(
                "SELECT 1 FROM chat_conversations WHERE id=?", (row["conversation_id"],)
            ).fetchone():
                raise Conflict("此会话不属于内部聊天渠道")
            if row["status"] == "sent":
                return self.get(delivery_id)
            if row["status"] != "pending":
                raise Conflict("本地投递不是待发送状态")
            if self.before_send:
                self.before_send(tx, row)
            self._check_audience(tx, row["activity_id"], row["conversation_id"])
            state = tx.execute("SELECT * FROM characters WHERE id='main'").fetchone()
            if state["paused"] or state["phase"] == "sleeping":
                raise AdmissionDenied("角色暂停或睡眠期间不能投递")
            receipt = {"channel": "internal", "message_id": delivery_id}
            tx.execute(
                "UPDATE deliveries SET status='sent',receipt=?,sent_at=?,updated_at=?,"
                "attempts=attempts+1 WHERE id=?",
                (encode(receipt), now, now, delivery_id),
            )
            audit(tx, "delivery.local_sent", delivery_id, receipt, now)
        if row["activity_id"] and self.on_sent:
            from mkbot.domain.errors import ContextInvalidated

            try:
                self.on_sent(row["activity_id"])
            except ContextInvalidated:
                pass
        with self.db.transaction() as tx:
            self.lifecycle.try_sleep(tx)
        return self.get(delivery_id)

    async def send(self, delivery_id: str, sender: Sender) -> dict:
        delivery = self.claim(delivery_id)
        try:
            receipt = await sender.send(
                delivery["conversation_id"], delivery["payload"], delivery["action_key"]
            )
        except DeliveryRejected as exc:
            return self.settle(delivery_id, "failed", error=type(exc).__name__)
        except BaseException as exc:
            self.settle(delivery_id, "unknown", error=type(exc).__name__)
            raise
        if not receipt:
            return self.settle(delivery_id, "unknown", error="平台未提供确认回执")
        return self.settle(delivery_id, "sent", receipt=receipt)
