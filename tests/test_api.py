import asyncio
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from mkbot.api.app import create_app
from mkbot.cli import admin_token, main


def test_unknown_model_reconciliation_updates_call_ledger(client):
    from test_model_gateway import MESSAGES, ScriptedProvider, answer, configured

    from mkbot.models.contracts import ModelUnavailable, ProviderError

    kernel = client.app.state.kernel
    provider = ScriptedProvider(ProviderError("timeout"), answer("恢复后完成"))
    activity = configured(kernel, provider)
    with pytest.raises(ModelUnavailable):
        asyncio.run(kernel.models.call(activity, "one", "planner", MESSAGES))
    work = kernel.lifecycle.state()["work"][0]
    assert client.post(f"/api/activities/{activity}/run").status_code == 423
    assert len(provider.requests) == 1
    response = client.post(
        f"/api/work/{work['id']}/resolve",
        json={"outcome": "failed", "detail": "供应商已确认本次请求失败"},
    )
    assert response.status_code == 200
    assert kernel.models.calls()[0]["status"] == "failed"
    assert kernel.activities.get(activity)["status"] == "paused"
    kernel.activities.claim(activity)
    assert (
        asyncio.run(kernel.models.call(activity, "one", "planner", MESSAGES)).text == "恢复后完成"
    )
    assert len(provider.requests) == 2
    assert any(row["reserved"] > 0 for row in kernel.budgets.usage())


def test_unknown_tool_success_requires_original_result(client):
    from test_model_gateway import ScriptedProvider, configured

    from mkbot.domain.models import StrictModel
    from mkbot.models.contracts import ToolCall
    from mkbot.plugins.contracts import Manifest, Plugin, Tool, ToolOutcomeUnknown

    kernel = client.app.state.kernel

    class Arguments(StrictModel):
        pass

    async def external(context, arguments):
        raise TimeoutError

    kernel.plugins.register(
        Plugin(
            Manifest(id="external", name="外部操作", version="1", description="回执核对测试"),
            (Tool("send", "外部操作", Arguments, external, effect="external"),),
        )
    )
    activity = configured(kernel, ScriptedProvider())
    call = ToolCall(id="one", name="external__send", arguments={})
    with pytest.raises(ToolOutcomeUnknown):
        asyncio.run(kernel.plugins.execute(activity, "one", call))
    work = kernel.lifecycle.state()["work"][0]
    response = client.post(
        f"/api/work/{work['id']}/resolve",
        json={"outcome": "succeeded", "detail": "没有附上可恢复的工具结果"},
    )
    assert response.status_code == 422
    assert kernel.lifecycle.state()["work"][0]["status"] == "unknown"


def test_manual_pause_also_holds_the_scheduler_job(client):
    from mkbot.domain.models import ActivityRequest

    kernel = client.app.state.kernel
    item = kernel.activities.create(ActivityRequest(kind="plan", goal="阅读到一半时人工暂停"))
    kernel.scheduler._adopt_plans()
    assert kernel.scheduler.jobs()[0]["status"] == "ready"
    assert client.post(f"/api/activities/{item['id']}/claim").status_code == 200
    assert (
        client.post(
            f"/api/activities/{item['id']}/transition", json={"status": "paused"}
        ).status_code
        == 200
    )
    assert kernel.scheduler.jobs()[0]["status"] == "held"


TOKEN = "test-token-local-000000000000"


@pytest.fixture
def client(tmp_path, clock):
    with TestClient(create_app(tmp_path / "api", TOKEN, clock=clock)) as client:
        client.headers["Authorization"] = f"Bearer {TOKEN}"
        yield client


def test_all_management_routes_require_auth(client):
    client.headers.pop("Authorization")
    for path in (
        "status",
        "inbox",
        "activities",
        "deliveries",
        "audit",
        "usage",
        "config/persona",
        "memory",
        "config/memory",
        "scheduler",
        "statistics",
        "plans",
        "people",
        "config/relationships",
        "memory-consolidation",
        "memory-consolidation/missing",
        "memory-sources/event:missing",
        "config/consolidation",
        "config/self_context",
        "chat/conversations/missing/stream",
        "reading/materials",
        "plugins",
        "character/body",
        "config/body",
    ):
        assert client.get(f"/api/{path}").status_code == 401
    assert client.get("/healthz").json()["status"] == "ok"
    response = client.get("/")
    assert response.status_code == 200
    assert "frame-ancestors 'none'" in response.headers["Content-Security-Policy"]
    assert response.headers["Cache-Control"] == "no-store"
    assert TOKEN not in response.text
    client.headers["Authorization"] = f"Bearer {TOKEN}"
    assert client.get("/api/status").status_code == 200
    assert client.get("/api/chat/conversations/missing/stream").status_code == 404


