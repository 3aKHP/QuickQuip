"""Six-tier sticky-level authorization and Target Privilege Floor for member profiles."""

from __future__ import annotations

from collections.abc import Collection, Iterable
from dataclasses import dataclass
from enum import IntEnum

from quickquip.common.admins import ActorRole, parse_actor_role
from quickquip.profiles.config import GLOBAL_SCOPE_KEY
from quickquip.profiles.models import (
    EffectiveMember,
    MemberFactRecord,
    ProfilePermissionError,
    ProfileValidationError,
    VALID_LOCK_LEVELS,
)


class ProfileStickyLevel(IntEnum):
    """Six-tier monotonic sticky authority matrix (design-spec §5.1)."""

    AUTO_DREAM = 0
    MEMBER = 1
    SELF = 2
    GROUP_ADMIN = 3
    GROUP_OWNER = 4
    GLOBAL_ADMIN = 5


@dataclass(frozen=True, slots=True)
class ProfileActor:
    """Normalized mutation actor carrying effective tier and provenance metadata."""

    user_id: str = ""
    tier: ProfileStickyLevel = ProfileStickyLevel.MEMBER
    writer: str = "command"
    source_kind: str = "manual"

    @property
    def is_admin(self) -> bool:
        return self.tier >= ProfileStickyLevel.GROUP_ADMIN

    @property
    def is_global_admin(self) -> bool:
        return self.tier >= ProfileStickyLevel.GLOBAL_ADMIN


def actor_role_to_sticky_level(
    role: ActorRole | str | None,
    *,
    is_self: bool = False,
    is_auto_dream: bool = False,
) -> ProfileStickyLevel:
    """Convert common ActorRole into a six-tier ProfileStickyLevel."""
    if is_auto_dream:
        return ProfileStickyLevel.AUTO_DREAM
    parsed = parse_actor_role(role, default=ActorRole.MEMBER)
    if parsed == ActorRole.GLOBAL_ADMIN:
        return ProfileStickyLevel.GLOBAL_ADMIN
    if parsed == ActorRole.GROUP_OWNER:
        return ProfileStickyLevel.GROUP_OWNER
    if parsed == ActorRole.GROUP_ADMIN:
        return ProfileStickyLevel.GROUP_ADMIN
    return ProfileStickyLevel.SELF if is_self else ProfileStickyLevel.MEMBER


def ratchet_sticky_level(old_sticky: int, actor_tier: ProfileStickyLevel | int) -> int:
    """Monotonic sticky ratchet: ``new_sticky = max(old_sticky, actor_tier)``."""
    return max(int(old_sticky), int(actor_tier))


def is_protected_non_human(
    account_kind: str = "person",
    target_qq_ids: Iterable[str] = (),
    bot_self_id: str = "",
) -> bool:
    """Return True when target is a ``special_account`` or matches ``bot_self_id``."""
    if account_kind == "special_account":
        return True
    bot_key = str(bot_self_id or "").strip()
    if not bot_key:
        return False
    normalized_qqs = {str(qq).strip() for qq in target_qq_ids if str(qq).strip()}
    return bot_key in normalized_qqs


def compute_target_privilege_floor(
    *,
    account_kind: str = "person",
    target_qq_ids: Iterable[str] = (),
    bot_self_id: str = "",
    global_admin_qqs: Collection[str] = (),
    group_owner_qqs: Collection[str] = (),
    group_admin_qqs: Collection[str] = (),
) -> ProfileStickyLevel:
    """Compute real-time Target Privilege Floor (design-spec §5.1 / §5.2).

    - ``special_account``, ``bot_self_id``, or any QQ in ``AdminRegistry`` -> floor 5
    - any QQ belonging to the current group's ``GROUP_OWNER`` -> floor 4
    - any QQ belonging to the current group's ``GROUP_ADMIN`` -> floor 3
    - otherwise -> floor 0
    """
    normalized_qqs = {str(qq).strip() for qq in target_qq_ids if str(qq).strip()}
    if is_protected_non_human(
        account_kind=account_kind,
        target_qq_ids=normalized_qqs,
        bot_self_id=bot_self_id,
    ):
        return ProfileStickyLevel.GLOBAL_ADMIN

    if global_admin_qqs:
        admins_set = {str(qq).strip() for qq in global_admin_qqs if str(qq).strip()}
        if normalized_qqs & admins_set:
            return ProfileStickyLevel.GLOBAL_ADMIN

    if group_owner_qqs:
        owners_set = {str(qq).strip() for qq in group_owner_qqs if str(qq).strip()}
        if normalized_qqs & owners_set:
            return ProfileStickyLevel.GROUP_OWNER

    if group_admin_qqs:
        group_admins_set = {str(qq).strip() for qq in group_admin_qqs if str(qq).strip()}
        if normalized_qqs & group_admins_set:
            return ProfileStickyLevel.GROUP_ADMIN

    return ProfileStickyLevel.AUTO_DREAM


