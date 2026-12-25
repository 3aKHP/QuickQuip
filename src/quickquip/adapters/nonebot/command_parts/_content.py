from __future__ import annotations

from quickquip.common.http_client import UnsafeUrlError, validate_http_url

MAX_DRAW_REFERENCE_IMAGES = 4


def _validated_http_image_url(raw: object) -> str | None:
    if not isinstance(raw, str):
        return None
    candidate = raw.strip()
    if not candidate:
        return None
    try:
        return validate_http_url(candidate).url
    except UnsafeUrlError:
        return None


def _extract_image_urls(message, *, limit: int = MAX_DRAW_REFERENCE_IMAGES) -> list[str]:
    urls: list[str] = []
    for seg in message:
        if len(urls) >= limit:
            break
        if getattr(seg, "type", None) != "image":
            continue
        url = _validated_http_image_url(getattr(seg, "data", {}).get("url", ""))
        if url is not None:
            urls.append(url)
    return urls


async def _resolve_forward_content(
    bot, seg, *, max_images: int = MAX_DRAW_REFERENCE_IMAGES
) -> tuple[str, list[str]]:
    raw_nodes = seg.data.get("content") or []
    if not raw_nodes:
        fwd_id = seg.data.get("id", "")
        if fwd_id:
            try:
                result = await bot.get_forward_msg(message_id=fwd_id)
            except Exception:
                return "", []
            if isinstance(result, dict):
                raw_nodes = result.get("messages") or []
            elif hasattr(result, "messages"):
                raw_nodes = result.messages or []
            elif isinstance(result, list):
                raw_nodes = result
            else:
                raw_nodes = []
    if not isinstance(raw_nodes, (list, tuple)):
        return "", []
    texts: list[str] = []
    urls: list[str] = []
    for node in raw_nodes:
        if not isinstance(node, dict):
            continue
        for sd in node.get("message", []):
            if not isinstance(sd, dict):
                continue
            if sd.get("type") == "text":
                t = sd.get("data", {}).get("text", "").strip()
                if t:
                    texts.append(t)
            elif sd.get("type") == "image" and len(urls) < max_images:
                url = _validated_http_image_url(sd.get("data", {}).get("url", ""))
                if url is not None:
                    urls.append(url)
    return "\n".join(filter(None, texts)), urls


async def _resolve_message_content(
    bot, message, *, max_images: int = MAX_DRAW_REFERENCE_IMAGES
) -> tuple[str, list[str]]:
    texts: list[str] = []
    urls: list[str] = []
    for seg in message:
        if seg.type == "text":
            t = seg.data.get("text", "").strip()
            if t:
                texts.append(t)
        elif seg.type == "image" and len(urls) < max_images:
            url = _validated_http_image_url(seg.data.get("url", ""))
            if url is not None:
                urls.append(url)
        elif seg.type == "forward":
            remaining = max(0, max_images - len(urls))
            ft, fu = await _resolve_forward_content(bot, seg, max_images=remaining)
            if ft:
                texts.append(ft)
            urls.extend(fu[:remaining])
    return "\n".join(filter(None, texts)), urls
