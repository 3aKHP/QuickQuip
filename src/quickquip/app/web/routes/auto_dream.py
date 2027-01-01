"""Web Admin 后台整理路由：群状态、Run 历史与 Diff、非阻塞触发、TOTP Sudo 回滚与墓碑。"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from quickquip.app.identities import web_identities
from quickquip.app.web import auth
from quickquip.app.web.action_queue import action_queue
from quickquip.app.web.audit import audit_logger
from quickquip.chat.archive import list_group_ids_readonly, read_group_head_readonly
from quickquip.common.paths import (
    CHAT_ARCHIVE_DB_PATH,
    LLM_DB_PATH,
    MEMBER_PROFILES_DB_PATH,
)
from quickquip.llm.auto_dream.config import AUTO_DREAM_RANGES, AUTO_DREAM_ROLE_ID
from quickquip.llm.auto_dream.context_builder import beijing_date_str
from quickquip.llm.auto_dream.models import RevertError
from quickquip.llm.auto_dream.revert import revert_run
from quickquip.llm.config_document import compile_published_document
from quickquip.llm.config_service import get_config_service
from quickquip.llm.store import LLMStore
from quickquip.llm.store_parts.auto_dream import decode_evidence_refs
from quickquip.profiles.service import ProfileService

router = APIRouter()
logger = logging.getLogger(__name__)

_DB = LLM_DB_PATH
_CHAT_ARCHIVE_DB_PATH = CHAT_ARCHIVE_DB_PATH
_MEMBER_PROFILES_DB_PATH = MEMBER_PROFILES_DB_PATH
_LLM_STORE_LOCK = threading.Lock()
_LLM_STORE_CACHE: dict[tuple[str, int, int], LLMStore] = {}

_GROUP_ID_RE = re.compile(r"^\d{5,12}$")
_VALID_RUN_STATUSES = frozenset(
    {"running", "completed", "partial", "failed", "timeout", "cancelled"}
)
_VALID_TRIGGER_KINDS = frozenset({"scheduled", "manual"})
_MIN_SCAN, _MAX_SCAN = AUTO_DREAM_RANGES["max_scan_messages"]


def _validate_group_id(group_id: str) -> str:
    gid = str(group_id or "").strip()
    if not _GROUP_ID_RE.match(gid):
        raise HTTPException(
            status_code=422,
            detail="group_id 须为 5-12 位纯数字群号（后台整理不支持私聊作用域）",
        )
    return gid


def _llm_store(*, create_if_missing: bool = True) -> LLMStore | None:
    path = Path(_DB)
    if not create_if_missing and not path.is_file():
        return None
    try:
        st = os.stat(path)
        key = (str(path.resolve()), st.st_dev, st.st_ino)
    except OSError:
        key = (str(path.resolve()), -1, -1)
    with _LLM_STORE_LOCK:
        cached = _LLM_STORE_CACHE.get(key)
        if cached is not None:
            return cached
        store = LLMStore(path, identity_repository=web_identities)
        try:
            st = os.stat(path)
            real_key = (str(path.resolve()), st.st_dev, st.st_ino)
        except OSError:
            real_key = key
        _LLM_STORE_CACHE.clear()
        _LLM_STORE_CACHE[real_key] = store
        return store


def _get_published_config():
    service = get_config_service()
    published = service.read("published")
    return compile_published_document(
        published["document"],
        config_dir=service.config_dir,
        revision=published["revision"],
    )


def _get_scope_settings_store():
    return get_config_service().scope_settings


def _get_stats_tracker():
    from quickquip.app.message_pipeline import STATS_PATH, stats_tracker

    if hasattr(stats_tracker, "reload_if_changed"):
        stats_tracker.reload_if_changed(STATS_PATH)
    return stats_tracker


def _get_profile_service(*, create_if_missing: bool = False) -> ProfileService | None:
    from quickquip.app.message_pipeline import ensure_profiles_initialized, profile_service

    if not create_if_missing and not Path(_MEMBER_PROFILES_DB_PATH).is_file():
        return None
    ensure_profiles_initialized()
    return profile_service


class _ReadonlyArchiveRecallChecker:
    """Web 侧只读撤回检查器：直接以 mode=ro 查询 chat_archive.db，绝不建空库或写 WAL。"""

    def __init__(self, db_path: Path | str) -> None:
        self._db_path = Path(db_path)

    def is_recalled(self, group_id: int | str, message_id: int | str) -> bool:
        mid = str(message_id or "").strip()
        gid = str(group_id or "").strip()
        if not mid or not gid or not self._db_path.is_file():
            return False
        conn: sqlite3.Connection | None = None
        try:
            uri = f"file:{self._db_path.resolve().as_posix()}?mode=ro"
            conn = sqlite3.connect(uri, uri=True, timeout=5.0)
            conn.execute("PRAGMA query_only=ON")
            row = conn.execute(
                "SELECT 1 FROM recalled_messages WHERE group_id = ? AND message_id = ? LIMIT 1",
                (gid, mid),
            ).fetchone()
            return row is not None
        except (sqlite3.Error, OSError):
            return False
        finally:
            if conn is not None:
                conn.close()


def _get_recall_checker():
    return _ReadonlyArchiveRecallChecker(_CHAT_ARCHIVE_DB_PATH)


def _safe_json_loads(raw: str | None) -> Any:
    if not raw:
        return None
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return None


def _serialize_run(row: dict[str, Any]) -> dict[str, Any]:
    started_at = float(row.get("started_at") or 0.0)
    raw_finished = row.get("finished_at")
    finished_at = None if raw_finished is None else float(raw_finished)
    duration_seconds = (
        round(max(0.0, finished_at - started_at), 2)
        if finished_at is not None and started_at > 0.0
        else None
    )
    return {
        "id": str(row["id"]),
        "group_id": str(row["group_id"]),
        "trigger_kind": str(row["trigger_kind"]),
        "dry_run": bool(row.get("dry_run")),
        "status": str(row["status"]),
        "cursor_start_id": int(row.get("cursor_start_id") or 0),
        "cursor_end_id": int(row.get("cursor_end_id") or 0),
        "scanned_messages": int(row.get("scanned_messages") or 0),
        "skipped_older": int(row.get("skipped_older") or 0),
        "model_calls": int(row.get("model_calls") or 0),
        "tool_calls": int(row.get("tool_calls") or 0),
        "total_tokens": int(row.get("total_tokens") or 0),
        "memory_created": int(row.get("memory_created") or 0),
        "memory_updated": int(row.get("memory_updated") or 0),
        "memory_deleted": int(row.get("memory_deleted") or 0),
        "fact_created": int(row.get("fact_created") or 0),
        "fact_updated": int(row.get("fact_updated") or 0),
        "fact_retired": int(row.get("fact_retired") or 0),
        "skipped_conflict": int(row.get("skipped_conflict") or 0),
        "skipped_tombstone": int(row.get("skipped_tombstone") or 0),
        "skipped_recalled": int(row.get("skipped_recalled") or 0),
        "summary_text": str(row.get("summary_text") or ""),
        "error_code": str(row.get("error_code") or ""),
        "error_message": str(row.get("error_message") or ""),
        "started_at": started_at,
        "finished_at": finished_at,
        "duration_seconds": duration_seconds,
        "reverted_at": None if row.get("reverted_at") is None else float(row["reverted_at"]),
        "reverted_by": str(row.get("reverted_by") or ""),
    }


def _serialize_mutation(row: dict[str, Any]) -> dict[str, Any]:
    revert_detail = str(row.get("revert_detail") or "")
    return {
        "id": int(row["id"]),
        "run_id": str(row["run_id"]),
        "seq": int(row["seq"]),
        "group_id": str(row["group_id"]),
        "target_domain": str(row["target_domain"]),
        "action": str(row["action"]),
        "target_id": str(row["target_id"]),
        "member_id": str(row.get("member_id") or ""),
        "before": _safe_json_loads(row.get("before_json")),
        "after": _safe_json_loads(row.get("after_json")),
        "evidence_refs": decode_evidence_refs(row.get("evidence_refs_json")),
        "reason": str(row.get("reason") or ""),
        "dry_run": bool(row.get("dry_run")),
        "applied": bool(row.get("applied")),
        "revert_status": str(row.get("revert_status") or "none"),
        "revert_detail": revert_detail,
        "indeterminate": revert_detail == "indeterminate_before_commit_ack",
        "created_at": float(row.get("created_at") or 0.0),
    }


def _serialize_tombstone(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "group_id": str(row["group_id"]),
        "content_sha256": str(row["content_sha256"]),
        "title_hint": str(row.get("title_hint") or ""),
        "summary_hint": str(row.get("summary_hint") or ""),
        "deleted_by": str(row.get("deleted_by") or ""),
        "source_memory_id": row.get("source_memory_id"),
        "created_at": float(row.get("created_at") or 0.0),
        "expires_at": float(row.get("expires_at") or 0.0),
    }


def _resolve_write_domains_for_group(
    cfg: Any,
    group_id: str,
    *,
    scope_row: Any = None,
    profile_service: ProfileService | None = None,
) -> tuple[bool, bool]:
    if scope_row is not None and scope_row["memory_enabled"] is not None:
        can_memory = bool(scope_row["memory_enabled"])
    else:
        can_memory = bool(cfg.runtime.memory_enabled)

    if profile_service is not None:
        flags = profile_service.resolve_effective_flags(group_id, cfg.member_profiles)
        can_profiles = bool(flags.enabled and flags.archivist_write_enabled)
    else:
        can_profiles = bool(
            cfg.member_profiles.enabled and cfg.member_profiles.archivist_write_enabled
        )
    return can_memory, can_profiles


class TriggerAutoDreamBody(BaseModel):
    dry_run: bool = False
    rescan_tail: bool = False
    max_scan_messages: int | None = Field(default=None, ge=_MIN_SCAN, le=_MAX_SCAN)


@router.get("/auto-dream/groups")
async def list_auto_dream_groups():
    def _work() -> dict[str, Any]:
        cfg = _get_published_config()
        ad_cfg = cfg.auto_dream
        now = time.time()
        today_bj = beijing_date_str(now)

        store = _llm_store(create_if_missing=False)
        flags = store.list_auto_dream_group_flags() if store is not None else {}
        states = (
            {str(row["group_id"]): row for row in store.list_auto_dream_states()}
            if store is not None
            else {}
        )
        latest_runs = (
            store.get_latest_auto_dream_runs_by_group() if store is not None else {}
        )
        tombstone_groups = (
            store.list_tombstone_group_ids(now=now) if store is not None else []
        )

        scope_rows_by_gid: dict[str, Any] = {}
        try:
            for row in _get_scope_settings_store().list():
                gid = str(row["group_id"])
                if _GROUP_ID_RE.match(gid):
                    scope_rows_by_gid[gid] = row
        except Exception:
            logger.debug("auto_dream: 读取 scope_settings 失败", exc_info=True)

        known_groups: set[str] = set()
        for source_iter in (
            flags.keys(),
            states.keys(),
            latest_runs.keys(),
            tombstone_groups,
            scope_rows_by_gid.keys(),
        ):
            for gid in source_iter:
                if _GROUP_ID_RE.match(str(gid)):
                    known_groups.add(str(gid))

        for gid in list_group_ids_readonly(_CHAT_ARCHIVE_DB_PATH):
            if _GROUP_ID_RE.match(gid):
                known_groups.add(gid)

        try:
            tracker = _get_stats_tracker()
            for gid in tracker.to_dict().keys():
                if _GROUP_ID_RE.match(str(gid)):
                    known_groups.add(str(gid))
        except Exception:
            logger.debug("auto_dream: 读取 stats_tracker 群列表失败", exc_info=True)

        psvc = _get_profile_service(create_if_missing=False)

        global_daily_runs = sum(
            int(row.get("daily_runs") or 0)
            for row in states.values()
            if str(row.get("daily_date") or "") == today_bj
        )

        role_cfg = cfg.subagents.roles.get(AUTO_DREAM_ROLE_ID)
        role_enabled = True if role_cfg is None else bool(role_cfg.enabled)

        items: list[dict[str, Any]] = []
        for gid in sorted(known_groups):
            explicit = flags.get(gid)
            effective = bool(ad_cfg.enabled) if explicit is None else bool(explicit)
            can_memory, can_profiles = _resolve_write_domains_for_group(
                cfg,
                gid,
                scope_row=scope_rows_by_gid.get(gid),
                profile_service=psvc,
            )
            state = states.get(gid)
            cur_uuid, max_row_id = read_group_head_readonly(_CHAT_ARCHIVE_DB_PATH, gid)
            state_uuid = str(state.get("archive_uuid") or "") if state else ""
            drifted = bool(state_uuid and cur_uuid and state_uuid != cur_uuid)

            role_synced_at: float | None = None
            if psvc is not None:
                try:
                    role_synced_at = psvc.store.get_group_role_sync_time(gid)
                except Exception:
                    role_synced_at = None

            daily_runs = (
                int(state.get("daily_runs") or 0)
                if state and str(state.get("daily_date") or "") == today_bj
                else 0
            )
            latest_row = latest_runs.get(gid)
            is_running = store.has_running_auto_dream_run(gid) if store is not None else False
            active_tombstones = (
                store.count_active_tombstones(gid, now=now) if store is not None else 0
            )

            items.append(
                {
                    "group_id": gid,
                    "effective_enabled": effective,
                    "explicit_flag": explicit,
                    "can_write_memory": can_memory,
                    "can_write_profiles": can_profiles,
                    "last_archive_id": int(state.get("last_archive_id") or 0) if state else 0,
                    "cleared_before_archive_id": (
                        int(state.get("cleared_before_archive_id") or 0) if state else 0
                    ),
                    "archive_max_row_id": max_row_id,
                    "archive_uuid_drifted": drifted,
                    "role_synced_at": role_synced_at,
                    "last_run_at": float(state.get("last_run_at") or 0.0) if state else 0.0,
                    "last_run_id": str(state.get("last_run_id") or "") if state else "",
                    "last_status": str(state.get("last_status") or "") if state else "",
                    "daily_runs": daily_runs,
                    "max_group_runs_per_day": ad_cfg.max_group_runs_per_day,
                    "consecutive_failures": (
                        int(state.get("consecutive_failures") or 0) if state else 0
                    ),
                    "next_retry_after": (
                        float(state.get("next_retry_after") or 0.0) if state else 0.0
                    ),
                    "is_running": is_running,
                    "active_tombstone_count": active_tombstones,
                    "latest_run": _serialize_run(latest_row) if latest_row is not None else None,
                }
            )

        return {
            "global_enabled": bool(ad_cfg.enabled),
            "subagents_enabled": bool(cfg.subagents.enabled),
            "role_enabled": role_enabled,
            "today_bj": today_bj,
            "global_daily_runs": global_daily_runs,
            "max_global_runs_per_day": ad_cfg.max_global_runs_per_day,
            "max_group_runs_per_day": ad_cfg.max_group_runs_per_day,
            "min_new_messages": ad_cfg.min_new_messages,
            "max_scan_messages": ad_cfg.max_scan_messages,
            "groups": items,
        }

    return await asyncio.to_thread(_work)


@router.get("/auto-dream/runs")
async def list_auto_dream_runs(
    group_id: str | None = Query(default=None),
    status: str | None = Query(default=None),
    dry_run: bool | None = Query(default=None),
    trigger_kind: str | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
):
    norm_gid = _validate_group_id(group_id) if group_id is not None and group_id != "" else None
    norm_status = status.strip() if status else None
    if norm_status is not None and norm_status not in _VALID_RUN_STATUSES:
        raise HTTPException(status_code=422, detail="invalid status filter")
    norm_trigger = trigger_kind.strip() if trigger_kind else None
    if norm_trigger is not None and norm_trigger not in _VALID_TRIGGER_KINDS:
        raise HTTPException(status_code=422, detail="invalid trigger_kind filter")

    def _work() -> dict[str, Any]:
        store = _llm_store(create_if_missing=False)
        if store is None:
            return {"total": 0, "limit": limit, "offset": offset, "items": []}
        rows = store.list_auto_dream_runs(
            group_id=norm_gid,
            status=norm_status,
            dry_run=dry_run,
            trigger_kind=norm_trigger,
            limit=limit,
            offset=offset,
        )
        total = store.count_auto_dream_runs(
            group_id=norm_gid,
            status=norm_status,
            dry_run=dry_run,
            trigger_kind=norm_trigger,
        )
        return {
            "total": total,
            "limit": limit,
            "offset": offset,
            "items": [_serialize_run(r) for r in rows],
        }

    return await asyncio.to_thread(_work)


@router.get("/auto-dream/runs/{run_id}")
async def get_auto_dream_run_detail(run_id: str):
    clean_id = str(run_id or "").strip()
    if not clean_id:
        raise HTTPException(status_code=404, detail="run not found")

    def _work() -> dict[str, Any] | None:
        store = _llm_store(create_if_missing=False)
        if store is None:
            return None
        row = store.get_auto_dream_run(clean_id)
        if row is None:
            return None
        mut_rows = store.list_auto_dream_mutations(clean_id, descending=False)
        mutations = [_serialize_mutation(m) for m in mut_rows]
        indeterminate = sum(1 for m in mutations if m["indeterminate"])
        return {
            "run": _serialize_run(row),
            "indeterminate_mutations": indeterminate,
            "mutations": mutations,
        }

    payload = await asyncio.to_thread(_work)
    if payload is None:
        raise HTTPException(status_code=404, detail="运行记录不存在")
    return payload


@router.post("/auto-dream/{group_id}/trigger", status_code=202)
async def trigger_auto_dream(
    group_id: str,
    body: TriggerAutoDreamBody,
    request: Request,
):
    gid = _validate_group_id(group_id)

    def _check_gate() -> tuple[bool, str]:
        cfg = _get_published_config()
        if not cfg.subagents.enabled:
            return False, "SubAgent 底座已关闭，无法触发后台整理"
        role_cfg = cfg.subagents.roles.get(AUTO_DREAM_ROLE_ID)
        if role_cfg is not None and not role_cfg.enabled:
            return False, "auto_dream 角色已禁用，无法触发后台整理"
        scope_row = None
        try:
            for row in _get_scope_settings_store().list():
                if str(row["group_id"]) == gid:
                    scope_row = row
                    break
        except Exception:
            scope_row = None
        psvc = _get_profile_service(create_if_missing=False)
        can_memory, can_profiles = _resolve_write_domains_for_group(
            cfg, gid, scope_row=scope_row, profile_service=psvc
        )
        if not can_memory and not can_profiles:
            return False, "本群记忆与成员档案写侧均已关闭，无法触发后台整理"
        return True, ""

    ok_gate, deny_reason = await asyncio.to_thread(_check_gate)
    if not ok_gate:
        return JSONResponse(
            status_code=409,
            content={"ok": False, "status": "disabled", "detail": deny_reason},
        )

    action_payload: dict[str, Any] = {
        "group_id": gid,
        "dry_run": bool(body.dry_run),
        "rescan_tail": bool(body.rescan_tail),
    }
    if body.max_scan_messages is not None:
        action_payload["max_scan_messages"] = int(body.max_scan_messages)

    action = await asyncio.to_thread(action_queue.enqueue, "auto_dream_now", action_payload)
    audit_logger.log(
        request,
        action="trigger",
        target_type="auto_dream",
        target_id=gid,
        summary_after={
            "action_id": action["id"],
            "dry_run": bool(body.dry_run),
            "rescan_tail": bool(body.rescan_tail),
            "max_scan_messages": body.max_scan_messages,
        },
    )
    return {
        "ok": True,
        "action_id": action["id"],
        "group_id": gid,
        "dry_run": bool(body.dry_run),
        "rescan_tail": bool(body.rescan_tail),
    }


@router.post("/auto-dream/runs/{run_id}/revert")
async def revert_auto_dream_run(run_id: str, request: Request):
    auth.ensure_sudo_or_raise(request, fresh=True)
    clean_id = str(run_id or "").strip()

    def _work():
        store = _llm_store(create_if_missing=False)
        if store is None:
            raise RevertError(404, "not_found", f"运行记录不存在：{clean_id}")
        psvc = _get_profile_service(create_if_missing=False)
        recall_checker = _get_recall_checker()
        return revert_run(
            clean_id,
            store=store,
            profile_service=psvc,
            recall_checker=recall_checker,
            actor_label="web_admin",
            before_commit_check=lambda: auth.ensure_sudo_or_raise(request, fresh=True),
        )

    try:
        report = await asyncio.to_thread(_work)
    except RevertError as exc:
        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": exc.message, "code": exc.code},
        )

    audit_logger.log(
        request,
        action="revert",
        target_type="auto_dream_run",
        target_id=clean_id,
        summary_after={
            "group_id": report.group_id,
            "reverted": report.reverted,
            "skipped_conflict": report.skipped_conflict,
            "skipped_recalled": report.skipped_recalled,
            "failed": report.failed,
        },
    )
    return {
        "ok": True,
        "run_id": report.run_id,
        "group_id": report.group_id,
        "reverted": report.reverted,
        "skipped_conflict": report.skipped_conflict,
        "skipped_recalled": report.skipped_recalled,
        "failed": report.failed,
        "reverted_at": report.reverted_at,
        "reverted_by": report.reverted_by,
        "outcomes": [
            {
                "mutation_id": item.mutation_id,
                "seq": item.seq,
                "target_domain": item.target_domain,
                "action": item.action,
                "target_id": item.target_id,
                "status": item.status,
                "detail": item.detail,
                "remapped_id": item.remapped_id,
            }
            for item in report.outcomes
        ],
    }


@router.get("/auto-dream/{group_id}/tombstones")
async def list_auto_dream_tombstones(
    group_id: str,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
):
    gid = _validate_group_id(group_id)

    def _work() -> dict[str, Any]:
        store = _llm_store(create_if_missing=False)
        if store is None:
            return {
                "group_id": gid,
                "cleared_before_archive_id": 0,
                "total": 0,
                "limit": limit,
                "offset": offset,
                "items": [],
            }
        now = time.time()
        state = store.get_auto_dream_state(gid)
        cleared_watermark = (
            int(state.get("cleared_before_archive_id") or 0) if state else 0
        )
        rows = store.list_active_tombstones(gid, limit=limit, offset=offset, now=now)
        total = store.count_active_tombstones(gid, now=now)
        return {
            "group_id": gid,
            "cleared_before_archive_id": cleared_watermark,
            "total": total,
            "limit": limit,
            "offset": offset,
            "items": [_serialize_tombstone(r) for r in rows],
        }

    return await asyncio.to_thread(_work)


@router.delete("/auto-dream/{group_id}/tombstones/{tombstone_id}")
async def delete_auto_dream_tombstone(
    group_id: str,
    tombstone_id: int,
    request: Request,
):
    gid = _validate_group_id(group_id)

    def _work() -> bool:
        store = _llm_store(create_if_missing=False)
        if store is None:
            return False
        return store.delete_tombstone(gid, tombstone_id)

    deleted = await asyncio.to_thread(_work)
    if not deleted:
        raise HTTPException(status_code=404, detail="遗忘墓碑不存在")

    audit_logger.log(
        request,
        action="delete",
        target_type="auto_dream_tombstone",
        target_id=f"{gid}:{tombstone_id}",
    )
    return {"ok": True, "group_id": gid, "deleted_id": tombstone_id}


@router.delete("/auto-dream/{group_id}/tombstones")
async def clear_auto_dream_tombstones(group_id: str, request: Request):
    gid = _validate_group_id(group_id)
    auth.ensure_sudo_or_raise(request, fresh=True)

    def _work() -> int:
        store = _llm_store(create_if_missing=False)
        if store is None:
            auth.ensure_sudo_or_raise(request, fresh=True)
            return 0
        return store.clear_tombstones(
            gid,
            before_commit_check=lambda: auth.ensure_sudo_or_raise(request, fresh=True),
        )

    deleted = await asyncio.to_thread(_work)
    audit_logger.log(
        request,
        action="clear",
        target_type="auto_dream_tombstone",
        target_id=f"{gid}:*",
        summary_before={"deleted": deleted},
    )
    return {"ok": True, "group_id": gid, "deleted": deleted}
