"""群聊 `/member` 成员档案命令与 `/llm profiles` 状态格式化。"""

from __future__ import annotations

import re

from quickquip.adapters.nonebot.command_parts._chat_utils import _is_private_chat
from quickquip.adapters.nonebot.command_parts._parsing import (
    _AT_TARGET_RE,
    _extract_at_target,
    _raw_message_text,
)
from quickquip.app.identities import identities
from quickquip.app.message_pipeline import (
    _ensure_llm_bindings,
    get_llm_service,
    profile_service,
    rate_limiter,
)
from quickquip.common.admins import ActorRole, actor_role
from quickquip.common.event_utils import strip_command_name
from quickquip.common.sensitive_filter import SCRUB_PLACEHOLDER, get_filter as get_sensitive_filter
from quickquip.profiles.config import GLOBAL_SCOPE_KEY
from quickquip.profiles.models import EffectiveMember, ProfileError
from quickquip.profiles.permissions import (
    ProfileActor,
    ProfileStickyLevel,
    actor_role_to_sticky_level,
)
from quickquip.profiles.sanitize import QQ_PATTERN, neutralize_profile_text

_PAGE_SIZE = 15
_CQ_ANY_RE = re.compile(r"\[CQ:[^\]]+\]")


def format_profiles_status(svc, chat_id, *, chat_type: str = "group") -> str:
    """格式化 `/llm profiles [status]` 展示文本。"""
    cfg = svc.config.member_profiles
    if chat_type != "group":
        return (
            "成员档案状态（私聊只读全局身份）：\n"
            f"- 全局默认启用：{'开' if cfg.enabled else '关'}\n"
            "- 写入维护：私聊不支持写入，仅群聊可用"
        )
    scope_key = svc.build_chat_scope_key(chat_id, chat_type)
    flags = profile_service.get_group_flags(scope_key)
    effective = profile_service.resolve_effective_flags(scope_key, cfg)

    def _tri_label(override: bool | None, eff: bool, default_val: bool) -> str:
        state = "开" if eff else "关"
        if override is None:
            return f"{state}（跟随全局默认：{'开' if default_val else '关'}）"
        return f"{state}（本群显式设置）"

    write_label = _tri_label(
        flags.archivist_write_enabled,
        effective.archivist_write_enabled,
        cfg.archivist_write_enabled,
    )
    return (
        "本群成员档案状态：\n"
        f"- 成员档案总开关：{_tri_label(flags.enabled, effective.enabled, cfg.enabled)}\n"
        f"- 自动写入（Archivist）：{write_label}\n"
        f"- 本人自助简介（/member bio）：{'开' if effective.self_bio_enabled else '关'}"
    )


def _scrub(text: str) -> str:
    cleaned = neutralize_profile_text(text)
    if not cleaned:
        return ""
    sf = get_sensitive_filter()
    if sf.is_loaded:
        cleaned = sf.scrub(cleaned, SCRUB_PLACEHOLDER)
    return cleaned


def _scope_badge(member: EffectiveMember, group_id: str) -> str:
    if member.owner_scope == GLOBAL_SCOPE_KEY:
        has_override = bool(
            member.overridden_fields
            or any(b.scope_key == group_id for b in member.qq_bindings)
            or any(a.scope_key == group_id for a in member.alias_records)
            or any(f.scope_key == group_id for f in member.facts if f.status == "active")
        )
        return "群覆盖" if has_override else "全局"
    return "本群"


def _format_member_detail(member: EffectiveMember, group_id: str) -> str:
    badge = _scope_badge(member, group_id)
    lock_tag = f" 🔒Lv{member.locked_level}" if member.locked_level > 0 else ""
    name = _scrub(member.canonical_name)
    lines = [f"👤 {name} [{badge}]{lock_tag}（ID: {member.member_id}，v{member.version}）"]
    if member.qq_ids:
        qq_display = [
            f"{qq}(主)" if idx == 0 and len(member.qq_ids) > 1 else qq
            for idx, qq in enumerate(member.qq_ids)
        ]
        lines.append(f"- QQ：{'、'.join(qq_display)}")
    else:
        lines.append("- QQ：未绑定")
    if member.aliases:
        lines.append(f"- 别名：{'、'.join(_scrub(a) for a in member.aliases)}")
    if member.bio:
        lines.append(f"- 简介：{_scrub(member.bio)}")
    active_facts = [f for f in member.facts if f.status == "active"]
    if active_facts:
        lines.append(f"- 个人事实（{len(active_facts)} 条）：")
        for fact in active_facts[:10]:
            lines.append(f"  #{fact.id} [{fact.category}] {_scrub(fact.content)}")
        if len(active_facts) > 10:
            lines.append(f"  …其余 {len(active_facts) - 10} 条请到 Web Admin 查看")
    return "\n".join(lines)


