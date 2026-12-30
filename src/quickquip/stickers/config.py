"""表情包子系统配置模型（归属 Format-3 DOCUMENT_ONLY_SETTINGS["stickers"]）。"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(slots=True)
class StickersConfig:
    enabled: bool = False
    auto_collect_enabled: bool = False
    use_public_pool_default: bool = True
    capture_scope: str = "emoji_only"  # "emoji_only" | "all_images"

    vlm_provider_id: str = ""
    vlm_model: str = ""
    vlm_timeout_seconds: float = 25.0

    auto_min_seen_count: int = 2
    auto_min_unique_senders: int = 2
    auto_seen_window_seconds: int = 86400
    auto_group_cooldown_seconds: int = 300
    auto_group_hourly_limit: int = 6
    auto_group_daily_limit: int = 20
    auto_global_daily_limit: int = 50
    auto_download_concurrency: int = 3
    auto_tag_concurrency: int = 2
    auto_queue_max: int = 32

    max_stickers_per_scope: int = 300
    max_public_stickers: int = 1000
    negative_ttl_days: int = 30
    max_negative_per_scope: int = 1000

    envelope_candidate_limit: int = 6
    envelope_max_tokens: int = 360
    max_inspects_per_turn: int = 3
    max_sends_per_turn: int = 1
    send_group_cooldown_seconds: int = 30
    send_same_sticker_cooldown_seconds: int = 1800
    send_group_hourly_limit: int = 20
    send_group_daily_limit: int = 100
    allow_in_passive: bool = True


CAPTURE_SCOPES: tuple[str, ...] = ("emoji_only", "all_images")

__all__ = [
    "CAPTURE_SCOPES",
    "StickersConfig",
]
