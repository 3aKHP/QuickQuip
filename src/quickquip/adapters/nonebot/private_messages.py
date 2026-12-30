from __future__ import annotations

import logging

from quickquip.common.admins import message_actor_role

from quickquip.adapters.nonebot._llm_reply import (
    build_llm_reply_message,
    check_llm_chat_rate_limit,
    make_matcher_sink,
    notify_llm_chat_rate_limited,
    record_final_receipt,
    send_final_reply,
    send_outbound_stickers,
    reply_interval_ms,
)
from quickquip.llm.inputs import extract_private_llm_input
from quickquip.llm.rendering import render_message_for_llm
from quickquip.adapters.nonebot._forward import (
    extract_forward_content,
    extract_forward_content_with_media,
    has_forward_payload,
)
from quickquip.adapters.nonebot.voice import append_voice_transcripts, transcribe_message_records
from quickquip.common.bot_action_trace import bot_action_trace
from quickquip.chat.reply_probability import roll_reply
from quickquip.app.message_pipeline import (
    _ensure_llm_bindings,
    get_llm_service,
    get_sender_name,
    message_deduper,
    rate_limiter,
    recent_messages,
)
from quickquip.app.message_pipeline import is_self_message as _is_self_message

logger = logging.getLogger(__name__)


_DEFAULT_EXTRACT_FORWARD_CONTENT = extract_forward_content


def _remember_recent_message(
    scope_key,
    user_id,
    sender_name: str,
    canonical_name: str,
    rendered_text: str,
    message_id: str = "",
    image_urls: list[str] | None = None,
    media_candidates: list | None = None,
    sender_role: str = "unknown",
) -> None:
    recent_messages.add_message(
        scope_key, user_id, sender_name, canonical_name, rendered_text,
        message_id=message_id, image_urls=image_urls, media_candidates=media_candidates,
        sender_role=sender_role,
    )


