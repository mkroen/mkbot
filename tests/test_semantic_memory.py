import asyncio
import json
from contextlib import closing
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread

import pytest
from test_conversation_history import invoke, message
from test_internal_chat import model
from test_memory import activity
from test_memory_fusion import sections
from test_model_gateway import PRICES, ScriptedProvider, answer
from test_reading import last_tool
from test_scheduler import setting

from mkbot.domain.errors import AdmissionDenied
from mkbot.domain.models import ActivityRequest, SleepRequest
from mkbot.memory.contracts import ManualMemory, MemoryEdit
from mkbot.runtime.kernel import Kernel

FERRY = "末班船二十一点离港。"
QUERY = "最后一班渡轮几点开？"
NOISE = "仓库周末盘点。"
SECRET = "另一个群的末班船安排。"


class VectorSite:
    """独立 HTTP 对端以固定向量验证检索协议、输入权限和物理请求次数。"""

    def __init__(self):
        self.requests = []
        self.chat_requests = []
        self.code = 200
        self.entered, self.release = Event(), Event()
        self.release.set()
        self.transform = lambda body: body
        self.server = None

    def body(self, request):
        vectors = [
            [1.0, 0.0, 0.0] if text in (FERRY, QUERY, SECRET) else [0.0, 1.0, 0.0]
            for text in request["input"]
        ]
        return self.transform(
            {
                "model": "frozen-transit-1",
                "data": [
                    {"index": i, "embedding": v} for i, v in reversed(list(enumerate(vectors)))
                ],
                "usage": {"prompt_tokens": 7, "total_tokens": 7},
            }
        )


