"""Core domain dataclasses and exceptions for auto-dream."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any


class EvidenceResolutionError(ValueError):
    """Raised when ``hr1.`` evidence references fail deterministic host verification."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class RevertError(Exception):
    """Raised when a run revert request fails precondition checks (404 / 400 / 409)."""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = int(status_code)
        self.code = code
        self.message = message


@dataclass(frozen=True, slots=True)
class ResolvedEvidenceRow:
    """One verified archive row decoded from ``hr1.<uuid8>.<row_id>``."""

    ref: str
    row_id: int
    group_id: str
    user_id: str
    sender_name: str
    message_id: str
    ts: float
    text: str


@dataclass(frozen=True, slots=True)
class ResolvedEvidence:
    """Batch verification result for ``evidence_refs``."""

    raw_refs: tuple[str, ...]
    rows: tuple[ResolvedEvidenceRow, ...]
    platform_message_ids: tuple[str, ...]
    primary_message_id: str
    all_self_authored: bool


@dataclass(frozen=True, slots=True)
class UnregisteredSpeakerCandidate:
    """Active unregistered group speaker eligible for auto-dream member creation."""

    qq_id: str
    sender_name: str
    message_count: int
    self_authored_required: bool = False


@dataclass(frozen=True, slots=True)
class AutoDreamGroupStatusSnapshot:
    """Read-only status projection for a single numeric group (zero DB writes)."""

    group_id: str
    effective_enabled: bool
    explicit_flag: bool | None
    can_write_memory: bool
    can_write_profiles: bool
    last_archive_id: int = 0
    cleared_before_archive_id: int = 0
    archive_max_row_id: int = 0
    archive_uuid_drifted: bool = False
    last_run_at: float = 0.0
    last_run_id: str = ""
    last_status: str = ""
    latest_run: dict[str, Any] | None = None
    daily_runs: int = 0
    max_group_runs_per_day: int = 2
    global_daily_runs: int = 0
    max_global_runs_per_day: int = 10
    pending_new_messages: int | None = None
    min_new_messages_threshold: int = 25


@dataclass(frozen=True, slots=True)
class AutoDreamGroupState:
    """Typed projection of an ``auto_dream_state`` row."""

    group_id: str
    archive_uuid: str = ""
    last_archive_id: int = 0
    cleared_before_archive_id: int = 0
    last_run_at: float = 0.0
    last_run_id: str = ""
    last_status: str = ""
    daily_date: str = ""
    daily_runs: int = 0
    consecutive_failures: int = 0
    next_retry_after: float = 0.0
    updated_at: float = 0.0

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> AutoDreamGroupState:
        return cls(
            group_id=str(row.get("group_id") or ""),
            archive_uuid=str(row.get("archive_uuid") or ""),
            last_archive_id=int(row.get("last_archive_id") or 0),
            cleared_before_archive_id=int(row.get("cleared_before_archive_id") or 0),
            last_run_at=float(row.get("last_run_at") or 0.0),
            last_run_id=str(row.get("last_run_id") or ""),
            last_status=str(row.get("last_status") or ""),
            daily_date=str(row.get("daily_date") or ""),
            daily_runs=int(row.get("daily_runs") or 0),
            consecutive_failures=int(row.get("consecutive_failures") or 0),
            next_retry_after=float(row.get("next_retry_after") or 0.0),
            updated_at=float(row.get("updated_at") or 0.0),
        )


