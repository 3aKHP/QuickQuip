"""Application identity sources: Bot and Web retain independent file/DB caches."""

from __future__ import annotations

from pathlib import Path

from quickquip.common.identity_sources import IdentityRepository, IdentitySnapshot, identities
from quickquip.common.paths import MEMBER_PROFILES_DB_PATH
from quickquip.profiles.snapshot_backend import ProfileSnapshotBackend

web_identities = IdentityRepository()
_default_bot_backend: ProfileSnapshotBackend | None = None
_default_web_backend: ProfileSnapshotBackend | None = None


def _ensure_repo_backend(
    repo: IdentityRepository,
    default_ref: ProfileSnapshotBackend | None,
    target: Path,
    *,
    explicit: bool,
) -> tuple[ProfileSnapshotBackend, ProfileSnapshotBackend | None]:
    current = repo._backend
    if not explicit:
        # Preserve any caller/test-injected backend while keeping default bindings synced to
        # MEMBER_PROFILES_DB_PATH (including test monkeypatches of MEMBER_PROFILES_DB_PATH).
        if current is not None and current is not default_ref:
            return current, default_ref
        if isinstance(current, ProfileSnapshotBackend) and current.db_path == target:
            return current, default_ref
    elif (
        isinstance(current, ProfileSnapshotBackend)
        and current.db_path == target
        and current is not default_ref
    ):
        return current, default_ref

    if current is default_ref and default_ref is not None:
        default_ref.close()
    elif explicit and current is not None:
        current.close()

    backend = ProfileSnapshotBackend(target)
    repo.bind_backend(backend)
    return backend, (default_ref if explicit else backend)


def bind_profile_backends(
    db_path: Path | str | None = None,
) -> tuple[ProfileSnapshotBackend, ProfileSnapshotBackend]:
    """Bind independent lazy read-only SQLite observers to Bot and Web identity repositories.

    Idempotent and zero-IO: ``ProfileSnapshotBackend.__init__`` touches no disk files and falls
    back cleanly to YAML whenever ``db_path`` does not exist yet.
    """
    global _default_bot_backend, _default_web_backend
    explicit = db_path is not None
    target = Path(MEMBER_PROFILES_DB_PATH if db_path is None else db_path)
    bot_backend, _default_bot_backend = _ensure_repo_backend(
        identities, _default_bot_backend, target, explicit=explicit
    )
    web_backend, _default_web_backend = _ensure_repo_backend(
        web_identities, _default_web_backend, target, explicit=explicit
    )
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
