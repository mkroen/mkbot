import json
import sqlite3
from datetime import timedelta
from uuid import uuid4

import pytest
from conftest import restore_v16_commitment_schema
from test_model_gateway import ScriptedProvider
from test_plan_changes import commitment
from test_plan_followup import edit, settle
from test_plans import progress
from test_scheduler import enable

from mkbot.channels.internal import ChatMessage
from mkbot.domain.errors import AdmissionDenied, Conflict, ContextInvalidated, StaleActivityContext
from mkbot.domain.models import ActivityRequest, SleepRequest
from mkbot.memory.contracts import MemoryProposal
from mkbot.models.contracts import ModelReply, ToolCall, Usage
from mkbot.runtime.commitment_contracts import CommitmentFeedback, ManualCommitmentFollowup
from mkbot.runtime.kernel import Kernel
from mkbot.storage.database import SCHEMA_VERSION


async def delivered(k, clock, *, internal=True):
    plan = commitment(k, clock, internal=internal, due_at=clock.now())
    provider = ScriptedProvider(progress(clock, "completed", delivery_text="三本书及阅读理由"))
    enable(k, provider)
    await k.scheduler.step()
    saved = k.plans.get(plan["id"])
    if internal:
        k.chat.deliver()
    else:
        settle(k, saved["fulfillment"]["id"])
    return k.plans.get(plan["id"]), provider


def feedback(
    k, plan, kind="needs_changes", note="请补上适合初学者的理由", *, internal=True, **changes
):
    latest = k.plans.get(plan["id"])
    request = CommitmentFeedback(
        **(
            dict(
                expected_terms_revision=latest["terms_revision"],
                expected_feedback_revision=latest["feedback_revision"],
                request_id=str(uuid4()),
                kind=kind,
                note=note,
            )
            | changes
        )
    )
    return k.commitments.respond(
        plan["id"], request, conversation_id=plan["conversation_id"] if internal else None
    )


def followup(k, plan, **changes):
    current = k.plans.get(plan["id"])["feedback"]
    return ManualCommitmentFollowup(
        **(
            dict(
                feedback_id=current["current"]["id"],
                expected_feedback_revision=current["revision"],
                request_id=str(uuid4()),
                goal="补充初学者的阅读建议",
                next_step="核对三本书的阅读门槛",
                acceptance_criteria="逐本补充适合初学者的原因",
            )
            | changes
        )
    )


def reader(k, conversation):
    item = k.activities.create(
        ActivityRequest(kind="chat", goal="查看约定", conversation_id=conversation)
    )
    k.activities.claim(item["id"])
    return item["id"]


async def test_delivery_and_feedback_are_distinct_and_do_not_change_relationship_scores(
    kernel, clock
):
    plan, _ = await delivered(kernel, clock)
    person = kernel.relationships.get(plan["beneficiary_id"], plan["conversation_id"])
    assert plan["status"] == "completed" and plan["feedback_revision"] == 0
    assert person["scores"] == dict(familiarity=0, affinity=0, trust=0)
    assert person["commitments"]["items"][0]["delivery_timing"] == "on_time"
    result = feedback(kernel, plan, "received", "")
    assert result["current"] is None and not result["needs_changes"]
    result = feedback(kernel, plan)
    assert result["needs_changes"] and result["current"]["actor_kind"] == "participant"
    feedback(kernel, plan, "received", "")
    assert kernel.plans.get(plan["id"])["feedback"]["needs_changes"]
    assert kernel.plans.get(plan["id"])["version"] == plan["version"]
    assert kernel.relationships.get(plan["beneficiary_id"])["scores"] == person["scores"]


async def test_feedback_scope_actual_receipt_and_optimistic_version(kernel, clock):
    plan, _ = await delivered(kernel, clock)
    other = kernel.chat.create("另一个会话")["id"]
    req = CommitmentFeedback(
        expected_terms_revision=1,
        expected_feedback_revision=0,
        request_id="feedback",
        kind="satisfied",
    )
    with pytest.raises(Conflict, match="原会话"):
        kernel.commitments.respond(plan["id"], req, conversation_id=other)
    with pytest.raises(ValueError, match="依据"):
        kernel.commitments.respond(plan["id"], req)
    feedback(kernel, plan)
    with pytest.raises(Conflict, match="反馈已变化"):
        kernel.commitments.respond(plan["id"], req, conversation_id=plan["conversation_id"])
    pending = commitment(kernel, clock, internal=True)
    with pytest.raises(Conflict, match="实际交付"):
        kernel.commitments.respond(pending["id"], req, conversation_id=pending["conversation_id"])


