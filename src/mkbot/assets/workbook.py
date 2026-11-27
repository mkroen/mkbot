"""按工作表及实际保存的单元格读取 XLSX，用同一字符位置核对原件和引文。"""

import posixpath
import re
from bisect import bisect_right
from dataclasses import dataclass
from datetime import datetime, timedelta
from io import BytesIO
from itertools import accumulate, islice
from pathlib import Path
from zipfile import ZipFile

from openpyxl.formula.translate import Translator, TranslatorError
from openpyxl.styles.numbers import (
    BUILTIN_FORMATS,
    is_date_format,
    is_datetime,
    is_timedelta_format,
)
from openpyxl.utils.cell import coordinate_to_tuple, get_column_letter
from openpyxl.utils.datetime import CALENDAR_MAC_1904, CALENDAR_WINDOWS_1900, from_excel
from openpyxl.utils.escape import unescape
from openpyxl.worksheet.cell_range import CellRange

from mkbot.assets.office import (
    OFFICE_REL,
    PACKAGE_ERRORS,
    REL_NS,
    STRICT_REL,
    main_part,
    target_part,
    xml_part,
)
from mkbot.assets.text import ReadingSection, excerpt_context

WORKBOOK_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
_SHEET_NS = {
    "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}",
    "{http://purl.oclc.org/ooxml/spreadsheetml/main}",
}
_PART_LIMIT = 16 * 1024 * 1024
_PAGE_SIZE = 12


def is_workbook(name, mime=None):
    return mime == WORKBOOK_MIME or Path(name).suffix.lower() == ".xlsx"


def _namespace(root, name):
    ns, _, tag = root.tag.rpartition("}")
    ns += "}"
    if ns not in _SHEET_NS or tag != name:
        raise ValueError("XLSX 工作簿部件格式无法识别")
    return ns


def _address(address):
    if not re.fullmatch(r"\$?[A-Za-z]{1,3}\$?[1-9][0-9]{0,6}", address or ""):
        raise ValueError("请用 A1 形式指定单元格")
    normalized = address.upper().replace("$", "")
    row, column = coordinate_to_tuple(normalized)
    if row > 1048576 or column > 16384:
        raise ValueError("单元格超出 Excel 工作表范围")
    return normalized


def _rich_text(node, ns):
    if node is None:
        return ""
    runs = []
    for element in node:
        if element.tag == ns + "t":
            runs.append(element.text or "")
        elif element.tag == ns + "r":
            runs.extend(child.text or "" for child in element.findall(ns + "t"))
    return "".join(runs)


def _formats(package, path):
    if path is None:
        return []
    root = xml_part(package, path, _PART_LIMIT)
    ns = _namespace(root, "styleSheet")
    custom = {
        int(e.get("numFmtId")): e.get("formatCode", "")
        for e in root.findall(f"{ns}numFmts/{ns}numFmt")
    }
    formats = BUILTIN_FORMATS | custom
    return [
        formats.get(int(e.get("numFmtId", 0)), "General")
        for e in root.findall(f"{ns}cellXfs/{ns}xf")
    ]


def _scalar(kind, value, fmt, strings, epoch):
    if kind == "s":
        index = int(value)
        if not 0 <= index < len(strings):
            raise ValueError("XLSX 共享文字编号无效")
        value, kind = strings[index], "str"
    if kind == "b":
        if value not in ("1", "0", "true", "false"):
            raise ValueError("XLSX 逻辑值无效")
        return ("TRUE" if value in ("1", "true") else "FALSE"), "boolean"
    if kind == "n" and is_date_format(fmt):
        serial = float(value)
        duration = is_timedelta_format(fmt)
        if epoch == CALENDAR_WINDOWS_1900 and 60 <= serial < 61 and not duration:
            # Excel 的 1900 日期系统保存了一个不存在的闰日。保留原序号。
            return value, "date_serial"
        converted = from_excel(serial, epoch, timedelta=duration)
        if (
            0 <= serial < 1
            and epoch == CALENDAR_MAC_1904
            and is_datetime(fmt) in ("date", "datetime")
        ):
            converted = epoch + timedelta(days=serial)
        if isinstance(converted, datetime) and is_datetime(fmt) == "date":
            converted = converted.date()
        return (
            str(converted) if duration else converted.isoformat()
        ), "duration" if duration else "date"
    if kind in ("str", "inlineStr") and "_x" in value:
        value = unescape(value).encode("utf-16-le", "surrogatepass").decode("utf-16-le")
    return value, {"n": "number", "e": "error", "d": "date"}.get(kind, "text")


