"""表情包唯一标签规范化、防注入单行清洗与 OneBot summary 噪声过滤。"""

from __future__ import annotations

from collections.abc import Sequence
import re

from quickquip.stickers.models import PUBLIC_LABEL_PREFIX

LABEL_MAX_LENGTH = 32
DESC_MAX_LENGTH = 120
EMOTION_MAX_LENGTH = 32
USE_WHEN_MAX_LENGTH = 120
AVOID_MAX_LENGTH = 80
TAG_MAX_COUNT = 8
TAG_MAX_LENGTH = 16

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")
_WHITESPACE_RE = re.compile(r"\s+")
_VALID_LABEL_RE = re.compile(r"^[\u3400-\u9fffA-Za-z0-9_-]{1,32}$")
_STRIP_LABEL_CHARS_RE = re.compile(r"[^\u3400-\u9fffA-Za-z0-9_-]+")
_ANGLE_BRACKET_RE = re.compile(r"[<>]")

# 与 llm/prompting.py:_neutralize_structural_markers 对齐的不可信结构标记集合，
# 在入库与装配层双保险中和，防止持久性提示词注入。
_STRUCTURAL_MARKERS: tuple[tuple[str, str], ...] = (
    ("【上文】", "[上文]"),
    ("【当前提问】", "[当前提问]"),
    ("【轮次上下文】", "[轮次上下文]"),
    ("【现场】", "[现场]"),
    ("【引用】", "[引用]"),
    ("【合并转发】", "[合并转发]"),
    ("〔角色：", "[角色："),
)

# OneBot 常见无意义 summary 占位噪声词
_NOISE_SUMMARIES: frozenset[str] = frozenset(
    {
        "动画表情",
        "表情",
        "图片",
        "表情图",
        "表情包",
        "商城表情",
        "推荐表情",
        "自定义表情",
        "动态表情",
        "mface",
        "face",
        "image",
        "sticker",
        "emoji",
        "gif",
    }
)
_SUMMARY_PUNCT_RE = re.compile(r"[，。！？,.!?:;：；()（）【】\[\]<>《》/\\|@#\$%\^&\*\+=~`\"']")


def neutralize_structural_markers(text: str) -> str:
    """中和可能破坏 Turn Envelope / 对话结构的锚点标记与尖括号。"""
    if not text:
        return ""
    cleaned = _CONTROL_RE.sub(" ", text)
    cleaned = _ANGLE_BRACKET_RE.sub("", cleaned)
    for marker, replacement in _STRUCTURAL_MARKERS:
        if marker in cleaned:
            cleaned = cleaned.replace(marker, replacement)
    return cleaned


def sanitize_single_line(text: str, *, max_len: int) -> str:
    """规范化为单行安全文本，消除换行、控制字符、尖括号与结构锚点。"""
    if not text:
        return ""
    cleaned = neutralize_structural_markers(str(text))
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip()
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip()
    return cleaned


def sanitize_tags(
    tags: Sequence[str] | str | None,
    *,
    max_items: int = TAG_MAX_COUNT,
    max_item_len: int = TAG_MAX_LENGTH,
) -> tuple[str, ...]:
    """清洗并去重标签数组（兼容字符串误传）。"""
    if tags is None:
        return ()
    raw_items: Sequence[str]
    if isinstance(tags, str):
        raw_items = re.split(r"[,，、;；/\s]+", tags)
    else:
        raw_items = tags
    result: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        cleaned = sanitize_single_line(str(item), max_len=max_item_len)
        if not cleaned:
            continue
        key = cleaned.casefold()
        if key in seen:
            continue
        seen.add(key)
        result.append(cleaned)
        if len(result) >= max_items:
            break
    return tuple(result)


def validate_explicit_label(raw: str) -> str:
    """严格校验管理员或显式改名提交的标签（拒绝 pub: 前缀与非法字符）。"""
    cleaned = str(raw or "").strip()
    if not cleaned:
        raise ValueError("表情包标签不能为空")
    if cleaned.lower().startswith(PUBLIC_LABEL_PREFIX):
        raise ValueError("标签不得以 pub: 开头（公共池前缀由系统自动附加）")
    if not _VALID_LABEL_RE.fullmatch(cleaned):
        raise ValueError(
            f"表情包标签仅允许中文、字母、数字、下划线与连字符，且长度为 1–{LABEL_MAX_LENGTH} 字符"
        )
    return cleaned


def normalize_auto_label(
    raw: str, *, fallback_prefix: str = "sticker", short_hash: str = ""
) -> str:
    """将模型生成或自动提取的候选标签清洗为合法唯一短标签（保证非空）。"""
    text = str(raw or "").strip()
    if text.lower().startswith(PUBLIC_LABEL_PREFIX):
        text = text[len(PUBLIC_LABEL_PREFIX) :]
    text = _CONTROL_RE.sub("", text)
    text = _WHITESPACE_RE.sub("_", text)
    text = _STRIP_LABEL_CHARS_RE.sub("_", text)
    text = re.sub(r"_+", "_", text).strip("_-")
    if text:
        return text[:LABEL_MAX_LENGTH]
    suffix = re.sub(r"[^a-zA-Z0-9]", "", short_hash)[:8] or "item"
    candidate = f"{fallback_prefix}_{suffix}"
    return candidate[:LABEL_MAX_LENGTH]


def disambiguate_label(base: str, existing_labels: set[str]) -> str:
    """在同作用域内自动为重名标签分配 `_2`、`_3`... 唯一后缀。"""
    if base not in existing_labels:
        return base
    for index in range(2, 10_000):
        suffix = f"_{index}"
        stem = base[: max(1, LABEL_MAX_LENGTH - len(suffix))].rstrip("_-") or "s"
        candidate = f"{stem}{suffix}"
        if candidate not in existing_labels:
            return candidate
    raise ValueError(f"无法为标签 {base!r} 分配唯一后缀")


def parse_display_label(raw: str) -> tuple[bool, str]:
    """解析对外标签：返回 ``(is_public, bare_label)``。"""
    text = str(raw or "").strip()
    if text.lower().startswith(PUBLIC_LABEL_PREFIX):
        return True, text[len(PUBLIC_LABEL_PREFIX) :].strip()
    return False, text


def extract_clean_summary_tags(summary: str) -> tuple[str, ...]:
    """从 OneBot summary 提取有语义的免费辅助标签（过滤 [动画表情] 等噪声）。"""
    raw = str(summary or "").strip()
    if not raw:
        return ()
    inner = raw.strip("[]【】()（） ").strip()
    if not inner or len(inner) > TAG_MAX_LENGTH:
        return ()
    if inner.casefold() in _NOISE_SUMMARIES:
        return ()
    if _SUMMARY_PUNCT_RE.search(inner):
        return ()
    cleaned = sanitize_single_line(inner, max_len=TAG_MAX_LENGTH)
    if not cleaned or cleaned.casefold() in _NOISE_SUMMARIES:
        return ()
    return (cleaned,)


__all__ = [
    "AVOID_MAX_LENGTH",
    "DESC_MAX_LENGTH",
    "EMOTION_MAX_LENGTH",
    "LABEL_MAX_LENGTH",
    "TAG_MAX_COUNT",
    "TAG_MAX_LENGTH",
    "USE_WHEN_MAX_LENGTH",
    "disambiguate_label",
    "extract_clean_summary_tags",
    "neutralize_structural_markers",
    "normalize_auto_label",
    "parse_display_label",
    "sanitize_single_line",
    "sanitize_tags",
    "validate_explicit_label",
]
