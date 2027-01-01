import logging
import os
from pathlib import Path
import re
import threading
from dataclasses import asdict

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field, field_validator

from quickquip.app.web.audit import audit_logger
from quickquip.common.paths import LLM_DB_PATH
from quickquip.llm.config import REASONING_EFFORT_CHOICES
from quickquip.llm.config_document import compile_published_document
from quickquip.llm.config_service import get_config_service
from quickquip.app.web.routes.llm_configuration import ConfigurationRoute
from quickquip.llm.store import LLMStore

router = APIRouter(route_class=ConfigurationRoute)
logger = logging.getLogger(__name__)

_DB = LLM_DB_PATH
_LLM_STORE_LOCK = threading.Lock()
_LLM_STORE_CACHE: dict[tuple[str, int, int], LLMStore] = {}


def _llm_store() -> LLMStore:
    path = Path(_DB)
    try:
        st = os.stat(path)
        key = (str(path.resolve()), st.st_dev, st.st_ino)
    except OSError:
        key = (str(path.resolve()), -1, -1)
    with _LLM_STORE_LOCK:
        cached = _LLM_STORE_CACHE.get(key)
        if cached is not None:
            return cached
        store = LLMStore(path)
        try:
            st = os.stat(path)
            real_key = (str(path.resolve()), st.st_dev, st.st_ino)
        except OSError:
            real_key = key
        _LLM_STORE_CACHE.clear()
        _LLM_STORE_CACHE[real_key] = store
        return store

# group_settings is keyed by LLMService.build_chat_scope_key output, which is
# the raw numeric group_id for groups and "private:USER_ID" for private chats.
# Both forms must be accepted; everything else is rejected to stop path-ish
# inputs from reaching SQL.
_SCOPE_KEY_RE = re.compile(r"^(?:\d{5,12}|private:\d{5,15})$")


def _validate_group_id(group_id: str) -> None:
    if not _SCOPE_KEY_RE.match(group_id):
        raise HTTPException(
            status_code=422, detail="scope key must be 5-12 digits or 'private:USER_ID'"
        )


def _store():
    return get_config_service().scope_settings


def _sticker_store():
    from quickquip.app.message_pipeline import sticker_store

    return sticker_store


def _profile_store():
    from quickquip.app.message_pipeline import profile_store

    return profile_store


class GroupSettingsBody(BaseModel):
    # Each field is optional. Pydantic model_dump(exclude_unset=True) is used
    # to distinguish "client omitted" from "client sent null". Sending null
    # clears the override; omitting leaves the field untouched.
    enabled: bool | None = None
    memory_enabled: bool | None = None
    auto_memory_enabled: bool | None = None
    agent_delivery_intermediate_enabled: bool | None = None
    agent_delivery_final_enabled: bool | None = None
    provider_id: str | None = Field(default=None, max_length=64)
    model: str | None = Field(default=None, max_length=128)
    persona_id: str | None = Field(default=None, max_length=64)
    trigger_prefix: str | None = Field(default=None, max_length=32)
    allow_prefix: bool | None = None
    allow_at: bool | None = None
    history_limit: int | None = Field(default=None, ge=0, le=200)
    # #72 群历史查询开关（存 llm.db group_history_flags；null = 清除本群覆盖
    # 继承全局）。仅群聊 scope 可写；私有 scope 发送该字段返回 422。
    history_enabled: bool | None = None
    # 已撤回消息在归档消费侧是否可见（存 llm.db group_recalled_visibility_flags；
    # null = 清除本群覆盖继承全局，默认 true）。仅群聊 scope 可写。
    recalled_visible_to_llm: bool | None = None
    # 表情包子系统三态覆盖（存 stickers.db sticker_group_flags；null = 继承全局）。
    # stickers_auto_collect_enabled 仅群聊 scope 可写。
    stickers_enabled: bool | None = None
    stickers_auto_collect_enabled: bool | None = None
    stickers_use_public_pool: bool | None = None
    # 成员档案三态覆盖（存 member_profiles.db member_profile_group_flags；null = 继承全局）。
    # 均仅群聊 scope 可写；private:* scope 发送返回 422。
    member_profiles_enabled: bool | None = None
    member_profiles_archivist_write_enabled: bool | None = None
    # 后台整理（auto-dream）三态覆盖（存 llm.db auto_dream_group_flags；null = 继承全局）。
    # 仅群聊 scope 可写；private:* scope 发送返回 422。
    auto_dream_enabled: bool | None = None
    # 思考档位覆盖（六档词表单源 REASONING_EFFORT_CHOICES；null = 跟随 provider 配置档）
    reasoning_effort: str | None = None

    @field_validator("reasoning_effort")
    @classmethod
    def _check_reasoning_effort(cls, value: str | None) -> str | None:
        if value is not None and value not in REASONING_EFFORT_CHOICES:
            raise ValueError(f"reasoning_effort 须为 {'/'.join(REASONING_EFFORT_CHOICES)} 之一")
        return value


