from __future__ import annotations

from datetime import datetime, timedelta, timezone
from functools import lru_cache
import hashlib
import hmac
import logging
import math
import sqlite3
import threading
import time
from typing import Any, Literal
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from filelock import Timeout as FileLockTimeout
from pydantic import BaseModel, Field

from quickquip.app.web.audit import audit_logger
from quickquip.app.web.auth_credentials import (
    DEFAULT_PRINCIPAL_ID,
    StepUpStatus,
    credentials_lock,
    inspect_credentials_file,
    resolve_step_up_status,
)
from quickquip.app.web.client_ip import get_client_ip, is_trusted_proxy_request
from quickquip.app.web.session_store import (
    SessionStoreBusyError,
    SessionStoreUnavailableError,
    WebAdminSessionStore,
)
from quickquip.app.web.settings import (
    get_web_admin_cookie_secure_mode,
    get_web_admin_password,
    get_web_admin_session_db_path,
    get_web_admin_session_max_age_hours,
    get_web_admin_session_secret_env,
    get_web_admin_session_ttl_hours,
    get_web_admin_state_dir,
    get_web_admin_sudo_ttl_minutes,
    is_web_admin_step_up_required,
    load_web_env,
)

load_web_env()

# --- 登录密码速率限制（H2）---
# 每 IP 最多 5 次失败 / 60 秒；超过后封禁 300 秒。
_LOGIN_WINDOW = 60       # 秒
_LOGIN_MAX_FAILS = 5
_LOGIN_BAN_SECONDS = 300
_LOGIN_TRACK_LIMIT = 4096
_LOGIN_SWEEP_INTERVAL = 60  # 秒

_login_lock = threading.Lock()
_login_fails: dict[str, list[float]] = {}   # ip -> [timestamp, ...]
_login_bans: dict[str, float] = {}          # ip -> ban_until
_login_last_sweep = 0.0

# --- IP 维度 TOTP 速率限制（与密码失败计数完全隔离）---
_totp_ip_lock = threading.Lock()
_totp_ip_fails: dict[str, list[float]] = {}
_totp_ip_bans: dict[str, float] = {}
_totp_ip_last_sweep = 0.0

router = APIRouter()
logger = logging.getLogger(__name__)


class WebAdminAuthError(HTTPException):
    """Structured authentication/authorization error preserved across ConfigurationRoute."""

    def __init__(
        self,
        status_code: int,
        code: str,
        detail: str,
        *,
        step_up: dict[str, Any] | None = None,
        retry_after: int | None = None,
    ) -> None:
        headers: dict[str, str] | None = None
        if retry_after is not None and retry_after > 0:
            headers = {"Retry-After": str(int(retry_after))}
        super().__init__(status_code=int(status_code), detail=detail, headers=headers)
        self.code = code
        self.step_up = step_up
        self.retry_after = retry_after


def auth_error_response(
    error: WebAdminAuthError, *, config_flat: bool = False
) -> JSONResponse:
    if config_flat:
        details: dict[str, Any] | None = None
        if error.step_up is not None or (
            error.retry_after is not None and error.retry_after > 0
        ):
            details = {}
            if error.step_up is not None:
                details["step_up"] = error.step_up
            if error.retry_after is not None and error.retry_after > 0:
                details["retry_after"] = int(error.retry_after)
        content: dict[str, Any] = {
            "code": error.code,
            "message": str(error.detail),
            "field_path": "",
            "details": details,
        }
        if error.step_up is not None:
            content["step_up"] = error.step_up
    else:
        content = {
            "code": error.code,
            "detail": str(error.detail),
            "message": str(error.detail),
            "field_path": "",
            "details": None,
        }
        if error.step_up is not None:
            content["step_up"] = error.step_up
    headers: dict[str, str] = {}
    if error.retry_after is not None and error.retry_after > 0:
        content["retry_after"] = int(error.retry_after)
        headers["Retry-After"] = str(int(error.retry_after))
    return JSONResponse(status_code=error.status_code, content=content, headers=headers)


def _sweep_rate_state(
    now: float,
    fails_map: dict[str, list[float]],
    bans_map: dict[str, float],
    last_sweep: float,
) -> float:
    if now - last_sweep < _LOGIN_SWEEP_INTERVAL:
        return last_sweep
    for ip in [
        ip
        for ip, stamps in fails_map.items()
        if all(now - t >= _LOGIN_WINDOW for t in stamps)
    ]:
        fails_map.pop(ip, None)
    for ip in [ip for ip, ban_until in bans_map.items() if now >= ban_until]:
        bans_map.pop(ip, None)
    return now


def _sweep_login_state(now: float) -> None:
    """清扫窗口外的失败记录与已过期的封禁。调用方须持有 _login_lock。"""
    global _login_last_sweep
    _login_last_sweep = _sweep_rate_state(now, _login_fails, _login_bans, _login_last_sweep)


def _check_login_rate_limit(ip: str) -> None:
    """H2: 登录速率限制。超限时抛出 429。"""
    now = time.monotonic()
    with _login_lock:
        _sweep_login_state(now)
        ban_until = _login_bans.get(ip, 0)
        if now < ban_until:
            raise HTTPException(status_code=429, detail="too many failed attempts, try later")
        fails = _login_fails.get(ip)
        if fails is not None:
            _login_fails[ip] = [t for t in fails if now - t < _LOGIN_WINDOW]


