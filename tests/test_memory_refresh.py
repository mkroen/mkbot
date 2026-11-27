from datetime import timedelta

import pytest
from test_budget_renewal import grant
from test_internal_chat import model
from test_memory_review import resolution
from test_model_gateway import ScriptedProvider, answer

from mkbot.channels.internal import ChatMessage
from mkbot.domain.errors import AdmissionDenied, ContextInvalidated, StaleMemoryContext
from mkbot.domain.models import ActivityRequest, ReviewDecision, StrictModel
from mkbot.memory.contracts import ManualMemory, MemoryEdit, MemoryProposal
from mkbot.memory.review import ReviewRequest
from mkbot.models.contracts import ModelReply, ProviderError, ToolCall
from mkbot.plugins.contracts import Manifest, Plugin, Tool, ToolResult
from mkbot.runtime.kernel import Kernel
from mkbot.runtime.recovery import WorkResolution


def chat_with_deadline(k, *, expires=None):
    chat = k.chat.create()["id"]
    record = k.memory.create_manual(
        ManualMemory(
            kind="current_state" if expires else "fact",
            subjects=["self"],
            content="交稿日期是周五",
            scope=[chat],
            valid_until=expires,
        )
    )
    k.chat.send(chat, ChatMessage(request_id="deadline", text="请确认交稿日期"))
    return chat, record


def correct(k, record):
    return k.memory.revise(
        record["id"], MemoryEdit(expected_revision=record["revision"], content="交稿日期是周六")
    )


def final_draft(k, chat):
    return next(
        row
        for row in k.outbox.list()
        if row["conversation_id"] == chat and row["status"] == "pending"
    )


@pytest.mark.parametrize("change_at", ["model", "tool", "unknown_tool"])
async def test_correction_during_execution_keeps_one_receipt_and_original_root(kernel, change_at):
    chat, memory = chat_with_deadline(kernel)
    executions = []

    async def check(context, args):
        executions.append(context.activity_id)
        if change_at != "model":
            correct(kernel, memory)
        if change_at == "unknown_tool":
            context._memory.assert_context(context.activity_id)
        return ToolResult(data={"ticket": "received-once"})

    kernel.plugins.register(
        Plugin(
            Manifest(id="ticket", name="回执", description="记录一次确认", version="1"),
            (
                Tool(
                    "check", "确认", StrictModel, check, effect="external", evidence_kind="artifact"
                ),
            ),
        )
    )

    async def late_reply():
        correct(kernel, memory)
        return answer("过时回复")

    steps = [ModelReply(tool_calls=[ToolCall(id="check", name="ticket__check", arguments={})])]
    if change_at == "model":
        steps.append(late_reply)
        steps.append(
            ModelReply(tool_calls=[ToolCall(id="new-key", name="ticket__check", arguments={})])
        )
    provider = ScriptedProvider(*steps, answer("周六交稿"))
    model(kernel, provider)
    turn = await kernel.scheduler.step()
    activity_id = turn["activity_id"]
    if change_at == "unknown_tool":
        assert turn["result"]["status"] == "blocked"
        work = kernel.lifecycle.state()["work"][0]
        with pytest.raises(AdmissionDenied):
            await kernel.agent.run(activity_id)
        resolved = kernel.recovery.resolve(
            work["id"],
            WorkResolution(
                outcome="succeeded",
                detail="核对原单据",
                tool_result=ToolResult(data={"ticket": "received-once"}),
            ),
        )
        assert resolved["context_valid"]
        kernel.scheduler.resume(activity_id)
        kernel.clock.advance(seconds=2)
        turn = await kernel.scheduler.step()
    assert turn["result"]["status"] == "completed", turn
    assert turn["activity_id"] == activity_id
    assert executions == [activity_id]
    texts = "\n".join(m.content for m in provider.requests[-1].messages)
    assert "交稿日期是周六" in texts and "交稿日期是周五" not in texts
    assert "received-once" in texts and "过时回复" not in texts
    assert [
        m["text"] for m in kernel.chat.snapshot(chat)["messages"] if m["role"] == "assistant"
    ] == ["周六交稿"]
    saved = kernel.activities.get(activity_id)
    assert (
        saved["root_id"] == activity_id and saved["checkpoint"]["agent"]["context_refreshes"] == 1
    )
    if change_at == "model":
        obsolete = [r for r in kernel.models.calls() if r["status"] == "invalidated"]
        assert len(obsolete) == 1 and obsolete[0]["calculated_micro_usd"] == 20
        assert any("original_call_id" in m.content for m in provider.requests[-1].messages)
    assert kernel.db.rows(
        "SELECT revision FROM memory_selection_history WHERE activity_id=? AND memory_id=?",
        (activity_id, memory["id"]),
    ) == [{"revision": 1}]


