"""运行容器统一组装服务，所有入口共享同一个生命周期与数据库。"""

import asyncio
import json
from pathlib import Path

from mkbot.accounting.budgets import BudgetManager
from mkbot.accounting.renewal_contracts import RenewalPolicy
from mkbot.accounting.root_budgets import RootBudgets
from mkbot.actions.outbox import Outbox
from mkbot.assets.reading import ReadingService
from mkbot.assets.reading_list import ReadingList
from mkbot.assets.service import AssetService
from mkbot.browser.policy import BrowserSettings
from mkbot.browser.service import BrowserWorkspace
from mkbot.channels.adapters import ChannelAdapters, installed_adapters
from mkbot.channels.internal import InternalChat
from mkbot.character.affect import AffectService, AffectSettings
from mkbot.character.body import BodyService
from mkbot.character.curiosity import Curiosity
from mkbot.character.curiosity_contracts import CuriositySettings
from mkbot.character.journal import JournalService
from mkbot.character.relationships import RelationshipService, RelationshipSettings
from mkbot.character.rhythm import BodySettings
from mkbot.character.self_context import SelfContextService, SelfContextSettings
from mkbot.domain.errors import NotFound
from mkbot.memory.consolidation import MemoryConsolidation
from mkbot.memory.consolidation_contracts import ConsolidationSettings
from mkbot.memory.contracts import MemorySettings
from mkbot.memory.indexing import MemoryIndex
from mkbot.memory.review import MemoryReview
from mkbot.memory.semantic import SemanticMemory
from mkbot.memory.service import MemoryService
from mkbot.models.contracts import GatewaySettings
from mkbot.models.gateway import ModelGateway
from mkbot.plugins.affect import affect_plugin
from mkbot.plugins.browser import browser_plugin
from mkbot.plugins.curiosity import curiosity_plugin
from mkbot.plugins.discovery import directory_plugin
from mkbot.plugins.history import history_plugin
from mkbot.plugins.jobs import RemoteJobs
from mkbot.plugins.journal import journal_plugin
from mkbot.plugins.life import life_plugin
from mkbot.plugins.mcp import McpManager, McpSettings
from mkbot.plugins.memory import memory_plugin
from mkbot.plugins.notebook import notebook_plugin
from mkbot.plugins.outreach import outreach_plugin
from mkbot.plugins.plans import plans_plugin
from mkbot.plugins.reader import reader_plugin
from mkbot.plugins.registry import PluginRegistry
from mkbot.plugins.relationships import relationships_plugin
from mkbot.runtime.activities import ActivityService
from mkbot.runtime.agent import AgentLoop, ExecutionSettings
from mkbot.runtime.clock import Clock, SystemClock
from mkbot.runtime.commitments import Commitments
from mkbot.runtime.context import ContextBuilder
from mkbot.runtime.conversation_history import ConversationHistory
from mkbot.runtime.coordinator import Coordinator
from mkbot.runtime.diagnostic_contracts import DiagnosticSettings
from mkbot.runtime.diagnostics import Diagnostics
from mkbot.runtime.idle_opportunities import IdleOpportunities
from mkbot.runtime.inbox import InboxService
from mkbot.runtime.lifecycle import Lifecycle
from mkbot.runtime.outreach import Outreach
from mkbot.runtime.outreach_contracts import OutreachSettings
from mkbot.runtime.plans import PlanService
from mkbot.runtime.recovery import RecoveryService
from mkbot.runtime.scheduling import SchedulerSettings
from mkbot.runtime.tool_history import ToolHistory
from mkbot.storage.config import ConfigStore
from mkbot.storage.database import Database
from mkbot.storage.instance_lock import InstanceLock


