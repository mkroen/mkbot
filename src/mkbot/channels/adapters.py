"""网页聊天内置。外部平台适配器以独立插件形式按需装配，各自拥有账号、收件和投递任务。"""

import re
from importlib.metadata import entry_points

from mkbot.domain.errors import NotFound


def installed_adapters():
    """仅从已安装的 `mkbot.channels` 入口点动态发现外部渠道插件。"""
    entries = sorted(entry_points(group="mkbot.channels"), key=lambda item: item.name)
    return tuple(entry.load() for entry in entries)


class ChannelAdapters:
    def __init__(self, kernel, types):
        self.kernel = kernel
        self.adapters = {}
        for adapter_type in types:
            key = adapter_type.id
            if key == "internal" or not re.fullmatch(r"[a-z][a-z0-9_]{0,39}", key):
                raise ValueError(f"无效的外部渠道标识 {key}")
            if key in self.adapters:
                raise ValueError(f"重复的渠道适配器 {key}")
            try:
                kernel.config.get(adapter_type.config_key)
            except NotFound:
                kernel.config.put(
                    adapter_type.config_key, adapter_type.settings_type().model_dump(mode="json"), 0
                )
            self.adapters[key] = adapter_type(kernel)

    def get(self, key):
        if key not in self.adapters:
            raise NotFound(f"未装配渠道 {key}")
        return self.adapters[key]

    def inventory(self):
        return [
            {
                "id": adapter.id,
                "title": adapter.title,
                "config_key": adapter.config_key,
                "enabled": adapter.config()[0].enabled,
                "receives": list(adapter.receives),
                "sends": list(adapter.sends),
                "config_schema": adapter.settings_type.model_json_schema(),
                "status_path": getattr(adapter, "status_path", None),
            }
            for adapter in self.adapters.values()
        ]

    def media_binding(self, conversation_id, reference):
        """按原会话路由将延迟附件下载委托回所属渠道插件。"""
        rows = self.kernel.db.rows(
            "SELECT channel FROM channel_routes WHERE id=?", (conversation_id,)
        )
        adapter = self.adapters.get(rows[0]["channel"]) if rows else None
        factory = getattr(adapter, "incoming_media", None)
        if not factory:
            raise NotFound("此会话没有可处理该附件的渠道适配器")
        return factory(*reference)

    def resolve_attachments_in(self, tx, audience, event_id, attachments):
        """将未落库或插件专属格式的附件描述交给所属渠道插件还原。"""
        if not attachments:
            return attachments
        row = tx.execute("SELECT channel FROM channel_routes WHERE id=?", (audience,)).fetchone()
        adapter = self.adapters.get(row["channel"]) if row else None
        resolver = getattr(adapter, "resolve_attachments_in", None)
        if resolver is None:
            return attachments
        return resolver(tx, audience, event_id, attachments)

    def on_source_forgotten_in(self, tx, source_id):
        """来源被遗忘时通知各外部渠道插件清理自有待取媒体等状态。"""
        for adapter in self.adapters.values():
            hook = getattr(adapter, "on_source_forgotten_in", None)
            if hook is not None:
                hook(tx, source_id)

    def on_events_finalized_in(self, tx, event_ids):
        """来信完成审阅或过期时通知各外部渠道插件收尾待拉取资源。"""
        if not event_ids:
            return
        for adapter in self.adapters.values():
            hook = getattr(adapter, "on_events_finalized_in", None)
            if hook is not None:
                hook(tx, event_ids)

    def inbox_voice_records_in(self, tx, event_ids):
        """聚合各外部渠道插件为收件箱提供的语音处理状态。"""
        result = {}
        if not event_ids:
            return result
        for adapter in self.adapters.values():
            hook = getattr(adapter, "inbox_voice_records_in", None)
            if hook is not None:
                result.update(hook(tx, event_ids))
        return result

    def notify(self):
        for adapter in self.adapters.values():
            adapter.changed.set()

    def queued_in(self, tx, delivery_id):
        self.kernel.outreach.queued_in(tx, delivery_id)
        row = tx.execute(
            "SELECT r.channel FROM deliveries d JOIN channel_routes r ON r.id=d.conversation_id "
            "WHERE d.id=?",
            (delivery_id,),
        ).fetchone()
        if row and row["channel"] in self.adapters:
            self.adapters[row["channel"]].changed.set()

    async def prepare(self, activity):
        if activity["trigger_event_ids"] and activity["conversation_id"]:
            rows = self.kernel.db.rows(
                "SELECT channel FROM channel_routes WHERE id=?", (activity["conversation_id"],)
            )
            if rows and (adapter := self.adapters.get(rows[0]["channel"])):
                await adapter.prepare(activity)

    def outreach_block(self, route):
        if route["channel"] == "internal":
            return None
        adapter = self.adapters.get(route["channel"])
        return adapter.outreach_block(route) if adapter else "等待原渠道适配器接入"
