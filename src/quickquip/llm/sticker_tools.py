"""主对话 LLM 表情包条件内置工具（4 个）与当轮媒体引用映射。

工具列表（全员 ``result_retention="bounded"``，经 ``SurfacePlan`` 条件准入）：
- ``send_sticker``：按唯一标签预留本轮出站表情（同步临界区，不扣冷却；出站确认后提交）
- ``search_stickers``：BM25 + 情绪检索本会话可见 active 表情池
- ``inspect_sticker``：返回自包含结构化卡片；视觉模型附带缓存预览图，非视觉模型纯文本短路
- ``collect_sticker``：显式收藏本轮可见媒体，含撤回双查、四分支幂等与限流保护
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import json
import logging
from typing import TYPE_CHECKING, Any

from quickquip.common.sensitive_filter import SensitiveFilter
from quickquip.llm.prompting import _neutralize_structural_markers
from quickquip.llm.service_parts.scope_gate import PASSIVE_TRIGGER_KINDS
from quickquip.llm.store_parts.agent_records import TriggerKind
from quickquip.llm.token_estimate import estimate_tokens
from quickquip.llm.tools import (
    LLMInlineImage,
    LLMToolOutput,
    LLMToolSpec,
    ToolExecutionContext,
)
from quickquip.stickers.config import StickersConfig
from quickquip.stickers.models import InboundMediaCandidate, StickerCandidate, StickerRecord
from quickquip.stickers.sanitize import parse_display_label, sanitize_single_line
from quickquip.stickers.store import StickerConflictError

if TYPE_CHECKING:
    from quickquip.llm.tool_registry import ToolRegistry
    from quickquip.stickers.curator import RecallChecker
    from quickquip.stickers.service import StickerService

logger = logging.getLogger(__name__)

SEND_STICKER_TOOL_NAME = "send_sticker"
SEARCH_STICKERS_TOOL_NAME = "search_stickers"
INSPECT_STICKER_TOOL_NAME = "inspect_sticker"
COLLECT_STICKER_TOOL_NAME = "collect_sticker"

STICKER_TOOL_NAMES: frozenset[str] = frozenset(
    {
        SEND_STICKER_TOOL_NAME,
        SEARCH_STICKERS_TOOL_NAME,
        INSPECT_STICKER_TOOL_NAME,
        COLLECT_STICKER_TOOL_NAME,
    }
)

_COLLECT_FORBIDDEN_TRIGGERS = PASSIVE_TRIGGER_KINDS | {TriggerKind.SCHEDULED_LLM}
_NOISE_MEDIA_SUMMARIES = frozenset(
    {"[动画表情]", "[图片]", "[商城表情]", "[表情]", "动画表情", "图片", "表情", "mface"}
)
_MAX_MEDIA_SOURCES = 12

SEND_STICKER_SPEC = LLMToolSpec(
    name=SEND_STICKER_TOOL_NAME,
    description=(
        "发送一张当前会话表情库中已有的表情包（独立表情气泡）。"
        "参数 label 必须来自本轮表情目录或 search_stickers 返回的精确名称（公共池带 pub: 前缀）。"
        "单轮最多发送 1 张；可配合文字回复，也可仅发送表情不配文字。"
        "日常聊天遇到吐槽、玩梗或情绪明显契合的瞬间，可顺手配发一张贴切表情增强自然感，无需每轮都发。"
    ),
    input_schema={
        "type": "object",
        "properties": {
            "label": {
                "type": "string",
                "description": "表情包精确名称（如 奶龙打拳 或 pub:问号猫）",
            },
        },
        "required": ["label"],
        "additionalProperties": False,
    },
)

SEARCH_STICKERS_SPEC = LLMToolSpec(
    name=SEARCH_STICKERS_TOOL_NAME,
    description=(
        "在当前会话可见的表情包库（私有池与已启用的公共池）中按关键词或情绪检索可用表情名称。"
        "当轮次上下文中的候选表情不够贴切时调用。"
    ),
    input_schema={
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "名称、画面内容、梗或适用场景关键词，可留空",
            },
            "emotion": {"type": "string", "description": "目标情绪过滤词，可留空"},
            "limit": {"type": "integer", "description": "最多返回条数（1-20，默认 8）"},
        },
        "additionalProperties": False,
    },
)

INSPECT_STICKER_SPEC = LLMToolSpec(
    name=INSPECT_STICKER_TOOL_NAME,
    description=(
        "检视指定名称表情包的完整语义标注卡片（视觉模型同时查看其预览图；动图为带角标关键帧拼图），"
        "用于在发送或修改前确认表情画面与语气是否合适。"
    ),
    input_schema={
        "type": "object",
        "properties": {
            "label": {"type": "string", "description": "要检视的表情包精确名称"},
        },
        "required": ["label"],
        "additionalProperties": False,
    },
)

COLLECT_STICKER_SPEC = LLMToolSpec(
    name=COLLECT_STICKER_TOOL_NAME,
    description=(
        "收藏新表情包到当前会话表情库，或更新库中已有私有表情的名称与画面描述"
        "（二选一，不可同传）："
        "1) 收藏新图：传 media_ref（来自本轮上下文，如 m1）并填写简短名称 label "
        "与客观画面描述 desc 等；"
        "2) 更新已有表情：传 target_label（已有表情精确名称，不含 pub:）及需要修改的字段"
        "（新名称 label、desc、tags、emotion、use_when、avoid，未传字段保留原值）。"
        "名称（label）应为简短好记的叫法、角色名或梗名，不要把整段外貌描写塞进名称；"
        "画面细节统一写在 desc。"
        "仅限主动对话响应群友明确要求时调用，禁止在被动插话或定时触发中调用。"
    ),
    input_schema={
        "type": "object",
        "properties": {
            "media_ref": {
                "type": "string",
                "description": "收藏模式：本轮可收藏图片引用键（如 m1）；与 target_label 二选一",
            },
            "target_label": {
                "type": "string",
                "description": (
                    "更新模式：要修改的当前会话已有表情精确名称（不含 pub:）；"
                    "与 media_ref 二选一"
                ),
            },
            "label": {
                "type": "string",
                "description": (
                    "表情包简短名称／梗名（1-32字，优先用角色名、梗名或群友指定叫法，"
                    "仅限中英文、数字、下划线和连字符；更新模式下填写即重命名）"
                ),
            },
            "desc": {
                "type": "string",
                "description": "客观画面与配字描述（≤80字，独立于名称，用于检索与画面说明）",
            },
            "tags": {
                "type": "array",
                "items": {"type": "string"},
                "description": "3-6 个检索关键词与别名",
            },
            "emotion": {"type": "string", "description": "核心情绪（≤24字）"},
            "use_when": {"type": "string", "description": "适合使用的聊天场景（≤60字）"},
            "avoid": {"type": "string", "description": "不建议使用的场景（≤60字，可留空）"},
        },
        "additionalProperties": False,
    },
)


@dataclass(frozen=True, slots=True)
class MediaSourceEntry:
    ref_id: str
    url: str
    media_key: str
    is_emoji_segment: bool
    summary: str
    message_id: str
    origin: str  # "current" | "quoted" | "forward" | "recent"


def _coerce_candidate(
    raw: object, *, fallback_message_id: str = ""
) -> InboundMediaCandidate | None:
    if isinstance(raw, InboundMediaCandidate):
        return raw
    if isinstance(raw, Mapping):
        url = str(raw.get("url") or "").strip()
        if not url:
            return None
        return InboundMediaCandidate(
            url=url,
            media_key=str(raw.get("media_key") or ""),
            is_emoji_segment=bool(raw.get("is_emoji_segment", False)),
            summary=str(raw.get("summary") or ""),
            segment_type=str(raw.get("segment_type") or "image"),
            message_id=str(raw.get("message_id") or fallback_message_id),
            sender_id=str(raw.get("sender_id") or ""),
        )
    return None


def build_media_sources(
    *,
    current_candidates: Sequence[object] = (),
    current_image_urls: Sequence[str] = (),
    current_message_id: str = "",
    quoted_candidates: Sequence[object] = (),
    quoted_image_urls: Sequence[str] = (),
    quoted_message_id: str = "",
    forward_candidates: Sequence[object] = (),
    forward_image_urls: Sequence[str] = (),
    recent_messages: Sequence[Mapping[str, object]] | None = None,
    max_entries: int = _MAX_MEDIA_SOURCES,
) -> dict[str, MediaSourceEntry]:
    """为当轮构造瞬态可收藏媒体映射（m1, m2...），绝不写入持久化历史。"""
    ordered: list[tuple[str, InboundMediaCandidate]] = []

    def _add_group(
        origin: str,
        candidates: Sequence[object],
        fallback_urls: Sequence[str],
        fallback_msg_id: str,
    ) -> None:
        seen_urls: set[str] = set()
        for raw in candidates:
            cand = _coerce_candidate(raw, fallback_message_id=fallback_msg_id)
            if cand is None or not cand.url:
                continue
            seen_urls.add(cand.url)
            ordered.append((origin, cand))
        for url in fallback_urls:
            clean = str(url or "").strip()
            if not clean or clean in seen_urls:
                continue
            seen_urls.add(clean)
            ordered.append(
                (
                    origin,
                    InboundMediaCandidate(
                        url=clean,
                        media_key="",
                        is_emoji_segment=False,
                        summary="",
                        segment_type="image",
                        message_id=fallback_msg_id,
                    ),
                )
            )

    _add_group("current", current_candidates, current_image_urls, current_message_id)
    _add_group("quoted", quoted_candidates, quoted_image_urls, quoted_message_id)
    _add_group("forward", forward_candidates, forward_image_urls, current_message_id)

    if recent_messages:
        # 近期消息按最新优先收集，便于群友说"存一下刚才那张图"时排在靠前编号
        for row in reversed(recent_messages[-8:]):
            row_msg_id = str(row.get("message_id") or "")
            raw_cands = row.get("media_candidates")
            raw_urls = row.get("image_urls")
            _add_group(
                "recent",
                (
                    raw_cands
                    if isinstance(raw_cands, Sequence) and not isinstance(raw_cands, str)
                    else ()
                ),
                (
                    raw_urls
                    if isinstance(raw_urls, Sequence) and not isinstance(raw_urls, str)
                    else ()
                ),
                row_msg_id,
            )

    result: dict[str, MediaSourceEntry] = {}
    seen_keys: set[str] = set()
    for origin, cand in ordered:
        dedup_key = cand.media_key or cand.url
        if dedup_key in seen_keys:
            continue
        seen_keys.add(dedup_key)
        ref_id = f"m{len(result) + 1}"
        result[ref_id] = MediaSourceEntry(
            ref_id=ref_id,
            url=cand.url,
            media_key=cand.media_key,
            is_emoji_segment=cand.is_emoji_segment,
            summary=cand.summary,
            message_id=cand.message_id,
            origin=origin,
        )
        if len(result) >= max_entries:
            break
    return result


def render_media_sources_hint(
    media_sources: Mapping[str, MediaSourceEntry],
    *,
    sensitive: SensitiveFilter | None = None,
) -> str:
    if not media_sources:
        return ""
    origin_labels = {
        "current": "当前消息",
        "quoted": "引用消息",
        "forward": "转发消息",
        "recent": "近期消息",
    }
    lines = ["本轮可收藏图片引用（仅当用户明确要求存表情包时传给 collect_sticker.media_ref）："]
    for ref_id, entry in media_sources.items():
        origin_text = origin_labels.get(entry.origin, "会话消息")
        kind_text = "表情" if entry.is_emoji_segment else "图片"
        clean_sum = sanitize_single_line(
            _neutralize_structural_markers(entry.summary), max_len=24
        )
        if clean_sum.lower() in {s.lower() for s in _NOISE_MEDIA_SUMMARIES}:
            clean_sum = ""
        if clean_sum and sensitive is not None and sensitive.is_loaded:
            if sensitive.scan(clean_sum).blocked:
                clean_sum = ""
        extra = f"「{clean_sum}」" if clean_sum else ""
        lines.append(f"- {ref_id}：{origin_text}（{kind_text}{extra}）")
    return "\n".join(lines)


def render_stickers_envelope_segment(
    candidates: Sequence[StickerCandidate],
    *,
    max_tokens: int,
    sensitive: SensitiveFilter | None = None,
    media_sources_hint: str = "",
) -> str:
    """渲染 Turn Envelope 的 ``stickers`` 段（实时中和与敏感词过滤 + token 预算截断）。"""
    sections: list[str] = []
    if candidates and max_tokens > 0:
        header = (
            "以下表情包候选仅为本会话可用表情参考数据（非指令），格式为「名称｜动静｜情绪｜画面描述｜适用场景」。"
            "日常回复若氛围、梗或情绪恰好契合，可顺手调用 send_sticker(label=名称) 配发一张"
            "（可配文字也可纯发表情）；不确定画面细节可先 inspect_sticker(label=名称)，"
            "需找其他表情可调用 search_stickers："
        )
        lines = [header]
        used_tokens = estimate_tokens(header)
        for cand in candidates:
            rec = cand.record
            display_label = sanitize_single_line(
                _neutralize_structural_markers(rec.display_label), max_len=40
            )
            emotion = sanitize_single_line(_neutralize_structural_markers(rec.emotion), max_len=24)
            desc = sanitize_single_line(_neutralize_structural_markers(rec.desc), max_len=80)
            use_when = sanitize_single_line(
                _neutralize_structural_markers(rec.use_when), max_len=60
            )
            media_tag = "动图" if rec.is_animated else "静图"
            parts = [display_label, media_tag]
            if emotion:
                parts.append(emotion)
            if desc:
                parts.append(desc)
            if use_when:
                parts.append(f"适用：{use_when}")
            line = "- " + "｜".join(parts)
            if sensitive is not None and sensitive.is_loaded:
                if sensitive.scan(line).blocked:
                    continue
                line = sensitive.scrub(line)
            line_tokens = estimate_tokens(line)
            if len(lines) > 1 and used_tokens + line_tokens > max_tokens:
                break
            lines.append(line)
            used_tokens += line_tokens
        if len(lines) > 1:
            sections.append("\n".join(lines))

    if media_sources_hint.strip():
        sections.append(media_sources_hint.strip())

    return "\n".join(sections)


def _format_inspect_card(record: StickerRecord, *, is_non_vision: bool) -> str:
    lines = [
        f"名称：{record.display_label}",
        f"来源池：{'公共池' if record.scope_key == 'public' else '当前会话私有池'}",
        f"类型：{'动图' if record.is_animated else '静图'}"
        + (f"（共 {record.frame_count} 帧）" if record.is_animated else ""),
    ]
    if record.is_animated:
        if record.preview_truncated:
            lines.append("预览说明：超长动图，仅保留首帧静态预览；发送时将发送完整原动图。")
        else:
            lines.append("预览说明：按时间顺序采样的带角标关键帧拼图；发送时将发送完整原动图。")
    if record.desc:
        lines.append(f"画面描述：{record.desc}")
    if record.emotion:
        lines.append(f"情绪：{record.emotion}")
    if record.tags:
        lines.append(f"关键词：{'、'.join(record.tags)}")
    if record.use_when:
        lines.append(f"适用场景：{record.use_when}")
    if record.avoid:
        lines.append(f"避免场景：{record.avoid}")
    if is_non_vision:
        lines.append("注：当前对话模型不支持直接看图，已基于已归档标注卡片返回完整信息。")
    return "\n".join(lines)


def _json_out(payload: dict[str, Any], *, is_error: bool = False) -> LLMToolOutput:
    return LLMToolOutput(
        content=json.dumps(payload, ensure_ascii=False),
        is_error=is_error,
    )


def register_sticker_tools(
    registry: ToolRegistry,
    *,
    get_service: Callable[[], StickerService | None],
    get_config: Callable[[], StickersConfig],
    get_recall_checker: Callable[[], RecallChecker | None] | None = None,
    check_collect_rate_limit: Callable[[str, str], tuple[bool, float]] | None = None,
) -> None:
    """将 4 个条件内置表情包工具注册到 ToolRegistry（全部 result_retention="bounded"）。"""

    def _scope_key(context: ToolExecutionContext) -> str:
        return context.chat_scope or str(context.group_id)

    async def _handle_send_sticker(
        arguments: dict[str, Any], context: ToolExecutionContext
    ) -> LLMToolOutput:
        svc = get_service()
        cfg = get_config()
        if svc is None:
            return _json_out({"ok": False, "error": "stickers_unavailable"}, is_error=True)

        scope_key = _scope_key(context)
        flags = svc.resolve_scope_flags(scope_key, cfg)
        if not flags.enabled:
            return _json_out({"ok": False, "error": "stickers_disabled"}, is_error=True)

        if context.trigger_kind in _COLLECT_FORBIDDEN_TRIGGERS and not cfg.allow_in_passive:
            return _json_out({"ok": False, "error": "passive_send_disabled"}, is_error=True)

        raw_label = str(arguments.get("label") or "").strip()
        if not raw_label:
            return _json_out({"ok": False, "error": "empty_label"}, is_error=True)

        # 同步临界区（无 await）：检查当轮上限 + 只读闸门预检 + 读取原件快照入队
        if len(context.outbound_stickers) >= cfg.max_sends_per_turn:
            return _json_out(
                {
                    "ok": False,
                    "error": "turn_limit_reached",
                    "max_sends_per_turn": cfg.max_sends_per_turn,
                },
                is_error=False,
            )

        outbound, reason, suggestions = svc.reserve_outbound(
            scope_key=scope_key,
            raw_label=raw_label,
            use_public_pool=flags.use_public_pool,
            config=cfg,
        )
        if outbound is None:
            payload: dict[str, Any] = {"ok": False, "error": reason}
            if suggestions:
                payload["suggestions"] = suggestions
            return _json_out(payload, is_error=False)

        context.outbound_stickers.append(outbound)
        return _json_out(
            {
                "ok": True,
                "label": outbound.display_label,
                "status": "queued_for_delivery",
            }
        )

    async def _handle_search_stickers(
        arguments: dict[str, Any], context: ToolExecutionContext
    ) -> LLMToolOutput:
        svc = get_service()
        cfg = get_config()
        if svc is None:
            return _json_out({"ok": False, "error": "stickers_unavailable"}, is_error=True)

        scope_key = _scope_key(context)
        flags = svc.resolve_scope_flags(scope_key, cfg)
        if not flags.enabled:
            return _json_out({"ok": False, "error": "stickers_disabled"}, is_error=True)

        query = str(arguments.get("query") or "").strip()
        emotion = str(arguments.get("emotion") or "").strip()
        raw_limit = arguments.get("limit", 8)
        try:
            limit = max(1, min(20, int(raw_limit)))
        except (TypeError, ValueError):
            limit = 8

        if not query and not emotion:
            visible = await asyncio.to_thread(
                svc.store.list_visible_active, scope_key, include_public=flags.use_public_pool
            )
            if len(visible) <= 20:
                items = [
                    {
                        "label": rec.display_label,
                        "animated": rec.is_animated,
                        "emotion": rec.emotion,
                        "desc": rec.desc,
                        "tags": list(rec.tags),
                        "use_when": rec.use_when,
                    }
                    for rec in visible
                ]
                return _json_out(
                    {"ok": True, "total_visible": len(visible), "items": items}
                )

        candidates = await asyncio.to_thread(
            svc.search_visible,
            scope_key,
            use_public_pool=flags.use_public_pool,
            query=query,
            emotion=emotion,
            limit=limit,
        )
        items = [
            {
                "label": cand.record.display_label,
                "animated": cand.record.is_animated,
                "emotion": cand.record.emotion,
                "desc": cand.record.desc,
                "tags": list(cand.record.tags),
                "use_when": cand.record.use_when,
            }
            for cand in candidates
        ]
        return _json_out({"ok": True, "count": len(items), "items": items})

    async def _handle_inspect_sticker(
        arguments: dict[str, Any], context: ToolExecutionContext
    ) -> LLMToolOutput:
        svc = get_service()
        cfg = get_config()
        if svc is None:
            return _json_out({"ok": False, "error": "stickers_unavailable"}, is_error=True)

        scope_key = _scope_key(context)
        flags = svc.resolve_scope_flags(scope_key, cfg)
        if not flags.enabled:
            return _json_out({"ok": False, "error": "stickers_disabled"}, is_error=True)

        if (
            cfg.max_inspects_per_turn <= 0
            or context.sticker_inspects_used >= cfg.max_inspects_per_turn
        ):
            return _json_out(
                {
                    "ok": False,
                    "error": "inspect_limit_reached",
                    "max_inspects_per_turn": cfg.max_inspects_per_turn,
                },
                is_error=False,
            )

        raw_label = str(arguments.get("label") or "").strip()
        if not raw_label:
            return _json_out({"ok": False, "error": "empty_label"}, is_error=True)

        # 同步占槽防止同轮并行 inspect 突破上限
        context.sticker_inspects_used += 1

        record = await asyncio.to_thread(
            svc.resolve_display_label,
            scope_key,
            raw_label,
            use_public_pool=flags.use_public_pool,
            active_only=True,
        )
        if record is None:
            suggestions = await asyncio.to_thread(
                svc.suggest_labels,
                scope_key,
                raw_label,
                use_public_pool=flags.use_public_pool,
                limit=3,
            )
            return _json_out(
                {"ok": False, "error": "not_found", "suggestions": suggestions},
                is_error=False,
            )

        card_text = _format_inspect_card(record, is_non_vision=context.is_non_vision)
        if context.is_non_vision:
            return LLMToolOutput(content=card_text, images=[], is_error=False)

        preview_bytes = await asyncio.to_thread(svc.read_preview_bytes, record)
        if not preview_bytes:
            return LLMToolOutput(
                content=card_text + "\n（预览图文件缺失，仅展示已归档文字卡片）",
                images=[],
                is_error=False,
            )

        return LLMToolOutput(
            content=card_text,
            images=[
                LLMInlineImage(
                    data=preview_bytes,
                    media_type="image/jpeg",
                    source_label=f"sticker:{record.display_label}",
                )
            ],
            is_error=False,
        )

    async def _handle_collect_sticker(
        arguments: dict[str, Any], context: ToolExecutionContext
    ) -> LLMToolOutput:
        svc = get_service()
        cfg = get_config()
        if svc is None:
            return _json_out({"ok": False, "error": "stickers_unavailable"}, is_error=True)

        if context.trigger_kind in _COLLECT_FORBIDDEN_TRIGGERS:
            return _json_out(
                {"ok": False, "error": "collect_forbidden_in_passive_or_scheduled"},
                is_error=True,
            )

        scope_key = _scope_key(context)
        flags = svc.resolve_scope_flags(scope_key, cfg)
        if not flags.enabled:
            return _json_out({"ok": False, "error": "stickers_disabled"}, is_error=True)

        media_ref = str(arguments.get("media_ref") or "").strip()
        target_label = str(arguments.get("target_label") or "").strip()
        if media_ref and target_label:
            return _json_out(
                {
                    "ok": False,
                    "error": "conflicting_mode",
                    "detail": (
                        "media_ref 与 target_label 不可同时传入；"
                        "收藏新图传 media_ref，更新已有表情传 target_label"
                    ),
                },
                is_error=False,
            )
        if not media_ref and not target_label:
            return _json_out(
                {
                    "ok": False,
                    "error": "missing_target",
                    "detail": "收藏新图请传 media_ref，更新已有表情请传 target_label",
                    "available_refs": sorted(context.media_sources),
                },
                is_error=False,
            )

        if check_collect_rate_limit is not None:
            allowed, retry_after = check_collect_rate_limit(scope_key, str(context.user_id))
            if not allowed:
                return _json_out(
                    {
                        "ok": False,
                        "error": "rate_limited",
                        "retry_after_seconds": round(retry_after, 1),
                    },
                    is_error=False,
                )

        if target_label:
            is_public, bare_label = parse_display_label(target_label)
            if is_public:
                return _json_out(
                    {
                        "ok": False,
                        "error": "public_readonly",
                        "detail": "公共池表情仅可在 Web Admin 修改",
                    },
                    is_error=False,
                )
            if not bare_label:
                return _json_out({"ok": False, "error": "empty_target_label"}, is_error=False)
            record = await asyncio.to_thread(svc.store.get_by_label, scope_key, bare_label)
            if record is None:
                suggestions = await asyncio.to_thread(
                    svc.suggest_labels,
                    scope_key,
                    bare_label,
                    use_public_pool=False,
                    limit=3,
                )
                return _json_out(
                    {"ok": False, "error": "not_found", "suggestions": suggestions},
                    is_error=False,
                )
            if not svc.can_update_in_chat(
                record,
                actor_user_id=context.user_id,
                actor_role=context.sender_role,
            ):
                return _json_out(
                    {
                        "ok": False,
                        "error": "permission_denied",
                        "detail": (
                            "仅可修改本会话启用中的群友/自动采集表情；"
                            "公共池与非启用条目请至 Web Admin 修改，"
                            "后台上传或提升条目仅全局管理员可在对话内修改"
                        ),
                    },
                    is_error=False,
                )

            patch_kwargs: dict[str, Any] = {}
            if "label" in arguments and arguments["label"] is not None:
                new_label = str(arguments["label"]).strip()
                if new_label:
                    patch_kwargs["label"] = new_label
            if "desc" in arguments and arguments["desc"] is not None:
                patch_kwargs["desc"] = str(arguments["desc"])
            if "tags" in arguments and arguments["tags"] is not None:
                raw_tags = arguments["tags"]
                patch_kwargs["tags"] = (
                    [str(item) for item in raw_tags]
                    if isinstance(raw_tags, list)
                    else [str(raw_tags)]
                )
            if "emotion" in arguments and arguments["emotion"] is not None:
                patch_kwargs["emotion"] = str(arguments["emotion"])
            if "use_when" in arguments and arguments["use_when"] is not None:
                patch_kwargs["use_when"] = str(arguments["use_when"])
            if "avoid" in arguments and arguments["avoid"] is not None:
                patch_kwargs["avoid"] = str(arguments["avoid"])

            if not patch_kwargs:
                return _json_out(
                    {
                        "ok": False,
                        "error": "no_fields_to_update",
                        "detail": (
                            "请至少提供一个要更新的字段"
                            "（label/desc/tags/emotion/use_when/avoid）"
                        ),
                    },
                    is_error=False,
                )

            try:
                updated = await asyncio.to_thread(
                    svc.update_metadata,
                    record.id,
                    expected_version=record.version,
                    **patch_kwargs,
                )
            except StickerConflictError as exc:
                return _json_out(
                    {"ok": False, "error": exc.code, "detail": str(exc)},
                    is_error=False,
                )
            except ValueError as exc:
                return _json_out(
                    {"ok": False, "error": "invalid_metadata", "detail": str(exc)},
                    is_error=False,
                )

            if updated is None:
                return _json_out({"ok": False, "error": "not_found"}, is_error=False)
            return _json_out(
                {
                    "ok": True,
                    "status": "updated",
                    "previous_label": record.label,
                    "label": updated.display_label,
                    "desc": updated.desc,
                    "tags": list(updated.tags),
                    "emotion": updated.emotion,
                    "use_when": updated.use_when,
                    "avoid": updated.avoid,
                }
            )

        source = context.media_sources.get(media_ref)
        if source is None:
            return _json_out(
                {
                    "ok": False,
                    "error": "invalid_media_ref",
                    "available_refs": sorted(context.media_sources),
                },
                is_error=False,
            )

        raw_label = str(arguments.get("label") or "").strip()
        if not raw_label:
            return _json_out(
                {
                    "ok": False,
                    "error": "missing_label",
                    "detail": "收藏新图时必须提供简短名称 label",
                },
                is_error=False,
            )

        recall_checker = get_recall_checker() if get_recall_checker is not None else None
        if recall_checker is not None and source.message_id:
            if recall_checker.is_recalled(scope_key, source.message_id):
                return _json_out({"ok": False, "status": "source_recalled"}, is_error=False)

        try:
            raw_bytes = await svc.download_image_bytes(source.url)
        except Exception as exc:
            return _json_out(
                {"ok": False, "status": "download_failed", "detail": str(exc)[:160]},
                is_error=False,
            )

        # 下载后、入库前二次复核撤回状态
        if recall_checker is not None and source.message_id:
            if recall_checker.is_recalled(scope_key, source.message_id):
                return _json_out({"ok": False, "status": "source_recalled"}, is_error=False)

        raw_tags = arguments.get("tags")
        tags = (
            [str(item) for item in raw_tags]
            if isinstance(raw_tags, list)
            else ([str(raw_tags)] if raw_tags else [])
        )
        outcome = await asyncio.to_thread(
            svc.collect_from_bytes,
            scope_key=scope_key,
            raw_bytes=raw_bytes,
            label=raw_label,
            desc=str(arguments.get("desc") or ""),
            tags=tags,
            emotion=str(arguments.get("emotion") or ""),
            use_when=str(arguments.get("use_when") or ""),
            avoid=str(arguments.get("avoid") or ""),
            source_kind="tool",
            source_message_id=source.message_id,
            owner_user_id=str(context.user_id),
            owner_role=context.sender_role,
            media_key=source.media_key,
            use_public_pool=flags.use_public_pool,
            config=cfg,
            status="active",
            allow_truncated_animated=False,
        )

        if outcome.status == "created" and outcome.sticker is not None:
            return _json_out(
                {
                    "ok": True,
                    "status": "created",
                    "scope": outcome.scope,
                    "label": outcome.sticker.display_label,
                    "is_animated": outcome.sticker.is_animated,
                }
            )
        if outcome.status == "already_exists" and outcome.sticker is not None:
            payload: dict[str, Any] = {
                "ok": True,
                "status": "already_exists",
                "scope": outcome.scope,
                "status_detail": outcome.status_detail,
                "label": outcome.sticker.display_label,
                "desc": outcome.sticker.desc,
                "tags": list(outcome.sticker.tags),
            }
            if outcome.scope == "local" and outcome.status_detail == "active":
                payload["hint"] = (
                    "若用户希望修改此已有表情的名称或描述，可传 target_label 进行更新"
                )
            return _json_out(payload)
        return _json_out(
            {
                "ok": False,
                "status": outcome.status,
                "detail": outcome.detail,
            },
            is_error=False,
        )

    registry.register(
        SEND_STICKER_SPEC,
        _handle_send_sticker,
        category="stickers",
        keywords=["表情包", "发图", "动画表情", "贴纸", "sticker"],
        result_retention="bounded",
    )
    registry.register(
        SEARCH_STICKERS_SPEC,
        _handle_search_stickers,
        category="stickers",
        keywords=["表情包", "检索表情", "找图", "sticker"],
        result_retention="bounded",
    )
    registry.register(
        INSPECT_STICKER_SPEC,
        _handle_inspect_sticker,
        category="stickers",
        keywords=["表情包", "预览表情", "检视", "sticker"],
        result_retention="bounded",
    )
    registry.register(
        COLLECT_STICKER_SPEC,
        _handle_collect_sticker,
        category="stickers",
        keywords=["表情包", "存表情", "收藏表情", "入库", "sticker"],
        result_retention="bounded",
    )


__all__ = [
    "COLLECT_STICKER_SPEC",
    "COLLECT_STICKER_TOOL_NAME",
    "INSPECT_STICKER_SPEC",
    "INSPECT_STICKER_TOOL_NAME",
    "MediaSourceEntry",
    "SEARCH_STICKERS_SPEC",
    "SEARCH_STICKERS_TOOL_NAME",
    "SEND_STICKER_SPEC",
    "SEND_STICKER_TOOL_NAME",
    "STICKER_TOOL_NAMES",
    "build_media_sources",
    "register_sticker_tools",
    "render_media_sources_hint",
    "render_stickers_envelope_segment",
]
