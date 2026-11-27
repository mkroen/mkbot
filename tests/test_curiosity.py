from datetime import timedelta
from uuid import uuid4

import pytest
from test_budget_renewal import grant
from test_model_gateway import ScriptedProvider, answer
from test_plan_followup import edit
from test_plans import progress
from test_scheduler import enable, setting

from mkbot.character.curiosity_contracts import (
    ManualLearning,
    ManualQuestion,
    QuestionControl,
    QuestionPursuit,
)
from mkbot.domain.errors import AdmissionDenied, Conflict, ContextInvalidated
from mkbot.domain.models import ActivityRequest, SleepRequest, StrictModel
from mkbot.memory.contracts import ManualMemory, MemoryEdit, MemoryRef
from mkbot.models.contracts import ModelReply, ToolCall, Usage
from mkbot.plugins.contracts import Manifest, Plugin, Tool, ToolResult


def memory(k, text="月相是从地球看月球被太阳照亮部分的变化", *, kind="fact", scope=None):
    return k.memory.create_manual(
        ManualMemory(
            kind=kind, subjects=["self"], content=text, scope=scope or ["@self"], tier="long"
        )
    )


def question(k, clock, *, due=True, **changes):
    return k.curiosity.open(
        ManualQuestion(
            **(
                dict(
                    question="月相为什么变化？",
                    reason="想理解观测中的变化",
                    next_step="阅读已有月相资料并核对自己的理解",
                    due_at=clock.now() if due else None,
                    request_id=str(uuid4()),
                )
                | changes
            )
        )
    )


def record_reply(item, source=None, **changes):
    data = dict(
        question_id=item["id"],
        expected_revision=item["revision"],
        kind="finding",
        statement="月相是观察到的受光部分变化",
        source_refs=["memory:" + source["id"]] if source else [],
        resolves_question=True,
    )
    return ModelReply(
        tool_calls=[ToolCall(id=str(uuid4()), name="curiosity__record", arguments=data | changes)],
        usage=Usage(input_tokens=20, output_tokens=10),
    )


def test_only_the_dispatched_question_offers_to_record_a_finding(kernel, clock):
    def offered(activity_id):
        return kernel.plugins.offer(activity_id=activity_id)["bindings"]

    idle = kernel.activities.create(ActivityRequest(kind="idle", goal="整理想法"))["id"]
    assert "curiosity__pursue" in offered(idle)
    assert "curiosity__record" not in offered(idle)
    assert "plans__progress" not in offered(idle)
    other = kernel.activities.create(ActivityRequest(kind="plan", goal="整理索引"))["id"]
    assert "curiosity__record" not in offered(other)
    original = question(kernel, clock)
    setting(kernel, "scheduler", enabled=True)
    kernel.plans.dispatch_due()
    run = kernel.plans.get(original["id"])["runs"][0]["id"]
    assert "curiosity__record" in offered(run)
    assert "plans__progress" in offered(run)


@pytest.mark.parametrize("internal", [False, True])
async def test_question_records_unresolved_progress_in_its_own_audience(kernel, clock, internal):
    k = kernel
    audience = None if internal else k.chat.create()["id"]
    provider = ScriptedProvider()
    enable(k, provider)
    original = question(k, clock, conversation_id=audience)
    reason = "样卡没有蓝色标记，需要补充原图。"

    async def report():
        request = provider.requests[-1]
        for name in ("curiosity__record", "plans__progress"):
            spec = next(tool for tool in request.tools if tool.name == name)
            assert ("delivery_text" in spec.parameters["properties"]) == (not internal)
        return record_reply(
            original,
            kind="unresolved",
            resolves_question=False,
            statement=reason,
            **({} if internal else {"delivery_text": reason}),
        )

    provider.steps.append(report)
    result = await k.scheduler.step()
    assert result["result"]["status"] == "completed", result
    saved = k.curiosity.get(original["id"])
    assert saved["state"] == "paused" and saved["resolution"] is None
    (update,) = saved["updates"]
    assert (update["note"], update["kind"]) == (reason, "unresolved")
    assert bool(k.outbox.list()) == (not internal)


def actor(k, conversation=None):
    item = k.activities.create(
        ActivityRequest(kind="idle", goal="选择下一步想了解的问题", conversation_id=conversation)
    )
    k.activities.claim(item["id"])
    return item["id"]


