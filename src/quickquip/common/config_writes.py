"""Cross-process exclusion for configuration edits during a recoverable operation.

Global lock hierarchy (must always be acquired in this order):
    1. ``configuration_write(data_dir)`` (``data/config-sync/write.lock``)
    2. Domain ``FileLock`` (e.g. ``<file>.json.lock``)
    3. SQLite ``BEGIN IMMEDIATE`` transaction

Never hold ``write.lock`` across ``await`` points or blocking polling loops.
"""

from contextlib import contextmanager
from contextvars import ContextVar
import json
import os
import stat
from functools import lru_cache
from pathlib import Path

from filelock import FileLock

from quickquip.common.paths import DATA_DIR

_OWNER = ContextVar("configuration_maintenance_owner", default=None)


@lru_cache(maxsize=64)
def write_lock(directory: Path):
    return FileLock(str(directory / "write.lock"), timeout=10, mode=0o660)


class ConfigurationBusy(ValueError):
    """A durable maintenance operation owns configuration writes."""


@contextmanager
def maintenance_owner(token: str):
    marker = _OWNER.set(token)
    try:
        yield
    finally:
        _OWNER.reset(marker)


def _read_marker_field(path: Path, field: str, busy_message: str) -> str | None:
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ConfigurationBusy(busy_message) from exc
    try:
        state = json.loads(raw)
        if not isinstance(state, dict):
            raise TypeError("marker payload must be a JSON object")
        value = state[field]
        if not isinstance(value, str):
            raise TypeError(f"marker field {field!r} must be a string")
        return value
    except (json.JSONDecodeError, KeyError, TypeError) as exc:
        raise ConfigurationBusy(busy_message) from exc


def check_writable(data_dir: Path = DATA_DIR) -> None:
    env_recovery_paths = [Path(data_dir) / "environment" / "active.json"]
    configured_env_state = os.environ.get("QUICKQUIP_ENV_STATE_DIR")
    if configured_env_state:
        env_recovery_paths.append(Path(configured_env_state).expanduser() / "active.json")
    if (
        _OWNER.get() != "environment"
        and any(candidate.exists() for candidate in env_recovery_paths)
    ):
        raise ConfigurationBusy(
            "Interrupted environment write; open environment management to recover"
        )
    recovery = Path(data_dir) / "qqconf" / "active.json"
    if recovery.exists():
        workspace = _read_marker_field(
            recovery,
            "workspace",
            "Interrupted local configuration write; run qqconf pack",
        )
        if workspace is not None and _OWNER.get() != "qqconf:" + workspace:
            raise ConfigurationBusy("Interrupted local configuration write; run qqconf pack")
    marker = Path(data_dir) / "config-sync" / "maintenance.json"
    if marker.exists():
        token = _read_marker_field(
            marker,
            "token",
            "Configuration maintenance is active; inspect config sync status",
        )
        if token is not None and token != _OWNER.get():
            raise ConfigurationBusy(
                "Configuration maintenance is active; inspect config sync status"
            )


def ensure_shared_dir(directory: Path, mode: int = 0o2770) -> None:
    """Create a group-writable coordination directory and chmod only when owner."""
    directory.mkdir(parents=True, exist_ok=True, mode=mode)
    if os.name == "nt" or not hasattr(os, "geteuid"):
        return
    try:
        st = os.lstat(directory)
    except OSError:
        return
    euid = os.geteuid()
    if (st.st_uid == euid or euid == 0) and (st.st_mode & 0o7777) != mode:
        os.chmod(directory, mode)


def ensure_shared_file_mode(path: Path, mode: int = 0o660, *, create: bool = False) -> None:
    """Ensure a shared non-secret coordination file is group-writable when owner."""
    if os.name == "nt" or not hasattr(os, "geteuid"):
        return
    euid = os.geteuid()
    if not path.exists():
        if not create:
            return
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(path, flags, mode)
        except OSError:
            return
        try:
            st = os.fstat(fd)
            if (st.st_uid == euid or euid == 0) and (st.st_mode & 0o7777) != mode:
                os.fchmod(fd, mode)
        finally:
            os.close(fd)
        return
    try:
        st = os.lstat(path)
    except OSError:
        return
    if not stat.S_ISREG(st.st_mode):
        return
    if (st.st_uid == euid or euid == 0) and (st.st_mode & 0o7777) != mode:
        os.chmod(path, mode)


@contextmanager
def configuration_write(data_dir: Path = DATA_DIR):
    directory = Path(data_dir) / "config-sync"
    existed = directory.exists()
    ensure_shared_dir(directory, 0o2770)
    ensure_shared_file_mode(directory / "write.lock", 0o660, create=True)
    if not existed and os.name != "nt":
        descriptor = os.open(directory.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    with write_lock(directory.resolve()):
        check_writable(Path(data_dir))
        yield