@dataclass(frozen=True, slots=True)
class AutoDreamRun:
    """Typed projection of an ``auto_dream_runs`` row."""

    id: str
    group_id: str
    trigger_kind: str
    dry_run: bool
    status: str
    cursor_start_id: int = 0
    cursor_end_id: int = 0
    scanned_messages: int = 0
    skipped_older: int = 0
    model_calls: int = 0
    tool_calls: int = 0
    total_tokens: int = 0
    memory_created: int = 0
    memory_updated: int = 0
    memory_deleted: int = 0
    member_created: int = 0
    fact_created: int = 0
    fact_updated: int = 0
    fact_retired: int = 0
    skipped_conflict: int = 0
    skipped_tombstone: int = 0
    skipped_recalled: int = 0
    summary_text: str = ""
    error_code: str = ""
    error_message: str = ""
    started_at: float = 0.0
    finished_at: float | None = None
    reverted_at: float | None = None
    reverted_by: str = ""
    boot_id: str = ""

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> AutoDreamRun:
        return cls(
            id=str(row["id"]),
            group_id=str(row["group_id"]),
            trigger_kind=str(row["trigger_kind"]),
            dry_run=bool(row.get("dry_run")),
            status=str(row["status"]),
            cursor_start_id=int(row.get("cursor_start_id") or 0),
            cursor_end_id=int(row.get("cursor_end_id") or 0),
            scanned_messages=int(row.get("scanned_messages") or 0),
            skipped_older=int(row.get("skipped_older") or 0),
            model_calls=int(row.get("model_calls") or 0),
            tool_calls=int(row.get("tool_calls") or 0),
            total_tokens=int(row.get("total_tokens") or 0),
            memory_created=int(row.get("memory_created") or 0),
            memory_updated=int(row.get("memory_updated") or 0),
            memory_deleted=int(row.get("memory_deleted") or 0),
            member_created=int(row.get("member_created") or 0),
            fact_created=int(row.get("fact_created") or 0),
            fact_updated=int(row.get("fact_updated") or 0),
            fact_retired=int(row.get("fact_retired") or 0),
            skipped_conflict=int(row.get("skipped_conflict") or 0),
            skipped_tombstone=int(row.get("skipped_tombstone") or 0),
            skipped_recalled=int(row.get("skipped_recalled") or 0),
            summary_text=str(row.get("summary_text") or ""),
            error_code=str(row.get("error_code") or ""),
            error_message=str(row.get("error_message") or ""),
            started_at=float(row.get("started_at") or 0.0),
            finished_at=(
                None if row.get("finished_at") is None else float(row["finished_at"])
            ),
            reverted_at=(
                None if row.get("reverted_at") is None else float(row["reverted_at"])
            ),
            reverted_by=str(row.get("reverted_by") or ""),
            boot_id=str(row.get("boot_id") or ""),
        )


@dataclass(frozen=True, slots=True)
class AutoDreamMutation:
    """Typed projection of an ``auto_dream_mutations`` row."""

    id: int
    run_id: str
    seq: int
    group_id: str
    target_domain: str
    action: str
    target_id: str
    member_id: str = ""
    before_json: str | None = None
    after_json: str | None = None
    evidence_refs_json: str = "[]"
    reason: str = ""
    dry_run: bool = False
    applied: bool = False
    revert_status: str = "none"
    revert_detail: str = ""
    created_at: float = 0.0

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> AutoDreamMutation:
        return cls(
            id=int(row["id"]),
            run_id=str(row["run_id"]),
            seq=int(row["seq"]),
            group_id=str(row["group_id"]),
            target_domain=str(row["target_domain"]),
            action=str(row["action"]),
            target_id=str(row["target_id"]),
            member_id=str(row.get("member_id") or ""),
            before_json=row.get("before_json"),
            after_json=row.get("after_json"),
            evidence_refs_json=str(row.get("evidence_refs_json") or "[]"),
            reason=str(row.get("reason") or ""),
            dry_run=bool(row.get("dry_run")),
            applied=bool(row.get("applied")),
            revert_status=str(row.get("revert_status") or "none"),
            revert_detail=str(row.get("revert_detail") or ""),
            created_at=float(row.get("created_at") or 0.0),
        )


@dataclass(frozen=True, slots=True)
class FunnelDecision:
    """Evaluation outcome of one candidate group through the 8-step scheduler funnel."""

    group_id: str
    eligible: bool
    reason: str
    valid_new_messages: int = 0
    last_run_at: float = 0.0
    can_write_memory: bool = False
    can_write_profiles: bool = False
    archive_uuid: str = ""
    snapshot_max_id: int = 0


@dataclass(frozen=True, slots=True)
class RevertMutationOutcome:
    """Per-mutation outcome produced during :func:`revert_run`."""

    mutation_id: int
    seq: int
    target_domain: str
    action: str
    target_id: str
    status: str
    detail: str = ""
    remapped_id: str = ""


@dataclass(slots=True)
class RevertReport:
    """Summary report returned by :func:`revert_run`."""

    run_id: str
    group_id: str
    reverted: int = 0
    skipped_conflict: int = 0
    skipped_recalled: int = 0
    failed: int = 0
    outcomes: list[RevertMutationOutcome] = field(default_factory=list)
    reverted_at: float = 0.0
    reverted_by: str = ""


@dataclass(slots=True)
class ManualRunStartResult:
    """Immediate non-blocking return payload for ``start_manual_run()``."""

    ok: bool
    status: str
    run_id: str = ""
    message: str = ""
    task: asyncio.Task[Any] | None = field(default=None, repr=False)


__all__ = [
    "AutoDreamGroupState",
    "AutoDreamMutation",
    "AutoDreamRun",
    "EvidenceResolutionError",
    "FunnelDecision",
    "ManualRunStartResult",
    "ResolvedEvidence",
    "ResolvedEvidenceRow",
    "RevertError",
    "RevertMutationOutcome",
    "RevertReport",
    "UnregisteredSpeakerCandidate",
]
