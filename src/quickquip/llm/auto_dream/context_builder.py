"""Context assembly, role roster sync, active member ranking & run state progression."""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
import logging
from typing import Any
from zoneinfo import ZoneInfo

from quickquip.chat.archive import ChatArchive
from quickquip.chat.config import BEIJING_TIMEZONE
from quickquip.common.sensitive_filter import (
    SCRUB_PLACEHOLDER,
    SensitiveFilter,
    get_filter as get_sensitive_filter,
)
from quickquip.llm.auto_dream.config import (
    PROMPT_MAX_ACTIVE_MEMBERS,
    RETRY_BACKOFF_BASE_SECONDS,
    RETRY_BACKOFF_CAP_SECONDS,
    ROLE_SYNC_REFRESH_SECONDS,
    ROLE_SYNC_STALE_FAIL_CLOSED_SECONDS,
)
from quickquip.llm.auto_dream.fence import AutoDreamFence
from quickquip.llm.auto_dream.models import UnregisteredSpeakerCandidate
from quickquip.llm.auto_dream.prompt import is_meaningful_human_message
from quickquip.llm.config import LLMConfig
from quickquip.llm.store import LLMStore
from quickquip.profiles.config import GLOBAL_SCOPE_KEY, MemberProfilesConfig
from quickquip.profiles.models import EffectiveMember
from quickquip.profiles.permissions import ProfileActor, ProfileStickyLevel
from quickquip.profiles.sanitize import QQ_PATTERN, neutralize_profile_text
from quickquip.profiles.service import ProfileService

logger = logging.getLogger(__name__)
_BEIJING_TZ = ZoneInfo(BEIJING_TIMEZONE)

RoleRosterFetcher = Callable[
    [str],
    Awaitable[tuple[Collection[str], Collection[str], str] | None],
]


def beijing_date_str(ts: float) -> str:
    return datetime.fromtimestamp(float(ts), tz=_BEIJING_TZ).strftime("%Y-%m-%d")


def sanitize_summary(text: str, sensitive: SensitiveFilter | None) -> str:
    lines = [line.strip() for line in str(text or "").splitlines() if line.strip()]
    active_filter = sensitive if sensitive is not None else get_sensitive_filter()
    out: list[str] = []
    for line in lines[:5]:
        cleaned = neutralize_profile_text(line)
        if active_filter is not None and active_filter.is_loaded:
            cleaned = active_filter.scrub(cleaned, SCRUB_PLACEHOLDER)
        if cleaned:
            out.append(cleaned[:240])
    return "\n".join(out)


@dataclass(frozen=True, slots=True)
class AutoDreamRunContext:
    """Prepared snapshot and prompt inputs for a single auto-dream execution."""

    fence: AutoDreamFence
    cursor_start_id: int
    cursor_end_id: int
    window_rows: list[dict[str, Any]]
    scanned_messages: int
    skipped_older: int
    force_self_authored_for_all: bool
    bot_self_id: str
    memories: list[dict[str, Any]]
    tombstones: list[dict[str, Any]]
    active_members: list[tuple[EffectiveMember, str, bool]]
    identity_index: Any
    unregistered_candidates: tuple[UnregisteredSpeakerCandidate, ...] = ()


async def ensure_group_roles_fresh(
    profile_service: ProfileService | None,
    group_id: str,
    *,
    role_roster_fetcher: RoleRosterFetcher | None,
    now: float,
) -> bool:
    """Refresh group role roster if stale (>6h); return True if Fail-Closed (>7d/unsynced)."""
    if profile_service is None:
        return True
    try:
        synced_at = await asyncio.to_thread(
            profile_service.store.get_group_role_sync_time, group_id
        )
    except Exception:
        synced_at = None

    needs_refresh = synced_at is None or (now - synced_at) >= ROLE_SYNC_REFRESH_SECONDS
    if needs_refresh and role_roster_fetcher is not None:
        try:
            fetched = await role_roster_fetcher(group_id)
        except Exception:
            logger.warning(
                "auto_dream: failed to refresh group role roster for group=%s",
                group_id,
                exc_info=True,
            )
            fetched = None
        if fetched is not None:
            owners, admins, bot_self_id = fetched
            try:
                await asyncio.to_thread(
                    profile_service.store.replace_group_roles,
                    group_id,
                    owners,
                    admins,
                    source="api_refresh",
                    now=now,
                )
                if bot_self_id:
                    await asyncio.to_thread(
                        profile_service.store.set_bot_self_id, bot_self_id
                    )
                synced_at = now
            except Exception:
                logger.warning(
                    "auto_dream: failed to persist refreshed group roles for group=%s",
                    group_id,
                    exc_info=True,
                )

    if synced_at is None:
        return True
    return (now - synced_at) > ROLE_SYNC_STALE_FAIL_CLOSED_SECONDS


