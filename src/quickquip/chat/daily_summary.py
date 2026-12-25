from __future__ import annotations

import logging
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from quickquip.chat.report_publication import BLOCKED_PARAMS, BLOCKED_SQL, record_delivery
from quickquip.common.opt_in_groups import OptInGroupSet
from quickquip.common.paths import DAILY_SUMMARIES_DB_PATH
from quickquip.common.sqlite_utils import (
    SqliteInitRetry,
    configure_connection,
    enable_wal,
)

logger = logging.getLogger(__name__)
_BUSY_TIMEOUT_MS = 10_000


class DailySummaryStore:
    """SQLite store for persisting generated daily summaries."""

    def __init__(self, db_path: str | Path = DAILY_SUMMARIES_DB_PATH):
        self.db_path = Path(db_path)
        self._init_retry = SqliteInitRetry(cooldown_seconds=60.0)
        try:
            self._init_db()
        except sqlite3.Error as exc:
            logger.error("DailySummaryStore 数据库初始化失败 (%s)：%s", self.db_path, exc)
            self._init_retry.mark_unavailable()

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
        if not self._init_retry.maybe_retry(self._init_db, label="DailySummaryStore"):
            raise RuntimeError("每日总结 数据库不可用")

    def _raw_connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=_BUSY_TIMEOUT_MS / 1000)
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

    def _init_db(self) -> None:
        with closing(self._raw_connect()) as conn:
            enable_wal(conn, busy_timeout_ms=_BUSY_TIMEOUT_MS)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS summaries (
                    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
                    group_id           TEXT NOT NULL,
                    summary_date       TEXT NOT NULL,
                    generated_at       TEXT NOT NULL,
                    published_at       TEXT DEFAULT NULL,
                    publish_attempts   INTEGER NOT NULL DEFAULT 0,
                    last_publish_error TEXT DEFAULT NULL,
                    model_used         TEXT,
                    run_id             TEXT,
                    char_count         INTEGER,
                    content            TEXT NOT NULL,
                    UNIQUE(group_id, summary_date)
                )
            """)
            # Migrate: add columns if this DB predates them
            conn.execute("BEGIN IMMEDIATE")
            cols = {row["name"] for row in conn.execute("PRAGMA table_info(summaries)").fetchall()}
            for name, ddl in (
                ("published_at", "ALTER TABLE summaries ADD COLUMN published_at TEXT DEFAULT NULL"),
                ("run_id", "ALTER TABLE summaries ADD COLUMN run_id TEXT"),
                (
                    "publish_attempts",
                    "ALTER TABLE summaries ADD COLUMN publish_attempts INTEGER NOT NULL DEFAULT 0",
                ),
                (
                    "last_publish_error",
                    "ALTER TABLE summaries ADD COLUMN last_publish_error TEXT DEFAULT NULL",
                ),
            ):
                if name not in cols:
                    conn.execute(ddl)
            conn.commit()

    def upsert(
        self,
        group_id: int | str,
        summary_date: str,
        content: str,
        model_used: str | None = None,
        run_id: str | None = None,
    ) -> None:
        self._require_available()
        generated_at = datetime.now(tz=timezone.utc).isoformat()
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT INTO summaries
                    (group_id, summary_date, generated_at, model_used, run_id, char_count, content)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(group_id, summary_date) DO UPDATE SET
                    generated_at       = excluded.generated_at,
                    model_used         = excluded.model_used,
                    run_id             = excluded.run_id,
                    char_count         = excluded.char_count,
                    content            = excluded.content,
                    published_at       = NULL,
                    publish_attempts   = 0,
                    last_publish_error = NULL
                """,
                (str(group_id), summary_date, generated_at,
                 model_used, run_id, len(content), content),
            )
            conn.commit()

    def get(self, group_id: int | str, summary_date: str) -> dict | None:
        self._require_available()
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM summaries WHERE group_id = ? AND summary_date = ?",
                (str(group_id), summary_date),
            ).fetchone()
            return dict(row) if row else None

    def get_unpublished(self) -> list[dict]:
        """Return pending summaries eligible for scheduling."""
        self._require_available()
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM summaries WHERE published_at IS NULL "
                f"AND NOT ({BLOCKED_SQL}) ORDER BY summary_date, group_id",
                BLOCKED_PARAMS,
            ).fetchall()
            return [dict(r) for r in rows]

    def mark_published(
        self, group_id: int | str, summary_date: str,
        *, expected: dict | None = None,
    ) -> bool:
        self._require_available()
        with closing(self._connect()) as conn:
            return record_delivery(conn, (str(group_id), summary_date), expected) is not None

    def mark_blocked(
        self, group_id: int | str, summary_date: str,
        *, expected: dict,
    ) -> bool:
        self._require_available()
        with closing(self._connect()) as conn:
            return record_delivery(
                conn, (str(group_id), summary_date), expected, blocked=True,
            ) is not None

    def record_publish_failure(
        self, group_id: int | str, summary_date: str,
        error: str, *, expected: dict | None = None,
    ) -> int | None:
        self._require_available()
        with closing(self._connect()) as conn:
            return record_delivery(
                conn, (str(group_id), summary_date), expected, failure=error,
            )


class DailySummaryEnabledGroups(OptInGroupSet):
    """Manages the opt-in set of groups with daily_summary enabled (default: off)."""

    log_label = "daily_summary"

    def __init__(self, path: str | Path = "data/daily_summary_groups.json"):
        super().__init__(path)
