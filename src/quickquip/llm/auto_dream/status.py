"""Read-only group status snapshot and batch overview builders for auto-dream (zero DB writes)."""

from __future__ import annotations

from collections.abc import Callable, Iterable
import logging
import time
from typing import Any

from quickquip.chat.archive import ChatArchive
from quickquip.llm.auto_dream.config import AUTO_DREAM_ROLE_ID
from quickquip.llm.auto_dream.context_builder import beijing_date_str
from quickquip.llm.auto_dream.models import AutoDreamGroupStatusSnapshot
from quickquip.llm.auto_dream.prompt import is_meaningful_human_message
from quickquip.llm.auto_dream.service import (
    is_valid_group_scope,
    resolve_auto_dream_write_domains,
)
from quickquip.llm.config import LLMConfig
from quickquip.llm.store import LLMStore
from quickquip.profiles.service import ProfileService

logger = logging.getLogger(__name__)


def _resolve_effective_switch(
    global_enabled: bool, explicit_flag: bool | None, *, valid_scope: bool = True
) -> bool:
    if not valid_scope:
        return False
    return bool(global_enabled) if explicit_flag is None else bool(explicit_flag)


def _compute_daily_runs(state: dict[str, Any] | None, today_bj: str) -> int:
    if state and str(state.get("daily_date") or "") == today_bj:
        return int(state.get("daily_runs") or 0)
    return 0


def _sum_global_daily_runs(states: Iterable[dict[str, Any]], today_bj: str) -> int:
    return sum(_compute_daily_runs(row, today_bj) for row in states)


def _is_archive_uuid_drifted(state: dict[str, Any] | None, current_uuid: str) -> bool:
    state_uuid = str(state.get("archive_uuid") or "") if state else ""
    return bool(state_uuid and current_uuid and state_uuid != current_uuid)


def _is_auto_dream_role_enabled(config: LLMConfig) -> bool:
    role_cfg = config.subagents.roles.get(AUTO_DREAM_ROLE_ID)
    return True if role_cfg is None else bool(role_cfg.enabled)


def build_auto_dream_group_status(
    group_id: int | str,
    *,
    config: LLMConfig,
    store: LLMStore | None,
    memory_enabled: bool,
    profile_service: ProfileService | None = None,
    chat_archive: ChatArchive | None = None,
    now: float | None = None,
) -> AutoDreamGroupStatusSnapshot:
    """Build a strictly read-only status snapshot for one numeric group."""
    gid = str(group_id).strip()
    valid_scope = is_valid_group_scope(gid)
    ad_cfg = config.auto_dream
    ts = time.time() if now is None else float(now)

    explicit = (
        store.get_auto_dream_group_flag(gid)
        if store is not None and valid_scope
        else None
    )
    effective = _resolve_effective_switch(
        ad_cfg.enabled, explicit, valid_scope=valid_scope
    )
    can_memory, can_profiles = resolve_auto_dream_write_domains(
        config,
        gid,
        memory_enabled=memory_enabled,
        profile_service=profile_service,
    )

    state = store.get_auto_dream_state(gid) if store is not None else None
    recent_runs = (
        store.list_auto_dream_runs(group_id=gid, limit=1) if store is not None else []
    )
    latest_run: dict[str, Any] | None = recent_runs[0] if recent_runs else None

    today_bj = beijing_date_str(ts)
    group_used = _compute_daily_runs(state, today_bj)
    global_used = (
        _sum_global_daily_runs(store.list_auto_dream_states(), today_bj)
        if store is not None
        else 0
    )

    bot_self_id = ""
    if profile_service is not None:
        try:
            bot_self_id = profile_service.bot_self_id()
        except Exception:
            bot_self_id = ""

    pending_new: int | None = None
    archive_max_row_id = 0
    drifted = False
    if chat_archive is not None and valid_scope:
        try:
            db_path = getattr(chat_archive, "db_path", None)
            if db_path is None or db_path.is_file():
                cur_uuid, max_row_id = chat_archive.read_group_head(gid)
                archive_max_row_id = max_row_id
                drifted = _is_archive_uuid_drifted(state, cur_uuid)
                floor = (
                    max(
                        int(state.get("last_archive_id") or 0),
                        int(state.get("cleared_before_archive_id") or 0),
                    )
                    if (state and not drifted)
                    else 0
                )
                if cur_uuid:
                    tail_rows = chat_archive.fetch_incremental_window(
                        gid,
                        floor,
                        limit=ad_cfg.max_scan_messages,
                        include_recalled=False,
                        max_row_id=max_row_id,
                    )
                    pending_new = sum(
                        1
                        for row in tail_rows
                        if is_meaningful_human_message(row, bot_self_id=bot_self_id)
                    )
        except Exception:
            logger.debug("auto_dream status: failed to inspect pending messages", exc_info=True)

    return AutoDreamGroupStatusSnapshot(
        group_id=gid,
        effective_enabled=effective,
        explicit_flag=explicit,
        can_write_memory=can_memory,
        can_write_profiles=can_profiles,
        last_archive_id=int(state.get("last_archive_id") or 0) if state else 0,
        cleared_before_archive_id=(
            int(state.get("cleared_before_archive_id") or 0) if state else 0
        ),
        archive_max_row_id=archive_max_row_id,
        archive_uuid_drifted=drifted,
        last_run_at=float(state.get("last_run_at") or 0.0) if state else 0.0,
        last_run_id=str(state.get("last_run_id") or "") if state else "",
        last_status=str(state.get("last_status") or "") if state else "",
        latest_run=latest_run,
        daily_runs=group_used,
        max_group_runs_per_day=ad_cfg.max_group_runs_per_day,
        global_daily_runs=global_used,
        max_global_runs_per_day=ad_cfg.max_global_runs_per_day,
        pending_new_messages=pending_new,
        min_new_messages_threshold=min(ad_cfg.min_new_messages, ad_cfg.max_scan_messages),
    )


