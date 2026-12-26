import contextlib
import json
import logging
import os
import sqlite3
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import Request
from filelock import FileLock

from quickquip.app.web.client_ip import get_client_ip
from quickquip.app.web.settings import get_web_admin_audit_db_path
from quickquip.common.fs_durability import sync_directory
from quickquip.common.paths import DATA_DIR
from quickquip.common.sqlite_utils import (
    SqliteInitRetry,
    configure_connection,
    enable_wal,
)

logger = logging.getLogger(__name__)

_BUSY_TIMEOUT_MS = 10_000


def _migrate_legacy_audit_db(legacy_path: Path, target_path: Path) -> None:
    """Safely copy an existing legacy audit.db into the private state dir once.

    Uses SQLite's online backup API into a temporary file followed by atomic
    ``os.replace``. Leaves the legacy file intact for safe rollback.
    """
    if target_path.exists() or not legacy_path.exists():
        return
    try:
        if legacy_path.resolve() == target_path.resolve():
            return
    except OSError:
        return

    target_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = target_path.parent / f".{target_path.name}.migrate.lock"
    with FileLock(str(lock_path)):
        if target_path.exists():
            return
        fd, tmp_name = tempfile.mkstemp(
            dir=target_path.parent,
            prefix=f".{target_path.name}.migrate.",
            suffix=".tmp",
        )
        os.close(fd)
        tmp_path = Path(tmp_name)
        try:
            timeout_s = _BUSY_TIMEOUT_MS / 1000
            with (
                contextlib.closing(
                    sqlite3.connect(str(legacy_path), timeout=timeout_s)
                ) as src_conn,
                contextlib.closing(
                    sqlite3.connect(str(tmp_path), timeout=timeout_s)
                ) as dst_conn,
            ):
                src_conn.backup(dst_conn)
            if not target_path.exists():
                os.replace(tmp_path, target_path)
                sync_directory(target_path.parent)
                logger.info(
                    "audit_logger: migrated existing audit database from %s to %s",
                    legacy_path,
                    target_path,
                )
        finally:
            tmp_path.unlink(missing_ok=True)