async def test_feedback_idempotency_and_change_of_mind_produce_only_real_new_events(kernel, clock):
    plan, _ = await delivered(kernel, clock)
    first = feedback(kernel, plan, request_id="same")
    feedback(kernel, plan, request_id="same", expected_feedback_revision=0)
    feedback(kernel, plan)
    assert len(kernel.db.rows("SELECT * FROM events")) == 1
    with pytest.raises(Conflict, match="同一"):
        feedback(kernel, plan, request_id="same", note="另一份要求", expected_feedback_revision=0)
    feedback(kernel, plan, "satisfied", "可以了")
    last = feedback(kernel, plan)
    assert last["needs_changes"] and last["current"]["id"] != first["current"]["id"]
    assert len(kernel.db.rows("SELECT * FROM events")) == 3


async def test_person_context_is_scoped_bounded_and_feedback_changes_refresh_only_reader(
    kernel, clock
):
    plan, _ = await delivered(kernel, clock)
    actor = reader(kernel, plan["conversation_id"])
    snippets = kernel.relationships.context(actor, [plan["beneficiary_id"]])
    assert snippets[0]["commitments"]["items"][0]["id"] == plan["id"]
    assert len(json.dumps(snippets[0]["commitments"], ensure_ascii=False)) < 2500
    other = reader(kernel, "private:another")
    assert not kernel.relationships.context(other, [plan["beneficiary_id"]])[0]["commitments"][
        "items"
    ]
    feedback(kernel, plan)
    with pytest.raises(StaleActivityContext):
        kernel.assert_context(actor)
    kernel.assert_context(plan["id"])
    assert kernel.plans.get(plan["id"])["version"] == plan["version"]
    with kernel.db.transaction() as tx:
        tx.execute("UPDATE activity_commitment_refs SET historical=1 WHERE activity_id=?", (actor,))
    snippets = kernel.relationships.context(actor, [plan["beneficiary_id"]])
    assert snippets[0]["commitments"]["items"][0]["needs_changes"]
    assert any(x.startswith("event:") for x in kernel.memory.source_references(actor))


async def test_manual_followup_waits_for_notice_and_preserves_root_deadline_and_completion_mode(
    kernel, clock
):
    plan, _ = await delivered(kernel, clock)
    feedback(kernel, plan)
    request = followup(kernel, plan)
    child = kernel.commitments.follow_up(request)
    assert child["root_id"] == plan["root_id"] and child["parent_id"] == plan["id"]
    assert (
        child["deadline_at"] == plan["deadline_at"]
        and child["completion_mode"] == plan["completion_mode"]
    )
    assert child["blockers"] and child["announcement"] is None
    assert kernel.commitments.follow_up(request)["id"] == child["id"]
    with pytest.raises(Conflict, match="未结束"):
        kernel.commitments.follow_up(followup(kernel, plan))
    kernel.commitments.tick()
    kernel.commitments.tick()
    child = kernel.plans.get(child["id"])
    assert child["announcement"]["status"] == "pending"
    kernel.chat.deliver()
    assert not kernel.plans.get(child["id"])["blockers"]
    assert kernel.plans.get(plan["id"])["status"] == "completed"
    assert (
        len(
            kernel.db.rows("SELECT * FROM deliveries WHERE action_key LIKE 'commitment-followup:%'")
        )
        == 1
    )


