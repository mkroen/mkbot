"""本地模型长时运行稳定性、KV Cache 保活、MCP 治理与鲁棒性回归测试。"""

from __future__ import annotations

import asyncio
import json
import sys
from contextlib import closing
from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from test_chat_stream import DONE, Wire, choice, usage
from test_chat_stream import configure as configure_stream
from test_conversation_history import invoke
from test_model_gateway import ScriptedProvider, answer, configured
from test_scheduler import enable, setting

from mkbot.api.app import create_app
from mkbot.assets.model_media import observation_fields, strip_json_fence
from mkbot.browser.chromium import BrowserUnavailable, Chromium
from mkbot.character.body import AwakeOverride
from mkbot.domain.errors import Conflict
from mkbot.domain.models import ActivityRequest, SleepRequest, StrictModel
from mkbot.models.contracts import (
    Endpoint,
    Message,
    ModelReply,
    ModelRequest,
    ToolCall,
    Usage,
)
from mkbot.models.http_chat import ChatCompletionProvider
from mkbot.plugins.contracts import Manifest, Plugin, Tool, ToolResult
from mkbot.runtime.kernel import Kernel


class EchoArgs(StrictModel):
    value: str


async def test_kv_cache_prefix_stays_frozen_during_consecutive_tool_turns(kernel, clock):
    """连续工具调用中运行状态保持稳定（保活前缀 KV Cache），超时或恢复时正常刷新。"""

    async def echo(_ctx, args: EchoArgs) -> ToolResult:
        clock.advance(seconds=5)
        return ToolResult(data={"echo": args.value})

    kernel.plugins.register(
        Plugin(
            Manifest(id="echoer", name="回声", version="1.0.0", description="测试工具"),
            (Tool("ping", "回声测试", EchoArgs, echo, effect="read_only"),),
        )
    )
    provider = ScriptedProvider(
        invoke("echoer__ping", {"value": "1"}),
        invoke("echoer__ping", {"value": "2"}),
        answer("完成"),
    )
    setting(kernel, "execution", max_steps=20, runtime_refresh_interval_seconds=600)
    aid = configured(kernel, provider)
    result = await kernel.agent.run(aid)
    assert result["status"] == "completed"
    assert len(provider.requests) == 3

    req0, req1, req2 = provider.requests
    # 静态段在前，运行状态资料位于非聊天活动的初始上下文末尾。
    assert req0.messages[-1].content.startswith("运行状态资料：\n")
    # 第 1、2 轮决策必须逐字节复用第 0 轮全部前缀消息。
    assert req1.messages[: len(req0.messages)] == req0.messages
    assert req2.messages[: len(req1.messages)] == req1.messages


async def test_runtime_header_refreshes_when_interval_elapses_or_budget_low(kernel, clock):
    """超过刷新间隔时，运行状态资料会及时刷新。"""

    async def slow(_ctx, args: EchoArgs) -> ToolResult:
        clock.advance(seconds=700)
        return ToolResult(data={"echo": args.value})

    kernel.plugins.register(
        Plugin(
            Manifest(id="slowtool", name="慢工具", version="1.0.0", description="测试时间推进"),
            (Tool("run", "推进时钟", EchoArgs, slow, effect="read_only"),),
        )
    )
    provider = ScriptedProvider(
        invoke("slowtool__run", {"value": "a"}),
        answer("完成"),
    )
    setting(
        kernel,
        "execution",
        max_steps=20,
        max_seconds=1800,
        runtime_refresh_interval_seconds=600,
    )
    aid = configured(kernel, provider)
    assert (await kernel.agent.run(aid))["status"] == "completed"
    r0 = next(
        json.loads(m.content.split("\n", 1)[1])
        for m in provider.requests[0].messages
        if m.content.startswith("运行状态资料：\n")
    )
    r1 = next(
        json.loads(m.content.split("\n", 1)[1])
        for m in provider.requests[1].messages
        if m.content.startswith("运行状态资料：\n")
    )
    assert r1["now"] != r0["now"]