@dataclass
class Cell:
    sheet: str
    address: str
    text: str
    kind: str
    fmt: str
    formula: str | None
    hidden: bool
    start: int = 0
    merge: str | None = None


def _read_cell(node, ns, sheet, addr, strings, formats, epoch, shared, hidden):
    formula = node.find(ns + "f")
    expression = None
    if formula is not None:
        expression = "=" + formula.text if formula.text else None
        if formula.get("t") == "shared":
            group = formula.get("si")
            if expression:
                shared[group] = Translator(expression, origin=addr)
            elif group in shared:
                expression = shared[group].translate_formula(addr)
    typ = node.get("t", "n")
    value = _rich_text(node.find(ns + "is"), ns) if typ == "inlineStr" else node.findtext(ns + "v")
    style = int(node.get("s", 0))
    if not 0 <= style < max(1, len(formats)):
        raise ValueError("XLSX 单元格样式编号无效")
    fmt = formats[style] if formats else "General"
    if value not in (None, ""):
        text, kind = _scalar(typ, value, fmt, strings, epoch)
        if formula is not None:
            kind = "cached_error" if kind == "error" else "cached_formula"
    elif expression:
        text, kind = expression, "formula"
    else:
        return None
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return Cell(sheet, addr, text, kind, fmt, expression, hidden) if text.strip() else None


