"""Declarative Responses hosted capabilities, shared by policy and wire profiles."""
from types import MappingProxyType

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
