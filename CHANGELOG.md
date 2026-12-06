# 更新记录

## 未发布

围绕本地大模型长时自主运行实测暴露出的性能、稳定性与鲁棒性问题进行系统加固：

- **KV Cache 前缀保活**：将 `运行状态资料` 移至静态上下文末尾，并按间隔（`execution.runtime_refresh_interval_seconds`，默认 `600s`）、恢复执行或关键状态/收尾预算变化按需刷新，避免多轮工具调用每步击穿前缀缓存。
- **MCP 沙盒与运维增强**：支持配置 `effect`（`external` / `local` / `read_only`）、`allowed_tools` / `blocked_tools` 通配过滤、`auto_sync` 启动自动同步，并消除客户端超时与外层注册表超时的竞态，防止沙盒命令超时锁死调度器。
- **本地窗口与思考模型适配**：路由新增 `max_context_tokens`（窗口触顶前主动折叠工具历史）与 `include_reasoning_in_history`（按需剥离历史思考链）；白名单支持 `reasoning_budget` / `chat_template_kwargs`；流式 `finish_reason="length"` 归类为 `output_truncated`，不触发熔断并在多轮工具调用时自动折叠重试。
- **自主调度与鲁棒性**：新增 `scheduler.auto_retire_exhausted_idle`（默认开启），无未决外部副作用的空闲活动耗尽步数/无进展上限时自动归档而不永久阻塞后续独处调度；`life__sleep` 遵守 `keep_awake_until` 人工清醒窗口；按需技能提供精简目录摘要；记忆整理与多模态 JSON 解析兼容 Markdown 代码块；浏览器异常保留脱敏根因摘要。
- **腾讯官方 QQ Bot WebSocket 与主动私聊**：`mkbot-channel-tencent` 修正正式环境令牌接口为 `https://bots.qq.com/app/getAppAccessToken`，新增官方 WebSocket Gateway 接入模式（`transport: "websocket"`，免公网域名回调，支持心跳/重连/续传及 `FRIEND_ADD` / `C2C_MSG_RECEIVE` 路由注册），并支持在 `allow_outreach: true` 下向已授权 C2C 联系人发送主动私聊消息（不带 `msg_id`）。
- **只读实时围观与零干扰浏览镜像**：新增只读接口 `GET /api/live` 与 `GET /api/browser/preview`（绝不抢占角色浏览器控制权或修改工作区版本），分离独立只读围观页 `/live` 与完整管理工作台 `/admin`，支持可选环境变量 `MKBOT_WATCH_PASSWORD` / `MKBOT_ADMIN_PASSWORD` 与 3 秒自动刷新状态、浏览画面截图、网页正文摘录、浏览足迹与分类时间线。
- **自主冲浪公网见闻分享**：`memory.share_autonomous_web_memories`（默认开启）允许角色将自主独处期间浏览公开网页（`browser__*`）所沉淀的记忆用于 `outreach` 跨会话分享，私聊内工具与消息仍严格按原会话隔离。
- **管理端交互式浏览器接管**：新增 `POST /api/browser/interact` 与 `/admin#browser`（「🌐 浏览器接管」）大屏交互工作台，支持在人工接管期间直接在网页画面上鼠标点击、滚轮滚动、中文键盘输入、按键及后退/刷新操作，并与角色自主浏览共享同一持久化 Profile 目录，交回控制权后登录态无缝保留。
- **MaiBot 风格多气泡分段回复与打字节奏**：新增 `channels/splitter.py` 与 `scheduler.reply_split_enabled` / `reply_split_max_bubbles` / `tencent.bubble_delay_seconds`，支持将日常聊天回复自然拆分为 1～3 条短气泡依次发送（自动保护代码块、列表与链接，QQ 官方渠道依次递增 `msg_seq` 并带拟人停顿）。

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
