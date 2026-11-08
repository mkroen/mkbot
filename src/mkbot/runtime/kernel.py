"""运行容器统一组装服务，所有入口共享同一个生命周期与数据库。"""

import asyncio
import json
from pathlib import Path

from mkbot.accounting.budgets import BudgetManager
from mkbot.accounting.renewal_contracts import RenewalPolicy
from mkbot.accounting.root_budgets import RootBudgets
from mkbot.actions.outbox import Outbox
from mkbot.assets.service import AssetService
from mkbot.channels.internal import InternalChat
from mkbot.character.affect import AffectService, AffectSettings
from mkbot.character.body import BodyService
from mkbot.character.curiosity import Curiosity
from mkbot.character.curiosity_contracts import CuriositySettings
from mkbot.character.relationships import RelationshipService, RelationshipSettings
from mkbot.character.rhythm import BodySettings
from mkbot.character.self_context import SelfContextService, SelfContextSettings
from mkbot.domain.errors import NotFound
from mkbot.memory.consolidation import MemoryConsolidation
from mkbot.memory.consolidation_contracts import ConsolidationSettings
from mkbot.memory.contracts import MemorySettings
from mkbot.memory.review import MemoryReview
from mkbot.memory.service import MemoryService
from mkbot.models.contracts import GatewaySettings
from mkbot.models.gateway import ModelGateway
from mkbot.plugins.affect import affect_plugin
from mkbot.plugins.curiosity import curiosity_plugin
from mkbot.plugins.life import life_plugin
from mkbot.plugins.memory import memory_plugin
from mkbot.plugins.notebook import notebook_plugin
from mkbot.plugins.outreach import outreach_plugin
from mkbot.plugins.plans import plans_plugin
from mkbot.plugins.registry import PluginRegistry
from mkbot.plugins.relationships import relationships_plugin
from mkbot.runtime.activities import ActivityService
from mkbot.runtime.agent import AgentLoop, ExecutionSettings
from mkbot.runtime.clock import Clock, SystemClock
from mkbot.runtime.commitments import Commitments
from mkbot.runtime.context import ContextBuilder
from mkbot.runtime.coordinator import Coordinator
from mkbot.runtime.diagnostic_contracts import DiagnosticSettings
from mkbot.runtime.diagnostics import Diagnostics
from mkbot.runtime.inbox import InboxService
from mkbot.runtime.lifecycle import Lifecycle
from mkbot.runtime.outreach import Outreach
from mkbot.runtime.outreach_contracts import OutreachSettings
from mkbot.runtime.plans import PlanService
from mkbot.runtime.recovery import RecoveryService
from mkbot.runtime.scheduling import SchedulerSettings
from mkbot.storage.config import ConfigStore
from mkbot.storage.database import Database
from mkbot.storage.instance_lock import InstanceLock