async def test_followup_delivery_does_not_resolve_issue_until_explicit_satisfaction(kernel, clock):
    plan, provider = await delivered(kernel, clock)
    feedback(kernel, plan)
    child = kernel.commitments.follow_up(followup(kernel, plan))
    kernel.commitments.tick()
    kernel.chat.deliver()
    # 审阅反馈后到期执行；不把待审阅的真实反馈跳过。
    from test_scheduler import choice

    provider.steps.extend(
        [choice("no_reply"), progress(clock, "completed", delivery_text="补充后的理由")]
    )
    clock.advance(seconds=3)
    await kernel.scheduler.step()
    clock.advance(seconds=60)
    await kernel.scheduler.step()
    kernel.chat.deliver()
    child = kernel.plans.get(child["id"])
    assert child["status"] == "completed"
    assert kernel.plans.get(plan["id"])["feedback"]["needs_changes"]
    with pytest.raises(Conflict, match="已交付"):
        kernel.commitments.follow_up(followup(kernel, plan))
    feedback(kernel, child, "satisfied", "这样就可以了")
    assert not kernel.plans.get(plan["id"])["feedback"]["needs_changes"]
    feedback(kernel, child, "needs_changes", "还要补一本")
    assert kernel.plans.get(plan["id"])["feedback"]["needs_changes"]


async def test_model_can_follow_up_selected_feedback_through_normal_tool_loop(kernel, clock):
    plan, provider = await delivered(kernel, clock)
    result = feedback(kernel, plan)
    provider.steps.append(
        ModelReply(
            tool_calls=[
                ToolCall(
                    id="repair",
                    name="plans__follow_up",
                    arguments={
                        "feedback_id": result["current"]["id"],
                        "expected_feedback_revision": result["revision"],
                        "goal": "补充初学者阅读建议",
                        "next_step": "检查阅读难度",
                        "acceptance_criteria": "逐本给出建议",
                    },
                )
            ],
            usage=Usage(input_tokens=10, output_tokens=10),
        )
    )
    clock.advance(seconds=3)
    response = await kernel.scheduler.step()
    assert response["status"] == "dispatched" and response["result"]["status"] == "completed", (
        response
    )
    child = next(x for x in kernel.plans.list() if x["id"] != plan["id"])
    assert child["root_id"] == plan["root_id"]
    assert child["creator_id"] != child["parent_id"]
    assert "请补上适合初学者的理由" in str(provider.requests[-1].messages)
    kernel.chat.deliver()
    assert kernel.plans.get(child["id"])["announcement"]["status"] == "sent"
    assert not kernel.plans.get(child["id"])["blockers"]


async def test_forgetting_feedback_redacts_duplicate_and_keeps_original_delivery(kernel, clock):
    plan, _ = await delivered(kernel, clock)
    result = feedback(kernel, plan)
    actor = reader(kernel, plan["conversation_id"])
    kernel.relationships.context(actor, [plan["beneficiary_id"]])
    memory = kernel.memory.propose(
        MemoryProposal(
            kind="fact",
            content="对方请求补充初学者理由",
            subjects=[plan["beneficiary_id"]],
            source_refs=[result["current"]["source_ref"]],
        ),
        activity_id=actor,
    )
    # 此记忆由混合上下文派生会继承原约定范围；纯反馈另行只读选入。
    isolated = reader(kernel, plan["conversation_id"])
    kernel.memory.select_sources(isolated, [result["current"]["source_ref"]])
    pure = kernel.memory.propose(
        MemoryProposal(
            kind="fact",
            content="请补充初学者理由",
            subjects=[plan["beneficiary_id"]],
            source_refs=[result["current"]["source_ref"]],
        ),
        activity_id=isolated,
    )
    kernel.memory.forget(pure["id"], pure["revision"])
    saved = kernel.plans.get(plan["id"])
    assert saved["goal"] == plan["goal"] and saved["fulfillment"]["status"] == "sent"
    assert saved["feedback"]["history"][0]["redacted"]
    assert not saved["feedback"]["history"][0]["note"]
    with pytest.raises(ContextInvalidated):
        kernel.assert_context(actor)
    assert kernel.memory.get(memory["id"])["status"] == "forgotten"


async def test_sleep_defers_followup_notice_and_root_plan_cap_is_not_reset(kernel, clock):
    plan, _ = await delivered(kernel, clock)
    feedback(kernel, plan)
    kernel.lifecycle.request_sleep(
        SleepRequest(
            reason="休息",
            earliest_wake_at=clock.now() + timedelta(hours=1),
            latest_wake_at=clock.now() + timedelta(hours=2),
        )
    )
    child = kernel.commitments.follow_up(followup(kernel, plan))
    kernel.commitments.tick()
    assert kernel.plans.get(child["id"])["announcement"] is None
    edit(kernel, child, status="cancelled")
    settings = kernel.config.get("scheduler")
    kernel.config.put(
        "scheduler", settings["content"] | {"max_plans_per_root": 2}, settings["revision"]
    )
    with pytest.raises(AdmissionDenied, match="原根"):
        kernel.commitments.follow_up(followup(kernel, plan))


