# 系统架构与核心不变量

## 1. 设计原则

`mkbot` 将**确定性工程守卫**留在内核，把**自然表达与自主判断**还给角色模型：

1. **单一真相与非阻塞调度**：所有状态持久化在单个 SQLite WAL 数据库（`mkbot.sqlite3`），仅由 `Coordinator` 统一调度聊天、计划、自主独处与记忆整理。FastAPI 同步数据库路由自动运行在线程池，不阻塞异步事件循环。
2. **睡眠零模型调用**：角色进入 `sleeping` 后，内核在事务级拒绝任何模型调用和工具执行，直到唤醒窗口或人工唤醒。
3. **幂等账本与未知态保护**：`model_calls`、`tool_calls`、`deliveries` 全部带稳定请求键和指纹。崩溃或断网导致结果不确定时记为 `unknown`，绝不盲目重复发送消息或重复扣费。
4. **记忆溯源与严格隐私隔离**：每条记忆都绑定来源（`memory_sources`）和可见范围（`@self`、单聊或群聊）。执行遗忘或缩小可见范围时，自动撤回未发出的草稿并从后续上下文彻底隐藏。

## 2. 模块边界

```text
src/mkbot/
├── runtime/       # Kernel、单调度器 Coordinator、AgentLoop、自然上下文构建 ContextBuilder
├── character/     # 昼夜节律 body/rhythm、情绪 affect、手记 journal、关系 relationships、好奇心 curiosity
├── memory/        # 记忆存储、语义检索、冲突审阅、定期整理与遗忘传播
├── models/        # 统一模型网关（OpenAI 兼容 + Google Gemini 原生 + 按端点代理 + 预算熔断）
├── assets/        # 富媒体附件存储（图片/视频关键帧/音频/PDF/Word/Excel/网页快照）
├── browser/       # 自主角色浏览器（Playwright + 域名安全策略 + 隔离世界 + 人工接管）
├── plugins/       # 插件目录、按需技能发现、MCP 客户端（stdio/HTTP）、本地插件/Markdown 技能加载器
├── channels/      # 内置私聊工作台 InternalChat + 渠道插件接口 ChannelAdapters
├── storage/       # 精简单一 v1 Schema（database.py）、版本配置、快照备份 BackupStore
└── api/           # FastAPI 接口与 6 模块零构建 Web UI（api/static/）

contrib/channels/
├── mkbot-channel-onebot/    # 独立可安装的 OneBot v11 插件
└── mkbot-channel-tencent/   # 独立可安装的腾讯官方 QQ 机器人插件
```

## 3. Octopus 风格的自我延续

在独处（`idle`）或自主计划（`plan_step`）活动中：
- 角色可通过 `journal__write` 写下随笔（`diary`）、想法（`thought`）、未完线索（`thread`）或给醒后自己的留言（`wakeup_note`）。
- 醒来或下一次空闲时，内核自动将未完线索与近期手记注入上下文，角色可自主上网搜索、记录发现、推进计划、选择联系对象或安心入睡。
- 私人手记严格限定在 `@self`，绝不泄漏给任何外部会话。
