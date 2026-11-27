import json
from datetime import timedelta
from uuid import uuid4

import pytest
from test_internal_chat import model
from test_model_gateway import ScriptedProvider, answer
from test_plan_changes import commitment, proposal, resolve

from mkbot.channels.internal import ChatMessage
from mkbot.domain.errors import AdmissionDenied, ContextInvalidated, NotFound
from mkbot.domain.models import ReviewDecision, SleepRequest
from mkbot.memory.contracts import MemoryEdit, MemoryProposal
from mkbot.models.contracts import ModelReply, ToolCall, Usage
from mkbot.runtime.clock import timestamp
from mkbot.runtime.conversation_history import HISTORY_HEADER
from mkbot.runtime.kernel import Kernel


def message(k, chat, text):
    return k.chat.send(chat, ChatMessage(request_id=str(uuid4()), text=text))["id"]


def reviewed(k, chat, texts):
    ids = [message(k, chat, text) for text in texts]
    k.inbox.resolve(ReviewDecision(event_ids=ids, decision="no_reply", reason="已阅"))
    return ["event:" + key for key in ids]


def sent(k, chat, text):
    item = k.outbox.enqueue(str(uuid4()), chat, {"text": text})
    k.chat.deliver()
    assert k.outbox.get(item["id"])["status"] == "sent"
    return "delivery:" + item["id"]


def open_turn(k, chat, text="继续"):
    message(k, chat, text)
    activity_id = k.scheduler._claim_batch(chat)
    k.activities.claim(activity_id)
    return activity_id


def fact(k, ref, text, **extra):
    return k.memory.propose(
        MemoryProposal(
            kind=extra.pop("kind", "fact"),
            subjects=["internal-console/operator"],
            content=text,
            tier="long",
            source_refs=[ref],
            **extra,
        ),
        operator=True,
    )


def section(request):
    return json.loads(
        next(m.content for m in request.messages if m.content.startswith(HISTORY_HEADER)).split(
            "\n", 1
        )[1]
    )


def invoke(name, arguments):
    return ModelReply(
        tool_calls=[ToolCall(id=str(uuid4()), name=name, arguments=arguments)],
        usage=Usage(input_tokens=20, output_tokens=6),
    )


async def test_followup_recall_rules_reach_the_model_after_a_confirmed_reply(kernel, clock):
    chat = kernel.chat.create()["id"]
    peer = ScriptedProvider(answer("我选甲柜。"), answer("昨天选的是甲柜。"))
    model(kernel, peer)
    message(kernel, chat, "你选甲柜还是乙柜？")
    await kernel.scheduler.step()
    kernel.chat.deliver()
    clock.advance(seconds=12)
    message(kernel, chat, "记得你选了哪一柜吗？")
    clock.advance(seconds=2)
    await kernel.scheduler.step()
    first, later = peer.requests
    rule = "本轮才出现的细节就说这次才听说"
    assert rule not in first.messages[0].content
    assert rule in later.messages[0].content
    assert "relationships__reflect" in later.messages[0].content
    assert any(
        m.content.startswith("角色此前已确认送达的回复资料") and "我选甲柜。" in m.content
        for m in later.messages
    )


