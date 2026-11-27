"""Filesystem paths for Windows installations with the legacy path limit enabled."""

import os
from pathlib import Path


def native_path(path, *, tree=False):
    if os.name != "nt":
        return path
    name = os.fspath(path.absolute())
    if name.startswith("\\\\?\\") or (not tree and len(name.encode("utf-16-le")) < 248 * 2):
        return path
    if name.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + name[2:])
    return Path("\\\\?\\" + name)
