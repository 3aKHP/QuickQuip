from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
import logging

from quickquip.llm.message_segments import (
    extract_segment_media_candidate,
    message_has_segments,
    normalize_bot_self_ids,
    render_segment_leaf,
    segment_type_and_data,
)
from quickquip.llm.forward_rendering import ForwardBlock, render_forward_block
from quickquip.llm.identity import IdentityIndex
from quickquip.llm.prompting import format_participant_label
from quickquip.stickers.models import InboundMediaCandidate

logger = logging.getLogger(__name__)

MAX_FORWARD_DEPTH = 8
MAX_FORWARD_NODES = 100
MAX_FORWARD_API_CALLS = 8
MAX_FORWARD_IMAGES = 10
# The budget includes notices and structural markers.
MAX_FORWARD_TEXT_CHARS = 4000
FORWARD_SENDER_PLACEHOLDER = "1094950020"
FORWARD_IDENTITY_NOTICE = (
    "该转发记录部分发言者的真实账号不可得；"
    "显示名不构成确认同一人或不同人的依据。"
)


@dataclass
class _ForwardBudget:
    nodes_used: int = 0
    api_calls_used: int = 0
    images_used: int = 0
    fetched_cache: dict[str, list[object]] = field(default_factory=dict)
    media_candidates: list[InboundMediaCandidate] = field(default_factory=list)
    nodes_truncated: bool = False
    api_calls_truncated: bool = False
    images_truncated: bool = False


def _get_field(obj, key: str, default: str = "") -> str:
    if obj is None:
        return default
    if isinstance(obj, dict):
        return str(obj.get(key, default) or default)
    return str(getattr(obj, key, default) or default)
def _message_segments(message) -> list[object]:
    try:
        segments = list(message)
    except TypeError:
        return []
    if not message_has_segments(message):
        return []
    return segments


def _extract_forward_payload(message) -> tuple[str, list[object]]:
    for segment in _message_segments(message):
        segment_type, data = segment_type_and_data(segment)
        if segment_type != "forward":
            continue
        forward_id = str(_get_field(data, "id")).strip()
        nested_nodes = data.get("content") or []
        if nested_nodes and isinstance(nested_nodes, list):
            return forward_id, nested_nodes
        return forward_id, []
    return "", []


def has_forward_payload(message, *, reply=None) -> bool:
    """Return True if message (or its reply fallback) contains a forward payload."""
    forward_id, raw_nodes = _extract_forward_payload(message)
    if forward_id or raw_nodes:
        return True
    if reply is not None:
        for candidate in (getattr(reply, "message", None), getattr(reply, "raw_message", None)):
            if candidate is None:
                continue
            forward_id, raw_nodes = _extract_forward_payload(candidate)
            if forward_id or raw_nodes:
                return True
    return False


async def _fetch_forward_nodes(
    bot,
    forward_id: str,
    budget: _ForwardBudget,
) -> tuple[list[object], str | None]:
    if forward_id in budget.fetched_cache:
        return budget.fetched_cache[forward_id], None
    if budget.api_calls_used >= MAX_FORWARD_API_CALLS:
        budget.api_calls_truncated = True
        return [], "[合并转发调用次数过多，已截断]"
    budget.api_calls_used += 1
    try:
        result = await bot.call_api("get_forward_msg", message_id=forward_id)
    except Exception:
        logger.warning("Failed to fetch forward message id=%s", forward_id, exc_info=True)
        budget.fetched_cache[forward_id] = []
        return [], None
    raw_nodes: object = []
    if isinstance(result, dict):
        raw_nodes = result.get("messages") or []
    elif hasattr(result, "messages"):
        raw_nodes = result.messages or []
    nodes = list(raw_nodes) if isinstance(raw_nodes, (list, tuple)) else []
    budget.fetched_cache[forward_id] = nodes
    return nodes, None


def _format_forward_sender(
    sender_name: str,
    user_id: str,
    *,
    bot_keys: set[str],
    identities: IdentityIndex,
) -> str:
    normalized_user_id = str(user_id).strip()
    if normalized_user_id == FORWARD_SENDER_PLACEHOLDER:
        return (f"{sender_name}（转发显示名，账号未知）" if sender_name
                else "未知发言者（转发账号未知）")
    if normalized_user_id and normalized_user_id in bot_keys:
        return f"机器人（QQ {normalized_user_id}）"
    match = identities.resolve_user(normalized_user_id, sender_name)
    return format_participant_label(
        user_id=normalized_user_id,
        sender_name=sender_name,
        canonical_name=match.canonical_name,
        include_unregistered_note=True,
    )


