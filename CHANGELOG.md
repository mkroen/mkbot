# 更新记录

## 0.2.0a1

核心架构重构，围绕「日常可用、有自我延续、可扩展的自主角色」重新收口：

- **渠道插件化**：将 OneBot v11 与腾讯官方 QQ 机器人拆分为独立可安装包（`contrib/channels/`），核心代码零耦合，Web 面板按插件 Schema 动态呈现。
- **精简存储与非阻塞服务**：折叠历史迁移为干净的 `v1` 单一 Schema；备份收口为 SQLite 在线快照 + SHA-256 校验；同步数据库 HTTP 路由全面切换为非阻塞线程池执行。
- **混合模型网关**：新增 Google Gemini 原生 REST 适配器，支持按供应商独立配置代理、本地 `$0` 免费模型默认定价与 Qwen/DeepSeek 采样参数。
- **Octopus 风格自我延续与自然提示词**：新增角色手记与醒后便签（`journal`），精简对本地小模型友好的自然系统提示词。
- **完整富媒体与真实浏览器**：补齐视频内联播放与 FFmpeg 关键帧视觉识读；Playwright 浏览器升级为支持 `goto` / `search` / `click` / `type` / `scroll` / `back` / `screenshot` 与域名策略、人工接管。
- **开放插件与 MCP 生态**：内置零依赖 MCP 客户端（`stdio` 与 Streamable HTTP），支持 `.data/plugins/*.py` 本地插件与 `.data/skills/*.md` Markdown 技能卡；新增 `mkbot plugins` CLI。
- **全新 6 模块 Web 工作台**：重写为零构建、严格 CSP 兼容的 6 视图界面（私聊对话、生活动态、记忆与人物、消息渠道、插件与 MCP、设置与模型）。

## 0.1.0a1

- 初始公开版本：自主角色运行时、记忆隐私边界、昼夜调度、内置私聊工作台与诊断基础。