async def test_question_to_sourced_learning_uses_existing_plan_and_memory(kernel, clock):
    source = memory(kernel)
    item = question(kernel, clock)
    provider = ScriptedProvider(record_reply(item, source))
    enable(kernel, provider)
    result = await kernel.scheduler.step()
    assert result["result"]["status"] == "completed", result
    saved = kernel.curiosity.get(item["id"])
    assert saved["state"] == "resolved" and saved["plan"]["status"] == "completed"
    assert saved["resolution"]["valid"] and saved["resolution"]["kind"] == "fact"
    assert saved["updates"][0]["origin"] == "character"
    assert len(saved["plan"]["runs"]) == 1 and saved["plan"]["root_id"] == item["plan"]["root_id"]
    assert len(provider.requests) == 1 and not kernel.outbox.list()
    another = actor(kernel)
    context = kernel.curiosity.context(another)
    assert context["items"][0]["resolution"]["id"] == saved["resolution"]["id"]
    assert saved["resolution"]["id"] in [r["id"] for r in kernel.memory.references(another)]


def test_exact_question_dedup_idempotency_and_scope(kernel, clock):
    item = question(kernel, clock, due=False, request_id="same")
    again = question(kernel, clock, due=False, request_id="same")
    assert again["id"] == item["id"]
    assert question(kernel, clock, due=False)["id"] == item["id"]
    with pytest.raises(Conflict, match="同一"):
        question(kernel, clock, due=False, request_id="same", question="另一个问题")
    private = question(kernel, clock, due=False, conversation_id="private:alice")
    assert private["id"] != item["id"]
    other = actor(kernel, "private:bob")
    assert kernel.curiosity.context(other) is None


def test_interest_reference_and_persona_interest_have_real_basis(kernel, clock):
    interest = memory(kernel, "我最近喜欢天文", kind="preference")
    item = question(kernel, clock, due=False, interest=MemoryRef(id=interest["id"], revision=1))
    assert item["basis_kind"] == "interest" and item["interest_id"] == interest["id"]
    with pytest.raises(Conflict, match="初始兴趣"):
        question(kernel, clock, due=False, question="如何画漫画？", persona_interest="漫画")
    saved = kernel.config.get("persona")
    kernel.config.put("persona", saved["content"] | {"interests": ["漫画"]}, saved["revision"])
    item = question(kernel, clock, due=False, question="如何画漫画？", persona_interest="漫画")
    assert item["basis_kind"] == "persona" and item["persona_revision"] == saved["revision"] + 1
    with pytest.raises(Conflict):
        question(
            kernel,
            clock,
            due=False,
            question="私聊的问题",
            conversation_id="private:alice",
            interest=MemoryRef(id=interest["id"], revision=1),
        )


async def test_intent_or_plain_plan_completion_cannot_become_learning(kernel, clock):
    item = question(kernel, clock)
    provider = ScriptedProvider(
        progress(clock, "completed"),
        record_reply(
            item, kind="unresolved", resolves_question=False, statement="尚未找到支持这个问题的资料"
        ),
    )
    enable(kernel, provider)
    await kernel.scheduler.step()
    saved = kernel.curiosity.get(item["id"])
    assert saved["state"] == "paused" and saved["resolution"] is None
    assert saved["updates"][0]["kind"] == "unresolved"
    assert not kernel.db.rows("SELECT * FROM memories WHERE kind='fact'")
    failed = kernel.db.rows("SELECT result FROM tool_calls WHERE tool='plans__progress'")[0][
        "result"
    ]
    assert "curiosity__record" in failed


async def test_question_scope_marker_is_not_answer_evidence(kernel, clock):
    item = question(kernel, clock)
    provider = ScriptedProvider(
        record_reply(item, source_refs=["activity:" + item["id"]]),
        record_reply(
            item, kind="unresolved", resolves_question=False, statement="问题只是意图，尚无答案"
        ),
    )
    enable(kernel, provider)
    await kernel.scheduler.step()
    assert kernel.curiosity.get(item["id"])["resolution"] is None
    assert len(kernel.db.rows("SELECT * FROM curiosity_updates")) == 1


async def test_budget_pause_keeps_pending_record_then_resumes_without_duplicate_model_or_memory(
    kernel, clock
):
    source = memory(kernel)
    item = question(kernel, clock)
    setting(kernel, "execution", max_steps=2)
    provider = ScriptedProvider(record_reply(item, source))
    enable(kernel, provider)
    result = await kernel.scheduler.step()
    assert result["result"]["status"] == "paused", result
    saved = kernel.curiosity.get(item["id"])
    assert saved["state"] == "pending_record" and saved["resolution"] is None
    pending = kernel.db.rows("SELECT * FROM memories WHERE status='pending'")
    assert len(pending) == 1
    grant(kernel, result["activity_id"], steps=1)
    kernel.scheduler.resume(result["activity_id"])
    clock.advance(seconds=3)
    await kernel.scheduler.step()
    saved = kernel.curiosity.get(item["id"])
    assert saved["state"] == "resolved" and saved["resolution"]["id"] == pending[0]["id"]
    assert (
        len(provider.requests) == 1 and len(kernel.db.rows("SELECT * FROM curiosity_updates")) == 1
    )
    assert kernel.activities.get(item["plan"]["root_id"])["steps"] == 3


