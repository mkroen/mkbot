"""组装单个 Chat Completions 事件流，只有完整结束的决定可以交给主循环。"""

import json
import math
from dataclasses import dataclass, field

import httpx

from mkbot.models.contracts import ModelReply, ProviderError, StreamUpdate, ToolCall, Usage

MAX_FRAME_BYTES = 2_000_000
MAX_STREAM_BYTES = 32_000_000
MAX_CONTENT = 200_000


def _finite_number(source: str) -> float:
    value = float(source)
    if not math.isfinite(value):
        raise ValueError("工具参数含有非有限数值")
    return value


def tool_arguments(raw: str) -> dict:
    def unique_fields(pairs):
        result = {}
        for name, value in pairs:
            if name in result:
                raise ValueError("工具参数存在重复字段")
            result[name] = value
        return result

    arguments = json.loads(
        raw,
        parse_float=_finite_number,
        parse_constant=_finite_number,
        object_pairs_hook=unique_fields,
    )
    if not isinstance(arguments, dict):
        raise ValueError("工具参数须为 JSON 对象")
    return arguments


def reported_usage(raw) -> Usage | None:
    if not raw or "prompt_tokens" not in raw or "completion_tokens" not in raw:
        return None
    cached = (raw.get("prompt_tokens_details") or {}).get(
        "cached_tokens", raw.get("prompt_cache_hit_tokens", 0)
    )
    return Usage(
        input_tokens=raw["prompt_tokens"],
        output_tokens=raw["completion_tokens"],
        cached_input_tokens=cached,
    )


async def _events(response):
    """按 SSE 空行分帧，支持跨网络块的 UTF-8、CRLF、多行 data 和注释心跳。"""
    line, data = bytearray(), []
    frame_size = total = 0
    skip_lf, first_line = False, True
    async for block in response.aiter_bytes():
        if not block:
            continue
        total += len(block)
        if total > MAX_STREAM_BYTES:
            raise ValueError("流超过容量")
        if skip_lf and block.startswith(b"\n"):
            block = block[1:]
        skip_lf = block.endswith(b"\r")
        for index, part in enumerate(
            block.replace(b"\r\n", b"\n").replace(b"\r", b"\n").split(b"\n")
        ):
            if index:
                raw = bytes(line)
                line.clear()
                if first_line:
                    raw = raw.removeprefix(b"\xef\xbb\xbf")
                    first_line = False
                if not raw:
                    if data:
                        yield b"\n".join(data).decode("utf-8")
                    data.clear()
                    frame_size = 0
                else:
                    name, _, value = raw.partition(b":")
                    if name == b"data":
                        data.append(value.removeprefix(b" "))
                        frame_size += len(value) + 1
            line.extend(part)
            if frame_size + len(line) > MAX_FRAME_BYTES:
                raise ValueError("单个事件超过容量")
    # 未以空行分隔的尾帧没有完成，不能解释为结束或工具调用。


@dataclass
class _ToolParts:
    id: str = ""
    name: str = ""
    arguments: list[str] = field(default_factory=list)

    def add(self, delta):
        identity = delta.get("id")
        if identity is not None:
            if (
                not isinstance(identity, str)
                or len(identity) > 200
                or (self.id and self.id != identity)
            ):
                raise ValueError("工具标识冲突")
            self.id = identity
        if delta.get("type") not in (None, "function"):
            raise ValueError("未知工具类型")
        function = delta.get("function", {})
        if not isinstance(function, dict):
            raise ValueError("工具增量格式错误")
        self.name += function.get("name") or ""
        if len(self.name) > 120:
            raise ValueError("工具名称过长")
        arguments = function.get("arguments")
        if arguments is not None:
            if not isinstance(arguments, str):
                raise ValueError("工具参数片段须为文本")
            self.arguments.append(arguments)
        return len(arguments or "")


class _OutputTruncated(Exception):
    pass


