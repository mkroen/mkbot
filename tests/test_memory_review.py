import json
import sqlite3
from datetime import datetime, timedelta
from uuid import uuid4

import pytest
from conftest import restore_v13_plan_schema
from test_consolidation import result, reviewed, setup
from test_memory import activity
from test_model_gateway import ScriptedProvider, answer, configured
from test_scheduler import setting

from mkbot.domain.errors import Conflict, StaleActivityContext
from mkbot.domain.models import InboundEvent
from mkbot.memory.contracts import MemoryEdit, MemoryProposal
from mkbot.memory.review import ReviewReopen, ReviewRequest, ReviewResolution
from mkbot.models.contracts import ModelReply, ToolCall, Usage
from mkbot.runtime.kernel import Kernel
from mkbot.storage.database import SCHEMA_VERSION


def known(kernel, text="喜欢热闹", *, public=False, **kwargs):
    event = kernel.inbox.receive(
        InboundEvent(
            source="test",
            external_id=str(uuid4()),
            conversation_id="group:public" if public else "private:alice",
            conversation_kind="group" if public else "private",
            sender_id="alice",
            text=text,
            occurred_at=kernel.clock.now(),
        )
    )
    return kernel.memory.propose(
        MemoryProposal(
            kind=kwargs.pop("kind", "preference"),
            subjects=["test/alice"],
            content=text,
            tier="long",
            source_refs=["event:" + event["id"]],
            **kwargs,
        ),
        operator=True,
    )


async def compare(kernel, existing, *, text="现在更喜欢安静", relation="update", **options):
    source = reviewed(kernel, text)
    response = result(
        source,
        content=text,
        kind=existing["kind"],
        comparison={
            "memory_id": existing["id"],
            "revision": existing["revision"],
            "relation": relation,
            "reason": "当前陈述与已有记录需要比较",
        },
        **options,
    )
    if "primary" in kernel.models.providers:
        provider = kernel.models.providers["primary"]
        provider.steps.insert(0, response)
        setting(kernel, "consolidation", enabled=True, minimum_sources=1, quiet_seconds=0)
    else:
        provider = ScriptedProvider(response)
        setup(kernel, provider)
    outcome = await kernel.scheduler.step()
    assert outcome["result"]["status"] == "completed", outcome
    return kernel.memory_review.list("all")["items"][0], source, provider


def resolution(item, decision, **kwargs):
    return ReviewResolution(
        expected_revision=item["revision"],
        candidate_revision=item["candidate"]["revision"],
        existing_revision=item["existing"]["revision"],
        decision=decision,
        reason="管理员已核对原始陈述",
        **kwargs,
    )


async def test_conflict_is_held_without_claiming_old_comparison_is_new_evidence(kernel, clock):
    old = known(kernel)
    clock.advance(seconds=3600)
    review, source, provider = await compare(kernel, old)
    candidate = review["candidate"]
    assert review["status"] == "pending" and candidate["status"] == "pending"
    assert candidate["occurred_at"] > old["occurred_at"]
    assert candidate["confidence"] == "self_report"
    assert kernel.memory.context_item(candidate)["source_refs"] == [source]
    assert kernel.memory.search(audience="private:alice") == []
    supplied = json.loads(provider.requests[0].messages[-1].content)["existing_memories"]
    assert supplied[0]["id"] == old["id"] and "source_refs" not in supplied[0]
    assert len(provider.requests) == 1


async def test_replacing_keeps_new_fact_alive_and_later_forgetting_old_clears_dependency(
    kernel, clock
):
    old = known(kernel)
    clock.advance(seconds=3600)
    review, source, _ = await compare(kernel, old)
    updated = kernel.memory_review.resolve(review["id"], resolution(review, "replace"))
    new = updated["candidate"]
    assert new["status"] == "active" and new["confidence"] == "self_report"
    assert updated["existing"]["status"] == "superseded" and not updated["stale"]
    profile = kernel.memory.profile("test/alice", "private:alice")
    assert len(profile["items"]) == profile["independent_sources"] == 1
    assert profile["items"][0]["source_refs"] == [source]
    assert kernel.memory.search(audience="private:alice")[0]["id"] == new["id"]
    kernel.memory.forget(old["id"], updated["existing"]["revision"])
    cleared = kernel.memory_review.detail(review["id"])
    assert cleared["candidate"]["status"] == "forgotten"
    assert cleared["reason"] == cleared["resolution_reason"] == ""


