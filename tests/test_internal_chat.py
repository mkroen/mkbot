import asyncio
import hashlib
import io
import sqlite3
from datetime import timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image
from test_model_gateway import PRICES, ScriptedProvider, answer

from mkbot.api.app import create_app
from mkbot.channels.internal import ChatMessage
from mkbot.domain.errors import Conflict, NotFound
from mkbot.domain.models import InboundEvent, SleepRequest
from mkbot.models.contracts import Endpoint, ImageInput, Message, ModelRequest
from mkbot.models.http_chat import ChatCompletionProvider
from mkbot.runtime.kernel import Kernel
from mkbot.storage.database import (
    AGENT_SCHEMA,
    EXECUTION_SCHEMA,
    MEMORY_SCHEMA,
    PLANS_SCHEMA,
    RELATIONSHIP_SCHEMA,
    SCHEDULER_SCHEMA,
    SCHEMA,
    SCHEMA_VERSION,
    Database,
    encode,
)


def model(kernel, provider, *, vision=False):
    kernel.models.register("primary", provider)
    config = kernel.config.get("models")
    kernel.config.put(
        "models",
        config["content"]
        | {
            "roles": {
                "planner": [
                    {
                        "provider": "primary",
                        "model": "test",
                        "prices": PRICES,
                        "supports_images": vision,
                    }
                ]
            }
        },
        config["revision"],
    )


def png():
    stream = io.BytesIO()
    Image.new("RGB", (12, 8), "red").save(stream, "PNG")
    return stream.getvalue()


async def test_internal_chat_works_without_enabling_autonomous_or_external_chat(kernel, clock):
    provider = ScriptedProvider(answer("欢迎继续聊"))
    model(kernel, provider)
    conversation = kernel.chat.create()
    kernel.inbox.receive(
        InboundEvent(
            source="qq",
            external_id="outside",
            sender_id="bob",
            conversation_id="private:bob",
            text="这条外部来信暂不接取",
            occurred_at=clock.now(),
        )
    )
    kernel.chat.send(conversation["id"], ChatMessage(request_id="one", text="你好"))
    assert not kernel.scheduler.settings().enabled
    result = await kernel.scheduler.step()
    assert result["result"]["status"] == "completed"
    snapshot = kernel.chat.snapshot(conversation["id"])
    assert [row["role"] for row in snapshot["messages"]] == ["user", "assistant"]
    assert snapshot["messages"][1]["text"] == "欢迎继续聊"
    assert snapshot["activities"][0]["steps"] == 2
    assert kernel.outbox.list()[0]["receipt"]["channel"] == "internal"
    assert len(provider.requests) == 1
    assert kernel.scheduler.next_at() is None
    assert next(row for row in kernel.inbox.list() if row["source"] == "qq")["status"] == "pending"


async def test_follow_up_uses_delivered_history_without_mixing_conversations(kernel, clock):
    provider = ScriptedProvider(
        answer("第一项是柠檬茶，第二项是咖啡"), answer("选咖啡"), answer("新会话")
    )
    model(kernel, provider)
    first = kernel.chat.create()["id"]
    kernel.chat.send(first, ChatMessage(request_id="one", text="给我两个选项"))
    await kernel.scheduler.step()
    clock.advance(seconds=2)
    kernel.chat.send(first, ChatMessage(request_id="two", text="选你刚才说的第二项"))
    await kernel.scheduler.step()
    assert "第一项是柠檬茶，第二项是咖啡" in "\n".join(
        m.content for m in provider.requests[1].messages
    )
    clock.advance(seconds=2)
    other = kernel.chat.create()["id"]
    kernel.chat.send(other, ChatMessage(request_id="three", text="另一段对话"))
    await kernel.scheduler.step()
    assert "柠檬茶" not in "\n".join(m.content for m in provider.requests[2].messages)


async def test_invalidated_sent_reply_is_not_reintroduced_as_history(kernel, clock):
    provider = ScriptedProvider(answer("旧回复唯一内容"), answer("只用有效上下文"))
    model(kernel, provider)
    conversation = kernel.chat.create()["id"]
    kernel.chat.send(conversation, ChatMessage(request_id="one", text="开始"))
    first = await kernel.scheduler.step()
    kernel.memory.invalidate_context(first["activity_id"], "旧依据已遗忘")
    clock.advance(seconds=2)
    kernel.chat.send(conversation, ChatMessage(request_id="two", text="继续"))
    await kernel.scheduler.step()
    assert "旧回复唯一内容" not in "\n".join(m.content for m in provider.requests[-1].messages)


