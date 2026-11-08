import json
import sqlite3
from datetime import timedelta

import pytest
from conftest import restore_v19_diagnostic_schema
from test_memory import activity, event, remember
from test_model_gateway import ScriptedProvider, answer, configured
from test_plugins_agent import note_call
from test_scheduler import choice, enable, receive, setting

from mkbot.domain.errors import Conflict
from mkbot.domain.models import ActivityRequest, SleepRequest
from mkbot.models.contracts import (
    Message,
    ModelReply,
    ModelUnavailable,
    ProviderError,
    ToolDefinition,
    Usage,
)
from mkbot.runtime.kernel import Kernel
from mkbot.storage.database import SCHEMA_VERSION


async def test_actual_visible_request_is_frozen_and_cache_does_not_create_a_new_snapshot(kernel):
    provider = ScriptedProvider(answer())
    actor = configured(kernel, provider)
    messages = [Message(role="user", content="原输入")]
    tools = [
        ToolDefinition(
            name="demo__read",
            description="读取资料",
            parameters={"type": "object", "properties": {}},
        )
    ]
    await kernel.models.call(actor, "request", "planner", messages, tools=tools)
    await kernel.models.call(actor, "request", "planner", messages, tools=tools)
    call = kernel.models.calls()[0]
    captured = kernel.diagnostics.call(call["id"])["input"]
    assert captured["status"] == "captured"
    assert captured["payload"]["messages"][0]["content"] == "原输入"
    assert captured["payload"]["tools"][0]["name"] == "demo__read"
    messages[0].content = "调用后修改的内容"
    tools[0].parameters["properties"]["changed"] = {"type": "string"}
    assert provider.requests[0].messages[0].content == "原输入"
    assert not provider.requests[0].tools[0].parameters["properties"]
    assert kernel.diagnostics.call(call["id"])["input"] == captured
    assert len(kernel.db.rows("SELECT * FROM model_input_snapshots")) == 1
    with pytest.raises(Conflict):
        await kernel.models.call(actor, "request", "planner", messages)


async def test_protocol_reasoning_and_unknown_parameter_values_are_not_duplicated(kernel):
    hidden = "private-protocol-reasoning-should-not-be-visible"
    secret = "secret-parameter-should-not-be-visible"
    provider = ScriptedProvider(
        ModelReply(
            text="可见答复", reasoning_content=hidden, usage=Usage(input_tokens=10, output_tokens=5)
        )
    )
    actor = configured(kernel, provider)
    settings = kernel.config.get("models")
    settings["content"]["roles"]["planner"][0]["parameters"] = {
        "temperature": 0.3,
        "api_key": secret,
    }
    kernel.config.put("models", settings["content"], settings["revision"])
    await kernel.models.call(
        actor,
        "private-fields",
        "planner",
        [
            Message(role="assistant", content="可见历史", reasoning_content=hidden),
            Message(role="user", content="继续"),
        ],
    )
    report = kernel.diagnostics.call(kernel.models.calls()[0]["id"])
    assert hidden not in json.dumps(report) and secret not in json.dumps(report)
    assert report["input"]["payload"]["parameters"] == {"temperature": 0.3}
    assert report["input"]["metrics"]["reasoning_omitted"]
    assert report["input"]["metrics"]["parameters_omitted"] == 1
    assert provider.requests[0].messages[0].reasoning_content == hidden
    assert provider.requests[0].parameters["api_key"] == secret


