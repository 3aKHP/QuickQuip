"""AutoDreamService: single-group consolidation orchestration, role refresh & manual dispatch."""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from datetime import datetime
import logging
import secrets
import threading
import time
from typing import Any, Literal
from zoneinfo import ZoneInfo

from quickquip.chat.archive import ChatArchive
from quickquip.chat.config import BEIJING_TIMEZONE
from quickquip.chat.history_query import HistoryQueryService
from quickquip.common.sensitive_filter import (
    SCRUB_PLACEHOLDER,
    SensitiveFilter,
    get_filter as get_sensitive_filter,
)
from quickquip.llm.auto_dream.config import (
    AUTO_DREAM_RANGES,
    AUTO_DREAM_ROLE_ID,
    PROMPT_MAX_ACTIVE_MEMBERS,
    RETRY_BACKOFF_BASE_SECONDS,
    RETRY_BACKOFF_CAP_SECONDS,
    ROLE_SYNC_REFRESH_SECONDS,
    ROLE_SYNC_STALE_FAIL_CLOSED_SECONDS,
)
from quickquip.llm.auto_dream.evidence import EvidenceResolver
from quickquip.llm.auto_dream.ledger import AutoDreamRunLedger
from quickquip.llm.auto_dream.models import ManualRunStartResult
from quickquip.llm.auto_dream.prompt import (
    build_auto_dream_system_prompt,
    build_auto_dream_user_prompt,
)
from quickquip.llm.auto_dream.revert import revert_run
from quickquip.llm.auto_dream.toolset import (
    AutoDreamToolset,
    AutoDreamToolsetDeps,
)
from quickquip.llm.config import LLMConfig
from quickquip.llm.provider import build_provider_client
from quickquip.llm.session import ParentCancelled
from quickquip.llm.store import LLMStore
from quickquip.llm.subagents.definition import AUTO_DREAM_SPEC
from quickquip.llm.subagents.runner import SubAgentRunner, resolve_subagent_budget
from quickquip.profiles.models import EffectiveMember
from quickquip.profiles.permissions import ProfileActor, ProfileStickyLevel
from quickquip.profiles.sanitize import neutralize_profile_text
from quickquip.profiles.service import ProfileService

logger = logging.getLogger(__name__)
_BEIJING_TZ = ZoneInfo(BEIJING_TIMEZONE)

RoleRosterFetcher = Callable[
    [str],
    Awaitable[tuple[Collection[str], Collection[str], str] | None],
]


def is_valid_group_scope(group_id: int | str) -> bool:
    """Strictly allow numeric group IDs only; reject ``private:*`` and non-digits."""
    gid = str(group_id or "").strip()
    return bool(gid) and gid.isascii() and gid.isdigit()


def beijing_date_str(ts: float) -> str:
    return datetime.fromtimestamp(float(ts), tz=_BEIJING_TZ).strftime("%Y-%m-%d")


def generate_run_id() -> str:
    return f"dr_{secrets.token_hex(12)}"


def _sanitize_summary(text: str, sensitive: SensitiveFilter | None) -> str:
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