async def test_equivalent_same_scope_is_deduplicated_without_rewriting_old_record(kernel):
    old = known(kernel, "喜欢天文")
    review, _, _ = await compare(kernel, old, text="对天文学感兴趣", relation="equivalent")
    assert review["status"] == "deduplicated"
    assert review["candidate"]["status"] == "superseded"
    assert kernel.memory.get(old["id"]) == old
    assert len(kernel.memory.search(audience="private:alice")) == 1
    assert kernel.memory.profile("test/alice", "private:alice")["independent_sources"] == 1


async def test_operator_can_reopen_an_automatic_equivalence_without_losing_sources(kernel):
    old = known(kernel, "喜欢天文")
    item, source, _ = await compare(kernel, old, text="对天文学感兴趣", relation="equivalent")
    reopened = kernel.memory_review.reopen(
        item["id"],
        ReviewReopen(
            expected_revision=item["revision"],
            candidate_revision=item["candidate"]["revision"],
            existing_revision=item["existing"]["revision"],
        ),
    )
    assert reopened["status"] == "pending" and reopened["relation"] == "conflict"
    assert kernel.memory.context_item(reopened["candidate"])["source_refs"] == [source]
    assert kernel.memory.search(audience="private:alice") == []
    resolved = kernel.memory_review.resolve(item["id"], resolution(reopened, "replace"))
    assert resolved["result"]["content"] == "对天文学感兴趣"


async def test_private_comparison_does_not_hide_public_fact_from_other_audiences(kernel):
    old = known(kernel, public=True)
    review, _, _ = await compare(kernel, old, relation="conflict")
    assert review["candidate"]["use_scope"] == ["private:alice"]
    assert kernel.memory.search(audience="private:alice") == []
    assert kernel.memory.search(audience="group:other")[0]["id"] == old["id"]
    assert kernel.memory.profile("test/alice", "group:other")["items"][0]["id"] == old["id"]


async def test_equivalence_with_different_scopes_requires_review(kernel):
    old = known(kernel, "喜欢天文", public=True)
    review, _, _ = await compare(kernel, old, text="对天文学感兴趣", relation="equivalent")
    assert review["status"] == "pending"
    assert kernel.memory.search(audience="private:alice")[0]["id"] == old["id"]


async def test_automatic_deduplication_can_be_disabled(kernel):
    old = known(kernel, "喜欢天文")
    setting(kernel, "consolidation", auto_deduplicate=False)
    review, _, _ = await compare(kernel, old, text="对天文学感兴趣", relation="equivalent")
    assert review["status"] == "pending"


async def test_equivalent_experiences_at_different_times_are_not_automatically_collapsed(
    kernel, clock
):
    old = known(kernel, "参加了一次观星", kind="experience")
    clock.advance(seconds=86400)
    review, _, _ = await compare(kernel, old, text="参加了观星活动", relation="equivalent")
    assert review["status"] == "pending"


async def test_unresolved_conflict_withholds_content_derivatives_too(kernel):
    old = known(kernel)
    derived = kernel.memory.propose(
        MemoryProposal(
            kind="inference",
            subjects=["test/alice"],
            content="可能偏好热闹的活动",
            source_refs=["memory:" + old["id"]],
        ),
        operator=True,
    )
    await compare(kernel, old)
    assert kernel.memory.get(derived["id"])["status"] == "active"
    assert kernel.memory.search(audience="private:alice") == []


