"""内部聊天渠道：复用收件、协调器、活动与 Outbox，不另起模型循环。"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Literal
from uuid import uuid4

from pydantic import Field

from mkbot.assets import synthesis
from mkbot.assets.model_media import chat_media_routing, reading_routes
from mkbot.assets.service import MAX_IMAGES, current_reader_access
from mkbot.channels import chat_quotes
from mkbot.channels.chat_previews import ChatPreviews
from mkbot.channels.reply_speech import ReplySpeech, speech_route
from mkbot.domain.errors import (
    AdmissionDenied,
    Conflict,
    ContextInvalidated,
    NotFound,
    ObsoleteChatRequest,
    StaleMemoryContext,
)
from mkbot.domain.models import InboundEvent, StrictModel
from mkbot.models.contracts import task_role
from mkbot.runtime.activities import stored_event_ids
from mkbot.runtime.clock import timestamp

if TYPE_CHECKING:
    from mkbot.runtime.kernel import Kernel


class ChatMessage(StrictModel):
    request_id: str = Field(min_length=1, max_length=80)
    text: str = Field(default="", max_length=32_000)
    attention: Literal["direct", "ordinary"] = "direct"
    asset_ids: list[str] = Field(default_factory=list, max_length=8)
    reply_to: str | None = Field(
        default=None, max_length=250, pattern=r"^(event|delivery):[^\s/]+$"
    )


class ConversationEdit(StrictModel):
    title: str = Field(min_length=1, max_length=100)
    expected_version: int = Field(ge=1)


def chat_route_summary(models: dict) -> dict:
    role = task_role(models, "chat")
    routes = models.get("roles", {}).get(role, [])
    return {
        "model_role": role,
        "model": routes[0]["model"] if routes else None,
        "supports_images": any(route.get("supports_images") for route in routes),
        "supports_audio": any(route.get("supports_audio") for route in routes),
    }


class InternalChat:
    def __init__(self, kernel: Kernel) -> None:
        self.previews = ChatPreviews(kernel)
        self.k, self.db, self.clock = kernel, kernel.db, kernel.clock
        self.model_speech = ReplySpeech(self)

    def create(self, title: str = "新对话") -> dict:
        title = title.strip() or "新对话"
        if len(title) > 100:
            raise ValueError("会话名称最多 100 字符")
        identifier, now = "internal:" + str(uuid4()), timestamp(self.clock.now())
        with self.db.transaction() as tx:
            tx.execute(
                "INSERT INTO chat_conversations(id,title,created_at,updated_at) VALUES(?,?,?,?)",
                (identifier, title, now, now),
            )
        return self.get(identifier)

    def get(self, conversation_id: str) -> dict:
        rows = self.db.rows("SELECT * FROM chat_conversations WHERE id=?", (conversation_id,))
        if not rows:
            raise NotFound("内部会话不存在")
        return rows[0]

    def list(self) -> list[dict]:
        return self.db.rows(
            "SELECT * FROM chat_conversations ORDER BY updated_at DESC,rowid DESC LIMIT 200"
        )

    def edit(self, conversation_id: str, edit: ConversationEdit) -> dict:
        if not edit.title.strip():
            raise ValueError("会话名称不能为空")
        with self.db.transaction() as tx:
            changed = tx.execute(
                "UPDATE chat_conversations SET title=?,version=version+1,updated_at=? "
                "WHERE id=? AND version=?",
                (
                    edit.title.strip(),
                    timestamp(self.clock.now()),
                    conversation_id,
                    edit.expected_version,
                ),
            ).rowcount
            if not changed:
                raise Conflict("会话版本已变化，请刷新后重试")
        return self.get(conversation_id)

    def send(self, conversation_id: str, message: ChatMessage) -> dict:
        self.get(conversation_id)
        if not message.text.strip() and not message.asset_ids:
            raise ValueError("请输入消息或选择附件")
        if len(set(message.asset_ids)) != len(message.asset_ids):
            raise ValueError("同一附件不能在一条消息中重复添加")
        external_id = conversation_id + "/" + message.request_id
        with self.db.transaction() as tx:
            previous = tx.execute(
                "SELECT id,payload FROM events WHERE source='internal-console' AND external_id=?",
                (external_id,),
            ).fetchone()
            if previous:
                payload = json.loads(previous["payload"])
                if (
                    payload["text"] != message.text
                    or [x["id"] for x in payload["attachments"]] != message.asset_ids
                    or payload.get("reply_to") != message.reply_to
                    or payload.get("attention", "direct") != message.attention
                ):
                    raise Conflict("相同发送请求不能更改消息、发送方式、附件或引用")
                return {"id": previous["id"], "duplicate": True}
            if message.reply_to and not chat_quotes.preview_in(
                self.k, tx, conversation_id, message.reply_to
            ):
                raise NotFound("这条消息已无法在本会话引用")
            assets = [self.k.assets.get(key, conversation_id) for key in message.asset_ids]
            if any(item["source_ref"] for item in assets):
                raise Conflict("附件已经用于其他消息，请重新上传")
            if sum(item["vision"] for item in assets) > MAX_IMAGES:
                raise ValueError("一条消息最多发送 4 张供模型读取的图片")
            event = InboundEvent(
                source="internal-console",
                external_id=external_id,
                conversation_id=conversation_id,
                sender_id="operator",
                directed=message.attention == "direct",
                text=message.text,
                occurred_at=self.clock.now(),
                attachments=[
                    self.k.assets.describe(item["id"], conversation_id) for item in assets
                ],
            )
            result = self.k.inbox.receive_in(
                tx, event, reply_to=message.reply_to, ordinary=message.attention == "ordinary"
            )
            tx.executemany(
                "UPDATE assets SET source_ref=? WHERE id=?",
                [("event:" + result["id"], item["id"]) for item in assets],
            )
            suggested = (
                message.text.strip().splitlines() or [assets[0]["name"] if assets else "新对话"]
            )[0][:40]
            tx.execute(
                "UPDATE chat_conversations SET "
                "title=CASE WHEN title='新对话' THEN ? ELSE title END,"
                "version=version+1,updated_at=? WHERE id=?",
                (suggested, timestamp(self.clock.now()), conversation_id),
            )
        self.k.notify()
        return result

    def has_work(self) -> bool:
        return bool(
            self.db.rows(
                "SELECT 1 FROM events e JOIN chat_conversations c ON c.id=e.conversation_id "
                "JOIN inbox i ON i.event_id=e.id LEFT JOIN inbox_leases l ON l.event_id=e.id "
                "WHERE l.event_id IS NULL AND i.status IN ('pending','deferred') "
                "UNION ALL SELECT 1 FROM scheduler_jobs j JOIN activities a ON a.id=j.activity_id "
                "JOIN chat_conversations c ON c.id=a.conversation_id "
                "WHERE j.status IN ('ready','yielded','waiting') "
                "UNION ALL SELECT 1 FROM deliveries d "
                "JOIN chat_conversations c ON c.id=d.conversation_id "
                "WHERE d.status='pending' LIMIT 1"
            )
        )

    def deliver(self) -> None:
        """本地投递只提交数据库状态；没有远端副作用，也无需另起投递 Worker。"""
        state = self.k.lifecycle.state()
        if state["paused"] or state["phase"] == "sleeping":
            return
        for row in self.db.rows(
            "SELECT d.id FROM deliveries d JOIN chat_conversations c ON c.id=d.conversation_id "
            "WHERE d.status='pending' ORDER BY d.created_at,d.rowid LIMIT 50"
        ):
            try:
                self.k.outbox.deliver_local(row["id"])
            except AdmissionDenied:
                # 主动联系可能等待安静时段或发送额度；保留同一草稿。
                continue
            except (StaleMemoryContext, ObsoleteChatRequest):
                # 投递入口已撤回草稿，并核对原请求能否接回调度。
                continue
            except ContextInvalidated:
                item = self.k.outbox.get(row["id"])
                if item["activity_id"]:
                    self.k.memory.invalidate_context(item["activity_id"], "本地投递前来源已失效")

    def quote_options(self, conversation_id, *, query="", before=None, limit=20):
        self.get(conversation_id)
        with self.db.read() as tx:
            return chat_quotes.options_in(
                self.k, tx, conversation_id, query=query, before=before, limit=limit
            )

    def quote_original(self, conversation_id, ref):
        self.get(conversation_id)
        with self.db.read() as tx:
            item = chat_quotes.preview_in(self.k, tx, conversation_id, ref, full=True)
            if item is None:
                raise NotFound("这条消息已无法在本会话引用")
            return item

    def _spoken_text_in(self, tx, conversation_id, ref):
        item = chat_quotes.preview_in(self.k, tx, conversation_id, ref, full=True)
        if item and item["role"] == "assistant" and item["text"].strip():
            return item["text"]
        return None

    def _media_plugins_in(self, tx, conversation_id, models):
        active = self.k.plugins.active_in(tx, conversation_id)
        if speech_route(models):
            return "reader" in active, None, None
        plugin, binding = active.get(models.get("playback_plugin", "reader"), (None, None))
        return "reader" in active, plugin.read_aloud if plugin else None, binding

    def spoken_reply(self, conversation_id, delivery_id, *, start=0, version=None):
        self.get(conversation_id)
        ref = "delivery:" + delivery_id
        with self.db.read() as tx:
            text = self._spoken_text_in(tx, conversation_id, ref)
            _, voice, binding = self._media_plugins_in(
                tx, conversation_id, self.k.config.get("models")["content"]
            )
        if text is None:
            raise NotFound("这条回复已无法在本会话朗读")
        if not voice:
            raise synthesis.VoiceUnavailable("当前会话没有启用网页朗读插件")
        current = synthesis.version(text)
        if version is not None and current != version:
            raise Conflict("回复正文已变化，请重新开始朗读")
        part, end = synthesis.passage(text, start)
        audio = voice(part)
        # 合成期间允许其他事务更正或遗忘原件。返回音频前再次核对正文与当前用途。
        with self.db.read() as tx:
            latest = self._spoken_text_in(tx, conversation_id, ref)
            _, current_voice, current_binding = self._media_plugins_in(
                tx, conversation_id, self.k.config.get("models")["content"]
            )
        if latest is None:
            raise NotFound("这条回复已无法在本会话朗读")
        if latest != text:
            raise Conflict("回复正文已变化，请重新开始朗读")
        if not current_voice or current_binding != binding:
            raise Conflict("朗读插件已变化，请重新开始朗读")
        return audio, end, len(text), current

    def snapshot(
        self,
        conversation_id: str,
        *,
        limit: int = 100,
        quote: str | None = None,
        speech: str | None = None,
    ) -> dict:
        conversation = self.get(conversation_id)
        limit = max(1, min(limit, 500))
        incoming = self.db.rows(
            "SELECT e.id,e.payload,e.received_at,i.status,i.decision,i.reason,i.revisit_at,"
            "NOT EXISTS (SELECT 1 FROM memory_suppression "
            "WHERE source_id='event:'||e.id) AS usable,"
            "json_array_length(d.payload,'$.overrides') AS separate_reviews,"
            "(SELECT min(seq) FROM audit WHERE entity_id=e.id "
            "AND event_type='inbox.received') AS seq "
            "FROM events e JOIN inbox i ON i.event_id=e.id "
            "LEFT JOIN activity_decisions d ON d.activity_id=i.review_activity_id "
            "AND d.kind='chat' AND d.status='applied' "
            "WHERE e.conversation_id=? "
            "ORDER BY e.received_at DESC,e.rowid DESC LIMIT ?",
            (conversation_id, limit),
        )
        messages = []
        for row in incoming:
            payload = json.loads(row["payload"])
            messages.append(
                {
                    "id": "event:" + row["id"],
                    "role": "user",
                    **(
                        {"attention": "ordinary"}
                        if row["usable"] and payload.get("attention") == "ordinary"
                        else {}
                    ),
                    **({"source_forgotten": True} if not row["usable"] else {}),
                    **(
                        {"reply_to": payload["reply_to"] if row["usable"] else None}
                        if payload.get("reply_to")
                        else {}
                    ),
                    "text": payload["text"],
                    "attachments": [current_reader_access(item) for item in payload["attachments"]],
                    "at": row["received_at"],
                    "sequence": row["seq"] or 0,
                    "status": row["status"],
                    "decision": row["decision"],
                    "reason": row["reason"],
                    **({"reviewed_separately": True} if row["separate_reviews"] else {}),
                    **({"revisit_at": row["revisit_at"]} if row["revisit_at"] else {}),
                }
            )
        for row in self.db.rows(
            "SELECT d.*, (SELECT max(seq) FROM audit WHERE entity_id=d.id "
            "AND event_type IN ('delivery.settled','delivery.local_sent')) AS seq "
            "FROM deliveries d WHERE conversation_id=? AND status='sent' "
            "ORDER BY sent_at DESC,rowid DESC LIMIT ?",
            (conversation_id, limit),
        ):
            payload = json.loads(row["payload"])
            messages.append(
                {
                    "id": "delivery:" + row["id"],
                    "role": "assistant",
                    "text": payload.get("text", "内容已从可用上下文中移除"),
                    "can_read_aloud": isinstance(payload.get("text"), str)
                    and bool(payload["text"].strip()),
                    "attachments": self.k.assets.delivered_attachments(
                        conversation_id, payload.get("attachments", [])
                    ),
                    "at": row["sent_at"] or row["updated_at"],
                    "sequence": row["seq"] or 0,
                    "status": "sent",
                    "activity_id": row["activity_id"],
                    "plan_change": self.k.plans.changes.chat_action(row["id"], conversation_id),
                    "commitment": self.k.commitments.chat_action(row["id"], conversation_id),
                }
            )
        visible = sorted(messages, key=lambda item: (item["at"], item["sequence"]))[-limit:]
        refs = {m["reply_to"] for m in visible if m.get("reply_to")}
        if quote:
            refs.add(quote)
        model_settings = self.k.config.get("models")["content"]
        native_voice = speech_route(model_settings)
        with self.db.read() as tx:
            reader_enabled, voice, _ = self._media_plugins_in(tx, conversation_id, model_settings)
            for message in visible:
                if message.get("can_read_aloud"):
                    message["can_read_aloud"] = bool(
                        native_voice or voice
                    ) and chat_quotes.message_allowed_in(
                        self.k, tx, conversation_id, message["id"], message["activity_id"]
                    )
                    if native_voice and message["can_read_aloud"]:
                        message["speech_mode"] = "model"
            previews = {
                ref: chat_quotes.preview_in(self.k, tx, conversation_id, ref) for ref in refs
            }
            if speech:
                text = self._spoken_text_in(tx, conversation_id, speech)
                speech_version = (
                    (native_voice.version(text) if native_voice else synthesis.version(text))
                    if text is not None and (native_voice or voice)
                    else None
                )
        for message in visible:
            if "reply_to" in message:
                message["quote"] = previews.get(message.pop("reply_to"))
        replies = [m for m in visible if m["role"] == "assistant" and m["activity_id"]]
        citations = self.k.reading.citations(
            conversation_id, [m["id"].removeprefix("delivery:") for m in replies]
        )
        for message in replies:
            if message["id"] in citations:
                message["reading_sources"] = citations[message["id"]]
        activities = []
        model_calls = self.k.models.calls(500)
        for row in self.db.rows(
            "SELECT a.*,j.status AS scheduler_status,j.reason FROM activities a "
            "LEFT JOIN scheduler_jobs j ON j.activity_id=a.id WHERE a.conversation_id=? "
            "AND a.kind NOT IN ('long_term_goal','memory_consolidation','reply_speech') ORDER BY "
            "a.created_at DESC,a.rowid DESC LIMIT 30",
            (conversation_id,),
        ):
            checkpoint = json.loads(row["checkpoint"]).get("agent", {})
            activities.append(
                {
                    "id": row["id"],
                    "status": row["status"],
                    "scheduler_status": row["scheduler_status"],
                    "reason": checkpoint.get("stopped_reason") or row["reason"],
                    "pause_requested": bool(row["pause_requested"]),
                    "steps": self.db.rows(
                        "SELECT count(*) AS n FROM run_steps WHERE root_id=? AND step_key LIKE ?",
                        (row["root_id"], row["id"] + ":%"),
                    )[0]["n"],
                    "trigger_event_ids": stored_event_ids(self.db, row),
                    "model_calls": [
                        call for call in model_calls if call["activity_id"] == row["id"]
                    ],
                    "tools": self.db.rows(
                        "SELECT tool,status,started_at,finished_at FROM tool_calls "
                        "WHERE activity_id=? "
                        "ORDER BY started_at,rowid",
                        (row["id"],),
                    ),
                }
            )
        native = reading_routes(model_settings, "chat")
        local = model_settings.get("local_media_fallback", True)
        mixed = chat_media_routing(model_settings, images=True, audio=True)
        return {
            "conversation": conversation,
            "character_name": str(self.k.config.get("persona")["content"].get("name") or "mkbot")[
                :80
            ],
            "messages": visible,
            **({"selected_quote": previews.get(quote)} if quote else {}),
            **({"speech_version": speech_version} if speech else {}),
            "activities": activities,
            "state": self.k.lifecycle.state(),
            **chat_route_summary(model_settings),
            "image_perception_role": chat_media_routing(
                model_settings, images=True, audio=False
            ).images,
            "audio_perception_role": mixed.audio,
            "mixed_image_perception_role": mixed.images,
            "reader_inputs": {
                kind: (native.get(kind) or ("local" if local else None)) if reader_enabled else None
                for kind in ("pdf", "audio")
            },
            "reader_enabled": reader_enabled,
        }
