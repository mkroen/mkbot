import json
from contextlib import closing

import pytest
from fastapi.testclient import TestClient
from test_conversation_history import invoke
from test_memory_refresh import chat_with_deadline
from test_model_gateway import PRICES, ScriptedProvider, answer, configured
from test_plugins_agent import note_call
from test_scheduler import setting
from test_skill_discovery import SCENE, method, open_card, register_canvas

from mkbot.api.app import create_app
from mkbot.channels.internal import ChatMessage
from mkbot.domain.errors import Conflict
from mkbot.memory.contracts import MemoryEdit
from mkbot.models.contracts import ModelReply
from mkbot.runtime.kernel import Kernel


def route(provider):
    return {"planner": [{"provider": provider, "model": provider, "prices": PRICES}]}


@pytest.mark.parametrize("restart", [False, True])
async def test_a_chat_keeps_its_persona_and_model_across_tool_steps(tmp_path, clock, restart):
    directory = tmp_path / "conversation"
    k = Kernel(directory, clock)

    async def edit_while_generating():
        setting(k, "persona", identity="新版角色")
        setting(k, "models", roles=route("new"))
        return ModelReply(tool_calls=[note_call("记下这次改动之前的工作")])

    old = ScriptedProvider(edit_while_generating, answer("用原来的配置完成"))
    new = ScriptedProvider(answer("用新版配置开始"))
    try:
        k.models.register("old", old)
        k.models.register("new", new)
        setting(k, "persona", identity="原版角色")
        setting(k, "models", roles=route("old"))
        chat = k.chat.create()["id"]
        k.chat.send(chat, ChatMessage(request_id="first", text="先记下，再答复"))
        actor = k.scheduler._claim_batch(chat)
        other = k.chat.create()["id"]
        k.chat.send(other, ChatMessage(request_id="second", text="现在用什么配置"))
        next_actor = k.scheduler._claim_batch(other)
        if restart:
            result = await k.agent.run(
                actor,
                yield_check=lambda: (
                    "shutdown"
                    if k.db.rows(
                        "SELECT 1 FROM tool_calls WHERE status='succeeded' AND activity_id=?",
                        (actor,),
                    )
                    else None
                ),
            )
            assert result["yielded"] == "shutdown"
            k.close()
            k = Kernel(directory, clock)
            k.models.register("old", old)
            k.models.register("new", new)
        assert (await k.agent.run(actor))["status"] == "completed"
        assert len(old.requests) == 2 and not new.requests
        assert all("原版角色" in req.messages[0].content for req in old.requests)
        assert {r["route_revision"] for r in k.models.calls() if r["activity_id"] == actor} == {2}
        for call in k.models.calls():
            assert k.diagnostics.call(call["id"])["activity_config"] == {
                "persona_revision": 2,
                "models_revision": 2,
            }
        assert (await k.agent.run(next_actor))["status"] == "completed"
        assert "新版角色" in new.requests[0].messages[0].content
        assert k.models.calls()[0]["route_revision"] == 3
        assert len(k.db.rows("SELECT 1 FROM tool_calls WHERE tool='notebook__write'")) == 1
    finally:
        k.close()


