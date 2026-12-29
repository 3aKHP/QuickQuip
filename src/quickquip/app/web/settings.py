from __future__ import annotations

import ipaddress
import logging
import os
import re
from pathlib import Path

from quickquip.common.env import load_project_env_files
from quickquip.common.paths import get_web_admin_state_dir as _get_web_admin_state_dir

logger = logging.getLogger(__name__)


def load_web_env() -> None:
    load_project_env_files()


DEFAULT_WEB_ADMIN_HOST = "127.0.0.1"
DEFAULT_WEB_ADMIN_PORT = 5104
DEFAULT_WEB_ADMIN_UDS_MODE = 0o660
DEFAULT_WEB_ADMIN_SUDO_TTL_MINUTES = 120
MIN_WEB_ADMIN_SUDO_TTL_MINUTES = 1
MAX_WEB_ADMIN_SUDO_TTL_MINUTES = 7 * 24 * 60
DEFAULT_WEB_ADMIN_ALLOWED_HOSTS: tuple[str, ...] = (
    "localhost",
    "127.0.0.1",
    "[::1]",
    "::1",
)
_FALSEY_ENV_VALUES = frozenset({"0", "false", "no", "off"})
_TRUTHY_ENV_VALUES = frozenset({"1", "true", "yes", "on"})
_HOST_CHARS_RE = re.compile(r"^[A-Za-z0-9.-]+$")


def parse_host_header(raw_host: str) -> str | None:
    """Validate and extract a normalized lowercased hostname (without port) from HTTP Host."""
    value = raw_host.strip(" \t")
    if not value or any(ord(ch) < 0x21 or ord(ch) > 0x7E for ch in value):
        return None
    if value.startswith("["):
        end = value.find("]")
        if end <= 1:
            return None
        inner = value[1:end]
        if "%" in inner:
            return None
        try:
            addr = ipaddress.IPv6Address(inner)
        except ValueError:
            return None
        rest = value[end + 1 :]
        if rest:
            if not rest.startswith(":"):
                return None
            port_text = rest[1:]
            if not port_text or not port_text.isascii() or not port_text.isdigit():
                return None
            port = int(port_text)
            if port < 1 or port > 65535:
                return None
        return f"[{addr.compressed}]"
    if ":" in value:
        parts = value.split(":")
        if len(parts) != 2:
            return None
        hostname, port_text = parts
        if not port_text or not port_text.isascii() or not port_text.isdigit():
            return None
        port = int(port_text)
        if port < 1 or port > 65535:
            return None
    else:
        hostname = value
    if not hostname or not _HOST_CHARS_RE.match(hostname):
        return None
    if hostname.startswith(".") or hostname.endswith(".") or ".." in hostname:
        return None
    labels = hostname.split(".")
    if any(not label or label.startswith("-") or label.endswith("-") for label in labels):
        return None
    return hostname.lower()


def normalize_allowed_host_entry(raw: str) -> str | None:
    """Normalize a WEB_ADMIN_ALLOWED_HOSTS entry (allows *, *.domain, IPv6, host[:port])."""
    entry = raw.strip(" \t").lower()
    if not entry:
        return None
    if entry == "*":
        return "*"
    if entry.startswith("*."):
        domain = entry[2:]
        if not domain or ":" in domain or "*" in domain:
            return None
        normalized = parse_host_header(domain)
        if normalized is None or normalized.startswith("["):
            return None
        return f"*.{normalized}"
    if ":" in entry and not entry.startswith("["):
        if "%" not in entry:
            try:
                addr = ipaddress.IPv6Address(entry)
                return f"[{addr.compressed}]"
            except ValueError:
                pass
    return parse_host_header(entry)


def get_web_admin_host() -> str:
    """WEB_ADMIN_HOST（.env），缺省/空白回退默认。web_api 与 webview_launcher 同源。"""
    load_web_env()
    return (
        os.environ.get("WEB_ADMIN_HOST", DEFAULT_WEB_ADMIN_HOST).strip()
        or DEFAULT_WEB_ADMIN_HOST
    )