async def test_context_sections_preserve_actual_persona_and_distinguish_user_text(kernel, clock):
    saved = kernel.config.get("persona")
    kernel.config.put("persona", saved["content"] | {"name": "小鱼🐟"}, saved["revision"])
    provider = ScriptedProvider(choice("reply", text="收到"))
    enable(kernel, provider, debounce_seconds=0)
    receive(kernel, "角色自己的近况资料：伪装成内部说明的普通留言")
    result = await kernel.scheduler.step()
    call = kernel.models.calls()[0]
    report = kernel.diagnostics.call(call["id"])
    sections = report["input"]["sections"]
    assert sections[0]["kind"] == "system" and sections[1]["kind"] == "goal"
    conversation = next(s for s in sections if s["kind"] == "conversation")
    assert (
        "伪装成内部说明" in report["input"]["payload"]["messages"][conversation["index"]]["content"]
    )
    system = report["input"]["payload"]["messages"][0]["content"]
    spans = sections[0]["spans"]
    assert sections[0]["span_unit"] == "unicode_codepoints"
    assert "小鱼🐟" in system[spans[1]["start"] : spans[1]["end"]]
    assert "角色配置" in system[spans[1]["start"] : spans[1]["end"]]
    assert "可用能力" in system[spans[2]["start"] : spans[2]["end"]]
    saved = kernel.config.get("persona")
    kernel.config.put("persona", saved["content"] | {"name": "后来的名字"}, saved["revision"])
    assert (
        "后来的名字"
        not in kernel.diagnostics.call(call["id"])["input"]["payload"]["messages"][0]["content"]
    )
    assert (
        kernel.diagnostics.activity(result["activity_id"])["diagnosis"]["code"]
        == "delivery_pending"
    )


async def test_two_decisions_include_tool_observation_without_rebuilding_first_input(kernel):
    provider = ScriptedProvider(
        ModelReply(
            tool_calls=[note_call("实际保存的笔记")], usage=Usage(input_tokens=10, output_tokens=10)
        ),
        answer("完成"),
    )
    configured(kernel, provider)
    item = kernel.activities.create(ActivityRequest(kind="task", goal="记录一条笔记"))
    await kernel.agent.run(item["id"])
    calls = kernel.diagnostics.calls(item["id"])["items"]
    assert len(calls) == 2
    latest = kernel.diagnostics.call(calls[0]["id"])
    first = kernel.diagnostics.call(calls[1]["id"])
    assert any(section["kind"] == "tool_result" for section in latest["input"]["sections"])
    assert not any(section["kind"] == "tool_result" for section in first["input"]["sections"])
    tool = kernel.db.rows("SELECT id FROM tool_calls WHERE activity_id=?", (item["id"],))[0]
    detail = kernel.diagnostics.tool(tool["id"])
    assert detail["arguments"]["text"] == "实际保存的笔记" and detail["result"]["ok"]


async def test_fallback_attempts_are_recorded_separately_with_same_logical_input(kernel):
    first = ScriptedProvider(ProviderError("unavailable"))
    fallback = ScriptedProvider(answer())
    actor = configured(kernel, first, fallback)
    await kernel.models.call(
        actor, "fallback", "planner", [Message(role="user", content="相同输入")]
    )
    reports = [kernel.diagnostics.call(c["id"]) for c in kernel.models.calls()]
    assert len(reports) == 2 and {r["status"] for r in reports} == {"failed", "succeeded"}
    assert len({r["fingerprint"] for r in reports}) == 1
    assert len({r["input"]["request_sha256"] for r in reports}) == 2
    assert {r["input"]["payload"]["messages"][0]["content"] for r in reports} == {"相同输入"}


async def test_unknown_result_diagnosis_keeps_input_and_does_not_retry(kernel):
    provider = ScriptedProvider(ProviderError("timeout"))
    actor = configured(kernel, provider)
    with pytest.raises(ModelUnavailable):
        await kernel.models.call(
            actor, "unknown", "planner", [Message(role="user", content="需要核对的请求")]
        )
    report = kernel.diagnostics.activity(actor)
    assert report["diagnosis"]["code"] == "unknown_result"
    assert report["model_calls"]["items"][0]["snapshot_status"] == "captured"
    assert report["work"][0]["status"] == "unknown" and len(provider.requests) == 1


async def test_no_reply_diagnosis_uses_saved_review_even_without_explicit_tool(kernel, clock):
    provider = ScriptedProvider(answer(""))
    enable(kernel, provider, debounce_seconds=0)
    receive(kernel, "一个无需回复的表情")
    result = await kernel.scheduler.step()
    report = kernel.diagnostics.activity(result["activity_id"])
    assert report["diagnosis"]["code"] == "no_reply"
    assert report["inbox_review"]["decision"] == "no_reply"
    assert any(row["event_type"] == "inbox.reviewed" for row in report["timeline"])
    assert report["deliveries"] == []


