"""Private auto-dream toolset with domain pruning, linearized memory tx, and dry-run ledger."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from contextlib import closing
from dataclasses import dataclass, replace
import json
import threading
import time
from typing import Any

from quickquip.chat.archive import ChatArchive
from quickquip.chat.history_query import HistoryQueryService
from quickquip.common.record_content import display, plain, references, render, validate
from quickquip.common.record_storage import save_parts
from quickquip.common.sensitive_filter import SensitiveFilter, scan_and_log
from quickquip.llm.archivist_tools import ArchivistDeps, ArchivistToolset
from quickquip.llm.auto_dream.config import MAX_DELETES_PER_RUN
from quickquip.llm.auto_dream.evidence import EvidenceResolver
from quickquip.llm.auto_dream.models import EvidenceResolutionError, ResolvedEvidence
from quickquip.llm.auto_dream.prompt import is_memory_auto_dream_mutable
from quickquip.llm.history_tools import (
    HistoryToolDeps,
    HistoryToolState,
    READ_GROUP_HISTORY_SPEC,
    SEARCH_GROUP_HISTORY_SPEC,
    run_group_history_read,
    run_group_history_search,
)
from quickquip.llm.memory_content import metadata
from quickquip.llm.memory_envelope import excerpt
from quickquip.llm.session import ParentCancelled
from quickquip.llm.store import LLMStore
from quickquip.llm.store_parts._base import _utc_now
from quickquip.llm.store_parts.auto_dream import (
    decode_evidence_refs,
    encode_evidence_refs,
    single_line_truncate,
    tombstone_sha256,
)
from quickquip.llm.tool_registry import ToolRegistry
from quickquip.llm.tools import LLMToolSpec, ToolExecutionContext
from quickquip.profiles.config import MemberProfilesConfig
from quickquip.profiles.models import ProfileRecallBlockedError
from quickquip.profiles.service import ProfileService

_SEARCH_EXCERPT_TOKENS = 128

_CONTENT_PARTS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "description": "仅含艾特条目；回读 read_memory 结构，只改 text，保留 member 引用。",
    "properties": {
        "version": {"type": "integer", "minimum": 1, "maximum": 1},
        "parts": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "type": {
                        "type": "string",
                        "enum": ["text", "member", "all", "media"],
                    },
                    "text": {"type": "string"},
                    "qq": {"type": "string"},
                    "name": {"type": "string"},
                    "usage": {"type": "string", "enum": ["mention", "identity"]},
                    "media": {
                        "type": "string",
                        "enum": ["image", "record", "video", "face", "forward", "node"],
                    },
                },
                "required": ["type"],
            },
        },
    },
    "required": ["version", "parts"],
}


def _json_dumps(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False)


class AutoDreamRunLedger:
    """Thread-safe sequence allocator, skip counter, and two-step mutation ledger for one Run."""

    def __init__(
        self,
        *,
        run_id: str,
        group_id: str,
        store: LLMStore,
        dry_run: bool = False,
        now_fn: Callable[[], float] = time.time,
    ) -> None:
        self.run_id = str(run_id)
        self.group_id = str(group_id).strip()
        self.store = store
        self.dry_run = bool(dry_run)
        self._now_fn = now_fn
        self._lock = threading.Lock()
        self._seq = 0
        self.memory_created = 0
        self.memory_updated = 0
        self.memory_deleted = 0
        self.fact_created = 0
        self.fact_updated = 0
        self.fact_retired = 0
        self.skipped_conflict = 0
        self.skipped_tombstone = 0
        self.skipped_recalled = 0

    def next_seq(self) -> int:
        with self._lock:
            self._seq += 1
            return self._seq

    def peek_next_seq(self) -> int:
        with self._lock:
            return self._seq + 1

    def record_skip(self, kind: str) -> None:
        with self._lock:
            if kind == "conflict":
                self.skipped_conflict += 1
            elif kind == "tombstone":
                self.skipped_tombstone += 1
            elif kind == "recalled":
                self.skipped_recalled += 1

    def record_memory_committed(self, action: str) -> None:
        with self._lock:
            if action == "create":
                self.memory_created += 1
            elif action == "update":
                self.memory_updated += 1
            elif action == "delete":
                self.memory_deleted += 1

    def record_dry_run_mutation(
        self,
        *,
        target_domain: str,
        action: str,
        target_id: str,
        member_id: str = "",
        before_json: str | None = None,
        after_json: str | None = None,
        evidence_refs: Sequence[str] = (),
        reason: str = "",
    ) -> int:
        seq = self.next_seq()
        mut_id = self.store.create_auto_dream_mutation(
            run_id=self.run_id,
            seq=seq,
            group_id=self.group_id,
            target_domain=target_domain,
            action=action,
            target_id=target_id,
            member_id=member_id,
            before_json=before_json,
            after_json=after_json,
            evidence_refs=evidence_refs,
            reason=reason,
            dry_run=True,
            applied=False,
            created_at=self._now_fn(),
        )
        with self._lock:
            if target_domain == "memory":
                if action == "create":
                    self.memory_created += 1
                elif action == "update":
                    self.memory_updated += 1
                elif action == "delete":
                    self.memory_deleted += 1
            elif target_domain == "member_fact":
                if action == "create":
                    self.fact_created += 1
                elif action == "update":
                    self.fact_updated += 1
                elif action == "retire":
                    self.fact_retired += 1
        return mut_id

    def begin_fact_mutation(
        self,
        *,
        action: str,
        target_id: str,
        member_id: str,
        before_json: str | None,
        evidence_refs: Sequence[str],
        reason: str,
    ) -> int:
        seq = self.next_seq()
        return self.store.create_auto_dream_mutation(
            run_id=self.run_id,
            seq=seq,
            group_id=self.group_id,
            target_domain="member_fact",
            action=action,
            target_id=target_id,
            member_id=member_id,
            before_json=before_json,
            after_json=None,
            evidence_refs=evidence_refs,
            reason=reason,
            dry_run=False,
            applied=False,
            created_at=self._now_fn(),
        )

    def confirm_fact_mutation(
        self,
        mutation_id: int,
        *,
        action: str,
        target_id: str,
        after_json: str,
    ) -> None:
        self.store.confirm_auto_dream_mutation(
            mutation_id,
            target_id=target_id,
            after_json=after_json,
        )
        with self._lock:
            if action == "create":
                self.fact_created += 1
            elif action == "update":
                self.fact_updated += 1
            elif action == "retire":
                self.fact_retired += 1

    def abort_fact_mutation(self, mutation_id: int) -> None:
        try:
            self.store.delete_auto_dream_mutation(mutation_id)
        except Exception:
            pass

    def counts_dict(self) -> dict[str, int]:
        with self._lock:
            return {
                "memory_created": self.memory_created,
                "memory_updated": self.memory_updated,
                "memory_deleted": self.memory_deleted,
                "fact_created": self.fact_created,
                "fact_updated": self.fact_updated,
                "fact_retired": self.fact_retired,
                "skipped_conflict": self.skipped_conflict,
                "skipped_tombstone": self.skipped_tombstone,
                "skipped_recalled": self.skipped_recalled,
            }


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
    """Dynamically domain-pruned private toolset for one auto-dream Run."""

    def __init__(self, deps: AutoDreamToolsetDeps) -> None:
        self.deps = deps
        self._group_id = str(deps.group_id).strip()
        self._delete_count = 0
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
        self._archivist: ArchivistToolset | None = None
        if deps.can_write_profiles and deps.profile_service is not None:
            self._archivist = ArchivistToolset(
                ArchivistDeps(
                    profile_service=deps.profile_service,
                    group_id=self._group_id,
                    writer="auto_dream",
                    assert_write_allowed=self._assert_profile_write_allowed,
                    profiles_config=deps.profiles_config,
                    sensitive_filter=deps.sensitive_filter,
                    evidence_resolver=deps.evidence_resolver,
                    dry_run=deps.dry_run,
                    force_self_authored_for_all=deps.force_self_authored_for_all,
                    mutation_ledger=deps.ledger,
                )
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

    def _check_fence_state(self, state_row: Any) -> None:
        """Verify archive_uuid and cleared_before_archive_id have not shifted."""
        initial_uuid = self.deps.initial_archive_uuid
        initial_cleared = self.deps.initial_cleared_before_archive_id
        state_uuid = str(state_row["archive_uuid"] or "").strip() if state_row is not None else ""
        state_cleared = (
            int(state_row["cleared_before_archive_id"] or 0) if state_row is not None else 0
        )
        if initial_uuid and state_uuid != initial_uuid:
            raise ParentCancelled("auto_dream_archive_uuid_changed")
        if state_cleared != initial_cleared:
            raise ParentCancelled("auto_dream_cleared_watermark_advanced")
        disk_uuid = self.deps.chat_archive.read_archive_uuid()
        if initial_uuid and disk_uuid != initial_uuid:
            raise ParentCancelled("auto_dream_disk_archive_uuid_changed")

    def _assert_profile_write_allowed(self, message_ids: Sequence[str]) -> None:
        """Before-commit fence & recall check inside member_profiles.db BEGIN IMMEDIATE."""
        state = self.deps.store.get_auto_dream_state(self._group_id)
        self._check_fence_state(state)
        if self.deps.recall_checker is not None:
            for raw_mid in message_ids:
                mid = str(raw_mid or "").strip()
                if mid and self.deps.recall_checker.is_recalled(self._group_id, mid):
                    raise ProfileRecallBlockedError(f"消息 {mid} 已撤回，中止成员事实写入")

    def _is_mid_recalled(self, mid: str) -> bool:
        clean = str(mid or "").strip()
        if not clean or clean.startswith("hr1."):
            return False
        if self.deps.recall_checker is not None:
            if self.deps.recall_checker.is_recalled(self._group_id, clean):
                return True
        if self.deps.chat_archive.is_recalled(self._group_id, clean):
            return True
        return False

    # ── Memory Tools ─────────────────────────────────────────────────────────

    async def handle_list_memories(
        self, args: dict[str, Any], _context: ToolExecutionContext
    ) -> str:
        offset = max(0, int(args.get("offset") or 0))
        keyword = str(args.get("keyword") or "").strip()
        total = self.deps.store.count_memories(self._group_id)
        if keyword:
            matches = self.deps.store.search_memories(self._group_id, query=keyword, limit=None)
            matched_count = len(matches)
            items = matches[offset : offset + 21]
        else:
            matched_count = total
            items = self.deps.store.list_memories(self._group_id, limit=21, offset=offset)
        entries = []
        for item in items[:20]:
            entry: dict[str, Any] = {
                "id": item.get("id"),
                "title": item.get("title"),
                "description": item.get("description"),
                "version": item.get("version"),
                "writer": item.get("writer"),
                "origin_role": item.get("origin_role"),
                "updated_at": item.get("updated_at"),
                "writable": is_memory_auto_dream_mutable(item),
            }
            if keyword:
                entry["excerpt"] = excerpt(display(item), keyword, _SEARCH_EXCERPT_TOKENS)
            entries.append(entry)
        return _json_dumps({
            "ok": True,
            "total": total,
            "matched_count": matched_count,
            "next_offset": offset + 20 if len(items) > 20 else None,
            "items": entries,
        })

    async def handle_read_memory(
        self, args: dict[str, Any], _context: ToolExecutionContext
    ) -> str:
        raw_id = args.get("id")
        if isinstance(raw_id, bool) or not isinstance(raw_id, int) or raw_id < 1:
            return _json_dumps({
                "ok": False,
                "error": "invalid_arguments",
                "message": "id 须为正整数",
            })
        try:
            item = self.deps.store.read_memory(self._group_id, raw_id)
        except ValueError as exc:
            return _json_dumps({"ok": False, "error": "not_found", "message": str(exc)})
        return _json_dumps({
            "ok": True,
            "memory": {
                "id": item.get("id"),
                "title": item.get("title"),
                "description": item.get("description"),
                "content": item.get("content"),
                "content_display": item.get("content_display"),
                "content_parts": item.get("content_parts"),
                "version": item.get("version"),
                "writer": item.get("writer"),
                "origin_role": item.get("origin_role"),
                "owner_user_id": item.get("owner_user_id"),
                "source_message_id": item.get("source_message_id"),
                "evidence_refs": item.get("evidence_refs", []),
                "writable": is_memory_auto_dream_mutable(item),
                "updated_at": item.get("updated_at"),
            },
        })

    async def handle_write_memory(
        self, args: dict[str, Any], _context: ToolExecutionContext
    ) -> str:
        raw_id = args.get("id")
        is_update = raw_id is not None
        if is_update and (isinstance(raw_id, bool) or not isinstance(raw_id, int) or raw_id < 1):
            return _json_dumps({
                "ok": False,
                "error": "invalid_arguments",
                "message": "id 须为正整数",
            })
        raw_version = args.get("version")
        if is_update:
            if isinstance(raw_version, bool) or not isinstance(raw_version, int) or raw_version < 1:
                return _json_dumps({
                    "ok": False,
                    "error": "invalid_arguments",
                    "message": "更新既有记忆时必须提供正整数 version",
                })

        has_content = "content" in args and args["content"] is not None
        has_parts = "content_parts" in args and args["content_parts"] is not None
        if has_content == has_parts:
            return _json_dumps({
                "ok": False,
                "error": "invalid_arguments",
                "message": "content 与 content_parts 须恰选一项",
            })

        try:
            body = validate(args["content_parts"]) if has_parts else plain(str(args["content"]))
            content = render(body) if has_parts else str(args["content"])
            title, description = metadata(content, args.get("title"), args.get("description"))
        except ValueError as exc:
            return _json_dumps({"ok": False, "error": "validation_error", "message": str(exc)})

        snapshot = self.deps.store.identity_repository.snapshot(self._group_id)
        texts = [content, title, description]
        if has_parts:
            texts.append(render(body, snapshot))
        for text in texts:
            if scan_and_log(text, channel="memory_write", scope=self._group_id).blocked:
                return _json_dumps({
                    "ok": False,
                    "error": "sensitive_blocked",
                    "message": "记忆内容被敏感词规则拦截，未保存",
                })

        reason = single_line_truncate(str(args.get("reason") or ""), 120)
        raw_refs = args.get("evidence_refs")
        resolved: ResolvedEvidence | None = None
        if not is_update:
            # Create strictly requires non-empty hr1.* evidence
            try:
                resolved = self.deps.evidence_resolver.resolve(raw_refs, reject_bot_only=True)
            except EvidenceResolutionError as exc:
                if exc.code == "source_recalled":
                    self.deps.ledger.record_skip("recalled")
                return _json_dumps({"ok": False, "error": exc.code, "message": exc.message})
        elif raw_refs is not None and (not isinstance(raw_refs, list) or len(raw_refs) > 0):
            try:
                resolved = self.deps.evidence_resolver.resolve(raw_refs, reject_bot_only=True)
            except EvidenceResolutionError as exc:
                if exc.code == "source_recalled":
                    self.deps.ledger.record_skip("recalled")
                return _json_dumps({"ok": False, "error": exc.code, "message": exc.message})

        if self.deps.dry_run:
            return self._simulate_write_memory(
                is_update=is_update,
                memory_id=int(raw_id) if is_update else None,
                expected_version=int(raw_version) if is_update else None,
                body=body,
                has_parts=has_parts,
                content=content,
                title=title,
                description=description,
                resolved=resolved,
                reason=reason,
            )

        return self._commit_write_memory_tx(
            is_update=is_update,
            memory_id=int(raw_id) if is_update else None,
            expected_version=int(raw_version) if is_update else None,
            body=body,
            has_parts=has_parts,
            content=content,
            title=title,
            description=description,
            resolved=resolved,
            reason=reason,
        )

    def _simulate_write_memory(
        self,
        *,
        is_update: bool,
        memory_id: int | None,
        expected_version: int | None,
        body: dict[str, Any],
        has_parts: bool,
        content: str,
        title: str,
        description: str,
        resolved: ResolvedEvidence | None,
        reason: str,
    ) -> str:
        now = self.deps.now_fn()
        state = self.deps.store.get_auto_dream_state(self._group_id)
        self._check_fence_state(state)
        state_cleared = int(state["cleared_before_archive_id"] or 0) if state else 0
        if resolved is not None:
            if any(r.row_id <= state_cleared for r in resolved.rows):
                return _json_dumps({
                    "ok": False,
                    "error": "watermark_blocked",
                    "message": "证据位于清空水位之下",
                })
            for mid in resolved.platform_message_ids:
                if self._is_mid_recalled(mid):
                    self.deps.ledger.record_skip("recalled")
                    return _json_dumps({
                        "ok": False,
                        "error": "source_recalled",
                        "message": "证据消息已撤回",
                    })
        if self.deps.store.has_active_tombstone(self._group_id, content, now=now):
            self.deps.ledger.record_skip("tombstone")
            return _json_dumps({
                "ok": False,
                "error": "tombstone_blocked",
                "message": "内容命中近期遗忘墓碑，禁止重新写入",
            })

        before_json: str | None = None
        merged_refs: list[str] = list(resolved.platform_message_ids) if resolved else []
        if not is_update:
            count = self.deps.store.count_memories(self._group_id)
            if count >= self.deps.memory_capacity:
                return _json_dumps({
                    "ok": False,
                    "error": "capacity_full",
                    "message": f"记忆容量已满：{count}/{self.deps.memory_capacity}",
                })
            dry_target_id = f"dry:memory:new:{self.deps.ledger.peek_next_seq()}"
            sim_version = 1
            after_snap = {
                "id": None,
                "group_id": self._group_id,
                "title": title,
                "description": description,
                "content": content,
                "content_parts": body,
                "version": 1,
                "writer": "auto_dream",
                "source": "dream",
                "source_role": "MEMBER",
                "origin_role": "MEMBER",
                "owner_user_id": "",
                "source_message_id": merged_refs[0] if merged_refs else "",
                "evidence_refs": merged_refs,
            }
            action = "create"
        else:
            assert memory_id is not None and expected_version is not None
            try:
                existing = self.deps.store.read_memory(self._group_id, memory_id)
            except ValueError:
                self.deps.ledger.record_skip("conflict")
                return _json_dumps({
                    "ok": False,
                    "error": "not_found",
                    "message": f"记忆 #{memory_id} 不存在",
                })
            if not is_memory_auto_dream_mutable(existing):
                return _json_dumps({
                    "ok": False,
                    "error": "permission_denied",
                    "message": "该记忆条目受只读保护，auto-dream 禁止修改",
                })
            if int(existing.get("version") or 0) != expected_version:
                self.deps.ledger.record_skip("conflict")
                return _json_dumps({
                    "ok": False,
                    "error": "version_conflict",
                    "message": "记忆已被其他写入修改，已跳过",
                    "actual_version": int(existing.get("version") or 0),
                })
            if references(existing["content_parts"]) and not has_parts:
                return _json_dumps({
                    "ok": False,
                    "error": "validation_error",
                    "message": "原条目包含明确艾特，请基于 read_memory 返回的 content_parts 编辑",
                })
            existing_refs = list(existing.get("evidence_refs") or [])
            src_mid = str(existing.get("source_message_id") or "").strip()
            if src_mid and src_mid not in existing_refs:
                existing_refs.insert(0, src_mid)
            surviving = [r for r in existing_refs if not self._is_mid_recalled(r)]
            if existing_refs and not surviving and not merged_refs:
                self.deps.ledger.record_skip("recalled")
                return _json_dumps({
                    "ok": False,
                    "error": "source_recalled",
                    "message": "原记忆的证据消息已全部撤回，中止更新",
                })
            combined: list[str] = []
            for ref in (*surviving, *merged_refs):
                if ref and ref not in combined:
                    combined.append(ref)
            merged_refs = combined
            before_json = _json_dumps(existing)
            dry_target_id = f"dry:memory:{memory_id}"
            sim_version = expected_version + 1
            after_snap = {
                **existing,
                "title": title,
                "description": description,
                "content": content,
                "content_parts": body,
                "version": sim_version,
                "writer": "auto_dream",
                "source_role": "MEMBER",
                "source_message_id": merged_refs[0] if merged_refs else "",
                "evidence_refs": merged_refs,
            }
            action = "update"

        self.deps.ledger.record_dry_run_mutation(
            target_domain="memory",
            action=action,
            target_id=dry_target_id,
            before_json=before_json,
            after_json=_json_dumps(after_snap),
            evidence_refs=resolved.raw_refs if resolved else (),
            reason=reason,
        )
        return _json_dumps({
            "ok": True,
            "dry_run": True,
            "id": dry_target_id,
            "version": sim_version,
        })

    def _commit_write_memory_tx(
        self,
        *,
        is_update: bool,
        memory_id: int | None,
        expected_version: int | None,
        body: dict[str, Any],
        has_parts: bool,
        content: str,
        title: str,
        description: str,
        resolved: ResolvedEvidence | None,
        reason: str,
    ) -> str:
        """6-step linearized memory write + ledger record in ONE llm.db BEGIN IMMEDIATE tx."""
        store = self.deps.store
        gid = self._group_id
        now = self.deps.now_fn()
        now_iso = _utc_now()
        snapshot = store.identity_repository.snapshot(gid)
        new_platform_refs = list(resolved.platform_message_ids) if resolved else []
        raw_hr1_refs = list(resolved.raw_refs) if resolved else []
        action = "update" if is_update else "create"

        with closing(store._connect()) as conn:
            conn.isolation_level = None
            conn.execute("BEGIN IMMEDIATE")
            try:
                # Step 1: Fence & cleared watermark check
                state_row = conn.execute(
                    "SELECT archive_uuid, cleared_before_archive_id "
                    "FROM auto_dream_state WHERE group_id = ?",
                    (gid,),
                ).fetchone()
                self._check_fence_state(state_row)
                state_cleared = (
                    int(state_row["cleared_before_archive_id"] or 0)
                    if state_row is not None
                    else 0
                )
                if resolved is not None and any(r.row_id <= state_cleared for r in resolved.rows):
                    conn.execute("ROLLBACK")
                    return _json_dumps({
                        "ok": False,
                        "error": "watermark_blocked",
                        "message": "证据位于清空水位之下，禁止写入",
                    })

                # Step 2: In-lock recall check (linearized with recall_handler BEGIN IMMEDIATE)
                for mid in new_platform_refs:
                    if self._is_mid_recalled(mid):
                        conn.execute("ROLLBACK")
                        self.deps.ledger.record_skip("recalled")
                        return _json_dumps({
                            "ok": False,
                            "error": "source_recalled",
                            "message": f"证据消息 {mid} 在落库前已被撤回",
                        })

                # Step 3: Tombstone check
                tombstone_hit = conn.execute(
                    """
                    SELECT 1 FROM memory_tombstones
                    WHERE group_id = ? AND content_sha256 = ? AND expires_at > ?
                    LIMIT 1
                    """,
                    (gid, tombstone_sha256(content), now),
                ).fetchone()
                if tombstone_hit is not None:
                    conn.execute("ROLLBACK")
                    self.deps.ledger.record_skip("tombstone")
                    return _json_dumps({
                        "ok": False,
                        "error": "tombstone_blocked",
                        "message": "内容命中近期遗忘墓碑，禁止重新写入",
                    })

                # Step 4 & 5: Permission matrix + optimistic lock + memories & refs mutation
                before_json: str | None = None
                if not is_update:
                    count = conn.execute(
                        "SELECT COUNT(*) FROM memories WHERE group_id = ?",
                        (gid,),
                    ).fetchone()[0]
                    if int(count) >= self.deps.memory_capacity:
                        conn.execute("ROLLBACK")
                        return _json_dumps({
                            "ok": False,
                            "error": "capacity_full",
                            "message": f"记忆容量已满：{count}/{self.deps.memory_capacity}",
                        })
                    primary_mid = new_platform_refs[0] if new_platform_refs else ""
                    cur = conn.execute(
                        """
                        INSERT INTO memories (
                            group_id, user_id, scope, content, tags_json,
                            source, confidence, created_at, updated_at,
                            title, description, version, source_role,
                            source_user_id, source_message_id, writer,
                            owner_user_id, origin_role, origin_group_id,
                            evidence_refs_json
                        )
                        VALUES (?, NULL, 'group', ?, '[]', 'dream', 1.0, ?, ?,
                                ?, ?, 1, 'MEMBER', NULL, ?, 'auto_dream',
                                '', 'MEMBER', ?, ?)
                        """,
                        (
                            gid,
                            content,
                            now_iso,
                            now_iso,
                            title,
                            description,
                            primary_mid,
                            gid,
                            encode_evidence_refs(new_platform_refs),
                        ),
                    )
                    target_id = int(cur.lastrowid)
                    save_parts(conn, "memories", target_id, gid, body)
                else:
                    assert memory_id is not None and expected_version is not None
                    row = conn.execute(
                        "SELECT * FROM memories WHERE group_id = ? AND id = ?",
                        (gid, memory_id),
                    ).fetchone()
                    if row is None:
                        conn.execute("ROLLBACK")
                        self.deps.ledger.record_skip("conflict")
                        return _json_dumps({
                            "ok": False,
                            "error": "not_found",
                            "message": f"记忆 #{memory_id} 不存在或已被删除",
                        })
                    before_item = store._memory_row(row, snapshot)
                    if not is_memory_auto_dream_mutable(before_item):
                        conn.execute("ROLLBACK")
                        return _json_dumps({
                            "ok": False,
                            "error": "permission_denied",
                            "message": "该记忆条目受只读保护，auto-dream 禁止修改",
                        })
                    if int(row["version"]) != expected_version:
                        conn.execute("ROLLBACK")
                        self.deps.ledger.record_skip("conflict")
                        return _json_dumps({
                            "ok": False,
                            "error": "version_conflict",
                            "message": "记忆已被其他写入修改，已跳过",
                            "actual_version": int(row["version"]),
                        })
                    if references(before_item["content_parts"]) and not has_parts:
                        conn.execute("ROLLBACK")
                        return _json_dumps({
                            "ok": False,
                            "error": "validation_error",
                            "message": (
                                "原条目包含明确艾特，请基于 read_memory 返回的 content_parts 编辑"
                            ),
                        })
                    existing_refs = decode_evidence_refs(row["evidence_refs_json"])
                    existing_src = str(row["source_message_id"] or "").strip()
                    if existing_src and existing_src not in existing_refs:
                        existing_refs.insert(0, existing_src)
                    surviving_refs = [r for r in existing_refs if not self._is_mid_recalled(r)]
                    if existing_refs and not surviving_refs and not new_platform_refs:
                        conn.execute("ROLLBACK")
                        self.deps.ledger.record_skip("recalled")
                        return _json_dumps({
                            "ok": False,
                            "error": "source_recalled",
                            "message": "原记忆的证据消息已全部撤回，中止更新",
                        })
                    merged_refs: list[str] = []
                    for ref in (*surviving_refs, *new_platform_refs):
                        if ref and ref not in merged_refs:
                            merged_refs.append(ref)
                    primary_mid = (
                        new_platform_refs[0]
                        if new_platform_refs
                        else (merged_refs[0] if merged_refs else "")
                    )
                    before_json = _json_dumps(before_item)
                    preserved_owner = str(row["owner_user_id"] or "")
                    preserved_origin_role = str(row["origin_role"] or "MEMBER")
                    preserved_origin_group = str(row["origin_group_id"] or gid)

                    cur = conn.execute(
                        """
                        UPDATE memories
                        SET content = ?,
                            title = ?,
                            description = ?,
                            source_role = 'MEMBER',
                            source_message_id = ?,
                            writer = 'auto_dream',
                            owner_user_id = ?,
                            origin_role = ?,
                            origin_group_id = ?,
                            evidence_refs_json = ?,
                            version = version + 1,
                            updated_at = ?
                        WHERE id = ? AND group_id = ? AND version = ?
                        """,
                        (
                            content,
                            title,
                            description,
                            primary_mid,
                            preserved_owner,
                            preserved_origin_role,
                            preserved_origin_group,
                            encode_evidence_refs(merged_refs),
                            now_iso,
                            memory_id,
                            gid,
                            expected_version,
                        ),
                    )
                    if cur.rowcount == 0:
                        conn.execute("ROLLBACK")
                        self.deps.ledger.record_skip("conflict")
                        return _json_dumps({
                            "ok": False,
                            "error": "version_conflict",
                            "message": "记忆已被并发修改，已跳过",
                        })
                    target_id = memory_id
                    save_parts(conn, "memories", target_id, gid, body)

                after_row = conn.execute(
                    "SELECT * FROM memories WHERE id = ?",
                    (target_id,),
                ).fetchone()
                assert after_row is not None
                after_item = store._memory_row(after_row, snapshot)
                after_json = _json_dumps(after_item)

                # Step 6: Same-transaction Mutation Ledger row (applied=1)
                seq = self.deps.ledger.next_seq()
                conn.execute(
                    """
                    INSERT INTO auto_dream_mutations (
                        run_id, seq, group_id, target_domain, action, target_id,
                        member_id, before_json, after_json, evidence_refs_json,
                        reason, dry_run, applied, created_at
                    )
                    VALUES (?, ?, ?, 'memory', ?, ?, '', ?, ?, ?, ?, 0, 1, ?)
                    """,
                    (
                        self.deps.ledger.run_id,
                        seq,
                        gid,
                        action,
                        str(target_id),
                        before_json,
                        after_json,
                        encode_evidence_refs(raw_hr1_refs),
                        reason,
                        now,
                    ),
                )
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

        self.deps.ledger.record_memory_committed(action)
        return _json_dumps({
            "ok": True,
            "id": target_id,
            "version": int(after_item["version"]),
        })

    async def handle_delete_memory(
        self, args: dict[str, Any], _context: ToolExecutionContext
    ) -> str:
        raw_id = args.get("id")
        raw_version = args.get("version")
        if isinstance(raw_id, bool) or not isinstance(raw_id, int) or raw_id < 1:
            return _json_dumps({
                "ok": False,
                "error": "invalid_arguments",
                "message": "id 须为正整数",
            })
        if isinstance(raw_version, bool) or not isinstance(raw_version, int) or raw_version < 1:
            return _json_dumps({
                "ok": False,
                "error": "invalid_arguments",
                "message": "version 须为正整数",
            })
        if self._delete_count >= self.deps.max_deletes_per_run:
            return _json_dumps({
                "ok": False,
                "error": "delete_limit_reached",
                "message": f"单次整理最多删除 {self.deps.max_deletes_per_run} 条记忆",
            })
        reason = single_line_truncate(str(args.get("reason") or ""), 120)

        if self.deps.dry_run:
            state = self.deps.store.get_auto_dream_state(self._group_id)
            self._check_fence_state(state)
            try:
                existing = self.deps.store.read_memory(self._group_id, raw_id)
            except ValueError:
                self.deps.ledger.record_skip("conflict")
                return _json_dumps({
                    "ok": False,
                    "error": "not_found",
                    "message": f"记忆 #{raw_id} 不存在",
                })
            if not is_memory_auto_dream_mutable(existing):
                return _json_dumps({
                    "ok": False,
                    "error": "permission_denied",
                    "message": "该记忆条目受只读保护，auto-dream 禁止删除",
                })
            if int(existing.get("version") or 0) != raw_version:
                self.deps.ledger.record_skip("conflict")
                return _json_dumps({
                    "ok": False,
                    "error": "version_conflict",
                    "message": "记忆已被其他写入修改，已跳过删除",
                    "actual_version": int(existing.get("version") or 0),
                })
            self._delete_count += 1
            self.deps.ledger.record_dry_run_mutation(
                target_domain="memory",
                action="delete",
                target_id=f"dry:memory:{raw_id}",
                before_json=_json_dumps(existing),
                after_json=None,
                evidence_refs=(),
                reason=reason,
            )
            return _json_dumps({
                "ok": True,
                "dry_run": True,
                "deleted": 1,
                "id": f"dry:memory:{raw_id}",
            })

        store = self.deps.store
        gid = self._group_id
        now = self.deps.now_fn()
        snapshot = store.identity_repository.snapshot(gid)

        with closing(store._connect()) as conn:
            conn.isolation_level = None
            conn.execute("BEGIN IMMEDIATE")
            try:
                state_row = conn.execute(
                    "SELECT archive_uuid, cleared_before_archive_id "
                    "FROM auto_dream_state WHERE group_id = ?",
                    (gid,),
                ).fetchone()
                self._check_fence_state(state_row)

                row = conn.execute(
                    "SELECT * FROM memories WHERE group_id = ? AND id = ?",
                    (gid, raw_id),
                ).fetchone()
                if row is None:
                    conn.execute("ROLLBACK")
                    self.deps.ledger.record_skip("conflict")
                    return _json_dumps({
                        "ok": False,
                        "error": "not_found",
                        "message": f"记忆 #{raw_id} 不存在或已被删除",
                    })
                before_item = store._memory_row(row, snapshot)
                if not is_memory_auto_dream_mutable(before_item):
                    conn.execute("ROLLBACK")
                    return _json_dumps({
                        "ok": False,
                        "error": "permission_denied",
                        "message": "该记忆条目受只读保护，auto-dream 禁止删除",
                    })
                if int(row["version"]) != raw_version:
                    conn.execute("ROLLBACK")
                    self.deps.ledger.record_skip("conflict")
                    return _json_dumps({
                        "ok": False,
                        "error": "version_conflict",
                        "message": "记忆已被其他写入修改，已跳过删除",
                        "actual_version": int(row["version"]),
                    })

                cur = conn.execute(
                    "DELETE FROM memories WHERE group_id = ? AND id = ? AND version = ?",
                    (gid, raw_id, raw_version),
                )
                if cur.rowcount == 0:
                    conn.execute("ROLLBACK")
                    self.deps.ledger.record_skip("conflict")
                    return _json_dumps({
                        "ok": False,
                        "error": "version_conflict",
                        "message": "记忆已被并发修改，已跳过删除",
                    })

                seq = self.deps.ledger.next_seq()
                conn.execute(
                    """
                    INSERT INTO auto_dream_mutations (
                        run_id, seq, group_id, target_domain, action, target_id,
                        member_id, before_json, after_json, evidence_refs_json,
                        reason, dry_run, applied, created_at
                    )
                    VALUES (?, ?, ?, 'memory', 'delete', ?, '', ?, NULL, '[]', ?, 0, 1, ?)
                    """,
                    (
                        self.deps.ledger.run_id,
                        seq,
                        gid,
                        str(raw_id),
                        _json_dumps(before_item),
                        reason,
                        now,
                    ),
                )
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

        self._delete_count += 1
        self.deps.ledger.record_memory_committed("delete")
        return _json_dumps({"ok": True, "deleted": 1, "id": raw_id})

    # ── Offline Read-Only History Tools ──────────────────────────────────────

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

    # ── Registry Construction ────────────────────────────────────────────────

    def build_tool_specs(self) -> list[tuple[LLMToolSpec, Any]]:
        """Build domain-pruned flat-schema private tools for this auto-dream Run."""
        pairs: list[tuple[LLMToolSpec, Any]] = []

        if self.deps.can_write_memory:
            integer = {"type": "integer", "minimum": 1}
            pairs.extend([
                (
                    LLMToolSpec(
                        name="list_memories",
                        description=(
                            "分页搜索或浏览本群存量记忆目录（附 writable 可整理标记）。"
                        ),
                        input_schema={
                            "type": "object",
                            "properties": {
                                "keyword": {
                                    "type": "string",
                                    "maxLength": 256,
                                    "description": "可选搜索关键词。",
                                },
                                "offset": {
                                    "type": "integer",
                                    "minimum": 0,
                                    "description": "分页偏移量，默认 0。",
                                },
                            },
                            "required": [],
                        },
                    ),
                    self.handle_list_memories,
                ),
                (
                    LLMToolSpec(
                        name="read_memory",
                        description="按 ID 读取单条记忆完整正文、content_parts、版本与证据。",
                        input_schema={
                            "type": "object",
                            "properties": {"id": integer},
                            "required": ["id"],
                        },
                    ),
                    self.handle_read_memory,
                ),
                (
                    LLMToolSpec(
                        name="write_memory",
                        description=(
                            "新建群记忆或更新既有可整理记忆（id + version）；"
                            "新建必填非空 hr1. evidence_refs；content 与 content_parts 恰选一项。"
                        ),
                        input_schema={
                            "type": "object",
                            "properties": {
                                "id": integer,
                                "version": integer,
                                "content": {"type": "string", "minLength": 1, "maxLength": 4096},
                                "title": {"type": "string", "minLength": 1, "maxLength": 64},
                                "description": {"type": "string", "maxLength": 160},
                                "content_parts": _CONTENT_PARTS_SCHEMA,
                                "evidence_refs": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                    "description": (
                                        "hr1.<uuid8>.<row_id> 证据引用列表（新建必填 1-8 条；"
                                        "纯存量整理更新可留空沿用原有效证据）。"
                                    ),
                                },
                                "reason": {
                                    "type": "string",
                                    "maxLength": 120,
                                    "description": "本次新增或更新记忆的简短整理理由。",
                                },
                            },
                            "required": ["reason"],
                        },
                    ),
                    self.handle_write_memory,
                ),
                (
                    LLMToolSpec(
                        name="delete_memory",
                        description=(
                            "删除一条过时或重复的可整理记忆（仅限 auto_dream 或 model/MEMBER 条目，"
                            f"单次运行上限 {self.deps.max_deletes_per_run} 条）。"
                        ),
                        input_schema={
                            "type": "object",
                            "properties": {
                                "id": integer,
                                "version": integer,
                                "reason": {
                                    "type": "string",
                                    "maxLength": 120,
                                    "description": "删除该条记忆的简短整理理由。",
                                },
                            },
                            "required": ["id", "version", "reason"],
                        },
                    ),
                    self.handle_delete_memory,
                ),
            ])

        if self._archivist is not None:
            pairs.extend(self._archivist.build_tool_specs())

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