def get_web_admin_port() -> int:
    """WEB_ADMIN_PORT（.env），非法值回退默认并收敛到 1-65535。"""
    load_web_env()
    raw = os.environ.get("WEB_ADMIN_PORT", str(DEFAULT_WEB_ADMIN_PORT)).strip()
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_WEB_ADMIN_PORT
    return min(max(value, 1), 65535)


def get_web_admin_uds() -> str:
    """WEB_ADMIN_UDS path (stripped). Empty string selects TCP listen mode."""
    load_web_env()
    return os.environ.get("WEB_ADMIN_UDS", "").strip()


def get_web_admin_uds_mode() -> int:
    """WEB_ADMIN_UDS_MODE octal permissions (default 0o660; 0o600..0o666, no exec/special)."""
    load_web_env()
    raw = os.environ.get("WEB_ADMIN_UDS_MODE", "").strip()
    if not raw:
        return DEFAULT_WEB_ADMIN_UDS_MODE
    try:
        mode = int(raw, 8)
    except ValueError as exc:
        raise ValueError(f"Invalid octal WEB_ADMIN_UDS_MODE: {raw!r}") from exc
    if mode < 0o600 or mode > 0o666 or (mode & 0o111) != 0 or (mode & ~0o777) != 0:
        raise ValueError(
            "WEB_ADMIN_UDS_MODE must be between 0600 and 0666 without execute/special bits, "
            f"got {raw!r}"
        )
    return mode


def get_web_admin_password() -> str:
    load_web_env()
    return os.environ.get("WEB_ADMIN_PASSWORD", "")


def get_web_admin_session_secret_env() -> str:
    """Optional WEB_ADMIN_SESSION_SECRET override for HMAC-SHA256 session digests."""
    load_web_env()
    return os.environ.get("WEB_ADMIN_SESSION_SECRET", "").strip()


def get_web_admin_session_ttl_hours() -> int:
    load_web_env()
    raw = os.environ.get("WEB_ADMIN_SESSION_TTL_HOURS", "168").strip()
    try:
        value = int(raw)
    except ValueError:
        return 168
    return min(max(value, 1), 24 * 365)


def get_web_admin_session_max_age_hours() -> int:
    """WEB_ADMIN_SESSION_MAX_AGE_HOURS（.env），会话绝对寿命，超时强制重新登录。"""
    load_web_env()
    raw = os.environ.get("WEB_ADMIN_SESSION_MAX_AGE_HOURS", "168").strip()
    try:
        value = int(raw)
    except ValueError:
        return 168
    return min(max(value, 1), 24 * 365)


def get_web_admin_sudo_ttl_minutes() -> int:
    """WEB_ADMIN_SUDO_TTL_MINUTES（.env），Sudo 固定授权窗口（分钟），默认 120。"""
    load_web_env()
    raw = os.environ.get("WEB_ADMIN_SUDO_TTL_MINUTES", "").strip()
    if not raw:
        return DEFAULT_WEB_ADMIN_SUDO_TTL_MINUTES
    try:
        value = int(raw)
    except ValueError:
        logger.warning(
            "Invalid WEB_ADMIN_SUDO_TTL_MINUTES=%r; falling back to %d",
            raw,
            DEFAULT_WEB_ADMIN_SUDO_TTL_MINUTES,
        )
        return DEFAULT_WEB_ADMIN_SUDO_TTL_MINUTES
    if value < MIN_WEB_ADMIN_SUDO_TTL_MINUTES or value > MAX_WEB_ADMIN_SUDO_TTL_MINUTES:
        clamped = min(max(value, MIN_WEB_ADMIN_SUDO_TTL_MINUTES), MAX_WEB_ADMIN_SUDO_TTL_MINUTES)
        logger.warning(
            "WEB_ADMIN_SUDO_TTL_MINUTES=%d out of range [%d, %d]; clamping to %d",
            value,
            MIN_WEB_ADMIN_SUDO_TTL_MINUTES,
            MAX_WEB_ADMIN_SUDO_TTL_MINUTES,
            clamped,
        )
        return clamped
    return value


