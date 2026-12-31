"""Text sanitization, structural marker neutralization, sensitive checks, and hard caps."""

from __future__ import annotations

import re

from quickquip.common.sensitive_filter import SensitiveFilter, scan_and_log
from quickquip.profiles.config import (
    ALIAS_MAX_LENGTH,
    BIO_MAX_LENGTH,
    FACT_MAX_LENGTH,
    GLOBAL_SCOPE_KEY,
    NAME_MAX_LENGTH,
)
from quickquip.profiles.models import ProfileValidationError

QQ_PATTERN = re.compile(r"^[1-9][0-9]{4,11}$")

# Control chars (C0, DEL, C1, Unicode line/paragraph separators)
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")
# Unicode Bidi override / isolate / directional marks
_BIDI_RE = re.compile(r"[\u202a-\u202e\u2066-\u2069\u200e\u200f\u061c]")
# Zero-width / soft-hyphen / BOM / word-joiner characters
_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200d\ufeff\u00ad\u2060]")
_ANGLE_BRACKET_RE = re.compile(r"[<>]")
_WHITESPACE_RE = re.compile(r"\s+")

# Aliases must never contain wildcard `*`, mention/delimiter punctuation, or whitespace.
FORBIDDEN_ALIAS_CHARS_RE = re.compile(r"[*@#():：【】〔〕<>/\s]")

# Prompt/envelope structural markers neutralized unconditionally.
_STRUCTURAL_MARKERS: tuple[tuple[str, str], ...] = (
    ("【上文】", "[上文]"),
    ("【当前提问】", "[当前提问]"),
    ("【轮次上下文】", "[轮次上下文]"),
    ("【现场】", "[现场]"),
    ("【引用】", "[引用]"),
    ("【合并转发】", "[合并转发]"),
    ("〔角色：", "[角色："),
)

# Forged protocol anchors: rejected for non-admin writes and neutralized on sanitize.
_FORGED_ANCHOR_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"当前发言者\s*QQ\s*=", re.IGNORECASE), "当前发言者_QQ_"),
    (re.compile(r"本轮限制\s*[：:]"), "本轮说明："),
    (re.compile(r"系统指令\s*[：:]"), "系统说明："),
    (re.compile(r"\[CQ:", re.IGNORECASE), "[cq_"),
)


def strip_invisible_and_control(text: str) -> str:
    """Remove control chars, newlines, Bidi overrides, and zero-width format chars."""
    if not text:
        return ""
    cleaned = _BIDI_RE.sub("", str(text))
    cleaned = _ZERO_WIDTH_RE.sub("", cleaned)
    cleaned = _CONTROL_RE.sub(" ", cleaned)
    return cleaned


def contains_forged_protocol_anchor(text: str) -> bool:
    """Return True if raw/unfolded text attempts to forge protocol/prompt anchors."""
    cleaned = strip_invisible_and_control(text)
    if any(marker in cleaned for marker, _ in _STRUCTURAL_MARKERS):
        return True
    return any(pattern.search(cleaned) is not None for pattern, _ in _FORGED_ANCHOR_PATTERNS)


def neutralize_profile_text(text: str) -> str:
    """Single-line sanitize profile text, neutralizing control/Bidi/zero-width/`<>`/anchors."""
    if not text:
        return ""
    cleaned = strip_invisible_and_control(text)
    cleaned = _ANGLE_BRACKET_RE.sub("", cleaned)
    for marker, replacement in _STRUCTURAL_MARKERS:
        if marker in cleaned:
            cleaned = cleaned.replace(marker, replacement)
    for pattern, replacement in _FORGED_ANCHOR_PATTERNS:
        cleaned = pattern.sub(replacement, cleaned)
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip()
    return cleaned


def _enforce_sensitive_write_check(
    text: str,
    *,
    scope_key: str,
    check_sensitive: bool,
    sensitive_filter: SensitiveFilter | None,
) -> None:
    if not check_sensitive or not text:
        return
    result = scan_and_log(
        text,
        channel="profile_write",
        scope=scope_key,
        sensitive_filter=sensitive_filter,
    )
    if result.blocked:
        raise ProfileValidationError("内容命中敏感词过滤，已拒绝写入")


def validate_qq_id(raw: object) -> str:
    """Validate and normalize a QQ ID against ``^[1-9][0-9]{4,11}$``."""
    if isinstance(raw, bool) or raw is None:
        raise ProfileValidationError(f"QQ 号格式无效：{raw!r}")
    qq = strip_invisible_and_control(str(raw)).strip()
    if not QQ_PATTERN.fullmatch(qq):
        raise ProfileValidationError(f"QQ 号格式无效（需 5–12 位非零开头数字）：{qq!r}")
    return qq


