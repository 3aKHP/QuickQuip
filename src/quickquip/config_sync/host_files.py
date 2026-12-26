"""Keep host-managed plaintext and container-runtime files owned by their respective domains."""

import os
from pathlib import Path
import stat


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


def _relative_parts(target: Path, base: Path) -> tuple[str, ...] | None:
    try:
        return target.resolve().relative_to(base.resolve()).parts
    except ValueError:
        try:
            return target.relative_to(base).parts
        except ValueError:
            return None


def runtime_owner_for(
    root: Path, path: Path, *, application: Path | None = None
) -> tuple[int, int] | None:
    """Resolve owner for container-runtime vs host-owned paths under *root*.

    - ``data/**`` preserves the ``(st_uid, st_gid)`` of ``<root>/data``.
    - ``config/managed/**`` preserves the ``(st_uid, st_gid)`` of ``<root>/config/managed``
      (falling back to ``<root>/data``, then ``<application>/config``).
    - ``<application>/config/**`` and ``<application>/llm_about/**`` (and flat
      ``<root>/config/**``, ``<root>/llm_about/**``) preserve ``<root>/data``
      (falling back to ``<application>/config``).
    - All other paths (``.env``, ``prod/sendkey.env``, ``.config-sync/**``,
      ``.deploy/incoming/**``, ``releases/<id>/**``) return ``sync_owner()``.
    - Falls back to ``sync_owner()`` when the runtime anchor directory does not exist yet.
    """
    root_path = Path(root).resolve()
    app_path = Path(application).resolve() if application is not None else root_path
    target = Path(path)

    anchors: list[Path] = []
    if app_path != root_path:
        app_parts = _relative_parts(target, app_path)
        if app_parts and app_parts[0] in ("config", "llm_about"):
            anchors = [root_path / "data", app_path / "config"]

    if not anchors:
        parts = _relative_parts(target, root_path)
        if parts is None:
            return sync_owner()
        if parts and parts[0] == "data":
            anchors = [root_path / "data"]
        elif len(parts) >= 2 and parts[0] == "config" and parts[1] == "managed":
            anchors = [root_path / "config" / "managed", root_path / "data", app_path / "config"]
        elif parts and parts[0] in ("config", "llm_about"):
            anchors = [root_path / "data", app_path / "config"]

    for anchor in anchors:
        if anchor.exists():
            st = anchor.stat()
            return (st.st_uid, st.st_gid)
    return sync_owner()


def return_ownership(path, *, root: Path | None = None, application: Path | None = None):
    if os.name != "posix" or getattr(os, "geteuid", lambda: 1)() != 0:
        return
    target = Path(path)
    if target.is_symlink() or not target.exists():
        return
    owner = (
        runtime_owner_for(root, target, application=application)
        if root is not None
        else sync_owner()
    )
    if owner is None:
        return
    try:
        os.chown(target, owner[0], owner[1], follow_symlinks=False)
    except TypeError:
        os.chown(target, owner[0], owner[1])


def restore_runtime_tree(root: Path) -> None:
    """Restore runtime ownership and shared modes on locks, markers, and SQLite WAL files.

    Runs as a no-op outside root POSIX contexts and never follows symlinks or touches
    host-private ``.config-sync/``.
    """
    if os.name != "posix" or getattr(os, "geteuid", lambda: 1)() != 0:
        return
    root_path = Path(root)
    db_suffixes = ("", "-wal", "-shm", "-journal")
    shared_dirs = (
        root_path / "data/config-sync",
        root_path / "data/environment",
    )
    shared_files = (
        root_path / "data/config-sync/write.lock",
        root_path / "data/config-sync/maintenance.json",
        root_path / "data/config-sync/identity.json",
        root_path / "data/environment/active.json",
    )
    targets = [
        *shared_dirs,
        *shared_files,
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
    for directory in shared_dirs:
        if directory.is_symlink() or not directory.is_dir():
            continue
        st = os.lstat(directory)
        if stat.S_ISDIR(st.st_mode) and (st.st_mode & 0o7777) != 0o2770:
            os.chmod(directory, 0o2770)
    for file_path in shared_files:
        if file_path.is_symlink() or not file_path.is_file():
            continue
        st = os.lstat(file_path)
        if stat.S_ISREG(st.st_mode) and (st.st_mode & 0o7777) != 0o660:
            os.chmod(file_path, 0o660)
