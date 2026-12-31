"""Four-step idempotent migration from legacy ``llm_about/`` YAML files into ``member_profiles.db``.

Order: ``global/identities`` -> ``global/vocab`` -> ``<gid>/identities`` -> ``<gid>/vocab``.

Invariants:
- NEVER modifies or deletes files under ``llm_about/`` (compatible with ``:ro`` mount and rollback).
- Ledger-tracked per ``(scope_key, source_kind, file_sha256)`` so blank placeholder templates
  never permanently lock out later populated files.
- Losslessly preserves wildcard ``*`` aliases, bio overflow (>80 chars), dual non-empty notes,
  and 0-QQ members.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
import hashlib
import json
import logging
from pathlib import Path
import sqlite3
import sys
import time

from quickquip.common.paths import LLM_ABOUT_DIR, MEMBER_PROFILES_DB_PATH
from quickquip.profiles.config import (
    BIO_MAX_LENGTH,
    FACT_MAX_LENGTH,
    GLOBAL_SCOPE_KEY,
    MAX_ALIASES_PER_MEMBER,
    MAX_QQ_IDS_PER_MEMBER,
    NAME_MAX_LENGTH,
)
from quickquip.profiles.models import (
    EffectiveMember,
    MigrationFileReport,
    MigrationReport,
    ProfileValidationError,
)
from quickquip.profiles.permissions import ProfileStickyLevel
from quickquip.profiles.sanitize import (
    is_valid_alias_text,
    neutralize_profile_text,
    validate_qq_id,
)
from quickquip.profiles.store import ProfileStore, query_effective_members
from quickquip.profiles.yaml_codec import (
    LegacyVocabMember,
    ParsedMemberInput,
    decode_profiles_yaml,
    parse_legacy_vocab_text,
)

logger = logging.getLogger(__name__)

_MIGRATION_WRITER = "migration"
_MIGRATION_SOURCE = "migration"
# Migration records carry sticky_level=0 so admins and self-edits are never locked out
# of migrated fields (blank bio especially starts at 0 per design-spec §3.1).
_MIGRATION_STICKY = int(ProfileStickyLevel.AUTO_DREAM)


@dataclass(slots=True)
class _DryRunMember:
    member_id: str
    owner_scope: str
    canonical_name: str
    bio: str
    qq_ids: list[str] = field(default_factory=list)
    aliases: list[str] = field(default_factory=list)
    facts: dict[str, str] = field(default_factory=dict)


def _sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _split_note_and_overflow(raw_note: str) -> tuple[str, str]:
    cleaned = neutralize_profile_text(raw_note)
    if not cleaned:
        return "", ""
    if len(cleaned) <= BIO_MAX_LENGTH:
        return cleaned, ""
    bio = cleaned[:BIO_MAX_LENGTH].rstrip()
    overflow = cleaned[BIO_MAX_LENGTH:].strip()
    if len(overflow) > FACT_MAX_LENGTH:
        overflow = overflow[:FACT_MAX_LENGTH].rstrip()
    return bio, overflow


def _partition_aliases(
    canonical_name: str, raw_aliases: list[str] | tuple[str, ...]
) -> tuple[list[str], list[str]]:
    """Split raw aliases into ``(valid_aliases, wildcard_or_hint_patterns)``."""
    valid: list[str] = []
    hints: list[str] = []
    seen_valid: set[str] = {canonical_name.casefold()}
    seen_hints: set[str] = set()
    for raw in raw_aliases:
        item = neutralize_profile_text(str(raw or ""))
        if not item:
            continue
        if "*" in item or not is_valid_alias_text(item):
            if item not in seen_hints:
                seen_hints.add(item)
                hints.append(item)
            continue
        key = item.casefold()
        if key in seen_valid:
            continue
        if len(valid) < MAX_ALIASES_PER_MEMBER:
            seen_valid.add(key)
            valid.append(item)
        else:
            if item not in seen_hints:
                seen_hints.add(item)
                hints.append(item)
    return valid, hints


def _clean_qq_list(raw_qqs: list[str], warnings: list[str], label: str) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for raw in raw_qqs:
        try:
            qq = validate_qq_id(raw)
        except ProfileValidationError:
            warnings.append(f"{label}：跳过无效 QQ 号 {raw!r}")
            continue
        if qq not in seen:
            seen.add(qq)
            result.append(qq)
    if len(result) > MAX_QQ_IDS_PER_MEMBER:
        warnings.append(
            f"{label}：QQ 数量超过上限 {MAX_QQ_IDS_PER_MEMBER}，"
            f"已截断保留前 {MAX_QQ_IDS_PER_MEMBER} 个"
        )
        result = result[:MAX_QQ_IDS_PER_MEMBER]
    return result


def _clean_canonical_name(raw_name: str) -> str:
    cleaned = neutralize_profile_text(raw_name)
    if len(cleaned) > NAME_MAX_LENGTH:
        cleaned = cleaned[:NAME_MAX_LENGTH].rstrip()
    return cleaned


def _discover_legacy_steps(llm_about_dir: Path) -> list[tuple[str, str, Path]]:
    """Return ordered steps: global/identities, global/vocab, <gid>/identities, <gid>/vocab."""
    if not llm_about_dir.exists() or not llm_about_dir.is_dir():
        return []
    steps: list[tuple[str, str, Path]] = []
    global_id = llm_about_dir / "identities.yaml"
    if global_id.is_file():
        steps.append((GLOBAL_SCOPE_KEY, "identities", global_id))
    global_vocab = llm_about_dir / "vocab.yaml"
    if global_vocab.is_file():
        steps.append((GLOBAL_SCOPE_KEY, "vocab", global_vocab))

    group_dirs = sorted(
        (
            p
            for p in llm_about_dir.iterdir()
            if p.is_dir() and p.name.isascii() and p.name.isdigit()
        ),
        key=lambda p: p.name,
    )
    for gdir in group_dirs:
        gid = gdir.name
        gid_id = gdir / "identities.yaml"
        if gid_id.is_file():
            steps.append((gid, "identities", gid_id))
        gid_vocab = gdir / "vocab.yaml"
        if gid_vocab.is_file():
            steps.append((gid, "vocab", gid_vocab))
    return steps


def has_legacy_files(llm_about_dir: Path | str = LLM_ABOUT_DIR) -> bool:
    """Return True if ``llm_about_dir`` contains any legacy identities.yaml or vocab.yaml."""
    return bool(_discover_legacy_steps(Path(llm_about_dir)))


def _match_members_by_qq_or_name(
    candidates: list[EffectiveMember],
    *,
    qq_ids: list[str],
    canonical_name: str,
    aliases: list[str] = (),
) -> list[EffectiveMember]:
    if qq_ids:
        qq_set = set(qq_ids)
        by_qq = [m for m in candidates if qq_set & set(m.qq_ids)]
        if by_qq:
            return by_qq
    names_to_match = {canonical_name.casefold()} | {a.casefold() for a in aliases if a}
    matched: list[EffectiveMember] = []
    for m in candidates:
        existing_names = {m.canonical_name.casefold()} | {a.casefold() for a in m.aliases}
        if names_to_match & existing_names:
            matched.append(m)
    return matched


def _upsert_hint_fact_tx(
    conn: sqlite3.Connection,
    *,
    member_id: str,
    scope_key: str,
    fact_key: str,
    content: str,
    now: float,
) -> None:
    cleaned = neutralize_profile_text(content)[:FACT_MAX_LENGTH].rstrip()
    if not cleaned:
        return
    ProfileStore.upsert_fact_tx(
        conn,
        member_id=member_id,
        scope_key=scope_key,
        content=cleaned,
        category="naming_hint",
        fact_key=fact_key,
        sticky_level=_MIGRATION_STICKY,
        writer=_MIGRATION_WRITER,
        source_kind=_MIGRATION_SOURCE,
        now=now,
    )


def _apply_identities_entry_tx(
    conn: sqlite3.Connection,
    *,
    scope_key: str,
    item: ParsedMemberInput,
    file_report: MigrationFileReport,
    now: float,
) -> None:
    name = _clean_canonical_name(item.canonical_name)
    if not name:
        return
    qq_ids = _clean_qq_list(item.qq_ids, file_report.warnings, f"{scope_key}/{name}")
    bio, overflow = _split_note_and_overflow(item.bio)
    valid_aliases, wildcards = _partition_aliases(name, item.aliases)

    if scope_key == GLOBAL_SCOPE_KEY:
        existing_global = query_effective_members(conn, GLOBAL_SCOPE_KEY, include_hidden=True)
        matches = _match_members_by_qq_or_name(existing_global, qq_ids=qq_ids, canonical_name=name)
        if len(matches) == 1:
            target = matches[0]
            mid = target.member_id
            # Update bio only if currently empty (never overwrite newer edits)
            if bio and not target.bio:
                ProfileStore.update_member_tx(
                    conn,
                    mid,
                    bio=bio,
                    writer=_MIGRATION_WRITER,
                    source_kind=_MIGRATION_SOURCE,
                    now=now,
                )
            file_report.updated_members += 1
        else:
            rec = ProfileStore.insert_member_tx(
                conn,
                owner_scope=GLOBAL_SCOPE_KEY,
                canonical_name=name,
                account_kind=item.account_kind,
                bio=bio,
                name_sticky_level=_MIGRATION_STICKY,
                bio_sticky_level=_MIGRATION_STICKY,
                writer=_MIGRATION_WRITER,
                source_kind=_MIGRATION_SOURCE,
                now=now,
            )
            mid = rec.id
            file_report.created_members += 1
            if not qq_ids:
                file_report.zero_qq_members += 1

        existing_qqs = {
            q
            for m in existing_global
            if m.member_id == mid
            for q in m.qq_ids
        }
        has_primary = bool(existing_qqs)
        for idx, qq in enumerate(qq_ids):
            try:
                ProfileStore.upsert_qq_binding_tx(
                    conn,
                    member_id=mid,
                    scope_key=GLOBAL_SCOPE_KEY,
                    qq_id=qq,
                    is_primary=(not has_primary and idx == 0),
                    status="active",
                    sticky_level=_MIGRATION_STICKY,
                    writer=_MIGRATION_WRITER,
                    source_kind=_MIGRATION_SOURCE,
                    now=now,
                )
                has_primary = True
            except Exception as exc:
                file_report.warnings.append(f"global/{name} 绑定 QQ {qq} 冲突已跳过：{exc}")

        for alias in valid_aliases:
            ProfileStore.upsert_alias_tx(
                conn,
                member_id=mid,
                scope_key=GLOBAL_SCOPE_KEY,
                alias=alias,
                status="active",
                sticky_level=_MIGRATION_STICKY,
                writer=_MIGRATION_WRITER,
                source_kind=_MIGRATION_SOURCE,
                now=now,
            )

        if overflow:
            _upsert_hint_fact_tx(
                conn,
                member_id=mid,
                scope_key=GLOBAL_SCOPE_KEY,
                fact_key="legacy_note_overflow",
                content=overflow,
                now=now,
            )
            file_report.overflow_facts += 1
        if wildcards:
            _upsert_hint_fact_tx(
                conn,
                member_id=mid,
                scope_key=GLOBAL_SCOPE_KEY,
                fact_key="legacy_wildcard_aliases",
                content="、".join(wildcards),
                now=now,
            )
            file_report.wildcard_facts += 1
        return

    # Group scope: check if matching a single global member -> field-level override
    global_members = query_effective_members(conn, GLOBAL_SCOPE_KEY, include_hidden=True)
    global_matches = _match_members_by_qq_or_name(
        global_members, qq_ids=qq_ids, canonical_name=name
    )
    if len(global_matches) == 1:
        target = global_matches[0]
        mid = target.member_id
        set_name = name != target.canonical_name
        set_bio = bool(bio) and bio != target.bio
        if set_name or set_bio:
            ProfileStore.upsert_override_tx(
                conn,
                mid,
                scope_key,
                set_canonical_name=set_name,
                canonical_name=name if set_name else None,
                set_bio=set_bio,
                bio=bio if set_bio else None,
                name_sticky_level=_MIGRATION_STICKY,
                bio_sticky_level=_MIGRATION_STICKY,
                writer=_MIGRATION_WRITER,
                source_kind=_MIGRATION_SOURCE,
                now=now,
            )
        file_report.created_overrides += 1

        # Detect group_qqs strict subset of global_qqs and warn explicitly (design-spec §3.5).
        global_qq_set = set(target.qq_ids)
        group_qq_set = set(qq_ids)
        if group_qq_set and group_qq_set < global_qq_set:
            missing = sorted(global_qq_set - group_qq_set)
            file_report.warnings.append(
                f"群 {scope_key} 成员「{name}」的群级 QQ {sorted(group_qq_set)} "
                f"是全局 QQ {sorted(global_qq_set)} 的真子集（未自动移除 {missing}，保留继承）"
            )
        for qq in qq_ids:
            if qq not in global_qq_set:
                try:
                    ProfileStore.upsert_qq_binding_tx(
                        conn,
                        member_id=mid,
                        scope_key=scope_key,
                        qq_id=qq,
                        is_primary=False,
                        status="active",
                        sticky_level=_MIGRATION_STICKY,
                        writer=_MIGRATION_WRITER,
                        source_kind=_MIGRATION_SOURCE,
                        now=now,
                    )
                except Exception as exc:
                    file_report.warnings.append(
                        f"群 {scope_key}/{name} 追加 QQ {qq} 冲突已跳过：{exc}"
                    )

        # Empty group aliases -> no tombstones; non-empty -> union with global aliases
        global_alias_norms = {a.casefold() for a in target.aliases}
        for alias in valid_aliases:
            if alias.casefold() not in global_alias_norms:
                ProfileStore.upsert_alias_tx(
                    conn,
                    member_id=mid,
                    scope_key=scope_key,
                    alias=alias,
                    status="active",
                    sticky_level=_MIGRATION_STICKY,
                    writer=_MIGRATION_WRITER,
                    source_kind=_MIGRATION_SOURCE,
                    now=now,
                )

        if overflow:
            _upsert_hint_fact_tx(
                conn,
                member_id=mid,
                scope_key=scope_key,
                fact_key="legacy_note_overflow",
                content=overflow,
                now=now,
            )
            file_report.overflow_facts += 1
        if wildcards:
            _upsert_hint_fact_tx(
                conn,
                member_id=mid,
                scope_key=scope_key,
                fact_key="legacy_wildcard_aliases",
                content="、".join(wildcards),
                now=now,
            )
            file_report.wildcard_facts += 1
        return

    # Otherwise check existing group-owned members or create new group-owned member
    group_members = [
        m
        for m in query_effective_members(conn, scope_key, include_hidden=True)
        if m.owner_scope == scope_key
    ]
    group_matches = _match_members_by_qq_or_name(
        group_members, qq_ids=qq_ids, canonical_name=name
    )
    if len(group_matches) == 1:
        target = group_matches[0]
        mid = target.member_id
        if bio and not target.bio:
            ProfileStore.update_member_tx(
                conn,
                mid,
                bio=bio,
                writer=_MIGRATION_WRITER,
                source_kind=_MIGRATION_SOURCE,
                now=now,
            )
        file_report.updated_members += 1
    else:
        rec = ProfileStore.insert_member_tx(
            conn,
            owner_scope=scope_key,
            canonical_name=name,
            account_kind=item.account_kind,
            bio=bio,
            name_sticky_level=_MIGRATION_STICKY,
            bio_sticky_level=_MIGRATION_STICKY,
            writer=_MIGRATION_WRITER,
            source_kind=_MIGRATION_SOURCE,
            now=now,
        )
        mid = rec.id
        file_report.created_members += 1
        if not qq_ids:
            file_report.zero_qq_members += 1

    for idx, qq in enumerate(qq_ids):
        try:
            ProfileStore.upsert_qq_binding_tx(
                conn,
                member_id=mid,
                scope_key=scope_key,
                qq_id=qq,
                is_primary=(idx == 0),
                status="active",
                sticky_level=_MIGRATION_STICKY,
                writer=_MIGRATION_WRITER,
                source_kind=_MIGRATION_SOURCE,
                now=now,
            )
        except Exception as exc:
            file_report.warnings.append(f"群 {scope_key}/{name} 绑定 QQ {qq} 冲突已跳过：{exc}")
    for alias in valid_aliases:
        ProfileStore.upsert_alias_tx(
            conn,
            member_id=mid,
            scope_key=scope_key,
            alias=alias,
            status="active",
            sticky_level=_MIGRATION_STICKY,
            writer=_MIGRATION_WRITER,
            source_kind=_MIGRATION_SOURCE,
            now=now,
        )
    if overflow:
        _upsert_hint_fact_tx(
            conn,
            member_id=mid,
            scope_key=scope_key,
            fact_key="legacy_note_overflow",
            content=overflow,
            now=now,
        )
        file_report.overflow_facts += 1
    if wildcards:
        _upsert_hint_fact_tx(
            conn,
            member_id=mid,
            scope_key=scope_key,
            fact_key="legacy_wildcard_aliases",
            content="、".join(wildcards),
            now=now,
        )
        file_report.wildcard_facts += 1


def _apply_vocab_entry_tx(
    conn: sqlite3.Connection,
    *,
    scope_key: str,
    item: LegacyVocabMember,
    file_report: MigrationFileReport,
    now: float,
) -> None:
    name = _clean_canonical_name(item.name)
    if not name:
        return
    valid_aliases, wildcards = _partition_aliases(name, item.aliases)
    cleaned_note = neutralize_profile_text(item.note)

    candidates = query_effective_members(conn, scope_key, include_hidden=True)
    matches = _match_members_by_qq_or_name(
        candidates, qq_ids=[], canonical_name=name, aliases=valid_aliases
    )

    if len(matches) == 1:
        target = matches[0]
        mid = target.member_id
        existing_alias_norms = {target.canonical_name.casefold()} | {
            a.casefold() for a in target.aliases
        }
        # Also include the vocab entry name as an alias if it differs from canonical_name
        aliases_to_add = list(valid_aliases)
        if name.casefold() not in existing_alias_norms and is_valid_alias_text(name):
            aliases_to_add.insert(0, name)
        active_alias_count = len(target.aliases)
        overflow_aliases: list[str] = []
        for alias in aliases_to_add:
            if alias.casefold() in existing_alias_norms:
                continue
            if active_alias_count < MAX_ALIASES_PER_MEMBER:
                ProfileStore.upsert_alias_tx(
                    conn,
                    member_id=mid,
                    scope_key=scope_key,
                    alias=alias,
                    status="active",
                    sticky_level=_MIGRATION_STICKY,
                    writer=_MIGRATION_WRITER,
                    source_kind=_MIGRATION_SOURCE,
                    now=now,
                )
                existing_alias_norms.add(alias.casefold())
                active_alias_count += 1
            else:
                overflow_aliases.append(alias)

        if cleaned_note:
            bio_part, note_overflow = _split_note_and_overflow(cleaned_note)
            if not target.bio:
                if scope_key == GLOBAL_SCOPE_KEY or target.owner_scope == scope_key:
                    ProfileStore.update_member_tx(
                        conn,
                        mid,
                        bio=bio_part,
                        writer=_MIGRATION_WRITER,
                        source_kind=_MIGRATION_SOURCE,
                        now=now,
                    )
                else:
                    ProfileStore.upsert_override_tx(
                        conn,
                        mid,
                        scope_key,
                        set_bio=True,
                        bio=bio_part,
                        bio_sticky_level=_MIGRATION_STICKY,
                        writer=_MIGRATION_WRITER,
                        source_kind=_MIGRATION_SOURCE,
                        now=now,
                    )
                if note_overflow:
                    _upsert_hint_fact_tx(
                        conn,
                        member_id=mid,
                        scope_key=scope_key,
                        fact_key="legacy_note_overflow",
                        content=note_overflow,
                        now=now,
                    )
                    file_report.overflow_facts += 1
            elif cleaned_note != target.bio:
                # Dual non-empty different notes: keep identities bio, store vocab note as fact.
                _upsert_hint_fact_tx(
                    conn,
                    member_id=mid,
                    scope_key=scope_key,
                    fact_key="legacy_vocab_note",
                    content=cleaned_note,
                    now=now,
                )
                file_report.vocab_note_facts += 1

        all_hints = [*wildcards, *overflow_aliases]
        if all_hints:
            _upsert_hint_fact_tx(
                conn,
                member_id=mid,
                scope_key=scope_key,
                fact_key="legacy_wildcard_aliases",
                content="、".join(all_hints),
                now=now,
            )
            file_report.wildcard_facts += 1

        if scope_key != GLOBAL_SCOPE_KEY and target.owner_scope == GLOBAL_SCOPE_KEY:
            file_report.created_overrides += 1
        else:
            file_report.updated_members += 1
        return

    # 0 matches or ambiguous (>=2) matches -> create 0-QQ member in scope_key (zero data loss)
    if len(matches) >= 2:
        file_report.warnings.append(
            f"{scope_key}/vocab 成员「{name}」命中多个现有成员，已保留为 0-QQ 独立条目"
        )
    bio_part, note_overflow = _split_note_and_overflow(cleaned_note)
    rec = ProfileStore.insert_member_tx(
        conn,
        owner_scope=scope_key,
        canonical_name=name,
        account_kind="person",
        bio=bio_part,
        name_sticky_level=_MIGRATION_STICKY,
        bio_sticky_level=_MIGRATION_STICKY,
        writer=_MIGRATION_WRITER,
        source_kind=_MIGRATION_SOURCE,
        now=now,
    )
    mid = rec.id
    file_report.created_members += 1
    file_report.zero_qq_members += 1
    for alias in valid_aliases:
        ProfileStore.upsert_alias_tx(
            conn,
            member_id=mid,
            scope_key=scope_key,
            alias=alias,
            status="active",
            sticky_level=_MIGRATION_STICKY,
            writer=_MIGRATION_WRITER,
            source_kind=_MIGRATION_SOURCE,
            now=now,
        )
    if note_overflow:
        _upsert_hint_fact_tx(
            conn,
            member_id=mid,
            scope_key=scope_key,
            fact_key="legacy_note_overflow",
            content=note_overflow,
            now=now,
        )
        file_report.overflow_facts += 1
    if wildcards:
        _upsert_hint_fact_tx(
            conn,
            member_id=mid,
            scope_key=scope_key,
            fact_key="legacy_wildcard_aliases",
            content="、".join(wildcards),
            now=now,
        )
        file_report.wildcard_facts += 1


def migrate_legacy_llm_about(
    store: ProfileStore,
    llm_about_dir: Path | str = LLM_ABOUT_DIR,
    *,
    dry_run: bool = False,
) -> MigrationReport:
    """Run four-step idempotent migration from ``llm_about/`` into ``store``.

    When ``dry_run=True``, executes inside a rolled-back transaction on an in-memory copy
    (or rolled-back temp DB) so the target database is untouched while producing an exact report.
    """
    base_dir = Path(llm_about_dir)
    report = MigrationReport(dry_run=dry_run, llm_about_dir=str(base_dir))
    steps = _discover_legacy_steps(base_dir)
    if not steps:
        return report

    if dry_run:
        # Clone existing DB into an in-memory SQLite connection so dry-run computes exact
        # multi-step matching, overrides, subset warnings, and counts with zero disk writes.
        mem_conn = sqlite3.connect(":memory:")
        mem_conn.row_factory = sqlite3.Row
        try:
            with store.read_conn() as src_conn:
                src_conn.backup(mem_conn)
            mem_conn.execute("PRAGMA foreign_keys=ON")
            _run_migration_steps(mem_conn, steps, report, record_ledger=False)
        finally:
            mem_conn.close()
        return report

    now = time.time()
    touched_scopes: set[str] = set()
    with store.write_tx() as conn:
        touched_scopes = _run_migration_steps(conn, steps, report, record_ledger=True, now=now)
        for scope_key in sorted(touched_scopes):
            ProfileStore.bump_scope_revision(conn, scope_key, now)
        if touched_scopes or any(not f.skipped_by_ledger for f in report.files):
            conn.execute(
                """
                INSERT INTO profile_meta(key, value, updated_at)
                VALUES ('migration_report_json', ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (json.dumps(report.to_dict(), ensure_ascii=False), now),
            )
    return report


