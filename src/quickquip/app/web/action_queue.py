from __future__ import annotations

from contextlib import closing
import json
import sqlite3
import threading
import uuid
from collections.abc import Collection
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from quickquip.common.paths import WEB_ADMIN_ACTIONS_DB_PATH
from quickquip.common.sqlite_utils import configure_connection, enable_wal

_INTERNAL_ACTION_TYPES: tuple[str, ...] = ("epoch_snapshot",)
_DEFAULT_MAX_QUEUED = 50
_KEEP_COMPLETED_EPOCH_SNAPSHOTS = 5
_BUSY_TIMEOUT_MS = 10_000


class ActionQueueFullError(RuntimeError):
    """Raised when the queued action depth exceeds the configured cap."""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _ttl_seconds_for(action_type: str) -> int:
    if action_type == "epoch_snapshot":
        return 120
    if action_type.endswith("_now"):
        return 300
    if action_type.endswith("_reload"):
        return 600
    return 600


def _is_coalesced_action(action_type: str) -> bool:
    # Scoped actions such as ``clear_context``, ``auto_dream_cancel_scope``, and
    # ``auto_dream_now`` carry per-group payloads and MUST NOT be coalesced because
    # deduplication keys solely on ``action_type``.
    return action_type == "epoch_snapshot" or action_type.endswith("_reload")


@dataclass(slots=True)
class WebAdminAction:
    id: str
    action_type: str
    payload: dict[str, Any]
    status: str
    created_at: str
    updated_at: str
    result: dict[str, Any] | None = None
    error: str = ""
    claim_token: str | None = None
    expires_at: str | None = None
    boot_id: str | None = None