def _format_member_list(members: list[EffectiveMember], group_id: str, page: int) -> str:
    total = len(members)
    if total == 0:
        return "本群暂无已登记成员档案。"
    total_pages = max(1, (total + _PAGE_SIZE - 1) // _PAGE_SIZE)
    page = max(1, min(page, total_pages))
    start = (page - 1) * _PAGE_SIZE
    chunk = members[start : start + _PAGE_SIZE]
    lines = [f"📋 本群成员档案（第 {page}/{total_pages} 页，共 {total} 人）："]
    for idx, member in enumerate(chunk, start + 1):
        badge = _scope_badge(member, group_id)
        lock_tag = "🔒" if member.locked_level > 0 else ""
        qq_text = member.qq_ids[0] if member.qq_ids else "0-QQ"
        if len(member.qq_ids) > 1:
            qq_text += f"+{len(member.qq_ids) - 1}"
        bio_preview = _scrub(member.bio)
        if len(bio_preview) > 22:
            bio_preview = bio_preview[:21] + "…"
        suffix = f"：{bio_preview}" if bio_preview else ""
        member_name = _scrub(member.canonical_name)
        lines.append(f"{idx}. {member_name} ({qq_text}) [{badge}]{lock_tag}{suffix}")
    if total_pages > 1:
        lines.append(f"翻页：/member list <1-{total_pages}>")
    return "\n".join(lines)


def _format_ambiguous_candidates(group_id: str, query: str) -> str:
    snapshot = identities.snapshot(group_id)
    res = snapshot.resolve_query(query)
    labels: list[str] = []
    for entry in res.entries:
        if entry.qq_ids:
            labels.append(f"{_scrub(entry.canonical_name)}（QQ {'/'.join(entry.qq_ids)}）")
        else:
            labels.append(f"{_scrub(entry.canonical_name)}（未绑定 QQ）")
    for qq in sorted(res.unregistered_qqs):
        labels.append(f"{_scrub(snapshot.name(qq))}（QQ {qq}，未建档）")
    return f"成员「{_scrub(query)}」存在歧义：{'、'.join(labels)}。请改用 @某人 或具体 QQ 号。"


def _resolve_target_member(
    group_id: str,
    *,
    at_qq: str | None = None,
    query: str = "",
    target_scope: str | None = None,
) -> tuple[EffectiveMember | None, str | None]:
    """Resolve a target member. Returns ``(member, error_message)``."""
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
            return None, f"未找到 ID 为 {q} 的成员档案。"
        return member, None

    if QQ_PATTERN.fullmatch(q):
        member = profile_service.get_member_by_qq(lookup_scope, q, include_hidden=False)
        if member is None:
            return None, f"未找到 QQ {q} 对应的成员档案。"
        return member, None

    if lookup_scope == group_id:
        snapshot = identities.snapshot(group_id)
        if snapshot.ambiguous_query(q):
            return None, _format_ambiguous_candidates(group_id, q)
        res = snapshot.resolve_query(q)
        if len(res.entries) == 1:
            entry = res.entries[0]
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
        m for m in matches
        if folded in {m.canonical_name.casefold(), *(a.casefold() for a in m.aliases), *m.qq_ids}
    ]
    pool = exact or matches
    if not pool:
        return None, f"未找到与「{_scrub(q)}」匹配的成员档案。"
    if len(pool) > 1:
        labels = [
            f"{_scrub(m.canonical_name)}（{'/'.join(m.qq_ids) if m.qq_ids else m.member_id}）"
            for m in pool
        ]
        return (
            None,
            f"成员「{_scrub(q)}」存在歧义：{'、'.join(labels)}。请改用 @某人 或具体 QQ 号。",
        )
    return pool[0], None