class AutoDreamService:
    """Single-group orchestration, role roster sync, and non-blocking manual run launcher."""

    def __init__(
        self,
        *,
        get_config: Callable[[], LLMConfig],
        get_store: Callable[[], LLMStore | None],
        chat_archive: ChatArchive,
        history_query: HistoryQueryService,
        subagent_runner: SubAgentRunner,
        get_profile_service: Callable[[], ProfileService | None] | None = None,
        get_memory_enabled: Callable[[str], bool] | None = None,
        get_identity_index: Callable[[str], Any] | None = None,
        recall_checker: Any = None,
        sensitive_filter: SensitiveFilter | None = None,
        role_roster_fetcher: RoleRosterFetcher | None = None,
        boot_id: str = "",
        build_provider_client_fn: Callable[..., Any] = build_provider_client,
        now_fn: Callable[[], float] = time.time,
    ) -> None:
        self._get_config = get_config
        self._get_store = get_store
        self.chat_archive = chat_archive
        self.history_query = history_query
        self.subagent_runner = subagent_runner
        self._get_profile_service = get_profile_service
        self._get_memory_enabled = get_memory_enabled
        self._get_identity_index = get_identity_index
        self.recall_checker = recall_checker
        self.sensitive_filter = sensitive_filter
        self._role_roster_fetcher = role_roster_fetcher
        self.boot_id = str(boot_id or "")
        self._build_provider_client_fn = build_provider_client_fn
        self._now_fn = now_fn

        self._lock = threading.Lock()
        self._running_groups: set[str] = set()
        self._managed_tasks: set[asyncio.Task[Any]] = set()
        self._shutting_down = False

    def set_role_roster_fetcher(self, fetcher: RoleRosterFetcher | None) -> None:
        """Bind or replace the async group role roster fetcher (injected by adapter layer)."""
        self._role_roster_fetcher = fetcher

    # ── Introspection & Policy Helpers ───────────────────────────────────────

    @property
    def config(self) -> LLMConfig:
        return self._get_config()

    @property
    def store(self) -> LLMStore | None:
        return self._get_store()

    @property
    def profile_service(self) -> ProfileService | None:
        return self._get_profile_service() if self._get_profile_service is not None else None

    def is_group_running(self, group_id: int | str) -> bool:
        gid = str(group_id).strip()
        with self._lock:
            if gid in self._running_groups:
                return True
        store = self.store
        if store is not None and not store._unavailable:
            return store.has_running_auto_dream_run(gid)
        return False

    def _try_claim_group(self, group_id: str) -> bool:
        with self._lock:
            if self._shutting_down or group_id in self._running_groups:
                return False
            self._running_groups.add(group_id)
            return True

    def _release_group(self, group_id: str) -> None:
        with self._lock:
            self._running_groups.discard(group_id)

    def _has_global_concurrency_slot(self, config: LLMConfig) -> bool:
        resolved = resolve_subagent_budget(config, AUTO_DREAM_SPEC)
        pool = self.subagent_runner.pool
        if pool.active_count(AUTO_DREAM_ROLE_ID) >= resolved.max_concurrent_global:
            return False
        if pool.active_count() >= resolved.total_concurrent_global:
            return False
        return True

    def resolve_group_enabled(self, group_id: int | str) -> tuple[bool, bool | None]:
        """Return ``(effective_enabled, explicit_group_flag)``."""
        if not is_valid_group_scope(group_id):
            return False, None
        gid = str(group_id).strip()
        store = self.store
        explicit = store.get_auto_dream_group_flag(gid) if store is not None else None
        effective = bool(self.config.auto_dream.enabled) if explicit is None else bool(explicit)
        return effective, explicit

    def resolve_write_domains(self, group_id: int | str) -> tuple[bool, bool]:
        """Return ``(can_write_memory, can_write_profiles)`` for ``group_id``."""
        if not is_valid_group_scope(group_id):
            return False, False
        gid = str(group_id).strip()
        cfg = self.config
        if self._get_memory_enabled is not None:
            can_memory = bool(self._get_memory_enabled(gid))
        else:
            can_memory = bool(cfg.runtime.memory_enabled)
        psvc = self.profile_service
        if psvc is None:
            can_profiles = False
        else:
            flags = psvc.resolve_effective_flags(gid, cfg.member_profiles)
            can_profiles = bool(flags.enabled and flags.archivist_write_enabled)
        return can_memory, can_profiles

    def get_bot_self_id(self) -> str:
        psvc = self.profile_service
        if psvc is not None:
            try:
                return psvc._bot_self_id()
            except Exception:
                pass
        return ""

    # ── Role Roster 6h Refresh & >7d/Unsynced Fail-Closed (§4.2) ─────────────

    async def _ensure_group_roles_fresh(self, group_id: str, now: float) -> bool:
        """Refresh group role roster if stale (>6h); return True if Fail-Closed (>7d/unsynced)."""
        psvc = self.profile_service
        if psvc is None:
            return True
        try:
            synced_at = await asyncio.to_thread(psvc.store.get_group_role_sync_time, group_id)
        except Exception:
            synced_at = None

        needs_refresh = (
            synced_at is None or (now - synced_at) >= ROLE_SYNC_REFRESH_SECONDS
        )
        if needs_refresh and self._role_roster_fetcher is not None:
            try:
                fetched = await self._role_roster_fetcher(group_id)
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
                        psvc.store.replace_group_roles,
                        group_id,
                        owners,
                        admins,
                        source="api_refresh",
                        now=now,
                    )
                    if bot_self_id:
                        await asyncio.to_thread(psvc.store.set_bot_self_id, bot_self_id)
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

    # ── Active Member Selection for Prompt ───────────────────────────────────

    def _select_active_members(
        self,
        group_id: str,
        window_rows: Sequence[Mapping[str, Any]],
        *,
        force_self_authored_for_all: bool,
    ) -> list[tuple[EffectiveMember, str, bool]]:
        psvc = self.profile_service
        if psvc is None:
            return []
        all_members = psvc.list_members(group_id, include_hidden=False)
        if not all_members:
            return []

        scores: Counter[str] = Counter()
        by_qq: dict[str, EffectiveMember] = {}
        for m in all_members:
            for qq in m.qq_ids:
                by_qq[qq] = m

        for row in window_rows:
            uid = str(row.get("user_id") or "").strip()
            if uid and uid in by_qq:
                scores[by_qq[uid].member_id] += 3
            text = str(row.get("text") or "")
            if not text:
                continue
            folded = text.casefold()
            for m in all_members:
                if m.canonical_name and m.canonical_name.casefold() in folded:
                    scores[m.member_id] += 1
                    continue
                if any(a and a.casefold() in folded for a in m.aliases):
                    scores[m.member_id] += 1

        ranked = sorted(
            all_members,
            key=lambda m: (-scores.get(m.member_id, 0), m.member_id),
        )
        # Prioritize active/mentioned members; if window is empty, include up to Top 25 anyway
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
            editable, _ = psvc.get_editable_fields(
                group_id, member.member_id, actor, config=self.config.member_profiles
            )
            if not editable:
                label = "受保护只读"
                self_req = False
            else:
                self_req = force_self_authored_for_all or psvc.is_self_authored_required(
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

    # ── Single-Group Execution ───────────────────────────────────────────────

    async def run_group_once(
        self,
        group_id: int | str,
        *,
        trigger_kind: Literal["scheduled", "manual"] = "manual",
        dry_run: bool = False,
        rescan_tail: bool = False,
        max_scan_messages: int | None = None,
        run_id: str | None = None,
        _already_claimed: bool = False,
        _run_row_created: bool = False,
    ) -> dict[str, Any]:
        """Execute one complete auto-dream consolidation run for ``group_id``."""
        if not is_valid_group_scope(group_id):
            return {"ok": False, "status": "invalid_scope", "message": "仅支持纯数字群聊作用域"}
        gid = str(group_id).strip()
        config = self.config
        store = self.store
        if store is None or store._unavailable:
            return {"ok": False, "status": "failed", "error_code": "storage_unavailable"}
        if not config.is_available:
            return {"ok": False, "status": "failed", "error_code": "llm_unavailable"}
        if not config.subagents.enabled:
            return {"ok": False, "status": "failed", "error_code": "subagents_disabled"}
        role_cfg = config.subagents.roles.get(AUTO_DREAM_ROLE_ID)
        if role_cfg is not None and not role_cfg.enabled:
            return {"ok": False, "status": "failed", "error_code": "role_disabled"}

        can_write_memory, can_write_profiles = self.resolve_write_domains(gid)
        if not can_write_memory and not can_write_profiles:
            return {
                "ok": False,
                "status": "disabled",
                "message": "本群记忆与成员档案写侧均已关闭",
            }

        claimed_here = False
        if not _already_claimed:
            if not self._has_global_concurrency_slot(config):
                return {"ok": False, "status": "busy", "error_code": "busy"}
            if store.has_running_auto_dream_run(gid) or not self._try_claim_group(gid):
                return {"ok": False, "status": "busy", "error_code": "busy"}
            claimed_here = True

        effective_run_id = run_id or generate_run_id()
        now = self._now_fn()
        effective_rescan = bool(rescan_tail and trigger_kind == "manual")
        min_scan, max_scan = AUTO_DREAM_RANGES["max_scan_messages"]
        scan_limit = max(
            min_scan,
            min(
                int(
                    max_scan_messages
                    if max_scan_messages is not None
                    else config.auto_dream.max_scan_messages
                ),
                max_scan,
            ),
        )
        run_created = _run_row_created
        initial_archive_uuid = ""
        initial_cleared = 0
        cursor_start_id = 0
        cursor_end_id = 0
        scanned_messages = 0
        skipped_older = 0

        try:
            current_uuid, snapshot_max_id = await asyncio.to_thread(
                self.chat_archive.read_group_head, gid
            )
            state = await asyncio.to_thread(
                store.sync_archive_uuid, gid, current_uuid, snapshot_max_id, now=now
            )
            initial_archive_uuid = current_uuid
            initial_cleared = int(state["cleared_before_archive_id"]) if state else 0
            last_archive_id = int(state["last_archive_id"]) if state else 0

            effective_floor_id = (
                initial_cleared if effective_rescan else max(last_archive_id, initial_cleared)
            )
            cursor_start_id = effective_floor_id
            cursor_end_id = max(effective_floor_id, snapshot_max_id)

            window_rows = await asyncio.to_thread(
                self.chat_archive.fetch_incremental_window,
                gid,
                effective_floor_id,
                limit=scan_limit,
                include_recalled=False,
                max_row_id=snapshot_max_id,
            )
            scanned_messages = len(window_rows)
            if scanned_messages >= scan_limit and window_rows:
                window_min_id = int(window_rows[0]["row_id"])
                skipped_older = await asyncio.to_thread(
                    self.chat_archive.count_rows_in_id_range,
                    gid,
                    effective_floor_id,
                    window_min_id,
                )

            if not run_created:
                await asyncio.to_thread(
                    store.create_auto_dream_run,
                    run_id=effective_run_id,
                    group_id=gid,
                    trigger_kind=trigger_kind,
                    dry_run=dry_run,
                    cursor_start_id=cursor_start_id,
                    cursor_end_id=cursor_end_id,
                    boot_id=self.boot_id,
                    started_at=now,
                )
                run_created = True

            await asyncio.to_thread(
                store.update_auto_dream_run,
                effective_run_id,
                cursor_start_id=cursor_start_id,
                cursor_end_id=cursor_end_id,
                scanned_messages=scanned_messages,
                skipped_older=skipped_older,
            )

            force_self_authored_for_all = False
            if can_write_profiles:
                force_self_authored_for_all = await self._ensure_group_roles_fresh(gid, now)

            bot_self_id = self.get_bot_self_id()
            memories: list[dict[str, Any]] = []
            tombstones: list[dict[str, Any]] = []
            if can_write_memory:
                memories = await asyncio.to_thread(store.list_memories, gid, limit=None)
                if config.auto_dream.tombstone_prompt_limit > 0:
                    tombstones = await asyncio.to_thread(
                        store.list_active_tombstones,
                        gid,
                        limit=config.auto_dream.tombstone_prompt_limit,
                        now=now,
                    )

            active_members = (
                await asyncio.to_thread(
                    self._select_active_members,
                    gid,
                    window_rows,
                    force_self_authored_for_all=force_self_authored_for_all,
                )
                if can_write_profiles
                else []
            )

            identity_index = (
                self._get_identity_index(gid)
                if self._get_identity_index is not None
                else store.identity_repository.snapshot(gid).index
            )

            resolver = EvidenceResolver(
                group_id=gid,
                chat_archive=self.chat_archive,
                history_query=self.history_query,
                cleared_before_archive_id=initial_cleared,
                initial_archive_uuid=initial_archive_uuid,
                bot_self_id=bot_self_id,
                recall_checker=self.recall_checker,
            )
            ledger = AutoDreamRunLedger(
                run_id=effective_run_id,
                group_id=gid,
                store=store,
                dry_run=dry_run,
                now_fn=self._now_fn,
            )
            toolset = AutoDreamToolset(
                AutoDreamToolsetDeps(
                    group_id=gid,
                    store=store,
                    chat_archive=self.chat_archive,
                    history_query=self.history_query,
                    evidence_resolver=resolver,
                    ledger=ledger,
                    initial_archive_uuid=initial_archive_uuid,
                    initial_cleared_before_archive_id=initial_cleared,
                    can_write_memory=can_write_memory,
                    can_write_profiles=can_write_profiles,
                    memory_capacity=config.runtime.memory_max_items_per_group,
                    profile_service=self.profile_service,
                    profiles_config=config.member_profiles,
                    recall_checker=self.recall_checker,
                    sensitive_filter=self.sensitive_filter,
                    dry_run=dry_run,
                    force_self_authored_for_all=force_self_authored_for_all,
                    now_fn=self._now_fn,
                )
            )
            tool_registry = toolset.build_registry()

            system_prompt = build_auto_dream_system_prompt(
                group_id=gid,
                can_write_memory=can_write_memory,
                can_write_profiles=can_write_profiles,
                dry_run=dry_run,
                force_self_authored_for_all=force_self_authored_for_all,
            )
            user_prompt = build_auto_dream_user_prompt(
                group_id=gid,
                window_rows=window_rows,
                history_query=self.history_query,
                identity_index=identity_index,
                bot_self_id=bot_self_id,
                memories=memories,
                can_write_memory=can_write_memory,
                active_members=active_members,
                can_write_profiles=can_write_profiles,
                tombstones=tombstones,
                tombstone_prompt_limit=config.auto_dream.tombstone_prompt_limit,
                skipped_older=skipped_older,
                dry_run=dry_run,
                sensitive_filter=self.sensitive_filter,
            )

            def _fence_check() -> None:
                cur_state = store.get_auto_dream_state(gid)
                cur_uuid = str(cur_state["archive_uuid"] or "").strip() if cur_state else ""
                cur_cleared = int(cur_state["cleared_before_archive_id"] or 0) if cur_state else 0
                if initial_archive_uuid and cur_uuid != initial_archive_uuid:
                    raise ParentCancelled("auto_dream_archive_uuid_changed")
                if cur_cleared != initial_cleared:
                    raise ParentCancelled("auto_dream_cleared_watermark_advanced")
                disk_uuid = self.chat_archive.read_archive_uuid()
                if initial_archive_uuid and disk_uuid != initial_archive_uuid:
                    raise ParentCancelled("auto_dream_disk_archive_uuid_changed")

            sub_result = await self.subagent_runner.run(
                config=config,
                spec=AUTO_DREAM_SPEC,
                scope_key=gid,
                run_id=effective_run_id,
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                tool_registry=tool_registry,
                parent_cancel_check=_fence_check,
                build_provider_client_fn=self._build_provider_client_fn,
            )

            finished_at = self._now_fn()
            final_status = sub_result.status
            if final_status == "busy":
                final_status = "cancelled"
            summary = _sanitize_summary(sub_result.text, self.sensitive_filter)
            counts = ledger.counts_dict()

            await asyncio.to_thread(
                store.update_auto_dream_run,
                effective_run_id,
                status=final_status,
                model_calls=sub_result.model_calls,
                tool_calls=sub_result.tool_calls,
                total_tokens=sub_result.total_tokens,
                summary_text=summary,
                error_code=sub_result.error_code,
                error_message="",
                finished_at=finished_at,
                **counts,
            )

            await asyncio.to_thread(
                self._advance_state_after_run,
                store=store,
                group_id=gid,
                run_id=effective_run_id,
                trigger_kind=trigger_kind,
                dry_run=dry_run,
                final_status=final_status,
                initial_archive_uuid=initial_archive_uuid,
                cursor_end_id=cursor_end_id,
                finished_at=finished_at,
            )

            return {
                "ok": final_status in ("completed", "partial"),
                "run_id": effective_run_id,
                "group_id": gid,
                "trigger_kind": trigger_kind,
                "dry_run": dry_run,
                "status": final_status,
                "error_code": sub_result.error_code,
                "scanned_messages": scanned_messages,
                "skipped_older": skipped_older,
                "summary_text": summary,
                **counts,
            }
        except asyncio.CancelledError:
            if run_created:
                try:
                    store.update_auto_dream_run(
                        effective_run_id,
                        status="cancelled",
                        error_code="cancelled",
                        finished_at=self._now_fn(),
                    )
                except Exception:
                    pass
            raise
        except Exception as exc:
            logger.exception("auto_dream: unexpected error for group=%s", gid)
            finished_at = self._now_fn()
            if run_created:
                try:
                    store.update_auto_dream_run(
                        effective_run_id,
                        status="failed",
                        error_code="internal_error",
                        error_message=type(exc).__name__,
                        finished_at=finished_at,
                    )
                    self._advance_state_after_run(
                        store=store,
                        group_id=gid,
                        run_id=effective_run_id,
                        trigger_kind=trigger_kind,
                        dry_run=dry_run,
                        final_status="failed",
                        initial_archive_uuid=initial_archive_uuid,
                        cursor_end_id=cursor_end_id,
                        finished_at=finished_at,
                    )
                except Exception:
                    pass
            return {
                "ok": False,
                "run_id": effective_run_id,
                "group_id": gid,
                "status": "failed",
                "error_code": "internal_error",
            }
        finally:
            if claimed_here or _already_claimed:
                self._release_group(gid)

    def _advance_state_after_run(
        self,
        *,
        store: LLMStore,
        group_id: str,
        run_id: str,
        trigger_kind: str,
        dry_run: bool,
        final_status: str,
        initial_archive_uuid: str,
        cursor_end_id: int,
        finished_at: float,
    ) -> None:
        if dry_run:
            # dry_run never advances cursor, last_run_at, or daily quota (design-spec §4.3 step 4).
            return
        state = store.get_auto_dream_state(group_id) or {}
        state_uuid = str(state.get("archive_uuid") or "").strip()
        disk_uuid = self.chat_archive.read_archive_uuid()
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
        else:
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

    # ── Non-Blocking Manual Run Dispatch (§8.2) ──────────────────────────────

    def start_manual_run(
        self,
        group_id: int | str,
        *,
        dry_run: bool = False,
        rescan_tail: bool = False,
        max_scan_messages: int | None = None,
    ) -> ManualRunStartResult:
        """Immediately register a manual Run and dispatch a managed background Task."""
        if not is_valid_group_scope(group_id):
            return ManualRunStartResult(
                ok=False,
                status="invalid_scope",
                message="仅支持纯数字群聊作用域，不支持私聊",
            )
        gid = str(group_id).strip()
        config = self.config
        store = self.store
        if store is None or store._unavailable:
            return ManualRunStartResult(ok=False, status="disabled", message="LLM 存储不可用")
        if not config.is_available or not config.subagents.enabled:
            return ManualRunStartResult(
                ok=False, status="disabled", message="LLM 或 SubAgent 运行时未启用"
            )
        role_cfg = config.subagents.roles.get(AUTO_DREAM_ROLE_ID)
        if role_cfg is not None and not role_cfg.enabled:
            return ManualRunStartResult(
                ok=False, status="disabled", message="auto_dream 角色已禁用"
            )

        can_memory, can_profiles = self.resolve_write_domains(gid)
        if not can_memory and not can_profiles:
            return ManualRunStartResult(
                ok=False,
                status="disabled",
                message="本群记忆与成员档案写侧均已关闭，无法执行后台整理",
            )

        if not self._has_global_concurrency_slot(config):
            return ManualRunStartResult(
                ok=False,
                status="busy",
                message="后台整理并发池已满，请稍后再试",
            )
        if store.has_running_auto_dream_run(gid) or not self._try_claim_group(gid):
            return ManualRunStartResult(
                ok=False,
                status="busy",
                message="本群已有进行中的整理任务",
            )

        run_id = generate_run_id()
        now = self._now_fn()
        try:
            current_uuid, snapshot_max_id = self.chat_archive.read_group_head(gid)
            store.sync_archive_uuid(gid, current_uuid, snapshot_max_id, now=now)
            store.create_auto_dream_run(
                run_id=run_id,
                group_id=gid,
                trigger_kind="manual",
                dry_run=dry_run,
                boot_id=self.boot_id,
                started_at=now,
            )
            task = asyncio.create_task(
                self.run_group_once(
                    gid,
                    trigger_kind="manual",
                    dry_run=dry_run,
                    rescan_tail=rescan_tail,
                    max_scan_messages=max_scan_messages,
                    run_id=run_id,
                    _already_claimed=True,
                    _run_row_created=True,
                ),
                name=f"quickquip-auto-dream-manual-{gid}",
            )
        except Exception:
            self._release_group(gid)
            raise

        self._managed_tasks.add(task)
        task.add_done_callback(self._managed_tasks.discard)
        return ManualRunStartResult(
            ok=True,
            status="started",
            run_id=run_id,
            task=task,
        )

    def revert_run(
        self,
        run_id: str,
        *,
        actor_label: str = "admin",
        before_commit_check: Callable[[], None] | None = None,
    ):
        store = self.store
        if store is None or store._unavailable:
            raise RuntimeError("LLMStore 数据库不可用")
        return revert_run(
            run_id,
            store=store,
            profile_service=self.profile_service,
            recall_checker=self.recall_checker,
            actor_label=actor_label,
            before_commit_check=before_commit_check,
            now=self._now_fn(),
        )

    async def shutdown(self, *, timeout: float | None = 3.0) -> None:
        """Stop accepting new runs and cancel/drain managed background run tasks."""
        with self._lock:
            self._shutting_down = True
        tasks = list(self._managed_tasks)
        if not tasks:
            return
        for task in tasks:
            if not task.done():
                task.cancel()
        waiter = asyncio.gather(*tasks, return_exceptions=True)
        if timeout is None:
            await waiter
            return
        try:
            await asyncio.wait_for(waiter, timeout=timeout)
        except asyncio.TimeoutError:
            remaining = sum(1 for task in tasks if not task.done())
            logger.warning(
                "AutoDreamService shutdown timed out with %d active task(s)", remaining
            )


__all__ = [
    "AutoDreamService",
    "RoleRosterFetcher",
    "beijing_date_str",
    "generate_run_id",
    "is_valid_group_scope",
]