def select_active_members(
    profile_service: ProfileService | None,
    profiles_config: MemberProfilesConfig,
    group_id: str,
    window_rows: Sequence[Mapping[str, Any]],
    *,
    force_self_authored_for_all: bool,
) -> list[tuple[EffectiveMember, str, bool]]:
    """Rank active/mentioned group members (Top 25) and annotate auto-dream privileges."""
    if profile_service is None:
        return []
    all_members = profile_service.list_members(group_id, include_hidden=False)
    if not all_members:
        return []

    scores: Counter[str] = Counter()
    by_qq: dict[str, EffectiveMember] = {}
    for member in all_members:
        for qq in member.qq_ids:
            by_qq[qq] = member

    for row in window_rows:
        uid = str(row.get("user_id") or "").strip()
        if uid and uid in by_qq:
            scores[by_qq[uid].member_id] += 3
        text = str(row.get("text") or "")
        if not text:
            continue
        folded = text.casefold()
        for member in all_members:
            if member.canonical_name and member.canonical_name.casefold() in folded:
                scores[member.member_id] += 1
                continue
            if any(a and a.casefold() in folded for a in member.aliases):
                scores[member.member_id] += 1

    ranked = sorted(
        all_members,
        key=lambda m: (-scores.get(m.member_id, 0), m.member_id),
    )
    if scores:
        selected = [m for m in ranked if scores.get(m.member_id, 0) > 0][
            :PROMPT_MAX_ACTIVE_MEMBERS
        ]
    else:
        selected = ranked[:PROMPT_MAX_ACTIVE_MEMBERS]

    actor = ProfileActor(
        user_id="",
        tier=ProfileStickyLevel.AUTO_DREAM,
        writer="auto_dream",
        source_kind="history_evidence",
    )
    annotated: list[tuple[EffectiveMember, str, bool]] = []
    for member in selected:
        editable, _ = profile_service.get_editable_fields(
            group_id, member.member_id, actor, config=profiles_config
        )
        if not editable:
            label = "受保护只读"
            self_req = False
        else:
            self_req = force_self_authored_for_all or profile_service.is_self_authored_required(
                group_id, member, actor
            )
            if force_self_authored_for_all:
                label = "冷启保守·仅本人证据"
            elif self_req:
                label = "高权成员·仅本人证据"
            else:
                label = "普通成员"
        annotated.append((member, label, self_req))
    return annotated


