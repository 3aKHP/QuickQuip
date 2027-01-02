"""SQLite WAL repository for ``data/member_profiles.db`` (design-spec §3.1, §3.2, §5.4).

Concurrency & lock-ordering contract:
- Every write opens an independent short-lived connection with ``isolation_level=None``
  and acquires ``BEGIN IMMEDIATE`` (single lock order; NEVER wrap writes in a per-member
  ``threading.Lock``).
- ``PRAGMA foreign_keys = ON`` is enforced on every connection.
- Optimistic locking uses pure integer ``version`` columns on ``members``,
  ``member_scope_overrides``, and ``member_facts``; ``member_qq_bindings`` and
  ``member_aliases`` use idempotent add/remove primitives.
- ``notify_recall`` acquires ``BEGIN IMMEDIATE`` FIRST, fast-checks the 3 ``*_recall``
  partial indexes, and immediately ``ROLLBACK``s on miss (0 WAL frames written).
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
import json
import logging
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any
import uuid

from quickquip.common.fs_durability import ensure_directory
from quickquip.common.paths import MEMBER_PROFILES_DB_PATH
from quickquip.common.sqlite_utils import (
    SqliteInitRetry,
    configure_connection,
    enable_wal,
)
from quickquip.profiles.config import GLOBAL_SCOPE_KEY
from quickquip.profiles.models import (
    AliasRecord,
    EffectiveMember,
    MemberFactRecord,
    MemberProfileGroupFlags,
    MemberRecord,
    ProfileConflictError,
    ProfileNotFoundError,
    QQBindingRecord,
    RecallResult,
    ScopeOverrideRecord,
)

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1

_DDL_SCRIPT = """
CREATE TABLE IF NOT EXISTS profile_meta (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS scope_revisions (
    scope_key  TEXT    PRIMARY KEY,
    revision   INTEGER NOT NULL DEFAULT 0,
    updated_at REAL    NOT NULL
);

CREATE TABLE IF NOT EXISTS member_profile_group_flags (
    scope_key               TEXT    PRIMARY KEY,
    enabled                 INTEGER,
    archivist_write_enabled INTEGER,
    updated_at              REAL    NOT NULL
);

CREATE TABLE IF NOT EXISTS legacy_import_ledger (
    scope_key   TEXT    NOT NULL,
    source_kind TEXT    NOT NULL,
    file_sha256 TEXT    NOT NULL,
    entry_count INTEGER NOT NULL,
    imported_at REAL    NOT NULL,
    PRIMARY KEY (scope_key, source_kind, file_sha256)
);

CREATE TABLE IF NOT EXISTS members (
    id                    TEXT    PRIMARY KEY,
    owner_scope           TEXT    NOT NULL,
    account_kind          TEXT    NOT NULL DEFAULT 'person'
                                  CHECK (account_kind IN ('person', 'special_account')),
    canonical_name        TEXT    NOT NULL,
    bio                   TEXT    NOT NULL DEFAULT '',
    status                TEXT    NOT NULL DEFAULT 'active'
                                  CHECK (status IN ('active', 'deleted')),
    version               INTEGER NOT NULL DEFAULT 1,
    name_sticky_level     INTEGER NOT NULL DEFAULT 0,
    bio_sticky_level      INTEGER NOT NULL DEFAULT 0,
    locked_level          INTEGER NOT NULL DEFAULT 0,
    bio_source_message_id TEXT    NOT NULL DEFAULT '',
    bio_prev_value        TEXT,
    writer                TEXT    NOT NULL,
    source_kind           TEXT    NOT NULL,
    owner_user_id         TEXT    NOT NULL DEFAULT '',
    evidence_refs_json    TEXT    NOT NULL DEFAULT '[]',
    last_verified_at      REAL,
    created_at            REAL    NOT NULL,
    updated_at            REAL    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_members_scope_status
    ON members(owner_scope, status);
CREATE INDEX IF NOT EXISTS idx_members_bio_recall
    ON members(owner_scope, bio_source_message_id) WHERE bio_source_message_id != '';

CREATE TABLE IF NOT EXISTS member_scope_overrides (
    member_id             TEXT    NOT NULL REFERENCES members(id) ON DELETE CASCADE,
    scope_key             TEXT    NOT NULL CHECK (scope_key != 'global'),
    canonical_name        TEXT,
    bio                   TEXT,
    locked_level          INTEGER,
    is_deleted            INTEGER NOT NULL DEFAULT 0 CHECK (is_deleted IN (0, 1)),
    version               INTEGER NOT NULL DEFAULT 1,
    name_sticky_level     INTEGER NOT NULL DEFAULT 0,
    bio_sticky_level      INTEGER NOT NULL DEFAULT 0,
    bio_source_message_id TEXT    NOT NULL DEFAULT '',
    bio_prev_value        TEXT,
    writer                TEXT    NOT NULL,
    source_kind           TEXT    NOT NULL,
    owner_user_id         TEXT    NOT NULL DEFAULT '',
    evidence_refs_json    TEXT    NOT NULL DEFAULT '[]',
    last_verified_at      REAL,
    created_at            REAL    NOT NULL,
    updated_at            REAL    NOT NULL,
    PRIMARY KEY (member_id, scope_key)
);
CREATE INDEX IF NOT EXISTS idx_overrides_bio_recall
    ON member_scope_overrides(scope_key, bio_source_message_id) WHERE bio_source_message_id != '';

CREATE TABLE IF NOT EXISTS member_qq_bindings (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    member_id             TEXT    NOT NULL REFERENCES members(id) ON DELETE CASCADE,
    scope_key             TEXT    NOT NULL,
    qq_id                 TEXT    NOT NULL,
    is_primary            INTEGER NOT NULL DEFAULT 0 CHECK (is_primary IN (0, 1)),
    status                TEXT    NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'deleted')),
    sticky_level          INTEGER NOT NULL DEFAULT 0,
    writer                TEXT    NOT NULL,
    source_kind           TEXT    NOT NULL,
    owner_user_id         TEXT    NOT NULL DEFAULT '',
    evidence_refs_json    TEXT    NOT NULL DEFAULT '[]',
    last_verified_at      REAL,
    created_at            REAL    NOT NULL,
    updated_at            REAL    NOT NULL,
    UNIQUE (member_id, scope_key, qq_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_qq_active_per_scope
    ON member_qq_bindings(scope_key, qq_id) WHERE status = 'active';
CREATE UNIQUE INDEX IF NOT EXISTS uq_qq_primary_per_member_scope
    ON member_qq_bindings(member_id, scope_key) WHERE status = 'active' AND is_primary = 1;

CREATE TABLE IF NOT EXISTS member_aliases (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    member_id             TEXT    NOT NULL REFERENCES members(id) ON DELETE CASCADE,
    scope_key             TEXT    NOT NULL,
    alias                 TEXT    NOT NULL CHECK (instr(alias, '*') = 0),
    alias_norm            TEXT    NOT NULL,
    status                TEXT    NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'deleted')),
    sticky_level          INTEGER NOT NULL DEFAULT 0,
    writer                TEXT    NOT NULL,
    source_kind           TEXT    NOT NULL,
    owner_user_id         TEXT    NOT NULL DEFAULT '',
    evidence_refs_json    TEXT    NOT NULL DEFAULT '[]',
    last_verified_at      REAL,
    created_at            REAL    NOT NULL,
    updated_at            REAL    NOT NULL,
    UNIQUE (member_id, scope_key, alias_norm)
);

