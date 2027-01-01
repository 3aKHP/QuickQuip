from __future__ import annotations

from quickquip.common.admins import message_actor_role

from quickquip.app.identities import identities as stored_identities

import logging
from time import time

from quickquip.adapters.nonebot.member_cards import fetch_mention_names
from quickquip.llm.inputs import extract_llm_input
from quickquip.llm.message_segments import segment_type_and_data
from quickquip.llm.rendering import render_message_for_llm
from quickquip.adapters.nonebot._forward import (
    extract_forward_content,
    extract_forward_content_with_media,
)
from quickquip.adapters.nonebot.outbound_guard import _extract_text_parts
from quickquip.common import sensitive_filter as _sensitive_filter
from quickquip.adapters.nonebot._llm_reply import (
    build_llm_reply_message,
    check_llm_chat_rate_limit,
    commit_mentions,
    make_matcher_sink,
    make_mention_resolver,
    mention_cooldown_seconds,
    notify_llm_chat_rate_limited,
    record_final_receipt,
    reply_interval_ms,
    send_final_reply,
    send_outbound_stickers,
)
from quickquip.adapters.nonebot.voice import append_voice_transcripts, transcribe_message_records
from quickquip.common.bot_action_trace import bot_action_trace
from quickquip.chat.reply_probability import roll_reply
from quickquip.chat.repeat_detector import RepeatAction
from quickquip.app.message_pipeline import (
    _ensure_llm_bindings,
    awakening_state,
    get_llm_service,
    get_sender_name,
    message_deduper,
    offline_message_store,
    profile_store,
    rate_limiter,
    recent_messages,
    record_chat_message,
    resolve_reply,
    rule_switch,
    stats_tracker,
    sticker_curator,
)
from quickquip.app.message_pipeline import is_self_message as _is_self_message
from quickquip.stickers.curator import ObservedMediaItem

logger = logging.getLogger(__name__)
_DEFAULT_EXTRACT_FORWARD_CONTENT = extract_forward_content

# In-process deduplication cache for passive role & bot_self_id observation (zero SQLite
# writes on ordinary group messages; writes only on bot_self_id discovery or role transitions).
_cached_bot_self_id: str = ""
_cached_group_roles: dict[tuple[str, str], str] = {}


def _observe_group_role_cache(event) -> None:
    """Passively mirror bot_self_id and sender owner/admin transitions into group_role_cache."""
    global _cached_bot_self_id
    gid = str(getattr(event, "group_id", "") or "").strip()
    if not gid or not gid.isdigit():
        return
    bot_id = str(getattr(event, "self_id", "") or "").strip()
    if bot_id and bot_id != _cached_bot_self_id:
        try:
            profile_store.set_bot_self_id(bot_id)
            _cached_bot_self_id = bot_id
        except Exception:
            logger.debug("group_messages: failed to persist bot_self_id", exc_info=True)

    uid = str(getattr(event, "user_id", "") or "").strip()
    if not uid or uid == bot_id:
        return
    sender = getattr(event, "sender", None)
    raw_role = str(getattr(sender, "role", "") or "").strip().lower()
    if not raw_role:
        return
    key = (gid, uid)
    prev_role = _cached_group_roles.get(key)
    if raw_role in ("owner", "admin"):
        if prev_role != raw_role:
            try:
                profile_store.upsert_group_member_role(gid, uid, raw_role, source="event")
                _cached_group_roles[key] = raw_role
            except Exception:
                logger.debug(
                    "group_messages: failed to cache role group=%s user=%s", gid, uid,
                    exc_info=True,
                )
    elif raw_role == "member":
        if prev_role in ("owner", "admin"):
            try:
                profile_store.upsert_group_member_role(gid, uid, "member", source="event")
                _cached_group_roles.pop(key, None)
            except Exception:
                logger.debug(
                    "group_messages: failed to clear demoted role group=%s user=%s", gid, uid,
                    exc_info=True,
                )


