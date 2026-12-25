from __future__ import annotations

from quickquip.common.identity_sources import identities, IdentitySnapshot, IdentityRepository
from quickquip.common.identity import IdentityIndex
from quickquip.common.record_content import plain, project, render, validate
from quickquip.common.record_storage import migrate, save_parts
from quickquip.common.record_search import RecordQuery
from quickquip.common.sqlite_utils import (
    SqliteInitRetry,
    configure_connection,
    enable_wal,
)

from contextlib import closing

import logging
import sqlite3
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from quickquip.llm.identity import IdentityIndex

logger = logging.getLogger(__name__)
_BUSY_TIMEOUT_MS = 10_000

_UNKNOWN_SNAPSHOT_NAMES = {"", "未知"}

_QUOTE_ROW_COLUMNS = (
    "id, group_id, quoted_user_id, quoted_sender_name,"
    " content, saved_by_user_id, saved_at, group_seq, content_parts_json"
)


def resolve_quote_display_name(
    quoted_user_id: str | int,
    snapshot_name: str,
    *,
    user_names: Mapping[str, str] | None = None,
    identity_index: IdentityIndex | None = None,
    identity_snapshot: IdentitySnapshot | None = None,
) -> tuple[str, bool]:
    """解析语录发言人的展示名，返回 ``(展示名, 是否与收藏时快照不同)``。

    名称来源优先级：身份资料规范名 → stats_tracker 最新群名片 → 库内快照。
    快照缺失或为占位名时视为无原名，仅返回解析名。
    """
    snapshot = str(snapshot_name or "").strip()
    uid = str(quoted_user_id or "").strip()
    if not uid:
        return snapshot, False

    identities_for_row = identity_snapshot or IdentitySnapshot(
        identity_index or IdentityIndex(), dict(user_names or {})
    )
    resolved = identities_for_row.name(
        uid, snapshot if snapshot not in _UNKNOWN_SNAPSHOT_NAMES else ""
    )
    if snapshot in {*_UNKNOWN_SNAPSHOT_NAMES, uid, f"QQ{uid}"} or resolved == snapshot:
        return resolved, False
    return resolved, True


def attach_sender_display(
    rows: list[dict],
    *,
    user_names: Mapping[str, str] | None = None,
    identity_index: IdentityIndex | None = None,
) -> list[dict]:
    """逐行附加 ``sender_display``/``sender_changed``，供 Web API 富化使用。"""
    snapshot = IdentitySnapshot(identity_index or IdentityIndex(), dict(user_names or {}))
    for row in rows:
        row.update(project(row, snapshot))
        resolved, changed = resolve_quote_display_name(
            row.get("quoted_user_id", ""), row.get("quoted_sender_name", ""),
            identity_snapshot=snapshot,
        )
        row["sender_display"] = resolved
        row["sender_changed"] = changed
    return rows