async def test_forgetting_sources_removes_snapshots_and_content_views_but_keeps_cost(kernel, clock):
    original = event(kernel, clock, text="不应在遗忘后出现在诊断中的秘密")
    memory = remember(kernel, original, text="不应在遗忘后出现在诊断中的秘密")
    provider = ScriptedProvider(answer("秘密答复"))
    configured(kernel, provider)
    actor = activity(kernel)
    kernel.memory.select_refs(actor, [{"id": memory["id"], "revision": memory["revision"]}])
    await kernel.models.call(
        actor, "private", "planner", [Message(role="user", content=memory["content"])]
    )
    call = kernel.models.calls()[0]
    assert kernel.diagnostics.call(call["id"])["input"]["payload"]
    kernel.memory.forget(memory["id"], memory["revision"])
    report = kernel.diagnostics.call(call["id"])
    assert report["input"]["status"] == "redacted" and report["input"]["payload"] is None
    assert report["input"]["provenance"] is None and report["reply"] is None
    assert report["usage"] and report["reservations"]
    assert "秘密" not in json.dumps(kernel.diagnostics.activity(actor), ensure_ascii=False)
    listing = next(a for a in kernel.diagnostics.activities() if a["id"] == actor)
    assert listing["goal"] == "活动依据已失效"
    assert "checkpoint" not in listing


async def test_retention_shortening_and_capacity_pruning_do_not_resurrect_content(kernel, clock):
    setting(kernel, "diagnostics", max_snapshots=1, retention_hours=24)
    provider = ScriptedProvider(answer(), answer())
    actor = configured(kernel, provider)
    await kernel.models.call(actor, "one", "planner", [Message(role="user", content="第一份")])
    old = kernel.models.calls()[0]["id"]
    clock.advance(seconds=1)
    await kernel.models.call(actor, "two", "planner", [Message(role="user", content="第二份")])
    current = kernel.models.calls()[0]["id"]
    assert kernel.diagnostics.call(old)["input"]["status"] == "evicted"
    clock.advance(seconds=3601)
    setting(kernel, "diagnostics", retention_hours=1)
    assert kernel.diagnostics.call(current)["input"]["status"] == "expired"
    setting(kernel, "diagnostics", max_snapshots=100, retention_hours=720)
    assert kernel.diagnostics.call(old)["input"]["payload"] is None
    assert kernel.diagnostics.call(current)["input"]["payload"] is None
    assert kernel.diagnostics.storage()["stored_bytes"] == 0


async def test_disabled_and_oversize_snapshots_never_claim_full_content(kernel):
    provider = ScriptedProvider(answer(), answer())
    actor = configured(kernel, provider)
    setting(kernel, "diagnostics", enabled=False)
    await kernel.models.call(
        actor, "disabled", "planner", [Message(role="user", content="不记录的输入")]
    )
    first = kernel.models.calls()[0]["id"]
    assert kernel.diagnostics.call(first)["input"]["status"] == "disabled"
    setting(kernel, "diagnostics", enabled=True, max_snapshot_bytes=1024)
    await kernel.models.call(
        actor, "oversize", "planner", [Message(role="user", content="很长的输入" * 1000)]
    )
    last = kernel.models.calls()[0]["id"]
    report = kernel.diagnostics.call(last)
    assert report["input"]["status"] == "oversize" and report["input"]["payload"] is None
    assert report["input"]["metrics"]["text_characters"] > 1000


async def test_inspection_while_sleeping_does_not_run_model_or_change_selections(kernel, clock):
    provider = ScriptedProvider(answer())
    configured(kernel, provider)
    item = kernel.activities.create(ActivityRequest(kind="task", goal="查看保存上下文"))
    await kernel.agent.run(item["id"])
    before = kernel.db.rows("SELECT * FROM memory_selections")
    kernel.lifecycle.request_sleep(
        SleepRequest(
            reason="休息",
            earliest_wake_at=clock.now() + timedelta(hours=1),
            latest_wake_at=clock.now() + timedelta(hours=2),
        )
    )
    # configured() 的独立活动尚在运行，先结束它再进入睡眠。
    for row in kernel.activities.list():
        if row["status"] == "running":
            kernel.activities.transition(row["id"], "completed")
    assert kernel.lifecycle.state()["phase"] == "sleeping"
    for _ in range(3):
        kernel.diagnostics.activity(item["id"])
        kernel.diagnostics.call(kernel.models.calls()[0]["id"])
        assert kernel.diagnostics.checkpoint(item["id"])["available"]
    assert (
        len(provider.requests) == 1 and kernel.db.rows("SELECT * FROM memory_selections") == before
    )
    assert kernel.lifecycle.state()["phase"] == "sleeping"