async def test_pursue_existing_question_preserves_root_and_completed_progress(kernel, clock):
    item = question(kernel, clock)
    provider = ScriptedProvider(
        record_reply(
            item, kind="unresolved", resolves_question=False, statement="还需要阅读一份材料"
        )
    )
    enable(kernel, provider)
    await kernel.scheduler.step()
    saved = kernel.curiosity.get(item["id"])
    origin = actor(kernel)
    kernel.curiosity.context(origin)
    kernel.curiosity.pursue(
        origin,
        QuestionPursuit(
            question_id=item["id"],
            expected_revision=saved["revision"],
            expected_plan_version=saved["plan"]["version"],
            next_step="读取新的月相材料",
            due_at=clock.now() + timedelta(minutes=5),
        ),
    )
    kernel.activities.transition(origin, "completed")
    latest = kernel.curiosity.get(item["id"])
    assert latest["plan"]["root_id"] == item["plan"]["root_id"]
    assert latest["plan"]["progress"] == "还需要阅读一份材料" and len(latest["plan"]["runs"]) == 1
    assert kernel.activities.get(item["id"])["steps"] == 3


async def test_followup_question_from_observation_keeps_parent_and_budget(kernel, clock):
    source = memory(kernel)
    item = question(kernel, clock)
    followup = ModelReply(
        tool_calls=[
            ToolCall(
                id="next-question",
                name="curiosity__open",
                arguments={
                    "question": "不同纬度看到的月相有什么差别？",
                    "reason": "读到受光变化后产生后续问题",
                    "next_step": "比较观察方向",
                    "source_refs": ["memory:" + source["id"]],
                },
            )
        ],
        usage=Usage(input_tokens=20, output_tokens=10),
    )
    provider = ScriptedProvider(followup, record_reply(item, source))
    enable(kernel, provider)
    await kernel.scheduler.step()
    child = next(q for q in kernel.curiosity.list() if q["id"] != item["id"])
    assert (
        child["parent_question_id"] == item["id"]
        and child["plan"]["root_id"] == item["plan"]["root_id"]
    )
    assert kernel.curiosity.get(item["id"])["state"] == "resolved"
    assert child["state"] == "open" and not child["plan"]["runs"]


async def test_practice_requires_real_observation_and_keeps_source_receipt(kernel, clock):
    class Empty(StrictModel):
        pass

    async def observe(context, request):
        return ToolResult(data={"observation": "完成了一个月相示意草图", "artifact": "local-demo"})

    kernel.plugins.register(
        Plugin(
            Manifest(id="practice", name="实践测试", version="1", description="本地模拟绘图观察"),
            (
                Tool(
                    "draw",
                    "生成本地模拟草图",
                    Empty,
                    observe,
                    effect="local",
                    evidence_kind="artifact",
                ),
            ),
        )
    )
    item = question(kernel, clock)

    async def reflect():
        ref = (
            "tool:"
            + kernel.db.rows(
                "SELECT id FROM tool_calls WHERE tool='practice__draw' AND status='succeeded'"
            )[0]["id"]
        )
        return record_reply(
            item, kind="practice", statement="完成草图后能区分光照方向", source_refs=[ref]
        )

    provider = ScriptedProvider(
        ModelReply(
            tool_calls=[ToolCall(id="draw", name="practice__draw", arguments={})],
            usage=Usage(input_tokens=10, output_tokens=10),
        ),
        reflect,
    )
    enable(kernel, provider)
    await kernel.scheduler.step()
    saved = kernel.curiosity.get(item["id"])
    assert saved["state"] == "resolved" and saved["resolution"]["kind"] == "experience"
    assert any(ref.startswith("tool:") for ref in saved["resolution"]["source_refs"])


