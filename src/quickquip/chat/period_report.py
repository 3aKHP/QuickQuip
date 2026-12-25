"""群周报 / 群月报存储与窗口计算。

周报/月报数据源为聊天归档（chat_archive，always-on）。周报全量消息经
压缩序列化（period_serializer.serialize_period_chat）传给 LLM；月报由
period_serializer.build_monthly_chat_input 按周公平预算组装输入
（llm/summarize.py: generate_period_report）。

- PeriodReportStore：SQLite 存储，按 (group_id, period_type, period_key) 唯一。
- PeriodReportEnabledGroups：周/月各自独立的 opt-in 群集合。
- sample_messages_by_day：按天均匀抽样的通用工具（月报组装内部同类策略）。
- period_key_for：生成 ISO 周号（2026-W24）或年月（2026-06）。
"""

from __future__ import annotations

import logging
import sqlite3
from collections import defaultdict
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from quickquip.chat.config import BEIJING_TIMEZONE
from quickquip.chat.report_publication import BLOCKED_PARAMS, BLOCKED_SQL, record_delivery
from quickquip.common.opt_in_groups import OptInGroupSet
from quickquip.common.paths import PERIOD_REPORTS_DB_PATH

logger = logging.getLogger(__name__)

_LOCAL_TZ = ZoneInfo(BEIJING_TIMEZONE)

# period_type 取值
PERIOD_WEEKLY = "weekly"
PERIOD_MONTHLY = "monthly"
_VALID_PERIOD_TYPES = {PERIOD_WEEKLY, PERIOD_MONTHLY}


def period_key_for(period_type: str, ref_date: date) -> str:
    """生成 period 标识：周报为 ISO 周号（2026-W24），月报为年月（2026-06）。

    ref_date 通常为"上一个完整周期里的任意一天"（如周一凌晨生成的周报，ref_date 取上周内某天）。
    """
    if period_type == PERIOD_WEEKLY:
        iso_year, iso_week, _ = ref_date.isocalendar()
        return f"{iso_year}-W{iso_week:02d}"
    if period_type == PERIOD_MONTHLY:
        return f"{ref_date.year:04d}-{ref_date.month:02d}"
    raise ValueError(f"未知 period_type: {period_type!r}")


def period_label_for(period_type: str, period_key: str) -> str:
    """人类可读的周期标签（用于 LLM prompt）。"""
    if period_type == PERIOD_WEEKLY:
        # period_key 形如 2026-W24，解析出 ISO 年和周号
        iso_year, week_num = period_key.split("-W")
        return f"{iso_year} 年第 {int(week_num)} 周"
    if period_type == PERIOD_MONTHLY:
        year, month = period_key.split("-")
        return f"{year} 年 {int(month)} 月"
    return period_key


def sample_messages_by_day(
    messages: list[dict],
    per_day: int,
) -> list[dict]:
    """按本地日期分组，每组均匀抽取至多 per_day 条，合并后按时间戳排序。

    保证覆盖全周期（每天都被采到），同时控制总量。采用等距抽样（确定性，不依赖随机种子）。
    """
    if per_day <= 0 or not messages:
        return []

    by_day: dict[date, list[dict]] = defaultdict(list)
    for entry in messages:
        ts = float(entry.get("ts", 0))
        day = datetime.fromtimestamp(ts, tz=_LOCAL_TZ).date()
        by_day[day].append(entry)

    sampled: list[dict] = []
    for day in sorted(by_day.keys()):
        bucket = by_day[day]
        if len(bucket) <= per_day:
            sampled.extend(bucket)
        else:
            # 均匀抽取：按时间戳排序后等距取 per_day 个
            bucket.sort(key=lambda x: float(x.get("ts", 0)))
            step = len(bucket) / per_day
            indices = [int(i * step) for i in range(per_day)]
            sampled.extend(bucket[i] for i in indices)

    sampled.sort(key=lambda x: float(x.get("ts", 0)))
    return sampled