async def test_operator_feedback_is_labelled_and_attention_bonus_is_scoped_and_bounded(
    kernel, clock
):
    plan, _ = await delivered(kernel, clock, internal=False)
    result = feedback(kernel, plan, internal=False)
    assert result["current"]["actor_kind"] == "operator" and result["current"]["event_id"] is None
    participants = [{"source": "test", "sender": "alice"}]
    assert kernel.commitments.attention(plan["conversation_id"], participants) == 5
    assert kernel.commitments.attention("private:bob", participants) == 0
    feedback(kernel, plan, "satisfied", "对方明确说可以", internal=False)
    assert kernel.commitments.attention(plan["conversation_id"], participants) == 0


def test_v16_migration_registers_beneficiaries_without_inventing_feedback(tmp_path, clock):
    directory = tmp_path / "v16"
    old = Kernel(directory, clock)
    plan = commitment(old, clock)
    old.close()
    with sqlite3.connect(directory / "mkbot.sqlite3") as tx:
        restore_v16_commitment_schema(tx)
        tx.execute("DELETE FROM people")
        tx.execute("PRAGMA user_version=16")
    new = Kernel(directory, clock)
    try:
        saved = new.plans.get(plan["id"])
        assert saved["goal"] == plan["goal"] and saved["feedback_revision"] == 0
        assert not saved["feedback"]["history"]
        assert new.relationships.get(plan["beneficiary_id"])["scores"]["trust"] == 0
        assert new.db.rows("PRAGMA user_version")[0]["user_version"] == SCHEMA_VERSION
    finally:
        new.close()


async def test_new_feedback_discards_inflight_reply_and_rebuilds_same_activity(kernel, clock):
    plan, provider = await delivered(kernel, clock)

    async def changed_feedback():
        feedback(kernel, plan)
        return ModelReply(text="旧回复：已经满意了", usage=Usage(input_tokens=10, output_tokens=5))

    provider.steps.extend(
        [
            changed_feedback,
            ModelReply(text="已看到修改要求", usage=Usage(input_tokens=10, output_tokens=5)),
        ]
    )
    kernel.chat.send(
        plan["conversation_id"], ChatMessage(text="我们之前约定了什么？", request_id="ask")
    )
    clock.advance(seconds=3)
    result = await kernel.scheduler.step()
    assert result["result"]["status"] == "completed"
    actor = kernel.activities.get(result["activity_id"])
    assert actor["checkpoint"]["agent"]["context_refreshes"] == 1
    assert len(provider.requests) == 3
    kernel.chat.deliver()
    assert not any("旧回复" in d["payload"].get("text", "") for d in kernel.outbox.list())
    assert kernel.plans.get(plan["id"])["version"] == plan["version"]


async def test_superseded_feedback_blocks_unsent_followup_without_busy_timer(kernel, clock):
    plan, _ = await delivered(kernel, clock)
    feedback(kernel, plan)
    child = kernel.commitments.follow_up(followup(kernel, plan))
    feedback(kernel, plan, "satisfied", "不用修改了，原稿就可以")
    kernel.commitments.tick()
    assert kernel.commitments.next_at() is None
    saved = kernel.plans.get(child["id"])
    assert saved["announcement"] is None and "新反馈" in " ".join(saved["blockers"])
    assert saved["goal"] == child["goal"]


async def test_superseded_feedback_retracts_queued_notice_without_resending(kernel, clock):
    plan, _ = await delivered(kernel, clock)
    feedback(kernel, plan)
    child = kernel.commitments.follow_up(followup(kernel, plan))
    kernel.commitments.tick()
    notice = kernel.plans.get(child["id"])["announcement"]
    assert notice["status"] == "pending"
    feedback(kernel, plan, "satisfied", "原稿已经够用了")
    kernel.chat.deliver()
    assert kernel.outbox.get(notice["id"])["status"] == "cancelled"
    assert kernel.plans.get(child["id"])["blockers"]
    assert kernel.plans.get(plan["id"])["fulfillment"]["status"] == "sent"


