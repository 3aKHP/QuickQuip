from __future__ import annotations

import asyncio
import logging
import re
import uuid
from typing import Any

from quickquip.app.message_pipeline import (
    _ensure_llm_bindings,
    get_llm_service,
    reload_chat_rules_pipeline,
)
from quickquip.app.web.action_queue import WebAdminAction, action_queue
from quickquip.chat.daily_briefing import normalize_period
from quickquip.common.sanitize import sanitize_error_message
from quickquip.llm.auto_dream.config import AUTO_DREAM_RANGES
from quickquip.llm.auto_dream.service import is_valid_group_scope
from quickquip.llm.epoch_snapshot import build_epoch_snapshot
from quickquip.llm.store_parts.agent_records import HistoryMutation, StaleRevision

logger = logging.getLogger(__name__)
BOOT_ID = uuid.uuid4().hex
_HEARTBEAT_INTERVAL_SECONDS = 30.0
_SCOPE_KEY_RE = re.compile(r"^(?:\d{5,12}|private:\d{5,15})$")
_WEB_ADMIN_HEALTH_SCOPE = "__web_admin__"


def _chat_type(scope_key: str) -> str:
    return "private" if scope_key.startswith("private:") else "group"


def _chat_id(scope_key: str) -> str:
    if scope_key == _WEB_ADMIN_HEALTH_SCOPE:
        return scope_key
    return scope_key.removeprefix("private:")


def _validate_scope(scope_key: Any) -> str:
    key = str(scope_key or "").strip()
    if not _SCOPE_KEY_RE.match(key):
        raise ValueError("scope_key must be 5-12 digits or 'private:USER_ID'")
    return key


def _normalize_health_scope(scope_key: Any) -> str:
    key = str(scope_key or "").strip()
    if not key or key == _WEB_ADMIN_HEALTH_SCOPE:
        return _WEB_ADMIN_HEALTH_SCOPE
    return _validate_scope(key)


def _get_bot():
    import nonebot

    return nonebot.get_bot()


