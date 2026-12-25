from __future__ import annotations

from quickquip.common.identity_sources import identities
from quickquip.common.record_content import decode, plain, render, validate
from quickquip.common.record_storage import migrate, save_parts
from quickquip.common.sqlite_utils import (
    SqliteInitRetry,
    configure_connection,
    enable_wal,
)

import logging
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

logger = logging.getLogger(__name__)
_BUSY_TIMEOUT_MS = 10_000


@dataclass(slots=True)
class PendingMessage:
    id: int
    from_user_id: str
    from_sender_name: str
    content: str
    created_at: int
    content_parts_json: str | None = None
    group_id: str = ""

    def format_display(self, snapshot=None) -> str:
        ts = datetime.fromtimestamp(self.created_at).strftime("%m-%d %H:%M")
        snapshot = snapshot or identities.snapshot(self.group_id)
        return (
            f"[{snapshot.name(self.from_user_id, self.from_sender_name)} {ts}] "
            f"{render(decode(self.content, self.content_parts_json), snapshot)}"
        )


class OfflineMessageStore:
    def __init__(self, db_path: str | Path):
        self._db: sqlite3.Connection | None = None
        self._closed = False
        self._lock = threading.RLock()
        self._path = Path(db_path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._init_retry = SqliteInitRetry(cooldown_seconds=60.0)
        self._pending: set[tuple[str, str]] = set()
        try:
            self._init_db()
        except sqlite3.Error as exc:
            logger.error("OfflineMessageStore 数据库初始化失败 (%s)：%s", self._path, exc)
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
        if not self._init_retry.maybe_retry(self._init_db, label="OfflineMessageStore"):
            raise RuntimeError("离线消息 数据库不可用")
        if self._db is None or self._closed:
            self._init_db()

    def _init_db(self) -> None:
        with self._lock:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(
                str(self._path),
                timeout=_BUSY_TIMEOUT_MS / 1000,
                check_same_thread=False,
            )
            try:
                enable_wal(conn, busy_timeout_ms=_BUSY_TIMEOUT_MS)
                conn.executescript("""
                    CREATE TABLE IF NOT EXISTS offline_messages (
                        id              INTEGER PRIMARY KEY AUTOINCREMENT,
                        group_id        TEXT NOT NULL,
                        from_user_id    TEXT NOT NULL,
                        from_sender_name TEXT NOT NULL DEFAULT '',
                        to_user_id      TEXT NOT NULL,
                        content         TEXT NOT NULL,
                        created_at      INTEGER NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_om_to
                        ON offline_messages(group_id, to_user_id, id);
                    CREATE INDEX IF NOT EXISTS idx_om_from
                        ON offline_messages(group_id, from_user_id, id);
                """)
                migrate(conn, "offline_messages")
                conn.commit()
                pending = {
                    (r[0], r[1])
                    for r in conn.execute(
                        "SELECT DISTINCT group_id, to_user_id FROM offline_messages"
                    ).fetchall()
                }
            except Exception:
                conn.close()
                raise
            configure_connection(conn, busy_timeout_ms=_BUSY_TIMEOUT_MS)
            if self._db is not None and self._db is not conn:
                try:
                    self._db.close()
                except sqlite3.Error:
                    pass
            self._db = conn
            self._closed = False
            self._pending = pending

    def add(
        self,
        group_id: str | int,
        from_user_id: str | int,
        from_sender_name: str,
        to_user_id: str | int,
        content: str,
        *, content_parts: dict | None = None,
    ) -> int:
        with self._lock:
            self._require_available()
            assert self._db is not None
            body = validate(content_parts) if content_parts is not None else plain(content)
            if content_parts is not None:
                content = render(body)
            g, t = str(group_id), str(to_user_id)
            with self._db:
                self._db.execute("BEGIN IMMEDIATE")
                cur = self._db.execute(
                    "INSERT INTO offline_messages"
                    " (group_id, from_user_id, from_sender_name, to_user_id, content, created_at)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    (g, str(from_user_id), from_sender_name, t, content, int(time.time())),
                )
                save_parts(self._db, "offline_messages", cur.lastrowid, g, body)
            self._pending.add((g, t))
            return cur.lastrowid  # type: ignore[return-value]

    def pop_pending(self, group_id: str | int, to_user_id: str | int) -> list[PendingMessage]:
        with self._lock:
            self._require_available()
            assert self._db is not None
            key = (str(group_id), str(to_user_id))
            if key not in self._pending:
                return []
            with self._db:
                self._db.execute("BEGIN IMMEDIATE")
                rows = self._db.execute(
                    "DELETE FROM offline_messages WHERE group_id=? AND to_user_id=?"
                    " RETURNING id, from_user_id, from_sender_name, "
                    "content, created_at, content_parts_json, group_id",
                    key,
                ).fetchall()
            self._pending.discard(key)
            return sorted(
                [PendingMessage(*r) for r in rows],
                key=lambda m: m.id,
            )

    def retract_latest(self, group_id: str | int, from_user_id: str | int) -> str | None:
        with self._lock:
            self._require_available()
            assert self._db is not None
            g, f = str(group_id), str(from_user_id)
            with self._db:
                self._db.execute("BEGIN IMMEDIATE")
                row = self._db.execute(
                    "SELECT id, to_user_id FROM offline_messages"
                    " WHERE group_id=? AND from_user_id=? ORDER BY id DESC LIMIT 1",
                    (g, f),
                ).fetchone()
                if not row:
                    return None
                to_user_id = row[1]
                self._db.execute("DELETE FROM offline_messages WHERE id=?", (row[0],))
                remaining = self._db.execute(
                    "SELECT 1 FROM offline_messages WHERE group_id=? AND to_user_id=? LIMIT 1",
                    (g, str(to_user_id)),
                ).fetchone()
            if remaining is None:
                self._pending.discard((g, str(to_user_id)))
            return to_user_id

    def list_pending_for(self, group_id: str | int, to_user_id: str | int) -> list[PendingMessage]:
        with self._lock:
            self._require_available()
            assert self._db is not None
            key = (str(group_id), str(to_user_id))
            if key not in self._pending:
                return []
            rows = self._db.execute(
                "SELECT id, from_user_id, from_sender_name, "
                "content, created_at, content_parts_json, group_id"
                " FROM offline_messages WHERE group_id=? AND to_user_id=? ORDER BY id",
                key,
            ).fetchall()
            return [PendingMessage(*r) for r in rows]

    def close(self) -> None:
        with self._lock:
            if self._closed or self._db is None:
                return
            self._db.close()
            self._db = None
            self._closed = True

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass
