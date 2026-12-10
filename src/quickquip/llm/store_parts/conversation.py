"""ConversationStoreMixin：会话消息的增删改查。"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager

from quickquip.llm.store_parts._base import _utc_now
from quickquip.llm.store_parts.publication import publication_seq_at_row, trim_published_rows


MAX_STORED_CONVERSATION_MESSAGES = 2048


def _normalize_conversation_row(row) -> dict[str, str]:
    """会话行的公共归一化（NULL → 空串）。两个读方法共用，勿各自复制。"""
    return {
        "user_id": "" if row["user_id"] is None else str(row["user_id"]),
        "sender_name": "" if row["sender_name"] is None else str(row["sender_name"]),
        "canonical_name": "" if row["canonical_name"] is None else str(row["canonical_name"]),
        "sender_role": row["sender_role"],
        "role": row["role"],
        "content": row["content"],
        "raw_content": "" if row["raw_content"] is None else str(row["raw_content"]),
    }


class ConversationStoreMixin:
    """会话消息存储域。依赖 _StoreBase 的 _connect / _unavailable。"""

    def append_conversation_message(
        self,
        group_id: int | str,
        user_id: int | str | None,
        role: str,
        content: str,
        *,
        sender_name: str = "",
        sender_role: str = "unknown",
        canonical_name: str = "",
        message_id: str | None = None,
        raw_content: str = "",
    ) -> None:
        if self._unavailable:
            raise RuntimeError("LLM存储 数据库不可用")
        with self._connect() as conn:
            conn.execute(
                "\n"
                "                INSERT INTO conversation_messages (group_id, user_id, "
                "sender_name, canonical_name, role, content, message_id, raw_content, "
                "created_at, sender_role)\n"
                "                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)\n"
                "                ",
                (
                    str(group_id),
                    None if user_id is None else str(user_id),
                    sender_name.strip() or None,
                    canonical_name.strip() or None,
                    role,
                    content,
                    message_id,
                    raw_content or None,
                    _utc_now(),
                    sender_role,
                ),
            )

    def list_recent_conversation_messages(
        self,
        group_id: int | str,
        limit: int,
    ) -> list[dict[str, str]]:
        if self._unavailable:
            raise RuntimeError("LLM存储 数据库不可用")
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT user_id, sender_name, canonical_name, sender_role, role, content, raw_content
                FROM conversation_messages
                WHERE group_id = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (str(group_id), int(limit)),
            ).fetchall()
        return [_normalize_conversation_row(row) for row in reversed(rows)]

    def list_conversation_messages_since(
        self,
        group_id: int | str,
        anchor_id: int,
        *,
        limit: int | None,
    ) -> list[dict[str, object]]:
        """会话纪元范围读：返回 ``id >= anchor_id`` 的行（ASC 正序，含 id/message_id）。

        调用方确定完整历史边界后传 ``limit=None``，避免截断最后一个 Loop。
        """
        if self._unavailable:
            raise RuntimeError("LLM存储 数据库不可用")
        with self._connect() as conn:
            rows = conn.execute(
                "\n"
                "                SELECT id, user_id, sender_name, canonical_name, "
                "sender_role, role, content, "
                "message_id, raw_content, agent_loop_id\n"
                "                FROM conversation_messages\n"
                "                WHERE group_id = ? AND id >= ?\n"
                "                ORDER BY id ASC\n"
                "                LIMIT ?\n"
                "                ",
                (str(group_id), int(anchor_id), -1 if limit is None else int(limit)),
            ).fetchall()
        return [
            {
                **_normalize_conversation_row(row),
                "id": int(row["id"]),
                "message_id": "" if row["message_id"] is None else str(row["message_id"]),
                "agent_loop_id": row["agent_loop_id"],
            }
            for row in rows
        ]

    def history_watermark(self) -> int:
        with self._connect() as conn:
            return int(conn.execute("SELECT seq FROM conversation_publication").fetchone()[0])

    @contextmanager
    def protect_published_history(
        self, scope: str, floor_seq: int, watermark: int,
    ) -> Iterator[None]:
        """Prevent retention from changing an in-flight request's retry window."""
        token = object()
        with self._publication_readers_lock:
            self._publication_readers.setdefault(scope, {})[token] = (floor_seq, watermark)
        try:
            yield
        finally:
            with self._publication_readers_lock:
                readers = self._publication_readers[scope]
                del readers[token]
                if not readers:
                    del self._publication_readers[scope]

    def _trim_published_rows(
        self, conn: sqlite3.Connection, scope: str, floor_seq: int, keep_last: int,
    ) -> None:
        with self._publication_readers_lock:
            protected = tuple(self._publication_readers.get(scope, {}).values())
            trim_published_rows(conn, scope, floor_seq, keep_last, protected)

    def published_history(
        self, scope: str, floor_seq: int = 0, watermark: int | None = None,
    ) -> list[dict[str, object]]:
        """Read complete published units in replay order, through an optional watermark.

        Failed or interrupted Loops with no assistant row stay in execution records.
        Legacy standalone rows and completed user-only Loops remain visible.
        """
        with self._connect() as conn:
            rows = conn.execute("""
                SELECT m.*, COALESCE(l.commit_seq, m.history_seq) AS publication_seq
                FROM conversation_messages m
                LEFT JOIN agent_loops l ON l.loop_id = m.agent_loop_id
                LEFT JOIN agent_turns t ON t.message_row_id = m.id
                WHERE m.group_id = ?
                  AND (m.agent_loop_id IS NULL OR l.closed_at IS NOT NULL)
                  AND NOT EXISTS (
                      SELECT 1 FROM agent_loops active
                      WHERE active.scope_key = m.group_id AND active.closed_at IS NULL
                        AND active.anchor_row_id = m.id
                  )
                  AND publication_seq >= ?
                  AND (? IS NULL OR publication_seq <= ?)
                  AND (l.loop_id IS NULL OR l.status NOT IN ('failed', 'interrupted')
                       OR EXISTS (
                           SELECT 1 FROM conversation_messages a
                           WHERE a.agent_loop_id = l.loop_id AND a.role = 'assistant'
                       ))
                ORDER BY publication_seq, COALESCE(t.turn_index, -1), m.id
            """, (scope, floor_seq, watermark, watermark)).fetchall()
        return [
            {
                **_normalize_conversation_row(row),
                "id": int(row["id"]),
                "message_id": "" if row["message_id"] is None else str(row["message_id"]),
                "agent_loop_id": row["agent_loop_id"],
                "publication_seq": int(row["publication_seq"]),
            }
            for row in rows
        ]

    def history_seq_at_row(self, scope: str, row_id: int) -> int:
        with self._connect() as conn:
            return publication_seq_at_row(conn, scope, row_id)

    def latest_conversation_row_id(self, group_id: int | str) -> int:
        """该会话当前最大行 id（无行时 0）——Skill 激活登记的尾部锚点用。"""
        if self._unavailable:
            raise RuntimeError("LLM存储 数据库不可用")
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(id), 0) FROM conversation_messages WHERE group_id = ?",
                (str(group_id),),
            ).fetchone()
        return int(row[0])

    def align_history_anchor(self, group_id: int | str, anchor_id: int) -> int:
        """Move toward newer complete Loops; keep the latest Loop as a soft exception."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT id, agent_loop_id FROM conversation_messages "
                "WHERE group_id = ? AND id >= ? ORDER BY id LIMIT 1",
                (str(group_id), anchor_id),
            ).fetchone()
            if row is None:
                return anchor_id
            if row["agent_loop_id"]:
                first = conn.execute(
                    "SELECT MIN(id) FROM conversation_messages "
                    "WHERE group_id=? AND agent_loop_id=?",
                    (str(group_id), row["agent_loop_id"]),
                ).fetchone()[0]
                if first >= anchor_id:
                    return int(first)
                next_row = conn.execute(
                    "SELECT id FROM conversation_messages WHERE group_id=? AND id>? "
                    "AND role='user' AND (agent_loop_id IS NULL OR agent_loop_id != ?) "
                    "ORDER BY id LIMIT 1", (str(group_id), row["id"], row["agent_loop_id"]),
                ).fetchone()
                return int(next_row[0]) if next_row else int(first)
            next_row = conn.execute(
                "SELECT id FROM conversation_messages WHERE group_id=? AND id>=? "
                "AND role='user' ORDER BY id LIMIT 1", (str(group_id), anchor_id),
            ).fetchone()
            return int(next_row[0]) if next_row else anchor_id

    def find_anchor_row_id_by_rows(self, group_id: int | str, keep_rows: int) -> int | None:
        """返回「保留最新 keep_rows 行」的锚点行 id（第 keep_rows 新的行）。

        总行数 <= keep_rows 时返回 None（无需锚定，从头读即可）。
        """
        if self._unavailable:
            raise RuntimeError("LLM存储 数据库不可用")
        if keep_rows < 1:
            return None
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT id FROM conversation_messages
                WHERE group_id = ?
                ORDER BY id DESC
                LIMIT 1 OFFSET ?
                """,
                (str(group_id), int(keep_rows) - 1),
            ).fetchone()
        return None if row is None else int(row["id"])

    def find_next_user_row_id(self, group_id: int | str, from_id: int) -> int | None:
        """返回 >= from_id 的第一条 user 行 id（锚点 pair 对齐用）；没有则 None。"""
        if self._unavailable:
            raise RuntimeError("LLM存储 数据库不可用")
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT id FROM conversation_messages
                WHERE group_id = ? AND id >= ? AND role = 'user'
                ORDER BY id ASC
                LIMIT 1
                """,
                (str(group_id), int(from_id)),
            ).fetchone()
        return None if row is None else int(row["id"])

    def crop_conversation_messages(
        self,
        group_id: int | str,
        *,
        floor_id: int | None = None,
        keep_last: int,
        floor_seq: int | None = None,
    ) -> None:
        """按纪元锚点裁剪：删除 floor_id 以下（所有纪元键都不再需要）或超出
        keep_last 硬上限的行。floor_id 取该 scope 所有纪元键的最老锚点；
        锚点缺失（None）时只按 keep_last 兜底，绝不按窗口重估删行——进程
        重启后懒初始化还要读旧行。
        """
        if self._unavailable:
            raise RuntimeError("LLM存储 数据库不可用")
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            scope = str(group_id)
            if floor_seq is None:
                floor_seq = publication_seq_at_row(conn, scope, int(floor_id or 0))
            self._trim_published_rows(conn, scope, floor_seq, keep_last)

    def count_conversation_messages(self, group_id: int | str) -> int:
        if self._unavailable:
            raise RuntimeError("LLM存储 数据库不可用")
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS total
                FROM conversation_messages
                WHERE group_id = ?
                """,
                (str(group_id),),
            ).fetchone()
        return int(row["total"]) if row is not None else 0

    def clear_conversation_messages(self, group_id: int | str) -> int:
        if self._unavailable:
            raise RuntimeError("LLM存储 数据库不可用")
        with self._connect() as conn:
            cursor = conn.execute(
                """
                DELETE FROM conversation_messages
                WHERE group_id = ?
                """,
                (str(group_id),),
            )
            return int(cursor.rowcount)

    def delete_conversation_message_by_message_id(
        self, group_id: int | str, message_id: str
    ) -> int:
        if self._unavailable:
            raise RuntimeError("LLM存储 数据库不可用")
        with self._connect() as conn:
            cursor = conn.execute(
                """
                DELETE FROM conversation_messages
                WHERE group_id = ? AND message_id = ?
                """,
                (str(group_id), str(message_id)),
            )
            return int(cursor.rowcount)

    def delete_unrecorded_conversation_row(self, scope: str, row_id: int) -> bool:
        with self._connect() as conn:
            cursor = conn.execute(
                "DELETE FROM conversation_messages WHERE group_id = ? AND id = ? "
                "AND agent_loop_id IS NULL", (scope, row_id),
            )
            return cursor.rowcount > 0

    def conversation_rows_by_message_id(
        self, group_id: int | str, message_id: str
    ) -> list[dict[str, object]]:
        """按平台 message_id 查询主表行（撤回回退路径；不删除）。"""
        if self._unavailable:
            raise RuntimeError("LLM存储 数据库不可用")
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, role, agent_loop_id FROM conversation_messages
                WHERE group_id = ? AND message_id = ?
                ORDER BY id ASC
                """,
                (str(group_id), str(message_id)),
            ).fetchall()
        return [
            {"id": int(row["id"]), "role": row["role"], "agent_loop_id": row["agent_loop_id"]}
            for row in rows
        ]

    def conversation_row_by_id(self, group_id: int | str, row_id: int) -> dict[str, object] | None:
        """按主键读取单行（Web 领域删除入口的范围判定）。"""
        if self._unavailable:
            raise RuntimeError("LLM存储 数据库不可用")
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT id, role, agent_loop_id FROM conversation_messages
                WHERE group_id = ? AND id = ?
                """,
                (str(group_id), int(row_id)),
            ).fetchone()
        if row is None:
            return None
        return {"id": int(row["id"]), "role": row["role"], "agent_loop_id": row["agent_loop_id"]}

    def update_last_assistant_message_id(self, group_id: int | str, message_id: str) -> None:
        if self._unavailable:
            raise RuntimeError("LLM存储 数据库不可用")
        cleaned = str(message_id or "").strip()
        if not cleaned:
            return
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT id, message_id FROM conversation_messages
                WHERE group_id = ? AND role = 'assistant'
                ORDER BY id DESC
                LIMIT 1
                """,
                (str(group_id),),
            ).fetchone()
            if row is not None and not row["message_id"]:
                conn.execute(
                    """
                    UPDATE conversation_messages SET message_id = ?
                    WHERE id = ? AND (message_id IS NULL OR message_id = '')
                    """,
                    (cleaned, row["id"]),
                )

    def get_earliest_message_time(self, group_id: str) -> str:
        if self._unavailable:
            raise RuntimeError("LLM存储 数据库不可用")
        with self._connect() as conn:
            row = conn.execute(
                "SELECT MIN(created_at) AS earliest FROM conversation_messages WHERE group_id = ?",
                (group_id,),
            ).fetchone()
        if row is None or row["earliest"] is None:
            return ""
        return str(row["earliest"])