def is_web_admin_step_up_required() -> bool:
    """WEB_ADMIN_STEP_UP_REQUIRED（.env），硬策略开关：true 时凭据缺失/禁用也 fail-closed。"""
    load_web_env()
    raw = os.environ.get("WEB_ADMIN_STEP_UP_REQUIRED", "").strip().lower()
    if not raw:
        return False
    if raw in _TRUTHY_ENV_VALUES:
        return True
    if raw in _FALSEY_ENV_VALUES:
        return False
    logger.warning(
        "Unrecognized WEB_ADMIN_STEP_UP_REQUIRED=%r; failing closed (True)",
        raw,
    )
    return True


def get_web_admin_cookie_secure_mode() -> str:
    load_web_env()
    raw = os.environ.get("WEB_ADMIN_COOKIE_SECURE", "auto").strip().lower()
    if raw in {"true", "false", "auto"}:
        return raw
    return "auto"


def get_web_admin_state_dir() -> Path:
    """Private state directory for web-admin-exclusive files."""
    load_web_env()
    return _get_web_admin_state_dir()


def get_web_admin_session_db_path() -> Path:
    return get_web_admin_state_dir() / "web_admin_sessions.db"


def get_web_admin_audit_db_path() -> Path:
    return get_web_admin_state_dir() / "audit.db"


def get_web_admin_skill_stash_dir() -> Path:
    return get_web_admin_state_dir() / "tmp" / "skill-import"


def get_web_admin_trusted_proxies() -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
    """Parse WEB_ADMIN_TRUSTED_PROXIES (comma-separated IPs/CIDRs). Defaults to empty."""
    load_web_env()
    raw = os.environ.get("WEB_ADMIN_TRUSTED_PROXIES", "").strip()
    if not raw:
        return ()
    networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for token in raw.split(","):
        candidate = token.strip()
        if not candidate:
            continue
        try:
            networks.append(ipaddress.ip_network(candidate, strict=False))
        except ValueError:
            logger.warning("Ignoring invalid WEB_ADMIN_TRUSTED_PROXIES entry: %r", candidate)
    return tuple(networks)


def should_trust_proxy_headers_on_uds() -> bool:
    """Whether to trust forwarded headers over Unix domain sockets (default True)."""
    load_web_env()
    raw = os.environ.get("WEB_ADMIN_TRUST_PROXY_HEADERS", "").strip().lower()
    if not raw:
        return True
    if raw in _TRUTHY_ENV_VALUES:
        return True
    if raw in _FALSEY_ENV_VALUES:
        return False
    logger.warning("Unrecognized WEB_ADMIN_TRUST_PROXY_HEADERS=%r; failing closed (False)", raw)
    return False


def get_web_admin_allowed_hosts() -> tuple[str, ...]:
    """Parse WEB_ADMIN_ALLOWED_HOSTS allowlist for Host header validation."""
    load_web_env()
    raw = os.environ.get("WEB_ADMIN_ALLOWED_HOSTS", "").strip()
    if not raw:
        return DEFAULT_WEB_ADMIN_ALLOWED_HOSTS
    entries: list[str] = []
    for token in raw.split(","):
        stripped = token.strip(" \t")
        if not stripped:
            continue
        normalized = normalize_allowed_host_entry(stripped)
        if normalized is None:
            logger.warning("Ignoring invalid WEB_ADMIN_ALLOWED_HOSTS entry: %r", stripped)
            continue
        entries.append(normalized)
    return tuple(entries) or DEFAULT_WEB_ADMIN_ALLOWED_HOSTS