def test_message_retries_are_idempotent_and_do_not_change_bound_assets(kernel, clock):
    conversation = kernel.chat.create()["id"]
    asset = kernel.assets.store(conversation, "note.txt", b"a small note")
    message = ChatMessage(request_id="one", text="附件", asset_ids=[asset["id"]])
    first = kernel.chat.send(conversation, message)
    clock.advance(seconds=10)
    assert kernel.chat.send(conversation, message) == {"id": first["id"], "duplicate": True}
    assert len(kernel.chat.snapshot(conversation)["messages"]) == 1
    with pytest.raises(Conflict):
        kernel.chat.send(conversation, message.model_copy(update={"text": "不同内容"}))
    with pytest.raises(Conflict):
        kernel.chat.send(conversation, message.model_copy(update={"request_id": "two"}))


async def test_image_and_text_attachments_reach_the_shared_model_context(kernel):
    provider = ScriptedProvider(answer("已接收图文"))
    model(kernel, provider, vision=True)
    conversation = kernel.chat.create()["id"]
    image = kernel.assets.store(conversation, "sample.png", png())
    document = kernel.assets.store(conversation, "说明.md", "附件中的说明文字".encode())
    kernel.chat.send(
        conversation,
        ChatMessage(request_id="one", text="看图与说明", asset_ids=[image["id"], document["id"]]),
    )
    assert (await kernel.scheduler.step())["result"]["status"] == "completed"
    request = provider.requests[0]
    assert [image.asset_id for message in request.messages for image in message.images] == [
        image["id"]
    ]
    assert "附件中的说明文字" in "\n".join(message.content for message in request.messages)
    assert (
        "base64"
        not in kernel.activities.list()[0]["checkpoint"]["agent"]["messages"][-1]["content"]
    )


async def test_image_is_not_silently_sent_to_a_text_only_route(kernel):
    provider = ScriptedProvider(answer())
    model(kernel, provider)
    conversation = kernel.chat.create()["id"]
    image = kernel.assets.store(conversation, "sample.png", png())
    kernel.chat.send(conversation, ChatMessage(request_id="one", asset_ids=[image["id"]]))
    result = await kernel.scheduler.step()
    assert "supports_images" in result["result"]["reason"]
    assert kernel.scheduler.jobs()[0]["status"] == "held"
    assert provider.requests == [] and kernel.models.calls() == []


async def test_text_follow_up_can_use_text_route_after_an_earlier_image(kernel, clock):
    provider = ScriptedProvider(answer("已处理图片"), answer("改用文字继续"))
    model(kernel, provider, vision=True)
    conversation = kernel.chat.create()["id"]
    image = kernel.assets.store(conversation, "sample.png", png())
    kernel.chat.send(conversation, ChatMessage(request_id="one", asset_ids=[image["id"]]))
    await kernel.scheduler.step()
    config = kernel.config.get("models")
    config["content"]["roles"]["planner"][0]["supports_images"] = False
    kernel.config.put("models", config["content"], config["revision"])
    clock.advance(seconds=2)
    kernel.chat.send(conversation, ChatMessage(request_id="two", text="只用文字继续"))
    assert (await kernel.scheduler.step())["result"]["status"] == "completed"
    assert all(not message.images for message in provider.requests[-1].messages)


async def test_chat_completions_serializes_image_refs_as_image_url_parts():
    observed = []

    def handler(request):
        import json

        observed.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "图像结果"}}]})

    data_url = "data:image/png;base64,test-image"
    provider = ChatCompletionProvider(
        Endpoint(base_url="https://example.test/v1"),
        transport=httpx.MockTransport(handler),
        image_loader=lambda image: data_url,
    )
    await provider.complete(
        ModelRequest(
            model="vision",
            messages=[
                Message(role="user", content="描述图片", images=[ImageInput(asset_id="test")])
            ],
        )
    )
    content = observed[0]["messages"][0]["content"]
    assert content[0] == {"type": "text", "text": "描述图片"}
    assert content[1] == {"type": "image_url", "image_url": {"url": data_url, "detail": "auto"}}
    assert not observed[0]["stream"]


