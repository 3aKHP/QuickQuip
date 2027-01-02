"""Lossless reverse-order run revert engine with chained version/ID tracking (design-spec §7)."""

from __future__ import annotations

from collections.abc import Callable
import json
import time
from typing import Any

from quickquip.llm.auto_dream.models import (
    RevertError,
    RevertMutationOutcome,
    RevertReport,
)
from quickquip.llm.store import LLMStore
from quickquip.llm.store_parts.auto_dream import decode_evidence_refs
from quickquip.llm.store_parts.memory import MemoryConflict
from quickquip.profiles.models import ProfileConflictError, ProfileNotFoundError
from quickquip.profiles.service import ProfileService


def _extract_snapshot_refs(snapshot: dict[str, Any] | None) -> list[str]:
    if not isinstance(snapshot, dict):
        return []
    refs: list[str] = []
    seen: set[str] = set()
    raw_list = snapshot.get("evidence_refs")
    if isinstance(raw_list, list):
        candidates = raw_list
    else:
        candidates = decode_evidence_refs(snapshot.get("evidence_refs_json"))
    src_mid = str(snapshot.get("source_message_id") or "").strip()
    for item in (src_mid, *candidates):
        val = str(item or "").strip()
        if val and val not in seen:
            seen.add(val)
            refs.append(val)
    return refs


def _check_before_recall(
    *,
    group_id: str,
    domain: str,
    before_snapshot: dict[str, Any] | None,
    recall_checker: Any,
) -> tuple[bool, list[str] | None]:
    """Return ``(all_recalled, filtered_surviving_refs_or_none)``.

    Only suppresses restoration when the pre-mutation row was model/auto_dream/archivist
    sourced and had platform evidence refs that are now recalled.
    """
    if recall_checker is None or not isinstance(before_snapshot, dict):
        return False, None
    writer = str(before_snapshot.get("writer") or "").strip()
    if domain == "memory" and writer not in ("auto_dream", "model"):
        return False, None
    refs = _extract_snapshot_refs(before_snapshot)
    if not refs:
        return False, None
    platform_refs = [r for r in refs if not r.startswith("hr1.")]
    if not platform_refs:
        return False, None

    recalled_any = False
    surviving: list[str] = []
    for ref in refs:
        if not ref.startswith("hr1.") and recall_checker.is_recalled(group_id, ref):
            recalled_any = True
        else:
            surviving.append(ref)
    if not recalled_any:
        return False, None
    if not surviving:
        return True, []
    return False, surviving


