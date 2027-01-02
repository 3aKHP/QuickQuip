"""Core type definitions and built-in specifications for standardized SubAgents.

This module intentionally depends only on the Python standard library and the
equally lightweight ``quickquip.llm.session`` module (to reuse and re-export
``ParentCancelled``). Lower-level modules such as ``tool_registry`` and
``history_investigation`` import ``ParentCancelled`` directly from
``quickquip.llm.session`` without introducing import cycles.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from quickquip.llm.session import ParentCancelled

SubAgentMode = Literal["sync", "background_silent"]
SubAgentStatus = Literal["completed", "partial", "failed", "busy", "timeout", "cancelled"]


class SubAgentCancelled(ParentCancelled):
    """Raised when a SubAgent execution is explicitly cancelled."""


# All SubAgent entrypoint tools are unconditionally stripped from child registries
# to guarantee recursion is impossible regardless of role configuration.
SUBAGENT_ENTRY_TOOLS: frozenset[str] = frozenset({
    "use_capability",
    "investigate_group_history",
    "member_profile",
})

BASE_SUBAGENT_FORBIDDEN_TOOLS: frozenset[str] = frozenset({
    *SUBAGENT_ENTRY_TOOLS,
    "activate_skill",
    "read_skill_resource",
    "search_skill_resources",
    "run_skill_script",
    "write_memory",
    "delete_memory",
    "manage_scheduled_messages",
    "draw_svg",
    "send_sticker",
    "collect_sticker",
})

# Provider extra_body keys that could replace private SubAgent context, tools or token limits.
PRIVATE_REQUEST_FIELDS: frozenset[str] = frozenset({
    "model",
    "messages",
    "input",
    "instructions",
    "system",
    "systemInstruction",
    "system_instruction",
    "contents",
    "tools",
    "tool_choice",
    "toolConfig",
    "tool_config",
    "functions",
    "function_call",
    "mcp_servers",
    "mcpServers",
    "previous_response_id",
    "conversation",
    "max_tokens",
    "max_completion_tokens",
    "max_output_tokens",
    "generationConfig",
    "generation_config",
})


@dataclass(frozen=True, slots=True)
class SubAgentBudget:
    """Execution and token budget for a single SubAgent run."""

    timeout_seconds: int
    max_model_calls: int
    max_tool_calls: int
    max_input_tokens: int
    max_total_tokens: int
    reasoning_effort: str = ""


@dataclass(frozen=True, slots=True)
class SubAgentSpec:
    """Static role specification for a SubAgent."""

    id: str
    mode: SubAgentMode
    default_budget: SubAgentBudget
    max_concurrent_global: int
    max_concurrent_per_scope: int
    forbidden_tools: frozenset[str] = frozenset()
    allowed_mutation_tools: frozenset[str] = frozenset()
    max_retries: int = 1

    def effective_forbidden_tools(
        self,
        base_forbidden: frozenset[str] = BASE_SUBAGENT_FORBIDDEN_TOOLS,
    ) -> frozenset[str]:
        """Compute the runtime forbidden tool set for this role.

        ``allowed_mutation_tools`` may carve out specific mutation tools from the
        shared base blacklist (for example ``auto_dream`` memory writes), while
        role-explicit ``forbidden_tools`` and all SubAgent entrypoint tools are
        always forbidden to prevent recursion.
        """
        return (
            (base_forbidden - self.allowed_mutation_tools)
            | self.forbidden_tools
            | SUBAGENT_ENTRY_TOOLS
        )


ARCHIVIST_SPEC = SubAgentSpec(
    id="archivist",
    mode="sync",
    default_budget=SubAgentBudget(
        timeout_seconds=18,
        max_model_calls=4,
        max_tool_calls=6,
        max_input_tokens=24_000,
        max_total_tokens=48_000,
    ),
    max_concurrent_global=3,
    max_concurrent_per_scope=1,
    max_retries=1,
)

AUTO_DREAM_SPEC = SubAgentSpec(
    id="auto_dream",
    mode="background_silent",
    default_budget=SubAgentBudget(
        timeout_seconds=120,
        max_model_calls=12,
        max_tool_calls=24,
        max_input_tokens=64_000,
        max_total_tokens=256_000,
    ),
    allowed_mutation_tools=frozenset({"write_memory", "delete_memory"}),
    max_concurrent_global=2,
    max_concurrent_per_scope=1,
    max_retries=2,
)

BUILTIN_SUBAGENT_SPECS: dict[str, SubAgentSpec] = {
    ARCHIVIST_SPEC.id: ARCHIVIST_SPEC,
    AUTO_DREAM_SPEC.id: AUTO_DREAM_SPEC,
}


@dataclass(slots=True)
class SubAgentResult:
    """Bounded result returned by ``SubAgentRunner.run``."""

    role_id: str
    status: SubAgentStatus
    error_code: str = ""
    text: str = ""
    tool_calls: int = 0
    model_calls: int = 0
    total_tokens: int = 0


__all__ = [
    "ARCHIVIST_SPEC",
    "AUTO_DREAM_SPEC",
    "BASE_SUBAGENT_FORBIDDEN_TOOLS",
    "BUILTIN_SUBAGENT_SPECS",
    "PRIVATE_REQUEST_FIELDS",
    "ParentCancelled",
    "SUBAGENT_ENTRY_TOOLS",
    "SubAgentBudget",
    "SubAgentCancelled",
    "SubAgentMode",
    "SubAgentResult",
    "SubAgentSpec",
    "SubAgentStatus",
]
