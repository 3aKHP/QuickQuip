"""日报与周期报告共享的发布条件和乐观并发检查。"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

from quickquip.common.sensitive_filter import DEFAULT_OUTPUT_FALLBACK

BLOCKED_ERROR = "sensitive_output_blocked"
BLOCKED_SQL = "published_at IS NULL AND (last_publish_error IS ? OR content = ?)"
BLOCKED_PARAMS = (BLOCKED_ERROR, DEFAULT_OUTPUT_FALLBACK)


def blocked_projection(conn: sqlite3.Connection, table: str) -> str:
    """List older archives without requiring a write lock for schema upgrades."""
    columns = conn.execute("SELECT name FROM pragma_table_info(?)", (table,))
    if any(row[0] == "last_publish_error" for row in columns):
        return BLOCKED_SQL
    return "published_at IS NULL AND (NULL IS ? OR content = ?)"


def publication_blocked(row: dict) -> bool:
    return row.get("published_at") is None and (
        row.get("last_publish_error") == BLOCKED_ERROR
        or row.get("content") == DEFAULT_OUTPUT_FALLBACK
    )


def record_delivery(
    conn: sqlite3.Connection,
    key: tuple[str, str] | tuple[str, str, str],
    expected: dict | None,
    *,
    blocked: bool = False,
    failure: str | None = None,
) -> int | None:
    """Return attempts after the update, or None if the report was superseded."""
    if len(key) == 2:
        target = "summaries"
        where = "group_id = ? AND summary_date = ?"
    else:
        target = "period_reports"
        where = "group_id = ? AND period_type = ? AND period_key = ?"
    params = list(key)
    if expected is not None:
        where += " AND generated_at = ? AND content = ?"
        params.extend((expected["generated_at"], expected["content"]))

    if blocked:
        assignment = "last_publish_error = ?"
        value = BLOCKED_ERROR
    elif failure is not None:
        assignment = "last_publish_error = ?, publish_attempts = COALESCE(publish_attempts, 0) + 1"
        value = failure[:500]
        if value == BLOCKED_ERROR:
            value = f"delivery error: {value}"
    else:
        assignment = "published_at = ?, last_publish_error = NULL"
        value = datetime.now(tz=timezone.utc).isoformat()
    with conn:
        cursor = conn.execute(
            f"UPDATE {target} SET {assignment} WHERE {where} "
            f"AND published_at IS NULL AND NOT ({BLOCKED_SQL})",
            (value, *params, *BLOCKED_PARAMS),
        )
        if not cursor.rowcount:
            return None
        if failure is None:
            return 0
        return conn.execute(
            f"SELECT publish_attempts FROM {target} WHERE {where}", params,
        ).fetchone()[0]