async def test_merge_keeps_the_earliest_expiry(kernel, clock):
    expiry = clock.now() + timedelta(hours=2)
    old = known(kernel, "上午有空", kind="current_state", valid_until=expiry)
    review, _, _ = await compare(
        kernel,
        old,
        text="上午只有一小段空闲",
        valid_until=(clock.now() + timedelta(hours=3)).isoformat(),
    )
    merged = kernel.memory_review.resolve(
        review["id"], resolution(review, "merge", merged_content="上午仅短暂有空")
    )["result"]
    assert datetime.fromisoformat(merged["valid_until"]) == expiry


async def test_new_fact_does_not_inherit_temporary_comparison_expiry_or_confidence(kernel, clock):
    old = known(
        kernel, "这小时很忙", kind="current_state", valid_until=clock.now() + timedelta(hours=1)
    )
    kernel.memory.revise(
        old["id"], MemoryEdit(expected_revision=1, content="管理员校准：这小时很忙")
    )
    source = reviewed(kernel, "我喜欢天文")
    provider = ScriptedProvider(result(source))
    setup(kernel, provider)
    assert (await kernel.scheduler.step())["result"]["status"] == "completed"
    new = next(row for row in kernel.memory.list() if row["kind"] == "preference")
    assert new["valid_until"] is None and new["confidence"] == "self_report"
    clock.advance(seconds=7200)
    assert kernel.memory.search(audience="private:alice", query="天文")[0]["id"] == new["id"]


async def test_pending_conflict_requests_refresh_without_erasing_history(kernel):
    old = known(kernel)
    current = activity(kernel)
    kernel.memory.select_refs(current, [{"id": old["id"], "revision": old["revision"]}])
    snapshot = kernel.activities.get(current)["checkpoint"]
    await compare(kernel, old)
    with pytest.raises(StaleActivityContext):
        kernel.assert_context(current)
    assert kernel.activities.get(current)["checkpoint"] == snapshot
    assert (
        kernel.db.rows("SELECT * FROM context_invalidations WHERE activity_id=?", (current,)) == []
    )


async def test_keep_existing_releases_hold_without_deleting_raw_source(kernel):
    old = known(kernel)
    review, source, _ = await compare(kernel, old)
    resolved = kernel.memory_review.resolve(review["id"], resolution(review, "keep_existing"))
    assert resolved["candidate"]["status"] == "superseded"
    assert kernel.memory.search(audience="private:alice")[0]["id"] == old["id"]
    assert not kernel.consolidation.source(source).get("redacted")


async def test_merge_is_operator_verified_and_does_not_widen_scope(kernel):
    old = known(kernel, public=True)
    review, _, _ = await compare(kernel, old)
    merged = kernel.memory_review.resolve(
        review["id"], resolution(review, "merge", merged_content="过去喜欢热闹，现在更喜欢安静")
    )["result"]
    assert merged["status"] == "active" and merged["confidence"] == "operator"
    assert merged["use_scope"] == merged["disclosure_scope"] == ["private:alice"]
    assert len(kernel.memory.profile("test/alice", "private:alice")["items"]) == 1
    assert kernel.memory.search(audience="group:other") == []


async def test_stale_operator_page_is_rejected_without_half_changes(kernel):
    old = known(kernel)
    review, _, _ = await compare(kernel, old)
    request = resolution(review, "replace")
    kernel.memory.revise(old["id"], MemoryEdit(expected_revision=1, content="人工修正后的旧偏好"))
    with pytest.raises(Conflict):
        kernel.memory_review.resolve(review["id"], request)
    current = kernel.memory_review.detail(review["id"])
    assert current["status"] == "pending" and current["stale"]
    closed = kernel.memory_review.resolve(review["id"], resolution(current, "keep_existing"))
    assert closed["status"] == "keep_existing"


def test_manual_comparison_preserves_scope(kernel):
    old, new = known(kernel), known(kernel, "更喜欢安静")
    review = kernel.memory_review.create(
        ReviewRequest(
            candidate_id=new["id"],
            candidate_revision=1,
            existing_id=old["id"],
            existing_revision=1,
            reason="手动核对两条记录",
        )
    )
    assert review["candidate"]["status"] == "pending"
    assert kernel.memory.search(audience="private:alice") == []
    assert (
        kernel.memory_review.resolve(review["id"], resolution(review, "replace"))["result"]["id"]
        == new["id"]
    )


