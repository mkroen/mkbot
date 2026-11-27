import json
import sys
from contextlib import closing
from datetime import timedelta
from types import SimpleNamespace

import pytest
from test_budget_renewal import grant
from test_config_versions import route
from test_conversation_history import invoke
from test_memory import activity, event, remember
from test_memory_refresh import chat_with_deadline, correct
from test_model_gateway import MESSAGES, ScriptedProvider, answer, configured
from test_plugin_lifecycle import switch
from test_reading import last_tool, send
from test_scheduler import setting
from test_skill_discovery import open_card

from mkbot.domain.errors import BudgetExceeded, ContextInvalidated
from mkbot.domain.models import ActivityRequest, StrictModel
from mkbot.models.contracts import (
    MAX_MESSAGES,
    Message,
    ModelInputTooLarge,
    ModelReply,
    ModelUnavailable,
    ProviderError,
    ToolCall,
    Usage,
)
from mkbot.plugins.contracts import Manifest, Plugin, Tool, ToolResult
from mkbot.runtime.clock import timestamp
from mkbot.runtime.kernel import Kernel
from mkbot.runtime.tool_history import HISTORY_HEADER, ReceiptRead, complete_exchanges


class Page(StrictModel):
    page: int


def page_plugin(reads, *, effect="read_only", text_repetitions=9500):
    async def read(ctx, args):
        reads.append(args.page)
        return ToolResult(
            data={"page": args.page, "text": "资料" * text_repetitions + f"第{args.page}页末尾"}
        )

    return Plugin(
        Manifest(id="fixturepages", name="验收资料", version="1", description="按页读取资料"),
        (Tool("read", "读取一页资料", Page, read, effect=effect, evidence_kind="observation"),),
        on_demand=True,
    )


@pytest.fixture
def installed_pages(tmp_path, monkeypatch):
    reads = []
    pages = page_plugin(reads)
    distribution = tmp_path / "fixturepages-1.dist-info"
    distribution.mkdir()
    (distribution / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: fixturepages\nVersion: 1\n"
    )
    (distribution / "entry_points.txt").write_text(
        "[mkbot.plugins]\nfixturepages = fixture_pages_b08:build\n"
    )
    monkeypatch.setitem(sys.modules, "fixture_pages_b08", SimpleNamespace(build=lambda: pages))
    monkeypatch.syspath_prepend(str(tmp_path))
    return reads


