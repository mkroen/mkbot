import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import timedelta
from threading import Barrier

import pytest
from test_model_gateway import ScriptedProvider
from test_outreach import configure, decision, proposal, source, target
from test_scheduler import setting

from mkbot.domain.errors import AdmissionDenied, Conflict, ContextInvalidated
from mkbot.domain.models import ActivityRequest
from mkbot.memory.contracts import MemoryEdit, MemoryProposal, MemoryRef
from mkbot.runtime.kernel import Kernel
from mkbot.runtime.outreach_contracts import OutreachControl, OutreachProposal


def remember(k, text, refs, *, kind="fact", subjects=("self",), **options):
    return k.memory.propose(
        MemoryProposal(
            kind=kind,
            tier="long",
            subjects=list(subjects),
            content=text,
            source_refs=refs,
            **options,
        ),
        operator=True,
    )


def sources(k):
    material = k.memory.operator_source("木星本周可见。另一项安排是周六拍摄月球。", scope=["*"])
    original = remember(k, "木星本周可见", [material])
    recap = remember(k, "这星期能看到木星", ["memory:" + original["id"]], kind="experience")
    nested = remember(k, "我记得这星期可以看看木星", ["memory:" + recap["id"]], kind="experience")
    moon = remember(k, "周六拍摄月球", [material])
    return original, recap, nested, moon


def refs(*items):
    return [MemoryRef(id=r["id"], revision=r["revision"]) for r in items]


def from_activity(k, chat, item):
    actor = k.activities.create(ActivityRequest(kind="idle", goal="整理观察记录"))
    aid = actor["id"]
    k.activities.claim(aid)
    k.memory.select_refs(aid, [ref.model_dump() for ref in refs(item)])
    k.outreach.catalog(aid)
    result = k.outreach.propose(
        OutreachProposal(conversation_id=chat, rationale="订阅了观测消息", memories=refs(item)),
        activity_id=aid,
        key="offer",
    )
    k.activities.transition(aid, "completed")
    return result


def test_distinct_activities_merge_nested_restatements_and_keep_another_fact(kernel):
    k = kernel
    setting(k, "outreach", enabled=True)
    chat = target(k)
    original, _, nested, moon = sources(k)
    first = from_activity(k, chat, original)
    duplicate = from_activity(k, chat, nested)
    assert duplicate["id"] == first["id"] and duplicate["duplicate"]
    assert duplicate["root_id"] == first["root_id"]
    combined = remember(
        k,
        "本周可看木星，周六拍摄月球",
        ["memory:" + original["id"], "memory:" + moon["id"]],
        kind="experience",
    )
    added = k.outreach.propose(
        proposal(k, chat, memories=refs(nested, combined, moon), kind="share")
    )
    assert [r["id"] for r in added["memories"]] == [moon["id"]]
    assert len(k.outreach.list()) == 2
    assert len(k.db.rows("SELECT 1 FROM activities WHERE kind='outreach'")) == 2


async def test_unknown_receipt_reserves_reworded_share_across_restart(tmp_path, clock):
    path = tmp_path / "instance"
    with closing(Kernel(path, clock)) as k:
        a, b = target(k), target(k)
        original, recap, _, moon = sources(k)
        first = k.outreach.propose(
            proposal(k, a, original, expires_at=clock.now() + timedelta(days=3))
        )
        other = k.outreach.propose(
            proposal(k, b, recap, expires_at=clock.now() + timedelta(days=3))
        )
        configure(k, ScriptedProvider(decision(), decision()))
        for item in (first, other):
            assert (await k.agent.run(item["activity_id"]))["status"] == "completed"
        first_d = k.outreach.get(first["id"])["delivery"]
        k.outbox.claim(first_d["id"])
        k.outbox.settle(first_d["id"], "unknown", error="本地对端收件后断开")
    with closing(Kernel(path, clock)) as k:
        assert k.outreach.get(other["id"])["ready_at"] is None
        k.chat.deliver()
        assert k.outreach.get(other["id"])["delivery"]["status"] == "pending"
        new = k.outreach.propose(proposal(k, b, moon))
        peer = ScriptedProvider(decision(text="周六拍摄月球。"))
        k.models.register("primary", peer)
        assert (await k.agent.run(new["activity_id"]))["status"] == "completed"
        k.chat.deliver()
        assert [x["text"] for x in k.chat.snapshot(b)["messages"] if x["role"] == "assistant"] == [
            "周六拍摄月球。"
        ]
        assert k.outbox.get(first_d["id"])["status"] == "unknown"


