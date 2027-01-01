"""Configuration model, validation ranges, and domain constants for auto-dream."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from quickquip.llm.config_errors import ConfigError

AUTO_DREAM_ROLE_ID = "auto_dream"

# Soft guardrails & protocol timing constants (design-spec §4.2, §4.3, §5.1, §6.3)
MAX_DELETES_PER_RUN = 6
MAX_EVIDENCE_REFS = 8
ROLE_SYNC_REFRESH_SECONDS = 6 * 3600
ROLE_SYNC_STALE_FAIL_CLOSED_SECONDS = 7 * 86400
RETRY_BACKOFF_BASE_SECONDS = 30 * 60
RETRY_BACKOFF_CAP_SECONDS = 6 * 3600

# Single-role unified prompt token budgets (design-spec §6.3)
PROMPT_WINDOW_TOKEN_BUDGET = 14_000
PROMPT_MEMORY_TOKEN_BUDGET = 4_000
PROMPT_PROFILES_TOKEN_BUDGET = 4_000
PROMPT_TOMBSTONES_TOKEN_BUDGET = 1_000
PROMPT_MAX_ACTIVE_MEMBERS = 25

AUTO_DREAM_RANGES: dict[str, tuple[int, int]] = {
    "tick_interval_minutes": (5, 1440),
    "min_new_messages": (5, 500),
    "idle_minutes": (1, 720),
    "min_interval_hours": (1, 168),
    "max_scan_messages": (20, 1000),
    "max_group_runs_per_day": (1, 24),
    "max_global_runs_per_day": (1, 100),
    "tombstone_ttl_days": (7, 365),
    "tombstone_prompt_limit": (0, 100),
    "run_retention_days": (7, 365),
}

_BOOL_FIELDS = frozenset({"enabled", "idle_consolidation_enabled"})
_INT_FIELDS = frozenset(AUTO_DREAM_RANGES)
_ALL_FIELDS = _BOOL_FIELDS | _INT_FIELDS


@dataclass(slots=True)
class AutoDreamConfig:
    """Scheduling funnel and retention configuration for background auto-dream consolidation.

    Model route, reasoning effort, token/call budgets, and concurrency limits are
    owned exclusively by ``settings.subagents.roles["auto_dream"]``.
    """

    enabled: bool = False
    tick_interval_minutes: int = 15
    min_new_messages: int = 25
    idle_minutes: int = 20
    min_interval_hours: int = 12
    max_scan_messages: int = 300
    max_group_runs_per_day: int = 2
    max_global_runs_per_day: int = 10
    idle_consolidation_enabled: bool = False
    tombstone_ttl_days: int = 90
    tombstone_prompt_limit: int = 50
    run_retention_days: int = 90


def parse_auto_dream(raw: Any, *, path: str = "settings.auto_dream") -> AutoDreamConfig:
    """Validate and construct :class:`AutoDreamConfig` from a raw JSON/dict payload."""
    if not isinstance(raw, dict):
        raise ConfigError("invalid_field", "需要对象", path)
    kwargs: dict[str, Any] = {}
    for key, value in raw.items():
        field_path = f"{path}.{key}"
        if key not in _ALL_FIELDS:
            raise ConfigError("invalid_field", "未知字段", field_path)
        if key in _BOOL_FIELDS:
            if type(value) is not bool:
                raise ConfigError("invalid_field", "字段类型无效", field_path)
            kwargs[key] = value
        else:
            if type(value) is not int:
                raise ConfigError("invalid_field", "字段类型无效", field_path)
            low, high = AUTO_DREAM_RANGES[key]
            if value < low or value > high:
                raise ConfigError(
                    "invalid_field",
                    "数值超出允许范围",
                    field_path,
                    {"minimum": low, "maximum": high},
                )
            kwargs[key] = value
    return AutoDreamConfig(**kwargs)


__all__ = [
    "AUTO_DREAM_RANGES",
    "AUTO_DREAM_ROLE_ID",
    "AutoDreamConfig",
    "MAX_DELETES_PER_RUN",
    "MAX_EVIDENCE_REFS",
    "PROMPT_MAX_ACTIVE_MEMBERS",
    "PROMPT_MEMORY_TOKEN_BUDGET",
    "PROMPT_PROFILES_TOKEN_BUDGET",
    "PROMPT_TOMBSTONES_TOKEN_BUDGET",
    "PROMPT_WINDOW_TOKEN_BUDGET",
    "RETRY_BACKOFF_BASE_SECONDS",
    "RETRY_BACKOFF_CAP_SECONDS",
    "ROLE_SYNC_REFRESH_SECONDS",
    "ROLE_SYNC_STALE_FAIL_CLOSED_SECONDS",
    "parse_auto_dream",
]
