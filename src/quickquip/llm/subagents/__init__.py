"""Standardized thin SubAgent foundation for QuickQuip."""

from quickquip.llm.subagents.definition import (
    ARCHIVIST_SPEC,
    AUTO_DREAM_SPEC,
    BASE_SUBAGENT_FORBIDDEN_TOOLS,
    BUILTIN_SUBAGENT_SPECS,
    ParentCancelled,
    SUBAGENT_ENTRY_TOOLS,
    SubAgentBudget,
    SubAgentCancelled,
    SubAgentMode,
    SubAgentResult,
    SubAgentSpec,
    SubAgentStatus,
)
from quickquip.llm.subagents.runner import (
    ResolvedSubAgentBudget,
    ResolvedSubAgentRoute,
    SubAgentConcurrencyPool,
    SubAgentRunner,
    resolve_subagent_budget,
    resolve_subagent_route,
)

__all__ = [
    "ARCHIVIST_SPEC",
    "AUTO_DREAM_SPEC",
    "BASE_SUBAGENT_FORBIDDEN_TOOLS",
    "BUILTIN_SUBAGENT_SPECS",
    "ParentCancelled",
    "ResolvedSubAgentBudget",
    "ResolvedSubAgentRoute",
    "SUBAGENT_ENTRY_TOOLS",
    "SubAgentBudget",
    "SubAgentCancelled",
    "SubAgentConcurrencyPool",
    "SubAgentMode",
    "SubAgentResult",
    "SubAgentRunner",
    "SubAgentSpec",
    "SubAgentStatus",
    "resolve_subagent_budget",
    "resolve_subagent_route",
]
