"""Hardened HTTP client helpers with URL validation, DNS pinning, and byte limits.

Pure ``common`` layer module providing two request profiles:
- ``fetch_untrusted_bytes`` / ``afetch_untrusted_bytes``: untrusted public URLs
  (``trust_env=False``, strict public-IP DNS pinning per hop, manual redirect loop
  with cross-origin sensitive header stripping, streaming byte cap, wall deadline).
- ``request_upstream_bytes`` / ``arequest_upstream_bytes`` / ``request_upstream_json`` /
  ``arequest_upstream_json``: configured upstream APIs (``http(s)`` only, no redirects,
  cloud metadata IP rejection on target and explicit proxy, streaming byte cap,
  configurable ``trust_env``).
"""
from __future__ import annotations

import asyncio
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
import ipaddress
import json
import re
import socket
import ssl
import time
from typing import Any
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpcore
import httpx
from httpcore._backends.auto import AutoBackend

from quickquip.common.sanitize import sanitize_error_message, sanitize_url

DEFAULT_ALLOWED_SCHEMES: tuple[str, ...] = ("http", "https")
DEFAULT_PROXY_SCHEMES: tuple[str, ...] = ("http", "https", "socks5", "socks5h")
DEFAULT_UNTRUSTED_PORTS: tuple[int, ...] = (80, 443)
DEFAULT_MAX_REDIRECTS = 3
DEFAULT_MAX_RESPONSE_BYTES = 16 * 1024 * 1024
DEFAULT_TIMEOUT_SECONDS = 15.0
DEFAULT_WALL_TIMEOUT_SECONDS = 30.0

SENSITIVE_CROSS_ORIGIN_HEADERS: frozenset[str] = frozenset({
    "authorization",
    "cookie",
    "proxy-authorization",
    "x-api-key",
})

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")

_CLOUD_METADATA_V4_NETWORKS = (
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("100.100.100.200/32"),
)
_CLOUD_METADATA_V6_NETWORKS = (
    ipaddress.ip_network("fd00:ec2::254/128"),
)
_CGNAT_NETWORK = ipaddress.ip_network("100.64.0.0/10")
_NAT64_WELL_KNOWN_NETWORK = ipaddress.ip_network("64:ff9b::/96")
_NAT64_LOCAL_NETWORK = ipaddress.ip_network("64:ff9b:1::/48")
_DISALLOWED_V6_NETWORKS = (
    _NAT64_WELL_KNOWN_NETWORK,
    _NAT64_LOCAL_NETWORK,
    ipaddress.ip_network("2002::/16"),
    ipaddress.ip_network("2001::/32"),
    ipaddress.ip_network("::ffff:0:0:0/96"),
    ipaddress.ip_network("100::/64"),
)


class SafeHttpError(RuntimeError):
    """Base exception for safe HTTP client failures."""


class UnsafeUrlError(SafeHttpError):
    """Raised when a URL fails scheme, syntax, domain, port, or IP policy."""


class UnsafeRedirectError(SafeHttpError):
    """Raised when a redirect is missing Location, exceeds limits, or targets an unsafe URL."""


class ResponseTooLargeError(SafeHttpError):
    """Raised when a response exceeds the configured byte limit."""


class UnsupportedContentTypeError(SafeHttpError):
    """Raised when a response Content-Type is outside the allowed media types."""


