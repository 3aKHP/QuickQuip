"""EpochEventsStoreMixin：纪元推进事件的落库与读取（旁路事件表）。

真值仍在 EpochManager 进程内存；本表只记录锚点推进的时序事实，服务
Web Admin 纪元看板的历史时间轴（悬崖标注/纪元分段/驱逐统计）与生产
排障（"为什么忘了"不再翻日志）。写入频率 = 推进频率（低频），调用方
（epoch.py）自带失败容忍，本 mixin 不做重试。
"""

from __future__ import annotations

import logging
import sqlite3
import threading
from datetime import datetime, timedelta, timezone

from quickquip.llm.epoch import row_budget
from quickquip.llm.store_parts._base import _utc_now
from quickquip.llm.store_parts.publication import history_range_query, read_history_range

logger = logging.getLogger(__name__)

# 驱逐统计的扫描上限：clear 等大范围事件的 token 求和封顶（超出按截断值，
# rows 计数仍精确——COUNT 不受此限）。
_EVICTED_SCAN_CAP = 4096

# 事件表保留窗口：与看板最大 range（90d）及 usage 计量保留对齐；按日节流清理。
_EPOCH_EVENTS_RETENTION_DAYS = 90
_EPOCH_EVENTS_CLEANUP_LOCK = threading.Lock()


def read_epoch_events(
    conn: sqlite3.Connection, scope: str, *, cutoff: str | None = None,
    provider_id: str | None = None, model: str | None = None, limit: int = 500,
) -> list[dict[str, object]]:
    """Read the latest events in time order, including events written before publication floors."""
    clauses = ["scope_key = ?"]
    params: list[object] = [scope]
    if cutoff:
        clauses.append("ts >= ?")
        params.append(cutoff)
    if provider_id:
        clauses.append("provider_id = ?")
        params.append(provider_id)
    if model:
        clauses.append("model = ?")
        params.append(model)
    params.append(max(1, min(int(limit), 2000)))
    rows = conn.execute(f"""
        SELECT * FROM (
            SELECT * FROM epoch_events WHERE {' AND '.join(clauses)} ORDER BY id DESC LIMIT ?
        ) ORDER BY id ASC
    """, params).fetchall()
    fields = (
        "ts", "provider_id", "model", "reason", "old_anchor_id", "new_anchor_id",
        "old_floor_seq", "new_floor_seq", "epoch_tokens", "evicted_rows", "evicted_tokens",
    )
    return [
        {field: values.get(field) for field in fields}
        for values in map(dict, rows)
    ]


def _range_totals(
    conn: sqlite3.Connection, query: str, params: list[object], *,
    scan_cap: int, newest_first: bool = False,
) -> tuple[int, int]:
    total = conn.execute(f"SELECT COUNT(*) FROM ({query})", params).fetchone()[0]
    rows = read_history_range(conn, query, params, limit=scan_cap, newest_first=newest_first)
    return int(total), sum(row_budget(dict(row)) for row in rows)


def read_epoch_window(
    conn: sqlite3.Connection, scope: str, anchor_id: int, *,
    floor_seq: int | None, before_ts: str | None, before: int, limit: int,
) -> dict[str, object]:
    """Read metadata for an epoch and the retained rows preceding its window."""
    boundary = anchor_id if floor_seq is None else floor_seq
    window_query, window_args = history_range_query(
        scope, boundary, None, by_publication=floor_seq is not None, before_ts=before_ts,
    )
    out_query, out_args = history_range_query(
        scope, 0, boundary, by_publication=floor_seq is not None, before_ts=before_ts,
    )
    window = read_history_range(conn, window_query, window_args, limit=limit)
    out = read_history_range(conn, out_query, out_args, limit=before, newest_first=True)
    scan_cap = 2000
    out_rows, out_tokens = _range_totals(
        conn, out_query, out_args, scan_cap=scan_cap, newest_first=True,
    )
    roles = {"assistant": "bot", "user": "user"}

    def metadata(row: sqlite3.Row) -> dict[str, object]:
        return {
            "id": int(row["id"]),
            "role": roles.get(row["role"], "other"),
            "tokens": row_budget(dict(row)),
            "ts": row["created_at"],
        }

    return {
        "anchor_id": anchor_id,
        "floor_seq": floor_seq,
        "window": [metadata(row) for row in window],
        "out": [metadata(row) for row in out],
        "out_total_rows": out_rows,
        "out_total_tokens": out_tokens,
        "out_tokens_approx": out_rows > scan_cap,
    }


