import json
from contextlib import closing
from datetime import timedelta

import pytest
from test_config_versions import route
from test_conversation_history import fact, invoke, message, reviewed, section
from test_internal_chat import model
from test_memory import activity, complete_and_deliver, event, remember
from test_model_gateway import ScriptedProvider, answer
from test_reading import confirmed, send
from test_scheduler import setting

from mkbot.assets.reading import PAGE_CHARS
from mkbot.domain.errors import Conflict
from mkbot.memory.contracts import MemoryEdit, MemoryProposal
from mkbot.runtime.kernel import Kernel
from mkbot.storage.database import encode


def sections(messages):
    own, topic, profiles = [], [], []
    for part in messages:
        header, _, raw = part.content.partition("\n")
        if header.startswith("角色自己的近况资料"):
            own = json.loads(raw)["memories"]
        elif header.startswith("可用于当前会话的记忆资料"):
            topic = json.loads(raw)
        elif header.startswith(("当前受众可用的人物关系", "当前受众的人物资料")):
            profiles.extend(
                item for person in json.loads(raw) for item in person["profile_and_reasons"]
            )
    return own + topic + profiles


def deadline_memories(k, clock):
    source = event(k, clock, text="我们约好周五交初稿")
    original = remember(k, source, text="周五交初稿", kind="fact", tier="long")
    summary = k.memory.propose(
        MemoryProposal(
            kind="experience",
            subjects=["self"],
            content="我和 Alice 约好周五交初稿",
            tier="long",
            source_refs=["memory:" + original["id"]],
        ),
        operator=True,
    )
    separate = remember(
        k,
        event(k, clock, text="交稿时还要附封面"),
        text="交稿时还要附封面",
        kind="fact",
        tier="long",
    )
    return original, summary, separate


async def ask(k, clock, *, conversation="private:alice", before_answer=None):
    trigger = event(k, clock, conversation=conversation, text="确认一下初稿日期和交稿附件")
    actor = activity(k, conversation=conversation, triggers=[trigger])

    async def reply():
        if before_answer:
            before_answer(actor)
        return answer("已核对当前资料")

    peer = k.models.providers.get("primary")
    if peer is None:
        peer = ScriptedProvider()
        k.models.register("primary", peer)
    peer.steps.append(reply)
    done = await k.agent.run(actor)
    assert done["status"] == "completed", done
    snapshot = k.diagnostics.call(k.models.calls()[0]["id"])["input"]
    return actor, sections(peer.requests[-1].messages), snapshot


async def test_query_self_summary_and_profile_share_one_budget_across_restart_and_correction(
    tmp_path, clock
):
    directory = tmp_path / "instance"
    with closing(Kernel(directory, clock)) as k:
        setting(k, "models", roles=route("primary"))
        setting(k, "memory", context_max_items=2, context_max_chars=2400)
        original, summary, separate = deadline_memories(k, clock)

        def claim(actor):
            k.memory.claim_use(actor, [original["id"]], "核对交稿日期")
            with pytest.raises(Conflict, match="实际选入"):
                k.memory.claim_use(actor, [summary["id"]], "重复摘要不能另计一次使用")

        actor, items, first = await ask(k, clock, before_answer=claim)
        assert sorted(row["id"] for row in items) == sorted([original["id"], separate["id"]]), items
        assert sum(len(encode(row)) for row in items) <= 2400
        assert first["metrics"]["memory_recall"]["independent_sources"] == 2
        assert first["metrics"]["memory_recall"]["merged_hits"] >= 2
        assert summary["id"] not in {row["id"] for row in k.memory.references(actor)}
        first_call = k.models.calls()[0]["id"]
    with closing(Kernel(directory, clock)) as k:
        changed = k.memory.revise(
            original["id"], MemoryEdit(expected_revision=1, content="周六交初稿")
        )
        _, current, _ = await ask(k, clock)
        assert {row["content"] for row in current} == {"周六交初稿", "交稿时还要附封面"}
        assert k.memory.get(summary["id"])["status"] == "superseded"
        _, other, _ = await ask(k, clock, conversation="private:bob")
        assert not other
        k.memory.forget(original["id"], changed["revision"])
        _, remaining, _ = await ask(k, clock)
        assert [row["id"] for row in remaining] == [separate["id"]]
        assert k.diagnostics.call(first_call)["input"]["payload"] is None


async def test_two_distinct_facts_from_one_event_survive_portrait_and_unrelated_sources(
    kernel, clock
):
    k = kernel
    setting(k, "models", roles=route("primary"))
    setting(k, "memory", context_max_items=3, context_max_chars=2400)
    source = event(k, clock, text="初稿要附封面和字体说明")
    first = remember(k, source, text="初稿要附封面", kind="fact", tier="long")
    second = remember(k, source, text="初稿要附字体说明", kind="fact", tier="long")
    third = remember(
        k, event(k, clock, text="交稿日期是周一"), text="交稿日期是周一", kind="fact", tier="long"
    )
    _, items, report = await ask(k, clock)
    assert sorted(row["id"] for row in items) == sorted(r["id"] for r in (first, second, third)), (
        items
    )
    assert report["metrics"]["memory_recall"]["independent_sources"] == 2
    assert k.memory.profile("qq/alice", "private:alice")["independent_sources"] == 2


