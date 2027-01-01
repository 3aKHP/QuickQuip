from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path

from quickquip.app.message_pipeline import (
    STATS_PATH,
    _ensure_llm_bindings,
    close_persistent_stores,
    ensure_profiles_initialized,
    get_llm_service,
    save_all,
    stats_tracker,
    RULE_SWITCH_PATH,
    rule_switch,
    daily_enabled_groups,
    daily_briefing_enabled_groups,
    weekly_enabled_groups,
    monthly_enabled_groups,
    sticker_curator,
    tieba_service,
)
from quickquip.adapters.nonebot.awakening_plugin import (
    boredom_enabled_groups,
    get_state as get_awakening_state,
    register_boredom_scan_job,
    reload_awakening_and_reschedule,
    reload_boredom_groups,
)
from quickquip.adapters.nonebot.web_admin_actions import (
    BOOT_ID,
    process_web_admin_actions,
    recover_stale_actions_on_startup,
)
from quickquip.chat.awakening.config import (
    load_awakening_config,
    set_config as set_awakening_config,
)
from quickquip.common.fs_durability import durable_write
from quickquip.common.paths import CONFIG_AWAKENING_TOML

logger = logging.getLogger(__name__)

_DEFAULT_SAVE_ALL = save_all

# 记录各状态文件上次已知的 stat 签名，用于检测 web-admin 的外部写入
_watched: dict[str, tuple[int, int, int] | None] = {}


def _stat_sig(path: Path) -> tuple[int, int, int] | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_ino, st.st_mtime_ns, st.st_size)


def _init_mtimes() -> None:
    """启动时记录初始 stat 签名，避免首次轮询误判为变化。"""
    for path in (
        RULE_SWITCH_PATH,
        CONFIG_AWAKENING_TOML,
        daily_enabled_groups.path,
        daily_briefing_enabled_groups.path,
        weekly_enabled_groups.path,
        monthly_enabled_groups.path,
        boredom_enabled_groups.path,
    ):
        _watched[str(path)] = _stat_sig(Path(path))


def _state_checks():
    return [
        (RULE_SWITCH_PATH, lambda: rule_switch.load(RULE_SWITCH_PATH)),
        (CONFIG_AWAKENING_TOML, reload_awakening_and_reschedule),
        (daily_enabled_groups.path, daily_enabled_groups.load),
        (daily_briefing_enabled_groups.path, daily_briefing_enabled_groups.load),
        (weekly_enabled_groups.path, weekly_enabled_groups.load),
        (monthly_enabled_groups.path, monthly_enabled_groups.load),
        (boredom_enabled_groups.path, reload_boredom_groups),
    ]


def _reload_if_changed() -> None:
    """检测状态文件是否被 web-admin 进程修改，有变化则 reload。"""
    for path, reload_fn in _state_checks():
        key = str(path)
        sig = _stat_sig(Path(path))
        if sig is None:
            continue
        if sig != _watched.get(key):
            try:
                reload_fn()
            except Exception:
                logger.warning("failed to reload %s", path, exc_info=True)
            else:
                _watched[key] = sig
                logger.info("reloaded %s after external change", path)


_DEFAULT_RELOAD_IF_CHANGED = _reload_if_changed


def _read_changed_state_snapshot() -> list[tuple[str, str, tuple[int, int, int], object]]:
    """在后台线程检测并读取变更的状态文件，不在事件循环外修改内存引用。"""
    updates: list[tuple[str, str, tuple[int, int, int], object]] = []
    for path, kind in (
        (RULE_SWITCH_PATH, "rule_switch"),
        (CONFIG_AWAKENING_TOML, "awakening"),
        (daily_enabled_groups.path, "daily"),
        (daily_briefing_enabled_groups.path, "briefing"),
        (weekly_enabled_groups.path, "weekly"),
        (monthly_enabled_groups.path, "monthly"),
        (boredom_enabled_groups.path, "boredom"),
    ):
        target = Path(path)
        sig = _stat_sig(target)
        key = str(path)
        if sig is None or sig == _watched.get(key):
            continue
        if kind == "awakening":
            try:
                cfg = load_awakening_config(target)
            except Exception:
                logger.warning("failed to read %s for state sync", path, exc_info=True)
                continue
            updates.append((key, kind, sig, cfg))
            continue
        try:
            data = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            logger.warning("failed to read %s for state sync", path, exc_info=True)
            continue
        updates.append((key, kind, sig, data))
    return updates


