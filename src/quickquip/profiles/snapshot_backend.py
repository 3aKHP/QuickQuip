"""Read-only SQLite observer implementing ``IdentityBackend`` (design-spec §3.3).

Design invariants:
- ``__init__()`` NEVER opens SQLite or creates files/directories (zero import-time IO).
- ``load_scope_index(scope)`` lazily opens ONE ``?mode=ro`` autocommit connection
  (``uri=True, isolation_level=None, check_same_thread=False``, ``PRAGMA query_only=ON``,
  ``busy_timeout=5000``) so ``in_transaction`` stays ``False`` and WAL checkpoints are never
  blocked.
- Under a single ``self._lock``:
  1. ``os.stat(db_path)`` compares ``(st_dev, st_ino)`` to detect ``os.replace`` or deletion;
  2. ``PRAGMA data_version`` detects cross-connection writes (in-process or cross-container);
  3. On change, reads ``scope_revisions`` to invalidate either all scopes (if ``global`` changed)
     or only the mutated scope(s);
  4. Exhausts every cursor with ``fetchall()`` and explicitly closes it.
"""

from __future__ import annotations

from collections import OrderedDict
import logging
import os
from pathlib import Path
import sqlite3
import threading

from quickquip.common.identity import IdentityEntry, IdentityIndex
from quickquip.common.paths import MEMBER_PROFILES_DB_PATH
from quickquip.profiles.config import GLOBAL_SCOPE_KEY
from quickquip.profiles.store import normalize_scope_key, query_effective_members

logger = logging.getLogger(__name__)


class ProfileSnapshotBackend:
    """Lazy read-only observer over ``data/member_profiles.db`` for ``IdentityRepository``."""

    def __init__(
        self,
        db_path: Path | str = MEMBER_PROFILES_DB_PATH,
        *,
        max_cached_scopes: int = 512,
    ) -> None:
        # Strictly zero disk / SQLite IO in __init__.
        self.db_path = Path(db_path)
        self._max_cached_scopes = max(1, int(max_cached_scopes))
        self._lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None
        self._inode_key: tuple[int, int] | None = None
        self._data_version: int | None = None
        self._scope_revisions: dict[str, int] = {}
        self._cache: OrderedDict[str, IdentityIndex] = OrderedDict()

    def _close_locked(self) -> None:
        conn = self._conn
        self._conn = None
        self._inode_key = None
        self._data_version = None
        self._scope_revisions.clear()
        self._cache.clear()
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                logger.debug("profiles observer close failed", exc_info=True)

    def _open_ro_locked(self) -> sqlite3.Connection:
        uri = f"{self.db_path.resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(
            uri,
            uri=True,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        cur = conn.execute("PRAGMA query_only=ON")
        cur.close()
        cur = conn.execute("PRAGMA busy_timeout=5000")
        cur.close()
        return conn

    def _ensure_connection_locked(self) -> sqlite3.Connection | None:
        try:
            st = os.stat(self.db_path)
        except FileNotFoundError:
            if self._conn is not None:
                self._close_locked()
            return None
        except OSError:
            logger.warning("profiles observer stat failed: %s", self.db_path, exc_info=True)
            return None

        inode_key = (int(st.st_dev), int(st.st_ino))
        if self._conn is None or self._inode_key != inode_key:
            self._close_locked()
            try:
                self._conn = self._open_ro_locked()
                self._inode_key = inode_key
            except sqlite3.Error:
                logger.warning("profiles observer failed to open %s", self.db_path, exc_info=True)
                self._close_locked()
                return None
        return self._conn

    def _sync_revisions_locked(self, conn: sqlite3.Connection) -> bool:
        """Check ``PRAGMA data_version`` and evict stale cached scopes.

        Returns ``False`` if schema is not initialized yet.
        """
        cur = conn.execute("PRAGMA data_version")
        try:
            row = cur.fetchone()
        finally:
            cur.close()
        if row is None:
            return False
        dv = int(row[0])

        if self._data_version is not None and dv == self._data_version:
            return True

        try:
            cur = conn.execute("SELECT scope_key, revision FROM scope_revisions")
            try:
                rows = cur.fetchall()
            finally:
                cur.close()
        except sqlite3.OperationalError:
            # Database exists on disk but schema has not been initialized yet.
            return False

        new_revs = {str(r["scope_key"]): int(r["revision"]) for r in rows}
        old_revs = self._scope_revisions

        if self._data_version is None or (
            old_revs.get(GLOBAL_SCOPE_KEY) != new_revs.get(GLOBAL_SCOPE_KEY)
        ):
            self._cache.clear()
        else:
            changed_scopes = {
                scope
                for scope in (set(old_revs) | set(new_revs))
                if old_revs.get(scope) != new_revs.get(scope)
            }
            for scope in changed_scopes:
                self._cache.pop(scope, None)

        self._scope_revisions = new_revs
        self._data_version = dv
        return True

    def load_scope_index(self, scope: str) -> IdentityIndex | None:
        """Return the cached or freshly built :class:`IdentityIndex` for ``scope``."""
        effective_scope = normalize_scope_key(scope)
        with self._lock:
            conn = self._ensure_connection_locked()
            if conn is None:
                return None

            try:
                if not self._sync_revisions_locked(conn):
                    return None
                cached = self._cache.get(effective_scope)
                if cached is not None:
                    self._cache.move_to_end(effective_scope)
                    return cached

                effective_members = query_effective_members(
                    conn,
                    effective_scope,
                    include_hidden=False,
                    include_inactive_facts=False,
                )
            except sqlite3.Error:
                logger.warning(
                    "profiles observer read failed for scope %s; resetting connection",
                    effective_scope,
                    exc_info=True,
                )
                self._close_locked()
                return None

            entries = [
                IdentityEntry(
                    canonical_name=m.canonical_name,
                    qq_ids=list(m.qq_ids),
                    aliases=list(m.aliases),
                    note=m.bio,
                    member_id=m.member_id,
                    account_kind=m.account_kind,
                )
                for m in effective_members
            ]
            index = IdentityIndex(entries=entries)
            index._build_indexes()

            self._cache[effective_scope] = index
            self._cache.move_to_end(effective_scope)
            while len(self._cache) > self._max_cached_scopes:
                self._cache.popitem(last=False)
            return index

    def close(self) -> None:
        """Close the read-only observer connection and clear caches."""
        with self._lock:
            self._close_locked()


__all__ = ["ProfileSnapshotBackend"]