def test_plugin_control_is_authenticated_revision_checked_and_reports_effective_state(client):
    current = next(r for r in client.get("/api/plugins").json() if r["id"] == "reader")
    path = "/api/plugins/reader"
    payload = {"expected_revision": current["revision"], "enabled": False}
    assert client.put(path, json=payload, headers={"Authorization": ""}).status_code == 401
    disabled = client.put(path, json=payload)
    assert disabled.status_code == 200 and disabled.json()["status"] == "disabled"
    assert client.put(path, json=payload | {"enabled": True}).status_code == 409
    enabled = client.put(
        path, json={"expected_revision": disabled.json()["revision"], "enabled": True}
    )
    assert enabled.status_code == 200 and enabled.json()["status"] == "active"
    assert client.put("/api/plugins/absent", json=payload).status_code == 404


def test_personal_reading_upload_is_private_and_rejects_empty_snapshots(client):
    path = "/api/reading/materials"
    imported = client.post(path, params={"name": "月相.htm"}, content="<p>观测记录</p>".encode())
    assert imported.status_code == 201 and imported.json()["model_access"] == "text"
    assert client.get(path).json()["items"][0]["id"] == imported.json()["id"]
    chat = client.post("/api/chat/conversations", json={}).json()["id"]
    assert (
        client.get(f"/api/chat/conversations/{chat}/assets/{imported.json()['id']}").status_code
        == 404
    )
    assert (
        client.post(path, params={"name": "无正文.html"}, content=b"<style>p{}</style>").status_code
        == 422
    )
    client.headers.pop("Authorization")
    assert client.post(path, params={"name": "ignored.txt"}, content=b"text").status_code == 401


def test_self_context_management_api_is_authenticated_scoped_and_versioned(client):
    from test_self_context import all_records, memory

    kernel = client.app.state.kernel
    record = memory(kernel, "私聊中的自身经历", scope=["private:alice"])
    client.headers.pop("Authorization")
    assert client.post("/api/character/self-context", json={}).status_code == 401
    client.headers["Authorization"] = f"Bearer {TOKEN}"
    overview = client.post("/api/character/self-context", json={}).json()
    assert all_records(overview)[0]["id"] == record["id"]
    assert overview["mode"] == "management" and overview["context_preview"] is None
    preview = client.post("/api/character/self-context", json={"audience": "private:bob"}).json()
    assert all_records(preview) == []
    assert preview["context_preview"]["audience"] == "private:bob"
    assert client.post("/api/character/self-context", json={"days": 0}).status_code == 422
    config = client.get("/api/config/self_context").json()
    change = {
        "expected_revision": config["revision"],
        "content": config["content"] | {"max_memories": 2},
    }
    assert client.put("/api/config/self_context", json=change).status_code == 200
    assert client.put("/api/config/self_context", json=change).status_code == 409
    assert kernel.db.rows("SELECT * FROM memory_selections") == []
    assert kernel.db.rows("SELECT * FROM activity_context_refs") == []


def test_body_management_controls_validate_state_and_do_not_expose_private_reason_to_model(client):
    config = client.get("/api/config/body").json()
    invalid = config["content"] | {"timezone": "Invalid/Zone"}
    assert (
        client.put(
            "/api/config/body", json={"expected_revision": config["revision"], "content": invalid}
        ).status_code
        == 422
    )
    snapshot = client.get("/api/character/body").json()
    body = {
        "expected_revision": snapshot["edit_revision"],
        "energy": 42,
        "social_load": 20,
        "reason": "仅供管理员查看的校准说明",
    }
    result = client.post("/api/character/body/adjust", json=body)
    assert result.status_code == 200 and result.json()["state"]["energy"] == 42
    assert client.post("/api/character/body/adjust", json=body).status_code == 409
    current = result.json()
    assert "校准说明" not in str(current["summary"])
    awake = client.post(
        "/api/character/body/keep-awake",
        json={"expected_revision": current["edit_revision"], "minutes": 30},
    )
    assert awake.status_code == 200 and awake.json()["state"]["keep_awake_until"]
    client.headers.pop("Authorization")
    assert client.post("/api/character/body/adjust", json=body).status_code == 401