def select_unregistered_candidates(
    profile_service: ProfileService | None,
    chat_archive: ChatArchive,
    group_id: str,
    window_rows: Sequence[Mapping[str, Any]],
    *,
    min_messages: int,
    after_row_id: int = 0,
    bot_self_id: str = "",
    force_self_authored_for_all: bool = False,
    limit: int = 10,
) -> tuple[UnregisteredSpeakerCandidate, ...]:
    """Select Top-N active unregistered group speakers eligible for auto-dream creation.

    Excludes ``bot_self_id``, all group members (including tombstoned/hidden global
    members), and all global members / ``special_account`` QQs.
    """
    if profile_service is None or limit <= 0:
        return ()
    bot_key = str(bot_self_id or "").strip()
    latest_names: dict[str, str] = {}
    for row in window_rows:
        if not is_meaningful_human_message(row, bot_self_id=bot_key):
            continue
        uid = str(row.get("user_id") or "").strip()
        if not uid or not QQ_PATTERN.fullmatch(uid):
            continue
        if bot_key and uid == bot_key:
            continue
        sender = str(row.get("sender_name") or "").strip()
        latest_names[uid] = sender or latest_names.get(uid, "")

    if not latest_names:
        return ()

    excluded_qqs: set[str] = set()
    if bot_key:
        excluded_qqs.add(bot_key)
    for scope in (group_id, GLOBAL_SCOPE_KEY):
        for member in profile_service.list_members(scope, include_hidden=True):
            excluded_qqs.update(member.qq_ids)

    candidate_qqs = [qq for qq in latest_names if qq not in excluded_qqs]
    if not candidate_qqs:
        return ()

    counts = chat_archive.count_valid_messages_by_users(
        group_id, candidate_qqs, after_row_id=after_row_id
    )
    threshold = max(1, int(min_messages))
    qualified: list[UnregisteredSpeakerCandidate] = []
    for qq in candidate_qqs:
        msg_count = int(counts.get(qq, 0))
        if msg_count < threshold:
            continue
        floor = profile_service.target_privilege_floor(
            account_kind="person",
            qq_ids=[qq],
            scope_key=group_id,
        )
        self_req = bool(force_self_authored_for_all or floor >= ProfileStickyLevel.GROUP_ADMIN)
        qualified.append(
            UnregisteredSpeakerCandidate(
                qq_id=qq,
                sender_name=latest_names.get(qq) or qq,
                message_count=msg_count,
                self_authored_required=self_req,
            )
        )

    qualified.sort(key=lambda item: (-item.message_count, item.qq_id))
    return tuple(qualified[:limit])


async def prepare_run_context(
    *,
    group_id: str,
    config: LLMConfig,
    store: LLMStore,
    chat_archive: ChatArchive,
    profile_service: ProfileService | None,
    can_write_memory: bool,
    can_write_profiles: bool,
    effective_rescan: bool,
    scan_limit: int,
    bot_self_id: str,
    role_roster_fetcher: RoleRosterFetcher | None,
    get_identity_index: Callable[[str], Any] | None,
    now: float,
) -> AutoDreamRunContext:
    """Sync archive head, load incremental window, refresh roles, and assemble prompt inputs."""
    current_uuid, snapshot_max_id = await asyncio.to_thread(
        chat_archive.read_group_head, group_id
    )
    state = await asyncio.to_thread(
        store.sync_archive_uuid, group_id, current_uuid, snapshot_max_id, now=now
    )
    initial_cleared = int(state["cleared_before_archive_id"]) if state else 0
    last_archive_id = int(state["last_archive_id"]) if state else 0
    effective_floor_id = (
        initial_cleared if effective_rescan else max(last_archive_id, initial_cleared)
    )
    cursor_start_id = effective_floor_id
    cursor_end_id = max(effective_floor_id, snapshot_max_id)

    window_rows = await asyncio.to_thread(
        chat_archive.fetch_incremental_window,
        group_id,
        effective_floor_id,
        limit=scan_limit,
        include_recalled=False,
        max_row_id=snapshot_max_id,
    )
    scanned_messages = len(window_rows)
    skipped_older = 0
    if scanned_messages >= scan_limit and window_rows:
        window_min_id = int(window_rows[0]["row_id"])
        skipped_older = await asyncio.to_thread(
            chat_archive.count_rows_in_id_range,
            group_id,
            effective_floor_id,
            window_min_id,
        )

    force_self_authored_for_all = False
    if can_write_profiles:
        force_self_authored_for_all = await ensure_group_roles_fresh(
            profile_service,
            group_id,
            role_roster_fetcher=role_roster_fetcher,
            now=now,
        )

    memories: list[dict[str, Any]] = []
    tombstones: list[dict[str, Any]] = []
    if can_write_memory:
        memories = await asyncio.to_thread(store.list_memories, group_id, limit=None)
        if config.auto_dream.tombstone_prompt_limit > 0:
            tombstones = await asyncio.to_thread(
                store.list_active_tombstones,
                group_id,
                limit=config.auto_dream.tombstone_prompt_limit,
                now=now,
            )

    active_members = (
        await asyncio.to_thread(
            select_active_members,
            profile_service,
            config.member_profiles,
            group_id,
            window_rows,
            force_self_authored_for_all=force_self_authored_for_all,
        )
        if can_write_profiles
        else []
    )
    unregistered_candidates: tuple[UnregisteredSpeakerCandidate, ...] = (
        await asyncio.to_thread(
            select_unregistered_candidates,
            profile_service,
            chat_archive,
            group_id,
            window_rows,
            min_messages=config.auto_dream.auto_create_min_messages,
            after_row_id=initial_cleared,
            bot_self_id=bot_self_id,
            force_self_authored_for_all=force_self_authored_for_all,
        )
        if (can_write_profiles and config.auto_dream.auto_create_members)
        else ()
    )
    identity_index = (
        get_identity_index(group_id)
        if get_identity_index is not None
        else store.identity_repository.snapshot(group_id).index
    )

    return AutoDreamRunContext(
        fence=AutoDreamFence(
            group_id=group_id,
            initial_archive_uuid=current_uuid,
            initial_cleared_before_archive_id=initial_cleared,
        ),
        cursor_start_id=cursor_start_id,
        cursor_end_id=cursor_end_id,
        window_rows=window_rows,
        scanned_messages=scanned_messages,
        skipped_older=skipped_older,
        force_self_authored_for_all=force_self_authored_for_all,
        bot_self_id=bot_self_id,
        memories=memories,
        tombstones=tombstones,
        active_members=active_members,
        identity_index=identity_index,
        unregistered_candidates=unregistered_candidates,
    )


