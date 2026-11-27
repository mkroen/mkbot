import asyncio
import json
import sqlite3
from contextlib import aclosing
from datetime import timedelta

import httpx
import pytest
from test_model_gateway import PRICES

from mkbot.accounting.renewal_contracts import UsageConfirmation
from mkbot.channels.internal import ChatMessage
from mkbot.domain.errors import Conflict
from mkbot.domain.models import StrictModel
from mkbot.memory.contracts import ManualMemory, MemoryEdit
from mkbot.models.contracts import Endpoint, Message, ModelRequest, ProviderError, Usage
from mkbot.models.http_chat import ChatCompletionProvider
from mkbot.plugins.contracts import Manifest, Plugin, Tool, ToolResult
from mkbot.runtime.kernel import Kernel
from mkbot.runtime.recovery import WorkResolution


def packet(body):
    return b"data: " + json.dumps(body, ensure_ascii=False).encode() + b"\n\n"


def choice(delta, finish=None):
    return packet(
        {
            "id": "response-1",
            "model": "wire",
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
        }
    )


def usage(input_tokens=12, output_tokens=4):
    return packet(
        {
            "choices": [],
            "usage": {
                "prompt_tokens": input_tokens,
                "completion_tokens": output_tokens,
                "prompt_tokens_details": {"cached_tokens": 2},
            },
        }
    )


DONE = b"data: [DONE]\n\n"


def tool(index, arguments, *, name=None, key=None):
    function = {"arguments": arguments}
    if name is not None:
        function["name"] = name
    part = {"index": index, "type": "function", "function": function}
    if key is not None:
        part["id"] = key
    return choice({"tool_calls": [part]})


class Wire(httpx.AsyncByteStream):
    def __init__(self, *parts):
        self.parts = parts
        self.closed = False

    async def __aiter__(self):
        for part in self.parts:
            if isinstance(part, asyncio.Event):
                await part.wait()
            elif callable(part):
                part()
            elif isinstance(part, Exception):
                raise part
            else:
                yield part

    async def aclose(self):
        self.closed = True


def adapter(*streams):
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream; charset=utf-8"},
            stream=streams[len(requests) - 1],
        )

    return ChatCompletionProvider(
        Endpoint(base_url="https://wire.example/v1"), transport=httpx.MockTransport(handler)
    ), requests


def configure(k, *streams, **options):
    provider, requests = adapter(*streams)
    k.models.register("wire", provider)
    models = k.config.get("models")
    k.config.put(
        "models",
        models["content"]
        | options
        | {
            "roles": {
                "planner": [{"provider": "wire", "model": "wire", "stream": True, "prices": PRICES}]
            }
        },
        models["revision"],
    )
    return requests


def ask(k, chat, text="请继续"):
    return k.chat.send(chat, ChatMessage(text=text, request_id="ask"))


def completed(text):
    return Wire(choice({"role": "assistant", "content": text}), choice({}, "stop"), usage(), DONE)


async def frame(events):
    return json.loads((await asyncio.wait_for(anext(events), 3)).removeprefix("data: "))


