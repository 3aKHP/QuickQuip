import asyncio
from dataclasses import replace
import logging
import re
import urllib.request

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from quickquip.app.web.audit import audit_logger
from quickquip.common.config_writes import ConfigurationBusy, configuration_write
from quickquip.common.paths import CONFIG_DIR, CONFIG_TIEBA_TOML
from quickquip.tieba.config import (
    TiebaConfig,
    load_tieba_config,
    normalize_forum_keywords,
    save_tieba_config_toml,
    tieba_config_source,
)

_ALLOWED_IMAGE_HOST_RE = re.compile(r"^https?://[^/]*\.baidu\.com/")
_IMAGE_PROXY_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Referer": "https://tieba.baidu.com/",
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


@router.get("/tieba/imgproxy")
def proxy_image(url: str = Query(..., max_length=512)):
    if not _ALLOWED_IMAGE_HOST_RE.match(url):
        raise HTTPException(status_code=422, detail="url not allowed")
    try:
        req = urllib.request.Request(url, headers=_IMAGE_PROXY_HEADERS)
        with urllib.request.urlopen(req, timeout=10) as resp:
            content_type = resp.headers.get("Content-Type", "image/jpeg")
            data = resp.read(5 * 1024 * 1024)  # 5 MB cap
    except Exception:
        raise HTTPException(status_code=502, detail="image fetch failed")
    return Response(content=data, media_type=content_type)


# 同步有真实副作用（对外抓取、改写帖子池状态），必须是 POST；
# 同源校验对 GET/HEAD/OPTIONS 豁免的前提正是 GET 无副作用。
@router.post("/tieba/sync")
async def sync_tieba(forum: str | None = Query(default=None, max_length=32)):
    if forum is not None:
        _validate_forum(forum)

    from quickquip.app.message_pipeline import tieba_service

    queue: asyncio.Queue[str | None] = asyncio.Queue()

    def push(msg: str) -> None:
        queue.put_nowait(msg)

    async def run() -> None:
        try:
            await tieba_service.sync_now(force=True, forum_keyword=forum, on_progress=push)
        except Exception as exc:
            push(f"✗ 同步失败：{exc}")
        finally:
            queue.put_nowait(None)

    asyncio.create_task(run())

    async def event_stream():
        while True:
            msg = await queue.get()
            if msg is None:
                yield "data: [done]\n\n"
                break
            yield f"data: {msg}\n\n"

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/tieba/peek")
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