@router.get("/group-settings/options")
def get_options():
    try:
        service = get_config_service()
        published = service.read("published")
        cfg = compile_published_document(
            published["document"],
            config_dir=service.config_dir,
            revision=published["revision"],
        )
    except Exception as e:
        logger.warning("failed to load published LLM configuration: %s", type(e).__name__)
        return {"providers": [], "personas": [], "defaults": {}, "load_error": str(e)}

    providers = [
        {
            "id": p.id,
            "default_model": p.default_model,
            "models": list(p.models),
            "reasoning_effort": p.reasoning_effort,
        }
        for p in cfg.providers.values()
    ]
    personas = [
        {
            "id": p.id,
            "display_name": p.display_name,
            "scope": list(p.scope),
        }
        for p in cfg.personas.values()
    ]
    stickers_cfg = getattr(cfg, "stickers", None)
    profiles_cfg = getattr(cfg, "member_profiles", None)
    auto_dream_cfg = getattr(cfg, "auto_dream", None)
    defaults = {
        "enabled": cfg.runtime.enabled,
        "memory_enabled": cfg.runtime.memory_enabled,
        "auto_memory_enabled": cfg.runtime.auto_memory_enabled,
        "agent_delivery_intermediate_enabled": cfg.runtime.agent_delivery_intermediate_enabled,
        "agent_delivery_final_enabled": cfg.runtime.agent_delivery_final_enabled,
        "provider_id": cfg.runtime.default_provider,
        "persona_id": cfg.runtime.default_persona,
        "trigger_prefix": cfg.triggers.default_prefix,
        "allow_prefix": cfg.triggers.allow_prefix,
        "allow_at": cfg.triggers.allow_at,
        "history_limit": cfg.runtime.history_limit,
        "history_enabled": cfg.group_history.enabled,
        "recalled_visible_to_llm": getattr(cfg.group_history, "recalled_visible_to_llm", True),
        "stickers_enabled": getattr(stickers_cfg, "enabled", False),
        "stickers_auto_collect_enabled": getattr(stickers_cfg, "auto_collect_enabled", False),
        "stickers_use_public_pool": getattr(stickers_cfg, "use_public_pool_default", True),
        "member_profiles_enabled": getattr(profiles_cfg, "enabled", True),
        "member_profiles_archivist_write_enabled": getattr(
            profiles_cfg, "archivist_write_enabled", True
        ),
        "auto_dream_enabled": getattr(auto_dream_cfg, "enabled", False),
    }
    return {
        "providers": providers,
        "personas": personas,
        "defaults": defaults,
        "load_error": cfg.load_error,
    }


def _format_group_entry(group_id: str, row) -> dict:
    """Format a single group entry, with DB row data merged in if available."""
    entry = {
        "group_id": group_id,
        "type": "private" if group_id.startswith("private:") else "group",
        "enabled": None,
        "memory_enabled": None,
        "auto_memory_enabled": None,
        "agent_delivery_intermediate_enabled": None,
        "agent_delivery_final_enabled": None,
        "provider_id": None,
        "model": None,
        "persona_id": None,
        "trigger_prefix": None,
        "allow_prefix": None,
        "allow_at": None,
        "history_limit": None,
        "history_enabled": None,
        "recalled_visible_to_llm": None,
        "stickers_enabled": None,
        "stickers_auto_collect_enabled": None,
        "stickers_use_public_pool": None,
        "member_profiles_enabled": None,
        "member_profiles_archivist_write_enabled": None,
        "auto_dream_enabled": None,
        "reasoning_effort": None,
        "updated_at": None,
    }
    if row is not None:
        entry.update(
            {
                "enabled": None if row["enabled"] is None else bool(row["enabled"]),
                "memory_enabled": (
                    None if row["memory_enabled"] is None else bool(row["memory_enabled"])
                ),
                "auto_memory_enabled": (
                    None if row["auto_memory_enabled"] is None else bool(row["auto_memory_enabled"])
                ),
                "agent_delivery_intermediate_enabled": (
                    None
                    if row["agent_delivery_intermediate_enabled"] is None
                    else bool(row["agent_delivery_intermediate_enabled"])
                ),
                "agent_delivery_final_enabled": (
                    None
                    if row["agent_delivery_final_enabled"] is None
                    else bool(row["agent_delivery_final_enabled"])
                ),
                "provider_id": row["provider_id"],
                "model": row["model"],
                "persona_id": row["persona_id"],
                "trigger_prefix": row["trigger_prefix"],
                "allow_prefix": None if row["allow_prefix"] is None else bool(row["allow_prefix"]),
                "allow_at": None if row["allow_at"] is None else bool(row["allow_at"]),
                "history_limit": row["history_limit"],
                "reasoning_effort": row["reasoning_effort"],
                "updated_at": row["updated_at"],
            }
        )
    return entry