def test_affect_management_is_scoped_versioned_and_authenticated(client):
    snapshot = client.get("/api/character/affect").json()
    request = {
        "expected_revision": snapshot["edit_revision"],
        "valence": 20,
        "tension": 30,
        "curiosity": 70,
        "reason": "只在本会话使用的校准",
        "scope": ["private:test"],
    }
    assert client.post("/api/character/affect/adjust", json=request).status_code == 200
    assert client.post("/api/character/affect/adjust", json=request).status_code == 409
    public = client.get("/api/character/affect", params={"audience": "group:test"}).json()
    assert public["scores"]["curiosity"] == 40 and public["history"] == []
    private = client.get("/api/character/affect", params={"audience": "private:test"}).json()
    assert private["scores"]["curiosity"] == pytest.approx(70, abs=0.1)
    config = client.get("/api/config/affect").json()
    config["content"]["half_life_hours"] = 0
    assert (
        client.put(
            "/api/config/affect",
            json={"expected_revision": config["revision"], "content": config["content"]},
        ).status_code
        == 422
    )
    client.headers.pop("authorization")
    assert client.get("/api/character/affect").status_code == 401


def test_memory_replay_api_runs_isolated_even_when_character_is_asleep(client, monkeypatch):
    from mkbot.domain.models import SleepRequest
    from mkbot.memory.replay import ReplaySuite, load_suite

    suite = load_suite()
    short = ReplaySuite(
        name="管理回放",
        as_of=suite.as_of,
        retrieval=[suite.retrieval[0]],
        consolidation=[suite.consolidation[0]],
    )
    monkeypatch.setattr("mkbot.memory.replay.load_suite", lambda: short)
    kernel = client.app.state.kernel
    wake = kernel.clock.now() + timedelta(hours=1)
    kernel.lifecycle.request_sleep(SleepRequest(earliest_wake_at=wake, latest_wake_at=wake))
    before = (kernel.memory.list(), kernel.models.calls(), kernel.inbox.list())
    result = client.post("/api/memory/replay")
    assert result.status_code == 200
    assert result.json()["passed"] == result.json()["cases"] == 2
    assert (kernel.memory.list(), kernel.models.calls(), kernel.inbox.list()) == before
    assert kernel.lifecycle.state()["phase"] == "sleeping"
    client.headers.pop("authorization")
    assert client.post("/api/memory/replay").status_code == 401


def test_memory_review_api_has_versioned_atomic_resolution_and_authentication(client):
    from test_memory_review import known

    kernel = client.app.state.kernel
    old, new = known(kernel), known(kernel, "更喜欢安静")
    request = {
        "candidate_id": new["id"],
        "candidate_revision": 1,
        "existing_id": old["id"],
        "existing_revision": 1,
        "relation": "update",
        "reason": "人工核对新旧陈述",
    }
    response = client.post("/api/memory-reviews", json=request)
    assert response.status_code == 201
    item = response.json()
    assert client.get("/api/memory-reviews").json()["pending_count"] == 1
    assert client.post("/api/memory/search", json={"audience": "private:alice"}).json() == []
    resolution = {
        "expected_revision": item["revision"],
        "candidate_revision": item["candidate"]["revision"],
        "existing_revision": item["existing"]["revision"],
        "decision": "replace",
        "reason": "已核对本人原话",
    }
    resolved = client.post(f"/api/memory-reviews/{item['id']}/resolve", json=resolution)
    assert resolved.status_code == 200 and resolved.json()["result"]["content"] == "更喜欢安静"
    assert (
        client.post(f"/api/memory-reviews/{item['id']}/resolve", json=resolution).status_code == 409
    )
    client.headers.pop("authorization")
    assert client.get("/api/memory-reviews").status_code == 401
    assert client.post("/api/memory-reviews", json=request).status_code == 401


