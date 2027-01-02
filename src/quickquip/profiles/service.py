"""Unified business facade for member profiles (CRUD, trust rings, import/export, recall)."""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Sequence
import logging
import sqlite3
import time
from typing import Any, Literal, Protocol

from quickquip.common.admins import get_global_admin_qqs
from quickquip.common.sensitive_filter import SensitiveFilter
from quickquip.profiles.config import (
    GLOBAL_SCOPE_KEY,
    MAX_ALIASES_PER_MEMBER,
    MAX_QQ_IDS_PER_MEMBER,
    MemberProfilesConfig,
)
from quickquip.profiles.models import (
    AliasRecord,
    EffectiveMember,
    EffectiveProfileFlags,
    ImportPreview,
    ImportPreviewItem,
    MemberFactRecord,
    MemberProfileGroupFlags,
    ProfileConflictError,
    ProfileNotFoundError,
    ProfilePermissionError,
    ProfileRecallBlockedError,
    ProfileValidationError,
    QQBindingRecord,
    RecallResult,
    VALID_ACCOUNT_KINDS,
    VALID_FACT_CATEGORIES,
)
from quickquip.profiles.permissions import (
    ProfileActor,
    ProfileStickyLevel,
    check_field_permission,
    check_scope_write_permission,
    compute_editable_fields,
    compute_target_privilege_floor,
    is_protected_non_human,
    is_self_authored_evidence_required,
    ratchet_sticky_level,
    validate_lock_level,
)
from quickquip.profiles.sanitize import (
    QQ_PATTERN,
    validate_alias,
    validate_bio,
    validate_canonical_name,
    validate_fact_content,
    validate_qq_id,
)
from quickquip.profiles.store import ProfileStore, normalize_scope_key, query_effective_members
from quickquip.profiles.yaml_codec import (
    ParsedMemberInput,
    ParsedOverrideInput,
    decode_profiles_yaml,
    encode_profiles_yaml,
)

logger = logging.getLogger(__name__)

_UNSET = object()


class RecallChecker(Protocol):
    """External recall oracle injected by composition root (memory tombstones + chat_archive)."""

    def is_recalled(self, scope_key: str, message_id: str) -> bool: ...


class ObservedQQChecker(Protocol):
    """External Ring-2 oracle checking whether a QQ has been observed in a specific group."""

    def is_qq_observed_in_group(self, group_id: str, qq_id: str) -> bool: ...