def test_repeated_duplicate_request_keeps_its_original_identity_after_cancellation(kernel):
    k = kernel
    chat = target(k)
    original, recap, _, _ = sources(k)
    first = k.outreach.propose(proposal(k, chat, original))
    request = proposal(k, chat, recap, request_id="same-submission")
    assert k.outreach.propose(request)["id"] == first["id"]
    k.outreach.cancel(first["id"], OutreachControl(expected_revision=1, reason="取消这次分享"))
    assert k.outreach.propose(request)["id"] == first["id"]
    with pytest.raises(Conflict):
        k.outreach.propose(request.model_copy(update={"rationale": "改写原来的提议"}))
    assert k.outreach.propose(proposal(k, chat, recap))["id"] != first["id"]


def test_changed_conditions_new_evidence_and_private_sources_stay_distinct(kernel):
    k = kernel
    chat = target(k)
    original, _, _, _ = sources(k)
    first = k.outreach.propose(proposal(k, chat, original))
    ref = "memory:" + original["id"]
    negative = remember(k, "木星本周不可见", [ref])
    guess = remember(k, "我猜木星本周会更亮", [ref], kind="inference")
    supplement = remember(
        k,
        "木星本周可见，还将有凌月",
        [ref, k.memory.operator_source("还会发生木星凌月", scope=["*"])],
    )
    for item in (negative, guess, supplement):
        assert k.outreach.propose(proposal(k, chat, item))["id"] != first["id"]
    secret = source(k, content="木星本周可见", scope=["@self"])
    with pytest.raises(ContextInvalidated):
        k.outreach.propose(proposal(k, chat, secret))


def test_related_topic_with_another_clause_or_a_different_speaker_is_not_the_same_share(kernel):
    k = kernel
    chat = target(k)
    root = k.memory.operator_source("木星本周可见。木星本周也有新的大气观测结果。", scope=["*"])
    original = remember(k, "木星本周可见", [root])
    other = remember(
        k, "我记下了木星本周的大气观测结果", ["memory:" + original["id"]], kind="experience"
    )
    a = k.outreach.propose(proposal(k, chat, original))
    assert k.outreach.propose(proposal(k, chat, other))["id"] != a["id"]
    alice = remember(k, "周五交稿", [root], subjects=["author-a"])
    bob = remember(k, "周五交稿", [root], subjects=["author-b"])
    assert (
        k.outreach.propose(proposal(k, chat, alice))["id"]
        != k.outreach.propose(proposal(k, chat, bob))["id"]
    )


def sharing_context(peer):
    msg = next(
        m for m in peer.requests[-1].messages if m.content.startswith("主动联系的目标会话资料")
    )
    return json.loads(msg.content.split("\n", 1)[1])