async def _render_forward_nodes(
    bot,
    nodes: list[object],
    *,
    bot_keys: set[str],
    identity_index: IdentityIndex,
    include_image_placeholder: bool,
    depth: int,
    visited_forward_ids: set[str],
    mention_names: Mapping[str, str] | None = None,
    anonymous_senders: list[bool],
    budget: _ForwardBudget,
) -> tuple[ForwardBlock, list[str]]:
    if depth >= MAX_FORWARD_DEPTH:
        return ForwardBlock(["[合并转发内容过深，已截断]"]), []

    lines: list[str | ForwardBlock] = []
    image_urls: list[str] = []

    for idx, item in enumerate(nodes, 1):
        if budget.nodes_used >= MAX_FORWARD_NODES:
            budget.nodes_truncated = True
            if idx > 1:
                lines.append("\n")
            lines.append("[合并转发节点过多，已截断]")
            break
        budget.nodes_used += 1
        sender = item.get("sender", {}) if isinstance(item, dict) else getattr(item, "sender", {})
        sender_name = _get_field(sender, "card") or _get_field(sender, "nickname")
        user_id = _get_field(sender, "user_id")
        if user_id.strip() == FORWARD_SENDER_PLACEHOLDER:
            anonymous_senders.append(True)

        if isinstance(item, dict):
            content = item.get("content", item.get("message", []))
        else:
            content = getattr(item, "content", getattr(item, "message", []))

        rendered_text, rendered_images = await _render_forward_content(
            bot,
            content,
            bot_keys=bot_keys,
            identity_index=identity_index,
            include_image_placeholder=include_image_placeholder,
            depth=depth + 1,
            visited_forward_ids=visited_forward_ids,
            mention_names=mention_names,
            anonymous_senders=anonymous_senders,
            budget=budget,
            sender_id=user_id,
        )

        speaker_label = _format_forward_sender(
            sender_name,
            user_id,
            bot_keys=bot_keys,
            identities=identity_index,
        )

        if idx > 1:
            lines.append("\n")
        lines.append(f"{idx}. {speaker_label}：")
        lines.extend(rendered_text.parts)
        image_urls.extend(rendered_images)

    return ForwardBlock(lines), image_urls