def _apply_state_snapshot(updates: list[tuple[str, str, tuple[int, int, int], object]]) -> None:
    """在事件循环原子替换内存状态引用；仅在成功应用后推进 _watched 签名。"""
    opt_in_stores = {
        "daily": daily_enabled_groups,
        "briefing": daily_briefing_enabled_groups,
        "weekly": weekly_enabled_groups,
        "monthly": monthly_enabled_groups,
    }
    for key, kind, sig, data in updates:
        try:
            if kind == "rule_switch":
                if not isinstance(data, dict):
                    logger.warning("skipping non-dict rule_switch payload from %s", key)
                    continue
                rule_switch.from_dict(data)
                rule_switch._saved = rule_switch.to_dict()
                rule_switch._stat_sig = sig
            elif kind == "awakening":
                if data is None:
                    reload_awakening_and_reschedule()
                else:
                    set_awakening_config(data)
                    register_boredom_scan_job()
            elif kind == "boredom":
                if data is None:
                    reload_boredom_groups()
                else:
                    if not isinstance(data, dict):
                        logger.warning("skipping non-dict boredom payload from %s", key)
                        continue
                    raw_enabled = data.get("enabled", [])
                    if not isinstance(raw_enabled, list):
                        logger.warning("skipping malformed boredom payload from %s", key)
                        continue
                    before = set(boredom_enabled_groups.all_groups(reload=False))
                    groups: set[str] = set()
                    for raw in raw_enabled:
                        entry = boredom_enabled_groups._load_entry(raw)
                        if entry is not None:
                            groups.add(entry)
                    boredom_enabled_groups._groups = groups
                    boredom_enabled_groups._stat_sig = sig
                    removed = before - groups
                    state = get_awakening_state()
                    for gid in removed:
                        state.clear_boredom_state(gid)
            elif kind in opt_in_stores:
                if not isinstance(data, dict):
                    logger.warning("skipping non-dict opt-in payload from %s", key)
                    continue
                store = opt_in_stores[kind]
                raw_enabled = data.get("enabled", [])
                if not isinstance(raw_enabled, list):
                    logger.warning("skipping malformed opt-in payload from %s", key)
                    continue
                groups = set()
                for raw in raw_enabled:
                    entry = store._load_entry(raw)
                    if entry is not None:
                        groups.add(entry)
                store._groups = groups
                store._stat_sig = sig
            _watched[key] = sig
            logger.info("reloaded %s after external change", key)
        except Exception:
            logger.warning("failed to reload %s", key, exc_info=True)


async def _fetch_group_role_roster(
    group_id: str,
) -> tuple[set[str], set[str], str] | None:
    """Refresh group owner/admin roster and bot_self_id via OneBot get_group_member_list."""
    try:
        import nonebot

        bot = nonebot.get_bot()
    except Exception:
        return None
    try:
        members = await bot.get_group_member_list(group_id=int(group_id))
    except Exception:
        logger.warning(
            "auto_dream: get_group_member_list failed for group=%s", group_id, exc_info=True
        )
        return None
    owners: set[str] = set()
    admins: set[str] = set()
    for item in members or ():
        if not isinstance(item, dict):
            continue
        uid = str(item.get("user_id") or "").strip()
        role = str(item.get("role") or "").strip().lower()
        if not uid:
            continue
        if role == "owner":
            owners.add(uid)
        elif role == "admin":
            admins.add(uid)
    bot_self_id = str(getattr(bot, "self_id", "") or "").strip()
    return owners, admins, bot_self_id