class EpochEventsStoreMixin:
    """纪元事件存储域。依赖 _StoreBase 的 _connect / _unavailable。"""

    def record_epoch_event(
        self,
        *,
        scope_key: str,
        provider_id: str,
        model: str,
        reason: str,
        old_anchor_id: int,
        new_anchor_id: int | None,
        old_floor_seq: int | None = None,
        new_floor_seq: int | None = None,
        epoch_tokens: int = -1,
        evicted_rows: int = 0,
        evicted_tokens: int = 0,
    ) -> None:
        """记录纪元重建原因与窗口变化，允许原锚点重建。"""
        if self._unavailable:
            raise RuntimeError("LLM存储 数据库不可用")
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO epoch_events (
                    ts, scope_key, provider_id, model, reason,
                    old_anchor_id, new_anchor_id, old_floor_seq, new_floor_seq,
                    epoch_tokens, evicted_rows, evicted_tokens
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    _utc_now(),
                    scope_key,
                    provider_id,
                    model,
                    reason,
                    int(old_anchor_id),
                    None if new_anchor_id is None else int(new_anchor_id),
                    old_floor_seq,
                    new_floor_seq,
                    int(epoch_tokens),
                    int(evicted_rows),
                    int(evicted_tokens),
                ),
            )
        try:
            self._cleanup_epoch_events_if_due()
        except sqlite3.Error:
            logger.warning("epoch_events 过期清理失败（不影响事件落库）", exc_info=True)

    def _cleanup_epoch_events_if_due(self) -> None:
        """按日节流清理过期事件：表只增不减会无界累积，窗口与看板 90d 对齐。"""
        today = _utc_now()[:10]
        if self._epoch_events_cleanup_date == today:
            return
        with _EPOCH_EVENTS_CLEANUP_LOCK:
            if self._epoch_events_cleanup_date == today:
                return
            cutoff = (
                datetime.now(timezone.utc) - timedelta(days=_EPOCH_EVENTS_RETENTION_DAYS)
            ).isoformat()
            with self._connect() as conn:
                conn.execute("DELETE FROM epoch_events WHERE ts < ?", (cutoff,))
            self._epoch_events_cleanup_date = today

    def list_epoch_events(
        self,
        scope_key: str,
        *,
        cutoff: str | None = None,
        provider_id: str | None = None,
        model: str | None = None,
        limit: int = 500,
    ) -> list[dict[str, object]]:
        """按 scope 读取推进事件（id ASC = 时间序），供看板时间轴。

        超限保留最新若干条（内层 DESC 截断、外层回正序）：丢最新事件会让
        最近时刻的锚点推导停在过期值，比丢最旧的危害大。
        """
        if self._unavailable:
            raise RuntimeError("LLM存储 数据库不可用")
        with self._connect() as conn:
            return read_epoch_events(
                conn, scope_key, cutoff=cutoff, provider_id=provider_id, model=model, limit=limit,
            )

    def conversation_range_stats(
        self, scope_key: str, start_id: int, end_id: int | None = None, *,
        floor_seq: int | None = None, end_seq: int | None = None,
    ) -> tuple[int, int]:
        """Count visible rows in a half-open range and estimate their prompt tokens."""
        if self._unavailable:
            raise RuntimeError("LLM存储 数据库不可用")
        start, end = (start_id, end_id) if floor_seq is None else (floor_seq, end_seq)
        query, params = history_range_query(
            scope_key, start, end, by_publication=floor_seq is not None,
        )
        with self._connect() as conn:
            conn.execute("BEGIN")
            return _range_totals(conn, query, params, scan_cap=_EVICTED_SCAN_CAP)
