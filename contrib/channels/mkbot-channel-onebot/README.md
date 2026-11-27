# mkbot-channel-onebot

独立的 OneBot v11 HTTP 渠道插件（适用于 NapCat / Lagrange / go-cqhttp 等兼容实现）。

## 安装

```powershell
uv pip install -e ./contrib/channels/mkbot-channel-onebot
```

安装后重启 `mkbot serve`，工作台「消息渠道」页会自动加载 OneBot v11 配置面板，并暴露 `/channels/onebot/events` 事件上报入口。