def test_consolidation_management_configuration_and_source_redaction(client):
    from test_consolidation import reviewed

    from mkbot.memory.contracts import MemoryProposal

    kernel = client.app.state.kernel
    source = reviewed(kernel)
    config = client.get("/api/config/consolidation").json()
    assert not config["content"]["enabled"]
    invalid = config["content"] | {"minimum_sources": 20, "max_batch_sources": 10}
    assert (
        client.put(
            "/api/config/consolidation",
            json={
                "expected_revision": config["revision"],
                "content": invalid,
            },
        ).status_code
        == 422
    )
    content = config["content"] | {"max_records": 4}
    assert (
        client.put(
            "/api/config/consolidation",
            json={
                "expected_revision": config["revision"],
                "content": content,
            },
        ).status_code
        == 200
    )
    assert (
        client.put(
            "/api/config/consolidation",
            json={
                "expected_revision": config["revision"],
                "content": content,
            },
        ).status_code
        == 409
    )
    item = client.get(f"/api/memory-sources/{source}").json()
    assert item["text"] == "我喜欢天文" and not item["reply_delivered"]
    memory = kernel.memory.propose(
        MemoryProposal(
            kind="preference",
            subjects=["test/alice"],
            content="喜欢天文",
            source_refs=[source],
        ),
        operator=True,
    )
    kernel.memory.forget(memory["id"], memory["revision"])
    assert client.get(f"/api/memory-sources/{source}").json()["redacted"]
    assert client.get("/api/memory-sources/event:missing").status_code == 404
    assert client.get("/api/memory-consolidation/missing").status_code == 404


def test_plan_crud_rejects_stale_revision_and_audience_changes(client, clock):
    body = {
        "goal": "画一张日常漫画",
        "next_step": "先想一个主题",
        "conversation_id": "private:alice",
    }
    response = client.post("/api/plans", json=body)
    assert response.status_code == 201
    item = response.json()
    assert item["due_at"] is None and item["status"] == "waiting"
    assert client.get("/api/plans").json()[0]["id"] == item["id"]
    edit = {
        "goal": body["goal"],
        "next_step": "开始画草图",
        "expected_version": item["version"],
        "progress": "已有主题",
        "due_at": (clock.now() + timedelta(hours=1)).isoformat(),
    }
    assert (
        client.put(
            f"/api/plans/{item['id']}", json=edit | {"conversation_id": "group:all"}
        ).status_code
        == 422
    )
    changed = client.put(f"/api/plans/{item['id']}", json=edit)
    assert changed.status_code == 200
    assert changed.json()["conversation_id"] == "private:alice"
    assert client.put(f"/api/plans/{item['id']}", json=edit).status_code == 409
    assert client.post(f"/api/activities/{item['id']}/run").status_code == 409
    client.headers.pop("Authorization")
    assert client.post("/api/plans", json=body).status_code == 401
    assert client.put(f"/api/plans/{item['id']}", json=edit).status_code == 401


def test_plan_followup_management_fields_and_retry_auth(client, clock):
    prerequisite = client.post("/api/plans", json={"goal": "准备资料", "next_step": "整理"}).json()
    body = {
        "goal": "核对资料",
        "next_step": "校对",
        "depends_on": [prerequisite["id"]],
        "priority": 25,
        "deadline_at": (clock.now() + timedelta(hours=1)).isoformat(),
        "acceptance_criteria": "有原始资料回执",
        "completion_mode": "evidence",
    }
    response = client.post("/api/plans", json=body)
    assert response.status_code == 201
    plan = response.json()
    assert plan["blockers"] and plan["priority"] == 25
    assert plan["dependencies"][0]["id"] == prerequisite["id"]
    changed = client.put(
        f"/api/plans/{plan['id']}",
        json={"goal": plan["goal"], "next_step": "等待材料", "expected_version": plan["version"]},
    )
    assert changed.status_code == 200 and changed.json()["completion_mode"] == "evidence"
    assert changed.json()["depends_on"] == [prerequisite["id"]]
    path = f"/api/plans/{plan['id']}/deliveries/missing/retry"
    assert client.post(path).status_code == 404
    client.headers.pop("Authorization")
    assert client.post(path).status_code == 401


