import pytest
from pydantic import ValidationError
from test_internal_chat import png
from test_model_gateway import PRICES, ScriptedProvider, answer
from test_plugins_agent import note_call
from test_scheduler import setting

from mkbot.assets.model_media import reading_routes
from mkbot.channels.internal import ChatMessage
from mkbot.models.contracts import GatewaySettings, ModelReply, ProviderError, Usage, task_role
from mkbot.runtime.inbox_handling import message_handling


def test_task_role_defaults_are_independent_of_existing_plugin_groups():
    route = {"provider": "test", "model": "old", "prices": PRICES}
    old = {"roles": {"chat": [route], "memory": [route]}}
    assert task_role(old, "chat") == "planner"
    assert task_role(old, "memory_consolidation", "original") == "original"
    assert task_role(old, "perception") == "perception"
    assert task_role(old, "another-plugin-activity") == "planner"
    for assignment in (
        {"chat": "missing"},
        {"unknown_task": "chat"},
        {"vision": "chat"},
        {"hearing": "memory"},
    ):
        with pytest.raises(ValidationError):
            GatewaySettings.model_validate(old | {"task_roles": assignment})


def test_reader_uses_each_activitys_own_modalities_after_perception():
    config = {
        "roles": {
            "talk": [{"supports_images": True}],
            "work": [{"supports_audio": True}],
            "scan": [{"supports_images": True}],
        },
        "task_roles": {"chat": "talk", "plan": "work", "perception": "scan"},
    }
    assert reading_routes(config, "chat") == {"pdf": "scan", "image": "scan"}
    assert reading_routes(config) == reading_routes(config, "chat")
    assert reading_routes(config, "plan_step") == {"pdf": "scan", "image": "scan", "audio": "work"}
    config["task_roles"].update({"vision": "talk", "hearing": "work"})
    assert (
        reading_routes(config, "plan_step")
        == reading_routes(config)
        == {"pdf": "talk", "image": "talk", "audio": "work"}
    )


async def test_active_chat_keeps_route_and_image_after_model_assignment_changes(kernel, clock):
    async def switch_during_request():
        setting(kernel, "models", task_roles={"chat": "second"})
        return ModelReply(tool_calls=[note_call()])

    original = ScriptedProvider(switch_during_request, answer("第一版"))
    later = ScriptedProvider(answer("第二版"))
    kernel.models.register("a", original)
    kernel.models.register("b", later)
    setting(
        kernel,
        "models",
        roles={
            "first": [
                {"provider": "a", "model": "vision", "prices": PRICES, "supports_images": True}
            ],
            "second": [{"provider": "b", "model": "fast", "prices": PRICES}],
        },
        task_roles={"chat": "first"},
    )
    cid = kernel.chat.create()["id"]
    asset = kernel.assets.store(cid, "card.png", png())
    kernel.chat.send(cid, ChatMessage(request_id="image", text="看图", asset_ids=[asset["id"]]))
    assert kernel.chat.snapshot(cid)["supports_images"]
    await kernel.scheduler.step()
    assert any(m.images for m in original.requests[0].messages)
    clock.advance(seconds=10)
    kernel.chat.send(cid, ChatMessage(request_id="followup", text="再聊聊"))
    await kernel.scheduler.step()
    snapshot = kernel.chat.snapshot(cid)
    assert snapshot["model"] == "fast" and not snapshot["supports_images"]
    assert [m["text"] for m in snapshot["messages"] if m["role"] == "assistant"] == [
        "第一版",
        "第二版",
    ]
    newest, second, first = kernel.models.calls()
    assert [(c["activity_kind"], c["role"]) for c in (first, second, newest)] == [
        ("chat", "first"),
        ("chat", "first"),
        ("chat", "second"),
    ]
    assert first["route_revision"] == second["route_revision"] < newest["route_revision"]


async def test_explicit_reassignment_of_failed_chat_keeps_original_attempts(kernel, clock):
    first = ScriptedProvider(
        ProviderError(
            "rate_limit", retry_after_seconds=5, usage=Usage(input_tokens=0, output_tokens=0)
        )
    )
    second = ScriptedProvider(answer("已接回"))
    kernel.models.register("a", first)
    kernel.models.register("b", second)
    setting(
        kernel,
        "models",
        roles={
            "first": [{"provider": "a", "model": "one", "prices": PRICES}],
            "second": [{"provider": "b", "model": "two", "prices": PRICES}],
        },
        task_roles={"chat": "first"},
    )
    cid = kernel.chat.create()["id"]
    event = kernel.chat.send(cid, ChatMessage(request_id="one", text="请接回原消息"))
    aid = (await kernel.scheduler.step())["activity_id"]
    failed = kernel.models.calls()[0]
    assert failed["error_kind"] == "rate_limit"
    setting(kernel, "models", task_roles={"chat": "second"})
    kernel.scheduler.resume(aid, models_revision=kernel.config.get("models")["revision"])
    clock.advance(seconds=90)
    assert (await kernel.scheduler.step())["result"]["status"] == "completed"
    retry, original = kernel.models.calls()
    assert retry["activity_id"] == original["activity_id"] == aid
    assert retry["request_key"] == original["request_key"]
    assert (retry["role"], retry["attempt"]) == ("second", 2)
    assert len(kernel.outbox.list()) == 1
    calls = message_handling(kernel, event["id"])["chat_calls"]
    assert calls["total"] == 2
    assert [(c["role"], c["status"], c["round"], c["attempt"]) for c in calls["items"]] == [
        ("second", "succeeded", 1, 2),
        ("first", "failed", 1, 1),
    ]