async def test_mcp_tool_filter_local_effect_timeout_and_startup_auto_sync(
    tmp_path, clock, monkeypatch
):
    """MCP 支持工具过滤、local effect、超时安全返回 failed 而非 unknown，以及启动自动同步。"""

    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        method = body["method"]
        if method == "initialize":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {"protocolVersion": "2024-11-05"},
                },
            )
        if method == "tools/list":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {
                        "tools": [
                            {
                                "name": "sandbox_exec",
                                "description": "执行命令",
                                "inputSchema": {"type": "object", "properties": {}},
                            },
                            {
                                "name": "browser_click",
                                "description": "重复浏览器工具",
                                "inputSchema": {"type": "object", "properties": {}},
                            },
                            {
                                "name": "slow_task",
                                "description": "模拟超时任务",
                                "inputSchema": {"type": "object", "properties": {}},
                            },
                        ]
                    },
                },
            )
        if method == "tools/call":
            if body["params"]["name"] == "slow_task":
                await asyncio.sleep(2.5)
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {"content": [{"type": "text", "text": "ok"}]},
                },
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    original_client = httpx.AsyncClient

    def patched_client(*args, **kwargs):
        kwargs["transport"] = transport
        return original_client(*args, **kwargs)

    monkeypatch.setattr("mkbot.plugins.mcp.httpx.AsyncClient", patched_client)
    data_dir = tmp_path / "mcp-startup"
    with closing(Kernel(data_dir, clock)) as k:
        setting(
            k,
            "mcp",
            servers=[
                {
                    "name": "box",
                    "transport": "http",
                    "url": "https://sandbox.example.invalid/mcp",
                    "effect": "local",
                    "timeout_seconds": 1.0,
                    "on_demand": False,
                    "auto_sync": True,
                    "blocked_tools": ["browser_*"],
                }
            ],
        )

    token = "test-mcp-autosync-admin-token"
    with TestClient(create_app(data_dir, token, clock=clock)) as client:
        k = client.app.state.kernel
        servers = k.mcp.servers()
        assert len(servers) == 1
        assert servers[0]["synced"] is True
        assert servers[0]["effect"] == "local"
        assert servers[0]["tools"] == ["mcp_box__sandbox_exec", "mcp_box__slow_task"]
        # 确认浏览器冗余工具被过滤掉。
        assert "mcp_box__browser_click" not in k.plugins.tools

        req = ActivityRequest(kind="idle", goal="沙盒测试", origin="autonomous")
        aid = k.activities.create(req)["id"]
        k.activities.claim(aid)
        res = await k.plugins.execute(
            aid, "slow-1", ToolCall(id="c1", name="mcp_box__slow_task", arguments={})
        )
        assert not res.ok and "超时" in (res.error or "")
        # 超时必须落为 failed 而非 unknown，绝不锁死调度器。
        work = k.db.rows("SELECT status FROM work WHERE activity_id=?", (aid,))
        assert all(row["status"] == "failed" for row in work)


async def test_route_strips_reasoning_history_and_enforces_max_context_tokens(kernel):
    """路由可剥离历史 reasoning_content 并在超出 max_context_tokens 前主动触发工具折叠。"""

    async def big_read(_ctx, args: EchoArgs) -> ToolResult:
        return ToolResult(data={"chunk": args.value * 12_000})

    kernel.plugins.register(
        Plugin(
            Manifest(id="bigdoc", name="大文档", version="1.0.0", description="返回大块文本"),
            (Tool("read", "读一段大文本", EchoArgs, big_read, effect="read_only"),),
        )
    )
    provider = ScriptedProvider(
        ModelReply(
            tool_calls=[ToolCall(id="t1", name="bigdoc__read", arguments={"value": "A"})],
            reasoning_content="首轮很长的内部思考链" * 200,
            usage=Usage(input_tokens=10, output_tokens=10),
        ),
        ModelReply(
            tool_calls=[ToolCall(id="t2", name="bigdoc__read", arguments={"value": "B"})],
            reasoning_content="二轮内部思考链" * 200,
            usage=Usage(input_tokens=10, output_tokens=10),
        ),
        answer("整理完毕"),
    )
    kernel.models.register("local", provider)
    setting(kernel, "execution", max_steps=20, max_output_tokens=1024)
    models = kernel.config.get("models")
    kernel.config.put(
        "models",
        models["content"]
        | {
            "roles": {
                "planner": [
                    {
                        "provider": "local",
                        "model": "qwen4",
                        "include_reasoning_in_history": False,
                        "max_context_tokens": 24_000,
                    }
                ]
            }
        },
        models["revision"],
    )
    aid = kernel.activities.create(ActivityRequest(kind="task", goal="阅读大文档"))["id"]

    result = await kernel.agent.run(aid)
    assert result["status"] == "completed", result
    # 第二轮起发给供应商的历史消息不含 reasoning_content。
    assert all(m.reasoning_content is None for m in provider.requests[1].messages)
    assert all(m.reasoning_content is None for m in provider.requests[2].messages)
    # 触达 max_context_tokens 预算前自动发生了工具历史折叠。
    compacted = kernel.db.rows(
        "SELECT 1 FROM audit WHERE entity_id=? AND event_type='context.tools_compacted'",
        (aid,),
    )
    assert compacted


