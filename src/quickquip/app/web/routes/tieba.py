import asyncio
from dataclasses import replace
import logging
import re

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from quickquip.app.web import auth
from quickquip.app.web.audit import audit_logger
from quickquip.common.config_writes import ConfigurationBusy, configuration_write
from quickquip.common.http_client import (
    HttpNetworkError,
    ResponseTooLargeError,
    UnsafeRedirectError,
    UnsafeUrlError,
    UnsupportedContentTypeError,
    UpstreamStatusError,
    fetch_untrusted_bytes,
)
from quickquip.common.paths import CONFIG_DIR, CONFIG_TIEBA_TOML
from quickquip.tieba.config import (
    TIEBA_ALLOWED_IMAGE_DOMAINS,
    TiebaConfig,
    load_tieba_config,
    normalize_forum_keywords,
    save_tieba_config_toml,
    tieba_config_source,
)

_ALLOWED_IMAGE_DOMAINS = TIEBA_ALLOWED_IMAGE_DOMAINS
_ALLOWED_IMAGE_CONTENT_TYPES = frozenset({
    "image/jpeg",
    "image/jpg",
    "image/png",
    "image/gif",
    "image/webp",
    "image/bmp",
    "image/avif",
})
_MAX_IMAGE_BYTES = 5 * 1024 * 1024
_IMAGE_PROXY_TIMEOUT_SECONDS = 10.0
_DANGEROUS_PAYLOAD_PREFIXES = (
    b"<html",
    b"<!doctype",
    b"<svg",
    b"<?xml",
    b"<script",
    b"<!--",
    b"<head",
    b"<body",
    b"<iframe",
    b"<form",
)
_IMAGE_PROXY_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Referer": "https://tieba.baidu.com/",
}
_IMAGE_PROXY_RESPONSE_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; sandbox",
    "X-Content-Type-Options": "nosniff",
    "Content-Disposition": "inline",
}

router = APIRouter()
logger = logging.getLogger(__name__)

_FORUM_RE = re.compile(r"^[^\s/\\:]{1,32}$")
_TID_RE = re.compile(r"^\d{1,20}$")
_PREVIEW_MAX_CHARS = 240
_CONFIG_PATH = CONFIG_TIEBA_TOML
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")


class TiebaConfigBody(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    enabled: bool
    forum_keywords: list[str]
    sync_interval_seconds: int = Field(ge=60, le=86400)
    max_pool_size: int = Field(ge=20, le=5000)
    detail_fetch_limit: int = Field(ge=1, le=200)
    recent_sent_limit: int = Field(ge=1, le=1000)
    random_avoid_recent: int = Field(ge=0, le=1000)
    prefer_image_threads: bool
    browser_headless: bool
    browser_channel: str

    @field_validator("forum_keywords")
    @classmethod
    def validate_keywords(cls, values: list[str]) -> list[str]:
        if any(not _FORUM_RE.fullmatch(word) for word in normalize_forum_keywords(values)):
            raise ValueError("贴吧名称须为 1 到 32 个字符，且不能含空白、斜杠或冒号")
        return values

    @field_validator("browser_channel")
    @classmethod
    def validate_channel(cls, value: str) -> str:
        channel = value.strip()
        if len(channel) > 64 or _CONTROL_RE.search(value):
            raise ValueError("浏览器通道最多 64 个字符，且不能含控制字符")
        return channel


def _config_response(config: TiebaConfig) -> dict:
    return {
        "source": tieba_config_source(_CONFIG_PATH),
        "config_path": CONFIG_TIEBA_TOML.relative_to(CONFIG_DIR.parent).as_posix(),
        **{field: getattr(config, field) for field in TiebaConfigBody.model_fields},
        "forum_keywords": list(config.forum_keywords),
    }


@router.get("/tieba/config")
def get_tieba_config():
    from quickquip.app.message_pipeline import tieba_service

    try:
        config = tieba_service.reload_config(_CONFIG_PATH)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=f"贴吧配置读取失败：{exc}") from exc
    return _config_response(config)


@router.put("/tieba/config")
def update_tieba_config(body: TiebaConfigBody, request: Request):
    from quickquip.app.message_pipeline import tieba_service

    try:
        with configuration_write(_CONFIG_PATH.parent.parent / "data"):
            previous = load_tieba_config(_CONFIG_PATH)
            before = _config_response(previous)
            updated = replace(
                previous,
                **body.model_dump(exclude={"forum_keywords"}),
                forum_keyword="",
                forum_keywords=tuple(body.forum_keywords),
            )
            save_tieba_config_toml(updated, _CONFIG_PATH)
            after = _config_response(tieba_service.reload_config(_CONFIG_PATH))
            audit_logger.log(
                request,
                action="update",
                target_type="tieba_config",
                target_id=after["config_path"],
                summary_before=before,
                summary_after=after,
            )
    except ConfigurationBusy as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=f"贴吧配置保存失败：{exc}") from exc
    return after


