"""SQLite-backed persistent store for 牛牛大作战 user data."""

from __future__ import annotations

from contextlib import closing
import logging
import random
import sqlite3
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Optional

from quickquip.common.sqlite_utils import (
    SqliteInitRetry,
    configure_connection,
    enable_wal,
)
from quickquip.games.config import NiuNiuConfig
from quickquip.games.niuniu.text import NiuNiuText, default_text, load_niuniu_text

logger = logging.getLogger(__name__)
_BUSY_TIMEOUT_MS = 10_000


class FencingConflictError(RuntimeError):
    """A player changed before a duel could commit."""


def _roll_lognormal(sigma: float) -> float:
    """Roll a log10-symmetric luck value: lg(x) ~ N(0, σ).

    No hard bounds or rounding — extreme values (1e-9 or 1e9) are rare but possible.
    σ=1 → ±1σ = [0.1, 10], median = 1.0.
    """
    return 10.0 ** random.gauss(0.0, sigma)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _overlay_by_key(
    base: list[dict], override: list[dict], key
) -> list[dict]:
    """Overlay *override* entries onto *base* by *key*, preserving base order.

    Same-key entries are replaced in place; new keys are appended.
    """
    merged = list(base)
    index = {key(e): i for i, e in enumerate(merged)}
    for e in override:
        k = key(e)
        if k in index:
            merged[index[k]] = e
        else:
            index[k] = len(merged)
            merged.append(e)
    return merged


def _merge_text(base: NiuNiuText, override: NiuNiuText) -> NiuNiuText:
    """Merge a partial custom text file over *base*.

    List fields keyed by event name (glue_events / fence_events /
    fence_no_target) or by range (glue_length_comments / luck_glue /
    luck_fence) are overlaid entry-by-entry; dict fields are merged per key.
    Anything the override leaves empty falls back to *base* wholesale.
    """
    out = NiuNiuText()
    out.glue_events = _overlay_by_key(
        base.glue_events, override.glue_events, lambda e: e["name"]
    )
    out.fence_events = _overlay_by_key(
        base.fence_events, override.fence_events, lambda e: e["name"]
    )
    out.fence_no_target = _overlay_by_key(
        base.fence_no_target, override.fence_no_target, lambda e: e["name"]
    )
    out.glue_length_comments = _overlay_by_key(
        base.glue_length_comments,
        override.glue_length_comments,
        lambda e: (e["min"], e["max"]),
    )
    out.luck_glue = _overlay_by_key(
        base.luck_glue, override.luck_glue, lambda e: (e["min"], e["max"])
    )
    out.luck_fence = _overlay_by_key(
        base.luck_fence, override.luck_fence, lambda e: (e["min"], e["max"])
    )
    for attr in ("fence_shared", "fence_bot", "cd", "commands"):
        merged = dict(getattr(base, attr))
        merged.update(getattr(override, attr))
        setattr(out, attr, merged)
    return out


def _random_initial_length(store: NiuNiuStore) -> float:
    """30th-percentile initial length × 0.9, or 10.0 for the first user."""
    with closing(store._connect()) as conn:
        row = conn.execute("SELECT COUNT(*) AS c FROM niuniu_users").fetchone()
        total = row["c"] if row else 0
        if total == 0:
            return 10.0
        idx = min(int(total * 0.3), total - 1)
        row = conn.execute(
            "SELECT length FROM niuniu_users ORDER BY length ASC LIMIT 1 OFFSET ?",
            (idx,),
        ).fetchone()
    if row is None:
        return 10.0
    return round(row["length"] * 0.9, 2)


