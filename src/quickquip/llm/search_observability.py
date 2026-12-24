"""Structured, privacy-safe observability helpers for web search execution.

All helpers emit only counts, lengths, statuses, and non-sensitive action labels.
Queries, URLs, raw webpage text, credentials, and user identifiers are never
included in telemetry tags or log payloads. Missing token/cost values remain
``None`` rather than being coerced to ``0``.
"""

from __future__ import annotations

import json
from typing import Any, Mapping, Sequence

from quickquip.llm.responses_capabilities import (
    RESPONSES_HOSTED_TOOLS,
    RESPONSES_STANDALONE_SEARCH,
    effective_hosted_tools,
)
from quickquip.llm.token_estimate import estimate_tokens
from quickquip.search.responses_web import TOOL_NAME as WEB_RUN_TOOL_NAME
from quickquip.search.responses_web import operation_count

ACTION_DETAIL_UNKNOWN = "动作详情未知"


def utf8_bytes(text: str) -> int:
    return len(text.encode("utf-8"))


def operation_breakdown(commands: Mapping[str, Any]) -> dict[str, int]:
    """Count standalone operations per command array without recording arguments."""
    counts: dict[str, int] = {}
    for key, value in commands.items():
        if key != "response_length" and isinstance(value, list) and value:
            counts[str(key)] = len(value)
    return counts


def build_web_run_telemetry(
    *,
    raw_text: str,
    raw_failed: bool,
    bounded_text: str,
    byte_truncated: bool,
    final_text: str,
    budget_truncated: bool,
    final_status: str,
    commands: Mapping[str, Any],
    raw_status: str | None = None,
) -> dict[str, Any]:
    """Build optional three-stage telemetry for standalone ``web_run`` metadata.

    Stage 4 (first continuation request usage) is emitted at the tool-loop level
    when the next model request completes.
    """
    endpoint_status = str(raw_status) if raw_status else ("failed" if raw_failed else "completed")
    return {
        "endpoint": {
            "bytes": utf8_bytes(raw_text),
            "tokens": estimate_tokens(raw_text),
            "status": endpoint_status,
        },
        "byte_bounded": {
            "bytes": utf8_bytes(bounded_text),
            "tokens": estimate_tokens(bounded_text),
            "truncated": bool(byte_truncated),
        },
        "filtered_budgeted": {
            "bytes": utf8_bytes(final_text),
            "tokens": estimate_tokens(final_text),
            "truncated": bool(byte_truncated or budget_truncated),
            "status": str(final_status),
        },
        "operation_counts": operation_breakdown(commands),
    }


def bound_search_metadata(
    search_metadata: dict[str, Any],
    *,
    max_bytes: int = 4096,
) -> dict[str, Any]:
    """Ensure ``search_metadata`` serializes within ``max_bytes`` UTF-8.

    When oversized, progressively trims ``sources`` (trailing entries first,
    then shortening ``title``/``url``) so core keys (``version``, ``mode``,
    ``status``, ``truncated``, ``operations``, ``telemetry``) are never
    silently dropped at persistence time.
    """
    def _size(obj: Mapping[str, Any]) -> int:
        return utf8_bytes(json.dumps(obj, ensure_ascii=False, separators=(",", ":")))

    if _size(search_metadata) <= max_bytes:
        return search_metadata
    trimmed = dict(search_metadata)
    sources = trimmed.get("sources")
    if isinstance(sources, list):
        trimmed["sources_truncated"] = True
        kept = [dict(row) for row in sources if isinstance(row, dict)]
        # Drop trailing sources until we fit or run out.
        while kept and _size({**trimmed, "sources": kept}) > max_bytes:
            kept.pop()
        if not kept and sources:
            # Try keeping at least one shortened source entry if room allows.
            first = dict(sources[0]) if isinstance(sources[0], dict) else {}
            short = {
                k: (v[:128] if isinstance(v, str) else v)
                for k, v in first.items()
            }
            if short and _size({**trimmed, "sources": [short]}) <= max_bytes:
                kept = [short]
        trimmed["sources"] = kept
    return trimmed