async def _execute_runtime_action(action: WebAdminAction) -> dict[str, Any]:
    _ensure_llm_bindings()
    svc = get_llm_service()

    if action.action_type == "llm_reload":
        config = await svc.reload_runtime(background=True)
        return {"ok": not bool(config.load_error), "load_error": config.load_error}

    if action.action_type == "mcp_reload":
        await svc.reload_mcp(background=False)
        return {"ok": True, "status": svc.format_mcp_status(verbose=True)}

    if action.action_type == "personas_reload":
        count, error = svc.reload_personas()
        return {"ok": error is None, "count": count, "error": error}

    if action.action_type == "rules_reload":
        summary = reload_chat_rules_pipeline()
        return {"ok": True, "summary": summary}

    if action.action_type == "awakening_reload":
        # 「重载配置 → 同一 job ID 重注册」共享入口，新扫描周期立即生效
        from quickquip.adapters.nonebot.awakening_plugin import reload_awakening_and_reschedule

        scan_interval = reload_awakening_and_reschedule()
        summary = reload_chat_rules_pipeline()
        return {"ok": True, "summary": summary, "boredom_scan_interval": scan_interval}

    if action.action_type == "scheduler_reload":
        # Web 管理端增删改定时消息后，重读 JSON 并重注册 APScheduler job
        from quickquip.adapters.nonebot.scheduler_plugin import reload_scheduled_message_jobs

        return {"ok": True, "registered": reload_scheduled_message_jobs()}

    if action.action_type == "health_check":
        scope_key = _normalize_health_scope(action.payload.get("scope_key"))
        verbose = bool(action.payload.get("verbose", False))
        text = await svc.format_health(
            _chat_id(scope_key), chat_type=_chat_type(scope_key), verbose=verbose
        )
        return {"ok": True, "text": text}

    if action.action_type == "epoch_snapshot":
        # 纪元看板实时态：锚点全量 + 窗口计量 + 生效参数 + 最近信封分解（只读）。
        # 逐键 SQLite 读 + token 估算可能数百毫秒，移出 bot 事件循环执行。
        return await asyncio.to_thread(build_epoch_snapshot, svc)

    if action.action_type == "clear_context":
        scope_key = _validate_scope(action.payload.get("scope_key"))
        deleted = svc.clear_context(_chat_id(scope_key), chat_type=_chat_type(scope_key))
        return {"deleted": deleted}

    if action.action_type == "delete_context_message":
        scope_key = _validate_scope(action.payload.get("scope_key"))
        message_id = str(action.payload.get("message_id") or "").strip()
        if not message_id:
            raise ValueError("message_id is required")
        deleted = svc.delete_message_from_context(scope_key, message_id)
        return {"deleted": deleted}

    if action.action_type == "delete_conversation_row":
        # Web 会话视图的行删除（§9.3）：assistant 主行 = 删除该 Turn 全部
        # 正文范围与交付内容；user 触发行 = 整 Loop 删除。经 action queue
        # 由 Bot 进程执行领域操作，禁止 Web 侧原始单表 DELETE。
        scope_key = _validate_scope(action.payload.get("scope_key"))
        row_id = int(action.payload.get("row_id") or 0)
        if row_id <= 0:
            raise ValueError("row_id is required")
        row = svc.store.conversation_row_by_id(scope_key, row_id)
        if row is None:
            return {"deleted": False}
        if row["role"] == "user":
            deleted = svc.store.delete_loop_by_anchor(scope_key, row_id)
        else:
            deleted = svc.store.delete_turn_by_message_row(scope_key, row_id)
        if deleted:
            bump = getattr(svc, "_bump_scope_generation", None)
            if callable(bump):
                bump(scope_key, HistoryMutation.DELETE)
            else:
                for attempt in range(5):
                    _, revision = svc.store.agent_scope_state(scope_key)
                    try:
                        svc.store.mutate_history(scope_key, revision, HistoryMutation.DELETE)
                        break
                    except StaleRevision:
                        if attempt + 1 >= 5:
                            raise
        return {"deleted": bool(deleted)}

    if action.action_type == "auto_dream_cancel_scope":
        group_id = str(action.payload.get("group_id") or "").strip()
        if not group_id.isdigit():
            raise ValueError("group_id is required")
        runner = getattr(svc, "subagent_runner", None)
        cancelled = runner.cancel_for_scope(group_id) if runner is not None else 0
        return {"ok": True, "group_id": group_id, "cancelled": int(cancelled or 0)}

    if action.action_type == "auto_dream_now":
        return _execute_auto_dream_now(svc, action.payload)

    if action.action_type == "sticker_auto_tag":
        return await _execute_sticker_auto_tag(svc, action.payload)

    raise ValueError(f"unknown runtime action: {action.action_type}")


def _execute_auto_dream_now(svc: Any, payload: dict[str, Any]) -> dict[str, Any]:
    """非阻塞派发一次手动后台整理或试跑：毫秒级返回 run_id，绝不阻塞动作队列。"""
    group_id = str(payload.get("group_id") or "").strip()
    if not is_valid_group_scope(group_id):
        return {
            "ok": False,
            "status": "invalid_scope",
            "error": "仅支持纯数字群聊作用域，不支持私聊",
        }
    dry_run = bool(payload.get("dry_run", False))
    rescan_tail = bool(payload.get("rescan_tail", False))
    raw_max_scan = payload.get("max_scan_messages")
    max_scan_messages: int | None = None
    if raw_max_scan is not None:
        if isinstance(raw_max_scan, bool):
            raise ValueError("max_scan_messages must be an integer")
        try:
            parsed_scan = int(raw_max_scan)
        except (TypeError, ValueError) as exc:
            raise ValueError("max_scan_messages must be an integer") from exc
        min_scan, max_scan = AUTO_DREAM_RANGES["max_scan_messages"]
        if parsed_scan < min_scan or parsed_scan > max_scan:
            raise ValueError(
                f"max_scan_messages must be between {min_scan} and {max_scan}"
            )
        max_scan_messages = parsed_scan

    dream_svc = getattr(svc, "auto_dream_service", None)
    if dream_svc is None:
        return {
            "ok": False,
            "status": "disabled",
            "error": "后台整理服务尚未就绪",
            "group_id": group_id,
            "dry_run": dry_run,
        }

    start_res = dream_svc.start_manual_run(
        group_id,
        dry_run=dry_run,
        rescan_tail=rescan_tail,
        max_scan_messages=max_scan_messages,
    )
    if start_res.ok:
        return {
            "ok": True,
            "run_id": start_res.run_id,
            "status": "started",
            "group_id": group_id,
            "dry_run": dry_run,
            "rescan_tail": rescan_tail,
        }
    return {
        "ok": False,
        "status": start_res.status,
        "error": start_res.message,
        "group_id": group_id,
        "dry_run": dry_run,
    }