@pytest.mark.parametrize("change", ["correct", "expire"])
async def test_completed_unsent_reply_resumes_after_restart_on_original_lease(
    tmp_path, clock, change
):
    directory = tmp_path / "instance"
    first = Kernel(directory, clock)
    try:
        chat, memory = chat_with_deadline(first, expires=clock.now() + timedelta(minutes=1))
        model(first, ScriptedProvider(answer("旧草稿")))
        activity_id = first.scheduler._claim_batch(chat)
        assert (await first.agent.run(activity_id))["status"] == "completed"
        draft = final_draft(first, chat)
        if change == "correct":
            correct(first, memory)
        else:
            clock.advance(seconds=61)
    finally:
        first.close()
    second = Kernel(directory, clock)
    try:
        provider = ScriptedProvider(answer("更新后的回复"))
        second.models.register("primary", provider)
        turn = await second.scheduler.step()
        assert turn["activity_id"] == activity_id and turn["result"]["status"] == "completed", turn
        assert second.outbox.get(draft["id"])["status"] == "cancelled"
        assert second.outbox.get(draft["id"])["payload"] == {}
        sent = [d for d in second.outbox.list() if d["status"] == "sent"]
        assert len(sent) == 1 and sent[0]["activity_id"] == activity_id
        assert sent[0]["payload"]["text"] == "更新后的回复"
        assert second.activities.get(activity_id)["steps"] == 4
        assert second.db.rows("SELECT * FROM inbox_leases") == []
        assert len(provider.requests) == 1 and len(second.models.calls()) == 2
        assert not any("旧草稿" in m.content for m in provider.requests[0].messages)
    finally:
        second.close()


@pytest.mark.parametrize("stop", ["new_event", "expired", "sending", "unknown", "sent"])
async def test_obsolete_or_unconfirmed_delivery_is_never_reissued(kernel, clock, stop):
    chat, memory = chat_with_deadline(kernel)
    provider = ScriptedProvider(answer("原草稿"))
    model(kernel, provider)
    activity_id = kernel.scheduler._claim_batch(chat)
    await kernel.agent.run(activity_id)
    draft = final_draft(kernel, chat)
    if stop == "new_event":
        kernel.chat.send(chat, ChatMessage(request_id="later", text="计划有变"))
    elif stop == "expired":
        clock.advance(seconds=(kernel.scheduler.settings().max_message_age_hours + 1) * 3600)
    else:
        kernel.outbox.claim(draft["id"])
        if stop == "unknown":
            kernel.outbox.settle(draft["id"], "unknown")
        elif stop == "sent":
            kernel.outbox.settle(draft["id"], "sent", receipt={"id": "confirmed-original"})
    correct(kernel, memory)
    expected = "cancelled" if stop in ("new_event", "expired") else stop
    assert kernel.outbox.get(draft["id"])["status"] == expected
    assert kernel.activities.get(activity_id)["status"] == "completed"
    assert kernel.scheduler.jobs()[0]["status"] == "done"
    assert kernel.db.rows("SELECT * FROM inbox_leases") == []
    assert len(provider.requests) == len(kernel.outbox.list()) == 1