def _validate_forum(forum: str) -> str:
    if not _FORUM_RE.match(forum):
        raise HTTPException(status_code=422, detail="invalid forum keyword")
    return forum


def _validate_tid(tid: str) -> str:
    if not _TID_RE.match(tid):
        raise HTTPException(status_code=422, detail="invalid tid")
    return tid


def _preview(text: str) -> str:
    text = text.strip()
    if len(text) <= _PREVIEW_MAX_CHARS:
        return text
    return text[:_PREVIEW_MAX_CHARS] + "…"


@router.get("/tieba/forums")
def list_forums():
    from quickquip.app.message_pipeline import tieba_service

    forums = []
    for keyword in tieba_service.list_forum_keywords():
        state = tieba_service.get_forum_state(keyword)
        if state is None:
            continue
        forums.append({
            "forum_keyword": state.forum_keyword,
            "count": len(state.threads),
            "last_sync_started_at": state.last_sync_started_at,
            "last_sync_completed_at": state.last_sync_completed_at,
            "last_sync_status": state.last_sync_status,
            "last_error": state.last_error,
            "login_required": state.login_required,
            "recent_sent_count": len(state.recent_sent_ids),
        })
    return {"forums": forums}


@router.get("/tieba/threads")
def list_threads(
    forum: str = Query(..., max_length=32),
    keyword: str | None = Query(default=None, max_length=128),
    limit: int = Query(default=30, ge=1, le=100),
    offset: int = Query(default=0, ge=0, le=10000),
):
    _validate_forum(forum)
    from quickquip.app.message_pipeline import tieba_service

    state = tieba_service.get_forum_state(forum)
    if state is None:
        return {"threads": [], "total": 0, "has_more": False}

    threads = tieba_service.list_threads([forum])
    if keyword:
        kw = keyword.strip().lower()
        threads = [
            t
            for t in threads
            if kw in t.title.lower()
            or kw in t.main_post_text.lower()
            or kw in t.author_name.lower()
        ]
    total = len(threads)
    page = threads[offset:offset + limit]
    return {
        "total": total,
        "has_more": offset + len(page) < total,
        "threads": [
            {
                "tid": t.tid,
                "title": t.title,
                "thread_url": t.thread_url,
                "forum_keyword": t.forum_keyword,
                "author_name": t.author_name,
                "preview": _preview(t.main_post_text),
                "cover_image_url": t.cover_image_url,
                "image_count": len(t.image_urls),
                "fetched_at": t.fetched_at,
                "last_seen_at": t.last_seen_at,
                "is_deleted": t.is_deleted,
                "was_sent": t.tid in state.recent_sent_ids,
            }
            for t in page
        ],
    }


@router.get("/tieba/threads/{forum}/{tid}")
def get_thread(forum: str, tid: str):
    _validate_forum(forum)
    _validate_tid(tid)
    from quickquip.app.message_pipeline import tieba_service

    state = tieba_service.get_forum_state(forum)
    if state is None:
        raise HTTPException(status_code=404, detail="forum not found")
    thread = state.threads.get(tid)
    if thread is None:
        raise HTTPException(status_code=404, detail="thread not found")
    return {
        **thread.to_dict(),
        "was_sent": tid in state.recent_sent_ids,
    }


def _is_valid_avif_ftyp(data: bytes) -> bool:
    if len(data) < 16 or data[4:8] != b"ftyp":
        return False
    box_size = int.from_bytes(data[:4], "big")
    if box_size < 16 or box_size > min(len(data), 512):
        return False
    if data[8:12] in {b"avif", b"avis"}:
        return True
    compatible = data[16:box_size]
    brands = {compatible[i:i + 4] for i in range(0, len(compatible) - 3, 4)}
    return bool(brands & {b"avif", b"avis"})


def _is_valid_image_payload(data: bytes, media_type: str) -> bool:
    head = data[:512].lstrip().lower()
    if head.startswith(_DANGEROUS_PAYLOAD_PREFIXES):
        return False
    if media_type in {"image/jpeg", "image/jpg"}:
        return data.startswith(b"\xff\xd8\xff")
    if media_type == "image/png":
        return data.startswith(b"\x89PNG\r\n\x1a\n")
    if media_type == "image/gif":
        return data.startswith((b"GIF87a", b"GIF89a"))
    if media_type == "image/webp":
        return len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    if media_type == "image/bmp":
        return data.startswith(b"BM")
    if media_type == "image/avif":
        return _is_valid_avif_ftyp(data)
    return False