def test_plan_change_api_and_internal_acceptance_controls(client, clock):
    k = client.app.state.kernel
    conversation = client.post("/api/chat/conversations", json={"title": "承诺回应"}).json()
    plan = client.post(
        "/api/plans",
        json={
            "goal": "整理三本书",
            "next_step": "核对",
            "conversation_id": conversation["id"],
            "beneficiary_id": "internal-console/operator",
            "commitment_note": "人工确认原约定",
            "acceptance_criteria": "三本书及理由",
            "deadline_at": (clock.now() + timedelta(hours=2)).isoformat(),
        },
    ).json()
    created = client.post(
        "/api/plan-changes",
        json={
            "plan_id": plan["id"],
            "expected_version": plan["version"],
            "request_id": "api-change",
            "kind": "reschedule",
            "reason": "补充核对",
            "next_step": "查第四本",
            "goal": "整理四本书",
            "deadline_at": (clock.now() + timedelta(hours=4)).isoformat(),
        },
    )
    assert created.status_code == 201
    change = created.json()
    k.chat.deliver()
    snapshot = client.get(f"/api/chat/conversations/{conversation['id']}").json()
    card = next(m["plan_change"] for m in snapshot["messages"] if m.get("plan_change"))
    assert card["can_respond"] and card["status"] == "pending"
    path = f"/api/chat/conversations/{conversation['id']}/plan-changes/{change['id']}/response"
    response = client.post(path, json={"expected_revision": card["revision"], "decision": "accept"})
    assert response.status_code == 200 and response.json()["resolution_kind"] == "internal_action"
    assert client.get(f"/api/plans/{plan['id']}").json()["terms_revision"] == 2
    after = client.get(f"/api/chat/conversations/{conversation['id']}").json()
    assert not next(m["plan_change"] for m in after["messages"] if m.get("plan_change"))[
        "can_respond"
    ]
    client.headers.pop("Authorization")
    assert client.post(path, json={"expected_revision": 1, "decision": "accept"}).status_code == 401
    assert client.get(f"/api/plan-changes/{change['id']}").status_code == 401


def test_root_budget_api_tracks_changes_and_protects_owned_limits(client):
    from mkbot.domain.models import ActivityRequest

    k = client.app.state.kernel
    actor = k.activities.create(ActivityRequest(kind="task", goal="预算接口验证"))["id"]
    endpoint = f"/api/root-budgets/{actor}"
    before = k.db.connection.total_changes
    assert not client.get(endpoint).json()["initialized"]
    assert k.db.connection.total_changes == before
    k.activities.claim(actor)
    k.agent._guard(actor)
    k.agent._pause_clock(actor)
    k.activities.transition(actor, "paused")
    body = {
        "expected_revision": 1,
        "request_id": "api-grant",
        "basis_activity_id": actor,
        "amounts": {"steps": 2},
        "reason": "核对后追加两步",
    }
    created = client.post(endpoint + "/grants", json=body)
    assert created.status_code == 201 and created.json()["limits"]["steps"] == 18
    assert client.post(endpoint + "/grants", json=body).json()["revision"] == 2
    assert client.post(endpoint + "/grants", json=body | {"request_id": "stale"}).status_code == 409
    assert (
        client.put(
            "/api/usage/limits",
            json={"scope": "root:" + actor, "metric": "model_attempts", "limit": 100},
        ).status_code
        == 409
    )
    policy = client.get("/api/config/renewal").json()
    assert (
        client.put(
            "/api/config/renewal",
            json={
                "expected_revision": policy["revision"],
                "content": policy["content"] | {"max_extra_steps": -1},
            },
        ).status_code
        == 422
    )
    returned = client.post(
        endpoint + f"/grants/{created.json()['change_id']}/reclaim",
        json={
            "expected_revision": 2,
            "request_id": "return",
            "amounts": {"steps": 2},
            "reason": "收回未用额度",
        },
    )
    assert returned.status_code == 200 and returned.json()["limits"]["steps"] == 16
    client.headers.pop("Authorization")
    assert client.get(endpoint).status_code == 401
    assert client.post(endpoint + "/grants", json=body).status_code == 401


def test_model_usage_confirmation_api_keeps_result_and_uses_price_snapshot(client):
    from test_model_gateway import MESSAGES, ScriptedProvider, configured

    from mkbot.models.contracts import ModelReply

    k = client.app.state.kernel
    actor = configured(k, ScriptedProvider(ModelReply(text="确认过的回复", usage=None)))
    asyncio.run(k.models.call(actor, "one", "planner", MESSAGES))
    k.activities.transition(actor, "completed")
    call = k.models.calls()[0]
    endpoint = f"/api/model-calls/{call['id']}/usage"
    body = {
        "request_id": "api-usage",
        "usage": {"input_tokens": 10, "output_tokens": 5},
        "reason": "核对模拟供应商的用量记录",
    }
    response = client.post(endpoint, json=body)
    assert response.status_code == 200 and response.json()["metrics"]["micro_usd"]["settled"] == 20
    assert k.models.calls()[0]["status"] == "succeeded"
    assert client.post(endpoint, json=body).status_code == 200
    client.headers.pop("Authorization")
    assert client.post(endpoint, json=body).status_code == 401


