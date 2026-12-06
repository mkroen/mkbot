# mkbot-channel-tencent

独立的腾讯官方 QQ Bot 渠道插件，支持 **WebSocket Gateway 长连接**（免公网回调，类似 OpenClaw 接入）与 **Webhook Ed25519 回调**双模式，支持 C2C 私聊/群 `@` 被动回复、可选 C2C 主动消息推送（`allow_outreach: true`）以及图文/语音/PDF 附件处理。

## 安装

```powershell
uv pip install -e ./contrib/channels/mkbot-channel-tencent
```

安装后重启 `mkbot serve`，工作台「消息渠道」页会自动加载腾讯官方 QQ Bot 配置面板：
- **WebSocket 模式（推荐，内网直连）**：设置 `transport: "websocket"`、`allow_outreach: true`、`app_id` 与环境变量 `MKBOT_TENCENT_SECRET`。
- **Webhook 模式**：设置 `transport: "webhook"` 并配置公网回调 `/channels/tencent/events`。
