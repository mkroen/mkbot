import json

import pytest
from test_consolidation import setup
from test_model_gateway import ScriptedProvider
from test_self_context import activity, memory

from mkbot.domain.errors import Conflict
from mkbot.domain.models import InboundEvent, ReviewDecision, StrictModel
from mkbot.memory.contracts import MemoryProposal
from mkbot.models.contracts import Message, ModelReply, ToolCall
from mkbot.plugins.contracts import Manifest, Plugin, Tool, ToolResult
from mkbot.runtime.planning import ManualPlan


def group_context(kernel):
    event = kernel.inbox.receive(
        InboundEvent(
            source="test",
            external_id="public",
            sender_id="alice",
            conversation_id="group:public",
            conversation_kind="group",
            text="公开的天文话题",
            occurred_at=kernel.clock.now(),
        )
    )
    key = kernel.scheduler._claim_batch("group:public")
    kernel.activities.claim(key)
    return kernel.activities.get(key), "event:" + event["id"]


def derive(kernel, target, source, text="从本轮资料形成的记录"):
    return kernel.memory.propose(
        MemoryProposal(
            kind="fact",
            subjects=["self"],
            content=text,
            tier="long",
            source_refs=[source],
        ),
        activity_id=target["id"],
    )


def test_an_operator_goal_cannot_be_published_by_citing_only_public_memory(kernel):
    public = memory(kernel, "公开的天文资料", kind="fact", scope=["*"])
    target = activity(kernel, goal="处理内部目标中的私人信息", paused=False)
    kernel.context.build(target)
    derived = derive(kernel, target, "memory:" + public["id"])
    assert derived["use_scope"] == derived["disclosure_scope"] == ["@self"]


@pytest.mark.parametrize("source_type", ["work", "plan"])
def test_scoped_work_and_plan_text_constrain_new_memories_without_becoming_evidence(
    kernel, source_type
):
    if source_type == "work":
        source = activity(kernel, audience="group:public", goal="仅此会话可见的活动目标")
    else:
        source = kernel.plans.create(
            ManualPlan(
                goal="仅此会话可见的计划",
                next_step="处理内部资料",
                conversation_id="group:public",
            )
        )
    target, public = group_context(kernel)
    kernel.context.build(target)
    derived = derive(kernel, target, public)
    assert derived["use_scope"] == derived["disclosure_scope"] == ["group:public"]
    assert "activity:" + source["id"] in derived["source_refs"]
    assert "activity:" + target["id"] not in derived["source_refs"]
    shown = kernel.memory.context_item(derived)
    assert all(not ref.startswith("activity:") for ref in shown["source_refs"])


def test_framework_chat_template_does_not_narrow_public_group_evidence(kernel):
    target, public = group_context(kernel)
    kernel.context.build(target)
    derived = derive(kernel, target, public)
    assert derived["use_scope"] == derived["disclosure_scope"] == ["*"]


def test_scope_only_source_cannot_ground_a_fact_even_if_public_memory_is_in_context(kernel):
    memory(kernel, "公开资料", kind="fact", scope=["*"])
    target = activity(kernel, paused=False)
    kernel.context.build(target)
    with pytest.raises(Conflict, match="独立"):
        derive(kernel, target, "activity:" + target["id"], "把计划当作完成事实")


def test_scope_provenance_does_not_advance_event_time_or_inflate_independent_evidence(
    kernel, clock
):
    event = kernel.inbox.receive(
        InboundEvent(
            source="test",
            external_id="past",
            sender_id="alice",
            conversation_id="group:public",
            conversation_kind="group",
            text="我喜欢天文",
            occurred_at=clock.now(),
        )
    )
    original = kernel.memory.propose(
        MemoryProposal(
            kind="preference",
            subjects=["test/alice"],
            content="喜欢天文",
            tier="long",
            source_refs=["event:" + event["id"]],
        ),
        operator=True,
    )
    clock.advance(seconds=86400)
    target = activity(kernel, paused=False)
    kernel.context.build(target)
    derived = kernel.memory.propose(
        MemoryProposal(
            kind="preference",
            subjects=["test/alice"],
            content="对天文感兴趣",
            tier="long",
            source_refs=["memory:" + original["id"]],
        ),
        activity_id=target["id"],
    )
    assert derived["confidence"] == "self_report"
    assert derived["occurred_at"] == original["occurred_at"]
    profile = kernel.memory.profile("test/alice", "@self")
    assert len(profile["items"]) == 2 and profile["independent_sources"] == 1
    recalled = kernel.memory.search(audience="@self")
    assert {row["id"] for row in recalled} == {original["id"], derived["id"]}
    # 不同表述可以共同召回，范围来源仍不计为独立事实；两条记录只有一个根证据。
    assert {ref for row in recalled for ref in kernel.memory.context_item(row)["source_refs"]} == {
        "event:" + event["id"]
    }


def test_forgetting_scope_provenance_prevents_reintroduction_after_progress_changes(kernel):
    public = memory(kernel, "公开资料", scope=["*"], kind="fact")
    work = activity(kernel, goal="内部工作中的私人内容")
    target = activity(kernel, kind="idle", paused=False)
    kernel.context.build(target)
    derived = derive(kernel, target, "memory:" + public["id"])
    source = "activity:" + work["id"]
    assert not kernel.consolidation.source(source)["independent"]
    kernel.memory.forget(derived["id"], derived["revision"])
    current = kernel.activities.get(work["id"])
    kernel.activities.checkpoint(work["id"], current["version"], {"progress": "重新读取"})
    assert kernel.consolidation.source(source)["redacted"]
    next_turn = activity(kernel, kind="idle", paused=False)
    context = kernel.self_context.for_activity(next_turn)
    assert work["id"] not in [item["id"] for item in context["activities"]]


