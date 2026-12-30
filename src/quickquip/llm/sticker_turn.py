"""当轮表情包上下文协调器（自 ``service.py`` 抽离的独立高内聚模块）。

集中承载单轮对话的表情包开关判定、Turn Envelope 候选召回、瞬态 ``media_sources``
构建（含私聊近期缓冲回溯与审核截断过滤）、审核重试重建与纯表情兼容落库文案生成，
避免将多域编排逻辑继续堆叠到 ``LLMService._generate_admitted_reply``。
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from quickquip.common.sensitive_filter import SensitiveFilter
from quickquip.llm.service_parts.scope_gate import PASSIVE_TRIGGER_KINDS
from quickquip.llm.sticker_tools import (
    COLLECT_STICKER_TOOL_NAME,
    SEND_STICKER_TOOL_NAME,
    MediaSourceEntry,
    build_media_sources,
    render_media_sources_hint,
)
from quickquip.llm.store_parts.agent_records import TriggerKind
from quickquip.stickers.config import StickersConfig

if TYPE_CHECKING:
    from quickquip.common.recent_message_buffer import RecentMessageBuffer
    from quickquip.llm.reply_chain import NormalizedTurnInput
    from quickquip.llm.reply_types import ChatTurnRequest
    from quickquip.llm.surface_plan import SurfacePlan
    from quickquip.stickers.service import StickerService

_PASSIVE_OR_SCHEDULED_TRIGGERS = PASSIVE_TRIGGER_KINDS | {TriggerKind.SCHEDULED_LLM}


@dataclass(frozen=True, slots=True)
class StickerTurnContext:
    stickers_enabled: bool
    use_public_pool: bool
    allow_send_turn: bool
    allow_collect_turn: bool
    passive_collect_forbidden: bool
    passive_send_forbidden: bool
    sticker_candidates: tuple[Any, ...]
    media_sources: dict[str, MediaSourceEntry]
    media_sources_hint: str


def build_turn_media_sources(
    *,
    allow_collect: bool,
    scope_key: str,
    request: ChatTurnRequest,
    turn: NormalizedTurnInput,
    recent_rows: list[dict[str, Any]] | None,
    buffer: RecentMessageBuffer | None,
    moderation_cutoff: Callable[[], float | None],
) -> dict[str, MediaSourceEntry]:
    """构建当轮瞬态 ``m1, m2...`` 可收藏媒体映射（含私聊近期缓冲与审核截断过滤）。"""
    if not allow_collect:
        return {}
    cutoff = moderation_cutoff()
    filtered_recent = recent_rows
    if filtered_recent is None and request.chat_type == "private" and buffer is not None:
        filtered_recent = buffer.list_recent(
            scope_key,
            limit=8,
            min_created_at_exclusive=cutoff,
            include_created_at=True,
        )
    elif filtered_recent is not None and cutoff is not None:
        filtered_recent = [
            row
            for row in filtered_recent
            if not isinstance(row.get("created_at"), (int, float))
            or row["created_at"] > cutoff
        ]
    return build_media_sources(
        current_candidates=request.media_candidates or (),
        current_image_urls=turn.image_urls,
        current_message_id=str(request.message_id or ""),
        quoted_candidates=request.quoted_media_candidates or (),
        quoted_image_urls=turn.quoted_image_urls,
        quoted_message_id=str(request.quoted_message_id or ""),
        forward_candidates=request.forward_media_candidates or (),
        forward_image_urls=turn.forward_image_urls,
        recent_messages=filtered_recent,
    )


async def prepare_sticker_turn_context(
    *,
    sticker_service: StickerService | None,
    stickers_config: StickersConfig,
    scope_key: str,
    surface_plan: SurfacePlan,
    request: ChatTurnRequest,
    turn: NormalizedTurnInput,
    retrieval_query: str,
    recent_rows: list[dict[str, Any]] | None,
    buffer: RecentMessageBuffer | None,
    moderation_cutoff: Callable[[], float | None],
    sensitive: SensitiveFilter,
) -> StickerTurnContext:
    """一次性准备当轮表情包信封候选、被动/定时限制标记与瞬态可收藏媒体映射。"""
    flags = (
        sticker_service.resolve_scope_flags(scope_key, stickers_config)
        if sticker_service is not None
        else None
    )
    stickers_enabled = bool(flags and flags.enabled)
    use_public_pool = bool(flags and flags.use_public_pool)
    is_passive_or_scheduled = request.trigger_kind in _PASSIVE_OR_SCHEDULED_TRIGGERS

    passive_collect_forbidden = bool(
        is_passive_or_scheduled
        and surface_plan.allow_tool_calls
        and COLLECT_STICKER_TOOL_NAME in surface_plan.tool_names
    )
    passive_send_forbidden = bool(
        is_passive_or_scheduled
        and not stickers_config.allow_in_passive
        and surface_plan.allow_tool_calls
        and SEND_STICKER_TOOL_NAME in surface_plan.tool_names
    )
    allow_send_turn = bool(
        stickers_enabled
        and surface_plan.allow_tool_calls
        and SEND_STICKER_TOOL_NAME in surface_plan.tool_names
        and not passive_send_forbidden
    )
    allow_collect_turn = bool(
        stickers_enabled
        and surface_plan.allow_tool_calls
        and COLLECT_STICKER_TOOL_NAME in surface_plan.tool_names
        and not passive_collect_forbidden
    )

    sticker_candidates: tuple[Any, ...] = ()
    if allow_send_turn and sticker_service is not None and flags is not None:
        recalled = await asyncio.to_thread(
            sticker_service.recall_for_envelope,
            scope_key,
            use_public_pool=flags.use_public_pool,
            query=retrieval_query,
            config=stickers_config,
        )
        sticker_candidates = tuple(recalled)

    media_sources = build_turn_media_sources(
        allow_collect=allow_collect_turn,
        scope_key=scope_key,
        request=request,
        turn=turn,
        recent_rows=recent_rows,
        buffer=buffer,
        moderation_cutoff=moderation_cutoff,
    )
    media_sources_hint = render_media_sources_hint(media_sources, sensitive=sensitive)
    return StickerTurnContext(
        stickers_enabled=stickers_enabled,
        use_public_pool=use_public_pool,
        allow_send_turn=allow_send_turn,
        allow_collect_turn=allow_collect_turn,
        passive_collect_forbidden=passive_collect_forbidden,
        passive_send_forbidden=passive_send_forbidden,
        sticker_candidates=sticker_candidates,
        media_sources=media_sources,
        media_sources_hint=media_sources_hint,
    )


def rebuild_sticker_media_after_moderation(
    sticker_turn: StickerTurnContext,
    *,
    scope_key: str,
    request: ChatTurnRequest,
    turn: NormalizedTurnInput,
    sensitive: SensitiveFilter,
) -> tuple[dict[str, MediaSourceEntry], str]:
    """审核拒收剥离【现场】重试时同步重建媒体引用，剔除被截断的近期消息媒体。"""
    media_sources = build_turn_media_sources(
        allow_collect=sticker_turn.allow_collect_turn,
        scope_key=scope_key,
        request=request,
        turn=turn,
        recent_rows=[],
        buffer=None,
        moderation_cutoff=lambda: None,
    )
    return media_sources, render_media_sources_hint(media_sources, sensitive=sensitive)


def resolve_sticker_only_compat_text(
    *,
    reply_text: str,
    outbound_images: Sequence[Any],
    outbound_stickers: Sequence[Any],
) -> str:
    """纯表情回复无正文无生图时生成非原生回放兼容落库文案（外发气泡仍为空正文）。"""
    if not reply_text and not outbound_images and outbound_stickers:
        return f"[发送表情：{outbound_stickers[0].display_label}]"
    return ""


__all__ = [
    "StickerTurnContext",
    "build_turn_media_sources",
    "prepare_sticker_turn_context",
    "rebuild_sticker_media_after_moderation",
    "resolve_sticker_only_compat_text",
]
