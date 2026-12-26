"""Keep host-managed plaintext and container-runtime files owned by their respective domains."""

import os
from pathlib import Path


def sync_owner() -> tuple[int, int] | None:
    """Return host deployment user (uid, gid) when running as root inside a helper."""
    uid, gid = os.getenv("QUICKQUIP_SYNC_UID"), os.getenv("QUICKQUIP_SYNC_GID")
    if (
        os.name == "posix"
        and getattr(os, "geteuid", lambda: 1)() == 0
        and uid is not None
        and gid is not None
    ):
        return (int(uid), int(gid))
    return None


def runtime_owner_for(root: Path, path: Path) -> tuple[int, int] | None:
    """Resolve owner for container-runtime vs host-owned paths under *root*.

    - ``data/**`` preserves the ``(st_uid, st_gid)`` of ``<root>/data``.
    - ``config/managed/**`` preserves the ``(st_uid, st_gid)`` of ``<root>/config/managed``.
    - All other paths (``.env``, ``prod/sendkey.env``, ``.config-sync/**``,
      ``.deploy/incoming/**``, ``releases/<id>/**``) return ``sync_owner()``.
    - Falls back to ``sync_owner()`` when the runtime parent directory does not exist yet.
    """
    root_path = Path(root).resolve()
    target = Path(path)
    try:
        rel = target.resolve().relative_to(root_path)
    except ValueError:
        try:
            rel = target.relative_to(Path(root))
        except ValueError:
            return sync_owner()
    parts = rel.parts
    anchor = None
    if parts and parts[0] == "data":
        anchor = root_path / "data"
    elif len(parts) >= 2 and parts[0] == "config" and parts[1] == "managed":
        anchor = root_path / "config" / "managed"
    if anchor is not None and anchor.exists():
        st = anchor.stat()
        return (st.st_uid, st.st_gid)
    return sync_owner()


def return_ownership(path, *, root: Path | None = None):
    if os.name != "posix" or getattr(os, "geteuid", lambda: 1)() != 0:
        return
    target = Path(path)
    if target.is_symlink() or not target.exists():
        return
    owner = runtime_owner_for(root, target) if root is not None else sync_owner()
    if owner is None:
        return
    try:
        os.chown(target, owner[0], owner[1], follow_symlinks=False)
    except TypeError:
        os.chown(target, owner[0], owner[1])


def restore_runtime_tree(root: Path) -> None:
    """Restore runtime ownership on locks, markers, and SQLite WAL/SHM/journal files.

    Runs as a no-op outside root POSIX contexts and never follows symlinks.
    """
    if os.name != "posix" or getattr(os, "geteuid", lambda: 1)() != 0:
        return
    root_path = Path(root)
    db_suffixes = ("", "-wal", "-shm", "-journal")
    targets = [
        root_path / "data/config-sync",
        root_path / "data/config-sync/write.lock",
        root_path / "data/config-sync/maintenance.json",
        root_path / "data/config-sync/identity.json",
        root_path / "data/qqconf",
        root_path / "data/qqconf/services",
        root_path / "config/managed/scheduled_messages.json.lock",
    ]
    for role in ("bot", "web"):
        for suffix in ("lock", "json"):
            targets.append(root_path / f"data/qqconf/services/{role}.{suffix}")
    for base in (root_path / "data/config_runtime.db", root_path / "config/managed/config.db"):
        for ext in db_suffixes:
            targets.append(Path(str(base) + ext))
    for target in targets:
        if target.is_symlink() or not target.exists():
            continue
        return_ownership(target, root=root_path)
