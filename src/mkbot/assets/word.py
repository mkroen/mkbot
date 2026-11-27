"""读取 Word 主文档的段落及表格布局网格。所有定位均基于已核对的原件。"""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

from mkbot.assets.office import PACKAGE_ERRORS, main_part, office_mime, xml_part
from mkbot.assets.text import ReadingSection, excerpt_context

WORD_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
_MAIN_TYPE = WORD_MIME + ".main+xml"
_WORD = {
    "http://schemas.openxmlformats.org/wordprocessingml/2006/main",
    "http://purl.oclc.org/ooxml/wordprocessingml/main",
}


def is_word(name: str, mime: str | None = None) -> bool:
    return mime == WORD_MIME or Path(name).suffix.lower() == ".docx"


def has_word_main_part(data: bytes) -> bool:
    return office_mime(data) == WORD_MIME


@dataclass
class _Cell:
    table: int
    row: int
    column: int
    last_row: int
    last_column: int
    first_text: str = ""

    def contains(self, row, column):
        return self.row <= row <= self.last_row and self.column <= column <= self.last_column


@dataclass
class _Paragraph:
    text: str
    start: int
    number: int
    cell: _Cell | None

    def location(self):
        location = {"paragraph": self.number, "start": self.start}
        if cell := self.cell:
            location.update(
                table=cell.table,
                row=cell.row,
                column=cell.column,
                last_row=cell.last_row,
                last_column=cell.last_column,
            )
        return location

    def matches(self, target):
        if (number := target.get("paragraph")) is not None and number != self.number:
            return False
        if "table" not in target:
            return self.cell is None
        return (
            self.cell is not None
            and self.cell.table == target["table"]
            and self.cell.contains(target["row"], target["column"])
        )


class WordDocument:
    def __init__(self, data: bytes):
        try:
            with ZipFile(BytesIO(data)) as package:
                part, content_type = main_part(package)
                if content_type != _MAIN_TYPE:
                    raise ValueError("请提供标准 .docx 格式的 Word 文档")
                main = xml_part(package, part, 12 * 1024 * 1024)
        except PACKAGE_ERRORS as exc:
            raise ValueError("Word 文档无法解析，请提供完整、可直接打开的 .docx 文件") from exc
        namespace, _, root = main.tag.rpartition("}")
        if namespace.removeprefix("{") not in _WORD or root != "document":
            raise ValueError("Word 主文档格式无法识别")
        self.w = namespace + "}"
        body = main.find(self.w + "body")
        self.parts: list[_Paragraph] = []
        self.starts: list[int] = []
        self.cells: list[_Cell] = []
        self.table_count = self.total = 0
        if body is not None:
            self._blocks(body, None)
        if not self.parts:
            raise ValueError("Word 正文和表格没有可提取的文字")

    def _children(self, node, names):
        """只展开内容容器，跳过删除记录、绘图、字段指令及其他文档部件。"""
        for child in node:
            if not child.tag.startswith(self.w):
                continue
            tag = child.tag[len(self.w) :]
            if tag in names:
                yield tag, child
            elif tag in {
                "sdt",
                "sdtContent",
                "ins",
                "moveTo",
                "customXml",
                "smartTag",
                "hyperlink",
                "fldSimple",
                "dir",
                "bdo",
            }:
                yield from self._children(child, names)

    def _text(self, paragraph):
        pieces = []
        symbols = {"tab": "\t", "br": "\n", "cr": "\n", "noBreakHyphen": "‑", "softHyphen": "­"}
        for _, run in self._children(paragraph, {"r"}):
            hidden = run.find(f"{self.w}rPr/{self.w}vanish")
            if hidden is not None and hidden.get(self.w + "val", "1") not in {"0", "false", "off"}:
                continue
            for token in run:
                if token.tag == self.w + "t":
                    pieces.append(token.text or "")
                elif token.tag.startswith(self.w):
                    pieces.append(symbols.get(token.tag[len(self.w) :], ""))
        return "".join(pieces)

    def _blocks(self, node, cell):
        number = 0
        for tag, child in self._children(node, {"p", "tbl"}):
            if tag == "tbl":
                self._table(child)
                continue
            number += 1
            text = self._text(child)
            if text.strip():
                self.starts.append(self.total)
                self.parts.append(_Paragraph(text, self.total, number, cell))
                self.total += len(text)
                if cell and not cell.first_text:
                    cell.first_text = text

    def _grid_value(self, node, prop, default):
        field = node.find(f"{self.w}{prop[0]}/{self.w}{prop[1]}")
        if field is None:
            return default
        value = int(field.get(self.w + "val", str(default)))
        if not default <= value <= 32767:
            raise ValueError("Word 表格的网格位置无效")
        return value

    def _row_cells(self, tr):
        cells = []
        merging = False
        for _, tc in self._children(tr, {"tc"}):
            width = self._grid_value(tc, ("tcPr", "gridSpan"), 1)
            merge = tc.find(f"{self.w}tcPr/{self.w}hMerge")
            mode = merge.get(self.w + "val", "continue") if merge is not None else None
            if mode == "continue":
                if not merging:
                    raise ValueError("Word 表格的横向合并缺少对应起点")
                origin, span = cells[-1]
                cells[-1] = (origin, span + width)
            else:
                cells.append((tc, width))
                merging = mode == "restart"
        return cells

    def _table(self, node):
        self.table_count += 1
        table = self.table_count  # 嵌套表按其在正文中首次出现的位置单独编号。
        previous = {}
        for row, (_, tr) in enumerate(self._children(node, {"tr"}), 1):
            column = self._grid_value(tr, ("trPr", "gridBefore"), 0) + 1
            active = {}
            for tc, width in self._row_cells(tr):
                last = column + width - 1
                merge = tc.find(f"{self.w}tcPr/{self.w}vMerge")
                if merge is not None and merge.get(self.w + "val", "continue") == "continue":
                    cell = previous.get(column)
                    if cell is None or cell.last_column != last:
                        raise ValueError("Word 表格的合并单元格缺少对应起点")
                    cell.last_row = row
                else:
                    cell = _Cell(table, row, column, row, last)
                    self.cells.append(cell)
                    self._blocks(tc, cell)
                if merge is not None:
                    active[column] = cell
                column = last + 1
            previous = active

    def _paragraph(self, offset, target=None):
        if target is None:
            if offset is None or not 0 <= offset < self.total:
                raise ValueError("阅读位置已到末尾或超出 Word 正文")
            return self.parts[bisect_right(self.starts, offset) - 1]
        for part in self.parts:
            if part.matches(target) and (
                offset is None or part.start <= offset < part.start + len(part.text)
            ):
                return part
        raise ValueError("指定的 Word 段落或单元格没有对应位置的可读正文")

    def section(self, offset, target=None):
        part = self._paragraph(offset, target)
        return ReadingSection(
            part.text, "docx", part.start, self.total, word_location=part.location()
        )

    def context(self, start, end):
        part = self._paragraph(start)
        begin, stop = start - part.start, end - part.start
        if not begin < stop <= len(part.text):
            raise ValueError("引文超出 Word 段落")
        context = excerpt_context(part.text, begin, stop)
        if cell := part.cell:
            for candidate in self.cells:
                if candidate.table != cell.table or candidate is cell or not candidate.first_text:
                    continue
                label = candidate.first_text[:80] + ("…" if len(candidate.first_text) > 80 else "")
                if candidate.contains(cell.row, 1):
                    context["row_first"] = label
                if candidate.contains(1, cell.column):
                    context["column_first"] = label
        return context
