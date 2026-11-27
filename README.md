# mkbot

一个拥有持续记忆、昼夜作息、真实浏览器与开放插件生态的**自主角色运行框架**。

与只被动回复的聊天机器人不同，`mkbot` 围绕「**活着的角色**」设计（灵感参考 [Octopus Initiative](https://vechenkov.info/blog/octopus-initiative)）：

- **日常可用、完整富媒体私聊面板**：内置 Web 工作台直接支持文字流式回复、引用回复、图片识读、视频关键帧识读与内联播放、语音收听与朗读、TXT/Markdown/PDF/Word/Excel 文档读取。
- **真正有自我延续的生活循环**：单调度器 + 昼夜节律（睡眠期零 LLM 调用）+ 角色手记与醒后便签（`journal`）+ 自主计划与好奇心 + 隐私隔离记忆（`@self` / 私聊 / 群聊互不越界，支持彻底遗忘与追溯隔离）。
- **可自主上网的真实浏览器**：基于 Playwright，支持自主打开网址（`goto`）、网页搜索（`search`）、阅读页面（`observe`/`capture`）、点击与填写表单（`click`/`type`）、滚动/后退、网页截图发送聊天，以及域名策略与人工接管。
- **混合模型网关（本地免费 + 云端强模型）**：原生支持 **OpenAI 兼容接口（含本地 vLLM / Ollama / llama.cpp，零费用、本地直连免代理）** 与 **Google Gemini 原生 REST API**，支持按供应商独立配置代理（`proxy_url`）与本地小模型采样参数。
- **彻底解耦的插件与 MCP 生态**：
  - **消息渠道插件**：OneBot v11 与腾讯官方 QQ 机器人已独立维护在 `contrib/channels/`，按需 `pip install` 即可自动接入。
  - **MCP 服务器**：内置零依赖 MCP 客户端（支持 `stdio` 和 `Streamable HTTP`），接入后自动享有预算、幂等回执、睡眠守卫和按需加载。
  - **本地扩展**：直接把 `.py` 插件放入 `.data/plugins/`，或把 Markdown 技能卡放入 `.data/skills/` 即可生效。

---

## 快速开始

### 1. 安装依赖

需要 Python 3.12+：

```bash
uv sync
# 如需使用真实浏览器，再安装 Playwright 可选依赖与浏览器：
uv sync --extra browser
```

### 2. 初始化并启动工作台

```bash
uv run mkbot init
uv run mkbot serve --host 127.0.0.1 --port 8096
```

打开浏览器访问 `http://127.0.0.1:8096`，输入 `.data/admin-token` 中的令牌即可进入 6 模块工作台：

1. **私聊对话**：QQ 级完整富媒体对话（文字、图片、视频、音频、文件、引用、流式输出）
2. **生活动态**：昼夜节律与精力、角色手记与醒后便签、自主计划、实时浏览器画面与人工接管
3. **记忆与人物**：记忆检索/添加/遗忘、隐私边界标签、人物关系档案
4. **消息渠道**：动态发现已安装的渠道插件（如 OneBot / 腾讯 QQ）并在线配置
5. **插件与 MCP**：启停插件、配置并一键同步 MCP 外部工具服务器
6. **设置与模型**：角色人格、本地/云端模型与代理预设、调度与浏览器策略、一键快照备份

### 3. 按需安装 QQ 渠道插件（可选）

核心仓库不绑定任何外部 IM 协议。需要接 QQ 时按需安装：

```bash
# OneBot v11（兼容 NapCat / Lagrange / LLOneBot）
uv pip install -e contrib/channels/mkbot-channel-onebot

# 腾讯官方 QQ 机器人
uv pip install -e contrib/channels/mkbot-channel-tencent
```

安装后重启 `mkbot serve`，对应渠道会自动出现在「消息渠道」页面。

### 4. 常用 CLI 命令

```bash
uv run mkbot init                       # 初始化本地实例和 admin-token
uv run mkbot serve --port 8096          # 启动服务与 Web 工作台
uv run mkbot plugins                    # 查看已加载插件、渠道插件和 MCP 服务器
uv run mkbot backup ./my-backup         # 创建 SQLite 在线快照 + 附件完整性清单
uv run mkbot backup-verify ./my-backup  # 校验快照 SHA-256 完整性
uv run mkbot restore ./my-backup --to ./restored-data --point <sha256>
uv run mkbot memory-replay              # 运行离线记忆隐私/遗忘不变量回放测试
```

---

## 进阶文档

- [系统架构与核心不变量](docs/architecture.md)
- [模型配置指南（本地 2×2080Ti + OpenAI / Google Gemini 与代理）](docs/models-guide.md)
- [插件、渠道插件、MCP 与 Markdown 技能开发指南](docs/plugin-guide.md)
