from __future__ import annotations

from quickquip.llm.epoch import create_epoch_id
from quickquip.llm.session import create_session_identity

import logging
from dataclasses import replace

from quickquip.chat.archive import format_archive_message_text
from quickquip.chat.daily_briefing import DailyBriefingContext
from quickquip.common.sensitive_filter import get_filter as get_sensitive_filter, scan_and_log
from quickquip.llm.config import DailyBriefingConfig, LLMConfig, PersonaConfig
from quickquip.llm.config_document import resolve_model_provider
from quickquip.llm.persona_compiler import render_persona_for_task
from quickquip.llm.provider import LLMProviderError, LLMRequest, build_provider_client
from quickquip.llm.provider.metrics import measure_provider_request
from quickquip.llm.provider.scheduler import CallPriority, provider_call_priority
from quickquip.llm.provider import strip_leading_reasoning_content
from quickquip.llm.response_acceptance import is_response_accepted
from quickquip.llm.sanitize import sanitize_error_message
from quickquip.llm.tools import LLMConversationMessage
from quickquip.llm.usage import configuration_pricing_entry, new_usage_run_id, set_usage_scope

logger = logging.getLogger(__name__)

_BRIEFING_MAX_OUTPUT_TOKENS = 8192
_BRIEFING_TEMPERATURE: float | None = None
_PERIOD_INSTRUCTIONS = {
    "morning": "你现在要写一条群聊早报。重点是开场、回顾昨天的群聊氛围，并自然带出今天的开始。",
    "noon": "你现在要写一条群聊午报。重点是中场播报，概括今天到中午为止的节奏，语气轻快一些。",
    "evening": "你现在要写一条群聊晚报。重点是收尾、复盘今天的群聊动静，并带一点休息前的氛围。",
}


def _build_system_prompt(
    persona: PersonaConfig,
    context: DailyBriefingContext,
    briefing_config: DailyBriefingConfig,
) -> str:
    parts: list[str] = []
    rendered_persona = render_persona_for_task(persona, chat_type="group")
    if rendered_persona:
        parts.append(rendered_persona)

    parts.append(
        _PERIOD_INSTRUCTIONS[context.period]
        + f" 输出必须是一条适合直接发到 QQ 群里的 {context.period_label}。"
        f" 成文长度控制在 {briefing_config.max_output_chars} 字以内。"
        " 不要写成公文，不要写标题党，也不要堆很多列表。"
        " 可以分 2 到 4 小段，但整体要紧凑。"
        " 如果数据不多，也要保持自然，不要生硬地凑字数。"
        " 你可以点到活跃用户和热词，但不要做僵硬点名或排行榜播音腔。"
        " 若提供了新闻占位信息，只能顺手一提，不要喧宾夺主。"
    )
    return "\n\n".join(parts)


def _format_sample_messages(
    sample_messages: list[dict],
    identity_resolver=None,
) -> str:
    if not sample_messages:
        return "（本窗口暂无消息样本）"

    def _display(entry: dict) -> str:
        sender = str(entry.get("sender", "")).strip() or "未知"
        # 读时重解析：登记成员以标准身份呈现（读档链与总结链同构）
        if identity_resolver is not None:
            user_id = str(entry.get("user_id", "")).strip()
            if user_id.isdigit():
                resolved = identity_resolver(user_id).strip()
                if resolved:
                    return resolved[:24]
        return sender

    lines: list[str] = []
    for entry in sample_messages:
        text = format_archive_message_text(entry).strip()
        if not text:
            continue
        ts = str(entry.get("time_label", "")).strip()
        prefix = f"[{ts}] " if ts else ""
        lines.append(f"{prefix}{_display(entry)}：{text}")
    return "\n".join(lines) if lines else "（本窗口暂无消息样本）"


def _build_user_prompt(context: DailyBriefingContext, *, identity_resolver=None) -> str:
    lines = [
        f"播报类型：{context.period_label}",
        f"当前日期：{context.date_label} 星期{context.weekday_label}",
        f"当前时间：{context.current_time_label}",
        f"统计窗口：{context.window_label}",
        f"窗口消息总数：{context.message_count}",
    ]

    if context.active_users:
        lines.append("活跃用户：")
        for item in context.active_users:
            lines.append(f"- {item.display_name}：{item.message_count} 条")
    else:
        lines.append("活跃用户：暂无明显活跃用户")

    if context.hot_words:
        lines.append(f"热词：{' / '.join(context.hot_words)}")
    else:
        lines.append("热词：暂无明显热词")

    if context.news_items:
        lines.append("预留新闻位：")
        for item in context.news_items:
            suffix = f"（{item.source}）" if item.source else ""
            lines.append(f"- {item.title}{suffix}")

    lines.append("消息样本：")
    lines.append("=== 样本开始 ===")
    lines.append(
        _format_sample_messages(context.sample_messages, identity_resolver=identity_resolver)
    )
    lines.append("=== 样本结束 ===")
    lines.append("")
    lines.append("请直接输出最终播报正文，不要附加解释。")
    return "\n".join(lines)