async def test_identical_statement_uses_the_record_with_independent_corroboration(kernel, clock):
    k = kernel
    setting(k, "models", roles=route("primary"))
    setting(k, "memory", context_max_items=3)
    first = event(k, clock, text="初稿需附封面")
    second = event(k, clock, text="我再次确认初稿的封面要求")
    corroborated = k.memory.propose(
        MemoryProposal(
            kind="fact",
            tier="long",
            subjects=["qq/alice"],
            content="初稿需附封面",
            source_refs=["event:" + first, "event:" + second],
        ),
        operator=True,
    )
    single = remember(k, first, text="初稿需附封面", kind="fact", tier="long")
    k.memory.propose(
        MemoryProposal(
            kind="experience",
            tier="long",
            subjects=["self"],
            content="我记得初稿需附封面",
            source_refs=["memory:" + single["id"]],
        ),
        operator=True,
    )
    independent = remember(
        k,
        event(k, clock, text="初稿的收件人是编辑部"),
        text="初稿交给编辑部",
        kind="fact",
        tier="long",
    )
    _, items, report = await ask(k, clock)
    assert {r["id"] for r in items} == {corroborated["id"], independent["id"]}
    assert report["metrics"]["memory_recall"]["independent_sources"] == 3
    assert report["metrics"]["memory_recall"]["omitted"] == 0


async def test_two_reading_receipts_keep_both_passages_but_count_and_reward_one_document(
    kernel, clock
):
    k = kernel
    chat = k.chat.create()["id"]
    first, second = "初稿要附封面。", "初稿要附目录。"
    article = first.ljust(PAGE_CHARS, "。") + second
    asset = k.assets.store(chat, "交稿要求.txt", article.encode())
    send(k, chat, "读完交稿要求", asset)
    peer = ScriptedProvider(
        invoke("reader__read", {"asset_id": asset["id"]}),
        invoke("reader__read", {"asset_id": asset["id"], "offset": PAGE_CHARS}),
        answer("已读两段。"),
    )
    model(k, peer)
    turn = await k.scheduler.step()
    assert turn["result"]["status"] == "completed", turn
    refs = ["tool:" + r["id"] for r in confirmed(k)]
    records = [fact(k, ref, text) for ref, text in zip(refs, (first, second), strict=True)]
    message(k, chat, "初稿分别需要附什么？")
    clock.advance(seconds=12)

    async def report():
        selected = sections(peer.requests[-1].messages)
        assert {r["content"] for r in selected} == {first, second}
        call = k.models.calls()[0]
        k.memory.claim_use(call["activity_id"], [r["id"] for r in selected], "逐段核对交稿要求")
        return answer("初稿要附封面和目录。")

    peer.steps.append(report)
    turn = await k.scheduler.step()
    assert turn["result"]["status"] == "completed", turn
    snapshot = k.diagnostics.call(k.models.calls()[0]["id"])["input"]
    assert snapshot["metrics"]["memory_recall"]["independent_sources"] == 1
    provenance = snapshot["provenance"]
    independent = {r["id"] for r in provenance["sources"] if r["independent"]}
    assert set(refs) <= independent
    assert provenance["independent_source_count"] == len(independent - set(refs)) + 1
    assert all(
        k.consolidation.source(ref)["text"] == article[start:end]
        for ref, start, end in zip(refs, (0, PAGE_CHARS), (PAGE_CHARS, len(article)), strict=True)
    )
    assert sum(k.memory.get(r["id"])["activation"] for r in records) == 1


async def test_compound_recollections_preserve_independent_evidence_inferences_and_expiry(
    kernel, clock
):
    k = kernel
    setting(k, "models", roles=route("primary"))
    original, summary, attachment = deadline_memories(k, clock)
    refs = ["memory:" + r["id"] for r in (original, attachment)]

    def derived(kind, text, evidence, **options):
        return k.memory.propose(
            MemoryProposal(
                kind=kind,
                subjects=["self"],
                content=text,
                source_refs=evidence,
                tier="long",
                **options,
            ),
            operator=True,
        )

    combined = derived("experience", "我答应周五交带封面的初稿", refs)
    nested = derived("experience", "之前约定好了初稿和封面", ["memory:" + combined["id"]])
    guess = derived("inference", "我猜这次初稿会提前完成", refs[:1])
    detail = derived("experience", "还需单独把字体清单寄给印厂", refs[:1])
    temporary = derived(
        "experience", "本周我在准备初稿", refs[:1], valid_until=clock.now() + timedelta(hours=1)
    )
    fresh = "event:" + event(k, clock, text="初稿在周三还要内部审阅")
    extra = derived("experience", "周三新增了初稿审阅", [*refs[:1], fresh])
    _, items, report = await ask(k, clock)
    ids = {r["id"] for r in items}
    assert ids == {r["id"] for r in (original, attachment, guess, detail, temporary, extra)}
    assert ids.isdisjoint(r["id"] for r in (summary, combined, nested))
    assert len(items) == len(ids)
    assert next(r for r in items if r["id"] == guess["id"])["confidence"] == "inferred"
    assert report["metrics"]["memory_recall"]["independent_sources"] == 3
    clock.advance(seconds=3601)
    _, later, _ = await ask(k, clock)
    assert temporary["id"] not in {r["id"] for r in later}