def _record_login_failure(ip: str) -> None:
    now = time.monotonic()
    with _login_lock:
        _sweep_login_state(now)
        fails = _login_fails.get(ip)
        if fails is None:
            if len(_login_fails) >= _LOGIN_TRACK_LIMIT:
                _login_fails.pop(next(iter(_login_fails)))
            fails = []
            _login_fails[ip] = fails
        fails.append(now)
        if len(fails) >= _LOGIN_MAX_FAILS:
            if len(_login_bans) >= _LOGIN_TRACK_LIMIT:
                _login_bans.pop(next(iter(_login_bans)))
            _login_bans[ip] = now + _LOGIN_BAN_SECONDS
            _login_fails.pop(ip, None)
            logger.warning("web admin login: ip=%s banned for %ds", ip, _LOGIN_BAN_SECONDS)


def _clear_login_failures(ip: str) -> None:
    with _login_lock:
        _login_fails.pop(ip, None)
        _login_bans.pop(ip, None)


def _check_totp_ip_rate_limit(ip: str) -> int:
    """Return remaining ban seconds (> 0 if banned), else 0."""
    global _totp_ip_last_sweep
    now = time.monotonic()
    with _totp_ip_lock:
        _totp_ip_last_sweep = _sweep_rate_state(
            now, _totp_ip_fails, _totp_ip_bans, _totp_ip_last_sweep
        )
        ban_until = _totp_ip_bans.get(ip, 0.0)
        if now < ban_until:
            return max(1, int(math.ceil(ban_until - now)))
        fails = _totp_ip_fails.get(ip)
        if fails is not None:
            _totp_ip_fails[ip] = [t for t in fails if now - t < _LOGIN_WINDOW]
        return 0


def _record_totp_ip_failure(ip: str) -> int:
    """Record one IP-scoped TOTP failure; return ban seconds if newly banned else 0."""
    global _totp_ip_last_sweep
    now = time.monotonic()
    with _totp_ip_lock:
        _totp_ip_last_sweep = _sweep_rate_state(
            now, _totp_ip_fails, _totp_ip_bans, _totp_ip_last_sweep
        )
        fails = _totp_ip_fails.get(ip)
        if fails is None:
            if len(_totp_ip_fails) >= _LOGIN_TRACK_LIMIT:
                _totp_ip_fails.pop(next(iter(_totp_ip_fails)))
            fails = []
            _totp_ip_fails[ip] = fails
        fails.append(now)
        if len(fails) >= _LOGIN_MAX_FAILS:
            if len(_totp_ip_bans) >= _LOGIN_TRACK_LIMIT:
                _totp_ip_bans.pop(next(iter(_totp_ip_bans)))
            _totp_ip_bans[ip] = now + _LOGIN_BAN_SECONDS
            _totp_ip_fails.pop(ip, None)
            logger.warning("web admin totp: ip=%s banned for %ds", ip, _LOGIN_BAN_SECONDS)
            return _LOGIN_BAN_SECONDS
        return 0


def _clear_totp_ip_failures(ip: str) -> None:
    with _totp_ip_lock:
        _totp_ip_fails.pop(ip, None)
        _totp_ip_bans.pop(ip, None)


COOKIE_NAME = "quickquip_admin_session"
COOKIE_PATH = "/ops"


class LoginBody(BaseModel):
    password: str = Field(max_length=4096)
    totp_code: str | None = Field(default=None, max_length=64)


class SudoBody(BaseModel):
    method: Literal["totp"] = "totp"
    code: str = Field(default="", max_length=64)


@lru_cache(maxsize=4)
def _get_session_store_cached(db_path: str, secret_env: str) -> WebAdminSessionStore:
    return WebAdminSessionStore(db_path)


def _session_store() -> WebAdminSessionStore:
    return _get_session_store_cached(
        str(get_web_admin_session_db_path()),
        get_web_admin_session_secret_env(),
    )