def _trim_output(text: str, max_chars: int) -> str:
    cleaned = strip_leading_reasoning_content(text).strip()
    if len(cleaned) <= max_chars:
        return cleaned
    clipped = cleaned[:max_chars].rstrip()
    pos = max(clipped.rfind("\n"), clipped.rfind("。"), clipped.rfind("！"), clipped.rfind("？"))
    if pos >= max_chars // 2:
        clipped = clipped[:pos + 1].rstrip()
    return clipped.rstrip("，、；,;") + "……"


@configuration_pricing_entry
@measure_provider_request
async def generate_daily_briefing(
    *,
    context: DailyBriefingContext,
    persona: PersonaConfig,
    group_id: int | str,
    briefing_config: DailyBriefingConfig,
    llm_config: LLMConfig,
    default_provider_id: str,
    default_model: str,
    identity_resolver=None,
) -> tuple[str, str]:
    set_usage_scope(
        "briefing", group_id=str(group_id), persona_id=persona.id, run_id=new_usage_run_id()
    )
    system_prompt = _build_system_prompt(persona, context, briefing_config)
    sensitive = get_sensitive_filter()
    user_prompt = _build_user_prompt(context, identity_resolver=identity_resolver)
    if sensitive.is_loaded:
        user_prompt = sensitive.scrub(user_prompt)
    user_message = LLMConversationMessage(role="user", content=user_prompt)
    cascade = briefing_config.model_cascade or [f"{default_provider_id}/{default_model}"]
    last_error: Exception | None = None

    session = create_session_identity()
    epoch_id = create_epoch_id()
    for entry in cascade:
        if entry == "@default":
            provider_id = default_provider_id
            model = default_model
        else:
            parts = entry.split("/", 1)
            if len(parts) != 2:
                logger.warning("daily_briefing: invalid cascade entry %r, skipping", entry)
                continue
            provider_id, model = parts

        provider_config = llm_config.providers.get(provider_id)
        if provider_config is None:
            logger.warning("daily_briefing: provider %r not found in config, skipping", provider_id)
            continue
        if not provider_config.enabled:
            logger.info("daily_briefing: provider %r disabled, skipping", provider_id)
            continue

        try:
            effective_config = replace(
                resolve_model_provider(llm_config, provider_id, model), stream_enabled=False
            )
        except ValueError:
            continue
        req = LLMRequest(
            session=session,
            epoch_id=epoch_id,
            model=model,
            system_prompt=system_prompt,
            messages=[user_message],
            temperature=(
                effective_config.temperature
                if _BRIEFING_TEMPERATURE is None
                else _BRIEFING_TEMPERATURE
            ),
            max_output_tokens=_BRIEFING_MAX_OUTPUT_TOKENS,
            tools=[],
            allow_tool_calls=False,
            tool_choice="none",
        )

        try:
            client = build_provider_client(effective_config)
            with provider_call_priority(CallPriority.BACKGROUND, default=True):
                response = await client.complete(req)
            text = _trim_output(response.text, briefing_config.max_output_chars)
            if sensitive.is_loaded and text:
                scan = scan_and_log(
                    text,
                    channel="daily_briefing_output",
                    scope=str(group_id),
                    sensitive_filter=sensitive,
                )
                if scan.blocked:
                    logger.warning(
                        "daily_briefing: %s/%s output blocked by sensitive filter for group %s",
                        provider_id,
                        model,
                        group_id,
                    )
                    last_error = RuntimeError("daily briefing output blocked by sensitive filter")
                    continue
            finish = (response.finish_reason or "").strip()
            if is_response_accepted(response, feature="briefing"):
                logger.info(
                    "daily_briefing: generated for group %s via %s/%s (%d chars, finish=%s)",
                    group_id,
                    provider_id,
                    model,
                    len(text),
                    finish or "n/a",
                )
                return text, f"{provider_id}/{model}"
            if text:
                logger.warning(
                    "daily_briefing: %s/%s non-normal finish_reason=%r (%d chars), trying next",
                    provider_id,
                    model,
                    response.finish_reason,
                    len(text),
                )
                last_error = RuntimeError(f"non-normal finish_reason: {response.finish_reason!r}")
                continue
            logger.warning(
                "daily_briefing: %s/%s returned empty text, trying next",
                provider_id,
                model,
            )
        except LLMProviderError as exc:
            logger.warning(
                "daily_briefing: %s/%s provider error: %s, trying next",
                provider_id,
                model,
                sanitize_error_message(str(exc)),
            )
            last_error = exc
        except Exception as exc:
            logger.warning(
                "daily_briefing: %s/%s unexpected error: %s, trying next",
                provider_id,
                model,
                sanitize_error_message(str(exc)),
            )
            last_error = exc

    raise RuntimeError(f"所有模型均调用失败，最后错误：{sanitize_error_message(str(last_error))}")
