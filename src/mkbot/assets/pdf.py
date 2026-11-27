"""按 PDF 物理页提取文字，按同一页的原始版面生成预览。"""

import math
from bisect import bisect_right
from collections import OrderedDict
from contextlib import closing, contextmanager
from io import BytesIO
from pathlib import Path
from threading import Lock

import pypdfium2 as pdfium
from pypdfium2 import raw

from mkbot.assets.text import ReadingSection

# PDFium 在一个进程中不能跨线程同时调用，即便两个请求打开不同文件。
_library_lock = Lock()


def is_pdf(name: str, mime: str | None = None) -> bool:
    return mime == "application/pdf" or Path(name).suffix.lower() == ".pdf"


@contextmanager
def _open(data):
    with _library_lock:
        try:
            with closing(pdfium.PdfDocument(data)) as document:
                yield document
        except pdfium.PdfiumError as exc:
            if exc.err_code == raw.FPDF_ERR_PASSWORD:
                raise ValueError("PDF 需要密码，请提供可以直接打开的副本") from exc
            raise ValueError("PDF 无法解析，请检查文件是否完整") from exc


def _page_text(document, index):
    with closing(document[index]) as page, closing(page.get_textpage()) as layer:
        text = layer.get_text_bounded().replace("\r\n", "\n").replace("\r", "\n")
        return text if text.strip() else ""


class ScanRequired(ValueError):
    """这份 PDF 或指定的物理页没有可供阅读的文字层。"""


class PdfReader:
    def __init__(self):
        # 只缓存各页的字符终点。每次返回正文前仍从经过哈希核对的附件读取原页。
        self._ends: OrderedDict[str, tuple[int, ...]] = OrderedDict()

    def _page_ends(self, document, digest):
        if digest in self._ends:
            self._ends.move_to_end(digest)
            return self._ends[digest]
        ends = []
        total = 0
        for index in range(len(document)):
            total += len(_page_text(document, index))
            ends.append(total)
        self._ends[digest] = tuple(ends)
        if len(self._ends) > 32:
            self._ends.popitem(last=False)
        return self._ends[digest]

    def section(self, data, digest, offset, number=None):
        with _open(data) as document:
            ends = self._page_ends(document, digest)
            if not ends:
                raise ValueError("PDF 没有页面")
            if number is None:
                if not ends[-1]:
                    raise ScanRequired("PDF 没有可提取的文字层")
                if offset is None or not 0 <= offset < ends[-1]:
                    raise ValueError("阅读位置已到末尾或超出 PDF 正文")
                index = bisect_right(ends, offset)
            else:
                if not 1 <= number <= len(ends):
                    raise ValueError(f"PDF 共 {len(ends)} 页，页码超出范围")
                index = number - 1
            start = ends[index - 1] if index else 0
            if start == ends[index]:
                raise ScanRequired(f"PDF 第 {index + 1} 页没有可提取的文字")
            if offset is not None and not start <= offset < ends[index]:
                raise ValueError("字符位置不在指定的 PDF 页内")
            page = {"number": index + 1, "count": len(ends), "start": start}
            return ReadingSection(_page_text(document, index), "pdf", start, ends[-1], page)

    @staticmethod
    def page_count(data):
        with _open(data) as document:
            if not len(document):
                raise ValueError("PDF 没有页面")
            return len(document)

    @staticmethod
    def preview(data, number, *, pixels=1440):
        with _open(data) as document:
            if not 1 <= number <= len(document):
                raise ValueError(f"PDF 共 {len(document)} 页，页码超出范围")
            with closing(document[number - 1]) as page:
                width, height = page.get_size()
                if not all(math.isfinite(n) and n > 0 for n in (width, height)):
                    raise ValueError("PDF 页尺寸无效")
                with closing(page.render(scale=pixels / max(width, height))) as bitmap:
                    with bitmap.to_pil() as image, BytesIO() as output:
                        image.save(output, format="PNG")
                        return output.getvalue()