class _Completion:
    def __init__(self, update: StreamUpdate):
        self.update = update
        self.id = self.model = self.finish = None
        self.text, self.reasoning = [], []
        self.text_size = self.reasoning_size = self.tool_size = 0
        self.calls: dict[int, _ToolParts] = {}
        self.usage = None

    def add(self, frame):
        if "error" in frame:
            raise ValueError("供应商返回错误事件")
        for key in ("id", "model"):
            value = frame.get(key)
            if value is not None:
                if not isinstance(value, str) or getattr(self, key) not in (None, value):
                    raise ValueError("响应标识前后不一致")
                setattr(self, key, value)
        choices = frame["choices"]
        if not isinstance(choices, list) or len(choices) > 1:
            raise ValueError("预期单个选择")
        # 只接受最终选择或独立尾帧报告的总量，中途的计数可能只是部分用量。
        if (not choices and self.finish is not None) or (
            choices and choices[0].get("finish_reason") is not None
        ):
            usage = reported_usage(frame.get("usage"))
            if usage is not None:
                if self.usage is not None and self.usage != usage:
                    raise ValueError("最终用量不一致")
                if self.usage is None:
                    self.usage = usage
                    self.update("", usage)
        if not choices:
            return
        choice = choices[0]
        if self.finish is not None or type(choice.get("index")) is not int or choice["index"] != 0:
            raise ValueError("选择顺序异常")
        delta = choice["delta"]
        if delta.get("role") not in (None, "assistant") or delta.get("function_call") is not None:
            raise ValueError("无法解释该增量")
        calls = delta.get("tool_calls")
        if calls is None:
            calls = []
        if not isinstance(calls, list):
            raise ValueError("工具增量须为数组")
        if calls and not self.calls:
            self.update(None, None)
        for call in calls:
            index = call["index"]
            if type(index) is not int or not 0 <= index < 16:
                raise ValueError("工具序号无效")
            self.tool_size += self.calls.setdefault(index, _ToolParts()).add(call)
        for key in ("content", "refusal", "reasoning_content"):
            part = delta.get(key)
            if part is None:
                continue
            if not isinstance(part, str):
                raise ValueError("返回片段须为文本")
            if key == "reasoning_content":
                self.reasoning_size += len(part)
                self.reasoning.append(part)
            else:
                self.text_size += len(part)
                self.text.append(part)
                if self.text_size <= MAX_CONTENT and part and not self.calls:
                    self.update(part, None)
        if max(self.text_size, self.reasoning_size, self.tool_size) > MAX_CONTENT:
            raise ValueError("输出过长")
        self.finish = choice.get("finish_reason")

    def reply(self):
        if self.calls:
            if self.finish != "tool_calls":
                raise ValueError("缺少完整的结束原因")
        elif self.finish == "length":
            raise _OutputTruncated()
        elif self.finish != "stop":
            raise ValueError("缺少完整的结束原因")
        calls = []
        for index in range(len(self.calls)):
            item = self.calls[index]
            calls.append(
                ToolCall(
                    id=item.id, name=item.name, arguments=tool_arguments("".join(item.arguments))
                )
            )
        if len({call.id for call in calls}) != len(calls):
            raise ValueError("同轮工具标识重复")
        return ModelReply(
            text="".join(self.text),
            tool_calls=calls,
            usage=self.usage,
            reasoning_content="".join(self.reasoning) if self.reasoning else None,
            served_model=self.model,
            finish_reason=self.finish,
        )


async def stream_reply(response: httpx.Response, update: StreamUpdate) -> ModelReply:
    state = _Completion(update)
    try:
        async for data in _events(response):
            if data == "[DONE]":
                return state.reply()
            state.add(json.loads(data))
    except _OutputTruncated:
        raise ProviderError("output_truncated", usage=state.usage) from None
    except httpx.TimeoutException:
        raise ProviderError("timeout", usage=state.usage) from None
    except httpx.RequestError:
        raise ProviderError("stream_interrupted", usage=state.usage) from None
    except (KeyError, IndexError, TypeError, AttributeError, ValueError, RecursionError):
        raise ProviderError("invalid_response", usage=state.usage) from None
    raise ProviderError("stream_interrupted", usage=state.usage)