async def test_long_conversation_keeps_current_terms_and_real_sources_after_restart(
    tmp_path, clock
):
    path = tmp_path / "instance"
    first = Kernel(path, clock)
    try:
        plan = commitment(
            first, clock, internal=True, goal="给月刊交稿", acceptance_criteria="交付初稿"
        )
        chat = plan["conversation_id"]
        (original,) = reviewed(first, chat, ["约好周五交付月刊初稿"])
        first_fact = fact(first, original, "月刊初稿周五交付")
        change = proposal(
            first,
            clock,
            plan,
            next_step="周六交付初稿",
            deadline_at=clock.now() + timedelta(days=1, hours=2),
        )
        first.chat.deliver()
        acceptance = resolve(first, change, internal=True)["response_event_id"]
        first.inbox.resolve(
            ReviewDecision(event_ids=[acceptance], decision="no_reply", reason="改约已登记")
        )
        (corrected,) = reviewed(first, chat, ["更正，改到周六"])
        updated = fact(
            first, corrected, "周六交付初稿", supersedes=first_fact["id"], expected_revision=1
        )
        early_reply = sent(first, chat, "我答应附上索引，代号 ORCHID")
        private = first.chat.create()["id"]
        (secret,) = reviewed(first, private, ["月刊秘密代号 HYACINTH"])
        reviewed(first, chat, [f"日常笔记 {i}" for i in range(54)])
        for i in range(23):
            sent(first, chat, f"已收到第 {i} 段")
        message(first, chat, "月刊这次约定怎么安排，附带的代号是什么？")
        provider = ScriptedProvider()
        model(first, provider)
    finally:
        first.close()

    k = Kernel(path, clock)
    try:
        provider = ScriptedProvider(
            invoke("history__search", {"query": "ORCHID"}),
            invoke("history__read", {"source_ref": early_reply}),
            answer("周六交初稿，附上 ORCHID 索引。"),
        )
        k.models.register("primary", provider)
        turn = await k.scheduler.step()
        assert turn["result"]["status"] == "completed", turn
        first_input = provider.requests[0]
        archive = section(first_input)
        assert archive["more"] and 0 < len(archive["items"]) <= 6
        assert {t.name for t in first_input.tools} >= {"history__read", "history__search"}
        old = next(item for item in archive["items"] if item["source_ref"] == original)
        current = old["current_memories"][0]
        assert current["id"] == updated["id"] and current["source_refs"] == [corrected]
        assert current["content"] == "周六交付初稿" and "text" not in old
        all_input = "\n".join(m.content for req in provider.requests for m in req.messages)
        assert "ORCHID" in provider.requests[-1].messages[-1].content
        assert "HYACINTH" not in all_input and secret not in all_input and "周五" not in all_input
        assert "周六交付初稿" in all_input
        assert "event:" + acceptance in k.memory.source_references(plan["id"])
        assert first_input.messages[-1].content.startswith("当前会话的最近记录")
        assert original not in first_input.messages[-1].content
        assert k.consolidation.source(early_reply)["text"].endswith("ORCHID")
        assert not k.consolidation.source(early_reply)["independent"]
        assert k.consolidation.source(corrected)["text"] == "更正，改到周六"
        actor = turn["activity_id"]
        assert original in k.memory.source_references(actor)
        calls = k.models.calls()
        assert len(calls) == 3 and {c["activity_id"] for c in calls} == {actor}
        assert k.activities.get(actor)["steps"] == 6
        assert not k.db.rows("SELECT 1 FROM memory_uses")
        assert all(row["evidence_kind"] == "none" for row in k.db.rows("SELECT * FROM tool_calls"))
        snap = k.diagnostics.call(calls[-1]["id"])["input"]
        part = next(s for s in snap["sections"] if s["kind"] == "conversation_summary")
        assert snap["payload"]["messages"][part["index"]]["content"] in all_input
        k.memory.forget(updated["id"], updated["revision"])
        assert k.diagnostics.call(calls[-1]["id"])["input"]["status"] == "redacted"
        assert k.consolidation.source(corrected)["redacted"]
        # A fresh reader cannot bring a forgotten replacement back through the older source.
        actor = open_turn(k, chat)
        with pytest.raises(NotFound):
            k.history.read(actor, original)
    finally:
        k.close()


def test_search_paginates_scoped_hits_and_reads_middle_of_a_long_source(kernel):
    k = kernel
    chat = k.chat.create()["id"]
    refs = reviewed(k, chat, [f"文库条目 {i}" for i in range(10)])
    long = "甲" * 3500 + "蓝宝石" + "乙" * 3000
    (target,) = reviewed(k, chat, [long])
    (private,) = reviewed(k, k.chat.create()["id"], ["文库条目 内部资料"])
    previous = sent(k, chat, "同一毫秒内已送达的文库条目")
    actor = open_turn(k, chat)
    # Both future records have exactly the same clock timestamp as the assigned message.
    future_reply = sent(k, chat, "后来才送达的文库条目")
    unknown = k.outbox.enqueue("unsent", chat, {"text": "尚未送达的文库条目"})
    later = message(k, chat, "后来才收到的文库条目")
    pages = k.history.find(actor, "文库条目")
    assert pages["next_offset"] == 6
    second = k.history.find(actor, "文库条目", offset=pages["next_offset"])
    assert not second["more"]
    assert {r["source_ref"] for r in pages["items"] + second["items"]} == {*refs, previous}
    piece = k.history.find(actor, "蓝宝石")["items"][0]
    assert "蓝宝石" in piece["text"] and piece["offset"] > 3000 and len(piece["text"]) == 400
    assert long[piece["offset"] : piece["next_offset"]] == piece["text"]
    offset, rebuilt = 0, ""
    while offset is not None:
        result = k.history.read(actor, target, offset=offset)
        rebuilt += result["text"]
        offset = result["next_offset"]
    assert rebuilt == long
    for ref in [
        private,
        future_reply,
        "delivery:" + unknown["id"],
        "event:" + later,
        "event:missing",
    ]:
        with pytest.raises(NotFound, match="没有可读"):
            k.history.read(actor, ref)
    assert previous in {r["source_ref"] for r in k.history.recent_replies(actor)}
    assert future_reply not in {r["source_ref"] for r in k.history.recent_replies(actor)}
    assert k.history.find(actor, "不存在的独特关键词")["items"] == []
    # 送达时系统时间发生回拨，已有审计顺序仍然决定是否能用于这次来信。
    with k.db.transaction() as tx:
        tx.execute(
            "UPDATE deliveries SET sent_at=? WHERE id=?",
            (timestamp(k.clock.now() - timedelta(hours=1)), future_reply[9:]),
        )
    with pytest.raises(NotFound):
        k.history.read(actor, future_reply)