def _merge_history_flags(entries: list[dict]) -> None:
    """把 llm.db 群历史、已撤回可见性与后台整理开关并入条目（group 专属，private 恒 None）。"""
    store = _llm_store() if _DB.exists() else None
    flags = store.list_group_history_flags() if store is not None else {}
    recalled_flags = (
        store.list_group_recalled_visibility_flags() if store is not None else {}
    )
    auto_dream_flags = store.list_auto_dream_group_flags() if store is not None else {}
    for entry in entries:
        if entry["type"] == "group":
            entry["history_enabled"] = flags.get(entry["group_id"])
            entry["recalled_visible_to_llm"] = recalled_flags.get(entry["group_id"])
            entry["auto_dream_enabled"] = auto_dream_flags.get(entry["group_id"])


def _merge_sticker_flags(entries: list[dict]) -> None:
    """把 stickers.db 的表情包三态覆盖并入列表条目（auto_collect 仅群聊有效）。"""
    try:
        sticker_flags = _sticker_store().list_all_group_flags()
    except Exception:
        sticker_flags = {}
    for entry in entries:
        flag = sticker_flags.get(entry["group_id"])
        if flag is None:
            continue
        entry["stickers_enabled"] = flag.enabled
        entry["stickers_use_public_pool"] = flag.use_public_pool
        if entry["type"] == "group":
            entry["stickers_auto_collect_enabled"] = flag.auto_collect_enabled


def _merge_profile_flags(entries: list[dict]) -> None:
    """把 member_profiles.db 的成员档案三态覆盖并入列表条目（仅群聊有效）。"""
    try:
        profile_flags = _profile_store().list_all_group_flags()
    except Exception:
        profile_flags = {}
    for entry in entries:
        if entry["type"] != "group":
            continue
        flag = profile_flags.get(entry["group_id"])
        if flag is None:
            continue
        entry["member_profiles_enabled"] = flag.enabled
        entry["member_profiles_archivist_write_enabled"] = flag.archivist_write_enabled


@router.get("/group-settings")
def list_group_settings():
    # Collect all known active group IDs from stats_tracker.
    from quickquip.app.message_pipeline import STATS_PATH, stats_tracker

    if hasattr(stats_tracker, "reload_if_changed"):
        stats_tracker.reload_if_changed(STATS_PATH)
    active_groups = set(stats_tracker.to_dict().keys())

    db_entries = {row["group_id"]: row for row in _store().list()}
    llm_db = _llm_store() if _DB.exists() else None
    states = llm_db.list_private_chat_states() if llm_db is not None else {}
    for scope in states:
        db_entries.setdefault(scope, None)
    if llm_db is not None:
        for scope in llm_db.list_auto_dream_group_flags():
            if _SCOPE_KEY_RE.match(scope) and not scope.startswith("private:"):
                db_entries.setdefault(scope, None)
    try:
        sticker_flag_scopes = _sticker_store().list_all_group_flags()
    except Exception:
        sticker_flag_scopes = {}
    for scope in sticker_flag_scopes:
        if _SCOPE_KEY_RE.match(scope):
            db_entries.setdefault(scope, None)
    try:
        profile_flag_scopes = _profile_store().list_all_group_flags()
    except Exception:
        profile_flag_scopes = {}
    for scope in profile_flag_scopes:
        if _SCOPE_KEY_RE.match(scope) and not scope.startswith("private:"):
            db_entries.setdefault(scope, None)

    result: list[dict] = []

    # Phase 1: known active groups first (with merged DB overrides if present).
    for group_id in sorted(active_groups):
        row = db_entries.pop(group_id, None)
        result.append(_format_group_entry(group_id, row))

    # Phase 2: remaining DB entries that are not in active groups.
    # Only include private chats and orphaned numeric groups (so admins can still
    # see pre-configured groups that haven't sent a message yet).
    for group_id, row in db_entries.items():
        result.append(_format_group_entry(group_id, row))

    for entry in result:
        if entry["type"] == "private":
            entry["session_active"] = states.get(entry["group_id"], False)
    _merge_history_flags(result)
    _merge_sticker_flags(result)
    _merge_profile_flags(result)
    return {"groups": result}