def validate_lock_level(level: int) -> int:
    """Validate lock level value (0 / 3 / 4 / 5)."""
    try:
        numeric = int(level)
    except (TypeError, ValueError) as exc:
        raise ProfileValidationError(f"非法锁定等级：{level!r}") from exc
    if numeric not in VALID_LOCK_LEVELS:
        raise ProfileValidationError("锁定等级仅允许 0（未锁）、3（群管）、4（群主）、5（全局管）")
    return numeric


def check_scope_write_permission(actor: ProfileActor, scope_key: str) -> None:
    """Enforce global vs group scope boundary."""
    if scope_key == GLOBAL_SCOPE_KEY and actor.tier < ProfileStickyLevel.GLOBAL_ADMIN:
        raise ProfilePermissionError("仅全局管理员可修改全局成员档案")
    if scope_key != GLOBAL_SCOPE_KEY and not (scope_key.isascii() and scope_key.isdigit()):
        raise ProfilePermissionError(f"不支持写入该作用域：{scope_key}")


def check_field_permission(
    actor: ProfileActor,
    *,
    scope_key: str,
    field_name: str,
    target_floor: ProfileStickyLevel = ProfileStickyLevel.AUTO_DREAM,
    locked_level: int = 0,
    field_sticky: int = 0,
    is_target_self: bool = False,
    is_target_registered: bool = True,
    self_bio_enabled: bool = True,
    fact_owner_user_id: str = "",
    new_lock_level: int | None = None,
    is_protected_non_human: bool = False,
    fact_writer: str = "",
    fact_scope_key: str = "",
    self_authored_evidence_verified: bool = False,
) -> None:
    """Raise :class:`ProfilePermissionError` if ``actor`` cannot mutate ``field_name``."""
    check_scope_write_permission(actor, scope_key)

    tier = actor.tier

    # Tier 0: AUTO_DREAM — explicit Decision 3 gate evaluated before generic target_floor.
    if tier == ProfileStickyLevel.AUTO_DREAM:
        if scope_key == GLOBAL_SCOPE_KEY:
            raise ProfilePermissionError("auto-dream 禁止写入全局成员档案")
        if is_protected_non_human:
            raise ProfilePermissionError("auto-dream 禁止写入特殊账号或 Bot 自身档案")
        if int(locked_level) > 0:
            raise ProfilePermissionError(
                f"目标档案已锁定（等级 {locked_level}），auto-dream 禁止写入"
            )
        if field_name not in {"fact_add", "fact_edit", "fact_retire", "create_member"}:
            raise ProfilePermissionError(
                f"auto-dream 仅允许维护本群低粘滞事实或新建本群成员档案，禁止操作 {field_name}"
            )
        if field_name in {"fact_edit", "fact_retire"}:
            if (
                int(field_sticky) != int(ProfileStickyLevel.AUTO_DREAM)
                or str(fact_writer or "") != "auto_dream"
                or str(fact_scope_key or "") != str(scope_key)
            ):
                raise ProfilePermissionError(
                    "auto-dream 仅允许修改或退役本群自写的低粘滞（sticky=0）事实条目"
                )
        if (
            target_floor >= ProfileStickyLevel.GROUP_ADMIN
            and field_name in {"fact_add", "fact_edit", "create_member"}
            and not self_authored_evidence_verified
        ):
            raise ProfilePermissionError("高权成员建档与事实仅允许采信本人亲口发言作为证据")
        return

    # Target Privilege Floor and member-level lock apply to every mutation.
    if tier < target_floor:
        raise ProfilePermissionError(
            f"目标档案受特权下界（{target_floor.name}）保护，当前权限不足"
        )
    if tier < int(locked_level):
        raise ProfilePermissionError(
            f"目标档案已锁定（等级 {locked_level}），当前权限不足"
        )
    if tier < int(field_sticky):
        raise ProfilePermissionError(
            f"字段 {field_name} 粘滞等级为 {field_sticky}，当前权限不足"
        )

    # account_kind is globally admin-only.
    if field_name == "account_kind":
        if tier < ProfileStickyLevel.GLOBAL_ADMIN:
            raise ProfilePermissionError("仅全局管理员可修改特殊账号类型")
        return

    # Lock / unlock rules.
    if field_name in {"lock", "unlock"}:
        if tier < ProfileStickyLevel.GROUP_ADMIN:
            raise ProfilePermissionError("仅管理员及以上可锁定或解锁成员档案")
        if new_lock_level is not None:
            validated = validate_lock_level(new_lock_level)
            if validated > int(tier):
                raise ProfilePermissionError(
                    f"无法设置高于自身权限等级（{int(tier)}）的锁定等级 {validated}"
                )
        return

    # Tier 1: MEMBER targeting someone else — zero write permission in Track A.
    if tier == ProfileStickyLevel.MEMBER:
        raise ProfilePermissionError("普通成员无权修改他人档案（群友轶事请使用记忆功能）")

    # Tier 2: SELF — registered & unlocked self only, bio + own facts only.
    if tier == ProfileStickyLevel.SELF:
        if not is_target_self:
            raise ProfilePermissionError("普通成员仅可维护本人档案")
        if not is_target_registered:
            raise ProfilePermissionError("未建档成员不可自助建档，请联系群管理员")
        if int(locked_level) > 0:
            raise ProfilePermissionError("本人档案已被管理员锁定，无法自助修改")
        if field_name == "bio":
            if not self_bio_enabled:
                raise ProfilePermissionError("当前未开启成员自助简介功能")
            return
        if field_name == "fact_add":
            return
        if field_name in {"fact_edit", "fact_delete"}:
            if not fact_owner_user_id or str(fact_owner_user_id) != str(actor.user_id):
                raise ProfilePermissionError("普通成员仅可修改或删除本人提交的事实条目")
            return
        raise ProfilePermissionError(f"普通成员自助模式禁止修改 {field_name}")

    # Tier 3 (GROUP_ADMIN), Tier 4 (GROUP_OWNER), Tier 5 (GLOBAL_ADMIN)
    # Scope, target_floor, locked_level, and field_sticky checks above already passed.
    return


