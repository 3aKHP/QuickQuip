"""AutoDreamService: single-group consolidation orchestration and manual run dispatch."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import logging
import secrets
import threading
import time
from typing import Any, Literal

from quickquip.chat.archive import ChatArchive
from quickquip.chat.history_query import HistoryQueryService
from quickquip.common.sensitive_filter import SensitiveFilter
from quickquip.llm.auto_dream.config import (
    AUTO_DREAM_RANGES,
    AUTO_DREAM_ROLE_ID,
)
from quickquip.llm.auto_dream.context_builder import (
    AutoDreamRunContext,
    RoleRosterFetcher,
    advance_state_after_run,
    beijing_date_str,
    prepare_run_context,
    sanitize_summary,
)
from quickquip.llm.auto_dream.evidence import EvidenceResolver
from quickquip.llm.auto_dream.fence import assert_auto_dream_fence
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
from quickquip.llm.store import LLMStore
from quickquip.llm.subagents.definition import AUTO_DREAM_SPEC
from quickquip.llm.subagents.runner import SubAgentRunner, resolve_subagent_budget
from quickquip.profiles.service import ProfileService

logger = logging.getLogger(__name__)


def is_valid_group_scope(group_id: int | str) -> bool:
    """Strictly allow numeric group IDs only; reject ``private:*`` and non-digits."""
    gid = str(group_id or "").strip()
    return bool(gid) and gid.isascii() and gid.isdigit()


def resolve_auto_dream_write_domains(
    cfg: LLMConfig,
    group_id: int | str,
    *,
    memory_enabled: bool,
    profile_service: ProfileService | None,
) -> tuple[bool, bool]:
    """Single source of truth for auto-dream dual-domain write gating.

    Fail-closed: when ``profile_service`` is ``None`` or ``group_id`` is not a
    numeric group scope, ``can_write_profiles`` is always ``False``.
    """
    if not is_valid_group_scope(group_id):
        return False, False
    gid = str(group_id).strip()
    can_memory = bool(memory_enabled)
    if profile_service is None:
        can_profiles = False
    else:
        flags = profile_service.resolve_effective_flags(gid, cfg.member_profiles)
        can_profiles = bool(flags.enabled and flags.archivist_write_enabled)
    return can_memory, can_profiles


def generate_run_id() -> str:
    return f"dr_{secrets.token_hex(12)}"


class AutoDreamService:
    """Single-group orchestration and non-blocking manual run launcher."""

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
            memory_enabled = bool(self._get_memory_enabled(gid))
        else:
            memory_enabled = bool(cfg.runtime.memory_enabled)
        return resolve_auto_dream_write_domains(
            cfg,
            gid,
            memory_enabled=memory_enabled,
            profile_service=self.profile_service,
        )

    def get_bot_self_id(self) -> str:
        psvc = self.profile_service
        if psvc is not None:
            try:
                return psvc.bot_self_id()
            except Exception:
                pass
        return ""

    def _validate_run_gate(
        self, group_id: int | str
    ) -> tuple[str, LLMConfig, LLMStore, bool, bool] | dict[str, Any]:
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
        can_memory, can_profiles = self.resolve_write_domains(gid)
        if not can_memory and not can_profiles:
            return {
                "ok": False,
                "status": "disabled",
                "message": "本群记忆与成员档案写侧均已关闭",
            }
        return gid, config, store, can_memory, can_profiles

    def _resolve_scan_limit(self, config: LLMConfig, max_scan_messages: int | None) -> int:
        min_scan, max_scan = AUTO_DREAM_RANGES["max_scan_messages"]
        raw = (
            max_scan_messages
            if max_scan_messages is not None
            else config.auto_dream.max_scan_messages
        )
        return max(min_scan, min(int(raw), max_scan))

    def _build_execution_bundle(
        self,
        *,
        gid: str,
        run_id: str,
        config: LLMConfig,
        store: LLMStore,
        ctx: AutoDreamRunContext,
        can_write_memory: bool,
        can_write_profiles: bool,
        dry_run: bool,
    ) -> tuple[AutoDreamRunLedger, Any, str, str]:
        resolver = EvidenceResolver(
            group_id=gid,
            chat_archive=self.chat_archive,
            history_query=self.history_query,
            cleared_before_archive_id=ctx.fence.initial_cleared_before_archive_id,
            initial_archive_uuid=ctx.fence.initial_archive_uuid,
            bot_self_id=ctx.bot_self_id,
            recall_checker=self.recall_checker,
        )
        ledger = AutoDreamRunLedger(
            run_id=run_id,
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
                initial_archive_uuid=ctx.fence.initial_archive_uuid,
                initial_cleared_before_archive_id=ctx.fence.initial_cleared_before_archive_id,
                can_write_memory=can_write_memory,
                can_write_profiles=can_write_profiles,
                memory_capacity=config.runtime.memory_max_items_per_group,
                profile_service=self.profile_service,
                profiles_config=config.member_profiles,
                recall_checker=self.recall_checker,
                sensitive_filter=self.sensitive_filter,
                dry_run=dry_run,
                force_self_authored_for_all=ctx.force_self_authored_for_all,
                auto_create_members=config.auto_dream.auto_create_members,
                auto_create_max_per_run=config.auto_dream.auto_create_max_per_run,
                unregistered_candidates=ctx.unregistered_candidates,
                now_fn=self._now_fn,
            )
        )
        system_prompt = build_auto_dream_system_prompt(
            group_id=gid,
            can_write_memory=can_write_memory,
            can_write_profiles=can_write_profiles,
            can_create_members=bool(can_write_profiles and config.auto_dream.auto_create_members),
            auto_create_max_per_run=config.auto_dream.auto_create_max_per_run,
            dry_run=dry_run,
            force_self_authored_for_all=ctx.force_self_authored_for_all,
        )
        user_prompt = build_auto_dream_user_prompt(
            group_id=gid,
            window_rows=ctx.window_rows,
            history_query=self.history_query,
            identity_index=ctx.identity_index,
            bot_self_id=ctx.bot_self_id,
            memories=ctx.memories,
            can_write_memory=can_write_memory,
            active_members=ctx.active_members,
            unregistered_candidates=ctx.unregistered_candidates,
            can_write_profiles=can_write_profiles,
            tombstones=ctx.tombstones,
            tombstone_prompt_limit=config.auto_dream.tombstone_prompt_limit,
            skipped_older=ctx.skipped_older,
            dry_run=dry_run,
            sensitive_filter=self.sensitive_filter,
        )
        return ledger, toolset.build_registry(), system_prompt, user_prompt

    async def _ensure_run_row_initialized(
        self,
        *,
        store: LLMStore,
        gid: str,
        run_id: str,
        trigger_kind: str,
        dry_run: bool,
        run_created: bool,
        ctx: AutoDreamRunContext,
        started_at: float,
    ) -> None:
        if not run_created:
            await asyncio.to_thread(
                store.create_auto_dream_run,
                run_id=run_id,
                group_id=gid,
                trigger_kind=trigger_kind,
                dry_run=dry_run,
                cursor_start_id=ctx.cursor_start_id,
                cursor_end_id=ctx.cursor_end_id,
                boot_id=self.boot_id,
                started_at=started_at,
            )
        await asyncio.to_thread(
            store.update_auto_dream_run,
            run_id,
            cursor_start_id=ctx.cursor_start_id,
            cursor_end_id=ctx.cursor_end_id,
            scanned_messages=ctx.scanned_messages,
            skipped_older=ctx.skipped_older,
        )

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
        raw_gid = str(group_id).strip()
        gate = self._validate_run_gate(group_id)
        if isinstance(gate, dict):
            try:
                if _run_row_created and run_id:
                    store_fallback = self._get_store()
                    if store_fallback is not None:
                        try:
                            store_fallback.update_auto_dream_run(
                                run_id,
                                status="failed",
                                error_code=str(gate.get("error_code") or "gate_rejected"),
                                error_message=str(gate.get("error") or ""),
                                finished_at=self._now_fn(),
                            )
                        except Exception:
                            logger.debug(
                                "auto_dream: failed to close pre-created run %s on gate reject",
                                run_id,
                                exc_info=True,
                            )
            finally:
                if _already_claimed:
                    self._release_group(raw_gid)
            return gate
        gid, config, store, can_write_memory, can_write_profiles = gate

        claimed_here = False
        if not _already_claimed:
            if not self._has_global_concurrency_slot(config):
                return {"ok": False, "status": "busy", "error_code": "busy"}
            if store.has_running_auto_dream_run(gid) or not self._try_claim_group(gid):
                return {"ok": False, "status": "busy", "error_code": "busy"}
            claimed_here = True

        effective_run_id = run_id or generate_run_id()
        now = self._now_fn()
        run_created = _run_row_created
        ctx: AutoDreamRunContext | None = None

        try:
            ctx = await prepare_run_context(
                group_id=gid,
                config=config,
                store=store,
                chat_archive=self.chat_archive,
                profile_service=self.profile_service,
                can_write_memory=can_write_memory,
                can_write_profiles=can_write_profiles,
                effective_rescan=bool(rescan_tail and trigger_kind == "manual"),
                scan_limit=self._resolve_scan_limit(config, max_scan_messages),
                bot_self_id=self.get_bot_self_id(),
                role_roster_fetcher=self._role_roster_fetcher,
                get_identity_index=self._get_identity_index,
                now=now,
            )
            await self._ensure_run_row_initialized(
                store=store,
                gid=gid,
                run_id=effective_run_id,
                trigger_kind=trigger_kind,
                dry_run=dry_run,
                run_created=run_created,
                ctx=ctx,
                started_at=now,
            )
            run_created = True
            ledger, tool_registry, system_prompt, user_prompt = self._build_execution_bundle(
                gid=gid,
                run_id=effective_run_id,
                config=config,
                store=store,
                ctx=ctx,
                can_write_memory=can_write_memory,
                can_write_profiles=can_write_profiles,
                dry_run=dry_run,
            )
            fence = ctx.fence
            sub_result = await self.subagent_runner.run(
                config=config,
                spec=AUTO_DREAM_SPEC,
                scope_key=gid,
                run_id=effective_run_id,
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                tool_registry=tool_registry,
                parent_cancel_check=lambda: assert_auto_dream_fence(
                    store, self.chat_archive, fence
                ),
                build_provider_client_fn=self._build_provider_client_fn,
            )
            return await self._finalize_run(
                store=store,
                gid=gid,
                run_id=effective_run_id,
                trigger_kind=trigger_kind,
                dry_run=dry_run,
                ctx=ctx,
                ledger=ledger,
                sub_result=sub_result,
            )
        except asyncio.CancelledError:
            self._mark_run_cancelled(store, effective_run_id, run_created)
            raise
        except Exception as exc:
            return self._handle_run_exception(
                store=store,
                gid=gid,
                run_id=effective_run_id,
                trigger_kind=trigger_kind,
                dry_run=dry_run,
                run_created=run_created,
                ctx=ctx,
                exc=exc,
            )
        finally:
            if claimed_here or _already_claimed:
                self._release_group(gid)

    async def _finalize_run(
        self,
        *,
        store: LLMStore,
        gid: str,
        run_id: str,
        trigger_kind: str,
        dry_run: bool,
        ctx: AutoDreamRunContext,
        ledger: AutoDreamRunLedger,
        sub_result: Any,
    ) -> dict[str, Any]:
        finished_at = self._now_fn()
        final_status = "cancelled" if sub_result.status == "busy" else sub_result.status
        summary = sanitize_summary(sub_result.text, self.sensitive_filter)
        counts = ledger.counts_dict()
        await asyncio.to_thread(
            store.update_auto_dream_run,
            run_id,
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
            advance_state_after_run,
            store=store,
            chat_archive=self.chat_archive,
            group_id=gid,
            run_id=run_id,
            trigger_kind=trigger_kind,
            dry_run=dry_run,
            final_status=final_status,
            initial_archive_uuid=ctx.fence.initial_archive_uuid,
            cursor_end_id=ctx.cursor_end_id,
            finished_at=finished_at,
        )
        return {
            "ok": final_status in ("completed", "partial"),
            "run_id": run_id,
            "group_id": gid,
            "trigger_kind": trigger_kind,
            "dry_run": dry_run,
            "status": final_status,
            "error_code": sub_result.error_code,
            "scanned_messages": ctx.scanned_messages,
            "skipped_older": ctx.skipped_older,
            "summary_text": summary,
            **counts,
        }

    def _mark_run_cancelled(self, store: LLMStore, run_id: str, run_created: bool) -> None:
        if not run_created:
            return
        try:
            store.update_auto_dream_run(
                run_id,
                status="cancelled",
                error_code="cancelled",
                finished_at=self._now_fn(),
            )
        except Exception:
            pass

    def _handle_run_exception(
        self,
        *,
        store: LLMStore,
        gid: str,
        run_id: str,
        trigger_kind: str,
        dry_run: bool,
        run_created: bool,
        ctx: AutoDreamRunContext | None,
        exc: Exception,
    ) -> dict[str, Any]:
        logger.exception("auto_dream: unexpected error for group=%s", gid)
        finished_at = self._now_fn()
        if run_created:
            try:
                store.update_auto_dream_run(
                    run_id,
                    status="failed",
                    error_code="internal_error",
                    error_message=type(exc).__name__,
                    finished_at=finished_at,
                )
                advance_state_after_run(
                    store=store,
                    chat_archive=self.chat_archive,
                    group_id=gid,
                    run_id=run_id,
                    trigger_kind=trigger_kind,
                    dry_run=dry_run,
                    final_status="failed",
                    initial_archive_uuid=ctx.fence.initial_archive_uuid if ctx else "",
                    cursor_end_id=ctx.cursor_end_id if ctx else 0,
                    finished_at=finished_at,
                )
            except Exception:
                pass
        return {
            "ok": False,
            "run_id": run_id,
            "group_id": gid,
            "status": "failed",
            "error_code": "internal_error",
        }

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
    "resolve_auto_dream_write_domains",
]
