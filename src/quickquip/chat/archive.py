"""聊天记录归档与序列化器（1.15.2 A 线）。

定位：完全忠于原文的群聊消息归档。归档一次、多处消费——日报、词云、
早午晚报、周/月报与未来的年度报告都从同一份归档读取序列化视图。

保真契约：
- 归档层只忠实存档，不做任何清洗；清洗策略属于各消费侧
  （词云剥占位/@提及、日报加时间戳与发言人前缀等）。
- 多媒体不进任何消费管线：图片仅以 URL 列表与数量留档，
  正文中的 ``[图片]`` 占位符由渲染层既有规则产生。
- 永不删除：归档不设保留期，发布成功后也不清理（年度报告取数依赖）。

去重：``dedupe_key`` 唯一——运行时写入用 ``m:<message_id>``；历史回灌
等无 message_id 的来源用内容哈希。``INSERT OR IGNORE`` 使重复写入无害。

#72 扩展（附加式，旧消费者可忽略）：``archive_meta`` 存归档 UUID（来源
引用绑定它检测库替换）；``recalled_messages`` 撤回旁表按
``(group_id, message_id)`` 幂等记录群撤回，查询侧据此屏蔽正文。撤回可
先于消息本体入库；无 message_id 的旧回灌行无法关联撤回，属已知限制。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import threading
import uuid
from collections.abc import Iterable, Sequence
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from time import monotonic, time

from quickquip.common.fs_durability import durable_write
from quickquip.common.paths import CHAT_ARCHIVE_DB_PATH, CHAT_ARCHIVE_STATUS_JSON_PATH

logger = logging.getLogger(__name__)

CHAT_ARCHIVE_STATUS_SCHEMA = "quickquip.chat-archive-status/1"
_FAILURE_STATUS_FLUSH_INTERVAL_S = 5.0
_HEALTHY_STATUS_FLUSH_INTERVAL_S = 60.0


def _utc_now_iso() -> str:
    return datetime.now(tz=timezone.utc).isoformat(timespec="microseconds")


def _reject_json_constant(token: str) -> None:
    raise ValueError(f"invalid JSON constant: {token}")


def read_archive_status_file(
    status_path: str | Path = CHAT_ARCHIVE_STATUS_JSON_PATH,
) -> dict | None:
    """读取 Bot 进程落盘的归档写入健康快照；缺失或损坏时返回 None。"""
    path = Path(status_path)
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw, parse_constant=_reject_json_constant)
    except (
        FileNotFoundError,
        json.JSONDecodeError,
        UnicodeDecodeError,
        ValueError,
        RecursionError,
        OSError,
    ):
        return None
    if not isinstance(data, dict):
        return None
    write_degraded = data.get("write_degraded")
    if not isinstance(write_degraded, bool):
        return None
    normalized: dict = {"write_degraded": write_degraded}
    for counter_key in (
        "write_failures",
        "consecutive_write_failures",
        "recall_write_failures",
    ):
        if counter_key in data:
            val = data[counter_key]
            if not isinstance(val, int) or isinstance(val, bool) or val < 0:
                return None
            normalized[counter_key] = val
        else:
            normalized[counter_key] = 0
    for str_key in (
        "last_write_error",
        "last_write_error_at",
        "last_write_ok_at",
        "updated_at",
    ):
        val = data.get(str_key)
        if val is not None and not isinstance(val, str):
            return None
        normalized[str_key] = val
    pid = data.get("pid")
    if pid is not None and (not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0):
        return None
    normalized["pid"] = pid
    return normalized


class RecordResult(str, Enum):
    """一条归档写入的明确结果，供迁移与巡检区分失败和去重。"""

    INSERTED = "inserted"
    BACKFILLED = "backfilled"
    DUPLICATE = "duplicate"
    SKIPPED = "skipped"
    FAILED = "failed"


def format_archive_message_text(message: dict) -> str:
    """消费侧统一文本渲染：已撤回消息显式前置 ``[已撤回] `` 标记。"""
    text = str(message.get("text") or "")
    if message.get("recalled"):
        return f"[已撤回] {text}"
    return text


def _safe_group_id(group_id: int | str) -> str:
    """Filesystem-safe, digit-only group ID（对齐既有采集器防御）。"""
    s = str(group_id).strip()
    if not s.isdigit():
        raise ValueError(f"Invalid group_id (must be all digits): {group_id!r}")
    return s


class ChatArchive:
    """SQLite 聊天归档：append-only 写入，窗口/全量读取。

    热路径单条 insert（WAL + NORMAL 同步），失败只告警不阻断消息主链路
    （对齐被替换的 JSONL 采集器行为）。表结构仅 ``CREATE IF NOT EXISTS``，
    Bot 与 Web Admin 并发首启动无迁移竞态。
    """

    def __init__(
        self,
        db_path: str | Path = CHAT_ARCHIVE_DB_PATH,
        *,
        status_path: str | Path | None = None,
    ):
        self.db_path = Path(db_path)
        self.status_path = Path(status_path) if status_path is not None else None
        self._status_lock = threading.Lock()
        self._unavailable = False
        self._retry_init_after: float = 0.0
        self._dropped_since_unavailable = 0
        self._write_failures = 0
        self._consecutive_write_failures = 0
        # 撤回旁表写失败计数（#72 KHPilot NIT）：撤回屏蔽失效是隐私相关
        # 降级，静默不可观测不行——stats() 暴露给巡检。
        self._recall_write_failures = 0
        self._last_write_error: str | None = None
        self._last_write_error_at: str | None = None
        self._last_write_ok_at: str | None = None
        self._last_status_flush_monotonic: float = 0.0
        self._has_written_status = False
        self._status_write_warned = False
        self._archive_uuid: str = ""
        try:
            self._init_db()
        except sqlite3.Error as exc:
            logger.error("ChatArchive 数据库初始化失败 (%s)：%s", self.db_path, exc)
            with self._status_lock:
                self._unavailable = True
                self._last_write_error = str(exc)
                self._last_write_error_at = _utc_now_iso()
                self._flush_status_locked(monotonic())

    def enable_status_reporting(self, status_path: str | Path) -> None:
        """Bind Bot-owned persistent health reporting and flush any prior init failure."""
        with self._status_lock:
            self.status_path = Path(status_path)
            if self._unavailable or self._consecutive_write_failures > 0:
                self._flush_status_locked(monotonic())

    def _build_runtime_status_locked(self) -> dict:
        return {
            "schema": CHAT_ARCHIVE_STATUS_SCHEMA,
            "updated_at": _utc_now_iso(),
            "pid": os.getpid(),
            "db_path": str(self.db_path),
            "unavailable": self._unavailable,
            "write_degraded": self._unavailable or self._consecutive_write_failures > 0,
            "write_failures": self._write_failures,
            "consecutive_write_failures": self._consecutive_write_failures,
            "recall_write_failures": self._recall_write_failures,
            "dropped_since_unavailable": self._dropped_since_unavailable,
            "last_write_error": self._last_write_error,
            "last_write_error_at": self._last_write_error_at,
            "last_write_ok_at": self._last_write_ok_at,
        }

    def _flush_status_locked(self, now: float) -> None:
        if self.status_path is None:
            return
        payload = self._build_runtime_status_locked()
        encoded = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        try:
            durable_write(self.status_path, encoded, mode=0o644)
            self._last_status_flush_monotonic = now
            self._has_written_status = True
            self._status_write_warned = False
        except OSError as exc:
            if not self._status_write_warned:
                self._status_write_warned = True
                logger.warning(
                    "chat_archive: failed to write status file %s: %s",
                    self.status_path,
                    exc,
                )

    def _record_write_success(self) -> None:
        now = monotonic()
        with self._status_lock:
            was_degraded = self._consecutive_write_failures > 0
            self._consecutive_write_failures = 0
            self._last_write_ok_at = _utc_now_iso()
            should_flush = (
                was_degraded
                or not self._has_written_status
                or (now - self._last_status_flush_monotonic) >= _HEALTHY_STATUS_FLUSH_INTERVAL_S
            )
            if should_flush:
                self._flush_status_locked(now)

    def _record_write_failure(self, error_text: str, *, is_recall: bool = False) -> None:
        now = monotonic()
        with self._status_lock:
            was_healthy = self._consecutive_write_failures == 0
            error_changed = self._last_write_error != error_text
            if is_recall:
                self._recall_write_failures += 1
            else:
                self._write_failures += 1
            self._consecutive_write_failures += 1
            self._last_write_error = error_text
            self._last_write_error_at = _utc_now_iso()
            should_flush = (
                was_healthy
                or error_changed
                or not self._has_written_status
                or (now - self._last_status_flush_monotonic) >= _FAILURE_STATUS_FLUSH_INTERVAL_S
            )
            if should_flush:
                self._flush_status_locked(now)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        # synchronous 是每连接设置：必须在 _connect 里设，否则热路径每条
        # 消息都以缺省 FULL 同步提交（WAL 下每次 commit fsync + 关连接
        # checkpoint，实测毫秒级且阻塞事件循环）。busy_timeout 显式对齐
        # sqlite3 缺省 5s，供 backfill/巡检并发写时明确等待上限。
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    def _maybe_retry_init(self) -> None:
        """启动瞬间的初始化失败不做进程级永磁：按冷却惰性重试自愈。"""
        if not self._unavailable:
            return
        now = monotonic()
        if now < self._retry_init_after:
            return
        self._retry_init_after = now + 60.0
        try:
            self._init_db()
        except sqlite3.Error as exc:
            with self._status_lock:
                self._last_write_error = str(exc)
                self._last_write_error_at = _utc_now_iso()
                self._flush_status_locked(now)
            return
        logger.info("ChatArchive 数据库恢复可用（此前静默丢弃 %d 条消息）",
                    self._dropped_since_unavailable)
        with self._status_lock:
            self._unavailable = False
            self._dropped_since_unavailable = 0
            self._flush_status_locked(now)

    def _init_db(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = self._connect()
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS archive_messages (
                    id            INTEGER PRIMARY KEY AUTOINCREMENT,
                    group_id      TEXT NOT NULL,
                    ts            REAL NOT NULL,
                    user_id       TEXT,
                    sender_name   TEXT NOT NULL,
                    message_id    TEXT,
                    text          TEXT NOT NULL,
                    image_count   INTEGER NOT NULL DEFAULT 0,
                    image_urls    TEXT,
                    dedupe_key    TEXT NOT NULL UNIQUE,
                    created_at    TEXT NOT NULL
                )
            """)
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_archive_group_ts"
                " ON archive_messages(group_id, ts)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_archive_group_user_ts"
                " ON archive_messages(group_id, user_id, ts)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_archive_group_id"
                " ON archive_messages(group_id, id)"
            )
            conn.execute("""
                CREATE TABLE IF NOT EXISTS archive_meta (
                    key   TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS recalled_messages (
                    group_id    TEXT NOT NULL,
                    message_id  TEXT NOT NULL,
                    recalled_at REAL NOT NULL,
                    PRIMARY KEY (group_id, message_id)
                )
            """)
            self._archive_uuid = self._ensure_archive_uuid(conn)
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def _ensure_archive_uuid(conn: sqlite3.Connection) -> str:
        """首启动盖章持久归档 UUID；Bot 与 Web Admin 并发首启动时
        ``INSERT OR IGNORE`` + 回读使两端得到同一值。库整体替换后 UUID
        不同，来源引用据此明确失效。"""
        row = conn.execute(
            "SELECT value FROM archive_meta WHERE key = 'archive_uuid'"
        ).fetchone()
        if row is not None:
            return str(row["value"])
        conn.execute(
            "INSERT OR IGNORE INTO archive_meta (key, value) VALUES ('archive_uuid', ?)",
            (uuid.uuid4().hex,),
        )
        row = conn.execute(
            "SELECT value FROM archive_meta WHERE key = 'archive_uuid'"
        ).fetchone()
        assert row is not None  # INSERT OR IGNORE 后必有行
        return str(row["value"])

    @property
    def archive_uuid(self) -> str:
        """归档库的持久 UUID（不可用时为空串，引用编解码按无效处理）。"""
        return self._archive_uuid

    def read_archive_uuid(self) -> str:
        """直接从盘上 ``archive_meta`` 读取归档 UUID 并刷新内存缓存。"""
        if self._unavailable:
            self._maybe_retry_init()
            if self._unavailable:
                return ""
        conn: sqlite3.Connection | None = None
        try:
            conn = self._connect()
            row = conn.execute(
                "SELECT value FROM archive_meta WHERE key = 'archive_uuid'"
            ).fetchone()
            if row is None:
                return ""
            val = str(row["value"] or "").strip()
            if val:
                self._archive_uuid = val
            return val
        except sqlite3.Error as exc:
            logger.warning("chat_archive: failed to read archive_uuid: %s", exc)
            return ""
        finally:
            if conn is not None:
                conn.close()

    def read_group_head(self, group_id: int | str) -> tuple[str, int]:
        """单连接原子读取盘上 ``archive_uuid`` 与该群 ``COALESCE(MAX(id), 0)``。"""
        gid = _safe_group_id(group_id)
        if self._unavailable:
            self._maybe_retry_init()
            if self._unavailable:
                return "", 0
        conn: sqlite3.Connection | None = None
        try:
            conn = self._connect()
            conn.execute("BEGIN")
            meta_row = conn.execute(
                "SELECT value FROM archive_meta WHERE key = 'archive_uuid'"
            ).fetchone()
            current_uuid = str(meta_row["value"] or "").strip() if meta_row is not None else ""
            head_row = conn.execute(
                "SELECT COALESCE(MAX(id), 0) AS max_id"
                " FROM archive_messages WHERE group_id = ?",
                (gid,),
            ).fetchone()
            max_id = int(head_row["max_id"]) if head_row is not None else 0
            if current_uuid:
                self._archive_uuid = current_uuid
            return current_uuid, max_id
        except sqlite3.Error as exc:
            logger.warning("chat_archive: failed to read group head for %s: %s", gid, exc)
            return "", 0
        finally:
            if conn is not None:
                if conn.in_transaction:
                    conn.rollback()
                conn.close()

    def list_group_ids(self) -> list[str]:
        """轻量列出全部已归档群号（走 ``idx_archive_group_id`` 索引，无全表聚合）。"""
        if self._unavailable:
            self._maybe_retry_init()
            if self._unavailable:
                return []
        conn: sqlite3.Connection | None = None
        try:
            conn = self._connect()
            rows = conn.execute(
                "SELECT DISTINCT group_id FROM archive_messages ORDER BY group_id ASC"
            ).fetchall()
            return [str(r["group_id"]) for r in rows]
        except sqlite3.Error as exc:
            logger.warning("chat_archive: failed to list group ids: %s", exc)
            return []
        finally:
            if conn is not None:
                conn.close()

    def max_row_id_for_group(self, group_id: int | str) -> int:
        """返回指定群当前最大的归档行 ID（无记录返回 0）。"""
        gid = _safe_group_id(group_id)
        if self._unavailable:
            self._maybe_retry_init()
            if self._unavailable:
                return 0
        conn: sqlite3.Connection | None = None
        try:
            conn = self._connect()
            row = conn.execute(
                "SELECT COALESCE(MAX(id), 0) AS max_id"
                " FROM archive_messages WHERE group_id = ?",
                (gid,),
            ).fetchone()
            return int(row["max_id"]) if row is not None else 0
        except sqlite3.Error as exc:
            logger.warning("chat_archive: failed to read max row id for %s: %s", gid, exc)
            return 0
        finally:
            if conn is not None:
                conn.close()

    def group_latest_ts(self, group_id: int | str) -> float | None:
        """返回指定群最近一条消息的时间戳（走 ``idx_archive_group_ts`` 尾部单行）。"""
        gid = _safe_group_id(group_id)
        if self._unavailable:
            self._maybe_retry_init()
            if self._unavailable:
                return None
        conn: sqlite3.Connection | None = None
        try:
            conn = self._connect()
            row = conn.execute(
                "SELECT MAX(ts) AS latest_ts FROM archive_messages WHERE group_id = ?",
                (gid,),
            ).fetchone()
            if row is None or row["latest_ts"] is None:
                return None
            return float(row["latest_ts"])
        except sqlite3.Error as exc:
            logger.warning("chat_archive: failed to read latest ts for %s: %s", gid, exc)
            return None
        finally:
            if conn is not None:
                conn.close()

    @staticmethod
    def _row_to_detailed_message(row: sqlite3.Row) -> dict:
        recalled_at = row["recalled_at"] if "recalled_at" in row.keys() else None
        row_id = int(row["id"])
        return {
            "id": row_id,
            "row_id": row_id,
            "group_id": str(row["group_id"]),
            "sender": row["sender_name"],
            "sender_name": row["sender_name"],
            "text": row["text"],
            "ts": float(row["ts"]),
            "user_id": row["user_id"],
            "message_id": row["message_id"],
            "image_count": int(row["image_count"] or 0),
            "recalled": recalled_at is not None,
        }

    def fetch_incremental_window(
        self,
        group_id: int | str,
        after_row_id: int,
        *,
        limit: int,
        include_recalled: bool = False,
        max_row_id: int | None = None,
    ) -> list[dict]:
        """按 ``idx_archive_group_id`` 倒序取最新 ``limit`` 条增量消息，再按 ``id ASC`` 返回。"""
        gid = _safe_group_id(group_id)
        capped = int(limit)
        if capped <= 0:
            return []
        if self._unavailable:
            self._maybe_retry_init()
            if self._unavailable:
                return []
        recall_filter = "" if include_recalled else " AND r.message_id IS NULL"
        max_clause = " AND m.id <= ?" if max_row_id is not None else ""
        params: list[object] = [gid, int(after_row_id)]
        if max_row_id is not None:
            params.append(int(max_row_id))
        params.append(capped)
        conn: sqlite3.Connection | None = None
        try:
            conn = self._connect()
            rows = conn.execute(
                f"""
                SELECT m.*, r.recalled_at
                FROM archive_messages m
                LEFT JOIN recalled_messages r
                  ON r.group_id = m.group_id AND r.message_id = m.message_id
                WHERE m.group_id = ? AND m.id > ?{max_clause}{recall_filter}
                ORDER BY m.id DESC
                LIMIT ?
                """,
                tuple(params),
            ).fetchall()
            rows.reverse()
            return [self._row_to_detailed_message(row) for row in rows]
        except sqlite3.Error as exc:
            logger.warning(
                "chat_archive: failed to fetch incremental window for %s: %s", gid, exc
            )
            return []
        finally:
            if conn is not None:
                conn.close()

    def count_valid_messages_by_users(
        self,
        group_id: int | str,
        user_ids: Sequence[str],
        *,
        after_row_id: int = 0,
    ) -> dict[str, int]:
        """统计指定候选用户集合在本群 ``id > after_row_id`` 且未撤回的有效消息数。

        空候选集合直接返回 ``{}``，仅对候选 ``user_ids`` 精确聚合，避免全表扫描。
        """
        gid = _safe_group_id(group_id)
        uids = sorted({str(u).strip() for u in user_ids if str(u).strip()})
        if not uids:
            return {}
        if self._unavailable:
            self._maybe_retry_init()
            if self._unavailable:
                return {}
        floor_id = max(0, int(after_row_id or 0))
        counts: dict[str, int] = {uid: 0 for uid in uids}
        conn: sqlite3.Connection | None = None
        try:
            conn = self._connect()
            chunk_size = 500
            for start in range(0, len(uids), chunk_size):
                chunk = uids[start : start + chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"""
                    SELECT m.user_id, COUNT(*) AS cnt
                    FROM archive_messages m
                    LEFT JOIN recalled_messages r
                      ON r.group_id = m.group_id AND r.message_id = m.message_id
                    WHERE m.group_id = ?
                      AND m.user_id IN ({placeholders})
                      AND m.id > ?
                      AND r.message_id IS NULL
                    GROUP BY m.user_id
                    """,
                    (gid, *chunk, floor_id),
                ).fetchall()
                for row in rows:
                    counts[str(row["user_id"])] = int(row["cnt"])
            return counts
        except sqlite3.Error as exc:
            logger.warning(
                "chat_archive: failed to count valid messages by users for %s: %s",
                gid,
                exc,
            )
            return {}
        finally:
            if conn is not None:
                conn.close()

    def count_rows_in_id_range(
        self,
        group_id: int | str,
        after_row_id: int,
        before_row_id: int,
    ) -> int:
        """统计 ``(after_row_id, before_row_id)`` 开区间内的归档行数
        （纯覆盖索引，不连接撤回表）。"""
        gid = _safe_group_id(group_id)
        low = int(after_row_id)
        high = int(before_row_id)
        if high <= low + 1:
            return 0
        if self._unavailable:
            self._maybe_retry_init()
            if self._unavailable:
                return 0
        conn: sqlite3.Connection | None = None
        try:
            conn = self._connect()
            row = conn.execute(
                """
                SELECT COUNT(*) AS n
                FROM archive_messages
                WHERE group_id = ? AND id > ? AND id < ?
                """,
                (gid, low, high),
            ).fetchone()
            return int(row["n"]) if row is not None else 0
        except sqlite3.Error as exc:
            logger.warning(
                "chat_archive: failed to count rows in id range for %s: %s", gid, exc
            )
            return 0
        finally:
            if conn is not None:
                conn.close()

    def fetch_rows_by_ids(
        self,
        group_id: int | str,
        row_ids: Iterable[int],
        *,
        include_recalled: bool = False,
    ) -> list[dict]:
        """按行 ID 集合批量读取指定群归档行（按 ``id ASC`` 返回）。"""
        gid = _safe_group_id(group_id)
        ids = sorted({int(x) for x in row_ids if int(x) > 0})
        if not ids:
            return []
        if self._unavailable:
            self._maybe_retry_init()
            if self._unavailable:
                return []
        recall_filter = "" if include_recalled else " AND r.message_id IS NULL"
        placeholders = ",".join("?" for _ in ids)
        conn: sqlite3.Connection | None = None
        try:
            conn = self._connect()
            rows = conn.execute(
                f"""
                SELECT m.*, r.recalled_at
                FROM archive_messages m
                LEFT JOIN recalled_messages r
                  ON r.group_id = m.group_id AND r.message_id = m.message_id
                WHERE m.group_id = ? AND m.id IN ({placeholders}){recall_filter}
                ORDER BY m.id ASC
                """,
                (gid, *ids),
            ).fetchall()
            return [self._row_to_detailed_message(row) for row in rows]
        except sqlite3.Error as exc:
            logger.warning("chat_archive: failed to fetch rows by ids for %s: %s", gid, exc)
            return []
        finally:
            if conn is not None:
                conn.close()

    def record_recall(self, group_id: int | str, message_id: int | str) -> bool:
        """记录一条群撤回（旁表，幂等）。撤回可先于消息本体入库；
        查询侧按 ``(group_id, message_id)`` 屏蔽已撤回消息的正文。"""
        gid = _safe_group_id(group_id)
        mid = str(message_id).strip()
        if not mid:
            return False
        if self._unavailable:
            self._maybe_retry_init()
            if self._unavailable:
                self._record_write_failure(
                    self._last_write_error or "archive database unavailable",
                    is_recall=True,
                )
                return False
        try:
            conn = self._connect()
            try:
                cursor = conn.execute(
                    """
                    INSERT OR IGNORE INTO recalled_messages
                        (group_id, message_id, recalled_at)
                    VALUES (?, ?, ?)
                    """,
                    (gid, mid, time()),
                )
                conn.commit()
                self._record_write_success()
                return cursor.rowcount > 0
            finally:
                conn.close()
        except sqlite3.Error as exc:
            self._record_write_failure(str(exc), is_recall=True)
            logger.warning(
                "chat_archive: failed to record recall for group %s: %s", gid, exc
            )
            return False

    def is_recalled(self, group_id: int | str, message_id: int | str) -> bool:
        """只读点查某群指定消息是否已登记在撤回旁表中。"""
        gid = _safe_group_id(group_id)
        mid = str(message_id).strip()
        if not mid:
            return False
        if self._unavailable:
            self._maybe_retry_init()
            if self._unavailable:
                return False
        try:
            conn = self._connect()
            try:
                row = conn.execute(
                    """
                    SELECT 1 FROM recalled_messages
                    WHERE group_id = ? AND message_id = ?
                    LIMIT 1
                    """,
                    (gid, mid),
                ).fetchone()
                return row is not None
            finally:
                conn.close()
        except sqlite3.Error as exc:
            logger.warning(
                "chat_archive: failed to query recall for group %s: %s", gid, exc
            )
            return False

    def has_observed_user(self, group_id: int | str, user_id: int | str) -> bool:
        """只读点查某群归档中是否出现过指定用户的发言记录（复用 idx_archive_group_user_ts）。"""
        try:
            gid = _safe_group_id(group_id)
        except ValueError:
            return False
        uid = str(user_id).strip()
        if not uid:
            return False
        if self._unavailable:
            self._maybe_retry_init()
            if self._unavailable:
                return False
        try:
            conn = self._connect()
            try:
                row = conn.execute(
                    """
                    SELECT 1 FROM archive_messages
                    WHERE group_id = ? AND user_id = ?
                    LIMIT 1
                    """,
                    (gid, uid),
                ).fetchone()
                return row is not None
            finally:
                conn.close()
        except sqlite3.Error as exc:
            logger.warning(
                "chat_archive: failed to query observed user for group %s: %s", gid, exc
            )
            return False

    def query_connection(self) -> sqlite3.Connection | None:
        """供查询模块（history_query）复用的连接：与写入同一套 PRAGMA，
        WAL 下读写并发安全。归档不可用时返回 None，由调用方决定降级语义。
        连接由调用方负责关闭。"""
        if self._unavailable:
            self._maybe_retry_init()
            if self._unavailable:
                return None
        return self._connect()

    def record(
        self,
        group_id: int | str,
        sender_name: str,
        text: str,
        ts: float | None = None,
        user_id: int | str | None = None,
        message_id: int | str | None = None,
        image_urls: list[str] | None = None,
        occurrence: int = 0,
    ) -> bool:
        """Append one message; duplicates (by message_id or content hash) are ignored.

        Returns True when a new row was actually inserted. ``occurrence`` 供
        回灌等无 message_id 的来源区分同秒同人同文的**不同**消息（跨源按
        相同计数对齐去重）；运行时路径不传（OneBot 群消息总带 message_id）。
        撞键时只在原行缺 user_id 且新行携带时回填该字段，不覆盖已存内容。
        """
        return self.record_result(
            group_id,
            sender_name,
            text,
            ts=ts,
            user_id=user_id,
            message_id=message_id,
            image_urls=image_urls,
            occurrence=occurrence,
        ) is RecordResult.INSERTED

    def record_result(
        self,
        group_id: int | str,
        sender_name: str,
        text: str,
        ts: float | None = None,
        user_id: int | str | None = None,
        message_id: int | str | None = None,
        image_urls: list[str] | None = None,
        occurrence: int = 0,
    ) -> RecordResult:
        """Append one message and report whether it was inserted, updated or rejected."""
        if not str(text).strip():
            return RecordResult.SKIPPED
        if self._unavailable:
            self._maybe_retry_init()
            if self._unavailable:
                self._dropped_since_unavailable += 1
                self._record_write_failure(
                    self._last_write_error or "archive database unavailable",
                    is_recall=False,
                )
                return RecordResult.FAILED
        gid = _safe_group_id(group_id)
        ts_val = ts if ts is not None else time()
        urls = [str(u) for u in (image_urls or []) if str(u).strip()]
        mid = str(message_id).strip() if message_id is not None else ""
        uid = str(user_id) if user_id is not None else None
        if mid:
            dedupe_key = f"m:{gid}:{mid}"
        else:
            digest = hashlib.sha1(
                f"{gid}|{int(ts_val)}|{sender_name}|{text}".encode("utf-8")
            ).hexdigest()
            dedupe_key = f"h:{digest}" if occurrence <= 0 else f"h:{digest}:{occurrence}"
        try:
            conn = self._connect()
            try:
                cursor = conn.execute(
                    """
                    INSERT OR IGNORE INTO archive_messages
                        (group_id, ts, user_id, sender_name, message_id, text,
                         image_count, image_urls, dedupe_key, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        gid,
                        ts_val,
                        uid,
                        sender_name,
                        mid or None,
                        text,
                        len(urls),
                        json.dumps(urls, ensure_ascii=False) if urls else None,
                        dedupe_key,
                        datetime.now(tz=timezone.utc).isoformat(),
                    ),
                )
                inserted = cursor.rowcount > 0
                backfilled = False
                if not inserted and uid is not None:
                    # 双采集源回灌：先入库的 wordcloud 行缺 user_id，daily 行
                    # 撞键时补齐归因字段。
                    update_cursor = conn.execute(
                        "UPDATE archive_messages SET user_id = ? WHERE dedupe_key = ?"
                        " AND user_id IS NULL",
                        (uid, dedupe_key),
                    )
                    backfilled = update_cursor.rowcount > 0
                conn.commit()
                self._record_write_success()
                if inserted:
                    return RecordResult.INSERTED
                if backfilled:
                    return RecordResult.BACKFILLED
                return RecordResult.DUPLICATE
            finally:
                conn.close()
        except sqlite3.Error as exc:
            self._record_write_failure(str(exc), is_recall=False)
            logger.warning(
                "chat_archive: failed to write message for group %s: %s", gid, exc
            )
            return RecordResult.FAILED

    @staticmethod
    def _row_to_message(row: sqlite3.Row) -> dict:
        """消费侧兼容形态：与被替换的 JSONL 采集器同键，另附归档扩展字段。"""
        recalled_at = row["recalled_at"] if "recalled_at" in row.keys() else None
        return {
            "sender": row["sender_name"],
            "text": row["text"],
            "ts": row["ts"],
            "user_id": row["user_id"],
            "message_id": row["message_id"],
            "image_count": row["image_count"],
            "recalled": recalled_at is not None,
        }

    def read_window(
        self,
        group_id: int | str,
        start_ts: float,
        end_ts: float,
        *,
        exclude_user_ids: Iterable[str] | None = None,
        include_recalled: bool = True,
    ) -> list[dict]:
        """Return all messages in [start_ts, end_ts) sorted by timestamp.

        exclude_user_ids 供统计口径的消费侧剔除 bot 自身发言
        （播报/词云）；归档本体始终保全量。``include_recalled=True`` 时
        保留已撤回行并标记 ``recalled=True``，``False`` 时在 SQL 侧剔除。
        """
        if self._unavailable:
            return []
        recall_filter = "" if include_recalled else " AND r.message_id IS NULL"
        conn = self._connect()
        try:
            rows = conn.execute(
                f"""
                SELECT m.*, r.recalled_at
                FROM archive_messages m
                LEFT JOIN recalled_messages r
                  ON r.group_id = m.group_id AND r.message_id = m.message_id
                WHERE m.group_id = ? AND m.ts >= ? AND m.ts < ?{recall_filter}
                ORDER BY m.ts ASC, m.id ASC
                """,
                (_safe_group_id(group_id), start_ts, end_ts),
            ).fetchall()
            return self._filter_excluded(
                [self._row_to_message(row) for row in rows], exclude_user_ids
            )
        except sqlite3.Error:
            logger.warning("chat_archive: could not read window for group %s", group_id)
            return []
        finally:
            conn.close()

    def read_all(
        self,
        group_id: int | str,
        *,
        exclude_user_ids: Iterable[str] | None = None,
        include_recalled: bool = True,
    ) -> list[dict]:
        """Return all archived messages for a group sorted by timestamp."""
        if self._unavailable:
            return []
        recall_filter = "" if include_recalled else " AND r.message_id IS NULL"
        conn = self._connect()
        try:
            rows = conn.execute(
                f"""
                SELECT m.*, r.recalled_at
                FROM archive_messages m
                LEFT JOIN recalled_messages r
                  ON r.group_id = m.group_id AND r.message_id = m.message_id
                WHERE m.group_id = ?{recall_filter}
                ORDER BY m.ts ASC, m.id ASC
                """,
                (_safe_group_id(group_id),),
            ).fetchall()
            return self._filter_excluded(
                [self._row_to_message(row) for row in rows], exclude_user_ids
            )
        except sqlite3.Error:
            logger.warning("chat_archive: could not read all for group %s", group_id)
            return []
        finally:
            conn.close()

    def read_recent_user_messages(
        self,
        group_id: int | str,
        user_id: int | str,
        *,
        limit: int = 10,
    ) -> list[dict]:
        """Return up to ``limit`` most-recent non-recalled messages for ``(group_id, user_id)``.

        Always excludes recalled messages via ``recalled_messages`` and returns ``[]``
        without creating the database when the archive file does not exist.
        """
        capped = max(1, min(int(limit), 10))
        if self._unavailable or not self.db_path.exists():
            return []
        uid = str(user_id).strip()
        if not uid:
            return []
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(
                f"{self.db_path.resolve().as_uri()}?mode=ro",
                uri=True,
                timeout=5.0,
            )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only=ON")
            rows = conn.execute(
                """
                SELECT m.message_id, m.sender_name, m.text, m.created_at
                FROM archive_messages m
                LEFT JOIN recalled_messages r
                  ON r.group_id = m.group_id AND r.message_id = m.message_id
                WHERE m.group_id = ?
                  AND m.user_id = ?
                  AND r.message_id IS NULL
                ORDER BY m.ts DESC, m.id DESC
                LIMIT ?
                """,
                (_safe_group_id(group_id), uid, capped),
            ).fetchall()
            return [
                {
                    "message_id": str(r["message_id"] or ""),
                    "sender_name": str(r["sender_name"] or ""),
                    "content": str(r["text"] or ""),
                    "created_at": str(r["created_at"] or ""),
                }
                for r in rows
            ]
        except sqlite3.Error:
            logger.warning(
                "chat_archive: could not read recent user messages for group %s user %s",
                group_id,
                uid,
            )
            return []
        finally:
            if conn is not None:
                conn.close()

    @staticmethod
    def _filter_excluded(
        messages: list[dict], exclude_user_ids: Iterable[str] | None
    ) -> list[dict]:
        if not exclude_user_ids:
            return messages
        excluded = {str(u).strip() for u in exclude_user_ids if str(u).strip()}
        if not excluded:
            return messages
        return [
            m
            for m in messages
            if not (m.get("user_id") and str(m["user_id"]).strip() in excluded)
        ]

    def list_groups(self) -> list[dict]:
        """按群聚合归档概览（Web Admin 词云群列表等）。"""
        if self._unavailable:
            return []
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT group_id,
                       COUNT(DISTINCT date(ts, 'unixepoch', '+8 hours')) AS days,
                       SUM(LENGTH(text) + 64) AS total_bytes,
                       MAX(ts) AS latest_ts
                FROM archive_messages
                GROUP BY group_id
                """
            ).fetchall()
            return [dict(r) for r in rows]
        except sqlite3.Error:
            logger.warning("chat_archive: could not list groups")
            return []
        finally:
            conn.close()

    def stats(self) -> dict:
        """归档规模与写入健康概览（Admin/巡检用）。"""
        self._maybe_retry_init()
        with self._status_lock:
            write_health = {
                "write_degraded": self._unavailable or self._consecutive_write_failures > 0,
                "write_failures": self._write_failures,
                "consecutive_write_failures": self._consecutive_write_failures,
                "recall_write_failures": self._recall_write_failures,
                "last_write_error": self._last_write_error,
                "last_write_error_at": self._last_write_error_at,
                "last_write_ok_at": self._last_write_ok_at,
            }
        if self._unavailable:
            return {"available": False, **write_health}
        conn: sqlite3.Connection | None = None
        try:
            conn = self._connect()
            total = conn.execute("SELECT COUNT(*) AS n FROM archive_messages").fetchone()["n"]
            groups = conn.execute(
                "SELECT COUNT(DISTINCT group_id) AS n FROM archive_messages"
            ).fetchone()["n"]
            return {
                "available": True,
                "messages": total,
                "groups": groups,
                **write_health,
            }
        except (sqlite3.Error, OSError):
            return {"available": False, **{**write_health, "write_degraded": True}}
        finally:
            if conn is not None:
                conn.close()