async def test_unprovided_comparison_id_is_rejected_atomically(kernel):
    old = known(kernel)
    source = reviewed(kernel, "新偏好")
    setup(
        kernel,
        ScriptedProvider(
            result(
                source,
                content="新偏好",
                comparison={
                    "memory_id": old["id"],
                    "revision": 1,
                    "relation": "update",
                    "reason": "没有提供的比较",
                },
            )
        ),
        compare_existing=False,
    )
    outcome = await kernel.scheduler.step()
    assert outcome["result"]["status"] == "paused"
    assert kernel.memory.list() == [old]
    assert kernel.memory_review.list()["pending_count"] == 0


async def test_comparison_excludes_other_private_and_specialized_memories(kernel):
    from mkbot.character.affect import AffectAdjustment

    kernel.affect.adjust(
        AffectAdjustment(
            expected_revision=1,
            valence=10,
            tension=10,
            curiosity=50,
            reason="仅感受模块使用的依据",
            scope=["*"],
        )
    )
    private = kernel.memory.operator_source("其他私聊记录", scope=["private:bob"])
    kernel.memory.propose(
        MemoryProposal(
            kind="preference",
            subjects=["test/alice"],
            content="另一私聊的偏好",
            source_refs=[private],
        ),
        operator=True,
    )
    source = reviewed(kernel)
    provider = ScriptedProvider(result(source))
    setup(kernel, provider)
    await kernel.scheduler.step()
    assert json.loads(provider.requests[0].messages[-1].content)["existing_memories"] == []


def test_v12_upgrade_preserves_memories_and_initializes_reviews(tmp_path, clock):
    directory = tmp_path / "review-upgrade"
    first = Kernel(directory, clock)
    old = known(first)
    first.close()
    with sqlite3.connect(directory / "mkbot.sqlite3") as db:
        restore_v13_plan_schema(db)
        db.execute("DROP TABLE memory_reviews")
        db.execute("DROP TABLE memory_comparisons")
        db.execute("DROP INDEX memory_derivations_child")
        db.execute("ALTER TABLE memory_derivations DROP COLUMN kind")
        db.execute("PRAGMA user_version=12")
    second = Kernel(directory, clock)
    try:
        assert second.db.rows("PRAGMA user_version")[0]["user_version"] == SCHEMA_VERSION
        upgraded = second.memory.get(old["id"])
        assert upgraded | {"source_roles": old["source_roles"]} == old
        assert set(upgraded["source_roles"].values()) == {"legacy"}
        assert second.memory_review.list()["pending_count"] == 0
    finally:
        second.close()


async def test_paused_reply_refreshes_around_held_memory_and_preserves_root_budget(kernel):
    old = known(kernel)
    provider = ScriptedProvider(answer("旧结论"), answer("这条资料正在核对，我暂不作确定判断"))
    setup_activity = configured(kernel, provider)
    kernel.activities.transition(setup_activity, "completed")
    current = activity(kernel)
    kernel.memory.select_refs(current, [{"id": old["id"], "revision": old["revision"]}])
    paused = await kernel.agent.run(
        current, yield_check=lambda: "foreground" if provider.requests else None
    )
    assert paused["status"] == "paused" and kernel.outbox.list() == []
    await compare(kernel, old)
    completed = await kernel.agent.run(current)
    assert completed["status"] == "completed", completed
    assert completed["result"]["text"].startswith("这条资料正在核对")
    runtime = next(
        json.loads(item.content.split("\n", 1)[1])
        for item in provider.requests[-1].messages
        if item.content.startswith("运行状态资料：")
    )
    assert runtime["memory_under_review"]
    assert (
        kernel.db.rows("SELECT context_refreshes FROM run_guards WHERE root_id=?", (current,))[0][
            "context_refreshes"
        ]
        == 1
    )
    assert len(provider.requests) == 3


