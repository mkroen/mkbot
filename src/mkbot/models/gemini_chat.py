"""Google Gemini 原生 REST (generateContent / streamGenerateContent) 协议适配。"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from urllib.parse import quote

import httpx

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
from mkbot.models.http_chat import ChatCompletionProvider, http_client_kwargs

GEMINI_ALLOWED_PARAMETERS = {
    "temperature",
    "top_p",
    "top_k",
    "stop",
    "seed",
    "thinking",
}


def _gemini_headers(endpoint: Endpoint) -> dict[str, str]:
    if not endpoint.api_key_env:
        return {}
    secret = os.environ.get(endpoint.api_key_env)
    if not secret:
        raise ProviderError("auth", usage=Usage(input_tokens=0, output_tokens=0))
    return {"x-goog-api-key": secret}


def _parse_data_url(url: str) -> tuple[str, str]:
    # data:image/png;base64,XXXX
    header, _, b64 = url.partition(",")
    mime = "image/png"
    if header.startswith("data:"):
        mime = header[5:].split(";", 1)[0] or mime
    return mime, b64


def _clean_schema(schema: dict) -> dict:
    """移除 Gemini functionDeclaration 不支持的 JSON Schema 字段。"""
    if not isinstance(schema, dict):
        return {}
    out = {}
    for k, v in schema.items():
        if k in ("$schema", "$defs", "additionalProperties", "title", "default"):
            continue
        if k == "properties" and isinstance(v, dict):
            out[k] = {pk: _clean_schema(pv) for pk, pv in v.items()}
        elif k == "items" and isinstance(v, dict):
            out[k] = _clean_schema(v)
        elif k in ("anyOf", "oneOf") and isinstance(v, list):
            non_null = [item for item in v if isinstance(item, dict) and item.get("type") != "null"]
            if non_null:
                merged = _clean_schema(non_null[0])
                out.update(merged)
        else:
            out[k] = v
    return out


def _usage_from_meta(meta: dict | None) -> Usage | None:
    if not isinstance(meta, dict):
        return None
    inp = meta.get("promptTokenCount")
    out = meta.get("candidatesTokenCount", 0)
    cached = meta.get("cachedContentTokenCount", 0)
    if type(inp) is not int or inp < 0 or type(out) is not int or out < 0:
        return None
    if type(cached) is not int or cached < 0:
        cached = 0
    return Usage(input_tokens=inp, output_tokens=out, cached_input_tokens=min(cached, inp))


class GeminiProvider:
    def __init__(
        self,
        endpoint: Endpoint,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        image_loader: Callable[[ImageInput], str] | None = None,
        audio_loader: Callable[[AudioInput], str] | None = None,
    ) -> None:
        self.endpoint = endpoint
        self.transport = transport
        self.image_loader = image_loader
        self.audio_loader = audio_loader

    def _build_payload(self, request: ModelRequest) -> dict:
        if set(request.parameters) - GEMINI_ALLOWED_PARAMETERS:
            raise ProviderError("invalid_request", usage=Usage(input_tokens=0, output_tokens=0))
        system_parts: list[dict] = []
        contents: list[dict] = []
        call_names: dict[str, str] = {}

        for msg in request.messages:
            if msg.role == "system":
                if msg.content:
                    system_parts.append({"text": msg.content})
                continue
            if msg.role == "assistant":
                parts: list[dict] = []
                if msg.content:
                    parts.append({"text": msg.content})
                for call in msg.tool_calls:
                    call_names[call.id] = call.name
                    parts.append({"functionCall": {"name": call.name, "args": call.arguments}})
                if parts:
                    contents.append({"role": "model", "parts": parts})
                continue
            if msg.role == "tool":
                if not msg.tool_call_id:
                    raise ProviderError(
                        "invalid_request", usage=Usage(input_tokens=0, output_tokens=0)
                    )
                name = call_names.get(msg.tool_call_id, "tool")
                try:
                    parsed = json.loads(msg.content) if msg.content else {}
                    if not isinstance(parsed, dict):
                        parsed = {"result": parsed}
                except ValueError:
                    parsed = {"result": msg.content}
                part = {"functionResponse": {"name": name, "response": parsed}}
                if contents and contents[-1]["role"] == "user":
                    contents[-1]["parts"].append(part)
                else:
                    contents.append({"role": "user", "parts": [part]})
                continue

            parts = []
            if msg.content:
                parts.append({"text": msg.content})
            for image in msg.images:
                if self.image_loader is None:
                    raise ProviderError(
                        "invalid_request", usage=Usage(input_tokens=0, output_tokens=0)
                    )
                mime, b64 = _parse_data_url(self.image_loader(image))
                parts.append({"inlineData": {"mimeType": mime, "data": b64}})
            for clip in msg.audio:
                if self.audio_loader is None:
                    raise ProviderError(
                        "invalid_request", usage=Usage(input_tokens=0, output_tokens=0)
                    )
                parts.append(
                    {"inlineData": {"mimeType": "audio/wav", "data": self.audio_loader(clip)}}
                )
            if not parts:
                parts.append({"text": ""})
            if contents and contents[-1]["role"] == "user":
                contents[-1]["parts"].extend(parts)
            else:
                contents.append({"role": "user", "parts": parts})

        gen_cfg: dict = {"maxOutputTokens": request.max_output_tokens}
        if "temperature" in request.parameters:
            gen_cfg["temperature"] = request.parameters["temperature"]
        if "top_p" in request.parameters:
            gen_cfg["topP"] = request.parameters["top_p"]
        if "top_k" in request.parameters:
            gen_cfg["topK"] = request.parameters["top_k"]
        if "stop" in request.parameters:
            stop = request.parameters["stop"]
            gen_cfg["stopSequences"] = [stop] if isinstance(stop, str) else list(stop)
        if "seed" in request.parameters:
            gen_cfg["seed"] = request.parameters["seed"]
        if "thinking" in request.parameters:
            gen_cfg["thinkingConfig"] = request.parameters["thinking"]

        payload: dict = {"contents": contents, "generationConfig": gen_cfg}
        if system_parts:
            payload["systemInstruction"] = {"parts": system_parts}
        if request.tools:
            payload["tools"] = [
                {
                    "functionDeclarations": [
                        {
                            "name": tool.name,
                            "description": tool.description,
                            "parameters": _clean_schema(tool.parameters),
                        }
                        for tool in request.tools
                    ]
                }
            ]
        return payload

    async def complete(self, request: ModelRequest) -> ModelReply:
        return await self._complete(request, None)

    async def complete_stream(self, request: ModelRequest, update: StreamUpdate) -> ModelReply:
        return await self._complete(request, update)

    async def _complete(self, request: ModelRequest, update: StreamUpdate | None) -> ModelReply:
        headers = _gemini_headers(self.endpoint)
        payload = self._build_payload(request)
        model_id = quote(request.model, safe="")
        base = self.endpoint.base_url
        if not base.endswith("/models"):
            base = f"{base}/models"
        action = "streamGenerateContent?alt=sse" if update is not None else "generateContent"
        url = f"{base}/{model_id}:{action}"

        try:
            async with httpx.AsyncClient(
                **http_client_kwargs(self.endpoint, self.transport)
            ) as client:
                async with client.stream("POST", url, json=payload, headers=headers) as response:
                    request.record_provider_request_id(response.headers.get("x-request-id"))
                    ChatCompletionProvider._check_status(response)
                    if update is not None:
                        return await self._read_stream(response, update, request.model)
                    await response.aread()
        except httpx.TimeoutException:
            raise ProviderError("timeout") from None
        except httpx.RequestError:
            raise ProviderError("unavailable") from None
        return self._parse_body(response.json(), request.model)

    async def _read_stream(
        self, response: httpx.Response, update: StreamUpdate, model: str
    ) -> ModelReply:
        text_parts: list[str] = []
        calls: list[ToolCall] = []
        usage: Usage | None = None
        finish_reason: str | None = None
        served_model: str = model
        try:
            async for raw_line in response.aiter_lines():
                line = raw_line.strip()
                if not line.startswith("data:"):
                    continue
                chunk_str = line[5:].strip()
                if not chunk_str or chunk_str == "[DONE]":
                    continue
                body = json.loads(chunk_str)
                if body.get("modelVersion"):
                    served_model = body["modelVersion"]
                if meta := _usage_from_meta(body.get("usageMetadata")):
                    usage = meta
                candidates = body.get("candidates") or []
                if not candidates:
                    continue
                cand = candidates[0]
                if cand.get("finishReason"):
                    finish_reason = str(cand["finishReason"]).lower()
                for part in (cand.get("content") or {}).get("parts") or []:
                    if "text" in part and isinstance(part["text"], str):
                        text_parts.append(part["text"])
                        if not calls:
                            update(part["text"], usage)
                    elif "functionCall" in part:
                        fc = part["functionCall"]
                        if not calls:
                            update(None, usage)
                        calls.append(
                            ToolCall(
                                id=f"gemini_call_{len(calls) + 1}",
                                name=fc["name"],
                                arguments=fc.get("args") or {},
                            )
                        )
            if usage:
                update("", usage)
        except (ValueError, KeyError, TypeError):
            raise ProviderError("stream_interrupted", usage=usage) from None
        return ModelReply(
            text="".join(text_parts),
            tool_calls=calls,
            usage=usage,
            served_model=served_model,
            finish_reason=finish_reason or "stop",
        )

    @staticmethod
    def _parse_body(body: dict, model: str) -> ModelReply:
        usage = _usage_from_meta(body.get("usageMetadata"))
        try:
            cand = (body.get("candidates") or [])[0]
            parts = (cand.get("content") or {}).get("parts") or []
            text_parts: list[str] = []
            calls: list[ToolCall] = []
            for part in parts:
                if "text" in part and isinstance(part["text"], str):
                    text_parts.append(part["text"])
                elif "functionCall" in part:
                    fc = part["functionCall"]
                    calls.append(
                        ToolCall(
                            id=f"gemini_call_{len(calls) + 1}",
                            name=fc["name"],
                            arguments=fc.get("args") or {},
                        )
                    )
            finish = cand.get("finishReason")
            return ModelReply(
                text="".join(text_parts),
                tool_calls=calls,
                usage=usage,
                served_model=body.get("modelVersion") or model,
                finish_reason=str(finish).lower() if finish else "stop",
            )
        except (KeyError, IndexError, TypeError, ValueError):
            raise ProviderError("invalid_response", usage=usage) from None
