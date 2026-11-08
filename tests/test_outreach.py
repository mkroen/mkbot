import sqlite3
from datetime import timedelta
from uuid import uuid4

import pytest
from conftest import restore_v17_outreach_schema
from test_model_gateway import ScriptedProvider
from test_scheduler import enable, setting

from mkbot.channels.internal import ChatMessage
from mkbot.domain.errors import AdmissionDenied, Conflict, ContextInvalidated
from mkbot.domain.models import ActivityRequest, SleepRequest
from mkbot.memory.contracts import ManualMemory, MemoryRef
from mkbot.models.contracts import ModelReply, ToolCall, Usage
from mkbot.runtime.kernel import Kernel
from mkbot.runtime.outreach_contracts import (
    ContactPolicy,
    ManualOutreach,
    OutreachControl,
    OutreachProposal,
)
from mkbot.storage.database import SCHEMA_VERSION


def target(k, **options):
    conversation = k.chat.create("允许联系的内部会话")["id"]
    k.outreach.edit_target(
        conversation,
        ContactPolicy(
            **(
                dict(
                    expected_revision=0,
                    enabled=True,
                    label="小林",
                    quiet_enabled=False,
                    after_message_minutes=0,
                    allow_check_ins=True,
                )
                | options
            )
        ),
    )
    return conversation


def source(k, content="这周可以观察到木星", scope=None):
    return k.memory.create_manual(
        ManualMemory(
            kind="fact", subjects=["self"], content=content, scope=scope or ["*"], tier="long"
        )
    )


def proposal(k, conversation, memory=None, **changes):
    return ManualOutreach(
        **(
            dict(
                conversation_id=conversation,
                request_id=str(uuid4()),
                memories=[MemoryRef(id=memory["id"], revision=memory["revision"])]
                if memory
                else [],
                kind="share" if memory else "check_in",
                rationale="对象喜欢天文，资料与其兴趣相关",
            )
            | changes
        )
    )


def decision(choice="send", **changes):
    data = dict(
        decision=choice,
        reason="有适合当前对象的新资料",
        text="这周可以看看木星。" if choice == "send" else "",
    )
    return ModelReply(
        tool_calls=[ToolCall(id=str(uuid4()), name="outreach__decide", arguments=data | changes)],
        usage=Usage(input_tokens=20, output_tokens=10),
    )


def configure(k, provider):
    enable(k, provider)
    setting(k, "outreach", enabled=True)


async def test_manual_candidate_is_reviewed_and_delivered_once_under_original_budget(kernel, clock):
    conversation = target(kernel)
    item = kernel.outreach.propose(proposal(kernel, conversation, source(kernel)))
    provider = ScriptedProvider(decision())
    configure(kernel, provider)
    result = await kernel.scheduler.step()
    assert result["result"]["status"] == "completed", result
    kernel.chat.deliver()
    saved = kernel.outreach.get(item["id"])
    assert saved["status"] == "sent" and saved["delivery"]["status"] == "sent"
    assert len(provider.requests) == 1
    assert [t.name for t in provider.requests[0].tools] == ["outreach__decide"]
    for _ in range(3):
        clock.advance(seconds=3)
        await kernel.scheduler.step()
    assert len(provider.requests) == 1 and len(kernel.outbox.list()) == 1


async def test_sleep_pause_and_disabled_settings_do_not_start_contact(kernel, clock):
    conversation = target(kernel)
    item = kernel.outreach.propose(proposal(kernel, conversation, source(kernel)))
    provider = ScriptedProvider(decision())
    enable(kernel, provider)
    await kernel.scheduler.step()
    assert not provider.requests
    setting(kernel, "outreach", enabled=True)
    kernel.lifecycle.pause(True)
    await kernel.scheduler.step()
    assert not provider.requests
    kernel.lifecycle.pause(False)
    kernel.lifecycle.request_sleep(
        SleepRequest(
            reason="休息",
            earliest_wake_at=clock.now() + timedelta(hours=1),
            latest_wake_at=clock.now() + timedelta(hours=2),
        )
    )
    await kernel.scheduler.step()
    assert not provider.requests and not kernel.outbox.list()
    assert kernel.outreach.get(item["id"])["status"] == "waiting"