def test_compare_and_restore_use_exact_versions_and_reject_a_stale_preview(tmp_path, clock):
    path = tmp_path / "api"
    with TestClient(create_app(path, "local-test-token", clock=clock)) as client:
        base = "/api/config/persona"
        assert client.get(base + "/compare?from_revision=1&to_revision=1").status_code == 401
        client.headers.update({"Authorization": "Bearer local-test-token"})
        first = {"a/b": {"~": [True, None]}, "name": "原名", "removed": None}
        second = {"a/b": {"~": [1, "补充"]}, "name": "新名", "added": False}
        for rev, body in enumerate([first, second], 1):
            assert (
                client.put(base, json={"expected_revision": rev, "content": body}).status_code
                == 200
            )
        assert client.get(base + "?revision=2").json()["content"] == first
        diff = client.get(base + "/compare?from_revision=3&to_revision=2").json()
        assert diff["current_revision"] == 3
        changes = {c["path"]: c for c in diff["changes"]}
        assert set(changes) == {"/a~1b/~0/0", "/a~1b/~0/1", "/name", "/added", "/removed"}
        assert changes["/removed"] == {"path": "/removed", "kind": "added", "after": None}
        assert changes["/added"] == {"path": "/added", "kind": "removed", "before": False}
        assert changes["/a~1b/~0/0"]["after"] is True
        command = {"revision": 2, "expected_revision": 3}
        restored = client.post(base + "/restore", json=command)
        assert restored.status_code == 200, restored.text
        assert restored.json()["revision"] == 4 and restored.json()["content"] == first
        assert client.post(base + "/restore", json=command).status_code == 409
        history = client.get(base + "/history").json()
        assert history[0]["restored_from"] == 2
        assert client.get(base + "?revision=3").json()["content"] == second
        assert client.get(base + "?revision=99").status_code == 404
    with closing(Kernel(path, clock)) as recovered:
        assert recovered.config.get("persona")["content"] == first
        assert len(recovered.config.history("persona")) == 4


def test_method_restore_preserves_disabled_state_and_compares_the_actual_write_revision(
    tmp_path, clock
):
    path = tmp_path / "methods"
    with TestClient(create_app(path, "local-test-token", clock=clock)) as client:
        client.headers["Authorization"] = "Bearer local-test-token"
        url = "/api/skill-methods/storyboard"
        original = method("private:alice").model_dump()
        changed = original | {"instructions": "新版讲义", "requires": {}, "audience": "@self"}
        for rev, definition in enumerate([original, changed]):
            assert (
                client.put(url, json={"method": definition, "expected_revision": rev}).status_code
                == 200
            )
        assert (
            client.put(
                "/api/plugins/storyboard", json={"enabled": False, "expected_revision": 2}
            ).status_code
            == 200
        )
        versions = client.get(url + "/versions?summary=true").json()
        assert [r["revision"] for r in versions] == [2, 1] and "definition" not in versions[0]
        diff = client.get(url + "/compare?from_revision=2&to_revision=1").json()
        assert diff["current_revision"] == 3 and diff["current_content_revision"] == 2
        assert "/audience" in [r["path"] for r in diff["changes"]]
        assert (
            client.post(url + "/restore", json={"revision": 1, "expected_revision": 2}).status_code
            == 409
        )
        res = client.post(url + "/restore", json={"revision": 1, "expected_revision": 3})
        assert res.status_code == 200, res.text
        restored = res.json()
        assert restored["revision"] == 4 and not restored["enabled"]
        assert (
            restored["instructions"] == original["instructions"]
            and restored["audience"] == "private:alice"
        )
        unchanged = client.post(url + "/restore", json={"revision": 1, "expected_revision": 4})
        assert unchanged.json()["revision"] == 4
        assert (
            client.post(url + "/restore", json={"revision": 3, "expected_revision": 4}).status_code
            == 404
        )
        assert client.get(url + "/versions").json()[0]["restored_from"] == 1
    with closing(Kernel(path, clock)) as k:
        assert [r["revision"] for r in k.plugins.method_versions("storyboard")] == [4, 2, 1]
        assert not next(p for p in k.plugins.catalog() if p["id"] == "storyboard")["enabled"]