@router.get("/tieba/imgproxy")
def proxy_image(url: str = Query(..., max_length=512)):
    try:
        fetched = fetch_untrusted_bytes(
            url,
            headers=_IMAGE_PROXY_HEADERS,
            allowed_domains=_ALLOWED_IMAGE_DOMAINS,
            allowed_content_types=_ALLOWED_IMAGE_CONTENT_TYPES,
            expected_statuses=(200,),
            max_redirects=0,
            max_bytes=_MAX_IMAGE_BYTES,
            timeout=_IMAGE_PROXY_TIMEOUT_SECONDS,
            wall_timeout=_IMAGE_PROXY_TIMEOUT_SECONDS,
        )
    except UnsafeRedirectError:
        raise HTTPException(status_code=422, detail="redirects are not allowed") from None
    except UnsafeUrlError as exc:
        msg = str(exc)
        if "resolution" in msg:
            raise HTTPException(status_code=422, detail="url host resolution failed") from None
        if "non-public" in msg:
            raise HTTPException(status_code=422, detail="url host not allowed") from None
        raise HTTPException(status_code=422, detail="url not allowed") from None
    except UnsupportedContentTypeError:
        raise HTTPException(status_code=415, detail="unsupported image content type") from None
    except ResponseTooLargeError:
        raise HTTPException(status_code=413, detail="image exceeds size limit") from None
    except (UpstreamStatusError, HttpNetworkError):
        raise HTTPException(status_code=502, detail="image fetch failed") from None

    data = fetched.body
    media_type = fetched.media_type
    if not data:
        raise HTTPException(status_code=502, detail="empty image response")
    if not _is_valid_image_payload(data, media_type):
        raise HTTPException(status_code=415, detail="invalid image payload")
    return Response(content=data, media_type=media_type, headers=_IMAGE_PROXY_RESPONSE_HEADERS)


_SYNC_QUEUE_MAXSIZE = 256
_active_sync_task: asyncio.Task[None] | None = None


# 同步有真实副作用（对外抓取、改写帖子池状态），必须是 POST；
# 同源校验对 GET/HEAD/OPTIONS 豁免的前提正是 GET 无副作用。
@router.post("/tieba/sync")
async def sync_tieba(request: Request, forum: str | None = Query(default=None, max_length=32)):
    global _active_sync_task
    if forum is not None:
        _validate_forum(forum)
    if _active_sync_task is not None and not _active_sync_task.done():
        raise HTTPException(status_code=409, detail="贴吧同步正在进行中，请稍后再试")

    from quickquip.app.message_pipeline import tieba_service

    session_id = str(getattr(request.state, "admin_session_id", "") or "")
    queue: asyncio.Queue[str | None] = asyncio.Queue(maxsize=_SYNC_QUEUE_MAXSIZE)

    def push(msg: str) -> None:
        try:
            queue.put_nowait(msg)
        except asyncio.QueueFull:
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
            try:
                queue.put_nowait(msg)
            except asyncio.QueueFull:
                pass

    def push_sentinel() -> None:
        while True:
            try:
                queue.put_nowait(None)
                return
            except asyncio.QueueFull:
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    continue

    async def run() -> None:
        global _active_sync_task
        try:
            await tieba_service.sync_now(force=True, forum_keyword=forum, on_progress=push)
        except Exception as exc:
            push(f"✗ 同步失败：{exc}")
        finally:
            if _active_sync_task is asyncio.current_task():
                _active_sync_task = None
            push_sentinel()

    _active_sync_task = asyncio.create_task(run())

    async def event_stream():
        while True:
            msg = await queue.get()
            if session_id and not await asyncio.to_thread(auth.is_session_active, session_id):
                yield "event: session_expired\ndata: {}\n\n"
                return
            if msg is None:
                yield "data: [done]\n\n"
                break
            yield f"data: {msg}\n\n"

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/tieba/peek")
async def peek_tieba(forum: str = Query(..., max_length=32)):
    from quickquip.tieba.errors import TiebaLoginRequiredError, TiebaServiceError
    from quickquip.app.message_pipeline import tieba_service

    _validate_forum(forum)
    try:
        thread = await tieba_service.peek_random_thread(forum)
    except TiebaLoginRequiredError as exc:
        # 登录态失效的文案由领域异常自带，可直接回显给管理员
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except TiebaServiceError as exc:
        logger.exception("tieba peek failed for forum %s", forum)
        raise HTTPException(status_code=502, detail="贴吧访问失败，请查看服务日志") from exc
    if thread is None:
        raise HTTPException(status_code=404, detail="thread not found")
    return thread.to_dict()