def read_group_head_readonly(
    db_path: Path | str,
    group_id: int | str,
) -> tuple[str, int]:
    """纯只读查询指定群在归档库中的 ``(archive_uuid, COALESCE(MAX(id), 0))``。

    文件缺失、群号非法或数据库异常时返回 ``("", 0)``，绝不建目录、绝不建空库、绝不写 WAL。
    """
    try:
        gid = _safe_group_id(group_id)
    except ValueError:
        return "", 0
    path = Path(db_path)
    if not path.is_file():
        return "", 0
    conn: sqlite3.Connection | None = None
    try:
        uri = f"file:{path.resolve().as_posix()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        meta_row = conn.execute(
            "SELECT value FROM archive_meta WHERE key = 'archive_uuid'"
        ).fetchone()
        archive_uuid = str(meta_row["value"] or "").strip() if meta_row is not None else ""
        head_row = conn.execute(
            "SELECT COALESCE(MAX(id), 0) AS max_id"
            " FROM archive_messages WHERE group_id = ?",
            (gid,),
        ).fetchone()
        max_id = int(head_row["max_id"]) if head_row is not None else 0
        return archive_uuid, max_id
    except (sqlite3.Error, OSError):
        return "", 0
    finally:
        if conn is not None:
            if conn.in_transaction:
                conn.rollback()
            conn.close()