async def test_wire_frames_preserve_utf8_reasoning_parallel_tools_and_final_usage():
    # 网络块可以切在 BOM、中文、字段名或 CRLF 中；多行 data 是同一个 SSE 事件。
    initial = choice({"role": "assistant", "content": "来信🙂", "reasoning_content": "内部推理"})
    initial = initial.replace(b', "model":', b',\ndata: "model":')
    raw = (
        b"\xef\xbb\xbf: heartbeat\n\n"
        + initial
        + tool(1, '{"value":', name="other", key="b")
        + tool(0, '{"text":"', name="note", key="a")
        + tool(1, "2}", name="__add")
        + tool(0, '收到"}', name="__write")
        + choice({}, "tool_calls")
        + usage()
        + DONE
    ).replace(b"\n", b"\r\n")
    stream = Wire(*(raw[i : i + 1] for i in range(len(raw))))
    provider, requests = adapter(stream)
    seen = []
    result = await provider.complete_stream(
        ModelRequest(model="wire", messages=[Message(role="user", content="你好")]),
        lambda text, cost: seen.append((text, cost)),
    )
    assert requests[0]["stream"] and requests[0]["stream_options"] == {"include_usage": True}
    assert result.text == "来信🙂" and result.reasoning_content == "内部推理"
    assert result.usage == Usage(input_tokens=12, output_tokens=4, cached_input_tokens=2)
    assert [(c.id, c.name, c.arguments) for c in result.tool_calls] == [
        ("a", "note__write", {"text": "收到"}),
        ("b", "other__add", {"value": 2}),
    ]
    assert seen == [("来信🙂", None), (None, None), ("", result.usage)] and stream.closed


@pytest.mark.parametrize(
    ("parts", "kind", "known"),
    [
        ([choice({"content": "半句"})], "stream_interrupted", False),
        (
            [choice({"content": "文本"}), choice({}, "stop"), usage(), b"data: [DONE]\n"],
            "stream_interrupted",
            True,
        ),
        ([tool(0, '{"x":1}', name="effect", key="a"), DONE], "invalid_response", False),
        (
            [choice({"tool_calls": {}, "content": "错误"}), choice({}, "stop"), DONE],
            "invalid_response",
            False,
        ),
        *[
            (
                [tool(0, raw, name="effect", key="a"), choice({}, "tool_calls"), DONE],
                "invalid_response",
                False,
            )
            for raw in ('{"x":NaN}', '{"x":1e999}', '{"x":{"value":1,"value":2}}')
        ],
        (
            [tool(0, '{"x":1}', name="effect", key="a"), choice({}, "length"), usage(), DONE],
            "invalid_response",
            True,
        ),
        (
            [tool(0, '{"x":', name="effect", key="a"), choice({}, "tool_calls"), usage(), DONE],
            "invalid_response",
            True,
        ),
        (
            [tool(0, "[]", name="effect", key="a"), choice({}, "tool_calls"), usage(), DONE],
            "invalid_response",
            True,
        ),
        (
            [
                tool(0, "{}", name="a", key="x"),
                tool(1, "{}", name="b", key="x"),
                choice({}, "tool_calls"),
                DONE,
            ],
            "invalid_response",
            False,
        ),
        (
            [tool(1, "{}", name="a", key="x"), choice({}, "tool_calls"), DONE],
            "invalid_response",
            False,
        ),
        ([choice({}, "stop"), usage(), b"data: {bad-json}\n\n"], "invalid_response", True),
        (
            [choice({}, "stop"), usage(), httpx.ReadError("private error contents")],
            "stream_interrupted",
            True,
        ),
        (
            [choice({}, "stop"), usage(), httpx.ReadTimeout("private error contents")],
            "timeout",
            True,
        ),
    ],
)
async def test_no_incomplete_decision_leaves_adapter(parts, kind, known):
    stream = Wire(*parts)
    provider, calls = adapter(stream)
    with pytest.raises(ProviderError) as error:
        await provider.complete_stream(
            ModelRequest(model="x", messages=[Message(role="user")]), lambda *args: None
        )
    assert error.value.kind == kind and bool(error.value.usage) == known
    assert stream.closed and len(calls) == 1 and "private" not in str(error.value)


