"""Durable publication of configuration assets and migration recovery evidence."""

from __future__ import annotations

from pathlib import Path

from quickquip.common import fs_durability as _fs

sync_directory = _fs.sync_directory
durable_write = _fs.durable_write


def ensure_directory(path: Path) -> None:
    missing = []
    directory = path
    while not directory.exists():
        missing.append(directory)
        directory = directory.parent
    path.mkdir(parents=True, exist_ok=True)
    for directory in reversed(missing):
        sync_directory(directory.parent)


__all__ = [
    "durable_write",
    "ensure_directory",
    "sync_directory",
]
