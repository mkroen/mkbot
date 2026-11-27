"""Office 开放文档包的主部件、内部关系和有界 XML 读取。"""

import posixpath
from io import BytesIO
from pathlib import Path
from urllib.parse import unquote
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile
from zlib import error as ZlibError

REL_NS = "{http://schemas.openxmlformats.org/package/2006/relationships}"
_TYPES = "{http://schemas.openxmlformats.org/package/2006/content-types}"
OFFICE_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/"
STRICT_REL = "http://purl.oclc.org/ooxml/officeDocument/relationships/"
PACKAGE_ERRORS = (KeyError, BadZipFile, ET.ParseError, RuntimeError, ZlibError, EOFError)


class _Tree(ET.TreeBuilder):
    def __init__(self):
        super().__init__()
        self.depth = self.nodes = 0

    def start(self, tag, attrs):
        self.depth += 1
        self.nodes += 1
        if self.depth > 120 or self.nodes > 220_000:
            raise ValueError("Office 文档结构超出阅读上限")
        return super().start(tag, attrs)

    def end(self, tag):
        self.depth -= 1
        return super().end(tag)

    def doctype(self, name, pubid, system):
        raise ValueError("Office 文档不支持外部或自定义 XML 声明")


def xml_part(package, part, limit):
    info = package.getinfo(part)
    if info.file_size > limit:
        raise ValueError("Office 文档部件超出阅读上限")
    return ET.fromstring(package.read(info), parser=ET.XMLParser(target=_Tree()))


def target_part(parent, target):
    name = unquote(target)
    part = posixpath.normpath(posixpath.join(posixpath.dirname(parent), name)).lstrip("/")
    if part in ("", ".", "..") or part.startswith("../") or "\\" in part:
        raise ValueError("Office 文档内部部件名称无效")
    return part


def main_part(package):
    relationships = xml_part(package, "_rels/.rels", 512_000)
    targets = [
        rel.get("Target", "")
        for rel in relationships.findall(REL_NS + "Relationship")
        if rel.get("Type") in (OFFICE_REL + "officeDocument", STRICT_REL + "officeDocument")
        and rel.get("TargetMode", "Internal") == "Internal"
    ]
    if len(targets) != 1:
        raise ValueError("Office 包应有一个主文档")
    part = target_part("", targets[0])
    types = xml_part(package, "[Content_Types].xml", 512_000)
    overrides = {
        unquote(e.get("PartName", "")): e.get("ContentType")
        for e in types.findall(_TYPES + "Override")
    }
    defaults = {
        e.get("Extension", "").lower(): e.get("ContentType")
        for e in types.findall(_TYPES + "Default")
    }
    return part, overrides.get("/" + part, defaults.get(Path(part).suffix[1:].lower()))


def office_mime(data):
    if not data.startswith(b"PK\x03\x04"):
        return None
    try:
        with ZipFile(BytesIO(data)) as package:
            _, value = main_part(package)
            return value.removesuffix(".main+xml") if value else None
    except (ValueError, *PACKAGE_ERRORS):
        return None