async def test_live_draft_reconnects_in_its_own_room_and_becomes_one_delivery(kernel):
    k = kernel
    mid, end = asyncio.Event(), asyncio.Event()
    requests = configure(
        k,
        Wire(
            choice({"reasoning_content": "不能展示的推理", "content": "第一段🙂"}),
            mid,
            choice({"content": "，第二段"}),
            end,
            choice({}, "stop"),
            usage(),
            DONE,
        ),
    )
    chat, other = k.chat.create()["id"], k.chat.create()["id"]
    ask(k, chat)
    async with (
        aclosing(k.chat.previews.events(chat)) as live,
        aclosing(k.chat.previews.events(other)) as outside,
    ):
        assert (await frame(live)) == {"reset": True, "drafts": []}
        running = asyncio.create_task(k.scheduler.step())
        try:
            first = (await frame(live))["drafts"][0]
            assert first["append"] == "第一段🙂"
            assert (await frame(outside))["drafts"] == []
            assert [m["role"] for m in k.chat.snapshot(chat)["messages"]] == ["user"]
            assert not k.outbox.list() and not k.db.rows("SELECT 1 FROM tool_calls")
            async with aclosing(k.chat.previews.events(chat)) as reconnected:
                assert (await frame(reconnected)) == {"reset": True, "drafts": [first]}
            mid.set()
            assert (await frame(live))["drafts"] == [first | {"append": "，第二段"}]
        finally:
            mid.set()
            end.set()
            turn = await running
        assert (await frame(live))["drafts"] == []
    assert turn["result"]["status"] == "completed" and len(requests) == 1
    assert [d["payload"]["text"] for d in k.outbox.list()] == ["第一段🙂，第二段"]
    record = k.models.calls()[0]
    assert record["stream"] and record["status"] == "succeeded"
    report = k.diagnostics.call(record["id"])
    assert report["stream"] and "不能展示的推理" not in json.dumps(
        report["reply"], ensure_ascii=False
    )
    await k.scheduler.step()
    assert len(k.outbox.list()) == len(requests) == 1


class Ticket(StrictModel):
    value: str


async def test_completed_stream_without_usage_keeps_estimate_until_bill_confirmation(kernel):
    k = kernel
    requests = configure(k, Wire(choice({"content": "完整答复"}, "stop"), DONE))
    chat = k.chat.create()["id"]
    ask(k, chat)
    await k.scheduler.step()
    call = k.models.calls()[0]
    assert call["status"] == "succeeded" and call["usage"] is None
    assert k.root_budgets.inspect(call["activity_id"])["metrics"]["micro_usd"]["unknown"] > 0
    bill = UsageConfirmation(
        request_id="bill", usage=Usage(input_tokens=10, output_tokens=2), reason="上游用量确认"
    )
    view = k.root_budgets.confirm_usage(call["id"], bill)
    assert view["metrics"]["micro_usd"]["settled"] == 14
    assert view["metrics"]["micro_usd"]["reserved"] == 0
    assert k.root_budgets.confirm_usage(call["id"], bill)["usage_reviews"] == view["usage_reviews"]
    assert len(requests) == 1 and [d["payload"]["text"] for d in k.outbox.list()] == ["完整答复"]


async def test_stream_tool_start_withdraws_text_before_arguments_finish(kernel):
    k = kernel
    tool_start, end = asyncio.Event(), asyncio.Event()
    configure(
        k,
        Wire(
            choice({"content": "先看看"}),
            tool_start,
            tool(0, '{"decision":', name="life__review", key="review"),
            choice({"content": "未确认的工具文字"}),
            end,
        ),
    )
    chat = k.chat.create()["id"]
    ask(k, chat)
    async with aclosing(k.chat.previews.events(chat)) as live:
        await frame(live)
        running = asyncio.create_task(k.scheduler.step())
        try:
            assert (await frame(live))["drafts"][0]["append"] == "先看看"
            tool_start.set()
            assert (await frame(live))["drafts"] == [] and not running.done()
            async with aclosing(k.chat.previews.events(chat)) as reconnected:
                assert (await frame(reconnected))["drafts"] == []
        finally:
            tool_start.set()
            end.set()
            await running
    assert not k.outbox.list() and not k.db.rows("SELECT 1 FROM tool_calls")


