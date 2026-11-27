import json
from contextlib import closing
from datetime import timedelta

import pytest
from test_consolidation import result, reviewed, setup
from test_group_memory_review import decide, peer, profile_ids
from test_memory import activity
from test_memory_review import known, resolution
from test_model_gateway import ScriptedProvider, answer, configured

from mkbot.domain.errors import Conflict
from mkbot.memory.contracts import MemoryProposal
from mkbot.models.contracts import ModelReply, ToolCall, Usage
from mkbot.runtime.kernel import Kernel


def suggestion(old, source, text, *others):
    return MemoryProposal(
        kind="fact",
        subjects=["test/alice"],
        content=text,
        tier="long",
        source_refs=[source],
        supersedes=old["id"],
        expected_revision=old["revision"],
        additional_updates=list(map(peer, others)),
    )


def acknowledge(k, chat):
    with k.db.transaction() as tx:
        k.memory.acknowledge_review_holds_in(tx, chat)


async def test_two_successive_remember_calls_attach_to_one_correction_and_preserve_each_receipt(
    kernel,
):
    old = [
        known(kernel, text, kind="fact") for text in ["工作日装订课在南馆。", "周末装订课在南馆。"]
    ]
    text = "两种装订课都搬到北馆。"
    source = reviewed(kernel, text)
    replies = [
        ModelReply(
            tool_calls=[
                ToolCall(
                    id="try-" + str(i),
                    name="memory__remember",
                    arguments=suggestion(item, source, text).model_dump(mode="json"),
                )
            ],
            usage=Usage(input_tokens=12, output_tokens=9),
        )
        for i, item in enumerate(old)
    ]
    provider = ScriptedProvider(*replies, answer("已提议核对两个时段。"))
    unused = configured(kernel, provider)
    kernel.activities.transition(unused, "completed")
    chat = activity(kernel, triggers=[source[6:]])
    kernel.memory.select_refs(chat, list(map(peer, old)))
    outcome = await kernel.agent.run(chat)
    assert outcome["status"] == "completed", outcome
    calls = kernel.db.rows(
        "SELECT result,status FROM tool_calls WHERE activity_id=? ORDER BY rowid", (chat,)
    )
    assert len(calls) == 2 and all(r["status"] == "succeeded" for r in calls)
    first, second = [json.loads(r["result"])["data"] for r in calls]
    assert first["review_id"] == second["review_id"] and first["id"] == second["id"]
    (review,) = kernel.memory_review.list()["items"]
    assert [t["memory"]["id"] for t in review["targets"]] == [r["id"] for r in old]
    assert review["revision"] == 2 and review["candidate"]["evidence_refs"] == [source]
    assert not profile_ids(kernel, "private:alice")
    decide(kernel, review, "replace")
    profile = kernel.memory.profile("test/alice", "private:alice")
    assert [r["content"] for r in profile["items"]] == [text] and profile[
        "independent_sources"
    ] == 1


def test_overlapping_and_reordered_suggestions_require_a_fresh_decision_for_the_whole_set(kernel):
    old = [known(kernel, "课在" + day, kind="fact") for day in ["周一", "周二", "周末"]]
    text = "三节课都移到晚间"
    source = reviewed(kernel, text)
    chat = activity(kernel, triggers=[source[6:]])
    kernel.memory.select_refs(chat, list(map(peer, old)))
    first = kernel.memory.propose(suggestion(old[0], source, text, old[1]), activity_id=chat)
    before = kernel.memory_review.detail(first["review_id"])
    acknowledge(kernel, chat)
    grown = kernel.memory.propose(suggestion(old[1], source, text, old[2]), activity_id=chat)
    assert grown["review_id"] == before["id"]
    after = kernel.memory_review.detail(grown["review_id"])
    assert after["revision"] == before["revision"] + 1 and len(after["targets"]) == 3
    with pytest.raises(Conflict):
        kernel.memory_review.resolve(
            before["id"], resolution(before, "keep_existing", additional_existing=[peer(old[1])])
        )
    acknowledge(kernel, chat)
    repeat = kernel.memory.propose(suggestion(old[2], source, text, old[0]), activity_id=chat)
    assert repeat["review_id"] == grown["review_id"]
    assert kernel.memory_review.detail(repeat["review_id"])["revision"] == after["revision"]
    assert profile_ids(kernel, "private:alice") == set()


@pytest.mark.parametrize("difference", ["source", "scope", "expiry", "activity"])
def test_separate_evidence_conditions_and_conversations_do_not_join(kernel, difference):
    old = [
        known(kernel, label, public=True, kind="fact")
        for label in ["周一在南馆。", "周日也在南馆。"]
    ]
    text = "装订课迁到北馆"
    source = known(kernel, text, public=True, kind="fact")["evidence_refs"][0]
    other = (
        known(kernel, text, public=True, kind="fact")["evidence_refs"][0]
        if difference == "source"
        else source
    )
    chat = activity(kernel, conversation="group:public", triggers=list({source[6:], other[6:]}))
    kernel.memory.select_refs(chat, list(map(peer, old)))
    root = kernel.memory.propose(suggestion(old[0], source, text), activity_id=chat)
    acknowledge(kernel, chat)
    new = suggestion(old[1], other, text)
    if difference == "scope":
        assert root["disclosure_scope"] == ["*"]
        new = new.model_copy(update={"disclosure_scope": ["group:public"]})
    if difference == "expiry":
        new = new.model_copy(update={"valid_until": kernel.clock.now() + timedelta(hours=1)})
    if difference == "activity":
        kernel.activities.transition(chat, "completed")
        chat = activity(kernel, conversation="group:public", triggers=[source[6:]])
        kernel.memory.select_refs(chat, [peer(old[1])])
    other = kernel.memory.propose(new, activity_id=chat)
    assert root["review_id"] != other["review_id"]
    assert kernel.memory_review.list()["pending_count"] == 2


