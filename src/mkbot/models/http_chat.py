"""Chat Completions 协议适配；无隐藏重试、重定向或系统代理继承。"""

import os
from collections.abc import Callable
from urllib.parse import urlsplit

import httpx

from mkbot.models.chat_stream import reported_usage, stream_reply, tool_arguments
from mkbot.models.contracts import (
    AudioInput,
    Endpoint,
    ImageInput,
    ModelReply,
    ModelRequest,
    ProviderError,
    StreamUpdate,
    ToolCall,
    Usage,
)
from mkbot.models.speech_output import MAX_REPLY_BYTES, decode_spoken_reply
from mkbot.storage.database import encode

ALLOWED_PARAMETERS = {
    "temperature",
    "top_p",
    "top_k",
    "min_p",
    "seed",
    "frequency_penalty",
    "presence_penalty",
    "repetition_penalty",
    "stop",
    "response_format",
    "reasoning_effort",
    "reasoning_budget",
    "thinking",
    "enable_thinking",
    "chat_template_kwargs",
}


def http_client_kwargs(
    endpoint: Endpoint, transport: httpx.AsyncBaseTransport | None = None
) -> dict:
    """按供应商配置代理：本地回环地址默认直连，云端端点可显式配 proxy_url 或继承系统代理。"""
    host = (urlsplit(endpoint.base_url).hostname or "").lower()
    is_local = host in ("127.0.0.1", "localhost", "::1")
    kwargs: dict = {
        "transport": transport,
        "timeout": None,
        "follow_redirects": False,
        "trust_env": False if is_local or endpoint.proxy_url else endpoint.use_system_proxy,
    }
    if endpoint.proxy_url and transport is None:
        kwargs["proxy"] = endpoint.proxy_url
    return kwargs


def provider_headers(endpoint):
    if not endpoint.api_key_env:
        return {}
    secret = os.environ.get(endpoint.api_key_env)
    if not secret:
        raise ProviderError("auth", usage=Usage(input_tokens=0, output_tokens=0))
    return {"Authorization": f"Bearer {secret}"}


