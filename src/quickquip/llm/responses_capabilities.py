"""Declarative Responses hosted capabilities, shared by policy and wire profiles."""
from types import MappingProxyType
from typing import Any
import unicodedata

MAX_RESPONSES_INSTRUCTIONS_PLACEHOLDER_CHARS = 256

RESPONSES_HOSTED_TOOLS = MappingProxyType({
    "codex-relay-standalone-search": frozenset({"image_generation"}),
    "codex-relay-hosted-tools-with-webrun": frozenset({"image_generation"}),
    "openai-public": frozenset(),
    "responses-plaintext-reasoning": frozenset(),
    "codex-http-relay": frozenset(),
    "codex-relay-hosted-tools": frozenset({"image_generation", "web_search"}),
})

RESPONSES_STANDALONE_SEARCH = frozenset({
    "codex-relay-standalone-search",
    "codex-relay-hosted-tools-with-webrun",
})

RESPONSES_WEBRUN_DIRECTED_PROFILES = frozenset({
    "codex-relay-hosted-tools-with-webrun",
})


def effective_hosted_tools(
    declared: frozenset[str], *, builtin_search: bool, image_generation: bool,
) -> frozenset[str]:
    """Narrow profile capabilities according to the current request and provider."""
    if not builtin_search:
        declared = declared - {"web_search"}
    if not image_generation:
        declared = declared - {"image_generation"}
    return declared


def prompt_override_conflict(placement: str, extra_body: dict) -> str | None:
    """Fields reserved for the adapter when it builds the developer prefix."""
    if placement == "developer_input":
        for key in ("input", "instructions"):
            if key in extra_body:
                return key
    return None


def _is_disallowed_placeholder_char(ch: str) -> bool:
    code = ord(ch)
    return (
        code < 0x20
        or 0x7F <= code <= 0x9F
        or code in (0x2028, 0x2029)
        or 0xD800 <= code <= 0xDFFF
    )


def normalize_responses_instructions_placeholder(
    value: Any, *, protocol: str | None = None,
) -> str:
    """Validate and normalize the optional single-line developer_input placeholder."""
    if value is None or value == "":
        return ""
    if not isinstance(value, str):
        raise ValueError("responses_instructions_placeholder 须为字符串")
    if len(value) > MAX_RESPONSES_INSTRUCTIONS_PLACEHOLDER_CHARS:
        raise ValueError(
            "responses_instructions_placeholder 长度不能超过 "
            f"{MAX_RESPONSES_INSTRUCTIONS_PLACEHOLDER_CHARS} 个字符"
        )
    if any(_is_disallowed_placeholder_char(ch) for ch in value):
        raise ValueError(
            "responses_instructions_placeholder 须为单行纯文本，不能包含换行或控制字符"
        )
    normalized = value.strip()
    if not normalized or all(
        ch.isspace() or unicodedata.category(ch) == "Cf" for ch in normalized
    ):
        raise ValueError("responses_instructions_placeholder 不能仅包含空白或不可见字符")
    if protocol is not None and protocol != "openai_responses":
        raise ValueError("responses_instructions_placeholder 仅适用于 openai_responses 协议")
    return normalized


def effective_developer_input_instructions(
    *,
    protocol: str,
    placement: str,
    system_prompt: str,
    placeholder: str,
) -> str:
    """Return the active top-level placeholder for a developer_input request, or ''."""
    if (
        protocol == "openai_responses"
        and placement == "developer_input"
        and system_prompt
        and placeholder
    ):
        return placeholder
    return ""