async def test_quiet_hours_wait_without_model_calls_and_expired_candidates_never_replay(
    kernel, clock
):
    conversation = target(kernel, quiet_enabled=True, quiet_start_hour=8, quiet_end_hour=10)
    item = kernel.outreach.propose(
        proposal(
            kernel, conversation, source(kernel), expires_at=clock.now() + timedelta(minutes=30)
        )
    )
    provider = ScriptedProvider(decision())
    configure(kernel, provider)
    await kernel.scheduler.step()
    assert not provider.requests and kernel.outreach.get(item["id"])["ready_at"] is None
    clock.advance(seconds=3600)
    await kernel.scheduler.step()
    assert kernel.outreach.get(item["id"])["status"] == "expired" and not provider.requests


async def test_new_target_context_does_not_copy_private_origin_or_free_text_rationale(
    kernel, clock
):
    conversation = target(kernel)
    public = source(kernel)
    private = source(kernel, "秘密：家里的门锁号码", ["@self"])
    actor = kernel.activities.create(ActivityRequest(kind="idle", goal="内部整理私人记录"))
    kernel.activities.claim(actor["id"])
    provider = ScriptedProvider(decision())
    configure(kernel, provider)
    kernel.memory.select_refs(
        actor["id"], [{"id": m["id"], "revision": m["revision"]} for m in (public, private)]
    )
    kernel.outreach.catalog(actor["id"])
    item = kernel.outreach.propose(
        OutreachProposal(
            conversation_id=conversation,
            rationale="秘密内部理由不应出现在目标会话",
            memories=[MemoryRef(id=public["id"], revision=public["revision"])],
        ),
        activity_id=actor["id"],
        key="share",
    )
    assert item["root_id"] == actor["root_id"]
    kernel.activities.transition(actor["id"], "completed")
    await kernel.scheduler.step()
    text = str(provider.requests[0].messages)
    assert "木星" in text and "门锁号码" not in text and "秘密内部理由" not in text
    assert "内部整理私人记录" not in text


def test_target_scope_known_target_and_actual_selected_sources_are_required(kernel):
    conversation = target(kernel)
    private = source(kernel, scope=["private:alice"])
    with pytest.raises(ContextInvalidated):
        kernel.outreach.propose(proposal(kernel, conversation, private))
    public = source(kernel)
    actor = kernel.activities.create(ActivityRequest(kind="idle", goal="研究星空"))
    kernel.activities.claim(actor["id"])
    setting(kernel, "outreach", enabled=True)
    args = OutreachProposal(
        conversation_id=conversation,
        rationale="适合对方",
        memories=[MemoryRef(id=public["id"], revision=1)],
    )
    with pytest.raises(Conflict, match="本轮已提供"):
        kernel.outreach.propose(args, activity_id=actor["id"], key="a")
    kernel.outreach.catalog(actor["id"])
    with pytest.raises(Conflict, match="实际读取"):
        kernel.outreach.propose(args, activity_id=actor["id"], key="a")


def test_idempotency_and_same_content_deduplicate_across_distinct_memories(kernel):
    conversation = target(kernel)
    first = source(kernel, "木星 可以 观测")
    second = source(kernel, "木星  可以 观测")
    request = proposal(kernel, conversation, first, request_id="stable")
    item = kernel.outreach.propose(request)
    assert kernel.outreach.propose(request)["id"] == item["id"]
    with pytest.raises(Conflict, match="同一请求"):
        kernel.outreach.propose(request.model_copy(update={"rationale": "另一个理由"}))
    assert kernel.outreach.propose(proposal(kernel, conversation, second))["id"] == item["id"]
    assert len(kernel.outreach.list()) == 1


async def test_send_time_rate_limit_serializes_two_already_generated_drafts(kernel, clock):
    conversation = target(kernel)
    first = kernel.outreach.propose(proposal(kernel, conversation, source(kernel)))
    second = kernel.outreach.propose(
        proposal(kernel, conversation, source(kernel, "明天可以观察月亮"))
    )
    provider = ScriptedProvider(decision(), decision(text="明天可以看看月亮。"))
    configure(kernel, provider)
    await kernel.agent.run(first["activity_id"])
    await kernel.agent.run(second["activity_id"])
    kernel.chat.deliver()
    assert sum(d["status"] == "sent" for d in kernel.outbox.list()) == 1
    assert sum(d["status"] == "pending" for d in kernel.outbox.list()) == 1
    assert len(provider.requests) == 2
    clock.advance(seconds=86401)
    kernel.outreach.tick()
    kernel.chat.deliver()
    assert sum(d["status"] == "sent" for d in kernel.outbox.list()) == 1


