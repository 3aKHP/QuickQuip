"""Shared text sanitization tables and anti-injection neutralization helpers.

Pure standard-library leaf module shared by ``profiles/sanitize.py`` and
``llm/prompting.py`` so control-char stripping, Bidi/zero-width stripping,
structural prompt-marker neutralization, and forged protocol anchor defense
stay on a single authoritative definition.
"""

from __future__ import annotations

import re
from typing import Literal

# Control chars (C0, DEL, C1, Unicode line/paragraph separators)
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")
# Same as CONTROL_RE except preserves LF (\n) and CR (\r) for multiline blocks
MULTILINE_CONTROL_RE = re.compile(r"[\x00-\x09\x0b\x0c\x0e-\x1f\x7f-\x9f\u2028\u2029]")
# Unicode Bidi override / isolate / directional marks
BIDI_RE = re.compile(r"[\u202a-\u202e\u2066-\u2069\u200e\u200f\u061c]")
# Zero-width / soft-hyphen / BOM / word-joiner characters
ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200d\ufeff\u00ad\u2060]")
ANGLE_BRACKET_RE = re.compile(r"[<>]")
WHITESPACE_RE = re.compile(r"\s+")

BracketStyle = Literal["square", "lenticular"]

# Canonical prompt/envelope structural markers: (raw_marker, inner_label, is_closed)
_CANONICAL_STRUCTURAL_MARKERS: tuple[tuple[str, str, bool], ...] = (
    ("【上文】", "上文", True),
    ("【现场】", "现场", True),
    ("【当前提问】", "当前提问", True),
    ("【轮次上下文】", "轮次上下文", True),
    ("【内部触发说明】", "内部触发说明", True),
    ("【引用】", "引用", True),
    ("【合并转发】", "合并转发", True),
    ("〔角色：", "角色：", False),
)


def build_structural_markers(
    bracket_style: BracketStyle = "square",
) -> tuple[tuple[str, str], ...]:
    """Return ``(raw_marker, safe_replacement)`` table for the chosen bracket style."""
    if bracket_style == "lenticular":
        left, right = "〖", "〗"
    elif bracket_style == "square":
        left, right = "[", "]"
    else:
        raise ValueError(f"Unsupported bracket_style: {bracket_style!r}")
    return tuple(
        (raw, f"{left}{label}{right}" if closed else f"{left}{label}")
        for raw, label, closed in _CANONICAL_STRUCTURAL_MARKERS
    )


STRUCTURAL_MARKERS_SQUARE: tuple[tuple[str, str], ...] = build_structural_markers("square")
STRUCTURAL_MARKERS_LENTICULAR: tuple[tuple[str, str], ...] = build_structural_markers(
    "lenticular"
)

# Forged protocol anchors: rejected for non-admin writes and neutralized on sanitize.
FORGED_ANCHOR_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"当前发言者\s*QQ\s*=", re.IGNORECASE), "当前发言者_QQ_"),
    (re.compile(r"本轮限制\s*[：:]"), "本轮说明："),
    (re.compile(r"系统指令\s*[：:]"), "系统说明："),
    (re.compile(r"\[CQ:", re.IGNORECASE), "[cq_"),
)


def strip_invisible_and_control(
    text: str,
    *,
    preserve_newlines: bool = False,
    control_replacement: str = " ",
) -> str:
    """Remove Bidi/zero-width format chars and neutralize control chars."""
    if not text:
        return ""
    cleaned = BIDI_RE.sub("", str(text))
    cleaned = ZERO_WIDTH_RE.sub("", cleaned)
    ctrl_re = MULTILINE_CONTROL_RE if preserve_newlines else CONTROL_RE
    return ctrl_re.sub(control_replacement, cleaned)


def contains_forged_protocol_anchor(text: str) -> bool:
    """Return True if raw/unfolded text attempts to forge protocol/prompt anchors."""
    cleaned = strip_invisible_and_control(text)
    if any(raw in cleaned for raw, _, _ in _CANONICAL_STRUCTURAL_MARKERS):
        return True
    return any(pattern.search(cleaned) is not None for pattern, _ in FORGED_ANCHOR_PATTERNS)


def neutralize_untrusted_text(
    text: str,
    *,
    preserve_newlines: bool = False,
    collapse_whitespace: bool = True,
    bracket_style: BracketStyle = "square",
) -> str:
    """Neutralize control/Bidi/zero-width chars, angle brackets, and forged anchors."""
    if not text:
        return ""
    cleaned = strip_invisible_and_control(text, preserve_newlines=preserve_newlines)
    cleaned = ANGLE_BRACKET_RE.sub("", cleaned)
    markers = (
        STRUCTURAL_MARKERS_LENTICULAR
        if bracket_style == "lenticular"
        else STRUCTURAL_MARKERS_SQUARE
    )
    for marker, replacement in markers:
        if marker in cleaned:
            cleaned = cleaned.replace(marker, replacement)
    for pattern, replacement in FORGED_ANCHOR_PATTERNS:
        cleaned = pattern.sub(replacement, cleaned)
    if collapse_whitespace:
        cleaned = WHITESPACE_RE.sub(" ", cleaned).strip()
    return cleaned


__all__ = [
    "ANGLE_BRACKET_RE",
    "BIDI_RE",
    "BracketStyle",
    "CONTROL_RE",
    "FORGED_ANCHOR_PATTERNS",
    "MULTILINE_CONTROL_RE",
    "STRUCTURAL_MARKERS_LENTICULAR",
    "STRUCTURAL_MARKERS_SQUARE",
    "WHITESPACE_RE",
    "ZERO_WIDTH_RE",
    "build_structural_markers",
    "contains_forged_protocol_anchor",
    "neutralize_untrusted_text",
    "strip_invisible_and_control",
]
