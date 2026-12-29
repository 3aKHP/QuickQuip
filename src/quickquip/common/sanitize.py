"""Error-message, URL, header, and diagnostic trace masking policy.

错误消息在落库/展示前遮蔽 URL 与凭据并截断；诊断结果持久化前剥离 URL
userinfo 与敏感查询参数/请求头。本模块为纯标准库叶子，无域内依赖。
"""
from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import parse_qsl, quote, urlsplit

MAX_SAFE_ERROR_LENGTH = 200
_REDACTED = "[REDACTED]"
_URL_PATTERN = re.compile(r"(?:https?|socks(?:4|4a|5|5h)?)://[^\s'\"<>]+", re.IGNORECASE)
_AUTH_SCHEME_PATTERN = re.compile(r"(?i)\b(bearer|basic)(\s+)([^\s'\",;]+)")
_QUOTED_KV_PATTERN = re.compile(
    r"""(?:"([A-Za-z0-9_-]+)"(\s*:\s*)"([^"\r\n]*)"|'([A-Za-z0-9_-]+)'(\s*:\s*)'([^'\r\n]*)')"""
)
_HEADER_SECRET_PATTERN = re.compile(
    r"(?<![A-Za-z0-9_\"'-])([A-Za-z][A-Za-z0-9_-]*)(\s*:\s*)([^\r\n,;]+)"
)
_KV_SECRET_PATTERN = re.compile(
    r"(?<![A-Za-z0-9_-])([A-Za-z0-9_-]+)(=)([^&\s'\"<>),;]+)"
)
_STANDALONE_SECRET_PATTERN = re.compile(
    r"(?:sk-[A-Za-z0-9_-]{16,}|AIza[0-9A-Za-z_-]{30,}|"
    r"gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,})"
)

_SENSITIVE_FIELD_NAMES = frozenset({
    "authorization",
    "proxy_authorization",
    "api_key",
    "apikey",
    "x_api_key",
    "x_goog_api_key",
    "token",
    "access_token",
    "refresh_token",
    "auth_token",
    "id_token",
    "secret",
    "client_secret",
    "auth",
    "sig",
    "signature",
    "password",
    "passwd",
    "cookie",
    "set_cookie",
    "key",
})
_SENSITIVE_FIELD_SUFFIXES = (
    "_authorization",
    "_api_key",
    "_apikey",
    "_token",
    "_secret",
    "_password",
    "_passwd",
    "_cookie",
    "_sig",
    "_signature",
    "_key",
    "_auth",
)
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
_SENSITIVE_HEADER_SUBSTRINGS = (
    "token",
    "secret",
    "key",
    "auth",
    "cookie",
    "password",
    "passwd",
    "sig",
)


def _is_sensitive_field_name(name: str) -> bool:
    normalized = name.strip().lower().replace("-", "_")
    if normalized in _SENSITIVE_FIELD_NAMES:
        return True
    return normalized.endswith(_SENSITIVE_FIELD_SUFFIXES)


def _is_sensitive_query_param(name: str) -> bool:
    normalized = name.strip().lower().replace("-", "_")
    if normalized in _SENSITIVE_FIELD_NAMES or normalized.endswith("_key"):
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
        if not parts.scheme or not parts.netloc:
            return url
        host = parts.hostname or ""
        port = parts.port
    except ValueError:
        return "[invalid-url]"
    if ":" in host:
        host = f"[{host}]"
    netloc = f"{host}:{port}" if port is not None else host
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


def _redact_quoted_kv(match: re.Match[str]) -> str:
    if match.group(1) is not None:
        key, sep = match.group(1), match.group(2)
        if _is_sensitive_field_name(key):
            return f'"{key}"{sep}"{_REDACTED}"'
        return match.group(0)
    key, sep = match.group(4), match.group(5)
    if _is_sensitive_field_name(key):
        return f"'{key}'{sep}'{_REDACTED}'"
    return match.group(0)


def _redact_header_secret(match: re.Match[str]) -> str:
    name, sep = match.group(1), match.group(2)
    if _is_sensitive_field_name(name) or (
        name.lower().startswith("x-") and _is_sensitive_header_name(name)
    ):
        return f"{name}{sep}{_REDACTED}"
    return match.group(0)


def _redact_kv_secret(match: re.Match[str]) -> str:
    name, sep = match.group(1), match.group(2)
    if _is_sensitive_field_name(name):
        return f"{name}{sep}{_REDACTED}"
    return match.group(0)


def _mask_secrets(text: str) -> str:
    masked = mask_urls(text)
    masked = _QUOTED_KV_PATTERN.sub(_redact_quoted_kv, masked)
    masked = _HEADER_SECRET_PATTERN.sub(_redact_header_secret, masked)
    masked = _AUTH_SCHEME_PATTERN.sub(rf"\1\2{_REDACTED}", masked)
    masked = _KV_SECRET_PATTERN.sub(_redact_kv_secret, masked)
    masked = _STANDALONE_SECRET_PATTERN.sub(_REDACTED, masked)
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