async def test_forgetting_repair_satisfaction_reopens_original_issue(kernel, clock):
    plan, _ = await delivered(kernel, clock)
    feedback(kernel, plan)
    child = kernel.commitments.follow_up(followup(kernel, plan))
    kernel.commitments.tick()
    kernel.chat.deliver()
    child = edit(
        kernel,
        child,
        status="completed",
        completion_note="管理员核对修改完成",
        completion_receipt="模拟人工交付记录",
    )
    result = feedback(kernel, child, "satisfied", "对方明确说修改后可以", internal=False)
    assert not kernel.plans.get(plan["id"])["feedback"]["needs_changes"]
    actor = reader(kernel, plan["conversation_id"])
    source = result["current"]["source_ref"]
    kernel.memory.select_sources(actor, [source])
    memory = kernel.memory.propose(
        MemoryProposal(
            kind="fact",
            content="对方对修改满意",
            subjects=[plan["beneficiary_id"]],
            source_refs=[source],
        ),
        activity_id=actor,
    )
    kernel.memory.forget(memory["id"], memory["revision"])
    assert kernel.plans.get(plan["id"])["feedback"]["needs_changes"]
    assert kernel.plans.get(plan["id"])["fulfillment"]["status"] == "sent"


async def test_feedback_does_not_break_dependency_snapshot_of_delivered_artifact(kernel, clock):
    from mkbot.runtime.planning import ManualPlan

    plan, provider = await delivered(kernel, clock)
    dependent = kernel.plans.create(
        ManualPlan(
            goal="复用已经交付的资料",
            next_step="写一份摘要",
            conversation_id=plan["conversation_id"],
            depends_on=[plan["id"]],
            due_at=clock.now(),
        )
    )
    provider.steps.append(progress(clock, "completed"))
    clock.advance(seconds=3)
    await kernel.scheduler.step()
    saved = kernel.plans.get(dependent["id"])
    assert (
        saved["status"] == "completed"
        and saved["dependencies"][0]["snapshot_version"] == plan["version"]
    )
    feedback(kernel, plan)
    assert not kernel.plans.get(dependent["id"])["dependencies"][0]["blocker"]


async def test_internal_and_operator_api_feedback_and_followup(tmp_path, clock):
    from fastapi.testclient import TestClient

    from mkbot.api.app import create_app

    directory = tmp_path / "api-feedback"
    k = Kernel(directory, clock)
    plan, _ = await delivered(k, clock)
    other = k.chat.create("其他会话")["id"]
    k.lifecycle.pause(True)
    k.close()
    with TestClient(create_app(directory, "test-feedback-local-only", clock=clock)) as client:
        path = (
            f"/api/chat/conversations/{plan['conversation_id']}/commitments/{plan['id']}/feedback"
        )
        body = dict(
            expected_terms_revision=1,
            expected_feedback_revision=0,
            request_id="api",
            kind="needs_changes",
            note="请补充适合初学者的原因",
        )
        assert client.post(path, json=body).status_code == 401
        client.headers["Authorization"] = "Bearer test-feedback-local-only"
        assert (
            client.post(path.replace(plan["conversation_id"], other), json=body).status_code == 409
        )
        result = client.post(path, json=body)
        assert result.status_code == 200 and result.json()["needs_changes"]
        assert client.post(path, json=body).status_code == 200
        snapshot = client.get(f"/api/chat/conversations/{plan['conversation_id']}").json()
        outgoing = next(m for m in snapshot["messages"] if m["role"] == "assistant")
        assert outgoing["commitment"]["feedback"]["current"]["actor_kind"] == "participant"
        person = client.get(
            "/api/people/internal-console%2Foperator", params={"audience": other}
        ).json()
        assert person["commitments"]["items"] == []
        request = followup(client.app.state.kernel, plan)
        created = client.post("/api/commitment-followups", json=request.model_dump(mode="json"))
        assert created.status_code == 201
        assert (
            created.json()["root_id"] == plan["root_id"] and created.json()["announcement"] is None
        )
