"""单实例快照备份与离线校验还原（SQLite 在线快照 + 附件打包）。"""

from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4
from zipfile import ZIP_DEFLATED, BadZipFile, ZipFile

from mkbot.domain.errors import Conflict, NotFound
from mkbot.runtime.clock import SystemClock, timestamp
from mkbot.storage.database import SCHEMA_VERSION
from mkbot.storage.instance_lock import InstanceLock

DATABASE = "mkbot.sqlite3"
SNAPSHOT = "latest.zip"
MANIFEST = "manifest.json"
FORMAT = "mkbot.snapshot.v1"


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def _disjoint(source: Path, archive: Path) -> None:
    src = source.resolve()
    dst = archive.resolve()
    if src == dst or src in dst.parents or dst in src.parents:
        raise ValueError("备份目录必须独立于实例数据目录")


class BackupStore:
    def __init__(self, directory: Path, clock=None) -> None:
        self.directory = Path(directory).resolve()
        self.snapshot = self.directory / SNAPSHOT
        self.clock = clock or SystemClock()

    def _read_manifest(self, archive_path: Path) -> tuple[dict, str]:
        if not archive_path.is_file():
            raise NotFound("尚未保存任何实例备份")
        try:
            with ZipFile(archive_path, "r") as zf:
                raw = zf.read(MANIFEST)
                meta = json.loads(raw.decode("utf-8"))
        except (OSError, BadZipFile, KeyError, ValueError) as exc:
            raise Conflict(f"备份包已损坏：{exc}") from None
        if meta.get("format") != FORMAT:
            raise Conflict("不支持的备份格式")
        point = _sha256_file(archive_path)
        return meta, point

    def status(self) -> dict:
        result = {"directory": str(self.directory), "latest": None}
        if self.snapshot.is_file():
            meta, point = self._read_manifest(self.snapshot)
            result["latest"] = {
                "point": point,
                "saved_at": meta["saved_at"],
                "schema_version": meta["schema_version"],
                "assets_count": len(meta.get("assets", {})),
                "size": self.snapshot.stat().st_size,
            }
        return result

    def capture(self, source: Path, expected: str | None = None) -> dict:
        source = Path(source).resolve()
        _disjoint(source, self.directory)
        source_db = source / DATABASE
        if not source_db.is_file():
            raise NotFound("找不到待备份的实例数据库")
        self.directory.mkdir(parents=True, exist_ok=True)
        lock = InstanceLock(self.directory / "backup.lock")
        try:
            lock.acquire()
        except Conflict:
            raise Conflict("此备份目录正在保存另一个快照") from None
        try:
            if expected is not None:
                if not self.snapshot.is_file():
                    raise Conflict("当前没有已保存的备份回执")
                _, current_point = self._read_manifest(self.snapshot)
                if current_point != expected:
                    raise Conflict("当前备份回执已变化，请刷新后重试")
            now = timestamp(self.clock.now())
            staged = self.directory / f".saving-{uuid4().hex}.zip"
            with TemporaryDirectory(prefix="mkbot-snap-") as tmp:
                tmp_db = Path(tmp) / DATABASE
                with (
                    closing(sqlite3.connect(source_db)) as src_conn,
                    closing(sqlite3.connect(tmp_db)) as dst_conn,
                ):
                    src_conn.backup(dst_conn)
                    schema_ver = dst_conn.execute("PRAGMA user_version").fetchone()[0]
                db_sha = _sha256_file(tmp_db)
                assets_dir = source / "assets"
                assets_meta: dict[str, str] = {}
                with ZipFile(staged, "w", ZIP_DEFLATED, compresslevel=3) as zf:
                    zf.write(tmp_db, DATABASE)
                    if assets_dir.is_dir():
                        for item in sorted(assets_dir.iterdir()):
                            if item.is_file():
                                assets_meta[item.name] = _sha256_file(item)
                                zf.write(item, f"assets/{item.name}")
                    manifest = {
                        "format": FORMAT,
                        "saved_at": now,
                        "schema_version": schema_ver,
                        "database_sha256": db_sha,
                        "assets": assets_meta,
                    }
                    zf.writestr(MANIFEST, json.dumps(manifest, ensure_ascii=False, indent=2))
            staged.replace(self.snapshot)
            return self.status()["latest"]
        except (OSError, sqlite3.DatabaseError, BadZipFile) as exc:
            raise Conflict(f"保存快照失败：{exc}") from None
        finally:
            lock.release()

    def verify(self, expected: str | None = None) -> dict:
        meta, point = self._read_manifest(self.snapshot)
        if expected is not None and point != expected:
            raise Conflict("当前备份回执与指定回执不一致")
        with TemporaryDirectory(prefix="mkbot-verify-") as tmp:
            self._extract_and_check(Path(tmp), meta)
        return {
            "point": point,
            "saved_at": meta["saved_at"],
            "schema_version": meta["schema_version"],
            "assets_count": len(meta.get("assets", {})),
            "size": self.snapshot.stat().st_size,
        }

    def _extract_and_check(self, target: Path, meta: dict) -> None:
        try:
            with ZipFile(self.snapshot, "r") as zf:
                db_bytes = zf.read(DATABASE)
                if _sha256_bytes(db_bytes) != meta["database_sha256"]:
                    raise Conflict("备份数据库校验和不一致")
                target.mkdir(parents=True, exist_ok=True)
                db_path = target / DATABASE
                db_path.write_bytes(db_bytes)
                with closing(sqlite3.connect(db_path)) as conn:
                    check = conn.execute("PRAGMA quick_check").fetchone()
                    if not check or check[0] != "ok":
                        raise Conflict("备份数据库完整性校验失败")
                    ver = conn.execute("PRAGMA user_version").fetchone()[0]
                    if ver > SCHEMA_VERSION:
                        raise Conflict("备份数据库版本高于当前程序")
                assets_map = meta.get("assets", {})
                if assets_map:
                    assets_out = target / "assets"
                    assets_out.mkdir(parents=True, exist_ok=True)
                    for name, expected_sha in assets_map.items():
                        if "/" in name or "\\" in name or name in (".", ".."):
                            raise Conflict("备份附件文件名无效")
                        data = zf.read(f"assets/{name}")
                        if _sha256_bytes(data) != expected_sha:
                            raise Conflict(f"备份附件校验失败：{name}")
                        (assets_out / name).write_bytes(data)
        except (OSError, BadZipFile, KeyError, sqlite3.DatabaseError) as exc:
            raise Conflict(f"备份校验失败：{exc}") from None

    def restore(
        self, destination: Path, *, source: Path | None = None, expected: str | None = None
    ) -> dict:
        destination = Path(destination).resolve()
        if destination.exists():
            raise Conflict("目标还原目录已存在，请指定新目录")
        if source is not None and expected is None:
            saved = self.capture(source)
            expected = saved["point"]
        meta, point = self._read_manifest(self.snapshot)
        if expected is not None and point != expected:
            raise Conflict("当前备份回执与指定回执不一致")
        try:
            self._extract_and_check(destination, meta)
            # 还原出的新实例默认保持暂停状态，避免未核对即自动发消息。
            with closing(sqlite3.connect(destination / DATABASE)) as conn:
                conn.execute("UPDATE characters SET paused=1 WHERE id='main'")
                conn.commit()
        except BaseException:
            shutil.rmtree(destination, ignore_errors=True)
            raise
        return {
            "point": point,
            "destination": str(destination),
            "saved_at": meta["saved_at"],
            "paused": True,
        }

    def restore_managed(self, source: Path, expected: str) -> dict:
        source = Path(source).resolve()
        stamp = self.clock.now().strftime("%Y%m%d-%H%M%S")
        destination = source.with_name(f"{source.name}.restored-{stamp}-{uuid4().hex[:6]}")
        return self.restore(destination, expected=expected)
