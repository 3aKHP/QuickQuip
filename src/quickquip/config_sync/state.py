"""Private durable identities, snapshots, receipts and operation journals."""

import base64
from contextlib import contextmanager
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import threading
import uuid

from filelock import FileLock

from quickquip.config_sync.host_files import return_ownership, runtime_owner_for, sync_owner
from quickquip.configuration.inventory import SECRET_FILES
from quickquip.llm.config_durability import durable_write, sync_directory
from quickquip.llm.config_errors import ConfigError
from quickquip.config_sync.bundle import digest

logger = logging.getLogger(__name__)
_QQSYNC_PREFIX = "qqsync/"
_TERMINAL_PHASES = frozenset({"confirmed", "recovered"})
_CLIENT_LOCK_STATE = threading.local()


def _sync_owner() -> tuple[int, int] | None:
    return sync_owner()


def identifier(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{32}", value):
        raise ConfigError("invalid_field", "Expected a synchronization UUID")
    return value


def _scrub_files(files) -> None:
    if not isinstance(files, dict):
        return
    for name in SECRET_FILES:
        entry = files.get(name)
        if not isinstance(entry, dict) or "content" not in entry:
            continue
        raw = base64.b64decode(entry["content"], validate=True)
        files[name] = {
            "redacted": True,
            "sha256": hashlib.sha256(raw).hexdigest(),
            "mode": entry.get("mode", 0o600),
        }


def scrub_record_secrets(record):
    """Replace SECRET_FILES base64 payloads with redacted metadata and SHA-256."""
    if not isinstance(record, dict):
        return record
    for key in ("before", "remote_before"):
        holder = record.get(key)
        if isinstance(holder, dict):
            snapshot = holder.get("snapshot")
            if isinstance(snapshot, dict):
                _scrub_files(snapshot.get("files"))
    for key in ("base", "source", "target", "remote_target"):
        holder = record.get(key)
        if isinstance(holder, dict):
            _scrub_files(holder.get("files"))
    return record


def _ensure_dir_mode(path: Path, mode: int, *, root: Path | None = None) -> None:
    missing = []
    cursor = path
    while not cursor.exists() and cursor != cursor.parent:
        missing.append(cursor)
        cursor = cursor.parent
    path.mkdir(parents=True, exist_ok=True, mode=mode)
    if os.name != "nt" and hasattr(os, "geteuid"):
        euid = os.geteuid()
        st = os.lstat(path)
        if (st.st_uid == euid or euid == 0) and (st.st_mode & 0o7777) != mode:
            os.chmod(path, mode)
    for created in reversed(missing):
        if os.name != "nt" and hasattr(os, "geteuid"):
            euid = os.geteuid()
            st = os.lstat(created)
            if (st.st_uid == euid or euid == 0) and (st.st_mode & 0o7777) != mode:
                os.chmod(created, mode)
        return_ownership(created, root=root)
    return_ownership(path, root=root)


def _ensure_private_dir(path: Path, *, root: Path | None = None) -> None:
    _ensure_dir_mode(path, 0o700, root=root)


def _ensure_shared_dir(path: Path, *, root: Path | None = None) -> None:
    _ensure_dir_mode(path, 0o2770, root=root)


class State:
    def __init__(self, data: Path, *, private: Path | None = None):
        self.root = data.parent
        self.directory = data / "config-sync"
        self.private_directory = (
            Path(private) if private is not None else data.parent / ".config-sync"
        )
        self._migrated = False

    def _migrate_file(self, src: Path, dst: Path, *, scrub_terminal: bool = False) -> bool:
        if dst.exists() or not src.is_file():
            return False
        if src.is_symlink():
            logger.warning("Skipping symlinked legacy qqsync file: %s", src.name)
            return False
        raw = src.read_bytes()
        if scrub_terminal:
            try:
                parsed = json.loads(raw.decode("utf-8"))
                if isinstance(parsed, dict) and parsed.get("phase") in _TERMINAL_PHASES:
                    scrub_record_secrets(parsed)
                    raw = (json.dumps(parsed, ensure_ascii=False) + "\n").encode("utf-8")
            except (OSError, ValueError) as exc:
                logger.warning("Legacy qqsync file parse failed (%s): %s", src.name, exc)
        _ensure_private_dir(dst.parent)
        durable_write(dst, raw, mode=0o600, owner=_sync_owner())
        return True

    def _migrate_legacy_qqsync(self) -> None:
        if self._migrated:
            return
        self._migrated = True
        legacy_dir = self.directory / "qqsync"
        if not legacy_dir.is_dir() or legacy_dir.is_symlink():
            return
        _ensure_private_dir(self.private_directory)
        failed = False
        for name, scrub in (("peers.json", False), ("client.json", True)):
            try:
                self._migrate_file(
                    legacy_dir / name, self.private_directory / name, scrub_terminal=scrub
                )
            except OSError as exc:
                failed = True
                logger.warning("Failed migrating legacy qqsync %s: %s", name, exc)
        legacy_ops = legacy_dir / "operations"
        if legacy_ops.is_dir() and not legacy_ops.is_symlink():
            for op_path in sorted(legacy_ops.glob("*.json")):
                try:
                    self._migrate_file(
                        op_path,
                        self.private_directory / "operations" / op_path.name,
                        scrub_terminal=True,
                    )
                except OSError as exc:
                    failed = True
                    logger.warning(
                        "Failed migrating legacy qqsync operation %s: %s", op_path.name, exc
                    )
        if not failed:
            try:
                shutil.rmtree(legacy_dir)
                if os.name != "nt" and self.directory.is_dir():
                    sync_directory(self.directory)
            except OSError as exc:
                logger.warning("Failed removing legacy qqsync directory: %s", exc)

    def _resolve(self, name: str) -> tuple[Path, bool]:
        if name.startswith(_QQSYNC_PREFIX):
            self._migrate_legacy_qqsync()
            rel = name.removeprefix(_QQSYNC_PREFIX)
            return self.private_directory / rel, True
        return self.directory / name, False

    def client_lock_path(self) -> Path:
        self._migrate_legacy_qqsync()
        _ensure_private_dir(self.private_directory)
        lock_path = self.private_directory / "qqsync-client.lock"
        if lock_path.exists():
            return_ownership(lock_path)
        return lock_path

    @contextmanager
    def client_lock(self, *, timeout: float = 1):
        """Process-exclusive and same-thread reentrant lock for qqsync client state."""
        path = self.client_lock_path()
        key = str(path.resolve())
        depths = getattr(_CLIENT_LOCK_STATE, "depths", None)
        if depths is None:
            depths = {}
            _CLIENT_LOCK_STATE.depths = depths
        current = depths.get(key, 0)
        if current > 0:
            depths[key] = current + 1
            try:
                yield
            finally:
                depths[key] -= 1
            return
        with FileLock(str(path), timeout=timeout):
            return_ownership(path)
            depths[key] = 1
            try:
                yield
            finally:
                depths[key] = 0

    def read(self, name, default=None):
        path, _ = self._resolve(name)
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default

    def write(self, name, value):
        path, is_private = self._resolve(name)
        base = self.private_directory if is_private else self.directory
        owner_root = None if is_private else self.root
        ensure_dir = _ensure_private_dir if is_private else _ensure_shared_dir
        file_mode = 0o600 if is_private else 0o660
        ensure_dir(base, root=owner_root)
        if path.parent != base:
            ensure_dir(path.parent, root=owner_root)
        owner = _sync_owner() if is_private else runtime_owner_for(self.root, path)
        durable_write(
            path,
            (json.dumps(value, ensure_ascii=False) + "\n").encode(),
            mode=file_mode,
            owner=owner,
        )

    def identity(self, *, create=False):
        value = self.read("identity.json")
        if value is None and create:
            value = {"id": uuid.uuid4().hex, "protocol": 1}
            self.write("identity.json", value)
        return value

    def operation(self, operation):
        value = self.read(f"operations/{identifier(operation)}.json")
        if value is None:
            raise ConfigError("not_found", "Synchronization operation not found")
        return value

    def save_operation(self, value):
        self.write(f"operations/{identifier(value['id'])}.json", value)

    def baseline(self, peer):
        reference = self.read(f"peers/{identifier(peer)}.json")
        if reference is None:
            return None
        return self.read(f"snapshots/{reference['hash']}.json")

    def acknowledge(self, peer, bundle, operation):
        content_hash = digest(bundle)
        self.write(f"snapshots/{content_hash}.json", bundle)
        self.write(
            f"peers/{identifier(peer)}.json",
            {
                "hash": content_hash,
                "operation": identifier(operation),
                "scope": 1,
            },
        )

    def clear_maintenance(self, token):
        marker = self.read("maintenance.json")
        if marker and marker["token"] == token:
            (self.directory / "maintenance.json").unlink()
            sync_directory(self.directory)