@pytest.mark.parametrize("error", ["rate_limit", "unavailable"])
async def test_compaction_keeps_receipts_retry_identity_and_budget_when_rerouting(
    tmp_path, clock, installed_pages, error
):
    path = tmp_path / "reading"
    reads = installed_pages

    async def choose():
        return open_card(primary, "fixturepages")

    primary = ScriptedProvider(
        invoke("skills__search", {"query": "fixturepages"}),
        choose,
        *(invoke("fixturepages__read", {"page": n}) for n in range(1, 5)),
        ProviderError(error, retry_after_seconds=75, usage=Usage(input_tokens=7, output_tokens=0)),
    )
    with closing(Kernel(path, clock)) as k:
        switch(k, "fixturepages", True)
        k.models.register("primary", primary)
        setting(k, "execution", max_steps=40)
        setting(
            k, "models", roles=route("primary"), root_call_limit=10, root_limit_micro_usd=5_000_000
        )
        chat = k.chat.create()["id"]
        send(k, chat, "请连续读到第五页，核实第一页结尾，再回复我。")
        result = await k.scheduler.step()
        actor = result["activity_id"]
        assert result["result"]["status"] == "waiting", result
        assert reads == [1, 2, 3, 4] and not k.outbox.list()
        failed = k.models.calls()[0]
        assert failed["error_kind"] == error and failed["attempt"] == 1
        wait_until = timestamp(clock.now() + timedelta(seconds=75))
        assert failed["retry_at"] == wait_until
        original = k.root_budgets.inspect(actor)
        assert original["metrics"]["model_attempts"]["used"] == 7
        assert original["model_failures"] == {"failed": 1, "unknown": 0, "retry_at": wait_until}
        progress_sql = "SELECT fingerprint,occurrences FROM run_progress WHERE root_id=?"
        progress = k.db.rows(progress_sql, (actor,))
        assert len(progress) >= 4
        report = k.diagnostics.call(failed["id"])["input"]
        assert any(s["kind"] == "compacted_tools" for s in report["sections"])
        old_page = k.db.rows(
            "SELECT id FROM tool_calls WHERE activity_id=? AND tool=? ORDER BY rowid",
            (actor, "fixturepages__read"),
        )[0]["id"]
        assert old_page in "".join(m.content for m in primary.requests[-1].messages)

    async def verify_original():
        result = last_tool(backup)
        assert "第1页末尾" in result["data"]["excerpt"]
        return answer("已读到第五页，第一页末尾是「第1页末尾」。")

    with closing(Kernel(path, clock)) as k:
        name = k.plugins.receipt_reader + "__read"
        backup = ScriptedProvider(
            invoke("fixturepages__read", {"page": 5}),
            invoke(name, {"call_id": old_page, "offset": 18500}),
            verify_original,
        )
        k.models.register("backup", backup)
        setting(k, "models", roles=route("backup"), root_call_limit=100)
        revision = k.config.get("models")["revision"]
        k.scheduler.resume(actor, models_revision=revision)
        clock.advance(seconds=74)
        await k.scheduler.step()
        assert not backup.requests and reads == [1, 2, 3, 4]
        clock.advance(seconds=1)
        assert (await k.scheduler.step())["result"]["status"] == "completed"
        assert reads == [1, 2, 3, 4, 5], k.db.rows(
            "SELECT tool,status,substr(result,1,100) AS detail FROM tool_calls ORDER BY rowid"
        )
        assert [
            m["text"] for m in k.chat.snapshot(chat)["messages"] if m["role"] == "assistant"
        ] == ["已读到第五页，第一页末尾是「第1页末尾」。"]
        retry = k.db.rows(
            "SELECT attempt,fingerprint,request_key,provider FROM model_calls WHERE "
            "request_key=? ORDER BY attempt",
            (failed["request_key"],),
        )
        assert [row["attempt"] for row in retry] == [1, 2]
        assert [row["provider"] for row in retry] == ["primary", "backup"]
        assert retry[0]["fingerprint"] == retry[1]["fingerprint"]
        assert primary.requests[-1].messages == backup.requests[0].messages
        view = k.root_budgets.inspect(actor)
        assert (
            view["limits"] == original["limits"] and view["metrics"]["model_attempts"]["used"] == 10
        )
        assert view["model_failures"] == {"failed": 1, "unknown": 0, "retry_at": None}
        assert view["metrics"]["context_refreshes"]["used"] == 0
        completed = k.db.rows(progress_sql, (actor,))
        assert all(row in completed for row in progress) and len(completed) > len(progress)
        assert view["metrics"]["micro_usd"]["used"] == sum(
            row["calculated_micro_usd"] for row in k.models.calls()
        )
        child = k.activities.create(ActivityRequest(kind="task", goal="后续核对", parent_id=actor))[
            "id"
        ]
        k.activities.claim(child)
        with pytest.raises(BudgetExceeded):
            await k.models.call(child, "independent", "planner", MESSAGES)
        assert len(backup.requests) == 3


