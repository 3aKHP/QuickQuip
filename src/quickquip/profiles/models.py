"""Data models and exception hierarchy for member profiles."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

AccountKind = Literal["person", "special_account"]
MemberStatus = Literal["active", "deleted"]
FactStatus = Literal["active", "superseded", "stale", "deleted"]
FactCategory = Literal[
    "role", "interest", "trait", "preference", "relation", "naming_hint", "general"
]
WriterKind = Literal[
    "admin", "web", "command", "archivist", "auto_dream", "migration", "yaml_import"
]
SourceKind = Literal[
    "manual", "self_claim", "chat_evidence", "history_evidence", "migration", "yaml_import"
]

VALID_ACCOUNT_KINDS: frozenset[str] = frozenset({"person", "special_account"})
VALID_MEMBER_STATUSES: frozenset[str] = frozenset({"active", "deleted"})
VALID_FACT_STATUSES: frozenset[str] = frozenset({"active", "superseded", "stale", "deleted"})
VALID_FACT_CATEGORIES: frozenset[str] = frozenset(
    {"role", "interest", "trait", "preference", "relation", "naming_hint", "general"}
)
VALID_WRITERS: frozenset[str] = frozenset(
    {"admin", "web", "command", "archivist", "auto_dream", "migration", "yaml_import"}
)
VALID_SOURCE_KINDS: frozenset[str] = frozenset(
    {"manual", "self_claim", "chat_evidence", "history_evidence", "migration", "yaml_import"}
)
VALID_LOCK_LEVELS: frozenset[int] = frozenset({0, 3, 4, 5})


class ProfileError(ValueError):
    """Base error for member profile operations."""


class ProfileValidationError(ProfileError):
    """Input validation, hard-cap, YAML DoS, or sensitive-word rejection."""


class ProfilePermissionError(ProfileError):
    """Permission denied due to sticky level, lock level, target floor, or scope rule."""


class ProfileNotFoundError(ProfileError):
    """Requested member, override, or fact does not exist."""


class ProfileRecallBlockedError(ProfileError):
    """Write aborted inside write lock because source/trigger message was recalled."""


class ProfileConflictError(ProfileError):
    """Optimistic lock mismatch or uniqueness conflict (maps to HTTP 409)."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "conflict",
        expected_version: int | None = None,
        actual_version: int | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.expected_version = expected_version
        self.actual_version = actual_version


@dataclass(frozen=True, slots=True)
class MemberRecord:
    id: str
    owner_scope: str
    account_kind: str
    canonical_name: str
    bio: str
    status: str
    version: int
    name_sticky_level: int
    bio_sticky_level: int
    locked_level: int
    bio_source_message_id: str
    bio_prev_value: str | None
    writer: str
    source_kind: str
    owner_user_id: str
    evidence_refs: tuple[str, ...]
    last_verified_at: float | None
    created_at: float
    updated_at: float


@dataclass(frozen=True, slots=True)
class ScopeOverrideRecord:
    member_id: str
    scope_key: str
    canonical_name: str | None
    bio: str | None
    locked_level: int | None
    is_deleted: bool
    version: int
    name_sticky_level: int
    bio_sticky_level: int
    bio_source_message_id: str
    bio_prev_value: str | None
    writer: str
    source_kind: str
    owner_user_id: str
    evidence_refs: tuple[str, ...]
    last_verified_at: float | None
    created_at: float
    updated_at: float


@dataclass(frozen=True, slots=True)
class QQBindingRecord:
    id: int
    member_id: str
    scope_key: str
    qq_id: str
    is_primary: bool
    status: str
    sticky_level: int
    writer: str
    source_kind: str
    owner_user_id: str
    evidence_refs: tuple[str, ...]
    last_verified_at: float | None
    created_at: float
    updated_at: float


@dataclass(frozen=True, slots=True)
class AliasRecord:
    id: int
    member_id: str
    scope_key: str
    alias: str
    alias_norm: str
    status: str
    sticky_level: int
    writer: str
    source_kind: str
    owner_user_id: str
    evidence_refs: tuple[str, ...]
    last_verified_at: float | None
    created_at: float
    updated_at: float


@dataclass(frozen=True, slots=True)
class MemberFactRecord:
    id: int
    member_id: str
    scope_key: str
    category: str
    fact_key: str
    content: str
    confidence: float
    status: str
    base_fact_id: int | None
    version: int
    sticky_level: int
    source_message_id: str
    writer: str
    source_kind: str
    owner_user_id: str
    evidence_refs: tuple[str, ...]
    last_verified_at: float | None
    created_at: float
    updated_at: float


@dataclass(frozen=True, slots=True)
class MemberProfileGroupFlags:
    scope_key: str
    enabled: bool | None = None
    archivist_write_enabled: bool | None = None
    updated_at: float = 0.0


@dataclass(frozen=True, slots=True)
class EffectiveProfileFlags:
    enabled: bool
    archivist_write_enabled: bool
    self_bio_enabled: bool