def revert_run(
    run_id: str,
    *,
    store: LLMStore,
    profile_service: ProfileService | None = None,
    recall_checker: Any = None,
    actor_label: str = "admin",
    before_commit_check: Callable[[], None] | None = None,
    now: float | None = None,
) -> RevertReport:
    """Atomically revert all applied mutations of a completed/partial/failed Run in seq DESC."""
    run = store.get_auto_dream_run(run_id)
    if run is None:
        raise RevertError(404, "not_found", f"运行记录不存在：{run_id}")
    if int(run.get("dry_run") or 0) == 1:
        raise RevertError(400, "dry_run_not_revertible", "试跑记录未落库，无需回滚")
    group_id = str(run["group_id"])
    if str(run.get("status") or "") == "running" or store.has_running_auto_dream_run(group_id):
        raise RevertError(
            409,
            "run_in_progress",
            "该群当前存在运行中的整理任务，请等待结束后再执行回滚",
        )
    if run.get("reverted_at") is not None:
        raise RevertError(409, "already_reverted", "该次运行已回滚，禁止重复操作")

    # Verify fresh authorization/sudo upfront even when the Run has 0 mutations.
    if before_commit_check is not None:
        before_commit_check()

    mutations = store.list_auto_dream_mutations(
        run_id, descending=True, only_revertible=True
    )

    expected_version_map: dict[tuple[str, str], int] = {}
    id_remap: dict[tuple[str, str], str] = {}
    conflicted_targets: set[tuple[str, str]] = set()
    conflicted_member_ids: set[str] = set()

    report = RevertReport(
        run_id=run_id,
        group_id=group_id,
        reverted_by=str(actor_label or ""),
    )

    for mut in mutations:
        mut_id = int(mut["id"])
        seq = int(mut["seq"])
        domain = str(mut["target_domain"])
        action = str(mut["action"])
        orig_id = str(mut["target_id"])
        key = (domain, orig_id)

        if key in conflicted_targets:
            mut_member_id = str(mut.get("member_id") or "").strip()
            if domain == "member_fact" and mut_member_id:
                conflicted_member_ids.add(mut_member_id)
            store.update_auto_dream_mutation_revert(
                mut_id,
                revert_status="skipped_conflict",
                revert_detail="chained_after_conflict",
            )
            report.skipped_conflict += 1
            report.outcomes.append(
                RevertMutationOutcome(
                    mutation_id=mut_id,
                    seq=seq,
                    target_domain=domain,
                    action=action,
                    target_id=orig_id,
                    status="skipped_conflict",
                    detail="chained_after_conflict",
                )
            )
            continue

        before_snap = (
            json.loads(mut["before_json"]) if mut.get("before_json") else None
        )
        after_snap = (
            json.loads(mut["after_json"]) if mut.get("after_json") else None
        )
        effective_id = id_remap.get(key, orig_id)
        if key in expected_version_map:
            expected_ver = expected_version_map[key]
        elif isinstance(after_snap, dict) and after_snap.get("version") is not None:
            expected_ver = int(after_snap["version"])
        elif isinstance(before_snap, dict) and before_snap.get("version") is not None:
            expected_ver = int(before_snap["version"])
        else:
            expected_ver = 1

        if domain == "memory":
            _revert_memory_step(
                mut_id=mut_id,
                seq=seq,
                group_id=group_id,
                action=action,
                orig_id=orig_id,
                effective_id=effective_id,
                expected_ver=expected_ver,
                before_snap=before_snap,
                key=key,
                store=store,
                recall_checker=recall_checker,
                before_commit_check=before_commit_check,
                expected_version_map=expected_version_map,
                id_remap=id_remap,
                conflicted_targets=conflicted_targets,
                report=report,
            )
        elif domain == "member_fact":
            _revert_fact_step(
                mut_id=mut_id,
                seq=seq,
                group_id=group_id,
                action=action,
                orig_id=orig_id,
                effective_id=effective_id,
                member_id=str(mut.get("member_id") or "").strip(),
                expected_ver=expected_ver,
                before_snap=before_snap,
                key=key,
                store=store,
                profile_service=profile_service,
                recall_checker=recall_checker,
                before_commit_check=before_commit_check,
                expected_version_map=expected_version_map,
                conflicted_targets=conflicted_targets,
                conflicted_member_ids=conflicted_member_ids,
                report=report,
            )
        elif domain == "member":
            _revert_member_step(
                mut_id=mut_id,
                seq=seq,
                group_id=group_id,
                action=action,
                orig_id=orig_id,
                member_id=str(mut.get("member_id") or orig_id).strip(),
                expected_ver=expected_ver,
                key=key,
                store=store,
                profile_service=profile_service,
                before_commit_check=before_commit_check,
                conflicted_targets=conflicted_targets,
                conflicted_member_ids=conflicted_member_ids,
                report=report,
            )
        else:
            store.update_auto_dream_mutation_revert(
                mut_id,
                revert_status="failed",
                revert_detail=f"unsupported_domain:{domain}",
            )
            conflicted_targets.add(key)
            report.failed += 1
            report.outcomes.append(
                RevertMutationOutcome(
                    mutation_id=mut_id,
                    seq=seq,
                    target_domain=domain,
                    action=action,
                    target_id=orig_id,
                    status="failed",
                    detail=f"unsupported_domain:{domain}",
                )
            )

    reverted_ts = time.time() if now is None else float(now)
    # Deliberately do NOT roll back auto_dream_state.last_archive_id (design-spec §7 step 4).
    store.update_auto_dream_run(
        run_id,
        reverted_at=reverted_ts,
        reverted_by=str(actor_label or ""),
    )
    report.reverted_at = reverted_ts
    return report