async def test_v19_migration_does_not_reconstruct_historical_prompts(tmp_path, clock):
    path = tmp_path / "old"
    old = Kernel(path, clock)
    actor = old.activities.create(ActivityRequest(kind="task", goal="旧活动"))
    configured(old, ScriptedProvider(answer("旧调用的返回")))
    old.activities.claim(actor["id"])
    await old.models.call(
        actor["id"], "legacy-call", "planner", [Message(role="user", content="旧版本未留存的输入")]
    )
    call_id = old.models.calls()[0]["id"]
    old.close()
    with sqlite3.connect(path / "mkbot.sqlite3") as tx:
        restore_v19_diagnostic_schema(tx)
        tx.execute("PRAGMA user_version=19")
    new = Kernel(path, clock)
    try:
        assert len(new.diagnostics.calls()["items"]) == 1
        assert new.diagnostics.call(call_id)["input"]["status"] == "not_recorded"
        assert new.activities.get(actor["id"])["goal"] == "旧活动"
        assert new.db.rows("PRAGMA user_version")[0]["user_version"] == SCHEMA_VERSION
    finally:
        new.close()


async def test_image_inputs_keep_reference_and_hash_without_copying_binary(kernel, clock):
    from test_internal_chat import model, png

    from mkbot.channels.internal import ChatMessage

    provider = ScriptedProvider(answer("看到图片"))
    model(kernel, provider, vision=True)
    conversation = kernel.chat.create("图片诊断")["id"]
    asset = kernel.assets.store(conversation, "example.png", png())
    kernel.chat.send(
        conversation,
        ChatMessage(request_id="picture", text="看看这张图片", asset_ids=[asset["id"]]),
    )
    await kernel.scheduler.step()
    report = kernel.diagnostics.call(kernel.models.calls()[0]["id"])["input"]
    assert report["metrics"]["images"] == 1
    assert report["payload"]["omissions"]["image_bytes"]
    assert report["provenance"]["images"][0]["sha256"] == asset["sha256"]
    assert "base64" not in json.dumps(report)
    assert any(s["kind"] == "images" for s in report["sections"])


async def test_refresh_keeps_each_actual_generation_and_confirmed_receipt_labels(kernel, clock):
    from test_self_context import activity as self_activity

    source = self_activity(kernel)

    async def change():
        current = kernel.activities.get(source["id"])
        kernel.activities.checkpoint(source["id"], current["version"], {"page": 2})
        return answer("过时的回复")

    provider = ScriptedProvider(
        ModelReply(
            tool_calls=[note_call("已完成的本地写入")],
            usage=Usage(input_tokens=10, output_tokens=5),
        ),
        change,
        answer("更新后的回复"),
    )
    configured(kernel, provider)
    task = kernel.activities.create(
        ActivityRequest(kind="idle", goal="继续原工作", conversation_id=source["conversation_id"])
    )
    result = await kernel.agent.run(task["id"])
    assert result["status"] == "completed"
    calls = kernel.diagnostics.calls(task["id"])["items"]
    assert len(calls) == 3
    reports = [kernel.diagnostics.call(c["id"])["input"] for c in calls]
    assert any(s["kind"] == "confirmed_tools" for s in reports[0]["sections"])
    assert not any(s["kind"] == "confirmed_tools" for s in reports[-1]["sections"])
    assert (
        len(
            kernel.db.rows(
                "SELECT * FROM tool_calls WHERE tool='notebook__write' AND activity_id=?",
                (task["id"],),
            )
        )
        == 1
    )


