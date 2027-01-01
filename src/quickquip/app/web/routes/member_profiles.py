"""Web Admin 成员档案管理路由：作用域视图、CRUD、待建档发现、YAML 导入导出与锁内 TOTP Sudo 门禁。"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
import re
import sqlite3
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from quickquip.app.web import auth
from quickquip.app.web.audit import audit_logger
from quickquip.common.paths import CHAT_ARCHIVE_DB_PATH
from quickquip.llm.config_service import get_config_service
from quickquip.profiles.config import GLOBAL_SCOPE_KEY, MAX_IMPORT_BYTES
from quickquip.profiles.models import (
    EffectiveMember,
    MemberFactRecord,
    ProfileConflictError,
    ProfileNotFoundError,
    ProfilePermissionError,
    ProfileRecallBlockedError,
    ProfileValidationError,
    VALID_FACT_CATEGORIES,
)
from quickquip.profiles.permissions import ProfileActor, ProfileStickyLevel
from quickquip.profiles.sanitize import QQ_PATTERN
from quickquip.profiles.service import ProfileService

router = APIRouter()
logger = logging.getLogger(__name__)

_GROUP_SCOPE_RE = re.compile(r"^\d{5,12}$")
_CHAT_ARCHIVE_DB = CHAT_ARCHIVE_DB_PATH


def _get_profile_service() -> ProfileService:
    from quickquip.app.message_pipeline import ensure_profiles_initialized, profile_service

    ensure_profiles_initialized()
    return profile_service


def _get_stats_tracker():
    from quickquip.app.message_pipeline import STATS_PATH, stats_tracker

    if hasattr(stats_tracker, "reload_if_changed"):
        stats_tracker.reload_if_changed(STATS_PATH)
    return stats_tracker


def _get_scope_settings_store():
    return get_config_service().scope_settings


def _validate_scope(raw_scope: str, *, allow_global: bool = True) -> str:
    scope = str(raw_scope or "").strip()
    if scope == GLOBAL_SCOPE_KEY:
        if not allow_global:
            raise HTTPException(
                status_code=422, detail="该接口仅支持群作用域，不支持 global"
            )
        return GLOBAL_SCOPE_KEY
    if _GROUP_SCOPE_RE.match(scope):
        return scope
    if allow_global:
        raise HTTPException(
            status_code=422, detail="scope 须为 'global' 或 5-12 位群号"
        )
    raise HTTPException(status_code=422, detail="scope 须为 5-12 位群号")


def _validate_qq_param(raw_qq: str) -> str:
    qq = str(raw_qq or "").strip()
    if not QQ_PATTERN.fullmatch(qq):
        raise HTTPException(status_code=422, detail="qq_id 须为 5-12 位合法 QQ 号")
    return qq


def _web_actor(*, writer: str = "web", source_kind: str = "manual") -> ProfileActor:
    return ProfileActor(
        user_id="web_admin",
        tier=ProfileStickyLevel.GLOBAL_ADMIN,
        writer=writer,
        source_kind=source_kind,
    )


def _global_admin_qq_set(svc: ProfileService) -> set[str]:
    return {str(q).strip() for q in svc._global_admin_qqs() if str(q).strip()}


def _target_all_qqs(svc: ProfileService, eff: EffectiveMember) -> set[str]:
    qqs = set(eff.qq_ids)
    if eff.owner_scope == GLOBAL_SCOPE_KEY and eff.effective_scope != GLOBAL_SCOPE_KEY:
        qqs.update(svc.store.get_member_global_active_qqs(eff.member_id))
    return qqs


def _target_holds_global_admin(
    svc: ProfileService,
    eff: EffectiveMember,
    *,
    extra_qqs: tuple[str, ...] = (),
) -> bool:
    admin_qqs = _global_admin_qq_set(svc)
    if not admin_qqs:
        return False
    return bool((_target_all_qqs(svc, eff) | set(extra_qqs)) & admin_qqs)


def _profile_error_response(exc: Exception) -> JSONResponse:
    if isinstance(exc, ProfileValidationError):
        raise HTTPException(status_code=400, detail=str(exc)) from None
    if isinstance(exc, ProfileNotFoundError):
        raise HTTPException(status_code=404, detail=str(exc)) from None
    if isinstance(exc, ProfilePermissionError):
        raise HTTPException(status_code=403, detail=str(exc)) from None
    if isinstance(exc, ProfileConflictError):
        return JSONResponse(
            status_code=409,
            content={
                "detail": str(exc),
                "code": exc.code,
                "expected_version": exc.expected_version,
                "actual_version": exc.actual_version,
            },
        )
    if isinstance(exc, ProfileRecallBlockedError):
        return JSONResponse(
            status_code=409,
            content={
                "detail": str(exc),
                "code": "recall_blocked",
            },
        )
    raise exc


def _serialize_fact(fact: MemberFactRecord) -> dict[str, Any]:
    return {
        "id": fact.id,
        "scope_key": fact.scope_key,
        "category": fact.category,
        "fact_key": fact.fact_key,
        "content": fact.content,
        "confidence": fact.confidence,
        "status": fact.status,
        "base_fact_id": fact.base_fact_id,
        "version": fact.version,
        "sticky_level": fact.sticky_level,
        "source_message_id": fact.source_message_id,
        "writer": fact.writer,
        "source_kind": fact.source_kind,
        "owner_user_id": fact.owner_user_id,
        "evidence_refs": list(fact.evidence_refs),
        "last_verified_at": fact.last_verified_at,
        "created_at": fact.created_at,
        "updated_at": fact.updated_at,
    }


def _serialize_member(
    member: EffectiveMember,
    *,
    provenance: tuple[str, str] = ("", ""),
) -> dict[str, Any]:
    primary_qq = member.qq_ids[0] if member.qq_ids else None
    is_inherited_view = (
        member.owner_scope == GLOBAL_SCOPE_KEY
        and member.effective_scope != GLOBAL_SCOPE_KEY
    )
    inherited: dict[str, Any] | None = None
    if is_inherited_view:
        inherited = {
            "canonical_name": member.base_canonical_name,
            "bio": member.base_bio,
            "locked_level": member.base_locked_level,
            "canonical_name_overridden": "canonical_name" in member.overridden_fields,
            "bio_overridden": "bio" in member.overridden_fields,
            "locked_level_overridden": "locked_level" in member.overridden_fields,
        }

    writer, source_kind = provenance
    qq_bindings = [
        {
            "id": b.id,
            "scope_key": b.scope_key,
            "qq_id": b.qq_id,
            "is_primary": b.qq_id == primary_qq,
            "status": b.status,
            "sticky_level": b.sticky_level,
            "writer": b.writer,
            "source_kind": b.source_kind,
            "created_at": b.created_at,
            "updated_at": b.updated_at,
        }
        for b in member.qq_bindings
    ]
    facts = [_serialize_fact(f) for f in member.facts]
    return {
        "id": member.member_id,
        "owner_scope": member.owner_scope,
        "view_scope": member.effective_scope,
        "account_kind": member.account_kind,
        "canonical_name": member.canonical_name,
        "bio": member.bio,
        "status": member.status,
        "version": member.version,
        "override_version": member.override_version,
        "has_override": bool(
            member.override_version is not None or member.overridden_fields
        ),
        "is_override_deleted": member.is_override_deleted,
        "is_hidden_in_scope": bool(
            member.is_override_deleted or member.hidden_by_zero_qq
        ),
        "inherited": inherited,
        "locked_level": member.locked_level,
        "name_sticky_level": member.name_sticky_level,
        "bio_sticky_level": member.bio_sticky_level,
        "qq_ids": list(member.qq_ids),
        "primary_qq": primary_qq,
        "qq_bindings": qq_bindings,
        "aliases": list(member.aliases),
        "facts": facts,
        "active_fact_count": sum(1 for f in member.facts if f.status == "active"),
        "writer": writer,
        "source_kind": source_kind,
        "created_at": member.created_at,
        "updated_at": member.updated_at,
    }


def _load_member_dto(
    svc: ProfileService,
    scope: str,
    member_id: str,
    *,
    include_inactive_facts: bool = False,
) -> dict[str, Any] | None:
    member = svc.get_member(
        scope,
        member_id,
        include_hidden=True,
        include_inactive_facts=include_inactive_facts,
    )
    if member is None:
        return None
    prov = svc.store.get_provenance_map(scope, [member.member_id])
    return _serialize_member(member, provenance=prov.get(member.member_id, ("", "")))


def _query_recent_archive_messages(
    db_path: Path,
    scope: str,
    qq_id: str,
    limit: int,
) -> list[dict[str, Any]]:
    if not db_path.exists():
        return []
    conn = sqlite3.connect(
        f"{db_path.as_uri()}?mode=ro",
        uri=True,
        timeout=5.0,
    )
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA query_only=ON")
        tables = {
            str(r["name"])
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if "archive_messages" not in tables:
            return []
        cols = {
            str(r["name"])
            for r in conn.execute("PRAGMA table_info(archive_messages)").fetchall()
        }
        content_col = "text" if "text" in cols else "content"
        order_clause = "ORDER BY m.ts DESC, m.id DESC" if "ts" in cols else "ORDER BY m.id DESC"
        where_parts = ["m.group_id = ?", "m.user_id = ?"]
        join_clause = ""
        if "recalled_messages" in tables:
            join_clause = (
                "LEFT JOIN recalled_messages r "
                "ON r.group_id = m.group_id AND r.message_id = m.message_id"
            )
            where_parts.append("r.message_id IS NULL")
        if "recalled" in cols:
            where_parts.append("COALESCE(m.recalled, 0) = 0")

        sql = (
            f"SELECT m.message_id, m.sender_name, m.{content_col} AS content, m.created_at "
            f"FROM archive_messages m {join_clause} "
            f"WHERE {' AND '.join(where_parts)} "
            f"{order_clause} LIMIT ?"
        )
        cur = conn.execute(sql, (scope, qq_id, int(limit)))
        try:
            rows = cur.fetchall()
        finally:
            cur.close()
        return [
            {
                "message_id": str(r["message_id"] or ""),
                "sender_name": str(r["sender_name"] or ""),
                "content": str(r["content"] or ""),
                "created_at": str(r["created_at"] or ""),
            }
            for r in rows
        ]
    except sqlite3.Error as exc:
        logger.warning(
            "member_profiles: 查询 chat_archive 失败 scope=%s qq=%s: %s",
            scope,
            qq_id,
            exc,
        )
        return []
    finally:
        conn.close()


# ── Pydantic Request Bodies ──────────────────────────────────────────────────


class ImportProfilesBody(BaseModel):
    scope: str = Field(default=GLOBAL_SCOPE_KEY, max_length=32)
    mode: Literal["merge", "replace_scope"] = "merge"
    yaml: str = Field(max_length=MAX_IMPORT_BYTES)


class CreateMemberBody(BaseModel):
    scope: str = Field(default=GLOBAL_SCOPE_KEY, max_length=32)
    canonical_name: str = Field(..., max_length=64)
    account_kind: Literal["person", "special_account"] = "person"
    bio: str = Field(default="", max_length=256)
    qq_ids: list[str] = Field(default_factory=list, max_length=16)
    aliases: list[str] = Field(default_factory=list, max_length=32)
    locked_level: int = Field(default=0, ge=0, le=5)


class PatchMemberBody(BaseModel):
    scope: str = Field(default=GLOBAL_SCOPE_KEY, max_length=32)
    expected_version: int | None = Field(default=None, ge=0)
    canonical_name: str | None = Field(default=None, max_length=64)
    bio: str | None = Field(default=None, max_length=256)
    account_kind: Literal["person", "special_account"] | None = None
    locked_level: int | None = Field(default=None, ge=0, le=5)


class ResetOverrideBody(BaseModel):
    scope: str = Field(..., max_length=32)


class AddQQBody(BaseModel):
    scope: str = Field(default=GLOBAL_SCOPE_KEY, max_length=32)
    qq_id: str = Field(..., max_length=32)
    is_primary: bool = False


class SetPrimaryQQBody(BaseModel):
    scope: str = Field(default=GLOBAL_SCOPE_KEY, max_length=32)


class AddAliasBody(BaseModel):
    scope: str = Field(default=GLOBAL_SCOPE_KEY, max_length=32)
    alias: str = Field(..., max_length=64)


class CreateFactBody(BaseModel):
    scope: str = Field(default=GLOBAL_SCOPE_KEY, max_length=32)
    content: str = Field(..., max_length=256)
    category: str = Field(default="general", max_length=32)
    fact_key: str = Field(default="", max_length=64)


class PatchFactBody(BaseModel):
    scope: str = Field(default=GLOBAL_SCOPE_KEY, max_length=32)
    expected_version: int | None = Field(default=None, ge=1)
    content: str = Field(..., max_length=256)
    category: str | None = Field(default=None, max_length=32)


# ── 固定子路径（严格先于 /{member_id} 注册）─────────────────────────────────


@router.get("/member-profiles/scopes")
async def list_member_profile_scopes():
    def _work() -> dict[str, Any]:
        svc = _get_profile_service()
        group_scopes: set[str] = set()

        try:
            tracker = _get_stats_tracker()
            for gid in tracker.to_dict().keys():
                if _GROUP_SCOPE_RE.match(str(gid)):
                    group_scopes.add(str(gid))
        except Exception:
            logger.debug("member_profiles: 读取 stats_tracker 群列表失败", exc_info=True)

        try:
            for scope_key in svc.store.list_scopes():
                if _GROUP_SCOPE_RE.match(scope_key):
                    group_scopes.add(scope_key)
        except Exception:
            logger.debug("member_profiles: 读取 profile store 作用域列表失败", exc_info=True)

        try:
            for row in _get_scope_settings_store().list():
                gid = str(row["group_id"])
                if _GROUP_SCOPE_RE.match(gid):
                    group_scopes.add(gid)
        except Exception:
            logger.debug("member_profiles: 读取 scope_settings 群列表失败", exc_info=True)

        global_count = len(
            svc.store.list_effective_members(GLOBAL_SCOPE_KEY, include_hidden=False)
        )
        scopes: list[dict[str, Any]] = [
            {
                "scope": GLOBAL_SCOPE_KEY,
                "label": "全局档案",
                "global": True,
                "member_count": global_count,
            }
        ]
        for gid in sorted(group_scopes):
            count = len(svc.store.list_effective_members(gid, include_hidden=False))
            scopes.append(
                {
                    "scope": gid,
                    "label": gid,
                    "global": False,
                    "member_count": count,
                }
            )
        return {"scopes": scopes}

    return await asyncio.to_thread(_work)


@router.get("/member-profiles")
async def list_member_profiles(
    scope: str = Query(default=GLOBAL_SCOPE_KEY),
    q: str = Query(default="", max_length=100),
    account_kind: Literal["all", "person", "special_account"] = Query(default="all"),
    status: Literal["active", "hidden", "all"] = Query(default="active"),
    include_inactive_facts: bool = Query(default=False),
):
    norm_scope = _validate_scope(scope, allow_global=True)

    def _work() -> dict[str, Any]:
        svc = _get_profile_service()
        include_hidden = status in {"hidden", "all"}
        members = svc.list_members(
            norm_scope,
            include_hidden=include_hidden,
            query=q,
            include_inactive_facts=include_inactive_facts,
        )
        if account_kind != "all":
            members = [m for m in members if m.account_kind == account_kind]
        if status == "active":
            members = [
                m for m in members if not (m.is_override_deleted or m.hidden_by_zero_qq)
            ]
        elif status == "hidden":
            members = [
                m for m in members if (m.is_override_deleted or m.hidden_by_zero_qq)
            ]
        prov = svc.store.get_provenance_map(norm_scope, [m.member_id for m in members])
        items = [
            _serialize_member(m, provenance=prov.get(m.member_id, ("", "")))
            for m in members
        ]
        revision = svc.store.get_scope_revision(norm_scope)
        return {
            "scope": norm_scope,
            "revision": revision,
            "total": len(items),
            "items": items,
        }

    return await asyncio.to_thread(_work)


@router.get("/member-profiles/discovery")
async def discover_unregistered_members(
    scope: str = Query(...),
    min_messages: int = Query(default=5, ge=0, le=100000),
    q: str = Query(default="", max_length=100),
):
    norm_scope = _validate_scope(scope, allow_global=False)

    def _work() -> dict[str, Any]:
        svc = _get_profile_service()
        tracker = _get_stats_tracker()
        group_stats = tracker.get_stats(norm_scope)
        if group_stats is None:
            return {"scope": norm_scope, "min_messages": min_messages, "items": []}

        bound_qqs: set[str] = set()
        for m in svc.store.list_effective_members(norm_scope, include_hidden=False):
            bound_qqs.update(m.qq_ids)
        # Exclude special_account QQs even if hidden in this group scope.
        for gm in svc.store.list_effective_members(GLOBAL_SCOPE_KEY, include_hidden=False):
            if gm.account_kind == "special_account":
                bound_qqs.update(gm.qq_ids)
        bot_id = svc._bot_self_id()
        if bot_id:
            bound_qqs.add(bot_id)

        needle = q.strip().casefold()
        items: list[dict[str, Any]] = []
        user_messages = getattr(group_stats, "user_messages", {}) or {}
        user_names = getattr(group_stats, "user_names", {}) or {}
        for raw_qq, raw_count in user_messages.items():
            qq_id = str(raw_qq).strip()
            if not QQ_PATTERN.fullmatch(qq_id):
                continue
            if qq_id in bound_qqs:
                continue
            msg_count = int(raw_count)
            if msg_count < min_messages:
                continue
            display_name = str(user_names.get(qq_id) or qq_id)
            if needle and needle not in qq_id.casefold() and needle not in display_name.casefold():
                continue
            items.append(
                {
                    "qq_id": qq_id,
                    "display_name": display_name,
                    "msg_count": msg_count,
                }
            )
        items.sort(key=lambda item: (-item["msg_count"], item["qq_id"]))
        return {
            "scope": norm_scope,
            "min_messages": min_messages,
            "items": items,
        }

    return await asyncio.to_thread(_work)


@router.get("/member-profiles/discovery/{scope}/{qq_id}/recent-messages")
async def get_discovery_recent_messages(
    scope: str,
    qq_id: str,
    limit: int = Query(default=10, ge=1, le=10),
):
    norm_scope = _validate_scope(scope, allow_global=False)
    clean_qq = _validate_qq_param(qq_id)
    items = await asyncio.to_thread(
        _query_recent_archive_messages,
        Path(_CHAT_ARCHIVE_DB),
        norm_scope,
        clean_qq,
        limit,
    )
    return {
        "scope": norm_scope,
        "qq_id": clean_qq,
        "items": items,
    }


@router.get("/member-profiles/export")
async def export_member_profiles(
    scope: str = Query(default=GLOBAL_SCOPE_KEY),
    format: Literal["v2", "v1_compat"] = Query(default="v2"),
):
    norm_scope = _validate_scope(scope, allow_global=True)

    def _work() -> dict[str, Any]:
        svc = _get_profile_service()
        yaml_text = svc.export_yaml(norm_scope, format_version=format)
        filename = f"member-profiles-{norm_scope}-{format}.yaml"
        return {
            "scope": norm_scope,
            "format": format,
            "yaml": yaml_text,
            "filename": filename,
        }

    try:
        return await asyncio.to_thread(_work)
    except (
        ProfileValidationError,
        ProfileNotFoundError,
        ProfilePermissionError,
        ProfileConflictError,
        ProfileRecallBlockedError,
    ) as exc:
        return _profile_error_response(exc)


@router.post("/member-profiles/import/preview")
async def preview_import_member_profiles(body: ImportProfilesBody):
    norm_scope = _validate_scope(body.scope, allow_global=True)

    def _work() -> dict[str, Any]:
        svc = _get_profile_service()
        preview = svc.import_yaml(
            body.yaml,
            scope_key=norm_scope,
            mode=body.mode,
            dry_run=True,
            actor=_web_actor(writer="yaml_import", source_kind="yaml_import"),
        )
        return preview.to_dict()

    try:
        return await asyncio.to_thread(_work)
    except (
        ProfileValidationError,
        ProfileNotFoundError,
        ProfilePermissionError,
        ProfileConflictError,
        ProfileRecallBlockedError,
    ) as exc:
        return _profile_error_response(exc)


@router.post("/member-profiles/import")
async def import_member_profiles(body: ImportProfilesBody, request: Request):
    norm_scope = _validate_scope(body.scope, allow_global=True)
    # Mandatory Sudo pre-check AND re-verification inside BEGIN IMMEDIATE write lock.
    auth.ensure_sudo_or_raise(request, fresh=True)

    def _work() -> dict[str, Any]:
        svc = _get_profile_service()
        preview = svc.import_yaml(
            body.yaml,
            scope_key=norm_scope,
            mode=body.mode,
            dry_run=False,
            actor=_web_actor(writer="yaml_import", source_kind="yaml_import"),
            assert_write_allowed=lambda: auth.ensure_sudo_or_raise(request, fresh=True),
        )
        return preview.to_dict()

    try:
        result = await asyncio.to_thread(_work)
    except (
        ProfileValidationError,
        ProfileNotFoundError,
        ProfilePermissionError,
        ProfileConflictError,
        ProfileRecallBlockedError,
    ) as exc:
        return _profile_error_response(exc)

    audit_logger.log(
        request,
        action="import",
        target_type="member_profile",
        target_id=norm_scope,
        summary_after={
            "mode": body.mode,
            "format_version": result["format_version"],
            "created": result["created"],
            "updated": result["updated"],
            "overridden": result["overridden"],
            "deleted": result["deleted"],
            "skipped": result["skipped"],
        },
    )
    return result


@router.delete("/member-profiles/scopes/{scope}")
async def clear_member_profile_scope(scope: str, request: Request):
    norm_scope = _validate_scope(scope, allow_global=True)
    auth.ensure_sudo_or_raise(request, fresh=True)

    def _work() -> int:
        svc = _get_profile_service()
        return svc.clear_scope(
            norm_scope,
            actor=_web_actor(),
            assert_write_allowed=lambda: auth.ensure_sudo_or_raise(request, fresh=True),
        )

    try:
        deleted_count = await asyncio.to_thread(_work)
    except (
        ProfileValidationError,
        ProfileNotFoundError,
        ProfilePermissionError,
        ProfileConflictError,
        ProfileRecallBlockedError,
    ) as exc:
        return _profile_error_response(exc)

    audit_logger.log(
        request,
        action="clear_scope",
        target_type="member_profile",
        target_id=norm_scope,
        summary_after={"deleted_count": deleted_count},
    )
    return {"ok": True, "scope": norm_scope, "deleted_count": deleted_count}


# ── 单成员 CRUD 与子资源 ────────────────────────────────────────────────────


@router.post("/member-profiles", status_code=201)
async def create_member_profile(body: CreateMemberBody, request: Request):
    norm_scope = _validate_scope(body.scope, allow_global=True)
    unique_qqs = list(dict.fromkeys(str(q).strip() for q in body.qq_ids if str(q).strip()))

    def _work() -> dict[str, Any]:
        svc = _get_profile_service()

        def _check_create_sudo() -> None:
            needs_sudo = body.account_kind == "special_account" or (
                norm_scope == GLOBAL_SCOPE_KEY
                and (
                    len(unique_qqs) > 1
                    or bool(set(unique_qqs) & _global_admin_qq_set(svc))
                )
            )
            if needs_sudo:
                auth.ensure_sudo_or_raise(request, fresh=True)

        _check_create_sudo()
        member = svc.create_member(
            norm_scope,
            actor=_web_actor(),
            canonical_name=body.canonical_name,
            account_kind=body.account_kind,
            bio=body.bio,
            qq_ids=body.qq_ids,
            aliases=body.aliases,
            locked_level=body.locked_level,
            assert_write_allowed=_check_create_sudo,
        )
        dto = _load_member_dto(svc, norm_scope, member.member_id)
        assert dto is not None
        return dto

    try:
        dto = await asyncio.to_thread(_work)
    except (
        ProfileValidationError,
        ProfileNotFoundError,
        ProfilePermissionError,
        ProfileConflictError,
        ProfileRecallBlockedError,
    ) as exc:
        return _profile_error_response(exc)

    audit_logger.log(
        request,
        action="create",
        target_type="member_profile",
        target_id=dto["id"],
        summary_after={
            "scope": norm_scope,
            "canonical_name": dto["canonical_name"],
            "account_kind": dto["account_kind"],
            "qq_ids": dto["qq_ids"],
        },
    )
    return JSONResponse(status_code=201, content={"ok": True, "member": dto})


@router.get("/member-profiles/{member_id}")
async def get_member_profile(
    member_id: str,
    scope: str = Query(default=GLOBAL_SCOPE_KEY),
    include_inactive_facts: bool = Query(default=False),
):
    norm_scope = _validate_scope(scope, allow_global=True)

    def _work() -> dict[str, Any] | None:
        svc = _get_profile_service()
        return _load_member_dto(
            svc,
            norm_scope,
            member_id,
            include_inactive_facts=include_inactive_facts,
        )

    dto = await asyncio.to_thread(_work)
    if dto is None:
        raise HTTPException(status_code=404, detail=f"成员档案不存在：{member_id}")
    return {"member": dto}


@router.patch("/member-profiles/{member_id}")
async def patch_member_profile(member_id: str, body: PatchMemberBody, request: Request):
    norm_scope = _validate_scope(body.scope, allow_global=True)
    fields = body.model_fields_set & {
        "canonical_name",
        "bio",
        "account_kind",
        "locked_level",
    }
    if not fields:
        raise HTTPException(status_code=400, detail="没有需要更新的字段")
    if "account_kind" in fields and body.account_kind is None:
        raise HTTPException(status_code=400, detail="account_kind 不能为空")

    def _work() -> dict[str, Any]:
        svc = _get_profile_service()

        def _check_target_sudo(eff: EffectiveMember) -> None:
            needs_sudo = (
                eff.account_kind == "special_account"
                or body.account_kind == "special_account"
                or (
                    norm_scope == GLOBAL_SCOPE_KEY
                    and _target_holds_global_admin(svc, eff)
                )
            )
            if needs_sudo:
                auth.ensure_sudo_or_raise(request, fresh=True)

        kwargs: dict[str, Any] = {
            "actor": _web_actor(),
            "expected_version": body.expected_version,
            "assert_target_allowed": _check_target_sudo,
        }
        if "canonical_name" in fields:
            kwargs["canonical_name"] = body.canonical_name
        if "bio" in fields:
            kwargs["bio"] = body.bio
        if "account_kind" in fields:
            kwargs["account_kind"] = body.account_kind
        if "locked_level" in fields:
            kwargs["locked_level"] = body.locked_level

        updated = svc.update_member_scalars(norm_scope, member_id, **kwargs)
        dto = _load_member_dto(svc, norm_scope, updated.member_id)
        assert dto is not None
        return dto

    try:
        dto = await asyncio.to_thread(_work)
    except (
        ProfileValidationError,
        ProfileNotFoundError,
        ProfilePermissionError,
        ProfileConflictError,
        ProfileRecallBlockedError,
    ) as exc:
        return _profile_error_response(exc)

    audit_logger.log(
        request,
        action="update",
        target_type="member_profile",
        target_id=member_id,
        summary_after={
            "scope": norm_scope,
            "fields": sorted(fields),
            "version": dto["version"],
        },
    )
    return {"ok": True, "member": dto}


@router.delete("/member-profiles/{member_id}")
async def delete_member_profile(
    member_id: str,
    request: Request,
    scope: str = Query(default=GLOBAL_SCOPE_KEY),
    expected_version: int | None = Query(default=None, ge=0),
):
    norm_scope = _validate_scope(scope, allow_global=True)
    if norm_scope == GLOBAL_SCOPE_KEY:
        auth.ensure_sudo_or_raise(request, fresh=True)

    def _work() -> None:
        svc = _get_profile_service()

        def _check_target_sudo(eff: EffectiveMember) -> None:
            needs_sudo = (
                norm_scope == GLOBAL_SCOPE_KEY
                or eff.account_kind == "special_account"
                or _target_holds_global_admin(svc, eff)
            )
            if needs_sudo:
                auth.ensure_sudo_or_raise(request, fresh=True)

        svc.delete_member(
            norm_scope,
            member_id,
            actor=_web_actor(),
            expected_version=expected_version,
            assert_write_allowed=(
                (lambda: auth.ensure_sudo_or_raise(request, fresh=True))
                if norm_scope == GLOBAL_SCOPE_KEY
                else None
            ),
            assert_target_allowed=_check_target_sudo,
        )

    try:
        await asyncio.to_thread(_work)
    except (
        ProfileValidationError,
        ProfileNotFoundError,
        ProfilePermissionError,
        ProfileConflictError,
        ProfileRecallBlockedError,
    ) as exc:
        return _profile_error_response(exc)

    audit_logger.log(
        request,
        action="delete",
        target_type="member_profile",
        target_id=member_id,
        summary_after={"scope": norm_scope},
    )
    return {"ok": True, "deleted_id": member_id, "scope": norm_scope}


@router.post("/member-profiles/{member_id}/reset-override")
async def reset_member_override(
    member_id: str, body: ResetOverrideBody, request: Request
):
    norm_scope = _validate_scope(body.scope, allow_global=False)

    def _work() -> dict[str, Any]:
        svc = _get_profile_service()

        def _check_target_sudo(eff: EffectiveMember) -> None:
            if eff.account_kind == "special_account":
                auth.ensure_sudo_or_raise(request, fresh=True)

        restored = svc.reset_group_override(
            norm_scope,
            member_id,
            actor=_web_actor(),
            assert_target_allowed=_check_target_sudo,
        )
        dto = _load_member_dto(svc, norm_scope, restored.member_id)
        assert dto is not None
        return dto

    try:
        dto = await asyncio.to_thread(_work)
    except (
        ProfileValidationError,
        ProfileNotFoundError,
        ProfilePermissionError,
        ProfileConflictError,
        ProfileRecallBlockedError,
    ) as exc:
        return _profile_error_response(exc)

    audit_logger.log(
        request,
        action="reset_override",
        target_type="member_profile",
        target_id=member_id,
        summary_after={"scope": norm_scope},
    )
    return {"ok": True, "member": dto}


@router.post("/member-profiles/{member_id}/qqs")
async def add_member_qq(member_id: str, body: AddQQBody, request: Request):
    norm_scope = _validate_scope(body.scope, allow_global=True)
    clean_qq = _validate_qq_param(body.qq_id)

    def _work() -> dict[str, Any]:
        svc = _get_profile_service()

        def _check_target_sudo(eff: EffectiveMember) -> None:
            resulting_qqs = set(eff.qq_ids) | {clean_qq}
            needs_sudo = eff.account_kind == "special_account" or (
                norm_scope == GLOBAL_SCOPE_KEY
                and (
                    len(resulting_qqs) > 1
                    or _target_holds_global_admin(svc, eff, extra_qqs=(clean_qq,))
                )
            )
            if needs_sudo:
                auth.ensure_sudo_or_raise(request, fresh=True)

        svc.add_qq_binding(
            norm_scope,
            member_id,
            clean_qq,
            actor=_web_actor(),
            is_primary=body.is_primary,
            assert_target_allowed=_check_target_sudo,
        )
        dto = _load_member_dto(svc, norm_scope, member_id)
        assert dto is not None
        return dto

    try:
        dto = await asyncio.to_thread(_work)
    except (
        ProfileValidationError,
        ProfileNotFoundError,
        ProfilePermissionError,
        ProfileConflictError,
        ProfileRecallBlockedError,
    ) as exc:
        return _profile_error_response(exc)

    audit_logger.log(
        request,
        action="add_qq",
        target_type="member_profile",
        target_id=member_id,
        summary_after={"scope": norm_scope, "qq_id": clean_qq, "is_primary": body.is_primary},
    )
    return {"ok": True, "member": dto}


@router.put("/member-profiles/{member_id}/qqs/{qq_id}/primary")
async def set_member_primary_qq(
    member_id: str, qq_id: str, body: SetPrimaryQQBody, request: Request
):
    norm_scope = _validate_scope(body.scope, allow_global=True)
    clean_qq = _validate_qq_param(qq_id)

    def _work() -> dict[str, Any]:
        svc = _get_profile_service()

        def _check_target_sudo(eff: EffectiveMember) -> None:
            resulting_qqs = set(eff.qq_ids) | {clean_qq}
            needs_sudo = eff.account_kind == "special_account" or (
                norm_scope == GLOBAL_SCOPE_KEY
                and (
                    len(resulting_qqs) > 1
                    or _target_holds_global_admin(svc, eff, extra_qqs=(clean_qq,))
                )
            )
            if needs_sudo:
                auth.ensure_sudo_or_raise(request, fresh=True)

        svc.set_primary_qq(
            norm_scope,
            member_id,
            clean_qq,
            actor=_web_actor(),
            assert_target_allowed=_check_target_sudo,
        )
        dto = _load_member_dto(svc, norm_scope, member_id)
        assert dto is not None
        return dto

    try:
        dto = await asyncio.to_thread(_work)
    except (
        ProfileValidationError,
        ProfileNotFoundError,
        ProfilePermissionError,
        ProfileConflictError,
        ProfileRecallBlockedError,
    ) as exc:
        return _profile_error_response(exc)

    audit_logger.log(
        request,
        action="set_primary_qq",
        target_type="member_profile",
        target_id=member_id,
        summary_after={"scope": norm_scope, "qq_id": clean_qq},
    )
    return {"ok": True, "member": dto}


@router.delete("/member-profiles/{member_id}/qqs/{qq_id}")
async def remove_member_qq(
    member_id: str,
    qq_id: str,
    request: Request,
    scope: str = Query(default=GLOBAL_SCOPE_KEY),
):
    norm_scope = _validate_scope(scope, allow_global=True)
    clean_qq = _validate_qq_param(qq_id)

    def _work() -> dict[str, Any]:
        svc = _get_profile_service()

        def _check_target_sudo(eff: EffectiveMember) -> None:
            needs_sudo = eff.account_kind == "special_account" or (
                norm_scope == GLOBAL_SCOPE_KEY
                and (
                    len(eff.qq_ids) > 1
                    or _target_holds_global_admin(svc, eff, extra_qqs=(clean_qq,))
                )
            )
            if needs_sudo:
                auth.ensure_sudo_or_raise(request, fresh=True)

        svc.remove_qq_binding(
            norm_scope,
            member_id,
            clean_qq,
            actor=_web_actor(),
            assert_target_allowed=_check_target_sudo,
        )
        dto = _load_member_dto(svc, norm_scope, member_id)
        assert dto is not None
        return dto

    try:
        dto = await asyncio.to_thread(_work)
    except (
        ProfileValidationError,
        ProfileNotFoundError,
        ProfilePermissionError,
        ProfileConflictError,
        ProfileRecallBlockedError,
    ) as exc:
        return _profile_error_response(exc)

    audit_logger.log(
        request,
        action="remove_qq",
        target_type="member_profile",
        target_id=member_id,
        summary_after={"scope": norm_scope, "qq_id": clean_qq},
    )
    return {"ok": True, "member": dto}


@router.post("/member-profiles/{member_id}/aliases")
async def add_member_alias(member_id: str, body: AddAliasBody, request: Request):
    norm_scope = _validate_scope(body.scope, allow_global=True)

    def _work() -> dict[str, Any]:
        svc = _get_profile_service()

        def _check_target_sudo(eff: EffectiveMember) -> None:
            if eff.account_kind == "special_account":
                auth.ensure_sudo_or_raise(request, fresh=True)

        svc.add_alias(
            norm_scope,
            member_id,
            body.alias,
            actor=_web_actor(),
            assert_target_allowed=_check_target_sudo,
        )
        dto = _load_member_dto(svc, norm_scope, member_id)
        assert dto is not None
        return dto

    try:
        dto = await asyncio.to_thread(_work)
    except (
        ProfileValidationError,
        ProfileNotFoundError,
        ProfilePermissionError,
        ProfileConflictError,
        ProfileRecallBlockedError,
    ) as exc:
        return _profile_error_response(exc)

    audit_logger.log(
        request,
        action="add_alias",
        target_type="member_profile",
        target_id=member_id,
        summary_after={"scope": norm_scope, "alias": body.alias.strip()},
    )
    return {"ok": True, "member": dto}


@router.delete("/member-profiles/{member_id}/aliases/{alias}")
async def remove_member_alias(
    member_id: str,
    alias: str,
    request: Request,
    scope: str = Query(default=GLOBAL_SCOPE_KEY),
):
    norm_scope = _validate_scope(scope, allow_global=True)

    def _work() -> dict[str, Any]:
        svc = _get_profile_service()

        def _check_target_sudo(eff: EffectiveMember) -> None:
            if eff.account_kind == "special_account":
                auth.ensure_sudo_or_raise(request, fresh=True)

        svc.remove_alias(
            norm_scope,
            member_id,
            alias,
            actor=_web_actor(),
            assert_target_allowed=_check_target_sudo,
        )
        dto = _load_member_dto(svc, norm_scope, member_id)
        assert dto is not None
        return dto

    try:
        dto = await asyncio.to_thread(_work)
    except (
        ProfileValidationError,
        ProfileNotFoundError,
        ProfilePermissionError,
        ProfileConflictError,
        ProfileRecallBlockedError,
    ) as exc:
        return _profile_error_response(exc)

    audit_logger.log(
        request,
        action="remove_alias",
        target_type="member_profile",
        target_id=member_id,
        summary_after={"scope": norm_scope, "alias": alias},
    )
    return {"ok": True, "member": dto}


@router.post("/member-profiles/{member_id}/facts")
async def create_member_fact(member_id: str, body: CreateFactBody, request: Request):
    norm_scope = _validate_scope(body.scope, allow_global=True)
    if body.category not in VALID_FACT_CATEGORIES:
        raise HTTPException(status_code=400, detail=f"非法的事实分类：{body.category!r}")

    def _work() -> tuple[dict[str, Any], dict[str, Any]]:
        svc = _get_profile_service()

        def _check_target_sudo(eff: EffectiveMember) -> None:
            if eff.account_kind == "special_account":
                auth.ensure_sudo_or_raise(request, fresh=True)

        fact = svc.upsert_fact(
            norm_scope,
            member_id,
            actor=_web_actor(),
            content=body.content,
            category=body.category,
            fact_key=body.fact_key.strip(),
            assert_target_allowed=_check_target_sudo,
        )
        dto = _load_member_dto(svc, norm_scope, member_id)
        assert dto is not None
        return _serialize_fact(fact), dto

    try:
        fact_dto, dto = await asyncio.to_thread(_work)
    except (
        ProfileValidationError,
        ProfileNotFoundError,
        ProfilePermissionError,
        ProfileConflictError,
        ProfileRecallBlockedError,
    ) as exc:
        return _profile_error_response(exc)

    audit_logger.log(
        request,
        action="create_fact",
        target_type="member_profile",
        target_id=member_id,
        summary_after={
            "scope": norm_scope,
            "fact_id": fact_dto["id"],
            "category": fact_dto["category"],
        },
    )
    return {"ok": True, "fact": fact_dto, "member": dto}


@router.patch("/member-profiles/{member_id}/facts/{fact_id}")
async def patch_member_fact(
    member_id: str, fact_id: int, body: PatchFactBody, request: Request
):
    norm_scope = _validate_scope(body.scope, allow_global=True)
    if body.category is not None and body.category not in VALID_FACT_CATEGORIES:
        raise HTTPException(status_code=400, detail=f"非法的事实分类：{body.category!r}")

    def _work() -> tuple[dict[str, Any], dict[str, Any]]:
        svc = _get_profile_service()

        def _check_target_sudo(eff: EffectiveMember) -> None:
            if eff.account_kind == "special_account":
                auth.ensure_sudo_or_raise(request, fresh=True)

        fact = svc.upsert_fact(
            norm_scope,
            member_id,
            actor=_web_actor(),
            content=body.content,
            fact_id=fact_id,
            expected_version=body.expected_version,
            category=body.category,
            assert_target_allowed=_check_target_sudo,
        )
        dto = _load_member_dto(svc, norm_scope, member_id)
        assert dto is not None
        return _serialize_fact(fact), dto

    try:
        fact_dto, dto = await asyncio.to_thread(_work)
    except (
        ProfileValidationError,
        ProfileNotFoundError,
        ProfilePermissionError,
        ProfileConflictError,
        ProfileRecallBlockedError,
    ) as exc:
        return _profile_error_response(exc)

    audit_logger.log(
        request,
        action="update_fact",
        target_type="member_profile",
        target_id=member_id,
        summary_after={
            "scope": norm_scope,
            "fact_id": fact_dto["id"],
            "version": fact_dto["version"],
        },
    )
    return {"ok": True, "fact": fact_dto, "member": dto}


@router.delete("/member-profiles/{member_id}/facts/{fact_id}")
async def delete_member_fact(
    member_id: str,
    fact_id: int,
    request: Request,
    scope: str = Query(default=GLOBAL_SCOPE_KEY),
    expected_version: int | None = Query(default=None, ge=1),
):
    norm_scope = _validate_scope(scope, allow_global=True)

    def _work() -> dict[str, Any]:
        svc = _get_profile_service()

        def _check_target_sudo(eff: EffectiveMember) -> None:
            if eff.account_kind == "special_account":
                auth.ensure_sudo_or_raise(request, fresh=True)

        svc.delete_fact(
            norm_scope,
            member_id,
            fact_id,
            actor=_web_actor(),
            expected_version=expected_version,
            assert_target_allowed=_check_target_sudo,
        )
        dto = _load_member_dto(svc, norm_scope, member_id)
        assert dto is not None
        return dto

    try:
        dto = await asyncio.to_thread(_work)
    except (
        ProfileValidationError,
        ProfileNotFoundError,
        ProfilePermissionError,
        ProfileConflictError,
        ProfileRecallBlockedError,
    ) as exc:
        return _profile_error_response(exc)

    audit_logger.log(
        request,
        action="delete_fact",
        target_type="member_profile",
        target_id=member_id,
        summary_after={"scope": norm_scope, "fact_id": fact_id},
    )
    return {"ok": True, "member": dto}
