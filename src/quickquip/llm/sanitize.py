"""Error-message, URL, header, and diagnostic trace masking policy.

错误消息在落库/展示前遮蔽 URL 与凭据并截断；诊断结果持久化前剥离 URL
userinfo 与敏感查询参数/请求头。本模块为纯函数叶子，无 llm 内部依赖。
"""
from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import parse_qsl, quote, urlsplit

MAX_SAFE_ERROR_LENGTH = 200
_REDACTED = "[REDACTED]"
_URL_PATTERN = re.compile(r"(?:https?|socks(?:4|4a|5|5h)?)://[^\s'\"<>]+", re.IGNORECASE)
_BEARER_PATTERN = re.compile(r"(?i)\b(bearer\s+)([^\s'\",;]+)")
_HEADER_SECRET_PATTERN = re.compile(
    r"(?i)\b(x-api-key|x-goog-api-key|api-key|x-auth-token|"
    r"proxy-authorization|authorization|set-cookie|cookie)(\s*:\s*)([^\r\n,;]+)"
)
_KV_SECRET_PATTERN = re.compile(
    r"(?i)(?<![A-Za-z0-9_])"
    r"(api_key|apikey|access_token|auth_token|client_secret|"
    r"key|token|secret|password|passwd|sig|signature)"
    r"(=)([^&\s'\"<>),;]+)"
)

_SENSITIVE_QUERY_NAMES = frozenset({
    "key",
    "api_key",
    "apikey",
    "x_api_key",
    "x_goog_api_key",
    "token",
    "access_token",
    "auth_token",
    "secret",
    "client_secret",
    "auth",
    "sig",
    "signature",
    "password",
    "passwd",
})
_SENSITIVE_QUERY_SUBSTRINGS = (
    "api_key",
    "apikey",
    "token",
    "secret",
    "password",
    "passwd",
    "signature",
)
_SENSITIVE_HEADER_NAMES = frozenset({
    "authorization",
    "proxy-authorization",
    "x-api-key",
    "api-key",
    "x-goog-api-key",
    "x-auth-token",
    "cookie",
    "set-cookie",
})
_SENSITIVE_HEADER_SUBSTRINGS = ("token", "secret", "key", "auth", "cookie")


def _is_sensitive_query_param(name: str) -> bool:
    normalized = name.strip().lower().replace("-", "_")
    if normalized in _SENSITIVE_QUERY_NAMES:
        return True
    return any(part in normalized for part in _SENSITIVE_QUERY_SUBSTRINGS)


def _is_sensitive_header_name(name: str) -> bool:
    normalized = name.strip().lower()
    if normalized in _SENSITIVE_HEADER_NAMES:
        return True
    return any(part in normalized for part in _SENSITIVE_HEADER_SUBSTRINGS)


def sanitize_url(url: str) -> str:
    """Mask userinfo and sensitive query params while preserving scheme/host/path."""
    if not isinstance(url, str) or not url:
        return ""
    try:
        parts = urlsplit(url)
    except ValueError:
        return "[invalid-url]"
    if not parts.scheme or not parts.netloc:
        return url
    host = parts.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    netloc = f"{host}:{parts.port}" if parts.port else host
    query = ""
    if parts.query:
        items = []
        for key, value in parse_qsl(parts.query, keep_blank_values=True):
            encoded_key = quote(key, safe="")
            if _is_sensitive_query_param(key):
                items.append(f"{encoded_key}={_REDACTED}")
            else:
                items.append(f"{encoded_key}={quote(value, safe='')}")
        query = "&".join(items)
    result = f"{parts.scheme}://{netloc}{parts.path}"
    if query:
        result = f"{result}?{query}"
    return result


def mask_urls(text: str) -> str:
    """Replace http(s) and socks proxy URLs with ``[url]``."""
    return _URL_PATTERN.sub("[url]", text)


def _mask_secrets(text: str) -> str:
    masked = mask_urls(text)
    masked = _HEADER_SECRET_PATTERN.sub(rf"\1\2{_REDACTED}", masked)
    masked = _BEARER_PATTERN.sub(rf"\1{_REDACTED}", masked)
    masked = _KV_SECRET_PATTERN.sub(rf"\1\2{_REDACTED}", masked)
    return masked


def sanitize_error_message(message: str, *, limit: int = MAX_SAFE_ERROR_LENGTH) -> str:
    """Mask URLs and credentials in an error message and truncate for safe persistence/display."""
    return _mask_secrets(message)[:limit]


def sanitize_headers_for_persistence(headers: Any) -> Any:
    """Redact sensitive HTTP header values from dict, JSON object string, or header-lines text."""
    if isinstance(headers, dict):
        return {
            str(key): _REDACTED if _is_sensitive_header_name(str(key)) else value
            for key, value in headers.items()
        }
    if not isinstance(headers, str) or not headers.strip():
        return headers
    stripped = headers.strip()
    if stripped.startswith("{"):
        try:
            parsed = json.loads(headers)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, dict):
            return json.dumps(sanitize_headers_for_persistence(parsed), ensure_ascii=False)
    separator = "\r\n" if "\r\n" in headers else "\n"
    redacted_lines: list[str] = []
    for line in headers.splitlines():
        if ":" not in line:
            redacted_lines.append(line)
            continue
        name, _sep, _value = line.partition(":")
        if _is_sensitive_header_name(name):
            redacted_lines.append(f"{name}: {_REDACTED}")
        else:
            redacted_lines.append(line)
    return separator.join(redacted_lines)


def sanitize_trace_call_for_persistence(detail: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of a trace detail safe for long-term persistence in config_runtime.db."""
    sanitized = dict(detail)
    if isinstance(sanitized.get("url"), str):
        sanitized["url"] = sanitize_url(sanitized["url"])
    for header_key in ("request_headers", "response_headers"):
        if header_key in sanitized:
            sanitized[header_key] = sanitize_headers_for_persistence(sanitized[header_key])
    for error_key in ("error", "error_message"):
        if isinstance(sanitized.get(error_key), str):
            sanitized[error_key] = sanitize_error_message(sanitized[error_key])
    return sanitized
