from __future__ import annotations

import contextlib
import hashlib
import hmac
import logging
from datetime import datetime, timezone
from pathlib import Path
import secrets
import sqlite3
import threading
import time

from filelock import FileLock

from quickquip.common.fs_durability import durable_write
from quickquip.common.sqlite_utils import (
    SqliteInitRetry,
    configure_connection,
    enable_wal,
)

logger = logging.getLogger(__name__)

_BUSY_TIMEOUT_MS = 10_000
_PURGE_INTERVAL_SECONDS = 300.0
_HMAC_KEY_FILENAME = "session_hmac.key"
_HMAC_KEY_LOCK = threading.Lock()


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _hash_session_id(session_id: str, secret: bytes) -> str:
    """落库主键只存会话 id 的 HMAC-SHA256；明文 id 仅存在于 cookie 与内存中。"""
    return hmac.new(secret, session_id.encode("utf-8"), hashlib.sha256).hexdigest()


def load_or_create_session_secret(
    state_dir: Path,
    *,
    explicit_secret: str | bytes | None = None,
) -> bytes:
    """Resolve HMAC key: explicit override, env secret, or state_dir/session_hmac.key."""
    if explicit_secret is not None:
        secret = (
            explicit_secret.encode("utf-8")
            if isinstance(explicit_secret, str)
            else bytes(explicit_secret)
        )
        if secret:
            return secret

    from quickquip.app.web.settings import get_web_admin_session_secret_env

    env_secret = get_web_admin_session_secret_env()
    if env_secret:
        encoded = env_secret.encode("utf-8")
        if len(encoded) < 16 or env_secret.lower() in {"true", "false", "0", "1", "yes", "no"}:
            logger.warning(
                "WEB_ADMIN_SESSION_SECRET looks weak or boolean-like (length=%d); "
                "use a high-entropy secret of at least 16 bytes",
                len(encoded),
            )
        return encoded

    key_path = state_dir / _HMAC_KEY_FILENAME
    lock_path = state_dir / f".{_HMAC_KEY_FILENAME}.lock"
    with _HMAC_KEY_LOCK:
        state_dir.mkdir(parents=True, exist_ok=True)
        with FileLock(str(lock_path)):
            if key_path.exists():
                existing = key_path.read_bytes()
                if existing:
                    return existing
            generated = secrets.token_bytes(32)
            durable_write(key_path, generated, mode=0o600)
            return generated


