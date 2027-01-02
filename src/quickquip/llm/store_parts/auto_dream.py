"""AutoDreamStoreMixin：auto-dream 5 张运行表、群开关、水位对账、墓碑与账本 CRUD。"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from contextlib import closing
import hashlib
import json
import logging
import re
import sqlite3
import time
from typing import Any
import unicodedata

from quickquip.llm.store_parts._base import _utc_now

logger = logging.getLogger(__name__)

_AUTO_DREAM_SCHEMA_DDL = """
CREATE TABLE IF NOT EXISTS auto_dream_group_flags (
    group_id   TEXT PRIMARY KEY,
    enabled    INTEGER NOT NULL CHECK (enabled IN (0, 1)),
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS auto_dream_state (
    group_id                  TEXT    PRIMARY KEY,
    archive_uuid              TEXT    NOT NULL DEFAULT '',
    last_archive_id           INTEGER NOT NULL DEFAULT 0,
    cleared_before_archive_id INTEGER NOT NULL DEFAULT 0,
    last_run_at               REAL    NOT NULL DEFAULT 0,
    last_run_id               TEXT    NOT NULL DEFAULT '',
    last_status               TEXT    NOT NULL DEFAULT '',
    daily_date                TEXT    NOT NULL DEFAULT '',
    daily_runs                INTEGER NOT NULL DEFAULT 0,
    consecutive_failures      INTEGER NOT NULL DEFAULT 0,
    next_retry_after          REAL    NOT NULL DEFAULT 0,
    updated_at                REAL    NOT NULL
);

CREATE TABLE IF NOT EXISTS memory_tombstones (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id         TEXT    NOT NULL,
    content_sha256   TEXT    NOT NULL,
    title_hint       TEXT    NOT NULL DEFAULT '',
    summary_hint     TEXT    NOT NULL DEFAULT '',
    deleted_by       TEXT    NOT NULL DEFAULT '',
    source_memory_id INTEGER,
    created_at       REAL    NOT NULL,
    expires_at       REAL    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_memory_tombstones_group_hash
    ON memory_tombstones(group_id, content_sha256, expires_at);
CREATE INDEX IF NOT EXISTS idx_memory_tombstones_group_created
    ON memory_tombstones(group_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_memory_tombstones_expires
    ON memory_tombstones(expires_at);

CREATE TABLE IF NOT EXISTS auto_dream_runs (
    id                TEXT    PRIMARY KEY,
    group_id          TEXT    NOT NULL,
    trigger_kind      TEXT    NOT NULL CHECK (trigger_kind IN ('scheduled', 'manual')),
    dry_run           INTEGER NOT NULL DEFAULT 0 CHECK (dry_run IN (0, 1)),
    status            TEXT    NOT NULL CHECK (
                          status IN (
                              'running', 'completed', 'partial',
                              'failed', 'timeout', 'cancelled'
                          )
                      ),
    cursor_start_id   INTEGER NOT NULL DEFAULT 0,
    cursor_end_id     INTEGER NOT NULL DEFAULT 0,
    scanned_messages  INTEGER NOT NULL DEFAULT 0,
    skipped_older     INTEGER NOT NULL DEFAULT 0,
    model_calls       INTEGER NOT NULL DEFAULT 0,
    tool_calls        INTEGER NOT NULL DEFAULT 0,
    total_tokens      INTEGER NOT NULL DEFAULT 0,
    memory_created    INTEGER NOT NULL DEFAULT 0,
    memory_updated    INTEGER NOT NULL DEFAULT 0,
    memory_deleted    INTEGER NOT NULL DEFAULT 0,
    member_created    INTEGER NOT NULL DEFAULT 0,
    fact_created      INTEGER NOT NULL DEFAULT 0,
    fact_updated      INTEGER NOT NULL DEFAULT 0,
    fact_retired      INTEGER NOT NULL DEFAULT 0,
    skipped_conflict  INTEGER NOT NULL DEFAULT 0,
    skipped_tombstone INTEGER NOT NULL DEFAULT 0,
    skipped_recalled  INTEGER NOT NULL DEFAULT 0,
    summary_text      TEXT    NOT NULL DEFAULT '',
    error_code        TEXT    NOT NULL DEFAULT '',
    error_message     TEXT    NOT NULL DEFAULT '',
    started_at        REAL    NOT NULL,
    finished_at       REAL,
    reverted_at       REAL,
    reverted_by       TEXT    NOT NULL DEFAULT '',
    boot_id           TEXT    NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_auto_dream_runs_group_started
    ON auto_dream_runs(group_id, started_at DESC);
CREATE INDEX IF NOT EXISTS idx_auto_dream_runs_status_started
    ON auto_dream_runs(status, started_at DESC);

CREATE TABLE IF NOT EXISTS auto_dream_mutations (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id             TEXT    NOT NULL REFERENCES auto_dream_runs(id) ON DELETE CASCADE,
    seq                INTEGER NOT NULL,
    group_id           TEXT    NOT NULL,
    target_domain      TEXT    NOT NULL CHECK (
                                   target_domain IN ('memory', 'member_fact', 'member')
                               ),
    action             TEXT    NOT NULL CHECK (action IN ('create', 'update', 'delete', 'retire')),
    target_id          TEXT    NOT NULL,
    member_id          TEXT    NOT NULL DEFAULT '',
    before_json        TEXT,
    after_json         TEXT,
    evidence_refs_json TEXT    NOT NULL DEFAULT '[]',
    reason             TEXT    NOT NULL DEFAULT '',
    dry_run            INTEGER NOT NULL DEFAULT 0 CHECK (dry_run IN (0, 1)),
    applied            INTEGER NOT NULL DEFAULT 0 CHECK (applied IN (0, 1)),
    revert_status      TEXT    NOT NULL DEFAULT 'none'
                               CHECK (
                                   revert_status IN (
                                       'none', 'reverted', 'skipped_conflict',
                                       'skipped_recalled', 'failed'
                                   )
                               ),
    revert_detail      TEXT    NOT NULL DEFAULT '',
    created_at         REAL    NOT NULL,
    UNIQUE (run_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_auto_dream_mutations_run_seq
    ON auto_dream_mutations(run_id, seq);
"""

_RUN_UPDATABLE_COLUMNS: frozenset[str] = frozenset(
    {
        "status",
        "cursor_start_id",
        "cursor_end_id",
        "scanned_messages",
        "skipped_older",
        "model_calls",
        "tool_calls",
        "total_tokens",
        "memory_created",
        "memory_updated",
        "memory_deleted",
        "member_created",
        "fact_created",
        "fact_updated",
        "fact_retired",
        "skipped_conflict",
        "skipped_tombstone",
        "skipped_recalled",
        "summary_text",
        "error_code",
        "error_message",
        "finished_at",
        "reverted_at",
        "reverted_by",
    }
)

_STATE_UPDATABLE_COLUMNS: frozenset[str] = frozenset(
    {
        "archive_uuid",
        "last_archive_id",
        "cleared_before_archive_id",
        "last_run_at",
        "last_run_id",
        "last_status",
        "daily_date",
        "daily_runs",
        "consecutive_failures",
        "next_retry_after",
        "updated_at",
    }
)


def normalize_tombstone_text(text: str) -> str:
    """NFKC 规范化 + 折叠空白 + casefold，用于遗忘墓碑指纹比对。"""
    normalized = unicodedata.normalize("NFKC", str(text or ""))
    collapsed = re.sub(r"\s+", " ", normalized).strip()
    return collapsed.casefold()


def tombstone_sha256(text: str) -> str:
    """计算规范化文本的 SHA-256 十六进制摘要。"""
    return hashlib.sha256(normalize_tombstone_text(text).encode("utf-8")).hexdigest()


def encode_evidence_refs(refs: Sequence[str] | None) -> str:
    """共享证据引用序列化（统一 ``ensure_ascii=False``，保证与查询绑定口径一致）。"""
    if not refs:
        return "[]"
    deduped: list[str] = []
    seen: set[str] = set()
    for item in refs:
        val = str(item or "").strip()
        if val and val not in seen:
            seen.add(val)
            deduped.append(val)
    return json.dumps(deduped, ensure_ascii=False)


def decode_evidence_refs(raw: str | None) -> list[str]:
    """安全反序列化 ``evidence_refs_json``；异常或非数组回落为空列表。"""
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
        if not isinstance(parsed, list):
            return []
        result: list[str] = []
        seen: set[str] = set()
        for item in parsed:
            val = str(item or "").strip()
            if val and val not in seen:
                seen.add(val)
                result.append(val)
        return result
    except (ValueError, TypeError):
        return []


def single_line_truncate(text: str, max_len: int) -> str:
    """折叠空白为单行并按字符上限截断，用于墓碑摘要提示。"""
    collapsed = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(collapsed) <= max_len:
        return collapsed
    return collapsed[:max_len]


def sync_archive_uuid_in_tx(
    conn: sqlite3.Connection,
    group_id: str,
    current_uuid: str,
    current_max_row_id: int,
    now: float,
) -> dict[str, Any] | None:
    """在已持有 ``BEGIN IMMEDIATE`` 的事务内执行 ``archive_uuid`` 对账（design-spec §4.1）。"""
    gid = str(group_id).strip()
    cur_uuid = str(current_uuid or "").strip()
    max_id = max(0, int(current_max_row_id or 0))
    row = conn.execute(
        "SELECT * FROM auto_dream_state WHERE group_id = ?",
        (gid,),
    ).fetchone()
    if not cur_uuid:
        return dict(row) if row is not None else None

    if row is None:
        conn.execute(
            """
            INSERT INTO auto_dream_state (
                group_id, archive_uuid, last_archive_id, cleared_before_archive_id, updated_at
            )
            VALUES (?, ?, 0, 0, ?)
            """,
            (gid, cur_uuid, now),
        )
        created = conn.execute(
            "SELECT * FROM auto_dream_state WHERE group_id = ?",
            (gid,),
        ).fetchone()
        return dict(created) if created is not None else None

    old_uuid = str(row["archive_uuid"] or "").strip()
    if old_uuid == cur_uuid:
        return dict(row)

    old_last = int(row["last_archive_id"])
    old_cleared = int(row["cleared_before_archive_id"])

    if old_uuid == "":
        new_last = min(old_last, max_id)
        new_cleared = min(old_cleared, max_id)
        if old_last > max_id or old_cleared > max_id:
            logger.warning(
                "auto_dream: clamped out-of-bounds unbound watermarks "
                "group=%s archive_uuid=%s max_row_id=%d last=%d->%d cleared=%d->%d",
                gid,
                cur_uuid,
                max_id,
                old_last,
                new_last,
                old_cleared,
                new_cleared,
            )
        conn.execute(
            """
            UPDATE auto_dream_state
            SET archive_uuid = ?,
                last_archive_id = ?,
                cleared_before_archive_id = ?,
                updated_at = ?
            WHERE group_id = ?
            """,
            (cur_uuid, new_last, new_cleared, now, gid),
        )
    else:
        new_last = max_id
        new_cleared = max_id if old_cleared > 0 else 0
        logger.warning(
            "auto_dream: archive_uuid drift detected "
            "group=%s old_uuid=%s new_uuid=%s max_row_id=%d last=%d->%d cleared=%d->%d",
            gid,
            old_uuid,
            cur_uuid,
            max_id,
            old_last,
            new_last,
            old_cleared,
            new_cleared,
        )
        conn.execute(
            """
            UPDATE auto_dream_state
            SET archive_uuid = ?,
                last_archive_id = ?,
                cleared_before_archive_id = ?,
                updated_at = ?
            WHERE group_id = ?
            """,
            (cur_uuid, new_last, new_cleared, now, gid),
        )

    updated = conn.execute(
        "SELECT * FROM auto_dream_state WHERE group_id = ?",
        (gid,),
    ).fetchone()
    return dict(updated) if updated is not None else None


_AUTO_DREAM_MUTATIONS_V2_DDL = """
CREATE TABLE auto_dream_mutations_v2 (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id             TEXT    NOT NULL REFERENCES auto_dream_runs(id) ON DELETE CASCADE,
    seq                INTEGER NOT NULL,
    group_id           TEXT    NOT NULL,
    target_domain      TEXT    NOT NULL CHECK (
                                   target_domain IN ('memory', 'member_fact', 'member')
                               ),
    action             TEXT    NOT NULL CHECK (action IN ('create', 'update', 'delete', 'retire')),
    target_id          TEXT    NOT NULL,
    member_id          TEXT    NOT NULL DEFAULT '',
    before_json        TEXT,
    after_json         TEXT,
    evidence_refs_json TEXT    NOT NULL DEFAULT '[]',
    reason             TEXT    NOT NULL DEFAULT '',
    dry_run            INTEGER NOT NULL DEFAULT 0 CHECK (dry_run IN (0, 1)),
    applied            INTEGER NOT NULL DEFAULT 0 CHECK (applied IN (0, 1)),
    revert_status      TEXT    NOT NULL DEFAULT 'none'
                               CHECK (
                                   revert_status IN (
                                       'none', 'reverted', 'skipped_conflict',
                                       'skipped_recalled', 'failed'
                                   )
                               ),
    revert_detail      TEXT    NOT NULL DEFAULT '',
    created_at         REAL    NOT NULL,
    UNIQUE (run_id, seq)
)
"""

_AUTO_DREAM_MUTATIONS_COLUMNS = (
    "id, run_id, seq, group_id, target_domain, action, target_id, member_id, "
    "before_json, after_json, evidence_refs_json, reason, dry_run, applied, "
    "revert_status, revert_detail, created_at"
)


class AutoDreamStoreMixin:
    """auto-dream 运行状态、开关、墓碑与变更账本存储域。"""

    def _ensure_auto_dream_schema(self) -> None:
        with closing(self._connect()) as conn:
            conn.executescript(_AUTO_DREAM_SCHEMA_DDL)
            run_cols = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(auto_dream_runs)").fetchall()
            }
            mut_row = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='auto_dream_mutations'"
            ).fetchone()
            mut_sql = str(mut_row["sql"] or "") if mut_row is not None else ""
            need_member_created = "member_created" not in run_cols
            need_mut_rebuild = bool(mut_sql) and "'member'" not in mut_sql
            if not need_member_created and not need_mut_rebuild:
                return

            conn.isolation_level = None
            conn.execute("BEGIN IMMEDIATE")
            try:
                cur_run_cols = {
                    str(r["name"])
                    for r in conn.execute("PRAGMA table_info(auto_dream_runs)").fetchall()
                }
                if "member_created" not in cur_run_cols:
                    conn.execute(
                        "ALTER TABLE auto_dream_runs "
                        "ADD COLUMN member_created INTEGER NOT NULL DEFAULT 0"
                    )
                cur_mut_row = conn.execute(
                    "SELECT sql FROM sqlite_master "
                    "WHERE type='table' AND name='auto_dream_mutations'"
                ).fetchone()
                cur_mut_sql = str(cur_mut_row["sql"] or "") if cur_mut_row is not None else ""
                if cur_mut_sql and "'member'" not in cur_mut_sql:
                    conn.execute("DROP TABLE IF EXISTS auto_dream_mutations_v2")
                    conn.execute(_AUTO_DREAM_MUTATIONS_V2_DDL)
                    conn.execute(
                        f"INSERT INTO auto_dream_mutations_v2 ({_AUTO_DREAM_MUTATIONS_COLUMNS}) "
                        f"SELECT {_AUTO_DREAM_MUTATIONS_COLUMNS} FROM auto_dream_mutations"
                    )
                    conn.execute("DROP TABLE auto_dream_mutations")
                    conn.execute(
                        "ALTER TABLE auto_dream_mutations_v2 RENAME TO auto_dream_mutations"
                    )
                    conn.execute(
                        "CREATE INDEX IF NOT EXISTS idx_auto_dream_mutations_run_seq "
                        "ON auto_dream_mutations(run_id, seq)"
                    )
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    # ── 群级三态开关（auto_dream_group_flags） ────────────────────────────

    def get_auto_dream_group_flag(self, group_id: int | str) -> bool | None:
        if self._unavailable:
            return None
        try:
            with closing(self._connect()) as conn:
                row = conn.execute(
                    "SELECT enabled FROM auto_dream_group_flags WHERE group_id = ?",
                    (str(group_id).strip(),),
                ).fetchone()
            return None if row is None else bool(row["enabled"])
        except sqlite3.Error:
            return None

    def set_auto_dream_group_flag(
        self, group_id: int | str, enabled: bool | None
    ) -> None:
        if self._unavailable:
            raise RuntimeError("LLMStore 数据库不可用")
        key = str(group_id).strip()
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            if enabled is None:
                conn.execute(
                    "DELETE FROM auto_dream_group_flags WHERE group_id = ?",
                    (key,),
                )
                return
            conn.execute(
                """
                INSERT INTO auto_dream_group_flags (group_id, enabled, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(group_id) DO UPDATE SET
                    enabled = excluded.enabled,
                    updated_at = excluded.updated_at
                """,
                (key, 1 if enabled else 0, _utc_now()),
            )

    def delete_auto_dream_group_flag(self, group_id: int | str) -> bool:
        if self._unavailable:
            raise RuntimeError("LLMStore 数据库不可用")
        key = str(group_id).strip()
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                "DELETE FROM auto_dream_group_flags WHERE group_id = ?",
                (key,),
            )
            return cur.rowcount > 0

    def list_auto_dream_group_flags(self) -> dict[str, bool]:
        if self._unavailable:
            return {}
        try:
            with closing(self._connect()) as conn:
                rows = conn.execute(
                    "SELECT group_id, enabled FROM auto_dream_group_flags"
                ).fetchall()
            return {str(row["group_id"]): bool(row["enabled"]) for row in rows}
        except sqlite3.Error:
            return {}

    # ── 状态与水位（auto_dream_state） ───────────────────────────────────

    def get_auto_dream_state(self, group_id: int | str) -> dict[str, Any] | None:
        if self._unavailable:
            return None
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM auto_dream_state WHERE group_id = ?",
                (str(group_id).strip(),),
            ).fetchone()
        return dict(row) if row is not None else None

    def list_auto_dream_states(self) -> list[dict[str, Any]]:
        if self._unavailable:
            return []
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM auto_dream_state ORDER BY group_id ASC"
            ).fetchall()
        return [dict(row) for row in rows]

    def update_auto_dream_state(
        self,
        group_id: int | str,
        *,
        now: float | None = None,
        **fields: Any,
    ) -> dict[str, Any]:
        if self._unavailable:
            raise RuntimeError("LLMStore 数据库不可用")
        gid = str(group_id).strip()
        ts = time.time() if now is None else float(now)
        invalid = set(fields) - _STATE_UPDATABLE_COLUMNS
        if invalid:
            raise ValueError(f"Unsupported auto_dream_state fields: {sorted(invalid)}")
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT OR IGNORE INTO auto_dream_state (group_id, updated_at)
                VALUES (?, ?)
                """,
                (gid, ts),
            )
            updates = dict(fields)
            updates.setdefault("updated_at", ts)
            assignments = ", ".join(f"{col} = ?" for col in updates)
            conn.execute(
                f"UPDATE auto_dream_state SET {assignments} WHERE group_id = ?",
                (*updates.values(), gid),
            )
            row = conn.execute(
                "SELECT * FROM auto_dream_state WHERE group_id = ?",
                (gid,),
            ).fetchone()
            assert row is not None
            return dict(row)

    def sync_archive_uuid(
        self,
        group_id: int | str,
        current_uuid: str,
        current_max_row_id: int,
        *,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        """对账本群 ``archive_uuid`` 与双水位（design-spec §4.1 五条分支）。

        - ``current_uuid == ""``：跳过对账，零写锁、不改状态；
        - 行已存在且 ``archive_uuid == current_uuid``：只读快路径直接返回，零写锁、0 WAL 帧；
        - 行缺失：冷启插入 ``(current_uuid, 0, 0)``；
        - 未绑定行（``archive_uuid == ""``）：绑定 ``current_uuid``，
          超界水位钳位至 ``current_max_row_id``；
        - 归档库漂移：更新 ``archive_uuid``，重置 ``last_archive_id = current_max_row_id``、
          ``cleared_before_archive_id = current_max_row_id if old_cleared > 0 else 0``。
        """
        if self._unavailable:
            raise RuntimeError("LLMStore 数据库不可用")
        gid = str(group_id).strip()
        cur_uuid = str(current_uuid or "").strip()

        # Read-only fast path: zero write lock and zero WAL frames when already in sync.
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM auto_dream_state WHERE group_id = ?",
                (gid,),
            ).fetchone()
        if not cur_uuid:
            return dict(row) if row is not None else None
        if row is not None and str(row["archive_uuid"] or "").strip() == cur_uuid:
            return dict(row)

        ts = time.time() if now is None else float(now)
        with closing(self._connect()) as conn:
            conn.isolation_level = None
            conn.execute("BEGIN IMMEDIATE")
            try:
                existing = conn.execute(
                    "SELECT * FROM auto_dream_state WHERE group_id = ?",
                    (gid,),
                ).fetchone()
                if existing is not None and str(existing["archive_uuid"] or "").strip() == cur_uuid:
                    conn.execute("ROLLBACK")
                    return dict(existing)
                result = sync_archive_uuid_in_tx(conn, gid, cur_uuid, current_max_row_id, ts)
                conn.execute("COMMIT")
                return result
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    # ── 遗忘墓碑（memory_tombstones） ────────────────────────────────────

    def list_active_tombstones(
        self,
        group_id: int | str,
        *,
        limit: int = 50,
        offset: int = 0,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        if self._unavailable:
            return []
        ts = time.time() if now is None else float(now)
        capped = max(0, int(limit))
        if capped == 0:
            return []
        with closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT * FROM memory_tombstones
                WHERE group_id = ? AND expires_at > ?
                ORDER BY created_at DESC, id DESC
                LIMIT ? OFFSET ?
                """,
                (str(group_id).strip(), ts, capped, max(0, int(offset))),
            ).fetchall()
        return [dict(row) for row in rows]

    def has_active_tombstone(
        self,
        group_id: int | str,
        content_or_hash: str,
        *,
        is_hash: bool = False,
        now: float | None = None,
    ) -> bool:
        if self._unavailable:
            return False
        ts = time.time() if now is None else float(now)
        sha = str(content_or_hash).strip() if is_hash else tombstone_sha256(content_or_hash)
        with closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT 1 FROM memory_tombstones
                WHERE group_id = ? AND content_sha256 = ? AND expires_at > ?
                LIMIT 1
                """,
                (str(group_id).strip(), sha, ts),
            ).fetchone()
        return row is not None

    def count_active_tombstones(
        self,
        group_id: int | str,
        *,
        now: float | None = None,
    ) -> int:
        if self._unavailable:
            return 0
        ts = time.time() if now is None else float(now)
        with closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS cnt FROM memory_tombstones
                WHERE group_id = ? AND expires_at > ?
                """,
                (str(group_id).strip(), ts),
            ).fetchone()
        return int(row["cnt"]) if row is not None else 0

    def list_tombstone_group_ids(self, *, now: float | None = None) -> list[str]:
        if self._unavailable:
            return []
        ts = time.time() if now is None else float(now)
        with closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT group_id FROM memory_tombstones
                WHERE expires_at > ?
                ORDER BY group_id ASC
                """,
                (ts,),
            ).fetchall()
        return [str(row["group_id"]) for row in rows]

    def delete_tombstone(self, group_id: int | str, tombstone_id: int) -> bool:
        if self._unavailable:
            raise RuntimeError("LLMStore 数据库不可用")
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                "DELETE FROM memory_tombstones WHERE group_id = ? AND id = ?",
                (str(group_id).strip(), int(tombstone_id)),
            )
            return cur.rowcount > 0

    def clear_tombstones(
        self,
        group_id: int | str,
        *,
        before_commit_check: Callable[[], None] | None = None,
    ) -> int:
        if self._unavailable:
            raise RuntimeError("LLMStore 数据库不可用")
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            if before_commit_check is not None:
                before_commit_check()
            cur = conn.execute(
                "DELETE FROM memory_tombstones WHERE group_id = ?",
                (str(group_id).strip(),),
            )
            return int(cur.rowcount)

    def purge_expired_tombstones(self, *, now: float | None = None) -> int:
        if self._unavailable:
            return 0
        ts = time.time() if now is None else float(now)
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                "DELETE FROM memory_tombstones WHERE expires_at <= ?",
                (ts,),
            )
            return int(cur.rowcount)

    # ── Run & Mutation 账本（auto_dream_runs / auto_dream_mutations） ────

    def create_auto_dream_run(
        self,
        *,
        run_id: str,
        group_id: int | str,
        trigger_kind: str,
        dry_run: bool = False,
        cursor_start_id: int = 0,
        cursor_end_id: int = 0,
        boot_id: str = "",
        started_at: float | None = None,
    ) -> dict[str, Any]:
        if self._unavailable:
            raise RuntimeError("LLMStore 数据库不可用")
        ts = time.time() if started_at is None else float(started_at)
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT INTO auto_dream_runs (
                    id, group_id, trigger_kind, dry_run, status,
                    cursor_start_id, cursor_end_id, started_at, boot_id
                )
                VALUES (?, ?, ?, ?, 'running', ?, ?, ?, ?)
                """,
                (
                    str(run_id),
                    str(group_id).strip(),
                    str(trigger_kind),
                    1 if dry_run else 0,
                    int(cursor_start_id),
                    int(cursor_end_id),
                    ts,
                    str(boot_id or ""),
                ),
            )
            row = conn.execute(
                "SELECT * FROM auto_dream_runs WHERE id = ?",
                (str(run_id),),
            ).fetchone()
            assert row is not None
            return dict(row)

    def update_auto_dream_run(
        self, run_id: str, **fields: Any
    ) -> dict[str, Any] | None:
        if self._unavailable:
            raise RuntimeError("LLMStore 数据库不可用")
        if not fields:
            return self.get_auto_dream_run(run_id)
        invalid = set(fields) - _RUN_UPDATABLE_COLUMNS
        if invalid:
            raise ValueError(f"Unsupported auto_dream_runs fields: {sorted(invalid)}")
        assignments = ", ".join(f"{col} = ?" for col in fields)
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                f"UPDATE auto_dream_runs SET {assignments} WHERE id = ?",
                (*fields.values(), str(run_id)),
            )
            if cur.rowcount == 0:
                return None
            row = conn.execute(
                "SELECT * FROM auto_dream_runs WHERE id = ?",
                (str(run_id),),
            ).fetchone()
            return dict(row) if row is not None else None

    def get_auto_dream_run(self, run_id: str) -> dict[str, Any] | None:
        if self._unavailable:
            return None
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM auto_dream_runs WHERE id = ?",
                (str(run_id),),
            ).fetchone()
        return dict(row) if row is not None else None

    def list_auto_dream_runs(
        self,
        *,
        group_id: int | str | None = None,
        status: str | None = None,
        dry_run: bool | None = None,
        trigger_kind: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        if self._unavailable:
            return []
        clauses: list[str] = []
        params: list[Any] = []
        if group_id is not None:
            clauses.append("group_id = ?")
            params.append(str(group_id).strip())
        if status is not None:
            clauses.append("status = ?")
            params.append(str(status))
        if dry_run is not None:
            clauses.append("dry_run = ?")
            params.append(1 if dry_run else 0)
        if trigger_kind is not None:
            clauses.append("trigger_kind = ?")
            params.append(str(trigger_kind))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.extend([max(1, int(limit)), max(0, int(offset))])
        with closing(self._connect()) as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM auto_dream_runs
                {where}
                ORDER BY started_at DESC, id DESC
                LIMIT ? OFFSET ?
                """,
                tuple(params),
            ).fetchall()
        return [dict(row) for row in rows]

    def count_auto_dream_runs(
        self,
        *,
        group_id: int | str | None = None,
        status: str | None = None,
        dry_run: bool | None = None,
        trigger_kind: str | None = None,
    ) -> int:
        if self._unavailable:
            return 0
        clauses: list[str] = []
        params: list[Any] = []
        if group_id is not None:
            clauses.append("group_id = ?")
            params.append(str(group_id).strip())
        if status is not None:
            clauses.append("status = ?")
            params.append(str(status))
        if dry_run is not None:
            clauses.append("dry_run = ?")
            params.append(1 if dry_run else 0)
        if trigger_kind is not None:
            clauses.append("trigger_kind = ?")
            params.append(str(trigger_kind))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with closing(self._connect()) as conn:
            row = conn.execute(
                f"SELECT COUNT(*) AS cnt FROM auto_dream_runs {where}",
                tuple(params),
            ).fetchone()
        return int(row["cnt"]) if row is not None else 0

    def get_latest_auto_dream_runs_by_group(self) -> dict[str, dict[str, Any]]:
        if self._unavailable:
            return {}
        with closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT r.*
                FROM auto_dream_runs r
                JOIN (
                    SELECT group_id, MAX(started_at) AS max_started_at
                    FROM auto_dream_runs
                    GROUP BY group_id
                ) latest
                  ON r.group_id = latest.group_id
                 AND r.started_at = latest.max_started_at
                ORDER BY r.started_at DESC, r.id DESC
                """
            ).fetchall()
        result: dict[str, dict[str, Any]] = {}
        for row in rows:
            gid = str(row["group_id"])
            if gid not in result:
                result[gid] = dict(row)
        return result

    def has_running_auto_dream_run(self, group_id: int | str) -> bool:
        if self._unavailable:
            return False
        with closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT 1 FROM auto_dream_runs
                WHERE group_id = ? AND status = 'running'
                LIMIT 1
                """,
                (str(group_id).strip(),),
            ).fetchone()
        return row is not None

    def create_auto_dream_mutation(
        self,
        *,
        run_id: str,
        seq: int,
        group_id: int | str,
        target_domain: str,
        action: str,
        target_id: int | str,
        member_id: str = "",
        before_json: str | None = None,
        after_json: str | None = None,
        evidence_refs: Sequence[str] = (),
        reason: str = "",
        dry_run: bool = False,
        applied: bool = False,
        created_at: float | None = None,
    ) -> int:
        if self._unavailable:
            raise RuntimeError("LLMStore 数据库不可用")
        ts = time.time() if created_at is None else float(created_at)
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                """
                INSERT INTO auto_dream_mutations (
                    run_id, seq, group_id, target_domain, action, target_id,
                    member_id, before_json, after_json, evidence_refs_json,
                    reason, dry_run, applied, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(run_id),
                    int(seq),
                    str(group_id).strip(),
                    str(target_domain),
                    str(action),
                    str(target_id),
                    str(member_id or ""),
                    before_json,
                    after_json,
                    encode_evidence_refs(evidence_refs),
                    single_line_truncate(reason, 120),
                    1 if dry_run else 0,
                    1 if applied else 0,
                    ts,
                ),
            )
            return int(cur.lastrowid)

    def confirm_auto_dream_mutation(
        self,
        mutation_id: int,
        *,
        target_id: int | str | None = None,
        member_id: str | None = None,
        after_json: str | None = None,
    ) -> bool:
        if self._unavailable:
            raise RuntimeError("LLMStore 数据库不可用")
        updates: list[str] = ["applied = 1"]
        params: list[Any] = []
        if target_id is not None:
            updates.append("target_id = ?")
            params.append(str(target_id))
        if member_id is not None:
            updates.append("member_id = ?")
            params.append(str(member_id))
        if after_json is not None:
            updates.append("after_json = ?")
            params.append(after_json)
        params.append(int(mutation_id))
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                f"UPDATE auto_dream_mutations SET {', '.join(updates)} WHERE id = ?",
                tuple(params),
            )
            return cur.rowcount > 0

    def delete_auto_dream_mutation(self, mutation_id: int) -> bool:
        if self._unavailable:
            raise RuntimeError("LLMStore 数据库不可用")
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                "DELETE FROM auto_dream_mutations WHERE id = ?",
                (int(mutation_id),),
            )
            return cur.rowcount > 0

    def update_auto_dream_mutation_revert(
        self,
        mutation_id: int,
        *,
        revert_status: str,
        revert_detail: str = "",
    ) -> bool:
        if self._unavailable:
            raise RuntimeError("LLMStore 数据库不可用")
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                """
                UPDATE auto_dream_mutations
                SET revert_status = ?, revert_detail = ?
                WHERE id = ?
                """,
                (str(revert_status), str(revert_detail or ""), int(mutation_id)),
            )
            return cur.rowcount > 0

    def list_auto_dream_mutations(
        self,
        run_id: str,
        *,
        descending: bool = False,
        only_revertible: bool = False,
    ) -> list[dict[str, Any]]:
        if self._unavailable:
            return []
        order = "DESC" if descending else "ASC"
        extra = (
            " AND applied = 1 AND dry_run = 0 AND revert_status = 'none'"
            if only_revertible
            else ""
        )
        with closing(self._connect()) as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM auto_dream_mutations
                WHERE run_id = ?{extra}
                ORDER BY seq {order}
                """,
                (str(run_id),),
            ).fetchall()
        return [dict(row) for row in rows]

    def recover_unfinished_runs(
        self, boot_id: str, *, now: float | None = None
    ) -> dict[str, int]:
        """启动崩溃恢复（design-spec §4.3 第 5 点）。

        在同一 ``BEGIN IMMEDIATE`` 事务内：
        1. 将所有 ``status = 'running' AND boot_id != boot_id`` 的 Run 置为 ``failed``
           （``error_code = 'interrupted_by_restart'``，不推进游标）；
        2. 将上述中断 Run 残留的 ``applied = 0 AND dry_run = 0`` 意图行标记为
           ``revert_status = 'failed', revert_detail = 'indeterminate_before_commit_ack'``。
        """
        if self._unavailable:
            return {"recovered_runs": 0, "indeterminate_mutations": 0}
        ts = time.time() if now is None else float(now)
        current_boot = str(boot_id or "")
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            orphaned = conn.execute(
                """
                SELECT id FROM auto_dream_runs
                WHERE status = 'running' AND boot_id != ?
                """,
                (current_boot,),
            ).fetchall()
            if not orphaned:
                return {"recovered_runs": 0, "indeterminate_mutations": 0}
            run_ids = [str(r["id"]) for r in orphaned]
            placeholders = ",".join("?" for _ in run_ids)
            run_cur = conn.execute(
                f"""
                UPDATE auto_dream_runs
                SET status = 'failed',
                    error_code = 'interrupted_by_restart',
                    error_message = 'interrupted by process restart',
                    finished_at = ?
                WHERE id IN ({placeholders}) AND status = 'running'
                """,
                (ts, *run_ids),
            )
            mut_cur = conn.execute(
                f"""
                UPDATE auto_dream_mutations
                SET revert_status = 'failed',
                    revert_detail = 'indeterminate_before_commit_ack'
                WHERE run_id IN ({placeholders})
                  AND applied = 0
                  AND dry_run = 0
                """,
                tuple(run_ids),
            )
            return {
                "recovered_runs": int(run_cur.rowcount),
                "indeterminate_mutations": int(mut_cur.rowcount),
            }

    def purge_expired_runs(
        self, *, retention_days: int = 90, now: float | None = None
    ) -> int:
        if self._unavailable:
            return 0
        ts = time.time() if now is None else float(now)
        cutoff = ts - max(1, int(retention_days)) * 86400.0
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                """
                DELETE FROM auto_dream_runs
                WHERE finished_at IS NOT NULL AND finished_at < ?
                """,
                (cutoff,),
            )
            return int(cur.rowcount)
