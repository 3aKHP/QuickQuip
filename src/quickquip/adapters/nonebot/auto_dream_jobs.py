"""NoneBot adapter jobs and OneBot role-roster bridge for auto-dream."""

from __future__ import annotations

import logging

from quickquip.app.message_pipeline import (
    _ensure_llm_bindings,
    get_llm_service,
)

logger = logging.getLogger(__name__)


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


__all__ = [
    "_fetch_group_role_roster",
    "_run_auto_dream_scan",
    "register_auto_dream_scan_job",
]