def can_edit_field(
    actor: ProfileActor,
    *,
    scope_key: str,
    field_name: str,
    target_floor: ProfileStickyLevel = ProfileStickyLevel.AUTO_DREAM,
    locked_level: int = 0,
    field_sticky: int = 0,
    is_target_self: bool = False,
    is_target_registered: bool = True,
    self_bio_enabled: bool = True,
    fact_owner_user_id: str = "",
    is_protected_non_human: bool = False,
    fact_writer: str = "",
    fact_scope_key: str = "",
    self_authored_evidence_verified: bool = False,
) -> bool:
    """Boolean predicate wrapper around :func:`check_field_permission`."""
    try:
        check_field_permission(
            actor,
            scope_key=scope_key,
            field_name=field_name,
            target_floor=target_floor,
            locked_level=locked_level,
            field_sticky=field_sticky,
            is_target_self=is_target_self,
            is_target_registered=is_target_registered,
            self_bio_enabled=self_bio_enabled,
            fact_owner_user_id=fact_owner_user_id,
            is_protected_non_human=is_protected_non_human,
            fact_writer=fact_writer,
            fact_scope_key=fact_scope_key,
            self_authored_evidence_verified=self_authored_evidence_verified,
        )
        return True
    except ProfilePermissionError:
        return False