def test_upload_names_are_not_paths_and_assets_cannot_cross_conversations(kernel):
    first, second = kernel.chat.create()["id"], kernel.chat.create()["id"]
    asset = kernel.assets.store(first, "../../outside.html", b"<script>unsafe()</script>")
    assert asset["name"] == "outside.html" and asset["mime"] == "application/octet-stream"
    assert not (kernel.assets.root.parent / "outside.html").exists()
    with pytest.raises(NotFound):
        kernel.chat.send(second, ChatMessage(request_id="one", asset_ids=[asset["id"]]))
    assert kernel.chat.snapshot(second)["messages"] == []
    with pytest.raises(ValueError):
        kernel.assets.store(first, "broken.png", b"not a PNG")


@pytest.mark.parametrize("encoding", ["utf-8", "gb18030", "utf-16"])
async def test_common_chinese_text_file_encodings_are_preserved(kernel, encoding):
    provider = ScriptedProvider(answer())
    model(kernel, provider)
    conversation = kernel.chat.create()["id"]
    asset = kernel.assets.store(conversation, "说明.txt", "这是一份中文说明".encode(encoding))
    kernel.chat.send(conversation, ChatMessage(request_id="one", asset_ids=[asset["id"]]))
    assert (await kernel.scheduler.step())["result"]["status"] == "completed"
    assert "这是一份中文说明" in "\n".join(item.content for item in provider.requests[0].messages)


async def test_internal_chat_obeys_sleep_and_resumes_after_wake(kernel, clock):
    provider = ScriptedProvider(answer())
    model(kernel, provider)
    conversation = kernel.chat.create()["id"]
    wake = clock.now() + timedelta(hours=1)
    kernel.lifecycle.request_sleep(SleepRequest(earliest_wake_at=wake, latest_wake_at=wake))
    kernel.chat.send(conversation, ChatMessage(request_id="one", text="醒来再看"))
    assert (await kernel.scheduler.step())["status"] == "waiting"
    assert provider.requests == []
    clock.advance(seconds=3600)
    assert (await kernel.scheduler.step())["result"]["status"] == "completed"
    assert kernel.lifecycle.state()["phase"] == "awake"


async def test_internal_pause_waits_for_safe_boundary_and_resume_keeps_result(kernel, clock):
    entered, release = asyncio.Event(), asyncio.Event()

    async def delayed():
        entered.set()
        await release.wait()
        return answer("保存的响应")

    provider = ScriptedProvider(delayed)
    model(kernel, provider)
    conversation = kernel.chat.create()["id"]
    kernel.chat.send(conversation, ChatMessage(request_id="one", text="测试暂停"))
    task = asyncio.create_task(kernel.scheduler.step())
    await entered.wait()
    activity_id = kernel.scheduler.jobs()[0]["activity_id"]
    assert kernel.scheduler.request_pause(activity_id)["status"] == "pause_requested"
    release.set()
    assert (await task)["result"]["status"] == "paused"
    assert kernel.scheduler.jobs()[0]["status"] == "held"
    assert kernel.outbox.list() == []
    clock.advance(seconds=2)
    kernel.scheduler.resume(activity_id)
    assert (await kernel.scheduler.step())["result"]["status"] == "completed"
    assert len(provider.requests) == 1


async def test_internal_conversation_and_pending_message_survive_restart(tmp_path, clock):
    directory = tmp_path / "restart-chat"
    original = Kernel(directory, clock)
    conversation = original.chat.create()["id"]
    original.chat.send(conversation, ChatMessage(request_id="one", text="重启后接着处理"))
    original.close()
    recovered = Kernel(directory, clock)
    try:
        model(recovered, ScriptedProvider(answer()))
        assert (await recovered.scheduler.step())["result"]["status"] == "completed"
        assert len(recovered.chat.snapshot(conversation)["messages"]) == 2
    finally:
        recovered.close()


