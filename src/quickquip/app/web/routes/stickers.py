"""Web Admin 表情包管理路由：元数据分页、鉴权后置单图上传、安全 Blob 流式下载与负库治理。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from pathlib import Path
import re
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field
from starlette.datastructures import UploadFile

from quickquip.app.web.action_queue import ActionQueueFullError, action_queue
from quickquip.app.web.audit import audit_logger
from quickquip.llm.config_document import compile_published_document
from quickquip.llm.config_service import get_config_service
from quickquip.stickers.config import StickersConfig
from quickquip.stickers.models import (
    PUBLIC_SCOPE_KEY,
    StickerNegativeRecord,
    StickerRecord,
)
from quickquip.stickers.sanitize import validate_explicit_label
from quickquip.stickers.service import StickerService
from quickquip.stickers.store import StickerConflictError

router = APIRouter()
logger = logging.getLogger(__name__)

_SCOPE_KEY_RE = re.compile(r"^(?:public|\d{5,12}|private:\d{5,15})$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_MAX_UPLOAD_IMAGE_BYTES = 5 * 1024 * 1024
_ALLOWED_MIME_BY_EXT: dict[str, str] = {
    "webp": "image/webp",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "png": "image/png",
    "gif": "image/gif",
}
_BLOB_SECURITY_HEADERS: dict[str, str] = {
    "Content-Disposition": "inline",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'none'; sandbox",
    "Cache-Control": "private, max-age=31536000, immutable",
}


def _get_sticker_service() -> StickerService:
    from quickquip.app.message_pipeline import sticker_service

    return sticker_service


def _get_action_queue():
    return action_queue


def _get_stickers_config() -> StickersConfig:
    try:
        service = get_config_service()
        published = service.read("published")
        cfg = compile_published_document(
            published["document"],
            config_dir=service.config_dir,
            revision=published["revision"],
        )
        return cfg.stickers
    except Exception:
        return StickersConfig()


def _validate_scope_key(raw: str) -> str:
    key = str(raw or "").strip()
    if not _SCOPE_KEY_RE.match(key):
        raise HTTPException(
            status_code=422,
            detail="scope_key 须为 'public'、5-12 位群号或 'private:USER_ID'",
        )
    return key


def _parse_bool(value: Any, *, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off", ""}:
        return False
    return default


def _parse_tags(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    raw = str(value).strip()
    if not raw:
        return []
    if raw.startswith("["):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                return [str(item).strip() for item in parsed if str(item).strip()]
        except ValueError:
            pass
    return [part.strip() for part in re.split(r"[,，、\s]+", raw) if part.strip()]


def _serialize_sticker(record: StickerRecord) -> dict[str, Any]:
    return {
        "id": record.id,
        "scope_key": record.scope_key,
        "label": record.label,
        "display_label": record.display_label,
        "sha256": record.sha256,
        "file_ext": record.file_ext,
        "mime_type": record.mime_type,
        "byte_size": record.byte_size,
        "width": record.width,
        "height": record.height,
        "is_animated": record.is_animated,
        "frame_count": record.frame_count,
        "preview_truncated": record.preview_truncated,
        "pinned": record.pinned,
        "desc": record.desc,
        "tags": list(record.tags),
        "emotion": record.emotion,
        "use_when": record.use_when,
        "avoid": record.avoid,
        "status": record.status,
        "source_kind": record.source_kind,
        "source_message_id": record.source_message_id,
        "owner_user_id": record.owner_user_id,
        "owner_role": record.owner_role,
        "promoted_from_id": record.promoted_from_id,
        "use_count": record.use_count,
        "last_used_at": record.last_used_at,
        "version": record.version,
        "created_at": record.created_at,
        "updated_at": record.updated_at,
    }


def _serialize_negative(record: StickerNegativeRecord) -> dict[str, Any]:
    return {
        "id": record.id,
        "scope_key": record.scope_key,
        "sha256": record.sha256,
        "dhash": record.dhash,
        "is_animated": record.is_animated,
        "media_key": record.media_key,
        "reason": record.reason,
        "expires_at": record.expires_at,
        "created_at": record.created_at,
    }


class StickerPatchBody(BaseModel):
    version: int = Field(..., ge=1)
    label: str | None = Field(default=None, max_length=64)
    desc: str | None = Field(default=None, max_length=200)
    tags: list[str] | None = None
    emotion: str | None = Field(default=None, max_length=64)
    use_when: str | None = Field(default=None, max_length=160)
    avoid: str | None = Field(default=None, max_length=160)
    status: Literal["active", "uncertain", "disabled"] | None = None
    pinned: bool | None = None


class StickerPromoteBody(BaseModel):
    public_label: str | None = Field(default=None, max_length=64)


# ── 固定子路径（严格先于 /{sticker_id} 注册）─────────────────────────────────


@router.get("/stickers")
async def list_stickers(
    scope_key: str | None = Query(default=None),
    status: Literal["active", "uncertain", "disabled"] | None = Query(default=None),
    is_animated: bool | None = Query(default=None),
    q: str = Query(default="", max_length=100),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=48, ge=1, le=96),
):
    validated_scope = _validate_scope_key(scope_key) if scope_key else None
    svc = _get_sticker_service()
    items, total = await asyncio.to_thread(
        svc.store.list_paginated,
        scope_key=validated_scope,
        status=status,
        is_animated=is_animated,
        query=q,
        page=page,
        page_size=page_size,
    )
    return {
        "items": [_serialize_sticker(item) for item in items],
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": max(1, (total + page_size - 1) // page_size),
    }


@router.get("/stickers/scopes")
async def list_sticker_scopes():
    svc = _get_sticker_service()
    scopes = await asyncio.to_thread(svc.store.list_scopes_summary)
    return {"scopes": scopes}


@router.get("/stickers/negatives")
async def list_sticker_negatives(
    scope_key: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=48, ge=1, le=96),
):
    validated_scope = _validate_scope_key(scope_key) if scope_key else None
    svc = _get_sticker_service()
    items, total = await asyncio.to_thread(
        svc.store.list_negatives,
        scope_key=validated_scope,
        page=page,
        page_size=page_size,
    )
    return {
        "items": [_serialize_negative(item) for item in items],
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": max(1, (total + page_size - 1) // page_size),
    }


@router.delete("/stickers/negatives/{negative_id}")
async def delete_sticker_negative(negative_id: int, request: Request):
    svc = _get_sticker_service()
    deleted = await asyncio.to_thread(svc.store.delete_negative, negative_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="负库记录不存在")
    audit_logger.log(
        request,
        action="delete",
        target_type="sticker_negative",
        target_id=str(negative_id),
    )
    return {"ok": True, "deleted_id": negative_id}


@router.post("/stickers/upload")
async def upload_sticker(request: Request):
    """单张 multipart/form-data 上传入口。

    路由签名故意不声明 ``File(...)`` / ``Form(...)``，保证 ``auth.protected_dependencies``
    在 multipart 解析前先完成会话与同源校验，防止未鉴权 multipart 解析 DoS。
    """
    content_type = str(request.headers.get("content-type") or "").lower()
    if "multipart/form-data" not in content_type:
        raise HTTPException(status_code=415, detail="Content-Type 须为 multipart/form-data")

    form = None
    try:
        form = await request.form(
            max_files=1,
            max_fields=16,
            max_part_size=_MAX_UPLOAD_IMAGE_BYTES,
        )
        upload = form.get("file")
        if not isinstance(upload, UploadFile):
            raise HTTPException(status_code=422, detail="缺少上传图片字段 file")

        raw_bytes = await upload.read(_MAX_UPLOAD_IMAGE_BYTES + 1)
        if not raw_bytes:
            raise HTTPException(status_code=422, detail="上传文件为空")
        if len(raw_bytes) > _MAX_UPLOAD_IMAGE_BYTES:
            raise HTTPException(status_code=413, detail="单张图片不能超过 5 MiB")

        scope_key = _validate_scope_key(str(form.get("scope_key") or PUBLIC_SCOPE_KEY))
        auto_tag = _parse_bool(form.get("auto_tag"), default=False)
        raw_label = str(form.get("label") or "").strip()
        desc = str(form.get("desc") or "").strip()
        tags = _parse_tags(form.get("tags"))
        emotion = str(form.get("emotion") or "").strip()
        use_when = str(form.get("use_when") or "").strip()
        avoid = str(form.get("avoid") or "").strip()
        pinned = _parse_bool(form.get("pinned"), default=False)
    except HTTPException:
        raise
    except Exception as exc:
        msg = str(exc)
        status_code = 413 if ("size" in msg.lower() or "large" in msg.lower()) else 400
        raise HTTPException(status_code=status_code, detail=f"无效的上传表单：{msg}") from None
    finally:
        if form is not None:
            await form.close()

    if raw_label:
        try:
            validated_label = validate_explicit_label(raw_label)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
    else:
        sha8 = hashlib.sha256(raw_bytes).hexdigest()[:8]
        validated_label = f"待打标_{sha8}" if auto_tag else f"表情_{sha8}"

    svc = _get_sticker_service()
    cfg = await asyncio.to_thread(_get_stickers_config)
    initial_status: Literal["active", "uncertain"] = "uncertain" if auto_tag else "active"

    outcome = await asyncio.to_thread(
        svc.collect_from_bytes,
        scope_key=scope_key,
        raw_bytes=raw_bytes,
        label=validated_label,
        desc=desc,
        tags=tags,
        emotion=emotion,
        use_when=use_when,
        avoid=avoid,
        source_kind="admin_upload",
        owner_role="global_admin",
        use_public_pool=(scope_key != PUBLIC_SCOPE_KEY),
        config=cfg,
        status=initial_status,
        pinned=pinned,
        allow_truncated_animated=True,
    )

    if outcome.status == "created" and outcome.sticker is not None:
        auto_tag_queued = False
        auto_tag_error = ""
        if auto_tag and not outcome.preview_truncated:
            try:
                await asyncio.to_thread(
                    _get_action_queue().enqueue,
                    "sticker_auto_tag",
                    {
                        "sticker_id": outcome.sticker.id,
                        "expected_version": outcome.sticker.version,
                    },
                )
                auto_tag_queued = True
            except ActionQueueFullError:
                auto_tag_error = "action_queue_full"
            except Exception as exc:
                logger.warning(
                    "stickers upload: 投递自动打标动作失败 sticker_id=%s: %s",
                    outcome.sticker.id,
                    exc,
                )
                auto_tag_error = "enqueue_failed"

        audit_logger.log(
            request,
            action="create",
            target_type="sticker",
            target_id=str(outcome.sticker.id),
            summary_after={
                "scope_key": scope_key,
                "label": outcome.sticker.label,
                "auto_tag_queued": auto_tag_queued,
                "preview_truncated": outcome.preview_truncated,
            },
        )
        return JSONResponse(
            status_code=201,
            content={
                "ok": True,
                "status": "created",
                "sticker": _serialize_sticker(outcome.sticker),
                "auto_tag_queued": auto_tag_queued,
                "auto_tag_error": auto_tag_error,
                "preview_truncated": outcome.preview_truncated,
            },
        )

    if outcome.status in {"already_exists", "disabled_by_admin"}:
        return JSONResponse(
            status_code=409,
            content={
                "ok": False,
                "status": outcome.status,
                "scope": outcome.scope,
                "detail": outcome.detail or "相同表情已存在",
                "sticker": (
                    _serialize_sticker(outcome.sticker) if outcome.sticker is not None else None
                ),
            },
        )

    if outcome.status == "rejected_capacity":
        raise HTTPException(status_code=409, detail=outcome.detail or "表情库已达容量上限")

    raise HTTPException(
        status_code=422,
        detail=outcome.detail or f"上传校验未通过（{outcome.status}）",
    )


def _resolve_blob_file(
    svc: StickerService,
    sha256: str,
    variant: Literal["thumb", "vlm_preview", "vlm_preview_first", "original"],
) -> tuple[Path, str]:
    store = svc.store
    blob = store.get_blob(sha256)
    if blob is None or blob.ref_count <= 0:
        raise HTTPException(status_code=404, detail="blob not found")

    if variant == "thumb":
        expected_dir = store.thumbs_dir
        candidate = store.thumb_path(blob.sha256, blob.thumb_ext)
        ext = blob.thumb_ext
    elif variant == "vlm_preview":
        if not blob.has_standard_preview:
            raise HTTPException(status_code=404, detail="preview not available")
        expected_dir = store.previews_dir
        candidate = store.preview_path(blob.sha256, truncated=False)
        ext = "jpg"
    elif variant == "vlm_preview_first":
        if not blob.has_first_preview:
            raise HTTPException(status_code=404, detail="first-frame preview not available")
        expected_dir = store.previews_dir
        candidate = store.preview_path(blob.sha256, truncated=True)
        ext = "jpg"
    else:
        expected_dir = store.originals_dir
        candidate = store.original_path(blob.sha256, blob.file_ext)
        ext = blob.file_ext

    mime_type = _ALLOWED_MIME_BY_EXT.get(ext.lower())
    if not mime_type:
        raise HTTPException(status_code=415, detail="unsupported media type")

    if candidate.is_symlink():
        raise HTTPException(status_code=404, detail="blob not found")
    try:
        base_dir = expected_dir.resolve(strict=True)
        resolved = candidate.resolve(strict=True)
    except OSError:
        raise HTTPException(status_code=404, detail="blob not found") from None

    if not resolved.is_file() or resolved.is_symlink() or not resolved.is_relative_to(base_dir):
        raise HTTPException(status_code=404, detail="blob not found")

    return resolved, mime_type


@router.get("/stickers/blobs/{sha256}")
async def get_sticker_blob(
    sha256: str,
    variant: Literal["thumb", "vlm_preview", "vlm_preview_first", "original"] = Query(
        default="thumb"
    ),
    v: str = Query(default="1", max_length=16),
):
    del v  # 仅作衍生图不可变缓存版本号查询参数
    if not _SHA256_RE.match(sha256):
        raise HTTPException(status_code=422, detail="invalid sha256")
    svc = _get_sticker_service()
    resolved, mime_type = await asyncio.to_thread(_resolve_blob_file, svc, sha256, variant)
    return FileResponse(
        path=resolved,
        media_type=mime_type,
        headers=dict(_BLOB_SECURITY_HEADERS),
    )


# ── 单条详情与写操作 ─────────────────────────────────────────────────────────


@router.get("/stickers/{sticker_id}")
async def get_sticker_detail(sticker_id: int):
    svc = _get_sticker_service()
    record = await asyncio.to_thread(svc.store.get_by_id, sticker_id)
    if record is None:
        raise HTTPException(status_code=404, detail="表情包不存在")
    return {"sticker": _serialize_sticker(record)}


@router.patch("/stickers/{sticker_id}")
async def patch_sticker(sticker_id: int, body: StickerPatchBody, request: Request):
    fields = body.model_fields_set - {"version"}
    if not fields:
        raise HTTPException(status_code=400, detail="没有需要更新的字段")

    kwargs: dict[str, Any] = {}
    for field_name in fields:
        val = getattr(body, field_name)
        if val is None:
            raise HTTPException(status_code=422, detail=f"字段 {field_name} 不能为空")
        kwargs[field_name] = val

    svc = _get_sticker_service()
    try:
        updated = await asyncio.to_thread(
            svc.update_metadata,
            sticker_id,
            expected_version=body.version,
            **kwargs,
        )
    except StickerConflictError as exc:
        return JSONResponse(
            status_code=409,
            content={
                "detail": str(exc),
                "code": exc.code,
                "existing_id": exc.existing_id,
                "existing_label": exc.existing_label,
            },
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None

    if updated is None:
        raise HTTPException(status_code=404, detail="表情包不存在")

    audit_logger.log(
        request,
        action="update",
        target_type="sticker",
        target_id=str(sticker_id),
        summary_after={"fields": sorted(fields), "version": updated.version},
    )
    return {"ok": True, "sticker": _serialize_sticker(updated)}


@router.post("/stickers/{sticker_id}/promote")
async def promote_sticker(
    sticker_id: int,
    request: Request,
    body: StickerPromoteBody | None = None,
):
    clean_label: str | None = None
    if body is not None and body.public_label is not None and body.public_label.strip():
        try:
            clean_label = validate_explicit_label(body.public_label)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None

    svc = _get_sticker_service()
    cfg = await asyncio.to_thread(_get_stickers_config)
    try:
        promoted = await asyncio.to_thread(
            svc.store.promote_to_public,
            sticker_id,
            public_label=clean_label,
            max_public_capacity=cfg.max_public_stickers,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="表情包不存在") from None
    except StickerConflictError as exc:
        return JSONResponse(
            status_code=409,
            content={
                "detail": str(exc),
                "code": exc.code,
                "existing_id": exc.existing_id,
                "existing_label": exc.existing_label,
            },
        )

    audit_logger.log(
        request,
        action="promote",
        target_type="sticker",
        target_id=str(sticker_id),
        summary_after={"public_id": promoted.id, "public_label": promoted.label},
    )
    return {"ok": True, "sticker": _serialize_sticker(promoted)}


@router.delete("/stickers/{sticker_id}")
async def delete_sticker(sticker_id: int, request: Request):
    svc = _get_sticker_service()
    deleted = await asyncio.to_thread(svc.store.delete_sticker, sticker_id)
    if deleted is None:
        raise HTTPException(status_code=404, detail="表情包不存在")
    audit_logger.log(
        request,
        action="delete",
        target_type="sticker",
        target_id=str(sticker_id),
        summary_before={"scope_key": deleted.scope_key, "label": deleted.label},
    )
    return {"ok": True, "deleted_id": sticker_id}