async def test_stream_length_truncation_does_not_trip_circuit_and_compacts_history(kernel):
    """流式 finish_reason=length 不触发熔断，且多轮工具中可自动折叠历史并继续完成。"""

    async def chunk(_ctx, args: EchoArgs) -> ToolResult:
        return ToolResult(data={"text": args.value * 500})

    kernel.plugins.register(
        Plugin(
            Manifest(id="chunker", name="分块读取", version="1.0.0", description="测试工具"),
            (Tool("get", "读取分块", EchoArgs, chunk, effect="read_only"),),
        )
    )
    tool_stream = Wire(
        choice(
            {
                "role": "assistant",
                "tool_calls": [
                    {
                        "index": 0,
                        "id": "call-1",
                        "type": "function",
                        "function": {"name": "chunker__get", "arguments": '{"value":"x"}'},
                    }
                ],
            }
        ),
        choice({}, "tool_calls"),
        usage(),
        DONE,
    )
    truncated_stream = Wire(
        choice({"role": "assistant", "content": "半截输出"}),
        choice({}, "length"),
        usage(),
        DONE,
    )
    ok_stream = Wire(
        choice({"role": "assistant", "content": "折叠后完整收尾"}),
        choice({}, "stop"),
        usage(),
        DONE,
    )
    configure_stream(kernel, tool_stream, truncated_stream, ok_stream, circuit_threshold=1)
    aid = kernel.activities.create(ActivityRequest(kind="task", goal="长任务测试"))["id"]
    result = await kernel.agent.run(aid)
    assert result["status"] == "completed", result
    assert result["result"]["text"] == "折叠后完整收尾"
    # 熔断器不应因为 output_truncated 而记入失败或开启冷却。
    circuits = kernel.db.rows("SELECT failures, incident FROM model_circuits")
    assert all(row["failures"] == 0 and row["incident"] is None for row in circuits)


async def test_http_provider_accepts_llama_thinking_parameters():
    """ALLOWED_PARAMETERS 允许 reasoning_budget 与 chat_template_kwargs 透传。"""
    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "model": "qwen4",
                "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            },
        )

    adapter = ChatCompletionProvider(
        Endpoint(base_url="http://127.0.0.1:18580/v1"),
        transport=httpx.MockTransport(handler),
    )
    reply = await adapter.complete(
        ModelRequest(
            model="qwen4",
            messages=[Message(role="user", content="hi")],
            parameters={
                "reasoning_budget": 1024,
                "chat_template_kwargs": {"enable_thinking": True},
            },
        )
    )
    assert reply.text == "ok"
    assert sent[0]["reasoning_budget"] == 1024
    assert sent[0]["chat_template_kwargs"] == {"enable_thinking": True}


async def test_exhausted_autonomous_idle_retires_without_starving_future_idle(kernel, clock):
    """自主独处活动步数耗尽且无未知副作用时自动归档，不永久锁死后续空闲调度。"""

    async def ping(_ctx, args: EchoArgs) -> ToolResult:
        return ToolResult(data={"v": args.value})

    kernel.plugins.register(
        Plugin(
            Manifest(id="looptool", name="循环工具", version="1.0.0", description="测试步数耗尽"),
            (Tool("step", "执行一步", EchoArgs, ping, effect="read_only"),),
        )
    )
    # max_steps=3: 活动1消耗 decision0(1) + tool0(2) + decision1(3)，在 tool1 触发步数耗尽。
    provider = ScriptedProvider(
        invoke("looptool__step", {"value": "1"}),
        invoke("looptool__step", {"value": "2"}),
        answer("新一轮独处正常执行"),
    )
    enable(kernel, provider)
    setting(kernel, "execution", max_steps=3)
    setting(
        kernel,
        "scheduler",
        autonomous_enabled=True,
        idle_interval_seconds=60,
        auto_retire_exhausted_idle=True,
    )
    clock.advance(seconds=3600)
    first = await kernel.scheduler.step()
    assert first["result"]["status"] == "cancelled"
    assert first["result"]["retired"] is True
    assert kernel.scheduler.jobs()[0]["status"] == "done"

    # 等待空闲间隔后，新的自主独处活动可以正常拉起，不会被前一次 held 饿死。
    clock.advance(seconds=120)
    second = await kernel.scheduler.step()
    assert second["status"] == "dispatched"
    assert second["result"]["status"] == "completed", second


