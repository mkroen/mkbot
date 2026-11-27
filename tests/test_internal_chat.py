import asyncio
import hashlib
import io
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
from mkbot.storage.database import encode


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


async def test_waking_batches_only_the_backlog_then_returns_to_one_internal_request(kernel, clock):
    chat = kernel.chat.create()["id"]

    def send(key, text):
        return kernel.chat.send(chat, ChatMessage(request_id=key, text=text))["id"]

    async def arrival():
        send("new", "醒来以后才到的新请求")
        return answer("收到前两条")

    provider = ScriptedProvider(arrival, answer("收到第三条"), answer("处理醒后的新请求"))
    model(kernel, provider)
    cfg = kernel.config.get("scheduler")
    kernel.config.put("scheduler", cfg["content"] | {"max_batch_events": 2}, cfg["revision"])
    wake = clock.now() + timedelta(minutes=30)
    kernel.lifecycle.request_sleep(SleepRequest(earliest_wake_at=wake, latest_wake_at=wake))
    one = send("long", "信的开头" + "甲" * 13000 + "信的最后一句")
    two = send("update", "刚才的要求有更新")
    three = send("last", "最后的睡前留言")
    clock.advance(seconds=1800)
    first = await kernel.scheduler.step()
    assert first["result"]["status"] == "completed"
    assert kernel.activities.get(first["activity_id"])["trigger_event_ids"] == [one, two]
    assert kernel.lifecycle.state()["phase"] == "waking"
    prompt = "\n".join(m.content for m in provider.requests[0].messages)
    assert "信的开头" in prompt and "［中段省略］" in prompt and "信的最后一句" in prompt

    clock.advance(seconds=2)
    second = await kernel.scheduler.step()
    assert kernel.activities.get(second["activity_id"])["trigger_event_ids"] == [three]
    assert kernel.lifecycle.state()["phase"] == "awake"
    assert all("醒来以后才到的新请求" not in m.content for m in provider.requests[1].messages)
    send("another", "另一条清醒时的请求")
    clock.advance(seconds=2)
    awake = await kernel.scheduler.step()
    assert len(kernel.activities.get(awake["activity_id"])["trigger_event_ids"]) == 1
    assert "另一条清醒时的请求" not in "\n".join(m.content for m in provider.requests[-1].messages)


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


def test_chat_route_discovery_matches_conversations_without_creating_one(tmp_path):
    token = "isolated-route-test-admin-token"
    with TestClient(create_app(tmp_path / "routes", token)) as client:
        route = "/api/chat/route"
        assert client.get(route).status_code == 401
        client.headers["Authorization"] = f"Bearer {token}"
        assert client.get(route).json() == {
            "model": None,
            "model_role": "planner",
            "supports_images": False,
            "supports_audio": False,
        }
        assert client.get("/api/chat/conversations").json() == []
        chat = client.post("/api/chat/conversations", json={}).json()["id"]
        general = {"model": "general", "provider": "primary", "prices": PRICES}
        reply = general | {"model": "reply-first", "supports_images": True}
        backup = general | {"model": "reply-backup", "supports_audio": True}
        for roles, assignments, expected in [
            ({"planner": [general]}, {}, ("planner", "general", False, False)),
            (
                {"planner": [general], "fast": [reply, backup]},
                {"chat": "fast"},
                ("fast", "reply-first", True, True),
            ),
            ({"fast": [reply]}, {"idle": "fast"}, ("planner", None, False, False)),
        ]:
            cfg = client.get("/api/config/models").json()
            response = client.put(
                "/api/config/models",
                json={
                    "expected_revision": cfg["revision"],
                    "content": cfg["content"] | {"roles": roles, "task_roles": assignments},
                },
            )
            assert response.is_success, response.text
            summary = client.get(route)
            assert "no-store" in summary.headers["cache-control"]
            fields = ("model_role", "model", "supports_images", "supports_audio")
            assert summary.json() == dict(zip(fields, expected, strict=True))
            snapshot = client.get(f"/api/chat/conversations/{chat}").json()
            assert all(snapshot[field] == value for field, value in summary.json().items())
        assert client.get("/api/model-calls").json() == []


async def test_long_current_internal_message_is_not_cut_at_four_thousand_characters(kernel):
    provider = ScriptedProvider(answer())
    model(kernel, provider)
    conversation = kernel.chat.create()["id"]
    content = "长文本内容" * 2000 + "结尾唯一标记"
    kernel.chat.send(conversation, ChatMessage(request_id="long", text=content))
    assert (await kernel.scheduler.step())["result"]["status"] == "completed"
    assert "结尾唯一标记" in "\n".join(item.content for item in provider.requests[0].messages)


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
