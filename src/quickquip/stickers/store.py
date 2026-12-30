"""表情包 SQLite WAL 仓储、三步租约物理文件管理与锁内原子 GC。

多进程并发契约（Bot 与 Web Admin 共用 ./data）：
- 所有写事务均使用 ``isolation_level=None`` + ``BEGIN IMMEDIATE`` + 显式 ``COMMIT``/``ROLLBACK``；
- 物理文件写入严格遵循三步租约协议：登记 ``sticker_blobs.pin_until`` → ``durable_write`` 落盘 →
  同事务 ``INSERT INTO stickers`` 并 ``ref_count + 1``；
- 删行与 LRU 淘汰在持有 ``BEGIN IMMEDIATE`` 写锁内扣减 ``ref_count``、级联清理 ``sticker_fileids``，
  并在 ``ref_count == 0 AND pin_until < now`` 时直接于锁内 ``unlink`` 物理文件。
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
import json
import logging
from pathlib import Path
import sqlite3
import time

from quickquip.common.fs_durability import durable_write, ensure_directory
from quickquip.common.paths import STICKERS_DB_PATH, STICKERS_DIR
from quickquip.common.sqlite_utils import (
    SqliteInitRetry,
    configure_connection,
    enable_wal,
)
from quickquip.stickers.hash_util import hamming_distance
from quickquip.stickers.models import (
    PUBLIC_SCOPE_KEY,
    StickerBlob,
    StickerGroupFlags,
    StickerNegativeRecord,
    StickerRecord,
    StickerSourceKind,
    StickerStatus,
)
from quickquip.stickers.preview import PreparedMediaAssets
from quickquip.stickers.sanitize import disambiguate_label

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1
DEFAULT_BLOB_PIN_SECONDS = 300.0
ORPHAN_FILE_GRACE_SECONDS = 600.0

_BLOB_SUBDIRS = ("originals", "previews", "thumbs")


class StickerConflictError(ValueError):
    """乐观锁版本冲突、唯一标签冲突或重复提升冲突（Web 层映射 HTTP 409）。"""

    def __init__(
        self,
        message: str,
        *,
        code: str = "conflict",
        existing_id: int | None = None,
        existing_label: str = "",
    ) -> None:
        super().__init__(message)
        self.code = code
        self.existing_id = existing_id
        self.existing_label = existing_label


class StickerStore:
    def __init__(
        self,
        db_path: Path | str = STICKERS_DB_PATH,
        blob_dir: Path | str = STICKERS_DIR,
    ) -> None:
        self.db_path = Path(db_path)
        self.blob_dir = Path(blob_dir)
        self.originals_dir = self.blob_dir / "originals"
        self.previews_dir = self.blob_dir / "previews"
        self.thumbs_dir = self.blob_dir / "thumbs"
        self._init_retry = SqliteInitRetry(cooldown_seconds=30.0)
        self._initialized = False
        self._try_init()

    def _connect(self, *, autocommit: bool = False) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=10.0,
            isolation_level=None if autocommit else "",
        )
        conn.row_factory = sqlite3.Row
        configure_connection(conn, busy_timeout_ms=10_000, synchronous="NORMAL")
        return conn

    @contextmanager
    def _read_conn(self) -> Iterator[sqlite3.Connection]:
        self._ensure_ready()
        conn = self._connect(autocommit=True)
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def _write_tx(self) -> Iterator[sqlite3.Connection]:
        self._ensure_ready()
        conn = self._connect(autocommit=True)
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()

    def _try_init(self) -> None:
        try:
            self._init_schema()
            self._initialized = True
            self._init_retry.mark_available()
        except (OSError, sqlite3.Error) as exc:
            logger.warning("stickers: 数据库初始化失败：%s", exc)
            self._init_retry.mark_unavailable()

    def _ensure_ready(self) -> None:
        if self._initialized and not self._init_retry.unavailable:
            return
        if not self._init_retry.maybe_retry(self._init_schema, label="stickers.db"):
            raise sqlite3.OperationalError("stickers database unavailable")
        self._initialized = True

    def _init_schema(self) -> None:
        ensure_directory(self.db_path.parent)
        for sub in _BLOB_SUBDIRS:
            ensure_directory(self.blob_dir / sub)
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        try:
            enable_wal(conn, busy_timeout_ms=10_000, synchronous="NORMAL")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS sticker_blobs (
                    sha256               TEXT    PRIMARY KEY,
                    file_ext             TEXT    NOT NULL,
                    thumb_ext            TEXT    NOT NULL,
                    has_standard_preview INTEGER NOT NULL DEFAULT 0,
                    has_first_preview    INTEGER NOT NULL DEFAULT 0,
                    byte_size            INTEGER NOT NULL,
                    ref_count            INTEGER NOT NULL DEFAULT 0 CHECK (ref_count >= 0),
                    pin_until            REAL    NOT NULL DEFAULT 0,
                    updated_at           REAL    NOT NULL
                );

                CREATE TABLE IF NOT EXISTS stickers (
                    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
                    scope_key          TEXT    NOT NULL,
                    label              TEXT    NOT NULL,
                    sha256             TEXT    NOT NULL,
                    dhash              TEXT    NOT NULL,
                    first_frame_dhash  TEXT    NOT NULL DEFAULT '',
                    file_ext           TEXT    NOT NULL,
                    mime_type          TEXT    NOT NULL,
                    byte_size          INTEGER NOT NULL,
                    width              INTEGER NOT NULL,
                    height             INTEGER NOT NULL,
                    is_animated        INTEGER NOT NULL DEFAULT 0,
                    frame_count        INTEGER NOT NULL DEFAULT 1,
                    preview_truncated  INTEGER NOT NULL DEFAULT 0,
                    pinned             INTEGER NOT NULL DEFAULT 0,
                    desc               TEXT    NOT NULL DEFAULT '',
                    tags_json          TEXT    NOT NULL DEFAULT '[]',
                    emotion            TEXT    NOT NULL DEFAULT '',
                    use_when           TEXT    NOT NULL DEFAULT '',
                    avoid              TEXT    NOT NULL DEFAULT '',
                    status             TEXT    NOT NULL DEFAULT 'active',
                    source_kind        TEXT    NOT NULL,
                    source_message_id  TEXT    NOT NULL DEFAULT '',
                    owner_user_id      TEXT    NOT NULL DEFAULT '',
                    owner_role         TEXT    NOT NULL DEFAULT 'unknown',
                    promoted_from_id   INTEGER,
                    use_count          INTEGER NOT NULL DEFAULT 0,
                    last_used_at       REAL,
                    version            INTEGER NOT NULL DEFAULT 1,
                    created_at         REAL    NOT NULL,
                    updated_at         REAL    NOT NULL,
                    UNIQUE(scope_key, label),
                    UNIQUE(scope_key, sha256)
                );

                CREATE INDEX IF NOT EXISTS idx_stickers_scope_status_updated
                    ON stickers(scope_key, status, updated_at DESC, id DESC);
                CREATE INDEX IF NOT EXISTS idx_stickers_scope_dhash
                    ON stickers(scope_key, dhash);
                CREATE INDEX IF NOT EXISTS idx_stickers_sha256
                    ON stickers(sha256);

                CREATE TABLE IF NOT EXISTS sticker_fileids (
                    scope_key          TEXT    NOT NULL,
                    media_key          TEXT    NOT NULL,
                    target_kind        TEXT    NOT NULL,
                    target_id          INTEGER NOT NULL,
                    created_at         REAL    NOT NULL,
                    PRIMARY KEY (scope_key, media_key)
                );

                CREATE INDEX IF NOT EXISTS idx_sticker_fileids_target
                    ON sticker_fileids(target_kind, target_id);

                CREATE TABLE IF NOT EXISTS sticker_negative (
                    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
                    scope_key          TEXT    NOT NULL,
                    sha256             TEXT    NOT NULL DEFAULT '',
                    dhash              TEXT    NOT NULL DEFAULT '',
                    is_animated        INTEGER NOT NULL DEFAULT 0,
                    media_key          TEXT    NOT NULL DEFAULT '',
                    reason             TEXT    NOT NULL DEFAULT '',
                    expires_at         REAL    NOT NULL,
                    created_at         REAL    NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_sticker_negative_scope_sha
                    ON sticker_negative(scope_key, sha256);
                CREATE INDEX IF NOT EXISTS idx_sticker_negative_expires
                    ON sticker_negative(expires_at);

                CREATE TABLE IF NOT EXISTS sticker_group_flags (
                    scope_key            TEXT    PRIMARY KEY,
                    enabled              INTEGER,
                    auto_collect_enabled INTEGER,
                    use_public_pool      INTEGER,
                    updated_at           REAL    NOT NULL
                );
                """
            )
            current_ver = conn.execute("PRAGMA user_version").fetchone()[0]
            if int(current_ver) < SCHEMA_VERSION:
                conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            conn.commit()
        finally:
            conn.close()

    # ── 路径解析辅助 ──────────────────────────────────────────────────────────

    def original_path(self, sha256: str, file_ext: str) -> Path:
        return self.originals_dir / f"{sha256}.{file_ext}"

    def preview_path(self, sha256: str, *, truncated: bool = False) -> Path:
        suffix = ".first.jpg" if truncated else ".jpg"
        return self.previews_dir / f"{sha256}{suffix}"

    def thumb_path(self, sha256: str, thumb_ext: str) -> Path:
        return self.thumbs_dir / f"{sha256}.{thumb_ext}"

    def _unlink_blob_files(self, blob: StickerBlob) -> None:
        candidates = (
            self.original_path(blob.sha256, blob.file_ext),
            self.preview_path(blob.sha256, truncated=False),
            self.preview_path(blob.sha256, truncated=True),
            self.thumb_path(blob.sha256, blob.thumb_ext),
            self.thumb_path(blob.sha256, "jpg" if blob.thumb_ext == "webp" else "webp"),
        )
        for path in candidates:
            try:
                path.unlink(missing_ok=True)
            except OSError as exc:
                logger.warning("stickers: 清理物理文件失败 %s: %s", path.name, exc)

    # ── Row 转换 ──────────────────────────────────────────────────────────────

    @staticmethod
    def _row_to_blob(row: sqlite3.Row) -> StickerBlob:
        return StickerBlob(
            sha256=str(row["sha256"]),
            file_ext=str(row["file_ext"]),
            thumb_ext=str(row["thumb_ext"]),
            has_standard_preview=bool(row["has_standard_preview"]),
            has_first_preview=bool(row["has_first_preview"]),
            byte_size=int(row["byte_size"]),
            ref_count=int(row["ref_count"]),
            pin_until=float(row["pin_until"]),
            updated_at=float(row["updated_at"]),
        )

    @staticmethod
    def _row_to_sticker(row: sqlite3.Row) -> StickerRecord:
        try:
            parsed_tags = json.loads(row["tags_json"] or "[]")
            tags = tuple(str(t) for t in parsed_tags if str(t).strip())
        except (TypeError, ValueError):
            tags = ()
        return StickerRecord(
            id=int(row["id"]),
            scope_key=str(row["scope_key"]),
            label=str(row["label"]),
            sha256=str(row["sha256"]),
            dhash=str(row["dhash"]),
            first_frame_dhash=str(row["first_frame_dhash"] or row["dhash"]),
            file_ext=str(row["file_ext"]),
            mime_type=str(row["mime_type"]),
            byte_size=int(row["byte_size"]),
            width=int(row["width"]),
            height=int(row["height"]),
            is_animated=bool(row["is_animated"]),
            frame_count=int(row["frame_count"]),
            preview_truncated=bool(row["preview_truncated"]),
            pinned=bool(row["pinned"]),
            desc=str(row["desc"]),
            tags=tags,
            emotion=str(row["emotion"]),
            use_when=str(row["use_when"]),
            avoid=str(row["avoid"]),
            status=str(row["status"]),  # type: ignore[arg-type]
            source_kind=str(row["source_kind"]),  # type: ignore[arg-type]
            source_message_id=str(row["source_message_id"]),
            owner_user_id=str(row["owner_user_id"]),
            owner_role=str(row["owner_role"]),
            promoted_from_id=(
                int(row["promoted_from_id"]) if row["promoted_from_id"] is not None else None
            ),
            use_count=int(row["use_count"]),
            last_used_at=(
                float(row["last_used_at"]) if row["last_used_at"] is not None else None
            ),
            version=int(row["version"]),
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
        )

    @staticmethod
    def _row_to_negative(row: sqlite3.Row) -> StickerNegativeRecord:
        return StickerNegativeRecord(
            id=int(row["id"]),
            scope_key=str(row["scope_key"]),
            sha256=str(row["sha256"]),
            dhash=str(row["dhash"]),
            is_animated=bool(row["is_animated"]),
            media_key=str(row["media_key"]),
            reason=str(row["reason"]),
            expires_at=float(row["expires_at"]),
            created_at=float(row["created_at"]),
        )

    # ── 三步租约落盘协议 ──────────────────────────────────────────────────────

    def pin_and_write_blob(
        self,
        assets: PreparedMediaAssets,
        *,
        pin_seconds: float = DEFAULT_BLOB_PIN_SECONDS,
        now: float | None = None,
    ) -> StickerBlob:
        """Step 1 + Step 2：登记跨进程写租约后原子落盘三档物理文件。"""
        ts = time.time() if now is None else now
        pin_until = ts + max(30.0, float(pin_seconds))

        with self._write_tx() as conn:
            conn.execute(
                """
                INSERT INTO sticker_blobs (
                    sha256, file_ext, thumb_ext,
                    has_standard_preview, has_first_preview,
                    byte_size, ref_count, pin_until, updated_at
                )
                VALUES (?, ?, ?, 0, 0, ?, 0, ?, ?)
                ON CONFLICT(sha256) DO UPDATE SET
                    pin_until  = MAX(sticker_blobs.pin_until, excluded.pin_until),
                    updated_at = excluded.updated_at
                """,
                (
                    assets.sha256,
                    assets.file_ext,
                    assets.thumb_ext,
                    assets.byte_size,
                    pin_until,
                    ts,
                ),
            )
            row = conn.execute(
                "SELECT * FROM sticker_blobs WHERE sha256 = ?", (assets.sha256,)
            ).fetchone()
            assert row is not None
            blob = self._row_to_blob(row)

        orig_path = self.original_path(blob.sha256, blob.file_ext)
        if not orig_path.exists():
            durable_write(orig_path, assets.original_bytes, mode=0o644)

        prev_path = self.preview_path(blob.sha256, truncated=assets.preview_truncated)
        if not prev_path.exists():
            durable_write(prev_path, assets.preview_jpeg, mode=0o644)

        thumb_path = self.thumb_path(blob.sha256, blob.thumb_ext)
        if not thumb_path.exists():
            # 若已有 blob 记录了不同的 thumb_ext，优先保持与 blob 一致写入。
            if blob.thumb_ext == assets.thumb_ext:
                durable_write(thumb_path, assets.thumb_bytes, mode=0o644)
            else:
                durable_write(
                    self.thumb_path(blob.sha256, assets.thumb_ext),
                    assets.thumb_bytes,
                    mode=0o644,
                )
                with self._write_tx() as conn:
                    conn.execute(
                        "UPDATE sticker_blobs SET thumb_ext = ?, updated_at = ? WHERE sha256 = ?",
                        (assets.thumb_ext, ts, blob.sha256),
                    )
                    row = conn.execute(
                        "SELECT * FROM sticker_blobs WHERE sha256 = ?", (blob.sha256,)
                    ).fetchone()
                    assert row is not None
                    blob = self._row_to_blob(row)

        return blob

    def insert_sticker_with_assets(
        self,
        *,
        scope_key: str,
        label: str,
        assets: PreparedMediaAssets,
        desc: str,
        tags: Sequence[str],
        emotion: str,
        use_when: str,
        avoid: str,
        status: StickerStatus,
        source_kind: StickerSourceKind,
        source_message_id: str = "",
        owner_user_id: str = "",
        owner_role: str = "unknown",
        media_key: str = "",
        pinned: bool = False,
        allow_auto_disambiguate: bool = True,
        max_scope_capacity: int | None = None,
        evict_auto_lru: bool = False,
        now: float | None = None,
    ) -> StickerRecord:
        """完整三步协议写入新表情记录并原子更新 blob 引用计数与 media_key 索引。"""
        ts = time.time() if now is None else now
        self.pin_and_write_blob(assets, now=ts)

        with self._write_tx() as conn:
            existing_sha = conn.execute(
                "SELECT id, label FROM stickers WHERE scope_key = ? AND sha256 = ?",
                (scope_key, assets.sha256),
            ).fetchone()
            if existing_sha is not None:
                raise StickerConflictError(
                    "同作用域下已存在相同图片",
                    code="duplicate_sha256",
                    existing_id=int(existing_sha["id"]),
                    existing_label=str(existing_sha["label"]),
                )

            if max_scope_capacity is not None and max_scope_capacity > 0:
                count_row = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM stickers WHERE scope_key = ?",
                    (scope_key,),
                ).fetchone()
                current_count = int(count_row["cnt"]) if count_row is not None else 0
                if current_count >= max_scope_capacity:
                    if not evict_auto_lru:
                        raise StickerConflictError(
                            f"当前作用域表情库已达上限（{max_scope_capacity}）",
                            code="capacity_exceeded",
                        )
                    evicted = self._evict_one_auto_lru_in_tx(conn, scope_key, ts)
                    if not evicted:
                        raise StickerConflictError(
                            f"当前作用域表情库已达上限（{max_scope_capacity}）且无可淘汰的自动采集条目",
                            code="capacity_exceeded",
                        )

            existing_labels = {
                str(r["label"])
                for r in conn.execute(
                    "SELECT label FROM stickers WHERE scope_key = ?", (scope_key,)
                ).fetchall()
            }
            if label in existing_labels:
                if not allow_auto_disambiguate:
                    raise StickerConflictError(
                        f"标签 {label!r} 在当前作用域已存在",
                        code="duplicate_label",
                        existing_label=label,
                    )
                final_label = disambiguate_label(label, existing_labels)
            else:
                final_label = label

            cursor = conn.execute(
                """
                INSERT INTO stickers (
                    scope_key, label, sha256, dhash, first_frame_dhash,
                    file_ext, mime_type, byte_size, width, height,
                    is_animated, frame_count, preview_truncated, pinned,
                    desc, tags_json, emotion, use_when, avoid,
                    status, source_kind, source_message_id,
                    owner_user_id, owner_role, promoted_from_id,
                    use_count, last_used_at, version, created_at, updated_at
                )
                VALUES (
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                    NULL, 0, NULL, 1, ?, ?
                )
                """,
                (
                    scope_key,
                    final_label,
                    assets.sha256,
                    assets.dhash,
                    assets.first_frame_dhash,
                    assets.file_ext,
                    assets.mime_type,
                    assets.byte_size,
                    assets.width,
                    assets.height,
                    int(assets.is_animated),
                    assets.frame_count,
                    int(assets.preview_truncated),
                    int(pinned),
                    desc,
                    json.dumps(list(tags), ensure_ascii=False),
                    emotion,
                    use_when,
                    avoid,
                    status,
                    source_kind,
                    source_message_id,
                    owner_user_id,
                    owner_role,
                    ts,
                    ts,
                ),
            )
            sticker_id = int(cursor.lastrowid)

            if assets.preview_truncated:
                conn.execute(
                    """
                    UPDATE sticker_blobs
                    SET ref_count = ref_count + 1, has_first_preview = 1, updated_at = ?
                    WHERE sha256 = ?
                    """,
                    (ts, assets.sha256),
                )
            else:
                conn.execute(
                    """
                    UPDATE sticker_blobs
                    SET ref_count = ref_count + 1, has_standard_preview = 1, updated_at = ?
                    WHERE sha256 = ?
                    """,
                    (ts, assets.sha256),
                )

            if media_key:
                conn.execute(
                    """
                    INSERT INTO sticker_fileids (
                        scope_key, media_key, target_kind, target_id, created_at
                    )
                    VALUES (?, ?, 'sticker', ?, ?)
                    ON CONFLICT(scope_key, media_key) DO UPDATE SET
                        target_kind = 'sticker',
                        target_id   = excluded.target_id,
                        created_at  = excluded.created_at
                    """,
                    (scope_key, media_key, sticker_id, ts),
                )

            row = conn.execute(
                "SELECT * FROM stickers WHERE id = ?", (sticker_id,)
            ).fetchone()
            assert row is not None
            return self._row_to_sticker(row)

    def _evict_one_auto_lru_in_tx(
        self, conn: sqlite3.Connection, scope_key: str, now: float
    ) -> bool:
        """旁路 LRU 淘汰：仅允许淘汰 active + auto + pinned=0 条目，绝不碰 disabled/tool/admin。"""
        victim = conn.execute(
            """
            SELECT id, sha256 FROM stickers
            WHERE scope_key = ?
              AND status = 'active'
              AND source_kind = 'auto'
              AND pinned = 0
            ORDER BY COALESCE(last_used_at, 0) ASC, created_at ASC, id ASC
            LIMIT 1
            """,
            (scope_key,),
        ).fetchone()
        if victim is None:
            return False
        self._delete_sticker_in_tx(conn, int(victim["id"]), str(victim["sha256"]), now)
        return True

    def _delete_sticker_in_tx(
        self,
        conn: sqlite3.Connection,
        sticker_id: int,
        sha256: str,
        now: float,
    ) -> None:
        conn.execute("DELETE FROM stickers WHERE id = ?", (sticker_id,))
        conn.execute(
            "DELETE FROM sticker_fileids WHERE target_kind = 'sticker' AND target_id = ?",
            (sticker_id,),
        )
        conn.execute(
            """
            UPDATE sticker_blobs
            SET ref_count = MAX(0, ref_count - 1), updated_at = ?
            WHERE sha256 = ?
            """,
            (now, sha256),
        )
        blob_row = conn.execute(
            "SELECT * FROM sticker_blobs WHERE sha256 = ?", (sha256,)
        ).fetchone()
        if blob_row is not None:
            blob = self._row_to_blob(blob_row)
            if blob.ref_count == 0 and blob.pin_until < now:
                self._unlink_blob_files(blob)
                conn.execute("DELETE FROM sticker_blobs WHERE sha256 = ?", (sha256,))

    # ── 读取与查询 ────────────────────────────────────────────────────────────

    def get_by_id(self, sticker_id: int) -> StickerRecord | None:
        with self._read_conn() as conn:
            row = conn.execute(
                "SELECT * FROM stickers WHERE id = ?", (sticker_id,)
            ).fetchone()
            return None if row is None else self._row_to_sticker(row)

    def get_by_label(self, scope_key: str, label: str) -> StickerRecord | None:
        with self._read_conn() as conn:
            row = conn.execute(
                "SELECT * FROM stickers WHERE scope_key = ? AND label = ?",
                (scope_key, label),
            ).fetchone()
            return None if row is None else self._row_to_sticker(row)

    def get_by_sha256(self, scope_key: str, sha256: str) -> StickerRecord | None:
        with self._read_conn() as conn:
            row = conn.execute(
                "SELECT * FROM stickers WHERE scope_key = ? AND sha256 = ?",
                (scope_key, sha256),
            ).fetchone()
            return None if row is None else self._row_to_sticker(row)

    def get_blob(self, sha256: str) -> StickerBlob | None:
        with self._read_conn() as conn:
            row = conn.execute(
                "SELECT * FROM sticker_blobs WHERE sha256 = ?", (sha256,)
            ).fetchone()
            return None if row is None else self._row_to_blob(row)

    def list_scope_stickers(
        self,
        scope_key: str,
        *,
        status: StickerStatus | None = None,
    ) -> list[StickerRecord]:
        with self._read_conn() as conn:
            if status is None:
                rows = conn.execute(
                    "SELECT * FROM stickers WHERE scope_key = ? ORDER BY updated_at DESC, id DESC",
                    (scope_key,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM stickers
                    WHERE scope_key = ? AND status = ?
                    ORDER BY updated_at DESC, id DESC
                    """,
                    (scope_key, status),
                ).fetchall()
            return [self._row_to_sticker(r) for r in rows]

    def list_visible_active(
        self,
        scope_key: str,
        *,
        include_public: bool,
    ) -> list[StickerRecord]:
        """返回某会话全部可见 active 表情（私有优先，按 sha256 去重）。"""
        local_items = self.list_scope_stickers(scope_key, status="active")
        if not include_public or scope_key == PUBLIC_SCOPE_KEY:
            return local_items
        seen_sha = {item.sha256 for item in local_items}
        public_items = self.list_scope_stickers(PUBLIC_SCOPE_KEY, status="active")
        return local_items + [item for item in public_items if item.sha256 not in seen_sha]

    def list_paginated(
        self,
        *,
        scope_key: str | None = None,
        status: str | None = None,
        is_animated: bool | None = None,
        query: str = "",
        page: int = 1,
        page_size: int = 48,
    ) -> tuple[list[StickerRecord], int]:
        page = max(1, int(page))
        page_size = max(1, min(96, int(page_size)))
        clauses: list[str] = []
        params: list[object] = []
        if scope_key:
            clauses.append("scope_key = ?")
            params.append(scope_key)
        if status:
            clauses.append("status = ?")
            params.append(status)
        if is_animated is not None:
            clauses.append("is_animated = ?")
            params.append(int(is_animated))
        q = query.strip()
        if q:
            like = f"%{q}%"
            clauses.append(
                "(label LIKE ? OR desc LIKE ? OR tags_json LIKE ?"
                " OR emotion LIKE ? OR use_when LIKE ?)"
            )
            params.extend([like, like, like, like, like])
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._read_conn() as conn:
            total_row = conn.execute(
                f"SELECT COUNT(*) AS cnt FROM stickers {where_sql}", params
            ).fetchone()
            total = int(total_row["cnt"]) if total_row is not None else 0
            offset = (page - 1) * page_size
            rows = conn.execute(
                f"""
                SELECT * FROM stickers {where_sql}
                ORDER BY updated_at DESC, id DESC
                LIMIT ? OFFSET ?
                """,
                [*params, page_size, offset],
            ).fetchall()
            return [self._row_to_sticker(r) for r in rows], total

    def list_scopes_summary(self) -> list[dict[str, object]]:
        with self._read_conn() as conn:
            rows = conn.execute(
                """
                SELECT
                    scope_key,
                    COUNT(*) AS total,
                    SUM(CASE WHEN status = 'active' THEN 1 ELSE 0 END) AS active_count,
                    SUM(CASE WHEN status = 'uncertain' THEN 1 ELSE 0 END) AS uncertain_count,
                    SUM(CASE WHEN status = 'disabled' THEN 1 ELSE 0 END) AS disabled_count
                FROM stickers
                GROUP BY scope_key
                ORDER BY CASE WHEN scope_key = 'public' THEN 0 ELSE 1 END, scope_key ASC
                """
            ).fetchall()
            return [
                {
                    "scope_key": str(r["scope_key"]),
                    "total": int(r["total"]),
                    "active": int(r["active_count"] or 0),
                    "uncertain": int(r["uncertain_count"] or 0),
                    "disabled": int(r["disabled_count"] or 0),
                }
                for r in rows
            ]

    # ── 索引短路、dHash 判重与负库管理 ────────────────────────────────────────

    def lookup_media_key(
        self,
        scope_key: str,
        media_key: str,
        *,
        include_public: bool = False,
        now: float | None = None,
    ) -> tuple[str | None, StickerRecord | StickerNegativeRecord | None]:
        """联表验活查询 media_key。

        返回 ``("sticker", record)``、``("negative", neg)`` 或 ``(None, None)``。
        """
        if not media_key:
            return None, None
        ts = time.time() if now is None else now
        scopes = [scope_key]
        if include_public and scope_key != PUBLIC_SCOPE_KEY:
            scopes.append(PUBLIC_SCOPE_KEY)

        stale_keys: list[tuple[str, str]] = []
        with self._read_conn() as conn:
            for sc in scopes:
                ref = conn.execute(
                    "SELECT target_kind, target_id FROM sticker_fileids"
                    " WHERE scope_key = ? AND media_key = ?",
                    (sc, media_key),
                ).fetchone()
                if ref is None:
                    continue
                kind = str(ref["target_kind"])
                tid = int(ref["target_id"])
                if kind == "sticker":
                    row = conn.execute(
                        "SELECT * FROM stickers WHERE id = ?", (tid,)
                    ).fetchone()
                    if row is not None:
                        record = self._row_to_sticker(row)
                        if sc == PUBLIC_SCOPE_KEY and record.status != "active":
                            continue
                        return "sticker", record
                    stale_keys.append((sc, media_key))
                elif kind == "negative" and sc == scope_key:
                    neg = conn.execute(
                        "SELECT * FROM sticker_negative WHERE id = ? AND expires_at > ?",
                        (tid, ts),
                    ).fetchone()
                    if neg is not None:
                        return "negative", self._row_to_negative(neg)
                    stale_keys.append((sc, media_key))

        if stale_keys:
            try:
                with self._write_tx() as conn:
                    for sc, mk in stale_keys:
                        conn.execute(
                            "DELETE FROM sticker_fileids WHERE scope_key = ? AND media_key = ?",
                            (sc, mk),
                        )
            except sqlite3.Error:
                pass
        return None, None

    def bind_media_key(
        self,
        scope_key: str,
        media_key: str,
        *,
        target_kind: str,
        target_id: int,
        now: float | None = None,
    ) -> None:
        if not media_key:
            return
        ts = time.time() if now is None else now
        with self._write_tx() as conn:
            conn.execute(
                """
                INSERT INTO sticker_fileids (
                    scope_key, media_key, target_kind, target_id, created_at
                )
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(scope_key, media_key) DO UPDATE SET
                    target_kind = excluded.target_kind,
                    target_id   = excluded.target_id,
                    created_at  = excluded.created_at
                """,
                (scope_key, media_key, target_kind, target_id, ts),
            )

    def find_similar_sticker(
        self,
        scope_key: str,
        *,
        sha256: str,
        dhash: str,
        first_frame_dhash: str,
        is_animated: bool,
        width: int,
        height: int,
        max_hamming: int = 2,
    ) -> StickerRecord | None:
        """同域判重：先精确 sha256；再 dHash 汉明距离 ≤ max_hamming（disabled 跨动静校验首帧）。"""
        items = self.list_scope_stickers(scope_key)
        for item in items:
            if item.sha256 == sha256:
                return item

        aspect = (width / height) if height > 0 else 1.0
        for item in items:
            # disabled 条目跨动静核对首帧 dHash，防止静图转 2 帧 GIF 绕过禁复活
            if item.status == "disabled":
                if (
                    hamming_distance(item.first_frame_dhash, first_frame_dhash) <= max_hamming
                    or hamming_distance(item.dhash, dhash) <= max_hamming
                ):
                    return item
                continue
            if item.is_animated != is_animated:
                continue
            item_aspect = (item.width / item.height) if item.height > 0 else 1.0
            if item_aspect > 0 and abs(aspect - item_aspect) / item_aspect > 0.15:
                continue
            if hamming_distance(item.dhash, dhash) <= max_hamming:
                return item
        return None

    def find_active_negative(
        self,
        scope_key: str,
        *,
        sha256: str = "",
        dhash: str = "",
        is_animated: bool = False,
        media_key: str = "",
        max_hamming: int = 1,
        now: float | None = None,
    ) -> StickerNegativeRecord | None:
        ts = time.time() if now is None else now
        with self._read_conn() as conn:
            rows = conn.execute(
                """
                SELECT * FROM sticker_negative
                WHERE scope_key = ? AND expires_at > ?
                """,
                (scope_key, ts),
            ).fetchall()
        for row in rows:
            neg = self._row_to_negative(row)
            if media_key and neg.media_key == media_key:
                return neg
            if sha256 and neg.sha256 == sha256:
                return neg
            if (
                dhash
                and neg.dhash
                and neg.is_animated == is_animated
                and hamming_distance(neg.dhash, dhash) <= max_hamming
            ):
                return neg
        return None

    def add_negative(
        self,
        *,
        scope_key: str,
        sha256: str = "",
        dhash: str = "",
        is_animated: bool = False,
        media_key: str = "",
        reason: str = "non_sticker",
        ttl_seconds: float = 30 * 86400,
        max_per_scope: int = 1000,
        now: float | None = None,
    ) -> StickerNegativeRecord:
        ts = time.time() if now is None else now
        expires_at = ts + max(60.0, float(ttl_seconds))
        with self._write_tx() as conn:
            # 顺带清理本域过期负库行与关联 sticker_fileids
            expired_ids = [
                int(r["id"])
                for r in conn.execute(
                    "SELECT id FROM sticker_negative WHERE scope_key = ? AND expires_at <= ?",
                    (scope_key, ts),
                ).fetchall()
            ]
            for eid in expired_ids:
                conn.execute("DELETE FROM sticker_negative WHERE id = ?", (eid,))
                conn.execute(
                    "DELETE FROM sticker_fileids WHERE target_kind = 'negative' AND target_id = ?",
                    (eid,),
                )

            cursor = conn.execute(
                """
                INSERT INTO sticker_negative (
                    scope_key, sha256, dhash, is_animated, media_key, reason, expires_at, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (scope_key, sha256, dhash, int(is_animated), media_key, reason, expires_at, ts),
            )
            neg_id = int(cursor.lastrowid)
            if media_key:
                conn.execute(
                    """
                    INSERT INTO sticker_fileids (
                        scope_key, media_key, target_kind, target_id, created_at
                    )
                    VALUES (?, ?, 'negative', ?, ?)
                    ON CONFLICT(scope_key, media_key) DO UPDATE SET
                        target_kind = 'negative',
                        target_id   = excluded.target_id,
                        created_at  = excluded.created_at
                    """,
                    (scope_key, media_key, neg_id, ts),
                )

            # 超帽按 created_at 裁剪最旧条目
            if max_per_scope > 0:
                excess = conn.execute(
                    """
                    SELECT id FROM sticker_negative
                    WHERE scope_key = ?
                    ORDER BY created_at DESC, id DESC
                    LIMIT -1 OFFSET ?
                    """,
                    (scope_key, max_per_scope),
                ).fetchall()
                for row in excess:
                    oid = int(row["id"])
                    conn.execute("DELETE FROM sticker_negative WHERE id = ?", (oid,))
                    conn.execute(
                        "DELETE FROM sticker_fileids"
                        " WHERE target_kind = 'negative' AND target_id = ?",
                        (oid,),
                    )

            row = conn.execute(
                "SELECT * FROM sticker_negative WHERE id = ?", (neg_id,)
            ).fetchone()
            assert row is not None
            return self._row_to_negative(row)

    def delete_negative(self, negative_id: int) -> bool:
        with self._write_tx() as conn:
            cursor = conn.execute(
                "DELETE FROM sticker_negative WHERE id = ?", (negative_id,)
            )
            conn.execute(
                "DELETE FROM sticker_fileids WHERE target_kind = 'negative' AND target_id = ?",
                (negative_id,),
            )
            return cursor.rowcount > 0

    def clear_negatives_for_media(
        self,
        scope_key: str,
        *,
        sha256: str = "",
        dhash: str = "",
        is_animated: bool = False,
        media_key: str = "",
    ) -> int:
        """群友显式收藏覆盖旁路负库时调用，清除匹配的负库与索引行。"""
        with self._write_tx() as conn:
            rows = conn.execute(
                "SELECT * FROM sticker_negative WHERE scope_key = ?", (scope_key,)
            ).fetchall()
            to_delete: list[int] = []
            for row in rows:
                neg = self._row_to_negative(row)
                if (
                    (media_key and neg.media_key == media_key)
                    or (sha256 and neg.sha256 == sha256)
                    or (
                        dhash
                        and neg.dhash
                        and neg.is_animated == is_animated
                        and hamming_distance(neg.dhash, dhash) <= 1
                    )
                ):
                    to_delete.append(neg.id)
            for nid in to_delete:
                conn.execute("DELETE FROM sticker_negative WHERE id = ?", (nid,))
                conn.execute(
                    "DELETE FROM sticker_fileids WHERE target_kind = 'negative' AND target_id = ?",
                    (nid,),
                )
            return len(to_delete)

    def list_negatives(
        self,
        *,
        scope_key: str | None = None,
        page: int = 1,
        page_size: int = 48,
        now: float | None = None,
    ) -> tuple[list[StickerNegativeRecord], int]:
        ts = time.time() if now is None else now
        page = max(1, int(page))
        page_size = max(1, min(96, int(page_size)))
        clauses = ["expires_at > ?"]
        params: list[object] = [ts]
        if scope_key:
            clauses.append("scope_key = ?")
            params.append(scope_key)
        where_sql = f"WHERE {' AND '.join(clauses)}"
        with self._read_conn() as conn:
            total_row = conn.execute(
                f"SELECT COUNT(*) AS cnt FROM sticker_negative {where_sql}", params
            ).fetchone()
            total = int(total_row["cnt"]) if total_row is not None else 0
            rows = conn.execute(
                f"""
                SELECT * FROM sticker_negative {where_sql}
                ORDER BY created_at DESC, id DESC
                LIMIT ? OFFSET ?
                """,
                [*params, page_size, (page - 1) * page_size],
            ).fetchall()
            return [self._row_to_negative(r) for r in rows], total

    # ── 编辑、提升公共池、删除与使用计数 ──────────────────────────────────────

    def update_sticker(
        self,
        sticker_id: int,
        *,
        expected_version: int,
        label: str | None = None,
        desc: str | None = None,
        tags: Sequence[str] | None = None,
        emotion: str | None = None,
        use_when: str | None = None,
        avoid: str | None = None,
        status: StickerStatus | None = None,
        pinned: bool | None = None,
        elevate_owner_role: str | None = None,
        now: float | None = None,
    ) -> StickerRecord | None:
        ts = time.time() if now is None else now
        with self._write_tx() as conn:
            row = conn.execute(
                "SELECT * FROM stickers WHERE id = ?", (sticker_id,)
            ).fetchone()
            if row is None:
                return None
            current = self._row_to_sticker(row)
            if current.version != expected_version:
                raise StickerConflictError(
                    f"版本冲突（期望 v{expected_version}，当前 v{current.version}）",
                    code="version_conflict",
                    existing_id=current.id,
                    existing_label=current.label,
                )
            new_label = current.label if label is None else label
            if new_label != current.label:
                dup = conn.execute(
                    "SELECT id FROM stickers WHERE scope_key = ? AND label = ? AND id != ?",
                    (current.scope_key, new_label, sticker_id),
                ).fetchone()
                if dup is not None:
                    raise StickerConflictError(
                        f"标签 {new_label!r} 在当前作用域已存在",
                        code="duplicate_label",
                        existing_id=int(dup["id"]),
                        existing_label=new_label,
                    )

            new_status = current.status if status is None else status
            new_owner_role = current.owner_role
            if elevate_owner_role is not None:
                new_owner_role = elevate_owner_role
            elif new_status == "disabled":
                # 置为 disabled 时强制提权，杜绝普通成员自删复活
                new_owner_role = "global_admin"

            conn.execute(
                """
                UPDATE stickers
                SET label = ?,
                    desc = ?,
                    tags_json = ?,
                    emotion = ?,
                    use_when = ?,
                    avoid = ?,
                    status = ?,
                    pinned = ?,
                    owner_role = ?,
                    version = version + 1,
                    updated_at = ?
                WHERE id = ? AND version = ?
                """,
                (
                    new_label,
                    current.desc if desc is None else desc,
                    json.dumps(list(current.tags if tags is None else tags), ensure_ascii=False),
                    current.emotion if emotion is None else emotion,
                    current.use_when if use_when is None else use_when,
                    current.avoid if avoid is None else avoid,
                    new_status,
                    int(current.pinned if pinned is None else pinned),
                    new_owner_role,
                    ts,
                    sticker_id,
                    expected_version,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM stickers WHERE id = ?", (sticker_id,)
            ).fetchone()
            assert updated is not None
            return self._row_to_sticker(updated)

    def promote_to_public(
        self,
        sticker_id: int,
        *,
        public_label: str | None = None,
        max_public_capacity: int = 1000,
        now: float | None = None,
    ) -> StickerRecord:
        ts = time.time() if now is None else now
        with self._write_tx() as conn:
            src_row = conn.execute(
                "SELECT * FROM stickers WHERE id = ?", (sticker_id,)
            ).fetchone()
            if src_row is None:
                raise KeyError(f"sticker {sticker_id} not found")
            src = self._row_to_sticker(src_row)
            if src.scope_key == PUBLIC_SCOPE_KEY:
                raise StickerConflictError(
                    "该表情已在公共池中",
                    code="already_public",
                    existing_id=src.id,
                    existing_label=src.label,
                )
            if src.status == "disabled":
                raise StickerConflictError(
                    "已停用的表情禁止提升至公共池", code="disabled_forbidden"
                )

            dup_sha = conn.execute(
                "SELECT id, label FROM stickers WHERE scope_key = ? AND sha256 = ?",
                (PUBLIC_SCOPE_KEY, src.sha256),
            ).fetchone()
            if dup_sha is not None:
                raise StickerConflictError(
                    "公共池中已存在相同图片",
                    code="duplicate_sha256",
                    existing_id=int(dup_sha["id"]),
                    existing_label=str(dup_sha["label"]),
                )

            cnt_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM stickers WHERE scope_key = ?",
                (PUBLIC_SCOPE_KEY,),
            ).fetchone()
            if int(cnt_row["cnt"]) >= max_public_capacity:
                raise StickerConflictError(
                    f"全局公共池已达上限（{max_public_capacity}）",
                    code="capacity_exceeded",
                )

            target_label = src.label if public_label is None else public_label
            dup_label = conn.execute(
                "SELECT id FROM stickers WHERE scope_key = ? AND label = ?",
                (PUBLIC_SCOPE_KEY, target_label),
            ).fetchone()
            if dup_label is not None:
                raise StickerConflictError(
                    f"公共池已存在标签 {target_label!r}",
                    code="duplicate_label",
                    existing_id=int(dup_label["id"]),
                    existing_label=target_label,
                )

            cursor = conn.execute(
                """
                INSERT INTO stickers (
                    scope_key, label, sha256, dhash, first_frame_dhash,
                    file_ext, mime_type, byte_size, width, height,
                    is_animated, frame_count, preview_truncated, pinned,
                    desc, tags_json, emotion, use_when, avoid,
                    status, source_kind, source_message_id,
                    owner_user_id, owner_role, promoted_from_id,
                    use_count, last_used_at, version, created_at, updated_at
                )
                VALUES (
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?,
                    'active', 'promoted', '', '', 'global_admin', ?, 0, NULL, 1, ?, ?
                )
                """,
                (
                    PUBLIC_SCOPE_KEY,
                    target_label,
                    src.sha256,
                    src.dhash,
                    src.first_frame_dhash,
                    src.file_ext,
                    src.mime_type,
                    src.byte_size,
                    src.width,
                    src.height,
                    int(src.is_animated),
                    src.frame_count,
                    int(src.preview_truncated),
                    src.desc,
                    json.dumps(list(src.tags), ensure_ascii=False),
                    src.emotion,
                    src.use_when,
                    src.avoid,
                    src.id,
                    ts,
                    ts,
                ),
            )
            new_id = int(cursor.lastrowid)
            conn.execute(
                "UPDATE sticker_blobs SET ref_count = ref_count + 1, updated_at = ?"
                " WHERE sha256 = ?",
                (ts, src.sha256),
            )
            new_row = conn.execute(
                "SELECT * FROM stickers WHERE id = ?", (new_id,)
            ).fetchone()
            assert new_row is not None
            return self._row_to_sticker(new_row)

    def delete_sticker(self, sticker_id: int, *, now: float | None = None) -> StickerRecord | None:
        ts = time.time() if now is None else now
        with self._write_tx() as conn:
            row = conn.execute(
                "SELECT * FROM stickers WHERE id = ?", (sticker_id,)
            ).fetchone()
            if row is None:
                return None
            record = self._row_to_sticker(row)
            self._delete_sticker_in_tx(conn, sticker_id, record.sha256, ts)
            return record

    def record_usage(self, sticker_id: int, *, now: float | None = None) -> None:
        """送达确认后独立更新使用计数与最近使用时间（不推进 version 与 updated_at）。"""
        ts = time.time() if now is None else now
        with self._write_tx() as conn:
            conn.execute(
                """
                UPDATE stickers
                SET use_count = use_count + 1, last_used_at = ?
                WHERE id = ?
                """,
                (ts, sticker_id),
            )

    def count_recent_auto_activity(
        self, *, window_seconds: float = 86400.0, now: float | None = None
    ) -> int:
        """重启后恢复全局滑动 24h 旁路 VLM 预算已消耗计数。"""
        ts = time.time() if now is None else now
        since = ts - window_seconds
        with self._read_conn() as conn:
            c1 = conn.execute(
                "SELECT COUNT(*) AS cnt FROM stickers"
                " WHERE source_kind = 'auto' AND created_at >= ?",
                (since,),
            ).fetchone()
            c2 = conn.execute(
                "SELECT COUNT(*) AS cnt FROM sticker_negative"
                " WHERE reason != 'transient_cooldown' AND created_at >= ?",
                (since,),
            ).fetchone()
            return int(c1["cnt"] if c1 else 0) + int(c2["cnt"] if c2 else 0)

    # ── 群级 / 私聊三态标志 ───────────────────────────────────────────────────

    def get_group_flags(self, scope_key: str) -> StickerGroupFlags:
        with self._read_conn() as conn:
            row = conn.execute(
                "SELECT * FROM sticker_group_flags WHERE scope_key = ?", (scope_key,)
            ).fetchone()
            if row is None:
                return StickerGroupFlags(scope_key=scope_key)
            return StickerGroupFlags(
                scope_key=str(row["scope_key"]),
                enabled=None if row["enabled"] is None else bool(row["enabled"]),
                auto_collect_enabled=(
                    None
                    if row["auto_collect_enabled"] is None
                    else bool(row["auto_collect_enabled"])
                ),
                use_public_pool=(
                    None
                    if row["use_public_pool"] is None
                    else bool(row["use_public_pool"])
                ),
                updated_at=float(row["updated_at"]),
            )

    def list_all_group_flags(self) -> dict[str, StickerGroupFlags]:
        with self._read_conn() as conn:
            rows = conn.execute("SELECT * FROM sticker_group_flags").fetchall()
            return {
                str(r["scope_key"]): StickerGroupFlags(
                    scope_key=str(r["scope_key"]),
                    enabled=None if r["enabled"] is None else bool(r["enabled"]),
                    auto_collect_enabled=(
                        None
                        if r["auto_collect_enabled"] is None
                        else bool(r["auto_collect_enabled"])
                    ),
                    use_public_pool=(
                        None
                        if r["use_public_pool"] is None
                        else bool(r["use_public_pool"])
                    ),
                    updated_at=float(r["updated_at"]),
                )
                for r in rows
            }

    def set_group_flags(
        self,
        scope_key: str,
        *,
        enabled: bool | None = None,
        auto_collect_enabled: bool | None = None,
        use_public_pool: bool | None = None,
        replace: bool = False,
        now: float | None = None,
    ) -> StickerGroupFlags:
        ts = time.time() if now is None else now
        with self._write_tx() as conn:
            if replace:
                new_enabled = enabled
                new_auto = auto_collect_enabled
                new_pub = use_public_pool
            else:
                cur_row = conn.execute(
                    "SELECT * FROM sticker_group_flags WHERE scope_key = ?", (scope_key,)
                ).fetchone()
                new_enabled = (
                    (
                        None
                        if cur_row is None or cur_row["enabled"] is None
                        else bool(cur_row["enabled"])
                    )
                    if enabled is None
                    else enabled
                )
                new_auto = (
                    (
                        None
                        if cur_row is None or cur_row["auto_collect_enabled"] is None
                        else bool(cur_row["auto_collect_enabled"])
                    )
                    if auto_collect_enabled is None
                    else auto_collect_enabled
                )
                new_pub = (
                    (
                        None
                        if cur_row is None or cur_row["use_public_pool"] is None
                        else bool(cur_row["use_public_pool"])
                    )
                    if use_public_pool is None
                    else use_public_pool
                )

            if new_enabled is None and new_auto is None and new_pub is None:
                conn.execute(
                    "DELETE FROM sticker_group_flags WHERE scope_key = ?", (scope_key,)
                )
                return StickerGroupFlags(scope_key=scope_key)

            conn.execute(
                """
                INSERT INTO sticker_group_flags (
                    scope_key, enabled, auto_collect_enabled, use_public_pool, updated_at
                )
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(scope_key) DO UPDATE SET
                    enabled = excluded.enabled,
                    auto_collect_enabled = excluded.auto_collect_enabled,
                    use_public_pool = excluded.use_public_pool,
                    updated_at = excluded.updated_at
                """,
                (
                    scope_key,
                    None if new_enabled is None else int(new_enabled),
                    None if new_auto is None else int(new_auto),
                    None if new_pub is None else int(new_pub),
                    ts,
                ),
            )
            return StickerGroupFlags(
                scope_key=scope_key,
                enabled=new_enabled,
                auto_collect_enabled=new_auto,
                use_public_pool=new_pub,
                updated_at=ts,
            )

    def clear_group_flags(self, scope_key: str) -> bool:
        with self._write_tx() as conn:
            cursor = conn.execute(
                "DELETE FROM sticker_group_flags WHERE scope_key = ?", (scope_key,)
            )
            return cursor.rowcount > 0

    # ── 孤儿文件与过期租约清理 ────────────────────────────────────────────────

    def sweep_orphans(
        self,
        *,
        grace_seconds: float = ORPHAN_FILE_GRACE_SECONDS,
        now: float | None = None,
    ) -> int:
        """清扫过期零引用 blob 行以及崩溃残留磁盘孤儿与 `.tmp` 文件。"""
        ts = time.time() if now is None else now
        removed = 0
        with self._write_tx() as conn:
            expired_blobs = conn.execute(
                "SELECT * FROM sticker_blobs WHERE ref_count = 0 AND pin_until < ?",
                (ts,),
            ).fetchall()
            for row in expired_blobs:
                blob = self._row_to_blob(row)
                self._unlink_blob_files(blob)
                conn.execute("DELETE FROM sticker_blobs WHERE sha256 = ?", (blob.sha256,))
                removed += 1
            known_sha = {
                str(r["sha256"])
                for r in conn.execute("SELECT sha256 FROM sticker_blobs").fetchall()
            }

        cutoff_mtime = ts - max(60.0, float(grace_seconds))
        for sub in _BLOB_SUBDIRS:
            directory = self.blob_dir / sub
            if not directory.is_dir():
                continue
            for entry in directory.iterdir():
                if not entry.is_file() or entry.is_symlink():
                    continue
                try:
                    st = entry.stat()
                except OSError:
                    continue
                if st.st_mtime >= cutoff_mtime:
                    continue
                if entry.name.endswith(".tmp"):
                    entry.unlink(missing_ok=True)
                    removed += 1
                    continue
                stem = entry.name.split(".", 1)[0]
                if stem not in known_sha:
                    entry.unlink(missing_ok=True)
                    removed += 1
        return removed

    def close(self) -> None:
        """短连接模型无常驻连接；保留统一关闭钩子以适配应用生命周期。"""
        return None


__all__ = [
    "DEFAULT_BLOB_PIN_SECONDS",
    "ORPHAN_FILE_GRACE_SECONDS",
    "SCHEMA_VERSION",
    "StickerConflictError",
    "StickerStore",
]