class WebAdminSessionStore:
    def __init__(self, path: str | Path, *, secret: str | bytes | None = None):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._explicit_secret = secret
        self._secret = load_or_create_session_secret(
            self.path.parent, explicit_secret=secret
        )
        self._init_retry = SqliteInitRetry(cooldown_seconds=60.0)
        self._purge_lock = threading.Lock()
        self._last_purge_monotonic = 0.0
        try:
            self._ensure_schema()
        except sqlite3.Error as exc:
            logger.error("WebAdminSessionStore 数据库初始化失败 (%s)：%s", self.path, exc)
            self._init_retry.mark_unavailable()

    def _hash_session_id(self, session_id: str) -> str:
        return _hash_session_id(session_id, self._secret)

    @property
    def _unavailable(self) -> bool:
        return self._init_retry.unavailable

    @_unavailable.setter
    def _unavailable(self, value: bool) -> None:
        if value:
            self._init_retry.mark_unavailable()
        else:
            self._init_retry.mark_available()

    def _require_available(self) -> None:
        if not self._init_retry.maybe_retry(
            self._ensure_schema, label="WebAdminSessionStore"
        ):
            raise RuntimeError("Web管理会话 数据库不可用")

    def _raw_connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path, timeout=_BUSY_TIMEOUT_MS / 1000)
        conn.row_factory = sqlite3.Row
        return conn

    def _connect(self) -> sqlite3.Connection:
        conn = self._raw_connect()
        try:
            configure_connection(conn, busy_timeout_ms=_BUSY_TIMEOUT_MS)
        except Exception:
            conn.close()
            raise
        return conn

    def _ensure_schema(self) -> None:
        with contextlib.closing(self._raw_connect()) as conn:
            enable_wal(conn, busy_timeout_ms=_BUSY_TIMEOUT_MS)
            with conn:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS admin_sessions (
                        session_id TEXT PRIMARY KEY,
                        created_at TEXT NOT NULL,
                        expires_at TEXT NOT NULL,
                        last_seen_at TEXT NOT NULL,
                        client_ip TEXT,
                        user_agent TEXT,
                        password_fingerprint TEXT NOT NULL DEFAULT ''
                    );

                    CREATE INDEX IF NOT EXISTS idx_admin_sessions_expires_at
                    ON admin_sessions(expires_at);
                    """
                )
                conn.execute("BEGIN IMMEDIATE")
                columns = {
                    row["name"]
                    for row in conn.execute("PRAGMA table_info(admin_sessions)").fetchall()
                }
                if "password_fingerprint" not in columns:
                    conn.execute(
                        "ALTER TABLE admin_sessions "
                        "ADD COLUMN password_fingerprint TEXT NOT NULL DEFAULT ''"
                    )

    def maybe_purge_expired(self, *, interval_seconds: float = _PURGE_INTERVAL_SECONDS) -> int:
        """Throttled periodic purge so normal GET requests do not take write locks."""
        now = time.monotonic()
        with self._purge_lock:
            if self._last_purge_monotonic and (now - self._last_purge_monotonic) < interval_seconds:
                return 0
            self._last_purge_monotonic = now
        try:
            return self.purge_expired_sessions()
        except Exception:
            logger.debug("WebAdminSessionStore periodic purge failed", exc_info=True)
            return 0

    def purge_expired_sessions(self, *, now: str | None = None) -> int:
        self._require_available()
        threshold = now or _utc_now()
        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.execute(
                "DELETE FROM admin_sessions WHERE expires_at <= ?",
                (threshold,),
            )
            conn.commit()
            return int(cursor.rowcount)

    def create_session(
        self,
        *,
        expires_at: str,
        client_ip: str = "",
        user_agent: str = "",
        password_fingerprint: str = "",
    ) -> dict[str, str]:
        self._require_available()
        self.purge_expired_sessions()
        with self._purge_lock:
            self._last_purge_monotonic = time.monotonic()
        session_id = secrets.token_urlsafe(32)
        now = _utc_now()
        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT INTO admin_sessions (
                    session_id,
                    created_at,
                    expires_at,
                    last_seen_at,
                    client_ip,
                    user_agent,
                    password_fingerprint
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    self._hash_session_id(session_id),
                    now,
                    expires_at,
                    now,
                    client_ip or None,
                    user_agent or None,
                    password_fingerprint,
                ),
            )
            conn.commit()
        return {
            "session_id": session_id,
            "created_at": now,
            "expires_at": expires_at,
            "last_seen_at": now,
            "password_fingerprint": password_fingerprint,
        }

    def get_session_readonly(self, session_id: str) -> dict[str, str] | None:
        """只读查询会话记录，不触发过期清扫、续期或任何写事务。"""
        self._require_available()
        with contextlib.closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT
                    session_id,
                    created_at,
                    expires_at,
                    last_seen_at,
                    client_ip,
                    user_agent,
                    password_fingerprint
                FROM admin_sessions
                WHERE session_id = ?
                """,
                (self._hash_session_id(session_id),),
            ).fetchone()
        if row is None:
            return None
        return {key: row[key] for key in row.keys()}

    def get_session(self, session_id: str) -> dict[str, str] | None:
        self._require_available()
        self.purge_expired_sessions()
        return self.get_session_readonly(session_id)

    def touch_session(
        self,
        session_id: str,
        *,
        expires_at: str,
        min_interval_seconds: float = 0.0,
        last_seen_at: str | None = None,
    ) -> bool:
        self._require_available()
        now_dt = datetime.now(timezone.utc)
        if min_interval_seconds > 0 and last_seen_at:
            try:
                seen_dt = datetime.fromisoformat(last_seen_at)
                if seen_dt.tzinfo is None:
                    seen_dt = seen_dt.replace(tzinfo=timezone.utc)
                if (now_dt - seen_dt).total_seconds() < min_interval_seconds:
                    return True
            except ValueError:
                pass
        now = now_dt.isoformat()
        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.execute(
                """
                UPDATE admin_sessions
                SET expires_at = ?, last_seen_at = ?
                WHERE session_id = ?
                """,
                (expires_at, now, self._hash_session_id(session_id)),
            )
            conn.commit()
            return int(cursor.rowcount) > 0

    def delete_session(self, session_id: str) -> bool:
        self._require_available()
        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.execute(
                "DELETE FROM admin_sessions WHERE session_id = ?",
                (self._hash_session_id(session_id),),
            )
            conn.commit()
            return int(cursor.rowcount) > 0