async def test_same_content_is_not_broadcast_to_multiple_allowed_targets(kernel, clock):
    memory = source(kernel)
    a, b = target(kernel), target(kernel)
    first = kernel.outreach.propose(proposal(kernel, a, memory))
    second = kernel.outreach.propose(proposal(kernel, b, memory))
    configure(kernel, ScriptedProvider(decision(), decision()))
    await kernel.agent.run(first["activity_id"])
    await kernel.agent.run(second["activity_id"])
    kernel.chat.deliver()
    assert sum(d["status"] == "sent" for d in kernel.outbox.list()) == 1


async def test_new_message_retracts_old_draft_and_reevaluates_with_same_root(kernel, clock):
    from test_scheduler import choice

    conversation = target(kernel)
    item = kernel.outreach.propose(proposal(kernel, conversation, source(kernel)))
    provider = ScriptedProvider(
        decision(text="旧草稿"), choice(), decision("skip", reason="对方刚刚说不用分享")
    )
    configure(kernel, provider)
    await kernel.agent.run(item["activity_id"])
    kernel.chat.send(conversation, ChatMessage(text="现在先不用分享了", request_id="new-message"))
    kernel.chat.deliver()
    assert kernel.outbox.list()[0]["status"] == "pending"
    kernel.outreach.tick()
    updated = kernel.outreach.get(item["id"])
    assert updated["reviews"] == 2 and updated["root_id"] == item["root_id"]
    assert kernel.outbox.list()[0]["status"] == "cancelled"
    await kernel.scheduler.step()
    clock.advance(seconds=3)
    await kernel.scheduler.step()
    assert kernel.outreach.get(item["id"])["status"] == "skipped"
    assert not [d for d in kernel.outbox.list() if d["status"] == "sent"]


async def test_disabling_recipient_cancels_pending_draft_and_cannot_reactivate_it(kernel):
    conversation = target(kernel)
    item = kernel.outreach.propose(proposal(kernel, conversation, source(kernel)))
    configure(kernel, ScriptedProvider(decision()))
    await kernel.agent.run(item["activity_id"])
    policy = kernel.outreach.targets()[0]
    kernel.outreach.edit_target(
        conversation,
        ContactPolicy(**(policy["policy"] | {"expected_revision": 1, "enabled": False})),
    )
    kernel.chat.deliver()
    assert kernel.outreach.get(item["id"])["status"] == "cancelled"
    assert kernel.outbox.list()[0]["status"] == "cancelled"


async def test_unknown_delivery_reserves_capacity_and_is_not_retried(kernel):
    conversation = target(kernel)
    item = kernel.outreach.propose(proposal(kernel, conversation, source(kernel)))
    configure(kernel, ScriptedProvider(decision()))
    await kernel.agent.run(item["activity_id"])
    delivery = kernel.outreach.get(item["id"])["delivery"]
    kernel.outbox.claim(delivery["id"])
    kernel.outbox.settle(delivery["id"], "unknown", error="测试远端结果未知")
    another = kernel.outreach.propose(
        proposal(kernel, conversation, source(kernel, "另一个新事实"))
    )
    assert kernel.outreach.get(another["id"])["ready_at"] is None
    kernel.outreach.tick()
    assert kernel.outbox.get(delivery["id"])["status"] == "unknown"
    with pytest.raises((AdmissionDenied, Conflict)):
        kernel.outreach.retry(
            item["id"],
            OutreachControl(
                expected_revision=kernel.outreach.get(item["id"])["revision"],
                reason="不能绕过未知投递",
            ),
        )


