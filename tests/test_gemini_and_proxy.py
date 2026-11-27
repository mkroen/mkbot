import json
from decimal import Decimal

import httpx
import pytest

from mkbot.models.contracts import (
    Endpoint,
    ImageInput,
    Message,
    ModelRequest,
    Prices,
    ProviderError,
    Route,
    ToolCall,
    ToolDefinition,
)
from mkbot.models.gemini_chat import GeminiProvider
from mkbot.models.http_chat import ChatCompletionProvider, http_client_kwargs


def test_local_endpoint_defaults_and_proxy_isolation():
    local = Endpoint(base_url="http://127.0.0.1:8000/v1", api_key_env="")
    assert local.api_key_env is None
    assert local.protocol == "openai_chat"
    assert http_client_kwargs(local)["trust_env"] is False
    assert "proxy" not in http_client_kwargs(local)

    # 本地免价格路由默认 $0
    route = Route(provider="local", model="Qwen/Qwen2.5-32B-Instruct")
    assert route.prices == Prices(
        input_usd_per_million=Decimal(0), output_usd_per_million=Decimal(0)
    )

    # 云端端点支持显式代理或系统代理
    cloud_proxy = Endpoint(
        base_url="https://generativelanguage.googleapis.com/v1beta",
        protocol="google_gemini",
        api_key_env="GEMINI_API_KEY",
        proxy_url="http://127.0.0.1:7897",
    )
    kw = http_client_kwargs(cloud_proxy)
    assert kw["proxy"] == "http://127.0.0.1:7897"
    assert kw["trust_env"] is False

    cloud_sys = Endpoint(
        base_url="https://api.openai.com/v1",
        api_key_env="OPENAI_API_KEY",
        use_system_proxy=True,
    )
    assert http_client_kwargs(cloud_sys)["trust_env"] is True


async def test_gemini_provider_text_tools_images_and_stream(monkeypatch):
    monkeypatch.setenv("TEST_GEMINI_KEY", "fake-gemini-key")
    seen: list[tuple[str, dict, dict]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        seen.append((str(req.url), dict(req.headers), body))
        if "streamGenerateContent" in str(req.url):
            sse = (
                'data: {"candidates":[{"content":{"parts":[{"text":"你好，"}]}}],'
                '"modelVersion":"gemini-2.5-pro"}\n\n'
                'data: {"candidates":[{"content":{"parts":[{"text":"世界"}]},'
                '"finishReason":"STOP"}],'
                '"usageMetadata":{"promptTokenCount":12,"candidatesTokenCount":4,'
                '"cachedContentTokenCount":2}}\n\n'
            )
            return httpx.Response(
                200, content=sse.encode("utf-8"), headers={"content-type": "text/event-stream"}
            )
        if body.get("tools"):
            return httpx.Response(
                200,
                json={
                    "modelVersion": "gemini-2.5-pro",
                    "candidates": [
                        {
                            "content": {
                                "parts": [
                                    {
                                        "functionCall": {
                                            "name": "browser__goto",
                                            "args": {"url": "https://example.com"},
                                        }
                                    }
                                ]
                            },
                            "finishReason": "STOP",
                        }
                    ],
                    "usageMetadata": {"promptTokenCount": 20, "candidatesTokenCount": 8},
                },
            )
        return httpx.Response(
            200,
            json={
                "modelVersion": "gemini-2.5-pro",
                "candidates": [
                    {
                        "content": {"parts": [{"text": "图片里是一只猫"}]},
                        "finishReason": "STOP",
                    }
                ],
                "usageMetadata": {"promptTokenCount": 50, "candidatesTokenCount": 6},
            },
        )

    endpoint = Endpoint(
        base_url="https://generativelanguage.googleapis.com/v1beta",
        protocol="google_gemini",
        api_key_env="TEST_GEMINI_KEY",
    )
    provider = GeminiProvider(
        endpoint,
        transport=httpx.MockTransport(handler),
        image_loader=lambda _: "data:image/png;base64,iVBORw0KGgo=",
    )

    # 1. 多模态看图请求
    reply = await provider.complete(
        ModelRequest(
            model="gemini-2.5-pro",
            messages=[
                Message(role="system", content="你是友善的角色"),
                Message(
                    role="user",
                    content="看看这张图",
                    images=[ImageInput(asset_id="img-1")],
                ),
            ],
        )
    )
    assert reply.text == "图片里是一只猫"
    assert reply.usage.input_tokens == 50
    assert seen[-1][1]["x-goog-api-key"] == "fake-gemini-key"
    assert seen[-1][2]["systemInstruction"]["parts"][0]["text"] == "你是友善的角色"
    assert seen[-1][2]["contents"][0]["parts"][1]["inlineData"]["mimeType"] == "image/png"

    # 2. 工具调用请求
    tool_reply = await provider.complete(
        ModelRequest(
            model="gemini-2.5-pro",
            messages=[Message(role="user", content="打开 example.com")],
            tools=[
                ToolDefinition(
                    name="browser__goto",
                    description="访问网址",
                    parameters={
                        "type": "object",
                        "properties": {"url": {"type": "string"}},
                        "required": ["url"],
                        "additionalProperties": False,
                    },
                )
            ],
        )
    )
    assert len(tool_reply.tool_calls) == 1
    assert tool_reply.tool_calls[0].name == "browser__goto"
    assert tool_reply.tool_calls[0].arguments == {"url": "https://example.com"}

    # 3. 流式输出
    chunks: list[str] = []
    streamed = await provider.complete_stream(
        ModelRequest(
            model="gemini-2.5-pro",
            messages=[
                Message(role="user", content="打招呼"),
                Message(
                    role="assistant",
                    content="",
                    tool_calls=[
                        ToolCall(id="c1", name="browser__goto", arguments={"url": "https://x"})
                    ],
                ),
                Message(role="tool", tool_call_id="c1", content='{"ok": true}'),
            ],
        ),
        lambda delta, usage: chunks.append(delta) if delta else None,
    )
    assert streamed.text == "你好，世界"
    assert "".join(chunks) == "你好，世界"
    assert streamed.usage.cached_input_tokens == 2


async def test_local_qwen_extra_parameters_allowed():
    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        assert body["enable_thinking"] is False
        assert body["top_k"] == 20
        return httpx.Response(
            200,
            json={
                "model": "Qwen2.5-32B",
                "choices": [{"message": {"content": "收到"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 2},
            },
        )

    endpoint = Endpoint(base_url="http://127.0.0.1:8000/v1")
    provider = ChatCompletionProvider(endpoint, transport=httpx.MockTransport(handler))
    reply = await provider.complete(
        ModelRequest(
            model="Qwen2.5-32B",
            messages=[Message(role="user", content="hi")],
            parameters={"enable_thinking": False, "top_k": 20},
        )
    )
    assert reply.text == "收到"

    with pytest.raises(ProviderError):
        await provider.complete(
            ModelRequest(
                model="Qwen2.5-32B",
                messages=[Message(role="user", content="hi")],
                parameters={"not_allowed_param": 1},
            )
        )