def _remember_recent_message(
    group_id,
    user_id,
    sender_name: str,
    canonical_name: str,
    rendered_text: str,
    message_id: str = "",
    image_urls: list[str] | None = None,
    media_candidates: list | None = None,
    sender_role: str = "unknown",
    mentioned_qq_ids: tuple[str, ...] = (),
) -> None:
    recent_messages.add_message(
        group_id, user_id, sender_name, canonical_name, rendered_text,
        message_id=message_id, image_urls=image_urls, media_candidates=media_candidates,
        sender_role=sender_role, mentioned_qq_ids=mentioned_qq_ids,
    )


def collect_at_qq_ids(message) -> list[str]:
    """提取消息段内全部 at 目标 QQ（按出现顺序去重）。

    名片预取前置于身份判定：bot 自身在调用侧过滤（bot 被艾特是唤醒
    常态，为自身查名片纯属浪费），已登记成员在 fetch 侧过滤。
    """
    qq_ids: list[str] = []
    for segment in list(message):
        segment_type, data = segment_type_and_data(segment)
        if segment_type != "at":
            continue
        qq = str(data.get("qq", "")).strip()
        if qq and qq not in qq_ids:
            qq_ids.append(qq)
    return qq_ids


def _result_reason(result: dict) -> str:
    if result.get("trigger_reason"):
        return str(result["trigger_reason"])
    rule_name = str(result.get("rule_name", "unknown"))
    kind = str(result.get("trigger_kind", "rule"))
    return f"{kind} 触发：{rule_name}"


def _quote_reply_target(group_id, message_id: str) -> str | None:
    """群级开关开启时返回应引用的触发消息 ID。"""
    if message_id and rule_switch.is_enabled(group_id, "llm_quote_reply"):
        return message_id
    return None


def build_outbound_mention_resolver(group_id, self_id, svc):
    """群级开关开启时构建「@名字」解析器；关闭时仅保留 @QQ数字 通道。

    供本模块两条 LLM 路径与 awakening/scheduler 等群聊 LLM 发送方共用。
    """
    if not rule_switch.is_enabled(group_id, "llm_at_mention"):
        return None
    try:
        snapshot = stored_identities.snapshot(group_id)
    except Exception:
        logger.warning("group_messages: 身份快照加载失败，@名字 通道本轮关闭", exc_info=True)
        return None
    return make_mention_resolver(
        snapshot,
        bot_qq=str(self_id),
        scope_key=str(group_id),
        cooldown_seconds=mention_cooldown_seconds(svc),
    )


_REPEAT_ALLOWED_SEGMENTS = frozenset({"text", "face", "at", "image"})


def _is_repeat_safe_message(message) -> bool:
    """仅允许复读安全基础消息段，拦截富媒体/转发/卡片等不透明载荷。"""
    for segment in message:
        seg_type = getattr(segment, "type", "")
        if seg_type not in _REPEAT_ALLOWED_SEGMENTS:
            return False
    return True


def _trim_last_content_unit(message, MessageSegment):
    trimmed = message.copy()
    while trimmed:
        last_segment = trimmed[-1]
        if getattr(last_segment, "type", "") != "text":
            trimmed.pop()
            break
        text = str(getattr(last_segment, "data", {}).get("text", ""))
        if not text:
            trimmed.pop()
            continue
        remaining = text[:-1]
        if remaining:
            trimmed[-1] = MessageSegment.text(remaining)
        else:
            trimmed.pop()
        break
    return trimmed or None


def _build_rule_reply_message(result: dict, incoming_message, Message, MessageSegment):
    repeat_action = result.get("repeat_action")
    if repeat_action in (RepeatAction.COPY_ORIGINAL, RepeatAction.TRIM_LAST):
        if not _is_repeat_safe_message(incoming_message):
            return None
        if repeat_action == RepeatAction.COPY_ORIGINAL:
            return incoming_message.copy()
        return _trim_last_content_unit(incoming_message, MessageSegment)
    if "at_user_id" in result:
        return Message([
            MessageSegment.at(result["at_user_id"]),
            MessageSegment.text(f" {result['reply']}"),
        ])
    return result["reply"]