def build_auto_dream_groups_overview(
    group_ids: Iterable[str],
    *,
    config: LLMConfig,
    store: LLMStore | None,
    get_memory_enabled: Callable[[str], bool],
    read_group_head: Callable[[str], tuple[str, int]],
    profile_service: ProfileService | None = None,
    serialize_run: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Build the strictly read-only multi-group overview projection (shared domain rules)."""
    ad_cfg = config.auto_dream
    ts = time.time() if now is None else float(now)
    today_bj = beijing_date_str(ts)

    flags = store.list_auto_dream_group_flags() if store is not None else {}
    states_list = store.list_auto_dream_states() if store is not None else []
    states = {str(row["group_id"]): row for row in states_list}
    latest_runs = store.get_latest_auto_dream_runs_by_group() if store is not None else {}

    global_daily_runs = _sum_global_daily_runs(states_list, today_bj)
    role_enabled = _is_auto_dream_role_enabled(config)

    valid_gids = sorted({str(g).strip() for g in group_ids if is_valid_group_scope(g)})
    items: list[dict[str, Any]] = []
    for gid in valid_gids:
        explicit = flags.get(gid)
        effective = _resolve_effective_switch(ad_cfg.enabled, explicit, valid_scope=True)
        can_memory, can_profiles = resolve_auto_dream_write_domains(
            config,
            gid,
            memory_enabled=bool(get_memory_enabled(gid)),
            profile_service=profile_service,
        )
        state = states.get(gid)
        cur_uuid, max_row_id = read_group_head(gid)
        drifted = _is_archive_uuid_drifted(state, cur_uuid)

        role_synced_at: float | None = None
        if profile_service is not None:
            try:
                role_synced_at = profile_service.store.get_group_role_sync_time(gid)
            except Exception:
                role_synced_at = None

        daily_runs = _compute_daily_runs(state, today_bj)
        latest_row = latest_runs.get(gid)
        latest_payload = (
            (serialize_run(latest_row) if serialize_run is not None else dict(latest_row))
            if latest_row is not None
            else None
        )
        is_running = store.has_running_auto_dream_run(gid) if store is not None else False
        active_tombstones = (
            store.count_active_tombstones(gid, now=ts) if store is not None else 0
        )

        items.append(
            {
                "group_id": gid,
                "effective_enabled": effective,
                "explicit_flag": explicit,
                "can_write_memory": can_memory,
                "can_write_profiles": can_profiles,
                "last_archive_id": int(state.get("last_archive_id") or 0) if state else 0,
                "cleared_before_archive_id": (
                    int(state.get("cleared_before_archive_id") or 0) if state else 0
                ),
                "archive_max_row_id": max_row_id,
                "archive_uuid_drifted": drifted,
                "role_synced_at": role_synced_at,
                "last_run_at": float(state.get("last_run_at") or 0.0) if state else 0.0,
                "last_run_id": str(state.get("last_run_id") or "") if state else "",
                "last_status": str(state.get("last_status") or "") if state else "",
                "daily_runs": daily_runs,
                "max_group_runs_per_day": ad_cfg.max_group_runs_per_day,
                "consecutive_failures": (
                    int(state.get("consecutive_failures") or 0) if state else 0
                ),
                "next_retry_after": (
                    float(state.get("next_retry_after") or 0.0) if state else 0.0
                ),
                "is_running": is_running,
                "active_tombstone_count": active_tombstones,
                "latest_run": latest_payload,
            }
        )

    return {
        "global_enabled": bool(ad_cfg.enabled),
        "subagents_enabled": bool(config.subagents.enabled),
        "role_enabled": role_enabled,
        "today_bj": today_bj,
        "global_daily_runs": global_daily_runs,
        "max_global_runs_per_day": ad_cfg.max_global_runs_per_day,
        "max_group_runs_per_day": ad_cfg.max_group_runs_per_day,
        "min_new_messages": ad_cfg.min_new_messages,
        "max_scan_messages": ad_cfg.max_scan_messages,
        "groups": items,
    }


__all__ = [
    "build_auto_dream_group_status",
    "build_auto_dream_groups_overview",
]