@router.get("/group-settings/{group_id}")
def get_group_settings(group_id: str):
    _validate_group_id(group_id)
    store = _store()
    override = store.get_group_settings(group_id)
    result = asdict(override)
    llm_store = _llm_store() if _DB.exists() else None
    result["history_enabled"] = (
        llm_store.get_group_history_flag(group_id)
        if not group_id.startswith("private:") and llm_store is not None
        else None
    )
    result["recalled_visible_to_llm"] = (
        llm_store.get_group_recalled_visibility_flag(group_id)
        if not group_id.startswith("private:") and llm_store is not None
        else None
    )
    result["auto_dream_enabled"] = (
        llm_store.get_auto_dream_group_flag(group_id)
        if not group_id.startswith("private:") and llm_store is not None
        else None
    )
    try:
        sticker_flag = _sticker_store().get_group_flags(group_id)
    except Exception:
        sticker_flag = None
    result["stickers_enabled"] = sticker_flag.enabled if sticker_flag is not None else None
    result["stickers_auto_collect_enabled"] = (
        sticker_flag.auto_collect_enabled
        if not group_id.startswith("private:") and sticker_flag is not None
        else None
    )
    result["stickers_use_public_pool"] = (
        sticker_flag.use_public_pool if sticker_flag is not None else None
    )
    try:
        profile_flag = (
            _profile_store().get_group_flags(group_id)
            if not group_id.startswith("private:")
            else None
        )
    except Exception:
        profile_flag = None
    result["member_profiles_enabled"] = (
        profile_flag.enabled if profile_flag is not None else None
    )
    result["member_profiles_archivist_write_enabled"] = (
        profile_flag.archivist_write_enabled if profile_flag is not None else None
    )
    if group_id.startswith("private:"):
        result["session_active"] = _llm_store().private_chat_active(group_id.split(":", 1)[1])
    return result