class Kernel:
    def __init__(self, data_dir: Path, clock: Clock | None = None) -> None:
        self.clock = clock or SystemClock()
        self._changed = asyncio.Event()
        self._stopped = False
        self.instance_lock = InstanceLock(data_dir / "instance.lock")
        self.instance_lock.acquire()
        try:
            self.db = Database(data_dir / "mkbot.sqlite3")
            self.lifecycle = Lifecycle(self.db, self.clock)
            self.activities = ActivityService(self.lifecycle)
            self.inbox = InboxService(self.lifecycle)
            self.inbox.on_change = self.notify
            self.outbox = Outbox(self.lifecycle)
            self.budgets = BudgetManager(self.db, self.clock)
            self.config = ConfigStore(self.db, self.clock)
            try:
                self.config.get("persona")
            except NotFound:
                self.config.put(
                    "persona",
                    {
                        "name": "mkbot",
                        "identity": "你是一个拥有持续经历、兴趣和关系的角色。",
                        "style": "整体温柔、自然，偶尔俏皮。",
                        "interests": [],
                    },
                    expected_revision=0,
                )
            try:
                self.config.get("models")
            except NotFound:
                self.config.put("models", GatewaySettings().model_dump(mode="json"), 0)
            try:
                self.config.get("execution")
            except NotFound:
                self.config.put("execution", ExecutionSettings().model_dump(mode="json"), 0)
            try:
                self.config.get("body")
            except NotFound:
                self.config.put("body", BodySettings().model_dump(mode="json"), 0)
            self.body = BodyService(self)
            self.lifecycle.recover()
            try:
                self.config.get("memory")
            except NotFound:
                self.config.put("memory", MemorySettings().model_dump(mode="json"), 0)
            try:
                self.config.get("scheduler")
            except NotFound:
                self.config.put("scheduler", SchedulerSettings().model_dump(mode="json"), 0)
            self.memory = MemoryService(self.lifecycle, self.config)
            self.memory_review = MemoryReview(self)
            self.memory.review_service = self.memory_review
            try:
                self.config.get("affect")
            except NotFound:
                self.config.put("affect", AffectSettings().model_dump(mode="json"), 0)
            self.affect = AffectService(self)
            try:
                self.config.get("consolidation")
            except NotFound:
                self.config.put("consolidation", ConsolidationSettings().model_dump(mode="json"), 0)
            self.consolidation = MemoryConsolidation(self)
            try:
                self.config.get("self_context")
            except NotFound:
                self.config.put("self_context", SelfContextSettings().model_dump(mode="json"), 0)
            self.self_context = SelfContextService(self)
            try:
                self.config.get("relationships")
            except NotFound:
                self.config.put("relationships", RelationshipSettings().model_dump(mode="json"), 0)
            self.relationships = RelationshipService(self)
            self.memory.on_invalidate = self.relationships.invalidate_refs
            self.plans = PlanService(self)
            self.commitments = Commitments(self)
            try:
                self.config.get("curiosity")
            except NotFound:
                self.config.put("curiosity", CuriositySettings().model_dump(), 0)
            self.curiosity = Curiosity(self)
            try:
                self.config.get("outreach")
            except NotFound:
                self.config.put("outreach", OutreachSettings().model_dump(), 0)
            self.outreach = Outreach(self)
            self.memory.outreach_validator = self.outreach.assert_in
            self.outbox.before_send = self.outreach.before_send_in
            self.outbox.on_queued_in = self.outreach.queued_in
            try:
                self.config.get("renewal")
            except NotFound:
                self.config.put("renewal", RenewalPolicy().model_dump(), 0)
            self.root_budgets = RootBudgets(self)
            self.budgets.roots = self.root_budgets
            self.assets = AssetService(self, data_dir / "assets")
            self.chat = InternalChat(self)
            self.models = ModelGateway(self.lifecycle, self.config, self.budgets)
            try:
                self.config.get("diagnostics")
            except NotFound:
                self.config.put("diagnostics", DiagnosticSettings().model_dump(), 0)
            self.diagnostics = Diagnostics(self)
            self.models.input_capture = self.diagnostics.capture_in
            self.models.image_loader = self.assets.image_data_url
            self.models.context_validator = self.assert_context
            self.plugins = PluginRegistry(self.lifecycle, self.models)
            self.plugins.memory = self.memory
            self.plugins.context_validator = self.assert_context
            self.plugins.register(notebook_plugin())
            self.plugins.register(memory_plugin())
            self.outbox.context_validator = self.assert_context
            self.outbox.context_provider = self.memory.references
            self.outbox.on_sent = self.on_sent
            self.context = ContextBuilder(self)
            self.agent = AgentLoop(self)
            self.scheduler = Coordinator(self)
            self.recovery = RecoveryService(self)
            self.plugins.register(life_plugin(self.scheduler))
            self.plugins.register(plans_plugin(self.plans))
            self.plugins.register(relationships_plugin(self.relationships))
            self.plugins.register(affect_plugin(self.affect))
            self.plugins.register(outreach_plugin(self.outreach))
            self.plugins.register(curiosity_plugin(self.curiosity))
            self.body.sync()
        except BaseException:
            if hasattr(self, "db"):
                self.db.close()
            self.instance_lock.release()
            raise

    def assert_context(self, activity_id: str, refs: list[dict] | None = None) -> None:
        self.memory.assert_context(activity_id, refs)
        self.scheduler.assert_context(activity_id)

    def notify(self) -> None:
        self._changed.set()

    def on_sent(self, activity_id: str) -> None:
        self.outreach.tick()
        self.plans.reconcile()
        self.curiosity.reconcile()
        self.relationships.commit(activity_id)
        self.affect.commit(activity_id)
        self.memory.commit_uses(activity_id)
        self.notify()

    async def run_timers(self) -> None:
        """兼容管理入口；统一由协调器等待来信、唤醒和持久期限。"""
        await self.scheduler.run()

    def stop(self) -> None:
        self._stopped = True
        self.notify()

    def close(self) -> None:
        self.db.close()
        self.instance_lock.release()

    def audit(self, limit: int = 100) -> list[dict]:
        return [
            row | {"data": json.loads(row["data"])}
            for row in self.db.rows(
                "SELECT * FROM audit ORDER BY seq DESC LIMIT ?", (max(1, min(limit, 500)),)
            )
        ]