def _revert_memory_step(
    *,
    mut_id: int,
    seq: int,
    group_id: str,
    action: str,
    orig_id: str,
    effective_id: str,
    expected_ver: int,
    before_snap: dict[str, Any] | None,
    key: tuple[str, str],
    store: LLMStore,
    recall_checker: Any,
    before_commit_check: Callable[[], None] | None,
    expected_version_map: dict[tuple[str, str], int],
    id_remap: dict[tuple[str, str], str],
    conflicted_targets: set[tuple[str, str]],
    report: RevertReport,
) -> None:
    try:
        mem_id = int(effective_id)
    except (TypeError, ValueError):
        store.update_auto_dream_mutation_revert(
            mut_id, revert_status="failed", revert_detail="invalid_memory_id"
        )
        conflicted_targets.add(key)
        report.failed += 1
        report.outcomes.append(
            RevertMutationOutcome(
                mut_id, seq, "memory", action, orig_id, "failed", "invalid_memory_id"
            )
        )
        return

    restored_refs: list[str] | None = None
    if action in ("update", "delete"):
        all_recalled, surviving = _check_before_recall(
            group_id=group_id,
            domain="memory",
            before_snapshot=before_snap,
            recall_checker=recall_checker,
        )
        if all_recalled:
            store.update_auto_dream_mutation_revert(
                mut_id,
                revert_status="skipped_recalled",
                revert_detail="evidence_recalled",
            )
            conflicted_targets.add(key)
            report.skipped_recalled += 1
            report.outcomes.append(
                RevertMutationOutcome(
                    mut_id, seq, "memory", action, orig_id, "skipped_recalled", "evidence_recalled"
                )
            )
            return
        restored_refs = surviving

    try:
        result = store.revert_memory_mutation(
            group_id,
            action=action,
            memory_id=mem_id,
            expected_version=expected_ver,
            before_snapshot=before_snap,
            restored_evidence_refs=restored_refs,
            before_commit_check=before_commit_check,
        )
    except MemoryConflict as exc:
        store.update_auto_dream_mutation_revert(
            mut_id,
            revert_status="skipped_conflict",
            revert_detail=str(exc)[:120],
        )
        conflicted_targets.add(key)
        report.skipped_conflict += 1
        report.outcomes.append(
            RevertMutationOutcome(
                mut_id, seq, "memory", action, orig_id, "skipped_conflict", str(exc)[:120]
            )
        )
        return

    detail = ""
    remapped_id = ""
    if action == "create":
        expected_version_map.pop(key, None)
    else:
        expected_version_map[key] = int(result["version"])
        if result.get("remapped"):
            remapped_id = str(result["id"])
            id_remap[key] = remapped_id
            detail = f"remapped_id:{orig_id}->{remapped_id}"

    store.update_auto_dream_mutation_revert(
        mut_id,
        revert_status="reverted",
        revert_detail=detail,
    )
    report.reverted += 1
    report.outcomes.append(
        RevertMutationOutcome(
            mut_id,
            seq,
            "memory",
            action,
            orig_id,
            "reverted",
            detail=detail,
            remapped_id=remapped_id,
        )
    )


def _revert_fact_step(
    *,
    mut_id: int,
    seq: int,
    group_id: str,
    action: str,
    orig_id: str,
    effective_id: str,
    member_id: str,
    expected_ver: int,
    before_snap: dict[str, Any] | None,
    key: tuple[str, str],
    store: LLMStore,
    profile_service: ProfileService | None,
    recall_checker: Any,
    before_commit_check: Callable[[], None] | None,
    expected_version_map: dict[tuple[str, str], int],
    conflicted_targets: set[tuple[str, str]],
    conflicted_member_ids: set[str],
    report: RevertReport,
) -> None:
    if profile_service is None:
        store.update_auto_dream_mutation_revert(
            mut_id, revert_status="failed", revert_detail="profile_service_unavailable"
        )
        conflicted_targets.add(key)
        if member_id:
            conflicted_member_ids.add(member_id)
        report.failed += 1
        report.outcomes.append(
            RevertMutationOutcome(
                mut_id,
                seq,
                "member_fact",
                action,
                orig_id,
                "failed",
                "profile_service_unavailable",
            )
        )
        return
    try:
        fact_id = int(effective_id)
    except (TypeError, ValueError):
        store.update_auto_dream_mutation_revert(
            mut_id, revert_status="failed", revert_detail="invalid_fact_id"
        )
        conflicted_targets.add(key)
        if member_id:
            conflicted_member_ids.add(member_id)
        report.failed += 1
        report.outcomes.append(
            RevertMutationOutcome(
                mut_id, seq, "member_fact", action, orig_id, "failed", "invalid_fact_id"
            )
        )
        return

    restored_refs: list[str] | None = None
    if action in ("update", "retire"):
        all_recalled, surviving = _check_before_recall(
            group_id=group_id,
            domain="member_fact",
            before_snapshot=before_snap,
            recall_checker=recall_checker,
        )
        if all_recalled:
            store.update_auto_dream_mutation_revert(
                mut_id,
                revert_status="skipped_recalled",
                revert_detail="evidence_recalled",
            )
            conflicted_targets.add(key)
            if member_id:
                conflicted_member_ids.add(member_id)
            report.skipped_recalled += 1
            report.outcomes.append(
                RevertMutationOutcome(
                    mut_id,
                    seq,
                    "member_fact",
                    action,
                    orig_id,
                    "skipped_recalled",
                    "evidence_recalled",
                )
            )
            return
        restored_refs = surviving

    try:
        updated = profile_service.revert_fact_mutation(
            group_id,
            fact_id,
            action=action,
            expected_version=expected_ver,
            before_snapshot=before_snap,
            restored_evidence_refs=restored_refs,
            before_commit_check=before_commit_check,
        )
    except (ProfileConflictError, ProfileNotFoundError) as exc:
        store.update_auto_dream_mutation_revert(
            mut_id,
            revert_status="skipped_conflict",
            revert_detail=str(exc)[:120],
        )
        conflicted_targets.add(key)
        if member_id:
            conflicted_member_ids.add(member_id)
        report.skipped_conflict += 1
        report.outcomes.append(
            RevertMutationOutcome(
                mut_id, seq, "member_fact", action, orig_id, "skipped_conflict", str(exc)[:120]
            )
        )
        return

    expected_version_map[key] = int(updated.version)
    store.update_auto_dream_mutation_revert(
        mut_id,
        revert_status="reverted",
        revert_detail="",
    )
    report.reverted += 1
    report.outcomes.append(
        RevertMutationOutcome(mut_id, seq, "member_fact", action, orig_id, "reverted")
    )


