"""Declarative Responses hosted capabilities, shared by policy and wire profiles."""
from types import MappingProxyType

RESPONSES_HOSTED_TOOLS = MappingProxyType({
    "codex-relay-standalone-search": frozenset({"image_generation"}),
    "openai-public": frozenset(),
    "responses-plaintext-reasoning": frozenset(),
    "codex-http-relay": frozenset(),
    "codex-relay-hosted-tools": frozenset({"image_generation", "web_search"}),
})

RESPONSES_STANDALONE_SEARCH = frozenset({"codex-relay-standalone-search"})


def prompt_override_conflict(placement: str, extra_body: dict) -> str | None:
    """Fields reserved for the adapter when it builds the developer prefix."""
    if placement == "developer_input":
        for key in ("input", "instructions"):
            if key in extra_body:
                return key
    return None