def list_group_ids_readonly(db_path: Path | str) -> list[str]:
    """纯只读列出归档库中的全部群号；文件缺失或异常时返回空列表，绝不建空库或写 WAL。"""
    path = Path(db_path)
    if not path.is_file():
        return []
    conn: sqlite3.Connection | None = None
    try:
        uri = f"file:{path.resolve().as_posix()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        rows = conn.execute(
            "SELECT DISTINCT group_id FROM archive_messages ORDER BY group_id ASC"
        ).fetchall()
        return [str(r["group_id"]) for r in rows]
    except (sqlite3.Error, OSError):
        return []
    finally:
        if conn is not None:
            conn.close()


def is_recalled_readonly(
    db_path: Path | str,
    group_id: int | str,
    message_id: int | str,
) -> bool:
    """纯只读查询指定群消息是否已撤回。

    文件缺失、参数非法或异常时安全返回 ``False``，绝不建空库或写 WAL。
    """
    mid = str(message_id or "").strip()
    if not mid:
        return False
    try:
        gid = _safe_group_id(group_id)
    except ValueError:
        return False
    path = Path(db_path)
    if not path.is_file():
        return False
    conn: sqlite3.Connection | None = None
    try:
        uri = f"file:{path.resolve().as_posix()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        conn.execute("PRAGMA query_only=ON")
        row = conn.execute(
            "SELECT 1 FROM recalled_messages WHERE group_id = ? AND message_id = ? LIMIT 1",
            (gid, mid),
        ).fetchone()
        return row is not None
    except (sqlite3.Error, OSError):
        return False
    finally:
        if conn is not None:
            conn.close()