def register_private_message_matcher(on_message):
    matcher = on_message(priority=60, block=False)

    @matcher.handle()
    async def _(bot, event):
        from nonebot.adapters.onebot.v11 import Message, MessageSegment

        if (
            getattr(event, "group_id", None) is not None
            or getattr(event, "message_type", "") == "group"
        ):
            return
        if _is_self_message(event):
            return

        _ensure_llm_bindings()
        svc = get_llm_service()

        message = event.get_message()
        rendered_message = render_message_for_llm(
            message,
            bot_self_id=event.self_id,
            bot_self_ids={event.self_id},
            identity_index=svc.identities,
            include_image_placeholder=True,
        )
        sender_name = get_sender_name(event)
        user_id = event.user_id
        scope_key = svc.build_chat_scope_key(user_id, chat_type="private")
        message_id = str(getattr(event, "message_id", "") or "")
        identity = svc.identities.resolve_user(user_id, sender_name)
        canonical_name = identity.canonical_name

        if message_deduper.is_duplicate(scope_key, message_id or None):
            return

        llm_settings = svc.get_chat_settings(user_id, chat_type="private")
        if not llm_settings.enabled:
            return

        voice_transcripts = await transcribe_message_records(
            bot,
            message,
            allow_asr=lambda: rate_limiter.allow("asr_voice", user_id, group_id=scope_key),
        )
        voice_text = append_voice_transcripts("", voice_transcripts)
        rendered_text = append_voice_transcripts(rendered_message.text, voice_transcripts)

        reply = getattr(event, "reply", None)
        llm_input = extract_private_llm_input(
            message,
            event.self_id,
            llm_settings,
            identity_index=svc.identities,
            bot_self_ids={event.self_id},
            reply=reply,
            forward_text="",
            forward_image_urls=[],
            voice_text=voice_text,
        )
        has_forward = has_forward_payload(message, reply=reply)

        if llm_input is None and not has_forward:
            return
        _remember_recent_message(
            scope_key, user_id, sender_name, canonical_name, rendered_text, message_id,
            image_urls=rendered_message.image_urls,
            media_candidates=[cand.to_dict() for cand in rendered_message.media_candidates],
            sender_role=message_actor_role(event).name,
        )
        # 私聊掷骰状态与限流桶按用户隔离，避免跨私聊用户串扰
        if not roll_reply("llm_chat", group_id=f"private:{user_id}"):
            logger.info(
                "llm_chat skipped by probability roll: scope=%s user_id=%s incoming_message_id=%s",
                scope_key, user_id, message_id,
            )
            return
        rate_decision = check_llm_chat_rate_limit(
            rate_limiter, user_id, group_id=scope_key
        )
        if not rate_decision.allowed:
            await notify_llm_chat_rate_limited(
                rate_decision,
                chat_type="private",
                scope_key=scope_key,
                group_id=None,
                user_id=user_id,
                incoming_message_id=message_id,
                incoming_preview=rendered_text,
                trigger_source=(
                    llm_input.trigger_source if llm_input is not None else "private_message"
                ) or "private_message",
                source="private_message.llm",
                send=matcher.send,
                Message=Message,
                MessageSegment=MessageSegment,
                interval_ms=reply_interval_ms(svc),
            )
            return

        if has_forward:
            if extract_forward_content is not _DEFAULT_EXTRACT_FORWARD_CONTENT:
                forward_text, forward_image_urls = await extract_forward_content(
                    bot=bot,
                    message=message,
                    bot_self_id=event.self_id,
                    bot_self_ids={event.self_id},
                    identity_index=svc.identities,
                    reply=reply,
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
                    identity_index=svc.identities,
                    reply=reply,
                )
        else:
            forward_text, forward_image_urls, forward_media_candidates = "", [], []

        if llm_input is None:
            llm_input = extract_private_llm_input(
                message,
                event.self_id,
                llm_settings,
                identity_index=svc.identities,
                bot_self_ids={event.self_id},
                reply=reply,
                forward_text=forward_text,
                forward_image_urls=forward_image_urls,
                forward_media_candidates=forward_media_candidates,
                voice_text=voice_text,
            )
            if llm_input is None:
                return
        else:
            llm_input.forward_text = forward_text
            llm_input.forward_image_urls = list(forward_image_urls)
            llm_input.forward_media_candidates = list(forward_media_candidates)

        from quickquip.llm.agent_records import TriggerKind

        delivery_sink = make_matcher_sink(
            matcher, Message, MessageSegment,
            scope_key=scope_key,
            interval_ms=reply_interval_ms(svc),
        )
        result = await svc.generate_private_reply(
            sender_role=message_actor_role(event).name,
            user_id=user_id,
            sender_name=sender_name,
            delivery_sink=delivery_sink,
            trigger_kind=TriggerKind.PRIVATE_DIRECT,
            prompt=llm_input.prompt,
            image_urls=llm_input.image_urls,
            recent_messages=None,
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
        trigger_source = llm_input.trigger_source or "private_message"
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
            reason_detail=f"私聊 LLM 触发：{trigger_source}",
            rule_name=result.get("rule_name", "llm_chat"),
            chat_type="private",
            user_id=user_id,
            incoming_message_id=message_id,
            incoming_preview=rendered_text,
            reply_preview=result["reply"]
            or (delivery_sink.sent_texts[-1][:120] if delivery_sink.sent_texts else "")
            or sticker_preview,
            llm_used=bool(result.get("llm_used")),
            provider_id=str(result.get("provider_id", "")),
            model=str(result.get("model", "")),
            source="private_message.llm",
        ):
            if str(result.get("reply") or "").strip() or (result.get("images") or []):
                resp = await send_final_reply(
                    svc, result, scope_key=f"private:{user_id}", send=matcher.send,
                    message=build_llm_reply_message(result, Message, MessageSegment),
                    Message=Message, MessageSegment=MessageSegment,
                )
                sent_msg_id = str(resp.get("message_id", "")) if isinstance(resp, dict) else ""
                record_final_receipt(svc, result, sent_msg_id)
            if result.get("stickers"):
                sticker_msg_ids = await send_outbound_stickers(
                    svc,
                    result,
                    scope_key=f"private:{user_id}",
                    send=matcher.send,
                    Message=Message,
                    MessageSegment=MessageSegment,
                    has_text_reply=has_text_reply,
                )
                if not has_text_reply and sticker_msg_ids:
                    record_final_receipt(svc, result, sticker_msg_ids[0])
        return

    return matcher