@pytest.mark.parametrize("interruption", ["finish", "refresh"])
async def test_interrupted_chat_rebuilds_once_with_the_persisted_revision(
    tmp_path, clock, monkeypatch, interruption
):
    directory = tmp_path / "interrupted"
    first = Kernel(directory, clock)
    try:
        chat, memory = chat_with_deadline(first)
        model(first, ScriptedProvider(answer("旧草稿")))
        actor = first.scheduler._claim_batch(chat)

        class PowerLoss(BaseException):
            pass

        def interrupt(*args):
            raise PowerLoss()

        if interruption == "finish":
            monkeypatch.setattr(first.activities, "transition_in", interrupt)
            with pytest.raises(PowerLoss):
                await first.agent.run(actor)
            assert first.activities.get(actor)["checkpoint"]["agent"]["result"] is None
            correct(first, memory)
        else:
            await first.agent.run(actor)
            correct(first, memory)
            monkeypatch.setattr(first.agent, "_finish_refresh", interrupt)
            with pytest.raises(PowerLoss):
                await first.agent.run(actor)
            saved = first.activities.get(actor)["checkpoint"]["agent"]
            assert saved["refresh_pending"] and saved["refresh_memory_ids"] == [memory["id"]]
        assert first.outbox.list()[0]["status"] == "cancelled"
    finally:
        first.close()

    second = Kernel(directory, clock)
    try:
        provider = ScriptedProvider(answer("更新的交期"))
        second.models.register("primary", provider)
        assert (await second.agent.run(actor))["status"] == "completed"
        second.chat.deliver()
        assert len(provider.requests) == 1 and len(second.models.calls()) == 2
        messages = "\n".join(m.content for m in provider.requests[0].messages)
        assert "交稿日期是周六" in messages and "旧草稿" not in messages
        stored = second.activities.get(actor)
        assert (
            stored["root_id"] == actor and stored["checkpoint"]["agent"]["context_refreshes"] == 1
        )
        assert [
            m["text"] for m in second.chat.snapshot(chat)["messages"] if m["role"] == "assistant"
        ] == ["更新的交期"]
    finally:
        second.close()


@pytest.mark.parametrize("change", ["forget", "narrow"])
async def test_retired_inputs_reach_plugin_copies_derived_facts_and_diagnostics(
    kernel, clock, change
):
    chat, old = chat_with_deadline(kernel, expires=clock.now() + timedelta(minutes=1))

    async def expire_then_reply():
        clock.advance(seconds=61)
        return answer("过期依据")

    write = ToolCall(
        id="write", name="notebook__write", arguments={"key": "record", "text": "观察已处理"}
    )
    provider = ScriptedProvider(expire_then_reply, ModelReply(tool_calls=[write]), answer("已更新"))
    model(kernel, provider)
    owner = (await kernel.scheduler.step())["activity_id"]
    assert kernel.memory.references(owner) == []
    reader = kernel.activities.create(
        ActivityRequest(kind="chat", goal="读取笔记", conversation_id=chat)
    )["id"]
    kernel.activities.claim(reader)
    read = await kernel.plugins.execute(
        reader, "read", ToolCall(id="read", name="notebook__read", arguments={"key": "record"})
    )
    assert read.data["note"]["text"] == "观察已处理"
    public = kernel.memory.operator_source("茶产地的独立资料", scope=["*"])
    child = kernel.memory.propose(
        MemoryProposal(
            kind="fact", subjects=["self"], content="独立的新资料", source_refs=[public]
        ),
        activity_id=reader,
    )
    assert child["evidence_refs"] == [public] and child["valid_until"] is None
    assert child["disclosure_scope"] == [chat]
    assert kernel.db.rows(
        "SELECT kind FROM memory_derivations WHERE parent_id=? AND child_id=?",
        (old["id"], child["id"]),
    ) == [{"kind": "scope"}]
    await kernel.plugins.execute(
        reader, "copy", write.model_copy(update={"arguments": {"key": "copy", "text": "副本"}})
    )
    draft = kernel.outbox.enqueue("new-draft", chat, {"text": "草稿"}, activity_id=reader)
    if change == "forget":
        kernel.memory.forget(old["id"], 1)
        assert kernel.memory.get(child["id"])["status"] == "forgotten"
    else:
        kernel.memory.revise(
            old["id"],
            MemoryEdit(expected_revision=1, disclosure_scope=["@self"], allow_wider_sharing=True),
        )
    for activity in (reader, owner):
        with pytest.raises(ContextInvalidated) as denied:
            kernel.memory.assert_context(activity)
        assert not isinstance(denied.value, StaleMemoryContext)
    assert kernel.db.rows("SELECT * FROM plugin_values") == []
    assert kernel.outbox.get(draft["id"])["payload"] == {}
    assert all(
        row["status"] == "redacted"
        for row in kernel.db.rows("SELECT status FROM model_input_snapshots")
    )