async def test_delivery_requirement_waits_for_actual_receipt_before_learning_is_applied(
    kernel, clock
):
    from test_plan_followup import settle

    conversation = "private:alice"
    source = memory(kernel, scope=[conversation])
    item = question(kernel, clock, conversation_id=conversation)
    edit(kernel, item["plan"], completion_mode="delivered", due_at=clock.now())
    provider = ScriptedProvider(
        record_reply(item, source, delivery_text="月相是观察到的受光部分变化。")
    )
    enable(kernel, provider)
    await kernel.scheduler.step()
    assert kernel.curiosity.get(item["id"])["state"] == "pending_record"
    settle(kernel, kernel.plans.get(item["id"])["fulfillment"]["id"])
    assert kernel.curiosity.get(item["id"])["state"] == "resolved"
    assert kernel.plans.get(item["id"])["fulfillment"]["status"] == "sent"


def test_manual_learning_uses_existing_memory_and_change_requires_review(kernel, clock):
    item = question(kernel, clock, due=False)
    source = memory(kernel)
    result = kernel.curiosity.attach_memory(
        item["id"],
        ManualLearning(
            expected_revision=item["revision"],
            expected_plan_version=item["plan"]["version"],
            memory=MemoryRef(id=source["id"], revision=1),
            reason="管理员核对已有资料",
        ),
    )
    assert result["state"] == "resolved" and result["updates"][0]["origin"] == "operator"
    reader = actor(kernel)
    kernel.curiosity.context(reader)
    kernel.memory.revise(
        source["id"], MemoryEdit(expected_revision=1, content="更准确的受光变化说明")
    )
    assert kernel.curiosity.get(item["id"])["state"] == "needs_review"
    with pytest.raises(ContextInvalidated):
        kernel.assert_context(reader)
    assert kernel.curiosity.get(item["id"])["updates"][0]["note"] == ""


def test_pause_and_drop_are_recorded_and_completed_question_is_not_reopened(kernel, clock):
    item = question(kernel, clock, due=False)
    paused = kernel.curiosity.control(
        item["id"],
        QuestionControl(
            expected_plan_version=item["plan"]["version"], decision="pause", reason="先休息一下"
        ),
    )
    assert paused["state"] == "paused" and paused["updates"][0]["note"] == "先休息一下"
    dropped = kernel.curiosity.control(
        item["id"],
        QuestionControl(
            expected_plan_version=paused["plan"]["version"],
            decision="drop",
            reason="暂时没有兴趣继续",
        ),
    )
    assert dropped["state"] == "dropped"
    with pytest.raises(Conflict):
        kernel.plans.schedule_next(item["id"], dropped["plan"]["version"])


async def test_sleep_does_not_explore_and_interest_forgetting_cleans_question(kernel, clock):
    interest = memory(kernel, "我喜欢研究月相", kind="preference")
    item = question(kernel, clock, interest=MemoryRef(id=interest["id"], revision=1))
    provider = ScriptedProvider()
    enable(kernel, provider)
    kernel.lifecycle.request_sleep(
        SleepRequest(
            reason="休息",
            earliest_wake_at=clock.now() + timedelta(hours=1),
            latest_wake_at=clock.now() + timedelta(hours=2),
        )
    )
    await kernel.scheduler.step()
    assert not provider.requests
    kernel.memory.forget(interest["id"], 1)
    saved = kernel.curiosity.get(item["id"])
    assert saved["state"] == "invalidated" and saved["reason"] == ""


def test_open_question_limits_are_shared_with_plan_limits_and_transactional(kernel, clock):
    setting(kernel, "curiosity", max_open_questions=1)
    item = question(kernel, clock, due=False)
    with pytest.raises(AdmissionDenied, match="上限"):
        question(kernel, clock, due=False, question="另一个问题")
    assert len(kernel.plans.list()) == 1 and len(kernel.curiosity.list()) == 1
    assert kernel.curiosity.get(item["id"])["revision"] == 1


async def test_same_failed_step_waits_for_new_information(kernel, clock):
    item = question(kernel, clock)
    provider = ScriptedProvider(
        record_reply(
            item, kind="unresolved", resolves_question=False, statement="尚未找到可以回答的资料"
        )
    )
    enable(kernel, provider)
    await kernel.scheduler.step()
    saved = kernel.curiosity.get(item["id"])
    origin = actor(kernel)
    kernel.curiosity.context(origin)
    request = QuestionPursuit(
        question_id=item["id"],
        expected_revision=saved["revision"],
        expected_plan_version=saved["plan"]["version"],
        next_step=item["plan"]["next_step"],
        due_at=clock.now() + timedelta(minutes=5),
    )
    with pytest.raises(Conflict, match="没有新资料"):
        kernel.curiosity.pursue(origin, request)
    assert kernel.curiosity.get(item["id"])["plan"]["due_at"] is None
    fresh = memory(kernel, "新的月相阅读资料")
    kernel.memory.select_refs(origin, [{"id": fresh["id"], "revision": fresh["revision"]}])
    kernel.curiosity.pursue(origin, request)
    saved = kernel.curiosity.get(item["id"])
    assert saved["state"] == "scheduled" and saved["plan"]["root_id"] == item["plan"]["root_id"]


