# mkbot-channel-tencent

独立的腾讯官方 QQ Bot 渠道插件（Ed25519 签名回调 + 被动文字回复 + 图文/语音/PDF 附件处理）。

## 安装

```powershell
uv pip install -e ./contrib/channels/mkbot-channel-tencent
```

安装后重启 `mkbot serve`，工作台「消息渠道」页会自动加载腾讯官方 QQ Bot 配置面板，并暴露 `/channels/tencent/events` 回调入口。