class PeriodReportStore:
    """SQLite store for weekly/monthly group reports.

    唯一键 (group_id, period_type, period_key)：同一群同一周期只保留最新一篇。
    """

    def __init__(self, db_path: str | Path = PERIOD_REPORTS_DB_PATH):
        from quickquip.common.sqlite_utils import SqliteInitRetry

        self.db_path = Path(db_path)
        self._init_retry = SqliteInitRetry(cooldown_seconds=60.0)
        try:
            self._init_db()
        except sqlite3.Error as exc:
            logger.error("PeriodReportStore 数据库初始化失败 (%s)：%s", self.db_path, exc)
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
        if not self._init_retry.maybe_retry(self._init_db, label="PeriodReportStore"):
            raise RuntimeError("周期报告数据库不可用")

    def _raw_connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _connect(self) -> sqlite3.Connection:
        from quickquip.common.sqlite_utils import configure_connection

        conn = self._raw_connect()
        try:
            configure_connection(conn, busy_timeout_ms=10_000)
        except Exception:
            conn.close()
            raise
        return conn

    def _init_db(self) -> None:
        from quickquip.common.sqlite_utils import enable_wal

        with closing(self._raw_connect()) as conn:
            enable_wal(conn, busy_timeout_ms=10_000)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS period_reports (
                    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
                    group_id           TEXT NOT NULL,
                    period_type        TEXT NOT NULL,
                    period_key         TEXT NOT NULL,
                    generated_at       TEXT NOT NULL,
                    published_at       TEXT DEFAULT NULL,
                    publish_attempts   INTEGER NOT NULL DEFAULT 0,
                    last_publish_error TEXT DEFAULT NULL,
                    model_used         TEXT,
                    run_id             TEXT,
                    char_count         INTEGER,
                    content            TEXT NOT NULL,
                    UNIQUE(group_id, period_type, period_key)
                )
            """)
            # Migrate: add columns if this DB predates them
            conn.execute("BEGIN IMMEDIATE")
            cols = {
                row["name"] for row in conn.execute("PRAGMA table_info(period_reports)").fetchall()
            }
            for name, ddl in (
                ("run_id", "ALTER TABLE period_reports ADD COLUMN run_id TEXT"),
                (
                    "publish_attempts",
                    "ALTER TABLE period_reports ADD COLUMN publish_attempts "
                    "INTEGER NOT NULL DEFAULT 0",
                ),
                (
                    "last_publish_error",
                    "ALTER TABLE period_reports ADD COLUMN last_publish_error TEXT DEFAULT NULL",
                ),
            ):
                if name not in cols:
                    conn.execute(ddl)
            conn.commit()

    def upsert(
        self,
        group_id: int | str,
        period_type: str,
        period_key: str,
        content: str,
        model_used: str | None = None,
        run_id: str | None = None,
    ) -> None:
        self._require_available()
        if period_type not in _VALID_PERIOD_TYPES:
            raise ValueError(f"未知 period_type: {period_type!r}")
        generated_at = datetime.now(tz=timezone.utc).isoformat()
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT INTO period_reports
                    (group_id, period_type, period_key, generated_at, model_used,
                     run_id, char_count, content)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(group_id, period_type, period_key) DO UPDATE SET
                    generated_at       = excluded.generated_at,
                    model_used         = excluded.model_used,
                    run_id             = excluded.run_id,
                    char_count         = excluded.char_count,
                    content            = excluded.content,
                    published_at       = NULL,
                    publish_attempts   = 0,
                    last_publish_error = NULL
                """,
                (str(group_id), period_type, period_key, generated_at,
                 model_used, run_id, len(content), content),
            )
            conn.commit()

    def get(self, group_id: int | str, period_type: str, period_key: str) -> dict | None:
        self._require_available()
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM period_reports "
                "WHERE group_id = ? AND period_type = ? AND period_key = ?",
                (str(group_id), period_type, period_key),
            ).fetchone()
            return dict(row) if row else None

    def get_unpublished(self, period_type: str) -> list[dict]:
        """返回指定周期内等待调度的报告。"""
        self._require_available()
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM period_reports WHERE period_type = ? AND published_at IS NULL "
                f"AND NOT ({BLOCKED_SQL}) ORDER BY period_key, group_id",
                (period_type, *BLOCKED_PARAMS),
            ).fetchall()
            return [dict(r) for r in rows]

    def mark_published(
        self, group_id: int | str, period_type: str, period_key: str,
        *, expected: dict | None = None,
    ) -> bool:
        self._require_available()
        with closing(self._connect()) as conn:
            key = (str(group_id), period_type, period_key)
            return record_delivery(conn, key, expected) is not None

    def mark_blocked(
        self, group_id: int | str, period_type: str, period_key: str,
        *, expected: dict,
    ) -> bool:
        self._require_available()
        with closing(self._connect()) as conn:
            return record_delivery(
                conn, (str(group_id), period_type, period_key), expected, blocked=True,
            ) is not None

    def record_publish_failure(
        self, group_id: int | str, period_type: str, period_key: str,
        error: str, *, expected: dict | None = None,
    ) -> int | None:
        self._require_available()
        with closing(self._connect()) as conn:
            return record_delivery(
                conn, (str(group_id), period_type, period_key), expected, failure=error,
            )


class PeriodReportEnabledGroups(OptInGroupSet):
    """管理某个 period_type（weekly/monthly）的 opt-in 群集合（默认关闭）。"""

    def __init__(self, period_type: str, path: str | Path):
        if period_type not in _VALID_PERIOD_TYPES:
            raise ValueError(f"未知 period_type: {period_type!r}")
        self.period_type = period_type
        self.log_label = f"period_report[{period_type}]"
        super().__init__(path)


def compute_period_window(period_type: str, now: datetime) -> tuple[float, float, str, str]:
    """计算"上一个完整周期"的 [start_ts, end_ts) 窗口及对应的 period_key/label。

    - 周报：now 所在周的前一周（周一 00:00 到下周一 00:00）。
    - 月报：now 所在月的前一整月（1 日 00:00 到次月 1 日 00:00）。
    """
    if period_type == PERIOD_WEEKLY:
        # 本周一
        this_week_monday = (now - timedelta(days=now.weekday())).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        start = this_week_monday - timedelta(weeks=1)
        end = this_week_monday
        ref_date = start.date()  # 上周内任意一天都映射到同一 ISO 周
        key = period_key_for(period_type, ref_date)
        label = period_label_for(period_type, key)
        return start.timestamp(), end.timestamp(), key, label

    if period_type == PERIOD_MONTHLY:
        # 本月 1 日
        this_month_first = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        start = (this_month_first - timedelta(days=1)).replace(
            day=1, hour=0, minute=0, second=0, microsecond=0
        )
        end = this_month_first
        ref_date = start.date()
        key = period_key_for(period_type, ref_date)
        label = period_label_for(period_type, key)
        return start.timestamp(), end.timestamp(), key, label

    raise ValueError(f"未知 period_type: {period_type!r}")