async def test_in_flight_method_restore_invalidates_the_old_decision_until_reselected(kernel):
    k = kernel
    register_canvas(k)
    k.plugins.save_method(method(instructions="使用原版分镜"), 0)
    k.plugins.save_method(method(instructions="使用修改后的分镜"), 1)

    async def choose():
        return open_card(provider, "storyboard")

    async def restore_during_generation():
        assert "使用修改后的分镜" in provider.requests[-1].messages[0].content
        assert k.plugins.restore_method("storyboard", 1, 2)["revision"] == 3
        return invoke("canvas__render", SCENE)

    async def search_again():
        assert not json.loads(provider.requests[-1].messages[-1].content)["ok"]
        assert "canvas__render" not in {t.name for t in provider.requests[-1].tools}
        return invoke("skills__search", {"query": "分镜模板"})

    provider = ScriptedProvider(
        invoke("skills__search", {"query": "分镜模板"}),
        choose,
        restore_during_generation,
        search_again,
        choose,
        invoke("canvas__render", SCENE),
        answer(),
    )
    actor = configured(k, provider)
    assert (await k.agent.run(actor))["status"] == "completed"
    assert "使用原版分镜" in provider.requests[5].messages[0].content
    calls = k.db.rows("SELECT id FROM model_calls WHERE activity_id=? ORDER BY rowid", (actor,))
    for index, rev in [(2, 2), (5, 3)]:
        assert k.diagnostics.call(calls[index]["id"])["plugins"]["storyboard"]["revision"] == rev
    assert k.db.rows(
        "SELECT status FROM tool_calls WHERE tool='canvas__render' ORDER BY rowid"
    ) == [
        {"status": "cancelled"},
        {"status": "succeeded"},
    ]
    assert len(k.db.rows("SELECT id FROM assets")) == 1


def test_diff_pages_and_version_restore_apply_current_validation(tmp_path, clock):
    path = tmp_path / "validated"
    with closing(Kernel(path, clock)) as k:
        good = k.config.get("scheduler")["content"]
        k.config.put("scheduler", good | {"max_batch_events": 0}, 1)
        k.config.put("scheduler", good, 2)
        k.config.put("scheduler", {"max_batch_events": 12}, 3)
        k.config.put("scheduler", good, 4)
        k.config.put("extra", {}, 0)
        k.config.put("extra", {str(i): None for i in range(103)}, 1)
    with TestClient(create_app(path, "local-test-token", clock=clock)) as client:
        client.headers["Authorization"] = "Bearer local-test-token"
        for offset, size, following in [(0, 50, 50), (50, 50, 100), (100, 3, None)]:
            page = client.get(
                "/api/config/extra/compare",
                params={"from_revision": 1, "to_revision": 2, "offset": offset},
            ).json()
            assert len(page["changes"]) == size and page["next_offset"] == following
            assert page["total"] == 103
        scheduler = "/api/config/scheduler"
        preview = {"from_revision": 5, "to_revision": 2, "for_restore": True}
        assert client.get(scheduler + "/compare", params=preview).json()["can_restore"] is False
        invalid = client.post(scheduler + "/restore", json={"revision": 2, "expected_revision": 5})
        assert invalid.status_code == 422
        response = client.post(scheduler + "/restore", json={"revision": 1, "expected_revision": 5})
        assert response.json()["revision"] == 5
        assert len(client.get(scheduler + "/history").json()) == 5
        preview["to_revision"] = 4
        normalized = client.get(scheduler + "/compare", params=preview).json()
        assert normalized["can_restore"] and normalized["normalized"]
        assert normalized["changes"] == [
            {
                "path": "/max_batch_events",
                "kind": "changed",
                "before": good["max_batch_events"],
                "after": 12,
            }
        ]
        assert client.get(scheduler + "?revision=4").json()["content"] == {"max_batch_events": 12}
        restored = client.post(scheduler + "/restore", json={"revision": 4, "expected_revision": 5})
        assert restored.json()["content"] == good | {"max_batch_events": 12}


