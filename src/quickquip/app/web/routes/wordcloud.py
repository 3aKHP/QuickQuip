import asyncio
import base64
import logging
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Query

from quickquip.chat.config import BEIJING_TIMEZONE
from quickquip.chat.wordcloud import (
    WORDCLOUD_MIN_WORDS,
    WORDCLOUD_STOPWORDS,
    build_word_frequencies,
    render_wordcloud_bytes,
)

router = APIRouter()
logger = logging.getLogger(__name__)

_LOCAL_TZ = ZoneInfo(BEIJING_TIMEZONE)
_GROUP_RE = re.compile(r"^\d{5,12}$")
_WINDOWS = {"today", "week", "month", "year"}


def _validate_group(group: str) -> None:
    if not _GROUP_RE.match(group):
        raise HTTPException(status_code=422, detail="group must be 5-12 digits")


def _time_window(window: str, now: datetime) -> tuple[float, float]:
    end_ts = now.timestamp()
    if window == "week":
        start_ts = (now - timedelta(days=7)).timestamp()
    elif window == "month":
        start_ts = (now - timedelta(days=30)).timestamp()
    elif window == "year":
        start_ts = (now - timedelta(days=365)).timestamp()
    else:
        start_ts = now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    return start_ts, end_ts


@router.get("/wordcloud/groups")
def list_wordcloud_groups():
    from quickquip.app.message_pipeline import chat_archive

    rows = chat_archive.list_groups()
    groups = [
        {
            "group_id": row["group_id"],
            "days": row["days"],
            "total_bytes": row["total_bytes"],
            "latest_mtime": int(row["latest_ts"]),
        }
        for row in rows
    ]
    groups.sort(key=lambda g: g["latest_mtime"], reverse=True)
    return {"groups": groups}


@router.get("/wordcloud/render")
async def render_wordcloud(
    group: str = Query(..., min_length=5, max_length=12),
    window: str = Query(default="today"),
    top_k: int = Query(default=50, ge=1, le=200),
):
    _validate_group(group)
    if window not in _WINDOWS:
        raise HTTPException(status_code=422, detail=f"window must be one of {sorted(_WINDOWS)}")

    now = datetime.now(tz=_LOCAL_TZ)
    start_ts, end_ts = _time_window(window, now)

    from quickquip.app.message_pipeline import chat_archive
    from quickquip.chat.period_serializer import bot_user_ids_from_env
    from quickquip.common.paths import LLM_DB_PATH
    from quickquip.llm.config_document import compile_published_document
    from quickquip.llm.config_service import get_config_service
    from quickquip.llm.store import LLMStore

    include_recalled = True
    try:
        override = (
            LLMStore(LLM_DB_PATH).get_group_recalled_visibility_flag(group)
            if LLM_DB_PATH.exists()
            else None
        )
        if override is not None:
            include_recalled = override
        else:
            service = get_config_service()
            published = service.read("published")
            cfg = compile_published_document(
                published["document"],
                config_dir=service.config_dir,
                revision=published["revision"],
            )
            include_recalled = bool(cfg.group_history.recalled_visible_to_llm)
    except Exception:
        include_recalled = True

    # 词云口径剔除 bot 自身发言（bot 生成文本会污染热词）
    messages = chat_archive.read_window(
        group,
        start_ts,
        end_ts,
        exclude_user_ids=bot_user_ids_from_env(),
        include_recalled=include_recalled,
    )
    if not messages:
        raise HTTPException(status_code=404, detail="窗口内无消息记录")

    try:
        freq = await asyncio.to_thread(build_word_frequencies, messages, WORDCLOUD_STOPWORDS)
    except Exception:
        logger.exception("wordcloud: build_word_frequencies failed for group %s", group)
        raise HTTPException(status_code=500, detail="词频统计失败，请查看服务日志")

    word_count = sum(freq.values())
    if word_count < WORDCLOUD_MIN_WORDS:
        raise HTTPException(
            status_code=422,
            detail=f"有效词汇不足（{word_count} < {WORDCLOUD_MIN_WORDS}），无法生成词云",
        )

    try:
        png_bytes = await asyncio.to_thread(render_wordcloud_bytes, freq)
    except FileNotFoundError:
        logger.exception("wordcloud: render failed for group %s", group)
        raise HTTPException(status_code=500, detail="渲染失败：字体文件缺失，请查看服务日志")
    except Exception:
        logger.exception("wordcloud: render failed for group %s", group)
        raise HTTPException(status_code=500, detail="渲染失败，请查看服务日志")

    top_words = sorted(freq.items(), key=lambda kv: kv[1], reverse=True)[:top_k]
    return {
        "image_base64": base64.b64encode(png_bytes).decode("ascii"),
        "message_count": len(messages),
        "word_count": word_count,
        "unique_words": len(freq),
        "top_words": [{"word": w, "count": c} for w, c in top_words],
        "window": window,
        "group": group,
    }
