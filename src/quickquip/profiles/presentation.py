"""Framework-agnostic member disambiguation, target resolution, and public profile projection.

Depends ONLY on ``common/`` and ``profiles/`` so adapters (e.g. ``/member``,
``/profile``) share a single sanitized and sensitive-scrubbed presentation layer.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from quickquip.common.identity_sources import IdentityQueryResolution, IdentitySnapshot
from quickquip.common.sensitive_filter import (
    SCRUB_PLACEHOLDER,
    SensitiveFilter,
    get_filter as get_sensitive_filter,
)
from quickquip.profiles.models import EffectiveMember
from quickquip.profiles.sanitize import QQ_PATTERN, neutralize_profile_text
from quickquip.profiles.service import ProfileService


def scrub_profile_text(
    text: str,
    *,
    sensitive_filter: SensitiveFilter | None = None,
) -> str:
    """Single-line sanitize and sensitive-word scrub a profile display string."""
    cleaned = neutralize_profile_text(text)
    if not cleaned:
        return ""
    active_filter = sensitive_filter if sensitive_filter is not None else get_sensitive_filter()
    if active_filter is not None and active_filter.is_loaded:
        cleaned = active_filter.scrub(cleaned, SCRUB_PLACEHOLDER)
    return cleaned


def format_ambiguous_resolution(
    snapshot: IdentitySnapshot,
    query: str,
    *,
    resolution: IdentityQueryResolution | None = None,
    sensitive_filter: SensitiveFilter | None = None,
) -> str:
    """Format an ambiguous query resolution with all fields sanitized and scrubbed."""
    res = resolution if resolution is not None else snapshot.resolve_query(query)
    labels: list[str] = []
    for entry in res.entries:
        name = scrub_profile_text(entry.canonical_name, sensitive_filter=sensitive_filter)
        if entry.qq_ids:
            labels.append(f"{name}（QQ {'/'.join(entry.qq_ids)}）")
        else:
            labels.append(f"{name}（未绑定 QQ）")
    for qq in sorted(res.unregistered_qqs):
        card = scrub_profile_text(snapshot.name(qq), sensitive_filter=sensitive_filter)
        labels.append(f"{card}（QQ {qq}，未建档）")
    clean_query = scrub_profile_text(query, sensitive_filter=sensitive_filter)
    return f"成员「{clean_query}」存在歧义：{'、'.join(labels)}。请改用 @某人 或具体 QQ 号。"


def format_ambiguous_members(
    query: str,
    members: Sequence[EffectiveMember],
    *,
    sensitive_filter: SensitiveFilter | None = None,
) -> str:
    """Format ambiguous ``EffectiveMember`` search results safely."""
    labels = [
        f"{scrub_profile_text(m.canonical_name, sensitive_filter=sensitive_filter)}"
        f"（{'/'.join(m.qq_ids) if m.qq_ids else m.member_id}）"
        for m in members
    ]
    clean_query = scrub_profile_text(query, sensitive_filter=sensitive_filter)
    return f"成员「{clean_query}」存在歧义：{'、'.join(labels)}。请改用 @某人 或具体 QQ 号。"


def resolve_target_member(
    profile_service: ProfileService,
    group_id: str,
    *,
    snapshot: IdentitySnapshot | None = None,
    at_qq: str | None = None,
    query: str = "",
    target_scope: str | None = None,
    sensitive_filter: SensitiveFilter | None = None,
) -> tuple[EffectiveMember | None, str | None]:
    """Resolve a target ``EffectiveMember`` with sanitized error/ambiguity feedback."""
    lookup_scope = target_scope or group_id
    if at_qq:
        member = profile_service.get_member_by_qq(lookup_scope, at_qq, include_hidden=False)
        if member is None:
            return None, f"未找到 QQ {at_qq} 对应的成员档案。"
        return member, None

    q = query.strip().removeprefix("@")
    if not q:
        return None, "请指定目标成员（@某人、标准名、别名或 QQ 号）。"
    if q.startswith("m_"):
        member = profile_service.get_member(lookup_scope, q, include_hidden=False)
        if member is None:
            clean_id = scrub_profile_text(q, sensitive_filter=sensitive_filter)
            return None, f"未找到 ID 为 {clean_id} 的成员档案。"
        return member, None

    if QQ_PATTERN.fullmatch(q):
        member = profile_service.get_member_by_qq(lookup_scope, q, include_hidden=False)
        if member is None:
            return None, f"未找到 QQ {q} 对应的成员档案。"
        return member, None

    if lookup_scope == group_id and snapshot is not None:
        resolution = snapshot.resolve_query(q)
        if resolution.is_ambiguous:
            return None, format_ambiguous_resolution(
                snapshot, q, resolution=resolution, sensitive_filter=sensitive_filter
            )
        if len(resolution.entries) == 1:
            entry = resolution.entries[0]
            if entry.member_id:
                member = profile_service.get_member(
                    lookup_scope, entry.member_id, include_hidden=False
                )
                if member is not None:
                    return member, None
            if entry.qq_ids:
                member = profile_service.get_member_by_qq(
                    lookup_scope, entry.qq_ids[0], include_hidden=False
                )
                if member is not None:
                    return member, None

    matches = profile_service.search_members(lookup_scope, q, limit=5)
    folded = q.casefold()
    exact = [
        m
        for m in matches
        if folded in {m.canonical_name.casefold(), *(a.casefold() for a in m.aliases), *m.qq_ids}
    ]
    pool = exact or matches
    if not pool:
        clean_q = scrub_profile_text(q, sensitive_filter=sensitive_filter)
        return None, f"未找到与「{clean_q}」匹配的成员档案。"
    if len(pool) > 1:
        return None, format_ambiguous_members(q, pool, sensitive_filter=sensitive_filter)
    return pool[0], None


@dataclass(frozen=True, slots=True)
class BiographyTargetResolution:
    """Resolved target identity for ``/profile`` biography generation."""

    target_user_id: str | None = None
    target_qqs: frozenset[str] = frozenset()
    display_name: str = ""
    error_message: str | None = None


def resolve_biography_target(
    snapshot: IdentitySnapshot,
    *,
    at_qq: str | None = None,
    query_text: str = "",
    sensitive_filter: SensitiveFilter | None = None,
) -> BiographyTargetResolution:
    """Resolve ``/profile`` target via @QQ, name, alias, or QQ with full sanitization."""
    target_user_id: str | None = str(at_qq).strip() if at_qq else None
    target_qqs: set[str] = set()
    resolved_entry = None
    snapshot_index = getattr(snapshot, "index", None)

    if target_user_id:
        resolved_entry = (
            snapshot_index.by_qq.get(target_user_id) if snapshot_index is not None else None
        )
        target_qqs.add(target_user_id)
    else:
        clean_raw = query_text.strip()
        if not clean_raw:
            return BiographyTargetResolution(
                error_message="用法：/profile [short|middle|long|full] <@某人|名字|别名|QQ>"
            )
        resolution = snapshot.resolve_query(clean_raw)
        if resolution.is_ambiguous:
            return BiographyTargetResolution(
                error_message=format_ambiguous_resolution(
                    snapshot,
                    clean_raw,
                    resolution=resolution,
                    sensitive_filter=sensitive_filter,
                )
            )
        if resolution.entity_count == 0:
            safe_q = scrub_profile_text(clean_raw, sensitive_filter=sensitive_filter)
            return BiographyTargetResolution(error_message=f"未找到成员「{safe_q}」")
        if not resolution.qqs:
            only_raw = (
                resolution.entries[0].canonical_name if resolution.entries else clean_raw
            )
            safe_name = scrub_profile_text(only_raw, sensitive_filter=sensitive_filter)
            return BiographyTargetResolution(
                error_message=(
                    f"成员「{safe_name}」尚未绑定 QQ 号，暂无发言记录可生成人物志。"
                )
            )
        target_user_id = snapshot.primary_qq(set(resolution.qqs))
        if not target_user_id:
            safe_q = scrub_profile_text(clean_raw, sensitive_filter=sensitive_filter)
            return BiographyTargetResolution(error_message=f"未找到成员「{safe_q}」")
        resolved_entry = (
            resolution.entries[0]
            if resolution.entries
            else (snapshot_index.by_qq.get(str(target_user_id)) if snapshot_index else None)
        )
        target_qqs.update(str(q) for q in resolution.qqs)

    if resolved_entry is not None:
        for qq in resolved_entry.qq_ids:
            if snapshot_index is None or snapshot_index.by_qq.get(qq) is resolved_entry:
                target_qqs.add(str(qq))
    target_qqs.add(str(target_user_id))

    safe_display = (
        scrub_profile_text(snapshot.name(target_user_id), sensitive_filter=sensitive_filter)
        or f"QQ{target_user_id}"
    )
    return BiographyTargetResolution(
        target_user_id=str(target_user_id),
        target_qqs=frozenset(target_qqs),
        display_name=safe_display,
        error_message=None,
    )


def project_public_member_profile_context(
    profile_service: ProfileService,
    group_id: str,
    target_qq: str,
    *,
    enabled: bool = True,
    max_aliases: int = 6,
    max_facts: int = 8,
    sensitive_filter: SensitiveFilter | None = None,
) -> str:
    """Project an active-only, sanitized & scrubbed public profile summary for display/biography."""
    if not enabled:
        return ""
    try:
        eff = profile_service.get_member_by_qq(
            str(group_id),
            str(target_qq),
            include_hidden=False,
            include_inactive_facts=False,
        )
    except Exception:
        return ""
    if eff is None or eff.status != "active":
        return ""

    lines: list[str] = []
    if eff.aliases:
        clean_aliases = [
            a
            for a in (
                scrub_profile_text(alias, sensitive_filter=sensitive_filter)
                for alias in eff.aliases[:max_aliases]
            )
            if a
        ]
        if clean_aliases:
            lines.append(f"- 常用称呼/别名：{'、'.join(clean_aliases)}")
    clean_bio = scrub_profile_text(eff.bio, sensitive_filter=sensitive_filter)
    if clean_bio:
        lines.append(f"- 简介：{clean_bio}")
    active_facts = [f for f in eff.facts if f.status == "active"]
    if active_facts:
        clean_facts = [
            c
            for c in (
                scrub_profile_text(f.content, sensitive_filter=sensitive_filter)
                for f in active_facts[:max_facts]
            )
            if c
        ]
        if clean_facts:
            lines.append("- 已知个人特征：" + "；".join(clean_facts))
    return "\n".join(lines)


__all__ = [
    "BiographyTargetResolution",
    "format_ambiguous_members",
    "format_ambiguous_resolution",
    "project_public_member_profile_context",
    "resolve_biography_target",
    "resolve_target_member",
    "scrub_profile_text",
]