class WorkbookDocument:
    def __init__(self, data):
        self.sheets = {}
        self.states = {}
        self.merges = {}
        self.cells = []
        self.starts = []
        self.total = 0
        try:
            with ZipFile(BytesIO(data)) as package:
                entries = package.infolist()
                if len(entries) > 4096 or sum(e.file_size for e in entries) > 96 * 1024 * 1024:
                    raise ValueError("XLSX 工作簿解包大小超出阅读上限")
                self._load(package)
        except (*PACKAGE_ERRORS, TypeError, IndexError, OverflowError, TranslatorError) as exc:
            raise ValueError("XLSX 工作簿无法解析，请提供完整的 .xlsx 文件") from exc
        if not self.cells:
            raise ValueError("XLSX 工作簿没有可阅读的单元格")

    def _load(self, package):
        path, content_type = main_part(package)
        if content_type != WORKBOOK_MIME + ".main+xml":
            raise ValueError("请提供标准的 .xlsx 工作簿")
        root = xml_part(package, path, _PART_LIMIT)
        ns = _namespace(root, "workbook")
        prop = root.find(ns + "workbookPr")
        epoch = (
            CALENDAR_MAC_1904
            if prop is not None and prop.get("date1904") in ("1", "true")
            else CALENDAR_WINDOWS_1900
        )
        rel_file = posixpath.join(
            posixpath.dirname(path), "_rels", posixpath.basename(path) + ".rels"
        )
        links = {}
        for rel in xml_part(package, rel_file, 1_024_000).findall(REL_NS + "Relationship"):
            typ = rel.get("Type", "")
            base, _, kind = typ.rpartition("/")
            if (
                base + "/" in (OFFICE_REL, STRICT_REL)
                and rel.get("TargetMode", "Internal") == "Internal"
            ):
                links[rel.get("Id")] = (kind, target_part(path, rel.get("Target", "")))
        parts = {kind: target for kind, target in links.values()}
        strings = []
        if "sharedStrings" in parts:
            table = xml_part(package, parts["sharedStrings"], _PART_LIMIT)
            sns = _namespace(table, "sst")
            strings = [_rich_text(si, sns) for si in table.findall(sns + "si")]
        formats = _formats(package, parts.get("styles"))
        used = set()
        for sheet in root.findall(f"{ns}sheets/{ns}sheet"):
            ident = sheet.get("{" + OFFICE_REL.rstrip("/") + "}id") or sheet.get(
                "{" + STRICT_REL.rstrip("/") + "}id"
            )
            kind, target = links[ident]
            if kind != "worksheet":
                continue
            name = sheet.attrib["name"]
            if name in self.sheets or target in used:
                raise ValueError("XLSX 工作表名称或部件重复")
            used.add(target)
            self.states[name] = sheet.get("state", "visible")
            self._sheet(xml_part(package, target, _PART_LIMIT), name, strings, formats, epoch)

    def _sheet(self, root, name, strings, formats, epoch):
        ns = _namespace(root, "worksheet")
        cells = self.sheets[name] = {}
        ranges = self.merges[name] = []
        edges = [0] * 16386
        for col in root.findall(f"{ns}cols/{ns}col"):
            if col.get("hidden") in ("1", "true"):
                first, last = int(col.attrib["min"]), int(col.attrib["max"])
                if not 1 <= first <= last <= 16384:
                    raise ValueError("XLSX 列范围无效")
                edges[first] += 1
                edges[last + 1] -= 1
        hidden_cols = list(accumulate(edges))
        shared = {}
        last_row = 0
        for row in root.findall(f"{ns}sheetData/{ns}row"):
            last_row = int(row.get("r", last_row + 1))
            hidden_row = row.get("hidden") in ("1", "true")
            column = 0
            for node in row.findall(ns + "c"):
                addr = _address(node.get("r") or f"{get_column_letter(column + 1)}{last_row}")
                number, column = coordinate_to_tuple(addr)
                if number != last_row or addr in cells:
                    raise ValueError("XLSX 单元格坐标和数据行不一致")
                cell = _read_cell(
                    node,
                    ns,
                    name,
                    addr,
                    strings,
                    formats,
                    epoch,
                    shared,
                    hidden_row or bool(hidden_cols[column]),
                )
                if cell is not None:
                    cells[addr] = cell
                    self.total += len(cell.text)
                    if self.total > 16 * 1024 * 1024:
                        raise ValueError("XLSX 单元格正文超出阅读上限")
        for node in root.findall(f"{ns}mergeCells/{ns}mergeCell"):
            region = CellRange(node.attrib["ref"])
            anchor = f"{get_column_letter(region.min_col)}{region.min_row}"
            if anchor in cells:
                cells[anchor].merge = region.coord
                ranges.append((region, anchor))
        start = self.starts[-1] + len(self.cells[-1].text) if self.cells else 0
        for addr in sorted(cells, key=coordinate_to_tuple):
            cell = cells[addr]
            cell.start = start
            self.starts.append(start)
            self.cells.append(cell)
            start += len(cell.text)

    def _lookup(self, sheet, address):
        if sheet not in self.sheets:
            raise ValueError("找不到指定的工作表")
        cells = self.sheets[sheet]
        if address is None:
            return min(cells.values(), key=lambda cell: cell.start, default=None)
        addr = _address(address)
        if addr in cells:
            return cells[addr]
        row, col = coordinate_to_tuple(addr)
        for region, anchor in self.merges[sheet]:
            if region.min_row <= row <= region.max_row and region.min_col <= col <= region.max_col:
                return cells[anchor]
        return None

    def section(self, offset, target=None):
        if target is None:
            if offset is None or not 0 <= offset < self.total:
                raise ValueError("阅读位置已到末尾或超出 XLSX 工作簿")
            cell = self.cells[bisect_right(self.starts, offset) - 1]
        else:
            cell = self._lookup(target["sheet"], target.get("cell"))
            if (
                cell is None
                or offset is not None
                and not cell.start <= offset < cell.start + len(cell.text)
            ):
                raise ValueError("指定单元格或工作表没有对应位置的可读内容")
        location = {
            "sheet": cell.sheet,
            "cell": cell.address,
            "start": cell.start,
            "kind": cell.kind,
        }
        if cell.merge:
            location["merged_range"] = cell.merge
        if cell.hidden or self.states[cell.sheet] != "visible":
            location["hidden"] = True
        if cell.fmt != "General":
            location["number_format"] = cell.fmt
        return ReadingSection(cell.text, "xlsx", cell.start, self.total, sheet_location=location)

    def browse(self, sheet, query, offset):
        term = query.casefold()
        if sheet is None:
            rows = (
                {"sheet": name, "state": self.states[name], "cells": len(cells)}
                for name, cells in self.sheets.items()
                if term in name.casefold()
            )
        else:
            if sheet not in self.sheets:
                raise ValueError("找不到指定的工作表")
            rows = (
                {"cell": cell.address, "kind": cell.kind}
                for cell in self.cells
                if cell.sheet == sheet
                and (term in cell.text.casefold() or term == cell.address.casefold())
            )
        page = list(islice(rows, offset, offset + _PAGE_SIZE + 1))
        return {
            "items": page[:_PAGE_SIZE],
            "next_offset": offset + _PAGE_SIZE if len(page) > _PAGE_SIZE else None,
        }

    def context(self, start, end):
        section = self.section(start)
        cell = self.cells[bisect_right(self.starts, start) - 1]
        result = excerpt_context(section.text, start - cell.start, end - cell.start)
        row, column = coordinate_to_tuple(cell.address)
        for label, addr in (
            ("row_first", f"A{row}"),
            ("column_first", f"{get_column_letter(column)}1"),
        ):
            head = self._lookup(cell.sheet, addr)
            if head and head is not cell:
                result[label] = head.text[:80] + ("…" if len(head.text) > 80 else "")
        if cell.formula:
            result["formula"] = cell.formula
        return result
