"""MCP (stdio / HTTP) 与本地目录插件 / Markdown 技能卡端到端离线测试。"""

from __future__ import annotations

import json
import sys
from contextlib import closing

import httpx
from fastapi.testclient import TestClient
from test_scheduler import setting

from mkbot.api.app import create_app
from mkbot.domain.models import ActivityRequest
from mkbot.models.contracts import ToolCall
from mkbot.runtime.kernel import Kernel

FAKE_STDIO_MCP = """
import json, sys
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    mid = msg.get("id")
    method = msg.get("method")
    if method == "initialize":
        resp = {
            "jsonrpc": "2.0",
            "id": mid,
            "result": {"protocolVersion": "2024-11-05", "capabilities": {}},
        }
    elif method == "tools/list":
        resp = {
            "jsonrpc": "2.0",
            "id": mid,
            "result": {
                "tools": [
                    {
                        "name": "get-weather",
                        "description": "查询指定城市天气",
                        "inputSchema": {
                            "type": "object",
                            "properties": {"city": {"type": "string"}},
                            "required": ["city"],
                        },
                    }
                ]
            },
        }
    elif method == "tools/call":
        args = msg["params"]["arguments"]
        resp = {
            "jsonrpc": "2.0",
            "id": mid,
            "result": {
                "content": [{"type": "text", "text": f"{args['city']} 今日晴 24℃"}]
            },
        }
    else:
        continue
    sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\\n")
    sys.stdout.flush()
"""


async def test_stdio_mcp_server_sync_and_tool_execution(tmp_path, clock):
    server_script = tmp_path / "fake_mcp.py"
    server_script.write_text(FAKE_STDIO_MCP, encoding="utf-8")
    with closing(Kernel(tmp_path / "inst", clock)) as k:
        setting(
            k,
            "mcp",
            servers=[
                {
                    "name": "weather",
                    "transport": "stdio",
                    "command": sys.executable,
                    "args": [str(server_script)],
                    "description": "天气查询 MCP",
                    "on_demand": False,
                }
            ],
        )
        synced = await k.mcp.sync_server("weather")
        assert synced["synced"] is True
        assert synced["tool_count"] == 1
        assert synced["tools"] == ["mcp_weather__get_weather"]

        aid = k.activities.create(ActivityRequest(kind="idle", goal="查天气", origin="autonomous"))[
            "id"
        ]
        k.activities.claim(aid)
        result = await k.plugins.execute(
            aid,
            "mcp-1",
            ToolCall(id="t1", name="mcp_weather__get_weather", arguments={"city": "上海"}),
        )
        assert result.ok and result.data["text"] == "上海 今日晴 24℃"


async def test_http_mcp_server_via_mock_transport(tmp_path, clock, monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        method = body["method"]
        if method == "initialize":
            return httpx.Response(
                200,
                headers={"Mcp-Session-Id": "sess-42"},
                json={
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {"protocolVersion": "2024-11-05"},
                },
            )
        if method == "tools/list":
            assert request.headers.get("mcp-session-id") == "sess-42"
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {
                        "tools": [
                            {
                                "name": "ping",
                                "description": "健康检查",
                                "inputSchema": {"type": "object", "properties": {}},
                            }
                        ]
                    },
                },
            )
        if method == "tools/call":
            payload = (
                '{"jsonrpc":"2.0","id":2,"result":{"content":[{"type":"text","text":"pong"}]}}'
            )
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                text=f"event: message\ndata: {payload}\n\n",
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    original_client = httpx.AsyncClient

    def patched_client(*args, **kwargs):
        kwargs["transport"] = transport
        return original_client(*args, **kwargs)

    monkeypatch.setattr("mkbot.plugins.mcp.httpx.AsyncClient", patched_client)
    token = "test-mcp-http-admin-token"
    with TestClient(create_app(tmp_path / "http-inst", token, clock=clock)) as client:
        headers = {"Authorization": f"Bearer {token}"}
        cfg = client.get("/api/config/mcp", headers=headers).json()
        put = client.put(
            "/api/config/mcp",
            headers=headers,
            json={
                "expected_revision": cfg["revision"],
                "content": {
                    "servers": [
                        {
                            "name": "demo",
                            "transport": "http",
                            "url": "https://mcp.example.invalid/rpc",
                            "on_demand": False,
                        }
                    ]
                },
            },
        )
        assert put.status_code == 200
        synced = client.post("/api/mcp/servers/demo/sync", headers=headers)
        assert synced.status_code == 200 and synced.json()["tools"] == ["mcp_demo__ping"]
        k = client.app.state.kernel
        aid = k.activities.create(ActivityRequest(kind="idle", goal="ping", origin="autonomous"))[
            "id"
        ]
        k.activities.claim(aid)
        res = await k.plugins.execute(
            aid, "p1", ToolCall(id="c1", name="mcp_demo__ping", arguments={})
        )
        assert res.ok and res.data["text"] == "pong"


async def test_local_directory_python_plugin_and_markdown_skill(tmp_path, clock):
    data_dir = tmp_path / "local-ext"
    (data_dir / "plugins").mkdir(parents=True)
    (data_dir / "skills").mkdir(parents=True)
    (data_dir / "plugins" / "dice.py").write_text(
        "from pydantic import Field\n"
        "from mkbot.domain.models import StrictModel\n"
        "from mkbot.plugins.contracts import Manifest, Plugin, Tool, ToolResult\n"
        "class RollArgs(StrictModel):\n"
        "    sides: int = Field(default=6, ge=2, le=100)\n"
        "async def roll(_ctx, args: RollArgs):\n"
        "    return ToolResult(data={'sides': args.sides, 'value': 4})\n"
        "def register():\n"
        "    return Plugin(\n"
        "        Manifest(id='dice', name='骰子', version='1.0.0', description='掷骰子工具'),\n"
        "        (Tool('roll', '掷一次骰子', RollArgs, roll),),\n"
        "    )\n",
        encoding="utf-8",
    )
    (data_dir / "skills" / "coffee_guide.md").write_text(
        "---\n"
        "id: coffee_guide\n"
        "name: 手冲咖啡指南\n"
        "description: 冲煮手冲咖啡的比例和步骤\n"
        "when_to_use: 聊到咖啡冲煮或水温比例时\n"
        "---\n"
        "推荐粉水比 1:15，水温 90~92℃，闷蒸 30 秒。\n",
        encoding="utf-8",
    )
    with closing(Kernel(data_dir, clock)) as k:
        catalog = {row["id"]: row for row in k.plugins.catalog()}
        assert "dice" in catalog and catalog["dice"]["source"] == "local:dice"
        assert (
            "coffee_guide" in catalog and catalog["coffee_guide"]["source"] == "skill:coffee_guide"
        )
        aid = k.activities.create(
            ActivityRequest(kind="idle", goal="测试本地扩展", origin="autonomous")
        )["id"]
        k.activities.claim(aid)
        res = await k.plugins.execute(
            aid, "d1", ToolCall(id="c1", name="dice__roll", arguments={"sides": 20})
        )
        assert res.ok and res.data == {"sides": 20, "value": 4}
        found = await k.plugins.execute(
            aid, "s1", ToolCall(id="c2", name="skills__search", arguments={"query": "手冲咖啡"})
        )
        assert found.ok and any(item[0] == "coffee_guide" for item in found.data["matches"])
