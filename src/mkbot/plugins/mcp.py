"""零额外依赖的 MCP (Model Context Protocol) 客户端：支持 stdio 与 Streamable HTTP。"""

from __future__ import annotations

import asyncio
import fnmatch
import json
import logging
import os
import re
from contextlib import suppress
from typing import TYPE_CHECKING, Any, Literal

import httpx
from pydantic import Field, field_validator, model_validator

from mkbot.domain.errors import Conflict, NotFound
from mkbot.domain.models import StrictModel
from mkbot.plugins.contracts import DynamicArgs, Manifest, Plugin, Tool, ToolResult
from mkbot.runtime.clock import timestamp

if TYPE_CHECKING:
    from mkbot.runtime.kernel import Kernel

PROTOCOL_VERSION = "2024-11-05"
SERVER_NAME_RE = r"^[a-z][a-z0-9_]{0,23}$"
logger = logging.getLogger(__name__)


class McpServerConfig(StrictModel):
    name: str = Field(pattern=SERVER_NAME_RE)
    transport: Literal["stdio", "http"] = "stdio"
    enabled: bool = True
    description: str = Field(default="", max_length=500)
    command: str | None = Field(default=None, max_length=500)
    args: list[str] = Field(default_factory=list, max_length=64)
    env: dict[str, str] = Field(default_factory=dict, max_length=64)
    url: str | None = Field(default=None, max_length=1000)
    headers: dict[str, str] = Field(default_factory=dict, max_length=32)
    timeout_seconds: float = Field(default=30.0, ge=1.0, le=600.0)
    audience: str = Field(default="*", min_length=1, max_length=200)
    on_demand: bool = True
    effect: Literal["external", "local", "read_only"] = "external"
    auto_sync: bool = True
    allowed_tools: list[str] = Field(default_factory=list, max_length=128)
    blocked_tools: list[str] = Field(default_factory=list, max_length=128)

    @field_validator("allowed_tools", "blocked_tools")
    @classmethod
    def clean_tool_filters(cls, values: list[str]) -> list[str]:
        cleaned = [item.strip() for item in values if item and item.strip()]
        if len(cleaned) != len(values):
            raise ValueError("工具过滤模式不能为空字符串")
        return list(dict.fromkeys(cleaned))

    @model_validator(mode="after")
    def validate_transport(self):
        if self.transport == "stdio" and not (self.command and self.command.strip()):
            raise ValueError("stdio 传输的 MCP 服务器必须填写 command")
        if self.transport == "http":
            if not (self.url and self.url.strip().startswith(("http://", "https://"))):
                raise ValueError("http 传输的 MCP 服务器必须填写有效的 http(s) url")
        return self


class McpSettings(StrictModel):
    servers: list[McpServerConfig] = Field(default_factory=list, max_length=32)

    @model_validator(mode="after")
    def unique_names(self):
        names = [s.name for s in self.servers]
        if len(names) != len(set(names)):
            raise ValueError("MCP 服务器名称不能重复")
        return self


def _sanitize_tool_name(raw: str, taken: set[str]) -> str:
    cleaned = re.sub(r"[^a-z0-9_]+", "_", raw.lower()).strip("_")
    if not cleaned or not cleaned[0].isalpha():
        cleaned = "t_" + cleaned
    base = cleaned[:36]
    candidate = base
    suffix = 2
    while candidate in taken:
        candidate = f"{base[:33]}_{suffix}"
        suffix += 1
    taken.add(candidate)
    return candidate


def _extract_result_payload(result: dict[str, Any]) -> ToolResult:
    if result.get("isError"):
        parts = [
            item.get("text", "")
            for item in result.get("content", [])
            if isinstance(item, dict) and item.get("text")
        ]
        return ToolResult(ok=False, error="\n".join(parts)[:2000] or "MCP 工具返回错误")
    content = result.get("content", [])
    texts = [
        item.get("text", "")
        for item in content
        if isinstance(item, dict) and item.get("type") == "text"
    ]
    data: dict[str, Any] = {}
    if texts:
        joined = "\n".join(texts)
        data["text"] = joined[:30_000]
        if len(joined) > 30_000:
            data["truncated"] = True
    if "structuredContent" in result and isinstance(result["structuredContent"], dict):
        data["structured"] = result["structuredContent"]
    if not data:
        data["raw"] = result
    return ToolResult(data=data)


