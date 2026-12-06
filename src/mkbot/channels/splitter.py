"""MaiBot 风格的口语回复分段器：把长回复自然拆成 1～3 条真人聊天短气泡。"""

from __future__ import annotations

import re

_LIST_LINE_RE = re.compile(r"^\s*(?:[-*•]|(?:\d+|[①②③④⑤⑥⑦⑧⑨⑩])[.)、])\s+")
_SENTENCE_SPLIT_RE = re.compile(
    r"(?<=[。！？!?～~])(?:[」』”\"'）)\u2600-\u27bf\U0001f300-\U0001faff]*)?\s*"
)
_TINY_NOISE_RE = re.compile(r"^[\s。！？!?～~,，.…~\u2600-\u27bf\U0001f300-\U0001faff]+$")


def _is_structured_text(text: str) -> bool:
    if "```" in text:
        return True
    lines = [line for line in text.splitlines() if line.strip()]
    if len(lines) >= 2 and sum(1 for line in lines if _LIST_LINE_RE.match(line)) >= 2:
        return True
    if any(line.lstrip().startswith(("# ", "## ", "### ", "| ")) for line in lines):
        return True
    return False


def _merge_tiny(parts: list[str], min_part_chars: int = 4) -> list[str]:
    merged: list[str] = []
    for raw in parts:
        piece = raw.strip()
        if not piece:
            continue
        if merged and (
            _TINY_NOISE_RE.match(piece) or (len(piece) < min_part_chars and len(merged[-1]) < 24)
        ):
            merged[-1] = merged[-1] + piece
        else:
            merged.append(piece)
    return merged


def _cap_bubbles(parts: list[str], max_bubbles: int, joiner: str) -> list[str]:
    if len(parts) <= max_bubbles:
        return parts
    if max_bubbles <= 1:
        return [joiner.join(parts)]
    # 尽量均匀合并相邻短段，而不是把全部剩余硬塞进最后一条。
    buckets = list(parts)
    while len(buckets) > max_bubbles:
        best_idx = min(
            range(len(buckets) - 1),
            key=lambda i: len(buckets[i]) + len(buckets[i + 1]),
        )
        buckets[best_idx : best_idx + 2] = [buckets[best_idx] + joiner + buckets[best_idx + 1]]
    return buckets


def split_reply(text: str, *, max_bubbles: int = 3, min_chars: int = 24) -> list[str]:
    """将日常聊天回复拆分为自然的多条短消息；代码块、列表与极短文本保持原样。"""
    cleaned = (text or "").strip()
    if not cleaned:
        return []
    max_bubbles = max(1, min(int(max_bubbles), 4))
    if max_bubbles == 1 or _is_structured_text(cleaned):
        return [cleaned]

    # 1. 优先尊重模型主动打出的换行分段（最贴近真人连发节奏）。
    raw_lines = [line.strip() for line in cleaned.splitlines() if line.strip()]
    if len(raw_lines) > 1:
        merged = _merge_tiny(raw_lines, min_part_chars=3)
        return _cap_bubbles(merged, max_bubbles, "\n")

    # 2. 单行短句不强拆；较长单段按中文/英文自然句末标点切分。
    if len(cleaned) < min_chars or "http://" in cleaned or "https://" in cleaned:
        return [cleaned]

    pieces = [p.strip() for p in _SENTENCE_SPLIT_RE.split(cleaned) if p and p.strip()]
    if len(pieces) <= 1:
        return [cleaned]

    merged = _merge_tiny(pieces, min_part_chars=6)
    if len(merged) <= 1:
        return [cleaned]
    return _cap_bubbles(merged, max_bubbles, "")