def _archive_self_message(event) -> None:
    """bot 自产群消息仅入归档，不进触发/统计/唤醒链路。

    bot 也是群聊参与者（周期报告需标记呈现其发言）。1.15.2 之前的
    采集链路在自消息处直接 return，归档从未记录过 bot 消息。
    """
    try:
        rendered = render_message_for_llm(
            event.get_message(),
            bot_self_id=event.self_id,
            bot_self_ids={event.self_id},
            include_image_placeholder=True,
        )
        record_chat_message(
            event.group_id,
            event.user_id,
            get_sender_name(event),
            rendered.text,
            message_id=str(getattr(event, "message_id", "") or "") or None,
            image_urls=rendered.image_urls,
        )
    except Exception:
        logger.warning(
            "group_messages: 自消息归档失败 group=%s",
            getattr(event, "group_id", "?"),
            exc_info=True,
        )


def register_message_matcher(on_message, Message, MessageSegment):
    matcher = on_message(priority=60, block=False)

    @matcher.handle()
    async def _(bot, event):
        if (
            getattr(event, "group_id", None) is None
            or getattr(event, "message_type", "") == "private"
        ):
            return
        if _is_self_message(event):
            _archive_self_message(event)
            return

        _ensure_llm_bindings()
        _observe_group_role_cache(event)
        svc = get_llm_service()

        message = event.get_message()
        repeat_fingerprint = str(message).strip()
        sender_name = get_sender_name(event)
        user_id = event.user_id
        group_id = event.group_id
        message_id = str(getattr(event, "message_id", "") or "")
        # 认人主键统一走群合并身份索引：@ 提及、发言人解析、转发与引用
        # 与组装侧（service._resolve_identities）同源，群级覆盖在此路径生效
        identities = svc.group_identities(group_id)
        bot_self_key = str(event.self_id)
        mentioned_qq_ids = tuple(collect_at_qq_ids(message))
        mention_names = await fetch_mention_names(
            bot,
            group_id,
            [qq for qq in mentioned_qq_ids if qq != bot_self_key],
            is_registered=lambda qq: identities.resolve_user(qq).is_registered,
        )
        rendered_message = render_message_for_llm(
            message,
            bot_self_id=event.self_id,
            bot_self_ids={event.self_id},
            identity_index=identities,
            include_image_placeholder=True,
            mention_names=mention_names,
        )
        rule_text = render_message_for_llm(
            message,
            bot_self_id=event.self_id,
            bot_self_ids={event.self_id},
            identity_index=identities,
            include_image_placeholder=False,
            mention_names=mention_names,
        ).text
        identity = identities.resolve_user(user_id, sender_name)
        canonical_name = identity.canonical_name

        if message_deduper.is_duplicate(group_id, message_id or None):
            return

        voice_transcripts = (
            await transcribe_message_records(
                bot,
                message,
                allow_asr=lambda: rate_limiter.allow("asr_voice", user_id, group_id=group_id),
            )
            if rule_switch.is_enabled(group_id, "llm_chat")
            else []
        )
        voice_text = append_voice_transcripts("", voice_transcripts)
        rendered_text = append_voice_transcripts(rendered_message.text, voice_transcripts)
        passive_trigger_text = rendered_text

        stats_tracker.record_message(group_id, user_id, sender_name)
        record_chat_message(
            group_id, user_id, sender_name, rendered_text,
            message_id=message_id or None,
            image_urls=rendered_message.image_urls,
        )
        awakening_state.record_message(group_id)

        pending = offline_message_store.pop_pending(group_id, user_id)
        if pending:
            lines = [f"有 {len(pending)} 条留言捎给你："]
            snapshot = stored_identities.snapshot(group_id)
            for m in pending:
                lines.append(m.format_display(snapshot))
            reply_message = Message([
                MessageSegment.at(user_id),
                MessageSegment.text(" " + "\n".join(lines)),
            ])
            with bot_action_trace(
                trigger_kind="offline_delivery",
                reason_code="offline_message.delivery",
                reason_detail=f"离线留言投递：{len(pending)} 条",
                rule_name="offline_message_delivery",
                chat_type="group",
                group_id=group_id,
                user_id=user_id,
                incoming_message_id=message_id,
                incoming_preview=rendered_text,
                reply_preview=reply_message,
                source="group_message.pending_offline_messages",
            ):
                await bot.send(event, reply_message)

        trigger_context_ts = time()
        trigger_context = recent_messages.list_recent(
            group_id, limit=20, now_ts=trigger_context_ts, include_created_at=True,
        )

        # 旁路表情包自动采集漏斗（非阻塞纯内存热路径，去重与 trigger_context 就绪后挂载）
        if rendered_message.media_candidates:
            sticker_curator.observe_message(
                scope_key=str(group_id),
                user_id=str(user_id),
                message_id=message_id,
                candidates=[
                    ObservedMediaItem(
                        url=cand.url,
                        media_key=cand.media_key,
                        is_emoji_segment=cand.is_emoji_segment,
                        summary=cand.summary,
                    )
                    for cand in rendered_message.media_candidates
                ],
                context_lines=[
                    str(item.get("text", ""))
                    for item in trigger_context[-3:]
                    if item.get("text")
                ],
            )

        def remember_current_message() -> None:
            _remember_recent_message(
                group_id, user_id, sender_name, canonical_name, rendered_text, message_id,
                image_urls=rendered_message.image_urls,
                media_candidates=[cand.to_dict() for cand in rendered_message.media_candidates],
                sender_role=message_actor_role(event).name,
                mentioned_qq_ids=mentioned_qq_ids,
            )

        llm_settings = svc.get_group_settings(group_id)
        llm_input = extract_llm_input(
            message,
            event.self_id,
            llm_settings,
            identity_index=identities,
            bot_self_ids={event.self_id},
            reply=getattr(event, "reply", None),
            is_to_me=bool(getattr(event, "to_me", False)),
            forward_text="",
            forward_image_urls=[],
            voice_text=voice_text,
            mention_names=mention_names,
        )
        if llm_input is not None and rule_switch.is_enabled(group_id, "llm_chat"):
            remember_current_message()
            if not roll_reply("llm_chat", group_id=group_id):
                logger.info(
                    "llm_chat skipped by probability roll: "
                    "group=%s user_id=%s incoming_message_id=%s",
                    group_id, user_id, message_id,
                )
                return
            reply_to = _quote_reply_target(group_id, message_id)
            rate_decision = check_llm_chat_rate_limit(
                rate_limiter, user_id, group_id=group_id
            )
            if not rate_decision.allowed:
                await notify_llm_chat_rate_limited(
                    rate_decision,
                    chat_type="group",
                    scope_key=str(group_id),
                    group_id=group_id,
                    user_id=user_id,
                    incoming_message_id=message_id,
                    incoming_preview=rendered_text,
                    trigger_source=llm_input.trigger_source or "explicit",
                    source="group_message.explicit_llm",
                    send=matcher.send,
                    Message=Message,
                    MessageSegment=MessageSegment,
                    reply_to_message_id=reply_to,
                    interval_ms=reply_interval_ms(svc),
                )
                return
            if extract_forward_content is not _DEFAULT_EXTRACT_FORWARD_CONTENT:
                forward_text, forward_image_urls = await extract_forward_content(
                    bot=bot,
                    message=message,
                    bot_self_id=event.self_id,
                    bot_self_ids={event.self_id},
                    identity_index=identities,
                    mention_names=mention_names,
                    reply=getattr(event, "reply", None),
                )
                forward_media_candidates = []
            else:
                (
                    forward_text,
                    forward_image_urls,
                    forward_media_candidates,
                ) = await extract_forward_content_with_media(
                    bot=bot,
                    message=message,
                    bot_self_id=event.self_id,
                    bot_self_ids={event.self_id},
                    identity_index=identities,
                    mention_names=mention_names,
                    reply=getattr(event, "reply", None),
                )
            llm_input.forward_text = forward_text
            llm_input.forward_image_urls = list(forward_image_urls)
            llm_input.forward_media_candidates = list(forward_media_candidates)
            from quickquip.llm.agent_records import TriggerKind

            mention_resolver = build_outbound_mention_resolver(group_id, event.self_id, svc)
            delivery_sink = make_matcher_sink(
                matcher, Message, MessageSegment,
                scope_key=str(group_id),
                interval_ms=reply_interval_ms(svc),
                reply_to_message_id=reply_to,
                resolve_mention=mention_resolver,
                cooldown_seconds=mention_cooldown_seconds(svc),
            )
            result = await svc.generate_reply(
                sender_role=message_actor_role(event).name,
                group_id=group_id,
                user_id=user_id,
                sender_name=sender_name,
                prompt=llm_input.prompt,
                delivery_sink=delivery_sink,
                trigger_kind=TriggerKind.GROUP_DIRECT,
                image_urls=llm_input.image_urls,
                quoted_text=llm_input.quoted_text,
                quoted_image_urls=llm_input.quoted_image_urls,
                quoted_sender_name=llm_input.quoted_sender_name,
                quoted_user_id=llm_input.quoted_user_id,
                quoted_is_bot_self=llm_input.quoted_is_bot_self,
                forward_text=llm_input.forward_text,
                forward_image_urls=llm_input.forward_image_urls,
                voice_text=llm_input.voice_text,
                message_id=message_id or None,
                mentioned_qq_ids=list(llm_input.mentioned_qq_ids),
                media_candidates=list(llm_input.media_candidates),
                quoted_media_candidates=list(llm_input.quoted_media_candidates),
                quoted_message_id=llm_input.quoted_message_id,
                forward_media_candidates=list(llm_input.forward_media_candidates),
            )
            stats_tracker.record_trigger(group_id, result.get("rule_name", "unknown"))
            awakening_state.bot_messages.add(group_id, result["reply"])
            if bool(result.get("llm_used")):
                awakening_state.mark_awakened(group_id, user_id, source="explicit_llm")
            trigger_source = llm_input.trigger_source or "explicit"
            sticker_preview = (
                f"[发送表情：{result['stickers'][0].display_label}]"
                if result.get("stickers")
                else ""
            )
            has_text_reply = bool(
                str(result.get("reply") or "").strip()
                or (result.get("images") or [])
                or delivery_sink.sent_texts
                or result.get("delivered_text")
            )
            with bot_action_trace(
                trigger_kind="explicit_llm",
                reason_code=f"llm_chat.{trigger_source}",
                reason_detail=f"显式 LLM 触发：{trigger_source}",
                rule_name=result.get("rule_name", "llm_chat"),
                chat_type="group",
                group_id=group_id,
                user_id=user_id,
                incoming_message_id=message_id,
                incoming_preview=rendered_text,
                reply_preview=result["reply"]
                or (delivery_sink.sent_texts[-1][:120] if delivery_sink.sent_texts else "")
                or sticker_preview,
                llm_used=bool(result.get("llm_used")),
                provider_id=str(result.get("provider_id", "")),
                model=str(result.get("model", "")),
                source="group_message.explicit_llm",
            ):
                # 逐 Turn 模式正文已由 sink 交付（reply 为空），此处只处理
                # 最终单发/错误提示路径，避免二次发送（§10）。
                if str(result.get("reply") or "").strip() or (result.get("images") or []):
                    outbound = build_llm_reply_message(
                        result, Message, MessageSegment,
                        resolve_mention=mention_resolver,
                    )
                    resp = await send_final_reply(
                        svc, result, scope_key=str(group_id), send=matcher.send, message=outbound,
                        reply_to_message_id=reply_to,
                        Message=Message,
                        MessageSegment=MessageSegment,
                    )
                    sent_msg_id = (
                        str(resp.get("message_id", "") or "").strip()
                        if isinstance(resp, dict) else ""
                    )
                    # 冷却记账以送达确认（可信 message_id）为准：发送失败不消耗名额
                    if sent_msg_id and mention_resolver is not None:
                        commit_mentions(
                            str(group_id),
                            outbound,
                            cooldown_seconds=mention_cooldown_seconds(svc),
                        )
                    record_final_receipt(svc, result, sent_msg_id)
                if result.get("stickers"):
                    sticker_msg_ids = await send_outbound_stickers(
                        svc,
                        result,
                        scope_key=str(group_id),
                        send=matcher.send,
                        Message=Message,
                        MessageSegment=MessageSegment,
                        reply_to_message_id=reply_to,
                        has_text_reply=has_text_reply,
                    )
                    if not has_text_reply and sticker_msg_ids:
                        record_final_receipt(svc, result, sticker_msg_ids[0])
                        awakening_state.bot_messages.add(group_id, sticker_preview)
            return

        from quickquip.chat.awakening import (
            allows_recent_images,
            build_awakening_prompt,
            build_passive_trigger_raw_user_text,
            check_awakening_triggers,
            select_passive_trigger_image_urls,
        )

        awakening_result = await check_awakening_triggers(
            group_id,
            user_id,
            passive_trigger_text,
            llm_settings,
            svc,
            recent_messages=trigger_context,
            bot_self_id=event.self_id,
            mentioned_qq_ids=mentioned_qq_ids,
            now_ts=trigger_context_ts,
            rule_enabled=lambda rule_name: rule_switch.is_enabled(group_id, rule_name),
            rate_available=lambda rule_name: rate_limiter.can_allow(
                rule_name, user_id, group_id=group_id
            ),
        )
        if awakening_result and rule_switch.is_enabled(group_id, awakening_result.rule_name):
            remember_current_message()
            if (
                not roll_reply(awakening_result.rule_name, group_id=group_id)
                or not rate_limiter.allow(
                    awakening_result.rule_name, user_id, group_id=group_id
                )
            ):
                return
            # trigger_context was captured before the current message was stored,
            # so the passive prompt's user text stays the only copy of it.
            passive_image_urls = select_passive_trigger_image_urls(
                awakening_result,
                rendered_message.image_urls,
            )
            from quickquip.llm.agent_records import TriggerKind

            reply_to = _quote_reply_target(group_id, message_id)
            mention_resolver = build_outbound_mention_resolver(group_id, event.self_id, svc)
            passive_sink = make_matcher_sink(
                matcher, Message, MessageSegment,
                scope_key=str(group_id),
                interval_ms=reply_interval_ms(svc),
                reply_to_message_id=reply_to,
                resolve_mention=mention_resolver,
                cooldown_seconds=mention_cooldown_seconds(svc),
            )
            result = await svc.generate_reply(
                sender_role=message_actor_role(event).name,
                group_id=group_id,
                user_id=user_id,
                sender_name=sender_name,
                delivery_sink=passive_sink,
                trigger_kind=TriggerKind.GROUP_PASSIVE,
                prompt=build_awakening_prompt(awakening_result, passive_image_urls),
                image_urls=passive_image_urls,
                include_recent_images=allows_recent_images(awakening_result.rule_name),
                raw_user_text=build_passive_trigger_raw_user_text(
                    awakening_result, passive_image_urls
                ),
                message_id=message_id or None,
                mentioned_qq_ids=list(rendered_message.mentioned_qq_ids),
                media_candidates=list(rendered_message.media_candidates),
            )
            if not result.get("cancelled_reason"):
                # 静默取消的轮不计触发现值统计
                stats_tracker.record_trigger(group_id, awakening_result.rule_name)
            awakening_state.bot_messages.add(group_id, result["reply"])
            sticker_preview = (
                f"[发送表情：{result['stickers'][0].display_label}]"
                if result.get("stickers")
                else ""
            )
            has_text_reply = bool(
                str(result.get("reply") or "").strip()
                or (result.get("images") or [])
                or passive_sink.sent_texts
                or result.get("delivered_text")
            )
            with bot_action_trace(
                trigger_kind="awakening",
                reason_code=awakening_result.rule_name,
                reason_detail=awakening_result.trigger_reason,
                rule_name=awakening_result.rule_name,
                chat_type="group",
                group_id=group_id,
                user_id=user_id,
                incoming_message_id=message_id,
                incoming_preview=rendered_text,
                reply_preview=result["reply"]
                or (passive_sink.sent_texts[-1][:120] if passive_sink.sent_texts else "")
                or sticker_preview,
                llm_used=bool(result.get("llm_used")),
                provider_id=str(result.get("provider_id", "")),
                model=str(result.get("model", "")),
                source="group_message.awakening",
            ):
                if str(result.get("reply") or "").strip() or (result.get("images") or []):
                    outbound = build_llm_reply_message(
                        result, Message, MessageSegment,
                        resolve_mention=mention_resolver,
                    )
                    resp = await send_final_reply(
                        svc, result, scope_key=str(group_id), send=matcher.send, message=outbound,
                        reply_to_message_id=reply_to,
                        Message=Message,
                        MessageSegment=MessageSegment,
                    )
                    sent_msg_id = (
                        str(resp.get("message_id", "") or "").strip()
                        if isinstance(resp, dict) else ""
                    )
                    # 冷却记账以送达确认（可信 message_id）为准：发送失败不消耗名额
                    if sent_msg_id and mention_resolver is not None:
                        commit_mentions(
                            str(group_id),
                            outbound,
                            cooldown_seconds=mention_cooldown_seconds(svc),
                        )
                    record_final_receipt(svc, result, sent_msg_id)
                if result.get("stickers"):
                    sticker_msg_ids = await send_outbound_stickers(
                        svc,
                        result,
                        scope_key=str(group_id),
                        send=matcher.send,
                        Message=Message,
                        MessageSegment=MessageSegment,
                        reply_to_message_id=reply_to,
                        has_text_reply=has_text_reply,
                    )
                    if not has_text_reply and sticker_msg_ids:
                        record_final_receipt(svc, result, sticker_msg_ids[0])
                        awakening_state.bot_messages.add(group_id, sticker_preview)
            return

        result = await resolve_reply(
            rule_text,
            user_id=user_id,
            sender_name=sender_name,
            group_id=group_id,
            recent_context=trigger_context,
            repeat_fingerprint=repeat_fingerprint,
        )
        if not result:
            remember_current_message()
            return
        reply_message = _build_rule_reply_message(
            result,
            message,
            Message,
            MessageSegment,
        )
        if reply_message is None:
            remember_current_message()
            return
        if result.get("repeat_action") in (RepeatAction.COPY_ORIGINAL, RepeatAction.TRIM_LAST):
            parts = _extract_text_parts(reply_message)
            if parts:
                sf = _sensitive_filter.get_filter()
                joined_nl = "\n".join(parts)
                joined_flat = "".join(parts)
                scan_nl = sf.scan(joined_nl)
                scan_flat = sf.scan(joined_flat) if joined_flat != joined_nl else scan_nl
                if scan_nl.blocked or scan_flat.blocked:
                    _sensitive_filter.log_hits(
                        "repeat_output",
                        str(group_id),
                        scan_nl if scan_nl.blocked else scan_flat,
                    )
                    remember_current_message()
                    return
        if not rate_limiter.allow(result["rate_limit_key"], user_id, group_id=group_id):
            remember_current_message()
            return

        stats_tracker.record_trigger(group_id, result.get("rule_name", "unknown"))

        remember_current_message()
        with bot_action_trace(
            trigger_kind=str(result.get("trigger_kind", "rule")),
            reason_code=str(result.get("reason_code", result.get("rule_name", "unknown"))),
            reason_detail=_result_reason(result),
            rule_name=str(result.get("rule_name", "unknown")),
            chat_type="group",
            group_id=group_id,
            user_id=user_id,
            incoming_message_id=message_id,
            incoming_preview=rendered_text,
            reply_preview=reply_message,
            source="group_message.rule_reply",
        ):
            await matcher.finish(reply_message)

    return matcher