def test_schedule_next_plan_is_versioned_and_does_not_enable_automatic_work(client, clock):
    created = client.post(
        "/api/plans", json={"goal": "等待安排的目标", "next_step": "核对资料"}
    ).json()
    endpoint = f"/api/plans/{created['id']}/schedule-next"
    result = client.post(endpoint, json={"expected_version": created["version"]})
    assert result.status_code == 200 and result.json()["due_at"] > clock.now().isoformat()
    assert client.post(endpoint, json={"expected_version": created["version"]}).status_code == 409
    assert not client.app.state.kernel.models.calls()
    assert not client.app.state.kernel.scheduler.settings().enabled
    client.headers.pop("Authorization")
    assert (
        client.post(endpoint, json={"expected_version": result.json()["version"]}).status_code
        == 401
    )


def test_relationship_management_versions_scopes_and_auth(client):
    endpoint = "/api/people/qq%2Falice"
    payload = {
        "expected_version": 0,
        "label": "管理备注",
        "familiarity": 10,
        "affinity": 5,
        "trust": 2,
        "reason": "私聊相处的依据",
        "scope": ["private:alice"],
    }
    created = client.put(endpoint, json=payload)
    assert created.status_code == 200
    item = created.json()
    assert item["subject_id"] == "qq/alice" and item["version"] == 1
    assert client.get("/api/people", params={"query": "管理备注"}).json()[0] == {
        key: item[key]
        for key in ("subject_id", "label", "version", "created_at", "updated_at", "scores")
    }
    private = client.get(endpoint, params={"audience": "private:alice"}).json()
    assert private["scores"]["affinity"] == 5
    assert private["changes"][0]["reason"] == payload["reason"]
    sources = f"/api/relationship-changes/{private['changes'][0]['id']}/sources"
    assert (
        client.get(sources, params={"audience": "private:alice"}).json()[0]["text"]
        == payload["reason"]
    )
    assert client.get(sources, params={"audience": "group:friends"}).status_code == 404
    group = client.get(endpoint, params={"audience": "group:friends"}).json()
    assert group["scores"]["affinity"] == 0 and group["changes"] == []
    assert client.put(endpoint, json=payload).status_code == 409
    assert client.put(endpoint, json=payload | {"affinity": 101}).status_code == 422
    client.headers.pop("Authorization")
    assert client.get(endpoint).status_code == 401
    assert client.get(sources).status_code == 401
    assert client.put(endpoint, json=payload).status_code == 401


def test_relationship_history_pages_follow_visible_records_across_new_edits_and_forgetting(client):
    endpoint = "/api/people/qq%2Falice"
    audience = "group:friends"
    version = 0

    def record(reason, scope):
        nonlocal version
        response = client.put(
            endpoint,
            json={
                "expected_version": version,
                "reason": reason,
                "scope": [scope],
                "familiarity": 40,
                "affinity": 15,
                "trust": 5,
            },
        )
        response.raise_for_status()
        item = response.json()
        version = item["version"]
        return item["changes"][0]

    def page(**params):
        response = client.get(endpoint, params=params)
        response.raise_for_status()
        return response.json()

    def forget(change):
        response = client.post(
            f"/api/memory/{change['memory_id']}/forget",
            json={"expected_revision": change["memory_revision"]},
        )
        response.raise_for_status()

    hidden = record("最早的私聊理由", "private:alice")
    public = []
    for index in range(52):
        if index == 30:
            record("角色独处时的看法", "@self")
        public.append(record(f"第 {index + 1} 次公开相处", audience))

    first = page(audience=audience)
    assert [row["id"] for row in first["changes"]] == [row["id"] for row in public[51:1:-1]]
    cursor = first["next_before"]
    assert cursor == public[2]["id"]
    latest = record("刚收到的新依据", audience)
    older = page(audience=audience, before=cursor)
    assert [row["id"] for row in older["changes"]] == [public[1]["id"], public[0]["id"]]
    assert older["next_before"] is None
    assert older["scores"] == first["scores"] and older["evidence_count"] == 1
    assert all(not change["contributes"] for change in older["changes"])
    assert page(audience=audience)["changes"][0]["id"] == latest["id"]

    forget(public[2])
    forget(public[0])
    older = page(audience=audience, before=cursor)
    assert [row["id"] for row in older["changes"]] == [public[1]["id"]]
    assert older["next_before"] is None
    manager = {row["id"]: row for row in page(before=cursor)["changes"]}
    assert manager[hidden["id"]]["reason"] == "最早的私聊理由"
    assert manager[public[0]["id"]]["reason"] == "依据已失效"
    assert page(audience="private:alice", before=cursor)["changes"][0]["id"] == hidden["id"]

    forget(latest)
    exact = page(audience=audience)
    assert len(exact["changes"]) == 50 and exact["next_before"] is None
    assert page(audience=audience, before="unknown")["changes"] == []
    other = client.put(
        "/api/people/qq%2Fbob",
        json={"expected_version": 0, "familiarity": 1, "affinity": 0, "trust": 0, "reason": "见面"},
    )
    other.raise_for_status()
    assert page(before=other.json()["changes"][0]["id"])["changes"] == []