@pytest.mark.parametrize("revise", [False, True])
async def test_restart_after_compaction_before_dispatch_uses_confirmed_pages_and_current_memory(
    tmp_path, clock, monkeypatch, installed_pages, revise
):
    path = tmp_path / "instance"

    async def choose():
        return open_card(primary, "fixturepages")

    primary = ScriptedProvider(
        invoke("skills__search", {"query": "fixturepages"}),
        choose,
        *(invoke("fixturepages__read", {"page": n}) for n in range(1, 5)),
    )
    with closing(Kernel(path, clock)) as k:
        switch(k, "fixturepages", True)
        k.models.register("primary", primary)
        setting(k, "execution", max_steps=40)
        setting(k, "models", roles=route("primary"), root_limit_micro_usd=5_000_000)
        chat, memory = chat_with_deadline(k)
        dispatch = k.models.call

        async def crash_after_checkpoint(activity_id, key, role, messages, **kwargs):
            if any(m.content.startswith(HISTORY_HEADER) for m in messages):
                raise SystemExit("压缩已保存，下一请求尚未发出")
            return await dispatch(activity_id, key, role, messages, **kwargs)

        monkeypatch.setattr(k.models, "call", crash_after_checkpoint)
        with pytest.raises(SystemExit, match="下一请求尚未发出"):
            await k.scheduler.step()
        actor = k.scheduler.jobs()[0]["activity_id"]
        state = k.activities.get(actor)["checkpoint"]["agent"]
        assert state["tool_compaction"]["receipts"] == 4
        assert len(k.models.calls()) == len(primary.requests) == 6
        assert not k.outbox.list()
        first_receipt = k.tool_history.read(actor, ReceiptRead()).data["receipts"][0]["call_id"]
        steps = k.root_budgets.inspect(actor)["metrics"]["steps"]["used"]

    with closing(Kernel(path, clock)) as k:
        if revise:
            correct(k, memory)
        current = "交稿日期是周六" if revise else "交稿日期是周五"
        restarted = ScriptedProvider(invoke("fixturepages__read", {"page": 5}), answer(current))
        k.models.register("primary", restarted)
        clock.advance(seconds=k.scheduler.settings().dispatch_interval_seconds)
        turn = await k.scheduler.step()
        assert turn.get("activity_id") == actor and turn["result"]["status"] == "completed", turn
        assert installed_pages == [1, 2, 3, 4, 5]
        messages = restarted.requests[0].messages
        assert any(
            m.content.startswith(HISTORY_HEADER) and first_receipt in m.content for m in messages
        )
        prompt = "\n".join(m.content for m in messages)
        assert current in prompt and (not revise or "交稿日期是周五" not in prompt)
        original = k.tool_history.read(actor, ReceiptRead(call_id=first_receipt, offset=18500))
        assert "第1页末尾" in original.data["excerpt"]
        assert [
            m["text"] for m in k.chat.snapshot(chat)["messages"] if m["role"] == "assistant"
        ] == [current]
        assert len(k.models.calls()) == 8
        metrics = k.root_budgets.inspect(actor)["metrics"]
        assert metrics["context_refreshes"]["used"] == int(revise)
        assert metrics["steps"]["used"] > steps


async def test_root_backoff_applies_to_child_and_survives_a_new_provider(kernel, clock):
    k = kernel
    p = ScriptedProvider(ProviderError("unavailable", retry_after_seconds=45))
    actor = configured(k, p, circuit_threshold=20)
    with pytest.raises(ModelUnavailable):
        await k.models.call(actor, "parent", "planner", MESSAGES)
    replacement = ScriptedProvider(answer(), answer())
    k.models.register("new", replacement)
    setting(k, "models", roles=route("new"))
    child = k.activities.create(
        ActivityRequest(kind="task", goal="继续同一根任务", parent_id=actor)
    )["id"]
    k.activities.claim(child)
    with pytest.raises(ModelUnavailable) as wait:
        await k.models.call(child, "different-key", "planner", MESSAGES)
    assert wait.value.retry_at == timestamp(clock.now() + timedelta(seconds=45))
    assert not replacement.requests
    other = k.activities.create(ActivityRequest(kind="task", goal="独立任务"))["id"]
    k.activities.claim(other)
    await k.models.call(other, "real-independent", "planner", MESSAGES)
    clock.advance(seconds=45)
    await k.models.call(child, "different-key", "planner", MESSAGES)
    assert (
        len(replacement.requests) == 2
        and k.root_budgets.inspect(actor)["model_failures"]["failed"] == 1
    )


