"""Thin assembler for the domain-pruned private auto-dream ToolRegistry."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
import time
from typing import Any

from quickquip.chat.archive import ChatArchive
from quickquip.chat.history_query import HistoryQueryService
from quickquip.common.sensitive_filter import SensitiveFilter
from quickquip.llm.auto_dream.config import MAX_DELETES_PER_RUN
from quickquip.llm.auto_dream.evidence import EvidenceResolver
from quickquip.llm.auto_dream.ledger import AutoDreamRunLedger
from quickquip.llm.auto_dream.memory_tools import (
    AutoDreamMemoryToolset,
    AutoDreamMemoryToolsetDeps,
)
from quickquip.llm.auto_dream.profile_tools import (
    AutoDreamProfileToolset,
    AutoDreamProfileToolsetDeps,
)
from quickquip.llm.history_tools import (
    HistoryToolDeps,
    HistoryToolState,
    READ_GROUP_HISTORY_SPEC,
    SEARCH_GROUP_HISTORY_SPEC,
    run_group_history_read,
    run_group_history_search,
)
from quickquip.llm.session import ParentCancelled
from quickquip.llm.store import LLMStore
from quickquip.llm.tool_registry import ToolRegistry
from quickquip.llm.tools import LLMToolSpec, ToolExecutionContext
from quickquip.profiles.config import MemberProfilesConfig
from quickquip.profiles.models import ProfileRecallBlockedError
from quickquip.profiles.service import ProfileService


class _PinnedAutoDreamHistoryQuery:
    """HistoryQueryService proxy unconditionally locking include_recalled=False & min_row_id."""

    def __init__(self, inner: HistoryQueryService, *, min_row_id: int) -> None:
        self._inner = inner
        self._min_row_id = max(0, int(min_row_id or 0))

    def encode_ref(self, row_id: int) -> str:
        return self._inner.encode_ref(row_id)

    def decode_ref(self, ref: str) -> int | None:
        return self._inner.decode_ref(ref)

    def search(self, group_id, session, **kwargs):
        kwargs["include_recalled"] = False
        kwargs["min_row_id"] = self._min_row_id
        return self._inner.search(group_id, session, **kwargs)

    def search_continue(self, group_id, session, **kwargs):
        return self._inner.search_continue(group_id, session, **kwargs)

    def reissue_search_after(self, session, source_state, last_hit):
        return self._inner.reissue_search_after(session, source_state, last_hit)

    def read_anchor(self, group_id, session, **kwargs):
        kwargs["include_recalled"] = False
        kwargs["min_row_id"] = self._min_row_id
        return self._inner.read_anchor(group_id, session, **kwargs)

    def read_range(self, group_id, session, **kwargs):
        kwargs["include_recalled"] = False
        kwargs["min_row_id"] = self._min_row_id
        return self._inner.read_range(group_id, session, **kwargs)

    def read_continue(self, group_id, session, **kwargs):
        kwargs["min_row_id"] = self._min_row_id
        return self._inner.read_continue(group_id, session, **kwargs)

    def reissue_read_newer_after(self, session, source_state, last_message, **kwargs):
        return self._inner.reissue_read_newer_after(
            session, source_state, last_message, **kwargs
        )


@dataclass(frozen=True, slots=True)
class AutoDreamToolsetDeps:
    """Narrow dependencies injected into :class:`AutoDreamToolset`."""

    group_id: str
    store: LLMStore
    chat_archive: ChatArchive
    history_query: HistoryQueryService
    evidence_resolver: EvidenceResolver
    ledger: AutoDreamRunLedger
    initial_archive_uuid: str
    initial_cleared_before_archive_id: int
    can_write_memory: bool
    can_write_profiles: bool
    memory_capacity: int = 1000
    profile_service: ProfileService | None = None
    profiles_config: MemberProfilesConfig | None = None
    recall_checker: Any = None
    sensitive_filter: SensitiveFilter | None = None
    dry_run: bool = False
    force_self_authored_for_all: bool = False
    max_deletes_per_run: int = MAX_DELETES_PER_RUN
    now_fn: Callable[[], float] = time.time


class AutoDreamToolset:
    """Thin coordinator assembling memory, member-profile, and read-only history tools."""

    def __init__(self, deps: AutoDreamToolsetDeps) -> None:
        self.deps = deps
        self._group_id = str(deps.group_id).strip()
        self._history_state = HistoryToolState(direct_budget_tokens=12_000)
        self._pinned_history_query = _PinnedAutoDreamHistoryQuery(
            deps.history_query,
            min_row_id=deps.initial_cleared_before_archive_id,
        )
        self._history_deps = HistoryToolDeps(
            query_service=self._pinned_history_query,  # type: ignore[arg-type]
            is_enabled=lambda _gid: True,
            resolve_speaker=self._resolve_speaker,
            include_recalled=lambda _gid: False,
        )
        self.memory_tools: AutoDreamMemoryToolset | None = (
            AutoDreamMemoryToolset(
                AutoDreamMemoryToolsetDeps(
                    group_id=self._group_id,
                    store=deps.store,
                    chat_archive=deps.chat_archive,
                    evidence_resolver=deps.evidence_resolver,
                    ledger=deps.ledger,
                    initial_archive_uuid=deps.initial_archive_uuid,
                    initial_cleared_before_archive_id=deps.initial_cleared_before_archive_id,
                    memory_capacity=deps.memory_capacity,
                    recall_checker=deps.recall_checker,
                    dry_run=deps.dry_run,
                    max_deletes_per_run=deps.max_deletes_per_run,
                    now_fn=deps.now_fn,
                )
            )
            if deps.can_write_memory
            else None
        )
        self.profile_tools: AutoDreamProfileToolset | None = (
            AutoDreamProfileToolset(
                AutoDreamProfileToolsetDeps(
                    profile_service=deps.profile_service,
                    group_id=self._group_id,
                    evidence_resolver=deps.evidence_resolver,
                    ledger=deps.ledger,
                    assert_write_allowed=self._assert_profile_write_allowed,
                    profiles_config=deps.profiles_config,
                    sensitive_filter=deps.sensitive_filter,
                    dry_run=deps.dry_run,
                    force_self_authored_for_all=deps.force_self_authored_for_all,
                )
            )
            if deps.can_write_profiles and deps.profile_service is not None
            else None
        )

    def _resolve_speaker(self, group_id: int | str, query: str) -> list[str]:
        try:
            snapshot = self.deps.store.identity_repository.snapshot(group_id)
            res = snapshot.resolve_query(query)
            qqs: list[str] = []
            for entry in res.entries:
                for qq in entry.qq_ids:
                    if qq not in qqs:
                        qqs.append(qq)
            for qq in sorted(res.unregistered_qqs):
                if qq not in qqs:
                    qqs.append(qq)
            return qqs
        except Exception:
            return []

    def _assert_profile_write_allowed(self, message_ids: Sequence[str]) -> None:
        """Before-commit fence & recall check inside member_profiles.db BEGIN IMMEDIATE."""
        state = self.deps.store.get_auto_dream_state(self._group_id)
        initial_uuid = self.deps.initial_archive_uuid
        initial_cleared = self.deps.initial_cleared_before_archive_id
        state_uuid = str(state["archive_uuid"] or "").strip() if state is not None else ""
        state_cleared = int(state["cleared_before_archive_id"] or 0) if state is not None else 0
        if initial_uuid and state_uuid != initial_uuid:
            raise ParentCancelled("auto_dream_archive_uuid_changed")
        if state_cleared != initial_cleared:
            raise ParentCancelled("auto_dream_cleared_watermark_advanced")
        disk_uuid = self.deps.chat_archive.read_archive_uuid()
        if initial_uuid and disk_uuid != initial_uuid:
            raise ParentCancelled("auto_dream_disk_archive_uuid_changed")
        if self.deps.recall_checker is not None:
            for raw_mid in message_ids:
                mid = str(raw_mid or "").strip()
                if mid and self.deps.recall_checker.is_recalled(self._group_id, mid):
                    raise ProfileRecallBlockedError(f"消息 {mid} 已撤回，中止成员事实写入")

    async def handle_search_group_history(
        self, args: dict[str, Any], context: ToolExecutionContext
    ) -> str:
        scoped_ctx = replace(
            context,
            group_id=self._group_id,
            chat_scope=self._group_id,
            chat_type="group",
            history=self._history_state,
        )
        return await run_group_history_search(self._history_deps, args, scoped_ctx)

    async def handle_read_group_history(
        self, args: dict[str, Any], context: ToolExecutionContext
    ) -> str:
        scoped_ctx = replace(
            context,
            group_id=self._group_id,
            chat_scope=self._group_id,
            chat_type="group",
            history=self._history_state,
        )
        return await run_group_history_read(self._history_deps, args, scoped_ctx)

    def build_tool_specs(self) -> list[tuple[LLMToolSpec, Any]]:
        """Assemble domain-pruned flat-schema private tools for this auto-dream Run."""
        pairs: list[tuple[LLMToolSpec, Any]] = []
        if self.memory_tools is not None:
            pairs.extend(self.memory_tools.build_tool_specs())
        if self.profile_tools is not None:
            pairs.extend(self.profile_tools.build_tool_specs())
        # Offline read-only history tools are always registered (decoupled from #72 flag).
        pairs.extend([
            (SEARCH_GROUP_HISTORY_SPEC, self.handle_search_group_history),
            (READ_GROUP_HISTORY_SPEC, self.handle_read_group_history),
        ])
        return pairs

    def build_registry(self) -> ToolRegistry:
        registry = ToolRegistry()
        for spec, handler in self.build_tool_specs():
            registry.register(spec, handler, source="auto_dream", category="auto_dream")
        return registry


__all__ = [
    "AutoDreamRunLedger",
    "AutoDreamToolset",
    "AutoDreamToolsetDeps",
]