def test_sleep_receive_wake_and_selective_review(client, clock):
    wake_at = (clock.now() + timedelta(hours=1)).isoformat()
    response = client.post(
        "/api/lifecycle/sleep",
        json={
            "earliest_wake_at": wake_at,
            "latest_wake_at": wake_at,
        },
    )
    assert response.status_code == 200
    assert client.get("/api/status").json()["phase"] == "sleeping"
    response = client.post(
        "/api/inbox",
        json={
            "source": "test",
            "external_id": "a",
            "conversation_id": "private/alice",
            "sender_id": "alice",
            "text": "随便聊聊",
            "occurred_at": clock.now().isoformat(),
        },
    )
    assert response.status_code == 201
    messages = client.get("/api/inbox").json()
    assert len(messages) == 1
    event_id = messages[0]["id"]
    decision = {"event_ids": [event_id], "decision": "no_reply", "reason": "无需逐条回复"}
    assert client.post("/api/inbox/review", json=decision).status_code == 423
    assert client.post("/api/lifecycle/wake").status_code == 200
    assert client.post("/api/lifecycle/awake").json()["phase"] == "awake"
    assert client.post("/api/inbox/review", json=decision).status_code == 200
    assert client.get("/api/inbox").json()[0]["decision"] == "no_reply"
    assert client.get("/api/deliveries").json() == []


def test_configuration_revision_protects_concurrent_edit(client):
    config = client.get("/api/config/persona").json()
    update = {"expected_revision": config["revision"], "content": {"name": "大肥鱼"}}
    assert client.put("/api/config/persona", json=update).status_code == 200
    assert client.put("/api/config/persona", json=update).status_code == 409
    assert len(client.get("/api/config/persona/history").json()) == 2
    assert client.get("/api/config/unknown").status_code == 404


def test_scheduler_validation_status_and_statistics_ranges(client):
    config = client.get("/api/config/scheduler").json()
    assert not config["content"]["enabled"]
    payload = {
        "expected_revision": config["revision"],
        "content": config["content"] | {"max_batch_events": 0},
    }
    assert client.put("/api/config/scheduler", json=payload).status_code == 422
    payload["content"]["max_batch_events"] = 20
    assert client.put("/api/config/scheduler", json=payload).status_code == 200
    assert client.put("/api/config/scheduler", json=payload).status_code == 409
    assert client.get("/api/scheduler").json()["jobs"] == []
    assert client.post("/api/scheduler/absent/resume").status_code == 404
    assert client.get("/api/statistics?hours=24").json()["summary"]["calls"] == 0
    assert client.get("/api/statistics?hours=168").status_code == 200
    assert client.get("/api/statistics?hours=720").status_code == 200
    assert client.get("/api/statistics?hours=72").status_code == 422


def test_invalid_timestamp_and_transition_have_clear_errors(client):
    assert (
        client.post(
            "/api/lifecycle/sleep",
            json={
                "earliest_wake_at": "2026-11-07T00:00:00",
                "latest_wake_at": "2026-11-07T00:00:00",
            },
        ).status_code
        == 422
    )
    assert client.post("/api/lifecycle/awake").json()["phase"] == "awake"
    assert (
        client.post(
            "/api/inbox/review",
            json={
                "event_ids": ["fake"],
                "decision": "defer",
                "reason": "稍后处理",
            },
        ).status_code
        == 422
    )