_TRACE_SUMMARY_ALLOWED_KEYS = frozenset({
    "id",
    "event_id",
    "call_id",
    "session_id",
    "agent_loop_id",
    "loop_sequence",
    "started_at",
    "completed_at",
    "provider_id",
    "protocol",
    "model",
    "stream",
    "method",
    "url",
    "request_bytes",
    "response_status",
    "response_bytes",
    "response_raw_bytes",
    "duration_ms",
    "state",
    "error_type",
    "error_message",
    "truncated",
})

_OPERATION_PAYLOAD_ALLOWED_KEYS = frozenset({
    "provider_id",
    "model",
    "stream",
    "max_output_tokens",
    "source",
    "request_id",
})


def sanitize_url_location(raw_url: str) -> str:
    """Return scheme://host[:port]/path with userinfo, query string, and fragment stripped."""
    if not raw_url or not isinstance(raw_url, str):
        return ""
    try:
        parsed = urlsplit(raw_url.strip())
    except ValueError:
        return sanitize_url(raw_url)
    if not parsed.scheme or not parsed.hostname:
        return sanitize_url(raw_url).split("?", 1)[0].split("#", 1)[0]
    host = parsed.hostname
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    try:
        port = parsed.port
    except ValueError:
        port = None
    netloc = f"{host}:{port}" if port is not None else host
    path = parsed.path or "/"
    return f"{parsed.scheme.lower()}://{netloc}{path}"


def summarize_trace_error(
    error_type: Any,
    error_message: Any,
    response_status: Any = None,
) -> str | None:
    """Produce a safe error summary without upstream response body excerpts or secrets."""
    has_msg = isinstance(error_message, str) and bool(error_message.strip())
    has_type = isinstance(error_type, str) and bool(error_type.strip())
    status_int: int | None = None
    if isinstance(response_status, int) and not isinstance(response_status, bool):
        status_int = response_status

    if not has_msg and not has_type and (status_int is None or status_int < 400):
        return None
    parts: list[str] = []
    if has_type:
        parts.append(str(error_type).strip()[:64])
    if status_int is not None and status_int >= 400:
        parts.append(f"HTTP {status_int}")
    if parts:
        return " · ".join(parts)
    return "request_error"


def project_trace_summary(entry: dict[str, Any]) -> dict[str, Any]:
    """Project a trace call/event record onto a strict whitelist safe for non-Sudo views."""
    projected: dict[str, Any] = {}
    for key in _TRACE_SUMMARY_ALLOWED_KEYS:
        if key not in entry:
            continue
        if key == "url":
            projected["url"] = sanitize_url_location(str(entry.get("url") or ""))
        elif key == "error_message":
            projected["error_message"] = summarize_trace_error(
                entry.get("error_type"),
                entry.get("error_message"),
                entry.get("response_status"),
            )
        else:
            projected[key] = entry[key]
    if "provider_id" not in projected and isinstance(entry.get("provider"), str):
        projected["provider_id"] = entry["provider"]
    if "state" not in projected:
        status_code = entry.get("response_status")
        has_error = bool(
            entry.get("error") or entry.get("error_message") or entry.get("error_type")
        )
        if has_error or (isinstance(status_code, int) and status_code >= 400):
            projected["state"] = "error"
        else:
            projected["state"] = "success"
    if "error_message" not in projected and entry.get("error"):
        projected["error_message"] = summarize_trace_error(
            entry.get("error_type"),
            entry.get("error"),
            entry.get("response_status"),
        )
    return projected


def sanitize_operation_for_response(
    op: dict[str, Any] | None, *, include_trace_details: bool = False
) -> dict[str, Any] | None:
    """Filter trace payloads and sensitive diagnostic prompts for non-Sudo API responses."""
    if op is None or include_trace_details:
        return op
    sanitized = dict(op)
    payload = sanitized.get("payload")
    if isinstance(payload, dict):
        sanitized["payload"] = {
            k: v for k, v in payload.items() if k in _OPERATION_PAYLOAD_ALLOWED_KEYS
        }
    result = sanitized.get("result")
    if isinstance(result, dict) and isinstance(result.get("trace_calls"), list):
        filtered_calls = [
            project_trace_summary(call) if isinstance(call, dict) else call
            for call in result["trace_calls"]
        ]
        sanitized["result"] = {
            **result,
            "trace_calls": filtered_calls,
        }
    return sanitized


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


__all__ = [
    "MAX_SAFE_ERROR_LENGTH",
    "mask_urls",
    "project_trace_summary",
    "sanitize_error_message",
    "sanitize_headers_for_persistence",
    "sanitize_operation_for_response",
    "sanitize_trace_call_for_persistence",
    "sanitize_url",
    "sanitize_url_location",
    "summarize_trace_error",
]