def test_manual_record_retry_does_not_duplicate_or_restore_forgotten_answer(kernel, clock):
    item = question(kernel, clock, due=False)
    answer_memory = memory(kernel)
    request = ManualLearning(
        expected_revision=item["revision"],
        expected_plan_version=item["plan"]["version"],
        memory=MemoryRef(id=answer_memory["id"], revision=1),
        reason="管理员核对资料",
    )
    kernel.curiosity.attach_memory(item["id"], request)
    kernel.curiosity.attach_memory(item["id"], request)
    assert len(kernel.curiosity.get(item["id"])["updates"]) == 1
    kernel.memory.forget(answer_memory["id"], 1)
    saved = kernel.curiosity.attach_memory(item["id"], request)
    assert saved["state"] == "needs_review" and not saved["updates"][0]["note"]
    assert len(saved["updates"]) == 1


def test_management_api_resource_scope_and_manual_learning(tmp_path, clock):
    from fastapi.testclient import TestClient

    from mkbot.api.app import create_app

    with TestClient(
        create_app(tmp_path / "api", "curiosity-test-token-only", clock=clock)
    ) as client:
        assert client.get("/api/curiosity").status_code == 401
        client.headers["Authorization"] = "Bearer curiosity-test-token-only"
        k = client.app.state.kernel
        k.lifecycle.pause(True)
        own = memory(k)
        private = memory(k, "另一个会话的私密记录", scope=["private:other"])
        resources = client.get("/api/curiosity-resources").json()
        assert own["id"] in [r["id"] for r in resources]
        assert private["id"] not in [r["id"] for r in resources]
        response = client.post(
            "/api/curiosity",
            json={
                "request_id": "question",
                "question": "月相是什么？",
                "reason": "想理解已看到的资料",
                "next_step": "阅读月相资料",
            },
        )
        assert response.status_code == 201
        item = response.json()
        body = {
            "expected_revision": item["revision"],
            "expected_plan_version": item["plan"]["version"],
            "memory": {"id": own["id"], "revision": 1},
            "reason": "管理员核对已有记录",
        }
        resolved = client.post(f"/api/curiosity/{item['id']}/record", json=body)
        assert resolved.status_code == 200 and resolved.json()["state"] == "resolved"
        assert resolved.json()["updates"][0]["origin"] == "operator"
        assert client.post(f"/api/curiosity/{item['id']}/record", json=body).status_code == 200


def test_question_context_budget_reports_omissions_without_selecting_hidden_material(kernel, clock):
    from mkbot.storage.database import encode

    for number in range(5):
        question(
            kernel,
            clock,
            due=False,
            question=f"第{number}个问题：" + "如何理解月相的变化" * 50,
            reason="起因说明" * 100,
        )
    setting(kernel, "curiosity", context_chars=500)
    current = actor(kernel)
    result = kernel.curiosity.context(current)
    assert result["has_more"] and result["items"] == [] and len(encode(result)) <= 500
    assert (
        kernel.memory.references(current) == [] and kernel.memory.source_references(current) == []
    )


async def test_manual_conclusion_refreshes_inflight_context_without_changing_completed_plan(
    kernel, clock
):
    item = question(kernel, clock, due=False)
    source = memory(kernel)
    plan = edit(
        kernel,
        item["plan"],
        status="completed",
        next_step="",
        progress="原执行已结束，尚未关联结论",
    )

    async def changed():
        kernel.curiosity.attach_memory(
            item["id"],
            ManualLearning(
                expected_revision=item["revision"],
                expected_plan_version=plan["version"],
                memory=MemoryRef(id=source["id"], revision=1),
                reason="人工核对完成",
            ),
        )
        return answer("旧状态：尚未关联结论")

    provider = ScriptedProvider(changed, answer("新状态：已有带来源的结论"))
    enable(kernel, provider)
    reader = actor(kernel)
    result = await kernel.agent.run(reader)
    assert result["status"] == "completed"
    assert kernel.activities.get(reader)["checkpoint"]["agent"]["context_refreshes"] == 1
    assert kernel.plans.get(item["id"])["version"] == plan["version"]
    assert len(provider.requests) == 2 and any(
        c["status"] == "invalidated" for c in kernel.models.calls()
    )