async def test_stream_deadline_holds_unknown_work_with_reported_cost(kernel, clock):
    k = kernel
    stream = Wire(choice({"content": "超时草稿"}, "stop"), usage(), asyncio.Event(), DONE)
    requests = configure(k, stream, timeout_seconds=0.15)
    chat = k.chat.create()["id"]
    ask(k, chat)
    await k.scheduler.step()
    call = k.models.calls()[0]
    assert stream.closed and call["error_kind"] == "timeout" and call["status"] == "unknown"
    assert call["usage"]["input_tokens"] == 12
    assert k.root_budgets.inspect(call["activity_id"])["metrics"]["micro_usd"]["settled"] == 20
    assert any(work["status"] == "unknown" for work in k.lifecycle.state()["work"])
    clock.advance(seconds=30)
    await k.scheduler.step()
    assert len(requests) == 1 and not k.outbox.list()


@pytest.mark.parametrize("has_usage", [True, False])
async def test_interrupted_tool_stream_retries_with_one_action_and_original_budget(
    kernel, clock, has_usage
):
    k = kernel
    executions = []

    async def write(context, args):
        executions.append(args.value)
        return ToolResult(data={"ticket": "once"})

    k.plugins.register(
        Plugin(
            Manifest(id="ticket", name="登记", description="登记一次", version="1"),
            (Tool("write", "登记", Ticket, write, effect="external"),),
        )
    )
    first = [tool(0, '{"value":"丢弃"}', name="ticket__write", key="discard")]
    if has_usage:
        first.extend([choice({}, "tool_calls"), usage(21, 5)])
    retry = Wire(
        tool(0, '{"value":"确认"}', name="ticket__write", key="ok"),
        choice({}, "tool_calls"),
        usage(),
        DONE,
    )
    requests = configure(k, Wire(*first), retry, completed("已经登记"))
    chat = k.chat.create()["id"]
    ask(k, chat)
    failed = await k.scheduler.step()
    actor = failed["activity_id"]
    assert not executions and not k.outbox.list() and not k.db.rows("SELECT 1 FROM tool_calls")
    old = k.models.calls()[0]
    assert old["status"] == "failed" and old["error_kind"] == "stream_interrupted"
    ledger = k.db.rows(
        "SELECT state,actual FROM reservations WHERE id=? AND metric='micro_usd'", (old["id"],)
    )
    assert ledger and all(row["state"] == ("settled" if has_usage else "unknown") for row in ledger)
    assert bool(old["usage"]) == has_usage
    if has_usage:
        assert all(row["actual"] == 31 for row in ledger)
    await k.scheduler.step()
    assert len(requests) == 1
    clock.advance(seconds=12)
    turn = await k.scheduler.step()
    assert turn["activity_id"] == actor and turn["result"]["status"] == "completed", turn
    assert executions == ["确认"] and len(requests) == 3
    assert {c["activity_id"] for c in k.models.calls()} == {actor}
    assert len(k.db.rows("SELECT 1 FROM root_budgets")) == 1
    assert len(k.db.rows("SELECT 1 FROM tool_calls WHERE status='succeeded'")) == 1
    assert [d["payload"]["text"] for d in k.outbox.list()] == ["已经登记"]
    assert k.diagnostics.call(old["id"])["reply"] is None


