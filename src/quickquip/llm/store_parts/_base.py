"""LLMStore 基础设施：模块级工具函数 + _StoreBase（连接/schema/守卫）。

各域 mixin（ConversationStoreMixin 等）依赖 _StoreBase 提供的：
- ``self._connect()``：获取 sqlite3 连接
- ``self._unavailable``：数据库不可用守卫（各 mixin 方法开头检查）
- ``self._safe_load_tags()``：tags_json 反序列化
"""

from __future__ import annotations

from quickquip.common.identity_sources import IdentityRepository, identities
from quickquip.llm.scope_types import GroupSettingsOverride as GroupSettingsOverride

import json
import logging
import re
from threading import RLock
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)

_SQLITE_BUSY_TIMEOUT_MS = 10_000
_SQLITE_BUSY_RETRY_DELAY_SECONDS = 0.1
_SQLITE_BUSY_RETRY_ATTEMPTS = 100
_SQLITE_RETRYABLE_LOCK_CODES = {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _build_query_tokens(query: str) -> list[str]:
    normalized = query.strip()
    if not normalized:
        return []

    tokens: list[str] = []
    seen: set[str] = set()

    def _push(token: str) -> None:
        token = token.strip()
        if len(token) < 2 or token in seen:
            return
        seen.add(token)
        tokens.append(token)

    for part in re.findall(r"[A-Za-z0-9_]+", normalized):
        _push(part.lower())

    for part in re.findall(r"[\u4e00-\u9fff]+", normalized):
        _push(part)
        if len(part) >= 2:
            _push(part[:2])
            _push(part[-2:])
        if len(part) >= 4:
            for index in range(len(part) - 1):
                _push(part[index:index + 2])

    return tokens[:12]




class _StoreBase:
    """LLMStore 的基础设施层：连接管理、schema 初始化、不可用守卫。

    各域 mixin 通过 ``self._connect()`` / ``self._unavailable`` / ``self._safe_load_tags()``
    访问这些能力，MRO 中 _StoreBase 必须排在域 mixin 之前。
    """

    def __init__(self, path: str | Path, *, identity_repository: IdentityRepository = identities):
        self.identity_repository = identity_repository
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._unavailable = False
        self._publication_readers_lock = RLock()
        self._publication_readers: dict[str, dict[object, tuple[int, int]]] = {}
        # epoch_events 过期清理的按日节流标记（EpochEventsStoreMixin 使用）
        self._epoch_events_cleanup_date: str | None = None
        try:
            self._ensure_schema()
            self._ensure_agent_schema()
            from quickquip.common.record_storage import migrate
            with self._connect() as conn:
                migrate(conn, "memories")
                from quickquip.llm.store_parts.memory_schema import migrate_memory_entries
                migrate_memory_entries(conn)
        except sqlite3.Error as exc:
            logger.error("LLMStore 数据库初始化失败 (%s)：%s", self.path, exc)
            self._unavailable = True

    @staticmethod
    def _safe_load_tags(tags_json: str | None) -> list[str]:
        if not tags_json:
            return []
        try:
            tags = json.loads(tags_json)
            if isinstance(tags, list):
                return tags
            return []
        except json.JSONDecodeError:
            logger.warning("记忆库中存在损坏的 tags_json，已回退为空列表")
            return []

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=_SQLITE_BUSY_TIMEOUT_MS / 1000)
        conn.row_factory = sqlite3.Row
        # WAL：bot 高频写与 web 只读并发下，回滚日志会让读侧在写事务期间整段
        # locked（纪元看板窗口读取即受害者）；WAL 读写互不阻塞。journal_mode
        # 切换本身可能撞锁，busy_timeout=0 + 有限重试与 usage_store/trace 同款。
        try:
            conn.execute("PRAGMA busy_timeout=0")
            for attempt in range(_SQLITE_BUSY_RETRY_ATTEMPTS):
                try:
                    conn.execute("PRAGMA journal_mode=WAL")
                    break
                except sqlite3.OperationalError as error:
                    error_code = getattr(error, "sqlite_errorcode", None)
                    if (
                        error_code is None
                        or error_code & 0xFF not in _SQLITE_RETRYABLE_LOCK_CODES
                        or attempt == _SQLITE_BUSY_RETRY_ATTEMPTS - 1
                    ):
                        raise
                    time.sleep(_SQLITE_BUSY_RETRY_DELAY_SECONDS)
            conn.execute(f"PRAGMA busy_timeout={_SQLITE_BUSY_TIMEOUT_MS}")
            conn.execute("PRAGMA synchronous=NORMAL")
        except Exception:
            conn.close()
            raise
        # agent 领域侧表使用 FK 级联（§4.2）；所有领域连接统一开启，
        # 不依赖某个连接碰巧启用。
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _ensure_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS conversation_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    group_id TEXT NOT NULL,
                    user_id TEXT,
                    sender_name TEXT,
                    canonical_name TEXT,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_conversation_group_id
                ON conversation_messages(group_id, id);

                CREATE TABLE IF NOT EXISTS memories (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    group_id TEXT NOT NULL,
                    user_id TEXT,
                    scope TEXT NOT NULL,
                    content TEXT NOT NULL,
                    tags_json TEXT NOT NULL DEFAULT '[]',
                    source TEXT NOT NULL DEFAULT 'manual',
                    confidence REAL NOT NULL DEFAULT 1.0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_memories_group_id
                ON memories(group_id, id);

                CREATE TABLE IF NOT EXISTS session_archives (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id         TEXT NOT NULL,
                    archive_number  INTEGER NOT NULL,
                    persona_id      TEXT,
                    preset          TEXT,
                    message_count   INTEGER NOT NULL DEFAULT 0,
                    created_at      TEXT NOT NULL,
                    ended_at        TEXT NOT NULL
                );

                CREATE UNIQUE INDEX IF NOT EXISTS idx_session_archives_user_number
                ON session_archives(user_id, archive_number);

                CREATE TABLE IF NOT EXISTS epoch_events (
                    id             INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts             TEXT NOT NULL,
                    scope_key      TEXT NOT NULL,
                    provider_id    TEXT NOT NULL,
                    model          TEXT NOT NULL,
                    reason         TEXT NOT NULL,
                    old_anchor_id  INTEGER NOT NULL,
                    new_anchor_id  INTEGER,
                    epoch_tokens   INTEGER,
                    evicted_rows   INTEGER,
                    evicted_tokens INTEGER
                );

                CREATE INDEX IF NOT EXISTS idx_epoch_events_scope
                ON epoch_events(scope_key, id);

                CREATE TABLE IF NOT EXISTS group_history_flags (
                    group_id   TEXT PRIMARY KEY,
                    enabled    INTEGER NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS group_recalled_visibility_flags (
                    group_id   TEXT PRIMARY KEY,
                    enabled    INTEGER NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            # Serialize column discovery and ALTER for concurrent Bot/Web upgrades.
            # executescript above must finish before acquiring this transaction.
            conn.execute("BEGIN IMMEDIATE")
            conversation_columns = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(conversation_messages)").fetchall()
            }
            if "sender_name" not in conversation_columns:
                conn.execute("ALTER TABLE conversation_messages ADD COLUMN sender_name TEXT")
            if "sender_role" not in conversation_columns:
                conn.execute("ALTER TABLE conversation_messages ADD COLUMN "
                             "sender_role TEXT NOT NULL DEFAULT 'unknown'")
            if "canonical_name" not in conversation_columns:
                conn.execute("ALTER TABLE conversation_messages ADD COLUMN canonical_name TEXT")
            if "message_id" not in conversation_columns:
                conn.execute("ALTER TABLE conversation_messages ADD COLUMN message_id TEXT")
            if "raw_content" not in conversation_columns:
                conn.execute("ALTER TABLE conversation_messages ADD COLUMN raw_content TEXT")

            epoch_event_columns = {row["name"] for row in conn.execute(
                "PRAGMA table_info(epoch_events)"
            )}
            for column in ("old_floor_seq", "new_floor_seq"):
                if column not in epoch_event_columns:
                    conn.execute(f"ALTER TABLE epoch_events ADD COLUMN {column} INTEGER")

    # ── 群历史开关（#72）：群级启用状态存运行库，None 继承全局配置 ──

    def get_group_history_flag(self, group_id: int | str) -> bool | None:
        """True/False = 群显式开关；None = 无记录，继承 [group_history].enabled。"""
        if self._unavailable:
            return None
        try:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT enabled FROM group_history_flags WHERE group_id = ?",
                    (str(group_id),),
                ).fetchone()
            return None if row is None else bool(row["enabled"])
        except sqlite3.Error:
            return None

    def set_group_history_flag(self, group_id: int | str, enabled: bool | None) -> None:
        """写群级开关；None 删除记录回到继承全局。"""
        if self._unavailable:
            raise RuntimeError("LLMStore 数据库不可用")
        key = str(group_id)
        with self._connect() as conn:
            if enabled is None:
                conn.execute("DELETE FROM group_history_flags WHERE group_id = ?", (key,))
                return
            conn.execute(
                """
                INSERT INTO group_history_flags (group_id, enabled, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(group_id) DO UPDATE SET
                    enabled = excluded.enabled, updated_at = excluded.updated_at
                """,
                (key, 1 if enabled else 0, _utc_now()),
            )

    def list_group_history_flags(self) -> dict[str, bool]:
        """全部群级显式开关（Web Admin 列表合并用）；库不可用返回空。"""
        if self._unavailable:
            return {}
        try:
            with self._connect() as conn:
                rows = conn.execute(
                    "SELECT group_id, enabled FROM group_history_flags"
                ).fetchall()
            return {row["group_id"]: bool(row["enabled"]) for row in rows}
        except sqlite3.Error:
            return {}

    # ── 已撤回消息归档可见性开关：None 继承 [group_history].recalled_visible_to_llm ──

    def get_group_recalled_visibility_flag(self, group_id: int | str) -> bool | None:
        if self._unavailable:
            return None
        try:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT enabled FROM group_recalled_visibility_flags WHERE group_id = ?",
                    (str(group_id),),
                ).fetchone()
            return None if row is None else bool(row["enabled"])
        except sqlite3.Error:
            return None

    def set_group_recalled_visibility_flag(
        self, group_id: int | str, enabled: bool | None
    ) -> None:
        if self._unavailable:
            raise RuntimeError("LLMStore 数据库不可用")
        key = str(group_id)
        with self._connect() as conn:
            if enabled is None:
                conn.execute(
                    "DELETE FROM group_recalled_visibility_flags WHERE group_id = ?",
                    (key,),
                )
                return
            conn.execute(
                """
                INSERT INTO group_recalled_visibility_flags (group_id, enabled, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(group_id) DO UPDATE SET
                    enabled = excluded.enabled, updated_at = excluded.updated_at
                """,
                (key, 1 if enabled else 0, _utc_now()),
            )

    def list_group_recalled_visibility_flags(self) -> dict[str, bool]:
        if self._unavailable:
            return {}
        try:
            with self._connect() as conn:
                rows = conn.execute(
                    "SELECT group_id, enabled FROM group_recalled_visibility_flags"
                ).fetchall()
            return {row["group_id"]: bool(row["enabled"]) for row in rows}
        except sqlite3.Error:
            return {}