async def test_unknown_model_settles_original_cost_then_refreshes_without_using_old_reply(kernel):
    chat, memory = chat_with_deadline(kernel)
    provider = ScriptedProvider(ProviderError("timeout"), answer("周六交稿"))
    model(kernel, provider)
    first = await kernel.scheduler.step()
    actor = first["activity_id"]
    assert first["result"]["status"] == "blocked"
    correct(kernel, memory)
    work = kernel.lifecycle.state()["work"][0]
    assert kernel.diagnostics.activity(actor)["diagnosis"]["code"] == "unknown_result"
    reconciled = kernel.recovery.resolve(
        work["id"],
        WorkResolution(
            outcome="succeeded", detail="原供应商回执", model_reply=answer("周五的旧决定")
        ),
    )
    assert not reconciled["context_valid"]
    old = kernel.models.calls()[0]
    assert old["status"] == "invalidated" and old["calculated_micro_usd"] == 20
    kernel.scheduler.resume(actor)
    kernel.clock.advance(seconds=2)
    turn = await kernel.scheduler.step()
    assert turn["activity_id"] == actor and turn["result"]["status"] == "completed"
    assert len(provider.requests) == 2
    assert [
        m["text"] for m in kernel.chat.snapshot(chat)["messages"] if m["role"] == "assistant"
    ] == ["周六交稿"]


async def test_refresh_budget_hold_can_be_renewed_without_losing_steps_or_scope(kernel):
    chat, memory = chat_with_deadline(kernel)
    cfg = kernel.config.get("execution")
    kernel.config.put("execution", cfg["content"] | {"max_context_refreshes": 0}, cfg["revision"])

    async def changed():
        correct(kernel, memory)
        return answer("旧草稿")

    provider = ScriptedProvider(changed, answer("新回复"))
    model(kernel, provider)
    first = await kernel.scheduler.step()
    actor = first["activity_id"]
    diag = kernel.diagnostics.activity(actor)
    assert (
        diag["diagnosis"]["code"] == "budget_blocked"
        and diag["last_budget_block"]["metric"] == "context_refreshes"
    )
    assert kernel.activities.get(actor)["steps"] == 1
    grant(kernel, actor, context_refreshes=1)
    kernel.scheduler.resume(actor)
    kernel.clock.advance(seconds=2)
    result = await kernel.scheduler.step()
    assert result["activity_id"] == actor and result["result"]["status"] == "completed"
    usage = kernel.root_budgets.inspect(actor)["metrics"]
    assert usage["context_refreshes"]["used"] == 1 and usage["steps"]["used"] == 3
    assert kernel.chat.snapshot(chat)["messages"][-1]["text"] == "新回复"


async def test_manual_review_in_completion_window_preserves_the_other_decision(kernel, monkeypatch):
    chat, memory = chat_with_deadline(kernel)
    model(kernel, ScriptedProvider(answer("已生成的旧回复")))
    actor = kernel.scheduler._claim_batch(chat)
    monkeypatch.setattr(kernel.scheduler, "finish", lambda _: None)
    assert (await kernel.agent.run(actor))["status"] == "completed"
    triggers = kernel.activities.get(actor)["trigger_event_ids"]
    kernel.inbox.resolve(
        ReviewDecision(event_ids=triggers, decision="no_reply", reason="用户已撤回")
    )
    correct(kernel, memory)
    assert kernel.activities.get(actor)["status"] == "completed"
    assert kernel.diagnostics.activity(actor)["diagnosis"]["code"] == "reply_withdrawn"
    assert kernel.inbox.list()[0]["reason"] == "用户已撤回"
    assert not kernel.db.rows("SELECT * FROM inbox_leases")
    assert (await kernel.scheduler.step())["status"] == "waiting"
    assert kernel.outbox.list()[0]["status"] == "cancelled"