@pytest.mark.parametrize("change", ["quota", "endpoint"])
async def test_new_limits_and_removed_transport_apply_before_the_next_attempt(
    kernel, clock, change
):
    k = kernel

    async def change_config():
        change_fields = (
            {"daily_limit_micro_usd": 0}
            if change == "quota"
            else {
                "providers": {
                    "old": {"base_url": "http://127.0.0.1:1/v1", "api_key_env": "LOCAL_TEST_KEY"}
                }
            }
        )
        setting(k, "models", roles=route("new"), **change_fields)
        return ModelReply(tool_calls=[note_call()])

    old = ScriptedProvider(change_config)
    new = ScriptedProvider(answer("沿原活动收尾"))
    k.models.register("old", old)
    k.models.register("new", new)
    setting(k, "models", roles=route("old"))
    chat = k.chat.create()["id"]
    k.chat.send(chat, ChatMessage(request_id="hold", text="先写下再告诉我"))
    stopped = await k.scheduler.step()
    actor = stopped["activity_id"]
    assert k.scheduler.jobs()[0]["status"] == "held"
    assert len(old.requests) == 1 and not new.requests
    assert len(k.models.calls()) == 1 and not k.outbox.list()
    with pytest.raises(Conflict):
        k.scheduler.resume(actor, models_revision=2)
    assert k.scheduler.jobs()[0]["status"] == "held"
    setting(k, "models", daily_limit_micro_usd=1000000)
    k.scheduler.resume(actor, models_revision=4)
    clock.advance(seconds=2)
    assert (await k.scheduler.step())["result"]["status"] == "completed"
    assert len(new.requests) == 1 and len(k.outbox.list()) == 1
    assert {c["route_revision"] for c in k.models.calls()} == {2, 4}
    assert (
        len(
            k.db.rows(
                "SELECT id FROM tool_calls WHERE activity_id=? AND tool='notebook__write'", (actor,)
            )
        )
        == 1
    )
    audit = k.db.rows(
        "SELECT data FROM audit WHERE event_type='config.activity_routes_changed' AND entity_id=?",
        (actor,),
    )
    assert json.loads(audit[0]["data"]) == {"previous_revision": 2, "models_revision": 4}


@pytest.mark.parametrize("initial_route", [False, True])
async def test_ordinary_resume_fills_an_empty_route_but_keeps_a_configured_one(
    kernel, clock, initial_route
):
    k = kernel
    old, new = ScriptedProvider(answer()), ScriptedProvider(answer())
    k.models.register("old", old)
    k.models.register("new", new)
    setting(k, "models", roles=route("old") if initial_route else {}, daily_limit_micro_usd=0)
    chat = k.chat.create()["id"]
    k.chat.send(chat, ChatMessage(request_id="resume", text="回来后请回复"))
    actor = (await k.scheduler.step())["activity_id"]
    assert k.scheduler.jobs()[0]["status"] == "held" and not k.models.calls()
    setting(k, "models", roles=route("new"), daily_limit_micro_usd=1_000_000)
    k.scheduler.resume(actor)
    clock.advance(seconds=2)
    assert (await k.scheduler.step())["result"]["status"] == "completed"
    assert (len(old.requests), len(new.requests)) == ((1, 0) if initial_route else (0, 1))


async def test_correction_rebuilds_current_facts_with_original_persona_and_routes(kernel):
    k = kernel
    chat, fact = chat_with_deadline(k)

    async def correct():
        setting(k, "persona", identity="后来的人格")
        setting(k, "models", roles=route("new"))
        k.memory.revise(
            fact["id"], MemoryEdit(expected_revision=fact["revision"], content="交稿改到周六")
        )
        return answer("旧的周五")

    original = ScriptedProvider(correct, answer("看到更正，周六交稿"))
    k.models.register("old", original)
    k.models.register("new", ScriptedProvider())
    setting(k, "persona", identity="原人格")
    setting(k, "models", roles=route("old"))
    result = await k.scheduler.step()
    assert result["result"]["status"] == "completed"
    assert len(original.requests) == 2
    prompt = "\n".join(message.content for message in original.requests[-1].messages)
    assert "原人格" in prompt and "后来的人格" not in prompt and "交稿改到周六" in prompt
    assert len(k.outbox.list()) == 1
