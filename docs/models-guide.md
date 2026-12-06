# 模型配置指南（本地 GPU + OpenAI / Google Gemini）

`mkbot` 的模型网关原生支持**本地免费开源模型**与**云端商业模型**混合路由，并支持按供应商单独配置代理。完整示例见 [examples/models-hybrid-local-cloud.json](../examples/models-hybrid-local-cloud.json)。

## 1. 两种常见路线

### 方案 A：本地双卡 2080 Ti 22GB（共 44GB 显存，零 API 费用）

44GB 显存非常适合通过 **vLLM** 或 **Ollama** 运行 27B–32B 量化模型（如 `Qwen2.5-32B-Instruct-AWQ`、`Qwen3-32B-AWQ` 或 `DeepSeek-R1-Distill-Qwen-32B`），也可额外起一个轻量多模态模型（如 `Qwen2.5-VL-7B-Instruct`）专门看图和视频帧。

本地服务关键配置：
- `protocol`: `"openai_chat"`
- `base_url`: `"http://127.0.0.1:8000/v1"`（Ollama 为 `"http://127.0.0.1:11434/v1"`）
- `api_key_env`: `null`（本地无需 API Key）
- `proxy_url`: `null`，`use_system_proxy`: `false`（**回环地址强制直连，绝不误走代理**）
- `prices`: 可省略，默认全为 `0`（不计费）
- `parameters`: 支持透传 `temperature`、`top_p`、`top_k`、`min_p`、`repetition_penalty`、`enable_thinking`、`reasoning_budget`、`chat_template_kwargs`
- `max_context_tokens`: 可选，按本地推理服务实际 `--ctx-size`（如 `65536`）填写，接近窗口上限前将自动触发工具历史折叠
- `include_reasoning_in_history`: 可选（默认 `true`），思考模型（Qwen3/Qwen4/DeepSeek-R1）建议设为 `false`，避免历史思考链撑爆上下文

### 方案 B：云端 API（Google Gemini / OpenAI 兼容 + 代理）

- **Google Gemini 原生协议**：
  - `protocol`: `"google_gemini"`
  - `base_url`: `"https://generativelanguage.googleapis.com/v1beta"`
  - `api_key_env`: `"GEMINI_API_KEY"`（从环境变量读取，不落盘明文密钥）
  - `proxy_url`: `"http://127.0.0.1:7890"`（按需填写本地代理，如 HTTP / SOCKS 代理）
  - 原生支持 `systemInstruction`、多轮 `functionCall`/`functionResponse`、内联图片/音频以及 `streamGenerateContent` 流式回复。
- **OpenAI 兼容协议**：
  - `protocol`: `"openai_chat"`
  - `base_url`: `"https://api.openai.com/v1"`（或任意 OpenAI 兼容中转站 / DeepSeek 官方 API）
  - `api_key_env`: `"OPENAI_API_KEY"`
  - `proxy_url`: 按需配置

## 2. 推荐混合路由策略

你可以在 Web 工作台「设置与模型」页一键载入预设，并按角色分工配置 `roles` 与 `task_roles`：

- `planner`（日常聊天与自主活动）：优先走本地 32B 模型（零成本），或配云端备用路由自动降级。
- `perception`（看图、看视频关键帧、听录音）：绑定支持视觉/听觉的模型（如 `gemini-2.5-flash` 或本地 `Qwen2.5-VL-7B`）。
- `embedding`（长期记忆语义召回）：推荐本地部署 `bge-m3` / `nomic-embed-text`，完全免费且无隐私外泄。

## 3. 在启动前设置环境变量（仅云端需要）

PowerShell 示例：

```powershell
$env:GEMINI_API_KEY = "AIza..."
$env:OPENAI_API_KEY = "sk-..."
uv run mkbot serve --port 8096
```
