"""Member profiles configuration and domain hard-cap constants."""

from __future__ import annotations

from dataclasses import dataclass

GLOBAL_SCOPE_KEY = "global"

NAME_MAX_LENGTH = 24
ALIAS_MAX_LENGTH = 24
BIO_MAX_LENGTH = 80
FACT_MAX_LENGTH = 120
MAX_ALIASES_PER_MEMBER = 10
MAX_QQ_IDS_PER_MEMBER = 5
DEFAULT_MAX_FACTS_PER_MEMBER = 20
DEFAULT_MAX_SELF_FACTS_PER_MEMBER = 10

MAX_IMPORT_BYTES = 512 * 1024
MAX_IMPORT_MEMBERS = 1000
MAX_IMPORT_FACTS = 5000
MAX_YAML_DEPTH = 8


@dataclass(slots=True)
class MemberProfilesConfig:
    """Configuration for the member profiles subsystem (aligned with design-spec §4.2)."""

    enabled: bool = True
    archivist_write_enabled: bool = True
    self_bio_enabled: bool = True
    envelope_max_participants: int = 6
    envelope_max_summary_chars: int = 40
    envelope_max_tokens: int = 250
    max_facts_per_member: int = DEFAULT_MAX_FACTS_PER_MEMBER
    max_self_facts_per_member: int = DEFAULT_MAX_SELF_FACTS_PER_MEMBER


__all__ = [
    "ALIAS_MAX_LENGTH",
    "BIO_MAX_LENGTH",
    "DEFAULT_MAX_FACTS_PER_MEMBER",
    "DEFAULT_MAX_SELF_FACTS_PER_MEMBER",
    "FACT_MAX_LENGTH",
    "GLOBAL_SCOPE_KEY",
    "MAX_ALIASES_PER_MEMBER",
    "MAX_IMPORT_BYTES",
    "MAX_IMPORT_FACTS",
    "MAX_IMPORT_MEMBERS",
    "MAX_QQ_IDS_PER_MEMBER",
    "MAX_YAML_DEPTH",
    "MemberProfilesConfig",
    "NAME_MAX_LENGTH",
]