@pytest.mark.parametrize("choice", ["send", "skip"])
async def test_independent_paraphrases_merge_at_review_and_survive_restart(tmp_path, clock, choice):
    path = tmp_path / "review"
    with closing(Kernel(path, clock)) as k:
        chat, another = target(k), target(k)
        first, translation = (
            source(k, "观测窗口就在本周"),
            source(k, "This week is the observation window."),
        )
        old = k.outreach.propose(proposal(k, chat, first))
        later = k.outreach.propose(proposal(k, chat, translation))
        private = source(k, "不对另一会话公开的资料", scope=[another])
        k.outreach.propose(proposal(k, another, private, rationale="另一个对象的秘密理由"))

        async def compare():
            context = sharing_context(peer)
            (record,) = context["comparison_statements"]
            assert record["content"] == first["content"] and record["compare_with"] == [
                translation["id"]
            ]
            assert another not in json.dumps(context) and "秘密理由" not in str(
                peer.requests[-1].messages
            )
            return decision(choice, same_as={translation["id"]: record["number"]})

        peer = ScriptedProvider(decision(text=first["content"]), compare)
        configure(k, peer)
        for req in (old, later):
            assert (await k.agent.run(req["activity_id"]))["status"] == "completed"
        k.chat.deliver()
        merged = k.outreach.get(later["id"])
        assert merged["status"] == "merged" and merged["merged_into"] == old["id"]
        assert merged["delivery"] is None and len(peer.requests) == 2
        assert len([d for d in k.outbox.list() if d["status"] == "sent"]) == 1
    with closing(Kernel(path, clock)) as k:
        result = k.outreach.propose(
            proposal(k, another, translation, expires_at=clock.now() + timedelta(days=3))
        )
        assert result["ready_at"] == (clock.now() + timedelta(days=1)).isoformat(
            timespec="microseconds"
        )
        assert "同一分享事项" in result["waiting_reason"]
        peer = ScriptedProvider(decision(text=translation["content"]))
        k.models.register("primary", peer)
        clock.advance(seconds=86400)
        assert (await k.agent.run(result["activity_id"]))["status"] == "completed"
        k.chat.deliver()
        assert [
            m["text"] for m in k.chat.snapshot(another)["messages"] if m["role"] == "assistant"
        ] == [translation["content"]]


async def test_corrected_comparison_rebuilds_review_without_losing_an_independent_share(kernel):
    k = kernel
    first_chat, second_chat = target(k), target(k)
    old = source(k, "木星本周可见")
    new = source(k, "我们要在本周拍摄月球")
    k.outreach.propose(proposal(k, first_chat, old))
    current = k.outreach.propose(proposal(k, second_chat, new))

    async def corrected_during_review():
        (item,) = sharing_context(peer)["comparison_statements"]
        assert item["content"] == old["content"]
        k.memory.revise(old["id"], MemoryEdit(expected_revision=1, content="木星观测已取消"))
        return decision(text="作废的旧草稿")

    async def fresh_review():
        context = sharing_context(peer)
        assert not context.get("comparison_statements")
        assert [s["id"] for s in context["sources"]] == [new["id"]]
        return decision(text=new["content"])

    peer = ScriptedProvider(corrected_during_review, fresh_review)
    configure(k, peer)
    result = await k.agent.run(current["activity_id"])
    assert result["status"] == "completed", result
    k.chat.deliver()
    activity = k.activities.get(current["activity_id"])
    assert activity["root_id"] == current["root_id"]
    assert activity["checkpoint"]["agent"]["context_refreshes"] == 1
    assert len(peer.requests) == 2
    assert [d["payload"]["text"] for d in k.outbox.list() if d["status"] == "sent"] == [
        new["content"]
    ]


async def test_new_information_in_a_mixed_proposal_is_reviewed_on_the_same_budget(kernel):
    k = kernel
    chat = target(k)
    original, rewriting, new = (
        source(k, t)
        for t in ("望远镜周末到货", "The telescope arrives this weekend.", "观测前要校准镜头")
    )
    old = k.outreach.propose(proposal(k, chat, original))
    current = k.outreach.propose(proposal(k, chat, kind="share", memories=refs(rewriting, new)))

    async def compare():
        same = next(
            x
            for x in sharing_context(peer)["comparison_statements"]
            if x["content"] == original["content"]
        )
        return decision(text="含重复内容的旧草稿", same_as={rewriting["id"]: same["number"]})

    async def remaining():
        assert [s["id"] for s in sharing_context(peer)["sources"]] == [new["id"]]
        return decision(text=new["content"])

    peer = ScriptedProvider(decision(text=original["content"]), compare, remaining)
    configure(k, peer)
    for req in (old, current):
        assert (await k.agent.run(req["activity_id"]))["status"] == "completed"
    pending = k.outreach.get(current["id"])
    assert pending["reviews"] == 2 and pending["root_id"] == current["root_id"]
    assert pending["delivery"] is None and pending["activity_id"] != current["activity_id"]
    assert (await k.agent.run(pending["activity_id"]))["status"] == "completed"
    drafts = [d["payload"]["text"] for d in k.outbox.list()]
    assert set(drafts) == {original["content"], new["content"]} and len(peer.requests) == 3