def test_discarded_hits_do_not_become_dependencies_and_expired_facts_stay_absent(kernel, clock):
    k = kernel
    chat = k.chat.create()["id"]
    refs = reviewed(k, chat, [f"kit item {i}" for i in range(8)])
    (timed,) = reviewed(k, chat, ["kit 仅当下有效"])
    transient = fact(
        k, timed, "仅当下有效", kind="current_state", valid_until=clock.now() + timedelta(minutes=1)
    )
    clock.advance(seconds=61)
    actor = open_turn(k, chat)
    result = k.history.find(actor, "kit", limit=2)
    bound = k.memory.source_references(actor)
    assert result["more"] and set(bound) == {refs[-1], refs[-2]}
    assert timed not in bound
    assert not k.memory.references(actor)
    with pytest.raises(NotFound):
        k.history.read(actor, timed)
    k.memory.forget(transient["id"], transient["revision"])
    assert k.history.find(actor, "仅当下有效")["items"] == []
    assert k.memory.source_references(actor) == bound


def test_corrected_or_restricted_recent_message_cannot_bypass_history_checks(kernel, clock):
    k = kernel
    chat = k.chat.create()["id"]
    original, timed, hidden = reviewed(k, chat, ["原定周五", "门口停车", "只在记录中保留"])
    record = fact(k, original, "原定周五")
    k.memory.revise(record["id"], MemoryEdit(expected_revision=1, content="改为周六"))
    fact(k, timed, "门口停车", kind="current_state", valid_until=clock.now() + timedelta(seconds=1))
    restricted = fact(k, hidden, "只在记录中保留")
    k.memory.revise(
        restricted["id"],
        MemoryEdit(
            expected_revision=1,
            use_scope=["@self"],
            disclosure_scope=["@self"],
            allow_wider_sharing=True,
        ),
    )
    clock.advance(seconds=2)
    actor = open_turn(k, chat, "现在什么时候")
    prompt = k.context.build(k.activities.get(actor))
    visible = "\n".join(m.content for m in prompt)
    assert "改为周六" in visible and "原定周五" not in visible
    assert "门口停车" not in visible and "只在记录中保留" not in visible
    for ref in (timed, hidden):
        with pytest.raises(NotFound):
            k.history.read(actor, ref)
        assert ref not in k.memory.source_references(actor)


def test_unstructured_correction_and_promise_remain_in_order_among_old_sources(kernel):
    k = kernel
    chat = k.chat.create()["id"]
    (earlier,) = reviewed(k, chat, ["约定在周五去看星图"])
    promise = sent(k, chat, "我答应把指南带上")
    (correction,) = reviewed(k, chat, ["改到周六，原来的时间取消"])
    reviewed(k, chat, [f"午饭记录 {i}" for i in range(64)])
    for i in range(25):
        sent(k, chat, f"日常答复 {i}")
    actor = open_turn(k, chat, "还记得星图吗")
    prompt = k.context.build(k.activities.get(actor))
    archived = json.loads(
        next(m.content for m in prompt if m.content.startswith(HISTORY_HEADER)).split("\n", 1)[1]
    )
    refs = [item["source_ref"] for item in archived["items"]]
    assert refs.index(earlier) < refs.index(promise) < refs.index(correction)
    assert archived["more"] and not k.memory.references(actor)