async def _execute_sticker_auto_tag(svc: Any, payload: dict[str, Any]) -> dict[str, Any]:
    """在 Bot 进程内经 BACKGROUND 调度与乐观锁完成 Web Admin 上传表情的异步打标。"""
    sticker_id = int(payload.get("sticker_id") or 0)
    expected_version = int(payload.get("expected_version") or 0)
    if sticker_id <= 0 or expected_version <= 0:
        raise ValueError("sticker_id and expected_version are required")

    from quickquip.app.message_pipeline import sticker_service
    from quickquip.llm.sticker_vlm import LLMStickerVlmJudge
    from quickquip.stickers.sanitize import normalize_auto_label
    from quickquip.stickers.store import StickerConflictError

    record = await asyncio.to_thread(sticker_service.store.get_by_id, sticker_id)
    if record is None:
        return {"ok": True, "status": "deleted_before_tag"}
    if record.version != expected_version:
        return {
            "ok": True,
            "status": "skipped_stale_version",
            "current_version": record.version,
        }
    if record.preview_truncated:
        return {"ok": True, "status": "skipped_truncated_animated"}

    preview_bytes = await asyncio.to_thread(sticker_service.read_preview_bytes, record)
    if not preview_bytes:
        return {"ok": False, "status": "missing_preview"}

    judge = LLMStickerVlmJudge(lambda: svc.config)
    verdict = await judge.judge_sticker(
        scope_key=record.scope_key,
        preview_bytes=preview_bytes,
        is_animated=record.is_animated,
        frame_count=record.frame_count,
        preview_truncated=record.preview_truncated,
        summary="",
        context_lines=(),
        usage_feature="sticker_admin_tag",
    )
    if verdict.status != "accept":
        return {"ok": False, "status": verdict.status, "reason": verdict.reason}

    candidate_label = normalize_auto_label(verdict.label, short_hash=record.sha256[:8])
    try:
        updated = await asyncio.to_thread(
            sticker_service.update_metadata,
            sticker_id,
            expected_version=expected_version,
            label=candidate_label,
            desc=verdict.desc,
            tags=verdict.tags,
            emotion=verdict.emotion,
            use_when=verdict.use_when,
            avoid=verdict.avoid,
            status="active",
        )
    except StickerConflictError as exc:
        if exc.code == "version_conflict":
            return {"ok": True, "status": "skipped_stale_version"}
        if exc.code == "duplicate_label":
            fallback_label = normalize_auto_label(
                f"{candidate_label}_{record.sha256[:4]}",
                short_hash=record.sha256[:8],
            )
            try:
                updated = await asyncio.to_thread(
                    sticker_service.update_metadata,
                    sticker_id,
                    expected_version=expected_version,
                    label=fallback_label,
                    desc=verdict.desc,
                    tags=verdict.tags,
                    emotion=verdict.emotion,
                    use_when=verdict.use_when,
                    avoid=verdict.avoid,
                    status="active",
                )
            except StickerConflictError as retry_exc:
                if retry_exc.code == "version_conflict":
                    return {"ok": True, "status": "skipped_stale_version"}
                return {"ok": False, "status": "conflict", "reason": str(retry_exc)}
            except ValueError as retry_val_exc:
                return {"ok": False, "status": "rejected_metadata", "reason": str(retry_val_exc)}
        else:
            return {"ok": False, "status": "conflict", "reason": str(exc)}
    except ValueError as exc:
        return {"ok": False, "status": "rejected_metadata", "reason": str(exc)}

    if updated is None:
        return {"ok": True, "status": "deleted_before_tag"}
    return {
        "ok": True,
        "status": "tagged",
        "sticker_id": updated.id,
        "label": updated.label,
        "version": updated.version,
    }


