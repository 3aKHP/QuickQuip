"""Shared helper to resolve the real client IP from a FastAPI request.

Proxy header trust policy (fail-closed):
- Over Unix domain sockets (``request.client`` is ``None`` or empty / Unix path),
  proxy headers are trusted iff ``WEB_ADMIN_TRUST_PROXY_HEADERS`` is enabled
  (default ``True`` because UDS access is gated by filesystem permissions).
- Over TCP, proxy headers are trusted iff the normalized peer IP falls within
  ``WEB_ADMIN_TRUSTED_PROXIES`` (default empty — direct TCP never blindly trusts
  spoofed ``X-Forwarded-For`` or ``X-Forwarded-Proto`` headers).

When trusted, all ``X-Forwarded-For`` header lines are collected via
``getlist()``, flattened, and walked strictly right-to-left:
- Every token is strictly parsed with ``ipaddress.ip_address()`` (IPv4-mapped
  IPv6 addresses are normalized to IPv4).
- Invalid / non-IP tokens are NEVER returned; parsing stops and falls back
  safely so raw attacker strings cannot pollute rate limiters or audit logs.
- Hops belonging to ``WEB_ADMIN_TRUSTED_PROXIES`` are skipped.
- If no valid untrusted XFF hop is found (e.g. direct SSH tunnel over UDS),
  ``X-Real-IP`` is used only if it parses as a valid IP (and XFF was not
  malformed), otherwise falls back to ``"127.0.0.1"`` (UDS) or the normalized
  direct peer IP (TCP).
"""

from __future__ import annotations

import ipaddress

from fastapi import Request

from quickquip.app.web.settings import (
    get_web_admin_trusted_proxies,
    should_trust_proxy_headers_on_uds,
)

IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network
IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
_UDS_FALLBACK_IP = "127.0.0.1"


def _parse_ip(raw: str, *, allow_scope_id: bool = False) -> IPAddress | None:
    candidate = raw.strip()
    if not candidate or "\r" in candidate or "\n" in candidate or "\x00" in candidate:
        return None
    if candidate.startswith("[") and candidate.endswith("]"):
        candidate = candidate[1:-1]
    if not allow_scope_id and "%" in candidate:
        return None
    try:
        address = ipaddress.ip_address(candidate)
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            return address.ipv4_mapped
        if address.scope_id is not None:
            return ipaddress.IPv6Address(int(address))
    return address


def _normalize_ip(raw: str, *, allow_scope_id: bool = False) -> str | None:
    parsed = _parse_ip(raw, allow_scope_id=allow_scope_id)
    return str(parsed) if parsed is not None else None


def _is_in_networks(address: IPAddress, networks: tuple[IPNetwork, ...]) -> bool:
    mapped_v6: ipaddress.IPv6Address | None = None
    for network in networks:
        if address.version == network.version and address in network:
            return True
        if isinstance(address, ipaddress.IPv4Address) and network.version == 6:
            if mapped_v6 is None:
                mapped_v6 = ipaddress.IPv6Address(f"::ffff:{address}")
            if mapped_v6 in network:
                return True
    return False


def _get_header_list(headers, name: str) -> list[str]:
    if hasattr(headers, "getlist"):
        return list(headers.getlist(name))
    value = headers.get(name)
    if value is None:
        return []
    return [str(value)]


def _is_uds_client(request: Request) -> bool:
    client = getattr(request, "client", None)
    if client is None:
        return True
    host = (getattr(client, "host", None) or "").strip()
    if not host:
        return True
    return host.startswith("/") or host.startswith("unix:")


def is_trusted_proxy_request(request: Request) -> bool:
    """Return True if forwarded headers from this request peer may be trusted."""
    if _is_uds_client(request):
        return should_trust_proxy_headers_on_uds()
    parsed_peer = _parse_ip(getattr(request.client, "host", "") or "", allow_scope_id=True)
    if parsed_peer is None:
        return False
    trusted_proxies = get_web_admin_trusted_proxies()
    if not trusted_proxies:
        return False
    return _is_in_networks(parsed_peer, trusted_proxies)


def get_client_ip(request: Request) -> str:
    is_uds = _is_uds_client(request)
    if is_uds:
        fallback = _UDS_FALLBACK_IP
    else:
        raw_host = (getattr(request.client, "host", "") or "").strip()
        fallback = _normalize_ip(raw_host, allow_scope_id=True) or raw_host

    if not is_trusted_proxy_request(request):
        return fallback

    trusted_proxies = get_web_admin_trusted_proxies()
    xff_headers = _get_header_list(request.headers, "x-forwarded-for")
    hops = [token for header in xff_headers for token in header.split(",")]
    saw_invalid_xff = False
    for hop in reversed(hops):
        raw = hop.strip()
        if not raw:
            continue
        parsed = _parse_ip(raw)
        if parsed is None:
            saw_invalid_xff = True
            break
        if trusted_proxies and _is_in_networks(parsed, trusted_proxies):
            continue
        return str(parsed)

    if not saw_invalid_xff:
        real_ip_headers = _get_header_list(request.headers, "x-real-ip")
        if len(real_ip_headers) == 1:
            parsed_real = _parse_ip(real_ip_headers[0])
            if parsed_real is not None:
                return str(parsed_real)

    return fallback