async def test_memory_tool_update_creates_review_and_continues_without_repeating_write(kernel):
    old = known(kernel)
    source = reviewed(kernel, "现在更喜欢安静")
    provider = ScriptedProvider(
        ModelReply(
            tool_calls=[
                ToolCall(
                    id="update",
                    name="memory__remember",
                    arguments={
                        "kind": "preference",
                        "subjects": ["test/alice"],
                        "content": "现在更喜欢安静",
                        "tier": "long",
                        "source_refs": [source],
                        "supersedes": old["id"],
                        "expected_revision": old["revision"],
                    },
                )
            ],
            usage=Usage(input_tokens=10, output_tokens=5),
        ),
        answer("这条变化已作为候选等待核对。"),
    )
    unused = configured(kernel, provider)
    kernel.activities.transition(unused, "completed")
    current = activity(kernel, triggers=[source[6:]])
    completed = await kernel.agent.run(current)
    assert completed["status"] == "completed", completed
    assert kernel.memory_review.list()["pending_count"] == 1
    calls = kernel.db.rows("SELECT * FROM tool_calls WHERE activity_id=?", (current,))
    assert len(calls) == 1 and calls[0]["status"] == "succeeded" and calls[0]["result"]
    assert json.loads(calls[0]["result"])["data"]["status"] == "pending"
    assert len(provider.requests) == 2


def test_model_update_requires_new_evidence_and_cannot_relabel_old_memory(kernel):
    old = known(kernel)
    current = activity(kernel)
    kernel.memory.select_refs(current, [{"id": old["id"], "revision": old["revision"]}])
    with pytest.raises(Conflict, match="新的独立"):
        kernel.memory.propose(
            MemoryProposal(
                kind="preference",
                subjects=["test/alice"],
                content="换个说法",
                source_refs=["memory:" + old["id"]],
                supersedes=old["id"],
                expected_revision=1,
            ),
            activity_id=current,
        )
    assert kernel.memory_review.list()["pending_count"] == 0


def test_direct_replacement_cannot_invalidate_its_own_content_parent(kernel):
    old = known(kernel)
    source = reviewed(kernel, "新的本人陈述")
    with pytest.raises(Conflict, match="自己的依据"):
        kernel.memory.propose(
            MemoryProposal(
                kind="preference",
                subjects=["test/alice"],
                content="新记录",
                source_refs=[source, "memory:" + old["id"]],
                supersedes=old["id"],
                expected_revision=1,
            ),
            operator=True,
        )
    assert kernel.memory.list() == [old]


async def test_new_self_report_can_be_reviewed_against_an_earlier_inference(kernel):
    old = known(kernel, "可能喜欢热闹", kind="inference")
    source = reviewed(kernel, "我明确喜欢安静")
    setup(
        kernel,
        ScriptedProvider(
            result(
                source,
                content="喜欢安静",
                comparison={
                    "memory_id": old["id"],
                    "revision": 1,
                    "relation": "update",
                    "reason": "本人明确说明此前推断不适用",
                },
            )
        ),
    )
    await kernel.scheduler.step()
    item = kernel.memory_review.list()["items"][0]
    assert item["candidate"]["confidence"] == "self_report"
    with pytest.raises(Conflict, match="不同类别"):
        kernel.memory_review.resolve(
            item["id"], resolution(item, "merge", merged_content="喜欢安静")
        )
    adopted = kernel.memory_review.resolve(item["id"], resolution(item, "replace"))["result"]
    assert adopted["kind"] == "preference" and adopted["confidence"] == "self_report"


async def test_existing_boundaries_remain_in_force_while_change_is_unconfirmed(kernel):
    old = known(kernel, "不要公开家事", kind="boundary")
    item, _, _ = await compare(kernel, old, text="可以公开部分家事")
    assert item["status"] == "pending"
    assert kernel.memory.search(audience="private:alice")[0]["id"] == old["id"]