def is_self_authored_evidence_required(
    actor: ProfileActor,
    *,
    scope_key: str,
    target_floor: ProfileStickyLevel,
    is_protected_non_human: bool = False,
    locked_level: int = 0,
) -> bool:
    """Return True when ``AUTO_DREAM`` may write facts only with self-authored evidence."""
    if actor.tier != ProfileStickyLevel.AUTO_DREAM:
        return False
    if scope_key == GLOBAL_SCOPE_KEY or is_protected_non_human or int(locked_level) > 0:
        return False
    return target_floor >= ProfileStickyLevel.GROUP_ADMIN


def compute_editable_fields(
    actor: ProfileActor,
    member: EffectiveMember,
    *,
    scope_key: str,
    target_floor: ProfileStickyLevel,
    self_bio_enabled: bool = True,
    is_protected_non_human: bool = False,
) -> tuple[list[str], list[str]]:
    """Return ``(editable_fields, locked_fields)`` for Archivist / UI capability hints."""
    is_self = bool(actor.user_id and actor.user_id in member.qq_ids)
    use_override_sticky = (
        scope_key != GLOBAL_SCOPE_KEY
        and member.owner_scope == GLOBAL_SCOPE_KEY
        and actor.tier >= ProfileStickyLevel.GROUP_ADMIN
    )
    eff_name_sticky = (
        member.override_name_sticky_level if use_override_sticky else member.name_sticky_level
    )
    eff_bio_sticky = (
        member.override_bio_sticky_level if use_override_sticky else member.bio_sticky_level
    )
    field_specs: tuple[tuple[str, int], ...] = (
        ("canonical_name", eff_name_sticky),
        ("bio", eff_bio_sticky),
        ("qq_ids", 0),
        ("aliases", 0),
        ("fact_add", 0),
        ("lock", member.locked_level),
    )
    editable: list[str] = []
    locked: list[str] = []
    # Capability introspection for AUTO_DREAM reflects whether fact_add is conditionally
    # permitted (with self-authored evidence when target_floor >= GROUP_ADMIN).
    probe_self_authored = actor.tier == ProfileStickyLevel.AUTO_DREAM
    for name, sticky in field_specs:
        if can_edit_field(
            actor,
            scope_key=scope_key,
            field_name=name,
            target_floor=target_floor,
            locked_level=member.locked_level,
            field_sticky=sticky,
            is_target_self=is_self,
            is_target_registered=True,
            self_bio_enabled=self_bio_enabled,
            is_protected_non_human=is_protected_non_human,
            self_authored_evidence_verified=probe_self_authored,
        ):
            editable.append(name)
        else:
            locked.append(name)
    return editable, locked


def can_edit_fact(
    actor: ProfileActor,
    fact: MemberFactRecord,
    *,
    scope_key: str,
    target_floor: ProfileStickyLevel,
    locked_level: int,
    is_target_self: bool,
    is_protected_non_human: bool = False,
    self_authored_evidence_verified: bool = False,
) -> bool:
    """Convenience check for mutating a specific fact record."""
    return can_edit_field(
        actor,
        scope_key=scope_key,
        field_name="fact_edit",
        target_floor=target_floor,
        locked_level=locked_level,
        field_sticky=fact.sticky_level,
        is_target_self=is_target_self,
        is_target_registered=True,
        fact_owner_user_id=fact.owner_user_id,
        is_protected_non_human=is_protected_non_human,
        fact_writer=fact.writer,
        fact_scope_key=fact.scope_key,
        self_authored_evidence_verified=self_authored_evidence_verified,
    )


__all__ = [
    "ProfileActor",
    "ProfileStickyLevel",
    "actor_role_to_sticky_level",
    "can_edit_fact",
    "can_edit_field",
    "check_field_permission",
    "check_scope_write_permission",
    "compute_editable_fields",
    "compute_target_privilege_floor",
    "is_protected_non_human",
    "is_self_authored_evidence_required",
    "ratchet_sticky_level",
    "validate_lock_level",
]