async def test_truncated_profile_keeps_the_recollection_with_the_requested_detail(kernel, clock):
    k = kernel
    setting(k, "models", roles=route("primary"))
    setting(k, "memory", context_max_items=2, context_max_chars=2400)
    source = event(k, clock, text="约好周五交初稿")
    original = remember(k, source, text="资料背景" * 800 + "周五交初稿", kind="fact", tier="long")
    summary = k.memory.propose(
        MemoryProposal(
            kind="experience",
            subjects=["self"],
            content="我答应周五交初稿",
            source_refs=["memory:" + original["id"]],
            tier="long",
        ),
        operator=True,
    )
    _, items, snapshot = await ask(k, clock)
    by_id = {r["id"]: r for r in items}
    assert by_id[original["id"]]["truncated"] and "周五" not in by_id[original["id"]]["content"]
    assert by_id[summary["id"]]["content"] == "我答应周五交初稿"
    assert snapshot["metrics"]["memory_recall"]["independent_sources"] == 1


async def test_audience_boundary_wins_the_last_slot_and_omissions_are_visible(kernel, clock):
    k = kernel
    setting(k, "models", roles=route("primary"))
    setting(k, "memory", context_max_items=1, context_max_chars=560)
    original, _, _ = deadline_memories(k, clock)
    boundary = remember(
        k,
        event(k, clock, text="请别公开初稿"),
        text="初稿只在本私聊讨论",
        tier="long",
        kind="boundary",
    )
    _, items, report = await ask(k, clock)
    assert [r["id"] for r in items] == [boundary["id"]]
    coverage = report["metrics"]["memory_recall"]
    assert coverage["omitted"] >= 1 and coverage["characters"] == len(encode(items[0])) <= 560
    assert original["id"] not in {r["id"] for r in items}
    _, other, report = await ask(k, clock, conversation="private:bob")
    assert not other and "初稿只在本私聊讨论" not in json.dumps(
        report["payload"], ensure_ascii=False
    )


async def test_internal_chat_rebuilds_all_views_when_the_original_changes_during_dispatch(kernel):
    k = kernel
    chat = k.chat.create()["id"]
    deadline, cover = reviewed(k, chat, ["我们约好周五交初稿", "交稿时还要附封面"])
    original = fact(k, deadline, "周五交初稿")
    fact(k, cover, "交稿时还要附封面")
    k.memory.propose(
        MemoryProposal(
            kind="experience",
            subjects=["self"],
            content="我答应周五交初稿",
            source_refs=["memory:" + original["id"]],
            tier="long",
        ),
        operator=True,
    )
    setting(k, "memory", context_max_items=2, context_max_chars=2400)
    message(k, chat, "请核对初稿日期和交稿附件")

    async def change():
        assert {x["content"] for x in sections(peer.requests[-1].messages)} == {
            "周五交初稿",
            "交稿时还要附封面",
        }
        assert any(x.get("visible_memory_ids") for x in section(peer.requests[-1])["items"])
        k.memory.revise(original["id"], MemoryEdit(expected_revision=1, content="周六交初稿"))
        return answer("作废的周五旧稿")

    peer = ScriptedProvider(change, answer("周六交初稿，附封面。"))
    model(k, peer)
    turn = await k.scheduler.step()
    assert turn["result"]["status"] == "completed", turn
    assert [r["text"] for r in k.chat.snapshot(chat)["messages"] if r["role"] == "assistant"] == [
        "周六交初稿，附封面。"
    ]
    assert len(peer.requests) == 2
    final = peer.requests[-1].messages
    assert "周五" not in "\n".join(m.content for m in final)
    assert {x["content"] for x in sections(final)} == {"周六交初稿", "交稿时还要附封面"}
    assert k.root_budgets.inspect(turn["activity_id"])["metrics"]["context_refreshes"]["used"] == 1


def test_explicitly_read_original_and_recollection_earn_one_reward_per_root_and_trigger(
    kernel, clock
):
    k = kernel
    original, summary, independent = deadline_memories(k, clock)
    trigger = event(k, clock, text="今天确实用到了这两件事")
    task = activity(k, triggers=[trigger])
    k.memory.search(audience="private:alice", activity_id=task, select=True)
    k.memory.claim_use(task, [r["id"] for r in (original, summary, independent)], "逐项核对")
    complete_and_deliver(k, task)
    assert k.memory.get(original["id"])["activation"] == 1
    assert k.memory.get(summary["id"])["activation"] == 0
    assert k.memory.get(independent["id"])["activation"] == 1
    second = activity(k, triggers=[trigger])
    k.memory.search(audience="private:alice", activity_id=second, select=True)
    k.memory.claim_use(second, [summary["id"]], "同一来信再次查看摘要")
    complete_and_deliver(k, second)
    assert len(k.db.rows("SELECT * FROM memory_uses")) == 2