async def _run_auto_dream_scan() -> None:
    from quickquip.adapters.nonebot.scheduler_plugin import record_job_result

    try:
        _ensure_llm_bindings()
        svc = get_llm_service()
        dream_scheduler = getattr(svc, "auto_dream_scheduler", None)
        if dream_scheduler is not None:
            await dream_scheduler.tick()
        try:
            record_job_result("auto_dream_scan", True)
        except Exception:
            pass
    except Exception as exc:
        try:
            record_job_result("auto_dream_scan", False, str(exc)[:500])
        except Exception:
            pass
        raise


def register_auto_dream_scan_job(interval_minutes: int | None = None) -> int | None:
    """Register or reschedule the APScheduler interval job ``auto_dream_scan``."""
    try:
        from nonebot_plugin_apscheduler import scheduler
    except ModuleNotFoundError:
        return None
    from quickquip.llm.auto_dream.config import AUTO_DREAM_RANGES

    if interval_minutes is None:
        svc = get_llm_service()
        cfg = getattr(getattr(svc, "config", None), "auto_dream", None)
        minutes = int(getattr(cfg, "tick_interval_minutes", 15) or 15)
    else:
        minutes = int(interval_minutes)
    min_tick, max_tick = AUTO_DREAM_RANGES["tick_interval_minutes"]
    minutes = max(min_tick, min(minutes, max_tick))
    scheduler.add_job(
        _run_auto_dream_scan,
        "interval",
        minutes=minutes,
        id="auto_dream_scan",
        name="auto_dream_scan",
        replace_existing=True,
    )
    return minutes


async def _shutdown_llm_service(svc, *, timeout: float = 6.0) -> None:
    try:
        await svc.shutdown(timeout=timeout)
    except TypeError:
        await asyncio.wait_for(svc.shutdown(), timeout=timeout)