@dataclass(frozen=True, slots=True)
class EffectiveMember:
    """Merged view of a member in a target scope (global or group)."""

    member_id: str
    owner_scope: str
    effective_scope: str
    account_kind: str
    canonical_name: str
    bio: str
    qq_ids: tuple[str, ...]
    qq_bindings: tuple[QQBindingRecord, ...]
    aliases: tuple[str, ...]
    alias_records: tuple[AliasRecord, ...]
    facts: tuple[MemberFactRecord, ...]
    version: int
    base_version: int
    override_version: int | None
    name_sticky_level: int
    bio_sticky_level: int
    locked_level: int
    override_name_sticky_level: int = 0
    override_bio_sticky_level: int = 0
    is_override_deleted: bool = False
    hidden_by_zero_qq: bool = False
    overridden_fields: frozenset[str] = frozenset()
    base_canonical_name: str = ""
    base_bio: str = ""
    base_locked_level: int = 0
    status: str = "active"
    created_at: float = 0.0
    updated_at: float = 0.0


@dataclass(frozen=True, slots=True)
class RecallResult:
    scope_key: str
    message_id: str
    affected_facts: int = 0
    reverted_bios: int = 0

    @property
    def hit(self) -> bool:
        return self.affected_facts > 0 or self.reverted_bios > 0


@dataclass(frozen=True, slots=True)
class ImportPreviewItem:
    action: Literal["create", "update", "override", "delete", "skip"]
    canonical_name: str
    member_id: str = ""
    qq_ids: tuple[str, ...] = ()
    detail: str = ""


@dataclass(slots=True)
class ImportPreview:
    scope_key: str
    mode: Literal["merge", "replace_scope"]
    dry_run: bool
    format_version: str
    created: int = 0
    updated: int = 0
    overridden: int = 0
    deleted: int = 0
    skipped: int = 0
    warnings: list[str] = field(default_factory=list)
    items: list[ImportPreviewItem] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "scope_key": self.scope_key,
            "mode": self.mode,
            "dry_run": self.dry_run,
            "format_version": self.format_version,
            "created": self.created,
            "updated": self.updated,
            "overridden": self.overridden,
            "deleted": self.deleted,
            "skipped": self.skipped,
            "warnings": list(self.warnings),
            "items": [
                {
                    "action": item.action,
                    "canonical_name": item.canonical_name,
                    "member_id": item.member_id,
                    "qq_ids": list(item.qq_ids),
                    "detail": item.detail,
                }
                for item in self.items
            ],
        }


@dataclass(slots=True)
class MigrationFileReport:
    scope_key: str
    source_kind: str
    path: str
    file_sha256: str
    skipped_by_ledger: bool = False
    entry_count: int = 0
    created_members: int = 0
    updated_members: int = 0
    created_overrides: int = 0
    zero_qq_members: int = 0
    wildcard_facts: int = 0
    overflow_facts: int = 0
    vocab_note_facts: int = 0
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "scope_key": self.scope_key,
            "source_kind": self.source_kind,
            "path": self.path,
            "file_sha256": self.file_sha256,
            "skipped_by_ledger": self.skipped_by_ledger,
            "entry_count": self.entry_count,
            "created_members": self.created_members,
            "updated_members": self.updated_members,
            "created_overrides": self.created_overrides,
            "zero_qq_members": self.zero_qq_members,
            "wildcard_facts": self.wildcard_facts,
            "overflow_facts": self.overflow_facts,
            "vocab_note_facts": self.vocab_note_facts,
            "warnings": list(self.warnings),
        }


@dataclass(slots=True)
class MigrationReport:
    dry_run: bool
    llm_about_dir: str
    files: list[MigrationFileReport] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def total_imported_entries(self) -> int:
        return sum(f.entry_count for f in self.files if not f.skipped_by_ledger)

    def to_dict(self) -> dict[str, Any]:
        return {
            "dry_run": self.dry_run,
            "llm_about_dir": self.llm_about_dir,
            "total_imported_entries": self.total_imported_entries,
            "files": [f.to_dict() for f in self.files],
            "warnings": list(self.warnings),
        }


__all__ = [
    "AccountKind",
    "AliasRecord",
    "EffectiveMember",
    "EffectiveProfileFlags",
    "FactCategory",
    "FactStatus",
    "ImportPreview",
    "ImportPreviewItem",
    "MemberFactRecord",
    "MemberProfileGroupFlags",
    "MemberRecord",
    "MemberStatus",
    "MigrationFileReport",
    "MigrationReport",
    "ProfileConflictError",
    "ProfileError",
    "ProfileNotFoundError",
    "ProfilePermissionError",
    "ProfileRecallBlockedError",
    "ProfileValidationError",
    "QQBindingRecord",
    "RecallResult",
    "ScopeOverrideRecord",
    "SourceKind",
    "VALID_ACCOUNT_KINDS",
    "VALID_FACT_CATEGORIES",
    "VALID_FACT_STATUSES",
    "VALID_LOCK_LEVELS",
    "VALID_MEMBER_STATUSES",
    "VALID_SOURCE_KINDS",
    "VALID_WRITERS",
    "WriterKind",
]
