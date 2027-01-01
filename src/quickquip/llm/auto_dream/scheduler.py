"""AutoDreamScheduler: 8-step zero-cost funnel, fair scheduling, and daily cleanup."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import logging
import time
from typing import Any

from quickquip.llm.auto_dream.config import AUTO_DREAM_ROLE_ID
from quickquip.llm.auto_dream.models import FunnelDecision
from quickquip.llm.auto_dream.prompt import is_meaningful_human_message
from quickquip.llm.auto_dream.service import (
    AutoDreamService,
    beijing_date_str,
    is_valid_group_scope,
)
from quickquip.llm.subagents.definition import AUTO_DREAM_SPEC
from quickquip.llm.subagents.runner import resolve_subagent_budget

logger = logging.getLogger(__name__)


class AutoDreamScheduler:
    """Periodic 8-step zero-cost funnel and starvation-free fair dispatcher."""

    def __init__(
        self,
        service: AutoDreamService,
        *,
        now_fn: Callable[[], float] = time.time,
    ) -> None:
        self.service = service
        self._now_fn = now_fn
        self._shutting_down = False
        self._active_tasks: set[asyncio.Task[Any]] = set()
        self._last_cleanup_date: str = ""

    @property
    def active_task_count(self) -> int:
        return len(self._active_tasks)

    def _maybe_daily_cleanup(self, now: float) -> dict[str, int]:
        today = beijing_date_str(now)
        if self._last_cleanup_date == today:
            return {"tombstones": 0, "runs": 0}
        store = self.service.store
        if store is None or store._unavailable:
            return {"tombstones": 0, "runs": 0}
        cfg = self.service.config.auto_dream
        purged_tombstones = store.purge_expired_tombstones(now=now)
        purged_runs = store.purge_expired_runs(retention_days=cfg.run_retention_days, now=now)
        self._last_cleanup_date = today
        if purged_tombstones or purged_runs:
            logger.info(
                "auto_dream: daily cleanup purged %d tombstones and %d runs",
                purged_tombstones,
                purged_runs,
            )
        return {"tombstones": purged_tombstones, "runs": purged_runs}

    def collect_candidate_groups(self) -> list[str]:
        """Step 2: zero full-table-scan candidate group discovery (numeric group IDs only)."""
        store = self.service.store
        if store is None or store._unavailable:
            return []
        cfg = self.service.config.auto_dream
        flags = store.list_auto_dream_group_flags()
        candidates: set[str] = {
            gid for gid, enabled in flags.items() if enabled and is_valid_group_scope(gid)
        }
        if cfg.enabled:
            for gid in self.service.chat_archive.list_group_ids():
                if is_valid_group_scope(gid) and flags.get(gid) is not False:
                    candidates.add(gid)
        return sorted(candidates)

    def _global_daily_runs(self, today_bj: str) -> int:
        store = self.service.store
        if store is None or store._unavailable:
            return 0
        total = 0
        for row in store.list_auto_dream_states():
            if str(row.get("daily_date") or "") == today_bj:
                total += int(row.get("daily_runs") or 0)
        return total

    def evaluate_group(self, group_id: str, *, now: float | None = None) -> FunnelDecision:
        """Evaluate Steps 2-6 of the zero-cost funnel for one candidate group."""
        ts = self._now_fn() if now is None else float(now)
        if not is_valid_group_scope(group_id):
            return FunnelDecision(group_id=group_id, eligible=False, reason="invalid_scope")

        effective_enabled, _explicit = self.service.resolve_group_enabled(group_id)
        if not effective_enabled:
            return FunnelDecision(group_id=group_id, eligible=False, reason="group_disabled")

        # Step 3: Dual-domain write-side short-circuit
        can_memory, can_profiles = self.service.resolve_write_domains(group_id)
        if not can_memory and not can_profiles:
            return FunnelDecision(
                group_id=group_id,
                eligible=False,
                reason="domains_disabled",
                can_write_memory=False,
                can_write_profiles=False,
            )

        store = self.service.store
        if store is None or store._unavailable:
            return FunnelDecision(group_id=group_id, eligible=False, reason="storage_unavailable")
        cfg = self.service.config.auto_dream
        today_bj = beijing_date_str(ts)

        # Step 4: Per-group quota, cooldown, failure backoff, and exclusivity
        if self.service.is_group_running(group_id):
            return FunnelDecision(
                group_id=group_id,
                eligible=False,
                reason="group_running",
                can_write_memory=can_memory,
                can_write_profiles=can_profiles,
            )
        state = store.get_auto_dream_state(group_id)
        last_run_at = float(state["last_run_at"]) if state else 0.0
        group_daily = (
            int(state["daily_runs"])
            if (state and str(state.get("daily_date") or "") == today_bj)
            else 0
        )
        if group_daily >= cfg.max_group_runs_per_day:
            return FunnelDecision(
                group_id=group_id,
                eligible=False,
                reason="group_daily_quota",
                last_run_at=last_run_at,
                can_write_memory=can_memory,
                can_write_profiles=can_profiles,
            )
        if last_run_at > 0.0 and (ts - last_run_at) < cfg.min_interval_hours * 3600.0:
            return FunnelDecision(
                group_id=group_id,
                eligible=False,
                reason="min_interval",
                last_run_at=last_run_at,
                can_write_memory=can_memory,
                can_write_profiles=can_profiles,
            )
        next_retry_after = float(state["next_retry_after"]) if state else 0.0
        if next_retry_after > 0.0 and ts < next_retry_after:
            return FunnelDecision(
                group_id=group_id,
                eligible=False,
                reason="retry_backoff",
                last_run_at=last_run_at,
                can_write_memory=can_memory,
                can_write_profiles=can_profiles,
            )

        # Step 5: Group idle silence threshold (single tail row via idx_archive_group_ts)
        latest_ts = self.service.chat_archive.group_latest_ts(group_id)
        if latest_ts is None:
            if not cfg.idle_consolidation_enabled:
                return FunnelDecision(
                    group_id=group_id,
                    eligible=False,
                    reason="no_messages",
                    last_run_at=last_run_at,
                    can_write_memory=can_memory,
                    can_write_profiles=can_profiles,
                )
        elif (ts - latest_ts) < cfg.idle_minutes * 60.0:
            return FunnelDecision(
                group_id=group_id,
                eligible=False,
                reason="group_active",
                last_run_at=last_run_at,
                can_write_memory=can_memory,
                can_write_profiles=can_profiles,
            )

        # Step 6: Atomic read_group_head + zero-write-lock fast-path sync_archive_uuid
        #         + O(max_scan_messages) tail meaningful-message count (no skipped_older)
        current_uuid, current_max_id = self.service.chat_archive.read_group_head(group_id)
        if not current_uuid:
            return FunnelDecision(
                group_id=group_id,
                eligible=False,
                reason="archive_unavailable",
                last_run_at=last_run_at,
                can_write_memory=can_memory,
                can_write_profiles=can_profiles,
            )
        synced = store.sync_archive_uuid(group_id, current_uuid, current_max_id, now=ts)
        effective_floor = (
            max(int(synced["last_archive_id"]), int(synced["cleared_before_archive_id"]))
            if synced is not None
            else 0
        )
        tail_rows = self.service.chat_archive.fetch_incremental_window(
            group_id,
            effective_floor,
            limit=cfg.max_scan_messages,
            include_recalled=False,
            max_row_id=current_max_id,
        )
        bot_self_id = self.service.get_bot_self_id()
        valid_count = sum(
            1 for row in tail_rows if is_meaningful_human_message(row, bot_self_id=bot_self_id)
        )
        min_needed = min(cfg.min_new_messages, cfg.max_scan_messages)
        if valid_count < min_needed and not cfg.idle_consolidation_enabled:
            return FunnelDecision(
                group_id=group_id,
                eligible=False,
                reason="below_min_new_messages",
                valid_new_messages=valid_count,
                last_run_at=last_run_at,
                can_write_memory=can_memory,
                can_write_profiles=can_profiles,
                archive_uuid=current_uuid,
                snapshot_max_id=current_max_id,
            )

        return FunnelDecision(
            group_id=group_id,
            eligible=True,
            reason="ready",
            valid_new_messages=valid_count,
            last_run_at=last_run_at,
            can_write_memory=can_memory,
            can_write_profiles=can_profiles,
            archive_uuid=current_uuid,
            snapshot_max_id=current_max_id,
        )

    async def tick(self) -> dict[str, Any]:
        """Run one scheduler scan tick across all candidate groups."""
        now = self._now_fn()
        cleanup = await asyncio.to_thread(self._maybe_daily_cleanup, now)

        # Step 1: Global runtime & SubAgent master gate
        config = self.service.config
        if self._shutting_down:
            return {"dispatched": [], "skipped": "shutting_down", "cleanup": cleanup}
        if not config.is_available:
            return {"dispatched": [], "skipped": "llm_unavailable", "cleanup": cleanup}
        if not config.subagents.enabled:
            return {"dispatched": [], "skipped": "subagents_disabled", "cleanup": cleanup}
        role_cfg = config.subagents.roles.get(AUTO_DREAM_ROLE_ID)
        if role_cfg is not None and not role_cfg.enabled:
            return {"dispatched": [], "skipped": "role_disabled", "cleanup": cleanup}

        # Global daily quota & concurrency pool check before scanning groups
        today_bj = beijing_date_str(now)
        cfg = config.auto_dream
        global_used = await asyncio.to_thread(self._global_daily_runs, today_bj)
        global_remaining = max(0, cfg.max_global_runs_per_day - global_used)
        if global_remaining <= 0:
            return {"dispatched": [], "skipped": "global_daily_quota", "cleanup": cleanup}

        resolved_budget = resolve_subagent_budget(config, AUTO_DREAM_SPEC)
        pool = self.service.subagent_runner.pool
        free_slots = min(
            resolved_budget.max_concurrent_global - pool.active_count(AUTO_DREAM_ROLE_ID),
            resolved_budget.total_concurrent_global - pool.active_count(),
        )
        if free_slots <= 0:
            return {"dispatched": [], "skipped": "concurrency_full", "cleanup": cleanup}

        # Step 2: Candidate discovery
        candidates = await asyncio.to_thread(self.collect_candidate_groups)
        if not candidates:
            return {"dispatched": [], "evaluated": 0, "cleanup": cleanup}

        # Steps 3-6: Per-group zero-cost funnel
        eligible: list[FunnelDecision] = []
        for gid in candidates:
            if self._shutting_down:
                break
            decision = await asyncio.to_thread(self.evaluate_group, gid, now=now)
            if decision.eligible:
                eligible.append(decision)

        # Step 8: Starvation-free fair ordering (last_run_at ASC, then group_id ASC)
        eligible.sort(key=lambda d: (d.last_run_at, d.group_id))
        dispatch_limit = min(free_slots, global_remaining)
        dispatched: list[str] = []

        for decision in eligible[:dispatch_limit]:
            if self._shutting_down:
                break
            task = asyncio.create_task(
                self.service.run_group_once(
                    decision.group_id,
                    trigger_kind="scheduled",
                    dry_run=False,
                ),
                name=f"quickquip-auto-dream-sched-{decision.group_id}",
            )
            self._active_tasks.add(task)
            task.add_done_callback(self._active_tasks.discard)
            dispatched.append(decision.group_id)

        return {
            "dispatched": dispatched,
            "evaluated": len(candidates),
            "eligible": len(eligible),
            "cleanup": cleanup,
        }

    async def shutdown(self, *, timeout: float | None = 3.0) -> None:
        """Stop dispatching and cancel/drain all active scheduled and manual run tasks."""
        self._shutting_down = True
        tasks = list(self._active_tasks)
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            waiter = asyncio.gather(*tasks, return_exceptions=True)
            if timeout is None:
                await waiter
            else:
                try:
                    await asyncio.wait_for(waiter, timeout=timeout)
                except asyncio.TimeoutError:
                    remaining = sum(1 for task in tasks if not task.done())
                    logger.warning(
                        "AutoDreamScheduler shutdown timed out with %d active task(s)",
                        remaining,
                    )
        await self.service.shutdown(timeout=timeout)


__all__ = ["AutoDreamScheduler"]
