from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime
from time import time

from quickquip.adapters.nonebot.command_parts._parsing import (
    _extract_at_target,
    _extract_profile_target_query,
    _raw_message_text,
)
from quickquip.adapters.nonebot.command_parts.common import (
    _is_private_chat,
    _parse_profile_mode,
    _select_profile_samples,
    _strip_command_name,
)
from quickquip.adapters.nonebot.long_messages import send_long_group_message
from quickquip.app.message_pipeline import (
    _ensure_llm_bindings,
    chat_archive,
    get_llm_service,
    get_sender_identity_sources,
    group_quote_store,
    profile_service,
    rate_limiter,
    stats_tracker,
)
from quickquip.chat.archive import format_archive_message_text
from quickquip.chat.group_quotes import resolve_quote_display_name
from quickquip.llm.persona_compiler import render_persona_for_task
from quickquip.llm.profile import generate_profile
from quickquip.llm.config_document import resolve_model_provider
from quickquip.llm.runtime_snapshot import leased_service
from quickquip.llm.provider import LLMProviderError
from quickquip.adapters.nonebot.record_content import prepare_body, reply_source
from quickquip.app.identities import identities, IdentitySnapshot
from quickquip.common.record_content import decode, legacy, render
from quickquip.common.record_search import RecordQuery
from quickquip.common.identity import IdentityIndex
from quickquip.common.sensitive_filter import SCRUB_PLACEHOLDER, get_filter as get_sensitive_filter
from quickquip.profiles.sanitize import neutralize_profile_text


logger = logging.getLogger(__name__)


def _build_public_member_profile_context(group_id, target_qq: str, svc) -> str:
    """Build sanitized, scrubbed, active-only public profile context for /profile."""
    if not svc.is_profiles_enabled(group_id, "group"):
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
    sf = get_sensitive_filter()

    def _clean(raw: str) -> str:
        text = neutralize_profile_text(raw)
        if text and sf.is_loaded:
            text = sf.scrub(text, SCRUB_PLACEHOLDER)
        return text

    lines: list[str] = []
    if eff.aliases:
        clean_aliases = [a for a in (_clean(alias) for alias in eff.aliases[:6]) if a]
        if clean_aliases:
            lines.append(f"- 常用称呼/别名：{'、'.join(clean_aliases)}")
    clean_bio = _clean(eff.bio)
    if clean_bio:
        lines.append(f"- 简介：{clean_bio}")
    active_facts = [f for f in eff.facts if f.status == "active"]
    if active_facts:
        clean_facts = [
            c for c in (_clean(f.content) for f in active_facts[:8]) if c
        ]
        if clean_facts:
            lines.append("- 已知个人特征：" + "；".join(clean_facts))
    return "\n".join(lines)


def _snapshot_from_sources(sources) -> IdentitySnapshot:
    if isinstance(sources, IdentitySnapshot):
        return sources
    names, index = sources
    return IdentitySnapshot(index or IdentityIndex(), dict(names or {}))


def _quote_display_name(group_id, quoted_user_id: str, snapshot_name: str, sources=None) -> str:
    snapshot = _snapshot_from_sources(sources or get_sender_identity_sources(str(group_id)))
    resolved, changed = resolve_quote_display_name(
        quoted_user_id, snapshot_name, identity_snapshot=snapshot
    )
    if snapshot.ambiguous(snapshot.candidates(resolved)):
        resolved = f"{resolved}（QQ {quoted_user_id}）"
    if changed:
        return f"{resolved} (原: {snapshot_name.strip()})"
    return resolved or "未知"


def _format_quote_rows(rows, group_id, header: str, sources=None) -> str:
    snapshot = _snapshot_from_sources(sources or get_sender_identity_sources(str(group_id)))
    lines = [header]
    for row in rows:
        content = render(decode(row["content"], row.get("content_parts_json")), snapshot)
        preview = content[:40] + ("…" if len(content) > 40 else "")
        name = _quote_display_name(
            group_id, row.get("quoted_user_id", ""), row["quoted_sender_name"], snapshot
        )
        lines.append(f"#{row['group_seq']} 「{preview}」—— {name}")
    return "\n".join(lines)


def _resolve_sender_candidates(group_id, query: str, sources=None) -> list[str]:
    snapshot = _snapshot_from_sources(sources or get_sender_identity_sources(str(group_id)))
    return sorted(snapshot.candidates(query))


def _find_hits(messages, keyword, snapshot):
    matcher = RecordQuery(keyword, snapshot)
    return [message for message in messages if matcher.matches(
        {"content": message.get("text", ""), "user_id": message.get("user_id")}, True,
    )]


