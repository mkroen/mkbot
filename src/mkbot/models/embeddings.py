"""一次 HTTP 向量请求。根据返回的 index 配对输入，校验维数和数值。"""

import json
import math
import struct
from dataclasses import dataclass

import httpx

from mkbot.models.contracts import ProviderError, Usage
from mkbot.models.http_chat import ChatCompletionProvider, http_client_kwargs, provider_headers


@dataclass(frozen=True)
class EmbeddingResult:
    vectors: list[bytes]
    usage: Usage | None
    served_model: str


def pack_vector(values):
    if not isinstance(values, list) or not 1 <= len(values) <= 4096:
        raise ValueError("向量维数无效")
    if any(type(x) not in (int, float) or not math.isfinite(x) for x in values):
        raise ValueError("向量含有非法数值")
    norm = math.hypot(*values)
    if not norm or not math.isfinite(norm):
        raise ValueError("向量无法归一化")
    return struct.pack(f"<{len(values)}f", *(x / norm for x in values))


def unpack_vector(value):
    return struct.unpack(f"<{len(value) // 4}f", value)


class HTTPEmbeddingProvider:
    def __init__(self, endpoint, *, transport=None):
        self.endpoint, self.transport = endpoint, transport

    async def embed(self, request):
        try:
            async with httpx.AsyncClient(
                **http_client_kwargs(self.endpoint, self.transport)
            ) as client:
                async with client.stream(
                    "POST",
                    self.endpoint.base_url + "/embeddings",
                    headers=provider_headers(self.endpoint),
                    json={
                        "model": request.model,
                        "input": request.input,
                        "encoding_format": "float",
                    },
                ) as response:
                    request.record_provider_request_id(response.headers.get("x-request-id"))
                    ChatCompletionProvider._check_status(response)
                    data = bytearray()
                    async for chunk in response.aiter_bytes():
                        if len(data) + len(chunk) > 4_000_000:
                            raise ProviderError("invalid_response")
                        data.extend(chunk)
        except httpx.TimeoutException:
            raise ProviderError("timeout") from None
        except httpx.RequestError:
            raise ProviderError("unavailable") from None
        usage = None
        try:
            body = json.loads(data)
            counts = body.get("usage")
            if counts is not None and type(counts.get("prompt_tokens")) is int:
                usage = Usage(input_tokens=counts["prompt_tokens"], output_tokens=0)
            rows = body["data"]
            if not isinstance(rows, list) or len(rows) != len(request.input):
                raise ValueError
            ordered = sorted(rows, key=lambda row: row["index"])
            if any(
                type(row["index"]) is not int or row["index"] != i for i, row in enumerate(ordered)
            ):
                raise ValueError
            vectors = [pack_vector(row["embedding"]) for row in ordered]
            served = body.get("model") or request.model
            if (
                len({len(v) for v in vectors}) != 1
                or not isinstance(served, str)
                or len(served) > 200
            ):
                raise ValueError
            return EmbeddingResult(vectors, usage, served)
        except (
            KeyError,
            IndexError,
            TypeError,
            AttributeError,
            ValueError,
            OverflowError,
            RecursionError,
        ):
            raise ProviderError("invalid_response", usage=usage) from None
