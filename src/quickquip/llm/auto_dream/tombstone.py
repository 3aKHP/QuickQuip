"""Tombstone text normalization, SHA-256 hashing, and bounded prompt formatting."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from quickquip.common.sensitive_filter import (
    SCRUB_PLACEHOLDER,
    SensitiveFilter,
    get_filter as get_sensitive_filter,
)
from quickquip.llm.auto_dream.config import PROMPT_TOMBSTONES_TOKEN_BUDGET
from quickquip.llm.store_parts.auto_dream import (
    normalize_tombstone_text as normalize_tombstone_text,
    single_line_truncate as single_line_truncate,
    tombstone_sha256 as tombstone_sha256,
)
from quickquip.llm.token_estimate import estimate_tokens
from quickquip.profiles.sanitize import neutralize_profile_text


def _scrub_hint(text: str, sensitive: SensitiveFilter | None) -> str:
    cleaned = neutralize_profile_text(text)
    if not cleaned:
        return ""
    active_filter = sensitive if sensitive is not None else get_sensitive_filter()
    if active_filter is not None and active_filter.is_loaded:
        cleaned = active_filter.scrub(cleaned, SCRUB_PLACEHOLDER)
    return cleaned


def format_tombstones_for_prompt(
    tombstones: Sequence[Mapping[str, Any]],
    *,
    max_items: int = 50,
    max_tokens: int = PROMPT_TOMBSTONES_TOKEN_BUDGET,
    sensitive_filter: SensitiveFilter | None = None,
) -> str:
    """Format active forgotten-memory tombstones into a bounded fenced prompt block."""
    cap = max(0, int(max_items))
    if cap == 0 or not tombstones:
        return ""
    header = "<forgotten_memory_tombstones>"
    footer = "</forgotten_memory_tombstones>"
    intro = "以下主题近期被手动遗忘，严禁重新补记相同或等价内容："
    lines: list[str] = []
    used_tokens = estimate_tokens(f"{header}\n{intro}\n{footer}")

    for item in tombstones[:cap]:
        title = _scrub_hint(str(item.get("title_hint") or ""), sensitive_filter)
        summary = _scrub_hint(str(item.get("summary_hint") or ""), sensitive_filter)
        title = single_line_truncate(title, 64)
        summary = single_line_truncate(summary, 80)
        if title and summary and title != summary:
            entry = f"- {title}：{summary}"
        elif title or summary:
            entry = f"- {title or summary}"
        else:
            continue
        entry_tokens = estimate_tokens(entry)
        if used_tokens + entry_tokens > max_tokens:
            break
        lines.append(entry)
        used_tokens += entry_tokens

    if not lines:
        return ""
    return "\n".join([header, intro, *lines, footer])


__all__ = [
    "format_tombstones_for_prompt",
    "normalize_tombstone_text",
    "single_line_truncate",
    "tombstone_sha256",
]
