# mkbot

mkbot 是一个正在开发的自主角色框架，为角色保存持续的身份、经历、关系、作息和目标，并统一管理聊天、自主活动、工具、来源与预算。

当前为 **0.1.0a1 开发预览版，数据库 v21**。已有内部图文聊天、分层记忆与核对、自我近况、作息与感受、目标承诺和反馈、内部主动联系、兴趣问题、成本管理与单轮诊断。真实模型质量、完整长期生活体验和外部渠道仍待验证。

## 项目文档

- [当前实现与验收](docs/current-state.md)：已有功能、运行规则、源码入口、本地使用和验收边界。
- [后续开发方向](docs/development-roadmap.md)：三档优先级、下一批收尾、后续里程碑和原始 64 条验收要求。

当前实现与未来计划分别维护。更新摘要见 [CHANGELOG.md](CHANGELOG.md)。

## 本地运行

需要 Python 3.12+ 和 uv。前后端由同一服务提供，不需要单独构建前端。

```powershell
$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"
uv sync --frozen --group dev
uv run mkbot init
uv run mkbot serve --host 127.0.0.1 --port 8096
```

前两行让 Windows 的中文命令行输出使用 UTF-8。打开 `http://127.0.0.1:8096`，使用初始化生成的 `.data/admin-token` 登录。在“模型与路由”配置模型服务，凭据通过环境变量引用；参见[配置示例](examples/models.json)。默认实例数据放在 `.data`，不进入 Git。

内部聊天可在总自动调度关闭时使用，仍遵守睡眠、运维暂停和预算。图片输入需要支持视觉的路由；音视频当前主要提供播放预览。模型尚未配置时，消息保留并显示原因。

## 开发检查

```powershell
uv run --frozen ruff check src tests
uv run --frozen ruff format --check src tests
uv run --frozen pytest -q
uv run --frozen mkbot memory-replay --output .data/reports/memory-replay.json
node --test tests/test_chat_format.mjs
uv build
```

已整合代码的本地基线为 470 项 Python 回归、2 项前端测试和 37 个离线记忆回放通过。这些检查验证模拟行为与工程约束；真实模型、QQ 和全部产品场景的完成状态见项目文档。[CI 配置](.github/workflows/check.yml)覆盖 Ubuntu/Python 3.12、3.13 和 Windows/Python 3.12。

项目采用 [GNU AGPLv3](LICENSE)（`AGPL-3.0-only`）许可证。