class McpClient:
    """按单次操作连接 stdio 或 Streamable HTTP MCP 服务端，不留僵尸后台进程。"""

    def __init__(self, config: McpServerConfig) -> None:
        self.config = config

    async def _rpc_http(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            **self.config.headers,
        }
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(
                self.config.timeout_seconds, connect=min(10.0, self.config.timeout_seconds)
            ),
            trust_env=False,
        ) as client:
            init_resp = await client.post(
                self.config.url,
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": PROTOCOL_VERSION,
                        "capabilities": {},
                        "clientInfo": {"name": "mkbot", "version": "0.2.0"},
                    },
                },
            )
            init_resp.raise_for_status()
            if session_id := init_resp.headers.get("mcp-session-id"):
                headers["Mcp-Session-Id"] = session_id
            resp = await client.post(
                self.config.url,
                headers=headers,
                json={"jsonrpc": "2.0", "id": 2, "method": method, "params": params},
            )
            resp.raise_for_status()
            return self._parse_http_body(resp)

    @staticmethod
    def _parse_http_body(resp: httpx.Response) -> dict[str, Any]:
        ctype = (resp.headers.get("content-type") or "").lower()
        if "text/event-stream" in ctype:
            last_data = None
            for line in resp.text.splitlines():
                if line.startswith("data:"):
                    raw = line[5:].strip()
                    if raw:
                        with suppress(ValueError):
                            parsed = json.loads(raw)
                            if isinstance(parsed, dict) and (
                                "result" in parsed or "error" in parsed
                            ):
                                last_data = parsed
            if last_data is None:
                raise Conflict("MCP HTTP 流未返回有效 JSON-RPC 响应")
            body = last_data
        else:
            body = resp.json()
        if "error" in body:
            err = body["error"]
            msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
            raise Conflict(f"MCP 错误：{msg}")
        return body.get("result") or {}

    async def _rpc_stdio(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        env = os.environ.copy()
        env.update(self.config.env)
        proc = await asyncio.create_subprocess_exec(
            self.config.command,
            *self.config.args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        assert proc.stdin is not None and proc.stdout is not None

        async def send(payload: dict[str, Any]) -> None:
            proc.stdin.write((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
            await proc.stdin.drain()

        async def read_response(target_id: int) -> dict[str, Any]:
            while True:
                line = await asyncio.wait_for(
                    proc.stdout.readline(), timeout=self.config.timeout_seconds
                )
                if not line:
                    err = ""
                    if proc.stderr:
                        with suppress(Exception):
                            err = (await proc.stderr.read(1024)).decode("utf-8", errors="replace")
                    raise Conflict(f"MCP 进程提前退出：{err.strip() or '无输出'}")
                text = line.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                try:
                    msg = json.loads(text)
                except ValueError:
                    continue
                if isinstance(msg, dict) and msg.get("id") == target_id:
                    if "error" in msg:
                        detail = msg["error"]
                        err_text = (
                            detail.get("message", detail) if isinstance(detail, dict) else detail
                        )
                        raise Conflict(f"MCP 错误：{err_text}")
                    return msg.get("result") or {}

        try:
            await send(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": PROTOCOL_VERSION,
                        "capabilities": {},
                        "clientInfo": {"name": "mkbot", "version": "0.2.0"},
                    },
                }
            )
            await read_response(1)
            await send({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
            await send({"jsonrpc": "2.0", "id": 2, "method": method, "params": params})
            return await read_response(2)
        finally:
            with suppress(Exception):
                proc.stdin.close()
            if proc.returncode is None:
                with suppress(ProcessLookupError):
                    proc.terminate()
                with suppress(Exception):
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                if proc.returncode is None:
                    with suppress(ProcessLookupError):
                        proc.kill()

    async def list_tools(self) -> list[dict[str, Any]]:
        rpc = self._rpc_http if self.config.transport == "http" else self._rpc_stdio
        result = await rpc("tools/list", {})
        tools = result.get("tools") or []
        return [item for item in tools if isinstance(item, dict) and item.get("name")]

    async def call_tool(self, tool_name: str, arguments: dict[str, Any]) -> ToolResult:
        rpc = self._rpc_http if self.config.transport == "http" else self._rpc_stdio
        result = await rpc("tools/call", {"name": tool_name, "arguments": arguments})
        return _extract_result_payload(result)


class McpManager:
    def __init__(self, kernel: Kernel) -> None:
        self.k = kernel
        self._state: dict[str, dict[str, Any]] = {}

    def settings(self) -> McpSettings:
        try:
            return McpSettings.model_validate(self.k.config.get("mcp")["content"])
        except NotFound:
            return McpSettings()

    def servers(self) -> list[dict[str, Any]]:
        cfg = self.settings()
        items = []
        for server in cfg.servers:
            pid = f"mcp_{server.name}"
            info = self._state.get(server.name, {})
            items.append(
                {
                    "name": server.name,
                    "plugin_id": pid,
                    "transport": server.transport,
                    "enabled": server.enabled,
                    "description": server.description,
                    "audience": server.audience,
                    "on_demand": server.on_demand,
                    "effect": server.effect,
                    "timeout_seconds": server.timeout_seconds,
                    "auto_sync": server.auto_sync,
                    "allowed_tools": server.allowed_tools,
                    "blocked_tools": server.blocked_tools,
                    "synced": pid in self.k.plugins.plugins,
                    "tool_count": info.get("tool_count", 0),
                    "tools": info.get("tools", []),
                    "synced_at": info.get("synced_at"),
                    "last_error": info.get("last_error"),
                }
            )
        return items

    @staticmethod
    def _tool_permitted(server: McpServerConfig, remote_name: str, local_name: str) -> bool:
        names = (remote_name, local_name)
        if server.allowed_tools and not any(
            fnmatch.fnmatchcase(name, pattern) for name in names for pattern in server.allowed_tools
        ):
            return False
        if server.blocked_tools and any(
            fnmatch.fnmatchcase(name, pattern) for name in names for pattern in server.blocked_tools
        ):
            return False
        return True

    def _build_plugin(self, server: McpServerConfig, remote_tools: list[dict[str, Any]]) -> Plugin:
        client = McpClient(server)
        taken: set[str] = set()
        wrapped: list[Tool] = []
        for spec in remote_tools:
            remote_name = str(spec["name"])
            local_name = _sanitize_tool_name(remote_name, taken)
            if not self._tool_permitted(server, remote_name, local_name):
                continue
            desc = str(spec.get("description") or f"MCP 工具 {remote_name}")[:1000]
            schema = spec.get("inputSchema")
            if not isinstance(schema, dict) or schema.get("type") != "object":
                schema = {"type": "object", "properties": {}}

            def make_handler(target: str, limit: float = server.timeout_seconds):
                async def invoke(_ctx, args: DynamicArgs) -> ToolResult:
                    try:
                        return await asyncio.wait_for(
                            client.call_tool(target, args.model_dump()),
                            timeout=limit,
                        )
                    except (TimeoutError, Conflict, httpx.HTTPError, OSError) as exc:
                        detail = str(exc).strip()
                        if not detail:
                            detail = (
                                f"MCP 工具调用超时（>{limit:g}s）"
                                if isinstance(exc, (TimeoutError, httpx.TimeoutException))
                                else f"MCP 调用失败：{type(exc).__name__}"
                            )
                        return ToolResult(ok=False, error=detail[:1800])

                return invoke

            wrapped.append(
                Tool(
                    name=local_name,
                    description=desc,
                    arguments=DynamicArgs,
                    handler=make_handler(remote_name),
                    effect=server.effect,
                    # 外层留出超时余量，确保内部 wait_for 先返回错误而非锁死为 unknown。
                    timeout_seconds=min(server.timeout_seconds + 15.0, 615.0),
                    evidence_kind="observation",
                    raw_schema=schema,
                )
            )
        return Plugin(
            Manifest(
                id=f"mcp_{server.name}",
                name=f"MCP · {server.name}",
                version="1.0.0",
                description=server.description or f"通过 MCP ({server.transport}) 接入的外部工具集",
                when_to_use=server.description or f"需要使用 {server.name} 提供的外部工具时",
                audience=server.audience,
            ),
            tuple(wrapped),
            on_demand=server.on_demand,
        )

    async def sync_server(self, name: str) -> dict[str, Any]:
        cfg = self.settings()
        server = next((s for s in cfg.servers if s.name == name), None)
        if not server:
            raise NotFound(f"未找到名为 {name} 的 MCP 服务器配置")
        if not server.enabled:
            raise Conflict("该 MCP 服务器已禁用，请先启用后再同步")
        client = McpClient(server)
        try:
            remote_tools = await client.list_tools()
            plugin = self._build_plugin(server, remote_tools)
            self.k.plugins.register_dynamic(plugin, source=f"mcp:{server.name}")
            self._state[server.name] = {
                "tool_count": len(plugin.tools),
                "tools": [f"{plugin.manifest.id}__{t.name}" for t in plugin.tools],
                "synced_at": timestamp(self.k.clock.now()),
                "last_error": None,
            }
        except Exception as exc:
            self._state[server.name] = {
                "tool_count": 0,
                "tools": [],
                "synced_at": timestamp(self.k.clock.now()),
                "last_error": str(exc)[:500],
            }
            raise Conflict(f"同步 MCP 服务器 {name} 失败：{exc}") from exc
        return next(item for item in self.servers() if item["name"] == name)

    async def sync_enabled(self) -> list[dict[str, Any]]:
        """启动时自动同步所有启用且允许 auto_sync 的 MCP 服务器，单个失败不阻塞启动。"""
        results: list[dict[str, Any]] = []
        for server in self.settings().servers:
            if not (server.enabled and server.auto_sync):
                continue
            try:
                results.append(await self.sync_server(server.name))
            except Exception as exc:
                logger.warning("启动自动同步 MCP 服务器 %s 失败: %s", server.name, exc)
        return results
