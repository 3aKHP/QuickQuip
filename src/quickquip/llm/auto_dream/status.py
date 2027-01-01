"""Read-only group status snapshot builder for auto-dream (zero DB writes)."""

from __future__ import annotations

import logging
import time
from typing import Any

from quickquip.chat.archive import ChatArchive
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
    ad_cfg = config.auto_dream
    ts = time.time() if now is None else float(now)

    explicit = (
        store.get_auto_dream_group_flag(gid)
        if store is not None and is_valid_group_scope(gid)
        else None
    )
    effective = (
        (bool(ad_cfg.enabled) if explicit is None else bool(explicit))
        if is_valid_group_scope(gid)
        else False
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
    group_used = (
        int(state.get("daily_runs") or 0)
        if state and str(state.get("daily_date") or "") == today_bj
        else 0
    )
    global_used = 0
    if store is not None:
        for row in store.list_auto_dream_states():
            if str(row.get("daily_date") or "") == today_bj:
                global_used += int(row.get("daily_runs") or 0)

    bot_self_id = ""
    if profile_service is not None:
        try:
            bot_self_id = profile_service.bot_self_id()
        except Exception:
            bot_self_id = ""

    pending_new: int | None = None
    archive_max_row_id = 0
    drifted = False
    if chat_archive is not None and is_valid_group_scope(gid):
        try:
            db_path = getattr(chat_archive, "db_path", None)
            if db_path is None or db_path.is_file():
                cur_uuid, max_row_id = chat_archive.read_group_head(gid)
                archive_max_row_id = max_row_id
                state_uuid = str(state.get("archive_uuid") or "") if state else ""
                if state_uuid and cur_uuid and state_uuid != cur_uuid:
                    drifted = True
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


__all__ = ["build_auto_dream_group_status"]