async def test_forgetting_selected_fact_prevents_delivery_and_redacts_candidate(kernel):
    conversation = target(kernel)
    memory = source(kernel)
    item = kernel.outreach.propose(proposal(kernel, conversation, memory))
    configure(kernel, ScriptedProvider(decision()))
    await kernel.agent.run(item["activity_id"])
    kernel.memory.forget(memory["id"], memory["revision"])
    kernel.outreach.tick()
    kernel.chat.deliver()
    saved = kernel.outreach.get(item["id"])
    assert saved["status"] == "invalidated" and not saved["rationale"]
    assert not [d for d in kernel.outbox.list() if d["status"] == "sent"]


async def test_review_cannot_invoke_other_tools_or_send_unstructured_text(kernel):
    conversation = target(kernel)
    item = kernel.outreach.propose(proposal(kernel, conversation, source(kernel)))
    malicious = ModelReply(
        tool_calls=[
            ToolCall(id="write", name="notebook__write", arguments={"key": "x", "text": "不应执行"})
        ],
        usage=Usage(input_tokens=10, output_tokens=5),
    )
    provider = ScriptedProvider(
        malicious,
        ModelReply(text="不能绕过明确决定发送", usage=Usage(input_tokens=10, output_tokens=5)),
    )
    configure(kernel, provider)
    result = await kernel.agent.run(item["activity_id"])
    assert result["status"] == "paused"
    assert not kernel.db.rows("SELECT * FROM plugin_values") and not kernel.outbox.list()


async def test_v17_upgrade_keeps_existing_chat_and_does_not_enable_contacts(tmp_path, clock):
    path = tmp_path / "v17"
    first = Kernel(path, clock)
    conversation = first.chat.create("原会话")
    first.close()
    with sqlite3.connect(path / "mkbot.sqlite3") as tx:
        restore_v17_outreach_schema(tx)
        tx.execute("PRAGMA user_version=17")
    second = Kernel(path, clock)
    try:
        assert second.chat.get(conversation["id"])["title"] == "原会话"
        assert second.outreach.targets() == [] and not second.outreach.settings().enabled
        assert second.db.rows("PRAGMA user_version")[0]["user_version"] == SCHEMA_VERSION
    finally:
        second.close()


async def test_policy_change_during_model_discards_old_decision_and_uses_same_review(kernel):
    conversation = target(kernel)
    item = kernel.outreach.propose(proposal(kernel, conversation, source(kernel)))

    async def changed():
        policy = kernel.outreach.targets()[0]
        kernel.outreach.edit_target(
            conversation,
            ContactPolicy(
                **(
                    policy["policy"]
                    | {"expected_revision": policy["revision"], "topics": "暂时只聊读书，不聊观测"}
                )
            ),
        )
        return decision(text="过时的观测邀请")

    provider = ScriptedProvider(changed, decision("skip", reason="新的话题偏好不适合此内容"))
    configure(kernel, provider)
    result = await kernel.agent.run(item["activity_id"])
    assert result["status"] == "completed"
    assert kernel.outreach.get(item["id"])["status"] == "skipped"
    assert not kernel.outbox.list() and len(provider.requests) == 2
    assert (
        kernel.activities.get(item["activity_id"])["checkpoint"]["agent"]["context_refreshes"] == 1
    )


async def test_inflight_contact_yields_to_new_message_and_resumes_without_new_root(kernel, clock):
    from test_scheduler import choice

    conversation = target(kernel)
    item = kernel.outreach.propose(proposal(kernel, conversation, source(kernel)))

    async def new_message():
        kernel.chat.send(conversation, ChatMessage(text="暂时不要推荐观测", request_id="interrupt"))
        return decision(text="旧邀请")

    provider = ScriptedProvider(new_message, choice(), decision("skip", reason="新来信明确不需要"))
    configure(kernel, provider)
    first = await kernel.scheduler.step()
    assert first["result"]["status"] == "paused", first
    clock.advance(seconds=3)
    await kernel.scheduler.step()
    clock.advance(seconds=3)
    await kernel.scheduler.step()
    saved = kernel.outreach.get(item["id"])
    assert saved["status"] == "skipped" and saved["activity_id"] == item["activity_id"]
    assert saved["root_id"] == item["root_id"] and saved["reviews"] == 1
    assert len(provider.requests) == 3 and not kernel.outbox.list()


