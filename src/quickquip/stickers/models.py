"""表情包子系统纯领域数据模型（仅依赖标准库）。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

PUBLIC_SCOPE_KEY = "public"
PUBLIC_LABEL_PREFIX = "pub:"

StickerStatus = Literal["active", "uncertain", "disabled"]
StickerSourceKind = Literal["auto", "tool", "admin_upload", "promoted"]


@dataclass(frozen=True, slots=True)
class InboundMediaCandidate:
    """入站消息中提取的可信图片/表情元数据（不携带模型可控 URL）。"""

    url: str
    media_key: str = ""
    is_emoji_segment: bool = False
    summary: str = ""
    segment_type: str = "image"  # "image" | "mface"
    message_id: str = ""
    sender_id: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "url": self.url,
            "media_key": self.media_key,
            "is_emoji_segment": self.is_emoji_segment,
            "summary": self.summary,
            "segment_type": self.segment_type,
            "message_id": self.message_id,
            "sender_id": self.sender_id,
        }

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> "InboundMediaCandidate":
        return cls(
            url=str(data.get("url", "") or "").strip(),
            media_key=str(data.get("media_key", "") or "").strip(),
            is_emoji_segment=bool(data.get("is_emoji_segment", False)),
            summary=str(data.get("summary", "") or "").strip(),
            segment_type=str(data.get("segment_type", "image") or "image").strip(),
            message_id=str(data.get("message_id", "") or "").strip(),
            sender_id=str(data.get("sender_id", "") or "").strip(),
        )


@dataclass(frozen=True, slots=True)
class StickerBlob:
    sha256: str
    file_ext: str
    thumb_ext: str
    has_standard_preview: bool
    has_first_preview: bool
    byte_size: int
    ref_count: int
    pin_until: float
    updated_at: float


@dataclass(frozen=True, slots=True)
class StickerRecord:
    id: int
    scope_key: str
    label: str
    sha256: str
    dhash: str
    first_frame_dhash: str
    file_ext: str
    mime_type: str
    byte_size: int
    width: int
    height: int
    is_animated: bool
    frame_count: int
    preview_truncated: bool
    pinned: bool
    desc: str
    tags: tuple[str, ...]
    emotion: str
    use_when: str
    avoid: str
    status: StickerStatus
    source_kind: StickerSourceKind
    source_message_id: str
    owner_user_id: str
    owner_role: str
    promoted_from_id: int | None
    use_count: int
    last_used_at: float | None
    version: int
    created_at: float
    updated_at: float

    @property
    def display_label(self) -> str:
        if self.scope_key == PUBLIC_SCOPE_KEY:
            return f"{PUBLIC_LABEL_PREFIX}{self.label}"
        return self.label

    @property
    def preview_filename(self) -> str:
        if self.preview_truncated:
            return f"{self.sha256}.first.jpg"
        return f"{self.sha256}.jpg"

    @property
    def original_filename(self) -> str:
        return f"{self.sha256}.{self.file_ext}"


@dataclass(frozen=True, slots=True)
class StickerNegativeRecord:
    id: int
    scope_key: str
    sha256: str
    dhash: str
    is_animated: bool
    media_key: str
    reason: str
    expires_at: float
    created_at: float


@dataclass(frozen=True, slots=True)
class StickerGroupFlags:
    scope_key: str
    enabled: bool | None = None
    auto_collect_enabled: bool | None = None
    use_public_pool: bool | None = None
    updated_at: float = 0.0


@dataclass(frozen=True, slots=True)
class StickerCandidate:
    record: StickerRecord
    score: float


@dataclass(frozen=True, slots=True)
class OutboundSticker:
    """工具循环内预留、待出站拿到可信 message_id 后正式 Commit 的表情载荷。"""

    sticker_id: int
    scope_key: str
    label: str
    display_label: str
    sha256: str
    raw_bytes: bytes = field(repr=False)


@dataclass(frozen=True, slots=True)
class CollectOutcome:
    status: Literal[
        "created",
        "already_exists",
        "disabled_by_admin",
        "rejected_oversized_animated",
        "rejected_sensitive",
        "rejected_invalid_media",
        "rejected_recalled",
        "rejected_capacity",
        "rejected_rate_limited",
    ]
    scope: str = ""
    sticker: StickerRecord | None = None
    status_detail: str = ""
    detail: str = ""
    preview_truncated: bool = False


__all__ = [
    "CollectOutcome",
    "InboundMediaCandidate",
    "OutboundSticker",
    "PUBLIC_LABEL_PREFIX",
    "PUBLIC_SCOPE_KEY",
    "StickerBlob",
    "StickerCandidate",
    "StickerGroupFlags",
    "StickerNegativeRecord",
    "StickerRecord",
    "StickerSourceKind",
    "StickerStatus",
]