@router.put("/group-settings/{group_id}")
def put_group_settings(group_id: str, body: GroupSettingsBody, request: Request):
    _validate_group_id(group_id)
    payload = body.model_dump(exclude_unset=True)
    updated_fields = sorted(payload.keys())
    history_enabled = payload.pop("history_enabled", None)
    recalled_visible = payload.pop("recalled_visible_to_llm", None)
    stickers_enabled = payload.pop("stickers_enabled", None)
    stickers_auto_collect = payload.pop("stickers_auto_collect_enabled", None)
    stickers_use_public = payload.pop("stickers_use_public_pool", None)
    profiles_enabled = payload.pop("member_profiles_enabled", None)
    profiles_write = payload.pop("member_profiles_archivist_write_enabled", None)
    auto_dream_enabled = payload.pop("auto_dream_enabled", None)
    has_history = "history_enabled" in body.model_fields_set
    has_recalled = "recalled_visible_to_llm" in body.model_fields_set
    has_stickers_enabled = "stickers_enabled" in body.model_fields_set
    has_stickers_auto = "stickers_auto_collect_enabled" in body.model_fields_set
    has_stickers_public = "stickers_use_public_pool" in body.model_fields_set
    has_profiles_enabled = "member_profiles_enabled" in body.model_fields_set
    has_profiles_write = "member_profiles_archivist_write_enabled" in body.model_fields_set
    has_auto_dream = "auto_dream_enabled" in body.model_fields_set
    if has_history and group_id.startswith("private:"):
        raise HTTPException(status_code=422, detail="history_enabled is group-only")
    if has_recalled and group_id.startswith("private:"):
        raise HTTPException(status_code=422, detail="recalled_visible_to_llm is group-only")
    if has_stickers_auto and group_id.startswith("private:"):
        raise HTTPException(
            status_code=422, detail="stickers_auto_collect_enabled is group-only"
        )
    if has_profiles_enabled and group_id.startswith("private:"):
        raise HTTPException(
            status_code=422, detail="member_profiles_enabled is group-only"
        )
    if has_profiles_write and group_id.startswith("private:"):
        raise HTTPException(
            status_code=422,
            detail="member_profiles_archivist_write_enabled is group-only",
        )
    if has_auto_dream and group_id.startswith("private:"):
        raise HTTPException(
            status_code=422,
            detail="auto_dream_enabled is group-only",
        )
    has_any_sticker = has_stickers_enabled or has_stickers_auto or has_stickers_public
    has_any_profiles = has_profiles_enabled or has_profiles_write
    if (
        not payload
        and not has_history
        and not has_recalled
        and not has_any_sticker
        and not has_any_profiles
        and not has_auto_dream
    ):
        raise HTTPException(status_code=400, detail="no fields to update")
    # Write config.db BEFORE auxiliary DBs (llm.db, stickers.db, member_profiles.db) so
    # validation/conflict failures in config.db never leave partial auxiliary state behind.
    if payload:
        get_config_service().update_group_override(group_id, **payload)
    if has_history:
        _llm_store().set_group_history_flag(group_id, history_enabled)
    if has_recalled:
        _llm_store().set_group_recalled_visibility_flag(group_id, recalled_visible)
    if has_auto_dream:
        _llm_store().set_auto_dream_group_flag(group_id, auto_dream_enabled)
    if has_any_sticker:
        sticker_db = _sticker_store()
        current_flags = sticker_db.get_group_flags(group_id)
        sticker_db.set_group_flags(
            group_id,
            enabled=stickers_enabled if has_stickers_enabled else current_flags.enabled,
            auto_collect_enabled=(
                None
                if group_id.startswith("private:")
                else (
                    stickers_auto_collect
                    if has_stickers_auto
                    else current_flags.auto_collect_enabled
                )
            ),
            use_public_pool=(
                stickers_use_public
                if has_stickers_public
                else current_flags.use_public_pool
            ),
            replace=True,
        )
    if has_any_profiles:
        _profile_store().set_group_flags(
            group_id,
            enabled=profiles_enabled,
            archivist_write_enabled=profiles_write,
            update_enabled=has_profiles_enabled,
            update_archivist_write=has_profiles_write,
        )
    logger.info("group_settings updated: group=%s fields=%s", group_id, updated_fields)
    audit_logger.log(
        request,
        action="update",
        target_type="group_setting",
        target_id=group_id,
        summary_after={"fields": updated_fields},
    )
    return {"ok": True}


@router.delete("/group-settings/{group_id}")
def delete_group_settings(group_id: str, request: Request):
    _validate_group_id(group_id)
    deleted = get_config_service().delete_group_override(group_id)
    # R07：历史开关独立存 llm.db，"清空全部覆盖"必须一并清理，否则
    # 用户收到成功但历史权限仍保持开启
    if not group_id.startswith("private:") and _DB.exists():
        store_db = _llm_store()
        store_db.set_group_history_flag(group_id, None)
        store_db.set_group_recalled_visibility_flag(group_id, None)
        store_db.delete_auto_dream_group_flag(group_id)
    try:
        _sticker_store().clear_group_flags(group_id)
    except Exception:
        logger.warning("group_settings: 清理表情包三态覆盖失败 group=%s", group_id, exc_info=True)
    if not group_id.startswith("private:"):
        try:
            _profile_store().clear_group_flags(group_id)
        except Exception:
            logger.warning(
                "group_settings: 清理成员档案三态覆盖失败 group=%s", group_id, exc_info=True
            )
    logger.warning("group_settings cleared: group=%s deleted=%d", group_id, deleted)
    audit_logger.log(
        request,
        action="delete",
        target_type="group_setting",
        target_id=group_id,
    )
    return {"deleted": deleted}


class PrivateSessionStateBody(BaseModel):
    active: bool


@router.get("/private-sessions/{user_id}/state")
def private_session_state(user_id: str):
    _validate_group_id(f"private:{user_id}")
    return {"active": _llm_store().private_chat_active(user_id)}


@router.put("/private-sessions/{user_id}/state")
def update_private_session_state(user_id: str, body: PrivateSessionStateBody, request: Request):
    _validate_group_id(f"private:{user_id}")
    _llm_store().set_private_chat_active(user_id, body.active)
    audit_logger.log(request, action="update", target_type="private_session", target_id=user_id,
                     summary_after={"active": body.active})
    return {"active": body.active}