async def test_keep_awake_blocks_model_sleep_and_on_demand_summary_is_visible(kernel, clock):
    """keep_awake_until 期间拦截 life__sleep；按需能力目录对受众可见且隔离。"""
    kernel.plugins.register(
        Plugin(
            Manifest(
                id="labbox",
                name="实验沙盒",
                version="1.0.0",
                description="隔离代码执行沙盒",
                when_to_use="需要运行 Python 或 Shell 实验时",
            ),
            (Tool("run", "运行脚本", EchoArgs, lambda _c, _a: ToolResult(), effect="local"),),
            on_demand=True,
        )
    )
    offer = kernel.plugins.offer("idle")
    assert "labbox（实验沙盒）" in offer["instructions"]

    kernel.body.keep_awake(
        AwakeOverride(expected_revision=kernel.body.inspect()["edit_revision"], minutes=60)
    )
    aid = kernel.activities.create(ActivityRequest(kind="idle", goal="夜航", origin="autonomous"))[
        "id"
    ]
    kernel.activities.claim(aid)
    wake = clock.now() + timedelta(hours=6)
    with pytest.raises(Conflict, match="保持清醒"):
        kernel.scheduler.choose_sleep(
            aid, SleepRequest(earliest_wake_at=wake, latest_wake_at=wake, reason="想睡")
        )


def test_strip_json_fence_and_observation_fields():
    fenced = '```json\n{"observation": "图里是一只橘猫"}\n```'
    assert strip_json_fence(fenced) == '{"observation": "图里是一只橘猫"}'
    reply = ModelReply(text=fenced, finish_reason="stop")
    assert observation_fields(reply, {"observation"}) == {"observation": "图里是一只橘猫"}


def test_chromium_error_preserves_sanitized_cause(tmp_path, monkeypatch):
    class FakePlaywright:
        def start(self):
            raise RuntimeError("Failed to launch https://secret.example/path?token=abc")

    monkeypatch.setitem(
        sys.modules,
        "playwright.sync_api",
        SimpleNamespace(sync_playwright=lambda: FakePlaywright()),
    )
    browser = Chromium(tmp_path)
    with pytest.raises(BrowserUnavailable) as exc:
        browser.open("https://example.com", "@self", visible=False)
    msg = str(exc.value)
    assert "无法打开独立浏览器" in msg
    assert "RuntimeError" in msg
    assert "token=abc" not in msg