def test_one_source_with_many_facts_and_long_correction_can_be_read_in_full(kernel):
    k = kernel
    chat = k.chat.create()["id"]
    (ref,) = reviewed(k, chat, ["一封确认函包含多条约定"])
    facts = [fact(k, ref, f"第 {i} 条约定") for i in range(9)]
    long = "生效条件。" * 1100 + "以最终确认为准"
    k.memory.revise(facts[0]["id"], MemoryEdit(expected_revision=1, content=long))
    actor = open_turn(k, chat)
    page, contents = 0, {}
    while page is not None:
        offset = 0
        while offset is not None:
            result = k.history.read(actor, ref, offset, page)
            for item in result["current_memories"]:
                key = item["id"]
                contents[key] = contents.get(key, "") + item["content"]
            offset = result["next_offset"]
        page = result["next_fact_offset"]
    assert contents == {f["id"]: long if f == facts[0] else f["content"] for f in facts}


async def test_short_request_keeps_unoffered_history_tools_out_of_execution(kernel):
    chat = kernel.chat.create()["id"]
    message(kernel, chat, "你好")
    provider = ScriptedProvider(invoke("history__search", {"query": "你好"}), answer("你好"))
    model(kernel, provider)
    turn = await kernel.scheduler.step()
    assert turn["result"]["status"] == "completed", turn
    assert all(not any(t.name.startswith("history__") for t in r.tools) for r in provider.requests)
    assert "未在当前请求中提供" in provider.requests[-1].messages[-1].content
    assert not kernel.db.rows("SELECT 1 FROM tool_calls")


async def test_archive_only_fact_is_refreshed_in_place_when_model_is_in_flight(kernel):
    k = kernel
    chat = k.chat.create()["id"]
    (source,) = reviewed(k, chat, ["代号 ORCHID 的交付约定是周五"])
    record = fact(k, source, "日期是周五")
    reviewed(k, chat, [f"日常消息 {i}" for i in range(49)])
    message(k, chat, "ORCHID")

    async def correct():
        k.memory.revise(record["id"], MemoryEdit(expected_revision=1, content="日期改为周六"))
        return answer("周五的失效草稿")

    provider = ScriptedProvider(correct, answer("更正后是周六"))
    model(k, provider)
    turn = await k.scheduler.step()
    assert turn["result"]["status"] == "completed", turn
    assert "周五" in json.dumps(section(provider.requests[0]), ensure_ascii=False)
    refreshed = json.dumps(section(provider.requests[1]), ensure_ascii=False)
    assert "周六" in refreshed and "周五" not in refreshed
    assert len(provider.requests) == 2
    actor = turn["activity_id"]
    assert {c["activity_id"] for c in k.models.calls()} == {actor}
    assert k.activities.get(actor)["checkpoint"]["agent"]["context_refreshes"] == 1
    assert [d["payload"]["text"] for d in k.outbox.list()] == ["更正后是周六"]


def test_unavailable_deliveries_and_sleep_cannot_be_read_as_archive(kernel, clock):
    k = kernel
    chat = k.chat.create()["id"]
    source_actor = open_turn(k, chat, "旧原话")
    draft = k.outbox.enqueue("old", chat, {"text": "旧回复材料"}, activity_id=source_actor)
    k.chat.deliver()
    k.memory.invalidate_context(source_actor, "旧材料已遗忘")
    actor = open_turn(k, chat, "新的提问")
    assert not k.history.find(actor, "旧回复材料")["items"]
    assert "delivery:" + draft["id"] not in k.memory.source_references(actor)
    with pytest.raises(NotFound):
        k.history.read(actor, "delivery:" + draft["id"])
    k.memory.invalidate_context(actor, "当前资料已清理")
    with pytest.raises(ContextInvalidated):
        k.history.find(actor, "提问")
    sleep_at = clock.now() + timedelta(hours=1)
    sleepy = Kernel(k.db.path.parent / "sleepy", clock)
    try:
        chat = sleepy.chat.create()["id"]
        sleepy.lifecycle.request_sleep(
            SleepRequest(earliest_wake_at=sleep_at, latest_wake_at=sleep_at)
        )
        ref = message(sleepy, chat, "睡眠期间的秘密")
        with pytest.raises(AdmissionDenied):
            sleepy.history.read("missing", "event:" + ref)
        assert not sleepy.db.rows("SELECT * FROM activity_sources") and not sleepy.models.calls()
    finally:
        sleepy.close()
