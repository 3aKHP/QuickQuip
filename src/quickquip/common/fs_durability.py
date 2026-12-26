"""Durable filesystem helpers with atomic temp-file replacement and fsync."""

from __future__ import annotations

import os
from pathlib import Path
import tempfile


def sync_directory(path: Path) -> None:
    # Windows does not expose directory handles to fsync through Python's os API.
    if os.name == "nt":
        return
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def ensure_directory(path: Path) -> None:
    missing = []
    directory = path
    while not directory.exists():
        missing.append(directory)
        directory = directory.parent
    path.mkdir(parents=True, exist_ok=True)
    for directory in reversed(missing):
        sync_directory(directory.parent)


def durable_write(
    path: Path,
    content: bytes,
    *,
    mode: int | None = None,
    owner: tuple[int, int] | None = None,
) -> None:
    """Atomically write *content* to *path* using a unique temp file and fsync.

    When *mode* is provided on POSIX, ``os.fchmod`` is applied to the temporary
    descriptor before closing and replacing the target so the published file
    never appears with overly permissive default permissions. When *owner* is
    provided and the process runs as root on POSIX, ``os.fchown`` is applied on
    the temporary descriptor before ``os.replace`` to avoid post-replace races.
    """
    ensure_directory(path.parent)
    descriptor, name = tempfile.mkstemp(
        dir=path.parent,
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
            if mode is not None and os.name != "nt":
                os.fchmod(stream.fileno(), mode)
            if (
                owner is not None
                and os.name != "nt"
                and hasattr(os, "fchown")
                and getattr(os, "geteuid", lambda: 1)() == 0
            ):
                os.fchown(stream.fileno(), owner[0], owner[1])
        os.replace(temporary, path)
        sync_directory(path.parent)
    finally:
        temporary.unlink(missing_ok=True)