async def test_two_workers_compete_for_the_last_share_and_must_check_the_same_receipt(
    tmp_path, clock
):
    path = tmp_path / "workers"
    with closing(Kernel(path, clock)) as k:
        a, b = target(k), target(k)
        original, recap, _, _ = sources(k)
        proposals = [
            k.outreach.propose(proposal(k, destination, record))
            for destination, record in ((a, original), (b, recap))
        ]
        configure(k, ScriptedProvider(decision(), decision()))
        for row in proposals:
            assert (await k.agent.run(row["activity_id"]))["status"] == "completed"
        deliveries = [k.outreach.get(row["id"])["delivery"]["id"] for row in proposals]
        start = Barrier(2)

        def claim(did):
            start.wait(timeout=5)
            try:
                return k.outbox.claim(did)["status"]
            except AdmissionDenied:
                return "waiting"

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(claim, deliveries))
        assert sorted(results) == ["sending", "waiting"]
        assert sum(k.outbox.get(did)["attempts"] for did in deliveries) == 1


async def test_a_bundle_uses_each_items_own_daily_recipient_limit(kernel, clock):
    k = kernel
    a, b, c, d = (target(k) for _ in range(4))
    original, recap, _, moon = sources(k)
    configure(
        k,
        ScriptedProvider(decision(text="木星"), decision(text="月球"), decision(text="木星和月球")),
    )
    setting(k, "outreach", same_content_daily_targets=2, max_contacts_daily=8)
    for cid, items in ((a, [original]), (b, [moon]), (c, [recap, moon])):
        row = k.outreach.propose(proposal(k, cid, kind="share", memories=refs(*items)))
        assert row["ready_at"] == clock.now().isoformat(timespec="microseconds")
        assert (await k.agent.run(row["activity_id"]))["status"] == "completed"
        k.chat.deliver()
        assert k.outreach.get(row["id"])["delivery"]["status"] == "sent"
    for item in (original, moon):
        later = k.outreach.propose(proposal(k, d, item, expires_at=clock.now() + timedelta(days=3)))
        assert later["ready_at"] == (clock.now() + timedelta(days=1)).isoformat(
            timespec="microseconds"
        )
        assert "同一分享事项" in later["waiting_reason"]


async def test_model_cannot_link_unoffered_or_private_facts_and_forgetting_removes_the_comparison(
    kernel,
):
    k = kernel
    a, b = target(k), target(k)
    old, translation, secret = (
        source(k, "月面样本已归档"),
        source(k, "The lunar sample was archived."),
        source(k, "对照里不能出现的私人原话", scope=[b]),
    )
    k.outreach.propose(proposal(k, b, old, rationale="不能复制另一会话的登记理由"))
    k.outreach.propose(proposal(k, b, secret))
    current = k.outreach.propose(proposal(k, a, translation))
    from mkbot.runtime.outreach_contracts import OutreachDecision

    async def compare():
        context = sharing_context(peer)
        assert "对照里不能出现的私人原话" not in str(context)
        assert "不能复制另一会话的登记理由" not in str(context)
        (r,) = context["comparison_statements"]
        for mappings in ({translation["id"]: 6}, {secret["id"]: r["number"]}):
            with pytest.raises(ValueError, match="实际展示"):
                k.outreach.decide(
                    current["activity_id"],
                    OutreachDecision(decision="skip", reason="核对", same_as=mappings),
                )
        return decision("skip", same_as={translation["id"]: r["number"]})

    peer = ScriptedProvider(compare)
    configure(k, peer)
    assert (await k.agent.run(current["activity_id"]))["status"] == "completed"
    assert k.db.rows("SELECT 1 FROM outreach_claim_matches")
    k.memory.forget(old["id"], old["revision"])
    assert not k.db.rows("SELECT 1 FROM outreach_claim_matches")
    assert k.outreach.get(current["id"])["status"] == "invalidated"
    assert not k.outbox.list()