async def test_forgetting_fact_before_review_immediately_cleans_candidate(kernel):
    conversation = target(kernel)
    memory = source(kernel)
    item = kernel.outreach.propose(
        proposal(kernel, conversation, memory, rationale="待删除的资料说明")
    )
    kernel.memory.forget(memory["id"], memory["revision"])
    saved = kernel.outreach.get(item["id"])
    assert saved["status"] == "invalidated" and saved["rationale"] == ""


async def test_defer_is_bounded_and_restarts_keep_original_root(tmp_path, clock):
    path = tmp_path / "deferred"
    first = Kernel(path, clock)
    try:
        conversation = target(first)
        item = first.outreach.propose(proposal(first, conversation, source(first)))
        configure(
            first,
            ScriptedProvider(
                decision("defer", revisit_at=(clock.now() + timedelta(minutes=10)).isoformat())
            ),
        )
        await first.scheduler.step()
        saved = first.outreach.get(item["id"])
        assert saved["reviews"] == 2 and saved["root_id"] == item["root_id"]
    finally:
        first.close()
    second = Kernel(path, clock)
    try:
        configure(
            second,
            ScriptedProvider(
                decision("defer", revisit_at=(clock.now() + timedelta(minutes=30)).isoformat())
            ),
        )
        clock.advance(seconds=601)
        await second.scheduler.step()
        saved = second.outreach.get(item["id"])
        assert saved["status"] == "held" and saved["reviews"] == 2
        assert saved["root_id"] == item["root_id"]
        assert second.activities.get(item["root_id"])["steps"] == 6
        with pytest.raises(AdmissionDenied, match="上限"):
            second.outreach.retry(
                item["id"],
                OutreachControl(expected_revision=saved["revision"], reason="不能重置预算"),
            )
    finally:
        second.close()


async def test_failed_delivery_retry_reuses_original_result_and_rechecks_limits(kernel):
    conversation = target(kernel)
    item = kernel.outreach.propose(proposal(kernel, conversation, source(kernel)))
    provider = ScriptedProvider(decision())
    configure(kernel, provider)
    await kernel.agent.run(item["activity_id"])
    delivery = kernel.outreach.get(item["id"])["delivery"]
    kernel.outbox.claim(delivery["id"])
    kernel.outbox.settle(delivery["id"], "failed", error="测试适配器确认未发送")
    kernel.outreach.tick()
    current = kernel.outreach.get(item["id"])
    kernel.outreach.retry(
        item["id"],
        OutreachControl(expected_revision=current["revision"], reason="服务恢复，重试原投递"),
    )
    kernel.chat.deliver()
    saved = kernel.outreach.get(item["id"])
    assert saved["status"] == "sent" and saved["delivery_id"] == delivery["id"]
    assert len(provider.requests) == 1 and len(kernel.outbox.list()) == 1


def test_api_requires_auth_validates_policy_and_only_lists_eligible_sources(tmp_path, clock):
    from fastapi.testclient import TestClient

    from mkbot.api.app import create_app

    with TestClient(
        create_app(tmp_path / "api", "outreach-test-token-only", clock=clock)
    ) as client:
        assert client.get("/api/outreach").status_code == 401
        client.headers["Authorization"] = "Bearer outreach-test-token-only"
        k = client.app.state.kernel
        k.lifecycle.pause(True)
        conversation = k.chat.create("测试许可")["id"]
        public = source(k)
        source(k, "别的会话的私密资料", ["private:other"])
        policy = ContactPolicy(expected_revision=0, enabled=True, label="小林").model_dump()
        saved = client.put(f"/api/outreach/targets/{conversation}", json=policy)
        assert saved.status_code == 200 and saved.json()["revision"] == 1
        assert client.put(f"/api/outreach/targets/{conversation}", json=policy).status_code == 409
        listed = client.get(
            "/api/outreach/sources", params={"conversation_id": conversation}
        ).json()
        assert [m["id"] for m in listed] == [public["id"]]
        request = proposal(k, conversation, public)
        response = client.post("/api/outreach", json=request.model_dump(mode="json"))
        assert response.status_code == 201 and response.json()["status"] == "waiting"
        assert (
            client.post("/api/outreach", json=request.model_dump(mode="json")).json()["id"]
            == response.json()["id"]
        )
