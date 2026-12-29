"""Host-managed Web Admin step-up credential storage and 4-state evaluation.

Web Admin HTTP routes only read ``auth_credentials.json``; all writes go through
host CLI operations (``qqtotp`` / future ``qqctl``) using the strict lock order:

    FileLock(<state_dir>/.auth_credentials.lock) -> SQLite BEGIN IMMEDIATE
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import stat
from typing import Any, Literal

from filelock import FileLock

from quickquip.app.web.totp import (
    DEFAULT_TOTP_ALGORITHM,
    DEFAULT_TOTP_DIGITS,
    DEFAULT_TOTP_PERIOD,
    decode_secret_b32,
)
from quickquip.common.fs_durability import durable_write

logger = logging.getLogger(__name__)

CREDENTIALS_FILENAME = "auth_credentials.json"
CREDENTIALS_LOCK_FILENAME = ".auth_credentials.lock"
SCHEMA_VERSION = 1
DEFAULT_PRINCIPAL_ID = "admin"
_MAX_CREDENTIALS_BYTES = 64 * 1024

StepUpStateName = Literal["uninitialized", "disabled", "enabled", "unavailable"]


@dataclass(frozen=True, slots=True)
class TotpCredential:
    enabled: bool
    algorithm: str = DEFAULT_TOTP_ALGORITHM
    digits: int = DEFAULT_TOTP_DIGITS
    period: int = DEFAULT_TOTP_PERIOD
    issuer: str = "QuickQuip"
    account: str = DEFAULT_PRINCIPAL_ID
    secret_b32: str = ""
    created_at: str = ""


@dataclass(frozen=True, slots=True)
class AuthCredentials:
    schema_version: int
    principal_id: str
    generation: int
    updated_at: str
    totp: TotpCredential
    passkeys: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True, slots=True)
class CredentialFileInspection:
    path: Path
    exists: bool
    credentials: AuthCredentials | None
    error: str | None
    mode_octal: str | None = None
    uid: int | None = None
    gid: int | None = None


@dataclass(frozen=True, slots=True)
class StepUpStatus:
    state: StepUpStateName
    enabled: bool
    methods: tuple[str, ...]
    generation: int
    reason: str | None
    credentials: AuthCredentials | None
    inspection: CredentialFileInspection

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "enabled": self.enabled,
            "methods": list(self.methods),
        }


def credentials_path(state_dir: Path) -> Path:
    return Path(state_dir) / CREDENTIALS_FILENAME


def credentials_lock(state_dir: Path, *, timeout: float = 10.0) -> FileLock:
    target_dir = Path(state_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    return FileLock(str(target_dir / CREDENTIALS_LOCK_FILENAME), timeout=timeout)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_credentials_payload(data: Any) -> AuthCredentials:
    if not isinstance(data, dict):
        raise ValueError("credentials root must be a JSON object")

    schema_version = data.get("schema_version")
    if isinstance(schema_version, bool) or schema_version != SCHEMA_VERSION:
        raise ValueError(f"unsupported schema_version: {schema_version!r}")

    principal_id = data.get("principal_id")
    if not isinstance(principal_id, str) or principal_id != DEFAULT_PRINCIPAL_ID:
        raise ValueError(f"unsupported principal_id: {principal_id!r}")

    generation = data.get("generation")
    if isinstance(generation, bool) or not isinstance(generation, int) or generation < 1:
        raise ValueError(f"invalid generation: {generation!r}")

    updated_at = data.get("updated_at", "")
    if not isinstance(updated_at, str):
        raise ValueError("updated_at must be a string")

    totp_raw = data.get("totp")
    if not isinstance(totp_raw, dict):
        raise ValueError("totp section must be a JSON object")

    enabled = totp_raw.get("enabled")
    if not isinstance(enabled, bool):
        raise ValueError("totp.enabled must be a boolean")

    algorithm = totp_raw.get("algorithm", DEFAULT_TOTP_ALGORITHM)
    if not isinstance(algorithm, str) or algorithm.upper() != DEFAULT_TOTP_ALGORITHM:
        raise ValueError(f"invalid totp.algorithm: {algorithm!r}")

    digits = totp_raw.get("digits", DEFAULT_TOTP_DIGITS)
    if isinstance(digits, bool) or not isinstance(digits, int) or digits != DEFAULT_TOTP_DIGITS:
        raise ValueError(f"invalid totp.digits: {digits!r}")

    period = totp_raw.get("period", DEFAULT_TOTP_PERIOD)
    if isinstance(period, bool) or not isinstance(period, int) or period != DEFAULT_TOTP_PERIOD:
        raise ValueError(f"invalid totp.period: {period!r}")

    issuer = totp_raw.get("issuer", "QuickQuip")
    account = totp_raw.get("account", DEFAULT_PRINCIPAL_ID)
    created_at = totp_raw.get("created_at", "")
    secret_b32 = totp_raw.get("secret_b32", "")
    if not all(isinstance(v, str) for v in (issuer, account, created_at, secret_b32)):
        raise ValueError("totp string fields must be strings")

    if enabled:
        secret_bytes = decode_secret_b32(secret_b32)
        if len(secret_bytes) != 20:
            raise ValueError(
                f"totp.secret_b32 must decode to 20 bytes (160-bit), got {len(secret_bytes)}"
            )
    elif secret_b32:
        raise ValueError("disabled totp record must not retain secret_b32")

    passkeys_raw = data.get("passkeys", [])
    if not isinstance(passkeys_raw, list) or not all(
        isinstance(item, dict) for item in passkeys_raw
    ):
        raise ValueError("passkeys must be a list of objects")

    return AuthCredentials(
        schema_version=schema_version,
        principal_id=principal_id,
        generation=generation,
        updated_at=updated_at,
        totp=TotpCredential(
            enabled=enabled,
            algorithm=algorithm.upper(),
            digits=digits,
            period=period,
            issuer=issuer or "QuickQuip",
            account=account or DEFAULT_PRINCIPAL_ID,
            secret_b32=secret_b32,
            created_at=created_at,
        ),
        passkeys=tuple(passkeys_raw),
    )


def inspect_credentials_file(state_dir: Path) -> CredentialFileInspection:
    """Directly open, stat, permission-check, and parse auth_credentials.json.

    Never caches across calls so permission changes, truncation, or symlink swaps
    are detected immediately on every authentication or guard check.
    """
    path = credentials_path(state_dir)
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    fd: int | None = None
    try:
        fd = os.open(str(path), flags)
        st = os.fstat(fd)
        mode_octal = f"{stat.S_IMODE(st.st_mode):04o}"
        uid = getattr(st, "st_uid", None)
        gid = getattr(st, "st_gid", None)

        if not stat.S_ISREG(st.st_mode):
            return CredentialFileInspection(
                path=path,
                exists=True,
                credentials=None,
                error="credentials_not_regular_file",
                mode_octal=mode_octal,
                uid=uid,
                gid=gid,
            )

        if os.name == "posix" and (stat.S_IMODE(st.st_mode) & 0o077) != 0:
            return CredentialFileInspection(
                path=path,
                exists=True,
                credentials=None,
                error=f"credentials_permissions_too_open:{mode_octal}",
                mode_octal=mode_octal,
                uid=uid,
                gid=gid,
            )

        if st.st_size > _MAX_CREDENTIALS_BYTES:
            return CredentialFileInspection(
                path=path,
                exists=True,
                credentials=None,
                error="credentials_file_too_large",
                mode_octal=mode_octal,
                uid=uid,
                gid=gid,
            )

        with os.fdopen(fd, "rb") as fh:
            fd = None
            raw_bytes = fh.read(_MAX_CREDENTIALS_BYTES + 1)
        if len(raw_bytes) > _MAX_CREDENTIALS_BYTES:
            return CredentialFileInspection(
                path=path,
                exists=True,
                credentials=None,
                error="credentials_file_too_large",
                mode_octal=mode_octal,
                uid=uid,
                gid=gid,
            )

        payload = json.loads(raw_bytes.decode("utf-8"))
        creds = _parse_credentials_payload(payload)
        return CredentialFileInspection(
            path=path,
            exists=True,
            credentials=creds,
            error=None,
            mode_octal=mode_octal,
            uid=uid,
            gid=gid,
        )
    except FileNotFoundError:
        return CredentialFileInspection(
            path=path, exists=False, credentials=None, error=None
        )
    except OSError as exc:
        return CredentialFileInspection(
            path=path,
            exists=True,
            credentials=None,
            error=f"credentials_io_error:{exc.errno or type(exc).__name__}",
        )
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        return CredentialFileInspection(
            path=path,
            exists=True,
            credentials=None,
            error=f"credentials_invalid:{exc}",
        )
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


def resolve_step_up_status(
    state_dir: Path,
    *,
    db_state: dict[str, Any] | None = None,
    required_policy: bool = False,
) -> StepUpStatus:
    """Evaluate the 4-state step-up credential model (fail-closed on anomalies)."""
    inspection = inspect_credentials_file(state_dir)
    initialized_ever = bool((db_state or {}).get("initialized_ever"))
    known_generation = int((db_state or {}).get("known_generation") or 0)
    last_known_enabled = bool((db_state or {}).get("last_known_enabled"))

    if inspection.error is not None:
        logger.error(
            "Web Admin step-up credentials unavailable (%s): %s",
            inspection.path,
            inspection.error,
        )
        return StepUpStatus(
            state="unavailable",
            enabled=False,
            methods=(),
            generation=known_generation,
            reason=inspection.error,
            credentials=None,
            inspection=inspection,
        )

    if not inspection.exists:
        if last_known_enabled or initialized_ever:
            reason = (
                "credentials_missing_after_enable"
                if last_known_enabled
                else "credentials_missing_after_init"
            )
            logger.error(
                "Web Admin step-up credentials missing after prior initialization (%s)",
                inspection.path,
            )
            return StepUpStatus(
                state="unavailable",
                enabled=False,
                methods=(),
                generation=known_generation,
                reason=reason,
                credentials=None,
                inspection=inspection,
            )
        if required_policy:
            logger.error(
                "Web Admin step-up required by policy but credentials missing (%s)",
                inspection.path,
            )
            return StepUpStatus(
                state="unavailable",
                enabled=False,
                methods=(),
                generation=known_generation,
                reason="step_up_required_by_policy",
                credentials=None,
                inspection=inspection,
            )
        return StepUpStatus(
            state="uninitialized",
            enabled=False,
            methods=(),
            generation=known_generation,
            reason=None,
            credentials=None,
            inspection=inspection,
        )

    creds = inspection.credentials
    assert creds is not None

    if known_generation > 0 and creds.generation < known_generation:
        logger.error(
            "Web Admin step-up credentials generation rollback detected "
            "(file=%d < db=%d)",
            creds.generation,
            known_generation,
        )
        return StepUpStatus(
            state="unavailable",
            enabled=False,
            methods=(),
            generation=known_generation,
            reason="credentials_generation_rollback",
            credentials=None,
            inspection=inspection,
        )

    if creds.totp.enabled:
        return StepUpStatus(
            state="enabled",
            enabled=True,
            methods=("totp",),
            generation=creds.generation,
            reason=None,
            credentials=creds,
            inspection=inspection,
        )

    if required_policy:
        logger.error(
            "Web Admin step-up required by policy but TOTP is disabled (%s)",
            inspection.path,
        )
        return StepUpStatus(
            state="unavailable",
            enabled=False,
            methods=(),
            generation=creds.generation,
            reason="step_up_required_by_policy",
            credentials=creds,
            inspection=inspection,
        )

    return StepUpStatus(
        state="disabled",
        enabled=False,
        methods=(),
        generation=creds.generation,
        reason=None,
        credentials=creds,
        inspection=inspection,
    )


def serialize_credentials(creds: AuthCredentials) -> bytes:
    payload = {
        "schema_version": creds.schema_version,
        "principal_id": creds.principal_id,
        "generation": creds.generation,
        "updated_at": creds.updated_at,
        "totp": {
            "enabled": creds.totp.enabled,
            "algorithm": creds.totp.algorithm,
            "digits": creds.totp.digits,
            "period": creds.totp.period,
            "issuer": creds.totp.issuer,
            "account": creds.totp.account,
            "secret_b32": creds.totp.secret_b32,
            "created_at": creds.totp.created_at,
        },
        "passkeys": list(creds.passkeys),
    }
    return (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def write_credentials_atomic(state_dir: Path, creds: AuthCredentials) -> Path:
    """Atomically write auth_credentials.json with strict 0o600 permissions."""
    path = credentials_path(state_dir)
    durable_write(path, serialize_credentials(creds), mode=0o600)
    return path


class CredentialConflictError(RuntimeError):
    """Raised when concurrent CLI modifications advance generation before commit."""


def _commit_totp_mutation(
    state_dir: Path,
    *,
    session_store: Any,
    expected_generation: int,
    allow_corrupt_override: bool = False,
    enabled: bool,
    secret_b32: str,
    issuer: str,
    account: str,
) -> AuthCredentials:
    """Commit a credential change under FileLock -> SQLite BEGIN IMMEDIATE lock order."""
    with credentials_lock(state_dir):
        current_inspection = inspect_credentials_file(state_dir)
        if current_inspection.error is not None and not allow_corrupt_override:
            raise RuntimeError(
                f"Existing credentials file is unreadable ({current_inspection.error}); "
                "use --force to reinitialize"
            )
        current_file_gen = (
            current_inspection.credentials.generation
            if current_inspection.credentials is not None
            else 0
        )
        # Always reject concurrent generation changes when the file is readable;
        # allow_corrupt_override only overrides corrupt/unreadable files or initial state.
        if current_inspection.error is None and current_file_gen != expected_generation:
            raise CredentialConflictError(
                f"Credentials generation changed concurrently "
                f"(expected {expected_generation}, found {current_file_gen})"
            )

        db_state = session_store.get_step_up_state_readonly(DEFAULT_PRINCIPAL_ID)
        db_known_gen = int((db_state or {}).get("known_generation") or 0)
        new_generation = max(current_file_gen, db_known_gen) + 1
        existing_passkeys = (
            current_inspection.credentials.passkeys
            if current_inspection.credentials is not None
            else ()
        )
        now_iso = _utc_now_iso()
        new_creds = AuthCredentials(
            schema_version=SCHEMA_VERSION,
            principal_id=DEFAULT_PRINCIPAL_ID,
            generation=new_generation,
            updated_at=now_iso,
            totp=TotpCredential(
                enabled=enabled,
                algorithm=DEFAULT_TOTP_ALGORITHM,
                digits=DEFAULT_TOTP_DIGITS,
                period=DEFAULT_TOTP_PERIOD,
                issuer=issuer,
                account=account,
                secret_b32=secret_b32 if enabled else "",
                created_at=now_iso if enabled else "",
            ),
            passkeys=existing_passkeys,
        )
        write_credentials_atomic(state_dir, new_creds)
        try:
            session_store.sync_step_up_generation(
                principal_id=DEFAULT_PRINCIPAL_ID,
                generation=new_generation,
                enabled=enabled,
                clear_all_sudo=True,
            )
        except Exception as exc:
            raise RuntimeError(
                f"Partial commit: auth_credentials.json was written at generation "
                f"{new_generation} (enabled={enabled}), but syncing session DB failed: {exc}. "
                "Inspect with 'qqtotp status' and repair session DB permissions/storage."
            ) from exc
        return new_creds


def commit_totp_init(
    state_dir: Path,
    *,
    session_store: Any,
    expected_generation: int,
    secret_b32: str,
    issuer: str = "QuickQuip",
    account: str = DEFAULT_PRINCIPAL_ID,
    force: bool = False,
) -> AuthCredentials:
    decode_secret_b32(secret_b32)
    return _commit_totp_mutation(
        state_dir,
        session_store=session_store,
        expected_generation=expected_generation,
        allow_corrupt_override=force,
        enabled=True,
        secret_b32=secret_b32,
        issuer=issuer,
        account=account,
    )


def commit_totp_rotate(
    state_dir: Path,
    *,
    session_store: Any,
    expected_generation: int,
    secret_b32: str,
    issuer: str = "QuickQuip",
    account: str = DEFAULT_PRINCIPAL_ID,
) -> AuthCredentials:
    decode_secret_b32(secret_b32)
    return _commit_totp_mutation(
        state_dir,
        session_store=session_store,
        expected_generation=expected_generation,
        allow_corrupt_override=False,
        enabled=True,
        secret_b32=secret_b32,
        issuer=issuer,
        account=account,
    )


def commit_totp_disable(
    state_dir: Path,
    *,
    session_store: Any,
    expected_generation: int,
    issuer: str = "QuickQuip",
    account: str = DEFAULT_PRINCIPAL_ID,
) -> AuthCredentials:
    return _commit_totp_mutation(
        state_dir,
        session_store=session_store,
        expected_generation=expected_generation,
        allow_corrupt_override=False,
        enabled=False,
        secret_b32="",
        issuer=issuer,
        account=account,
    )