@pytest.fixture
def vector_site():
    site = VectorSite()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path == "/v1/chat/completions":
                site.chat_requests.append(request)
                status = 200
                body = {
                    "model": "transit-chat",
                    "choices": [{"message": {"content": FERRY}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 6, "completion_tokens": 2},
                }
                receipt = f"chat-{len(site.chat_requests)}"
            else:
                assert self.path == "/v1/embeddings"
                site.requests.append(request)
                site.entered.set()
                site.release.wait(10)
                status = site.code
                body = site.body(request) if status == 200 else {"error": "offline"}
                receipt = f"vector-{len(site.requests)}"
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("x-request-id", receipt)
            self.end_headers()
            try:
                self.wfile.write(data)
            except OSError:
                pass

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        site.url = f"http://127.0.0.1:{server.server_port}/v1"
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield site
        finally:
            site.release.set()
            server.shutdown()
            thread.join()


def configure_vectors(
    k,
    site,
    *,
    batch_size=8,
    timeout=3,
    background_audiences=(),
    background_interval_seconds=300,
    **settings,
):
    setting(
        k,
        "models",
        providers={"vector": {"base_url": site.url}},
        embedding={
            "provider": "vector",
            "model": "frozen-transit-1",
            "prices": PRICES,
            "batch_size": batch_size,
            "timeout_seconds": timeout,
            "background_audiences": list(background_audiences),
            "background_interval_seconds": background_interval_seconds,
        },
        **settings,
    )


def note(k, audience, text, **fields):
    return k.memory.create_manual(
        ManualMemory(
            kind="fact",
            subjects=["archive/transport"],
            content=text,
            tier="long",
            scope=[audience],
            **fields,
        )
    )


async def test_normal_chat_finds_paraphrase_through_real_endpoint_and_keeps_original_source(
    kernel, vector_site
):
    k = kernel
    chat = k.chat.create("问船期")["id"]
    original = note(k, chat, FERRY)
    note(k, chat, NOISE)
    note(k, "private:other", SECRET)
    assert not k.memory.search(audience=chat, query=QUERY)
    assert [r["id"] for r in k.memory.search(audience=chat, query="末班船")] == [original["id"]]
    seen = []

    async def decide():
        seen.extend(sections(provider.requests[-1].messages))
        return invoke("memory__recall", {"query": QUERY})

    async def finish():
        [fact] = last_tool(provider)["data"]["items"]
        assert fact["id"] == original["id"] and fact["source_refs"] == original["source_refs"]
        return answer(fact["content"])

    provider = ScriptedProvider(decide, finish)
    model(k, provider)
    configure_vectors(k, vector_site)
    message(k, chat, QUERY)
    result = await k.scheduler.step()
    assert result["result"]["status"] == "completed", result
    assert [item["content"] for item in seen] == [FERRY]
    assert [m["text"] for m in k.chat.snapshot(chat)["messages"] if m["role"] == "assistant"] == [
        FERRY
    ]
    [physical] = vector_site.requests
    assert physical["input"][0] == QUERY and set(physical["input"][1:]) == {FERRY, NOISE}
    assert physical["encoding_format"] == "float"
    [call] = [r for r in k.models.calls() if r["operation"] == "embedding"]
    assert call["activity_id"] == result["activity_id"] and call["provider"] == "vector"
    assert call["usage"]["input_tokens"] == 7 and call["calculated_micro_usd"] == 7
    assert len(k.db.rows("SELECT * FROM memory_vectors")) == 2
    assert not k.db.rows("SELECT * FROM memory_query_vectors")
    assert k.memory.get(original["id"])["activation"] == 0


async def test_vector_outage_falls_back_in_same_chat_and_restarts_without_retry_storm(
    tmp_path, clock, vector_site
):
    folder = tmp_path / "outage"
    vector_site.code = 503
    with closing(Kernel(folder, clock)) as k:
        chat = k.chat.create("离线读取")["id"]
        original = note(k, chat, FERRY)

        def fallback():
            assert original["id"] in [r["id"] for r in sections(provider.requests[-1].messages)]
            return answer(FERRY)

        async def decide():
            return fallback()

        provider = ScriptedProvider(decide)
        model(k, provider)
        configure_vectors(
            k,
            vector_site,
            max_attempts=2,
            circuit_threshold=1,
            circuit_probe_limit=1,
            circuit_cooldown_seconds=20,
        )
        message(k, chat, "末班船")
        result = await k.scheduler.step()
        assert result["result"]["status"] == "completed", result
        assert len(vector_site.requests) == 1
        assert {r["operation"]: r["status"] for r in k.models.calls()} == {
            "chat": "succeeded",
            "embedding": "failed",
        }
        assert (
            k.db.rows(
                "SELECT state FROM reservations WHERE metric='micro_usd' AND id IN "
                "(SELECT id FROM model_calls WHERE operation='embedding')"
            )[0]["state"]
            == "unknown"
        )
    with closing(Kernel(folder, clock)) as k:
        aid = activity(k, conversation=chat)
        for _ in range(10):
            await k.memory.semantic.prepare(aid, QUERY)
        assert len(vector_site.requests) == 1
        clock.advance(seconds=21)
        await k.memory.semantic.prepare(aid, QUERY)
        assert len(vector_site.requests) == 2
        clock.advance(seconds=3600)
        for n in range(5):
            await k.memory.semantic.prepare(aid, f"新的同义问法{n}")
        assert len(vector_site.requests) == 2
        assert [r["id"] for r in k.memory.search(audience=chat, query="末班船")] == [original["id"]]


async def test_sleep_refuses_embeddings_then_wake_indexes_only_on_real_demand(
    kernel, clock, vector_site
):
    k = kernel
    chat = k.chat.create("醒后回想")["id"]
    original = note(k, chat, FERRY)
    model(k, ScriptedProvider(answer(FERRY)))
    configure_vectors(k, vector_site)
    wake = clock.now() + timedelta(hours=1)
    k.lifecycle.request_sleep(SleepRequest(earliest_wake_at=wake, latest_wake_at=wake))
    idle = k.activities.create(ActivityRequest(kind="memory", goal="待检查", conversation_id=chat))[
        "id"
    ]
    message(k, chat, QUERY)
    for _ in range(4):
        await k.scheduler.step()
        with pytest.raises(AdmissionDenied):
            await k.memory.semantic.prepare(idle, QUERY)
    assert (
        not vector_site.requests
        and not k.models.calls()
        and not k.db.rows("SELECT * FROM reservations")
    )
    assert k.memory.get(original["id"])["activation"] == 0
    clock.advance(seconds=3600)
    for _ in range(4):
        await k.scheduler.step()
        if vector_site.requests:
            break
    assert len(vector_site.requests) == 1 and QUERY in vector_site.requests[0]["input"][0]


async def test_late_vectors_cannot_restore_forgotten_or_revised_memory(kernel, vector_site):
    k = kernel
    a = activity(k)
    old = note(k, "private:alice", FERRY)
    other = note(k, "private:alice", NOISE)
    configure_vectors(k, vector_site)
    vector_site.release.clear()
    pending = asyncio.create_task(k.memory.semantic.prepare(a, QUERY))
    try:
        assert await asyncio.to_thread(vector_site.entered.wait, 5)
        k.memory.forget(old["id"], old["revision"])
        k.memory.revise(
            other["id"], MemoryEdit(expected_revision=other["revision"], content="已改稿")
        )
    finally:
        vector_site.release.set()
    await pending
    assert not k.db.rows("SELECT memory_id FROM memory_vectors")
    assert not k.memory.search(audience="private:alice", activity_id=a, query=QUERY)
    await k.memory.semantic.prepare(a, QUERY)
    assert vector_site.requests[-1]["input"] == [QUERY, "已改稿"]
    assert k.db.rows("SELECT memory_id,revision FROM memory_vectors") == [
        {"memory_id": other["id"], "revision": other["revision"] + 1}
    ]


async def test_embedding_cannot_consume_final_model_attempt(kernel, vector_site):
    k = kernel
    chat = k.chat.create("保留额度")["id"]
    note(k, chat, FERRY)
    model(k, ScriptedProvider(answer("已读取关键词")))
    configure_vectors(k, vector_site, root_call_limit=1)
    message(k, chat, "末班船")
    assert (await k.scheduler.step())["result"]["status"] == "completed"
    assert not vector_site.requests and [r["operation"] for r in k.models.calls()] == ["chat"]


async def test_revocation_before_atomic_dispatch_blocks_transmission_and_reservation(
    kernel, vector_site, monkeypatch
):
    k = kernel
    aid = activity(k)
    original = note(k, "private:alice", FERRY)
    configure_vectors(k, vector_site)
    assert "大小" in await k.memory.semantic.prepare(aid, "船" * 22_000)
    assert not vector_site.requests and not k.models.calls()
    start = k.models._start

    def withdraw(*args, **kwargs):
        k.memory.forget(original["id"], original["revision"])
        return start(*args, **kwargs)

    monkeypatch.setattr(k.models, "_start", withdraw)
    assert "变更" in await k.memory.semantic.prepare(aid, QUERY)
    assert not vector_site.requests and not k.models.calls()
    assert all(row["reserved"] == row["settled"] == 0 for row in k.budgets.usage())
    assert not k.db.rows("SELECT id FROM work WHERE status IN ('running','unknown')")


async def test_returned_model_change_keeps_original_space_and_accounts_for_both_requests(
    kernel, vector_site
):
    k = kernel
    original = note(k, "private:alice", FERRY)
    configure_vectors(k, vector_site)
    first = activity(k)
    await k.memory.semantic.prepare(first, QUERY)
    k.activities.transition(first, "completed")
    vector_site.transform = lambda body: body | {"model": "a-different-model"}
    second = activity(k)
    assert "不一致" in await k.memory.semantic.prepare(second, QUERY)
    assert not k.memory.search(audience="private:alice", activity_id=second, query=QUERY)
    assert [r["id"] for r in k.memory.search(audience="private:alice", query="末班船")] == [
        original["id"]
    ]
    assert [c["status"] for c in k.models.calls()] == ["failed", "succeeded"]
    assert sum(c["calculated_micro_usd"] for c in k.models.calls()) == 14
    assert len(k.db.rows("SELECT * FROM memory_vector_spaces")) == 1