class WebAdminActionQueue:
    def __init__(
        self,
        path: str | Path = WEB_ADMIN_ACTIONS_DB_PATH,
        *,
        max_queued: int = _DEFAULT_MAX_QUEUED,
    ):
        self.path = Path(path)
        self.max_queued = max(1, int(max_queued))
        self._schema_ready = False
        self._schema_lock = threading.Lock()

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
        if self._schema_ready:
            return
        with self._schema_lock:
            if self._schema_ready:
                return
            with closing(self._raw_connect()) as conn:
                enable_wal(conn, busy_timeout_ms=_BUSY_TIMEOUT_MS)
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS web_admin_actions (
                        id           TEXT PRIMARY KEY,
                        action_type  TEXT NOT NULL,
                        payload_json TEXT NOT NULL,
                        status       TEXT NOT NULL,
                        created_at   TEXT NOT NULL,
                        updated_at   TEXT NOT NULL,
                        result_json  TEXT,
                        error        TEXT NOT NULL DEFAULT '',
                        claim_token  TEXT,
                        expires_at   TEXT,
                        boot_id      TEXT
                    )
                    """
                )
                conn.execute("BEGIN IMMEDIATE")
                existing_cols = {
                    row["name"]
                    for row in conn.execute("PRAGMA table_info(web_admin_actions)").fetchall()
                }
                for col_name in ("claim_token", "expires_at", "boot_id"):
                    if col_name not in existing_cols:
                        conn.execute(
                            f"ALTER TABLE web_admin_actions ADD COLUMN {col_name} TEXT"
                        )
                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_web_admin_actions_status_created
                    ON web_admin_actions(status, created_at)
                    """
                )
                conn.commit()
            self._schema_ready = True

    def _reap_stale_running_locked(
        self, conn: sqlite3.Connection, timeout_seconds: int = 300
    ) -> int:
        now = _utc_now()
        cutoff = (
            datetime.now(timezone.utc) - timedelta(seconds=max(1, int(timeout_seconds)))
        ).isoformat()
        cur = conn.execute(
            """
            UPDATE web_admin_actions
            SET status = 'failed', updated_at = ?, error = ?, claim_token = NULL
            WHERE status = 'running' AND updated_at < ?
            """,
            (now, "action timed out after bot worker interruption", cutoff),
        )
        return cur.rowcount

    def _expire_queued_locked(self, conn: sqlite3.Connection, now: str) -> int:
        cur = conn.execute(
            """
            UPDATE web_admin_actions
            SET status = 'failed', updated_at = ?, error = ?
            WHERE status = 'queued'
              AND expires_at IS NOT NULL
              AND expires_at != ''
              AND expires_at <= ?
            """,
            (now, "action expired before bot worker claimed it", now),
        )
        return cur.rowcount

    def _prune_completed_epoch_snapshots_locked(self, conn: sqlite3.Connection) -> int:
        cur = conn.execute(
            """
            DELETE FROM web_admin_actions
            WHERE action_type = 'epoch_snapshot'
              AND status IN ('succeeded', 'failed')
              AND id NOT IN (
                  SELECT id FROM web_admin_actions
                  WHERE action_type = 'epoch_snapshot'
                    AND status IN ('succeeded', 'failed')
                  ORDER BY updated_at DESC, rowid DESC
                  LIMIT ?
              )
            """,
            (_KEEP_COMPLETED_EPOCH_SNAPSHOTS,),
        )
        return cur.rowcount

    def reap_stale_running(self, timeout_seconds: int = 300) -> int:
        self._ensure_schema()
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            count = self._reap_stale_running_locked(conn, timeout_seconds)
            conn.commit()
            return count

    def recover_previous_boot(self, current_boot_id: str) -> int:
        """Fail running rows left behind by an earlier bot boot."""
        self._ensure_schema()
        now = _utc_now()
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                """
                UPDATE web_admin_actions
                SET status = 'failed', updated_at = ?, error = ?, claim_token = NULL
                WHERE status = 'running' AND (boot_id IS NULL OR boot_id != ?)
                """,
                (now, "action interrupted by bot restart", current_boot_id),
            )
            conn.commit()
            return cur.rowcount

    @staticmethod
    def _row_to_action(row: sqlite3.Row) -> WebAdminAction:
        result_json = row["result_json"]
        payload = json.loads(row["payload_json"] or "{}")
        if not isinstance(payload, dict):
            raise ValueError("payload_json must decode to an object")
        result = json.loads(result_json) if result_json else None
        keys = row.keys()
        return WebAdminAction(
            id=row["id"],
            action_type=row["action_type"],
            payload=payload,
            status=row["status"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            result=result,
            error=row["error"] or "",
            claim_token=row["claim_token"] if "claim_token" in keys else None,
            expires_at=row["expires_at"] if "expires_at" in keys else None,
            boot_id=row["boot_id"] if "boot_id" in keys else None,
        )

    def enqueue(self, action_type: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        self._ensure_schema()
        now_dt = datetime.now(timezone.utc)
        now = _utc_now()
        expires_at = (now_dt + timedelta(seconds=_ttl_seconds_for(action_type))).isoformat()
        action_id = uuid.uuid4().hex
        serialized_payload = json.dumps(payload or {}, ensure_ascii=False)
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._expire_queued_locked(conn, now)
            is_coalesced = _is_coalesced_action(action_type)
            if is_coalesced:
                existing = conn.execute(
                    """
                    SELECT id FROM web_admin_actions
                    WHERE action_type = ? AND status = 'queued'
                    ORDER BY created_at ASC, rowid ASC
                    LIMIT 1
                    """,
                    (action_type,),
                ).fetchone()
                if existing is not None:
                    if action_type == "epoch_snapshot":
                        self._prune_completed_epoch_snapshots_locked(conn)
                    conn.commit()
                    return {
                        "id": existing["id"],
                        "action_type": action_type,
                        "status": "queued",
                        "deduplicated": True,
                    }
            else:
                queued_count = conn.execute(
                    "SELECT COUNT(*) FROM web_admin_actions WHERE status = 'queued'"
                ).fetchone()[0]
                if queued_count >= self.max_queued:
                    conn.rollback()
                    raise ActionQueueFullError(
                        f"Web admin action queue is full ({queued_count}/{self.max_queued})"
                    )
            conn.execute(
                """
                INSERT INTO web_admin_actions
                    (id, action_type, payload_json, status, created_at, updated_at, expires_at)
                VALUES (?, ?, ?, 'queued', ?, ?, ?)
                """,
                (
                    action_id,
                    action_type,
                    serialized_payload,
                    now,
                    now,
                    expires_at,
                ),
            )
            if action_type == "epoch_snapshot":
                self._prune_completed_epoch_snapshots_locked(conn)
            conn.commit()
        return {"id": action_id, "action_type": action_type, "status": "queued"}

    def claim(self, limit: int = 1, *, boot_id: str | None = None) -> list[WebAdminAction]:
        self._ensure_schema()
        limit = max(1, min(int(limit), 20))
        now = _utc_now()
        claimed_rows: list[tuple[sqlite3.Row, str]] = []
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._expire_queued_locked(conn, now)
            self._reap_stale_running_locked(conn)
            rows = conn.execute(
                """
                SELECT *
                FROM web_admin_actions
                WHERE status = 'queued'
                ORDER BY created_at ASC, rowid ASC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            for row in rows:
                token = uuid.uuid4().hex
                cur = conn.execute(
                    """
                    UPDATE web_admin_actions
                    SET status = 'running', updated_at = ?, claim_token = ?, boot_id = ?
                    WHERE id = ? AND status = 'queued'
                    """,
                    (now, token, boot_id, row["id"]),
                )
                if cur.rowcount == 1:
                    claimed_rows.append((row, token))
            conn.commit()

        actions: list[WebAdminAction] = []
        for row, token in claimed_rows:
            try:
                action = self._row_to_action(row)
            except (json.JSONDecodeError, TypeError, ValueError) as exc:
                self.fail(
                    row["id"],
                    f"malformed action payload: {exc}",
                    claim_token=token,
                )
                continue
            action.status = "running"
            action.updated_at = now
            action.claim_token = token
            action.boot_id = boot_id
            actions.append(action)
        return actions

    def heartbeat(self, action_id: str, claim_token: str) -> bool:
        self._ensure_schema()
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                """
                UPDATE web_admin_actions
                SET updated_at = ?
                WHERE id = ? AND status = 'running' AND claim_token = ?
                """,
                (_utc_now(), action_id, claim_token),
            )
            conn.commit()
            return cur.rowcount > 0

    def requeue_claimed(self, action_id: str, claim_token: str) -> bool:
        self._ensure_schema()
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                """
                UPDATE web_admin_actions
                SET status = 'queued', updated_at = ?, claim_token = NULL, boot_id = NULL
                WHERE id = ? AND status = 'running' AND claim_token = ?
                """,
                (_utc_now(), action_id, claim_token),
            )
            conn.commit()
            return cur.rowcount > 0

    def complete(
        self,
        action_id: str,
        result: dict[str, Any] | None = None,
        *,
        claim_token: str | None = None,
    ) -> bool:
        self._ensure_schema()
        payload = json.dumps(result or {}, ensure_ascii=False)
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            if claim_token is not None:
                cur = conn.execute(
                    """
                    UPDATE web_admin_actions
                    SET status = 'succeeded', updated_at = ?, result_json = ?, error = ''
                    WHERE id = ? AND status = 'running' AND claim_token = ?
                    """,
                    (_utc_now(), payload, action_id, claim_token),
                )
            else:
                cur = conn.execute(
                    """
                    UPDATE web_admin_actions
                    SET status = 'succeeded', updated_at = ?, result_json = ?, error = ''
                    WHERE id = ?
                    """,
                    (_utc_now(), payload, action_id),
                )
            if cur.rowcount > 0:
                self._prune_completed_epoch_snapshots_locked(conn)
            conn.commit()
            return cur.rowcount > 0

    def fail(
        self,
        action_id: str,
        error: str,
        *,
        claim_token: str | None = None,
    ) -> bool:
        self._ensure_schema()
        truncated = error[:2000]
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            if claim_token is not None:
                cur = conn.execute(
                    """
                    UPDATE web_admin_actions
                    SET status = 'failed', updated_at = ?, error = ?
                    WHERE id = ? AND status = 'running' AND claim_token = ?
                    """,
                    (_utc_now(), truncated, action_id, claim_token),
                )
            else:
                cur = conn.execute(
                    """
                    UPDATE web_admin_actions
                    SET status = 'failed', updated_at = ?, error = ?
                    WHERE id = ?
                    """,
                    (_utc_now(), truncated, action_id),
                )
            if cur.rowcount > 0:
                self._prune_completed_epoch_snapshots_locked(conn)
            conn.commit()
            return cur.rowcount > 0

    def list_recent(
        self,
        limit: int = 20,
        *,
        exclude_actions: Collection[str] | None = None,
        include_internal: bool = False,
    ) -> list[dict[str, Any]]:
        self._ensure_schema()
        limit = max(1, min(int(limit), 100))
        excluded: list[str] = []
        if not include_internal:
            excluded.extend(_INTERNAL_ACTION_TYPES)
        if exclude_actions:
            excluded.extend(str(name) for name in exclude_actions if name)
        excluded = list(dict.fromkeys(excluded))
        with closing(self._connect()) as conn:
            if excluded:
                placeholders = ", ".join("?" for _ in excluded)
                rows = conn.execute(
                    f"""
                    SELECT *
                    FROM web_admin_actions
                    WHERE action_type NOT IN ({placeholders})
                    -- rowid 决胜：紧循环入队会产生相同微秒时间戳，最近列表须按入队次序稳定
                    ORDER BY created_at DESC, rowid DESC
                    LIMIT ?
                    """,
                    (*excluded, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT *
                    FROM web_admin_actions
                    -- rowid 决胜：紧循环入队会产生相同微秒时间戳，最近列表须按入队次序稳定
                    ORDER BY created_at DESC, rowid DESC
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
        results: list[dict[str, Any]] = []
        for row in rows:
            try:
                item = asdict(self._row_to_action(row))
            except (json.JSONDecodeError, TypeError, ValueError):
                item = {
                    "id": row["id"],
                    "action_type": row["action_type"],
                    "payload": {},
                    "status": row["status"],
                    "created_at": row["created_at"],
                    "updated_at": row["updated_at"],
                    "result": None,
                    "error": row["error"] or "malformed payload_json",
                    "expires_at": row["expires_at"],
                    "boot_id": row["boot_id"],
                }
            item.pop("claim_token", None)
            results.append(item)
        return results

    def clear_finished(self) -> int:
        self._ensure_schema()
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                """
                DELETE FROM web_admin_actions
                WHERE status IN ('succeeded', 'failed')
                """
            )
            conn.commit()
            return cur.rowcount

    def get(self, action_id: str) -> dict[str, Any] | None:
        self._ensure_schema()
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM web_admin_actions WHERE id = ?", (action_id,),
            ).fetchone()
        if row is None:
            return None
        try:
            item = asdict(self._row_to_action(row))
        except (json.JSONDecodeError, TypeError, ValueError):
            item = {
                "id": row["id"],
                "action_type": row["action_type"],
                "payload": {},
                "status": row["status"],
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
                "result": None,
                "error": row["error"] or "malformed payload_json",
                "expires_at": row["expires_at"],
                "boot_id": row["boot_id"],
            }
        item.pop("claim_token", None)
        return item


action_queue = WebAdminActionQueue()