async def test_new_message_between_requeue_and_execution_does_not_regenerate_old_reply(kernel):
    chat, memory = chat_with_deadline(kernel)
    provider = ScriptedProvider(answer("周五交稿"), answer("收到新请求"))
    model(kernel, provider)
    actor = kernel.scheduler._claim_batch(chat)
    await kernel.agent.run(actor)
    correct(kernel, memory)
    assert kernel.activities.get(actor)["status"] == "paused"
    kernel.chat.send(chat, ChatMessage(request_id="new", text="先暂停交稿"))
    first = await kernel.scheduler.step()
    assert first["activity_id"] == actor and first["result"]["status"] == "paused"
    assert "更新来信" in first["result"]["reason"]
    assert len(provider.requests) == 1
    kernel.clock.advance(seconds=3)
    second = await kernel.scheduler.step()
    assert second["activity_id"] != actor and second["result"]["status"] == "completed"
    assert [
        m["text"] for m in kernel.chat.snapshot(chat)["messages"] if m["role"] == "assistant"
    ] == ["收到新请求"]


@pytest.mark.parametrize("scope_matches", [True, False])
async def test_replacement_is_found_even_when_words_change_and_only_for_eligible_audience(
    kernel, scope_matches
):
    chat = kernel.chat.create()["id"]
    old = kernel.memory.create_manual(
        ManualMemory(kind="fact", subjects=["designer"], content="amber", scope=[chat])
    )

    async def replace():
        scope = [chat] if scope_matches else ["@self"]
        source = kernel.memory.operator_source("violet", scope=scope)
        kernel.memory.propose(
            MemoryProposal(
                kind="fact",
                subjects=["designer"],
                content="violet",
                source_refs=[source],
                supersedes=old["id"],
                expected_revision=1,
            ),
            operator=True,
        )
        return answer("旧结论")

    provider = ScriptedProvider(replace, answer("重新评估完成"))
    model(kernel, provider)
    kernel.chat.send(chat, ChatMessage(request_id="color", text="amber"))
    turn = await kernel.scheduler.step()
    assert turn["result"]["status"] == "completed"
    assert "amber" in provider.requests[0].messages[-1].content
    assert any("violet" in m.content for m in provider.requests[-1].messages) == scope_matches
    assert kernel.db.rows("SELECT memory_id FROM memory_selection_history") == [
        {"memory_id": old["id"]}
    ]


async def test_review_replacement_recovers_readers_without_erasing_original_receipts(kernel):
    chat, old = chat_with_deadline(kernel)

    async def replace():
        newer = kernel.memory.create_manual(
            ManualMemory(kind="fact", subjects=["self"], content="周六", scope=[chat])
        )
        review = kernel.memory_review.create(
            ReviewRequest(
                existing_id=old["id"],
                existing_revision=1,
                candidate_id=newer["id"],
                candidate_revision=1,
                relation="update",
                reason="核对交期",
            )
        )
        kernel.memory_review.resolve(review["id"], resolution(review, "replace"))
        return answer("旧结论")

    provider = ScriptedProvider(replace, answer("已更新"))
    model(kernel, provider)
    turn = await kernel.scheduler.step()
    assert turn["result"]["status"] == "completed" and len(provider.requests) == 2
    assert kernel.memory.get(old["id"])["status"] == "superseded"
    assert any("周六" in m.content for m in provider.requests[-1].messages)
    assert not kernel.db.rows("SELECT * FROM context_invalidations")