def register_history_commands(on_command, Message, MessageSegment) -> None:
    profile_cmd = on_command("profile", priority=10, block=True)

    @profile_cmd.handle()
    @leased_service(lambda *args, **kwargs: get_llm_service())
    async def _(bot, event):
        if _is_private_chat(event):
            await profile_cmd.finish(MessageSegment.text("该命令仅支持群聊"))
        _ensure_llm_bindings()
        svc = get_llm_service()
        if not svc.config.is_available:
            await profile_cmd.finish(MessageSegment.text("LLM 功能未启用，无法生成人物志"))

        group_id = event.group_id
        snapshot = identities.snapshot(group_id)
        at_qq = _extract_at_target(_raw_message_text(event), event.get_message())
        target_user_id: str | None = at_qq
        target_qqs: set[str] = set()
        resolved_entry = None

        if target_user_id:
            snapshot_index = getattr(snapshot, "index", None)
            resolved_entry = (
                snapshot_index.by_qq.get(str(target_user_id))
                if snapshot_index is not None
                else None
            )
            target_qqs.add(str(target_user_id))
        else:
            query_text = _extract_profile_target_query(str(event.get_message()))
            if not query_text:
                await profile_cmd.finish(
                    MessageSegment.text(
                        "用法：/profile [short|middle|long|full] <@某人|名字|别名|QQ>"
                    )
                )
            resolution = snapshot.resolve_query(query_text)
            if resolution.is_ambiguous:
                labels: list[str] = []
                for entry in resolution.entries:
                    if entry.qq_ids:
                        labels.append(f"{entry.canonical_name}（QQ {'/'.join(entry.qq_ids)}）")
                    else:
                        labels.append(f"{entry.canonical_name}（未绑定 QQ）")
                for qq in sorted(resolution.unregistered_qqs):
                    labels.append(f"{snapshot.name(qq)}（QQ {qq}）")
                await profile_cmd.finish(
                    MessageSegment.text(
                        f"成员「{query_text}」存在歧义：{'、'.join(labels)}。"
                        "请改用 @某人 或 QQ 号。"
                    )
                )
            if resolution.entity_count == 0:
                await profile_cmd.finish(
                    MessageSegment.text(f"未找到成员「{query_text}」")
                )
            if not resolution.qqs:
                only_name = (
                    resolution.entries[0].canonical_name if resolution.entries else query_text
                )
                await profile_cmd.finish(
                    MessageSegment.text(
                        f"成员「{only_name}」尚未绑定 QQ 号，暂无发言记录可生成人物志。"
                    )
                )
            target_user_id = snapshot.primary_qq(set(resolution.qqs))
            if not target_user_id:
                await profile_cmd.finish(MessageSegment.text(f"未找到成员「{query_text}」"))
            resolved_entry = (
                resolution.entries[0]
                if resolution.entries
                else snapshot.index.by_qq.get(str(target_user_id))
            )
            target_qqs.update(str(q) for q in resolution.qqs)

        if resolved_entry is not None:
            snapshot_index = getattr(snapshot, "index", None)
            for qq in resolved_entry.qq_ids:
                if snapshot_index is None or snapshot_index.by_qq.get(qq) is resolved_entry:
                    target_qqs.add(str(qq))
        target_qqs.add(str(target_user_id))

        if not rate_limiter.allow("profile", event.user_id, group_id=group_id):
            await profile_cmd.finish(MessageSegment.text("人物志生成过于频繁，请稍后再试"))
        profile_mode = _parse_profile_mode(str(event.get_message()))
        group_stats = stats_tracker.get_stats(group_id)
        target_name = snapshot.name(target_user_id)
        msg_count = sum(group_stats.user_messages.get(str(qq), 0) for qq in target_qqs)
        member_profile_context = _build_public_member_profile_context(
            group_id, str(target_user_id), svc
        )

        settings = svc.get_chat_settings(group_id, chat_type="group")
        provider_id = settings.provider_id or svc.config.runtime.default_provider or ""
        provider = svc.config.providers.get(provider_id)
        if not provider:
            await profile_cmd.finish(MessageSegment.text("LLM provider 未配置"))
        effective_model = settings.model or provider.default_model
        try:
            provider = resolve_model_provider(svc.config, provider_id, effective_model)
        except ValueError:
            await profile_cmd.finish(MessageSegment.text("当前模型不可用，无法生成人物志"))

        persona_id = settings.persona_id or svc.config.runtime.default_persona or ""
        persona = svc.config.personas.get(persona_id) if persona_id else None
        system_parts = []
        if persona:
            rendered_persona = render_persona_for_task(persona, chat_type="group")
            if rendered_persona:
                system_parts.append(rendered_persona)
        if provider.style_overrides:
            system_parts.append(provider.style_overrides)
        system_prompt = "\n\n".join(system_parts)

        now = time()
        include_recalled = (
            svc.is_recalled_visible(group_id) if hasattr(svc, "is_recalled_visible") else True
        )
        try:
            memories_raw, all_msgs = await asyncio.gather(
                asyncio.to_thread(
                    svc.store.memories_about_member,
                    str(group_id),
                    str(target_user_id),
                    limit=profile_mode.memory_limit,
                ),
                asyncio.to_thread(
                    chat_archive.read_all, group_id, include_recalled=include_recalled
                )
                if profile_mode.full_records
                else asyncio.to_thread(
                    chat_archive.read_window,
                    group_id,
                    now - (profile_mode.read_days or 7) * 86400,
                    now,
                    include_recalled=include_recalled,
                ),
            )
        except Exception:
            logger.exception(
                "profile data collection failed for group=%s user=%s",
                group_id,
                target_user_id,
            )
            await profile_cmd.finish(MessageSegment.text("收集用户数据时出错，请稍后重试"))

        memories = [
            (f"历史关联成员 QQ {m['user_id']}：" if m.get("user_id") else "")
            + m.get("content_display", m["content"])
            for m in memories_raw if m.get("content")
        ]
        samples = _select_profile_samples(
            all_msgs,
            target_qqs,
            limit=profile_mode.sample_limit,
            max_chars=profile_mode.sample_max_chars,
        )

        await profile_cmd.send(f"正在生成 {target_name} 的{profile_mode.label}人物志，请稍候…")
        try:
            text, _ = await generate_profile(
                target_name=target_name,
                message_count=msg_count,
                memories=memories,
                recent_samples=samples,
                llm_config=svc.config,
                system_prompt=system_prompt,
                provider_id=provider.id,
                model=effective_model,
                profile_mode=profile_mode,
                member_profile_context=member_profile_context,
            )
        except LLMProviderError as exc:
            await profile_cmd.finish(MessageSegment.text(f"人物志生成失败：{exc}"))
        await send_long_group_message(
            bot,
            int(group_id),
            f"👤 {target_name}\n\n{text}",
            node_name="人物志",
            log_name="profile",
        )
        return

    find_cmd = on_command("find", priority=10, block=True)

    @find_cmd.handle()
    async def _(event):
        if _is_private_chat(event):
            await find_cmd.finish(MessageSegment.text("该命令仅支持群聊"))
        keyword = _strip_command_name(str(event.get_message()).strip(), "find").strip()
        if not keyword:
            await find_cmd.finish(MessageSegment.text("用法：/find <关键词>"))
        group_id = event.group_id
        if not rate_limiter.allow("find", event.user_id, group_id=group_id):
            await find_cmd.finish(MessageSegment.text("搜索过于频繁，请稍后再试"))
        _ensure_llm_bindings()
        svc = get_llm_service()
        include_recalled = (
            svc.is_recalled_visible(group_id) if hasattr(svc, "is_recalled_visible") else True
        )
        now = time()
        messages = await asyncio.to_thread(
            chat_archive.read_window,
            group_id,
            now - 30 * 86400,
            now,
            include_recalled=include_recalled,
        )
        snapshot = identities.snapshot(group_id)
        hits = await asyncio.to_thread(_find_hits, messages, keyword, snapshot)
        if not hits:
            await find_cmd.finish(
                MessageSegment.text(f"没有找到包含「{keyword}」的消息（最近 30 天）")
            )
        shown = hits[-5:]
        header = (
            f"找到 {len(hits)} 条，显示最新 5 条："
            if len(hits) > 5
            else f"找到 {len(hits)} 条："
        )
        lines = [header]
        for m in shown:
            ts = datetime.fromtimestamp(m["ts"]).strftime("%m-%d %H:%M")
            rendered = render(legacy(m.get("text", "")), snapshot)
            text = format_archive_message_text({**m, "text": rendered})
            if len(text) > 50:
                text = text[:50] + "…"
            lines.append(f"[{ts}] {snapshot.name(m.get('user_id'), m.get('sender', ''))}: {text}")
        await find_cmd.finish(MessageSegment.text("\n".join(lines)))

    quote_cmd = on_command("quote", priority=10, block=True)

    @quote_cmd.handle()
    async def _(event, bot=None):
        if _is_private_chat(event):
            await quote_cmd.finish(MessageSegment.text("该命令仅支持群聊"))
        group_id = event.group_id
        sources = get_sender_identity_sources(str(group_id))
        snapshot = _snapshot_from_sources(sources)
        args = _strip_command_name(str(event.get_message()).strip(), "quote").strip()
        reply = getattr(event, "reply", None)

        # /quote random  or  /quote (no args, no reply) → random
        if args.lower() == "random" or (not args and not reply):
            q = group_quote_store.random(group_id, identity_snapshot=snapshot)
            if q is None:
                await quote_cmd.finish(
                    MessageSegment.text("语录库还是空的，引用一条消息发 /quote 来收藏吧")
                )
            ts = datetime.fromtimestamp(q["saved_at"]).strftime("%m-%d")
            seq_str = f"#{q.get('group_seq', '?')} " if q.get('group_seq') else ""
            display = _quote_display_name(
                group_id, q.get("quoted_user_id", ""), q["quoted_sender_name"], sources
            )
            await quote_cmd.finish(
                MessageSegment.text(
                    f"{seq_str}「{q.get('content_display', q['content'])}」"
                    f"\n—— {display} ({ts})"
                )
            )

        # /quote N  or  /quote #N → get by group_seq
        seq_match = re.match(r"^#?(\d+)$", args)
        if seq_match:
            seq = int(seq_match.group(1))
            q = group_quote_store.get_by_seq(group_id, seq, identity_snapshot=snapshot)
            if q is None:
                await quote_cmd.finish(MessageSegment.text(f"本群没有编号为 #{seq} 的语录"))
            ts = datetime.fromtimestamp(q["saved_at"]).strftime("%m-%d")
            display = _quote_display_name(
                group_id, q.get("quoted_user_id", ""), q["quoted_sender_name"], sources
            )
            await quote_cmd.finish(
                MessageSegment.text(
                    f"#{seq} 「{q.get('content_display', q['content'])}」"
                    f"\n—— {display} ({ts})"
                )
            )

        # /quote search <keyword>  or  /quote s <keyword>
        search_match = re.match(r"^(?:search|s)\s+(.+)$", args, re.IGNORECASE)
        if search_match:
            keyword = search_match.group(1).strip()
            rows, total = await asyncio.to_thread(
                group_quote_store.search,
                group_id,
                keyword,
                limit=10,
                identity_snapshot=snapshot,
            )
            if not rows:
                await quote_cmd.finish(MessageSegment.text(f"未找到包含「{keyword}」的语录"))
            await quote_cmd.finish(
                MessageSegment.text(
                    _format_quote_rows(
                        rows, group_id, f"🔍 「{keyword}」（共 {total} 条）：", sources
                    )
                )
            )

        # /quote by <名字|QQ>  or  /quote b <名字|QQ> → by sender
        by_match = re.match(r"^(?:by|b)\s+(.+)$", args, re.IGNORECASE)
        if by_match:
            query = by_match.group(1).strip()
            is_qq = query.isdigit()
            user_ids = [query] if is_qq else _resolve_sender_candidates(group_id, query, sources)
            rows, total = group_quote_store.search_by_sender(
                group_id,
                user_ids=user_ids,
                name_pattern="" if is_qq else query,
                limit=10,
                identity_snapshot=snapshot,
            )
            if not rows:
                await quote_cmd.finish(MessageSegment.text(f"未找到「{query}」发言的语录"))
            await quote_cmd.finish(
                MessageSegment.text(
                    _format_quote_rows(
                        rows, group_id, f"👤 「{query}」的语录（共 {total} 条）：", sources
                    )
                )
            )

        if not reply:
            await quote_cmd.finish(
                MessageSegment.text("用法：\n"
                "/quote — 随机一条\n"
                "/quote N — 查看编号为 N 的语录\n"
                "/quote search <关键词> — 搜索语录\n"
                "/quote by <名字|QQ> — 查看某人发言的语录\n"
                "引用消息 + /quote — 收藏语录")
            )
        quoted_user = str(getattr(reply, "user_id", "") or "")
        body, prepared_snapshot = await prepare_body(
            reply_source(reply), group_id, bot, extra_ids=[quoted_user]
        )
        if not any(
            p["type"] == "text" and p["text"].strip() or p["type"] in {"member", "all"}
            for p in body["parts"]
        ):
            await quote_cmd.finish(MessageSegment.text("引用的消息没有文字内容，无法收藏"))
        content = render(body)
        sender = getattr(reply, "sender", None)
        sender_name = (
            (sender.get("card") or sender.get("nickname"))
            if isinstance(sender, dict)
            else (getattr(sender, "card", "") or getattr(sender, "nickname", ""))
        )
        sender_name = (
            sender_name
            or getattr(reply, "nickname", "")
            or prepared_snapshot.names.get(quoted_user, "")
        )
        if len(content) > 500:
            await quote_cmd.finish(MessageSegment.text("内容过长（限 500 字），无法收藏"))
        try:
            group_quote_store.add(
                group_id=group_id,
                quoted_user_id=quoted_user,
                quoted_sender_name=sender_name or "未知",
                content=content,
                saved_by_user_id=event.user_id,
                content_parts=body,
            )
        except ValueError as exc:
            await quote_cmd.finish(MessageSegment.text(str(exc)))
        total = group_quote_store.count(group_id)
        await quote_cmd.finish(MessageSegment.text(f"已收藏（本群共 {total} 条语录）"))