class ProfileService:
    """Unified business facade over :class:`ProfileStore`."""

    def __init__(
        self,
        store: ProfileStore,
        *,
        recall_checker: RecallChecker | None = None,
        observed_qq_checker: ObservedQQChecker | None = None,
        bot_self_id_provider: Callable[[], str] | None = None,
        global_admins_provider: Callable[[], Collection[str]] | None = None,
        group_owner_provider: Callable[[str], Collection[str]] | None = None,
        group_admin_provider: Callable[[str], Collection[str]] | None = None,
        sensitive_filter: SensitiveFilter | None = None,
    ) -> None:
        self.store = store
        self.recall_checker = recall_checker
        self.observed_qq_checker = observed_qq_checker
        self._bot_self_id_provider = bot_self_id_provider
        self._global_admins_provider = global_admins_provider
        self._group_owner_provider = group_owner_provider
        self._group_admin_provider = group_admin_provider
        self._sensitive_filter = sensitive_filter

    # ── Privilege & Trust Helpers ────────────────────────────────────────────

    def _bot_self_id(self) -> str:
        if self._bot_self_id_provider is not None:
            try:
                provided = str(self._bot_self_id_provider() or "").strip()
                if provided:
                    return provided
            except Exception:
                pass
        try:
            return self.store.get_bot_self_id()
        except Exception:
            return ""

    def bot_self_id(self) -> str:
        """Public accessor for the cached Bot self QQ ID."""
        return self._bot_self_id()

    def _global_admin_qqs(self) -> Collection[str]:
        if self._global_admins_provider is not None:
            return self._global_admins_provider()
        try:
            return get_global_admin_qqs()
        except Exception:
            return ()

    def _group_owner_qqs(self, scope_key: str) -> Collection[str]:
        if scope_key == GLOBAL_SCOPE_KEY:
            return ()
        if self._group_owner_provider is not None:
            try:
                provided = self._group_owner_provider(scope_key)
                if provided:
                    return provided
            except Exception:
                pass
        try:
            owners, _ = self.store.get_group_roles(scope_key)
            return owners
        except Exception:
            return ()

    def _group_admin_qqs(self, scope_key: str) -> Collection[str]:
        if scope_key == GLOBAL_SCOPE_KEY:
            return ()
        if self._group_admin_provider is not None:
            try:
                provided = self._group_admin_provider(scope_key)
                if provided:
                    return provided
            except Exception:
                pass
        try:
            _, admins = self.store.get_group_roles(scope_key)
            return admins
        except Exception:
            return ()

    def is_target_protected_non_human(
        self,
        *,
        account_kind: str,
        qq_ids: Iterable[str],
    ) -> bool:
        return is_protected_non_human(
            account_kind=account_kind,
            target_qq_ids=qq_ids,
            bot_self_id=self._bot_self_id(),
        )

    def target_privilege_floor(
        self,
        *,
        account_kind: str,
        qq_ids: Iterable[str],
        scope_key: str,
    ) -> ProfileStickyLevel:
        return compute_target_privilege_floor(
            account_kind=account_kind,
            target_qq_ids=qq_ids,
            bot_self_id=self._bot_self_id(),
            global_admin_qqs=self._global_admin_qqs(),
            group_owner_qqs=self._group_owner_qqs(scope_key),
            group_admin_qqs=self._group_admin_qqs(scope_key),
        )

    def is_qq_trusted_for_group(
        self,
        group_id: int | str,
        qq_id: int | str,
        *,
        ring1_qqs: Collection[str] = (),
    ) -> bool:
        """Dual-ring ``trusted_qqs`` check (design-spec §5.2).

        Rejects invalid QQ format, bot self ID, synthetic IDs, and unobserved global-only QQs.
        """
        gid = normalize_scope_key(group_id)
        if gid == GLOBAL_SCOPE_KEY:
            return False
        qq = str(qq_id or "").strip()
        if not QQ_PATTERN.fullmatch(qq):
            return False
        bot_id = self._bot_self_id()
        if bot_id and qq == bot_id:
            return False

        # Ring 1: current-turn protocol-authenticated QQs
        if qq in {str(item).strip() for item in ring1_qqs if str(item).strip()}:
            return True

        # Ring 2a: group-owned member or group-scoped binding/override in member_profiles.db
        if self.store.is_qq_bound_in_group_scope(gid, qq):
            return True

        # Ring 2b: external observation (stats_tracker / chat_archive)
        if self.observed_qq_checker is not None:
            try:
                if self.observed_qq_checker.is_qq_observed_in_group(gid, qq):
                    return True
            except Exception:
                logger.warning("profiles: observed_qq_checker failed for %s/%s", gid, qq)
        return False

    def _require_trusted_qq_if_needed(
        self,
        actor: ProfileActor,
        scope_key: str,
        qq_id: str,
        *,
        ring1_qqs: Collection[str] = (),
        enforce_trusted_qqs: bool = False,
    ) -> None:
        if not enforce_trusted_qqs:
            return
        if actor.is_global_admin:
            return
        if not self.is_qq_trusted_for_group(scope_key, qq_id, ring1_qqs=ring1_qqs):
            raise ProfilePermissionError(
                f"QQ {qq_id} 未通过本群双环可信核验（需在当轮协议段或本群历史中实证出现）"
            )

    def assert_messages_not_recalled(
        self, scope_key: str, message_ids: Iterable[str]
    ) -> None:
        """Recall gate intended to run inside ``BEGIN IMMEDIATE`` (design-spec §5.4)."""
        if self.recall_checker is None:
            return
        for raw_mid in message_ids:
            mid = str(raw_mid or "").strip()
            if not mid:
                continue
            if self.recall_checker.is_recalled(scope_key, mid):
                raise ProfileRecallBlockedError(
                    f"源消息 {mid} 已被撤回，中止成员档案写入"
                )

    def _build_recall_guard(
        self,
        scope_key: str,
        guarded_message_ids: Iterable[str] | None,
        extra_check: Callable[[], None] | None = None,
        assert_write_allowed: Callable[[], None] | None = None,
    ) -> Callable[[], None] | None:
        mids = [str(m).strip() for m in (guarded_message_ids or ()) if str(m).strip()]
        if not mids and extra_check is None and assert_write_allowed is None:
            return None

        def _guard() -> None:
            if assert_write_allowed is not None:
                assert_write_allowed()
            if mids:
                self.assert_messages_not_recalled(scope_key, mids)
            if extra_check is not None:
                extra_check()

        return _guard

    # ── Reads ────────────────────────────────────────────────────────────────

    def list_members(
        self,
        scope_key: int | str,
        *,
        include_hidden: bool = False,
        query: str = "",
        include_inactive_facts: bool = False,
    ) -> list[EffectiveMember]:
        members = self.store.list_effective_members(
            str(scope_key),
            include_hidden=include_hidden,
            include_inactive_facts=include_inactive_facts,
        )
        needle = query.strip().casefold()
        if not needle:
            return members
        matched: list[EffectiveMember] = []
        for m in members:
            haystack = (m.canonical_name, *m.aliases, *m.qq_ids, m.bio)
            if any(needle in value.casefold() for value in haystack if value):
                matched.append(m)
        return matched

    def get_member(
        self,
        scope_key: int | str,
        member_id: str,
        *,
        include_hidden: bool = True,
        include_inactive_facts: bool = False,
    ) -> EffectiveMember | None:
        return self.store.get_effective_member(
            str(scope_key),
            member_id,
            include_hidden=include_hidden,
            include_inactive_facts=include_inactive_facts,
        )

    def get_member_by_qq(
        self,
        scope_key: int | str,
        qq_id: int | str,
        *,
        include_hidden: bool = False,
        include_inactive_facts: bool = False,
    ) -> EffectiveMember | None:
        qq = str(qq_id or "").strip()
        if not qq:
            return None
        for m in self.store.list_effective_members(
            str(scope_key),
            include_hidden=include_hidden,
            include_inactive_facts=include_inactive_facts,
        ):
            if qq in m.qq_ids:
                return m
        return None

    def search_members(
        self,
        scope_key: int | str,
        query: str,
        *,
        limit: int = 10,
    ) -> list[EffectiveMember]:
        needle = query.strip().removeprefix("@")
        if needle.startswith("QQ") and needle[2:].isascii() and needle[2:].isdigit():
            needle = needle[2:]
        if not needle or limit <= 0:
            return []
        members = self.store.list_effective_members(str(scope_key), include_hidden=False)
        folded = needle.casefold()
        exact: list[EffectiveMember] = []
        partial: list[EffectiveMember] = []
        for m in members:
            keys = [m.canonical_name, *m.aliases, *m.qq_ids]
            folded_keys = [k.casefold() for k in keys if k]
            if folded in folded_keys:
                exact.append(m)
            elif any(folded in k for k in folded_keys):
                partial.append(m)
        return (exact + partial)[:limit]

    def get_editable_fields(
        self,
        scope_key: int | str,
        member_id: str,
        actor: ProfileActor,
        *,
        config: MemberProfilesConfig | None = None,
    ) -> tuple[list[str], list[str]]:
        norm_scope = normalize_scope_key(scope_key)
        member = self.get_member(norm_scope, member_id, include_hidden=True)
        if member is None:
            raise ProfileNotFoundError(f"成员档案不存在：{member_id}")
        floor = self.target_privilege_floor(
            account_kind=member.account_kind,
            qq_ids=member.qq_ids,
            scope_key=norm_scope,
        )
        protected_non_human = self.is_target_protected_non_human(
            account_kind=member.account_kind,
            qq_ids=member.qq_ids,
        )
        cfg = config or MemberProfilesConfig()
        return compute_editable_fields(
            actor,
            member,
            scope_key=norm_scope,
            target_floor=floor,
            self_bio_enabled=cfg.self_bio_enabled,
            is_protected_non_human=protected_non_human,
        )

    def is_self_authored_required(
        self,
        scope_key: int | str,
        member: EffectiveMember | str,
        actor: ProfileActor,
    ) -> bool:
        """Return True when ``actor`` (``AUTO_DREAM``) needs self-authored evidence for target."""
        norm_scope = normalize_scope_key(scope_key)
        if isinstance(member, str):
            resolved = self.get_member(norm_scope, member, include_hidden=True)
            if resolved is None:
                raise ProfileNotFoundError(f"成员档案不存在：{member}")
            target = resolved
        else:
            target = member
        floor = self.target_privilege_floor(
            account_kind=target.account_kind,
            qq_ids=target.qq_ids,
            scope_key=norm_scope,
        )
        protected_non_human = self.is_target_protected_non_human(
            account_kind=target.account_kind,
            qq_ids=target.qq_ids,
        )
        return is_self_authored_evidence_required(
            actor,
            scope_key=norm_scope,
            target_floor=floor,
            is_protected_non_human=protected_non_human,
            locked_level=target.locked_level,
        )

    # ── Group Flags ──────────────────────────────────────────────────────────

    def get_group_flags(self, scope_key: int | str) -> MemberProfileGroupFlags:
        return self.store.get_group_flags(str(scope_key))

    def set_group_flags(
        self,
        scope_key: int | str,
        *,
        enabled: bool | None | object = _UNSET,
        archivist_write_enabled: bool | None | object = _UNSET,
    ) -> MemberProfileGroupFlags:
        return self.store.set_group_flags(
            str(scope_key),
            enabled=None if enabled is _UNSET else enabled,  # type: ignore[arg-type]
            archivist_write_enabled=(
                None if archivist_write_enabled is _UNSET else archivist_write_enabled  # type: ignore[arg-type]
            ),
            update_enabled=enabled is not _UNSET,
            update_archivist_write=archivist_write_enabled is not _UNSET,
        )

    def resolve_effective_flags(
        self,
        scope_key: int | str,
        config: MemberProfilesConfig | None = None,
    ) -> EffectiveProfileFlags:
        cfg = config or MemberProfilesConfig()
        scope_str = str(scope_key or "").strip()
        is_private = scope_str.startswith("private:")
        flags = self.store.get_group_flags(scope_str)
        enabled = cfg.enabled if flags.enabled is None else flags.enabled
        archivist_write = (
            False
            if is_private or not enabled
            else (
                cfg.archivist_write_enabled
                if flags.archivist_write_enabled is None
                else flags.archivist_write_enabled
            )
        )
        self_bio = False if is_private or not enabled else cfg.self_bio_enabled
        return EffectiveProfileFlags(
            enabled=enabled,
            archivist_write_enabled=archivist_write,
            self_bio_enabled=self_bio,
        )

    # ── Mutations ────────────────────────────────────────────────────────────

    def create_member(
        self,
        scope_key: int | str,
        *,
        actor: ProfileActor,
        canonical_name: str,
        account_kind: str = "person",
        bio: str = "",
        qq_ids: Sequence[str] = (),
        aliases: Sequence[str] = (),
        locked_level: int = 0,
        evidence_refs: Sequence[str] = (),
        ring1_qqs: Collection[str] = (),
        enforce_trusted_qqs: bool = False,
        guarded_message_ids: Iterable[str] = (),
        before_commit_check: Callable[[], None] | None = None,
        assert_write_allowed: Callable[[], None] | None = None,
        self_authored_evidence_verified: bool = False,
        check_sensitive: bool = True,
    ) -> EffectiveMember:
        norm_scope = normalize_scope_key(scope_key)
        if account_kind not in VALID_ACCOUNT_KINDS:
            raise ProfileValidationError(f"非法的 account_kind：{account_kind!r}")
        if account_kind == "special_account" and not actor.is_global_admin:
            raise ProfilePermissionError("仅全局管理员可创建特殊账号档案")
        if locked_level:
            validated_lock = validate_lock_level(locked_level)
            if validated_lock > int(actor.tier):
                raise ProfilePermissionError("无法设置高于自身权限等级的锁定等级")
        else:
            validated_lock = 0

        clean_name = validate_canonical_name(
            canonical_name,
            scope_key=norm_scope,
            is_admin=actor.is_admin,
            check_sensitive=check_sensitive,
            sensitive_filter=self._sensitive_filter,
        )
        clean_bio = validate_bio(
            bio,
            scope_key=norm_scope,
            is_admin=actor.is_admin,
            check_sensitive=check_sensitive,
            sensitive_filter=self._sensitive_filter,
        )
        clean_qqs: list[str] = []
        seen_qqs: set[str] = set()
        for raw_qq in qq_ids:
            qq = validate_qq_id(raw_qq)
            if qq not in seen_qqs:
                seen_qqs.add(qq)
                clean_qqs.append(qq)
        if len(clean_qqs) > MAX_QQ_IDS_PER_MEMBER:
            raise ProfileValidationError(f"单个成员最多绑定 {MAX_QQ_IDS_PER_MEMBER} 个 QQ 号")

        clean_aliases: list[str] = []
        seen_aliases: set[str] = {clean_name.casefold()}
        for raw_alias in aliases:
            alias = validate_alias(
                raw_alias,
                scope_key=norm_scope,
                is_admin=actor.is_admin,
                check_sensitive=check_sensitive,
                sensitive_filter=self._sensitive_filter,
            )
            if alias.casefold() not in seen_aliases:
                seen_aliases.add(alias.casefold())
                clean_aliases.append(alias)
        if len(clean_aliases) > MAX_ALIASES_PER_MEMBER:
            raise ProfileValidationError(f"单个成员最多保留 {MAX_ALIASES_PER_MEMBER} 个别名")

        floor = self.target_privilege_floor(
            account_kind=account_kind, qq_ids=clean_qqs, scope_key=norm_scope
        )
        protected_non_human = self.is_target_protected_non_human(
            account_kind=account_kind, qq_ids=clean_qqs
        )
        check_field_permission(
            actor,
            scope_key=norm_scope,
            field_name="create_member",
            target_floor=floor,
            locked_level=validated_lock,
            is_target_registered=False,
            is_protected_non_human=protected_non_human,
            self_authored_evidence_verified=self_authored_evidence_verified,
        )
        if actor.tier == ProfileStickyLevel.AUTO_DREAM:
            if account_kind != "person":
                raise ProfilePermissionError("auto-dream 仅允许创建普通成员档案")
            if len(clean_qqs) != 1:
                raise ProfileValidationError("auto-dream 自动建档必须且仅允许绑定 1 个 QQ 号")
        for qq in clean_qqs:
            self._require_trusted_qq_if_needed(
                actor,
                norm_scope,
                qq,
                ring1_qqs=ring1_qqs,
                enforce_trusted_qqs=enforce_trusted_qqs,
            )

        guard = self._build_recall_guard(
            norm_scope, guarded_message_ids, before_commit_check, assert_write_allowed
        )
        now = time.time()
        with self.store.write_tx(before_commit_check=guard) as conn:
            if actor.tier == ProfileStickyLevel.AUTO_DREAM:
                target_qq = clean_qqs[0]
                conflict_row = conn.execute(
                    """
                    SELECT m.id, m.account_kind
                    FROM member_qq_bindings b
                    JOIN members m ON m.id = b.member_id
                    WHERE b.qq_id = ?
                      AND b.status = 'active'
                      AND m.status = 'active'
                      AND (
                          b.scope_key IN ('global', ?)
                          OR m.account_kind = 'special_account'
                      )
                    LIMIT 1
                    """,
                    (target_qq, norm_scope),
                ).fetchone()
                if conflict_row is not None:
                    if str(conflict_row["account_kind"]) == "special_account":
                        raise ProfilePermissionError(
                            f"QQ {target_qq} 属于受保护特殊账号，auto-dream 禁止建档"
                        )
                    raise ProfileConflictError(
                        f"QQ {target_qq} 在本群或全局已有成员档案（含已隐藏条目），"
                        "auto-dream 禁止重复建档",
                        code="qq_already_exists",
                    )
            rec = ProfileStore.insert_member_tx(
                conn,
                owner_scope=norm_scope,
                canonical_name=clean_name,
                account_kind=account_kind,
                bio=clean_bio,
                name_sticky_level=int(actor.tier),
                bio_sticky_level=int(actor.tier) if clean_bio else 0,
                locked_level=validated_lock,
                writer=actor.writer,
                source_kind=actor.source_kind,
                owner_user_id=actor.user_id,
                evidence_refs=evidence_refs,
                now=now,
            )
            for idx, qq in enumerate(clean_qqs):
                ProfileStore.upsert_qq_binding_tx(
                    conn,
                    member_id=rec.id,
                    scope_key=norm_scope,
                    qq_id=qq,
                    is_primary=(idx == 0),
                    status="active",
                    sticky_level=int(actor.tier),
                    writer=actor.writer,
                    source_kind=actor.source_kind,
                    owner_user_id=actor.user_id,
                    evidence_refs=evidence_refs,
                    now=now,
                )
            for alias in clean_aliases:
                ProfileStore.upsert_alias_tx(
                    conn,
                    member_id=rec.id,
                    scope_key=norm_scope,
                    alias=alias,
                    status="active",
                    sticky_level=int(actor.tier),
                    writer=actor.writer,
                    source_kind=actor.source_kind,
                    owner_user_id=actor.user_id,
                    evidence_refs=evidence_refs,
                    now=now,
                )
            ProfileStore.bump_scope_revision(conn, norm_scope, now)
            eff = query_effective_members(conn, norm_scope, member_id=rec.id, include_hidden=True)
            assert eff
            return eff[0]

    def update_member_scalars(
        self,
        scope_key: int | str,
        member_id: str,
        *,
        actor: ProfileActor,
        expected_version: int | None = None,
        canonical_name: str | None | object = _UNSET,
        bio: str | None | object = _UNSET,
        account_kind: str | object = _UNSET,
        locked_level: int | None | object = _UNSET,
        bio_source_message_id: str = "",
        evidence_refs: Sequence[str] | None = None,
        config: MemberProfilesConfig | None = None,
        guarded_message_ids: Iterable[str] = (),
        before_commit_check: Callable[[], None] | None = None,
        assert_write_allowed: Callable[[], None] | None = None,
        assert_target_allowed: Callable[[EffectiveMember], None] | None = None,
        check_sensitive: bool = True,
    ) -> EffectiveMember:
        """Update scalar fields (`canonical_name`, `bio`, `account_kind`, `locked_level`).

        When editing a ``global`` member in a group scope, updates ``member_scope_overrides``
        (passing ``None`` reverts that field to inherit global; passing ``""`` for ``bio``
        explicitly clears it).
        """
        norm_scope = normalize_scope_key(scope_key)
        check_scope_write_permission(actor, norm_scope)
        cfg = config or MemberProfilesConfig()

        guard = self._build_recall_guard(
            norm_scope,
            [*guarded_message_ids, *([bio_source_message_id] if bio_source_message_id else [])],
            before_commit_check,
            assert_write_allowed,
        )
        now = time.time()
        with self.store.write_tx(before_commit_check=guard) as conn:
            eff_list = query_effective_members(
                conn, norm_scope, member_id=member_id, include_hidden=True
            )
            if not eff_list:
                raise ProfileNotFoundError(f"成员档案不存在：{member_id}")
            eff = eff_list[0]
            if assert_target_allowed is not None:
                assert_target_allowed(eff)
            is_self = bool(actor.user_id and actor.user_id in eff.qq_ids)
            floor = self.target_privilege_floor(
                account_kind=eff.account_kind,
                qq_ids=eff.qq_ids,
                scope_key=norm_scope,
            )

            is_group_override = (
                norm_scope != GLOBAL_SCOPE_KEY and eff.owner_scope == GLOBAL_SCOPE_KEY
            )
            use_override_sticky = is_group_override and actor.tier >= ProfileStickyLevel.GROUP_ADMIN
            eff_name_sticky = (
                eff.override_name_sticky_level if use_override_sticky else eff.name_sticky_level
            )
            eff_bio_sticky = (
                eff.override_bio_sticky_level if use_override_sticky else eff.bio_sticky_level
            )

            new_name_val: str | None = None
            set_name = canonical_name is not _UNSET
            if set_name:
                check_field_permission(
                    actor,
                    scope_key=norm_scope,
                    field_name="canonical_name",
                    target_floor=floor,
                    locked_level=eff.locked_level,
                    field_sticky=eff_name_sticky,
                    is_target_self=is_self,
                )
                if canonical_name is None:
                    if not is_group_override:
                        raise ProfileValidationError("全局/本群自有成员的 canonical_name 不能为空")
                    new_name_val = None
                else:
                    new_name_val = validate_canonical_name(
                        canonical_name,
                        scope_key=norm_scope,
                        is_admin=actor.is_admin,
                        check_sensitive=check_sensitive,
                        sensitive_filter=self._sensitive_filter,
                    )

            new_bio_val: str | None = None
            set_bio = bio is not _UNSET
            if set_bio:
                check_field_permission(
                    actor,
                    scope_key=norm_scope,
                    field_name="bio",
                    target_floor=floor,
                    locked_level=eff.locked_level,
                    field_sticky=eff_bio_sticky,
                    is_target_self=is_self,
                    self_bio_enabled=cfg.self_bio_enabled,
                )
                if bio is None:
                    if not is_group_override:
                        new_bio_val = ""
                    else:
                        new_bio_val = None
                else:
                    new_bio_val = validate_bio(
                        bio,
                        scope_key=norm_scope,
                        is_admin=actor.is_admin,
                        check_sensitive=check_sensitive,
                        sensitive_filter=self._sensitive_filter,
                    )

            new_kind: str | None = None
            if account_kind is not _UNSET:
                if is_group_override:
                    raise ProfileValidationError("仅可在成员所属作用域修改 account_kind")
                check_field_permission(
                    actor,
                    scope_key=norm_scope,
                    field_name="account_kind",
                    target_floor=floor,
                    locked_level=eff.locked_level,
                )
                if str(account_kind) not in VALID_ACCOUNT_KINDS:
                    raise ProfileValidationError(f"非法的 account_kind：{account_kind!r}")
                new_kind = str(account_kind)

            new_lock_val: int | None = None
            set_lock = locked_level is not _UNSET
            if set_lock:
                if locked_level is None:
                    if not is_group_override:
                        raise ProfileValidationError("全局/本群自有成员的 locked_level 不能为空")
                    check_field_permission(
                        actor,
                        scope_key=norm_scope,
                        field_name="unlock",
                        target_floor=floor,
                        locked_level=eff.locked_level,
                        new_lock_level=0,
                    )
                    new_lock_val = None
                else:
                    validated_lock = validate_lock_level(locked_level)  # type: ignore[arg-type]
                    lock_field = "unlock" if validated_lock == 0 else "lock"
                    check_field_permission(
                        actor,
                        scope_key=norm_scope,
                        field_name=lock_field,
                        target_floor=floor,
                        locked_level=eff.locked_level,
                        new_lock_level=validated_lock,
                    )
                    new_lock_val = validated_lock

            if is_group_override:
                # Check expected_version cleanly: before override exists, allow None/0/base_version.
                ov_expected = expected_version
                if eff.override_version is None and expected_version in (0, eff.base_version):
                    ov_expected = None
                elif eff.override_version is None and expected_version is not None:
                    raise ProfileConflictError(
                        f"版本冲突（期望 v{expected_version}，"
                        f"当前无群覆写基线 v{eff.base_version}）",
                        code="version_conflict",
                        expected_version=expected_version,
                        actual_version=eff.base_version,
                    )
                prev_override_row = conn.execute(
                    "SELECT bio FROM member_scope_overrides WHERE member_id = ? AND scope_key = ?",
                    (member_id, norm_scope),
                ).fetchone()
                prev_bio_for_recall = (
                    None if prev_override_row is None else prev_override_row["bio"]
                )
                track_bio_recall = set_bio and bool(bio_source_message_id)
                ProfileStore.upsert_override_tx(
                    conn,
                    member_id,
                    norm_scope,
                    expected_version=ov_expected,
                    set_canonical_name=set_name,
                    canonical_name=new_name_val,
                    set_bio=set_bio,
                    bio=new_bio_val,
                    set_locked_level=set_lock,
                    locked_level=new_lock_val,
                    name_sticky_level=(
                        ratchet_sticky_level(eff.override_name_sticky_level, actor.tier)
                        if set_name
                        else None
                    ),
                    bio_sticky_level=(
                        ratchet_sticky_level(eff.override_bio_sticky_level, actor.tier)
                        if set_bio
                        else None
                    ),
                    bio_source_message_id=bio_source_message_id if set_bio else None,
                    bio_prev_value=prev_bio_for_recall if track_bio_recall else None,
                    update_bio_prev=set_bio,
                    writer=actor.writer,
                    source_kind=actor.source_kind,
                    owner_user_id=actor.user_id,
                    evidence_refs=evidence_refs,
                    now=now,
                )
            else:
                track_bio_recall = set_bio and bool(bio_source_message_id)
                ProfileStore.update_member_tx(
                    conn,
                    member_id,
                    expected_version=expected_version,
                    canonical_name=new_name_val if set_name else None,
                    bio=new_bio_val if set_bio else None,
                    account_kind=new_kind,
                    locked_level=new_lock_val if set_lock else None,
                    name_sticky_level=(
                        ratchet_sticky_level(eff.name_sticky_level, actor.tier)
                        if set_name
                        else None
                    ),
                    bio_sticky_level=(
                        ratchet_sticky_level(eff.bio_sticky_level, actor.tier)
                        if set_bio
                        else None
                    ),
                    bio_source_message_id=bio_source_message_id if set_bio else None,
                    bio_prev_value=eff.bio if track_bio_recall else None,
                    update_bio_prev=set_bio,
                    writer=actor.writer,
                    source_kind=actor.source_kind,
                    owner_user_id=actor.user_id,
                    evidence_refs=evidence_refs,
                    now=now,
                )

            ProfileStore.bump_scope_revision(conn, norm_scope, now)
            updated = query_effective_members(
                conn, norm_scope, member_id=member_id, include_hidden=True
            )
            assert updated
            return updated[0]

    def set_lock_level(
        self,
        scope_key: int | str,
        member_id: str,
        *,
        actor: ProfileActor,
        locked_level: int | None,
        expected_version: int | None = None,
        assert_write_allowed: Callable[[], None] | None = None,
        assert_target_allowed: Callable[[EffectiveMember], None] | None = None,
    ) -> EffectiveMember:
        norm_scope = normalize_scope_key(scope_key)
        validated_lock = None if locked_level is None else validate_lock_level(locked_level)
        now = time.time()
        with self.store.write_tx(before_commit_check=assert_write_allowed) as conn:
            eff_list = query_effective_members(
                conn, norm_scope, member_id=member_id, include_hidden=True
            )
            if not eff_list:
                raise ProfileNotFoundError(f"成员档案不存在：{member_id}")
            eff = eff_list[0]
            if assert_target_allowed is not None:
                assert_target_allowed(eff)
            is_group_override = (
                norm_scope != GLOBAL_SCOPE_KEY and eff.owner_scope == GLOBAL_SCOPE_KEY
            )
            if validated_lock is None and not is_group_override:
                raise ProfileValidationError("全局/本群自有成员的 locked_level 不能为空")
            floor = self.target_privilege_floor(
                account_kind=eff.account_kind,
                qq_ids=eff.qq_ids,
                scope_key=norm_scope,
            )
            field_name = "unlock" if (validated_lock is None or validated_lock == 0) else "lock"
            check_field_permission(
                actor,
                scope_key=norm_scope,
                field_name=field_name,
                target_floor=floor,
                locked_level=eff.locked_level,
                new_lock_level=0 if validated_lock is None else validated_lock,
            )
            if is_group_override:
                ov_expected = expected_version
                if eff.override_version is None and expected_version in (0, eff.base_version):
                    ov_expected = None
                elif eff.override_version is None and expected_version is not None:
                    raise ProfileConflictError(
                        f"版本冲突（期望 v{expected_version}，"
                        f"当前无群覆写基线 v{eff.base_version}）",
                        code="version_conflict",
                        expected_version=expected_version,
                        actual_version=eff.base_version,
                    )
                ProfileStore.upsert_override_tx(
                    conn,
                    member_id,
                    norm_scope,
                    expected_version=ov_expected,
                    set_locked_level=True,
                    locked_level=validated_lock,
                    writer=actor.writer,
                    source_kind=actor.source_kind,
                    owner_user_id=actor.user_id,
                    now=now,
                )
            else:
                ProfileStore.update_member_tx(
                    conn,
                    member_id,
                    expected_version=expected_version,
                    locked_level=validated_lock,
                    writer=actor.writer,
                    source_kind=actor.source_kind,
                    owner_user_id=actor.user_id,
                    now=now,
                )
            ProfileStore.bump_scope_revision(conn, norm_scope, now)
            updated = query_effective_members(
                conn, norm_scope, member_id=member_id, include_hidden=True
            )
            assert updated
            return updated[0]

    def add_qq_binding(
        self,
        scope_key: int | str,
        member_id: str,
        qq_id: str,
        *,
        actor: ProfileActor,
        is_primary: bool = False,
        ring1_qqs: Collection[str] = (),
        enforce_trusted_qqs: bool = False,
        guarded_message_ids: Iterable[str] = (),
        before_commit_check: Callable[[], None] | None = None,
        assert_write_allowed: Callable[[], None] | None = None,
        assert_target_allowed: Callable[[EffectiveMember], None] | None = None,
    ) -> QQBindingRecord:
        norm_scope = normalize_scope_key(scope_key)
        clean_qq = validate_qq_id(qq_id)
        self._require_trusted_qq_if_needed(
            actor,
            norm_scope,
            clean_qq,
            ring1_qqs=ring1_qqs,
            enforce_trusted_qqs=enforce_trusted_qqs,
        )
        guard = self._build_recall_guard(
            norm_scope, guarded_message_ids, before_commit_check, assert_write_allowed
        )
        now = time.time()
        with self.store.write_tx(before_commit_check=guard) as conn:
            eff_list = query_effective_members(
                conn, norm_scope, member_id=member_id, include_hidden=True
            )
            if not eff_list:
                raise ProfileNotFoundError(f"成员档案不存在：{member_id}")
            eff = eff_list[0]
            if assert_target_allowed is not None:
                assert_target_allowed(eff)
            # Check floor against BOTH existing QQs and the newly added QQ!
            floor = self.target_privilege_floor(
                account_kind=eff.account_kind,
                qq_ids=[*eff.qq_ids, clean_qq],
                scope_key=norm_scope,
            )
            check_field_permission(
                actor,
                scope_key=norm_scope,
                field_name="qq_ids",
                target_floor=floor,
                locked_level=eff.locked_level,
                is_target_self=bool(actor.user_id and actor.user_id in eff.qq_ids),
            )
            if clean_qq not in eff.qq_ids and len(eff.qq_ids) >= MAX_QQ_IDS_PER_MEMBER:
                raise ProfileValidationError(
                    f"单个成员最多绑定 {MAX_QQ_IDS_PER_MEMBER} 个活跃 QQ 号"
                )
            eff_primary = is_primary or (not eff.qq_ids)
            binding = ProfileStore.upsert_qq_binding_tx(
                conn,
                member_id=member_id,
                scope_key=norm_scope,
                qq_id=clean_qq,
                is_primary=eff_primary,
                status="active",
                sticky_level=int(actor.tier),
                writer=actor.writer,
                source_kind=actor.source_kind,
                owner_user_id=actor.user_id,
                now=now,
            )
            ProfileStore.bump_scope_revision(conn, norm_scope, now)
            return binding

    def remove_qq_binding(
        self,
        scope_key: int | str,
        member_id: str,
        qq_id: str,
        *,
        actor: ProfileActor,
        guarded_message_ids: Iterable[str] = (),
        before_commit_check: Callable[[], None] | None = None,
        assert_write_allowed: Callable[[], None] | None = None,
        assert_target_allowed: Callable[[EffectiveMember], None] | None = None,
    ) -> QQBindingRecord:
        norm_scope = normalize_scope_key(scope_key)
        clean_qq = validate_qq_id(qq_id)
        guard = self._build_recall_guard(
            norm_scope, guarded_message_ids, before_commit_check, assert_write_allowed
        )
        now = time.time()
        with self.store.write_tx(before_commit_check=guard) as conn:
            eff_list = query_effective_members(
                conn, norm_scope, member_id=member_id, include_hidden=True
            )
            if not eff_list:
                raise ProfileNotFoundError(f"成员档案不存在：{member_id}")
            eff = eff_list[0]
            if assert_target_allowed is not None:
                assert_target_allowed(eff)
            existing_binding = next((b for b in eff.qq_bindings if b.qq_id == clean_qq), None)
            binding_sticky = (
                existing_binding.sticky_level
                if (
                    existing_binding is not None
                    and (
                        existing_binding.scope_key == norm_scope
                        or actor.tier < ProfileStickyLevel.GROUP_ADMIN
                    )
                )
                else 0
            )
            floor = self.target_privilege_floor(
                account_kind=eff.account_kind,
                qq_ids=[*eff.qq_ids, clean_qq],
                scope_key=norm_scope,
            )
            check_field_permission(
                actor,
                scope_key=norm_scope,
                field_name="qq_ids",
                target_floor=floor,
                locked_level=eff.locked_level,
                field_sticky=binding_sticky,
                is_target_self=bool(actor.user_id and actor.user_id in eff.qq_ids),
            )
            binding = ProfileStore.upsert_qq_binding_tx(
                conn,
                member_id=member_id,
                scope_key=norm_scope,
                qq_id=clean_qq,
                is_primary=False,
                status="deleted",
                sticky_level=int(actor.tier),
                writer=actor.writer,
                source_kind=actor.source_kind,
                owner_user_id=actor.user_id,
                now=now,
            )
            ProfileStore.bump_scope_revision(conn, norm_scope, now)
            return binding

    def set_primary_qq(
        self,
        scope_key: int | str,
        member_id: str,
        qq_id: str,
        *,
        actor: ProfileActor,
        assert_write_allowed: Callable[[], None] | None = None,
        assert_target_allowed: Callable[[EffectiveMember], None] | None = None,
    ) -> QQBindingRecord:
        return self.add_qq_binding(
            scope_key,
            member_id,
            qq_id,
            actor=actor,
            is_primary=True,
            assert_write_allowed=assert_write_allowed,
            assert_target_allowed=assert_target_allowed,
        )

    def add_alias(
        self,
        scope_key: int | str,
        member_id: str,
        alias: str,
        *,
        actor: ProfileActor,
        guarded_message_ids: Iterable[str] = (),
        before_commit_check: Callable[[], None] | None = None,
        assert_write_allowed: Callable[[], None] | None = None,
        assert_target_allowed: Callable[[EffectiveMember], None] | None = None,
        check_sensitive: bool = True,
    ) -> AliasRecord:
        norm_scope = normalize_scope_key(scope_key)
        clean_alias = validate_alias(
            alias,
            scope_key=norm_scope,
            is_admin=actor.is_admin,
            check_sensitive=check_sensitive,
            sensitive_filter=self._sensitive_filter,
        )
        guard = self._build_recall_guard(
            norm_scope, guarded_message_ids, before_commit_check, assert_write_allowed
        )
        now = time.time()
        with self.store.write_tx(before_commit_check=guard) as conn:
            eff_list = query_effective_members(
                conn, norm_scope, member_id=member_id, include_hidden=True
            )
            if not eff_list:
                raise ProfileNotFoundError(f"成员档案不存在：{member_id}")
            eff = eff_list[0]
            if assert_target_allowed is not None:
                assert_target_allowed(eff)
            floor = self.target_privilege_floor(
                account_kind=eff.account_kind,
                qq_ids=eff.qq_ids,
                scope_key=norm_scope,
            )
            check_field_permission(
                actor,
                scope_key=norm_scope,
                field_name="aliases",
                target_floor=floor,
                locked_level=eff.locked_level,
                is_target_self=bool(actor.user_id and actor.user_id in eff.qq_ids),
            )
            existing_norms = {a.casefold() for a in eff.aliases}
            if (
                clean_alias.casefold() not in existing_norms
                and len(eff.aliases) >= MAX_ALIASES_PER_MEMBER
            ):
                raise ProfileValidationError(
                    f"单个成员最多保留 {MAX_ALIASES_PER_MEMBER} 个活跃别名"
                )
            rec = ProfileStore.upsert_alias_tx(
                conn,
                member_id=member_id,
                scope_key=norm_scope,
                alias=clean_alias,
                status="active",
                sticky_level=int(actor.tier),
                writer=actor.writer,
                source_kind=actor.source_kind,
                owner_user_id=actor.user_id,
                now=now,
            )
            ProfileStore.bump_scope_revision(conn, norm_scope, now)
            return rec

    def remove_alias(
        self,
        scope_key: int | str,
        member_id: str,
        alias: str,
        *,
        actor: ProfileActor,
        guarded_message_ids: Iterable[str] = (),
        before_commit_check: Callable[[], None] | None = None,
        assert_write_allowed: Callable[[], None] | None = None,
        assert_target_allowed: Callable[[EffectiveMember], None] | None = None,
    ) -> AliasRecord:
        norm_scope = normalize_scope_key(scope_key)
        clean_alias = validate_alias(
            alias,
            scope_key=norm_scope,
            is_admin=True,
            check_sensitive=False,
        )
        guard = self._build_recall_guard(
            norm_scope, guarded_message_ids, before_commit_check, assert_write_allowed
        )
        now = time.time()
        with self.store.write_tx(before_commit_check=guard) as conn:
            eff_list = query_effective_members(
                conn, norm_scope, member_id=member_id, include_hidden=True
            )
            if not eff_list:
                raise ProfileNotFoundError(f"成员档案不存在：{member_id}")
            eff = eff_list[0]
            if assert_target_allowed is not None:
                assert_target_allowed(eff)
            existing = next(
                (a for a in eff.alias_records if a.alias_norm == clean_alias.casefold()),
                None,
            )
            alias_sticky = (
                existing.sticky_level
                if (
                    existing is not None
                    and (
                        existing.scope_key == norm_scope
                        or actor.tier < ProfileStickyLevel.GROUP_ADMIN
                    )
                )
                else 0
            )
            floor = self.target_privilege_floor(
                account_kind=eff.account_kind,
                qq_ids=eff.qq_ids,
                scope_key=norm_scope,
            )
            check_field_permission(
                actor,
                scope_key=norm_scope,
                field_name="aliases",
                target_floor=floor,
                locked_level=eff.locked_level,
                field_sticky=alias_sticky,
                is_target_self=bool(actor.user_id and actor.user_id in eff.qq_ids),
            )
            rec = ProfileStore.upsert_alias_tx(
                conn,
                member_id=member_id,
                scope_key=norm_scope,
                alias=clean_alias,
                status="deleted",
                sticky_level=int(actor.tier),
                writer=actor.writer,
                source_kind=actor.source_kind,
                owner_user_id=actor.user_id,
                now=now,
            )
            ProfileStore.bump_scope_revision(conn, norm_scope, now)
            return rec

    def upsert_fact(
        self,
        scope_key: int | str,
        member_id: str,
        *,
        actor: ProfileActor,
        content: str,
        fact_id: int | None = None,
        expected_version: int | None = None,
        category: str | None = None,
        fact_key: str = "",
        confidence: float = 1.0,
        source_message_id: str = "",
        evidence_refs: Sequence[str] = (),
        last_verified_at: float | None = None,
        config: MemberProfilesConfig | None = None,
        guarded_message_ids: Iterable[str] = (),
        before_commit_check: Callable[[], None] | None = None,
        assert_write_allowed: Callable[[], None] | None = None,
        assert_target_allowed: Callable[[EffectiveMember], None] | None = None,
        check_sensitive: bool = True,
        self_authored_evidence_verified: bool = False,
    ) -> MemberFactRecord:
        norm_scope = normalize_scope_key(scope_key)
        cfg = config or MemberProfilesConfig()
        if category is not None and category not in VALID_FACT_CATEGORIES:
            raise ProfileValidationError(f"非法的事实分类：{category!r}")
        clean_content = validate_fact_content(
            content,
            scope_key=norm_scope,
            is_admin=actor.is_admin,
            check_sensitive=check_sensitive,
            sensitive_filter=self._sensitive_filter,
        )
        all_guarded = [
            *guarded_message_ids,
            *([source_message_id] if source_message_id else []),
            *evidence_refs,
        ]
        guard = self._build_recall_guard(
            norm_scope, all_guarded, before_commit_check, assert_write_allowed
        )
        now = time.time()
        with self.store.write_tx(before_commit_check=guard) as conn:
            eff_list = query_effective_members(
                conn, norm_scope, member_id=member_id, include_hidden=True
            )
            if not eff_list:
                raise ProfileNotFoundError(f"成员档案不存在：{member_id}")
            eff = eff_list[0]
            if assert_target_allowed is not None:
                assert_target_allowed(eff)
            is_self = bool(actor.user_id and actor.user_id in eff.qq_ids)
            floor = self.target_privilege_floor(
                account_kind=eff.account_kind,
                qq_ids=eff.qq_ids,
                scope_key=norm_scope,
            )

            existing_fact: MemberFactRecord | None = None
            if fact_id is not None:
                existing_fact = next((f for f in eff.facts if f.id == int(fact_id)), None)
                if existing_fact is None:
                    raw_fact = self.store.get_fact_record(int(fact_id))
                    allowed_scopes = (
                        {GLOBAL_SCOPE_KEY}
                        if norm_scope == GLOBAL_SCOPE_KEY
                        else {GLOBAL_SCOPE_KEY, norm_scope}
                    )
                    if (
                        raw_fact is None
                        or raw_fact.member_id != member_id
                        or raw_fact.scope_key not in allowed_scopes
                    ):
                        raise ProfileNotFoundError(f"事实条目不存在：#{fact_id}")
                    existing_fact = raw_fact
            elif fact_key:
                existing_fact = next(
                    (f for f in eff.facts if f.fact_key == fact_key and f.status == "active"),
                    None,
                )

            eff_category = (
                category
                if category is not None
                else (existing_fact.category if existing_fact is not None else "general")
            )

            is_edit = existing_fact is not None
            fact_sticky = (
                existing_fact.sticky_level
                if (
                    existing_fact is not None
                    and (
                        existing_fact.scope_key == norm_scope
                        or actor.tier < ProfileStickyLevel.GROUP_ADMIN
                    )
                )
                else 0
            )
            protected_non_human = self.is_target_protected_non_human(
                account_kind=eff.account_kind,
                qq_ids=eff.qq_ids,
            )
            check_field_permission(
                actor,
                scope_key=norm_scope,
                field_name="fact_edit" if is_edit else "fact_add",
                target_floor=floor,
                locked_level=eff.locked_level,
                field_sticky=fact_sticky,
                is_target_self=is_self,
                fact_owner_user_id=existing_fact.owner_user_id if existing_fact else "",
                is_protected_non_human=protected_non_human,
                fact_writer=existing_fact.writer if existing_fact else "",
                fact_scope_key=existing_fact.scope_key if existing_fact else "",
                self_authored_evidence_verified=self_authored_evidence_verified,
            )

            active_facts = [f for f in eff.facts if f.status == "active"]
            if not is_edit:
                if len(active_facts) >= cfg.max_facts_per_member:
                    raise ProfileValidationError(
                        f"该成员在本群的活跃事实已达上限（{cfg.max_facts_per_member} 条）"
                    )
                if actor.tier == ProfileStickyLevel.SELF:
                    self_count = sum(
                        1 for f in active_facts if f.owner_user_id == actor.user_id
                    )
                    if self_count >= cfg.max_self_facts_per_member:
                        raise ProfileValidationError(
                            f"本人自助事实已达上限（{cfg.max_self_facts_per_member} 条）"
                        )

            # Group-scope edit of a global fact creates a group-scoped override row via base_fact_id
            target_fact_id = fact_id
            base_fact_id: int | None = None
            if (
                existing_fact is not None
                and norm_scope != GLOBAL_SCOPE_KEY
                and existing_fact.scope_key == GLOBAL_SCOPE_KEY
            ):
                target_fact_id = None
                base_fact_id = existing_fact.id
                if expected_version is not None and existing_fact.version != expected_version:
                    raise ProfileConflictError(
                        f"事实条目版本冲突（期望 v{expected_version}，"
                        f"实际 v{existing_fact.version}）",
                        code="version_conflict",
                        expected_version=expected_version,
                        actual_version=existing_fact.version,
                    )
                expected_version = None

            fact_rec = ProfileStore.upsert_fact_tx(
                conn,
                member_id=member_id,
                scope_key=norm_scope,
                content=clean_content,
                fact_id=target_fact_id,
                expected_version=expected_version,
                category=eff_category,
                fact_key=fact_key,
                confidence=confidence,
                status="active",
                base_fact_id=base_fact_id,
                sticky_level=ratchet_sticky_level(fact_sticky, actor.tier),
                source_message_id=source_message_id,
                writer=actor.writer,
                source_kind=actor.source_kind,
                owner_user_id=actor.user_id,
                evidence_refs=evidence_refs,
                last_verified_at=last_verified_at if last_verified_at is not None else now,
                now=now,
            )
            ProfileStore.bump_scope_revision(conn, norm_scope, now)
            return fact_rec

    def retire_auto_dream_fact(
        self,
        scope_key: int | str,
        member_id: str,
        fact_id: int,
        *,
        actor: ProfileActor,
        expected_version: int,
        status: Literal["superseded", "deleted"] = "superseded",
        guarded_message_ids: Iterable[str] = (),
        before_commit_check: Callable[[], None] | None = None,
        assert_write_allowed: Callable[[], None] | None = None,
        assert_target_allowed: Callable[[EffectiveMember], None] | None = None,
    ) -> tuple[MemberFactRecord, MemberFactRecord]:
        """Retire (``superseded`` or ``deleted``) a group-scoped ``auto_dream`` fact.

        Returns ``(before_record, after_record)`` for Mutation Ledger snapshots.
        """
        norm_scope = normalize_scope_key(scope_key)
        if actor.tier != ProfileStickyLevel.AUTO_DREAM:
            raise ProfilePermissionError("retire_auto_dream_fact 仅允许 auto_dream 角色调用")
        if status not in ("superseded", "deleted"):
            raise ProfileValidationError(f"非法的退役状态：{status!r}（仅允许 superseded/deleted）")
        if expected_version is None or int(expected_version) < 1:
            raise ProfileValidationError("退役事实必须提供正整数 expected_version")
        guard = self._build_recall_guard(
            norm_scope, guarded_message_ids, before_commit_check, assert_write_allowed
        )
        now = time.time()
        with self.store.write_tx(before_commit_check=guard) as conn:
            eff_list = query_effective_members(
                conn, norm_scope, member_id=member_id, include_hidden=True
            )
            if not eff_list:
                raise ProfileNotFoundError(f"成员档案不存在：{member_id}")
            eff = eff_list[0]
            if assert_target_allowed is not None:
                assert_target_allowed(eff)
            existing = next((f for f in eff.facts if f.id == int(fact_id)), None)
            if existing is None:
                raw_fact = ProfileStore.get_fact_record_tx(conn, int(fact_id))
                if raw_fact is None or raw_fact.member_id != member_id:
                    raise ProfileNotFoundError(f"事实条目不存在：#{fact_id}")
                if raw_fact.scope_key != norm_scope:
                    raise ProfilePermissionError("auto_dream 仅允许操作本群自写的低粘滞事实")
                if raw_fact.status != "active":
                    raise ProfileConflictError(
                        f"事实条目 #{fact_id} 当前状态为 {raw_fact.status}，无法退役",
                        code="state_conflict",
                        expected_version=int(expected_version),
                        actual_version=raw_fact.version,
                    )
                existing = raw_fact
            if existing.scope_key != norm_scope:
                raise ProfilePermissionError("auto_dream 仅允许操作本群自写的低粘滞事实")
            is_self = bool(actor.user_id and actor.user_id in eff.qq_ids)
            floor = self.target_privilege_floor(
                account_kind=eff.account_kind,
                qq_ids=eff.qq_ids,
                scope_key=norm_scope,
            )
            protected_non_human = self.is_target_protected_non_human(
                account_kind=eff.account_kind,
                qq_ids=eff.qq_ids,
            )
            check_field_permission(
                actor,
                scope_key=norm_scope,
                field_name="fact_retire",
                target_floor=floor,
                locked_level=eff.locked_level,
                field_sticky=existing.sticky_level,
                is_target_self=is_self,
                fact_owner_user_id=existing.owner_user_id,
                is_protected_non_human=protected_non_human,
                fact_writer=existing.writer,
                fact_scope_key=existing.scope_key,
            )
            updated = ProfileStore.upsert_fact_tx(
                conn,
                member_id=member_id,
                scope_key=norm_scope,
                content=existing.content,
                fact_id=existing.id,
                expected_version=int(expected_version),
                category=existing.category,
                fact_key=existing.fact_key,
                confidence=existing.confidence,
                status=status,
                sticky_level=ratchet_sticky_level(existing.sticky_level, actor.tier),
                source_message_id=existing.source_message_id,
                writer=actor.writer,
                source_kind=actor.source_kind,
                owner_user_id=existing.owner_user_id,
                evidence_refs=existing.evidence_refs,
                last_verified_at=existing.last_verified_at,
                now=now,
            )
            ProfileStore.bump_scope_revision(conn, norm_scope, now)
            return existing, updated

    def revert_fact_mutation(
        self,
        scope_key: int | str,
        fact_id: int,
        *,
        action: str,
        expected_version: int,
        before_snapshot: dict[str, Any] | None = None,
        restored_evidence_refs: Sequence[str] | None = None,
        restored_source_message_id: str | None = None,
        before_commit_check: Callable[[], None] | None = None,
    ) -> MemberFactRecord:
        """Atomically revert a single ``member_facts`` mutation (design-spec §7)."""
        norm_scope = normalize_scope_key(scope_key)
        with self.store.write_tx(before_commit_check=before_commit_check) as conn:
            return ProfileStore.revert_fact_mutation_tx(
                conn,
                fact_id=fact_id,
                scope_key=norm_scope,
                action=action,
                expected_version=expected_version,
                before_snapshot=before_snapshot,
                restored_evidence_refs=restored_evidence_refs,
                restored_source_message_id=restored_source_message_id,
            )

    def revert_member_create(
        self,
        scope_key: int | str,
        member_id: str,
        *,
        expected_version: int,
        before_commit_check: Callable[[], None] | None = None,
    ):
        """Atomically revert an ``auto_dream`` member creation in ``scope_key``."""
        norm_scope = normalize_scope_key(scope_key)
        with self.store.write_tx(before_commit_check=before_commit_check) as conn:
            return ProfileStore.revert_member_create_tx(
                conn,
                member_id=member_id,
                scope_key=norm_scope,
                expected_version=expected_version,
            )

    def delete_fact(
        self,
        scope_key: int | str,
        member_id: str,
        fact_id: int,
        *,
        actor: ProfileActor,
        expected_version: int | None = None,
        guarded_message_ids: Iterable[str] = (),
        before_commit_check: Callable[[], None] | None = None,
        assert_write_allowed: Callable[[], None] | None = None,
        assert_target_allowed: Callable[[EffectiveMember], None] | None = None,
    ) -> MemberFactRecord:
        norm_scope = normalize_scope_key(scope_key)
        guard = self._build_recall_guard(
            norm_scope, guarded_message_ids, before_commit_check, assert_write_allowed
        )
        now = time.time()
        with self.store.write_tx(before_commit_check=guard) as conn:
            eff_list = query_effective_members(
                conn, norm_scope, member_id=member_id, include_hidden=True
            )
            if not eff_list:
                raise ProfileNotFoundError(f"成员档案不存在：{member_id}")
            eff = eff_list[0]
            if assert_target_allowed is not None:
                assert_target_allowed(eff)
            existing = next((f for f in eff.facts if f.id == int(fact_id)), None)
            if existing is None:
                raise ProfileNotFoundError(f"事实条目不存在：#{fact_id}")
            is_self = bool(actor.user_id and actor.user_id in eff.qq_ids)
            floor = self.target_privilege_floor(
                account_kind=eff.account_kind,
                qq_ids=eff.qq_ids,
                scope_key=norm_scope,
            )
            fact_sticky = (
                existing.sticky_level
                if (
                    existing.scope_key == norm_scope
                    or actor.tier < ProfileStickyLevel.GROUP_ADMIN
                )
                else 0
            )
            check_field_permission(
                actor,
                scope_key=norm_scope,
                field_name="fact_delete",
                target_floor=floor,
                locked_level=eff.locked_level,
                field_sticky=fact_sticky,
                is_target_self=is_self,
                fact_owner_user_id=existing.owner_user_id,
            )
            if norm_scope != GLOBAL_SCOPE_KEY and existing.scope_key == GLOBAL_SCOPE_KEY:
                if expected_version is not None and existing.version != expected_version:
                    raise ProfileConflictError(
                        f"事实条目版本冲突（期望 v{expected_version}，"
                        f"实际 v{existing.version}）",
                        code="version_conflict",
                        expected_version=expected_version,
                        actual_version=existing.version,
                    )
                # Group tombstone for a global fact
                rec = ProfileStore.upsert_fact_tx(
                    conn,
                    member_id=member_id,
                    scope_key=norm_scope,
                    content=existing.content,
                    category=existing.category,
                    fact_key=existing.fact_key,
                    status="deleted",
                    base_fact_id=existing.id,
                    sticky_level=ratchet_sticky_level(fact_sticky, actor.tier),
                    writer=actor.writer,
                    source_kind=actor.source_kind,
                    owner_user_id=actor.user_id,
                    now=now,
                )
            else:
                rec = ProfileStore.upsert_fact_tx(
                    conn,
                    member_id=member_id,
                    scope_key=existing.scope_key,
                    content=existing.content,
                    fact_id=existing.id,
                    expected_version=expected_version,
                    category=existing.category,
                    fact_key=existing.fact_key,
                    status="deleted",
                    sticky_level=ratchet_sticky_level(existing.sticky_level, actor.tier),
                    writer=actor.writer,
                    source_kind=actor.source_kind,
                    owner_user_id=actor.user_id,
                    now=now,
                )
            ProfileStore.bump_scope_revision(conn, norm_scope, now)
            return rec

    def delete_member(
        self,
        scope_key: int | str,
        member_id: str,
        *,
        actor: ProfileActor,
        expected_version: int | None = None,
        assert_write_allowed: Callable[[], None] | None = None,
        assert_target_allowed: Callable[[EffectiveMember], None] | None = None,
    ) -> None:
        norm_scope = normalize_scope_key(scope_key)
        now = time.time()
        with self.store.write_tx(before_commit_check=assert_write_allowed) as conn:
            eff_list = query_effective_members(
                conn, norm_scope, member_id=member_id, include_hidden=True
            )
            if not eff_list:
                raise ProfileNotFoundError(f"成员档案不存在：{member_id}")
            eff = eff_list[0]
            if assert_target_allowed is not None:
                assert_target_allowed(eff)
            floor = self.target_privilege_floor(
                account_kind=eff.account_kind,
                qq_ids=eff.qq_ids,
                scope_key=norm_scope,
            )
            is_group_tombstone = (
                norm_scope != GLOBAL_SCOPE_KEY and eff.owner_scope == GLOBAL_SCOPE_KEY
            )
            delete_sticky = (
                max(eff.override_name_sticky_level, eff.override_bio_sticky_level)
                if (is_group_tombstone and actor.tier >= ProfileStickyLevel.GROUP_ADMIN)
                else max(eff.name_sticky_level, eff.bio_sticky_level)
            )
            check_field_permission(
                actor,
                scope_key=norm_scope,
                field_name="delete_member",
                target_floor=floor,
                locked_level=eff.locked_level,
                field_sticky=delete_sticky,
            )
            if norm_scope != GLOBAL_SCOPE_KEY and eff.owner_scope == GLOBAL_SCOPE_KEY:
                ov_expected = expected_version
                if eff.override_version is None and expected_version in (0, eff.base_version):
                    ov_expected = None
                ProfileStore.upsert_override_tx(
                    conn,
                    member_id,
                    norm_scope,
                    expected_version=ov_expected,
                    set_is_deleted=True,
                    is_deleted=True,
                    writer=actor.writer,
                    source_kind=actor.source_kind,
                    owner_user_id=actor.user_id,
                    now=now,
                )
            else:
                ProfileStore.update_member_tx(
                    conn,
                    member_id,
                    expected_version=expected_version,
                    status="deleted",
                    writer=actor.writer,
                    source_kind=actor.source_kind,
                    owner_user_id=actor.user_id,
                    now=now,
                )
                # Release active QQ bindings so they can be cleanly re-bound later.
                conn.execute(
                    "UPDATE member_qq_bindings SET status = 'deleted', is_primary = 0, "
                    "updated_at = ? WHERE member_id = ? AND status = 'active'",
                    (now, member_id),
                )
            ProfileStore.bump_scope_revision(conn, norm_scope, now)

    def reset_group_override(
        self,
        scope_key: int | str,
        member_id: str,
        *,
        actor: ProfileActor,
        guarded_message_ids: Iterable[str] = (),
        before_commit_check: Callable[[], None] | None = None,
        assert_write_allowed: Callable[[], None] | None = None,
        assert_target_allowed: Callable[[EffectiveMember], None] | None = None,
    ) -> EffectiveMember:
        """Remove all group-scoped overrides/tombstones/bindings for a global member in a group."""
        norm_scope = normalize_scope_key(scope_key)
        if norm_scope == GLOBAL_SCOPE_KEY:
            raise ProfileValidationError("仅群级作用域支持重置覆写")
        guard = self._build_recall_guard(
            norm_scope, guarded_message_ids, before_commit_check, assert_write_allowed
        )
        now = time.time()
        with self.store.write_tx(before_commit_check=guard) as conn:
            eff_list = query_effective_members(
                conn, norm_scope, member_id=member_id, include_hidden=True
            )
            if not eff_list:
                raise ProfileNotFoundError(f"成员档案不存在：{member_id}")
            eff = eff_list[0]
            if assert_target_allowed is not None:
                assert_target_allowed(eff)
            if eff.owner_scope != GLOBAL_SCOPE_KEY:
                raise ProfileValidationError("该成员属于本群自有档案，非全局继承覆写")
            floor = self.target_privilege_floor(
                account_kind=eff.account_kind,
                qq_ids=eff.qq_ids,
                scope_key=norm_scope,
            )
            check_field_permission(
                actor,
                scope_key=norm_scope,
                field_name="group_override_reset",
                target_floor=floor,
                locked_level=eff.locked_level,
            )
            conn.execute(
                "DELETE FROM member_scope_overrides WHERE member_id = ? AND scope_key = ?",
                (member_id, norm_scope),
            )
            conn.execute(
                "DELETE FROM member_qq_bindings WHERE member_id = ? AND scope_key = ?",
                (member_id, norm_scope),
            )
            conn.execute(
                "DELETE FROM member_aliases WHERE member_id = ? AND scope_key = ?",
                (member_id, norm_scope),
            )
            conn.execute(
                "DELETE FROM member_facts WHERE member_id = ? AND scope_key = ?",
                (member_id, norm_scope),
            )
            ProfileStore.bump_scope_revision(conn, norm_scope, now)
            restored = query_effective_members(
                conn, norm_scope, member_id=member_id, include_hidden=True
            )
            assert restored
            return restored[0]

    def clear_scope(
        self,
        scope_key: int | str,
        *,
        actor: ProfileActor,
        assert_write_allowed: Callable[[], None] | None = None,
    ) -> int:
        """Atomically clear all members and group overrides belonging to ``scope_key``."""
        norm_scope = normalize_scope_key(scope_key)
        check_scope_write_permission(actor, norm_scope)
        if not actor.is_global_admin:
            raise ProfilePermissionError("仅全局管理员可执行作用域批量清空")
        now = time.time()
        with self.store.write_tx(before_commit_check=assert_write_allowed) as conn:
            return ProfileStore.clear_scope_tx(
                conn,
                norm_scope,
                writer=actor.writer,
                source_kind=actor.source_kind,
                owner_user_id=actor.user_id,
                now=now,
            )

    # ── Recall Handling ──────────────────────────────────────────────────────

    def notify_recall(self, scope_key: int | str, message_id: int | str) -> RecallResult:
        """Linearized post-write recall invalidation (design-spec §5.4)."""
        return self.store.notify_recall(str(scope_key), message_id)

    # ── YAML Export / Import ─────────────────────────────────────────────────

    def export_yaml(
        self,
        scope_key: int | str,
        *,
        format_version: Literal["v2", "v1_compat"] = "v2",
    ) -> str:
        norm_scope = normalize_scope_key(scope_key)
        members = self.store.list_effective_members(norm_scope, include_hidden=True)
        overrides_payload: list[dict[str, Any]] = []
        if format_version == "v2" and norm_scope != GLOBAL_SCOPE_KEY:
            overrides_payload = self._collect_group_overrides_for_export(norm_scope)
        return encode_profiles_yaml(
            members,
            scope_key=norm_scope,
            format_version=format_version,
            overrides_payload=overrides_payload,
        )

    def _collect_group_overrides_for_export(self, scope_key: str) -> list[dict[str, Any]]:
        payload: list[dict[str, Any]] = []
        with self.store.read_conn() as conn:
            global_members = query_effective_members(conn, GLOBAL_SCOPE_KEY, include_hidden=True)
            for gm in global_members:
                ov = conn.execute(
                    "SELECT * FROM member_scope_overrides WHERE member_id = ? AND scope_key = ?",
                    (gm.member_id, scope_key),
                ).fetchone()
                qq_rows = conn.execute(
                    "SELECT qq_id, status FROM member_qq_bindings "
                    "WHERE member_id = ? AND scope_key = ?",
                    (gm.member_id, scope_key),
                ).fetchall()
                alias_rows = conn.execute(
                    "SELECT alias, status FROM member_aliases "
                    "WHERE member_id = ? AND scope_key = ?",
                    (gm.member_id, scope_key),
                ).fetchall()
                fact_rows = conn.execute(
                    "SELECT category, fact_key, content, confidence, status FROM member_facts "
                    "WHERE member_id = ? AND scope_key = ?",
                    (gm.member_id, scope_key),
                ).fetchall()
                if ov is None and not qq_rows and not alias_rows and not fact_rows:
                    continue
                entry: dict[str, Any] = {
                    "member_id": gm.member_id,
                    "match_name": gm.canonical_name,
                }
                if gm.qq_ids:
                    entry["match_qq"] = gm.qq_ids[0]
                if ov is not None:
                    entry["deleted"] = bool(ov["is_deleted"])
                    entry["canonical_name"] = ov["canonical_name"]
                    entry["bio"] = ov["bio"]
                    entry["locked_level"] = ov["locked_level"]
                add_qqs = [str(r["qq_id"]) for r in qq_rows if r["status"] == "active"]
                rem_qqs = [str(r["qq_id"]) for r in qq_rows if r["status"] == "deleted"]
                add_aliases = [str(r["alias"]) for r in alias_rows if r["status"] == "active"]
                rem_aliases = [str(r["alias"]) for r in alias_rows if r["status"] == "deleted"]
                add_facts = [
                    {
                        "category": str(r["category"]),
                        "fact_key": str(r["fact_key"]),
                        "content": str(r["content"]),
                        "confidence": float(r["confidence"]),
                    }
                    for r in fact_rows
                    if r["status"] == "active"
                ]
                rem_fact_keys = [
                    str(r["fact_key"])
                    for r in fact_rows
                    if r["status"] == "deleted" and str(r["fact_key"])
                ]
                if add_qqs:
                    entry["add_qq_ids"] = add_qqs
                if rem_qqs:
                    entry["remove_qq_ids"] = rem_qqs
                if add_aliases:
                    entry["add_aliases"] = add_aliases
                if rem_aliases:
                    entry["remove_aliases"] = rem_aliases
                if add_facts:
                    entry["add_facts"] = add_facts
                if rem_fact_keys:
                    entry["remove_fact_keys"] = rem_fact_keys
                payload.append(entry)
        return payload

    def import_yaml(
        self,
        raw_yaml: str,
        *,
        scope_key: int | str,
        mode: Literal["merge", "replace_scope"] = "merge",
        dry_run: bool = True,
        actor: ProfileActor | None = None,
        assert_write_allowed: Callable[[], None] | None = None,
        check_sensitive: bool = True,
    ) -> ImportPreview:
        """Preview or atomically import YAML v2/v1 into ``scope_key``."""
        norm_scope = normalize_scope_key(scope_key)
        eff_actor = actor or ProfileActor(
            user_id="web",
            tier=ProfileStickyLevel.GLOBAL_ADMIN,
            writer="yaml_import",
            source_kind="yaml_import",
        )
        check_scope_write_permission(eff_actor, norm_scope)
        if mode not in {"merge", "replace_scope"}:
            raise ProfileValidationError(f"非法的导入模式：{mode!r}")

        doc = decode_profiles_yaml(raw_yaml, default_scope=norm_scope)
        if norm_scope == GLOBAL_SCOPE_KEY and doc.overrides:
            raise ProfileValidationError("全局作用域不支持 overrides 段")

        # Validate every entry upfront before opening any write transaction.
        validated_members: list[ParsedMemberInput] = []
        for item in doc.members:
            if item.account_kind == "special_account" and not eff_actor.is_global_admin:
                raise ProfilePermissionError("仅全局管理员可导入 special_account 条目")
            clean_name = validate_canonical_name(
                item.canonical_name,
                scope_key=norm_scope,
                is_admin=eff_actor.is_admin,
                check_sensitive=check_sensitive,
                sensitive_filter=self._sensitive_filter,
            )
            clean_bio = validate_bio(
                item.bio,
                scope_key=norm_scope,
                is_admin=eff_actor.is_admin,
                check_sensitive=check_sensitive,
                sensitive_filter=self._sensitive_filter,
            )
            clean_qqs = [validate_qq_id(q) for q in item.qq_ids]
            if len(clean_qqs) > MAX_QQ_IDS_PER_MEMBER:
                raise ProfileValidationError(
                    f"成员「{clean_name}」QQ 数量超过上限 {MAX_QQ_IDS_PER_MEMBER}"
                )
            clean_aliases = [
                validate_alias(
                    a,
                    scope_key=norm_scope,
                    is_admin=eff_actor.is_admin,
                    check_sensitive=check_sensitive,
                    sensitive_filter=self._sensitive_filter,
                )
                for a in item.aliases
            ]
            if len(clean_aliases) > MAX_ALIASES_PER_MEMBER:
                raise ProfileValidationError(
                    f"成员「{clean_name}」别名数量超过上限 {MAX_ALIASES_PER_MEMBER}"
                )
            for f in item.facts:
                f.content = validate_fact_content(
                    f.content,
                    scope_key=norm_scope,
                    is_admin=eff_actor.is_admin,
                    check_sensitive=check_sensitive,
                    sensitive_filter=self._sensitive_filter,
                )
            validated_members.append(
                ParsedMemberInput(
                    member_id=item.member_id,
                    canonical_name=clean_name,
                    account_kind=item.account_kind,
                    bio=clean_bio,
                    locked_level=item.locked_level,
                    qq_ids=clean_qqs,
                    aliases=clean_aliases,
                    facts=item.facts,
                )
            )

        preview = ImportPreview(
            scope_key=norm_scope,
            mode=mode,
            dry_run=dry_run,
            format_version=doc.format_version,
        )

        if dry_run:
            mem_conn = sqlite3.connect(":memory:")
            mem_conn.row_factory = sqlite3.Row
            try:
                with self.store.read_conn() as src_conn:
                    src_conn.backup(mem_conn)
                mem_conn.execute("PRAGMA foreign_keys=ON")
                self._apply_import_tx(
                    mem_conn,
                    norm_scope,
                    validated_members,
                    doc.overrides,
                    mode=mode,
                    actor=eff_actor,
                    preview=preview,
                    check_sensitive=check_sensitive,
                )
            finally:
                mem_conn.close()
            return preview

        now = time.time()
        with self.store.write_tx(before_commit_check=assert_write_allowed) as conn:
            self._apply_import_tx(
                conn,
                norm_scope,
                validated_members,
                doc.overrides,
                mode=mode,
                actor=eff_actor,
                preview=preview,
                check_sensitive=check_sensitive,
                now=now,
            )
            ProfileStore.bump_scope_revision(conn, norm_scope, now)
        return preview

    def _apply_import_tx(
        self,
        conn: sqlite3.Connection,
        scope_key: str,
        members: list[ParsedMemberInput],
        overrides: list[ParsedOverrideInput],
        *,
        mode: Literal["merge", "replace_scope"],
        actor: ProfileActor,
        preview: ImportPreview,
        check_sensitive: bool,
        now: float | None = None,
    ) -> None:
        ts = time.time() if now is None else float(now)

        if mode == "replace_scope":
            existing_owned = [
                m
                for m in query_effective_members(conn, scope_key, include_hidden=True)
                if m.owner_scope == scope_key
            ]
            for m in existing_owned:
                ProfileStore.update_member_tx(
                    conn,
                    m.member_id,
                    status="deleted",
                    writer=actor.writer,
                    source_kind=actor.source_kind,
                    owner_user_id=actor.user_id,
                    now=ts,
                )
                conn.execute(
                    "UPDATE member_qq_bindings SET status = 'deleted', is_primary = 0, "
                    "updated_at = ? WHERE member_id = ? AND status = 'active'",
                    (ts, m.member_id),
                )
                preview.deleted += 1
                preview.items.append(
                    ImportPreviewItem(
                        action="delete",
                        canonical_name=m.canonical_name,
                        member_id=m.member_id,
                        qq_ids=m.qq_ids,
                        detail="replace_scope 清空旧条目",
                    )
                )
            if scope_key != GLOBAL_SCOPE_KEY:
                conn.execute(
                    "DELETE FROM member_scope_overrides WHERE scope_key = ?", (scope_key,)
                )
                conn.execute("DELETE FROM member_qq_bindings WHERE scope_key = ?", (scope_key,))
                conn.execute("DELETE FROM member_aliases WHERE scope_key = ?", (scope_key,))
                conn.execute("DELETE FROM member_facts WHERE scope_key = ?", (scope_key,))

        existing_in_scope = [
            m
            for m in query_effective_members(conn, scope_key, include_hidden=True)
            if m.owner_scope == scope_key
        ]

        for item in members:
            matched: EffectiveMember | None = None
            if item.member_id:
                matched = next(
                    (m for m in existing_in_scope if m.member_id == item.member_id), None
                )
            if matched is None and item.qq_ids:
                qq_set = set(item.qq_ids)
                qq_hits = [m for m in existing_in_scope if qq_set & set(m.qq_ids)]
                if len(qq_hits) == 1:
                    matched = qq_hits[0]
            if matched is None:
                name_hits = [
                    m
                    for m in existing_in_scope
                    if m.canonical_name.casefold() == item.canonical_name.casefold()
                ]
                if len(name_hits) == 1:
                    matched = name_hits[0]

            if matched is not None:
                mid = matched.member_id
                ProfileStore.update_member_tx(
                    conn,
                    mid,
                    canonical_name=item.canonical_name,
                    bio=item.bio,
                    account_kind=item.account_kind,
                    locked_level=item.locked_level,
                    name_sticky_level=ratchet_sticky_level(
                        matched.name_sticky_level, actor.tier
                    ),
                    bio_sticky_level=(
                        ratchet_sticky_level(matched.bio_sticky_level, actor.tier)
                        if item.bio
                        else matched.bio_sticky_level
                    ),
                    writer=actor.writer,
                    source_kind=actor.source_kind,
                    owner_user_id=actor.user_id,
                    now=ts,
                )
                preview.updated += 1
                preview.items.append(
                    ImportPreviewItem(
                        action="update",
                        canonical_name=item.canonical_name,
                        member_id=mid,
                        qq_ids=tuple(item.qq_ids),
                    )
                )
            else:
                rec = ProfileStore.insert_member_tx(
                    conn,
                    member_id=item.member_id or None,
                    owner_scope=scope_key,
                    canonical_name=item.canonical_name,
                    account_kind=item.account_kind,
                    bio=item.bio,
                    name_sticky_level=int(actor.tier),
                    bio_sticky_level=int(actor.tier) if item.bio else 0,
                    locked_level=item.locked_level,
                    writer=actor.writer,
                    source_kind=actor.source_kind,
                    owner_user_id=actor.user_id,
                    now=ts,
                )
                mid = rec.id
                preview.created += 1
                preview.items.append(
                    ImportPreviewItem(
                        action="create",
                        canonical_name=item.canonical_name,
                        member_id=mid,
                        qq_ids=tuple(item.qq_ids),
                    )
                )

            for idx, qq in enumerate(item.qq_ids):
                ProfileStore.upsert_qq_binding_tx(
                    conn,
                    member_id=mid,
                    scope_key=scope_key,
                    qq_id=qq,
                    is_primary=(idx == 0),
                    status="active",
                    sticky_level=int(actor.tier),
                    writer=actor.writer,
                    source_kind=actor.source_kind,
                    owner_user_id=actor.user_id,
                    now=ts,
                )
            for alias in item.aliases:
                ProfileStore.upsert_alias_tx(
                    conn,
                    member_id=mid,
                    scope_key=scope_key,
                    alias=alias,
                    status="active",
                    sticky_level=int(actor.tier),
                    writer=actor.writer,
                    source_kind=actor.source_kind,
                    owner_user_id=actor.user_id,
                    now=ts,
                )
            for fact in item.facts:
                ProfileStore.upsert_fact_tx(
                    conn,
                    member_id=mid,
                    scope_key=scope_key,
                    content=fact.content,
                    category=fact.category,
                    fact_key=fact.fact_key,
                    confidence=fact.confidence,
                    sticky_level=int(actor.tier),
                    writer=actor.writer,
                    source_kind=actor.source_kind,
                    owner_user_id=actor.user_id,
                    now=ts,
                )
            # Refresh snapshot list for duplicate detection across entries
            existing_in_scope = [
                m
                for m in query_effective_members(conn, scope_key, include_hidden=True)
                if m.owner_scope == scope_key
            ]

        if overrides and scope_key != GLOBAL_SCOPE_KEY:
            global_members = query_effective_members(conn, GLOBAL_SCOPE_KEY, include_hidden=True)
            for ov in overrides:
                target = self._resolve_override_target(global_members, ov)
                if target is None:
                    preview.skipped += 1
                    preview.warnings.append(
                        f"覆写目标未找到（member_id={ov.member_id!r}, "
                        f"match_qq={ov.match_qq!r}, match_name={ov.match_name!r}），已跳过"
                    )
                    continue
                clean_ov_name: str | None = None
                if ov.has_canonical_name and ov.canonical_name is not None:
                    clean_ov_name = validate_canonical_name(
                        ov.canonical_name,
                        scope_key=scope_key,
                        is_admin=actor.is_admin,
                        check_sensitive=check_sensitive,
                        sensitive_filter=self._sensitive_filter,
                    )
                clean_ov_bio: str | None = None
                if ov.has_bio and ov.bio is not None:
                    clean_ov_bio = validate_bio(
                        ov.bio,
                        scope_key=scope_key,
                        is_admin=actor.is_admin,
                        check_sensitive=check_sensitive,
                        sensitive_filter=self._sensitive_filter,
                    )
                ProfileStore.upsert_override_tx(
                    conn,
                    target.member_id,
                    scope_key,
                    set_canonical_name=ov.has_canonical_name,
                    canonical_name=clean_ov_name,
                    set_bio=ov.has_bio,
                    bio=clean_ov_bio,
                    set_locked_level=ov.has_locked_level,
                    locked_level=ov.locked_level,
                    set_is_deleted=True,
                    is_deleted=ov.deleted,
                    name_sticky_level=int(actor.tier) if ov.has_canonical_name else None,
                    bio_sticky_level=int(actor.tier) if ov.has_bio else None,
                    writer=actor.writer,
                    source_kind=actor.source_kind,
                    owner_user_id=actor.user_id,
                    now=ts,
                )
                for qq in ov.add_qq_ids:
                    clean_qq = validate_qq_id(qq)
                    ProfileStore.upsert_qq_binding_tx(
                        conn,
                        member_id=target.member_id,
                        scope_key=scope_key,
                        qq_id=clean_qq,
                        status="active",
                        sticky_level=int(actor.tier),
                        writer=actor.writer,
                        source_kind=actor.source_kind,
                        owner_user_id=actor.user_id,
                        now=ts,
                    )
                for qq in ov.remove_qq_ids:
                    clean_qq = validate_qq_id(qq)
                    ProfileStore.upsert_qq_binding_tx(
                        conn,
                        member_id=target.member_id,
                        scope_key=scope_key,
                        qq_id=clean_qq,
                        status="deleted",
                        sticky_level=int(actor.tier),
                        writer=actor.writer,
                        source_kind=actor.source_kind,
                        owner_user_id=actor.user_id,
                        now=ts,
                    )
                for alias in ov.add_aliases:
                    clean_a = validate_alias(
                        alias,
                        scope_key=scope_key,
                        is_admin=actor.is_admin,
                        check_sensitive=check_sensitive,
                        sensitive_filter=self._sensitive_filter,
                    )
                    ProfileStore.upsert_alias_tx(
                        conn,
                        member_id=target.member_id,
                        scope_key=scope_key,
                        alias=clean_a,
                        status="active",
                        sticky_level=int(actor.tier),
                        writer=actor.writer,
                        source_kind=actor.source_kind,
                        owner_user_id=actor.user_id,
                        now=ts,
                    )
                for alias in ov.remove_aliases:
                    clean_a = validate_alias(
                        alias,
                        scope_key=scope_key,
                        is_admin=True,
                        check_sensitive=False,
                    )
                    ProfileStore.upsert_alias_tx(
                        conn,
                        member_id=target.member_id,
                        scope_key=scope_key,
                        alias=clean_a,
                        status="deleted",
                        sticky_level=int(actor.tier),
                        writer=actor.writer,
                        source_kind=actor.source_kind,
                        owner_user_id=actor.user_id,
                        now=ts,
                    )
                for fact in ov.add_facts:
                    clean_fc = validate_fact_content(
                        fact.content,
                        scope_key=scope_key,
                        is_admin=actor.is_admin,
                        check_sensitive=check_sensitive,
                        sensitive_filter=self._sensitive_filter,
                    )
                    ProfileStore.upsert_fact_tx(
                        conn,
                        member_id=target.member_id,
                        scope_key=scope_key,
                        content=clean_fc,
                        category=fact.category,
                        fact_key=fact.fact_key,
                        confidence=fact.confidence,
                        sticky_level=int(actor.tier),
                        writer=actor.writer,
                        source_kind=actor.source_kind,
                        owner_user_id=actor.user_id,
                        now=ts,
                    )
                for fkey in ov.remove_fact_keys:
                    ProfileStore.upsert_fact_tx(
                        conn,
                        member_id=target.member_id,
                        scope_key=scope_key,
                        content="(removed)",
                        fact_key=fkey,
                        status="deleted",
                        sticky_level=int(actor.tier),
                        writer=actor.writer,
                        source_kind=actor.source_kind,
                        owner_user_id=actor.user_id,
                        now=ts,
                    )
                preview.overridden += 1
                preview.items.append(
                    ImportPreviewItem(
                        action="override",
                        canonical_name=clean_ov_name or target.canonical_name,
                        member_id=target.member_id,
                        qq_ids=target.qq_ids,
                        detail="群级覆写" + ("（已隐藏）" if ov.deleted else ""),
                    )
                )

    @staticmethod
    def _resolve_override_target(
        global_members: list[EffectiveMember], ov: ParsedOverrideInput
    ) -> EffectiveMember | None:
        if ov.member_id:
            hit = next((m for m in global_members if m.member_id == ov.member_id), None)
            if hit is not None:
                return hit
        if ov.match_qq:
            hits = [m for m in global_members if ov.match_qq in m.qq_ids]
            if len(hits) == 1:
                return hits[0]
        if ov.match_name:
            folded = ov.match_name.casefold()
            hits = [m for m in global_members if m.canonical_name.casefold() == folded]
            if len(hits) == 1:
                return hits[0]
        return None


__all__ = [
    "ObservedQQChecker",
    "ProfileService",
    "RecallChecker",
]
