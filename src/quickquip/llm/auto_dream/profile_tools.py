"""Auto-dream member-profile fact tools (unidirectional dependency on archivist_tools)."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
import json
from typing import Any

from quickquip.common.sensitive_filter import SensitiveFilter
from quickquip.llm.archivist_tools import (
    ARCHIVIST_GET_MEMBER_TOOL,
    ARCHIVIST_SEARCH_MEMBERS_TOOL,
    ARCHIVIST_UPSERT_FACT_TOOL,
    fact_to_snapshot,
    parse_optional_int,
    scrub_profile_text,
    search_members_payload,
    serialize_member_for_tools,
)
from quickquip.llm.auto_dream.evidence import EvidenceResolver
from quickquip.llm.auto_dream.ledger import AutoDreamRunLedger
from quickquip.llm.auto_dream.models import (
    EvidenceResolutionError,
    UnregisteredSpeakerCandidate,
)
from quickquip.llm.session import ParentCancelled
from quickquip.llm.tools import LLMToolSpec, ToolExecutionContext
from quickquip.profiles.config import (
    ALIAS_MAX_LENGTH,
    BIO_MAX_LENGTH,
    FACT_MAX_LENGTH,
    GLOBAL_SCOPE_KEY,
    MAX_ALIASES_PER_MEMBER,
    MemberProfilesConfig,
    NAME_MAX_LENGTH,
)
from quickquip.profiles.models import (
    EffectiveMember,
    MemberFactRecord,
    ProfileConflictError,
    ProfileNotFoundError,
    ProfilePermissionError,
    ProfileRecallBlockedError,
    ProfileValidationError,
    VALID_FACT_CATEGORIES,
)
from quickquip.profiles.permissions import (
    ProfileActor,
    ProfileStickyLevel,
    check_field_permission,
)
from quickquip.profiles.sanitize import (
    validate_alias,
    validate_bio,
    validate_canonical_name,
    validate_fact_content,
    validate_qq_id,
)
from quickquip.profiles.service import ProfileService

ARCHIVIST_CREATE_MEMBER_TOOL = "archivist_create_member"
ARCHIVIST_RETIRE_FACT_TOOL = "archivist_retire_fact"
_FACT_CATEGORIES_LIST = sorted(VALID_FACT_CATEGORIES)
_MAX_VERSION_CONFLICT_RETRIES = 1


def _json_dumps(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False)


def _member_to_snapshot(member: EffectiveMember) -> dict[str, Any]:
    return {
        "member_id": member.member_id,
        "owner_scope": member.owner_scope,
        "account_kind": member.account_kind,
        "canonical_name": member.canonical_name,
        "bio": member.bio,
        "qq_ids": list(member.qq_ids),
        "aliases": list(member.aliases),
        "status": member.status,
        "version": member.version,
        "writer": "auto_dream",
    }


@dataclass(frozen=True, slots=True)
class AutoDreamProfileToolsetDeps:
    """Strictly typed dependencies for :class:`AutoDreamProfileToolset`."""

    profile_service: ProfileService
    group_id: str
    evidence_resolver: EvidenceResolver
    ledger: AutoDreamRunLedger
    assert_write_allowed: Callable[[Sequence[str]], None] | None = None
    profiles_config: MemberProfilesConfig | None = None
    sensitive_filter: SensitiveFilter | None = None
    dry_run: bool = False
    force_self_authored_for_all: bool = False
    auto_create_members: bool = False
    auto_create_max_per_run: int = 3
    unregistered_candidates: tuple[UnregisteredSpeakerCandidate, ...] = ()


class AutoDreamProfileToolset:
    """Auto-dream member-profile lookup, create_member, upsert_fact, and retire_fact tools."""

    def __init__(self, deps: AutoDreamProfileToolsetDeps) -> None:
        self.deps = deps
        self._group_id = str(deps.group_id).strip()
        self._config = deps.profiles_config or MemberProfilesConfig()
        self._conflict_counts: dict[str, int] = {}
        self._candidates_by_qq: dict[str, UnregisteredSpeakerCandidate] = {
            c.qq_id: c for c in deps.unregistered_candidates
        }
        self._created_qqs: set[str] = set()
        self._dry_created_members: dict[str, EffectiveMember] = {}
        self._actor = ProfileActor(
            user_id="",
            tier=ProfileStickyLevel.AUTO_DREAM,
            writer="auto_dream",
            source_kind="history_evidence",
        )

    def _serialize_member(self, member: EffectiveMember) -> dict[str, Any]:
        return serialize_member_for_tools(
            self.deps.profile_service,
            self._group_id,
            member,
            actor=self._actor,
            config=self._config,
            sensitive_filter=self.deps.sensitive_filter,
            include_auto_dream_fields=True,
            force_self_authored_for_all=self.deps.force_self_authored_for_all,
        )

    def _make_before_commit_check(self, message_ids: Sequence[str] = ()) -> Callable[[], None]:
        guarded = [str(m).strip() for m in message_ids if str(m).strip()]

        def _check() -> None:
            if self.deps.assert_write_allowed is not None:
                self.deps.assert_write_allowed(guarded)

        return _check

    def _conflict_response(self, target_key: str, member_id: str, exc: ProfileConflictError) -> str:
        count = self._conflict_counts.get(target_key, 0) + 1
        self._conflict_counts[target_key] = count
        latest = self.deps.profile_service.get_member(
            self._group_id, member_id, include_hidden=False
        )
        latest_payload = self._serialize_member(latest) if latest is not None else None
        if count > _MAX_VERSION_CONFLICT_RETRIES:
            return _json_dumps({
                "ok": False,
                "error": "version_conflict_retry_exhausted",
                "message": "版本冲突已达到最大重试次数（1 次），请停止写入并汇报现状。",
                "expected_version": exc.expected_version,
                "actual_version": exc.actual_version,
                "latest": latest_payload,
            })
        return _json_dumps({
            "ok": False,
            "error": "version_conflict",
            "message": str(exc),
            "expected_version": exc.expected_version,
            "actual_version": exc.actual_version,
            "retries_remaining": _MAX_VERSION_CONFLICT_RETRIES - count + 1,
            "latest": latest_payload,
        })

    # ── Read Handlers ────────────────────────────────────────────────────────

    async def handle_search_members(
        self, arguments: dict[str, Any], _context: ToolExecutionContext
    ) -> str:
        query = str(arguments.get("query") or "").strip()
        if not query:
            return _json_dumps({
                "ok": False,
                "error": "invalid_arguments",
                "message": "query 不能为空",
            })
        try:
            limit_raw = parse_optional_int(arguments.get("limit"), "limit")
        except ProfileValidationError as exc:
            return _json_dumps({"ok": False, "error": "validation_error", "message": str(exc)})
        limit = max(1, min(limit_raw if limit_raw is not None else 5, 10))
        items = search_members_payload(
            self.deps.profile_service,
            self._group_id,
            query,
            limit=limit,
            sensitive_filter=self.deps.sensitive_filter,
        )
        return _json_dumps({"ok": True, "count": len(items), "items": items})

    async def handle_get_member(
        self, arguments: dict[str, Any], _context: ToolExecutionContext
    ) -> str:
        member_id = str(arguments.get("member_id") or "").strip()
        qq_id = str(arguments.get("qq_id") or "").strip()
        if not member_id and not qq_id:
            return _json_dumps({
                "ok": False,
                "error": "invalid_arguments",
                "message": "member_id 与 qq_id 至少提供一项",
            })
        member: EffectiveMember | None = None
        if member_id:
            member = self.deps.profile_service.get_member(
                self._group_id, member_id, include_hidden=False
            )
        elif qq_id:
            member = self.deps.profile_service.get_member_by_qq(
                self._group_id, qq_id, include_hidden=False
            )
        if member is None:
            return _json_dumps({
                "ok": False,
                "error": "not_found",
                "message": "未找到匹配的活跃成员档案",
            })
        return _json_dumps({"ok": True, "member": self._serialize_member(member)})

    # ── Write Handlers ───────────────────────────────────────────────────────

    def _locate_existing_fact(
        self, existing: EffectiveMember, fact_id: int | None, fact_key: str
    ) -> tuple[MemberFactRecord | None, str | None]:
        if fact_id is not None:
            found = next((f for f in existing.facts if f.id == int(fact_id)), None)
            if found is not None:
                return found, None
            raw = self.deps.profile_service.store.get_fact_record(int(fact_id))
            if (
                raw is None
                or raw.member_id != existing.member_id
                or raw.scope_key not in {"global", self._group_id}
            ):
                return None, f"事实条目不存在：#{fact_id}"
            return raw, None
        if fact_key:
            found = next(
                (f for f in existing.facts if f.fact_key == fact_key and f.status == "active"),
                None,
            )
            return found, None
        return None, None

    async def handle_upsert_fact(
        self, arguments: dict[str, Any], _context: ToolExecutionContext
    ) -> str:
        member_id = str(arguments.get("member_id") or "").strip()
        content = arguments.get("content")
        if not member_id or not isinstance(content, str) or not content.strip():
            return _json_dumps({
                "ok": False,
                "error": "invalid_arguments",
                "message": "member_id 与非空 content 均为必填项",
            })
        if len(content.strip()) > FACT_MAX_LENGTH:
            return _json_dumps({
                "ok": False,
                "error": "validation_error",
                "message": f"事实条目不能超过 {FACT_MAX_LENGTH} 字",
            })
        try:
            fact_id = parse_optional_int(arguments.get("fact_id"), "fact_id")
            expected_version = parse_optional_int(
                arguments.get("expected_version"), "expected_version"
            )
        except ProfileValidationError as exc:
            return _json_dumps({"ok": False, "error": "validation_error", "message": str(exc)})

        category = str(arguments.get("category") or "general").strip() or "general"
        if category not in VALID_FACT_CATEGORIES:
            return _json_dumps({
                "ok": False,
                "error": "validation_error",
                "message": f"非法的事实分类：{category!r}",
            })
        fact_key = str(arguments.get("fact_key") or "").strip()[:64]
        reason = str(arguments.get("reason") or "").strip()[:120]

        existing = self.deps.profile_service.get_member(
            self._group_id, member_id, include_hidden=False
        )
        if existing is None and self.deps.dry_run:
            existing = self._dry_created_members.get(member_id)
        if existing is None:
            return _json_dumps({
                "ok": False,
                "error": "not_found",
                "message": f"成员档案不存在：{member_id}",
            })

        existing_fact, missing_err = self._locate_existing_fact(existing, fact_id, fact_key)
        if missing_err is not None:
            return _json_dumps({"ok": False, "error": "not_found", "message": missing_err})

        is_edit = existing_fact is not None
        action = "update" if is_edit else "create"
        floor = self.deps.profile_service.target_privilege_floor(
            account_kind=existing.account_kind,
            qq_ids=existing.qq_ids,
            scope_key=self._group_id,
        )
        protected_non_human = self.deps.profile_service.is_target_protected_non_human(
            account_kind=existing.account_kind,
            qq_ids=existing.qq_ids,
        )

        try:
            check_field_permission(
                self._actor,
                scope_key=self._group_id,
                field_name="fact_edit" if is_edit else "fact_add",
                target_floor=floor,
                locked_level=existing.locked_level,
                field_sticky=existing_fact.sticky_level if existing_fact is not None else 0,
                is_target_self=False,
                is_protected_non_human=protected_non_human,
                fact_writer=existing_fact.writer if existing_fact is not None else "",
                fact_scope_key=existing_fact.scope_key if existing_fact is not None else "",
                self_authored_evidence_verified=True,
            )
        except ProfilePermissionError as exc:
            return _json_dumps({"ok": False, "error": "permission_denied", "message": str(exc)})

        require_self = (
            self.deps.force_self_authored_for_all
            or self.deps.profile_service.is_self_authored_required(
                self._group_id, existing, self._actor
            )
        )
        try:
            resolved = self.deps.evidence_resolver.resolve(
                arguments.get("evidence_refs"),
                target_qq_ids=existing.qq_ids,
                require_self_authored=require_self,
                reject_bot_only=True,
            )
        except EvidenceResolutionError as exc:
            if exc.code == "source_recalled":
                self.deps.ledger.record_skip("recalled")
            return _json_dumps({"ok": False, "error": exc.code, "message": exc.message})

        platform_refs = list(resolved.platform_message_ids)
        before_commit = self._make_before_commit_check(platform_refs)
        before_json = (
            _json_dumps(fact_to_snapshot(existing_fact)) if existing_fact is not None else None
        )

        if self.deps.dry_run:
            return self._simulate_upsert_fact(
                existing=existing,
                existing_fact=existing_fact,
                action=action,
                content=content,
                category=category,
                fact_key=fact_key,
                expected_version=expected_version,
                floor=floor,
                protected_non_human=protected_non_human,
                resolved=resolved,
                before_commit=before_commit,
                before_json=before_json,
                reason=reason,
            )

        intent_id = self.deps.ledger.begin_fact_mutation(
            action=action,
            target_id=str(existing_fact.id) if existing_fact is not None else "pending",
            member_id=member_id,
            before_json=before_json,
            evidence_refs=resolved.raw_refs,
            reason=reason,
        )
        try:
            fact_rec = self.deps.profile_service.upsert_fact(
                self._group_id,
                member_id,
                actor=self._actor,
                content=content,
                fact_id=fact_id,
                expected_version=expected_version,
                category=category,
                fact_key=fact_key,
                source_message_id=resolved.primary_message_id,
                evidence_refs=platform_refs,
                config=self._config,
                guarded_message_ids=platform_refs,
                before_commit_check=before_commit,
                self_authored_evidence_verified=resolved.all_self_authored,
            )
        except ParentCancelled:
            self.deps.ledger.abort_fact_mutation(intent_id)
            raise
        except ProfileRecallBlockedError as exc:
            self.deps.ledger.abort_fact_mutation(intent_id)
            self.deps.ledger.record_skip("recalled")
            return _json_dumps({"ok": False, "error": "source_recalled", "message": str(exc)})
        except ProfileConflictError as exc:
            self.deps.ledger.abort_fact_mutation(intent_id)
            self.deps.ledger.record_skip("conflict")
            if exc.code == "version_conflict":
                return self._conflict_response(f"fact:{fact_id or member_id}", member_id, exc)
            return _json_dumps({"ok": False, "error": exc.code or "conflict", "message": str(exc)})
        except ProfilePermissionError as exc:
            self.deps.ledger.abort_fact_mutation(intent_id)
            return _json_dumps({"ok": False, "error": "permission_denied", "message": str(exc)})
        except ProfileNotFoundError as exc:
            self.deps.ledger.abort_fact_mutation(intent_id)
            return _json_dumps({"ok": False, "error": "not_found", "message": str(exc)})
        except ProfileValidationError as exc:
            self.deps.ledger.abort_fact_mutation(intent_id)
            return _json_dumps({"ok": False, "error": "validation_error", "message": str(exc)})
        except BaseException:
            self.deps.ledger.abort_fact_mutation(intent_id)
            raise

        self.deps.ledger.confirm_fact_mutation(
            intent_id,
            action=action,
            target_id=str(fact_rec.id),
            after_json=_json_dumps(fact_to_snapshot(fact_rec)),
        )
        return _json_dumps({
            "ok": True,
            "fact": {
                "fact_id": fact_rec.id,
                "member_id": fact_rec.member_id,
                "version": fact_rec.version,
                "category": fact_rec.category,
                "content": scrub_profile_text(fact_rec.content, self.deps.sensitive_filter),
                "source_message_id": fact_rec.source_message_id,
                "sticky_level": fact_rec.sticky_level,
            },
        })

    def _simulate_upsert_fact(
        self,
        *,
        existing: EffectiveMember,
        existing_fact: MemberFactRecord | None,
        action: str,
        content: str,
        category: str,
        fact_key: str,
        expected_version: int | None,
        floor: ProfileStickyLevel,
        protected_non_human: bool,
        resolved: Any,
        before_commit: Callable[[], None],
        before_json: str | None,
        reason: str,
    ) -> str:
        member_id = existing.member_id
        is_edit = existing_fact is not None
        try:
            clean_content = validate_fact_content(
                content,
                scope_key=self._group_id,
                is_admin=False,
                check_sensitive=True,
                sensitive_filter=self.deps.sensitive_filter,
            )
            check_field_permission(
                self._actor,
                scope_key=self._group_id,
                field_name="fact_edit" if is_edit else "fact_add",
                target_floor=floor,
                locked_level=existing.locked_level,
                field_sticky=existing_fact.sticky_level if existing_fact is not None else 0,
                is_target_self=False,
                is_protected_non_human=protected_non_human,
                fact_writer=existing_fact.writer if existing_fact is not None else "",
                fact_scope_key=existing_fact.scope_key if existing_fact is not None else "",
                self_authored_evidence_verified=resolved.all_self_authored,
            )
            if is_edit and existing_fact is not None:
                if expected_version is not None and existing_fact.version != int(expected_version):
                    raise ProfileConflictError(
                        f"事实条目版本冲突（期望 v{expected_version}，"
                        f"实际 v{existing_fact.version}）",
                        code="version_conflict",
                        expected_version=int(expected_version),
                        actual_version=existing_fact.version,
                    )
            else:
                active_count = sum(1 for f in existing.facts if f.status == "active")
                if active_count >= self._config.max_facts_per_member:
                    limit = self._config.max_facts_per_member
                    raise ProfileValidationError(f"该成员在本群的活跃事实已达上限（{limit} 条）")
            before_commit()
        except ParentCancelled:
            raise
        except ProfileRecallBlockedError as exc:
            self.deps.ledger.record_skip("recalled")
            return _json_dumps({"ok": False, "error": "source_recalled", "message": str(exc)})
        except ProfileConflictError as exc:
            self.deps.ledger.record_skip("conflict")
            if exc.code == "version_conflict":
                key = f"fact:{existing_fact.id if existing_fact else member_id}"
                return self._conflict_response(key, member_id, exc)
            return _json_dumps({"ok": False, "error": exc.code or "conflict", "message": str(exc)})
        except ProfilePermissionError as exc:
            return _json_dumps({"ok": False, "error": "permission_denied", "message": str(exc)})
        except ProfileValidationError as exc:
            return _json_dumps({"ok": False, "error": "validation_error", "message": str(exc)})

        sim_version = (existing_fact.version + 1) if existing_fact is not None else 1
        dry_target_id = (
            f"dry:fact:{existing_fact.id}"
            if existing_fact is not None
            else f"dry:fact:new:{self.deps.ledger.peek_next_seq()}"
        )
        after_snap = {
            "id": existing_fact.id if existing_fact is not None else None,
            "member_id": member_id,
            "scope_key": self._group_id,
            "category": category,
            "fact_key": fact_key or (existing_fact.fact_key if existing_fact else ""),
            "content": clean_content,
            "status": "active",
            "version": sim_version,
            "sticky_level": 0,
            "source_message_id": resolved.primary_message_id,
            "writer": "auto_dream",
            "evidence_refs": list(resolved.platform_message_ids),
        }
        self.deps.ledger.record_dry_run_mutation(
            target_domain="member_fact",
            action=action,
            target_id=dry_target_id,
            member_id=member_id,
            before_json=before_json,
            after_json=_json_dumps(after_snap),
            evidence_refs=resolved.raw_refs,
            reason=reason,
        )
        return _json_dumps({
            "ok": True,
            "dry_run": True,
            "fact": {
                "fact_id": dry_target_id,
                "member_id": member_id,
                "version": sim_version,
                "category": category,
                "content": scrub_profile_text(clean_content, self.deps.sensitive_filter),
                "source_message_id": resolved.primary_message_id,
                "sticky_level": 0,
            },
        })

    async def handle_retire_fact(
        self, arguments: dict[str, Any], _context: ToolExecutionContext
    ) -> str:
        member_id = str(arguments.get("member_id") or "").strip()
        if not member_id:
            return _json_dumps({
                "ok": False,
                "error": "invalid_arguments",
                "message": "member_id 不能为空",
            })
        try:
            fact_id = parse_optional_int(arguments.get("fact_id"), "fact_id")
            expected_version = parse_optional_int(
                arguments.get("expected_version"), "expected_version"
            )
        except ProfileValidationError as exc:
            return _json_dumps({"ok": False, "error": "validation_error", "message": str(exc)})
        if fact_id is None or fact_id < 1 or expected_version is None or expected_version < 1:
            return _json_dumps({
                "ok": False,
                "error": "invalid_arguments",
                "message": "fact_id 与 expected_version 均须为正整数",
            })
        status = str(arguments.get("status") or "superseded").strip() or "superseded"
        if status not in ("superseded", "deleted"):
            return _json_dumps({
                "ok": False,
                "error": "validation_error",
                "message": "status 仅允许 superseded 或 deleted",
            })
        reason = str(arguments.get("reason") or "").strip()[:120]

        existing = self.deps.profile_service.get_member(
            self._group_id, member_id, include_hidden=False
        )
        if existing is None and self.deps.dry_run:
            existing = self._dry_created_members.get(member_id)
        if existing is None:
            return _json_dumps({
                "ok": False,
                "error": "not_found",
                "message": f"成员档案不存在：{member_id}",
            })
        existing_fact = next((f for f in existing.facts if f.id == int(fact_id)), None)
        if existing_fact is None:
            raw_fact = self.deps.profile_service.store.get_fact_record(int(fact_id))
            if raw_fact is None or raw_fact.member_id != member_id:
                return _json_dumps({
                    "ok": False,
                    "error": "not_found",
                    "message": f"事实条目不存在：#{fact_id}",
                })
            existing_fact = raw_fact

        before_commit = self._make_before_commit_check()
        before_json = _json_dumps(fact_to_snapshot(existing_fact))

        if self.deps.dry_run:
            return self._simulate_retire_fact(
                existing=existing,
                existing_fact=existing_fact,
                expected_version=expected_version,
                status=status,
                before_commit=before_commit,
                before_json=before_json,
                reason=reason,
            )

        intent_id = self.deps.ledger.begin_fact_mutation(
            action="retire",
            target_id=str(fact_id),
            member_id=member_id,
            before_json=before_json,
            evidence_refs=(),
            reason=reason,
        )
        try:
            _before_rec, after_rec = self.deps.profile_service.retire_auto_dream_fact(
                self._group_id,
                member_id,
                fact_id,
                actor=self._actor,
                expected_version=expected_version,
                status=status,  # type: ignore[arg-type]
                before_commit_check=before_commit,
            )
        except ParentCancelled:
            self.deps.ledger.abort_fact_mutation(intent_id)
            raise
        except ProfileRecallBlockedError as exc:
            self.deps.ledger.abort_fact_mutation(intent_id)
            self.deps.ledger.record_skip("recalled")
            return _json_dumps({"ok": False, "error": "source_recalled", "message": str(exc)})
        except ProfileConflictError as exc:
            self.deps.ledger.abort_fact_mutation(intent_id)
            self.deps.ledger.record_skip("conflict")
            if exc.code == "version_conflict":
                return self._conflict_response(f"fact:{fact_id}", member_id, exc)
            return _json_dumps({"ok": False, "error": exc.code or "conflict", "message": str(exc)})
        except ProfilePermissionError as exc:
            self.deps.ledger.abort_fact_mutation(intent_id)
            return _json_dumps({"ok": False, "error": "permission_denied", "message": str(exc)})
        except ProfileNotFoundError as exc:
            self.deps.ledger.abort_fact_mutation(intent_id)
            return _json_dumps({"ok": False, "error": "not_found", "message": str(exc)})
        except ProfileValidationError as exc:
            self.deps.ledger.abort_fact_mutation(intent_id)
            return _json_dumps({"ok": False, "error": "validation_error", "message": str(exc)})
        except BaseException:
            self.deps.ledger.abort_fact_mutation(intent_id)
            raise

        self.deps.ledger.confirm_fact_mutation(
            intent_id,
            action="retire",
            target_id=str(after_rec.id),
            after_json=_json_dumps(fact_to_snapshot(after_rec)),
        )
        return _json_dumps({
            "ok": True,
            "fact": {
                "fact_id": after_rec.id,
                "member_id": after_rec.member_id,
                "status": after_rec.status,
                "version": after_rec.version,
            },
        })

    def _simulate_retire_fact(
        self,
        *,
        existing: EffectiveMember,
        existing_fact: MemberFactRecord,
        expected_version: int,
        status: str,
        before_commit: Callable[[], None],
        before_json: str,
        reason: str,
    ) -> str:
        fact_id = existing_fact.id
        member_id = existing.member_id
        try:
            if existing_fact.scope_key != self._group_id:
                raise ProfilePermissionError("auto-dream 仅允许操作本群自写的低粘滞事实")
            if existing_fact.status != "active":
                raise ProfileConflictError(
                    f"事实条目 #{fact_id} 当前状态为 {existing_fact.status}，无法退役",
                    code="state_conflict",
                    expected_version=expected_version,
                    actual_version=existing_fact.version,
                )
            floor = self.deps.profile_service.target_privilege_floor(
                account_kind=existing.account_kind,
                qq_ids=existing.qq_ids,
                scope_key=self._group_id,
            )
            protected = self.deps.profile_service.is_target_protected_non_human(
                account_kind=existing.account_kind,
                qq_ids=existing.qq_ids,
            )
            check_field_permission(
                self._actor,
                scope_key=self._group_id,
                field_name="fact_retire",
                target_floor=floor,
                locked_level=existing.locked_level,
                field_sticky=existing_fact.sticky_level,
                is_target_self=False,
                is_protected_non_human=protected,
                fact_writer=existing_fact.writer,
                fact_scope_key=existing_fact.scope_key,
            )
            if existing_fact.version != expected_version:
                raise ProfileConflictError(
                    f"事实条目版本冲突（期望 v{expected_version}，"
                    f"实际 v{existing_fact.version}）",
                    code="version_conflict",
                    expected_version=expected_version,
                    actual_version=existing_fact.version,
                )
            before_commit()
        except ParentCancelled:
            raise
        except ProfileRecallBlockedError as exc:
            self.deps.ledger.record_skip("recalled")
            return _json_dumps({"ok": False, "error": "source_recalled", "message": str(exc)})
        except ProfileConflictError as exc:
            self.deps.ledger.record_skip("conflict")
            if exc.code == "version_conflict":
                return self._conflict_response(f"fact:{fact_id}", member_id, exc)
            return _json_dumps({"ok": False, "error": exc.code or "conflict", "message": str(exc)})
        except ProfilePermissionError as exc:
            return _json_dumps({"ok": False, "error": "permission_denied", "message": str(exc)})

        after_snap = {
            **fact_to_snapshot(existing_fact),
            "status": status,
            "version": existing_fact.version + 1,
        }
        dry_target_id = f"dry:fact:{fact_id}"
        self.deps.ledger.record_dry_run_mutation(
            target_domain="member_fact",
            action="retire",
            target_id=dry_target_id,
            member_id=member_id,
            before_json=before_json,
            after_json=_json_dumps(after_snap),
            evidence_refs=(),
            reason=reason,
        )
        return _json_dumps({
            "ok": True,
            "dry_run": True,
            "fact": {
                "fact_id": dry_target_id,
                "member_id": member_id,
                "status": status,
                "version": existing_fact.version + 1,
            },
        })

    def _parse_create_member_args(
        self, arguments: dict[str, Any]
    ) -> tuple[str, str, str, list[str], str]:
        raw_qq = arguments.get("qq_id")
        raw_name = arguments.get("canonical_name")
        if not isinstance(raw_qq, str) or not raw_qq.strip():
            raise ProfileValidationError("qq_id 必须为非空字符串")
        if not isinstance(raw_name, str) or not raw_name.strip():
            raise ProfileValidationError("canonical_name 必须为非空字符串")
        qq_id = validate_qq_id(raw_qq)
        clean_name = validate_canonical_name(
            raw_name,
            scope_key=self._group_id,
            is_admin=False,
            check_sensitive=True,
            sensitive_filter=self.deps.sensitive_filter,
        )
        raw_bio = arguments.get("bio")
        if raw_bio is None:
            clean_bio = ""
        elif isinstance(raw_bio, str):
            clean_bio = validate_bio(
                raw_bio,
                scope_key=self._group_id,
                is_admin=False,
                check_sensitive=True,
                sensitive_filter=self.deps.sensitive_filter,
            )
        else:
            raise ProfileValidationError("bio 必须为字符串")

        raw_aliases = arguments.get("aliases")
        clean_aliases: list[str] = []
        if raw_aliases is not None:
            if not isinstance(raw_aliases, list):
                raise ProfileValidationError("aliases 必须为字符串数组")
            seen_aliases: set[str] = {clean_name.casefold()}
            for item in raw_aliases:
                if not isinstance(item, str) or isinstance(item, bool):
                    raise ProfileValidationError("aliases 中的元素必须为字符串")
                cleaned = validate_alias(
                    item,
                    scope_key=self._group_id,
                    is_admin=False,
                    check_sensitive=True,
                    sensitive_filter=self.deps.sensitive_filter,
                )
                if cleaned.casefold() not in seen_aliases:
                    seen_aliases.add(cleaned.casefold())
                    clean_aliases.append(cleaned)
            if len(clean_aliases) > MAX_ALIASES_PER_MEMBER:
                raise ProfileValidationError(
                    f"单个成员最多保留 {MAX_ALIASES_PER_MEMBER} 个别名"
                )
        reason = str(arguments.get("reason") or "").strip()[:120]
        return qq_id, clean_name, clean_bio, clean_aliases, reason

    def _is_qq_already_claimed(self, qq_id: str) -> bool:
        for scope in (self._group_id, GLOBAL_SCOPE_KEY):
            for member in self.deps.profile_service.list_members(scope, include_hidden=True):
                if qq_id in member.qq_ids:
                    return True
        return False

    async def handle_create_member(
        self, arguments: dict[str, Any], _context: ToolExecutionContext
    ) -> str:
        if not self.deps.auto_create_members:
            return _json_dumps({
                "ok": False,
                "error": "permission_denied",
                "message": "当前配置未开启后台整理自动建档功能",
            })
        if self.deps.ledger.create_member_count >= max(1, int(self.deps.auto_create_max_per_run)):
            return _json_dumps({
                "ok": False,
                "error": "create_member_limit_reached",
                "message": (
                    f"单次运行自动建档上限（{self.deps.auto_create_max_per_run} 名）已满，"
                    "请停止继续建档"
                ),
            })

        try:
            qq_id, clean_name, clean_bio, clean_aliases, reason = (
                self._parse_create_member_args(arguments)
            )
        except ProfileValidationError as exc:
            return _json_dumps({"ok": False, "error": "validation_error", "message": str(exc)})

        if qq_id not in self._candidates_by_qq:
            return _json_dumps({
                "ok": False,
                "error": "candidate_not_eligible",
                "message": (
                    f"QQ {qq_id} 不在本轮活跃未建档候选名单内"
                    "（未达发言门槛、已建档/已隐藏或属受保护账号）"
                ),
            })
        if qq_id in self._created_qqs:
            return _json_dumps({
                "ok": False,
                "error": "duplicate_member_create",
                "message": f"本次运行已为 QQ {qq_id} 建档，无需重复创建",
            })

        floor = self.deps.profile_service.target_privilege_floor(
            account_kind="person",
            qq_ids=[qq_id],
            scope_key=self._group_id,
        )
        protected_non_human = self.deps.profile_service.is_target_protected_non_human(
            account_kind="person",
            qq_ids=[qq_id],
        )
        require_all_self = bool(
            self.deps.force_self_authored_for_all or floor >= ProfileStickyLevel.GROUP_ADMIN
        )

        try:
            resolved = self.deps.evidence_resolver.resolve(
                arguments.get("evidence_refs"),
                target_qq_ids=[qq_id],
                require_self_authored=require_all_self,
                reject_bot_only=True,
            )
        except EvidenceResolutionError as exc:
            if exc.code == "source_recalled":
                self.deps.ledger.record_skip("recalled")
            return _json_dumps({"ok": False, "error": exc.code, "message": exc.message})

        if not any(row.user_id == qq_id for row in resolved.rows):
            return _json_dumps({
                "ok": False,
                "error": "self_authored_evidence_required",
                "message": "自动建档至少需要包含 1 条目标成员本人亲口发送的证据消息",
            })

        try:
            check_field_permission(
                self._actor,
                scope_key=self._group_id,
                field_name="create_member",
                target_floor=floor,
                locked_level=0,
                is_target_registered=False,
                is_protected_non_human=protected_non_human,
                self_authored_evidence_verified=resolved.all_self_authored,
            )
        except ProfilePermissionError as exc:
            return _json_dumps({"ok": False, "error": "permission_denied", "message": str(exc)})

        platform_refs = list(resolved.platform_message_ids)
        before_commit = self._make_before_commit_check(platform_refs)

        if self.deps.dry_run:
            return self._simulate_create_member(
                qq_id=qq_id,
                clean_name=clean_name,
                clean_bio=clean_bio,
                clean_aliases=clean_aliases,
                resolved=resolved,
                before_commit=before_commit,
                reason=reason,
            )

        intent_id = self.deps.ledger.begin_member_mutation(
            evidence_refs=resolved.raw_refs,
            reason=reason,
        )
        try:
            created = self.deps.profile_service.create_member(
                self._group_id,
                actor=self._actor,
                canonical_name=clean_name,
                account_kind="person",
                bio=clean_bio,
                qq_ids=[qq_id],
                aliases=clean_aliases,
                locked_level=0,
                evidence_refs=platform_refs,
                guarded_message_ids=platform_refs,
                before_commit_check=before_commit,
                self_authored_evidence_verified=resolved.all_self_authored,
                check_sensitive=True,
            )
        except ParentCancelled:
            self.deps.ledger.abort_member_mutation(intent_id)
            raise
        except ProfileRecallBlockedError as exc:
            self.deps.ledger.abort_member_mutation(intent_id)
            self.deps.ledger.record_skip("recalled")
            return _json_dumps({"ok": False, "error": "source_recalled", "message": str(exc)})
        except ProfileConflictError as exc:
            self.deps.ledger.abort_member_mutation(intent_id)
            self.deps.ledger.record_skip("conflict")
            return _json_dumps({"ok": False, "error": exc.code or "conflict", "message": str(exc)})
        except ProfilePermissionError as exc:
            self.deps.ledger.abort_member_mutation(intent_id)
            return _json_dumps({"ok": False, "error": "permission_denied", "message": str(exc)})
        except ProfileValidationError as exc:
            self.deps.ledger.abort_member_mutation(intent_id)
            return _json_dumps({"ok": False, "error": "validation_error", "message": str(exc)})
        except BaseException:
            self.deps.ledger.abort_member_mutation(intent_id)
            raise

        self._created_qqs.add(qq_id)
        self.deps.ledger.confirm_member_mutation(
            intent_id,
            member_id=created.member_id,
            after_json=_json_dumps(_member_to_snapshot(created)),
        )
        return _json_dumps({"ok": True, "member": self._serialize_member(created)})

    def _simulate_create_member(
        self,
        *,
        qq_id: str,
        clean_name: str,
        clean_bio: str,
        clean_aliases: list[str],
        resolved: Any,
        before_commit: Callable[[], None],
        reason: str,
    ) -> str:
        try:
            if self._is_qq_already_claimed(qq_id):
                raise ProfileConflictError(
                    f"QQ {qq_id} 在本群或全局已有成员档案（含已隐藏条目），auto-dream 禁止重复建档",
                    code="qq_already_exists",
                )
            before_commit()
        except ParentCancelled:
            raise
        except ProfileRecallBlockedError as exc:
            self.deps.ledger.record_skip("recalled")
            return _json_dumps({"ok": False, "error": "source_recalled", "message": str(exc)})
        except ProfileConflictError as exc:
            self.deps.ledger.record_skip("conflict")
            return _json_dumps({"ok": False, "error": exc.code or "conflict", "message": str(exc)})

        dry_member_id = f"dry:member:new:{self.deps.ledger.peek_next_seq()}"
        after_snap = {
            "member_id": dry_member_id,
            "owner_scope": self._group_id,
            "account_kind": "person",
            "canonical_name": clean_name,
            "bio": clean_bio,
            "qq_ids": [qq_id],
            "aliases": list(clean_aliases),
            "status": "active",
            "version": 1,
            "writer": "auto_dream",
        }
        self.deps.ledger.record_dry_run_mutation(
            target_domain="member",
            action="create",
            target_id=dry_member_id,
            member_id=dry_member_id,
            before_json=None,
            after_json=_json_dumps(after_snap),
            evidence_refs=resolved.raw_refs,
            reason=reason,
        )
        self._created_qqs.add(qq_id)
        self._dry_created_members[dry_member_id] = EffectiveMember(
            member_id=dry_member_id,
            owner_scope=self._group_id,
            effective_scope=self._group_id,
            account_kind="person",
            canonical_name=clean_name,
            bio=clean_bio,
            qq_ids=(qq_id,),
            qq_bindings=(),
            aliases=tuple(clean_aliases),
            alias_records=(),
            facts=(),
            version=1,
            base_version=1,
            override_version=None,
            name_sticky_level=0,
            bio_sticky_level=0,
            locked_level=0,
            status="active",
        )
        return _json_dumps({
            "ok": True,
            "dry_run": True,
            "member": {
                "member_id": dry_member_id,
                "canonical_name": scrub_profile_text(clean_name, self.deps.sensitive_filter),
                "qq_ids": [qq_id],
                "aliases": [
                    scrub_profile_text(a, self.deps.sensitive_filter) for a in clean_aliases
                ],
                "bio": scrub_profile_text(clean_bio, self.deps.sensitive_filter),
                "version": 1,
            },
        })

    def build_tool_specs(self) -> list[tuple[LLMToolSpec, Any]]:
        specs: list[tuple[LLMToolSpec, Any]] = [
            (
                LLMToolSpec(
                    name=ARCHIVIST_SEARCH_MEMBERS_TOOL,
                    description="按标准名、别名或 QQ 号检索本群生效的成员档案列表。",
                    input_schema={
                        "type": "object",
                        "properties": {
                            "query": {
                                "type": "string",
                                "description": "搜索词（名字、别名或 QQ 号）。",
                            },
                            "limit": {
                                "type": "integer",
                                "description": "最多返回条数（1-10，默认 5）。",
                            },
                        },
                        "required": ["query"],
                    },
                ),
                self.handle_search_members,
            ),
            (
                LLMToolSpec(
                    name=ARCHIVIST_GET_MEMBER_TOOL,
                    description=(
                        "读取单个成员在本群的完整有效档案、逐条活跃事实，以及 auto-dream 对应的"
                        " editable_fields / self_authored_required。"
                    ),
                    input_schema={
                        "type": "object",
                        "properties": {
                            "member_id": {"type": "string", "description": "成员档案 ID。"},
                            "qq_id": {"type": "string", "description": "成员 QQ 号。"},
                        },
                        "required": [],
                    },
                ),
                self.handle_get_member,
            ),
            (
                LLMToolSpec(
                    name=ARCHIVIST_UPSERT_FACT_TOOL,
                    description=(
                        "新增或更新一条本群成员低粘滞个人事实（<=120 字）。"
                        "必须提供来自增量窗口或历史工具的非空 hr1. 证据引用列表（evidence_refs）"
                        "与简短理由（reason）。更新既有自写事实时须传 fact_id 与 expected_version。"
                    ),
                    input_schema={
                        "type": "object",
                        "properties": {
                            "member_id": {"type": "string", "description": "目标成员 ID。"},
                            "fact_id": {
                                "type": "integer",
                                "description": "更新既有本群自写事实时传入其 ID。",
                            },
                            "expected_version": {
                                "type": "integer",
                                "description": "更新既有事实时的整数乐观锁版本。",
                            },
                            "content": {
                                "type": "string",
                                "description": "客观简洁的个人事实（<=120 字）。",
                            },
                            "category": {
                                "type": "string",
                                "enum": _FACT_CATEGORIES_LIST,
                                "description": "事实分类，默认 general。",
                            },
                            "fact_key": {
                                "type": "string",
                                "description": "可选事实键名，用于同主题去重更新。",
                            },
                            "evidence_refs": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "必填：1-8 条真实 hr1.<uuid8>.<row_id> 证据引用。",
                            },
                            "reason": {
                                "type": "string",
                                "description": "本次写入或更新的简短整理理由（<=120 字）。",
                            },
                        },
                        "required": ["member_id", "content", "evidence_refs", "reason"],
                    },
                ),
                self.handle_upsert_fact,
            ),
            (
                LLMToolSpec(
                    name=ARCHIVIST_RETIRE_FACT_TOOL,
                    description=(
                        "退役一条本群由 auto-dream 自写的过时低粘滞事实"
                        "（仅限 sticky=0 且 writer=auto_dream）。"
                    ),
                    input_schema={
                        "type": "object",
                        "properties": {
                            "member_id": {"type": "string", "description": "目标成员 ID。"},
                            "fact_id": {"type": "integer", "description": "待退役的事实 ID。"},
                            "expected_version": {
                                "type": "integer",
                                "description": "待退役事实的当前整数版本号。",
                            },
                            "status": {
                                "type": "string",
                                "enum": ["superseded", "deleted"],
                                "description": "退役状态，默认 superseded。",
                            },
                            "reason": {
                                "type": "string",
                                "description": "退役该事实的简短理由（<=120 字）。",
                            },
                        },
                        "required": ["member_id", "fact_id", "expected_version", "reason"],
                    },
                ),
                self.handle_retire_fact,
            ),
        ]
        if self.deps.auto_create_members:
            specs.append((
                LLMToolSpec(
                    name=ARCHIVIST_CREATE_MEMBER_TOOL,
                    description=(
                        "为 <unregistered_active_speakers> 候选名单中的活跃未建档新人"
                        "创建本群成员档案。"
                        "仅在增量窗口明确展现其称呼或身份线索时调用，严禁编造或给路人建档。"
                        "必须提供 1-8 条真实 hr1. 证据引用（至少 1 条由该新人本人发送；"
                        "高权或冷启保守模式下须全部由本人发送）与简短理由。"
                    ),
                    input_schema={
                        "type": "object",
                        "properties": {
                            "qq_id": {
                                "type": "string",
                                "description": "目标新人的 QQ 号（必须位于候选名单内）。",
                            },
                            "canonical_name": {
                                "type": "string",
                                "description": f"简洁客观的标准称呼（<={NAME_MAX_LENGTH} 字）。",
                            },
                            "bio": {
                                "type": "string",
                                "description": (
                                    f"可选：极简客观个人简介（<={BIO_MAX_LENGTH} 字），"
                                    "无明确信息留空。"
                                ),
                            },
                            "aliases": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": (
                                    f"可选：窗口中明确出现的常用别名列表"
                                    f"（单项 <={ALIAS_MAX_LENGTH} 字）。"
                                ),
                            },
                            "evidence_refs": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "必填：1-8 条真实 hr1.<uuid8>.<row_id> 证据引用。",
                            },
                            "reason": {
                                "type": "string",
                                "description": "本次自动建档的简短整理理由（<=120 字）。",
                            },
                        },
                        "required": ["qq_id", "canonical_name", "evidence_refs", "reason"],
                    },
                ),
                self.handle_create_member,
            ))
        return specs


__all__ = [
    "ARCHIVIST_CREATE_MEMBER_TOOL",
    "ARCHIVIST_RETIRE_FACT_TOOL",
    "AutoDreamProfileToolset",
    "AutoDreamProfileToolsetDeps",
]