@pytest.mark.parametrize("change", ["revise", "forget", "expire"])
async def test_stalled_stream_withdraws_invalid_context_before_any_new_packet(
    kernel, clock, change
):
    k = kernel
    chat = k.chat.create()["id"]
    memory = k.memory.create_manual(
        ManualMemory(
            kind="current_state" if change == "expire" else "fact",
            subjects=["self"],
            content="交稿日期是周五",
            scope=[chat],
            valid_until=clock.now() + timedelta(seconds=3) if change == "expire" else None,
        )
    )
    end = asyncio.Event()
    requests = configure(
        k,
        Wire(choice({"content": "周五的旧草稿"}), end, choice({}, "stop"), usage(), DONE),
        completed("使用最新资料"),
    )
    ask(k, chat, "请确认交稿日期")
    async with aclosing(k.chat.previews.events(chat)) as live:
        await frame(live)
        running = asyncio.create_task(k.scheduler.step())
        try:
            assert "周五" in (await frame(live))["drafts"][0]["append"]
            if change == "revise":
                k.memory.revise(
                    memory["id"], MemoryEdit(expected_revision=1, content="交稿日期是周六")
                )
            elif change == "forget":
                k.memory.forget(memory["id"], 1)
            else:
                clock.advance(seconds=4)
            assert (await frame(live))["drafts"] == []
            async with aclosing(k.chat.previews.events(chat)) as later:
                assert (await frame(later))["drafts"] == []
        finally:
            end.set()
            turn = await running
    assert not any("周五" in d["payload"].get("text", "") for d in k.outbox.list())
    assert k.models.calls()[-1]["status"] == "invalidated"
    if change != "forget":
        assert turn["result"]["status"] == "completed" and len(requests) == 2
        assert k.outbox.list()[0]["payload"]["text"] == "使用最新资料"
    else:
        assert len(requests) == 1 and not k.outbox.list()


async def test_usage_received_before_crash_survives_without_a_draft_or_reissued_tool(
    tmp_path, clock
):
    first = Kernel(tmp_path / "live", clock)
    tail, end = asyncio.Event(), asyncio.Event()
    clone = tmp_path / "restart"
    clone.mkdir()
    reported = Usage(input_tokens=19, output_tokens=4, cached_input_tokens=2)
    try:
        chat = first.chat.create()["id"]
        configure(
            first,
            Wire(
                choice({"content": "仅限在途"}),
                choice({}, "stop"),
                usage(19, 4),
                tail.set,
                end,
                DONE,
            ),
        )
        ask(first, chat)
        running = asyncio.create_task(first.scheduler.step())
        try:
            await asyncio.wait_for(tail.wait(), 3)
            assert first.db.rows(
                "SELECT 1 FROM model_calls WHERE status='running' AND usage IS NOT NULL"
            )
            target = sqlite3.connect(clone / first.db.path.name)
            try:
                with first.db.read() as tx:
                    tx.backup(target)
            finally:
                target.close()
        finally:
            end.set()
            await running
    finally:
        first.close()
    k = Kernel(clone, clock)
    try:
        record = k.models.calls()[0]
        assert record["status"] == "unknown" and record["usage"] == reported.model_dump()
        assert not k.outbox.list() and not k.db.rows("SELECT 1 FROM tool_calls")
        async with aclosing(k.chat.previews.events(chat)) as live:
            assert (await frame(live))["drafts"] == []
        work = k.lifecycle.state()["work"][0]
        assert k.recovery.inspect(work["id"])["record"]["usage"] == reported.model_dump()
        with pytest.raises(Conflict):
            k.recovery.resolve(
                work["id"],
                WorkResolution(
                    outcome="failed", detail="已核对", usage=Usage(input_tokens=0, output_tokens=0)
                ),
            )
        k.recovery.resolve(work["id"], WorkResolution(outcome="failed", detail="上游连接已结束"))
        assert k.models.calls()[0]["usage"] == reported.model_dump()
        assert all(
            row["actual"] == 27
            for row in k.db.rows(
                "SELECT actual FROM reservations WHERE id=? AND metric='micro_usd'", (record["id"],)
            )
        )
        provider, requests = adapter(completed("已恢复"))
        k.models.register("wire", provider)
        k.scheduler.resume(record["activity_id"])
        clock.advance(seconds=2)
        turn = await k.scheduler.step()
        assert (
            turn["activity_id"] == record["activity_id"] and turn["result"]["status"] == "completed"
        )
        assert len(requests) == 1 and [d["payload"]["text"] for d in k.outbox.list()] == ["已恢复"]
    finally:
        k.close()
