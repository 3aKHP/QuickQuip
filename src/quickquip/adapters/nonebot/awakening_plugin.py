from __future__ import annotations

import logging

try:
    import nonebot
    from nonebot.adapters.onebot.v11 import Message, MessageSegment
    from nonebot_plugin_apscheduler import scheduler
except (ModuleNotFoundError, ValueError):
    nonebot = None
    scheduler = None
    Message = MessageSegment = None

from quickquip.adapters.nonebot._llm_reply import (
    build_llm_reply_message,
    commit_mentions,
    make_group_bot_sink,
    mention_cooldown_seconds,
    record_final_receipt,
    send_final_reply,
    send_outbound_stickers,
    reply_interval_ms,
)

from quickquip.app.message_pipeline import (
    _ensure_llm_bindings,
    get_llm_service,
    is_admin as _is_admin,
    rate_limiter,
    rule_switch,
    stats_tracker,
    strip_command_name as _strip_command_name,
)
from quickquip.chat.awakening import (
    AWAKENING_RULE_NAMES,
    AWAKENING_RULES,
    BoredomEnabledGroups,
    confirm_boredom_sent,
    effective_boredom_scan_interval,
    get_config,
    get_state,
    iter_boredom_send_plans,
    reload_config,
)
from quickquip.common.bot_action_trace import bot_action_trace

logger = logging.getLogger(__name__)

_RULE_NAME = "awakening_boredom"
BOREDOM_SCAN_JOB_ID = "awakening_boredom_check"


boredom_enabled_groups = BoredomEnabledGroups()


def register_boredom_scan_job(sched=None) -> int | None:
    """以固定 job ID（重）注册无聊唤醒扫描任务；reload 路径复用本函数，
    修改 ``boredom_scan_interval`` 后无需重启即可生效。返回生效的周期秒数，
    scheduler 不可用时返回 None。"""
    sched = scheduler if sched is None else sched
    if not sched:
        return None
    cfg = get_config()
    interval = effective_boredom_scan_interval(cfg)

    from quickquip.adapters.nonebot.scheduler_plugin import record_job_result

    job_id = BOREDOM_SCAN_JOB_ID

    async def _wrapped_boredom_check():
        try:
            if nonebot is None:
                return
            try:
                bot = nonebot.get_bot()
            except Exception:
                return
            _ensure_llm_bindings()
            svc = get_llm_service()

            # 发送循环归适配层：chat 层只产出待发送计划，统一生成/交付
            # 流程（含 DeliverySink）由本层注入；传输成功后回调
            # confirm_boredom_sent 确认冷却/统计/缓存。
            from quickquip.adapters.nonebot.group_messages import (
                build_outbound_mention_resolver,
            )
            from quickquip.llm.agent_records import TriggerKind

            def _generate_with_delivery(**kwargs):
                sink = make_group_bot_sink(
                    bot, Message, MessageSegment,
                    group_id=str(kwargs["group_id"]),
                    interval_ms=reply_interval_ms(svc),
                    reply_to_message_id=kwargs.get("message_id"),
                    resolve_mention=build_outbound_mention_resolver(
                        kwargs["group_id"], bot.self_id, svc
                    ),
                    cooldown_seconds=mention_cooldown_seconds(svc),
                )

                async def _call(**kw):
                    result = await svc.generate_reply(
                        **kw,
                        delivery_sink=sink,
                        trigger_kind=TriggerKind.BOREDOM,
                    )
                    # 逐 Turn 模式：正文已由 sink 交付（reply 为空）。可见
                    # 文本走独立字段供冷却缓存/统计消费——绝不回填 reply，
                    # 否则最终单发守卫被击穿造成末段双发（Deep-CR B1）。
                    if sink.sent_texts:
                        patched = dict(result)
                        patched["delivered_text"] = sink.sent_texts[-1]
                        return patched
                    return result

                return _call(**kwargs)

            async for plan in iter_boredom_send_plans(
                boredom_enabled_groups, rule_switch, svc, rate_limiter,
                generate=_generate_with_delivery,
            ):
                try:
                    delivered = bool(str(plan.reply_result.get("delivered_text") or "").strip())
                    has_text_reply = bool(
                        str(plan.reply_result.get("reply") or "").strip()
                        or plan.reply_result.get("images")
                        or str(plan.reply_result.get("delivered_text") or "").strip()
                    )

                    async def _send_boredom(message):
                        return await bot.send_group_msg(
                            group_id=int(plan.group_id), message=message,
                        )

                    with bot_action_trace(**plan.trace_kwargs()):
                        if (str(plan.reply_result.get("reply") or "").strip()
                                or plan.reply_result.get("images")):
                            mention_resolver = build_outbound_mention_resolver(
                                plan.group_id, bot.self_id, svc
                            )
                            outbound = build_llm_reply_message(
                                plan.reply_result, Message, MessageSegment,
                                resolve_mention=mention_resolver,
                            )
                            resp = await send_final_reply(
                                svc, plan.reply_result, scope_key=str(plan.group_id),
                                send=_send_boredom, message=outbound,
                                Message=Message, MessageSegment=MessageSegment,
                            )
                            sent_msg_id = (
                                str(resp.get("message_id", "") or "").strip()
                                if isinstance(resp, dict) else ""
                            )
                            delivered = delivered or bool(sent_msg_id)
                            if sent_msg_id and mention_resolver is not None:
                                commit_mentions(
                                    str(plan.group_id),
                                    outbound,
                                    cooldown_seconds=mention_cooldown_seconds(svc),
                                )
                            record_final_receipt(svc, plan.reply_result, sent_msg_id)
                        if plan.reply_result.get("stickers"):
                            sticker_msg_ids = await send_outbound_stickers(
                                svc,
                                plan.reply_result,
                                scope_key=str(plan.group_id),
                                send=_send_boredom,
                                Message=Message,
                                MessageSegment=MessageSegment,
                                has_text_reply=has_text_reply,
                            )
                            delivered = delivered or bool(sticker_msg_ids)
                            if not has_text_reply and sticker_msg_ids:
                                record_final_receipt(svc, plan.reply_result, sticker_msg_ids[0])
                                get_state().bot_messages.add(
                                    plan.group_id,
                                    f"[发送表情：{plan.reply_result['stickers'][0].display_label}]",
                                )
                    if delivered and not plan.reply_result.get("cancelled_reason"):
                        # 排队超耐心取消的轮零发送：确认冷却/统计会把
                        # 未发送写进已发送，违反 confirm 的传输成功前提。
                        confirm_boredom_sent(plan, stats_tracker)
                except Exception:
                    logger.warning(
                        "awakening_boredom: failed for group %s", plan.group_id, exc_info=True
                    )
            try:
                record_job_result(job_id, True)
            except Exception:
                pass
        except Exception as exc:
            try:
                record_job_result(job_id, False, str(exc)[:500])
            except Exception:
                pass
            raise

    sched.add_job(
        _wrapped_boredom_check,
        "interval",
        seconds=interval,
        id=job_id,
        name=job_id,
        replace_existing=True,
    )
    logger.info("awakening: boredom scan job registered (interval=%ds)", interval)
    return interval