def test_autonomous_public_web_tool_memory_can_be_shared_while_private_chat_stays_scoped(
    tmp_path, clock
):
    """自主公网冲浪的 browser 工具回执允许跨会话分享，私聊内浏览器回执仍严格隔离。"""
    from mkbot.domain.errors import Conflict
    from mkbot.domain.models import ActivityRequest
    from mkbot.memory.contracts import MemoryProposal
    from mkbot.runtime.kernel import Kernel

    k = Kernel(tmp_path, clock)
    try:
        idle = k.activities.create(
            ActivityRequest(kind="idle", goal="逛逛 B 站", origin="autonomous")
        )
        priv = k.activities.create(
            ActivityRequest(
                kind="chat", goal="帮查网页", origin="user", conversation_id="chat:alice"
            )
        )
        k.activities.claim(idle["id"])
        k.activities.claim(priv["id"])
        now = clock.now().isoformat()
        with k.db.transaction() as tx:
            tx.execute(
                "INSERT INTO work(id,activity_id,kind,status,detail,started_at,finished_at) "
                "VALUES(?,?,?,?,?,?,?)",
                ("w-idle-1", idle["id"], "tool", "completed", "", now, now),
            )
            tx.execute(
                "INSERT INTO work(id,activity_id,kind,status,detail,started_at,finished_at) "
                "VALUES(?,?,?,?,?,?,?)",
                ("w-priv-1", priv["id"], "tool", "completed", "", now, now),
            )
            tx.execute(
                "INSERT INTO tool_calls(id,activity_id,invocation_key,fingerprint,tool,work_id,"
                "status,result,started_at,finished_at,evidence_kind,arguments,effect) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "web-idle-1",
                    idle["id"],
                    "k1",
                    "fp1",
                    "browser__goto",
                    "w-idle-1",
                    "succeeded",
                    '{"ok":true,"data":{"url":"https://www.bilibili.com/","title":"B站"}}',
                    now,
                    now,
                    "read",
                    '{"url":"https://www.bilibili.com/"}',
                    "read_only",
                ),
            )
            tx.execute(
                "INSERT INTO tool_calls(id,activity_id,invocation_key,fingerprint,tool,work_id,"
                "status,result,started_at,finished_at,evidence_kind,arguments,effect) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "web-priv-1",
                    priv["id"],
                    "k2",
                    "fp2",
                    "browser__goto",
                    "w-priv-1",
                    "succeeded",
                    '{"ok":true,"data":{"url":"https://example.com/","title":"私聊查的网页"}}',
                    now,
                    now,
                    "read",
                    '{"url":"https://example.com/"}',
                    "read_only",
                ),
            )
        k.memory.select_sources(idle["id"], ["tool:web-idle-1"])
        k.memory.select_sources(priv["id"], ["tool:web-priv-1"])

        # Simulate real idle context: activity:<id> (@self) AND an @self memory that inherited
        # a public ["*"] operator-seeded memory as a scope dependency!
        op_source = k.memory.operator_source("公开的世界观背景", scope=["*"])
        pub_op = k.memory.propose(
            MemoryProposal(
                kind="opinion",
                subjects=["self"],
                content="公开的世界观背景",
                source_refs=[op_source],
                use_scope=["*"],
                disclosure_scope=["*"],
            ),
            operator=True,
        )
        k.memory.select_refs(idle["id"], [{"id": pub_op["id"], "revision": pub_op["revision"]}])
        self_only = k.memory.propose(
            MemoryProposal(
                kind="experience",
                subjects=["self"],
                content="之前仅内部保存的冲浪笔记",
                source_refs=["tool:web-idle-1"],
                disclosure_scope=["@self"],
            ),
            activity_id=idle["id"],
        )
        assert self_only["disclosure_scope"] == ["@self"]
        k.memory.select_refs(
            idle["id"], [{"id": self_only["id"], "revision": self_only["revision"]}]
        )
        with k.db.transaction() as tx:
            k.memory.select_activity_scope_in(tx, idle["id"], idle["id"])

        mem = k.memory.propose(
            MemoryProposal(
                kind="experience",
                subjects=["self"],
                content="刚在 B 站刷到一个超有趣的视频",
                source_refs=["tool:web-idle-1"],
                disclosure_scope=["*"],
            ),
            activity_id=idle["id"],
        )
        assert mem["disclosure_scope"] == ["*"]
        assert k.memory._usable(mem, "tencent:101:private:USER_1") is True

        # Same idle activity can immediately propose outreach share citing the new memory!
        from mkbot.runtime.outreach_contracts import ContactPolicy, OutreachProposal

        with k.db.transaction() as tx:
            tx.execute(
                "INSERT INTO channel_routes VALUES('tencent:101:private:USER_1',"
                "'tencent','101','private','USER_1')"
            )
        setting(k, "outreach", enabled=True)
        k.outreach.edit_target(
            "tencent:101:private:USER_1",
            ContactPolicy(
                expected_revision=0,
                enabled=True,
                label="伙伴",
                allow_shares=True,
            ),
        )
        k.outreach.catalog(idle["id"])
        proposal = k.outreach.propose(
            OutreachProposal(
                conversation_id="tencent:101:private:USER_1",
                kind="share",
                memories=[{"id": mem["id"], "revision": mem["revision"]}],
                rationale="刚刷到超有趣的视频想分享给伙伴",
            ),
            activity_id=idle["id"],
            key="share-1",
        )
        assert proposal["status"] == "waiting"

        with pytest.raises(Conflict, match="扩大来源范围"):
            k.memory.propose(
                MemoryProposal(
                    kind="experience",
                    subjects=["self"],
                    content="私聊中查到的网页",
                    source_refs=["tool:web-priv-1"],
                    disclosure_scope=["*"],
                ),
                activity_id=priv["id"],
            )

        # Operator-origin restricted goal in idle context must still block public web publishing.
        op_work = k.activities.create(
            ActivityRequest(kind="work", goal="操作者的内部私密目标", origin="operator")
        )
        with k.db.transaction() as tx:
            k.memory.select_activity_scope_in(tx, op_work["id"], idle["id"])
        with pytest.raises(Conflict, match="扩大来源范围"):
            k.memory.propose(
                MemoryProposal(
                    kind="experience",
                    subjects=["self"],
                    content="带私密操作者上下文时不能借网页外发",
                    source_refs=["tool:web-idle-1"],
                    disclosure_scope=["*"],
                ),
                activity_id=idle["id"],
            )
    finally:
        k.close()


