"""Compatibility re-export of ``quickquip.common.sanitize``."""
from __future__ import annotations

from quickquip.common.sanitize import (
    MAX_SAFE_ERROR_LENGTH,
    mask_urls,
    sanitize_error_message,
    sanitize_headers_for_persistence,
    sanitize_trace_call_for_persistence,
    sanitize_url,
)

__all__ = [
    "MAX_SAFE_ERROR_LENGTH",
    "mask_urls",
    "sanitize_error_message",
    "sanitize_headers_for_persistence",
    "sanitize_trace_call_for_persistence",
    "sanitize_url",
]
