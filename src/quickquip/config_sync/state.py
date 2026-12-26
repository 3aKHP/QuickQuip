"""Private durable identities, snapshots, receipts and operation journals."""

import base64
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import threading
import uuid

from filelock import FileLock

from quickquip.configuration.inventory import SECRET_FILES
from quickquip.llm.config_durability import durable_write, sync_directory
from quickquip.llm.config_errors import ConfigError
from quickquip.config_sync.bundle import digest

_QQSYNC_PREFIX = "qqsync/"
_TERMINAL_PHASES = frozenset({"confirmed", "recovered"})
_CLIENT_LOCK_STATE = threading.local()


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


def _ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name != "nt":
        path.chmod(0o700)


class State:
    def __init__(self, data: Path, *, private: Path | None = None):
        self.directory = data / "config-sync"
        self.private_directory = (
            Path(private) if private is not None else data.parent / ".config-sync"
        )
        self._migrated = False

    def _migrate_legacy_qqsync(self) -> None:
        if self._migrated:
            return
        self._migrated = True
        legacy_dir = self.directory / "qqsync"
        if not legacy_dir.is_dir():
            return
        legacy_peers = legacy_dir / "peers.json"
        target_peers = self.private_directory / "peers.json"
        if legacy_peers.is_file() and not target_peers.exists():
            _ensure_private_dir(self.private_directory)
            durable_write(target_peers, legacy_peers.read_bytes(), mode=0o600)
        has_active = False
        legacy_client = legacy_dir / "client.json"
        if legacy_client.is_file():
            try:
                client = json.loads(legacy_client.read_text(encoding="utf-8"))
                if isinstance(client, dict) and client.get("phase") not in _TERMINAL_PHASES:
                    has_active = True
            except (OSError, ValueError):
                has_active = True
        legacy_ops = legacy_dir / "operations"
        if not has_active and legacy_ops.is_dir():
            for op_path in legacy_ops.glob("*.json"):
                try:
                    op = json.loads(op_path.read_text(encoding="utf-8"))
                    if isinstance(op, dict) and op.get("phase") not in _TERMINAL_PHASES:
                        has_active = True
                        break
                except (OSError, ValueError):
                    has_active = True
                    break
        if not has_active:
            shutil.rmtree(legacy_dir, ignore_errors=True)
            if os.name != "nt" and self.directory.is_dir():
                sync_directory(self.directory)

    def _resolve(self, name: str) -> tuple[Path, bool]:
        if name.startswith(_QQSYNC_PREFIX):
            self._migrate_legacy_qqsync()
            rel = name.removeprefix(_QQSYNC_PREFIX)
            return self.private_directory / rel, True
        return self.directory / name, False

    def client_lock_path(self) -> Path:
        self._migrate_legacy_qqsync()
        _ensure_private_dir(self.private_directory)
        return self.private_directory / "qqsync-client.lock"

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
        _ensure_private_dir(base)
        if path.parent != base:
            _ensure_private_dir(path.parent)
        durable_write(
            path, (json.dumps(value, ensure_ascii=False) + "\n").encode(), mode=0o600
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
