from __future__ import annotations

import contextlib
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import logging
import math
import os
from pathlib import Path
import secrets
import sqlite3
import stat
import threading
import time
from typing import Any

from filelock import FileLock

from quickquip.app.web.auth_credentials import AuthCredentials, DEFAULT_PRINCIPAL_ID
from quickquip.app.web.totp import (
    DEFAULT_TOTP_WINDOW,
    normalize_totp_code,
    time_step_for_timestamp,
    verify_totp_code,
)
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

# Global TOTP brute-force limits persisted in auth_step_up_state
_TOTP_SHORT_WINDOW_SECONDS = 60.0
_TOTP_SHORT_MAX_FAILS = 5
_TOTP_LONG_WINDOW_SECONDS = 600.0
_TOTP_LONG_MAX_FAILS = 10
_TOTP_LOCK_SECONDS = 300.0
_TOTP_MAX_STORED_FAILS = 32


class SessionStoreBusyError(RuntimeError):
    """Raised when SQLite cannot acquire a write lock within busy timeout."""


class SessionStoreUnavailableError(RuntimeError):
    """Raised when the session database failed initialization and is in retry cooldown."""


@dataclass(frozen=True, slots=True)
class TotpTransactionResult:
    ok: bool
    error_code: str | None = None
    reason: str | None = None
    retry_after: int = 0
    session: dict[str, Any] | None = None
    matched_step: int | None = None
    clock_skew_warning: bool = False


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_iso_utc(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _hash_session_id(session_id: str, secret: bytes) -> str:
    """落库主键只存会话 id 的 HMAC-SHA256；明文 id 仅存在于 cookie 与内存中。"""
    return hmac.new(secret, session_id.encode("utf-8"), hashlib.sha256).hexdigest()


def _session_ref_from_hash(hashed_session_id: str) -> str:
    """Derive an opaque, non-secret session identifier from the already-hashed DB key."""
    return hashlib.sha256(
        f"qq-session-ref-v1:{hashed_session_id}".encode("ascii")
    ).hexdigest()[:24]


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


_SNAPSHOT_MAX_ATTEMPTS = 4


def _stat_file_signature(path: Path, *, label: str) -> tuple[int, int, int, int] | None:
    """Return (dev, ino, size, mtime_ns) via lstat, rejecting symlinks; None if missing."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise sqlite3.OperationalError(f"Cannot inspect {label}: {exc}") from exc
    if stat.S_ISLNK(st.st_mode):
        raise sqlite3.OperationalError(f"Refusing to read symlink for {label}")
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)


def peek_step_up_state_readonly(
    db_path: Path, principal_id: str = DEFAULT_PRINCIPAL_ID
) -> dict[str, Any] | None:
    """Zero-side-effect read of auth_step_up_state without creating DB or sidecar files.

    Guarantees no WAL/SHM sidecars are created in the target directory even when the
    database is in WAL mode and the directory is writable:
    - If a non-empty `-wal` exists, copies `-wal` and the DB into a private temporary
      directory and verifies that neither file's (dev, ino, size, mtime_ns) changed
      during capture before reading.
    - Otherwise opens with `mode=ro&immutable=1` and verifies the DB and `-wal` files
      remained unchanged across the read so concurrent checkpoints cannot be missed.

    Returns None only if the DB file, table, or principal row does not exist in a
    verified consistent snapshot. Raises sqlite3.Error on corruption, symlinks,
    permission failure, unstable concurrent writes, or I/O errors so callers fail closed.
    """
    import shutil
    import tempfile

    path = Path(db_path)
    if _stat_file_signature(path, label="session database") is None:
        return None
    try:
        resolved = path.resolve()
    except OSError as exc:
        raise sqlite3.OperationalError(f"Cannot resolve session database path: {exc}") from exc
    wal_path = Path(f"{resolved}-wal")

    query = """
        SELECT
            principal_id,
            initialized_ever,
            known_generation,
            last_known_enabled,
            last_used_step,
            last_used_generation,
            failed_attempts_json,
            locked_until
        FROM auth_step_up_state
        WHERE principal_id = ?
    """

    for attempt in range(_SNAPSHOT_MAX_ATTEMPTS):
        db_sig_before = _stat_file_signature(resolved, label="session database")
        if db_sig_before is None:
            return None
        wal_sig_before = _stat_file_signature(wal_path, label="WAL sidecar")
        use_snapshot = wal_sig_before is not None and wal_sig_before[2] > 0

        if use_snapshot:
            try:
                with tempfile.TemporaryDirectory(prefix="qq-stepup-ro-") as tmp_dir:
                    tmp_db = Path(tmp_dir) / resolved.name
                    tmp_wal = Path(f"{tmp_db}-wal")
                    try:
                        # Copy main DB before -wal (older DB + newer WAL matches SQLite recovery),
                        # then verify neither file changed across both copies.
                        shutil.copyfile(resolved, tmp_db)
                        if os.name == "posix":
                            os.chmod(tmp_db, 0o600)
                        shutil.copyfile(wal_path, tmp_wal)
                        if os.name == "posix":
                            os.chmod(tmp_wal, 0o600)
                    except FileNotFoundError:
                        # Checkpoint removed -wal mid-copy; retry full capture cleanly.
                        if attempt + 1 < _SNAPSHOT_MAX_ATTEMPTS:
                            time.sleep(0.005 * (attempt + 1))
                        continue
                    db_sig_after = _stat_file_signature(resolved, label="session database")
                    wal_sig_after = _stat_file_signature(wal_path, label="WAL sidecar")
                    if db_sig_after != db_sig_before or wal_sig_after != wal_sig_before:
                        if attempt + 1 < _SNAPSHOT_MAX_ATTEMPTS:
                            time.sleep(0.005 * (attempt + 1))
                        continue
                    try:
                        conn = sqlite3.connect(str(tmp_db), timeout=2.0)
                        conn.row_factory = sqlite3.Row
                        with contextlib.closing(conn):
                            row = conn.execute(query, (principal_id,)).fetchone()
                            if row is None:
                                return None
                            return {key: row[key] for key in row.keys()}
                    except sqlite3.OperationalError as exc:
                        if "no such table" in str(exc).lower():
                            return None
                        raise
            except OSError as exc:
                raise sqlite3.OperationalError(f"Read-only snapshot copy failed: {exc}") from exc
        else:
            missing_table = False
            result_row: dict[str, Any] | None = None
            try:
                uri = f"{resolved.as_uri()}?mode=ro&immutable=1"
                conn = sqlite3.connect(uri, uri=True, timeout=2.0)
                conn.row_factory = sqlite3.Row
                with contextlib.closing(conn):
                    row = conn.execute(query, (principal_id,)).fetchone()
                    if row is not None:
                        result_row = {key: row[key] for key in row.keys()}
            except sqlite3.OperationalError as exc:
                if "no such table" in str(exc).lower():
                    missing_table = True
                else:
                    raise
            db_sig_after = _stat_file_signature(resolved, label="session database")
            wal_sig_after = _stat_file_signature(wal_path, label="WAL sidecar")
            if db_sig_after == db_sig_before and wal_sig_after == wal_sig_before:
                return None if missing_table else result_row
            if attempt + 1 < _SNAPSHOT_MAX_ATTEMPTS:
                time.sleep(0.005 * (attempt + 1))

    raise sqlite3.OperationalError(
        "Session database changed concurrently; could not capture consistent read-only snapshot"
    )


def _parse_failed_attempts(raw_json: str, now_unix: float) -> list[float]:
    try:
        parsed = json.loads(raw_json or "[]")
    except (TypeError, json.JSONDecodeError):
        return []
    if not isinstance(parsed, list):
        return []
    cutoff = now_unix - _TOTP_LONG_WINDOW_SECONDS
    result: list[float] = []
    for item in parsed:
        if isinstance(item, (int, float)) and not isinstance(item, bool):
            ts = float(item)
            if cutoff <= ts <= now_unix + 60.0:
                result.append(ts)
    return result[-_TOTP_MAX_STORED_FAILS:]


def _record_global_totp_failure(
    conn: sqlite3.Connection,
    *,
    principal_id: str,
    existing_json: str,
    now_unix: float,
) -> tuple[bool, int]:
    """Append one failure timestamp and enforce 5/60s or 10/600s lockout."""
    attempts = _parse_failed_attempts(existing_json, now_unix)
    attempts.append(now_unix)
    attempts = attempts[-_TOTP_MAX_STORED_FAILS:]

    short_cutoff = now_unix - _TOTP_SHORT_WINDOW_SECONDS
    recent_short = sum(1 for ts in attempts if ts >= short_cutoff)
    recent_long = len(attempts)

    if recent_short >= _TOTP_SHORT_MAX_FAILS or recent_long >= _TOTP_LONG_MAX_FAILS:
        locked_until = now_unix + _TOTP_LOCK_SECONDS
        conn.execute(
            """
            UPDATE auth_step_up_state
            SET failed_attempts_json = '[]', locked_until = ?
            WHERE principal_id = ?
            """,
            (locked_until, principal_id),
        )
        return True, int(_TOTP_LOCK_SECONDS)

    conn.execute(
        """
        UPDATE auth_step_up_state
        SET failed_attempts_json = ?
        WHERE principal_id = ?
        """,
        (json.dumps(attempts), principal_id),
    )
    return False, 0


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
            raise SessionStoreUnavailableError("Web管理会话 数据库不可用")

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
                        password_fingerprint TEXT NOT NULL DEFAULT '',
                        sudo_until TEXT,
                        sudo_method TEXT NOT NULL DEFAULT '',
                        sudo_generation INTEGER NOT NULL DEFAULT 0
                    );

                    CREATE INDEX IF NOT EXISTS idx_admin_sessions_expires_at
                    ON admin_sessions(expires_at);

                    CREATE TABLE IF NOT EXISTS auth_step_up_state (
                        principal_id TEXT PRIMARY KEY,
                        initialized_ever INTEGER NOT NULL DEFAULT 0,
                        known_generation INTEGER NOT NULL DEFAULT 0,
                        last_known_enabled INTEGER NOT NULL DEFAULT 0,
                        last_used_step INTEGER NOT NULL DEFAULT -1,
                        last_used_generation INTEGER NOT NULL DEFAULT 0,
                        failed_attempts_json TEXT NOT NULL DEFAULT '[]',
                        locked_until REAL NOT NULL DEFAULT 0
                    );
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
                if "sudo_until" not in columns:
                    conn.execute(
                        "ALTER TABLE admin_sessions ADD COLUMN sudo_until TEXT"
                    )
                if "sudo_method" not in columns:
                    conn.execute(
                        "ALTER TABLE admin_sessions "
                        "ADD COLUMN sudo_method TEXT NOT NULL DEFAULT ''"
                    )
                if "sudo_generation" not in columns:
                    conn.execute(
                        "ALTER TABLE admin_sessions "
                        "ADD COLUMN sudo_generation INTEGER NOT NULL DEFAULT 0"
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
        sudo_until: str | None = None,
        sudo_method: str = "",
        sudo_generation: int = 0,
    ) -> dict[str, Any]:
        self._require_available()
        self.purge_expired_sessions()
        with self._purge_lock:
            self._last_purge_monotonic = time.monotonic()
        session_id = secrets.token_urlsafe(32)
        hashed_sid = self._hash_session_id(session_id)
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
                    password_fingerprint,
                    sudo_until,
                    sudo_method,
                    sudo_generation
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    hashed_sid,
                    now,
                    expires_at,
                    now,
                    client_ip or None,
                    user_agent or None,
                    password_fingerprint,
                    sudo_until,
                    sudo_method,
                    int(sudo_generation),
                ),
            )
            conn.commit()
        return {
            "session_id": session_id,
            "session_ref": _session_ref_from_hash(hashed_sid),
            "created_at": now,
            "expires_at": expires_at,
            "last_seen_at": now,
            "password_fingerprint": password_fingerprint,
            "sudo_until": sudo_until,
            "sudo_method": sudo_method,
            "sudo_generation": int(sudo_generation),
        }

    def get_session_readonly(self, session_id: str) -> dict[str, Any] | None:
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
                    password_fingerprint,
                    sudo_until,
                    sudo_method,
                    sudo_generation
                FROM admin_sessions
                WHERE session_id = ?
                """,
                (self._hash_session_id(session_id),),
            ).fetchone()
        if row is None:
            return None
        result = {key: row[key] for key in row.keys()}
        result["session_ref"] = _session_ref_from_hash(str(row["session_id"]))
        return result

    def get_session(self, session_id: str) -> dict[str, Any] | None:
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
        """Sliding session expiry update; never mutates sudo_* columns."""
        self._require_available()
        now_dt = datetime.now(timezone.utc)
        if min_interval_seconds > 0 and last_seen_at:
            try:
                seen_dt = _parse_iso_utc(last_seen_at)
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

    def revoke_session_sudo(self, session_id: str) -> bool:
        self._require_available()
        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.execute(
                """
                UPDATE admin_sessions
                SET sudo_until = NULL, sudo_method = '', sudo_generation = 0
                WHERE session_id = ?
                """,
                (self._hash_session_id(session_id),),
            )
            conn.commit()
            return int(cursor.rowcount) > 0

    def get_step_up_state_readonly(
        self, principal_id: str = DEFAULT_PRINCIPAL_ID
    ) -> dict[str, Any] | None:
        self._require_available()
        with contextlib.closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT
                    principal_id,
                    initialized_ever,
                    known_generation,
                    last_known_enabled,
                    last_used_step,
                    last_used_generation,
                    failed_attempts_json,
                    locked_until
                FROM auth_step_up_state
                WHERE principal_id = ?
                """,
                (principal_id,),
            ).fetchone()
        if row is None:
            return None
        return {key: row[key] for key in row.keys()}

    def sync_step_up_generation(
        self,
        *,
        principal_id: str = DEFAULT_PRINCIPAL_ID,
        generation: int,
        enabled: bool,
        clear_all_sudo: bool = True,
    ) -> None:
        """Advance persistent generation state atomically (called under FileLock)."""
        self._require_available()
        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT INTO auth_step_up_state (
                    principal_id,
                    initialized_ever,
                    known_generation,
                    last_known_enabled,
                    last_used_step,
                    last_used_generation,
                    failed_attempts_json,
                    locked_until
                )
                VALUES (?, 1, ?, ?, -1, ?, '[]', 0)
                ON CONFLICT(principal_id) DO UPDATE SET
                    initialized_ever = 1,
                    known_generation = MAX(known_generation, excluded.known_generation),
                    last_known_enabled = excluded.last_known_enabled,
                    last_used_step = -1,
                    last_used_generation = MAX(last_used_generation, excluded.last_used_generation),
                    failed_attempts_json = '[]',
                    locked_until = 0
                """,
                (principal_id, int(generation), 1 if enabled else 0, int(generation)),
            )
            if clear_all_sudo:
                conn.execute(
                    """
                    UPDATE admin_sessions
                    SET sudo_until = NULL, sudo_method = '', sudo_generation = 0
                    """
                )
            conn.commit()

    def _ensure_step_up_row_in_tx(
        self, conn: sqlite3.Connection, principal_id: str
    ) -> sqlite3.Row:
        conn.execute(
            """
            INSERT OR IGNORE INTO auth_step_up_state (
                principal_id,
                initialized_ever,
                known_generation,
                last_known_enabled,
                last_used_step,
                last_used_generation,
                failed_attempts_json,
                locked_until
            )
            VALUES (?, 0, 0, 0, -1, 0, '[]', 0)
            """,
            (principal_id,),
        )
        row = conn.execute(
            """
            SELECT
                principal_id,
                initialized_ever,
                known_generation,
                last_known_enabled,
                last_used_step,
                last_used_generation,
                failed_attempts_json,
                locked_until
            FROM auth_step_up_state
            WHERE principal_id = ?
            """,
            (principal_id,),
        ).fetchone()
        assert row is not None
        return row

    def _verify_and_consume_totp_in_tx(
        self,
        conn: sqlite3.Connection,
        *,
        principal_id: str,
        credentials: AuthCredentials,
        raw_code: str,
        now_unix: float,
        window: int = DEFAULT_TOTP_WINDOW,
    ) -> tuple[bool, TotpTransactionResult]:
        """Verify TOTP, enforce monotonic generation + lockout + replay, update state in tx.

        On failure, caller commits failure counter updates and returns the result.
        On success, caller continues within the same open transaction to persist session/sudo.
        """
        row = self._ensure_step_up_row_in_tx(conn, principal_id)
        known_generation = int(row["known_generation"])
        last_used_step = int(row["last_used_step"])
        last_used_generation = int(row["last_used_generation"])
        failed_json = str(row["failed_attempts_json"] or "[]")
        locked_until = float(row["locked_until"] or 0.0)

        current_gen = credentials.generation
        if known_generation > 0 and current_gen < known_generation:
            return False, TotpTransactionResult(
                ok=False,
                error_code="step_up_unavailable",
                reason="credentials_generation_rollback",
            )

        if current_gen > known_generation:
            conn.execute(
                """
                UPDATE auth_step_up_state
                SET initialized_ever = 1,
                    known_generation = ?,
                    last_known_enabled = 1,
                    last_used_step = -1,
                    last_used_generation = ?,
                    failed_attempts_json = '[]',
                    locked_until = 0
                WHERE principal_id = ?
                """,
                (current_gen, current_gen, principal_id),
            )
            last_used_step = -1
            last_used_generation = current_gen
            failed_json = "[]"
            locked_until = 0.0

        if locked_until > now_unix:
            retry_after = max(1, int(math.ceil(locked_until - now_unix)))
            return False, TotpTransactionResult(
                ok=False,
                error_code="totp_rate_limited",
                reason="global_already_locked",
                retry_after=retry_after,
            )

        totp = credentials.totp
        current_step = time_step_for_timestamp(now_unix, period=totp.period)
        clock_skew_warning = (
            last_used_generation == current_gen
            and last_used_step >= 0
            and current_step < last_used_step - 1
        )
        if clock_skew_warning:
            logger.warning(
                "System clock rollback detected for TOTP "
                "(current_step=%d < last_used_step=%d); refusing to lower replay watermark. "
                "Verify host clock or run 'qqtotp rotate'.",
                current_step,
                last_used_step,
            )

        normalized = normalize_totp_code(raw_code, digits=totp.digits)
        if normalized is None:
            locked, retry_after = _record_global_totp_failure(
                conn,
                principal_id=principal_id,
                existing_json=failed_json,
                now_unix=now_unix,
            )
            return False, TotpTransactionResult(
                ok=False,
                error_code="totp_rate_limited" if locked else "invalid_totp",
                reason="global_locked" if locked else "invalid_format",
                retry_after=retry_after,
                clock_skew_warning=clock_skew_warning,
            )

        matched_step = verify_totp_code(
            totp.secret_b32,
            normalized,
            timestamp=now_unix,
            period=totp.period,
            digits=totp.digits,
            algorithm=totp.algorithm,
            window=window,
        )
        if matched_step is None:
            locked, retry_after = _record_global_totp_failure(
                conn,
                principal_id=principal_id,
                existing_json=failed_json,
                now_unix=now_unix,
            )
            return False, TotpTransactionResult(
                ok=False,
                error_code="totp_rate_limited" if locked else "invalid_totp",
                reason="global_locked" if locked else "mismatch",
                retry_after=retry_after,
                clock_skew_warning=clock_skew_warning,
            )

        if last_used_generation == current_gen and matched_step <= last_used_step:
            locked, retry_after = _record_global_totp_failure(
                conn,
                principal_id=principal_id,
                existing_json=failed_json,
                now_unix=now_unix,
            )
            return False, TotpTransactionResult(
                ok=False,
                error_code="totp_rate_limited" if locked else "invalid_totp",
                reason="global_locked" if locked else "replay_rejected",
                retry_after=retry_after,
                clock_skew_warning=clock_skew_warning,
            )

        conn.execute(
            """
            UPDATE auth_step_up_state
            SET initialized_ever = 1,
                known_generation = ?,
                last_known_enabled = 1,
                last_used_step = ?,
                last_used_generation = ?,
                failed_attempts_json = '[]',
                locked_until = 0
            WHERE principal_id = ?
            """,
            (current_gen, matched_step, current_gen, principal_id),
        )
        return True, TotpTransactionResult(
            ok=True,
            matched_step=matched_step,
            clock_skew_warning=clock_skew_warning,
        )

    def create_session_with_totp(
        self,
        *,
        principal_id: str = DEFAULT_PRINCIPAL_ID,
        credentials: AuthCredentials,
        raw_code: str,
        session_ttl: timedelta,
        session_max_age: timedelta,
        sudo_ttl: timedelta,
        client_ip: str = "",
        user_agent: str = "",
        password_fingerprint: str = "",
        existing_session_id: str = "",
        now_dt: datetime | None = None,
    ) -> TotpTransactionResult:
        """Atomically verify TOTP, advance replay state, and create an elevated session."""
        self._require_available()
        try:
            with contextlib.closing(self._connect()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                effective_now = now_dt or datetime.now(timezone.utc)
                now_unix = effective_now.timestamp()
                verified, tx_result = self._verify_and_consume_totp_in_tx(
                    conn,
                    principal_id=principal_id,
                    credentials=credentials,
                    raw_code=raw_code,
                    now_unix=now_unix,
                )
                if not verified:
                    if tx_result.error_code == "step_up_unavailable":
                        conn.rollback()
                    else:
                        conn.commit()
                    return tx_result

                now_iso = effective_now.isoformat()
                conn.execute(
                    "DELETE FROM admin_sessions WHERE expires_at <= ?",
                    (now_iso,),
                )
                if existing_session_id:
                    conn.execute(
                        "DELETE FROM admin_sessions WHERE session_id = ?",
                        (self._hash_session_id(existing_session_id),),
                    )

                absolute_deadline = effective_now + session_max_age
                expires_at = min(effective_now + session_ttl, absolute_deadline)
                sudo_until = min(effective_now + sudo_ttl, absolute_deadline)
                session_id = secrets.token_urlsafe(32)
                hashed_sid = self._hash_session_id(session_id)
                expires_iso = expires_at.isoformat()
                sudo_until_iso = sudo_until.isoformat()

                conn.execute(
                    """
                    INSERT INTO admin_sessions (
                        session_id,
                        created_at,
                        expires_at,
                        last_seen_at,
                        client_ip,
                        user_agent,
                        password_fingerprint,
                        sudo_until,
                        sudo_method,
                        sudo_generation
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        hashed_sid,
                        now_iso,
                        expires_iso,
                        now_iso,
                        client_ip or None,
                        user_agent or None,
                        password_fingerprint,
                        sudo_until_iso,
                        "totp",
                        credentials.generation,
                    ),
                )
                conn.commit()
        except sqlite3.OperationalError as exc:
            raise SessionStoreBusyError(f"SQLite busy during TOTP login: {exc}") from exc

        with self._purge_lock:
            self._last_purge_monotonic = time.monotonic()

        return TotpTransactionResult(
            ok=True,
            matched_step=tx_result.matched_step,
            clock_skew_warning=tx_result.clock_skew_warning,
            session={
                "session_id": session_id,
                "session_ref": _session_ref_from_hash(hashed_sid),
                "created_at": now_iso,
                "expires_at": expires_iso,
                "last_seen_at": now_iso,
                "password_fingerprint": password_fingerprint,
                "sudo_until": sudo_until_iso,
                "sudo_method": "totp",
                "sudo_generation": credentials.generation,
            },
        )

    def elevate_session_with_totp(
        self,
        *,
        principal_id: str = DEFAULT_PRINCIPAL_ID,
        credentials: AuthCredentials,
        raw_code: str,
        session_id: str,
        expected_password_fingerprint: str,
        session_max_age: timedelta,
        sudo_ttl: timedelta,
        now_dt: datetime | None = None,
    ) -> TotpTransactionResult:
        """Atomically verify live session + TOTP, advance replay state, and elevate session."""
        self._require_available()
        hashed_sid = self._hash_session_id(session_id)
        try:
            with contextlib.closing(self._connect()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                effective_now = now_dt or datetime.now(timezone.utc)
                now_unix = effective_now.timestamp()

                row = conn.execute(
                    """
                    SELECT
                        session_id,
                        created_at,
                        expires_at,
                        last_seen_at,
                        client_ip,
                        user_agent,
                        password_fingerprint,
                        sudo_until,
                        sudo_method,
                        sudo_generation
                    FROM admin_sessions
                    WHERE session_id = ?
                    """,
                    (hashed_sid,),
                ).fetchone()
                if row is None:
                    conn.rollback()
                    return TotpTransactionResult(
                        ok=False, error_code="session_expired", reason="session_not_found"
                    )

                stored_fp = str(row["password_fingerprint"] or "")
                if (
                    not expected_password_fingerprint
                    or not stored_fp
                    or not stored_fp.isascii()
                    or not hmac.compare_digest(
                        stored_fp.encode("ascii"),
                        expected_password_fingerprint.encode("ascii"),
                    )
                ):
                    conn.rollback()
                    return TotpTransactionResult(
                        ok=False, error_code="session_expired", reason="fingerprint_mismatch"
                    )

                try:
                    created_at = _parse_iso_utc(str(row["created_at"]))
                    expires_at = _parse_iso_utc(str(row["expires_at"]))
                except ValueError:
                    conn.rollback()
                    return TotpTransactionResult(
                        ok=False, error_code="session_expired", reason="corrupt_session"
                    )

                absolute_deadline = created_at + session_max_age
                if expires_at <= effective_now or absolute_deadline <= effective_now:
                    conn.rollback()
                    return TotpTransactionResult(
                        ok=False, error_code="session_expired", reason="session_expired"
                    )

                verified, tx_result = self._verify_and_consume_totp_in_tx(
                    conn,
                    principal_id=principal_id,
                    credentials=credentials,
                    raw_code=raw_code,
                    now_unix=now_unix,
                )
                if not verified:
                    if tx_result.error_code == "step_up_unavailable":
                        conn.rollback()
                    else:
                        conn.commit()
                    return tx_result

                sudo_until = min(effective_now + sudo_ttl, absolute_deadline)
                sudo_until_iso = sudo_until.isoformat()
                cursor = conn.execute(
                    """
                    UPDATE admin_sessions
                    SET sudo_until = ?, sudo_method = 'totp', sudo_generation = ?
                    WHERE session_id = ?
                    """,
                    (sudo_until_iso, credentials.generation, hashed_sid),
                )
                if cursor.rowcount != 1:
                    conn.rollback()
                    return TotpTransactionResult(
                        ok=False, error_code="session_expired", reason="concurrent_logout"
                    )
                conn.commit()

                updated_session = {key: row[key] for key in row.keys()}
                updated_session["session_ref"] = _session_ref_from_hash(str(row["session_id"]))
                updated_session["sudo_until"] = sudo_until_iso
                updated_session["sudo_method"] = "totp"
                updated_session["sudo_generation"] = credentials.generation
        except sqlite3.OperationalError as exc:
            raise SessionStoreBusyError(f"SQLite busy during TOTP elevation: {exc}") from exc

        return TotpTransactionResult(
            ok=True,
            matched_step=tx_result.matched_step,
            clock_skew_warning=tx_result.clock_skew_warning,
            session=updated_session,
        )