class ChatCompletionProvider:
    def __init__(
        self,
        endpoint: Endpoint,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        image_loader: Callable[[ImageInput], str] | None = None,
        audio_loader: Callable[[AudioInput], str] | None = None,
    ) -> None:
        self.endpoint, self.transport = endpoint, transport
        self.image_loader = image_loader
        self.audio_loader = audio_loader

    async def complete(self, request: ModelRequest) -> ModelReply:
        return await self._complete(request, None)

    async def complete_stream(self, request: ModelRequest, update: StreamUpdate) -> ModelReply:
        return await self._complete(request, update)

    async def _complete(self, request: ModelRequest, update: StreamUpdate | None) -> ModelReply:
        if set(request.parameters) - ALLOWED_PARAMETERS:
            raise ProviderError("invalid_request", usage=Usage(input_tokens=0, output_tokens=0))
        headers = provider_headers(self.endpoint)
        messages = []
        for message in request.messages:
            item = {"role": message.role, "content": message.content}
            if message.images:
                if self.image_loader is None:
                    raise ProviderError(
                        "invalid_request", usage=Usage(input_tokens=0, output_tokens=0)
                    )
                item["content"] = [{"type": "text", "text": message.content}] + [
                    {
                        "type": "image_url",
                        "image_url": {"url": self.image_loader(image), "detail": image.detail},
                    }
                    for image in message.images
                ]
            if message.audio:
                if self.audio_loader is None:
                    raise ProviderError(
                        "invalid_request", usage=Usage(input_tokens=0, output_tokens=0)
                    )
                if not message.images:
                    item["content"] = [{"type": "text", "text": message.content}]
                item["content"].extend(
                    {
                        "type": "input_audio",
                        "input_audio": {"data": self.audio_loader(a), "format": "wav"},
                    }
                    for a in message.audio
                )
            if message.role == "tool":
                if not message.tool_call_id:
                    raise ProviderError(
                        "invalid_request", usage=Usage(input_tokens=0, output_tokens=0)
                    )
                item["tool_call_id"] = message.tool_call_id
            if message.role == "assistant":
                if message.reasoning_content is not None:
                    item["reasoning_content"] = message.reasoning_content
                if message.tool_calls:
                    item["tool_calls"] = [
                        {
                            "id": call.id,
                            "type": "function",
                            "function": {"name": call.name, "arguments": encode(call.arguments)},
                        }
                        for call in message.tool_calls
                    ]
            messages.append(item)
        payload = request.parameters | {
            "model": request.model,
            "messages": messages,
            "stream": update is not None,
            self.endpoint.token_limit_field: request.max_output_tokens,
        }
        if update is not None:
            payload["stream_options"] = {"include_usage": True}
        if request.audio_output_voice:
            payload["modalities"] = ["text", "audio"]
            payload["audio"] = {"voice": request.audio_output_voice, "format": "wav"}
        if request.tools:
            payload["tools"] = [
                {"type": "function", "function": tool.model_dump()} for tool in request.tools
            ]
        try:
            async with httpx.AsyncClient(
                **http_client_kwargs(self.endpoint, self.transport)
            ) as client:
                async with client.stream(
                    "POST",
                    self.endpoint.base_url + "/chat/completions",
                    json=payload,
                    headers=headers,
                ) as response:
                    request.record_provider_request_id(response.headers.get("x-request-id"))
                    self._check_status(response)
                    if update is not None:
                        if (
                            response.headers.get("content-type", "").split(";")[0].strip().lower()
                            != "text/event-stream"
                        ):
                            raise ProviderError("invalid_response")
                        return await stream_reply(response, update)
                    if request.audio_output_voice:
                        body = bytearray()
                        async for chunk in response.aiter_bytes(chunk_size=64 * 1024):
                            if len(body) + len(chunk) > MAX_REPLY_BYTES:
                                raise ProviderError("invalid_response")
                            body.extend(chunk)
                        return self._reply(
                            httpx.Response(200, content=bytes(body)),
                            spoken_text=request.messages[-1].content,
                        )
                    await response.aread()
        except httpx.TimeoutException:
            raise ProviderError("timeout") from None
        except httpx.RequestError:
            raise ProviderError("unavailable") from None
        return self._reply(response)

    @staticmethod
    def _check_status(response: httpx.Response) -> None:
        if not response.is_success:
            kind = {401: "auth", 403: "auth", 402: "quota", 408: "timeout", 429: "rate_limit"}.get(
                response.status_code,
                "unavailable" if response.status_code >= 500 else "invalid_request",
            )
            retry_after = response.headers.get("Retry-After", "")
            # 错误响应无 usage 时依然保留预估费用；不能假定请求免费。
            raise ProviderError(
                kind,
                retry_after_seconds=min(int(retry_after), 3600) if retry_after.isdigit() else None,
            )

    @staticmethod
    def _reply(response: httpx.Response, *, spoken_text: str | None = None) -> ModelReply:
        usage = None
        try:
            body = response.json()
            usage = reported_usage(body.get("usage"))
            choice = body["choices"][0]
            message = choice["message"]
            if spoken_text is not None:
                if choice.get("finish_reason") != "stop" or message.get("tool_calls"):
                    raise ProviderError("invalid_response", usage=usage)
                return ModelReply(
                    audio_wave=decode_spoken_reply(message, spoken_text, usage),
                    usage=usage,
                    served_model=body.get("model"),
                    finish_reason="stop",
                )
            calls = [
                ToolCall(
                    id=call["id"],
                    name=call["function"]["name"],
                    arguments=tool_arguments(call["function"]["arguments"]),
                )
                for call in (message.get("tool_calls") or [])
            ]
            return ModelReply(
                text=message.get("content") or "",
                tool_calls=calls,
                usage=usage,
                served_model=body.get("model"),
                finish_reason=choice.get("finish_reason"),
                reasoning_content=message.get("reasoning_content"),
            )
        except (KeyError, IndexError, TypeError, AttributeError, ValueError, RecursionError):
            raise ProviderError("invalid_response", usage=usage) from None
