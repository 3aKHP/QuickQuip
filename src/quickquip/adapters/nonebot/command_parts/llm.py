from __future__ import annotations

import math
import time
from typing import NamedTuple

from quickquip.adapters.nonebot.command_parts._chat_utils import (
    _allow_global_management,
    _allow_scope_management,
    _chat_id,
    _chat_label,
    _chat_type,
    _global_management_denied_message,
)
from quickquip.adapters.nonebot.command_parts.auto_dream import handle_dream_command
from quickquip.adapters.nonebot.command_parts.common import (
    _parse_preset,
    _parse_resume,
    _strip_command_name,
)
from quickquip.app.message_pipeline import _ensure_llm_bindings, get_llm_service, rate_limiter
from quickquip.llm.config import REASONING_EFFORT_CHOICES
from quickquip.llm.epoch import DEFAULT_EPOCH_MAX_ROWS
from quickquip.llm.settings import DeliveryDomain
from quickquip.search.web_search import SearXNGSearchClient, WebSearchError, format_search_response


_PROBE_COOLDOWN_SECONDS = 30.0
_last_probe_monotonic: float | None = None


def _probe_cooldown_remaining() -> float:
    if _last_probe_monotonic is None:
        return 0.0
    elapsed = time.monotonic() - _last_probe_monotonic
    return max(0.0, _PROBE_COOLDOWN_SECONDS - elapsed)


def _mark_probe_started() -> None:
    global _last_probe_monotonic
    _last_probe_monotonic = time.monotonic()


def reset_probe_cooldown() -> None:
    """测试隔离用：重置 /llm probe 全局冷却状态。"""
    global _last_probe_monotonic
    _last_probe_monotonic = None


_DELIVERY_DOMAIN_LABELS = {
    DeliveryDomain.INTERMEDIATE: "中间轮发送",
    DeliveryDomain.FINAL: "最终轮分段",
    DeliveryDomain.ALL: "分段交付",
}


class DeliveryViews(NamedTuple):
    """status 文案的四个取值：当前值两域 + 全局默认两域。"""

    current_intermediate: str
    current_final: str
    default_intermediate: str
    default_final: str


def _delivery_views(svc, chat_id, chat_type: str) -> DeliveryViews:
    settings = svc.get_chat_settings(chat_id, chat_type=chat_type)
    return DeliveryViews(
        "开" if settings.agent_delivery_intermediate_enabled else "关",
        "开" if settings.agent_delivery_final_enabled else "关",
        "开" if svc.config.runtime.agent_delivery_intermediate_enabled else "关",
        "开" if svc.config.runtime.agent_delivery_final_enabled else "关",
    )


async def _handle_delivery_command(
    llm_cmd, svc, *, chat_id, chat_type, scope_label, sub_tokens
) -> None:
    """`/llm delivery` 三域子命令（``sub_tokens`` 已剥去 delivery 动词）。

    域 token 与配置/存储同用 intermediate/final/all 一个词根；未匹配的
    输入原样返回，由调用方继续后续分支（最终落用法提示）。
    """
    rest = [token.lower() for token in sub_tokens]
    try:
        domain = DeliveryDomain(rest[0]) if rest else None
    except ValueError:
        domain = None
    action = rest[1] if len(rest) >= 2 else ""
    # 单次取值快照，后续文案全部复用（避免重复读库）
    views = _delivery_views(svc, chat_id, chat_type)

    def _domain_default(scope_domain: DeliveryDomain) -> str:
        if scope_domain is DeliveryDomain.INTERMEDIATE:
            return views.default_intermediate
        if scope_domain is DeliveryDomain.FINAL:
            return views.default_final
        return f"中间轮 {views.default_intermediate} / 最终轮 {views.default_final}"

    # 动作互斥分发：一次命令只走一个动作，分支内自证，不依赖 finish 的
    # 终止副作用。
    if domain is not None and action in {"on", "off", "reset"}:
        value = {"on": True, "off": False, "reset": None}[action]
        svc.set_chat_agent_delivery_enabled(chat_id, value, chat_type=chat_type, domain=domain)
        if action == "reset":
            await llm_cmd.finish(
                f"{scope_label}{_DELIVERY_DOMAIN_LABELS[domain]}已跟随全局默认"
                f"（当前：{_domain_default(domain)}）"
            )
        suffix = "已开启" if value else "已关闭"
        await llm_cmd.finish(f"{scope_label}{_DELIVERY_DOMAIN_LABELS[domain]}{suffix}")
    if not rest or rest == ["status"] or (domain is not None and action == "status"):
        # 概览与单域显式互斥，不依赖 finish 的终止副作用兜底控制流。
        if domain is None or domain is DeliveryDomain.ALL:
            await llm_cmd.finish(
                f"{scope_label}分段交付："
                f"中间轮 {views.current_intermediate}（默认 {views.default_intermediate}）"
                f" / 最终轮 {views.current_final}（默认 {views.default_final}）"
            )
        else:
            current = (
                views.current_intermediate
                if domain is DeliveryDomain.INTERMEDIATE
                else views.current_final
            )
            await llm_cmd.finish(
                f"{scope_label}{_DELIVERY_DOMAIN_LABELS[domain]}：{current}"
                f"（全局默认 {_domain_default(domain)}）"
            )