async def test_scheduled_consolidation_collects_separate_comparisons_before_writing(kernel):
    old = [known(kernel, label, kind="fact") for label in ["工作日课在南馆", "周末课在南馆"]]
    text = "两个时段的课都换到北馆"
    source = reviewed(kernel, text)
    candidates = []
    for item in old:
        comp = dict(
            memory_id=item["id"],
            revision=item["revision"],
            relation="update",
            reason=item["content"] + "已变更",
        )
        candidates.extend(
            json.loads(result(source, content=text, kind="fact", comparison=comp).text)["memories"]
        )
    setup(
        kernel,
        ScriptedProvider(ModelReply(text=json.dumps({"memories": candidates}, ensure_ascii=False))),
    )
    outcome = await kernel.scheduler.step()
    assert outcome["result"]["status"] == "completed", outcome
    job = kernel.consolidation.overview()["jobs"][0]
    (review,) = kernel.memory_review.list()["items"]
    assert job["created_count"] == 1 and len(job["outputs"]) == 1
    assert [t["reason"] for t in review["targets"]] == [
        c["comparison"]["reason"] for c in candidates
    ]
    decide(kernel, review, "replace")
    profile = kernel.memory.profile("test/alice", "private:alice")
    assert len(profile["items"]) == profile["independent_sources"] == 1


async def test_conflicting_relations_for_the_same_target_pause_the_entire_batch(kernel):
    old = known(kernel, "教室在南馆", kind="fact")
    source = reviewed(kernel, "教室改到北馆")
    comparison = dict(memory_id=old["id"], revision=1, relation="update", reason="通知明确换教室")
    first = json.loads(
        result(source, content="教室在北馆", kind="fact", comparison=comparison).text
    )["memories"][0]
    second = first | {"comparison": comparison | {"relation": "equivalent"}}
    setup(
        kernel,
        ScriptedProvider(
            ModelReply(text=json.dumps({"memories": [first, second]}, ensure_ascii=False))
        ),
    )
    assert (await kernel.scheduler.step())["result"]["status"] == "paused"
    assert kernel.memory_review.list()["pending_count"] == 0
    assert kernel.memory.list() == [old]


def test_restart_between_calls_preserves_the_first_review_and_source_dependencies(tmp_path, clock):
    root = tmp_path / "split-correction"
    text = "两种装订课都迁到北馆"
    with closing(Kernel(root, clock)) as k:
        first, second = [known(k, s, kind="fact") for s in ["工作日在南馆", "周末在南馆"]]
        source = reviewed(k, text)
        chat = activity(k, triggers=[source[6:]])
        k.memory.select_refs(chat, list(map(peer, [first, second])))
        proposed = k.memory.propose(suggestion(first, source, text), activity_id=chat)
        acknowledge(k, chat)
    with closing(Kernel(root, clock)) as k:
        k.activities.claim(chat)
        appended = k.memory.propose(suggestion(second, source, text), activity_id=chat)
        assert appended["id"] == proposed["id"] and appended["review_id"] == proposed["review_id"]
        review = k.memory_review.detail(proposed["review_id"])
        assert len(review["targets"]) == 2
        decide(k, review, "replace")
        k.memory.forget(second["id"], k.memory.get(second["id"])["revision"])
        assert k.memory.get(proposed["id"])["status"] == "forgotten"


def test_new_unrelated_context_parent_is_not_lost_when_the_correction_text_matches(kernel):
    first, second = [known(kernel, s, kind="fact") for s in ["工作日在南馆", "周末在南馆"]]
    context = known(kernel, "教室另有内部使用约定", kind="fact")
    text = "两个时段都搬到北馆"
    source = reviewed(kernel, text)
    chat = activity(kernel, triggers=[source[6:]])
    kernel.memory.select_refs(chat, list(map(peer, [first, second])))
    initial = kernel.memory.propose(suggestion(first, source, text), activity_id=chat)
    acknowledge(kernel, chat)
    kernel.memory.select_refs(chat, [peer(context)])
    later = kernel.memory.propose(suggestion(second, source, text), activity_id=chat)
    assert later["id"] != initial["id"] and later["evidence_refs"] == initial["evidence_refs"] == [
        source
    ]
    kernel.memory.forget(context["id"], context["revision"])
    assert kernel.memory.get(later["id"])["status"] == "forgotten"
    assert kernel.memory.get(initial["id"])["status"] == "pending"
