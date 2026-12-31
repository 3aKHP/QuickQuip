"""Application identity sources: Bot and Web retain independent file/DB caches."""

from __future__ import annotations

from pathlib import Path

from quickquip.common.identity_sources import IdentityRepository, IdentitySnapshot, identities
from quickquip.common.paths import MEMBER_PROFILES_DB_PATH
from quickquip.profiles.snapshot_backend import ProfileSnapshotBackend

web_identities = IdentityRepository()


def bind_profile_backends(
    db_path: Path | str = MEMBER_PROFILES_DB_PATH,
) -> tuple[ProfileSnapshotBackend, ProfileSnapshotBackend]:
    """Bind independent lazy read-only SQLite observers to Bot and Web identity repositories.

    ``ProfileSnapshotBackend.__init__`` performs zero disk IO and falls back cleanly to YAML
    whenever ``db_path`` does not exist yet.
    """
    bot_backend = ProfileSnapshotBackend(db_path)
    web_backend = ProfileSnapshotBackend(db_path)
    identities.bind_backend(bot_backend)
    web_identities.bind_backend(web_backend)
    return bot_backend, web_backend


def close_identity_backends() -> None:
    """Close any open read-only observer connections held by Bot and Web repositories."""
    identities.close()
    web_identities.close()


__all__ = [
    "IdentityRepository",
    "IdentitySnapshot",
    "bind_profile_backends",
    "close_identity_backends",
    "identities",
    "web_identities",
]