def finalize_filtered_telemetry(
    search_metadata: dict[str, Any] | None,
    *,
    content: str,
    is_error: bool,
) -> dict[str, Any] | None:
    """Refresh stage-3 (post-filter/post-media) metrics on ``search_metadata``."""
    if not isinstance(search_metadata, dict):
        return search_metadata
    telemetry = search_metadata.get("telemetry")
    if not isinstance(telemetry, dict):
        return search_metadata
    prev = telemetry.get("filtered_budgeted")
    prev_truncated = bool(prev.get("truncated")) if isinstance(prev, dict) else bool(
        search_metadata.get("truncated")
    )
    status = "failed" if is_error else str(search_metadata.get("status") or "completed")
    updated_stage = {
        "bytes": utf8_bytes(content),
        "tokens": estimate_tokens(content),
        "truncated": prev_truncated,
        "status": status,
    }
    updated = {
        **search_metadata,
        "status": status,
        "telemetry": {
            **telemetry,
            "filtered_budgeted": updated_stage,
        },
    }
    return bound_search_metadata(updated)


def _count_history_search_actions(messages: Sequence[Any]) -> dict[str, int]:
    """Count replayed search items in request history (separate from current turn)."""
    hosted_calls = 0
    standalone_calls = 0
    local_calls = 0
    seen_hosted_ids: set[str] = set()
    seen_tool_ids: set[str] = set()

    for message in messages:
        native = getattr(message, "native_content", None) or []
        for item in native:
            if not isinstance(item, dict):
                continue
            item_type = item.get("type")
            if item_type == "web_search_call":
                call_id = item.get("id")
                if isinstance(call_id, str) and call_id:
                    if call_id in seen_hosted_ids:
                        continue
                    seen_hosted_ids.add(call_id)
                hosted_calls += 1
            elif item_type == "function_call" and item.get("namespace") == "web":
                call_id = item.get("call_id") or item.get("id")
                if isinstance(call_id, str) and call_id:
                    if call_id in seen_tool_ids:
                        continue
                    seen_tool_ids.add(call_id)
                standalone_calls += 1
        for call in getattr(message, "tool_calls", None) or []:
            call_id = getattr(call, "id", "")
            name = getattr(call, "name", "")
            if call_id and call_id in seen_tool_ids:
                continue
            if name == WEB_RUN_TOOL_NAME:
                if call_id:
                    seen_tool_ids.add(call_id)
                standalone_calls += 1
            elif name == "search_web":
                if call_id:
                    seen_tool_ids.add(call_id)
                local_calls += 1

    return {
        "hosted_web_search_calls": hosted_calls,
        "standalone_web_run_calls": standalone_calls,
        "local_search_web_calls": local_calls,
    }


