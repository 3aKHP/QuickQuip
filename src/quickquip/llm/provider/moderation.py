"""Classify upstream moderation rejections and format chat-safe provider errors."""
from __future__ import annotations

import json
from collections.abc import Sequence

import httpx

from quickquip.llm.provider.base import LLMProviderError
from quickquip.llm.sanitize import sanitize_error_message

MAX_LOG_ERROR_LENGTH = 2000
MODERATION_REJECTED_STATUS_CODES = frozenset({400, 403})
DEFAULT_MODERATION_REJECTION_PATTERNS: tuple[str, ...] = (
    "request_rejected",
    "content moderation",
    "content_policy_violation",
    "request_filtered",
    ".flagged",
    "内容审计命中风险规则",
    "the request contains sensitive words",
)
MODERATION_REJECTED_REPLY = (
    "当前请求被上游内容审核拦截，未能生成回复。可稍后重试，或使用清空上下文／切换模型命令恢复。"
)


def _raw_provider_error_text(exc: LLMProviderError) -> str:
    cause = exc.__cause__
    if isinstance(cause, httpx.HTTPStatusError):
        try:
            raw = cause.response.text
        except Exception:
            raw = ""
        if raw:
            return raw
    return str(exc)


def provider_error_log_detail(exc: LLMProviderError) -> str:
    """Mask URLs and cap the provider error detail written to application logs."""
    return sanitize_error_message(_raw_provider_error_text(exc), limit=MAX_LOG_ERROR_LENGTH)


def extract_provider_error_text(exc: LLMProviderError) -> str:
    raw = _raw_provider_error_text(exc)
    body = raw.strip()
    if body.startswith("HTTP "):
        parts = body.split(maxsplit=2)
        if len(parts) == 3 and parts[1].isdigit():
            body = parts[2]
    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        return raw.lower()
    if isinstance(payload, dict) and isinstance(payload.get("error"), dict):
        error = payload["error"]
        fields = (error.get(key) for key in ("code", "type", "message"))
        return " ".join([*(value for value in fields if isinstance(value, str)), raw]).lower()
    return raw.lower()


def is_moderation_rejection(
    exc: LLMProviderError, *, patterns: Sequence[str] | None = None
) -> bool:
    if not exc.http_reject or exc.status_code not in MODERATION_REJECTED_STATUS_CODES:
        return False
    active = DEFAULT_MODERATION_REJECTION_PATTERNS if patterns is None else patterns
    cleaned = [pattern.strip().lower() for pattern in active if pattern.strip()]
    if not cleaned:
        return False
    haystack = extract_provider_error_text(exc)
    return any(pattern in haystack for pattern in cleaned)


def format_provider_error_reply(
    exc: LLMProviderError, *, moderation_patterns: Sequence[str] | None = None
) -> str:
    if is_moderation_rejection(exc, patterns=moderation_patterns):
        return MODERATION_REJECTED_REPLY
    if exc.http_reject and exc.status_code is not None:
        return f"LLM 调用失败：上游返回 HTTP {exc.status_code}，详情已记录到服务端日志。"
    if exc.transport:
        return "LLM 调用失败：上游网络连接异常或超时，请稍后重试。"
    # Protocol failures, image downloads and malformed bodies can carry upstream text too.
    if exc.status_code is not None or isinstance(exc.__cause__, json.JSONDecodeError):
        return "LLM 调用失败：上游响应异常，详情已记录到服务端日志。"
    return f"LLM 调用失败：{sanitize_error_message(str(exc))}"
