"""`/llm dream` 群聊后台整理指令与异步完成回执（严格限群聊）。"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import logging
from typing import Any

from quickquip.adapters.nonebot.command_parts._chat_utils import _allow_scope_management
from quickquip.common.admins import check_global_admin_authority
from quickquip.llm.auto_dream.status import build_auto_dream_group_status

logger = logging.getLogger(__name__)
_BEIJING_TZ = timezone(timedelta(hours=8))
_DREAM_RECEIPT_TASKS: set[asyncio.Task[Any]] = set()


def _get_bot():
    import nonebot

    return nonebot.get_bot()


def _fmt_bj_time(ts: float | None) -> str:
    if not ts:
        return "从未"
    return datetime.fromtimestamp(float(ts), tz=_BEIJING_TZ).strftime("%Y-%m-%d %H:%M")


def format_dream_status(svc, group_id: int | str) -> str:
    """只读格式化本群后台整理状态（底层委托 ``build_auto_dream_group_status``，零写库）。"""
    gid = str(group_id).strip()
    dream_svc = getattr(svc, "auto_dream_service", None)
    if dream_svc is not None:
        can_memory, _ = dream_svc.resolve_write_domains(gid)
        psvc = dream_svc.profile_service
        archive = dream_svc.chat_archive
    else:
        settings = svc.get_chat_settings(gid, chat_type="group")
        can_memory = bool(settings.memory_enabled)
        psvc = getattr(svc, "profile_service", None)
        from quickquip.app.message_pipeline import chat_archive as default_archive

        archive = default_archive

    snap = build_auto_dream_group_status(
        gid,
        config=svc.config,
        store=getattr(svc, "store", None),
        memory_enabled=can_memory,
        profile_service=psvc,
        chat_archive=archive,
    )

    if snap.explicit_flag is True:
        switch_text = "开（显式开启）"
    elif snap.explicit_flag is False:
        switch_text = "关（显式关闭）"
    else:
        switch_text = f"{'开' if snap.effective_enabled else '关'}（继承全局）"

    if snap.latest_run is not None:
        run_mode = "试跑" if snap.latest_run.get("dry_run") else "实跑"
        run_ts = snap.latest_run.get("finished_at") or snap.latest_run.get("started_at")
        run_status = snap.latest_run.get("status") or "unknown"
        last_run_text = f"{_fmt_bj_time(run_ts)}（{run_mode} / {run_status}）"
    elif snap.last_run_at:
        last_run_text = f"{_fmt_bj_time(snap.last_run_at)}（{snap.last_status or 'unknown'}）"
    else:
        last_run_text = "从未运行"

    if snap.pending_new_messages is None:
        pending_text = "未知（归档库不可用）"
    else:
        pending_text = (
            f"{snap.pending_new_messages} 条"
            f"（定时触发门槛 {snap.min_new_messages_threshold} 条）"
        )
        if snap.archive_uuid_drifted:
            pending_text += "；归档库已变更，下次整理时自动对账"

    mem_flag = "开" if snap.can_write_memory else "关"
    prof_flag = "开" if snap.can_write_profiles else "关"
    lines = [
        f"本群后台整理状态：{switch_text}",
        f"写侧域状态：记忆 {mem_flag} ｜ 成员档案 {prof_flag}",
        f"最近整理：{last_run_text}",
        (
            f"今日定时配额：本群 {snap.daily_runs}/{snap.max_group_runs_per_day}"
            f" ｜ 全局 {snap.global_daily_runs}/{snap.max_global_runs_per_day}"
        ),
        f"待消化新消息：{pending_text}",
    ]
    if not snap.can_write_memory and not snap.can_write_profiles:
        lines.append("提示：记忆与成员档案写侧均已关闭，定时与手动整理将直接跳过。")
    return "\n".join(lines)


def format_dream_history(svc, group_id: int | str, limit: int = 5) -> str:
    gid = str(group_id).strip()
    store = getattr(svc, "store", None)
    runs = store.list_auto_dream_runs(group_id=gid, limit=limit) if store is not None else []
    if not runs:
        return "本群暂无后台整理运行记录。"

    lines = [f"本群最近 {len(runs)} 次后台整理记录："]
    for row in runs:
        short_id = str(row.get("id") or "")[:11]
        trigger = "手动" if row.get("trigger_kind") == "manual" else "定时"
        mode = "试跑" if row.get("dry_run") else "实跑"
        status = str(row.get("status") or "unknown")
        reverted = " [已回滚]" if row.get("reverted_at") is not None else ""
        started = float(row.get("started_at") or 0.0)
        finished = row.get("finished_at")
        dur = (
            f"{max(0.0, float(finished) - started):.1f}s"
            if finished is not None
            else "运行中"
        )
        mc = int(row.get("memory_created") or 0)
        mu = int(row.get("memory_updated") or 0)
        md = int(row.get("memory_deleted") or 0)
        mbc = int(row.get("member_created") or 0)
        fc = int(row.get("fact_created") or 0)
        fu = int(row.get("fact_updated") or 0)
        fr = int(row.get("fact_retired") or 0)
        member_part = f" ｜ 新建成员 {mbc}" if mbc > 0 else ""
        lines.append(
            f"- {short_id} [{trigger}/{mode}] {status}{reverted} ({dur}) "
            f"记忆 +{mc}/~{mu}/-{md} ｜ 档案 +{fc}/~{fu}/-{fr}{member_part}"
        )
    return "\n".join(lines)


def _format_dream_receipt(
    run_id: str,
    dry_run: bool,
    result: dict[str, Any] | None,
    error: str = "",
) -> str:
    short_id = str(run_id or "")[:11]
    mode = "试跑" if dry_run else "实跑"
    if error:
        return f"后台整理（{mode}）执行异常｜Run {short_id}｜状态：{error}"
    if not isinstance(result, dict):
        return f"后台整理（{mode}）已结束｜Run {short_id}"
    status = str(result.get("status") or "unknown")
    mc = int(result.get("memory_created") or 0)
    mu = int(result.get("memory_updated") or 0)
    md = int(result.get("memory_deleted") or 0)
    mbc = int(result.get("member_created") or 0)
    fc = int(result.get("fact_created") or 0)
    fu = int(result.get("fact_updated") or 0)
    fr = int(result.get("fact_retired") or 0)
    member_part = f" ｜ 新建成员 {mbc}" if mbc > 0 else ""
    return (
        f"后台整理已结束（{mode}）｜Run {short_id}｜状态：{status}\n"
        f"记忆：+{mc} / ~{mu} / -{md} ｜ 成员档案：+{fc} / ~{fu} / -{fr}{member_part}"
    )


async def _send_dream_group_receipt(group_id: str, text: str) -> None:
    try:
        bot = _get_bot()
        await bot.send_group_msg(group_id=int(group_id), message=text)
    except Exception:
        logger.debug(
            "auto_dream: failed to send completion receipt to group %s",
            group_id,
            exc_info=True,
        )


def _schedule_dream_receipt(
    group_id: str,
    run_id: str,
    dry_run: bool,
    run_task: asyncio.Task[Any],
) -> None:
    async def _watch() -> None:
        try:
            result = await run_task
            receipt = _format_dream_receipt(run_id, dry_run, result)
        except asyncio.CancelledError:
            receipt = _format_dream_receipt(run_id, dry_run, None, error="cancelled")
        except Exception as exc:
            receipt = _format_dream_receipt(run_id, dry_run, None, error=type(exc).__name__)
        await _send_dream_group_receipt(group_id, receipt)

    watcher = asyncio.create_task(_watch(), name=f"quickquip-auto-dream-receipt-{run_id[:11]}")
    _DREAM_RECEIPT_TASKS.add(watcher)
    watcher.add_done_callback(_DREAM_RECEIPT_TASKS.discard)


async def handle_dream_command(
    llm_cmd,
    svc,
    event,
    *,
    chat_id,
    chat_type: str,
    sub_tokens: list[str],
) -> None:
    if chat_type != "group":
        await llm_cmd.finish("后台整理功能仅支持群聊")

    gid = str(chat_id).strip()
    lower_tokens = [tok.lower() for tok in sub_tokens]

    if not lower_tokens or lower_tokens == ["status"]:
        await llm_cmd.finish(format_dream_status(svc, gid))

    action = lower_tokens[0]

    if action in {"on", "off", "reset"} and len(lower_tokens) == 1:
        if not _allow_scope_management(event):
            await llm_cmd.finish("仅管理员可执行此操作")
        store = getattr(svc, "store", None)
        if store is None:
            await llm_cmd.finish("LLM 存储不可用")
        if action == "reset":
            store.delete_auto_dream_group_flag(gid)
            prefix = "已恢复本群后台整理开关为继承全局。"
        elif action == "on":
            store.set_auto_dream_group_flag(gid, True)
            prefix = "已开启本群后台整理。"
        else:
            store.set_auto_dream_group_flag(gid, False)
            prefix = "已关闭本群后台整理。"
        await llm_cmd.finish(f"{prefix}\n{format_dream_status(svc, gid)}")

    if action == "history":
        if not _allow_scope_management(event):
            await llm_cmd.finish("仅管理员可执行此操作")
        limit = 5
        if len(lower_tokens) > 2:
            await llm_cmd.finish("用法：/llm dream history [1-10]")
        if len(lower_tokens) == 2:
            try:
                limit = int(lower_tokens[1])
            except ValueError:
                await llm_cmd.finish("用法：/llm dream history [1-10]")
            limit = max(1, min(limit, 10))
        await llm_cmd.finish(format_dream_history(svc, gid, limit=limit))

    if action == "run":
        if not check_global_admin_authority(event, command="/llm dream run"):
            await llm_cmd.finish("仅全局管理员可执行 /llm dream run")
        dry_run = False
        rescan_tail = False
        for flag in lower_tokens[1:]:
            if flag == "--dry-run":
                dry_run = True
            elif flag in {"--rescan", "--rescan-tail"}:
                rescan_tail = True
            else:
                await llm_cmd.finish(
                    "用法：/llm dream run [--dry-run] [--rescan|--rescan-tail]"
                )
        dream_svc = getattr(svc, "auto_dream_service", None)
        if dream_svc is None:
            await llm_cmd.finish("后台整理服务尚未就绪")
        start_res = dream_svc.start_manual_run(
            gid, dry_run=dry_run, rescan_tail=rescan_tail
        )
        if not start_res.ok:
            await llm_cmd.finish(start_res.message or f"无法启动后台整理（{start_res.status}）")
        if start_res.task is not None:
            _schedule_dream_receipt(gid, start_res.run_id, dry_run, start_res.task)
        mode_desc = "试跑" if dry_run else "实跑"
        rescan_desc = "，重扫近期窗口" if rescan_tail else ""
        await llm_cmd.finish(
            f"已启动后台整理（{mode_desc}{rescan_desc}），"
            f"Run ID：{start_res.run_id}，完成后将发送简短回执。"
        )

    await llm_cmd.finish(
        "用法：/llm dream [status|on|off|reset|history [1-10]|run [--dry-run] [--rescan]]"
    )
