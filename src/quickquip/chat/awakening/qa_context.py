"""Bounded conversation evidence for the QA awakening judge and its cache."""
from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from time import time
from typing import Any

from quickquip.chat.awakening.text_signals import strip_structural_message_parts
from quickquip.common.sensitive_filter import get_filter

_NEIGHBOR_LIMIT = 3
_MAX_AGE_SECONDS = 180
_CQ_AT = re.compile(r"\[CQ:at,qq=(\d+|all)(?=[,\]])")
_TEXT_AT = re.compile(r"(?<![A-Za-z0-9_@])@([^\s@，。！？、：；,.!?\[\]]{1,32})")
_MAX_TARGETS = 5


def build_qa_context(
    recent_messages: Sequence[Mapping[str, Any]] | None,
    *,
    user_id: int | str | None,
    bot_self_id: int | str | None,
    mentioned_qq_ids: Sequence[str],
    message_text: str,
    now_ts: float | None,
) -> str:
    """Serialize the same evidence for the prompt and cache identity."""
    sensitive = get_filter()
    bot_key = str(bot_self_id) if bot_self_id is not None else None
    user_key = str(user_id) if user_id is not None else None
    now = time() if now_ts is None else now_ts

    def clean(value: str, limit: int) -> str:
        value = strip_structural_message_parts(value)
        return (sensitive.scrub(value) if sensitive.is_loaded else value)[:limit]

    def targets(text: str, qq_ids: Sequence[str]) -> list[str]:
        ids = (*qq_ids, *_CQ_AT.findall(text))
        values = [
            "bot" if qq == bot_key else "全体成员" if qq == "all" else f"QQ{qq}"
            for raw in ids
            if (qq := str(raw).strip()) and (qq.isdecimal() or qq == "all")
        ]
        text = clean(text, len(text))
        values.extend(f"@{name}" for name in _TEXT_AT.findall(text))
        return list(dict.fromkeys(clean(value, 36) for value in values))[:_MAX_TARGETS]

    neighbors = []
    for row in reversed(recent_messages or ()):
        created_at = row.get("created_at")
        age = now - created_at if isinstance(created_at, (int, float)) else None
        if age is not None and not 0 <= age <= _MAX_AGE_SECONDS:
            continue
        speaker = str(row.get("user_id") or "") or None
        role = "bot" if speaker is not None and speaker == bot_key else (
            "当前发言人" if speaker is not None and speaker == user_key else "其他群成员"
        )
        text = str(row.get("text") or "")
        neighbor = {
            "发言人": role,
            "名字": clean(str(row.get("canonical_name") or row.get("sender_name") or ""), 32),
            "@目标": targets(text, row.get("mentioned_qq_ids") or ()),
            "内容": clean(text, 160),
        }
        if age is not None:
            neighbor["距当前秒数"] = int(age)
        neighbors.append(neighbor)
        if len(neighbors) == _NEIGHBOR_LIMIT:
            break

    current_targets = targets(message_text, mentioned_qq_ids)
    if not neighbors and not current_targets:
        return ""
    return json.dumps(
        {"近期消息": neighbors[::-1], "当前消息的@目标": current_targets},
        ensure_ascii=False,
        separators=(",", ":"),
    )