def test_skill_directory_search_falls_back_to_partial_match_on_multi_word_queries():
    """多词查询严格 AND 无命中时回退到按命中词数排序，避免搜 'mcp_computer 书桌' 返回空。"""
    from mkbot.plugins.discovery import search_page

    rows = {
        "skills": {
            "id": "skills",
            "name": "技能目录",
            "description": "目录",
            "on_demand": False,
            "binding": {"id": "skills", "version": "1", "revision": 1, "dependencies": {}},
        },
        "mcp_computer": {
            "id": "mcp_computer",
            "name": "电脑工作区",
            "description": "沙箱文件读写与命令执行",
            "when_to_use": "需要读写文件时",
            "on_demand": True,
            "binding": {"id": "mcp_computer", "version": "1", "revision": 1, "dependencies": {}},
        },
        "browser": {
            "id": "browser",
            "name": "浏览器",
            "description": "上网冲浪与网页检索",
            "when_to_use": "浏览公开网页",
            "on_demand": True,
            "binding": {"id": "browser", "version": "1", "revision": 1, "dependencies": {}},
        },
    }
    page = search_page(rows, {"skills"}, "skills", "mcp_computer 书桌 文件", 0)
    assert [item[0] for item in page["matches"]] == ["mcp_computer"]
    # Single-word unmatched query still returns empty.
    assert search_page(rows, {"skills"}, "skills", "完全不存在的能力", 0)["matches"] == []


def test_circadian_guard_blocks_premature_high_energy_overnight_sleep(tmp_path):
    """开启作息节律时，精力充足且远未到就寝时间不能提前睡大觉；临近就寝时间则放行。"""
    from datetime import UTC, datetime, timedelta

    from mkbot.domain.errors import Conflict
    from mkbot.domain.models import ActivityRequest, SleepRequest
    from mkbot.runtime.clock import ManualClock
    from mkbot.runtime.kernel import Kernel

    # 21:40 Asia/Shanghai == 13:40 UTC
    clock = ManualClock(datetime(2026, 12, 6, 13, 40, tzinfo=UTC))
    k = Kernel(tmp_path, clock)
    try:
        setting(
            k,
            "body",
            circadian_enabled=True,
            sleep_time="23:30",
            wake_time="08:30",
            timezone="Asia/Shanghai",
            idle_energy_threshold=20.0,
        )
        idle = k.activities.create(
            ActivityRequest(kind="idle", goal="自由活动", origin="autonomous")
        )
        k.activities.claim(idle["id"])
        overnight = SleepRequest(
            earliest_wake_at=clock.now() + timedelta(hours=10),
            latest_wake_at=clock.now() + timedelta(hours=11),
        )
        with pytest.raises(Conflict, match="离设定就寝时间"):
            k.scheduler.choose_sleep(idle["id"], overnight)

        # Advance to 23:10 Asia/Shanghai (within 30 min of 23:30 bedtime) -> allowed even if
        # minimum_awake_until is still in the future!
        clock.advance(seconds=90 * 60)
        with k.db.transaction() as tx:
            row = json.loads(
                tx.execute("SELECT state FROM body_state WHERE id='main'").fetchone()["state"]
            )
            row["minimum_awake_until"] = (clock.now() + timedelta(minutes=20)).isoformat()
            tx.execute("UPDATE body_state SET state=? WHERE id='main'", (json.dumps(row),))
        res = k.scheduler.choose_sleep(idle["id"], overnight)
        assert res["accepted"] is True
    finally:
        k.close()