def advance_state_after_run(
    *,
    store: LLMStore,
    chat_archive: ChatArchive,
    group_id: str,
    run_id: str,
    trigger_kind: str,
    dry_run: bool,
    final_status: str,
    initial_archive_uuid: str,
    cursor_end_id: int,
    finished_at: float,
) -> None:
    """Advance per-group cursor, scheduled daily quota, or failure backoff after a run."""
    if dry_run:
        # dry_run never advances cursor, last_run_at, or daily quota (design-spec §4.3 step 4).
        return
    state = store.get_auto_dream_state(group_id) or {}
    state_uuid = str(state.get("archive_uuid") or "").strip()
    disk_uuid = chat_archive.read_archive_uuid()
    uuid_stable = (
        not initial_archive_uuid
        or (state_uuid == initial_archive_uuid and disk_uuid == initial_archive_uuid)
    )

    if final_status in ("completed", "partial"):
        updates: dict[str, Any] = {
            "last_run_id": run_id,
            "last_status": final_status,
            "consecutive_failures": 0,
            "next_retry_after": 0.0,
        }
        if uuid_stable:
            old_last = int(state.get("last_archive_id") or 0)
            updates["last_archive_id"] = max(old_last, int(cursor_end_id))
        else:
            logger.warning(
                "auto_dream: skipping cursor advance for group=%s due to archive_uuid drift",
                group_id,
            )
        if trigger_kind == "scheduled":
            today = beijing_date_str(finished_at)
            prev_date = str(state.get("daily_date") or "")
            prev_runs = int(state.get("daily_runs") or 0)
            updates["last_run_at"] = finished_at
            updates["daily_date"] = today
            updates["daily_runs"] = (prev_runs + 1) if prev_date == today else 1
        store.update_auto_dream_state(group_id, now=finished_at, **updates)
        return

    updates = {
        "last_run_id": run_id,
        "last_status": final_status,
    }
    if final_status in ("failed", "timeout"):
        n_fail = int(state.get("consecutive_failures") or 0) + 1
        backoff = min(
            RETRY_BACKOFF_BASE_SECONDS * (2 ** (n_fail - 1)),
            RETRY_BACKOFF_CAP_SECONDS,
        )
        updates["consecutive_failures"] = n_fail
        updates["next_retry_after"] = finished_at + backoff
    store.update_auto_dream_state(group_id, now=finished_at, **updates)


__all__ = [
    "AutoDreamRunContext",
    "RoleRosterFetcher",
    "advance_state_after_run",
    "beijing_date_str",
    "ensure_group_roles_fresh",
    "prepare_run_context",
    "sanitize_summary",
    "select_active_members",
    "select_unregistered_candidates",
]
