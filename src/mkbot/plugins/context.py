"""能力上下文绑定活动、根预算和会话；这不是隔离不可信 Python 代码的沙盒。"""

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from mkbot.domain.errors import StaleMemoryContext
from mkbot.memory.contracts import MemoryProposal
from mkbot.memory.service import MemoryService
from mkbot.models.contracts import Message, ModelReply
from mkbot.models.gateway import ModelGateway
from mkbot.runtime.clock import Clock, timestamp
from mkbot.storage.database import Database, encode


@dataclass(frozen=True, slots=True)
class JobCallback:
    path: str
    token: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class PluginContext:
    plugin_id: str
    activity_id: str
    root_id: str
    conversation_id: str | None
    invocation_key: str
    _db: Database
    _clock: Clock
    _models: ModelGateway
    _memory: MemoryService | None = None
    _check_invocation: Callable[[], str] | None = None
    job_callback: JobCallback | None = None

    @property
    def scope(self) -> str:
        return "conversation:" + self.conversation_id if self.conversation_id else "self"

    def assert_caller(self) -> None:
        """在排队的能力实际开始操作前，重新核对调用时选用的插件和方法。"""
        if self._check_invocation:
            self._check_invocation()

    def read(self, key: str) -> dict[str, Any] | None:
        binding = (self.plugin_id, self.scope, key)
        with self._db.transaction() as tx:
            self.assert_caller()
            row = tx.execute(
                "SELECT value FROM plugin_values WHERE plugin=? AND scope=? AND key=?", binding
            ).fetchone()
            if not row:
                return None
            if self._memory:
                self._models.lifecycle.check_admission(tx, self.activity_id)
                self._memory._assert_context(tx, self.activity_id)
                refs = self._db.rows(
                    "SELECT memory_id AS id,revision FROM plugin_memory_refs WHERE plugin=? AND "
                    "scope=? AND key=?",
                    binding,
                )
                try:
                    self._memory._assert_context(tx, self.activity_id, refs)
                except StaleMemoryContext:
                    # 旧缓存没有进入本轮上下文，不应让读取者反复刷新。
                    return None
                source_refs = tx.execute(
                    "SELECT source_id FROM plugin_source_refs WHERE plugin=? AND scope=? AND key=?",
                    binding,
                )
                self._memory.select_sources_in(tx, self.activity_id, [r[0] for r in source_refs])
                tx.executemany(
                    "INSERT OR IGNORE INTO memory_selections(activity_id,memory_id,revision) "
                    "VALUES(?,?,?)",
                    [(self.activity_id, ref["id"], ref["revision"]) for ref in refs],
                )
                tx.execute(
                    "INSERT OR IGNORE INTO memory_selection_history SELECT ?,memory_id,revision "
                    "FROM plugin_memory_history WHERE plugin=? AND scope=? AND key=?",
                    (self.activity_id, *binding),
                )
            return json.loads(row[0])

    def write(self, key: str, value: dict[str, Any]) -> None:
        payload = encode(value)
        if not key or len(key) > 200 or len(payload.encode()) > 64_000:
            raise ValueError("插件状态键或内容超过大小限制")
        with self._db.transaction() as tx:
            self.assert_caller()
            self._models.lifecycle.check_admission(tx, self.activity_id)
            if self._memory:
                self._memory._assert_context(tx, self.activity_id)
            refs = self._memory.references(self.activity_id) if self._memory else []
            sources = self._memory.source_references(self.activity_id) if self._memory else []
            tx.execute(
                "INSERT INTO plugin_values VALUES(?,?,?,?,?) "
                "ON CONFLICT(plugin,scope,key) DO UPDATE SET "
                "value=excluded.value,updated_at=excluded.updated_at",
                (self.plugin_id, self.scope, key, payload, timestamp(self._clock.now())),
            )
            tx.execute(
                "DELETE FROM plugin_memory_refs WHERE plugin=? AND scope=? AND key=?",
                (self.plugin_id, self.scope, key),
            )
            tx.executemany(
                "INSERT INTO plugin_memory_refs VALUES(?,?,?,?,?)",
                [(self.plugin_id, self.scope, key, ref["id"], ref["revision"]) for ref in refs],
            )
            tx.execute(
                "DELETE FROM plugin_memory_history WHERE plugin=? AND scope=? AND key=?",
                (self.plugin_id, self.scope, key),
            )
            tx.execute(
                "INSERT INTO plugin_memory_history SELECT ?,?,?,memory_id,revision "
                "FROM memory_selection_history WHERE activity_id=?",
                (self.plugin_id, self.scope, key, self.activity_id),
            )
            tx.execute(
                "DELETE FROM plugin_source_refs WHERE plugin=? AND scope=? AND key=?",
                (self.plugin_id, self.scope, key),
            )
            tx.executemany(
                "INSERT INTO plugin_source_refs VALUES(?,?,?,?)",
                [(self.plugin_id, self.scope, key, source) for source in sources],
            )

    def recall(self, query: str, subjects: list[str] | None = None) -> list[dict]:
        if not self._memory:
            raise RuntimeError("记忆服务尚未配置")
        with self._db.read():
            self.assert_caller()
            return self._memory.search(
                audience=self.conversation_id or "@self",
                query=query,
                subjects=subjects,
                activity_id=self.activity_id,
                select=True,
            )

    def remember(self, proposal: MemoryProposal) -> dict:
        if not self._memory:
            raise RuntimeError("记忆服务尚未配置")
        with self._db.read():
            self.assert_caller()
            item = self._memory.propose(proposal, activity_id=self.activity_id)
            if item["status"] == "active":
                self._memory.select_refs(
                    self.activity_id, [{"id": item["id"], "revision": item["revision"]}]
                )
            return item

    async def recall_semantic(self, query, subjects=None):
        if self._memory and self._memory.semantic:
            await self._memory.semantic.prepare(
                self.activity_id,
                query,
                subjects=subjects,
                check=lambda tx: self.assert_caller(),
            )
        return self.recall(query, subjects)

    def used_memory(self, ids: list[str], purpose: str) -> None:
        if not self._memory:
            raise RuntimeError("记忆服务尚未配置")
        with self._db.read():
            self.assert_caller()
            self._memory.claim_use(self.activity_id, ids, purpose)

    async def model(
        self,
        key: str,
        messages: list[Message],
        *,
        role: str = "planner",
        max_output_tokens: int = 1024,
    ) -> ModelReply:
        # 派生键继承活动身份。插件不能换一个根活动获得新的预算。
        stable = hashlib.sha256(
            encode([self.plugin_id, self.invocation_key, key]).encode()
        ).hexdigest()
        return await self._models.call(
            self.activity_id,
            f"plugin:{stable}",
            role,
            messages,
            max_output_tokens=max_output_tokens,
            plugin_caller=self._check_invocation,
        )
