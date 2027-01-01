"""Auto-dream memory-domain private tools delegating all writes to LLMStore public tx methods."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import json
import time
from typing import Any

from quickquip.chat.archive import ChatArchive
from quickquip.common.record_content import display, plain, references, render, validate
from quickquip.common.sensitive_filter import scan_and_log
from quickquip.llm.auto_dream.config import MAX_DELETES_PER_RUN
from quickquip.llm.auto_dream.evidence import EvidenceResolver
from quickquip.llm.auto_dream.ledger import AutoDreamRunLedger
from quickquip.llm.auto_dream.models import EvidenceResolutionError, ResolvedEvidence
from quickquip.llm.auto_dream.prompt import is_memory_auto_dream_mutable
from quickquip.llm.memory_content import metadata
from quickquip.llm.memory_envelope import excerpt
from quickquip.llm.session import ParentCancelled
from quickquip.llm.store import LLMStore
from quickquip.llm.store_parts.auto_dream import single_line_truncate
from quickquip.llm.store_parts.memory import AutoDreamFenceError, AutoDreamMemoryTxError
from quickquip.llm.tools import LLMToolSpec, ToolExecutionContext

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


def _is_positive_int(raw: Any) -> bool:
    return not isinstance(raw, bool) and isinstance(raw, int) and raw >= 1


@dataclass(frozen=True, slots=True)
class AutoDreamMemoryToolsetDeps:
    """Typed dependencies for :class:`AutoDreamMemoryToolset`."""

    group_id: str
    store: LLMStore
    chat_archive: ChatArchive
    evidence_resolver: EvidenceResolver
    ledger: AutoDreamRunLedger
    initial_archive_uuid: str
    initial_cleared_before_archive_id: int
    memory_capacity: int = 1000
    recall_checker: Any = None
    dry_run: bool = False
    max_deletes_per_run: int = MAX_DELETES_PER_RUN
    now_fn: Callable[[], float] = time.time


class AutoDreamMemoryToolset:
    """Memory read/list/write/delete handlers for a single auto-dream Run."""

    def __init__(self, deps: AutoDreamMemoryToolsetDeps) -> None:
        self.deps = deps
        self._group_id = str(deps.group_id).strip()
        self._delete_count = 0

    def _is_mid_recalled(self, mid: str) -> bool:
        clean = str(mid or "").strip()
        if not clean or clean.startswith("hr1."):
            return False
        if self.deps.recall_checker is not None:
            if self.deps.recall_checker.is_recalled(self._group_id, clean):
                return True
        return bool(self.deps.chat_archive.is_recalled(self._group_id, clean))

    def _assert_fence_for_dry_run(self) -> int:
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
        return state_cleared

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
        if not _is_positive_int(raw_id):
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
        if is_update and not _is_positive_int(raw_id):
            return _json_dumps({
                "ok": False,
                "error": "invalid_arguments",
                "message": "id 须为正整数",
            })
        raw_version = args.get("version")
        if is_update and not _is_positive_int(raw_version):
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
        if not is_update or (raw_refs is not None and (not isinstance(raw_refs, list) or raw_refs)):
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

        return self._commit_write_memory(
            memory_id=int(raw_id) if is_update else None,
            expected_version=int(raw_version) if is_update else None,
            content=None if has_parts else content,
            content_parts=args["content_parts"] if has_parts else None,
            title=title,
            description=description,
            resolved=resolved,
            reason=reason,
        )

    def _commit_write_memory(
        self,
        *,
        memory_id: int | None,
        expected_version: int | None,
        content: str | None,
        content_parts: dict[str, Any] | None,
        title: str,
        description: str,
        resolved: ResolvedEvidence | None,
        reason: str,
    ) -> str:
        seq = self.deps.ledger.next_seq()
        try:
            result = self.deps.store.auto_dream_write_memory_tx(
                self._group_id,
                run_id=self.deps.ledger.run_id,
                seq=seq,
                content=content,
                content_parts=content_parts,
                title=title,
                description=description,
                memory_id=memory_id,
                expected_version=expected_version,
                max_items=self.deps.memory_capacity,
                new_platform_refs=resolved.platform_message_ids if resolved else (),
                raw_evidence_refs=resolved.raw_refs if resolved else (),
                evidence_row_ids=tuple(r.row_id for r in resolved.rows) if resolved else (),
                reason=reason,
                initial_archive_uuid=self.deps.initial_archive_uuid,
                initial_cleared_before_archive_id=self.deps.initial_cleared_before_archive_id,
                read_disk_archive_uuid=self.deps.chat_archive.read_archive_uuid,
                is_recalled=self._is_mid_recalled,
                is_mutable=is_memory_auto_dream_mutable,
                now=self.deps.now_fn(),
            )
        except AutoDreamFenceError as exc:
            raise ParentCancelled(str(exc)) from exc
        except AutoDreamMemoryTxError as exc:
            if exc.code == "source_recalled":
                self.deps.ledger.record_skip("recalled")
            elif exc.code == "tombstone_blocked":
                self.deps.ledger.record_skip("tombstone")
            elif exc.code in ("version_conflict", "not_found"):
                self.deps.ledger.record_skip("conflict")
            payload: dict[str, Any] = {"ok": False, "error": exc.code, "message": exc.message}
            if exc.actual_version is not None:
                payload["actual_version"] = exc.actual_version
            return _json_dumps(payload)

        self.deps.ledger.record_memory_committed(result["action"])
        return _json_dumps({"ok": True, "id": result["id"], "version": result["version"]})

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
        state_cleared = self._assert_fence_for_dry_run()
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
        merged_refs = list(resolved.platform_message_ids) if resolved else []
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
            action = "create"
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
            combined = list(dict.fromkeys([*surviving, *merged_refs]))
            before_json = _json_dumps(existing)
            dry_target_id = f"dry:memory:{memory_id}"
            sim_version = expected_version + 1
            action = "update"
            after_snap = {
                **existing,
                "title": title,
                "description": description,
                "content": content,
                "content_parts": body,
                "version": sim_version,
                "writer": "auto_dream",
                "source_role": "MEMBER",
                "source_message_id": combined[0] if combined else "",
                "evidence_refs": combined,
            }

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

    async def handle_delete_memory(
        self, args: dict[str, Any], _context: ToolExecutionContext
    ) -> str:
        raw_id = args.get("id")
        raw_version = args.get("version")
        if not _is_positive_int(raw_id):
            return _json_dumps({
                "ok": False,
                "error": "invalid_arguments",
                "message": "id 须为正整数",
            })
        if not _is_positive_int(raw_version):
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
            return self._simulate_delete_memory(raw_id, raw_version, reason)

        seq = self.deps.ledger.next_seq()
        try:
            self.deps.store.auto_dream_delete_memory_tx(
                self._group_id,
                run_id=self.deps.ledger.run_id,
                seq=seq,
                memory_id=raw_id,
                expected_version=raw_version,
                reason=reason,
                initial_archive_uuid=self.deps.initial_archive_uuid,
                initial_cleared_before_archive_id=self.deps.initial_cleared_before_archive_id,
                read_disk_archive_uuid=self.deps.chat_archive.read_archive_uuid,
                is_mutable=is_memory_auto_dream_mutable,
                now=self.deps.now_fn(),
            )
        except AutoDreamFenceError as exc:
            raise ParentCancelled(str(exc)) from exc
        except AutoDreamMemoryTxError as exc:
            if exc.code in ("version_conflict", "not_found"):
                self.deps.ledger.record_skip("conflict")
            payload: dict[str, Any] = {"ok": False, "error": exc.code, "message": exc.message}
            if exc.actual_version is not None:
                payload["actual_version"] = exc.actual_version
            return _json_dumps(payload)

        self._delete_count += 1
        self.deps.ledger.record_memory_committed("delete")
        return _json_dumps({"ok": True, "deleted": 1, "id": raw_id})

    def _simulate_delete_memory(self, memory_id: int, expected_version: int, reason: str) -> str:
        self._assert_fence_for_dry_run()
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
                "message": "该记忆条目受只读保护，auto-dream 禁止删除",
            })
        if int(existing.get("version") or 0) != expected_version:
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
            target_id=f"dry:memory:{memory_id}",
            before_json=_json_dumps(existing),
            after_json=None,
            evidence_refs=(),
            reason=reason,
        )
        return _json_dumps({
            "ok": True,
            "dry_run": True,
            "deleted": 1,
            "id": f"dry:memory:{memory_id}",
        })

    def build_tool_specs(self) -> list[tuple[LLMToolSpec, Any]]:
        integer = {"type": "integer", "minimum": 1}
        return [
            (
                LLMToolSpec(
                    name="list_memories",
                    description="分页搜索或浏览本群存量记忆目录（附 writable 可整理标记）。",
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
        ]


__all__ = ["AutoDreamMemoryToolset", "AutoDreamMemoryToolsetDeps"]
