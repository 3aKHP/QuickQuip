"""Background silent consolidation engine (auto-dream).

Heavy runtime modules (service, scheduler, toolset, revert) are loaded lazily via
PEP 562 ``__getattr__`` so importing lightweight submodules like ``auto_dream.config``
from ``quickquip.llm.config`` never triggers circular imports.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

from quickquip.llm.auto_dream.config import (
    AUTO_DREAM_RANGES,
    AUTO_DREAM_ROLE_ID,
    AutoDreamConfig,
    MAX_DELETES_PER_RUN,
    MAX_EVIDENCE_REFS,
)
from quickquip.llm.auto_dream.models import (
    AutoDreamGroupState,
    AutoDreamGroupStatusSnapshot,
    AutoDreamMutation,
    AutoDreamRun,
    EvidenceResolutionError,
    FunnelDecision,
    ManualRunStartResult,
    ResolvedEvidence,
    ResolvedEvidenceRow,
    RevertError,
    RevertMutationOutcome,
    RevertReport,
    UnregisteredSpeakerCandidate,
)

if TYPE_CHECKING:
    from quickquip.llm.auto_dream.evidence import EvidenceResolver
    from quickquip.llm.auto_dream.fence import (
        AutoDreamFence,
        assert_auto_dream_fence,
        check_auto_dream_fence,
    )
    from quickquip.llm.auto_dream.ledger import AutoDreamRunLedger
    from quickquip.llm.auto_dream.memory_tools import (
        AutoDreamMemoryToolset,
        AutoDreamMemoryToolsetDeps,
    )
    from quickquip.llm.auto_dream.profile_tools import (
        ARCHIVIST_CREATE_MEMBER_TOOL,
        ARCHIVIST_RETIRE_FACT_TOOL,
        AutoDreamProfileToolset,
        AutoDreamProfileToolsetDeps,
    )
    from quickquip.llm.auto_dream.prompt import (
        build_auto_dream_system_prompt,
        build_auto_dream_user_prompt,
        is_meaningful_human_message,
        is_memory_auto_dream_mutable,
    )
    from quickquip.llm.auto_dream.revert import revert_run
    from quickquip.llm.auto_dream.scheduler import AutoDreamScheduler
    from quickquip.llm.auto_dream.service import (
        AutoDreamService,
        beijing_date_str,
        generate_run_id,
        is_valid_group_scope,
        resolve_auto_dream_write_domains,
    )
    from quickquip.llm.auto_dream.status import (
        build_auto_dream_group_status,
        build_auto_dream_groups_overview,
    )
    from quickquip.llm.auto_dream.tombstone import (
        format_tombstones_for_prompt,
        normalize_tombstone_text,
        single_line_truncate,
        tombstone_sha256,
    )
    from quickquip.llm.auto_dream.toolset import (
        AutoDreamToolset,
        AutoDreamToolsetDeps,
    )

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "ARCHIVIST_CREATE_MEMBER_TOOL": (
        "quickquip.llm.auto_dream.profile_tools",
        "ARCHIVIST_CREATE_MEMBER_TOOL",
    ),
    "ARCHIVIST_RETIRE_FACT_TOOL": (
        "quickquip.llm.auto_dream.profile_tools",
        "ARCHIVIST_RETIRE_FACT_TOOL",
    ),
    "AutoDreamFence": ("quickquip.llm.auto_dream.fence", "AutoDreamFence"),
    "AutoDreamMemoryToolset": (
        "quickquip.llm.auto_dream.memory_tools",
        "AutoDreamMemoryToolset",
    ),
    "AutoDreamMemoryToolsetDeps": (
        "quickquip.llm.auto_dream.memory_tools",
        "AutoDreamMemoryToolsetDeps",
    ),
    "AutoDreamProfileToolset": (
        "quickquip.llm.auto_dream.profile_tools",
        "AutoDreamProfileToolset",
    ),
    "AutoDreamProfileToolsetDeps": (
        "quickquip.llm.auto_dream.profile_tools",
        "AutoDreamProfileToolsetDeps",
    ),
    "AutoDreamRunLedger": ("quickquip.llm.auto_dream.ledger", "AutoDreamRunLedger"),
    "EvidenceResolver": ("quickquip.llm.auto_dream.evidence", "EvidenceResolver"),
    "build_auto_dream_system_prompt": (
        "quickquip.llm.auto_dream.prompt",
        "build_auto_dream_system_prompt",
    ),
    "build_auto_dream_user_prompt": (
        "quickquip.llm.auto_dream.prompt",
        "build_auto_dream_user_prompt",
    ),
    "is_meaningful_human_message": (
        "quickquip.llm.auto_dream.prompt",
        "is_meaningful_human_message",
    ),
    "is_memory_auto_dream_mutable": (
        "quickquip.llm.auto_dream.prompt",
        "is_memory_auto_dream_mutable",
    ),
    "revert_run": ("quickquip.llm.auto_dream.revert", "revert_run"),
    "AutoDreamScheduler": ("quickquip.llm.auto_dream.scheduler", "AutoDreamScheduler"),
    "AutoDreamService": ("quickquip.llm.auto_dream.service", "AutoDreamService"),
    "assert_auto_dream_fence": ("quickquip.llm.auto_dream.fence", "assert_auto_dream_fence"),
    "beijing_date_str": ("quickquip.llm.auto_dream.service", "beijing_date_str"),
    "build_auto_dream_group_status": (
        "quickquip.llm.auto_dream.status",
        "build_auto_dream_group_status",
    ),
    "build_auto_dream_groups_overview": (
        "quickquip.llm.auto_dream.status",
        "build_auto_dream_groups_overview",
    ),
    "resolve_auto_dream_write_domains": (
        "quickquip.llm.auto_dream.service",
        "resolve_auto_dream_write_domains",
    ),
    "check_auto_dream_fence": ("quickquip.llm.auto_dream.fence", "check_auto_dream_fence"),
    "generate_run_id": ("quickquip.llm.auto_dream.service", "generate_run_id"),
    "is_valid_group_scope": ("quickquip.llm.auto_dream.service", "is_valid_group_scope"),
    "format_tombstones_for_prompt": (
        "quickquip.llm.auto_dream.tombstone",
        "format_tombstones_for_prompt",
    ),
    "normalize_tombstone_text": (
        "quickquip.llm.auto_dream.tombstone",
        "normalize_tombstone_text",
    ),
    "single_line_truncate": ("quickquip.llm.auto_dream.tombstone", "single_line_truncate"),
    "tombstone_sha256": ("quickquip.llm.auto_dream.tombstone", "tombstone_sha256"),
    "AutoDreamToolset": ("quickquip.llm.auto_dream.toolset", "AutoDreamToolset"),
    "AutoDreamToolsetDeps": ("quickquip.llm.auto_dream.toolset", "AutoDreamToolsetDeps"),
}


def __getattr__(name: str) -> Any:
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    mod_name, attr_name = target
    mod = importlib.import_module(mod_name)
    value = getattr(mod, attr_name)
    globals()[name] = value
    return value


__all__ = [
    "ARCHIVIST_CREATE_MEMBER_TOOL",
    "ARCHIVIST_RETIRE_FACT_TOOL",
    "AUTO_DREAM_RANGES",
    "AUTO_DREAM_ROLE_ID",
    "AutoDreamConfig",
    "AutoDreamFence",
    "AutoDreamGroupState",
    "AutoDreamGroupStatusSnapshot",
    "AutoDreamMemoryToolset",
    "AutoDreamMemoryToolsetDeps",
    "AutoDreamMutation",
    "AutoDreamProfileToolset",
    "AutoDreamProfileToolsetDeps",
    "AutoDreamRun",
    "AutoDreamRunLedger",
    "AutoDreamScheduler",
    "AutoDreamService",
    "AutoDreamToolset",
    "AutoDreamToolsetDeps",
    "EvidenceResolutionError",
    "EvidenceResolver",
    "FunnelDecision",
    "MAX_DELETES_PER_RUN",
    "MAX_EVIDENCE_REFS",
    "ManualRunStartResult",
    "ResolvedEvidence",
    "ResolvedEvidenceRow",
    "RevertError",
    "RevertMutationOutcome",
    "RevertReport",
    "UnregisteredSpeakerCandidate",
    "assert_auto_dream_fence",
    "beijing_date_str",
    "build_auto_dream_group_status",
    "build_auto_dream_groups_overview",
    "build_auto_dream_system_prompt",
    "build_auto_dream_user_prompt",
    "check_auto_dream_fence",
    "format_tombstones_for_prompt",
    "generate_run_id",
    "is_meaningful_human_message",
    "is_memory_auto_dream_mutable",
    "is_valid_group_scope",
    "normalize_tombstone_text",
    "resolve_auto_dream_write_domains",
    "revert_run",
    "single_line_truncate",
    "tombstone_sha256",
]