def _run_migration_steps(
    conn: sqlite3.Connection,
    steps: list[tuple[str, str, Path]],
    report: MigrationReport,
    *,
    record_ledger: bool,
    now: float | None = None,
) -> set[str]:
    ts = time.time() if now is None else float(now)
    touched_scopes: set[str] = set()

    for scope_key, source_kind, file_path in steps:
        try:
            raw_bytes = file_path.read_bytes()
            raw_text = raw_bytes.decode("utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            msg = f"读取历史文件失败，已跳过 {file_path}：{exc}"
            logger.warning("profiles.migration: %s", msg)
            report.warnings.append(msg)
            continue

        file_sha = _sha256_bytes(raw_bytes)
        file_report = MigrationFileReport(
            scope_key=scope_key,
            source_kind=source_kind,
            path=str(file_path),
            file_sha256=file_sha,
        )

        # Ledger check
        ledger_cur = conn.execute(
            """
            SELECT 1 FROM legacy_import_ledger
            WHERE scope_key = ? AND source_kind = ? AND file_sha256 = ?
            LIMIT 1
            """,
            (scope_key, source_kind, file_sha),
        )
        already_imported = ledger_cur.fetchone() is not None
        ledger_cur.close()
        if already_imported:
            file_report.skipped_by_ledger = True
            report.files.append(file_report)
            continue

        if source_kind == "identities":
            try:
                doc = decode_profiles_yaml(raw_text, default_scope=scope_key)
            except ProfileValidationError as exc:
                msg = f"解析 {file_path} 失败，已跳过：{exc}"
                logger.warning("profiles.migration: %s", msg)
                file_report.warnings.append(msg)
                report.warnings.append(msg)
                report.files.append(file_report)
                continue

            file_report.entry_count = len(doc.members)
            for item in doc.members:
                _apply_identities_entry_tx(
                    conn,
                    scope_key=scope_key,
                    item=item,
                    file_report=file_report,
                    now=ts,
                )
        else:
            vocab_entries = parse_legacy_vocab_text(raw_text)
            file_report.entry_count = len(vocab_entries)
            for v_item in vocab_entries:
                _apply_vocab_entry_tx(
                    conn,
                    scope_key=scope_key,
                    item=v_item,
                    file_report=file_report,
                    now=ts,
                )

        if file_report.entry_count > 0:
            touched_scopes.add(scope_key)
        if record_ledger:
            ProfileStore.record_ledger_entry_tx(
                conn, scope_key, source_kind, file_sha, file_report.entry_count, now=ts
            )

        report.warnings.extend(file_report.warnings)
        report.files.append(file_report)

    return touched_scopes


def main(argv: list[str] | None = None) -> int:
    """Thin emergency CLI: ``python -m quickquip.profiles.migration [--dry-run]``."""
    parser = argparse.ArgumentParser(
        prog="python -m quickquip.profiles.migration",
        description="Idempotently migrate legacy llm_about/ files into member_profiles.db",
    )
    parser.add_argument(
        "--llm-about-dir",
        type=Path,
        default=LLM_ABOUT_DIR,
        help="Path to legacy llm_about directory",
    )
    parser.add_argument(
        "--db-path",
        type=Path,
        default=MEMBER_PROFILES_DB_PATH,
        help="Path to target member_profiles.db",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview migration without writing to database",
    )
    args = parser.parse_args(argv)
    store = ProfileStore(args.db_path)
    report = migrate_legacy_llm_about(store, args.llm_about_dir, dry_run=args.dry_run)
    print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())


__all__ = [
    "has_legacy_files",
    "main",
    "migrate_legacy_llm_about",
]