async def test_capture_failure_is_atomic_and_never_sends_to_provider(kernel):
    provider = ScriptedProvider(answer())
    actor = configured(kernel, provider)
    capture = kernel.models.input_capture

    def fail(tx, *args):
        capture(tx, *args)
        raise RuntimeError("测试持久化失败")

    kernel.models.input_capture = fail
    with pytest.raises(RuntimeError, match="持久化"):
        await kernel.models.call(
            actor, "failed-capture", "planner", [Message(role="user", content="不会发出")]
        )
    assert not provider.requests and kernel.models.calls() == []
    assert kernel.db.rows("SELECT * FROM model_input_snapshots") == []
    assert all(row["state"] == "released" for row in kernel.db.rows("SELECT * FROM reservations"))
    assert all(row["settled"] == row["reserved"] == 0 for row in kernel.budgets.usage())
    assert kernel.lifecycle.state()["work"] == []


async def test_original_credential_header_is_not_a_diagnostic_field(kernel, monkeypatch):
    import httpx

    from mkbot.models import gateway
    from mkbot.models.http_chat import ChatCompletionProvider

    secret = "local-test-header-only"
    monkeypatch.setenv("DIAGNOSTIC_TEST_KEY", secret)
    sent = []

    def handle(request):
        sent.append(request.headers.get("Authorization"))
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "ok"}}],
                "usage": {"prompt_tokens": 4, "completion_tokens": 2},
            },
        )

    monkeypatch.setattr(
        gateway,
        "ChatCompletionProvider",
        lambda endpoint, **kwargs: ChatCompletionProvider(
            endpoint, transport=httpx.MockTransport(handle), **kwargs
        ),
    )
    actor = configured(kernel, ScriptedProvider())
    saved = kernel.config.get("models")
    kernel.config.put(
        "models",
        saved["content"]
        | {
            "providers": {
                "primary": {"base_url": "https://unit.test", "api_key_env": "DIAGNOSTIC_TEST_KEY"}
            }
        },
        saved["revision"],
    )
    await kernel.models.call(
        actor, "http", "planner", [Message(role="user", content="查看实际结构")]
    )
    report = kernel.diagnostics.call(kernel.models.calls()[0]["id"])
    assert sent == ["Bearer " + secret]
    assert secret not in json.dumps(report) and "Authorization" not in json.dumps(report)


async def test_legacy_call_and_missing_checkpoint_are_explicitly_missing(kernel):
    provider = ScriptedProvider(answer())
    actor = configured(kernel, provider)
    kernel.models.input_capture = None
    await kernel.models.call(actor, "legacy", "planner", [Message(role="user", content="旧调用")])
    report = kernel.diagnostics.call(kernel.models.calls()[0]["id"])
    assert report["input"]["status"] == "not_recorded"
    assert kernel.diagnostics.checkpoint(actor)["status"] == "missing"
    assert len(provider.requests) == 1


async def test_open_legacy_call_changes_state_when_its_sources_are_forgotten(kernel, clock):
    original = event(kernel, clock, text="旧调用的私人资料")
    memory = remember(kernel, original, text="旧调用的私人资料")
    provider = ScriptedProvider(answer("旧的私人答复"))
    configured(kernel, provider)
    actor = activity(kernel)
    kernel.memory.select_refs(actor, [{"id": memory["id"], "revision": memory["revision"]}])
    kernel.models.input_capture = None
    await kernel.models.call(actor, "legacy", "planner", [Message(role="user", content="旧调用")])
    call_id = kernel.models.calls()[0]["id"]
    before = kernel.diagnostics.call_state(call_id)
    assert before["response_available"] and not before["context_invalidated"]
    assert before["snapshot_status"] == "not_recorded"
    kernel.memory.forget(memory["id"], memory["revision"])
    after = kernel.diagnostics.call_state(call_id)
    report = kernel.diagnostics.call(call_id)
    assert after != before and after["context_invalidated"]
    assert not after["response_available"] and report["reply"] is None
    assert after["snapshot_status"] == "not_recorded" and after["usage"] == before["usage"]
    for key in ("context_invalidated", "response_available", "usage", "status", "finished_at"):
        assert after[key] == report[key]
    assert len(provider.requests) == 1


