"""本地目录插件 (.data/plugins/*.py) 与 Markdown 技能卡 (.data/skills/*.md) 加载器。"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

from mkbot.plugins.contracts import Manifest, Plugin

_FRONTMATTER_RE = re.compile(r"^---\r?\n(.*?)\r?\n---\r?\n(.*)$", re.DOTALL)


def parse_markdown_skill(path: Path) -> Plugin:
    raw = path.read_text(encoding="utf-8").strip()
    meta: dict[str, str] = {}
    body = raw
    if match := _FRONTMATTER_RE.match(raw):
        header, body = match.group(1), match.group(2).strip()
        for line in header.splitlines():
            key, sep, val = line.partition(":")
            if sep:
                meta[key.strip().lower()] = val.strip().strip('"').strip("'")
    if not body:
        raise ValueError("Markdown 技能卡正文不能为空")
    raw_id = meta.get("id") or re.sub(r"[^a-z0-9_]+", "_", path.stem.lower()).strip("_")
    if not raw_id or not raw_id[0].isalpha():
        raw_id = "skill_" + raw_id
    pid = raw_id[:40]
    manifest = Manifest(
        id=pid,
        name=meta.get("name") or path.stem,
        version=meta.get("version") or "1.0.0",
        description=meta.get("description") or f"本地技能卡：{path.stem}",
        when_to_use=meta.get("when_to_use")
        or meta.get("description")
        or f"需要使用 {path.stem} 时",
        audience=meta.get("audience") or "*",
        source_note=path.name,
        instructions=body[:12_000],
    )
    return Plugin(manifest, (), on_demand=True)


def load_python_plugins(path: Path) -> list[Plugin]:
    module_name = f"mkbot_local_plugin_{path.stem}"
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise ValueError(f"无法读取插件文件 {path.name}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    factory = getattr(module, "register", None)
    if not callable(factory):
        raise ValueError(f"插件 {path.name} 需提供可调用的 register() 函数")
    produced = factory()
    if isinstance(produced, Plugin):
        return [produced]
    if isinstance(produced, (list, tuple)) and all(isinstance(p, Plugin) for p in produced):
        return list(produced)
    raise ValueError(f"插件 {path.name} 的 register() 必须返回 Plugin 或 Plugin 列表")