async def test_parallel_receipts_are_pageable_scoped_and_external_actions_are_not_repeated(
    kernel, clock
):
    k = kernel
    calls = []
    k.plugins.register(page_plugin(calls, effect="external"))
    foreign = k.activities.create(ActivityRequest(kind="task", goal="另一项工作"))["id"]
    k.activities.claim(foreign)
    await k.plugins.execute(
        foreign,
        f"{foreign}:tool:0:0",
        ToolCall(
            id="private",
            name="notebook__write",
            arguments={"key": "draft", "text": "另一活动的私密笔记"},
        ),
    )
    foreign_id = k.db.rows("SELECT id FROM tool_calls WHERE activity_id=?", (foreign,))[0]["id"]
    k.activities.transition(foreign, "paused")
    source = event(k, clock, text="用于验收的读页约定")
    memory = remember(k, source, text="用于验收的读页约定")
    name = k.plugins.receipt_reader + "__read"

    async def choose():
        return open_card(provider, "fixturepages")

    async def list_first():
        messages = provider.requests[-1].messages
        assert not any(m.role == "tool" for m in messages)
        summary = json.loads(
            next(m.content for m in messages if m.content.startswith(HISTORY_HEADER)).split(
                "\n", 1
            )[1]
        )
        assert summary["total_receipts"] == 10 and summary["start"] == 2
        assert name in {t.name for t in provider.requests[-1].tools}
        return invoke(name, {})

    async def list_last():
        page = last_tool(provider)["data"]
        assert len(page["receipts"]) == 8 and page["next_offset"] == 8
        assert json.loads(page["receipts"][0]["arguments_excerpt"]) == {"page": 1}
        return invoke(name, {"offset": page["next_offset"]})

    async def unauthorized():
        page = last_tool(provider)["data"]
        assert len(page["receipts"]) == 2 and page["next_offset"] is None
        assert json.loads(page["receipts"][-1]["arguments_excerpt"]) == {"page": 10}
        return invoke(name, {"call_id": foreign_id})

    async def repeated():
        failed = last_tool(provider)
        assert not failed["ok"] and "私密笔记" not in json.dumps(failed, ensure_ascii=False)
        return invoke("fixturepages__read", {"page": 1})

    async def finish():
        assert last_tool(provider)["data"]["already_executed"]
        return answer("十份原回执已核对")

    multi = ModelReply(
        tool_calls=[
            ToolCall(id=f"page-{i}", name="fixturepages__read", arguments={"page": i})
            for i in range(1, 11)
        ],
        usage=Usage(input_tokens=8, output_tokens=4),
    )
    provider = ScriptedProvider(
        invoke("skills__search", {"query": "fixturepages"}),
        choose,
        multi,
        list_first,
        list_last,
        unauthorized,
        repeated,
        finish,
    )
    setting(k, "execution", max_steps=40)
    configured(k, provider, root_limit_micro_usd=5_000_000)
    actor = activity(k, triggers=[source])
    k.memory.select_refs(actor, [{"id": memory["id"], "revision": memory["revision"]}])
    result = await k.agent.run(actor)
    assert result["status"] == "completed", result
    assert calls == list(range(1, 11))
    total = k.activities.get(actor)["checkpoint"]["agent"]["tool_compaction"]
    assert total["receipts"] == 10
    receipts = k.tool_history.read(actor, ReceiptRead()).data["receipts"]
    assert all(row["source_ref"] == "tool:" + row["call_id"] for row in receipts)
    k.memory.forget(memory["id"], memory["revision"])
    with pytest.raises(ContextInvalidated):
        k.tool_history.read(actor, ReceiptRead(call_id=receipts[0]["call_id"]))
    assert not k.diagnostics.checkpoint(actor)["messages"]


async def test_budget_shortfall_can_fold_tools_before_a_paid_attempt(kernel):
    k = kernel
    reads = []
    k.plugins.register(page_plugin(reads))

    async def choose():
        return open_card(p, "fixturepages")

    p = ScriptedProvider(
        invoke("skills__search", {"query": "fixturepages"}),
        choose,
        invoke("fixturepages__read", {"page": 1}),
        invoke("fixturepages__read", {"page": 2}),
        answer("两页均已核对"),
    )
    actor = configured(k, p, root_limit_micro_usd=100_000)
    assert (await k.agent.run(actor))["status"] == "completed"
    state = k.activities.get(actor)["checkpoint"]["agent"]
    assert state["tool_compaction"]["receipts"] == 2 and reads == [1, 2]
    assert len(p.requests) == len(k.models.calls()) == 5
    view = k.root_budgets.inspect(actor)
    assert view["limits"]["micro_usd"] == 100_000 and view["metrics"]["micro_usd"]["used"] < 100_000
    assert view["model_failures"]["failed"] == 0