class GroupQuoteStore:
    def __init__(
        self,
        db_path: str | Path,
        *,
        recent_random_window_seconds: int = 600,
        time_func: Callable[[], float] = time.time,
        identity_repository: IdentityRepository = identities,
    ):
        self.identity_repository = identity_repository
        self._closed = False
        self._path = Path(db_path)
        self._recent_random_window_seconds = max(1, int(recent_random_window_seconds))
        self._time = time_func
        self._recent_lock = threading.Lock()
        self._recent_random_ids: dict[str, list[tuple[int, float]]] = {}
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._init_retry = SqliteInitRetry(cooldown_seconds=60.0)
        try:
            self._init_db()
        except sqlite3.Error as exc:
            logger.error("GroupQuoteStore 数据库初始化失败 (%s)：%s", self._path, exc)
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
        if not self._init_retry.maybe_retry(self._init_db, label="GroupQuoteStore"):
            raise RuntimeError("群语录 数据库不可用")

    def _raw_connect(self) -> sqlite3.Connection:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self._path), timeout=_BUSY_TIMEOUT_MS / 1000)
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
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS quotes (
                    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                    group_id            TEXT NOT NULL,
                    quoted_user_id      TEXT NOT NULL DEFAULT '',
                    quoted_sender_name  TEXT NOT NULL DEFAULT '',
                    content             TEXT NOT NULL,
                    saved_by_user_id    TEXT NOT NULL DEFAULT '',
                    saved_at            INTEGER NOT NULL,
                    group_seq           INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_quotes_group
                    ON quotes(group_id, id);
            """)
            conn.execute("BEGIN IMMEDIATE")
            self._migrate(conn)
            migrate(conn, "quotes")
            conn.commit()

    def _snapshot(self, group_id, supplied=None) -> IdentitySnapshot:
        return supplied if supplied is not None else self.identity_repository.snapshot(group_id)

    def _migrate(self, conn: sqlite3.Connection) -> None:
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(quotes)").fetchall()}
        if "group_seq" not in cols:
            conn.execute(
                "ALTER TABLE quotes ADD COLUMN group_seq INTEGER NOT NULL DEFAULT 0"
            )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_quotes_group_seq ON quotes(group_id, group_seq)"
        )
        # Continue backfill from existing MAX(group_seq) per group so numbering never collides.
        rows = conn.execute(
            "SELECT id, group_id FROM quotes WHERE group_seq = 0 ORDER BY id"
        ).fetchall()
        if rows:
            counters: dict[str, int] = {
                str(r[0]): int(r[1] or 0)
                for r in conn.execute(
                    "SELECT group_id, MAX(group_seq) FROM quotes GROUP BY group_id"
                ).fetchall()
            }
            for row in rows:
                gid = str(row[1])
                counters[gid] = counters.get(gid, 0) + 1
                conn.execute(
                    "UPDATE quotes SET group_seq = ? WHERE id = ?",
                    (counters[gid], row[0]),
                )

    def add(
        self,
        group_id: str | int,
        quoted_user_id: str | int,
        quoted_sender_name: str,
        content: str,
        saved_by_user_id: str | int,
        *, content_parts: dict | None = None,
    ) -> int:
        self._require_available()
        body = validate(content_parts, 500) if content_parts is not None else plain(content)
        if content_parts is not None:
            content = render(body)
        gid = str(group_id)
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT COALESCE(MAX(group_seq), 0) + 1 FROM quotes WHERE group_id = ?",
                (gid,),
            ).fetchone()
            next_seq = int(row[0]) if row else 1
            cur = conn.execute(
                "INSERT INTO quotes"
                " (group_id, quoted_user_id, quoted_sender_name, "
                "content, saved_by_user_id, saved_at, group_seq)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (gid, str(quoted_user_id), quoted_sender_name, content,
                 str(saved_by_user_id), int(self._time()), next_seq),
            )
            save_parts(conn, "quotes", cur.lastrowid, gid, body)
            conn.commit()
        return cur.lastrowid  # type: ignore[return-value]

    def _remember_random(self, group_id: str, quote_id: int) -> None:
        now = self._time()
        cutoff = now - self._recent_random_window_seconds
        with self._recent_lock:
            recent = [
                (item_id, ts)
                for item_id, ts in self._recent_random_ids.get(group_id, [])
                if ts >= cutoff
            ]
            recent.append((quote_id, now))
            self._recent_random_ids[group_id] = recent

    def _recent_ids(self, group_id: str) -> set[int]:
        now = self._time()
        cutoff = now - self._recent_random_window_seconds
        with self._recent_lock:
            recent = [
                (item_id, ts)
                for item_id, ts in self._recent_random_ids.get(group_id, [])
                if ts >= cutoff
            ]
            if recent:
                self._recent_random_ids[group_id] = recent
            else:
                self._recent_random_ids.pop(group_id, None)
            return {item_id for item_id, _ in recent}

    def random(self, group_id: str | int, *, identity_snapshot=None) -> dict | None:
        self._require_available()
        group_key = str(group_id)
        recent_ids = self._recent_ids(group_key)
        row = None
        with closing(self._connect()) as conn:
            if recent_ids:
                placeholders = ",".join("?" for _ in recent_ids)
                row = conn.execute(
                    "SELECT id, group_seq, quoted_user_id, quoted_sender_name, "
                    "content, saved_at, content_parts_json"
                    f" FROM quotes WHERE group_id=? AND id NOT IN ({placeholders})"
                    " ORDER BY RANDOM() LIMIT 1",
                    (group_key, *recent_ids),
                ).fetchone()

            if row is None:
                if recent_ids:
                    with self._recent_lock:
                        self._recent_random_ids.pop(group_key, None)
                row = conn.execute(
                    "SELECT id, group_seq, quoted_user_id, quoted_sender_name, "
                    "content, saved_at, content_parts_json"
                    " FROM quotes WHERE group_id=? ORDER BY RANDOM() LIMIT 1",
                    (group_key,),
                ).fetchone()

        if not row:
            return None

        self._remember_random(group_key, int(row[0]))
        return project(dict(row), self._snapshot(group_id, identity_snapshot))

    def clear_recent_random_history(self, group_id: str | int) -> None:
        with self._recent_lock:
            self._recent_random_ids.pop(str(group_id), None)

    def recent_random_count(self, group_id: str | int) -> int:
        return len(self._recent_ids(str(group_id)))

    def close(self) -> None:
        self._closed = True

    def count(self, group_id: str | int) -> int:
        self._require_available()
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM quotes WHERE group_id=?",
                (str(group_id),),
            ).fetchone()
        return row[0] if row else 0

    def get_by_seq(self, group_id: str | int, seq: int, *, identity_snapshot=None) -> dict | None:
        self._require_available()
        with closing(self._connect()) as conn:
            row = conn.execute(
                f"SELECT {_QUOTE_ROW_COLUMNS}"
                " FROM quotes WHERE group_id=? AND group_seq=?",
                (str(group_id), int(seq)),
            ).fetchone()
        if not row:
            return None
        return project(row, self._snapshot(group_id, identity_snapshot))

    def get_by_seq_with_count(
        self,
        group_id: str | int,
        seq: int,
        *,
        identity_snapshot: IdentitySnapshot | None = None,
    ) -> tuple[dict | None, int]:
        """线程安全独立连接读取单条语录与群总数。"""
        self._require_available()
        gid = str(group_id)
        snapshot = self._snapshot(group_id, identity_snapshot)
        with closing(self._connect()) as conn:
            row = conn.execute(
                f"SELECT {_QUOTE_ROW_COLUMNS} FROM quotes WHERE group_id=? AND group_seq=?",
                (gid, int(seq)),
            ).fetchone()
            total_row = conn.execute(
                "SELECT COUNT(*) AS c FROM quotes WHERE group_id=?",
                (gid,),
            ).fetchone()
        total = int(total_row["c"]) if total_row else 0
        return (project(row, snapshot) if row else None), total

    def search(
        self, group_id: str | int, keyword: str,
        offset: int = 0, limit: int = 50,
        identity_snapshot: IdentitySnapshot | None = None,
    ) -> tuple[list[dict], int]:
        self._require_available()
        snapshot = self._snapshot(group_id, identity_snapshot)
        matcher = RecordQuery(keyword, snapshot)
        result, total = [], 0
        with closing(self._connect()) as conn:
            rows = conn.execute(
                f"SELECT {_QUOTE_ROW_COLUMNS} FROM quotes WHERE group_id=? ORDER BY id DESC",
                (str(group_id),),
            )
            for row in rows:
                if matcher.matches(dict(row)):
                    if offset <= total < offset + limit:
                        result.append(project(row, snapshot))
                    total += 1
        return result, total

    def search_by_sender(
        self, group_id: str | int, *,
        user_ids: Sequence[str | int] = (),
        name_pattern: str = "",
        offset: int = 0, limit: int = 50,
        identity_snapshot: IdentitySnapshot | None = None,
    ) -> tuple[list[dict], int]:
        """按发言人检索：精确 QQ 号匹配与名称模糊匹配可组合，均为空时返回空。"""
        self._require_available()
        gid = str(group_id)
        ids = [str(u) for u in user_ids if str(u)]
        pattern = f"%{name_pattern}%" if name_pattern else ""
        if not ids and not pattern:
            return [], 0

        conditions = []
        params: list[object] = [gid]
        if ids:
            placeholders = ",".join("?" for _ in ids)
            conditions.append(f"quoted_user_id IN ({placeholders})")
            params.extend(ids)
        if pattern:
            conditions.append("quoted_sender_name LIKE ?")
            params.append(pattern)
        where = f" WHERE group_id=? AND ({' OR '.join(conditions)})"

        with closing(self._connect()) as conn:
            rows = conn.execute(
                f"SELECT {_QUOTE_ROW_COLUMNS}"
                f" FROM quotes{where} ORDER BY id DESC LIMIT ? OFFSET ?",
                (*params, limit, offset),
            ).fetchall()
            total_row = conn.execute(
                f"SELECT COUNT(*) AS c FROM quotes{where}", params,
            ).fetchone()
        snapshot = self._snapshot(group_id, identity_snapshot)
        return [project(r, snapshot) for r in rows], int(total_row["c"]) if total_row else 0

    def search_filtered(
        self,
        group_id: str | int,
        *,
        keyword: str = "",
        user_ids: Sequence[str | int] = (),
        name_pattern: str = "",
        offset: int = 0,
        limit: int = 50,
        identity_snapshot: IdentitySnapshot | None = None,
    ) -> tuple[list[dict], int]:
        """组合过滤检索：支持关键词、发言人 QQ/名片及两者联合，线程安全独立连接。"""
        self._require_available()
        gid = str(group_id)
        safe_offset = max(0, int(offset))
        safe_limit = max(1, int(limit))
        kw = str(keyword or "").strip()
        ids = [str(u).strip() for u in user_ids if str(u).strip()]
        pattern = f"%{name_pattern.strip()}%" if name_pattern and name_pattern.strip() else ""

        params: list[object] = [gid]
        where = " WHERE group_id=?"
        sender_conds: list[str] = []
        if ids:
            placeholders = ",".join("?" for _ in ids)
            sender_conds.append(f"quoted_user_id IN ({placeholders})")
            params.extend(ids)
        if pattern:
            sender_conds.append("quoted_sender_name LIKE ?")
            params.append(pattern)
        if sender_conds:
            where += f" AND ({' OR '.join(sender_conds)})"

        snapshot = self._snapshot(group_id, identity_snapshot)
        with closing(self._connect()) as conn:
            if not kw:
                rows = conn.execute(
                    f"SELECT {_QUOTE_ROW_COLUMNS} FROM quotes{where} "
                    "ORDER BY id DESC LIMIT ? OFFSET ?",
                    (*params, safe_limit, safe_offset),
                ).fetchall()
                total_row = conn.execute(
                    f"SELECT COUNT(*) AS c FROM quotes{where}",
                    params,
                ).fetchone()
                return (
                    [project(r, snapshot) for r in rows],
                    int(total_row["c"]) if total_row else 0,
                )

            matcher = RecordQuery(kw, snapshot)
            result: list[dict] = []
            total = 0
            cursor = conn.execute(
                f"SELECT {_QUOTE_ROW_COLUMNS} FROM quotes{where} ORDER BY id DESC",
                params,
            )
            for row in cursor:
                if matcher.matches(dict(row)):
                    if safe_offset <= total < safe_offset + safe_limit:
                        result.append(project(row, snapshot))
                    total += 1
            return result, total

    def delete(self, quote_id: int) -> bool:
        self._require_available()
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                "DELETE FROM quotes WHERE id=?",
                (int(quote_id),),
            )
            conn.commit()
            return cur.rowcount > 0

    def list_quotes(
        self, group_id: str | int,
        offset: int = 0, limit: int = 50, keyword: str = "",
        *, identity_snapshot: IdentitySnapshot | None = None,
    ) -> tuple[list[dict], int]:
        self._require_available()
        gid = str(group_id)
        if keyword:
            return self.search(gid, keyword, offset, limit, identity_snapshot)
        with closing(self._connect()) as conn:
            rows = conn.execute(
                f"SELECT {_QUOTE_ROW_COLUMNS}"
                " FROM quotes WHERE group_id=?"
                " ORDER BY id DESC LIMIT ? OFFSET ?",
                (gid, limit, offset),
            ).fetchall()
            total_row = conn.execute(
                "SELECT COUNT(*) AS c FROM quotes WHERE group_id=?",
                (gid,),
            ).fetchone()
        snapshot = self._snapshot(group_id, identity_snapshot)
        return [project(r, snapshot) for r in rows], int(total_row["c"]) if total_row else 0

    def groups(self) -> list[dict]:
        self._require_available()
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT group_id, COUNT(*) AS count, MAX(id) AS latest_id"
                " FROM quotes GROUP BY group_id ORDER BY latest_id DESC"
            ).fetchall()
        return [{"group_id": r[0], "count": int(r[1])} for r in rows]