def summarize_round_search_activity(
    *,
    request: Any,
    response: Any,
    protocol: str,
    responses_profile: str,
    search_tool_name: str,
    responses_image_generation: bool = True,
) -> dict[str, Any]:
    """Separate declared, historical, and current-turn actual search activity.

    Current-turn actions are deduplicated by ``call_id`` (or item ``id``).
    Missing hosted ``action`` details are explicitly reported as
    ``ACTION_DETAIL_UNKNOWN`` (``动作详情未知``).
    """
    tools = getattr(request, "tools", None) or ()
    allow_tools = bool(getattr(request, "allow_tool_calls", False))
    builtin_search = bool(getattr(request, "builtin_search", False))
    allow_hosted = bool(getattr(request, "allow_hosted_tools", True))
    hosted_set = (
        effective_hosted_tools(
            RESPONSES_HOSTED_TOOLS.get(responses_profile, frozenset()),
            builtin_search=builtin_search, image_generation=responses_image_generation,
        )
        if protocol == "openai_responses" and allow_tools and allow_hosted
        else frozenset()
    )
    tool_names = [getattr(spec, "name", "") for spec in tools] if allow_tools else []
    declared = {
        "hosted_web_search": bool(builtin_search and "web_search" in hosted_set),
        "hosted_image_generation": "image_generation" in hosted_set,
        "standalone_web_run": (
            protocol == "openai_responses"
            and responses_profile in RESPONSES_STANDALONE_SEARCH
            and allow_tools
            and builtin_search
            and WEB_RUN_TOOL_NAME in tool_names
        ),
        "local_search_web": "search_web" in tool_names,
        "mcp_tool_count": sum(1 for name in tool_names if name.startswith("mcp_")),
    }

    history = _count_history_search_actions(getattr(request, "messages", None) or ())

    # Current-turn hosted web_search_call items deduplicated by id.
    hosted_seen: set[str] = set()
    hosted_total = 0
    hosted_actions: dict[str, int] = {}
    for idx, item in enumerate(getattr(response, "native_blocks", None) or ()):
        if not isinstance(item, dict) or item.get("type") != "web_search_call":
            continue
        item_id = item.get("id")
        dedup_key = item_id if isinstance(item_id, str) and item_id else f"anon:{idx}"
        if dedup_key in hosted_seen:
            continue
        hosted_seen.add(dedup_key)
        hosted_total += 1
        raw_action = item.get("action")
        action_type = (
            raw_action.get("type")
            if isinstance(raw_action, dict) and isinstance(raw_action.get("type"), str)
            and raw_action.get("type").strip()
            else ACTION_DETAIL_UNKNOWN
        )
        hosted_actions[action_type] = hosted_actions.get(action_type, 0) + 1

    # Current-turn function tool calls deduplicated by call.id.
    call_seen: set[str] = set()
    standalone_calls = 0
    standalone_ops = 0
    local_calls = 0
    mcp_calls = 0
    for idx, call in enumerate(getattr(response, "tool_calls", None) or ()):
        call_id = getattr(call, "id", "") or f"anon:{idx}"
        if call_id in call_seen:
            continue
        call_seen.add(call_id)
        name = getattr(call, "name", "")
        if name == WEB_RUN_TOOL_NAME:
            standalone_calls += 1
            try:
                parsed = json.loads(getattr(call, "arguments_json", "") or "{}")
                if isinstance(parsed, dict):
                    standalone_ops += operation_count(parsed)
            except (ValueError, TypeError):
                pass
        elif name == "search_web" or name == search_tool_name:
            local_calls += 1
        elif name.startswith("mcp_"):
            mcp_calls += 1

    actual = {
        "hosted_web_search_calls": hosted_total,
        "hosted_actions": hosted_actions,
        "standalone_web_run_calls": standalone_calls,
        "standalone_operations": standalone_ops,
        "local_search_web_calls": local_calls,
        "mcp_calls": mcp_calls,
    }
    return {
        "declared": declared,
        "history": history,
        "actual": actual,
    }


def build_continuation_stage(
    *,
    call_ids: Sequence[str],
    response: Any,
) -> dict[str, Any]:
    """Stage-4 telemetry for the first continuation request after search tools.

    Preserves ``None`` whenever usage numbers are unavailable (never coerces
    missing usage or cost to ``0``).
    """
    input_tokens = getattr(response, "input_tokens", None)
    cached_tokens = getattr(response, "cache_read_tokens", None)
    output_tokens = getattr(response, "output_tokens", None)
    uncached_tokens = (
        input_tokens - cached_tokens
        if isinstance(input_tokens, int) and isinstance(cached_tokens, int)
        else None
    )
    dedup_ids = list(dict.fromkeys(cid for cid in call_ids if isinstance(cid, str) and cid))
    return {
        "call_ids": dedup_ids,
        "input_tokens": input_tokens,
        "cached_tokens": cached_tokens,
        "uncached_tokens": uncached_tokens,
        "output_tokens": output_tokens,
        "finish_reason": getattr(response, "finish_reason", None),
    }