class UpstreamStatusError(SafeHttpError):
    """Raised when an HTTP response returns an unexpected status code."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int,
        detail: str = "",
        headers: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.detail = sanitize_error_message(detail, limit=240) if detail else ""
        self.headers = dict(headers) if headers is not None else {}


class HttpNetworkError(SafeHttpError):
    """Raised on network, TLS, timeout, or protocol transport errors."""


@dataclass(frozen=True, slots=True)
class NormalizedURL:
    url: str
    scheme: str
    host: str
    port: int | None
    effective_port: int
    netloc: str
    path: str
    query: str
    fragment: str

    @property
    def origin(self) -> tuple[str, str, int]:
        return (self.scheme, self.host, self.effective_port)


@dataclass(frozen=True, slots=True)
class HttpResponse:
    url: str
    status_code: int
    headers: dict[str, str]
    media_type: str
    body: bytes

    def json(self) -> Any:
        try:
            return json.loads(self.body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SafeHttpError(
                f"response is not valid JSON: {sanitize_error_message(str(exc), limit=120)}"
            ) from exc


def _default_port_for_scheme(scheme: str) -> int:
    if scheme == "https":
        return 443
    if scheme == "http":
        return 80
    if scheme in {"socks5", "socks5h"}:
        return 1080
    return 0


def _format_netloc(host: str, port: int | None) -> str:
    formatted_host = f"[{host}]" if ":" in host else host
    if port is not None:
        return f"{formatted_host}:{port}"
    return formatted_host


def is_allowed_domain(hostname: str, allowed_domains: Iterable[str]) -> bool:
    normalized = hostname.rstrip(".").lower()
    if not normalized:
        return False
    for raw_domain in allowed_domains:
        domain = raw_domain.strip().rstrip(".").lower()
        if not domain:
            continue
        if normalized == domain or normalized.endswith(f".{domain}"):
            return True
    return False


def validate_http_url(
    url: str,
    *,
    allowed_schemes: Iterable[str] = DEFAULT_ALLOWED_SCHEMES,
    allowed_ports: Iterable[int] | None = None,
    allowed_domains: Iterable[str] | None = None,
    allow_userinfo: bool = False,
) -> NormalizedURL:
    """Validate and normalize an HTTP(S) or proxy URL."""
    if not isinstance(url, str) or not url:
        raise UnsafeUrlError("URL is empty")
    if _CONTROL_RE.search(url) or any(ch.isspace() for ch in url) or "\\" in url:
        raise UnsafeUrlError("URL contains disallowed characters")
    try:
        parsed = urlsplit(url)
    except ValueError as exc:
        raise UnsafeUrlError(f"invalid URL: {sanitize_error_message(str(exc), limit=120)}") from exc

    scheme = parsed.scheme.lower()
    allowed_scheme_set = {item.lower() for item in allowed_schemes}
    if scheme not in allowed_scheme_set:
        raise UnsafeUrlError(f"URL scheme not allowed: {scheme or '<empty>'}")

    if not parsed.netloc:
        raise UnsafeUrlError("URL host is missing")

    if not allow_userinfo and (
        parsed.username is not None or parsed.password is not None or "@" in parsed.netloc
    ):
        raise UnsafeUrlError("URL userinfo is not allowed")

    try:
        port = parsed.port
    except ValueError as exc:
        raise UnsafeUrlError("URL port is invalid") from exc

    if port is not None and not (1 <= port <= 65535):
        raise UnsafeUrlError("URL port is out of range")

    raw_hostname = parsed.hostname
    if not raw_hostname:
        raise UnsafeUrlError("URL hostname is missing")
    if "%" in raw_hostname:
        raise UnsafeUrlError("URL IPv6 zone ID is not allowed")
    host = raw_hostname.rstrip(".").lower()
    if not host:
        raise UnsafeUrlError("URL hostname is missing")

    effective_port = port if port is not None else _default_port_for_scheme(scheme)
    if allowed_ports is not None:
        allowed_port_set = {int(item) for item in allowed_ports}
        if effective_port not in allowed_port_set:
            raise UnsafeUrlError(f"URL port not allowed: {effective_port}")

    if allowed_domains is not None and not is_allowed_domain(host, allowed_domains):
        raise UnsafeUrlError("URL domain is not allowed")

    netloc = _format_netloc(host, port)
    if allow_userinfo and (parsed.username is not None or parsed.password is not None):
        userinfo = parsed.username or ""
        if parsed.password is not None:
            userinfo = f"{userinfo}:{parsed.password}"
        netloc = f"{userinfo}@{netloc}"

    normalized = urlunsplit((scheme, netloc, parsed.path, parsed.query, parsed.fragment))
    return NormalizedURL(
        url=normalized,
        scheme=scheme,
        host=host,
        port=port,
        effective_port=effective_port,
        netloc=netloc,
        path=parsed.path,
        query=parsed.query,
        fragment=parsed.fragment,
    )


def _extract_embedded_ipv4(ip: ipaddress.IPv6Address) -> ipaddress.IPv4Address | None:
    if ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    if ip in _NAT64_WELL_KNOWN_NETWORK or ip in _NAT64_LOCAL_NETWORK:
        return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return None


def is_cloud_metadata_ip(raw_ip: str) -> bool:
    """Return True if ``raw_ip`` targets a known cloud metadata address or has a zone ID."""
    if not isinstance(raw_ip, str) or not raw_ip:
        return False
    if "%" in raw_ip:
        return True
    try:
        ip = ipaddress.ip_address(raw_ip)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        if any(ip in net for net in _CLOUD_METADATA_V6_NETWORKS):
            return True
        embedded = _extract_embedded_ipv4(ip)
        if embedded is not None:
            return any(embedded in net for net in _CLOUD_METADATA_V4_NETWORKS)
        return False
    return any(ip in net for net in _CLOUD_METADATA_V4_NETWORKS)


def parse_public_ip(raw_ip: str) -> str | None:
    """Return normalized IP string if ``raw_ip`` is strictly publicly routable, else None."""
    if not isinstance(raw_ip, str) or not raw_ip or "%" in raw_ip:
        return None
    try:
        ip = ipaddress.ip_address(raw_ip)
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        elif any(ip in net for net in _DISALLOWED_V6_NETWORKS):
            return None
        elif any(ip in net for net in _CLOUD_METADATA_V6_NETWORKS):
            return None
    if not ip.is_global:
        return None
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    ):
        return None
    if isinstance(ip, ipaddress.IPv4Address) and ip in _CGNAT_NETWORK:
        return None
    return str(ip)


def _ip_sort_key(ip_str: str) -> tuple[int, str]:
    parsed = ipaddress.ip_address(ip_str)
    return (0 if isinstance(parsed, ipaddress.IPv4Address) else 1, ip_str)


def _validate_resolved_public_ips(addrinfo: list[Any]) -> tuple[str, ...]:
    if not addrinfo:
        raise UnsafeUrlError("host resolution returned no addresses")
    deduped: set[str] = set()
    for entry in addrinfo:
        sockaddr = entry[4]
        raw_ip = str(sockaddr[0]) if sockaddr else ""
        public_ip = parse_public_ip(raw_ip)
        if public_ip is None:
            raise UnsafeUrlError("host resolves to a non-public IP address")
        deduped.add(public_ip)
    return tuple(sorted(deduped, key=_ip_sort_key))


def _validate_resolved_non_metadata_ips(addrinfo: list[Any]) -> tuple[str, ...]:
    if not addrinfo:
        raise UnsafeUrlError("host resolution returned no addresses")
    deduped: set[str] = set()
    for entry in addrinfo:
        sockaddr = entry[4]
        raw_ip = str(sockaddr[0]) if sockaddr else ""
        if not raw_ip or "%" in raw_ip:
            raise UnsafeUrlError("host resolves to an invalid IP address")
        if is_cloud_metadata_ip(raw_ip):
            raise UnsafeUrlError("host resolves to a cloud metadata IP address")
        try:
            normalized = str(ipaddress.ip_address(raw_ip))
        except ValueError as exc:
            raise UnsafeUrlError("host resolves to an invalid IP address") from exc
        deduped.add(normalized)
    return tuple(sorted(deduped, key=_ip_sort_key))


def resolve_public_ips(hostname: str, port: int) -> tuple[str, ...]:
    """Resolve ``hostname:port`` and fail-closed unless every record is publicly routable."""
    try:
        addrinfo = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise UnsafeUrlError(
            f"host resolution failed: {sanitize_error_message(str(exc), limit=120)}"
        ) from exc
    return _validate_resolved_public_ips(addrinfo)


async def async_resolve_public_ips(hostname: str, port: int) -> tuple[str, ...]:
    """Async counterpart to :func:`resolve_public_ips`."""
    try:
        loop = asyncio.get_running_loop()
        addrinfo = await loop.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise UnsafeUrlError(
            f"host resolution failed: {sanitize_error_message(str(exc), limit=120)}"
        ) from exc
    return _validate_resolved_public_ips(addrinfo)


def resolve_non_metadata_ips(hostname: str, port: int) -> tuple[str, ...]:
    """Resolve ``hostname:port``, allowing private/loopback IPs while blocking cloud metadata."""
    try:
        addrinfo = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise UnsafeUrlError(
            f"host resolution failed: {sanitize_error_message(str(exc), limit=120)}"
        ) from exc
    return _validate_resolved_non_metadata_ips(addrinfo)


async def async_resolve_non_metadata_ips(hostname: str, port: int) -> tuple[str, ...]:
    """Async counterpart to :func:`resolve_non_metadata_ips`."""
    try:
        loop = asyncio.get_running_loop()
        addrinfo = await loop.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise UnsafeUrlError(
            f"host resolution failed: {sanitize_error_message(str(exc), limit=120)}"
        ) from exc
    return _validate_resolved_non_metadata_ips(addrinfo)


def is_same_origin(base_url: str, candidate_url: str) -> bool:
    """Return True if ``candidate_url`` (resolved against ``base_url``) shares origin."""
    try:
        resolved = urljoin(base_url, candidate_url)
        base_norm = validate_http_url(base_url)
        cand_norm = validate_http_url(resolved)
    except UnsafeUrlError:
        return False
    return base_norm.origin == cand_norm.origin


class PinnedSyncBackend(httpcore.SyncBackend):
    """Sync network backend that connects strictly to pre-validated IP addresses."""

    def __init__(self, expected_host: str, pinned_ips: tuple[str, ...]) -> None:
        self._expected_host = expected_host.rstrip(".").lower()
        self._pinned_ips = pinned_ips

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> httpcore.NetworkStream:
        if host.rstrip(".").lower() != self._expected_host:
            raise httpcore.ConnectError("unexpected host")
        last_error: Exception | None = None
        for ip in self._pinned_ips:
            try:
                return super().connect_tcp(
                    ip,
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except httpcore.ConnectError as exc:
                last_error = exc
        raise last_error or httpcore.ConnectError("connection failed")

    def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Any = None,
    ) -> httpcore.NetworkStream:
        raise httpcore.ConnectError("unix sockets are not allowed")


class PinnedAsyncBackend(httpcore.AsyncNetworkBackend):
    """Async network backend that connects strictly to pre-validated IP addresses."""

    def __init__(
        self,
        expected_host: str,
        pinned_ips: tuple[str, ...],
        delegate: httpcore.AsyncNetworkBackend | None = None,
    ) -> None:
        self._expected_host = expected_host.rstrip(".").lower()
        self._pinned_ips = pinned_ips
        self._delegate = delegate if delegate is not None else AutoBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> httpcore.AsyncNetworkStream:
        if host.rstrip(".").lower() != self._expected_host:
            raise httpcore.ConnectError("unexpected host")
        last_error: Exception | None = None
        for ip in self._pinned_ips:
            try:
                return await self._delegate.connect_tcp(
                    ip,
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except httpcore.ConnectError as exc:
                last_error = exc
        raise last_error or httpcore.ConnectError("connection failed")

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Any = None,
    ) -> httpcore.AsyncNetworkStream:
        raise httpcore.ConnectError("unix sockets are not allowed")

    async def sleep(self, seconds: float) -> None:
        await self._delegate.sleep(seconds)


def _strip_sensitive_headers(headers: Mapping[str, str]) -> dict[str, str]:
    return {
        key: value
        for key, value in headers.items()
        if key.lower() not in SENSITIVE_CROSS_ORIGIN_HEADERS
    }


def _normalize_media_type(header_value: str) -> str:
    return header_value.split(";", 1)[0].strip().lower()


def _remaining_timeout(deadline: float, per_request_timeout: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise HttpNetworkError("request exceeded wall-clock timeout")
    return min(remaining, per_request_timeout)


def _check_content_length(response: httpx.Response, max_bytes: int) -> None:
    content_length = response.headers.get("Content-Length")
    if content_length is None:
        return
    try:
        parsed = int(content_length)
    except ValueError:
        return
    if parsed > max_bytes:
        raise ResponseTooLargeError(f"response Content-Length exceeds {max_bytes} bytes")


def _check_content_type(
    media_type: str,
    allowed_content_types: frozenset[str] | set[str] | Iterable[str] | None,
) -> None:
    if allowed_content_types is None:
        return
    normalized_allowed = {item.strip().lower() for item in allowed_content_types}
    if media_type not in normalized_allowed:
        raise UnsupportedContentTypeError(
            f"unsupported content type: {media_type or '<empty>'}"
        )


def _read_bounded_sync(response: httpx.Response, max_bytes: int) -> bytes:
    _check_content_length(response, max_bytes)
    chunks: list[bytes] = []
    total = 0
    for chunk in response.iter_bytes():
        if not chunk:
            continue
        total += len(chunk)
        if total > max_bytes:
            raise ResponseTooLargeError(f"response exceeds {max_bytes} bytes")
        chunks.append(chunk)
    return b"".join(chunks)


async def _read_bounded_async(response: httpx.Response, max_bytes: int) -> bytes:
    _check_content_length(response, max_bytes)
    chunks: list[bytes] = []
    total = 0
    async for chunk in response.aiter_bytes():
        if not chunk:
            continue
        total += len(chunk)
        if total > max_bytes:
            raise ResponseTooLargeError(f"response exceeds {max_bytes} bytes")
        chunks.append(chunk)
    return b"".join(chunks)


def _resolve_redirect_target(
    current: NormalizedURL,
    response: httpx.Response,
    *,
    allowed_schemes: Iterable[str],
    allowed_ports: Iterable[int] | None,
    allowed_domains: Iterable[str] | None,
) -> NormalizedURL:
    if not response.has_redirect_location:
        raise UnsafeRedirectError(
            f"redirect response HTTP {response.status_code} missing Location header"
        )
    location = response.headers.get("Location", "").strip()
    if not location:
        raise UnsafeRedirectError(
            f"redirect response HTTP {response.status_code} has empty Location header"
        )
    try:
        joined = urljoin(current.url, location)
        return validate_http_url(
            joined,
            allowed_schemes=allowed_schemes,
            allowed_ports=allowed_ports,
            allowed_domains=allowed_domains,
        )
    except UnsafeUrlError as exc:
        raise UnsafeRedirectError(f"unsafe redirect target: {exc}") from exc


def _build_pinned_sync_transport(
    host: str,
    pinned_ips: tuple[str, ...],
    *,
    verify: bool | ssl.SSLContext = True,
) -> httpx.HTTPTransport:
    transport = httpx.HTTPTransport(trust_env=False, verify=verify)
    transport._pool._network_backend = PinnedSyncBackend(host, pinned_ips)
    return transport


def _build_pinned_async_transport(
    host: str,
    pinned_ips: tuple[str, ...],
    *,
    verify: bool | ssl.SSLContext = True,
) -> httpx.AsyncHTTPTransport:
    transport = httpx.AsyncHTTPTransport(trust_env=False, verify=verify)
    transport._pool._network_backend = PinnedAsyncBackend(host, pinned_ips)
    return transport


def _validate_status(
    response: httpx.Response,
    expected_statuses: frozenset[int] | tuple[int, ...] | None,
    *,
    error_detail: str = "",
) -> None:
    if expected_statuses is not None:
        if response.status_code in expected_statuses:
            return
    elif 200 <= response.status_code < 300:
        return
    raise UpstreamStatusError(
        f"HTTP {response.status_code}",
        status_code=response.status_code,
        detail=error_detail,
        headers=response.headers,
    )


def fetch_untrusted_bytes(
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    allowed_schemes: Iterable[str] = DEFAULT_ALLOWED_SCHEMES,
    allowed_ports: Iterable[int] | None = DEFAULT_UNTRUSTED_PORTS,
    allowed_domains: Iterable[str] | None = None,
    allowed_content_types: Iterable[str] | None = None,
    expected_statuses: tuple[int, ...] | frozenset[int] | None = None,
    max_redirects: int = DEFAULT_MAX_REDIRECTS,
    max_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    wall_timeout: float = DEFAULT_WALL_TIMEOUT_SECONDS,
    verify: bool | ssl.SSLContext = True,
) -> HttpResponse:
    """Profile 1 (sync): fetch an untrusted public HTTP(S) URL with pinned DNS and caps."""
    current = validate_http_url(
        url,
        allowed_schemes=allowed_schemes,
        allowed_ports=allowed_ports,
        allowed_domains=allowed_domains,
    )
    req_headers = dict(headers) if headers else {}
    deadline = time.monotonic() + wall_timeout

    for hop in range(max_redirects + 1):
        pinned_ips = resolve_public_ips(current.host, current.effective_port)
        hop_timeout = _remaining_timeout(deadline, timeout)
        transport = _build_pinned_sync_transport(current.host, pinned_ips, verify=verify)
        try:
            with httpx.Client(
                follow_redirects=False,
                timeout=hop_timeout,
                trust_env=False,
                transport=transport,
            ) as client:
                with client.stream("GET", current.url, headers=req_headers) as response:
                    if 300 <= response.status_code < 400:
                        if hop >= max_redirects:
                            raise UnsafeRedirectError("too many redirects")
                        next_url = _resolve_redirect_target(
                            current,
                            response,
                            allowed_schemes=allowed_schemes,
                            allowed_ports=allowed_ports,
                            allowed_domains=allowed_domains,
                        )
                        if next_url.origin != current.origin:
                            req_headers = _strip_sensitive_headers(req_headers)
                        current = next_url
                        continue
                    _validate_status(response, expected_statuses)
                    media_type = _normalize_media_type(response.headers.get("Content-Type", ""))
                    _check_content_type(media_type, allowed_content_types)
                    body = _read_bounded_sync(response, max_bytes)
                    return HttpResponse(
                        url=current.url,
                        status_code=response.status_code,
                        headers=dict(response.headers),
                        media_type=media_type,
                        body=body,
                    )
        except SafeHttpError:
            raise
        except httpx.HTTPError as exc:
            raise HttpNetworkError(
                f"network error fetching {sanitize_url(current.url)}: "
                f"{sanitize_error_message(str(exc))}"
            ) from exc

    raise UnsafeRedirectError("too many redirects")


async def afetch_untrusted_bytes(
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    allowed_schemes: Iterable[str] = DEFAULT_ALLOWED_SCHEMES,
    allowed_ports: Iterable[int] | None = DEFAULT_UNTRUSTED_PORTS,
    allowed_domains: Iterable[str] | None = None,
    allowed_content_types: Iterable[str] | None = None,
    expected_statuses: tuple[int, ...] | frozenset[int] | None = None,
    max_redirects: int = DEFAULT_MAX_REDIRECTS,
    max_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    wall_timeout: float = DEFAULT_WALL_TIMEOUT_SECONDS,
    verify: bool | ssl.SSLContext = True,
) -> HttpResponse:
    """Profile 1 (async): fetch an untrusted public HTTP(S) URL with pinned DNS and caps."""
    current = validate_http_url(
        url,
        allowed_schemes=allowed_schemes,
        allowed_ports=allowed_ports,
        allowed_domains=allowed_domains,
    )
    req_headers = dict(headers) if headers else {}
    try:
        async with asyncio.timeout(wall_timeout):
            deadline = time.monotonic() + wall_timeout
            for hop in range(max_redirects + 1):
                pinned_ips = await async_resolve_public_ips(current.host, current.effective_port)
                hop_timeout = _remaining_timeout(deadline, timeout)
                transport = _build_pinned_async_transport(current.host, pinned_ips, verify=verify)
                try:
                    async with httpx.AsyncClient(
                        follow_redirects=False,
                        timeout=hop_timeout,
                        trust_env=False,
                        transport=transport,
                    ) as client:
                        async with client.stream("GET", current.url, headers=req_headers) as resp:
                            if 300 <= resp.status_code < 400:
                                if hop >= max_redirects:
                                    raise UnsafeRedirectError("too many redirects")
                                next_url = _resolve_redirect_target(
                                    current,
                                    resp,
                                    allowed_schemes=allowed_schemes,
                                    allowed_ports=allowed_ports,
                                    allowed_domains=allowed_domains,
                                )
                                if next_url.origin != current.origin:
                                    req_headers = _strip_sensitive_headers(req_headers)
                                current = next_url
                                continue
                            _validate_status(resp, expected_statuses)
                            media_type = _normalize_media_type(
                                resp.headers.get("Content-Type", "")
                            )
                            _check_content_type(media_type, allowed_content_types)
                            body = await _read_bounded_async(resp, max_bytes)
                            return HttpResponse(
                                url=current.url,
                                status_code=resp.status_code,
                                headers=dict(resp.headers),
                                media_type=media_type,
                                body=body,
                            )
                except SafeHttpError:
                    raise
                except httpx.HTTPError as exc:
                    raise HttpNetworkError(
                        f"network error fetching {sanitize_url(current.url)}: "
                        f"{sanitize_error_message(str(exc))}"
                    ) from exc
    except TimeoutError as exc:
        raise HttpNetworkError("request exceeded wall-clock timeout") from exc

    raise UnsafeRedirectError("too many redirects")


def validate_proxy_url(proxy: str) -> NormalizedURL:
    """Validate an explicit proxy URL and ensure it does not target cloud metadata."""
    normalized = validate_http_url(
        proxy,
        allowed_schemes=DEFAULT_PROXY_SCHEMES,
        allow_userinfo=True,
    )
    if is_cloud_metadata_ip(normalized.host):
        raise UnsafeUrlError("proxy host targets cloud metadata IP address")
    return normalized


def _validate_upstream_and_proxy_sync(
    url: str,
    proxy: str | None,
) -> tuple[NormalizedURL, tuple[str, ...] | None]:
    target = validate_http_url(url, allowed_schemes=DEFAULT_ALLOWED_SCHEMES)
    if is_cloud_metadata_ip(target.host):
        raise UnsafeUrlError("target host targets cloud metadata IP address")
    if proxy:
        proxy_norm = validate_proxy_url(proxy)
        resolve_non_metadata_ips(proxy_norm.host, proxy_norm.effective_port)
        return target, None
    pinned_ips = resolve_non_metadata_ips(target.host, target.effective_port)
    return target, pinned_ips


async def _validate_upstream_and_proxy_async(
    url: str,
    proxy: str | None,
) -> tuple[NormalizedURL, tuple[str, ...] | None]:
    target = validate_http_url(url, allowed_schemes=DEFAULT_ALLOWED_SCHEMES)
    if is_cloud_metadata_ip(target.host):
        raise UnsafeUrlError("target host targets cloud metadata IP address")
    if proxy:
        proxy_norm = validate_proxy_url(proxy)
        await async_resolve_non_metadata_ips(proxy_norm.host, proxy_norm.effective_port)
        return target, None
    pinned_ips = await async_resolve_non_metadata_ips(target.host, target.effective_port)
    return target, pinned_ips


def _build_upstream_error_detail_sync(response: httpx.Response, limit: int = 2048) -> str:
    chunks: list[bytes] = []
    total = 0
    for chunk in response.iter_bytes():
        if not chunk:
            continue
        remaining = limit - total
        if remaining <= 0:
            break
        chunks.append(chunk[:remaining])
        total += len(chunks[-1])
        if total >= limit:
            break
    return b"".join(chunks).decode("utf-8", errors="replace")


async def _build_upstream_error_detail_async(response: httpx.Response, limit: int = 2048) -> str:
    chunks: list[bytes] = []
    total = 0
    async for chunk in response.aiter_bytes():
        if not chunk:
            continue
        remaining = limit - total
        if remaining <= 0:
            break
        chunks.append(chunk[:remaining])
        total += len(chunks[-1])
        if total >= limit:
            break
    return b"".join(chunks).decode("utf-8", errors="replace")


def request_upstream_bytes(
    method: str,
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    params: Mapping[str, Any] | None = None,
    content: bytes | None = None,
    json_body: Any = None,
    proxy: str | None = None,
    trust_env: bool = False,
    max_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    wall_timeout: float | None = None,
    verify: bool | ssl.SSLContext = True,
    expected_statuses: tuple[int, ...] | frozenset[int] | None = None,
) -> HttpResponse:
    """Profile 2 (sync): request a configured upstream API with metadata blocking and caps."""
    target, pinned_ips = _validate_upstream_and_proxy_sync(url, proxy)
    effective_wall = wall_timeout if wall_timeout is not None else max(timeout, 1.0)
    deadline = time.monotonic() + effective_wall
    client_kwargs: dict[str, Any] = {
        "follow_redirects": False,
        "timeout": _remaining_timeout(deadline, timeout),
        "trust_env": trust_env,
    }
    if proxy:
        client_kwargs["proxy"] = proxy
        client_kwargs["verify"] = verify
    elif trust_env:
        client_kwargs["verify"] = verify
    else:
        assert pinned_ips is not None
        client_kwargs["transport"] = _build_pinned_sync_transport(
            target.host, pinned_ips, verify=verify
        )

    req_kwargs: dict[str, Any] = {"headers": dict(headers) if headers else None}
    if params is not None:
        req_kwargs["params"] = params
    if content is not None:
        req_kwargs["content"] = content
    elif json_body is not None:
        req_kwargs["json"] = json_body

    try:
        with httpx.Client(**client_kwargs) as client:
            with client.stream(method.upper(), target.url, **req_kwargs) as response:
                if 300 <= response.status_code < 400:
                    raise UnsafeRedirectError(
                        f"upstream redirect HTTP {response.status_code} is not allowed"
                    )
                if not (
                    response.status_code in expected_statuses
                    if expected_statuses is not None
                    else 200 <= response.status_code < 300
                ):
                    detail = _build_upstream_error_detail_sync(response)
                    _validate_status(response, expected_statuses, error_detail=detail)
                body = _read_bounded_sync(response, max_bytes)
                media_type = _normalize_media_type(response.headers.get("Content-Type", ""))
                return HttpResponse(
                    url=target.url,
                    status_code=response.status_code,
                    headers=dict(response.headers),
                    media_type=media_type,
                    body=body,
                )
    except SafeHttpError:
        raise
    except httpx.HTTPError as exc:
        raise HttpNetworkError(
            f"upstream network error for {sanitize_url(target.url)}: "
            f"{sanitize_error_message(str(exc))}"
        ) from exc


async def arequest_upstream_bytes(
    method: str,
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    params: Mapping[str, Any] | None = None,
    content: bytes | None = None,
    json_body: Any = None,
    proxy: str | None = None,
    trust_env: bool = False,
    max_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    wall_timeout: float | None = None,
    verify: bool | ssl.SSLContext = True,
    expected_statuses: tuple[int, ...] | frozenset[int] | None = None,
) -> HttpResponse:
    """Profile 2 (async): request a configured upstream API with metadata blocking and caps."""
    target, pinned_ips = await _validate_upstream_and_proxy_async(url, proxy)
    effective_wall = wall_timeout if wall_timeout is not None else max(timeout, 1.0)
    client_kwargs: dict[str, Any] = {
        "follow_redirects": False,
        "timeout": timeout,
        "trust_env": trust_env,
    }
    if proxy:
        client_kwargs["proxy"] = proxy
        client_kwargs["verify"] = verify
    elif trust_env:
        client_kwargs["verify"] = verify
    else:
        assert pinned_ips is not None
        client_kwargs["transport"] = _build_pinned_async_transport(
            target.host, pinned_ips, verify=verify
        )

    req_kwargs: dict[str, Any] = {"headers": dict(headers) if headers else None}
    if params is not None:
        req_kwargs["params"] = params
    if content is not None:
        req_kwargs["content"] = content
    elif json_body is not None:
        req_kwargs["json"] = json_body

    try:
        async with asyncio.timeout(effective_wall):
            async with httpx.AsyncClient(**client_kwargs) as client:
                async with client.stream(method.upper(), target.url, **req_kwargs) as response:
                    if 300 <= response.status_code < 400:
                        raise UnsafeRedirectError(
                            f"upstream redirect HTTP {response.status_code} is not allowed"
                        )
                    if not (
                        response.status_code in expected_statuses
                        if expected_statuses is not None
                        else 200 <= response.status_code < 300
                    ):
                        detail = await _build_upstream_error_detail_async(response)
                        _validate_status(response, expected_statuses, error_detail=detail)
                    body = await _read_bounded_async(response, max_bytes)
                    media_type = _normalize_media_type(response.headers.get("Content-Type", ""))
                    return HttpResponse(
                        url=target.url,
                        status_code=response.status_code,
                        headers=dict(response.headers),
                        media_type=media_type,
                        body=body,
                    )
    except TimeoutError as exc:
        raise HttpNetworkError("upstream request exceeded wall-clock timeout") from exc
    except SafeHttpError:
        raise
    except httpx.HTTPError as exc:
        raise HttpNetworkError(
            f"upstream network error for {sanitize_url(target.url)}: "
            f"{sanitize_error_message(str(exc))}"
        ) from exc


def request_upstream_json(
    method: str,
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    params: Mapping[str, Any] | None = None,
    content: bytes | None = None,
    json_body: Any = None,
    proxy: str | None = None,
    trust_env: bool = False,
    max_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    wall_timeout: float | None = None,
    verify: bool | ssl.SSLContext = True,
) -> Any:
    """Profile 2 (sync) convenience wrapper returning parsed JSON."""
    response = request_upstream_bytes(
        method,
        url,
        headers=headers,
        params=params,
        content=content,
        json_body=json_body,
        proxy=proxy,
        trust_env=trust_env,
        max_bytes=max_bytes,
        timeout=timeout,
        wall_timeout=wall_timeout,
        verify=verify,
    )
    return response.json()


async def arequest_upstream_json(
    method: str,
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    params: Mapping[str, Any] | None = None,
    content: bytes | None = None,
    json_body: Any = None,
    proxy: str | None = None,
    trust_env: bool = False,
    max_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    wall_timeout: float | None = None,
    verify: bool | ssl.SSLContext = True,
) -> Any:
    """Profile 2 (async) convenience wrapper returning parsed JSON."""
    response = await arequest_upstream_bytes(
        method,
        url,
        headers=headers,
        params=params,
        content=content,
        json_body=json_body,
        proxy=proxy,
        trust_env=trust_env,
        max_bytes=max_bytes,
        timeout=timeout,
        wall_timeout=wall_timeout,
        verify=verify,
    )
    return response.json()


__all__ = [
    "DEFAULT_ALLOWED_SCHEMES",
    "DEFAULT_MAX_REDIRECTS",
    "DEFAULT_MAX_RESPONSE_BYTES",
    "DEFAULT_PROXY_SCHEMES",
    "DEFAULT_TIMEOUT_SECONDS",
    "DEFAULT_UNTRUSTED_PORTS",
    "DEFAULT_WALL_TIMEOUT_SECONDS",
    "HttpNetworkError",
    "HttpResponse",
    "NormalizedURL",
    "PinnedAsyncBackend",
    "PinnedSyncBackend",
    "ResponseTooLargeError",
    "SENSITIVE_CROSS_ORIGIN_HEADERS",
    "SafeHttpError",
    "UnsafeRedirectError",
    "UnsafeUrlError",
    "UnsupportedContentTypeError",
    "UpstreamStatusError",
    "afetch_untrusted_bytes",
    "arequest_upstream_bytes",
    "arequest_upstream_json",
    "async_resolve_non_metadata_ips",
    "async_resolve_public_ips",
    "fetch_untrusted_bytes",
    "is_allowed_domain",
    "is_cloud_metadata_ip",
    "is_same_origin",
    "parse_public_ip",
    "request_upstream_bytes",
    "request_upstream_json",
    "resolve_non_metadata_ips",
    "resolve_public_ips",
    "validate_http_url",
    "validate_proxy_url",
]