class NiuNiuStore:
    """SQLite-backed persistent store for 牛牛大作战 user data."""

    def __init__(self, path: str = "data/niuniu.db", config: NiuNiuConfig | None = None,
                 *, text_modes=None):
        self.path = Path(path)
        self.config = config or NiuNiuConfig()
        from quickquip.configuration.text_modes import TextModeRepository
        self.text_modes = text_modes or TextModeRepository()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init_retry = SqliteInitRetry(cooldown_seconds=60.0)
        try:
            self._ensure_schema()
        except sqlite3.Error as exc:
            logger.error("NiuNiuStore 数据库初始化失败 (%s)：%s", self.path, exc)
            self._init_retry.mark_unavailable()
        self.texts: dict[str, NiuNiuText] = self._load_texts()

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
        if not self._init_retry.maybe_retry(self._ensure_schema, label="NiuNiuStore"):
            raise RuntimeError("牛牛大作战 数据库不可用")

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

    def connect(self) -> sqlite3.Connection:
        """Return a new SQLite connection with row_factory and per-connection PRAGMAs set."""
        self._require_available()
        return self._connect()

    def _ensure_schema(self) -> None:
        with closing(self._raw_connect()) as conn:
            enable_wal(conn, busy_timeout_ms=_BUSY_TIMEOUT_MS)
            with conn:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS niuniu_users (
                        uid        TEXT PRIMARY KEY,
                        length     REAL NOT NULL DEFAULT 0,
                        luck       REAL NOT NULL DEFAULT 1.0,
                        luck_date  TEXT NOT NULL DEFAULT '',
                        fence_luck REAL NOT NULL DEFAULT 1.0,
                        fence_luck_date TEXT NOT NULL DEFAULT '',
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS niuniu_records (
                        id            INTEGER PRIMARY KEY AUTOINCREMENT,
                        uid           TEXT NOT NULL,
                        action        TEXT NOT NULL,
                        origin_length REAL NOT NULL,
                        new_length    REAL NOT NULL,
                        created_at    TEXT NOT NULL
                    );

                    CREATE INDEX IF NOT EXISTS idx_records_uid
                    ON niuniu_records(uid, id DESC);

                    """
                )
        self._migrate()

    def _migrate(self) -> None:
        """Add columns added after the initial schema release."""
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute("PRAGMA table_info('niuniu_users')")
            cols = {r["name"] for r in cur.fetchall()}
            if "luck" not in cols:
                conn.execute(
                    "ALTER TABLE niuniu_users ADD COLUMN luck REAL NOT NULL DEFAULT 1.0"
                )
            if "luck_date" not in cols:
                conn.execute(
                    "ALTER TABLE niuniu_users ADD COLUMN luck_date TEXT NOT NULL DEFAULT ''"
                )
            if "fence_luck" not in cols:
                conn.execute(
                    "ALTER TABLE niuniu_users ADD COLUMN fence_luck REAL NOT NULL DEFAULT 1.0"
                )
            if "fence_luck_date" not in cols:
                conn.execute(
                    "ALTER TABLE niuniu_users ADD COLUMN fence_luck_date TEXT NOT NULL DEFAULT ''"
                )
            conn.commit()

    # ── text sets ─────────────────────────────────────────────────────

    def _load_texts(self) -> dict[str, NiuNiuText]:
        """Load all text sets; 'default' is always present (from built-ins).

        Custom text files are partial overrides: entries they define replace
        the matching built-in entry (by event name / range / dict key) and
        everything they omit keeps the built-in default.
        """
        texts: dict[str, NiuNiuText] = {"default": default_text()}
        cfg = self.config
        for mode_name, path_attr in [("safe", "niuniu_safe_text_path")]:
            path = getattr(cfg, path_attr, "")
            if path:
                loaded = load_niuniu_text(path)
                texts[mode_name] = _merge_text(texts["default"], loaded)
        # Also try loading a custom default from config
        default_path = getattr(cfg, "niuniu_text_path", "")
        if default_path:
            loaded = load_niuniu_text(default_path)
            if loaded.glue_events:
                # Only replace if the file actually had content
                texts["default"] = _merge_text(default_text(), loaded)
        return texts

    def get_text(self, group_id: str) -> NiuNiuText:
        """Return the NiuNiuText for *group_id*, respecting its mode setting."""
        self._require_available()
        mode = self.get_group_text_mode(group_id)
        return self.texts.get(mode, self.texts["default"])

    def get_group_text_mode(self, group_id: str) -> str:
        return self.text_modes.get(str(group_id))

    def set_group_text_mode(self, group_id: str, mode: str) -> bool:
        if mode not in self.texts:
            return False
        self.text_modes.set(str(group_id), mode)
        return True

    # ── daily glue luck (打胶运势) ──────────────────────────────────────

    @staticmethod
    def _today_str() -> str:
        return date.today().isoformat()

    def _roll_daily_glue_luck(self, uid: str) -> float:
        luck = _roll_lognormal(self.config.luck_sigma)
        today = self._today_str()
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE niuniu_users SET luck = ?, luck_date = ? WHERE uid = ?",
                (luck, today, uid),
            )
            conn.commit()
        return luck

    def get_glue_luck(self, uid: str) -> float:
        self._require_available()
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT luck, luck_date FROM niuniu_users WHERE uid = ?", (uid,)
            ).fetchone()
        if row is None:
            return 1.0
        if row["luck_date"] != self._today_str():
            return self._roll_daily_glue_luck(uid)
        return row["luck"]

    def set_glue_luck(self, uid: str, value: float) -> None:
        self._require_available()
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE niuniu_users SET luck = ?, luck_date = ? WHERE uid = ?",
                (round(value, 2), self._today_str(), uid),
            )
            conn.commit()

    # ── daily fence luck (击剑运势) ────────────────────────────────────

    def _roll_daily_fence_luck(self, uid: str) -> float:
        luck = _roll_lognormal(self.config.fence_luck_sigma)
        today = self._today_str()
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE niuniu_users SET fence_luck = ?, fence_luck_date = ? WHERE uid = ?",
                (luck, today, uid),
            )
            conn.commit()
        return luck

    def get_fence_luck(self, uid: str) -> float:
        self._require_available()
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT fence_luck, fence_luck_date FROM niuniu_users WHERE uid = ?",
                (uid,),
            ).fetchone()
        if row is None:
            return 1.0
        if row["fence_luck_date"] != self._today_str():
            return self._roll_daily_fence_luck(uid)
        return row["fence_luck"]

    def set_fence_luck(self, uid: str, value: float) -> None:
        self._require_available()
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE niuniu_users SET fence_luck = ?, fence_luck_date = ? WHERE uid = ?",
                (round(value, 2), self._today_str(), uid),
            )
            conn.commit()

    # ── user CRUD ───────────────────────────────────────────────────────

    def exists(self, uid: str) -> bool:
        self._require_available()
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT 1 FROM niuniu_users WHERE uid = ?", (uid,)
            ).fetchone()
            return row is not None

    def get_length(self, uid: str) -> Optional[float]:
        self._require_available()
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT length FROM niuniu_users WHERE uid = ?", (uid,)
            ).fetchone()
            return row["length"] if row else None

    def register(self, uid: str) -> float:
        """Create a new niuniu with random initial length. Returns the length."""
        self._require_available()
        length = _random_initial_length(self)
        now = _utc_now()
        cfg = self.config
        glue_luck = _roll_lognormal(cfg.luck_sigma)
        fence_luck = _roll_lognormal(cfg.fence_luck_sigma)
        today = self._today_str()
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "INSERT INTO niuniu_users "
                "(uid, length, luck, luck_date, fence_luck, "
                "fence_luck_date, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (uid, length, glue_luck, today, fence_luck, today, now, now),
            )
            conn.execute(
                "INSERT INTO niuniu_records "
                "(uid, action, origin_length, new_length, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (uid, "register", 0, round(length, 2), now),
            )
            conn.commit()
        return length

    def unsubscribe(self, uid: str) -> Optional[float]:
        self._require_available()
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT length FROM niuniu_users WHERE uid = ?", (uid,)
            ).fetchone()
            if row is None:
                conn.rollback()
                return None
            old = row["length"]
            conn.execute("DELETE FROM niuniu_users WHERE uid = ?", (uid,))
            conn.execute(
                "INSERT INTO niuniu_records "
                "(uid, action, origin_length, new_length, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (uid, "unsubscribe", round(old, 2), 0, _utc_now()),
            )
            conn.commit()
        return old

    def update_length(self, uid: str, new_length: float) -> None:
        self._require_available()
        now = _utc_now()
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE niuniu_users SET length = ?, updated_at = ? WHERE uid = ?",
                (round(new_length, 2), now, uid),
            )
            conn.commit()

    def adjust_length(
        self, uid: str, new_length: float, *, action: str = "admin_adjust"
    ) -> Optional[float]:
        """Atomically update length and append a history record. Returns old length or None."""
        self._require_available()
        now = _utc_now()
        rounded_new = round(new_length, 2)
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT length FROM niuniu_users WHERE uid = ?", (uid,)
            ).fetchone()
            if row is None:
                conn.rollback()
                return None
            old_length = float(row["length"])
            conn.execute(
                "UPDATE niuniu_users SET length = ?, updated_at = ? WHERE uid = ?",
                (rounded_new, now, uid),
            )
            conn.execute(
                "INSERT INTO niuniu_records "
                "(uid, action, origin_length, new_length, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (uid, action, round(old_length, 2), rounded_new, now),
            )
            conn.commit()
        return old_length

    def commit_fencing(self, updates: list[tuple[str, float, float, str]]) -> None:
        """Commit player lengths and corresponding duel records in one transaction."""
        self._require_available()
        now = _utc_now()
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                for uid, origin, new, action in updates:
                    cursor = conn.execute(
                        "UPDATE niuniu_users SET length=?, updated_at=? WHERE uid=? AND length=?",
                        (round(new, 2), now, uid, origin),
                    )
                    if cursor.rowcount != 1:
                        raise FencingConflictError("牛牛数值已变化，请重试")
                    conn.execute(
                        "INSERT INTO niuniu_records "
                        "(uid, action, origin_length, new_length, created_at) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (uid, action, round(origin, 2), round(new, 2), now),
                    )
                conn.commit()
            except BaseException:
                conn.rollback()
                raise

    def count(self) -> int:
        self._require_available()
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT COUNT(*) AS c FROM niuniu_users").fetchone()
            return row["c"] if row else 0

    # ── records ─────────────────────────────────────────────────────────

    def _add_record(self, uid: str, action: str, origin: float, new: float) -> None:
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "INSERT INTO niuniu_records "
                "(uid, action, origin_length, new_length, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (uid, action, round(origin, 2), round(new, 2), _utc_now()),
            )
            conn.commit()

    def get_records(self, uid: str, limit: int = 10) -> list[dict]:
        self._require_available()
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT action, origin_length, new_length, created_at "
                "FROM niuniu_records WHERE uid = ? ORDER BY id DESC LIMIT ?",
                (uid, limit),
            ).fetchall()
        return [
            {
                "action": r["action"],
                "origin_length": r["origin_length"],
                "new_length": r["new_length"],
                "diff": round(r["new_length"] - r["origin_length"], 2),
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    def latest_record_time(self, uid: str, action: str) -> str:
        self._require_available()
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT created_at FROM niuniu_records "
                "WHERE uid = ? AND action = ? ORDER BY id DESC LIMIT 1",
                (uid, action),
            ).fetchone()
            return row["created_at"] if row else "暂无记录"

    # ── ranking ─────────────────────────────────────────────────────────

    def rank_by_length(self, limit: int = 10, user_ids: list[str] | None = None) -> list[dict]:
        """Rank by descending length (positive only)."""
        self._require_available()
        with closing(self._connect()) as conn:
            if user_ids:
                placeholders = ",".join("?" for _ in user_ids)
                rows = conn.execute(
                    f"SELECT uid, length FROM niuniu_users "
                    f"WHERE length > 0 AND uid IN ({placeholders}) "
                    f"ORDER BY length DESC LIMIT ?",
                    [*user_ids, limit],
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT uid, length FROM niuniu_users "
                    "WHERE length > 0 ORDER BY length DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [{"uid": r["uid"], "length": r["length"]} for r in rows]

    def rank_by_depth(self, limit: int = 10, user_ids: list[str] | None = None) -> list[dict]:
        """Rank by ascending length (most negative = deepest)."""
        self._require_available()
        with closing(self._connect()) as conn:
            if user_ids:
                placeholders = ",".join("?" for _ in user_ids)
                rows = conn.execute(
                    f"SELECT uid, length FROM niuniu_users "
                    f"WHERE length < 0 AND uid IN ({placeholders}) "
                    f"ORDER BY length ASC LIMIT ?",
                    [*user_ids, limit],
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT uid, length FROM niuniu_users "
                    "WHERE length < 0 ORDER BY length ASC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [{"uid": r["uid"], "length": abs(r["length"])} for r in rows]

    def rank_by_natural(self, limit: int = 10, user_ids: list[str] | None = None) -> list[dict]:
        """Rank all users by signed length descending."""
        self._require_available()
        with closing(self._connect()) as conn:
            if user_ids:
                placeholders = ",".join("?" for _ in user_ids)
                rows = conn.execute(
                    f"SELECT uid, length FROM niuniu_users "
                    f"WHERE uid IN ({placeholders}) "
                    f"ORDER BY length DESC LIMIT ?",
                    [*user_ids, limit],
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT uid, length FROM niuniu_users ORDER BY length DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [{"uid": r["uid"], "length": r["length"]} for r in rows]

    def rank_by_absolute(self, limit: int = 10, user_ids: list[str] | None = None) -> list[dict]:
        """Rank all users by ABS(length) descending."""
        self._require_available()
        with closing(self._connect()) as conn:
            if user_ids:
                placeholders = ",".join("?" for _ in user_ids)
                rows = conn.execute(
                    f"SELECT uid, length FROM niuniu_users "
                    f"WHERE uid IN ({placeholders}) "
                    f"ORDER BY ABS(length) DESC LIMIT ?",
                    [*user_ids, limit],
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT uid, length FROM niuniu_users ORDER BY ABS(length) DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [{"uid": r["uid"], "length": r["length"]} for r in rows]

    def get_rank_position(self, uid: str, type: str = "natural") -> int:
        """Return the 1-based rank of *uid*.

        *type* selects the ranking:
        - "natural":  signed length DESC across all users
        - "absolute": ABS(length) DESC across all users
        - "length":   among positive-length users only (-1 if length <= 0)
        - "depth":    among negative-length users only (-1 if length >= 0)
        """
        self._require_available()
        length = self.get_length(uid)
        if length is None:
            return -1

        with closing(self._connect()) as conn:
            if type == "natural":
                row = conn.execute(
                    "SELECT COUNT(*) AS c FROM niuniu_users WHERE length > ?",
                    (length,),
                ).fetchone()
            elif type == "absolute":
                row = conn.execute(
                    "SELECT COUNT(*) AS c FROM niuniu_users WHERE ABS(length) > ?",
                    (abs(length),),
                ).fetchone()
            elif type == "length":
                if length <= 0:
                    return -1
                row = conn.execute(
                    "SELECT COUNT(*) AS c FROM niuniu_users WHERE length > ? AND length > 0",
                    (length,),
                ).fetchone()
            elif type == "depth":
                if length >= 0:
                    return -1
                row = conn.execute(
                    "SELECT COUNT(*) AS c FROM niuniu_users WHERE length < ? AND length < 0",
                    (length,),
                ).fetchone()
            else:
                return -1
            return (row["c"] if row else 0) + 1