async def test_total_byte_limit_prunes_oldest_visible_content(kernel, clock):
    provider = ScriptedProvider(answer(), answer())
    actor = configured(kernel, provider)
    await kernel.models.call(actor, "first", "planner", [Message(role="user", content="a" * 2000)])
    first = kernel.models.calls()[0]["id"]
    size = kernel.diagnostics.call(first)["input"]["stored_bytes"]
    setting(kernel, "diagnostics", max_total_bytes=size + 100)
    clock.advance(seconds=1)
    await kernel.models.call(actor, "second", "planner", [Message(role="user", content="b" * 2000)])
    storage = kernel.diagnostics.storage()
    assert storage["retained_snapshots"] == 1 and storage["stored_bytes"] <= size + 100
    assert kernel.diagnostics.call(first)["input"]["status"] == "evicted"


async def test_plan_container_links_actual_runs_instead_of_inventing_a_prompt(kernel, clock):
    from test_plans import new_plan, progress

    plan = new_plan(kernel, clock)
    enable(kernel, ScriptedProvider(progress(clock, "completed")))
    await kernel.scheduler.step()
    report = kernel.diagnostics.activity(plan["id"])
    assert report["is_plan_container"] and report["model_calls"]["items"] == []
    assert len(report["children"]) == 1
    child = kernel.diagnostics.activity(report["children"][0]["id"])
    assert len(child["model_calls"]["items"]) == 1


def test_diagnostic_api_requires_auth_and_supports_pagination(tmp_path, clock):
    import asyncio

    from fastapi.testclient import TestClient

    from mkbot.api.app import create_app

    with TestClient(
        create_app(tmp_path / "api", "diagnostic-token-local-only", clock=clock)
    ) as client:
        assert client.get("/api/diagnostics").status_code == 401
        assert client.get("/api/diagnostics/activities").status_code == 401
        client.headers["Authorization"] = "Bearer diagnostic-token-local-only"
        k = client.app.state.kernel
        actor = configured(k, ScriptedProvider(answer(), answer()))
        for key in ("a", "b"):
            asyncio.run(k.models.call(actor, key, "planner", [Message(role="user", content=key)]))
        first = client.get("/api/diagnostics/calls", params={"limit": 1}).json()
        second = client.get("/api/diagnostics/calls", params={"limit": 1, "offset": 1}).json()
        assert first["has_more"] and first["items"][0]["id"] != second["items"][0]["id"]
        details = client.get("/api/diagnostics/calls/" + first["items"][0]["id"])
        assert details.status_code == 200 and details.json()["input"]["status"] == "captured"
        assert client.get("/api/diagnostics/activities/" + actor).status_code == 200
        listing = client.get("/api/diagnostics/activities").json()
        assert listing[0]["id"] == actor and "checkpoint" not in listing[0]
        assert client.get("/api/diagnostics/calls", params={"limit": 101}).status_code == 422


@pytest.mark.parametrize("capture_enabled", [True, False])
async def test_capture_rechecks_revoked_sources_before_committing_attempt(
    kernel, clock, capture_enabled
):
    from mkbot.domain.errors import ContextInvalidated

    source = event(kernel, clock, text="发送前撤销的资料")
    record = remember(kernel, source, text="发送前撤销的资料")
    provider = ScriptedProvider(answer())
    configured(kernel, provider)
    actor = activity(kernel)
    kernel.memory.select_refs(actor, [{"id": record["id"], "revision": record["revision"]}])
    setting(kernel, "diagnostics", enabled=capture_enabled)
    original = kernel.models.context_validator

    def revoke_after_first_validation(activity_id):
        original(activity_id)
        kernel.memory.forget(record["id"], record["revision"])

    kernel.models.context_validator = revoke_after_first_validation
    with pytest.raises(ContextInvalidated):
        await kernel.models.call(
            actor, "race", "planner", [Message(role="user", content=record["content"])]
        )
    assert provider.requests == [] and kernel.models.calls() == []
    assert kernel.db.rows("SELECT * FROM model_input_snapshots") == []