def test_manual_reconciliation_cannot_finish_live_work(client):
    kernel = client.app.state.kernel
    work_id = kernel.lifecycle.start_work("tool")
    endpoint = f"/api/work/{work_id}/resolve"
    payload = {"outcome": "failed", "detail": "已核对外部服务"}
    assert client.get(f"/api/work/{work_id}").json()["work"]["status"] == "running"
    client.headers.pop("Authorization")
    assert client.get(f"/api/work/{work_id}").status_code == 401
    assert client.post(endpoint, json=payload).status_code == 401
    client.headers["Authorization"] = f"Bearer {TOKEN}"
    assert client.post(endpoint, json=payload).status_code == 409
    kernel.lifecycle.finish_work(work_id, "unknown")
    assert client.post(endpoint, json=payload).status_code == 200
    assert client.post(endpoint, json=payload).status_code == 409


def test_init_keeps_credentials_and_does_not_print_secret(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("MKBOT_ADMIN_TOKEN", raising=False)
    main(["--data-dir", str(tmp_path), "init"])
    token = admin_token(tmp_path)
    assert len(token) >= 32
    assert token not in capsys.readouterr().out
    main(["--data-dir", str(tmp_path), "init"])
    assert admin_token(tmp_path) == token


def test_memory_management_scope_revision_and_forget_preview(client):
    payload = {
        "kind": "preference",
        "subjects": ["qq/alice"],
        "content": "喜欢安静的咖啡馆",
        "tier": "long",
        "scope": ["private:alice"],
    }
    created = client.post("/api/memory", json=payload)
    assert created.status_code == 201
    item = created.json()
    assert item["confidence"] == "operator"
    url = f"/api/memory/{item['id']}"
    assert client.post("/api/memory/search", json={"audience": "group:friends"}).json() == []
    profile = client.post(
        "/api/memory/profile",
        json={
            "subject": "qq/alice",
            "audience": "private:alice",
        },
    ).json()
    assert profile["items"][0]["id"] == item["id"]
    assert client.get("/api/memory", params={"subject": "qq/bob"}).json() == []
    edit = {"expected_revision": 1, "use_scope": ["*"], "disclosure_scope": ["*"]}
    assert client.put(url, json=edit).status_code == 409
    edit["allow_wider_sharing"] = True
    assert client.put(url, json=edit).json()["revision"] == 2
    assert client.put(url, json=edit).status_code == 409
    assert len(client.get(url + "/history").json()) == 2
    preview = client.get(url + "/forget-preview").json()
    assert preview["affected_ids"] == [item["id"]]
    assert preview["expected_revision"] == 2
    assert client.post(url + "/forget", json={"expected_revision": 1}).status_code == 409
    forgotten = client.post(url + "/forget", json={"expected_revision": 2}).json()
    assert forgotten["original_chat_retained"]
    assert client.get(url).json()["content"] == ""
    assert len(client.get(url + "/history").json()) == 1
    assert client.app.state.kernel.db.rows("SELECT content FROM memory_sources") == [
        {"content": None}
    ]


def test_memory_manual_failure_is_atomic_and_expiry_rules_validated(client, clock):
    payload = {
        "kind": "current_state",
        "subjects": ["self"],
        "content": "正在画画",
        "scope": ["@self"],
    }
    assert client.post("/api/memory", json=payload).status_code == 422
    payload["valid_until"] = (clock.now() - timedelta(seconds=1)).isoformat()
    assert client.post("/api/memory", json=payload).status_code == 422
    assert client.app.state.kernel.db.rows("SELECT * FROM memory_sources") == []
    payload["valid_until"] = (clock.now() + timedelta(hours=1)).isoformat()
    item = client.post("/api/memory", json=payload).json()
    assert (
        client.put(
            f"/api/memory/{item['id']}",
            json={
                "expected_revision": 1,
                "valid_until": None,
            },
        ).status_code
        == 422
    )
    assert client.get("/api/memory/absent/history").status_code == 404
    config = client.get("/api/config/memory").json()
    config["content"]["daily_reward_limit"] = -1
    assert (
        client.put(
            "/api/config/memory",
            json={
                "expected_revision": config["revision"],
                "content": config["content"],
            },
        ).status_code
        == 422
    )