def _revert_member_step(
    *,
    mut_id: int,
    seq: int,
    group_id: str,
    action: str,
    orig_id: str,
    member_id: str,
    expected_ver: int,
    key: tuple[str, str],
    store: LLMStore,
    profile_service: ProfileService | None,
    before_commit_check: Callable[[], None] | None,
    conflicted_targets: set[tuple[str, str]],
    conflicted_member_ids: set[str],
    report: RevertReport,
) -> None:
    if action != "create":
        store.update_auto_dream_mutation_revert(
            mut_id, revert_status="failed", revert_detail=f"unsupported_member_action:{action}"
        )
        conflicted_targets.add(key)
        report.failed += 1
        report.outcomes.append(
            RevertMutationOutcome(
                mut_id, seq, "member", action, orig_id, "failed",
                f"unsupported_member_action:{action}",
            )
        )
        return

    if member_id in conflicted_member_ids:
        store.update_auto_dream_mutation_revert(
            mut_id,
            revert_status="skipped_conflict",
            revert_detail="chained_after_conflict",
        )
        conflicted_targets.add(key)
        report.skipped_conflict += 1
        report.outcomes.append(
            RevertMutationOutcome(
                mut_id, seq, "member", action, orig_id, "skipped_conflict",
                "chained_after_conflict",
            )
        )
        return

    if profile_service is None:
        store.update_auto_dream_mutation_revert(
            mut_id, revert_status="failed", revert_detail="profile_service_unavailable"
        )
        conflicted_targets.add(key)
        report.failed += 1
        report.outcomes.append(
            RevertMutationOutcome(
                mut_id, seq, "member", action, orig_id, "failed", "profile_service_unavailable"
            )
        )
        return

    try:
        profile_service.revert_member_create(
            group_id,
            member_id,
            expected_version=expected_ver,
            before_commit_check=before_commit_check,
        )
    except (ProfileConflictError, ProfileNotFoundError) as exc:
        store.update_auto_dream_mutation_revert(
            mut_id,
            revert_status="skipped_conflict",
            revert_detail=str(exc)[:120],
        )
        conflicted_targets.add(key)
        if member_id:
            conflicted_member_ids.add(member_id)
        report.skipped_conflict += 1
        report.outcomes.append(
            RevertMutationOutcome(
                mut_id, seq, "member", action, orig_id, "skipped_conflict", str(exc)[:120]
            )
        )
        return

    store.update_auto_dream_mutation_revert(
        mut_id,
        revert_status="reverted",
        revert_detail="",
    )
    report.reverted += 1
    report.outcomes.append(
        RevertMutationOutcome(mut_id, seq, "member", action, orig_id, "reverted")
    )


__all__ = ["revert_run"]