class AuditLogger:
    """SQLite-backed audit log for web admin mutations.

    All log() calls are wrapped in try/except — audit failures NEVER block
    the main operation.
    """

    def __init__(self, db_path: str | Path | None = None) -> None:
        self._explicit_db_path = Path(db_path) if db_path is not None else None
        self._resolved_db_path: Path | None = self._explicit_db_path
        self._init_lock = threading.Lock()
        self._init_retry = SqliteInitRetry(cooldown_seconds=60.0)
        self._initialized = False

    @property
    def _db_path(self) -> Path:
        if self._explicit_db_path is not None:
            return self._explicit_db_path
        return get_web_admin_audit_db_path()

    def _raw_connect(self, db_path: Path) -> sqlite3.Connection:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(db_path), timeout=_BUSY_TIMEOUT_MS / 1000)
        conn.row_factory = sqlite3.Row
        return conn

    def _connect(self, db_path: Path | None = None) -> sqlite3.Connection:
        target = db_path if db_path is not None else self._db_path
        conn = self._raw_connect(target)
        try:
            configure_connection(conn, busy_timeout_ms=_BUSY_TIMEOUT_MS)
            conn.execute("PRAGMA foreign_keys=OFF")
        except Exception:
            conn.close()
            raise
        return conn

    def _init_database(self, db_path: Path) -> None:
        if self._explicit_db_path is None:
            legacy_path = DATA_DIR / "audit.db"
            try:
                _migrate_legacy_audit_db(legacy_path, db_path)
            except Exception:
                logger.exception(
                    "audit_logger: legacy migration from %s to %s failed; continuing",
                    legacy_path,
                    db_path,
                )

        db_path.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.closing(self._raw_connect(db_path)) as conn:
            enable_wal(conn, busy_timeout_ms=_BUSY_TIMEOUT_MS)
            conn.execute("PRAGMA foreign_keys=OFF")
            with conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS audit_log (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        timestamp TEXT NOT NULL,
                        operator TEXT NOT NULL,
                        action TEXT NOT NULL,
                        target_type TEXT NOT NULL,
                        target_id TEXT NOT NULL,
                        summary_before TEXT,
                        summary_after TEXT
                    )
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_audit_timestamp ON audit_log(timestamp DESC)"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_audit_action ON audit_log(action)"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_audit_target_type ON audit_log(target_type)"
                )
        self._resolved_db_path = db_path
        self._initialized = True

    def _ensure_init(self) -> Path | None:
        """Create/migrate directory and schema with locking and cooldown retry."""
        target = self._db_path
        if (
            self._initialized
            and self._resolved_db_path == target
            and not self._init_retry.unavailable
        ):
            return target

        with self._init_lock:
            target = self._db_path
            if (
                self._initialized
                and self._resolved_db_path == target
                and not self._init_retry.unavailable
            ):
                return target
            if self._resolved_db_path != target:
                self._initialized = False
                self._init_retry.mark_available()
            if self._init_retry.unavailable:
                try:
                    recovered = self._init_retry.maybe_retry(
                        lambda: self._init_database(target), label="AuditLogger"
                    )
                except Exception:
                    logger.exception("audit_logger: retry initialisation failed (%s)", target)
                    self._init_retry.mark_unavailable()
                    return None
                if recovered:
                    return target
                return None
            try:
                self._init_database(target)
            except Exception:
                logger.exception("audit_logger: failed to initialise database (%s)", target)
                self._init_retry.mark_unavailable()
                return None
            self._init_retry.mark_available()
            return target

    def log(
        self,
        request: Request,
        action: str,
        target_type: str,
        target_id: str,
        summary_before: dict[str, Any] | None = None,
        summary_after: dict[str, Any] | None = None,
    ) -> None:
        """Record an audit entry. Failures are caught and logged — never raised."""
        try:
            target = self._ensure_init()
            if target is None:
                return
            operator = get_client_ip(request) or "unknown"
            timestamp = datetime.now(timezone.utc).isoformat()
            before_json = json.dumps(summary_before, ensure_ascii=False) if summary_before else None
            after_json = json.dumps(summary_after, ensure_ascii=False) if summary_after else None

            with contextlib.closing(self._connect(target)) as conn:
                with conn:
                    conn.execute(
                        """
                        INSERT INTO audit_log (timestamp, operator, action, target_type, target_id,
                                               summary_before, summary_after)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            timestamp,
                            operator,
                            action,
                            target_type,
                            target_id,
                            before_json,
                            after_json,
                        ),
                    )
        except Exception:
            logger.exception(
                "audit_logger: failed to record entry action=%s target_type=%s target_id=%s",
                action,
                target_type,
                target_id,
            )

    def query(
        self,
        page: int = 1,
        limit: int = 50,
        action: str | None = None,
        target_type: str | None = None,
        operator: str | None = None,
        since: str | None = None,
        until: str | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        """Query audit entries with filtering and pagination.

        Returns (items: list[dict], total: int). Items are ordered by
        timestamp DESC.
        """
        try:
            target = self._ensure_init()
            if target is None:
                return [], 0
            where_clauses: list[str] = []
            params: list[Any] = []

            if action:
                where_clauses.append("action = ?")
                params.append(action)

            if target_type:
                where_clauses.append("target_type = ?")
                params.append(target_type)

            if operator:
                where_clauses.append("operator = ?")
                params.append(operator)

            if since:
                where_clauses.append("timestamp >= ?")
                params.append(since)

            if until:
                where_clauses.append("timestamp <= ?")
                params.append(until)

            where_sql = ""
            if where_clauses:
                where_sql = "WHERE " + " AND ".join(where_clauses)

            with contextlib.closing(self._connect(target)) as conn:
                total_row = conn.execute(
                    f"SELECT COUNT(*) FROM audit_log {where_sql}", params
                ).fetchone()
                total = total_row[0] if total_row else 0

                page = max(1, page)
                limit = max(1, min(limit, 200))
                offset = (page - 1) * limit

                rows = conn.execute(
                    f"""
                    SELECT id, timestamp, operator, action, target_type, target_id,
                           summary_before, summary_after
                    FROM audit_log
                    {where_sql}
                    ORDER BY timestamp DESC
                    LIMIT ? OFFSET ?
                    """,
                    params + [limit, offset],
                ).fetchall()

            items: list[dict[str, Any]] = []
            for row in rows:
                entry = dict(row)
                # Parse JSON summary fields for convenience
                for key in ("summary_before", "summary_after"):
                    if entry.get(key):
                        try:
                            entry[key] = json.loads(entry[key])
                        except (json.JSONDecodeError, TypeError):
                            pass
                items.append(entry)

            return items, total
        except Exception:
            logger.exception("audit_logger: query failed")
            return [], 0


# Module-level singleton (resolves dynamically via QUICKQUIP_WEB_ADMIN_STATE_DIR)
audit_logger = AuditLogger()