def test_internal_chat_api_auth_attachments_and_version_conflicts(tmp_path):
    token = "local-test-chat-token-0000000"
    with TestClient(create_app(tmp_path / "api", token)) as client:
        assert client.get("/api/chat/conversations").status_code == 401
        client.headers["Authorization"] = f"Bearer {token}"
        item = client.post("/api/chat/conversations", json={}).json()
        endpoint = f"/api/chat/conversations/{item['id']}"
        upload = client.post(endpoint + "/assets", params={"name": "photo.png"}, content=png())
        assert upload.status_code == 201
        asset = upload.json()
        assert client.get(endpoint + f"/assets/{asset['id']}").content == png()
        changed = client.put(
            endpoint, json={"title": "内部测试", "expected_version": item["version"]}
        )
        assert changed.status_code == 200
        assert (
            client.put(
                endpoint, json={"title": "旧版本", "expected_version": item["version"]}
            ).status_code
            == 409
        )
        client.headers.pop("Authorization")
        assert client.get(endpoint + f"/assets/{asset['id']}").status_code == 401
        assert (
            client.post(
                endpoint + "/messages", json={"request_id": "one", "text": "test"}
            ).status_code
            == 401
        )


async def test_long_current_internal_message_is_not_cut_at_four_thousand_characters(kernel):
    provider = ScriptedProvider(answer())
    model(kernel, provider)
    conversation = kernel.chat.create()["id"]
    content = "长文本内容" * 2000 + "结尾唯一标记"
    kernel.chat.send(conversation, ChatMessage(request_id="long", text=content))
    assert (await kernel.scheduler.step())["result"]["status"] == "completed"
    assert "结尾唯一标记" in "\n".join(item.content for item in provider.requests[0].messages)


def test_v7_migration_preserves_existing_data_and_delivery_time(tmp_path):
    filename = tmp_path / "version-seven.sqlite3"
    connection = sqlite3.connect(filename)
    connection.executescript(
        "\n".join(
            [
                SCHEMA,
                EXECUTION_SCHEMA,
                AGENT_SCHEMA,
                MEMORY_SCHEMA,
                SCHEDULER_SCHEMA,
                PLANS_SCHEMA,
                RELATIONSHIP_SCHEMA,
                "PRAGMA user_version=7;",
            ]
        )
    )
    connection.execute("INSERT INTO config_revisions VALUES('existing',1,'{}','2026-11-06')")
    connection.execute(
        "INSERT INTO deliveries(id,action_key,conversation_id,payload,status,"
        "created_at,updated_at) "
        "VALUES('old','old','private:alice','{}','sent','2026-11-06','2026-11-06')"
    )
    connection.commit()
    connection.close()
    database = Database(filename)
    try:
        assert database.rows("PRAGMA user_version")[0]["user_version"] == SCHEMA_VERSION
        assert database.rows("SELECT name FROM config_revisions")[0]["name"] == "existing"
        assert database.rows("SELECT sent_at FROM deliveries")[0]["sent_at"] == "2026-11-06"
        assert database.rows("SELECT * FROM chat_conversations") == []
    finally:
        database.close()


async def test_text_call_fingerprint_remains_compatible_with_pre_image_checkpoints(kernel):
    from test_model_gateway import MESSAGES, configured

    provider = ScriptedProvider(answer())
    activity = configured(kernel, provider)
    await kernel.models.call(activity, "one", "planner", MESSAGES)
    previous = {
        "role": "planner",
        "messages": [
            {
                "role": "user",
                "content": "你好",
                "tool_call_id": None,
                "tool_calls": [],
                "reasoning_content": None,
            }
        ],
        "tools": [],
        "max_output_tokens": 1024,
    }
    legacy_hash = hashlib.sha256(encode(previous).encode()).hexdigest()
    assert kernel.db.rows("SELECT fingerprint FROM model_calls")[0]["fingerprint"] == legacy_hash
    await kernel.models.call(activity, "one", "planner", MESSAGES)
    assert len(provider.requests) == 1


def test_local_sender_cannot_mark_an_external_conversation_delivered(kernel):
    item = kernel.outbox.enqueue("external", "private:qq", {"text": "外部消息"})
    with pytest.raises(Conflict):
        kernel.outbox.deliver_local(item["id"])
    assert kernel.outbox.get(item["id"])["status"] == "pending"


async def test_modified_image_stops_before_any_model_request(kernel):
    provider = ScriptedProvider(answer())
    model(kernel, provider, vision=True)
    conversation = kernel.chat.create()["id"]
    image = kernel.assets.store(conversation, "sample.png", png())
    kernel.chat.send(conversation, ChatMessage(request_id="one", asset_ids=[image["id"]]))
    (kernel.assets.root / image["id"]).write_bytes(b"changed")
    result = await kernel.scheduler.step()
    assert result["result"]["status"] == "paused"
    assert "附件内容已变化" in result["result"]["reason"]
    assert provider.requests == [] and kernel.models.calls() == []