def reload_awakening_and_reschedule() -> int | None:
    """「重载 awakening.toml → 同一 job ID 重注册扫描任务」的唯一入口，
    mtime 轮询与 awakening_reload 动作共用；返回生效的扫描周期秒数。"""
    reload_config()
    return register_boredom_scan_job()


def reload_boredom_groups() -> None:
    """重载 opt-in 集合并清理由此取消 opt-in 群的唤醒状态。

    供 web-admin 写入触发的 mtime 轮询使用；进程内命令路径
    （/awakening boredom off）直接调用 clear_boredom_state 清除。
    """
    before = set(boredom_enabled_groups.all_groups(reload=False))
    boredom_enabled_groups.load()
    removed = before - set(boredom_enabled_groups.all_groups(reload=False))
    state = get_state()
    for gid in removed:
        state.clear_boredom_state(gid)


def register_awakening_commands(on_command) -> None:
    cmd = on_command("awakening", priority=10, block=True)

    @cmd.handle()
    async def _(event):
        if getattr(event, "group_id", None) is None:
            await cmd.finish("该命令仅支持群聊")

        group_id = event.group_id
        text = str(event.get_message()).strip()
        args = _strip_command_name(text, "awakening").strip()
        tokens = [item for item in args.split() if item]
        action = tokens[0].lower() if tokens else "status"

        cfg = get_config()
        settings = cfg.resolve_group(group_id)

        if action in {"status", "状态", ""}:
            lines = ["唤醒模块状态："]
            for rule_name, label in AWAKENING_RULES:
                enabled = rule_switch.is_enabled(group_id, rule_name)
                lines.append(f"  [{('ON' if enabled else 'OFF')}] {label} ({rule_name})")

            lines.append("")
            lines.append(f"唤醒延长: {settings.extend_duration}s")
            lines.append(f"兴趣话题: {settings.interest_topics or '(未配置)'}")
            lines.append(f"兜底概率: {settings.fallback_probability}")
            lines.append(
                f"无聊沉寂: {settings.boredom_silence_seconds}s"
                f" / 概率 {settings.boredom_probability}"
            )
            lines.append(f"无聊检查间隔: {settings.boredom_check_interval}s")
            lines.append(f"相关性阈值: {settings.relevance_threshold} (>=1 关闭)")
            lines.append(f"答疑阈值: {settings.qa_threshold} (>=1 关闭)")
            if settings.boredom_dnd_start and settings.boredom_dnd_end:
                lines.append(f"免打扰: {settings.boredom_dnd_start}-{settings.boredom_dnd_end}")
            boredom_group = boredom_enabled_groups.contains(group_id, reload=False)
            lines.append(f"无聊唤醒群启用: {'是' if boredom_group else '否'}")
            await cmd.finish("\n".join(lines))

        if action in {"on", "开启", "启用"}:
            if not _is_admin(event):
                await cmd.finish("仅管理员可执行此操作")
            if len(tokens) < 2:
                await cmd.finish(
                    "用法: /awakening on <规则名>\n"
                    "可选: awakening_extend, awakening_interest, awakening_fallback, "
                    "awakening_boredom, awakening_relevance, awakening_qa"
                )
            rule_name = tokens[1]
            if rule_name not in AWAKENING_RULE_NAMES:
                await cmd.finish(f"未知规则: {rule_name}")
            from quickquip.app.message_pipeline import RULE_SWITCH_PATH
            from quickquip.common.config_writes import ConfigurationBusy
            try:
                rule_switch.set_enabled_locked(RULE_SWITCH_PATH, group_id, rule_name, True)
            except ConfigurationBusy:
                await cmd.finish("配置维护中，暂时无法修改唤醒规则开关，请稍后再试")
            await cmd.finish(f"已启用 {rule_name}")

        if action in {"off", "关闭", "禁用"}:
            if not _is_admin(event):
                await cmd.finish("仅管理员可执行此操作")
            if len(tokens) < 2:
                await cmd.finish("用法: /awakening off <规则名>")
            rule_name = tokens[1]
            if rule_name not in AWAKENING_RULE_NAMES:
                await cmd.finish(f"未知规则: {rule_name}")
            from quickquip.app.message_pipeline import RULE_SWITCH_PATH
            from quickquip.common.config_writes import ConfigurationBusy
            try:
                rule_switch.set_enabled_locked(RULE_SWITCH_PATH, group_id, rule_name, False)
            except ConfigurationBusy:
                await cmd.finish("配置维护中，暂时无法修改唤醒规则开关，请稍后再试")
            await cmd.finish(f"已禁用 {rule_name}")

        if action == "boredom":
            if not _is_admin(event):
                await cmd.finish("仅管理员可执行此操作")
            from quickquip.common.config_writes import ConfigurationBusy
            sub = tokens[1].lower() if len(tokens) >= 2 else ""
            if sub in {"on", "开启", "启用"}:
                try:
                    boredom_enabled_groups.add(group_id)
                except ConfigurationBusy:
                    await cmd.finish("配置维护中，暂时无法修改无聊唤醒开关，请稍后再试")
                await cmd.finish("本群无聊唤醒已开启。")
            if sub in {"off", "关闭", "禁用"}:
                try:
                    boredom_enabled_groups.remove(group_id)
                except ConfigurationBusy:
                    await cmd.finish("配置维护中，暂时无法修改无聊唤醒开关，请稍后再试")
                get_state().clear_boredom_state(group_id)
                await cmd.finish("本群无聊唤醒已关闭。")
            await cmd.finish("用法: /awakening boredom on|off")

        await cmd.finish(
            "用法: /awakening <command>\n"
            "  status        — 查看状态\n"
            "  on <rule>     — 启用规则（管理员）\n"
            "  off <rule>    — 禁用规则（管理员）\n"
            "  boredom on|off — 开关无聊唤醒群启用（管理员）\n"
            "可选规则: awakening_extend, awakening_interest, awakening_fallback,\n"
            "  awakening_boredom, awakening_relevance, awakening_qa"
        )


def setup(on_command) -> None:
    _ensure_llm_bindings()
    register_boredom_scan_job()
    register_awakening_commands(on_command)