CREATE TABLE IF NOT EXISTS member_facts (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    member_id             TEXT    NOT NULL REFERENCES members(id) ON DELETE CASCADE,
    scope_key             TEXT    NOT NULL,
    category              TEXT    NOT NULL DEFAULT 'general'
                                  CHECK (category IN (
                                      'role','interest','trait','preference',
                                      'relation','naming_hint','general'
                                  )),
    fact_key              TEXT    NOT NULL DEFAULT '',
    content               TEXT    NOT NULL,
    confidence            REAL    NOT NULL DEFAULT 1.0,
    status                TEXT    NOT NULL DEFAULT 'active'
                                  CHECK (status IN ('active', 'superseded', 'stale', 'deleted')),
    base_fact_id          INTEGER REFERENCES member_facts(id) ON DELETE SET NULL,
    version               INTEGER NOT NULL DEFAULT 1,
    sticky_level          INTEGER NOT NULL DEFAULT 0,
    source_message_id     TEXT    NOT NULL DEFAULT '',
    writer                TEXT    NOT NULL,
    source_kind           TEXT    NOT NULL,
    owner_user_id         TEXT    NOT NULL DEFAULT '',
    evidence_refs_json    TEXT    NOT NULL DEFAULT '[]',
    last_verified_at      REAL,
    created_at            REAL    NOT NULL,
    updated_at            REAL    NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_fact_key_active
    ON member_facts(member_id, scope_key, fact_key) WHERE fact_key != '' AND status = 'active';
CREATE INDEX IF NOT EXISTS idx_facts_recall
    ON member_facts(scope_key, source_message_id) WHERE source_message_id != '';

CREATE TABLE IF NOT EXISTS group_role_cache (
    group_id   TEXT NOT NULL,
    user_id    TEXT NOT NULL,
    role       TEXT NOT NULL CHECK (role IN ('owner', 'admin')),
    source     TEXT NOT NULL DEFAULT 'event',
    updated_at REAL NOT NULL,
    PRIMARY KEY (group_id, user_id)
);
CREATE INDEX IF NOT EXISTS idx_group_role_cache_group_role
    ON group_role_cache(group_id, role);

CREATE TABLE IF NOT EXISTS group_role_sync_meta (
    group_id   TEXT PRIMARY KEY,
    synced_at  REAL NOT NULL
);
"""


def generate_member_id() -> str:
    """Generate a stable unique member identifier (``m_<hex>``)."""
    return f"m_{uuid.uuid4().hex[:16]}"


def normalize_scope_key(scope: int | str) -> str:
    """Normalize a scope input: numeric group ID stays numeric string, else ``'global'``."""
    raw = str(scope or "").strip()
    if raw.isascii() and raw.isdigit():
        return raw
    return GLOBAL_SCOPE_KEY


def _decode_refs(raw: str | None) -> tuple[str, ...]:
    if not raw:
        return ()
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, list):
            return tuple(str(item) for item in parsed if str(item).strip())
    except (ValueError, TypeError):
        pass
    return ()


def _encode_refs(refs: Sequence[str] | None) -> str:
    if not refs:
        return "[]"
    deduped: list[str] = []
    seen: set[str] = set()
    for item in refs:
        text = str(item or "").strip()
        if text and text not in seen:
            seen.add(text)
            deduped.append(text)
    return json.dumps(deduped, ensure_ascii=False)


def _fetchall_closed(conn: sqlite3.Connection, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
    """Execute a SELECT, exhaust all rows via fetchall(), and explicitly close the cursor."""
    cur = conn.execute(sql, params)
    try:
        return cur.fetchall()
    finally:
        cur.close()


def _fetchone_closed(
    conn: sqlite3.Connection, sql: str, params: tuple = ()
) -> sqlite3.Row | None:
    cur = conn.execute(sql, params)
    try:
        return cur.fetchone()
    finally:
        cur.close()


def _row_to_member(row: sqlite3.Row) -> MemberRecord:
    return MemberRecord(
        id=str(row["id"]),
        owner_scope=str(row["owner_scope"]),
        account_kind=str(row["account_kind"]),
        canonical_name=str(row["canonical_name"]),
        bio=str(row["bio"]),
        status=str(row["status"]),
        version=int(row["version"]),
        name_sticky_level=int(row["name_sticky_level"]),
        bio_sticky_level=int(row["bio_sticky_level"]),
        locked_level=int(row["locked_level"]),
        bio_source_message_id=str(row["bio_source_message_id"]),
        bio_prev_value=None if row["bio_prev_value"] is None else str(row["bio_prev_value"]),
        writer=str(row["writer"]),
        source_kind=str(row["source_kind"]),
        owner_user_id=str(row["owner_user_id"]),
        evidence_refs=_decode_refs(row["evidence_refs_json"]),
        last_verified_at=(
            None if row["last_verified_at"] is None else float(row["last_verified_at"])
        ),
        created_at=float(row["created_at"]),
        updated_at=float(row["updated_at"]),
    )


def _row_to_override(row: sqlite3.Row) -> ScopeOverrideRecord:
    return ScopeOverrideRecord(
        member_id=str(row["member_id"]),
        scope_key=str(row["scope_key"]),
        canonical_name=None if row["canonical_name"] is None else str(row["canonical_name"]),
        bio=None if row["bio"] is None else str(row["bio"]),
        locked_level=None if row["locked_level"] is None else int(row["locked_level"]),
        is_deleted=bool(row["is_deleted"]),
        version=int(row["version"]),
        name_sticky_level=int(row["name_sticky_level"]),
        bio_sticky_level=int(row["bio_sticky_level"]),
        bio_source_message_id=str(row["bio_source_message_id"]),
        bio_prev_value=None if row["bio_prev_value"] is None else str(row["bio_prev_value"]),
        writer=str(row["writer"]),
        source_kind=str(row["source_kind"]),
        owner_user_id=str(row["owner_user_id"]),
        evidence_refs=_decode_refs(row["evidence_refs_json"]),
        last_verified_at=(
            None if row["last_verified_at"] is None else float(row["last_verified_at"])
        ),
        created_at=float(row["created_at"]),
        updated_at=float(row["updated_at"]),
    )


def _row_to_qq(row: sqlite3.Row) -> QQBindingRecord:
    return QQBindingRecord(
        id=int(row["id"]),
        member_id=str(row["member_id"]),
        scope_key=str(row["scope_key"]),
        qq_id=str(row["qq_id"]),
        is_primary=bool(row["is_primary"]),
        status=str(row["status"]),
        sticky_level=int(row["sticky_level"]),
        writer=str(row["writer"]),
        source_kind=str(row["source_kind"]),
        owner_user_id=str(row["owner_user_id"]),
        evidence_refs=_decode_refs(row["evidence_refs_json"]),
        last_verified_at=(
            None if row["last_verified_at"] is None else float(row["last_verified_at"])
        ),
        created_at=float(row["created_at"]),
        updated_at=float(row["updated_at"]),
    )


def _row_to_alias(row: sqlite3.Row) -> AliasRecord:
    return AliasRecord(
        id=int(row["id"]),
        member_id=str(row["member_id"]),
        scope_key=str(row["scope_key"]),
        alias=str(row["alias"]),
        alias_norm=str(row["alias_norm"]),
        status=str(row["status"]),
        sticky_level=int(row["sticky_level"]),
        writer=str(row["writer"]),
        source_kind=str(row["source_kind"]),
        owner_user_id=str(row["owner_user_id"]),
        evidence_refs=_decode_refs(row["evidence_refs_json"]),
        last_verified_at=(
            None if row["last_verified_at"] is None else float(row["last_verified_at"])
        ),
        created_at=float(row["created_at"]),
        updated_at=float(row["updated_at"]),
    )


def _row_to_fact(row: sqlite3.Row) -> MemberFactRecord:
    return MemberFactRecord(
        id=int(row["id"]),
        member_id=str(row["member_id"]),
        scope_key=str(row["scope_key"]),
        category=str(row["category"]),
        fact_key=str(row["fact_key"]),
        content=str(row["content"]),
        confidence=float(row["confidence"]),
        status=str(row["status"]),
        base_fact_id=None if row["base_fact_id"] is None else int(row["base_fact_id"]),
        version=int(row["version"]),
        sticky_level=int(row["sticky_level"]),
        source_message_id=str(row["source_message_id"]),
        writer=str(row["writer"]),
        source_kind=str(row["source_kind"]),
        owner_user_id=str(row["owner_user_id"]),
        evidence_refs=_decode_refs(row["evidence_refs_json"]),
        last_verified_at=(
            None if row["last_verified_at"] is None else float(row["last_verified_at"])
        ),
        created_at=float(row["created_at"]),
        updated_at=float(row["updated_at"]),
    )


def query_effective_members(
    conn: sqlite3.Connection,
    scope_key: str,
    *,
    include_hidden: bool = False,
    include_inactive_facts: bool = False,
    member_id: str | None = None,
) -> list[EffectiveMember]:
    """Read and merge effective members for ``scope_key`` (pure read, cursor-safe).

    Shared between :class:`ProfileStore` and :class:`ProfileSnapshotBackend` so runtime
    snapshots and service queries share one single merge semantics implementation.
    """
    effective_scope = normalize_scope_key(scope_key)
    is_group = effective_scope != GLOBAL_SCOPE_KEY

    if member_id is not None:
        if is_group:
            member_rows = _fetchall_closed(
                conn,
                "SELECT * FROM members WHERE id = ? AND status = 'active' "
                "AND owner_scope IN ('global', ?)",
                (member_id, effective_scope),
            )
        else:
            member_rows = _fetchall_closed(
                conn,
                "SELECT * FROM members WHERE id = ? AND status = 'active' "
                "AND owner_scope = 'global'",
                (member_id,),
            )
    elif is_group:
        member_rows = _fetchall_closed(
            conn,
            "SELECT * FROM members WHERE status = 'active' "
            "AND owner_scope IN ('global', ?) ORDER BY created_at ASC, id ASC",
            (effective_scope,),
        )
    else:
        member_rows = _fetchall_closed(
            conn,
            "SELECT * FROM members WHERE status = 'active' "
            "AND owner_scope = 'global' ORDER BY created_at ASC, id ASC",
        )

    if not member_rows:
        return []

    members = [_row_to_member(r) for r in member_rows]
    active_ids = {m.id for m in members}

    # For single-member lookup in group scope, we still need all active group QQ claims
    # from other members so cross-member QQ stealing is accurately reflected.
    overrides_by_member: dict[str, ScopeOverrideRecord] = {}
    qqs_by_member_scope: dict[tuple[str, str], list[QQBindingRecord]] = {}
    aliases_by_member_scope: dict[tuple[str, str], list[AliasRecord]] = {}
    facts_by_member_scope: dict[tuple[str, str], list[MemberFactRecord]] = {}
    group_claimed_qq_owner: dict[str, str] = {}

    if is_group:
        for row in _fetchall_closed(
            conn,
            "SELECT * FROM member_scope_overrides WHERE scope_key = ?",
            (effective_scope,),
        ):
            rec = _row_to_override(row)
            if rec.member_id in active_ids:
                overrides_by_member[rec.member_id] = rec

        # Load all active group-scope QQ claims (for active members) for conflict exclusion.
        for row in _fetchall_closed(
            conn,
            """
            SELECT b.member_id, b.qq_id
            FROM member_qq_bindings b
            JOIN members m ON m.id = b.member_id
            WHERE b.scope_key = ? AND b.status = 'active' AND m.status = 'active'
            """,
            (effective_scope,),
        ):
            group_claimed_qq_owner[str(row["qq_id"])] = str(row["member_id"])

        qq_rows = _fetchall_closed(
            conn,
            "SELECT * FROM member_qq_bindings WHERE scope_key IN ('global', ?) ORDER BY id ASC",
            (effective_scope,),
        )
        alias_rows = _fetchall_closed(
            conn,
            "SELECT * FROM member_aliases WHERE scope_key IN ('global', ?) ORDER BY id ASC",
            (effective_scope,),
        )
        fact_rows = _fetchall_closed(
            conn,
            "SELECT * FROM member_facts WHERE scope_key IN ('global', ?) ORDER BY id ASC",
            (effective_scope,),
        )
    else:
        qq_rows = _fetchall_closed(
            conn,
            "SELECT * FROM member_qq_bindings WHERE scope_key = 'global' ORDER BY id ASC",
        )
        alias_rows = _fetchall_closed(
            conn,
            "SELECT * FROM member_aliases WHERE scope_key = 'global' ORDER BY id ASC",
        )
        fact_rows = _fetchall_closed(
            conn,
            "SELECT * FROM member_facts WHERE scope_key = 'global' ORDER BY id ASC",
        )

    for row in qq_rows:
        q = _row_to_qq(row)
        if q.member_id in active_ids:
            qqs_by_member_scope.setdefault((q.member_id, q.scope_key), []).append(q)
    for row in alias_rows:
        a = _row_to_alias(row)
        if a.member_id in active_ids:
            aliases_by_member_scope.setdefault((a.member_id, a.scope_key), []).append(a)
    for row in fact_rows:
        f = _row_to_fact(row)
        if f.member_id in active_ids:
            facts_by_member_scope.setdefault((f.member_id, f.scope_key), []).append(f)

    group_owned = [m for m in members if m.owner_scope == effective_scope and is_group]
    global_owned = [m for m in members if m.owner_scope == GLOBAL_SCOPE_KEY]

    result: list[EffectiveMember] = []

    # 1. Group-owned members first (design-spec §3.2)
    for m in group_owned:
        active_qqs = [
            b for b in qqs_by_member_scope.get((m.id, effective_scope), []) if b.status == "active"
        ]
        active_qqs.sort(key=lambda b: (0 if b.is_primary else 1, b.id))
        active_aliases = [
            a
            for a in aliases_by_member_scope.get((m.id, effective_scope), [])
            if a.status == "active"
        ]
        facts = facts_by_member_scope.get((m.id, effective_scope), [])
        if not include_inactive_facts:
            facts = [f for f in facts if f.status == "active"]

        result.append(
            EffectiveMember(
                member_id=m.id,
                owner_scope=m.owner_scope,
                effective_scope=effective_scope,
                account_kind=m.account_kind,
                canonical_name=m.canonical_name,
                bio=m.bio,
                qq_ids=tuple(b.qq_id for b in active_qqs),
                qq_bindings=tuple(active_qqs),
                aliases=tuple(a.alias for a in active_aliases),
                alias_records=tuple(active_aliases),
                facts=tuple(facts),
                version=m.version,
                base_version=m.version,
                override_version=None,
                name_sticky_level=m.name_sticky_level,
                bio_sticky_level=m.bio_sticky_level,
                locked_level=m.locked_level,
                is_override_deleted=False,
                hidden_by_zero_qq=False,
                overridden_fields=frozenset(),
                base_canonical_name=m.canonical_name,
                base_bio=m.bio,
                base_locked_level=m.locked_level,
                status=m.status,
                created_at=m.created_at,
                updated_at=m.updated_at,
            )
        )

    # 2. Global members (raw in global scope, merged with overrides/tombstones in group scope)
    for m in global_owned:
        global_qqs = [
            b
            for b in qqs_by_member_scope.get((m.id, GLOBAL_SCOPE_KEY), [])
            if b.status == "active"
        ]
        global_aliases = [
            a
            for a in aliases_by_member_scope.get((m.id, GLOBAL_SCOPE_KEY), [])
            if a.status == "active"
        ]
        global_facts = facts_by_member_scope.get((m.id, GLOBAL_SCOPE_KEY), [])

        if not is_group:
            global_qqs.sort(key=lambda b: (0 if b.is_primary else 1, b.id))
            vis_facts = (
                global_facts
                if include_inactive_facts
                else [f for f in global_facts if f.status == "active"]
            )
            result.append(
                EffectiveMember(
                    member_id=m.id,
                    owner_scope=m.owner_scope,
                    effective_scope=GLOBAL_SCOPE_KEY,
                    account_kind=m.account_kind,
                    canonical_name=m.canonical_name,
                    bio=m.bio,
                    qq_ids=tuple(b.qq_id for b in global_qqs),
                    qq_bindings=tuple(global_qqs),
                    aliases=tuple(a.alias for a in global_aliases),
                    alias_records=tuple(global_aliases),
                    facts=tuple(vis_facts),
                    version=m.version,
                    base_version=m.version,
                    override_version=None,
                    name_sticky_level=m.name_sticky_level,
                    bio_sticky_level=m.bio_sticky_level,
                    locked_level=m.locked_level,
                    is_override_deleted=False,
                    hidden_by_zero_qq=False,
                    overridden_fields=frozenset(),
                    base_canonical_name=m.canonical_name,
                    base_bio=m.bio,
                    base_locked_level=m.locked_level,
                    status=m.status,
                    created_at=m.created_at,
                    updated_at=m.updated_at,
                )
            )
            continue

        override = overrides_by_member.get(m.id)
        is_override_deleted = bool(override and override.is_deleted)
        if is_override_deleted and not include_hidden:
            continue

        overridden_fields: set[str] = set()
        if override is not None:
            if override.is_deleted:
                overridden_fields.add("is_deleted")
            if override.canonical_name is not None:
                overridden_fields.add("canonical_name")
            if override.bio is not None:
                overridden_fields.add("bio")
            if override.locked_level is not None:
                overridden_fields.add("locked_level")

        eff_name = (
            override.canonical_name
            if (override is not None and override.canonical_name is not None)
            else m.canonical_name
        )
        eff_bio = (
            override.bio
            if (override is not None and override.bio is not None)
            else m.bio
        )
        eff_locked = (
            override.locked_level
            if (override is not None and override.locked_level is not None)
            else m.locked_level
        )
        eff_name_sticky = (
            max(m.name_sticky_level, override.name_sticky_level)
            if override is not None
            else m.name_sticky_level
        )
        eff_bio_sticky = (
            max(m.bio_sticky_level, override.bio_sticky_level)
            if override is not None
            else m.bio_sticky_level
        )

        # Merge QQs: (global_active - group_tombstones - claimed_by_others) U group_active
        group_qq_rows = qqs_by_member_scope.get((m.id, effective_scope), [])
        if group_qq_rows:
            overridden_fields.add("qq_ids")
        group_tombstoned_qqs = {b.qq_id for b in group_qq_rows if b.status == "deleted"}
        group_active_qqs = [b for b in group_qq_rows if b.status == "active"]

        merged_qqs: dict[str, tuple[QQBindingRecord, bool, bool]] = {}
        for b in global_qqs:
            if b.qq_id in group_tombstoned_qqs:
                continue
            claimer = group_claimed_qq_owner.get(b.qq_id)
            if claimer is not None and claimer != m.id:
                continue
            merged_qqs[b.qq_id] = (b, False, b.is_primary)
        for b in group_active_qqs:
            prev = merged_qqs.get(b.qq_id)
            was_global_primary = prev[2] if prev is not None else False
            merged_qqs[b.qq_id] = (b, b.is_primary, was_global_primary)

        ordered_qq_items = sorted(
            merged_qqs.values(),
            key=lambda item: (0 if item[1] else 1, 0 if item[2] else 1, item[0].id),
        )
        eff_qq_bindings = [item[0] for item in ordered_qq_items]

        hidden_by_zero_qq = bool(global_qqs) and not eff_qq_bindings
        if hidden_by_zero_qq and not include_hidden:
            continue

        # Merge aliases: (global_active - group_tombstones) U group_active
        group_alias_rows = aliases_by_member_scope.get((m.id, effective_scope), [])
        if group_alias_rows:
            overridden_fields.add("aliases")
        group_tombstoned_norms = {a.alias_norm for a in group_alias_rows if a.status == "deleted"}
        group_active_aliases = [a for a in group_alias_rows if a.status == "active"]

        merged_aliases: dict[str, AliasRecord] = {}
        for a in global_aliases:
            if a.alias_norm not in group_tombstoned_norms:
                merged_aliases[a.alias_norm] = a
        for a in group_active_aliases:
            merged_aliases[a.alias_norm] = a
        eff_aliases = list(merged_aliases.values())

        # Merge facts: base_fact_id / fact_key override & tombstone
        group_fact_rows = facts_by_member_scope.get((m.id, effective_scope), [])
        if group_fact_rows:
            overridden_fields.add("facts")
        overridden_base_ids = {
            f.base_fact_id for f in group_fact_rows if f.base_fact_id is not None
        }
        overridden_fact_keys = {f.fact_key for f in group_fact_rows if f.fact_key}

        eff_facts: list[MemberFactRecord] = []
        for f in global_facts:
            if f.id in overridden_base_ids:
                continue
            if f.fact_key and f.fact_key in overridden_fact_keys:
                continue
            eff_facts.append(f)
        eff_facts.extend(group_fact_rows)
        if not include_inactive_facts:
            eff_facts = [f for f in eff_facts if f.status == "active"]

        result.append(
            EffectiveMember(
                member_id=m.id,
                owner_scope=m.owner_scope,
                effective_scope=effective_scope,
                account_kind=m.account_kind,
                canonical_name=eff_name,
                bio=eff_bio,
                qq_ids=tuple(b.qq_id for b in eff_qq_bindings),
                qq_bindings=tuple(eff_qq_bindings),
                aliases=tuple(a.alias for a in eff_aliases),
                alias_records=tuple(eff_aliases),
                facts=tuple(eff_facts),
                version=override.version if override is not None else m.version,
                base_version=m.version,
                override_version=override.version if override is not None else None,
                name_sticky_level=eff_name_sticky,
                bio_sticky_level=eff_bio_sticky,
                locked_level=eff_locked,
                override_name_sticky_level=override.name_sticky_level if override else 0,
                override_bio_sticky_level=override.bio_sticky_level if override else 0,
                is_override_deleted=is_override_deleted,
                hidden_by_zero_qq=hidden_by_zero_qq,
                overridden_fields=frozenset(overridden_fields),
                base_canonical_name=m.canonical_name,
                base_bio=m.bio,
                base_locked_level=m.locked_level,
                status=m.status,
                created_at=m.created_at,
                updated_at=max(m.updated_at, override.updated_at) if override else m.updated_at,
            )
        )

    return result


_MAX_CACHED_ROLE_GROUPS = 256


class ProfileStore:
    """SQLite WAL store for ``data/member_profiles.db``."""

    def __init__(self, db_path: Path | str = MEMBER_PROFILES_DB_PATH) -> None:
        self.db_path = Path(db_path)
        self._init_retry = SqliteInitRetry(cooldown_seconds=30.0)
        self._initialized = False
        self._role_cache_lock = threading.Lock()
        self._cached_bot_self_id: str | None = None
        self._group_role_cache: OrderedDict[str, dict[str, str]] = OrderedDict()
        self._try_init()

    def _connect(self, *, autocommit: bool = True) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=10.0,
            isolation_level=None if autocommit else "",
        )
        conn.row_factory = sqlite3.Row
        configure_connection(conn, busy_timeout_ms=10_000, synchronous="NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _try_init(self) -> None:
        try:
            self._init_schema()
            self._initialized = True
            self._init_retry.mark_available()
        except (OSError, sqlite3.Error) as exc:
            logger.warning("profiles: 数据库初始化失败：%s", exc)
            self._init_retry.mark_unavailable()

    def _ensure_ready(self) -> None:
        if self._initialized and not self._init_retry.unavailable:
            return
        if not self._init_retry.maybe_retry(self._init_schema, label="member_profiles.db"):
            raise sqlite3.OperationalError("member_profiles database unavailable")
        self._initialized = True

    def _init_schema(self) -> None:
        ensure_directory(self.db_path.parent)
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        try:
            enable_wal(conn, busy_timeout_ms=10_000, synchronous="NORMAL")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.executescript(_DDL_SCRIPT)
            conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            now = time.time()
            conn.execute(
                "INSERT OR IGNORE INTO profile_meta(key, value, updated_at) VALUES (?, ?, ?)",
                ("schema_version", str(SCHEMA_VERSION), now),
            )
            conn.execute(
                "INSERT OR IGNORE INTO profile_meta(key, value, updated_at) VALUES (?, ?, ?)",
                ("revision", "0", now),
            )
            conn.execute(
                "INSERT OR IGNORE INTO profile_meta(key, value, updated_at) VALUES (?, ?, ?)",
                ("global_revision", "0", now),
            )
            conn.commit()
        finally:
            conn.close()

    def close(self) -> None:
        """Short-lived connections are closed after each operation; kept for lifecycle symmetry."""
        return None

    @contextmanager
    def read_conn(self) -> Iterator[sqlite3.Connection]:
        self._ensure_ready()
        conn = self._connect(autocommit=True)
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def write_tx(
        self,
        *,
        before_commit_check: Callable[[], None] | None = None,
    ) -> Iterator[sqlite3.Connection]:
        """Acquire a short-lived ``BEGIN IMMEDIATE`` transaction (single lock order)."""
        self._ensure_ready()
        conn = self._connect(autocommit=True)
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                if before_commit_check is not None:
                    before_commit_check()
                yield conn
                if conn.in_transaction:
                    conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()

    @staticmethod
    def bump_scope_revision(
        conn: sqlite3.Connection, scope_key: str, now: float | None = None
    ) -> int:
        """Atomically increment ``scope_revisions`` and ``profile_meta`` inside a write tx."""
        ts = time.time() if now is None else float(now)
        norm_scope = normalize_scope_key(scope_key)
        conn.execute(
            """
            INSERT INTO scope_revisions(scope_key, revision, updated_at)
            VALUES (?, 1, ?)
            ON CONFLICT(scope_key) DO UPDATE SET
                revision = revision + 1,
                updated_at = excluded.updated_at
            """,
            (norm_scope, ts),
        )
        row = _fetchone_closed(
            conn,
            "SELECT revision FROM scope_revisions WHERE scope_key = ?",
            (norm_scope,),
        )
        new_rev = int(row["revision"]) if row is not None else 1

        # Increment monotonic global metadata revision counters.
        meta_row = _fetchone_closed(
            conn, "SELECT value FROM profile_meta WHERE key = 'revision'"
        )
        total_rev = (int(meta_row["value"]) if meta_row is not None else 0) + 1
        conn.execute(
            """
            INSERT INTO profile_meta(key, value, updated_at)
            VALUES ('revision', ?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
            """,
            (str(total_rev), ts),
        )
        if norm_scope == GLOBAL_SCOPE_KEY:
            conn.execute(
                """
                INSERT INTO profile_meta(key, value, updated_at)
                VALUES ('global_revision', ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (str(new_rev), ts),
            )
        return new_rev

    # ── Reads ────────────────────────────────────────────────────────────────

    def list_effective_members(
        self,
        scope_key: str,
        *,
        include_hidden: bool = False,
        include_inactive_facts: bool = False,
    ) -> list[EffectiveMember]:
        with self.read_conn() as conn:
            return query_effective_members(
                conn,
                scope_key,
                include_hidden=include_hidden,
                include_inactive_facts=include_inactive_facts,
            )

    def get_effective_member(
        self,
        scope_key: str,
        member_id: str,
        *,
        include_hidden: bool = True,
        include_inactive_facts: bool = False,
    ) -> EffectiveMember | None:
        with self.read_conn() as conn:
            items = query_effective_members(
                conn,
                scope_key,
                include_hidden=include_hidden,
                include_inactive_facts=include_inactive_facts,
                member_id=member_id,
            )
            return items[0] if items else None

    def get_member_record(self, member_id: str) -> MemberRecord | None:
        with self.read_conn() as conn:
            row = _fetchone_closed(conn, "SELECT * FROM members WHERE id = ?", (member_id,))
            return _row_to_member(row) if row is not None else None

    def get_scope_override(self, member_id: str, scope_key: str) -> ScopeOverrideRecord | None:
        with self.read_conn() as conn:
            row = _fetchone_closed(
                conn,
                "SELECT * FROM member_scope_overrides WHERE member_id = ? AND scope_key = ?",
                (member_id, scope_key),
            )
            return _row_to_override(row) if row is not None else None

    @staticmethod
    def get_fact_record_tx(conn: sqlite3.Connection, fact_id: int) -> MemberFactRecord | None:
        row = _fetchone_closed(
            conn, "SELECT * FROM member_facts WHERE id = ?", (int(fact_id),)
        )
        return _row_to_fact(row) if row is not None else None

    def get_fact_record(self, fact_id: int) -> MemberFactRecord | None:
        with self.read_conn() as conn:
            return self.get_fact_record_tx(conn, fact_id)

    def is_qq_bound_in_group_scope(self, group_id: str, qq_id: str) -> bool:
        """Ring-2 DB check: True ONLY if ``qq_id`` belongs to a group-owned member or has a
        group-scoped binding/override in ``group_id`` (NEVER pure global QQs unobserved here)."""
        gid = normalize_scope_key(group_id)
        if gid == GLOBAL_SCOPE_KEY:
            return False
        qq = str(qq_id or "").strip()
        if not qq:
            return False
        with self.read_conn() as conn:
            row = _fetchone_closed(
                conn,
                """
                SELECT 1
                FROM member_qq_bindings b
                JOIN members m ON m.id = b.member_id
                WHERE b.qq_id = ? AND b.status = 'active' AND m.status = 'active'
                  AND (
                      b.scope_key = ?
                      OR m.owner_scope = ?
                      OR EXISTS (
                          SELECT 1 FROM member_scope_overrides o
                          WHERE o.member_id = m.id AND o.scope_key = ? AND o.is_deleted = 0
                      )
                  )
                LIMIT 1
                """,
                (qq, gid, gid, gid),
            )
            return row is not None

    def get_scope_revision(self, scope_key: str) -> int:
        norm = normalize_scope_key(scope_key)
        with self.read_conn() as conn:
            row = _fetchone_closed(
                conn,
                "SELECT revision FROM scope_revisions WHERE scope_key = ?",
                (norm,),
            )
            return int(row["revision"]) if row is not None else 0

    def list_scopes(self) -> list[str]:
        """Return sorted unique non-global numeric scopes present in the database."""
        with self.read_conn() as conn:
            rows = _fetchall_closed(
                conn,
                """
                SELECT owner_scope AS scope_key FROM members WHERE status = 'active'
                UNION
                SELECT scope_key FROM member_scope_overrides
                UNION
                SELECT scope_key FROM member_qq_bindings WHERE status = 'active'
                UNION
                SELECT scope_key FROM member_aliases WHERE status = 'active'
                UNION
                SELECT scope_key FROM member_facts WHERE status = 'active'
                UNION
                SELECT scope_key FROM member_profile_group_flags
                UNION
                SELECT scope_key FROM scope_revisions
                """,
            )
            scopes = {
                str(r["scope_key"]).strip()
                for r in rows
                if str(r["scope_key"]).strip()
                and str(r["scope_key"]).strip() != GLOBAL_SCOPE_KEY
                and str(r["scope_key"]).strip().isascii()
                and str(r["scope_key"]).strip().isdigit()
            }
            return sorted(scopes)

    def get_provenance_map(
        self,
        scope_key: str,
        member_ids: Sequence[str] | None = None,
    ) -> dict[str, tuple[str, str]]:
        """Return ``{member_id: (writer, source_kind)}`` for effective view in ``scope_key``."""
        norm_scope = normalize_scope_key(scope_key)
        with self.read_conn() as conn:
            if member_ids is not None:
                ids = [str(mid) for mid in member_ids if str(mid)]
                if not ids:
                    return {}
                placeholders = ",".join("?" for _ in ids)
                member_rows = _fetchall_closed(
                    conn,
                    f"SELECT id, writer, source_kind FROM members WHERE id IN ({placeholders})",
                    tuple(ids),
                )
                result = {
                    str(r["id"]): (str(r["writer"]), str(r["source_kind"]))
                    for r in member_rows
                }
                if norm_scope != GLOBAL_SCOPE_KEY:
                    ov_rows = _fetchall_closed(
                        conn,
                        f"SELECT member_id, writer, source_kind FROM member_scope_overrides "
                        f"WHERE scope_key = ? AND member_id IN ({placeholders})",
                        (norm_scope, *ids),
                    )
                    for r in ov_rows:
                        result[str(r["member_id"])] = (str(r["writer"]), str(r["source_kind"]))
                return result

            member_rows = _fetchall_closed(
                conn,
                "SELECT id, writer, source_kind FROM members WHERE status = 'active'",
            )
            result = {
                str(r["id"]): (str(r["writer"]), str(r["source_kind"]))
                for r in member_rows
            }
            if norm_scope != GLOBAL_SCOPE_KEY:
                ov_rows = _fetchall_closed(
                    conn,
                    "SELECT member_id, writer, source_kind FROM member_scope_overrides "
                    "WHERE scope_key = ?",
                    (norm_scope,),
                )
                for r in ov_rows:
                    result[str(r["member_id"])] = (str(r["writer"]), str(r["source_kind"]))
            return result

    def get_member_global_active_qqs(self, member_id: str) -> tuple[str, ...]:
        """Return active global QQ bindings for ``member_id``."""
        with self.read_conn() as conn:
            rows = _fetchall_closed(
                conn,
                """
                SELECT qq_id FROM member_qq_bindings
                WHERE member_id = ? AND scope_key = 'global' AND status = 'active'
                ORDER BY is_primary DESC, id ASC
                """,
                (member_id,),
            )
            return tuple(str(r["qq_id"]) for r in rows)

    def get_meta(self, key: str) -> str | None:
        with self.read_conn() as conn:
            row = _fetchone_closed(
                conn, "SELECT value FROM profile_meta WHERE key = ?", (key,)
            )
            return None if row is None else str(row["value"])

    def set_meta(self, key: str, value: str) -> None:
        now = time.time()
        with self.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO profile_meta(key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (key, value, now),
            )

    # ── Bot Self ID & Group Role Cache (design-spec §4.2) ───────────────────

    def get_bot_self_id(self) -> str:
        """Return cached Bot QQ ID from ``profile_meta`` (empty string if unset)."""
        val = self.get_meta("bot_self_id")
        return str(val or "").strip()

    def _put_cached_group_roles(self, gid: str, role_map: dict[str, str]) -> None:
        with self._role_cache_lock:
            self._group_role_cache[gid] = dict(role_map)
            self._group_role_cache.move_to_end(gid)
            while len(self._group_role_cache) > _MAX_CACHED_ROLE_GROUPS:
                self._group_role_cache.popitem(last=False)

    def _get_or_load_cached_group_roles(self, gid: str) -> dict[str, str]:
        with self._role_cache_lock:
            cached = self._group_role_cache.get(gid)
            if cached is not None:
                self._group_role_cache.move_to_end(gid)
                return dict(cached)
        owners, admins = self.get_group_roles(gid)
        role_map: dict[str, str] = {}
        for uid in admins:
            role_map[uid] = "admin"
        for uid in owners:
            role_map[uid] = "owner"
        self._put_cached_group_roles(gid, role_map)
        return role_map

    def set_bot_self_id(self, bot_id: int | str) -> None:
        """Persist Bot QQ ID in ``profile_meta``."""
        clean = str(bot_id or "").strip()
        if not clean:
            return
        self.set_meta("bot_self_id", clean)
        with self._role_cache_lock:
            self._cached_bot_self_id = clean

    def observe_group_member_role(
        self,
        group_id: int | str,
        self_id: int | str,
        user_id: int | str,
        role: str,
    ) -> bool:
        """Passively cache ``bot_self_id`` and ``owner``/``admin`` role transitions.

        Lazily seeds per-group known roles from SQLite on first observation (handling
        process restarts cleanly) and stays synchronized with ``replace_group_roles()``.
        Ordinary unchanged member messages perform zero SQLite writes.
        Returns True if any SQLite write occurred.
        """
        gid = normalize_scope_key(group_id)
        if gid == GLOBAL_SCOPE_KEY:
            return False
        wrote = False
        bot_id = str(self_id or "").strip()
        if bot_id:
            with self._role_cache_lock:
                cached_bot = self._cached_bot_self_id
            if cached_bot is None:
                cached_bot = self.get_bot_self_id()
                with self._role_cache_lock:
                    self._cached_bot_self_id = cached_bot
            if bot_id != cached_bot:
                self.set_bot_self_id(bot_id)
                wrote = True

        uid = str(user_id or "").strip()
        norm_role = str(role or "").strip().lower()
        if not uid or uid == bot_id or not norm_role:
            return wrote

        known = self._get_or_load_cached_group_roles(gid)
        prev_role = known.get(uid)
        if norm_role in ("owner", "admin"):
            if prev_role != norm_role:
                self.upsert_group_member_role(gid, uid, norm_role, source="event")
                wrote = True
        elif norm_role == "member":
            if prev_role in ("owner", "admin"):
                self.upsert_group_member_role(gid, uid, "member", source="event")
                wrote = True
        return wrote

    def get_group_roles(self, group_id: int | str) -> tuple[set[str], set[str]]:
        """Return ``(owners_set, admins_set)`` cached for ``group_id``."""
        gid = normalize_scope_key(group_id)
        if gid == GLOBAL_SCOPE_KEY:
            return set(), set()
        with self.read_conn() as conn:
            rows = _fetchall_closed(
                conn,
                "SELECT user_id, role FROM group_role_cache WHERE group_id = ?",
                (gid,),
            )
        owners: set[str] = set()
        admins: set[str] = set()
        for row in rows:
            uid = str(row["user_id"] or "").strip()
            role = str(row["role"] or "").strip()
            if not uid:
                continue
            if role == "owner":
                owners.add(uid)
            elif role == "admin":
                admins.add(uid)
        return owners, admins

    def upsert_group_member_role(
        self,
        group_id: int | str,
        user_id: int | str,
        role: str,
        *,
        source: str = "event",
        now: float | None = None,
    ) -> None:
        """Cache a single member's ``owner``/``admin`` role, or remove if demoted."""
        gid = normalize_scope_key(group_id)
        uid = str(user_id or "").strip()
        if gid == GLOBAL_SCOPE_KEY or not uid:
            return
        norm_role = str(role or "").strip().lower()
        ts = time.time() if now is None else float(now)
        with self.write_tx() as conn:
            if norm_role in ("owner", "admin"):
                conn.execute(
                    """
                    INSERT INTO group_role_cache(group_id, user_id, role, source, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(group_id, user_id) DO UPDATE SET
                        role = excluded.role,
                        source = excluded.source,
                        updated_at = excluded.updated_at
                    """,
                    (gid, uid, norm_role, str(source or "event"), ts),
                )
            else:
                conn.execute(
                    "DELETE FROM group_role_cache WHERE group_id = ? AND user_id = ?",
                    (gid, uid),
                )
        with self._role_cache_lock:
            cached = self._group_role_cache.get(gid)
            if cached is not None:
                if norm_role in ("owner", "admin"):
                    cached[uid] = norm_role
                else:
                    cached.pop(uid, None)
                self._group_role_cache.move_to_end(gid)

    def replace_group_roles(
        self,
        group_id: int | str,
        owners: Iterable[str],
        admins: Iterable[str],
        *,
        source: str = "api_refresh",
        now: float | None = None,
    ) -> None:
        """Atomically replace a group's cached owners/admins and update ``synced_at``."""
        gid = normalize_scope_key(group_id)
        if gid == GLOBAL_SCOPE_KEY:
            return
        ts = time.time() if now is None else float(now)
        owner_set = {str(u).strip() for u in owners if str(u).strip()}
        admin_set = {str(u).strip() for u in admins if str(u).strip()} - owner_set
        src = str(source or "api_refresh")
        with self.write_tx() as conn:
            conn.execute("DELETE FROM group_role_cache WHERE group_id = ?", (gid,))
            for uid in sorted(owner_set):
                conn.execute(
                    """
                    INSERT INTO group_role_cache(group_id, user_id, role, source, updated_at)
                    VALUES (?, ?, 'owner', ?, ?)
                    """,
                    (gid, uid, src, ts),
                )
            for uid in sorted(admin_set):
                conn.execute(
                    """
                    INSERT INTO group_role_cache(group_id, user_id, role, source, updated_at)
                    VALUES (?, ?, 'admin', ?, ?)
                    """,
                    (gid, uid, src, ts),
                )
            conn.execute(
                """
                INSERT INTO group_role_sync_meta(group_id, synced_at)
                VALUES (?, ?)
                ON CONFLICT(group_id) DO UPDATE SET synced_at = excluded.synced_at
                """,
                (gid, ts),
            )
        new_map: dict[str, str] = {uid: "admin" for uid in admin_set}
        for uid in owner_set:
            new_map[uid] = "owner"
        self._put_cached_group_roles(gid, new_map)

    def get_group_role_sync_time(self, group_id: int | str) -> float | None:
        """Return last full API refresh timestamp for ``group_id``, or ``None``."""
        gid = normalize_scope_key(group_id)
        if gid == GLOBAL_SCOPE_KEY:
            return None
        with self.read_conn() as conn:
            row = _fetchone_closed(
                conn,
                "SELECT synced_at FROM group_role_sync_meta WHERE group_id = ?",
                (gid,),
            )
            return None if row is None else float(row["synced_at"])

    # ── Group Flags ──────────────────────────────────────────────────────────

    def get_group_flags(self, scope_key: str) -> MemberProfileGroupFlags:
        norm = str(scope_key or "").strip()
        with self.read_conn() as conn:
            row = _fetchone_closed(
                conn,
                "SELECT * FROM member_profile_group_flags WHERE scope_key = ?",
                (norm,),
            )
            if row is None:
                return MemberProfileGroupFlags(scope_key=norm)
            return MemberProfileGroupFlags(
                scope_key=str(row["scope_key"]),
                enabled=None if row["enabled"] is None else bool(row["enabled"]),
                archivist_write_enabled=(
                    None
                    if row["archivist_write_enabled"] is None
                    else bool(row["archivist_write_enabled"])
                ),
                updated_at=float(row["updated_at"]),
            )

    def set_group_flags(
        self,
        scope_key: str,
        *,
        enabled: bool | None = None,
        archivist_write_enabled: bool | None = None,
        update_enabled: bool = True,
        update_archivist_write: bool = True,
    ) -> MemberProfileGroupFlags:
        norm = str(scope_key or "").strip()
        now = time.time()
        with self.write_tx() as conn:
            existing = _fetchone_closed(
                conn,
                "SELECT enabled, archivist_write_enabled FROM member_profile_group_flags "
                "WHERE scope_key = ?",
                (norm,),
            )
            cur_enabled = (
                None
                if existing is None or existing["enabled"] is None
                else bool(existing["enabled"])
            )
            cur_write = (
                None
                if existing is None or existing["archivist_write_enabled"] is None
                else bool(existing["archivist_write_enabled"])
            )
            new_enabled = enabled if update_enabled else cur_enabled
            new_write = archivist_write_enabled if update_archivist_write else cur_write
            conn.execute(
                """
                INSERT INTO member_profile_group_flags(
                    scope_key, enabled, archivist_write_enabled, updated_at
                )
                VALUES (?, ?, ?, ?)
                ON CONFLICT(scope_key) DO UPDATE SET
                    enabled = excluded.enabled,
                    archivist_write_enabled = excluded.archivist_write_enabled,
                    updated_at = excluded.updated_at
                """,
                (
                    norm,
                    None if new_enabled is None else int(bool(new_enabled)),
                    None if new_write is None else int(bool(new_write)),
                    now,
                ),
            )
            return MemberProfileGroupFlags(
                scope_key=norm,
                enabled=new_enabled,
                archivist_write_enabled=new_write,
                updated_at=now,
            )

    def list_all_group_flags(self) -> dict[str, MemberProfileGroupFlags]:
        with self.read_conn() as conn:
            rows = _fetchall_closed(
                conn,
                "SELECT * FROM member_profile_group_flags ORDER BY scope_key ASC",
            )
            return {
                str(row["scope_key"]): MemberProfileGroupFlags(
                    scope_key=str(row["scope_key"]),
                    enabled=None if row["enabled"] is None else bool(row["enabled"]),
                    archivist_write_enabled=(
                        None
                        if row["archivist_write_enabled"] is None
                        else bool(row["archivist_write_enabled"])
                    ),
                    updated_at=float(row["updated_at"]),
                )
                for row in rows
            }

    def clear_group_flags(self, scope_key: str) -> bool:
        norm = str(scope_key or "").strip()
        with self.write_tx() as conn:
            cur = conn.execute(
                "DELETE FROM member_profile_group_flags WHERE scope_key = ?",
                (norm,),
            )
            return cur.rowcount > 0

    @staticmethod
    def clear_scope_tx(
        conn: sqlite3.Connection,
        scope_key: str,
        *,
        writer: str = "web",
        source_kind: str = "manual",
        owner_user_id: str = "",
        now: float | None = None,
    ) -> int:
        """Atomically clear all members (and group overrides) in ``scope_key``."""
        norm_scope = normalize_scope_key(scope_key)
        ts = time.time() if now is None else float(now)
        affected_ids: set[str] = set()

        owned_rows = _fetchall_closed(
            conn,
            "SELECT id FROM members WHERE owner_scope = ? AND status = 'active'",
            (norm_scope,),
        )
        for row in owned_rows:
            mid = str(row["id"])
            affected_ids.add(mid)
            ProfileStore.update_member_tx(
                conn,
                mid,
                status="deleted",
                writer=writer,
                source_kind=source_kind,
                owner_user_id=owner_user_id,
                now=ts,
            )
            conn.execute(
                "UPDATE member_qq_bindings SET status = 'deleted', is_primary = 0, "
                "updated_at = ? WHERE member_id = ? AND status = 'active'",
                (ts, mid),
            )

        if norm_scope != GLOBAL_SCOPE_KEY:
            for table in (
                "member_scope_overrides",
                "member_qq_bindings",
                "member_aliases",
                "member_facts",
            ):
                rows = _fetchall_closed(
                    conn,
                    f"SELECT DISTINCT member_id FROM {table} WHERE scope_key = ?",
                    (norm_scope,),
                )
                for row in rows:
                    affected_ids.add(str(row["member_id"]))
                conn.execute(f"DELETE FROM {table} WHERE scope_key = ?", (norm_scope,))

        ProfileStore.bump_scope_revision(conn, norm_scope, ts)
        return len(affected_ids)

    # ── Legacy Import Ledger ─────────────────────────────────────────────────

    def has_ledger_entry(self, scope_key: str, source_kind: str, file_sha256: str) -> bool:
        with self.read_conn() as conn:
            row = _fetchone_closed(
                conn,
                """
                SELECT 1 FROM legacy_import_ledger
                WHERE scope_key = ? AND source_kind = ? AND file_sha256 = ?
                LIMIT 1
                """,
                (scope_key, source_kind, file_sha256),
            )
            return row is not None

    @staticmethod
    def record_ledger_entry_tx(
        conn: sqlite3.Connection,
        scope_key: str,
        source_kind: str,
        file_sha256: str,
        entry_count: int,
        now: float | None = None,
    ) -> None:
        ts = time.time() if now is None else float(now)
        conn.execute(
            """
            INSERT OR REPLACE INTO legacy_import_ledger(
                scope_key, source_kind, file_sha256, entry_count, imported_at
            )
            VALUES (?, ?, ?, ?, ?)
            """,
            (scope_key, source_kind, file_sha256, int(entry_count), ts),
        )

    def list_ledger_entries(self) -> list[dict[str, object]]:
        with self.read_conn() as conn:
            rows = _fetchall_closed(
                conn,
                "SELECT * FROM legacy_import_ledger ORDER BY imported_at ASC",
            )
            return [
                {
                    "scope_key": str(r["scope_key"]),
                    "source_kind": str(r["source_kind"]),
                    "file_sha256": str(r["file_sha256"]),
                    "entry_count": int(r["entry_count"]),
                    "imported_at": float(r["imported_at"]),
                }
                for r in rows
            ]

    # ── Transactional Primitive Mutations ────────────────────────────────────

    @staticmethod
    def insert_member_tx(
        conn: sqlite3.Connection,
        *,
        member_id: str | None = None,
        owner_scope: str,
        canonical_name: str,
        account_kind: str = "person",
        bio: str = "",
        name_sticky_level: int = 0,
        bio_sticky_level: int = 0,
        locked_level: int = 0,
        bio_source_message_id: str = "",
        bio_prev_value: str | None = None,
        writer: str = "admin",
        source_kind: str = "manual",
        owner_user_id: str = "",
        evidence_refs: Sequence[str] = (),
        last_verified_at: float | None = None,
        now: float | None = None,
    ) -> MemberRecord:
        ts = time.time() if now is None else float(now)
        mid = member_id or generate_member_id()
        eff_bio_sticky = int(bio_sticky_level) if bio else 0
        conn.execute(
            """
            INSERT INTO members(
                id, owner_scope, account_kind, canonical_name, bio, status,
                version, name_sticky_level, bio_sticky_level, locked_level,
                bio_source_message_id, bio_prev_value,
                writer, source_kind, owner_user_id, evidence_refs_json,
                last_verified_at, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, 'active', 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                mid,
                owner_scope,
                account_kind,
                canonical_name,
                bio,
                int(name_sticky_level),
                eff_bio_sticky,
                int(locked_level),
                bio_source_message_id,
                bio_prev_value,
                writer,
                source_kind,
                owner_user_id,
                _encode_refs(evidence_refs),
                last_verified_at,
                ts,
                ts,
            ),
        )
        row = _fetchone_closed(conn, "SELECT * FROM members WHERE id = ?", (mid,))
        assert row is not None
        return _row_to_member(row)

    @staticmethod
    def update_member_tx(
        conn: sqlite3.Connection,
        member_id: str,
        *,
        expected_version: int | None = None,
        canonical_name: str | None = None,
        bio: str | None = None,
        account_kind: str | None = None,
        name_sticky_level: int | None = None,
        bio_sticky_level: int | None = None,
        locked_level: int | None = None,
        bio_source_message_id: str | None = None,
        bio_prev_value: str | None = None,
        update_bio_prev: bool = False,
        status: str | None = None,
        writer: str | None = None,
        source_kind: str | None = None,
        owner_user_id: str | None = None,
        evidence_refs: Sequence[str] | None = None,
        last_verified_at: float | None = None,
        now: float | None = None,
    ) -> MemberRecord:
        ts = time.time() if now is None else float(now)
        row = _fetchone_closed(conn, "SELECT * FROM members WHERE id = ?", (member_id,))
        if row is None:
            raise ProfileNotFoundError(f"成员档案不存在：{member_id}")
        current = _row_to_member(row)
        if expected_version is not None and current.version != expected_version:
            raise ProfileConflictError(
                f"成员档案版本冲突（期望 v{expected_version}，实际 v{current.version}）",
                code="version_conflict",
                expected_version=expected_version,
                actual_version=current.version,
            )

        new_name = current.canonical_name if canonical_name is None else canonical_name
        new_bio = current.bio if bio is None else bio
        new_kind = current.account_kind if account_kind is None else account_kind
        new_name_sticky = (
            current.name_sticky_level if name_sticky_level is None else int(name_sticky_level)
        )
        new_bio_sticky = (
            current.bio_sticky_level if bio_sticky_level is None else int(bio_sticky_level)
        )
        new_locked = current.locked_level if locked_level is None else int(locked_level)
        new_bio_msg = (
            current.bio_source_message_id
            if bio_source_message_id is None
            else bio_source_message_id
        )
        new_bio_prev = bio_prev_value if update_bio_prev else current.bio_prev_value
        new_status = current.status if status is None else status
        new_writer = current.writer if writer is None else writer
        new_source = current.source_kind if source_kind is None else source_kind
        new_owner = current.owner_user_id if owner_user_id is None else owner_user_id
        new_refs_json = (
            _encode_refs(evidence_refs)
            if evidence_refs is not None
            else _encode_refs(current.evidence_refs)
        )
        new_verified = (
            current.last_verified_at if last_verified_at is None else last_verified_at
        )

        cur = conn.execute(
            """
            UPDATE members SET
                canonical_name = ?,
                bio = ?,
                account_kind = ?,
                name_sticky_level = ?,
                bio_sticky_level = ?,
                locked_level = ?,
                bio_source_message_id = ?,
                bio_prev_value = ?,
                status = ?,
                version = version + 1,
                writer = ?,
                source_kind = ?,
                owner_user_id = ?,
                evidence_refs_json = ?,
                last_verified_at = ?,
                updated_at = ?
            WHERE id = ? AND version = ?
            """,
            (
                new_name,
                new_bio,
                new_kind,
                new_name_sticky,
                new_bio_sticky,
                new_locked,
                new_bio_msg,
                new_bio_prev,
                new_status,
                new_writer,
                new_source,
                new_owner,
                new_refs_json,
                new_verified,
                ts,
                member_id,
                current.version,
            ),
        )
        if cur.rowcount == 0:
            raise ProfileConflictError(
                "成员档案已被并发修改，请重新读取",
                code="version_conflict",
                expected_version=current.version,
            )
        updated = _fetchone_closed(conn, "SELECT * FROM members WHERE id = ?", (member_id,))
        assert updated is not None
        return _row_to_member(updated)

    @staticmethod
    def upsert_override_tx(
        conn: sqlite3.Connection,
        member_id: str,
        scope_key: str,
        *,
        expected_version: int | None = None,
        set_canonical_name: bool = False,
        canonical_name: str | None = None,
        set_bio: bool = False,
        bio: str | None = None,
        set_locked_level: bool = False,
        locked_level: int | None = None,
        set_is_deleted: bool = False,
        is_deleted: bool = False,
        name_sticky_level: int | None = None,
        bio_sticky_level: int | None = None,
        bio_source_message_id: str | None = None,
        bio_prev_value: str | None = None,
        update_bio_prev: bool = False,
        writer: str = "admin",
        source_kind: str = "manual",
        owner_user_id: str = "",
        evidence_refs: Sequence[str] | None = None,
        last_verified_at: float | None = None,
        now: float | None = None,
    ) -> ScopeOverrideRecord:
        ts = time.time() if now is None else float(now)
        existing_row = _fetchone_closed(
            conn,
            "SELECT * FROM member_scope_overrides WHERE member_id = ? AND scope_key = ?",
            (member_id, scope_key),
        )
        if existing_row is None:
            conn.execute(
                """
                INSERT INTO member_scope_overrides(
                    member_id, scope_key, canonical_name, bio, locked_level, is_deleted,
                    version, name_sticky_level, bio_sticky_level,
                    bio_source_message_id, bio_prev_value,
                    writer, source_kind, owner_user_id, evidence_refs_json,
                    last_verified_at, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    member_id,
                    scope_key,
                    canonical_name if set_canonical_name else None,
                    bio if set_bio else None,
                    locked_level if set_locked_level else None,
                    int(bool(is_deleted)) if set_is_deleted else 0,
                    int(name_sticky_level or 0),
                    int(bio_sticky_level or 0),
                    str(bio_source_message_id or ""),
                    bio_prev_value if update_bio_prev else None,
                    writer,
                    source_kind,
                    owner_user_id,
                    _encode_refs(evidence_refs),
                    last_verified_at,
                    ts,
                    ts,
                ),
            )
        else:
            cur_rec = _row_to_override(existing_row)
            if expected_version is not None and cur_rec.version != expected_version:
                raise ProfileConflictError(
                    f"群级覆写版本冲突（期望 v{expected_version}，实际 v{cur_rec.version}）",
                    code="version_conflict",
                    expected_version=expected_version,
                    actual_version=cur_rec.version,
                )
            new_name = canonical_name if set_canonical_name else cur_rec.canonical_name
            new_bio = bio if set_bio else cur_rec.bio
            new_locked = locked_level if set_locked_level else cur_rec.locked_level
            new_deleted = bool(is_deleted) if set_is_deleted else cur_rec.is_deleted
            new_name_sticky = (
                cur_rec.name_sticky_level
                if name_sticky_level is None
                else int(name_sticky_level)
            )
            new_bio_sticky = (
                cur_rec.bio_sticky_level
                if bio_sticky_level is None
                else int(bio_sticky_level)
            )
            new_bio_msg = (
                cur_rec.bio_source_message_id
                if bio_source_message_id is None
                else bio_source_message_id
            )
            new_bio_prev = bio_prev_value if update_bio_prev else cur_rec.bio_prev_value
            new_refs_json = (
                _encode_refs(evidence_refs)
                if evidence_refs is not None
                else _encode_refs(cur_rec.evidence_refs)
            )
            new_verified = (
                cur_rec.last_verified_at if last_verified_at is None else last_verified_at
            )
            cur = conn.execute(
                """
                UPDATE member_scope_overrides SET
                    canonical_name = ?,
                    bio = ?,
                    locked_level = ?,
                    is_deleted = ?,
                    version = version + 1,
                    name_sticky_level = ?,
                    bio_sticky_level = ?,
                    bio_source_message_id = ?,
                    bio_prev_value = ?,
                    writer = ?,
                    source_kind = ?,
                    owner_user_id = ?,
                    evidence_refs_json = ?,
                    last_verified_at = ?,
                    updated_at = ?
                WHERE member_id = ? AND scope_key = ? AND version = ?
                """,
                (
                    new_name,
                    new_bio,
                    new_locked,
                    int(new_deleted),
                    new_name_sticky,
                    new_bio_sticky,
                    new_bio_msg,
                    new_bio_prev,
                    writer,
                    source_kind,
                    owner_user_id or cur_rec.owner_user_id,
                    new_refs_json,
                    new_verified,
                    ts,
                    member_id,
                    scope_key,
                    cur_rec.version,
                ),
            )
            if cur.rowcount == 0:
                raise ProfileConflictError(
                    "群级覆写已被并发修改，请重新读取",
                    code="version_conflict",
                    expected_version=cur_rec.version,
                )
        row = _fetchone_closed(
            conn,
            "SELECT * FROM member_scope_overrides WHERE member_id = ? AND scope_key = ?",
            (member_id, scope_key),
        )
        assert row is not None
        return _row_to_override(row)

    @staticmethod
    def upsert_qq_binding_tx(
        conn: sqlite3.Connection,
        *,
        member_id: str,
        scope_key: str,
        qq_id: str,
        is_primary: bool = False,
        status: str = "active",
        sticky_level: int = 0,
        writer: str = "admin",
        source_kind: str = "manual",
        owner_user_id: str = "",
        evidence_refs: Sequence[str] = (),
        last_verified_at: float | None = None,
        now: float | None = None,
    ) -> QQBindingRecord:
        ts = time.time() if now is None else float(now)
        if status == "active":
            conflict = _fetchone_closed(
                conn,
                """
                SELECT member_id FROM member_qq_bindings
                WHERE scope_key = ? AND qq_id = ? AND status = 'active' AND member_id != ?
                LIMIT 1
                """,
                (scope_key, qq_id, member_id),
            )
            if conflict is not None:
                raise ProfileConflictError(
                    f"QQ {qq_id} 在作用域 {scope_key} 已绑定至成员 {conflict['member_id']}",
                    code="qq_conflict",
                )
            if is_primary:
                conn.execute(
                    """
                    UPDATE member_qq_bindings
                    SET is_primary = 0, updated_at = ?
                    WHERE member_id = ? AND scope_key = ? AND status = 'active' AND qq_id != ?
                    """,
                    (ts, member_id, scope_key, qq_id),
                )

        existing = _fetchone_closed(
            conn,
            """
            SELECT * FROM member_qq_bindings
            WHERE member_id = ? AND scope_key = ? AND qq_id = ?
            """,
            (member_id, scope_key, qq_id),
        )
        if existing is None:
            conn.execute(
                """
                INSERT INTO member_qq_bindings(
                    member_id, scope_key, qq_id, is_primary, status, sticky_level,
                    writer, source_kind, owner_user_id, evidence_refs_json,
                    last_verified_at, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    member_id,
                    scope_key,
                    qq_id,
                    int(bool(is_primary)) if status == "active" else 0,
                    status,
                    int(sticky_level),
                    writer,
                    source_kind,
                    owner_user_id,
                    _encode_refs(evidence_refs),
                    last_verified_at,
                    ts,
                    ts,
                ),
            )
        else:
            new_sticky = max(int(existing["sticky_level"]), int(sticky_level))
            eff_primary = (
                int(bool(is_primary))
                if status == "active"
                else 0
            )
            conn.execute(
                """
                UPDATE member_qq_bindings SET
                    is_primary = ?,
                    status = ?,
                    sticky_level = ?,
                    writer = ?,
                    source_kind = ?,
                    owner_user_id = ?,
                    evidence_refs_json = ?,
                    last_verified_at = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    eff_primary,
                    status,
                    new_sticky,
                    writer,
                    source_kind,
                    owner_user_id or str(existing["owner_user_id"]),
                    _encode_refs(evidence_refs),
                    last_verified_at,
                    ts,
                    int(existing["id"]),
                ),
            )
        row = _fetchone_closed(
            conn,
            """
            SELECT * FROM member_qq_bindings
            WHERE member_id = ? AND scope_key = ? AND qq_id = ?
            """,
            (member_id, scope_key, qq_id),
        )
        assert row is not None
        return _row_to_qq(row)

    @staticmethod
    def upsert_alias_tx(
        conn: sqlite3.Connection,
        *,
        member_id: str,
        scope_key: str,
        alias: str,
        status: str = "active",
        sticky_level: int = 0,
        writer: str = "admin",
        source_kind: str = "manual",
        owner_user_id: str = "",
        evidence_refs: Sequence[str] = (),
        last_verified_at: float | None = None,
        now: float | None = None,
    ) -> AliasRecord:
        ts = time.time() if now is None else float(now)
        alias_norm = alias.casefold()
        existing = _fetchone_closed(
            conn,
            """
            SELECT * FROM member_aliases
            WHERE member_id = ? AND scope_key = ? AND alias_norm = ?
            """,
            (member_id, scope_key, alias_norm),
        )
        if existing is None:
            conn.execute(
                """
                INSERT INTO member_aliases(
                    member_id, scope_key, alias, alias_norm, status, sticky_level,
                    writer, source_kind, owner_user_id, evidence_refs_json,
                    last_verified_at, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    member_id,
                    scope_key,
                    alias,
                    alias_norm,
                    status,
                    int(sticky_level),
                    writer,
                    source_kind,
                    owner_user_id,
                    _encode_refs(evidence_refs),
                    last_verified_at,
                    ts,
                    ts,
                ),
            )
        else:
            new_sticky = max(int(existing["sticky_level"]), int(sticky_level))
            conn.execute(
                """
                UPDATE member_aliases SET
                    alias = ?,
                    status = ?,
                    sticky_level = ?,
                    writer = ?,
                    source_kind = ?,
                    owner_user_id = ?,
                    evidence_refs_json = ?,
                    last_verified_at = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    alias,
                    status,
                    new_sticky,
                    writer,
                    source_kind,
                    owner_user_id or str(existing["owner_user_id"]),
                    _encode_refs(evidence_refs),
                    last_verified_at,
                    ts,
                    int(existing["id"]),
                ),
            )
        row = _fetchone_closed(
            conn,
            """
            SELECT * FROM member_aliases
            WHERE member_id = ? AND scope_key = ? AND alias_norm = ?
            """,
            (member_id, scope_key, alias_norm),
        )
        assert row is not None
        return _row_to_alias(row)

    @staticmethod
    def upsert_fact_tx(
        conn: sqlite3.Connection,
        *,
        member_id: str,
        scope_key: str,
        content: str,
        fact_id: int | None = None,
        expected_version: int | None = None,
        category: str = "general",
        fact_key: str = "",
        confidence: float = 1.0,
        status: str = "active",
        base_fact_id: int | None = None,
        sticky_level: int = 0,
        source_message_id: str = "",
        writer: str = "admin",
        source_kind: str = "manual",
        owner_user_id: str = "",
        evidence_refs: Sequence[str] = (),
        last_verified_at: float | None = None,
        now: float | None = None,
    ) -> MemberFactRecord:
        ts = time.time() if now is None else float(now)
        existing_row: sqlite3.Row | None = None
        if fact_id is not None:
            existing_row = _fetchone_closed(
                conn,
                "SELECT * FROM member_facts WHERE id = ? AND member_id = ?",
                (int(fact_id), member_id),
            )
            if existing_row is None:
                raise ProfileNotFoundError(f"事实条目不存在：#{fact_id}")
        elif fact_key:
            existing_row = _fetchone_closed(
                conn,
                """
                SELECT * FROM member_facts
                WHERE member_id = ? AND scope_key = ? AND fact_key = ? AND status = 'active'
                LIMIT 1
                """,
                (member_id, scope_key, fact_key),
            )

        if existing_row is None:
            cur = conn.execute(
                """
                INSERT INTO member_facts(
                    member_id, scope_key, category, fact_key, content, confidence,
                    status, base_fact_id, version, sticky_level, source_message_id,
                    writer, source_kind, owner_user_id, evidence_refs_json,
                    last_verified_at, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    member_id,
                    scope_key,
                    category,
                    fact_key,
                    content,
                    float(confidence),
                    status,
                    base_fact_id,
                    int(sticky_level),
                    source_message_id,
                    writer,
                    source_kind,
                    owner_user_id,
                    _encode_refs(evidence_refs),
                    last_verified_at,
                    ts,
                    ts,
                ),
            )
            new_id = int(cur.lastrowid)
        else:
            cur_fact = _row_to_fact(existing_row)
            if expected_version is not None and cur_fact.version != expected_version:
                raise ProfileConflictError(
                    f"事实条目版本冲突（期望 v{expected_version}，实际 v{cur_fact.version}）",
                    code="version_conflict",
                    expected_version=expected_version,
                    actual_version=cur_fact.version,
                )
            new_sticky = max(cur_fact.sticky_level, int(sticky_level))
            cur = conn.execute(
                """
                UPDATE member_facts SET
                    category = ?,
                    fact_key = ?,
                    content = ?,
                    confidence = ?,
                    status = ?,
                    base_fact_id = ?,
                    version = version + 1,
                    sticky_level = ?,
                    source_message_id = ?,
                    writer = ?,
                    source_kind = ?,
                    owner_user_id = ?,
                    evidence_refs_json = ?,
                    last_verified_at = ?,
                    updated_at = ?
                WHERE id = ? AND version = ?
                """,
                (
                    category,
                    fact_key if fact_key != "" else cur_fact.fact_key,
                    content,
                    float(confidence),
                    status,
                    cur_fact.base_fact_id if base_fact_id is None else base_fact_id,
                    new_sticky,
                    source_message_id or cur_fact.source_message_id,
                    writer,
                    source_kind,
                    owner_user_id or cur_fact.owner_user_id,
                    _encode_refs(evidence_refs) if evidence_refs else _encode_refs(
                        cur_fact.evidence_refs
                    ),
                    last_verified_at if last_verified_at is not None else cur_fact.last_verified_at,
                    ts,
                    cur_fact.id,
                    cur_fact.version,
                ),
            )
            if cur.rowcount == 0:
                raise ProfileConflictError(
                    "事实条目已被并发修改，请重新读取",
                    code="version_conflict",
                    expected_version=cur_fact.version,
                )
            new_id = cur_fact.id

        row = _fetchone_closed(conn, "SELECT * FROM member_facts WHERE id = ?", (new_id,))
        assert row is not None
        return _row_to_fact(row)

    @staticmethod
    def revert_fact_mutation_tx(
        conn: sqlite3.Connection,
        *,
        fact_id: int,
        scope_key: str,
        action: str,
        expected_version: int,
        before_snapshot: dict[str, Any] | None = None,
        restored_evidence_refs: Sequence[str] | None = None,
        restored_source_message_id: str | None = None,
        now: float | None = None,
    ) -> MemberFactRecord:
        """Atomically revert a single ``member_facts`` mutation (design-spec §7).

        Verifies integer ``expected_version``, soft-deletes ``create`` or restores
        ``update``/``retire`` from ``before_snapshot``, and increments ``scope_revisions``.
        """
        ts = time.time() if now is None else float(now)
        norm_scope = normalize_scope_key(scope_key)
        row = _fetchone_closed(
            conn,
            "SELECT * FROM member_facts WHERE id = ? AND scope_key = ?",
            (int(fact_id), norm_scope),
        )
        if row is None:
            raise ProfileNotFoundError(f"事实条目不存在：#{fact_id}")
        current = _row_to_fact(row)
        if current.version != int(expected_version):
            raise ProfileConflictError(
                f"事实条目版本冲突（期望 v{expected_version}，实际 v{current.version}）",
                code="version_conflict",
                expected_version=int(expected_version),
                actual_version=current.version,
            )

        if action == "create":
            if current.status != "active" or current.writer != "auto_dream":
                raise ProfileConflictError(
                    "事实条目已被外部修改，无法回滚新建动作",
                    code="state_conflict",
                    expected_version=int(expected_version),
                    actual_version=current.version,
                )
            cur = conn.execute(
                """
                UPDATE member_facts
                SET status = 'deleted',
                    version = version + 1,
                    updated_at = ?
                WHERE id = ? AND scope_key = ? AND version = ?
                """,
                (ts, current.id, norm_scope, current.version),
            )
        elif action in ("update", "retire"):
            if before_snapshot is None:
                raise ValueError("before_snapshot is required to revert update/retire")
            if restored_evidence_refs is not None:
                refs = [str(r).strip() for r in restored_evidence_refs if str(r).strip()]
                if restored_source_message_id is not None:
                    src_mid = str(restored_source_message_id).strip()
                else:
                    src_mid = refs[0] if refs else ""
            else:
                if before_snapshot.get("evidence_refs") is not None:
                    refs = [
                        str(r).strip()
                        for r in before_snapshot["evidence_refs"]
                        if str(r).strip()
                    ]
                else:
                    refs = list(_decode_refs(before_snapshot.get("evidence_refs_json")))
                if restored_source_message_id is not None:
                    src_mid = str(restored_source_message_id).strip()
                else:
                    src_mid = str(before_snapshot.get("source_message_id") or "").strip()
            if refs and not src_mid:
                src_mid = refs[0]
            if src_mid and src_mid not in refs:
                refs.insert(0, src_mid)

            cur = conn.execute(
                """
                UPDATE member_facts SET
                    category = ?,
                    fact_key = ?,
                    content = ?,
                    confidence = ?,
                    status = ?,
                    sticky_level = ?,
                    source_message_id = ?,
                    writer = ?,
                    source_kind = ?,
                    owner_user_id = ?,
                    evidence_refs_json = ?,
                    last_verified_at = ?,
                    version = version + 1,
                    updated_at = ?
                WHERE id = ? AND scope_key = ? AND version = ?
                """,
                (
                    str(before_snapshot.get("category", current.category)),
                    str(before_snapshot.get("fact_key", current.fact_key)),
                    str(before_snapshot["content"]),
                    float(before_snapshot.get("confidence", current.confidence)),
                    str(before_snapshot.get("status", "active")),
                    int(before_snapshot.get("sticky_level", current.sticky_level)),
                    src_mid,
                    str(before_snapshot.get("writer", current.writer)),
                    str(before_snapshot.get("source_kind", current.source_kind)),
                    str(before_snapshot.get("owner_user_id", current.owner_user_id)),
                    _encode_refs(refs),
                    before_snapshot.get("last_verified_at", current.last_verified_at),
                    ts,
                    current.id,
                    norm_scope,
                    current.version,
                ),
            )
        else:
            raise ValueError(f"Unsupported revert action: {action!r}")

        if cur.rowcount == 0:
            raise ProfileConflictError(
                "事实条目已被并发修改，回滚中止",
                code="version_conflict",
                expected_version=current.version,
            )
        ProfileStore.bump_scope_revision(conn, norm_scope, ts)
        updated = _fetchone_closed(conn, "SELECT * FROM member_facts WHERE id = ?", (current.id,))
        assert updated is not None
        return _row_to_fact(updated)

    @staticmethod
    def revert_member_create_tx(
        conn: sqlite3.Connection,
        *,
        member_id: str,
        scope_key: str,
        expected_version: int,
        now: float | None = None,
    ) -> MemberRecord:
        """Atomically revert an ``auto_dream`` member creation in ``scope_key``.

        Validates that the member is still active, owned by ``scope_key``, written by
        ``auto_dream`` at ``expected_version``, has no remaining active facts, and has no
        non-``auto_dream`` active aliases or extra QQ bindings. Soft-deletes the member,
        releases its QQ bindings and aliases, and bumps ``scope_revisions``.
        """
        ts = time.time() if now is None else float(now)
        norm_scope = normalize_scope_key(scope_key)
        row = _fetchone_closed(conn, "SELECT * FROM members WHERE id = ?", (str(member_id),))
        if row is None:
            raise ProfileConflictError(
                f"成员档案不存在：{member_id}",
                code="version_conflict",
                expected_version=int(expected_version),
            )
        current = _row_to_member(row)
        if (
            current.owner_scope != norm_scope
            or current.writer != "auto_dream"
            or current.status != "active"
            or current.version != int(expected_version)
        ):
            raise ProfileConflictError(
                f"成员档案已被外部修改或版本冲突（期望 v{expected_version}，"
                f"实际 v{current.version} / status={current.status} / writer={current.writer}）",
                code="version_conflict",
                expected_version=int(expected_version),
                actual_version=current.version,
            )

        active_fact = _fetchone_closed(
            conn,
            "SELECT 1 FROM member_facts WHERE member_id = ? AND status = 'active' LIMIT 1",
            (current.id,),
        )
        if active_fact is not None:
            raise ProfileConflictError(
                "成员档案存在活跃事实条目（可能已被人工补充或先前事实回滚冲突），跳过建档回滚",
                code="version_conflict",
                expected_version=int(expected_version),
                actual_version=current.version,
            )

        external_alias = _fetchone_closed(
            conn,
            """
            SELECT 1 FROM member_aliases
            WHERE member_id = ? AND status = 'active'
              AND (writer != 'auto_dream' OR scope_key != ?)
            LIMIT 1
            """,
            (current.id, norm_scope),
        )
        if external_alias is not None:
            raise ProfileConflictError(
                "成员档案存在非 auto_dream 写入的活跃别名，跳过建档回滚",
                code="version_conflict",
                expected_version=int(expected_version),
                actual_version=current.version,
            )

        active_qq_rows = _fetchall_closed(
            conn,
            "SELECT scope_key, writer FROM member_qq_bindings "
            "WHERE member_id = ? AND status = 'active'",
            (current.id,),
        )
        if len(active_qq_rows) > 1 or any(
            str(q["writer"]) != "auto_dream" or str(q["scope_key"]) != norm_scope
            for q in active_qq_rows
        ):
            raise ProfileConflictError(
                "成员档案存在外部修改或额外的活跃 QQ 绑定，跳过建档回滚",
                code="version_conflict",
                expected_version=int(expected_version),
                actual_version=current.version,
            )

        cur = conn.execute(
            """
            UPDATE members
            SET status = 'deleted',
                version = version + 1,
                updated_at = ?
            WHERE id = ? AND owner_scope = ? AND status = 'active' AND version = ?
            """,
            (ts, current.id, norm_scope, current.version),
        )
        if cur.rowcount == 0:
            raise ProfileConflictError(
                "成员档案已被并发修改，回滚中止",
                code="version_conflict",
                expected_version=int(expected_version),
            )
        conn.execute(
            """
            UPDATE member_qq_bindings
            SET status = 'deleted',
                is_primary = 0,
                updated_at = ?
            WHERE member_id = ? AND status = 'active'
            """,
            (ts, current.id),
        )
        conn.execute(
            """
            UPDATE member_aliases
            SET status = 'deleted',
                updated_at = ?
            WHERE member_id = ? AND status = 'active'
            """,
            (ts, current.id),
        )
        ProfileStore.bump_scope_revision(conn, norm_scope, ts)
        updated = _fetchone_closed(conn, "SELECT * FROM members WHERE id = ?", (current.id,))
        assert updated is not None
        return _row_to_member(updated)

    # ── Linearized Recall Invalidation (design-spec §5.4) ────────────────────

    def notify_recall(self, scope_key: str, message_id: int | str) -> RecallResult:
        """Linearized recall invalidation:

        1. Acquire ``BEGIN IMMEDIATE`` first (strictly ordered after any in-flight write).
        2. Fast-check the 3 ``*_recall`` partial indexes.
        3. On miss, ``ROLLBACK`` immediately (0 WAL frames written).
        4. On hit, mark single-source ``archivist``/``auto_dream`` facts ``stale``
           (multi-source removes the recalled ref and goes ``stale`` when empty),
           losslessly revert dialogue-written ``bio`` via ``bio_prev_value``,
           bump ``scope_revisions``, and ``COMMIT``.
        """
        norm_scope = str(scope_key or "").strip()
        mid = str(message_id or "").strip()
        if not norm_scope or not mid:
            return RecallResult(scope_key=norm_scope, message_id=mid)

        self._ensure_ready()
        conn = self._connect(autocommit=True)
        affected_facts = 0
        reverted_bios = 0
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                # 1. Partial-index fast lookup on member_facts
                direct_fact_rows = _fetchall_closed(
                    conn,
                    """
                    SELECT * FROM member_facts
                    WHERE scope_key = ? AND source_message_id = ? AND source_message_id != ''
                      AND status = 'active' AND writer IN ('archivist', 'auto_dream')
                    """,
                    (norm_scope, mid),
                )
                # Also catch multi-source facts carrying mid in evidence_refs_json
                # (bounded by idx_facts_recall predicate source_message_id != '')
                ref_needle = json.dumps(mid, ensure_ascii=False)
                multi_fact_rows = _fetchall_closed(
                    conn,
                    """
                    SELECT * FROM member_facts
                    WHERE scope_key = ? AND source_message_id != '' AND status = 'active'
                      AND writer IN ('archivist', 'auto_dream')
                      AND instr(evidence_refs_json, ?) > 0
                    """,
                    (norm_scope, ref_needle),
                )
                facts_by_id: dict[int, sqlite3.Row] = {
                    int(r["id"]): r for r in direct_fact_rows
                }
                for r in multi_fact_rows:
                    facts_by_id.setdefault(int(r["id"]), r)

                # 2. Partial-index fast lookup on members.bio_source_message_id
                member_bio_rows = _fetchall_closed(
                    conn,
                    """
                    SELECT * FROM members
                    WHERE owner_scope = ? AND bio_source_message_id = ?
                      AND bio_source_message_id != '' AND status = 'active'
                    """,
                    (norm_scope, mid),
                )

                # 3. Partial-index fast lookup on member_scope_overrides.bio_source_message_id
                override_bio_rows = _fetchall_closed(
                    conn,
                    """
                    SELECT * FROM member_scope_overrides
                    WHERE scope_key = ? AND bio_source_message_id = ?
                      AND bio_source_message_id != ''
                    """,
                    (norm_scope, mid),
                )

                if not facts_by_id and not member_bio_rows and not override_bio_rows:
                    conn.execute("ROLLBACK")
                    return RecallResult(scope_key=norm_scope, message_id=mid)

                now = time.time()

                for row in facts_by_id.values():
                    refs = list(_decode_refs(row["evidence_refs_json"]))
                    src_mid = str(row["source_message_id"])
                    if src_mid and src_mid not in refs:
                        refs.insert(0, src_mid)
                    remaining = [ref for ref in refs if ref != mid]
                    if remaining:
                        conn.execute(
                            """
                            UPDATE member_facts
                            SET source_message_id = ?,
                                evidence_refs_json = ?,
                                version = version + 1,
                                updated_at = ?
                            WHERE id = ?
                            """,
                            (remaining[0], _encode_refs(remaining), now, int(row["id"])),
                        )
                    else:
                        conn.execute(
                            """
                            UPDATE member_facts
                            SET status = 'stale',
                                source_message_id = '',
                                evidence_refs_json = '[]',
                                version = version + 1,
                                updated_at = ?
                            WHERE id = ?
                            """,
                            (now, int(row["id"])),
                        )
                    affected_facts += 1

                for row in member_bio_rows:
                    prev_val = "" if row["bio_prev_value"] is None else str(row["bio_prev_value"])
                    conn.execute(
                        """
                        UPDATE members
                        SET bio = ?,
                            bio_source_message_id = '',
                            bio_prev_value = NULL,
                            version = version + 1,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (prev_val, now, str(row["id"])),
                    )
                    reverted_bios += 1

                for row in override_bio_rows:
                    prev_override = (
                        None if row["bio_prev_value"] is None else str(row["bio_prev_value"])
                    )
                    conn.execute(
                        """
                        UPDATE member_scope_overrides
                        SET bio = ?,
                            bio_source_message_id = '',
                            bio_prev_value = NULL,
                            version = version + 1,
                            updated_at = ?
                        WHERE member_id = ? AND scope_key = ?
                        """,
                        (prev_override, now, str(row["member_id"]), str(row["scope_key"])),
                    )
                    reverted_bios += 1

                if affected_facts > 0 or reverted_bios > 0:
                    self.bump_scope_revision(conn, norm_scope, now)
                    conn.execute("COMMIT")
                else:
                    conn.execute("ROLLBACK")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()

        return RecallResult(
            scope_key=norm_scope,
            message_id=mid,
            affected_facts=affected_facts,
            reverted_bios=reverted_bios,
        )


__all__ = [
    "ProfileStore",
    "SCHEMA_VERSION",
    "generate_member_id",
    "normalize_scope_key",
    "query_effective_members",
]
