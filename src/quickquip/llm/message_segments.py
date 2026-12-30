from __future__ import annotations

from collections.abc import Iterable, Mapping

from quickquip.common.http_client import UnsafeUrlError, validate_http_url
from quickquip.llm.identity import IdentityIndex
from quickquip.stickers.hash_util import extract_media_key
from quickquip.stickers.models import InboundMediaCandidate


def _safe_http_image_url(candidate: str) -> str | None:
    if not candidate:
        return None
    try:
        return validate_http_url(candidate).url
    except UnsafeUrlError:
        return None


def _is_emoji_image_data(data: Mapping[str, object]) -> bool:
    for key in ("sub_type", "subType"):
        raw = data.get(key)
        if raw is None:
            continue
        try:
            if int(str(raw).strip()) == 1:
                return True
        except (TypeError, ValueError):
            continue
    return bool(str(data.get("emoji_id", "") or "").strip())


def extract_segment_media_candidate(
    segment,
    *,
    message_id: str = "",
    sender_id: str = "",
) -> InboundMediaCandidate | None:
    """从单个 OneBot 段提取可信图片/商城表情元数据（仅放行安全 HTTP(S) URL）。"""
    segment_type, data = segment_type_and_data(segment)
    if segment_type == "image":
        url = str(data.get("url", "") or "").strip()
        file_value = str(data.get("file", "") or "").strip()
        validated = _safe_http_image_url(url) or _safe_http_image_url(file_value)
        if validated is None:
            return None
        emoji_id = str(data.get("emoji_id", "") or "").strip()
        emoji_pkg = str(data.get("emoji_package_id", "") or "").strip()
        summary = str(data.get("summary", "") or "").strip()
        media_key = extract_media_key(
            validated,
            segment_type="image",
            file_value=file_value,
            emoji_id=emoji_id,
            emoji_package_id=emoji_pkg,
        )
        return InboundMediaCandidate(
            url=validated,
            media_key=media_key,
            is_emoji_segment=_is_emoji_image_data(data),
            summary=summary,
            segment_type="image",
            message_id=str(message_id or "").strip(),
            sender_id=str(sender_id or "").strip(),
        )

    if segment_type == "mface":
        url = str(data.get("url", "") or "").strip()
        validated = _safe_http_image_url(url)
        if validated is None:
            return None
        emoji_id = str(data.get("emoji_id", "") or "").strip()
        emoji_pkg = str(data.get("emoji_package_id", "") or "").strip()
        summary = str(data.get("summary", "") or "").strip()
        media_key = extract_media_key(
            validated,
            segment_type="mface",
            emoji_id=emoji_id,
            emoji_package_id=emoji_pkg,
        )
        return InboundMediaCandidate(
            url=validated,
            media_key=media_key,
            is_emoji_segment=True,
            summary=summary,
            segment_type="mface",
            message_id=str(message_id or "").strip(),
            sender_id=str(sender_id or "").strip(),
        )

    return None


def extract_message_media_candidates(
    message,
    *,
    message_id: str = "",
    sender_id: str = "",
) -> list[InboundMediaCandidate]:
    """提取整条 OneBot 消息中的全部可信图片/表情候选列表。"""
    if isinstance(message, str) or not message_has_segments(message):
        return []
    out: list[InboundMediaCandidate] = []
    for segment in list(message):
        candidate = extract_segment_media_candidate(
            segment, message_id=message_id, sender_id=sender_id
        )
        if candidate is not None:
            out.append(candidate)
    return out


def normalize_bot_self_ids(
    bot_self_id: int | str | None = None,
    bot_self_ids: Iterable[int | str] | None = None,
) -> set[str]:
    ids: set[str] = set()
    if bot_self_ids is not None:
        for item in bot_self_ids:
            key = str(item).strip()
            if key:
                ids.add(key)
    if bot_self_id is not None:
        key = str(bot_self_id).strip()
        if key:
            ids.add(key)
    return ids


def segment_type_and_data(segment) -> tuple[str, dict[str, object]]:
    segment_type = getattr(segment, "type", None)
    data = getattr(segment, "data", None)
    if segment_type is None and isinstance(segment, dict):
        segment_type = segment.get("type", "")
    if data is None and isinstance(segment, dict):
        data = segment.get("data", {})
    return str(segment_type or ""), dict(data or {})


def message_has_segments(message) -> bool:
    try:
        segments = list(message)
    except TypeError:
        return False
    return bool(
        segments
        and any(
            hasattr(segment, "type") or isinstance(segment, dict) for segment in segments
        )
    )


def render_segment_leaf(
    segment,
    *,
    bot_self_ids: Iterable[int | str] | None = None,
    identity_index: IdentityIndex | None = None,
    include_image_placeholder: bool = False,
    mention_names: Mapping[str, str] | None = None,
) -> tuple[str, list[str], bool]:
    bot_keys = normalize_bot_self_ids(bot_self_ids=bot_self_ids)
    identities = identity_index or IdentityIndex()
    names = mention_names or {}
    segment_type, data = segment_type_and_data(segment)

    if segment_type == "at":
        qq = str(data.get("qq", "")).strip()
        if qq and qq in bot_keys:
            return "", [], True
        if qq:
            return (
                identities.render_mention(
                    qq, fallback_name=names.get(qq) or str(data.get("name", "") or "")
                ),
                [],
                False,
            )
        return "", [], False

    if segment_type == "text":
        return str(data.get("text", "")), [], False

    if segment_type == "image":
        url = str(data.get("url", "")).strip()
        file_value = str(data.get("file", "")).strip()
        image_urls: list[str] = []
        validated = _safe_http_image_url(url) or _safe_http_image_url(file_value)
        if validated is not None:
            image_urls.append(validated)
        text = "[图片]" if include_image_placeholder else ""
        return text, image_urls, False

    if segment_type == "mface":
        url = str(data.get("url", "")).strip()
        image_urls = []
        validated = _safe_http_image_url(url)
        if validated is not None:
            image_urls.append(validated)
        text = "[商城表情]" if include_image_placeholder else ""
        return text, image_urls, False

    if segment_type == "forward" and include_image_placeholder:
        return "[合并转发消息]", [], False

    return "", [], False
