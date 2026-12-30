from __future__ import annotations

from dataclasses import dataclass, field
from collections.abc import Iterable, Mapping

from quickquip.llm.identity import IdentityIndex
from quickquip.llm.rendering import render_message_for_llm, render_reply_for_llm
from quickquip.stickers.models import InboundMediaCandidate


@dataclass(slots=True)
class ExtractedLLMInput:
    prompt: str
    trigger_source: str = ""
    image_urls: list[str] = field(default_factory=list)
    media_candidates: list[InboundMediaCandidate] = field(default_factory=list)
    quoted_text: str = ""
    quoted_image_urls: list[str] = field(default_factory=list)
    quoted_media_candidates: list[InboundMediaCandidate] = field(default_factory=list)
    quoted_sender_name: str = ""
    quoted_user_id: str = ""
    quoted_message_id: str = ""
    quoted_is_bot_self: bool = False
    forward_text: str = ""
    forward_image_urls: list[str] = field(default_factory=list)
    forward_media_candidates: list[InboundMediaCandidate] = field(default_factory=list)
    voice_text: str = ""
    # 消息内 @ 提及的 QQ 号（bot 自身除外）——随 prompt 传给服务层做信封档案注入
    mentioned_qq_ids: list[str] = field(default_factory=list)


def extract_llm_input(
    message,
    bot_self_id: int | str,
    settings,
    identity_index: IdentityIndex | None = None,
    *,
    bot_self_ids: Iterable[int | str] | None = None,
    reply=None,
    is_to_me: bool = False,
    forward_text: str = "",
    forward_image_urls: list[str] | None = None,
    forward_media_candidates: list[InboundMediaCandidate] | None = None,
    voice_text: str = "",
    mention_names: Mapping[str, str] | None = None,
    message_id: str = "",
    sender_id: str = "",
) -> ExtractedLLMInput | None:
    rendered = render_message_for_llm(
        message,
        bot_self_id=bot_self_id,
        bot_self_ids=bot_self_ids,
        identity_index=identity_index,
        mention_names=mention_names,
        message_id=message_id,
        sender_id=sender_id,
    )
    rendered_reply = render_reply_for_llm(
        reply,
        bot_self_id=bot_self_id,
        bot_self_ids=bot_self_ids,
        identity_index=identity_index,
        include_image_placeholder=True,
        mention_names=mention_names,
    )
    segments = list(message)

    extracted_reply = {
        "quoted_text": "" if rendered_reply is None else rendered_reply.text,
        "quoted_image_urls": [] if rendered_reply is None else rendered_reply.image_urls,
        "quoted_media_candidates": (
            [] if rendered_reply is None else rendered_reply.media_candidates
        ),
        "quoted_sender_name": "" if rendered_reply is None else rendered_reply.sender_name,
        "quoted_user_id": "" if rendered_reply is None else rendered_reply.user_id,
        "quoted_message_id": "" if rendered_reply is None else rendered_reply.message_id,
        "quoted_is_bot_self": False if rendered_reply is None else rendered_reply.is_bot_self,
    }

    forward_kwargs = {
        "forward_text": forward_text,
        "forward_image_urls": list(forward_image_urls or []),
        "forward_media_candidates": list(forward_media_candidates or []),
        "voice_text": voice_text.strip(),
        "mentioned_qq_ids": list(rendered.mentioned_qq_ids),
    }

    if not segments:
        text = rendered.text
        if settings.allow_prefix and text.startswith(settings.trigger_prefix):
            return ExtractedLLMInput(
                prompt=text[len(settings.trigger_prefix):].strip(),
                trigger_source="prefix",
                **extracted_reply,
                **forward_kwargs,
            )
        if settings.allow_at and is_to_me:
            return ExtractedLLMInput(
                prompt=text.strip(),
                trigger_source="at",
                **extracted_reply,
                **forward_kwargs,
            )
        return None

    normalized = rendered.text
    if settings.allow_prefix and normalized.startswith(settings.trigger_prefix):
        return ExtractedLLMInput(
            prompt=normalized[len(settings.trigger_prefix):].strip(),
            trigger_source="prefix",
            image_urls=rendered.image_urls,
            media_candidates=rendered.media_candidates,
            **extracted_reply,
            **forward_kwargs,
        )
    if settings.allow_at and (rendered.mentioned_bot or is_to_me):
        if settings.allow_prefix and normalized.startswith(settings.trigger_prefix):
            normalized = normalized[len(settings.trigger_prefix):].strip()
        return ExtractedLLMInput(
            prompt=normalized.strip(),
            trigger_source="at",
            image_urls=rendered.image_urls,
            media_candidates=rendered.media_candidates,
            **extracted_reply,
            **forward_kwargs,
        )
    return None