def _extract_clean_args_and_at(event) -> tuple[str, str | None]:
    raw = _raw_message_text(event)
    at_qq = _extract_at_target(raw, event.get_message())
    plain_parts: list[str] = []
    for seg in event.get_message() or ():
        seg_type = getattr(seg, "type", None)
        if seg_type == "text":
            plain_parts.append(str(getattr(seg, "data", {}).get("text", "")))
        elif seg_type is None:
            plain_parts.append(str(seg))
    text = "".join(plain_parts).strip() if plain_parts else str(event.get_message()).strip()
    text = _CQ_ANY_RE.sub(" ", text)
    text = _AT_TARGET_RE.sub(" ", text)
    args = strip_command_name(text, "member")
    args = " ".join(args.split())
    return args, at_qq


def _pop_global_flag(tokens: list[str]) -> tuple[list[str], bool]:
    is_global = False
    kept: list[str] = []
    for tok in tokens:
        if tok == "--global":
            is_global = True
        else:
            kept.append(tok)
    return kept, is_global


def _build_actor(event, *, is_self: bool) -> ProfileActor:
    role = actor_role(event)
    tier = actor_role_to_sticky_level(role, is_self=is_self)
    source_kind = "self_claim" if tier == ProfileStickyLevel.SELF else "manual"
    return ProfileActor(
        user_id=str(getattr(event, "user_id", "")),
        tier=tier,
        writer="command",
        source_kind=source_kind,
    )


_USAGE = (
    "成员档案命令用法：\n"
    "全员只读：/member | /member me | /member info <@|名|别名|QQ> | /member list [页码]\n"
    "本人自助：/member bio <一句话简介（≤80字）>\n"
    "群管理（默认写本群覆写，全局管可加 --global）：\n"
    "  /member name <@|目标> <标准名>\n"
    "  /member alias add|del <@|目标> <别名>\n"
    "  /member bio <@|目标> <简介|--clear>\n"
    "  /member fact add <@|目标> <内容>\n"
    "  /member fact del <@|目标> <事实ID>\n"
    "  /member lock <@|目标> [等级] | /member unlock <@|目标> | /member reset <@|目标>"
)


