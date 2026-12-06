# 插件、渠道插件、MCP 与技能扩展指南

`mkbot` 提供 4 种零侵入扩展方式，全部自动继承预算控制、幂等回执、睡眠守卫和会话隐私隔离：

## 1. 接入 MCP 服务器（最快、生态最丰富）

在 Web 工作台「插件与 MCP」页面（或 `PUT /api/config/mcp`）添加配置，保存后点击「同步工具」即可挂载：

```json
{
  "servers": [
    {
      "name": "filesystem",
      "transport": "stdio",
      "command": "npx",
      "args": ["-y", "@modelcontextprotocol/server-filesystem", "D:/shared-notes"],
      "description": "读写共享笔记目录",
      "on_demand": true
    },
    {
      "name": "remote_tools",
      "transport": "http",
      "url": "https://example.com/mcp",
      "headers": { "Authorization": "Bearer ..." },
      "on_demand": true,
      "effect": "local",
      "timeout_seconds": 180,
      "auto_sync": true,
      "blocked_tools": ["browser_*"]
    }
  ]
}
```

挂载后工具以 `mcp_<name>__<tool>` 注册，默认 `on_demand: true`（在系统提示中展示精简按需目录，角色需要时通过 `skills__search` / `skills__open` 加载）。服务启动时会自动同步所有 `enabled: true` 且 `auto_sync: true` 的 MCP 服务器；对于隔离沙盒或计算型 MCP，建议将 `effect` 设为 `"local"` 或 `"read_only"` 并按需配置 `allowed_tools` / `blocked_tools` 过滤冗余工具。

## 2. Markdown 技能卡（零代码）

直接将 `.md` 文件放入 `.data/skills/`，重启即可被角色按需检索和使用：

```markdown
---
id: coffee_guide
name: 手冲咖啡指南
description: 常见手冲咖啡豆的水温与粉水比参考
when_to_use: 聊到咖啡冲煮比例或水温时
audience: "*"
---
浅烘豆推荐水温 91~93℃，粉水比 1:15，闷蒸 30 秒。
```

## 3. 本地 Python 插件（无需打包）

直接将 `.py` 文件放入 `.data/plugins/` 并导出 `register()` 函数：

```python
from pydantic import Field
from mkbot.domain.models import StrictModel
from mkbot.plugins.contracts import Manifest, Plugin, Tool, ToolResult

class RollArgs(StrictModel):
    sides: int = Field(default=6, ge=2, le=100)

async def roll(_ctx, args: RollArgs) -> ToolResult:
    import random
    return ToolResult(data={"value": random.randint(1, args.sides)})

def register() -> Plugin:
    return Plugin(
        Manifest(id="dice", name="掷骰子", version="1.0.0", description="随机掷骰子"),
        (Tool("roll", "掷一次指定面数的骰子", RollArgs, roll),),
    )
```

需要发布给他人使用时，也可通过 `pyproject.toml` 注册 `[project.entry-points."mkbot.plugins"]`。

## 4. 消息渠道插件（`mkbot.channels`）

外部 IM 平台（如 QQ、Telegram、Discord）通过 Python entry point `mkbot.channels` 接入，继承 `mkbot.channels.adapters.ChannelAdapter` 即可自动出现在 Web 工作台的「消息渠道」页并动态渲染配置界面。

参考内置示例包：
- `contrib/channels/mkbot-channel-onebot`
- `contrib/channels/mkbot-channel-tencent`
