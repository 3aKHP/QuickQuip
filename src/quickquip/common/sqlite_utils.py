"""Shared SQLite WAL initialization, connection configuration, and retry helpers."""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from collections.abc import Callable

logger = logging.getLogger(__name__)

_RETRYABLE_LOCK_CODES = frozenset({sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED})
_VALID_SYNCHRONOUS = frozenset({"OFF", "NORMAL", "FULL", "EXTRA"})


def _validate_synchronous(synchronous: str) -> str:
    value = synchronous.upper()
    if value not in _VALID_SYNCHRONOUS:
        raise ValueError(f"Unsupported SQLite synchronous mode: {synchronous!r}")
    return value


def configure_connection(
    conn: sqlite3.Connection,
    *,
    busy_timeout_ms: int = 10_000,
    synchronous: str = "NORMAL",
) -> None:
    """Apply per-connection SQLite PRAGMAs without switching journal_mode."""
    sync_mode = _validate_synchronous(synchronous)
    conn.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)}")
    conn.execute(f"PRAGMA synchronous={sync_mode}")


def enable_wal(
    conn: sqlite3.Connection,
    *,
    busy_timeout_ms: int = 10_000,
    retry_attempts: int = 100,
    retry_delay: float = 0.1,
    synchronous: str = "NORMAL",
) -> None:
    """Enable WAL mode with bounded retry on BUSY/LOCKED (including extended codes)."""
    sync_mode = _validate_synchronous(synchronous)
    attempts = max(1, int(retry_attempts))
    conn.execute("PRAGMA busy_timeout=0")
    for attempt in range(attempts):
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            break
        except sqlite3.OperationalError as error:
            error_code = getattr(error, "sqlite_errorcode", None)
            if (
                error_code is None
                or (error_code & 0xFF) not in _RETRYABLE_LOCK_CODES
                or attempt == attempts - 1
            ):
                raise
            time.sleep(retry_delay)
    conn.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)}")
    conn.execute(f"PRAGMA synchronous={sync_mode}")


class SqliteInitRetry:
    """Thread-safe cooldown guard for retrying transient SQLite init failures."""

    def __init__(self, cooldown_seconds: float = 60.0) -> None:
        self._cooldown_seconds = float(cooldown_seconds)
        self._lock = threading.Lock()
        self._unavailable = False
        self._retry_after: float = 0.0

    @property
    def unavailable(self) -> bool:
        return self._unavailable

    def mark_unavailable(self) -> None:
        with self._lock:
            self._unavailable = True
            self._retry_after = time.monotonic() + self._cooldown_seconds

    def mark_available(self) -> None:
        with self._lock:
            self._unavailable = False
            self._retry_after = 0.0

    def maybe_retry(
        self,
        init_fn: Callable[[], None],
        *,
        label: str = "SQLite",
    ) -> bool:
        """Return True if available (now or after retry), False if still unavailable."""
        if not self._unavailable:
            return True
        with self._lock:
            if not self._unavailable:
                return True
            now = time.monotonic()
            if now < self._retry_after:
                return False
            self._retry_after = now + self._cooldown_seconds
            try:
                init_fn()
            except sqlite3.Error as exc:
                logger.warning("%s 数据库初始化重试失败：%s", label, exc)
                return False
            self._unavailable = False
            self._retry_after = 0.0
            logger.info("%s 数据库已恢复可用", label)
            return True