def register_member_commands(on_command, Message, MessageSegment) -> None:
    member_cmd = on_command("member", priority=10, block=True)

    @member_cmd.handle()
    async def _(event):
        if _is_private_chat(event):
            await member_cmd.finish(MessageSegment.text("该命令仅支持群聊"))

        _ensure_llm_bindings()
        svc = get_llm_service()
        group_id = str(event.group_id)
        caller_uid = str(event.user_id)
        role = actor_role(event)

        args, at_qq = _extract_clean_args_and_at(event)
        raw_tokens = args.split()
        tokens, use_global = _pop_global_flag(raw_tokens)

        if use_global and role < ActorRole.GLOBAL_ADMIN:
            await member_cmd.finish(MessageSegment.text("仅全局管理员可使用 --global 修改全局档案"))
        target_scope = GLOBAL_SCOPE_KEY if use_global else group_id

        # ── /member | /member me ─────────────────────────────────────────────
        if not tokens or tokens[0].lower() == "me":
            member = profile_service.get_member_by_qq(group_id, caller_uid, include_hidden=False)
            if member is None:
                await member_cmd.finish(
                    MessageSegment.text("你尚未在本群建立成员档案，可联系群管理员建档。")
                )
            await member_cmd.finish(MessageSegment.text(_format_member_detail(member, group_id)))

        sub = tokens[0].lower()
        rest = tokens[1:]

        # ── /member list [页码] ──────────────────────────────────────────────
        if sub == "list":
            page = 1
            if rest:
                try:
                    page = int(rest[0])
                except ValueError:
                    await member_cmd.finish(MessageSegment.text("用法：/member list [页码]"))
            members = profile_service.list_members(target_scope, include_hidden=False)
            await member_cmd.finish(
                MessageSegment.text(_format_member_list(members, group_id, page))
            )

        # ── /member info <@|名|别名|QQ> ──────────────────────────────────────
        if sub == "info":
            query = " ".join(rest).strip()
            member, err = _resolve_target_member(
                group_id, at_qq=at_qq, query=query, target_scope=target_scope
            )
            if err:
                await member_cmd.finish(MessageSegment.text(err))
            assert member is not None
            await member_cmd.finish(MessageSegment.text(_format_member_detail(member, group_id)))

        # ── /member bio [...]（本人自助 或 管理员修改他人） ───────────────────
        if sub == "bio":
            cfg = svc.config.member_profiles
            flags = profile_service.resolve_effective_flags(group_id, cfg)

            # Determine whether caller is targeting someone else or self.
            target_member: EffectiveMember | None = None
            bio_text = ""

            if role >= ActorRole.GROUP_ADMIN:
                if at_qq:
                    target_member, err = _resolve_target_member(
                        group_id, at_qq=at_qq, target_scope=target_scope
                    )
                    if err:
                        await member_cmd.finish(MessageSegment.text(err))
                    bio_text = " ".join(rest).strip()
                elif len(rest) >= 2:
                    candidate_member, cand_err = _resolve_target_member(
                        group_id, query=rest[0], target_scope=target_scope
                    )
                    if candidate_member is not None and cand_err is None:
                        target_member = candidate_member
                        bio_text = " ".join(rest[1:]).strip()
                    else:
                        target_member = profile_service.get_member_by_qq(
                            target_scope, caller_uid, include_hidden=False
                        )
                        bio_text = " ".join(rest).strip()
                else:
                    target_member = profile_service.get_member_by_qq(
                        target_scope, caller_uid, include_hidden=False
                    )
                    bio_text = " ".join(rest).strip()
            else:
                if at_qq and at_qq != caller_uid:
                    await member_cmd.finish(
                        MessageSegment.text("普通成员仅可修改本人简介，无权修改他人档案")
                    )
                if not flags.enabled or not flags.self_bio_enabled:
                    await member_cmd.finish(MessageSegment.text("当前未开启成员自助简介功能"))
                if not rate_limiter.allow("member_self_edit", caller_uid, group_id=group_id):
                    await member_cmd.finish(MessageSegment.text("自助修改过于频繁，请稍后再试"))
                target_member = profile_service.get_member_by_qq(
                    group_id, caller_uid, include_hidden=False
                )
                bio_text = " ".join(rest).strip()

            if target_member is None:
                await member_cmd.finish(
                    MessageSegment.text("未找到目标成员档案（未建档成员不可自助建档，请联系群管理员）")
                )
            if not bio_text:
                await member_cmd.finish(MessageSegment.text("用法：/member bio <一句话简介>"))
            if bio_text == "--clear":
                bio_text = ""

            is_self = caller_uid in target_member.qq_ids
            actor = _build_actor(event, is_self=is_self)
            try:
                updated = profile_service.update_member_scalars(
                    target_scope,
                    target_member.member_id,
                    actor=actor,
                    bio=bio_text,
                    config=cfg,
                )
            except ProfileError as exc:
                await member_cmd.finish(MessageSegment.text(str(exc)))
            scope_note = "全局" if use_global else "本群"
            await member_cmd.finish(
                MessageSegment.text(
                    f"已更新「{_scrub(updated.canonical_name)}」的{scope_note}简介："
                    f"{_scrub(updated.bio) or '（已清空）'}"
                )
            )

        # ── 以下子命令统一要求 GROUP_ADMIN+ ──────────────────────────────────
        if role < ActorRole.GROUP_ADMIN:
            await member_cmd.finish(
                MessageSegment.text(
                    "仅群管理员及以上可执行此操作（普通成员仅支持查档与 /member bio）"
                )
            )

        # ── /member name <@|目标> <标准名> [--global] ─────────────────────────
        if sub == "name":
            if at_qq:
                new_name = " ".join(rest).strip()
                target_query = at_qq
            elif len(rest) >= 2:
                target_query = rest[0]
                new_name = " ".join(rest[1:]).strip()
            else:
                await member_cmd.finish(
                    MessageSegment.text("用法：/member name <@|目标> <新标准名> [--global]")
                )
            if not new_name:
                await member_cmd.finish(MessageSegment.text("标准名不能为空"))

            member, err = _resolve_target_member(
                group_id,
                at_qq=at_qq,
                query="" if at_qq else target_query,
                target_scope=target_scope,
            )
            if member is None:
                # Allow admins to register a new member directly by @QQ or QQ number.
                qq_candidate = at_qq or (target_query if QQ_PATTERN.fullmatch(target_query) else "")
                if qq_candidate:
                    actor = _build_actor(event, is_self=(qq_candidate == caller_uid))
                    try:
                        created = profile_service.create_member(
                            target_scope,
                            actor=actor,
                            canonical_name=new_name,
                            qq_ids=[qq_candidate],
                        )
                    except ProfileError as exc:
                        await member_cmd.finish(MessageSegment.text(str(exc)))
                    await member_cmd.finish(
                        MessageSegment.text(
                            f"已为 QQ {qq_candidate} 新建档案：{_scrub(created.canonical_name)}"
                            f"（ID: {created.member_id}）"
                        )
                    )
                await member_cmd.finish(MessageSegment.text(err or "未找到目标成员"))

            actor = _build_actor(event, is_self=(caller_uid in member.qq_ids))
            try:
                updated = profile_service.update_member_scalars(
                    target_scope,
                    member.member_id,
                    actor=actor,
                    canonical_name=new_name,
                )
            except ProfileError as exc:
                await member_cmd.finish(MessageSegment.text(str(exc)))
            await member_cmd.finish(
                MessageSegment.text(f"已更新标准名为：{_scrub(updated.canonical_name)}")
            )

        # ── /member alias add|del <@|目标> <别名> [--global] ──────────────────
        if sub == "alias":
            if not rest or rest[0].lower() not in {"add", "del", "rm", "remove"}:
                await member_cmd.finish(
                    MessageSegment.text("用法：/member alias add|del <@|目标> <别名> [--global]")
                )
            op = rest[0].lower()
            op_args = rest[1:]
            if at_qq:
                alias_value = " ".join(op_args).strip()
                target_query = ""
            elif len(op_args) >= 2:
                target_query = op_args[0]
                alias_value = " ".join(op_args[1:]).strip()
            else:
                await member_cmd.finish(
                    MessageSegment.text("用法：/member alias add|del <@|目标> <别名> [--global]")
                )
            member, err = _resolve_target_member(
                group_id, at_qq=at_qq, query=target_query, target_scope=target_scope
            )
            if err or member is None:
                await member_cmd.finish(MessageSegment.text(err or "未找到目标成员"))
            actor = _build_actor(event, is_self=(caller_uid in member.qq_ids))
            try:
                if op == "add":
                    rec = profile_service.add_alias(
                        target_scope, member.member_id, alias_value, actor=actor
                    )
                    await member_cmd.finish(
                        MessageSegment.text(
                            f"已为「{_scrub(member.canonical_name)}」添加别名：{_scrub(rec.alias)}"
                        )
                    )
                rec = profile_service.remove_alias(
                    target_scope, member.member_id, alias_value, actor=actor
                )
                await member_cmd.finish(
                    MessageSegment.text(
                        f"已为「{_scrub(member.canonical_name)}」移除别名：{_scrub(rec.alias)}"
                    )
                )
            except ProfileError as exc:
                await member_cmd.finish(MessageSegment.text(str(exc)))

        # ── /member fact add|del <@|目标> <内容|fact_id> [--global] ───────────
        if sub == "fact":
            if not rest or rest[0].lower() not in {"add", "del", "rm", "remove"}:
                await member_cmd.finish(
                    MessageSegment.text(
                        "用法：/member fact add <@|目标> <内容> | "
                        "/member fact del <@|目标> <事实ID> [--global]"
                    )
                )
            op = rest[0].lower()
            op_args = rest[1:]
            if at_qq:
                payload = " ".join(op_args).strip()
                target_query = ""
            elif len(op_args) >= 2:
                target_query = op_args[0]
                payload = " ".join(op_args[1:]).strip()
            else:
                await member_cmd.finish(
                    MessageSegment.text(
                        "用法：/member fact add <@|目标> <内容> | "
                        "/member fact del <@|目标> <事实ID> [--global]"
                    )
                )
            member, err = _resolve_target_member(
                group_id, at_qq=at_qq, query=target_query, target_scope=target_scope
            )
            if err or member is None:
                await member_cmd.finish(MessageSegment.text(err or "未找到目标成员"))
            actor = _build_actor(event, is_self=(caller_uid in member.qq_ids))
            try:
                if op == "add":
                    fact_rec = profile_service.upsert_fact(
                        target_scope,
                        member.member_id,
                        actor=actor,
                        content=payload,
                        config=svc.config.member_profiles,
                    )
                    await member_cmd.finish(
                        MessageSegment.text(
                            f"已为「{_scrub(member.canonical_name)}」添加事实 #{fact_rec.id}："
                            f"{_scrub(fact_rec.content)}"
                        )
                    )
                raw_fid = payload.lstrip("#").strip()
                try:
                    fact_id = int(raw_fid)
                except ValueError:
                    await member_cmd.finish(MessageSegment.text("事实 ID 须为正整数"))
                deleted = profile_service.delete_fact(
                    target_scope, member.member_id, fact_id, actor=actor
                )
                await member_cmd.finish(
                    MessageSegment.text(
                        f"已删除「{_scrub(member.canonical_name)}」的事实 #{deleted.id}"
                    )
                )
            except ProfileError as exc:
                await member_cmd.finish(MessageSegment.text(str(exc)))

        # ── /member lock <@|目标> [等级] [--global] ───────────────────────────
        if sub == "lock":
            level: int | None = None
            target_query = ""
            if at_qq:
                if rest:
                    try:
                        level = int(rest[0])
                    except ValueError:
                        await member_cmd.finish(
                            MessageSegment.text("锁定等级须为 3（群管）、4（群主）或 5（全局管）")
                        )
            elif rest:
                if len(rest) >= 2 and rest[-1].isdigit():
                    level = int(rest[-1])
                    target_query = " ".join(rest[:-1]).strip()
                else:
                    target_query = " ".join(rest).strip()
            else:
                await member_cmd.finish(
                    MessageSegment.text("用法：/member lock <@|目标> [3|4|5] [--global]")
                )
            member, err = _resolve_target_member(
                group_id, at_qq=at_qq, query=target_query, target_scope=target_scope
            )
            if err or member is None:
                await member_cmd.finish(MessageSegment.text(err or "未找到目标成员"))
            actor = _build_actor(event, is_self=(caller_uid in member.qq_ids))
            target_level = level if level is not None else int(actor.tier)
            try:
                updated = profile_service.set_lock_level(
                    target_scope,
                    member.member_id,
                    actor=actor,
                    locked_level=target_level,
                )
            except ProfileError as exc:
                await member_cmd.finish(MessageSegment.text(str(exc)))
            await member_cmd.finish(
                MessageSegment.text(
                    f"已锁定「{_scrub(updated.canonical_name)}」"
                    f"（锁定等级 Lv{updated.locked_level}）"
                )
            )

        # ── /member unlock <@|目标> [--global] ────────────────────────────────
        if sub == "unlock":
            target_query = "" if at_qq else " ".join(rest).strip()
            member, err = _resolve_target_member(
                group_id, at_qq=at_qq, query=target_query, target_scope=target_scope
            )
            if err or member is None:
                await member_cmd.finish(MessageSegment.text(err or "未找到目标成员"))
            actor = _build_actor(event, is_self=(caller_uid in member.qq_ids))
            try:
                updated = profile_service.set_lock_level(
                    target_scope,
                    member.member_id,
                    actor=actor,
                    locked_level=0,
                )
            except ProfileError as exc:
                await member_cmd.finish(MessageSegment.text(str(exc)))
            await member_cmd.finish(
                MessageSegment.text(f"已解锁「{_scrub(updated.canonical_name)}」")
            )

        # ── /member reset <@|目标> ────────────────────────────────────────────
        if sub == "reset":
            if use_global:
                await member_cmd.finish(
                    MessageSegment.text("仅群级作用域支持重置覆写，不支持 --global")
                )
            target_query = "" if at_qq else " ".join(rest).strip()
            member, err = _resolve_target_member(
                group_id, at_qq=at_qq, query=target_query, target_scope=group_id
            )
            if err or member is None:
                await member_cmd.finish(MessageSegment.text(err or "未找到目标成员"))
            actor = _build_actor(event, is_self=(caller_uid in member.qq_ids))
            try:
                restored = profile_service.reset_group_override(
                    group_id, member.member_id, actor=actor
                )
            except ProfileError as exc:
                await member_cmd.finish(MessageSegment.text(str(exc)))
            await member_cmd.finish(
                MessageSegment.text(
                    f"已重置「{_scrub(restored.canonical_name)}」在本群的全部覆写，恢复继承全局档案。"
                )
            )

        await member_cmd.finish(MessageSegment.text(_USAGE))