def register_lifecycle(driver) -> None:
    @driver.on_startup
    async def _startup_llm_runtime():
        ensure_profiles_initialized()
        _ensure_llm_bindings()
        svc = get_llm_service()
        dream_service = getattr(svc, "auto_dream_service", None)
        if dream_service is not None:
            dream_service.boot_id = BOOT_ID
            dream_service.set_role_roster_fetcher(_fetch_group_role_roster)
        await svc.startup(background=True)
        from quickquip.adapters.nonebot.config_control import start_configuration_control
        start_configuration_control(svc)
        try:
            recover_stale_actions_on_startup()
        except Exception:
            logger.exception("web admin action recovery failed")
        # 崩溃恢复（§5.5）：新 Bot 进程补齐未关闭 Loop 与中断的 auto_dream Run；
        # Web 只做迁移/查询，不代替 Bot 宣判活跃任务。
        if svc.store is not None:
            try:
                report = svc.store.recover_unfinished_loops()
                if report.closed_loops:
                    logger.info(
                        "agent loop recovery closed %d loops (tools=%d/%d, deliveries=%d/%d)",
                        len(report.closed_loops),
                        len(report.tools_not_executed),
                        len(report.tools_indeterminate),
                        len(report.deliveries_skipped),
                        len(report.deliveries_unknown),
                    )
            except Exception:
                logger.exception("agent loop recovery failed")
            try:
                dream_recovery = svc.store.recover_unfinished_runs(BOOT_ID)
                if dream_recovery.get("recovered_runs"):
                    logger.info(
                        "auto_dream recovery closed %d orphaned run(s) "
                        "(indeterminate_mutations=%d)",
                        dream_recovery["recovered_runs"],
                        dream_recovery.get("indeterminate_mutations", 0),
                    )
            except Exception:
                logger.exception("auto_dream run recovery failed")
        try:
            register_auto_dream_scan_job()
        except Exception:
            logger.exception("auto_dream_scan job registration failed")
        await tieba_service.startup()
        await sticker_curator.startup()
        _init_mtimes()

    @driver.on_shutdown
    async def _save_on_shutdown():
        svc = get_llm_service()
        try:
            from quickquip.adapters.nonebot.config_control import stop_configuration_control
            await stop_configuration_control()
            try:
                save_all()
            except Exception:
                logger.exception("shutdown save_all failed")
            try:
                await asyncio.wait_for(tieba_service.shutdown(), timeout=2.0)
            except asyncio.TimeoutError:
                logger.warning("tieba_service.shutdown timed out during shutdown")
            except Exception:
                logger.exception("tieba_service.shutdown failed")
            try:
                await sticker_curator.shutdown(timeout=3.0)
            except Exception:
                logger.exception("sticker_curator.shutdown failed")
            dream_scheduler = getattr(svc, "auto_dream_scheduler", None)
            if dream_scheduler is not None:
                try:
                    await dream_scheduler.shutdown(timeout=3.0)
                except Exception:
                    logger.exception("auto_dream_scheduler.shutdown failed")
            try:
                await _shutdown_llm_service(svc, timeout=6.0)
            except asyncio.TimeoutError:
                logger.warning("llm_service.shutdown timed out during shutdown")
            except Exception:
                logger.exception("llm_service.shutdown failed")
        finally:
            await close_persistent_stores()

    try:
        from nonebot_plugin_apscheduler import scheduler

        async def _auto_save_with_result() -> None:
            from quickquip.adapters.nonebot.scheduler_plugin import record_job_result

            try:
                if save_all is _DEFAULT_SAVE_ALL:
                    # Capture immutable JSON bytes on the event loop, write off-loop.
                    payload = json.dumps(
                        stats_tracker.to_dict(), ensure_ascii=False, indent=2
                    ).encode("utf-8")
                    await asyncio.to_thread(durable_write, STATS_PATH, payload)
                    stats_tracker._stat_sig = _stat_sig(Path(STATS_PATH))
                else:
                    await asyncio.to_thread(save_all)
                try:
                    record_job_result("persistence_auto_save", True)
                except Exception:
                    pass
            except Exception as exc:
                try:
                    record_job_result("persistence_auto_save", False, str(exc)[:500])
                except Exception:
                    pass
                raise

        async def _state_sync_with_result() -> None:
            from quickquip.adapters.nonebot.scheduler_plugin import record_job_result

            try:
                if _reload_if_changed is _DEFAULT_RELOAD_IF_CHANGED:
                    updates = await asyncio.to_thread(_read_changed_state_snapshot)
                    if updates:
                        _apply_state_snapshot(updates)
                else:
                    await asyncio.to_thread(_reload_if_changed)
                try:
                    record_job_result("web_admin_state_sync", True)
                except Exception:
                    pass
            except Exception as exc:
                try:
                    record_job_result("web_admin_state_sync", False, str(exc)[:500])
                except Exception:
                    pass
                raise

        async def _action_queue_with_result() -> None:
            from quickquip.adapters.nonebot.scheduler_plugin import record_job_result

            try:
                await process_web_admin_actions()
                try:
                    record_job_result("web_admin_action_queue", True)
                except Exception:
                    pass
            except Exception as exc:
                try:
                    record_job_result("web_admin_action_queue", False, str(exc)[:500])
                except Exception:
                    pass
                raise

        scheduler.add_job(
            _auto_save_with_result,
            "interval",
            minutes=5,
            id="persistence_auto_save",
            name="persistence_auto_save",
            replace_existing=True,
        )
        scheduler.add_job(
            _state_sync_with_result,
            "interval",
            seconds=30,
            id="web_admin_state_sync",
            name="web_admin_state_sync",
            replace_existing=True,
        )
        scheduler.add_job(
            _action_queue_with_result,
            "interval",
            seconds=5,
            id="web_admin_action_queue",
            name="web_admin_action_queue",
            replace_existing=True,
        )
    except ModuleNotFoundError:
        pass