_session_store.cache_clear = _get_session_store_cached.cache_clear  # type: ignore[attr-defined]


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_iso_utc(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _session_ttl() -> timedelta:
    return timedelta(hours=get_web_admin_session_ttl_hours())


def _session_max_age() -> timedelta:
    return timedelta(hours=get_web_admin_session_max_age_hours())


def _sudo_ttl() -> timedelta:
    return timedelta(minutes=get_web_admin_sudo_ttl_minutes())


def _format_dt(value: datetime) -> str:
    return value.isoformat()


def _get_client_ip(request: Request) -> str:
    return get_client_ip(request)


def _audit_auth_event(
    request: Request,
    action: str,
    *,
    method: str = "",
    reason: str = "",
    generation: int = 0,
    sudo_until: str | None = None,
) -> None:
    """Record fixed-whitelist auth audit event (never logs secrets, codes, or raw session IDs)."""
    summary: dict[str, Any] = {
        "client_ip": _get_client_ip(request),
    }
    if method:
        summary["method"] = method
    if reason:
        summary["reason"] = reason
    if generation > 0:
        summary["generation"] = int(generation)
    if sudo_until:
        summary["sudo_until"] = sudo_until
    audit_logger.log(
        request,
        action,
        "web_admin_auth",
        DEFAULT_PRINCIPAL_ID,
        summary_after=summary,
    )


def _request_scheme(request: Request) -> str:
    if is_trusted_proxy_request(request):
        headers = request.headers
        if hasattr(headers, "getlist"):
            values = headers.getlist("x-forwarded-proto")
        else:
            single = headers.get("x-forwarded-proto", "")
            values = [single] if single else []
        tokens = [
            part.strip().lower()
            for raw in values
            for part in str(raw).split(",")
            if part.strip()
        ]
        if tokens:
            candidate = tokens[-1]
            if candidate in {"http", "https"}:
                return candidate
    return request.url.scheme.lower()


def _cookie_secure(request: Request) -> bool:
    mode = get_web_admin_cookie_secure_mode()
    if mode == "true":
        return True
    if mode == "false":
        return False
    return _request_scheme(request) == "https"


def _set_session_cookie(
    response: Response, request: Request, session_id: str, *, max_age: int
) -> None:
    response.set_cookie(
        key=COOKIE_NAME,
        value=session_id,
        httponly=True,
        samesite="strict",
        secure=_cookie_secure(request),
        path=COOKIE_PATH,
        max_age=max_age,
    )


def _clear_session_cookie(response: Response, request: Request) -> None:
    response.delete_cookie(
        key=COOKIE_NAME,
        path=COOKIE_PATH,
        httponly=True,
        samesite="strict",
        secure=_cookie_secure(request),
    )


def _expected_origin(request: Request) -> tuple[str, str]:
    scheme = _request_scheme(request)
    host = request.headers.get("host", "").strip()
    if not host:
        host = request.url.netloc
    return scheme, host


def _origin_matches_request(request: Request, value: str) -> bool:
    parsed = urlparse(value)
    if not parsed.scheme or not parsed.netloc:
        return False
    expected_scheme, expected_host = _expected_origin(request)
    return (
        parsed.scheme.lower() == expected_scheme.lower()
        and parsed.netloc.lower() == expected_host.lower()
    )


def _enforce_same_origin(request: Request) -> None:
    if request.method.upper() in {"GET", "HEAD", "OPTIONS"}:
        return
    origin = request.headers.get("origin", "").strip()
    if origin:
        if not _origin_matches_request(request, origin):
            raise HTTPException(status_code=403, detail="cross-site request rejected")
        return

    referer = request.headers.get("referer", "").strip()
    if referer:
        if not _origin_matches_request(request, referer):
            raise HTTPException(status_code=403, detail="cross-site request rejected")
        return

    # M4: Origin 和 Referer 都缺失时拒绝，而不是放行
    raise HTTPException(status_code=403, detail="missing origin header")


_SESSION_FINGERPRINT_CONTEXT = b"quickquip-web-session-v1"


def compare_password(candidate: str, expected: str) -> bool:
    """UTF-8 字节级常时间口令比较（兼容非 ASCII 口令，避免 TypeError）。"""
    return hmac.compare_digest(candidate.encode("utf-8"), expected.encode("utf-8"))


def password_fingerprint(password: str) -> str:
    """计算用于会话绑定的域分离 HMAC-SHA256 口令指纹；空口令返回空串。"""
    if not password:
        return ""
    return hmac.new(
        password.encode("utf-8"),
        _SESSION_FINGERPRINT_CONTEXT,
        hashlib.sha256,
    ).hexdigest()


def _session_fingerprint_matches(session: dict[str, Any]) -> bool:
    expected_fp = password_fingerprint(get_web_admin_password())
    stored_fp = str(session.get("password_fingerprint") or "")
    if not expected_fp or not stored_fp or not stored_fp.isascii():
        return False
    return hmac.compare_digest(stored_fp.encode("ascii"), expected_fp.encode("ascii"))


def get_step_up_status() -> StepUpStatus:
    """Directly read credentials + persistent step-up DB state (4-state model)."""
    state_dir = get_web_admin_state_dir()
    required_policy = is_web_admin_step_up_required()
    try:
        db_state = _session_store().get_step_up_state_readonly(DEFAULT_PRINCIPAL_ID)
    except Exception as exc:
        logger.error("Failed to read auth_step_up_state from session DB: %s", exc)
        inspection = inspect_credentials_file(state_dir)
        return StepUpStatus(
            state="unavailable",
            enabled=False,
            methods=(),
            generation=inspection.credentials.generation if inspection.credentials else 0,
            reason="session_db_unavailable",
            credentials=None,
            inspection=inspection,
        )
    return resolve_step_up_status(
        state_dir, db_state=db_state, required_policy=required_policy
    )


def evaluate_session_sudo(
    session: dict[str, Any],
    *,
    status: StepUpStatus,
    now: datetime,
    session_expires_at: datetime | None = None,
) -> dict[str, Any]:
    """Compute unified Sudo state strictly bounded by session absolute deadline and generation."""
    ttl_seconds = int(_sudo_ttl().total_seconds())
    inactive = {
        "active": False,
        "expires_at": None,
        "remaining_seconds": 0,
        "method": None,
        "ttl_seconds": ttl_seconds,
    }
    if status.state != "enabled" or status.credentials is None:
        return inactive

    raw_sudo_until = session.get("sudo_until")
    if not raw_sudo_until or not isinstance(raw_sudo_until, str):
        return inactive
    try:
        sudo_until = _parse_iso_utc(raw_sudo_until)
        created_at = _parse_iso_utc(str(session["created_at"]))
        stored_expires = session_expires_at or _parse_iso_utc(str(session["expires_at"]))
    except (KeyError, ValueError):
        return inactive

    if int(session.get("sudo_generation") or 0) != status.credentials.generation:
        return inactive

    absolute_deadline = created_at + _session_max_age()
    effective_deadline = min(sudo_until, stored_expires, absolute_deadline)
    if effective_deadline <= now:
        return inactive

    remaining = max(0, int((effective_deadline - now).total_seconds()))
    method = str(session.get("sudo_method") or "") or None
    return {
        "active": True,
        "expires_at": _format_dt(effective_deadline),
        "remaining_seconds": remaining,
        "method": method,
        "ttl_seconds": ttl_seconds,
    }


def _build_auth_payload(
    session: dict[str, Any],
    *,
    expires_at: datetime,
    status: StepUpStatus,
    now: datetime,
    include_ok: bool = False,
) -> dict[str, Any]:
    session_ref = str(session.get("session_ref") or "")
    payload: dict[str, Any] = {
        "authenticated": True,
        "session_ref": session_ref,
        "expires_at": _format_dt(expires_at),
        "sudo": evaluate_session_sudo(
            session, status=status, now=now, session_expires_at=expires_at
        ),
        "step_up": status.to_public_dict(),
    }
    if include_ok:
        payload["ok"] = True
    return payload


def is_session_active(session_id: str) -> bool:
    """只读检查会话是否仍有效（含口令指纹绑定、滑动与绝对期限），失败一律返回 False。"""
    if not session_id:
        return False
    try:
        session = _session_store().get_session_readonly(session_id)
        if session is None:
            return False
        if not _session_fingerprint_matches(session):
            return False
        now = _utc_now()
        created_at = _parse_iso_utc(str(session["created_at"]))
        expires_at = _parse_iso_utc(str(session["expires_at"]))
        if expires_at <= now or created_at + _session_max_age() <= now:
            return False
        return True
    except Exception:
        return False


def _load_fresh_session(request: Request, response: Response) -> tuple[dict[str, Any], datetime]:
    """读取会话并滑动续期；校验口令指纹绑定，续期以 created_at + 绝对寿命为上界。"""
    session_id = request.cookies.get(COOKIE_NAME, "").strip()
    if not session_id:
        raise WebAdminAuthError(401, "unauthorized", "admin login required")

    store = _session_store()
    try:
        store.maybe_purge_expired(interval_seconds=300.0)
        session = store.get_session_readonly(session_id)
    except (sqlite3.Error, SessionStoreUnavailableError, SessionStoreBusyError) as exc:
        logger.warning("Session store unavailable during session lookup: %s", exc)
        raise WebAdminAuthError(
            503,
            "step_up_unavailable",
            "Session store temporarily unavailable; please retry",
        ) from None
    if session is None:
        raise WebAdminAuthError(401, "unauthorized", "admin login required")

    if not _session_fingerprint_matches(session):
        try:
            store.delete_session(session_id)
        except (sqlite3.Error, SessionStoreUnavailableError, SessionStoreBusyError):
            pass
        raise WebAdminAuthError(401, "unauthorized", "session invalid, please login again")

    now = _utc_now()
    try:
        created_at = _parse_iso_utc(str(session["created_at"]))
        stored_expires_at = _parse_iso_utc(str(session["expires_at"]))
    except (KeyError, ValueError):
        try:
            store.delete_session(session_id)
        except (sqlite3.Error, SessionStoreUnavailableError, SessionStoreBusyError):
            pass
        raise WebAdminAuthError(
            401, "unauthorized", "session invalid, please login again"
        ) from None
    if stored_expires_at <= now:
        try:
            store.delete_session(session_id)
        except (sqlite3.Error, SessionStoreUnavailableError, SessionStoreBusyError):
            pass
        raise WebAdminAuthError(401, "unauthorized", "session expired, please login again")
    absolute_deadline = created_at + _session_max_age()
    if absolute_deadline <= now:
        try:
            store.delete_session(session_id)
        except (sqlite3.Error, SessionStoreUnavailableError, SessionStoreBusyError):
            pass
        raise WebAdminAuthError(401, "unauthorized", "session expired, please login again")

    expires_at = min(now + _session_ttl(), absolute_deadline)
    try:
        touched = store.touch_session(
            session_id,
            expires_at=_format_dt(expires_at),
            min_interval_seconds=60.0,
            last_seen_at=session.get("last_seen_at"),
        )
    except (sqlite3.Error, SessionStoreUnavailableError, SessionStoreBusyError) as exc:
        logger.warning("Session store unavailable during session touch: %s", exc)
        raise WebAdminAuthError(
            503,
            "step_up_unavailable",
            "Session store temporarily unavailable; please retry",
        ) from None
    if not touched:
        raise WebAdminAuthError(
            401, "unauthorized", "session invalid, please login again"
        )
    _set_session_cookie(
        response,
        request,
        session_id,
        max_age=max(1, int((expires_at - now).total_seconds())),
    )
    request.state.admin_session = session
    request.state.admin_session_id = session_id
    request.state.admin_session_expires_at = expires_at
    return session, expires_at


def require_admin_session(request: Request, response: Response) -> dict[str, Any]:
    _enforce_same_origin(request)
    session, _ = _load_fresh_session(request, response)
    return session


def _reload_live_session_for_sudo(
    request: Request,
) -> tuple[dict[str, Any], datetime | None]:
    """Re-read the active session from SQLite so lock waits cannot reuse revoked/expired sudo."""
    session_id = getattr(request.state, "admin_session_id", None)
    if not isinstance(session_id, str) or not session_id:
        active_session = getattr(request.state, "admin_session", None)
        if not isinstance(active_session, dict):
            raise WebAdminAuthError(401, "unauthorized", "admin login required")
        return active_session, getattr(request.state, "admin_session_expires_at", None)
    store = _session_store()
    try:
        live = store.get_session_readonly(str(session_id))
    except (sqlite3.Error, SessionStoreUnavailableError, SessionStoreBusyError) as exc:
        logger.warning("Session store unavailable during live sudo check: %s", exc)
        raise WebAdminAuthError(
            503,
            "step_up_unavailable",
            "Session store temporarily unavailable; please retry",
        ) from None
    if live is None or not _session_fingerprint_matches(live):
        raise WebAdminAuthError(401, "unauthorized", "session invalid, please login again")
    now = _utc_now()
    try:
        created_at = _parse_iso_utc(str(live["created_at"]))
        stored_expires_at = _parse_iso_utc(str(live["expires_at"]))
    except (KeyError, ValueError):
        raise WebAdminAuthError(
            401, "unauthorized", "session invalid, please login again"
        ) from None
    absolute_deadline = created_at + _session_max_age()
    if stored_expires_at <= now or absolute_deadline <= now:
        raise WebAdminAuthError(401, "unauthorized", "session expired, please login again")
    expires_at = min(stored_expires_at, absolute_deadline)
    request.state.admin_session = live
    request.state.admin_session_expires_at = expires_at
    return live, expires_at


def ensure_sudo_or_raise(
    request: Request,
    session: dict[str, Any] | None = None,
    *,
    status: StepUpStatus | None = None,
    fresh: bool = False,
) -> None:
    """Enforce Sudo elevation when step-up is enabled; fail closed when unavailable."""
    active_session: dict[str, Any] | None = session
    expires_at: datetime | None = getattr(request.state, "admin_session_expires_at", None)
    raw_session_id = getattr(request.state, "admin_session_id", None)
    if fresh and active_session is None and isinstance(raw_session_id, str) and raw_session_id:
        # Always revalidate live session in SQLite after lock waits, including compat mode.
        active_session, expires_at = _reload_live_session_for_sudo(request)
    resolved_status = status if status is not None else get_step_up_status()
    if resolved_status.state in {"uninitialized", "disabled"}:
        return
    if resolved_status.state == "unavailable":
        _audit_auth_event(
            request,
            "step_up_unavailable",
            reason=resolved_status.reason or "unavailable",
            generation=resolved_status.generation,
        )
        raise WebAdminAuthError(
            503,
            "step_up_unavailable",
            "Step-up authentication credentials are unavailable; check host configuration",
            step_up=resolved_status.to_public_dict(),
        )
    if active_session is None:
        if fresh:
            active_session, expires_at = _reload_live_session_for_sudo(request)
        else:
            active_session = getattr(request.state, "admin_session", None)
            if active_session is None:
                raise WebAdminAuthError(401, "unauthorized", "admin login required")
            expires_at = getattr(request.state, "admin_session_expires_at", None)
    sudo_state = evaluate_session_sudo(
        active_session,
        status=resolved_status,
        now=_utc_now(),
        session_expires_at=expires_at,
    )
    if not sudo_state["active"]:
        raise WebAdminAuthError(
            403,
            "sudo_required",
            "Sudo elevation required",
            step_up=resolved_status.to_public_dict(),
        )


def is_request_sudo_active(request: Request) -> bool:
    """Return True if step-up is inactive (compat) or current session holds valid Sudo.

    Revalidates the live session from SQLite when a real admin_session_id is bound.
    Raises WebAdminAuthError(401) if the live session was deleted/expired, or
    WebAdminAuthError(503) if step-up credentials or session store are unavailable.
    """
    raw_session_id = getattr(request.state, "admin_session_id", None)
    active_session: dict[str, Any] | None = None
    expires_at: datetime | None = getattr(request.state, "admin_session_expires_at", None)
    if isinstance(raw_session_id, str) and raw_session_id:
        active_session, expires_at = _reload_live_session_for_sudo(request)
    status = get_step_up_status()
    if status.state in {"uninitialized", "disabled"}:
        return True
    if status.state == "unavailable":
        _audit_auth_event(
            request,
            "step_up_unavailable",
            reason=status.reason or "unavailable",
            generation=status.generation,
        )
        raise WebAdminAuthError(
            503,
            "step_up_unavailable",
            "Step-up authentication credentials are unavailable; check host configuration",
            step_up=status.to_public_dict(),
        )
    if active_session is None:
        active_session = getattr(request.state, "admin_session", None)
    if not isinstance(active_session, dict):
        return False
    sudo_state = evaluate_session_sudo(
        active_session,
        status=status,
        now=_utc_now(),
        session_expires_at=expires_at,
    )
    return bool(sudo_state["active"])


def require_sudo_session(request: Request) -> None:
    """Route-level Sudo guard (stacked inside router-level protected_dependencies)."""
    ensure_sudo_or_raise(request, fresh=True)


def web_authorization_context(request: Request) -> Any:
    """Build a ConfigService AuthorizationContext that revalidates live Sudo under the lock."""
    from quickquip.llm.config_service import AuthorizationContext

    # Always evaluate sensitive diffs under ConfigService's write/enqueue lock and
    # re-read live session + credential generation right before persisting or enqueuing.
    return AuthorizationContext(
        sudo_active=False,
        on_sudo_required=lambda: ensure_sudo_or_raise(request, fresh=True),
    )


protected_dependencies = [Depends(require_admin_session)]
sudo_dependencies = [Depends(require_sudo_session)]


@router.get("/auth/options")
def get_auth_options():
    """Public read-only step-up capability check for the login view."""
    status = get_step_up_status()
    return {
        "step_up": status.to_public_dict(),
    }


@router.get("/auth/me")
def get_auth_state(request: Request, response: Response):
    session, expires_at = _load_fresh_session(request, response)
    status = get_step_up_status()
    return _build_auth_payload(
        session,
        expires_at=expires_at,
        status=status,
        now=_utc_now(),
    )


@router.post("/auth/login")
def login(body: LoginBody, request: Request, response: Response):
    _enforce_same_origin(request)
    client_ip = _get_client_ip(request)
    _check_login_rate_limit(client_ip)

    password = get_web_admin_password()
    if not password:
        raise HTTPException(status_code=500, detail="WEB_ADMIN_PASSWORD not configured")
    if not compare_password(body.password, password):
        _record_login_failure(client_ip)
        logger.warning("web admin login failed: ip=%s", client_ip)
        raise WebAdminAuthError(401, "invalid_password", "invalid password")

    _clear_login_failures(client_ip)
    store = _session_store()
    existing_session_id = request.cookies.get(COOKIE_NAME, "").strip()
    pw_fp = password_fingerprint(password)
    has_totp_input = body.totp_code is not None and body.totp_code.strip() != ""

    if has_totp_input:
        status = get_step_up_status()
        if status.state == "unavailable":
            _audit_auth_event(
                request,
                "step_up_unavailable",
                method="totp",
                reason=status.reason or "unavailable",
                generation=status.generation,
            )
            raise WebAdminAuthError(
                503,
                "step_up_unavailable",
                "Step-up authentication credentials are unavailable",
                step_up=status.to_public_dict(),
            )
        if status.state == "enabled":
            ip_retry_after = _check_totp_ip_rate_limit(client_ip)
            if ip_retry_after > 0:
                _audit_auth_event(
                    request,
                    "sudo_rate_limited",
                    method="totp",
                    reason="ip_locked",
                    generation=status.generation,
                )
                raise WebAdminAuthError(
                    429,
                    "totp_rate_limited",
                    "Too many failed TOTP attempts, try later",
                    step_up=status.to_public_dict(),
                    retry_after=ip_retry_after,
                )

            state_dir = get_web_admin_state_dir()
            try:
                with credentials_lock(state_dir):
                    fresh_status = get_step_up_status()
                    if fresh_status.state != "enabled" or fresh_status.credentials is None:
                        _audit_auth_event(
                            request,
                            "step_up_unavailable",
                            method="totp",
                            reason=fresh_status.reason or fresh_status.state,
                            generation=fresh_status.generation,
                        )
                        raise WebAdminAuthError(
                            503,
                            "step_up_unavailable",
                            "Step-up authentication credentials changed or became unavailable",
                            step_up=fresh_status.to_public_dict(),
                        )
                    tx_result = store.create_session_with_totp(
                        principal_id=DEFAULT_PRINCIPAL_ID,
                        credentials=fresh_status.credentials,
                        raw_code=body.totp_code or "",
                        session_ttl=_session_ttl(),
                        session_max_age=_session_max_age(),
                        sudo_ttl=_sudo_ttl(),
                        client_ip=client_ip,
                        user_agent=request.headers.get("user-agent", ""),
                        password_fingerprint=pw_fp,
                        existing_session_id=existing_session_id,
                    )
            except (
                SessionStoreBusyError,
                SessionStoreUnavailableError,
                sqlite3.Error,
                FileLockTimeout,
            ):
                raise WebAdminAuthError(
                    503,
                    "step_up_unavailable",
                    "Authentication storage temporarily busy, please retry",
                    step_up=status.to_public_dict(),
                ) from None

            if not tx_result.ok:
                if tx_result.error_code == "step_up_unavailable":
                    _audit_auth_event(
                        request,
                        "step_up_unavailable",
                        method="totp",
                        reason=tx_result.reason or "unavailable",
                        generation=fresh_status.generation,
                    )
                    raise WebAdminAuthError(
                        503,
                        "step_up_unavailable",
                        "Step-up authentication credentials are unavailable",
                        step_up=fresh_status.to_public_dict(),
                    )
                if tx_result.error_code == "totp_rate_limited":
                    ip_ban = (
                        0
                        if tx_result.reason == "global_already_locked"
                        else _record_totp_ip_failure(client_ip)
                    )
                    retry_after = max(tx_result.retry_after, ip_ban)
                    _audit_auth_event(
                        request,
                        "sudo_rate_limited",
                        method="totp",
                        reason="global_locked",
                        generation=fresh_status.generation,
                    )
                    raise WebAdminAuthError(
                        429,
                        "totp_rate_limited",
                        "Too many failed TOTP attempts, try later",
                        step_up=fresh_status.to_public_dict(),
                        retry_after=retry_after,
                    )
                ip_ban = _record_totp_ip_failure(client_ip)
                if ip_ban > 0:
                    _audit_auth_event(
                        request,
                        "sudo_rate_limited",
                        method="totp",
                        reason="ip_locked",
                        generation=fresh_status.generation,
                    )
                    raise WebAdminAuthError(
                        429,
                        "totp_rate_limited",
                        "Too many failed TOTP attempts, try later",
                        step_up=fresh_status.to_public_dict(),
                        retry_after=ip_ban,
                    )
                _audit_auth_event(
                    request,
                    "login_totp_failed",
                    method="totp",
                    reason=tx_result.reason or "mismatch",
                    generation=fresh_status.generation,
                )
                raise WebAdminAuthError(
                    401,
                    "invalid_totp",
                    "Invalid TOTP verification code",
                    step_up=fresh_status.to_public_dict(),
                )

            _clear_totp_ip_failures(client_ip)
            session = tx_result.session
            assert session is not None
            now = _utc_now()
            expires_at = _parse_iso_utc(str(session["expires_at"]))
            _set_session_cookie(
                response,
                request,
                str(session["session_id"]),
                max_age=max(1, int((expires_at - now).total_seconds())),
            )
            _audit_auth_event(
                request,
                "login_sudo_granted",
                method="totp",
                generation=fresh_status.generation,
                sudo_until=str(session.get("sudo_until") or ""),
            )
            logger.info("web admin login with sudo succeeded: ip=%s", client_ip)
            return _build_auth_payload(
                session,
                expires_at=expires_at,
                status=fresh_status,
                now=now,
                include_ok=True,
            )

    now = _utc_now()
    expires_at = now + min(_session_ttl(), _session_max_age())
    try:
        if existing_session_id:
            store.delete_session(existing_session_id)
        session = store.create_session(
            expires_at=_format_dt(expires_at),
            client_ip=client_ip,
            user_agent=request.headers.get("user-agent", ""),
            password_fingerprint=pw_fp,
        )
    except (sqlite3.Error, SessionStoreUnavailableError, SessionStoreBusyError) as exc:
        logger.warning("Session store unavailable during login: %s", exc)
        raise WebAdminAuthError(
            503,
            "step_up_unavailable",
            "Session store temporarily unavailable; please retry",
        ) from None
    _set_session_cookie(
        response,
        request,
        str(session["session_id"]),
        max_age=max(1, int((expires_at - now).total_seconds())),
    )
    logger.info("web admin login succeeded: ip=%s", client_ip)
    status = get_step_up_status()
    return _build_auth_payload(
        session,
        expires_at=expires_at,
        status=status,
        now=now,
        include_ok=True,
    )


@router.post("/auth/sudo")
def elevate_sudo(
    body: SudoBody,
    request: Request,
    response: Response,
    session: dict[str, Any] = Depends(require_admin_session),
):
    client_ip = _get_client_ip(request)
    status = get_step_up_status()
    if status.state == "unavailable":
        _audit_auth_event(
            request,
            "step_up_unavailable",
            method=body.method,
            reason=status.reason or "unavailable",
            generation=status.generation,
        )
        raise WebAdminAuthError(
            503,
            "step_up_unavailable",
            "Step-up authentication credentials are unavailable",
            step_up=status.to_public_dict(),
        )
    if status.state != "enabled" or status.credentials is None:
        raise WebAdminAuthError(
            409,
            "step_up_not_enabled",
            "Step-up authentication is not enabled",
            step_up=status.to_public_dict(),
        )

    ip_retry_after = _check_totp_ip_rate_limit(client_ip)
    if ip_retry_after > 0:
        _audit_auth_event(
            request,
            "sudo_rate_limited",
            method=body.method,
            reason="ip_locked",
            generation=status.generation,
        )
        raise WebAdminAuthError(
            429,
            "totp_rate_limited",
            "Too many failed TOTP attempts, try later",
            step_up=status.to_public_dict(),
            retry_after=ip_retry_after,
        )

    session_id = str(getattr(request.state, "admin_session_id", "") or "")
    pw_fp = password_fingerprint(get_web_admin_password())
    store = _session_store()
    state_dir = get_web_admin_state_dir()
    try:
        with credentials_lock(state_dir):
            fresh_status = get_step_up_status()
            if fresh_status.state != "enabled" or fresh_status.credentials is None:
                _audit_auth_event(
                    request,
                    "step_up_unavailable",
                    method=body.method,
                    reason=fresh_status.reason or fresh_status.state,
                    generation=fresh_status.generation,
                )
                raise WebAdminAuthError(
                    503,
                    "step_up_unavailable",
                    "Step-up authentication credentials changed or became unavailable",
                    step_up=fresh_status.to_public_dict(),
                )
            tx_result = store.elevate_session_with_totp(
                principal_id=DEFAULT_PRINCIPAL_ID,
                credentials=fresh_status.credentials,
                raw_code=body.code,
                session_id=session_id,
                expected_password_fingerprint=pw_fp,
                session_max_age=_session_max_age(),
                sudo_ttl=_sudo_ttl(),
            )
    except (
        SessionStoreBusyError,
        SessionStoreUnavailableError,
        sqlite3.Error,
        FileLockTimeout,
    ):
        raise WebAdminAuthError(
            503,
            "step_up_unavailable",
            "Authentication storage temporarily busy, please retry",
            step_up=status.to_public_dict(),
        ) from None

    if not tx_result.ok:
        if tx_result.error_code == "session_expired":
            raise WebAdminAuthError(401, "unauthorized", "session expired, please login again")
        if tx_result.error_code == "step_up_unavailable":
            _audit_auth_event(
                request,
                "step_up_unavailable",
                method=body.method,
                reason=tx_result.reason or "unavailable",
                generation=fresh_status.generation,
            )
            raise WebAdminAuthError(
                503,
                "step_up_unavailable",
                "Step-up authentication credentials are unavailable",
                step_up=fresh_status.to_public_dict(),
            )
        if tx_result.error_code == "totp_rate_limited":
            ip_ban = (
                0
                if tx_result.reason == "global_already_locked"
                else _record_totp_ip_failure(client_ip)
            )
            retry_after = max(tx_result.retry_after, ip_ban)
            _audit_auth_event(
                request,
                "sudo_rate_limited",
                method=body.method,
                reason="global_locked",
                generation=fresh_status.generation,
            )
            raise WebAdminAuthError(
                429,
                "totp_rate_limited",
                "Too many failed TOTP attempts, try later",
                step_up=fresh_status.to_public_dict(),
                retry_after=retry_after,
            )
        ip_ban = _record_totp_ip_failure(client_ip)
        if ip_ban > 0:
            _audit_auth_event(
                request,
                "sudo_rate_limited",
                method=body.method,
                reason="ip_locked",
                generation=fresh_status.generation,
            )
            raise WebAdminAuthError(
                429,
                "totp_rate_limited",
                "Too many failed TOTP attempts, try later",
                step_up=fresh_status.to_public_dict(),
                retry_after=ip_ban,
            )
        _audit_auth_event(
            request,
            "sudo_failed",
            method=body.method,
            reason=tx_result.reason or "mismatch",
            generation=fresh_status.generation,
        )
        raise WebAdminAuthError(
            401,
            "invalid_totp",
            "Invalid TOTP verification code",
            step_up=fresh_status.to_public_dict(),
        )

    _clear_totp_ip_failures(client_ip)
    updated_session = tx_result.session
    assert updated_session is not None
    now = _utc_now()
    expires_at = getattr(request.state, "admin_session_expires_at", None) or _parse_iso_utc(
        str(updated_session["expires_at"])
    )
    _audit_auth_event(
        request,
        "sudo_elevated",
        method=body.method,
        generation=fresh_status.generation,
        sudo_until=str(updated_session.get("sudo_until") or ""),
    )
    return _build_auth_payload(
        updated_session,
        expires_at=expires_at,
        status=fresh_status,
        now=now,
        include_ok=True,
    )


@router.post("/auth/sudo/revoke")
def revoke_sudo(
    request: Request,
    response: Response,
    session: dict[str, Any] = Depends(require_admin_session),
):
    session_id = str(getattr(request.state, "admin_session_id", "") or "")
    if session_id:
        try:
            _session_store().revoke_session_sudo(session_id)
        except (sqlite3.Error, SessionStoreUnavailableError, SessionStoreBusyError) as exc:
            logger.warning("Session store unavailable during sudo revoke: %s", exc)
            raise WebAdminAuthError(
                503,
                "step_up_unavailable",
                "Session store temporarily unavailable; please retry",
            ) from None
    updated_session = {
        **session,
        "sudo_until": None,
        "sudo_method": "",
        "sudo_generation": 0,
    }
    status = get_step_up_status()
    _audit_auth_event(
        request,
        "sudo_revoked",
        reason="manual_revoke",
        generation=status.generation,
    )
    expires_at = getattr(request.state, "admin_session_expires_at", None) or _parse_iso_utc(
        str(updated_session["expires_at"])
    )
    return _build_auth_payload(
        updated_session,
        expires_at=expires_at,
        status=status,
        now=_utc_now(),
        include_ok=True,
    )


@router.post("/auth/logout")
def logout(request: Request, response: Response):
    _enforce_same_origin(request)
    session_id = request.cookies.get(COOKIE_NAME, "").strip()
    if session_id:
        try:
            _session_store().delete_session(session_id)
        except (sqlite3.Error, SessionStoreUnavailableError, SessionStoreBusyError) as exc:
            logger.warning("Session store unavailable during logout: %s", exc)
            raise WebAdminAuthError(
                503,
                "step_up_unavailable",
                "Session store temporarily unavailable; please retry",
            ) from None
    _clear_session_cookie(response, request)
    return {"ok": True}