def extract_llm_prompt(
    message,
    bot_self_id: int | str,
    settings,
    identity_index: IdentityIndex | None = None,
    *,
    bot_self_ids: Iterable[int | str] | None = None,
    reply=None,
    is_to_me: bool = False,
    mention_names: Mapping[str, str] | None = None,
) -> str | None:
    extracted = extract_llm_input(
        message,
        bot_self_id,
        settings,
        identity_index,
        bot_self_ids=bot_self_ids,
        reply=reply,
        is_to_me=is_to_me,
        mention_names=mention_names,
    )
    if extracted is None:
        return None
    return extracted.prompt


def extract_private_llm_input(
    message,
    bot_self_id: int | str,
    settings,
    identity_index: IdentityIndex | None = None,
    *,
    bot_self_ids: Iterable[int | str] | None = None,
    reply=None,
    forward_text: str = "",
    forward_image_urls: list[str] | None = None,
    forward_media_candidates: list[InboundMediaCandidate] | None = None,
    voice_text: str = "",
    mention_names: Mapping[str, str] | None = None,
    message_id: str = "",
    sender_id: str = "",
) -> ExtractedLLMInput | None:
    extracted = extract_llm_input(
        message,
        bot_self_id,
        settings,
        identity_index,
        bot_self_ids=bot_self_ids,
        reply=reply,
        is_to_me=False,
        forward_text=forward_text,
        forward_image_urls=forward_image_urls,
        forward_media_candidates=forward_media_candidates,
        voice_text=voice_text,
        mention_names=mention_names,
        message_id=message_id,
        sender_id=sender_id,
    )
    if extracted is not None:
        return extracted

    rendered = render_message_for_llm(
        message,
        bot_self_id=bot_self_id,
        bot_self_ids=bot_self_ids,
        identity_index=identity_index,
        mention_names=mention_names,
        message_id=message_id,
        sender_id=sender_id,
    )
    rendered_reply = render_reply_for_llm(
        reply,
        bot_self_id=bot_self_id,
        bot_self_ids=bot_self_ids,
        identity_index=identity_index,
        include_image_placeholder=True,
        mention_names=mention_names,
    )

    prompt = rendered.text.strip()
    quoted_text = "" if rendered_reply is None else rendered_reply.text
    quoted_image_urls = [] if rendered_reply is None else rendered_reply.image_urls
    quoted_media_candidates = [] if rendered_reply is None else rendered_reply.media_candidates
    quoted_sender_name = "" if rendered_reply is None else rendered_reply.sender_name
    quoted_user_id = "" if rendered_reply is None else rendered_reply.user_id
    quoted_message_id = "" if rendered_reply is None else rendered_reply.message_id
    quoted_is_bot_self = False if rendered_reply is None else rendered_reply.is_bot_self

    has_any_content = (
        prompt or rendered.image_urls
        or quoted_text.strip() or quoted_image_urls
        or forward_text.strip() or forward_image_urls
        or voice_text.strip()
    )
    if not has_any_content:
        return None

    return ExtractedLLMInput(
        prompt=prompt,
        trigger_source="private_message",
        image_urls=rendered.image_urls,
        media_candidates=rendered.media_candidates,
        quoted_text=quoted_text,
        quoted_image_urls=quoted_image_urls,
        quoted_media_candidates=quoted_media_candidates,
        quoted_sender_name=quoted_sender_name,
        quoted_user_id=quoted_user_id,
        quoted_message_id=quoted_message_id,
        quoted_is_bot_self=quoted_is_bot_self,
        forward_text=forward_text,
        forward_image_urls=list(forward_image_urls or []),
        forward_media_candidates=list(forward_media_candidates or []),
        voice_text=voice_text.strip(),
    )
