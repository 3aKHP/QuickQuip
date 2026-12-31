"""表情包统一业务门面：下载、四分支幂等收藏、后台上传、粘滞位删除与出站预备。"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
import logging
import time

from quickquip.common.admins import ActorRole, can_mutate_sticky_item, parse_actor_role
from quickquip.common.animated_media import STICKER_BUDGET, AnimatedBudgetExceeded
from quickquip.common.http_client import afetch_untrusted_bytes
from quickquip.common.image_safety import DEFAULT_MAX_IMAGE_BYTES, ImageValidationError
from quickquip.common.sensitive_filter import get_filter, log_hits
from quickquip.stickers.config import StickersConfig
from quickquip.stickers.gate import GateDecision, StickerOutboundGate
from quickquip.stickers.models import (
    CollectOutcome,
    OutboundSticker,
    PUBLIC_SCOPE_KEY,
    StickerCandidate,
    StickerRecord,
    StickerSourceKind,
    StickerStatus,
)
from quickquip.stickers.preview import PreparedMediaAssets, prepare_sticker_media
from quickquip.stickers.retrieval import (
    recall_envelope_candidates,
    search_stickers,
    suggest_similar_labels,
)
from quickquip.stickers.sanitize import (
    AVOID_MAX_LENGTH,
    DESC_MAX_LENGTH,
    EMOTION_MAX_LENGTH,
    USE_WHEN_MAX_LENGTH,
    normalize_auto_label,
    parse_display_label,
    sanitize_single_line,
    sanitize_tags,
    validate_explicit_label,
)
from quickquip.stickers.store import StickerConflictError, StickerStore

logger = logging.getLogger(__name__)

STICKER_ALLOWED_CONTENT_TYPES: frozenset[str] = frozenset(
    {
        "image/png",
        "image/jpeg",
        "image/jpg",
        "image/webp",
        "image/gif",
        "application/octet-stream",
        "binary/octet-stream",
    }
)


@dataclass(frozen=True, slots=True)
class EffectiveStickerFlags:
    enabled: bool
    auto_collect_enabled: bool
    use_public_pool: bool


def _normalize_owner_role(raw_role: str) -> str:
    clean = str(raw_role or "").strip().lower()
    if clean in ("member", "group_admin", "group_owner", "global_admin"):
        return clean
    return "unknown"


class StickerService:
    def __init__(
        self,
        store: StickerStore,
        gate: StickerOutboundGate | None = None,
        *,
        is_sensitive_blocked: Callable[[str, str], bool] | None = None,
    ) -> None:
        self.store = store
        self.gate = gate or StickerOutboundGate()
        self._is_sensitive_blocked = is_sensitive_blocked

    def _check_sensitive_blocked(self, text: str, *, scope_key: str, scene: str) -> bool:
        if not text:
            return False
        if self._is_sensitive_blocked is not None:
            return bool(self._is_sensitive_blocked(text, scope_key))
        result = get_filter().scan(text)
        if result.hits:
            log_hits(scene, scope_key, result)
        return bool(result.blocked)

    # ── 生效开关与可见性 ──────────────────────────────────────────────────────

    def resolve_scope_flags(
        self,
        scope_key: str,
        config: StickersConfig,
    ) -> EffectiveStickerFlags:
        flags = self.store.get_group_flags(scope_key)
        is_private = scope_key.startswith("private:")
        enabled = config.enabled if flags.enabled is None else flags.enabled
        auto_collect = (
            False
            if is_private or not enabled
            else (
                config.auto_collect_enabled
                if flags.auto_collect_enabled is None
                else flags.auto_collect_enabled
            )
        )
        use_public = (
            config.use_public_pool_default
            if flags.use_public_pool is None
            else flags.use_public_pool
        )
        return EffectiveStickerFlags(
            enabled=enabled,
            auto_collect_enabled=auto_collect,
            use_public_pool=use_public,
        )

    def resolve_display_label(
        self,
        scope_key: str,
        raw_label: str,
        *,
        use_public_pool: bool,
        active_only: bool = True,
    ) -> StickerRecord | None:
        is_public, bare_label = parse_display_label(raw_label)
        if not bare_label:
            return None
        if is_public:
            if not use_public_pool and scope_key != PUBLIC_SCOPE_KEY:
                return None
            record = self.store.get_by_label(PUBLIC_SCOPE_KEY, bare_label)
        else:
            record = self.store.get_by_label(scope_key, bare_label)
        if record is None:
            return None
        if active_only and record.status != "active":
            return None
        return record

    # ── 安全下载 ──────────────────────────────────────────────────────────────

    async def download_image_bytes(self, url: str) -> bytes:
        response = await afetch_untrusted_bytes(
            url,
            max_bytes=DEFAULT_MAX_IMAGE_BYTES,
            allowed_content_types=STICKER_ALLOWED_CONTENT_TYPES,
        )
        return response.body

    # ── 检索与候选召回 ────────────────────────────────────────────────────────

    def search_visible(
        self,
        scope_key: str,
        *,
        use_public_pool: bool,
        query: str = "",
        emotion: str = "",
        limit: int = 8,
    ) -> list[StickerCandidate]:
        visible = self.store.list_visible_active(scope_key, include_public=use_public_pool)
        return search_stickers(visible, query=query, emotion=emotion, limit=limit)

    def recall_for_envelope(
        self,
        scope_key: str,
        *,
        use_public_pool: bool,
        query: str,
        config: StickersConfig,
        now: float | None = None,
    ) -> list[StickerCandidate]:
        visible = self.store.list_visible_active(scope_key, include_public=use_public_pool)
        return recall_envelope_candidates(
            visible,
            scope_key=scope_key,
            query=query,
            limit=config.envelope_candidate_limit,
            same_sticker_cooldown_seconds=config.send_same_sticker_cooldown_seconds,
            now=now,
        )

    def suggest_labels(
        self,
        scope_key: str,
        raw_label: str,
        *,
        use_public_pool: bool,
        limit: int = 3,
    ) -> list[str]:
        visible = self.store.list_visible_active(scope_key, include_public=use_public_pool)
        _, bare = parse_display_label(raw_label)
        return suggest_similar_labels(visible, bare or raw_label, limit=limit)

    # ── 文件读取与两阶段出站 ──────────────────────────────────────────────────

    def read_original_bytes(self, record: StickerRecord) -> bytes | None:
        path = self.store.original_path(record.sha256, record.file_ext)
        if not path.is_file() or path.is_symlink():
            return None
        try:
            return path.read_bytes()
        except OSError:
            return None

    def read_preview_bytes(self, record: StickerRecord) -> bytes | None:
        path = self.store.preview_path(record.sha256, truncated=record.preview_truncated)
        if not path.is_file() or path.is_symlink():
            return None
        try:
            return path.read_bytes()
        except OSError:
            return None

    def reserve_outbound(
        self,
        *,
        scope_key: str,
        raw_label: str,
        use_public_pool: bool,
        config: StickersConfig,
    ) -> tuple[OutboundSticker | None, str, list[str]]:
        """工具执行期只读预检 + 读取原件快照（不提交冷却与计数）。"""
        record = self.resolve_display_label(
            scope_key, raw_label, use_public_pool=use_public_pool, active_only=True
        )
        if record is None:
            suggestions = self.suggest_labels(
                scope_key, raw_label, use_public_pool=use_public_pool, limit=3
            )
            return None, "not_found", suggestions

        decision: GateDecision = self.gate.can_send(
            scope_key=scope_key,
            sha256=record.sha256,
            group_cooldown_seconds=config.send_group_cooldown_seconds,
            same_sticker_cooldown_seconds=config.send_same_sticker_cooldown_seconds,
            hourly_limit=config.send_group_hourly_limit,
            daily_limit=config.send_group_daily_limit,
        )
        if not decision.allowed:
            return None, decision.reason, []

        raw_bytes = self.read_original_bytes(record)
        if not raw_bytes:
            return None, "missing_blob", []

        return (
            OutboundSticker(
                sticker_id=record.id,
                scope_key=scope_key,
                label=record.label,
                display_label=record.display_label,
                sha256=record.sha256,
                raw_bytes=raw_bytes,
            ),
            "ok",
            [],
        )

    def commit_outbound_delivery(self, outbound: OutboundSticker) -> None:
        """仅在协议端返回可信 message_id 后提交冷却与使用计数。"""
        self.gate.commit_send(scope_key=outbound.scope_key, sha256=outbound.sha256)
        try:
            self.store.record_usage(outbound.sticker_id)
        except Exception as exc:
            logger.warning(
                "stickers: 更新使用计数失败 sticker_id=%s: %s", outbound.sticker_id, exc
            )

    # ── 显式收藏（四分支幂等）与旁路入库 ──────────────────────────────────────

    def collect_from_bytes(
        self,
        *,
        scope_key: str,
        raw_bytes: bytes,
        label: str,
        desc: str,
        tags: Sequence[str] | str,
        emotion: str,
        use_when: str,
        avoid: str = "",
        source_kind: StickerSourceKind,
        source_message_id: str = "",
        owner_user_id: str = "",
        owner_role: str = "unknown",
        media_key: str = "",
        use_public_pool: bool = True,
        config: StickersConfig | None = None,
        status: StickerStatus = "active",
        pinned: bool = False,
        allow_truncated_animated: bool = False,
        now: float | None = None,
    ) -> CollectOutcome:
        cfg = config or StickersConfig()
        ts = time.time() if now is None else now
        is_explicit_tool = source_kind == "tool"

        try:
            assets: PreparedMediaAssets = prepare_sticker_media(
                raw_bytes,
                allow_truncated_animated=allow_truncated_animated,
                budget=STICKER_BUDGET,
            )
        except AnimatedBudgetExceeded as exc:
            return CollectOutcome(
                status="rejected_oversized_animated",
                detail=str(exc),
            )
        except (ImageValidationError, ValueError) as exc:
            return CollectOutcome(
                status="rejected_invalid_media",
                detail=str(exc),
            )

        # 分支 1–3：检查本域已有记录（含 disabled 跨动静首帧防绕过）
        local_hit = self.store.find_similar_sticker(
            scope_key,
            sha256=assets.sha256,
            dhash=assets.dhash,
            first_frame_dhash=assets.first_frame_dhash,
            is_animated=assets.is_animated,
            width=assets.width,
            height=assets.height,
            max_hamming=2,
        )
        if local_hit is not None:
            if local_hit.status == "disabled":
                return CollectOutcome(
                    status="disabled_by_admin",
                    scope="local",
                    sticker=local_hit,
                    detail="该表情已被管理员停用，禁止重新收录",
                )
            if media_key:
                self.store.bind_media_key(
                    scope_key,
                    media_key,
                    target_kind="sticker",
                    target_id=local_hit.id,
                    now=ts,
                )
            return CollectOutcome(
                status="already_exists",
                scope="local",
                sticker=local_hit,
                status_detail=local_hit.status,
            )

        # 分支 5：检查全局公共池（仅当本域开启公共池继承且命中 active 时短路）
        if use_public_pool and scope_key != PUBLIC_SCOPE_KEY:
            pub_hit = self.store.find_similar_sticker(
                PUBLIC_SCOPE_KEY,
                sha256=assets.sha256,
                dhash=assets.dhash,
                first_frame_dhash=assets.first_frame_dhash,
                is_animated=assets.is_animated,
                width=assets.width,
                height=assets.height,
                max_hamming=2,
            )
            if pub_hit is not None and pub_hit.status == "active":
                return CollectOutcome(
                    status="already_exists",
                    scope="public",
                    sticker=pub_hit,
                    status_detail="active",
                )

        # 分支 4：显式收藏允许覆盖旁路负库；旁路采集命中负库直接短路
        if is_explicit_tool or source_kind == "admin_upload":
            self.store.clear_negatives_for_media(
                scope_key,
                sha256=assets.sha256,
                dhash=assets.dhash,
                is_animated=assets.is_animated,
                media_key=media_key,
            )
        else:
            neg = self.store.find_active_negative(
                scope_key,
                sha256=assets.sha256,
                dhash=assets.dhash,
                is_animated=assets.is_animated,
                media_key=media_key,
                max_hamming=1,
                now=ts,
            )
            if neg is not None:
                return CollectOutcome(
                    status="already_exists",
                    scope="negative",
                    detail=neg.reason,
                )

        # 单行化与敏感词拦截（严格按 .blocked 判定）
        clean_label = normalize_auto_label(label, short_hash=assets.sha256[:8])
        clean_desc = sanitize_single_line(desc, max_len=DESC_MAX_LENGTH)
        clean_tags = sanitize_tags(tags)
        clean_emotion = sanitize_single_line(emotion, max_len=EMOTION_MAX_LENGTH)
        clean_use_when = sanitize_single_line(use_when, max_len=USE_WHEN_MAX_LENGTH)
        clean_avoid = sanitize_single_line(avoid, max_len=AVOID_MAX_LENGTH)

        combined_text = " ".join(
            part
            for part in (
                clean_label,
                clean_desc,
                " ".join(clean_tags),
                clean_emotion,
                clean_use_when,
                clean_avoid,
            )
            if part
        )
        if self._check_sensitive_blocked(
            combined_text, scope_key=scope_key, scene="sticker_ingest"
        ):
            if source_kind == "auto":
                self.store.add_negative(
                    scope_key=scope_key,
                    sha256=assets.sha256,
                    dhash=assets.dhash,
                    is_animated=assets.is_animated,
                    media_key=media_key,
                    reason="sensitive",
                    ttl_seconds=cfg.negative_ttl_days * 86400,
                    max_per_scope=cfg.max_negative_per_scope,
                    now=ts,
                )
            return CollectOutcome(
                status="rejected_sensitive",
                detail="表情包文本元数据命中敏感词拦截",
            )

        norm_owner_id = str(owner_user_id or "").strip() if source_kind == "tool" else ""
        norm_owner_role = (
            _normalize_owner_role(owner_role)
            if source_kind == "tool"
            else ("global_admin" if source_kind in ("admin_upload", "promoted") else "unknown")
        )
        capacity = (
            cfg.max_public_stickers
            if scope_key == PUBLIC_SCOPE_KEY
            else cfg.max_stickers_per_scope
        )
        try:
            record = self.store.insert_sticker_with_assets(
                scope_key=scope_key,
                label=clean_label,
                assets=assets,
                desc=clean_desc,
                tags=clean_tags,
                emotion=clean_emotion,
                use_when=clean_use_when,
                avoid=clean_avoid,
                status=status,
                source_kind=source_kind,
                source_message_id=source_message_id,
                owner_user_id=norm_owner_id,
                owner_role=norm_owner_role,
                media_key=media_key,
                pinned=pinned,
                allow_auto_disambiguate=True,
                max_scope_capacity=capacity,
                evict_auto_lru=(source_kind == "auto"),
                now=ts,
            )
        except StickerConflictError as exc:
            if exc.code == "capacity_exceeded":
                return CollectOutcome(status="rejected_capacity", detail=str(exc))
            if exc.code == "duplicate_sha256" and exc.existing_id is not None:
                existing = self.store.get_by_id(exc.existing_id)
                if existing is not None:
                    return CollectOutcome(
                        status="already_exists",
                        scope="local",
                        sticker=existing,
                        status_detail=existing.status,
                    )
            raise

        return CollectOutcome(
            status="created",
            scope="public" if scope_key == PUBLIC_SCOPE_KEY else "local",
            sticker=record,
            preview_truncated=assets.preview_truncated,
        )

    # ── Web Admin 编辑与粘滞位权限校验 ────────────────────────────────────────

    def update_metadata(
        self,
        sticker_id: int,
        *,
        expected_version: int,
        label: str | None = None,
        desc: str | None = None,
        tags: Sequence[str] | str | None = None,
        emotion: str | None = None,
        use_when: str | None = None,
        avoid: str | None = None,
        status: StickerStatus | None = None,
        pinned: bool | None = None,
        now: float | None = None,
    ) -> StickerRecord | None:
        existing = self.store.get_by_id(sticker_id)
        if existing is None:
            return None

        clean_label = validate_explicit_label(label) if label is not None else None
        clean_desc = (
            sanitize_single_line(desc, max_len=DESC_MAX_LENGTH)
            if desc is not None
            else None
        )
        clean_tags = sanitize_tags(tags) if tags is not None else None
        clean_emotion = (
            sanitize_single_line(emotion, max_len=EMOTION_MAX_LENGTH)
            if emotion is not None
            else None
        )
        clean_use_when = (
            sanitize_single_line(use_when, max_len=USE_WHEN_MAX_LENGTH)
            if use_when is not None
            else None
        )
        clean_avoid = (
            sanitize_single_line(avoid, max_len=AVOID_MAX_LENGTH)
            if avoid is not None
            else None
        )

        combined = " ".join(
            part
            for part in (
                clean_label or existing.label,
                clean_desc if clean_desc is not None else existing.desc,
                " ".join(clean_tags if clean_tags is not None else existing.tags),
                clean_emotion if clean_emotion is not None else existing.emotion,
                clean_use_when if clean_use_when is not None else existing.use_when,
                clean_avoid if clean_avoid is not None else existing.avoid,
            )
            if part
        )
        if self._check_sensitive_blocked(
            combined, scope_key=existing.scope_key, scene="sticker_edit"
        ):
            raise ValueError("表情包文本元数据命中敏感词拦截")

        return self.store.update_sticker(
            sticker_id,
            expected_version=expected_version,
            label=clean_label,
            desc=clean_desc,
            tags=clean_tags,
            emotion=clean_emotion,
            use_when=clean_use_when,
            avoid=clean_avoid,
            status=status,
            pinned=pinned,
            now=now,
        )

    @staticmethod
    def can_update_in_chat(
        record: StickerRecord,
        *,
        actor_user_id: int | str,
        actor_role: ActorRole | str,
    ) -> bool:
        """群/私聊对话内更新表情包名称与描述的权限校验。

        - 公共池（public）与非 active 条目（含 disabled 停用墓碑）一律禁止对话内修改；
        - Web Admin 上传（admin_upload）与提升（promoted）条目仅全局管理员可改；
        - 本会话启用中的 tool / auto 条目允许成员协作纠错更名与完善描述。
        """
        del actor_user_id
        parsed_actor = (
            actor_role
            if isinstance(actor_role, ActorRole)
            else parse_actor_role(actor_role)
        )
        if record.scope_key == PUBLIC_SCOPE_KEY or record.status != "active":
            return False
        if record.source_kind in ("admin_upload", "promoted"):
            return parsed_actor >= ActorRole.GLOBAL_ADMIN
        return True

    @staticmethod
    def can_delete_in_chat(
        record: StickerRecord,
        *,
        actor_user_id: int | str,
        actor_role: ActorRole | str,
    ) -> bool:
        """群/私聊 `/stickers del` 粘滞位权限校验（严格复用 common/admins.py）。"""
        parsed_actor = (
            actor_role
            if isinstance(actor_role, ActorRole)
            else parse_actor_role(actor_role)
        )
        if record.scope_key == PUBLIC_SCOPE_KEY:
            return False
        # disabled 停用墓碑硬性禁止非全局管理员删除（防自删复活）
        if record.status == "disabled":
            return parsed_actor >= ActorRole.GLOBAL_ADMIN
        origin = "web" if record.source_kind in ("admin_upload", "promoted") else "chat"
        return can_mutate_sticky_item(
            actor_user_id=actor_user_id,
            actor_role=parsed_actor,
            owner_user_id=record.owner_user_id or None,
            origin_role=record.owner_role,
            origin=origin,
            legacy_min_role=ActorRole.GROUP_ADMIN,
        )


__all__ = [
    "EffectiveStickerFlags",
    "STICKER_ALLOWED_CONTENT_TYPES",
    "StickerService",
]