async def test_successful_observations_are_bound_to_the_prompt_even_when_model_cites_public_input(
    kernel,
):
    class Arguments(StrictModel):
        pass

    async def read(context, arguments):
        return ToolResult(data={"observation": "仅当前会话可用的工具观察"})

    kernel.plugins.register(
        Plugin(
            Manifest(id="reading", name="观察测试", version="1", description="本地资料"),
            (Tool("read", "读取资料", Arguments, read, evidence_kind="observation"),),
        )
    )
    target, public = group_context(kernel)
    provider = ScriptedProvider(
        ModelReply(tool_calls=[ToolCall(id="read", name="reading__read", arguments={})]),
        ModelReply(
            tool_calls=[
                ToolCall(
                    id="save",
                    name="memory__remember",
                    arguments={
                        "kind": "experience",
                        "subjects": ["self"],
                        "content": "本轮读到的观察",
                        "tier": "long",
                        "source_refs": [public],
                    },
                )
            ]
        ),
        ModelReply(text="完成"),
    )
    setup(kernel, provider, enabled=False)
    assert (await kernel.agent.run(target["id"]))["status"] == "completed"
    observation = json.loads(provider.requests[1].messages[-1].content)
    assert observation["source_ref"].startswith("tool:")
    assert observation["evidence_kind"] == "observation"
    saved = kernel.memory.list()[0]
    assert saved["use_scope"] == saved["disclosure_scope"] == ["group:public"]
    assert observation["source_ref"] in saved["source_refs"]


def test_allowed_internal_understanding_can_be_kept_without_granting_external_disclosure(kernel):
    original = memory(
        kernel,
        "仅可对 Alice 表达的自身资料",
        kind="fact",
        scope=["*"],
        disclosure_scope=["private:alice"],
    )
    target = activity(kernel, paused=False)
    kernel.context.build(target)
    derived = derive(kernel, target, "memory:" + original["id"])
    assert derived["use_scope"] == derived["disclosure_scope"] == ["@self"]


async def test_legacy_checkpoint_gets_scope_protection_without_changing_or_repeating_cached_request(
    kernel,
):
    target, public = group_context(kernel)
    messages = kernel.context.build(target)
    messages.insert(3, Message(role="user", content="旧版本缓存中的内部资料"))
    provider = ScriptedProvider(
        ModelReply(
            tool_calls=[
                ToolCall(
                    id="save",
                    name="memory__remember",
                    arguments={
                        "kind": "fact",
                        "subjects": ["self"],
                        "content": "从旧上下文提炼的资料",
                        "source_refs": [public],
                        "tier": "long",
                    },
                )
            ]
        ),
        ModelReply(text="结束"),
    )
    setup(kernel, provider, enabled=False)
    current = kernel.activities.get(target["id"])
    kernel.activities.checkpoint(
        target["id"],
        current["version"],
        {
            "agent": {
                "messages": [item.model_dump(mode="json") for item in messages],
                "decision": 0,
                "pending": None,
                "tool_index": 0,
                "result": None,
            }
        },
    )
    await kernel.models.call(
        target["id"],
        f"{target['id']}:decision:0",
        "planner",
        messages,
        tools=kernel.plugins.definitions(),
    )
    assert (await kernel.agent.run(target["id"]))["status"] == "completed"
    assert len(provider.requests) == 2
    assert kernel.memory.list()[0]["use_scope"] == ["group:public"]
    assert kernel.activities.get(target["id"])["checkpoint"]["agent"]["scope_provenance"] == 1


def test_review_reason_is_available_to_management_but_not_mixed_into_public_event_evidence(kernel):
    event = kernel.inbox.receive(
        InboundEvent(
            source="test",
            external_id="review",
            sender_id="alice",
            conversation_id="group:public",
            conversation_kind="group",
            text="公开留言",
            occurred_at=kernel.clock.now(),
        )
    )
    kernel.inbox.resolve(
        ReviewDecision(
            event_ids=[event["id"]], decision="no_reply", reason="管理员的内部说明不属于公开留言"
        )
    )
    reference = "event:" + event["id"]
    assert "内部说明" in kernel.consolidation.source(reference)["review_reason"]
    job = kernel.consolidation.request("group:public")
    kernel.activities.claim(job["activity_id"])
    messages = kernel.consolidation.context(kernel.activities.get(job["activity_id"]))
    assert all("内部说明" not in item.content for item in messages)
    raw = json.loads(messages[-1].content)["sources"][0]
    assert raw["review_decision"] == "no_reply" and not raw["reply_delivered"]


def test_manual_sent_history_has_scope_without_becoming_independent_fact_evidence(kernel):
    sent = kernel.outbox.enqueue("manual", "group:public", {"text": "本会话中的人工回复"})
    kernel.outbox.claim(sent["id"])
    kernel.outbox.settle(sent["id"], "sent", receipt={"id": "manual-receipt"})
    target, public = group_context(kernel)
    kernel.context.build(target)
    derived = derive(kernel, target, public)
    assert derived["use_scope"] == ["group:public"]
    reference = "delivery:" + sent["id"]
    assert reference in derived["source_refs"]
    assert not kernel.consolidation.source(reference)["independent"]