async def _render_forward_content(
    bot,
    content,
    *,
    bot_keys: set[str],
    identity_index: IdentityIndex,
    include_image_placeholder: bool,
    depth: int,
    visited_forward_ids: set[str],
    mention_names: Mapping[str, str] | None = None,
    anonymous_senders: list[bool],
    budget: _ForwardBudget,
    sender_id: str = "",
) -> tuple[ForwardBlock, list[str]]:
    if isinstance(content, str):
        return ForwardBlock([content.strip()]), []

    segments = _message_segments(content)
    if not segments:
        return ForwardBlock([str(content).strip()]), []

    plain_parts: list[str | ForwardBlock] = []
    image_urls: list[str] = []

    for segment in segments:
        segment_type, data = segment_type_and_data(segment)

        if segment_type == "forward":
            if budget.nodes_truncated:
                continue
            nested_id = str(_get_field(data, "id")).strip()
            nested_nodes = data.get("content") or []

            nested_text = None
            nested_images: list[str] = []
            if nested_nodes and isinstance(nested_nodes, list):
                if nested_id and nested_id in visited_forward_ids:
                    nested_text = ForwardBlock(["[循环转发已跳过]"])
                else:
                    next_visited = visited_forward_ids | ({nested_id} if nested_id else set())
                    nested_text, nested_images = await _render_forward_nodes(
                        bot,
                        nested_nodes,
                        bot_keys=bot_keys,
                        identity_index=identity_index,
                        include_image_placeholder=include_image_placeholder,
                        depth=depth + 1,
                        visited_forward_ids=next_visited,
                        mention_names=mention_names,
                        anonymous_senders=anonymous_senders,
                        budget=budget,
                    )
            elif nested_id:
                if nested_id in visited_forward_ids:
                    nested_text = ForwardBlock(["[循环转发已跳过]"])
                elif depth >= MAX_FORWARD_DEPTH:
                    nested_text = ForwardBlock(["[合并转发内容过深，已截断]"])
                else:
                    fetched_nodes, truncation_marker = await _fetch_forward_nodes(
                        bot, nested_id, budget
                    )
                    if truncation_marker is not None:
                        nested_text = ForwardBlock([truncation_marker])
                    elif fetched_nodes:
                        nested_text, nested_images = await _render_forward_nodes(
                            bot,
                            fetched_nodes,
                            bot_keys=bot_keys,
                            identity_index=identity_index,
                            include_image_placeholder=include_image_placeholder,
                            depth=depth + 1,
                            visited_forward_ids=visited_forward_ids | {nested_id},
                            mention_names=mention_names,
                            anonymous_senders=anonymous_senders,
                            budget=budget,
                        )

            if nested_text is not None:
                plain_parts.append(nested_text)
            elif include_image_placeholder:
                plain_parts.append("[合并转发消息]")

            if nested_images:
                image_urls.extend(nested_images)
            continue

        text, segment_images, _ = render_segment_leaf(
            segment,
            bot_self_ids=bot_keys,
            identity_index=identity_index,
            include_image_placeholder=include_image_placeholder,
            mention_names=mention_names,
        )
        if text:
            plain_parts.append(text)
        if segment_images:
            remaining_images = MAX_FORWARD_IMAGES - budget.images_used
            if remaining_images > 0:
                kept = segment_images[:remaining_images]
                image_urls.extend(kept)
                budget.images_used += len(kept)
                candidate = extract_segment_media_candidate(
                    segment, sender_id=sender_id
                )
                if candidate is not None:
                    budget.media_candidates.append(candidate)
            if len(segment_images) > max(0, remaining_images):
                budget.images_truncated = True

    return ForwardBlock(plain_parts), image_urls


async def extract_forward_content_with_media(
    bot,
    message,
    bot_self_id,
    identity_index=None,
    *,
    bot_self_ids: Iterable[int | str] | None = None,
    reply=None,
    mention_names: Mapping[str, str] | None = None,
) -> tuple[str, list[str], list[InboundMediaCandidate]]:
    bot_keys = normalize_bot_self_ids(bot_self_id=bot_self_id, bot_self_ids=bot_self_ids)
    identities = identity_index or IdentityIndex()

    forward_id, raw_nodes = _extract_forward_payload(message)
    if not forward_id and not raw_nodes and reply is not None:
        for candidate in (getattr(reply, "message", None), getattr(reply, "raw_message", None)):
            if candidate is None:
                continue
            forward_id, raw_nodes = _extract_forward_payload(candidate)
            if forward_id or raw_nodes:
                break

    if not forward_id and not raw_nodes:
        return "", [], []

    budget = _ForwardBudget()
    if not raw_nodes and forward_id:
        raw_nodes, _ = await _fetch_forward_nodes(bot, forward_id, budget)

    if not raw_nodes:
        return "", [], []

    anonymous_senders: list[bool] = []
    block, image_urls = await _render_forward_nodes(
        bot,
        list(raw_nodes),
        bot_keys=bot_keys,
        identity_index=identities,
        include_image_placeholder=True,
        mention_names=mention_names,
        anonymous_senders=anonymous_senders,
        depth=0,
        visited_forward_ids={forward_id} if forward_id else set(),
        budget=budget,
    )
    if budget.images_truncated:
        block.parts.append("\n[合并转发图片过多，已截断]")
    notice = FORWARD_IDENTITY_NOTICE + "\n" if anonymous_senders else ""
    rendered_text = notice + render_forward_block(
        block, max(0, MAX_FORWARD_TEXT_CHARS - len(notice)), outer=True,
    )
    return rendered_text, image_urls, list(budget.media_candidates)


async def extract_forward_content(
    bot,
    message,
    bot_self_id,
    identity_index=None,
    *,
    bot_self_ids: Iterable[int | str] | None = None,
    reply=None,
    mention_names: Mapping[str, str] | None = None,
):
    rendered_text, image_urls, _ = await extract_forward_content_with_media(
        bot,
        message,
        bot_self_id,
        identity_index=identity_index,
        bot_self_ids=bot_self_ids,
        reply=reply,
        mention_names=mention_names,
    )
    return rendered_text, image_urls