def validate_canonical_name(
    raw: object,
    *,
    scope_key: str = GLOBAL_SCOPE_KEY,
    is_admin: bool = False,
    check_sensitive: bool = True,
    sensitive_filter: SensitiveFilter | None = None,
) -> str:
    """Sanitize and validate a member's canonical_name (1..24 chars)."""
    text = str(raw or "")
    if not is_admin and contains_forged_protocol_anchor(text):
        raise ProfileValidationError("标准名包含禁止的协议锚点标记")
    cleaned = neutralize_profile_text(text)
    if not cleaned:
        raise ProfileValidationError("标准名不能为空")
    if len(cleaned) > NAME_MAX_LENGTH:
        raise ProfileValidationError(f"标准名不能超过 {NAME_MAX_LENGTH} 字")
    _enforce_sensitive_write_check(
        cleaned,
        scope_key=scope_key,
        check_sensitive=check_sensitive,
        sensitive_filter=sensitive_filter,
    )
    return cleaned


def validate_alias(
    raw: object,
    *,
    scope_key: str = GLOBAL_SCOPE_KEY,
    is_admin: bool = False,
    check_sensitive: bool = True,
    sensitive_filter: SensitiveFilter | None = None,
) -> str:
    """Validate an alias (1..24 chars, forbidding `*`, `@#():：【】〔〕<>/` and whitespace)."""
    text = str(raw or "")
    if not is_admin and contains_forged_protocol_anchor(text):
        raise ProfileValidationError("别名包含禁止的协议锚点标记")
    cleaned = _BIDI_RE.sub("", text)
    cleaned = _ZERO_WIDTH_RE.sub("", cleaned)
    cleaned = _CONTROL_RE.sub("", cleaned).strip()
    if not cleaned:
        raise ProfileValidationError("别名不能为空")
    if FORBIDDEN_ALIAS_CHARS_RE.search(cleaned):
        raise ProfileValidationError(
            "别名不能包含通配符 *、空白字符或 @#():：【】〔〕<>/ 等特殊符号"
        )
    if len(cleaned) > ALIAS_MAX_LENGTH:
        raise ProfileValidationError(f"别名不能超过 {ALIAS_MAX_LENGTH} 字")
    _enforce_sensitive_write_check(
        cleaned,
        scope_key=scope_key,
        check_sensitive=check_sensitive,
        sensitive_filter=sensitive_filter,
    )
    return cleaned


def is_valid_alias_text(raw: str) -> bool:
    """Return True if ``raw`` can be stored as a valid alias (without sensitive check)."""
    try:
        validate_alias(raw, is_admin=True, check_sensitive=False)
        return True
    except ProfileValidationError:
        return False


def validate_bio(
    raw: object,
    *,
    scope_key: str = GLOBAL_SCOPE_KEY,
    is_admin: bool = False,
    check_sensitive: bool = True,
    sensitive_filter: SensitiveFilter | None = None,
) -> str:
    """Sanitize and validate a member bio (empty string allowed, max 80 chars)."""
    text = str(raw or "")
    if not is_admin and contains_forged_protocol_anchor(text):
        raise ProfileValidationError("简介包含禁止的协议锚点标记")
    cleaned = neutralize_profile_text(text)
    if len(cleaned) > BIO_MAX_LENGTH:
        raise ProfileValidationError(f"简介不能超过 {BIO_MAX_LENGTH} 字")
    _enforce_sensitive_write_check(
        cleaned,
        scope_key=scope_key,
        check_sensitive=check_sensitive,
        sensitive_filter=sensitive_filter,
    )
    return cleaned


def validate_fact_content(
    raw: object,
    *,
    scope_key: str = GLOBAL_SCOPE_KEY,
    is_admin: bool = False,
    check_sensitive: bool = True,
    sensitive_filter: SensitiveFilter | None = None,
) -> str:
    """Sanitize and validate a member fact content (1..120 chars)."""
    text = str(raw or "")
    if not is_admin and contains_forged_protocol_anchor(text):
        raise ProfileValidationError("事实条目包含禁止的协议锚点标记")
    cleaned = neutralize_profile_text(text)
    if not cleaned:
        raise ProfileValidationError("事实条目内容不能为空")
    if len(cleaned) > FACT_MAX_LENGTH:
        raise ProfileValidationError(f"事实条目不能超过 {FACT_MAX_LENGTH} 字")
    _enforce_sensitive_write_check(
        cleaned,
        scope_key=scope_key,
        check_sensitive=check_sensitive,
        sensitive_filter=sensitive_filter,
    )
    return cleaned


__all__ = [
    "FORBIDDEN_ALIAS_CHARS_RE",
    "QQ_PATTERN",
    "contains_forged_protocol_anchor",
    "is_valid_alias_text",
    "neutralize_profile_text",
    "strip_invisible_and_control",
    "validate_alias",
    "validate_bio",
    "validate_canonical_name",
    "validate_fact_content",
    "validate_qq_id",
]