@pytest.mark.parametrize("correct_midway", [False, True])
async def test_many_small_receipts_survive_message_limit_or_an_early_memory_correction(
    kernel, correct_midway
):
    k = kernel
    reads = []
    k.plugins.register(page_plugin(reads, text_repetitions=0))
    chat, memory = chat_with_deadline(k)

    async def choose():
        return open_card(provider, "fixturepages")

    async def correction():
        assert not any(m.content.startswith(HISTORY_HEADER) for m in provider.requests[-1].messages)
        correct(k, memory)
        return answer("需重新核实的旧稿")

    planned = [invoke("skills__search", {"query": "fixturepages"}), choose]
    for start in range(1, 193, 16):
        planned.append(
            ModelReply(
                tool_calls=[
                    ToolCall(id=f"p{n}", name="fixturepages__read", arguments={"page": n})
                    for n in range(start, start + 16)
                ],
                usage=Usage(input_tokens=20, output_tokens=8),
            )
        )
        if correct_midway and start + 15 == 144:
            planned.append(correction)
    provider = ScriptedProvider(*planned, answer("各页均已核对"))
    k.models.register("primary", provider)
    setting(k, "models", roles=route("primary"), root_call_limit=20, root_limit_micro_usd=5_000_000)
    setting(k, "execution", max_steps=89)
    actor = k.scheduler._claim_batch(chat)
    stopped = await k.agent.run(actor)
    assert stopped["status"] == "paused" and reads == list(range(1, 81)), stopped
    grant(k, actor, steps=150)
    finished = await k.agent.run(actor)
    assert finished["status"] == "completed", finished
    assert reads == list(range(1, 193))
    assert all(len(req.messages) <= MAX_MESSAGES for req in provider.requests)
    current = provider.requests[-1].messages
    assert any(m.content.startswith(HISTORY_HEADER) for m in current)
    if correct_midway:
        text = "\n".join(m.content for m in current)
        assert "交稿日期是周六" in text and "交稿日期是周五" not in text
    marker = k.activities.get(actor)["checkpoint"]["agent"]["tool_compaction"]
    assert marker["count"] >= 1 and marker["receipts"] >= 144
    assert k.tool_history.read(actor, ReceiptRead()).data["next_offset"] == 8
    view = k.root_budgets.inspect(actor)
    assert view["limits"]["steps"] == 239
    assert view["metrics"]["context_refreshes"]["used"] == int(correct_midway)


async def test_unaffordable_fallback_preserves_input_already_sent_to_the_primary(kernel, clock):
    k = kernel
    reads = []
    k.plugins.register(page_plugin(reads))

    async def choose():
        return open_card(primary, "fixturepages")

    primary = ScriptedProvider(
        invoke("skills__search", {"query": "fixturepages"}),
        choose,
        invoke("fixturepages__read", {"page": 1}),
        ProviderError(
            "unavailable", retry_after_seconds=30, usage=Usage(input_tokens=1, output_tokens=0)
        ),
        answer("原请求恢复"),
    )
    backup = ScriptedProvider()
    expensive = route("backup")["planner"][0] | {
        "prices": {"input_usd_per_million": "100", "output_usd_per_million": "100"}
    }
    k.models.register("backup", backup)
    actor = configured(
        k,
        primary,
        roles={"planner": [*route("primary")["planner"], expensive]},
        root_limit_micro_usd=200_000,
        daily_limit_micro_usd=20_000_000,
    )
    stopped = await k.agent.run(actor)
    assert stopped["status"] == "paused" and "额度不足" in stopped["reason"], stopped
    state = k.activities.get(actor)["checkpoint"]["agent"]
    assert "tool_compaction" not in state and reads == [1]
    failed = k.models.calls()[0]
    assert failed["attempt"] == 1 and failed["status"] == "failed" and not backup.requests
    clock.advance(seconds=30)
    assert (await k.agent.run(actor))["status"] == "completed"
    retry = k.models.calls()[0]
    assert failed["request_key"] == retry["request_key"] and retry["attempt"] == 2
    assert primary.requests[-2].messages == primary.requests[-1].messages
    assert reads == [1] and not backup.requests


async def test_uncompressible_input_stops_before_spending_and_incomplete_groups_are_preserved(
    kernel,
):
    k = kernel
    peer = ScriptedProvider()
    actor = configured(k, peer)
    for prompt in (
        [Message(role="user", content="原" * 100000)],
        [Message(role="user", content="资料")] * (MAX_MESSAGES + 1),
    ):
        with pytest.raises(ModelInputTooLarge):
            await k.models.call(actor, "too-big", "planner", prompt)
    first = Message(
        role="assistant",
        tool_calls=[
            ToolCall(id="first", name="a__b", arguments={}),
            ToolCall(id="second", name="a__c", arguments={}),
        ],
    )
    incomplete = [
        first.model_dump(),
        Message(role="tool", tool_call_id="first", content="部分结果").model_dump(),
    ]
    unrelated = Message(role="user", content="后续补充").model_dump()
    assert not complete_exchanges(incomplete + [unrelated])
    complete = incomplete + [
        Message(role="tool", tool_call_id="second", content="另一结果").model_dump()
    ]
    assert complete_exchanges(complete + [unrelated]) == [range(3)]
    assert not peer.requests and not k.models.calls()