async def _execute_summary_now(action: WebAdminAction) -> dict[str, Any]:
    group_id = str(action.payload.get("group_id") or "").strip()
    if not group_id.isdigit():
        raise ValueError("group_id is required")
    from quickquip.adapters.nonebot.daily_summary_plugin import send_daily_summary_now

    return await send_daily_summary_now(group_id, _get_bot())


async def _execute_briefing_now(action: WebAdminAction) -> dict[str, Any]:
    group_id = str(action.payload.get("group_id") or "").strip()
    if not group_id.isdigit():
        raise ValueError("group_id is required")
    period_raw = str(action.payload.get("period") or "").strip()
    period = normalize_period(period_raw) if period_raw else None
    from quickquip.adapters.nonebot.daily_briefing_plugin import send_daily_briefing_now

    return await send_daily_briefing_now(group_id, period, _get_bot())


async def _execute_period_report_now(action: WebAdminAction) -> dict[str, Any]:
    group_id = str(action.payload.get("group_id") or "").strip()
    if not group_id.isdigit():
        raise ValueError("group_id is required")
    period_type = str(action.payload.get("period_type") or "").strip()
    if period_type not in {"weekly", "monthly"}:
        raise ValueError("period_type must be weekly or monthly")
    from quickquip.adapters.nonebot.daily_summary_plugin import send_period_report_now

    return await send_period_report_now(group_id, period_type, _get_bot())


async def execute_web_admin_action(action: WebAdminAction) -> dict[str, Any]:
    if action.action_type == "summary_now":
        return await _execute_summary_now(action)
    if action.action_type == "briefing_now":
        return await _execute_briefing_now(action)
    if action.action_type == "period_report_now":
        return await _execute_period_report_now(action)
    return await _execute_runtime_action(action)


def recover_stale_actions_on_startup() -> int:
    """Fail running rows orphaned by a prior bot boot."""
    recovered = action_queue.recover_previous_boot(BOOT_ID)
    if recovered:
        logger.warning("recovered %d stale running web admin actions from previous boot", recovered)
    return recovered


async def _heartbeat_loop(action_id: str, claim_token: str) -> None:
    while True:
        await asyncio.sleep(_HEARTBEAT_INTERVAL_SECONDS)
        try:
            ok = await asyncio.to_thread(action_queue.heartbeat, action_id, claim_token)
            if not ok:
                return
        except Exception:
            logger.debug("web_admin_actions heartbeat failed for %s", action_id, exc_info=True)


async def process_web_admin_actions(limit: int = 5) -> None:
    max_items = max(1, int(limit))
    for _ in range(max_items):
        claimed = action_queue.claim(limit=1, boot_id=BOOT_ID)
        if not claimed:
            break
        action = claimed[0]
        token = action.claim_token
        heartbeat_task: asyncio.Task[None] | None = None
        if token is not None:
            heartbeat_task = asyncio.create_task(
                _heartbeat_loop(action.id, token),
                name=f"web-admin-action-hb-{action.id[:8]}",
            )
        try:
            result = await execute_web_admin_action(action)
        except BaseException as exc:
            if isinstance(exc, asyncio.CancelledError) or not isinstance(exc, Exception):
                if token is not None:
                    action_queue.fail(
                        action.id,
                        "action cancelled during bot worker interruption",
                        claim_token=token,
                    )
                raise
            action_queue.fail(
                action.id,
                sanitize_error_message(str(exc)),
                claim_token=token,
            )
        else:
            action_queue.complete(action.id, result, claim_token=token)
        finally:
            if heartbeat_task is not None:
                heartbeat_task.cancel()
                await asyncio.gather(heartbeat_task, return_exceptions=True)
