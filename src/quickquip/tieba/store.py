from __future__ import annotations

import json
import logging
import random
import sqlite3
from collections import deque
from collections.abc import Iterable, Iterator
from contextlib import closing, contextmanager
from copy import deepcopy
from dataclasses import dataclass, field
from os.path import lexists
from pathlib import Path
from time import monotonic, sleep, time

from quickquip.tieba.config import normalize_forum_keyword, normalize_forum_keywords


logger = logging.getLogger(__name__)

_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS tieba_forums (
        forum_keyword TEXT PRIMARY KEY,
        last_sync_started_at REAL NOT NULL DEFAULT 0.0,
        last_sync_completed_at REAL NOT NULL DEFAULT 0.0,
        last_sync_status TEXT NOT NULL DEFAULT 'idle',
        last_error TEXT NOT NULL DEFAULT '',
        login_required INTEGER NOT NULL DEFAULT 0,
        recent_sent_ids_json TEXT NOT NULL DEFAULT '[]'
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS tieba_threads (
        forum_keyword TEXT NOT NULL,
        tid TEXT NOT NULL,
        title TEXT NOT NULL,
        thread_url TEXT NOT NULL,
        author_name TEXT NOT NULL DEFAULT '',
        main_post_text TEXT NOT NULL DEFAULT '',
        cover_image_url TEXT NOT NULL DEFAULT '',
        image_urls_json TEXT NOT NULL DEFAULT '[]',
        fetched_at REAL NOT NULL DEFAULT 0.0,
        last_seen_at REAL NOT NULL DEFAULT 0.0,
        is_deleted INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (forum_keyword, tid),
        FOREIGN KEY (forum_keyword) REFERENCES tieba_forums(forum_keyword) ON DELETE CASCADE
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_tieba_threads_sort
    ON tieba_threads (forum_keyword, last_seen_at DESC, fetched_at DESC, tid ASC)
    """,
)

_FORUM_FIELDS = (
    "last_sync_started_at",
    "last_sync_completed_at",
    "last_sync_status",
    "last_error",
    "login_required",
    "recent_sent_ids",
)


@dataclass(slots=True)
class TiebaThread:
    tid: str
    title: str
    thread_url: str
    forum_keyword: str = ""
    author_name: str = ""
    main_post_text: str = ""
    cover_image_url: str = ""
    image_urls: list[str] = field(default_factory=list)
    fetched_at: float = 0.0
    last_seen_at: float = 0.0
    is_deleted: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "tid": self.tid,
            "title": self.title,
            "thread_url": self.thread_url,
            "forum_keyword": self.forum_keyword,
            "author_name": self.author_name,
            "main_post_text": self.main_post_text,
            "cover_image_url": self.cover_image_url,
            "image_urls": list(self.image_urls),
            "fetched_at": self.fetched_at,
            "last_seen_at": self.last_seen_at,
            "is_deleted": self.is_deleted,
        }

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> "TiebaThread":
        return cls(
            tid=str(data.get("tid", "")).strip(),
            title=str(data.get("title", "")).strip(),
            thread_url=str(data.get("thread_url", "")).strip(),
            forum_keyword=normalize_forum_keyword(str(data.get("forum_keyword", ""))),
            author_name=str(data.get("author_name", "")).strip(),
            main_post_text=str(data.get("main_post_text", "")).strip(),
            cover_image_url=str(data.get("cover_image_url", "")).strip(),
            image_urls=[
                str(item).strip() for item in data.get("image_urls", []) if str(item).strip()
            ],
            fetched_at=float(data.get("fetched_at", 0.0) or 0.0),
            last_seen_at=float(data.get("last_seen_at", 0.0) or 0.0),
            is_deleted=bool(data.get("is_deleted", False)),
        )


@dataclass(slots=True)
class TiebaForumState:
    forum_keyword: str
    last_sync_started_at: float = 0.0
    last_sync_completed_at: float = 0.0
    last_sync_status: str = "idle"
    last_error: str = ""
    login_required: bool = False
    threads: dict[str, TiebaThread] = field(default_factory=dict)
    recent_sent_ids: deque[str] = field(default_factory=deque)

    def to_dict(self) -> dict[str, object]:
        return {
            "forum_keyword": self.forum_keyword,
            "last_sync_started_at": self.last_sync_started_at,
            "last_sync_completed_at": self.last_sync_completed_at,
            "last_sync_status": self.last_sync_status,
            "last_error": self.last_error,
            "login_required": self.login_required,
            "recent_sent_ids": list(self.recent_sent_ids),
            "threads": [thread.to_dict() for thread in self.threads.values()],
        }


class TiebaStore:
    def __init__(
        self,
        path: str | Path,
        *,
        max_threads: int = 300,
        recent_sent_limit: int = 30,
        legacy_json_path: str | Path | None = None,
    ):
        self.path = Path(path)
        self.legacy_json_path = Path(legacy_json_path) if legacy_json_path is not None else None
        if self.legacy_json_path is None and self.path.name != "pool.json":
            self.legacy_json_path = self.path.with_name("pool.json")
        self.max_threads = max_threads
        self.recent_sent_limit = recent_sent_limit
        self.forums: dict[str, TiebaForumState] = {}
        self._saved_forums: dict[str, TiebaForumState] = {}

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout = 5000")
            # Concurrent first opens can collide during the switch to WAL before SQLite
            # invokes its busy handler.
            deadline = monotonic() + 5
            while True:
                try:
                    conn.execute("PRAGMA journal_mode = WAL").fetchone()
                    break
                except sqlite3.OperationalError as exc:
                    if exc.sqlite_errorcode != sqlite3.SQLITE_BUSY or monotonic() >= deadline:
                        raise
                    sleep(0.01)
            conn.execute("PRAGMA synchronous = NORMAL")
            conn.execute("PRAGMA foreign_keys = ON")
            self._initialize(conn)
            yield conn

    def _initialize(self, conn: sqlite3.Connection) -> None:
        if conn.execute("PRAGMA user_version").fetchone()[0] != 0:
            return
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute("PRAGMA user_version").fetchone()[0] != 0:
                return
            for statement in _SCHEMA:
                conn.execute(statement)
            migrated = self._migrate_legacy(conn)
            conn.execute("PRAGMA user_version = 1")
        if migrated:
            self._archive_legacy(migrated)

    def _migrate_legacy(self, conn: sqlite3.Connection) -> Path | None:
        path = self.legacy_json_path
        if path is None or conn.execute("SELECT 1 FROM tieba_forums LIMIT 1").fetchone():
            return None
        try:
            if not path.is_file():
                return None
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("expected a JSON object")
            if isinstance(data.get("forums"), list):
                entries = data["forums"]
            elif "forum_keyword" in data:
                entries = [data]
            else:
                raise ValueError("expected a forum or a list of forums")

            states: dict[str, TiebaForumState] = {}
            for entry in entries:
                if isinstance(entry, dict):
                    state = self._parse_legacy_forum(entry)
                    if state is not None:
                        states[state.forum_keyword] = state
        except (OSError, ValueError, TypeError, OverflowError, RecursionError) as exc:
            logger.warning("Could not migrate legacy Tieba pool %s: %s", path, exc)
            return None

        for state in states.values():
            self._upsert_forum(conn, state)
            self._write_threads(conn, state, {})
        return path

    @staticmethod
    def _archive_legacy(path: Path) -> None:
        backup = path.with_name(f"{path.name}.migrated")
        suffix = 1
        while lexists(backup):
            backup = path.with_name(f"{path.name}.migrated.{suffix}")
            suffix += 1
        try:
            path.rename(backup)
        except OSError as exc:
            logger.warning("Could not archive migrated Tieba pool %s: %s", path, exc)

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            yield conn

    def _looks_valid_thread(self, thread: TiebaThread) -> bool:
        title = thread.title.strip()
        content = thread.main_post_text.strip()
        if not thread.tid or not thread.thread_url or not title:
            return False
        if title.endswith("-百度贴吧"):
            return False
        noisy_markers = [
            "我常逛的吧",
            "我关注的吧",
            "展开全部",
            "首页 我的",
            "搬石 吧 发贴",
        ]
        if any(marker in content for marker in noisy_markers):
            return False
        return True

    def _sort_key(self, thread: TiebaThread) -> tuple[float, float, str, str]:
        return (-thread.last_seen_at, -thread.fetched_at, thread.forum_keyword, thread.tid)

    def _new_recent_sent_ids(self, values: Iterable[str] | None = None) -> deque[str]:
        normalized = [str(item).strip() for item in values or [] if str(item).strip()]
        return deque(normalized, maxlen=self.recent_sent_limit)

    def _ensure_state(self, conn: sqlite3.Connection, forum_keyword: str) -> TiebaForumState:
        normalized = normalize_forum_keyword(forum_keyword)
        if not normalized:
            raise ValueError("forum_keyword cannot be empty")
        return self._read_states(conn, (normalized,)).get(normalized) or TiebaForumState(
            forum_keyword=normalized,
            recent_sent_ids=self._new_recent_sent_ids(),
        )

    def get_forum_state(self, forum_keyword: str) -> TiebaForumState | None:
        keyword = normalize_forum_keyword(forum_keyword)
        state = self._snapshot((keyword,)).get(keyword)
        if state is not None:
            if state == self._saved_forums.get(keyword) and keyword in self.forums:
                return self.forums[keyword]
            self._remember(state)
        return state

    def list_forum_keywords(self) -> list[str]:
        if not self.path.exists():
            return []
        with self._connect() as conn:
            rows = conn.execute("SELECT forum_keyword FROM tieba_forums ORDER BY forum_keyword")
            return [row[0] for row in rows]

    def set_recent_sent_limit(self, recent_sent_limit: int) -> None:
        self.recent_sent_limit = max(1, recent_sent_limit)
        for state in self.forums.values():
            state.recent_sent_ids = self._new_recent_sent_ids(state.recent_sent_ids)

    def _prune_threads(self, state: TiebaForumState) -> None:
        if len(state.threads) <= self.max_threads:
            return
        sorted_threads = sorted(state.threads.values(), key=self._sort_key)
        state.threads = {thread.tid: thread for thread in sorted_threads[: self.max_threads]}

    def _parse_legacy_forum(self, data: dict[str, object]) -> TiebaForumState | None:
        forum_keyword = normalize_forum_keyword(str(data.get("forum_keyword", "")))
        if not forum_keyword:
            return None

        state = TiebaForumState(
            forum_keyword=forum_keyword,
            last_sync_started_at=float(data.get("last_sync_started_at", 0.0) or 0.0),
            last_sync_completed_at=float(data.get("last_sync_completed_at", 0.0) or 0.0),
            last_sync_status=str(data.get("last_sync_status", "idle") or "idle").strip(),
            last_error=str(data.get("last_error", "")).strip(),
            login_required=bool(data.get("login_required", False)),
            recent_sent_ids=self._new_recent_sent_ids(data.get("recent_sent_ids", [])),
        )

        for item in data.get("threads", []):
            if not isinstance(item, dict):
                continue
            thread = TiebaThread.from_dict(item)
            if self._looks_valid_thread(thread):
                thread.forum_keyword = forum_keyword
                state.threads[thread.tid] = thread

        self._prune_threads(state)
        # Reject non-finite numbers and unpaired surrogates before inserting any rows.
        json.dumps(state.to_dict(), ensure_ascii=False, allow_nan=False).encode("utf-8")
        return state

    def _read_states(
        self, conn: sqlite3.Connection, keywords: tuple[str, ...] | None = None
    ) -> dict[str, TiebaForumState]:
        where = ""
        if keywords is not None:
            placeholders = ", ".join("?" for _ in keywords)
            where = f" WHERE forum_keyword IN ({placeholders})"
        states = {
            row["forum_keyword"]: TiebaForumState(
                forum_keyword=row["forum_keyword"],
                last_sync_started_at=row["last_sync_started_at"],
                last_sync_completed_at=row["last_sync_completed_at"],
                last_sync_status=row["last_sync_status"],
                last_error=row["last_error"],
                login_required=bool(row["login_required"]),
                recent_sent_ids=self._new_recent_sent_ids(json.loads(row["recent_sent_ids_json"])),
            )
            for row in conn.execute("SELECT * FROM tieba_forums" + where, keywords or ())
        }
        for row in conn.execute("SELECT * FROM tieba_threads" + where, keywords or ()):
            thread = TiebaThread(
                tid=row["tid"],
                title=row["title"],
                thread_url=row["thread_url"],
                forum_keyword=row["forum_keyword"],
                author_name=row["author_name"],
                main_post_text=row["main_post_text"],
                cover_image_url=row["cover_image_url"],
                image_urls=json.loads(row["image_urls_json"]),
                fetched_at=row["fetched_at"],
                last_seen_at=row["last_seen_at"],
                is_deleted=bool(row["is_deleted"]),
            )
            states[thread.forum_keyword].threads[thread.tid] = thread
        return states

    def _snapshot(self, keywords: tuple[str, ...] | None = None) -> dict[str, TiebaForumState]:
        if keywords == () or not self.path.exists():
            return {}
        with self._connect() as conn, conn:
            conn.execute("BEGIN")
            return self._read_states(conn, keywords)

    @staticmethod
    def _upsert_forum(conn: sqlite3.Connection, state: TiebaForumState) -> None:
        conn.execute(
            """
            INSERT INTO tieba_forums (
                forum_keyword, last_sync_started_at, last_sync_completed_at,
                last_sync_status, last_error, login_required, recent_sent_ids_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (forum_keyword) DO UPDATE SET
                last_sync_started_at = excluded.last_sync_started_at,
                last_sync_completed_at = excluded.last_sync_completed_at,
                last_sync_status = excluded.last_sync_status,
                last_error = excluded.last_error,
                login_required = excluded.login_required
            """,
            (
                state.forum_keyword,
                state.last_sync_started_at,
                state.last_sync_completed_at,
                state.last_sync_status,
                state.last_error,
                state.login_required,
                json.dumps(list(state.recent_sent_ids), ensure_ascii=False),
            ),
        )

    @staticmethod
    def _write_recent_sent_ids(conn: sqlite3.Connection, state: TiebaForumState) -> None:
        conn.execute(
            "UPDATE tieba_forums SET recent_sent_ids_json = ? WHERE forum_keyword = ?",
            (json.dumps(list(state.recent_sent_ids), ensure_ascii=False), state.forum_keyword),
        )

    @staticmethod
    def _write_threads(
        conn: sqlite3.Connection,
        state: TiebaForumState,
        previous_threads: dict[str, TiebaThread],
    ) -> None:
        conn.executemany(
            "DELETE FROM tieba_threads WHERE forum_keyword = ? AND tid = ?",
            ((state.forum_keyword, tid) for tid in previous_threads.keys() - state.threads.keys()),
        )
        conn.executemany(
            """
            INSERT INTO tieba_threads (
                forum_keyword, tid, title, thread_url, author_name, main_post_text,
                cover_image_url, image_urls_json, fetched_at, last_seen_at, is_deleted
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (forum_keyword, tid) DO UPDATE SET
                title = excluded.title,
                thread_url = excluded.thread_url,
                author_name = excluded.author_name,
                main_post_text = excluded.main_post_text,
                cover_image_url = excluded.cover_image_url,
                image_urls_json = excluded.image_urls_json,
                fetched_at = excluded.fetched_at,
                last_seen_at = excluded.last_seen_at,
                is_deleted = excluded.is_deleted
            """,
            (
                (
                    state.forum_keyword,
                    thread.tid,
                    thread.title,
                    thread.thread_url,
                    thread.author_name,
                    thread.main_post_text,
                    thread.cover_image_url,
                    json.dumps(thread.image_urls, ensure_ascii=False),
                    thread.fetched_at,
                    thread.last_seen_at,
                    thread.is_deleted,
                )
                for tid, thread in state.threads.items()
                if thread != previous_threads.get(tid)
            ),
        )

    def _remember(self, state: TiebaForumState) -> None:
        self.forums[state.forum_keyword] = state
        self._saved_forums[state.forum_keyword] = deepcopy(state)

    def load(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn, conn:
            conn.execute("BEGIN")
            self.forums = self._read_states(conn)
        self._saved_forums = deepcopy(self.forums)

    def save(self) -> None:
        """Apply edits to the in-memory forum states to the latest committed rows."""
        saved: list[TiebaForumState] = []
        with self._write() as conn:
            for state in self.forums.values():
                keyword = state.forum_keyword
                baseline = self._saved_forums.get(keyword)
                if state == baseline:
                    continue
                current = self._read_states(conn, (keyword,)).get(keyword)
                if current is None:
                    current = TiebaForumState(
                        forum_keyword=keyword, recent_sent_ids=self._new_recent_sent_ids()
                    )
                previous_threads = current.threads.copy()
                for name in _FORUM_FIELDS:
                    value = getattr(state, name)
                    if baseline is None or value != getattr(baseline, name):
                        setattr(current, name, value)
                if baseline is not None:
                    for tid in baseline.threads.keys() - state.threads.keys():
                        current.threads.pop(tid, None)
                for tid, thread in state.threads.items():
                    if baseline is None or thread != baseline.threads.get(tid):
                        current.threads[tid] = thread
                self._upsert_forum(conn, current)
                if baseline is None or state.recent_sent_ids != baseline.recent_sent_ids:
                    self._write_recent_sent_ids(conn, current)
                self._write_threads(conn, current, previous_threads)
                saved.append(current)
        for state in saved:
            self._remember(state)

    def record_sync_started(self, forum_keyword: str, *, started_at: float | None = None) -> None:
        with self._write() as conn:
            state = self._ensure_state(conn, forum_keyword)
            state.last_sync_started_at = time() if started_at is None else started_at
            state.last_sync_status = "running"
            state.last_error = ""
            self._upsert_forum(conn, state)
        self._remember(state)

    def record_sync_success(
        self,
        forum_keyword: str,
        threads: list[TiebaThread],
        *,
        completed_at: float | None = None,
    ) -> int:
        with self._write() as conn:
            state = self._ensure_state(conn, forum_keyword)
            previous_threads = state.threads.copy()
            current_ts = time() if completed_at is None else completed_at
            updated = self._merge_threads(state, threads, current_ts)
            state.last_sync_completed_at = current_ts
            state.last_sync_status = "ok"
            state.last_error = ""
            state.login_required = False
            self._upsert_forum(conn, state)
            self._write_threads(conn, state, previous_threads)
        self._remember(state)
        return updated

    def _merge_threads(
        self, state: TiebaForumState, threads: list[TiebaThread], current_ts: float
    ) -> int:
        updated = 0
        normalized_forum = state.forum_keyword
        for thread in threads:
            if not thread.tid or not thread.thread_url or not thread.title:
                continue
            existing = state.threads.get(thread.tid)
            if existing is None:
                merged = thread
            else:
                merged = TiebaThread(
                    tid=thread.tid,
                    title=thread.title or existing.title,
                    thread_url=thread.thread_url or existing.thread_url,
                    forum_keyword=normalized_forum,
                    author_name=thread.author_name or existing.author_name,
                    main_post_text=thread.main_post_text or existing.main_post_text,
                    cover_image_url=thread.cover_image_url or existing.cover_image_url,
                    image_urls=thread.image_urls or existing.image_urls,
                    fetched_at=thread.fetched_at or current_ts,
                    last_seen_at=current_ts,
                    is_deleted=thread.is_deleted,
                )
            merged.forum_keyword = normalized_forum
            merged.last_seen_at = current_ts
            if not merged.fetched_at:
                merged.fetched_at = current_ts
            state.threads[thread.tid] = merged
            updated += 1

        state.threads = {
            tid: thread
            for tid, thread in state.threads.items()
            if self._looks_valid_thread(thread)
        }
        self._prune_threads(state)
        return updated

    def record_sync_failure(
        self,
        forum_keyword: str,
        message: str,
        *,
        login_required: bool = False,
        failed_at: float | None = None,
    ) -> None:
        with self._write() as conn:
            state = self._ensure_state(conn, forum_keyword)
            state.last_sync_completed_at = time() if failed_at is None else failed_at
            state.last_sync_status = "login_required" if login_required else "error"
            state.last_error = message.strip()
            state.login_required = login_required
            self._upsert_forum(conn, state)
        self._remember(state)

    def clear_login_required(self, forum_keywords: Iterable[str]) -> None:
        """Clear login flags after a successful interactive login."""
        keywords = normalize_forum_keywords(forum_keywords)
        if not keywords:
            return
        with self._write() as conn:
            conn.executemany(
                """
                UPDATE tieba_forums SET
                    login_required = 0,
                    last_error = CASE WHEN last_sync_status = 'login_required' THEN ''
                                      ELSE last_error END
                WHERE forum_keyword = ?
                """,
                ((keyword,) for keyword in keywords),
            )

    def _selected_states(
        self, forum_keywords: Iterable[str] | None = None
    ) -> list[TiebaForumState]:
        if forum_keywords is None:
            return list(self._snapshot().values())
        keywords = normalize_forum_keywords(forum_keywords)
        states = self._snapshot(keywords)
        return [states[keyword] for keyword in keywords if keyword in states]

    def count(self, forum_keywords: Iterable[str] | None = None) -> int:
        return sum(len(state.threads) for state in self._selected_states(forum_keywords))

    def list_threads(self, forum_keywords: Iterable[str] | None = None) -> list[TiebaThread]:
        items: list[TiebaThread] = []
        for state in self._selected_states(forum_keywords):
            items.extend(state.threads.values())
        return sorted(items, key=self._sort_key)

    def any_login_required(self, forum_keywords: Iterable[str] | None = None) -> bool:
        return any(state.login_required for state in self._selected_states(forum_keywords))

    def choose_random_thread(
        self,
        *,
        forum_keywords: Iterable[str] | None = None,
        prefer_images: bool = True,
        avoid_recent: int = 10,
    ) -> TiebaThread | None:
        available: list[TiebaThread] = []
        for state in self._selected_states(forum_keywords):
            items = [
                thread
                for thread in state.threads.values()
                if not thread.is_deleted and self._looks_valid_thread(thread)
            ]
            if not items:
                continue

            recent_blocklist = (
                set(list(state.recent_sent_ids)[-avoid_recent:]) if avoid_recent > 0 else set()
            )
            filtered = [thread for thread in items if thread.tid not in recent_blocklist]
            available.extend(filtered or items)

        if not available:
            return None

        if prefer_images:
            with_image = [
                thread
                for thread in available
                if thread.cover_image_url or thread.image_urls
            ]
            if with_image:
                available = with_image

        return random.choice(available) if available else None

    def mark_sent(self, tid: str, forum_keyword: str | None = None) -> None:
        normalized_tid = tid.strip()
        if not normalized_tid:
            return

        with self._write() as conn:
            if forum_keyword:
                keyword = normalize_forum_keyword(forum_keyword)
            else:
                row = conn.execute(
                    "SELECT forum_keyword FROM tieba_threads WHERE tid = ? "
                    "ORDER BY forum_keyword LIMIT 1",
                    (normalized_tid,),
                ).fetchone()
                if row is None:
                    return
                keyword = row[0]
            state = self._read_states(conn, (keyword,)).get(keyword)
            if state is None:
                return
            state.recent_sent_ids.append(normalized_tid)
            self._write_recent_sent_ids(conn, state)
        self._remember(state)
