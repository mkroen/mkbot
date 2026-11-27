"""把本地资料解码为可按字符定位的正文。HTML 快照只解析文字。"""

import re
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path

HTML_SUFFIXES = {".html", ".htm"}


@dataclass(frozen=True)
class ReadingSection:
    text: str
    encoding: str
    start: int
    total: int
    pdf_page: dict[str, int] | None = None
    word_location: dict[str, int] | None = None
    sheet_location: dict | None = None
    ocr: dict[str, str] | None = None
    audio: dict | None = None
    audio_segments: list | None = None


def excerpt_context(text, begin, stop):
    if not 0 <= begin < stop <= len(text):
        raise ValueError("引文超出原文位置")
    left, right = max(0, begin - 220), min(len(text), stop + 220)
    return {
        "before": ("…" if left else "") + text[left:begin],
        "quote": text[begin:stop],
        "after": text[stop:right] + ("…" if right < len(text) else ""),
    }


def decode_text(raw: bytes) -> tuple[str, str]:
    if raw.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
        encodings = ["utf-32"]
    elif raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        encodings = ["utf-16"]
    else:
        encodings = ["utf-8-sig", "gb18030"]
    for encoding in encodings:
        try:
            return raw.decode(encoding), encoding
        except UnicodeDecodeError:
            continue
    raise ValueError("文本编码无法识别，请使用 UTF-8")


class _Snapshot(HTMLParser):
    excluded = {"head", "script", "style", "template", "iframe", "object", "svg", "noscript"}
    blocks = set(
        "article aside blockquote br dd div dl dt figcaption figure footer h1 h2 h3 h4 h5 h6 "
        "header hr li main nav ol p pre section table td th tr ul".split()
    )
    void = set("area base br col embed hr img input link meta param source track wbr".split())

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.hidden_tag = None
        self.depth = 0
        self.parts = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "body" and self.hidden_tag == "head":
            self.hidden_tag, self.depth = None, 0
        if self.hidden_tag:
            if tag == self.hidden_tag:
                self.depth += 1
        elif tag in self.excluded or "hidden" in attrs or attrs.get("aria-hidden") == "true":
            if tag not in self.void:
                self.hidden_tag, self.depth = tag, 1
        elif tag in self.blocks:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if self.hidden_tag:
            if tag == self.hidden_tag:
                self.depth -= 1
                if self.depth == 0:
                    self.hidden_tag = None
        elif tag in self.blocks:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden_tag:
            self.parts.append(re.sub(r"\s+", " ", data))

    def text(self):
        return "\n".join(line.strip() for line in "".join(self.parts).split("\n") if line.strip())


def reading_text(name: str, raw: bytes) -> tuple[str, str]:
    text, encoding = decode_text(raw)
    if Path(name).suffix.lower() in HTML_SUFFIXES:
        parser = _Snapshot()
        parser.feed(text)
        parser.close()
        return parser.text(), encoding
    return text.replace("\r\n", "\n").replace("\r", "\n"), encoding