def register_llm_commands(on_command, Message, MessageSegment) -> None:
    llm_cmd = on_command("llm", priority=10, block=True)

    @llm_cmd.handle()
    async def _(event):
        text = str(event.get_message()).strip()
        args = _strip_command_name(text, "llm")
        chat_type = _chat_type(event)
        chat_id = _chat_id(event)
        scope_label = _chat_label(event)
        tokens = args.split()

        _ensure_llm_bindings()
        svc = get_llm_service()

        if not args or args == "status":
            await llm_cmd.finish(svc.format_status(chat_id, chat_type=chat_type))

        if args == "current":
            await llm_cmd.finish(svc.format_current(chat_id, chat_type=chat_type))

        if tokens[:1] == ["health"]:
            verbose = len(tokens) > 1 and tokens[1].lower() in {"verbose", "detail", "full"}
            if verbose:
                if not _allow_global_management(event, command="/llm health verbose"):
                    await llm_cmd.finish(_global_management_denied_message(event))
                remaining = _probe_cooldown_remaining()
                if remaining > 0:
                    await llm_cmd.finish(
                        f"探活冷却中，请 {math.ceil(remaining)} 秒后再试"
                    )
                _mark_probe_started()
            await llm_cmd.finish(
                await svc.format_health(
                    chat_id,
                    chat_type=chat_type,
                    verbose=verbose,
                )
            )

        if args == "probe":
            if not _allow_global_management(event, command="/llm probe"):
                await llm_cmd.finish(_global_management_denied_message(event))
            remaining = _probe_cooldown_remaining()
            if remaining > 0:
                await llm_cmd.finish(
                    f"探活冷却中，请 {math.ceil(remaining)} 秒后再试"
                )
            _mark_probe_started()
            await llm_cmd.send("正在并发探活所有 provider，请稍候…")
            await llm_cmd.finish(await svc.format_provider_probe())

        if args in {"mcp", "mcp status"}:
            await llm_cmd.finish(svc.format_mcp_status())

        if args == "mcp reload":
            if not _allow_global_management(event, command="/llm mcp reload"):
                await llm_cmd.finish(_global_management_denied_message(event))
            await llm_cmd.send("正在拉取 MCP 镜像并重连，请稍候…")
            await svc.reload_mcp(background=False)
            await llm_cmd.finish(svc.format_mcp_status())

        if args == "reload":
            if not _allow_global_management(event, command="/llm reload"):
                await llm_cmd.finish(_global_management_denied_message(event))
            svc.reset_chat_history_limit(chat_id, chat_type=chat_type)
            config = await svc.reload_runtime(background=True)
            if config.load_error:
                await llm_cmd.finish(f"LLM 配置重载失败：{config.load_error}")
            await llm_cmd.send("LLM 配置已重载，正在探活当前 provider/model…")
            await llm_cmd.finish(
                await svc.format_current_provider_probe(chat_id, chat_type=chat_type)
            )

        if args == "providers":
            await llm_cmd.finish(svc.format_providers())

        if args == "personas":
            await llm_cmd.finish(svc.format_personas(chat_type=chat_type))

        if tokens[:1] == ["models"]:
            provider_id = tokens[1] if len(tokens) > 1 else None
            await llm_cmd.finish(svc.format_models(provider_id))

        if tokens[:2] == ["memory", "status"]:
            await llm_cmd.finish(svc.format_memory_status(chat_id, chat_type=chat_type))

        if tokens[:2] == ["history", "status"]:
            await llm_cmd.finish(svc.format_history_status(chat_id, chat_type=chat_type))

        if tokens == ["recalled"] or tokens[:2] == ["recalled", "status"]:
            await llm_cmd.finish(svc.format_recalled_status(chat_id, chat_type=chat_type))

        if tokens[:1] == ["stickers"]:
            from quickquip.adapters.nonebot.command_parts.stickers import format_stickers_status
            from quickquip.app.message_pipeline import sticker_service

            sub_tokens = [tok.lower() for tok in tokens[1:]]
            if not sub_tokens or sub_tokens == ["status"]:
                await llm_cmd.finish(format_stickers_status(svc, chat_id, chat_type=chat_type))

            scope_key = svc.build_chat_scope_key(chat_id, chat_type)
            if sub_tokens[0] == "auto":
                if chat_type != "group":
                    await llm_cmd.finish("私聊不支持表情包自动采集，仅群聊可用。")
                if not _allow_scope_management(event):
                    await llm_cmd.finish("仅管理员可执行此操作")
                if len(sub_tokens) != 2 or sub_tokens[1] not in {"on", "off", "reset"}:
                    await llm_cmd.finish("用法：/llm stickers auto on|off|reset")
                val = None if sub_tokens[1] == "reset" else (sub_tokens[1] == "on")
                sticker_service.store.set_group_flags(scope_key, auto_collect_enabled=val)
                await llm_cmd.finish(format_stickers_status(svc, chat_id, chat_type=chat_type))

            if chat_type == "private":
                if not _allow_global_management(event, command="/llm stickers"):
                    await llm_cmd.finish(_global_management_denied_message(event))
            elif not _allow_scope_management(event):
                await llm_cmd.finish("仅管理员可执行此操作")

            if sub_tokens[0] in {"on", "off", "reset"} and len(sub_tokens) == 1:
                val = None if sub_tokens[0] == "reset" else (sub_tokens[0] == "on")
                sticker_service.store.set_group_flags(scope_key, enabled=val)
                await llm_cmd.finish(format_stickers_status(svc, chat_id, chat_type=chat_type))

            if sub_tokens[0] == "public":
                if len(sub_tokens) != 2 or sub_tokens[1] not in {"on", "off", "reset"}:
                    await llm_cmd.finish("用法：/llm stickers public on|off|reset")
                val = None if sub_tokens[1] == "reset" else (sub_tokens[1] == "on")
                sticker_service.store.set_group_flags(scope_key, use_public_pool=val)
                await llm_cmd.finish(format_stickers_status(svc, chat_id, chat_type=chat_type))

            await llm_cmd.finish(
                "用法：/llm stickers [status|on|off|reset|"
                "auto on|off|reset|public on|off|reset]"
            )

        if tokens[:1] == ["profiles"]:
            from quickquip.adapters.nonebot.command_parts.member import format_profiles_status
            from quickquip.app.message_pipeline import profile_service

            sub_tokens = [tok.lower() for tok in tokens[1:]]
            if not sub_tokens or sub_tokens == ["status"]:
                await llm_cmd.finish(format_profiles_status(svc, chat_id, chat_type=chat_type))

            if chat_type != "group":
                await llm_cmd.finish("私聊仅支持只读全局成员身份，群成员档案开关仅在群聊可用。")
            if not _allow_scope_management(event):
                await llm_cmd.finish("仅管理员可执行此操作")

            scope_key = svc.build_chat_scope_key(chat_id, chat_type)
            if sub_tokens[0] in {"on", "off", "reset"} and len(sub_tokens) == 1:
                val = None if sub_tokens[0] == "reset" else (sub_tokens[0] == "on")
                profile_service.set_group_flags(scope_key, enabled=val)
                await llm_cmd.finish(format_profiles_status(svc, chat_id, chat_type=chat_type))

            if sub_tokens[0] == "write":
                if len(sub_tokens) != 2 or sub_tokens[1] not in {"on", "off", "reset"}:
                    await llm_cmd.finish("用法：/llm profiles write on|off|reset")
                val = None if sub_tokens[1] == "reset" else (sub_tokens[1] == "on")
                profile_service.set_group_flags(scope_key, archivist_write_enabled=val)
                await llm_cmd.finish(format_profiles_status(svc, chat_id, chat_type=chat_type))

            await llm_cmd.finish(
                "用法：/llm profiles [status|on|off|reset|write on|off|reset]"
            )

        if tokens[:1] == ["dream"]:
            await handle_dream_command(
                llm_cmd,
                svc,
                event,
                chat_id=chat_id,
                chat_type=chat_type,
                sub_tokens=tokens[1:],
            )

        if tokens[:1] == ["effort"]:
            # 查询无门槛；变更走内联管理门（probe 先例），早于下方的总闸门。
            action = tokens[1].lower() if len(tokens) >= 2 else "status"
            if action != "status":
                if not _allow_scope_management(event):
                    await llm_cmd.finish("仅管理员可执行此操作")
                if action in {"default", "clear"}:
                    svc.set_chat_reasoning_effort(chat_id, None, chat_type=chat_type)
                elif action in REASONING_EFFORT_CHOICES:
                    svc.set_chat_reasoning_effort(chat_id, action, chat_type=chat_type)
                    await llm_cmd.finish(
                        svc.format_effort_status(chat_id, chat_type=chat_type)
                        + "\n若切换后出现 400 等 4xx 错误，说明该渠道或模型不支持此档位，"
                        "发送 /llm effort default 即可恢复。"
                    )
                else:
                    await llm_cmd.finish(
                        f"用法：/llm effort <档>|effort default|effort clear|effort status"
                        f" （档位：{'/'.join(REASONING_EFFORT_CHOICES)}）"
                    )
            await llm_cmd.finish(svc.format_effort_status(chat_id, chat_type=chat_type))

        if not _allow_scope_management(event):
            await llm_cmd.finish("仅管理员可执行此操作")

        if tokens[:1] == ["on"]:
            if chat_type == "private":
                has_resume, resume_num = _parse_resume(args)
                if has_resume:
                    result = svc.resume_private_session(chat_id, resume_num)
                    if "error" in result:
                        await llm_cmd.finish(result["error"])
                    preset_override = _parse_preset(args)
                    if preset_override:
                        scope_key = svc.build_chat_scope_key(chat_id, "private")
                        svc._session_presets[scope_key] = preset_override
                    preset = preset_override or result.get("preset", "")
                    msg = (
                        f"已恢复存档 #{result['archive_number']}"
                        f"（{result['message_count']} 条消息）"
                    )
                    if preset:
                        preview = preset[:80] + ("..." if len(preset) > 80 else "")
                        msg += f"\n附加设定：{preview}"
                    await llm_cmd.finish(msg)
                preset = _parse_preset(args)
                svc.start_private_session(chat_id, preset=preset)
                msg = (
                    f"{scope_label}会话已开启。"
                    f"也可以直接使用 /start_session，上下文由会话纪元自动管理。"
                )
                if preset:
                    preview = preset[:80] + ("..." if len(preset) > 80 else "")
                    msg += f"\n附加设定：{preview}"
                await llm_cmd.finish(msg)
            else:
                svc.set_chat_enabled(chat_id, True, chat_type=chat_type)
                await llm_cmd.finish(f"{scope_label} LLM 已开启")

        if tokens[:1] == ["off"]:
            if chat_type == "private":
                no_save = "--no-save" in args
                result = svc.end_private_session(chat_id, save=not no_save)
                deleted = result["deleted"]
                archive_number = result.get("archive_number")
                if archive_number is not None:
                    await llm_cmd.finish(
                        f"{scope_label}会话已结束，已存档为 #{archive_number}"
                        f"（{deleted} 条消息）。"
                    )
                else:
                    suffix = "（未存档）" if no_save else ""
                    await llm_cmd.finish(
                        f"{scope_label}会话已结束，"
                        f"并清空了 {deleted} 条短期上下文。{suffix}"
                    )
            else:
                svc.set_chat_enabled(chat_id, False, chat_type=chat_type)
                await llm_cmd.finish(f"{scope_label} LLM 已关闭")

        if args == "clear_context":
            deleted = svc.clear_context(chat_id, chat_type=chat_type)
            await llm_cmd.finish(f"已清空{scope_label}的短期上下文，共删除 {deleted} 条记录")

        if tokens[:1] == ["delete_msg"]:
            reply = getattr(event, "reply", None)
            target_msg_id = ""
            if reply:
                target_msg_id = str(getattr(reply, "message_id", "") or "").strip()
            if not target_msg_id and len(tokens) >= 2:
                target_msg_id = tokens[1].strip()
            if not target_msg_id:
                await llm_cmd.finish(
                    "用法：引用一条消息并发送 /llm delete_msg，"
                    "或 /llm delete_msg <消息ID>"
                )
            scope_key = svc.build_chat_scope_key(chat_id, chat_type)
            deleted = svc.delete_message_from_context(scope_key, target_msg_id)
            if deleted:
                await llm_cmd.finish(f"已从上下文中删除消息 {target_msg_id}")
            else:
                await llm_cmd.finish(f"未找到消息 {target_msg_id}，可能已过期或未被记录")

        if tokens[:1] == ["use"] and len(tokens) >= 2:
            provider_id = tokens[1]
            model = tokens[2] if len(tokens) >= 3 else ""
            try:
                resolved = svc.set_chat_model(chat_id, provider_id, model, chat_type=chat_type)
            except ValueError as exc:
                await llm_cmd.finish(str(exc))
            if model and model != resolved:
                msg = f"{scope_label} LLM 已切换到 {provider_id} / {resolved}（← {model}）"
            else:
                msg = f"{scope_label} LLM 已切换到 {provider_id} / {resolved}"
            await llm_cmd.finish(msg)

        if tokens[:2] == ["persona", "use"] and len(tokens) >= 3:
            persona_id = tokens[2]
            try:
                svc.set_chat_persona(chat_id, persona_id, chat_type=chat_type)
            except ValueError as exc:
                await llm_cmd.finish(str(exc))
            await llm_cmd.finish(f"{scope_label}人格已切换到 {persona_id}")

        if tokens[:2] == ["trigger", "prefix"] and len(tokens) >= 3:
            try:
                svc.set_chat_trigger_prefix(chat_id, tokens[2], chat_type=chat_type)
            except ValueError as exc:
                await llm_cmd.finish(str(exc))
            await llm_cmd.finish(f"{scope_label}触发前缀已改为 {tokens[2]}")

        if tokens[:2] == ["trigger", "prefix_mode"] and len(tokens) >= 3:
            value = tokens[2].lower()
            if value not in {"on", "off"}:
                await llm_cmd.finish("用法：/llm trigger prefix_mode on|off")
            svc.set_chat_allow_prefix(chat_id, value == "on", chat_type=chat_type)
            await llm_cmd.finish(f"{scope_label}前缀触发已设为 {value}")

        if tokens[:2] == ["trigger", "at"] and len(tokens) >= 3:
            if chat_type == "private":
                await llm_cmd.finish("私聊仅支持前缀触发，不支持艾特触发")
            value = tokens[2].lower()
            if value not in {"on", "off"}:
                await llm_cmd.finish("用法：/llm trigger at on|off")
            svc.set_group_allow_at(chat_id, value == "on")
            await llm_cmd.finish(f"{scope_label}艾特触发已设为 {value}")

        if tokens[:2] == ["history", "on"]:
            if chat_type != "group":
                await llm_cmd.finish("群聊历史查询仅支持群聊使用")
            svc.set_group_history_enabled(chat_id, True)
            await llm_cmd.finish(
                svc.format_history_status(chat_id, chat_type=chat_type)
                + "\n开启后模型可按需搜索/阅读本群归档历史（只读）。"
            )

        if tokens[:2] == ["history", "off"]:
            if chat_type != "group":
                await llm_cmd.finish("群聊历史查询仅支持群聊使用")
            svc.set_group_history_enabled(chat_id, False)
            await llm_cmd.finish(svc.format_history_status(chat_id, chat_type=chat_type))

        if tokens[:2] == ["history", "reset"]:
            if chat_type != "group":
                await llm_cmd.finish("群聊历史查询仅支持群聊使用")
            svc.set_group_history_enabled(chat_id, None)
            await llm_cmd.finish(svc.format_history_status(chat_id, chat_type=chat_type))

        if tokens[:1] == ["recalled"] and len(tokens) >= 2:
            if chat_type != "group":
                await llm_cmd.finish("已撤回消息可见性仅支持群聊设置")
            action = tokens[1].lower()
            if action == "on":
                svc.set_group_recalled_visible(chat_id, True)
            elif action == "off":
                svc.set_group_recalled_visible(chat_id, False)
            elif action == "reset":
                svc.set_group_recalled_visible(chat_id, None)
            else:
                await llm_cmd.finish("用法：/llm recalled status|on|off|reset")
            await llm_cmd.finish(svc.format_recalled_status(chat_id, chat_type=chat_type))

        if tokens[:2] == ["memory", "on"]:
            svc.set_chat_memory_enabled(chat_id, True, chat_type=chat_type)
            await llm_cmd.finish(f"{scope_label}记忆注入已开启")

        if tokens[:2] == ["memory", "off"]:
            svc.set_chat_memory_enabled(chat_id, False, chat_type=chat_type)
            await llm_cmd.finish(f"{scope_label}记忆注入已关闭")

        if tokens[:1] == ["auto_memory"]:
            await llm_cmd.finish(
                "自动抽取已退役。开启记忆与工具调用后，主模型自主维护记忆；"
                "也可使用 /remember 和 /forget 直接管理。")

        if tokens[:1] == ["delivery"]:
            await _handle_delivery_command(
                llm_cmd, svc,
                chat_id=chat_id, chat_type=chat_type,
                scope_label=scope_label, sub_tokens=tokens[1:],
            )

        if tokens[:1] == ["context_limit"] and len(tokens) >= 2:
            value = tokens[1].lower()
            if value in {"reset", "off"}:
                svc.reset_chat_history_limit(chat_id, chat_type=chat_type)
                await llm_cmd.finish(
                    f"{scope_label}上下文上限已重置为默认（会话纪元自动管理）"
                )
            try:
                n = int(value)
            except ValueError:
                await llm_cmd.finish("用法：/llm context_limit <条数> | reset")
            if n < 1:
                await llm_cmd.finish("上下文上限须为正整数")
            if n > DEFAULT_EPOCH_MAX_ROWS:
                await llm_cmd.finish(
                    f"上下文上限最大 {DEFAULT_EPOCH_MAX_ROWS} 条（纪元行数兜底上限）"
                )
            svc.set_chat_history_limit(chat_id, n, chat_type=chat_type)
            await llm_cmd.finish(f"{scope_label}上下文上限已设为 {n} 条（行数兜底，超出截断）")

        await llm_cmd.finish(
            "LLM 命令用法：/llm status|current|on|off|providers|"
            "probe|models [provider]|use <provider> [model]|"
            "personas|persona use <id>|trigger prefix <value>|"
            "trigger prefix_mode on|off|trigger at on|off|"
            "memory status|memory on|memory off|"
            "history status|history on|off|reset|"
            "stickers [status|on|off|reset|auto on|off|reset|public on|off|reset]|"
            "profiles [status|on|off|reset|write on|off|reset]|"
            "dream [status|on|off|reset|history|run]|"
            "auto_memory on|off|reset|status|"
            "effort <档>|effort default|effort clear|effort status|"
            "delivery intermediate|final|all <on|off|reset>|delivery status|"
            "context_limit <n>|context_limit reset|clear_context|reload|mcp status"
        )

    search_cmd = on_command("search", priority=10, block=True)

    @search_cmd.handle()
    async def _(event):
        text = str(event.get_message()).strip()
        args = _strip_command_name(text, "search")
        if not args:
            await search_cmd.finish("用法：/search <query> 或 /search news <query>")
        if not rate_limiter.allow("web_search", event.user_id):
            await search_cmd.finish("搜索过于频繁，请稍后再试")

        tokens = args.split()
        topic = "general"
        query = args
        if tokens and tokens[0].lower() in {"general", "news", "finance"}:
            topic = tokens[0].lower()
            query = args[len(tokens[0]):].strip()
        if not query:
            await search_cmd.finish("搜索词不能为空")

        try:
            response = await SearXNGSearchClient().search(query, topic=topic, max_results=5)
        except WebSearchError as exc:
            await search_cmd.finish(f"联网搜索失败：{exc}")
        await search_cmd.finish(format_search_response(response))