class Kernel:
    def __init__(
        self, data_dir: Path, clock: Clock | None = None, *, channel_adapters=None
    ) -> None:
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
            self.memory.on_change = self.notify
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
            self.channels = ChannelAdapters(
                self, installed_adapters() if channel_adapters is None else channel_adapters
            )
            self.outbox.on_queued_in = self.channels.queued_in
            self.memory.on_source_forgotten_in = self.channels.on_source_forgotten_in
            self.inbox.on_events_finalized_in = self.channels.on_events_finalized_in
            self.inbox.voice_records_in = self.channels.inbox_voice_records_in
            try:
                self.config.get("renewal")
            except NotFound:
                self.config.put("renewal", RenewalPolicy().model_dump(), 0)
            self.root_budgets = RootBudgets(self)
            self.budgets.roots = self.root_budgets
            self.assets = AssetService(self, data_dir / "assets")
            self.reading = ReadingService(self)
            self.reading_list = ReadingList(self)
            self.idle_opportunities = IdleOpportunities(self)
            self.chat = InternalChat(self)
            self.models = ModelGateway(self.lifecycle, self.config, self.budgets)
            self.memory.semantic = SemanticMemory(self)
            self.memory_index = MemoryIndex(self)
            self.models.notify = self.notify
            self.models.chat_previews = self.chat.previews
            try:
                self.config.get("diagnostics")
            except NotFound:
                self.config.put("diagnostics", DiagnosticSettings().model_dump(), 0)
            self.diagnostics = Diagnostics(self)
            self.models.input_capture = self.diagnostics.capture_in
            self.models.image_loader = self.assets.image_data_url
            self.models.audio_loader = self.assets.audio_data
            self.models.context_validator = self.assert_context
            self.plugins = PluginRegistry(self.lifecycle, self.models)
            self.plugins.memory = self.memory
            self.plugins.context_validator = self.assert_context
            self.plugins.register(notebook_plugin())
            self.plugins.register(memory_plugin())
            self.history = ConversationHistory(self)
            self.plugins.register(history_plugin(self.history))
            self.plugins.register(reader_plugin(self.reading))
            self.outbox.validate_in = self.assert_context_in
            self.outbox.context_provider = self.memory.references
            self.outbox.on_sent = self.on_sent
            self.context = ContextBuilder(self)
            self.models.decision_offer = self.context.decision_offer
            self.agent = AgentLoop(self)
            self.scheduler = Coordinator(self)
            self.outbox.on_stale_drafts = self.scheduler.replies.withdraw_in
            self.memory.on_stale_drafts = self.scheduler.replies.withdraw_in
            self.memory.forget_sources_in = self.scheduler.replies.forget_sources_in
            self.recovery = RecoveryService(self)
            self.remote_jobs = RemoteJobs(self)
            self.plugins.remote_jobs = self.remote_jobs
            self.plugins.register(life_plugin(self.scheduler))
            self.plugins.register(plans_plugin(self.plans))
            self.plugins.register(relationships_plugin(self.relationships))
            self.plugins.register(affect_plugin(self.affect))
            self.plugins.register(outreach_plugin(self.outreach))
            self.plugins.register(curiosity_plugin(self.curiosity))
            directory = self.plugins.register_feature(directory_plugin(self.plugins))
            self.plugins.directory_id = directory
            self.plugins.directory_tools = {
                t.name: f"{directory}__{t.name}" for t in self.plugins.plugins[directory].tools
            }
            self.browser = BrowserWorkspace(self, data_dir / "browser-profiles")
            try:
                self.config.get("browser")
            except NotFound:
                self.config.put("browser", BrowserSettings().model_dump(), 0)
            browser = self.plugins.register_feature(browser_plugin(self.browser))
            self.browser.capture_tool = browser + "__capture"
            self.browser.recover_known()
            self.journal = JournalService(self)
            self.plugins.register(journal_plugin(self.journal))
            self.tool_history = ToolHistory(self)
            self.plugins.receipt_reader = self.plugins.register_feature(self.tool_history.plugin())
            self.plugins.core = frozenset(self.plugins.plugins)
            try:
                self.config.get("mcp")
            except NotFound:
                self.config.put("mcp", McpSettings().model_dump(), 0)
            self.mcp = McpManager(self)
            self.plugins.restore_methods()
            self.plugins.discover_local(data_dir / "plugins", data_dir / "skills")
            self.plugins.discover_installed()
            self.body.sync()
            for adapter in self.channels.adapters.values():
                adapter.recover()
            self.scheduler.replies.recover_forgotten()
            self.memory_index.recover()
        except BaseException:
            if hasattr(self, "db"):
                self.db.close()
            self.instance_lock.release()
            raise

    def assert_context(self, activity_id: str, refs: list[dict] | None = None) -> None:
        with self.db.read() as tx:
            self.assert_context_in(tx, activity_id, refs)

    def assert_context_in(self, tx, activity_id: str, refs: list[dict] | None = None) -> None:
        self.memory._assert_context(tx, activity_id, refs)
        self.scheduler.assert_context(activity_id)

    def notify(self) -> None:
        self._changed.set()
        if hasattr(self, "remote_jobs"):
            self.remote_jobs.changed.set()
        if hasattr(self, "channels"):
            self.channels.notify()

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
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(self.scheduler.run())
            for adapter in self.channels.adapters.values():
                tasks.create_task(adapter.run())
            tasks.create_task(self.remote_jobs.run())

    def stop(self) -> None:
        self._stopped = True
        self.remote_jobs.stop()
        self.notify()

    def close(self) -> None:
        try:
            self.browser.close()
        finally:
            try:
                self.db.close()
            finally:
                self.instance_lock.release()

    def audit(self, limit: int = 100) -> list[dict]:
        with self.db.read() as tx:
            rows = tx.execute(
                "SELECT * FROM audit ORDER BY seq DESC LIMIT ?", (max(1, min(limit, 500)),)
            )
            items = []
            for row in rows:
                data = json.loads(row["data"])
                if row["event_type"] in ("sleep.requested", "sleep.entered"):
                    data = self.lifecycle.sleep_details_in(tx, data)
                items.append(dict(row) | {"data": data})
            return items
