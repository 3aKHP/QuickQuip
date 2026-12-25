"""Unit tests for quickquip.common.http_client."""
from __future__ import annotations

import asyncio
import socket
from unittest.mock import AsyncMock

import httpcore
import httpx
import pytest

from quickquip.common.http_client import (
    HttpNetworkError,
    PinnedAsyncBackend,
    PinnedSyncBackend,
    ResponseTooLargeError,
    UnsafeRedirectError,
    UnsafeUrlError,
    UnsupportedContentTypeError,
    UpstreamStatusError,
    afetch_untrusted_bytes,
    arequest_upstream_bytes,
    arequest_upstream_json,
    async_resolve_non_metadata_ips,
    async_resolve_public_ips,
    fetch_untrusted_bytes,
    is_cloud_metadata_ip,
    is_same_origin,
    parse_public_ip,
    request_upstream_bytes,
    request_upstream_json,
    resolve_non_metadata_ips,
    resolve_public_ips,
    validate_http_url,
    validate_proxy_url,
)


@pytest.mark.parametrize(
    "url",
    [
        "",
        "file:///etc/passwd",
        "ftp://example.com/file",
        "http://example.com/\r\nInjected: 1",
        "http://example.com/\x00foo",
        "http://example.com/\x7ffoo",
        "http://example.com/\x85foo",
        "http://example.com/has space",
        "http://example.com\\@evil.test",
        "http://user:pass@example.com/",
        "http://example.com:notaport/",
        "http://example.com:99999/",
        "http://example.com:0/",
        "http:///",
        "http://[fe80::1%eth0]/",
    ],
)
def test_validate_http_url_rejects_unsafe_inputs(url: str):
    with pytest.raises(UnsafeUrlError):
        validate_http_url(url)


def test_validate_http_url_normalizes_host_and_port():
    parsed = validate_http_url("HTTPS://Example.COM./path?a=1#frag")
    assert parsed.scheme == "https"
    assert parsed.host == "example.com"
    assert parsed.port is None
    assert parsed.effective_port == 443
    assert parsed.origin == ("https", "example.com", 443)
    assert parsed.url == "https://example.com/path?a=1#frag"


def test_validate_http_url_enforces_ports_and_domains():
    with pytest.raises(UnsafeUrlError):
        validate_http_url("https://example.com:8443/x", allowed_ports=(80, 443))
    with pytest.raises(UnsafeUrlError):
        validate_http_url("https://evil.test/x", allowed_domains=("example.com",))
    parsed = validate_http_url(
        "https://sub.example.com/x",
        allowed_ports=(80, 443),
        allowed_domains=("example.com",),
    )
    assert parsed.host == "sub.example.com"


def test_validate_proxy_url_allows_socks_and_userinfo_and_blocks_metadata():
    parsed = validate_proxy_url("socks5://user:pass@127.0.0.1:1080")
    assert parsed.scheme == "socks5"
    assert parsed.host == "127.0.0.1"
    assert parsed.effective_port == 1080
    with pytest.raises(UnsafeUrlError):
        validate_proxy_url("http://169.254.169.254:80")
    with pytest.raises(UnsafeUrlError):
        validate_proxy_url("http://[::ffff:169.254.169.254]:80")


@pytest.mark.parametrize(
    ("raw_ip", "expected"),
    [
        ("169.254.169.254", True),
        ("169.254.170.2", True),
        ("100.100.100.200", True),
        ("fd00:ec2::254", True),
        ("::ffff:169.254.169.254", True),
        ("::ffff:100.100.100.200", True),
        ("64:ff9b::169.254.169.254", True),
        ("64:ff9b:1::100.100.100.200", True),
        ("fe80::1%eth0", True),
        ("127.0.0.1", False),
        ("10.0.0.1", False),
        ("192.168.1.1", False),
        ("93.184.216.34", False),
    ],
)
def test_is_cloud_metadata_ip(raw_ip: str, expected: bool):
    assert is_cloud_metadata_ip(raw_ip) is expected


@pytest.mark.parametrize(
    ("raw_ip", "expected"),
    [
        ("93.184.216.34", "93.184.216.34"),
        ("::ffff:93.184.216.34", "93.184.216.34"),
        ("127.0.0.1", None),
        ("10.0.0.1", None),
        ("169.254.169.254", None),
        ("100.64.0.1", None),
        ("100.100.100.200", None),
        ("224.0.0.1", None),
        ("ff02::1", None),
        ("fe80::1%eth0", None),
        ("64:ff9b::93.184.216.34", None),
        ("64:ff9b:1::93.184.216.34", None),
        ("2002:5db8:d822::1", None),
        ("2001:0000:4136:e378:8000:63bf:3fff:fdd2", None),
        ("::ffff:0:93.184.216.34", None),
        ("100::1", None),
        ("fd00:ec2::254", None),
        ("0.0.0.0", None),
    ],
)
def test_parse_public_ip(raw_ip: str, expected: str | None):
    assert parse_public_ip(raw_ip) == expected


def test_resolve_public_ips_fail_closed_on_dual_records(monkeypatch):
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *a, **kw: [
            (
                socket.AF_INET6,
                socket.SOCK_STREAM,
                6,
                "",
                ("2606:2800:220:1:248:1893:25c8:1946", 443, 0, 0),
            ),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443)),
        ],
    )
    ips = resolve_public_ips("example.com", 443)
    assert ips == ("93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946")

    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *a, **kw: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443)),
        ],
    )
    with pytest.raises(UnsafeUrlError):
        resolve_public_ips("dual.example", 443)


def test_resolve_non_metadata_ips_allows_private_and_blocks_metadata(monkeypatch):
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 11434))],
    )
    assert resolve_non_metadata_ips("localhost", 11434) == ("127.0.0.1",)

    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *a, **kw: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", 80)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 80)),
        ],
    )
    with pytest.raises(UnsafeUrlError):
        resolve_non_metadata_ips("evil.internal", 80)


async def test_async_resolvers(monkeypatch):
    monkeypatch.setattr(
        asyncio.get_running_loop(),
        "getaddrinfo",
        AsyncMock(
            return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
        ),
    )
    assert await async_resolve_public_ips("example.com", 443) == ("93.184.216.34",)
    assert await async_resolve_non_metadata_ips("example.com", 443) == ("93.184.216.34",)


def test_is_same_origin():
    assert is_same_origin("https://mcp.example:443/sse", "/messages?session=1") is True
    assert is_same_origin("https://mcp.example/sse", "https://mcp.example/other") is True
    assert is_same_origin("https://mcp.example/sse", "http://mcp.example/other") is False
    assert is_same_origin("https://mcp.example/sse", "https://evil.example/other") is False
    assert is_same_origin("https://mcp.example/sse", "https://mcp.example:8443/other") is False
    assert is_same_origin("https://mcp.example/sse", "javascript:alert(1)") is False


def test_pinned_sync_backend_failover_and_host_check(monkeypatch):
    attempts: list[str] = []

    def fake_connect(self, host, port, timeout=None, local_address=None, socket_options=None):
        attempts.append(host)
        if host == "1.1.1.1":
            raise httpcore.ConnectError("first failed")
        return object()

    monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", fake_connect)
    backend = PinnedSyncBackend("example.com", ("1.1.1.1", "93.184.216.34"))
    assert backend.connect_tcp("Example.COM.", 443) is not None
    assert attempts == ["1.1.1.1", "93.184.216.34"]
    with pytest.raises(httpcore.ConnectError):
        backend.connect_tcp("evil.example", 443)
    with pytest.raises(httpcore.ConnectError):
        backend.connect_unix_socket("/var/run/docker.sock")


async def test_pinned_async_backend_failover_and_host_check():
    attempts: list[str] = []

    class FakeDelegate(httpcore.AsyncNetworkBackend):
        async def connect_tcp(
            self, host, port, timeout=None, local_address=None, socket_options=None
        ):
            attempts.append(host)
            if host == "1.1.1.1":
                raise httpcore.ConnectError("first failed")
            return object()  # type: ignore[return-value]

        async def connect_unix_socket(self, path, timeout=None, socket_options=None):
            raise AssertionError("should not delegate unix socket")

        async def sleep(self, seconds):
            return None

    backend = PinnedAsyncBackend(
        "example.com", ("1.1.1.1", "93.184.216.34"), delegate=FakeDelegate()
    )
    assert await backend.connect_tcp("Example.COM.", 443) is not None
    assert attempts == ["1.1.1.1", "93.184.216.34"]
    with pytest.raises(httpcore.ConnectError):
        await backend.connect_tcp("evil.example", 443)
    with pytest.raises(httpcore.ConnectError):
        await backend.connect_unix_socket("/var/run/docker.sock")


def test_fetch_untrusted_bytes_headerless_redirect_and_cross_origin_strip(monkeypatch):
    seen: list[httpx.Request] = []
    monkeypatch.setattr(
        "quickquip.common.http_client.resolve_public_ips",
        lambda host, port: ("93.184.216.34",),
    )

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.host == "a.example":
            return httpx.Response(302, headers={"Location": "https://b.example/final"})
        return httpx.Response(200, headers={"Content-Type": "text/plain"}, content=b"ok")

    original = httpx.Client
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kw: original(
            transport=httpx.MockTransport(handler),
            **{k: v for k, v in kw.items() if k != "transport"},
        ),
    )

    resp = fetch_untrusted_bytes(
        "https://a.example/start",
        headers={
            "Authorization": "Bearer secret",
            "Cookie": "sid=1",
            "Proxy-Authorization": "Basic abc",
            "X-API-Key": "k",
            "User-Agent": "QuickQuip/1.0",
        },
    )
    assert resp.body == b"ok"
    assert len(seen) == 2
    assert "authorization" not in seen[1].headers
    assert "cookie" not in seen[1].headers
    assert "proxy-authorization" not in seen[1].headers
    assert "x-api-key" not in seen[1].headers
    assert seen[1].headers["user-agent"] == "QuickQuip/1.0"

    # Headerless 3xx must raise UnsafeRedirectError instead of KeyError.
    def headerless(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302)

    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kw: original(
            transport=httpx.MockTransport(headerless),
            **{k: v for k, v in kw.items() if k != "transport"},
        ),
    )
    with pytest.raises(UnsafeRedirectError):
        fetch_untrusted_bytes("https://a.example/start")


def test_fetch_untrusted_bytes_size_and_content_type_and_status(monkeypatch):
    monkeypatch.setattr(
        "quickquip.common.http_client.resolve_public_ips",
        lambda host, port: ("93.184.216.34",),
    )
    original = httpx.Client

    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kw: original(
            transport=httpx.MockTransport(
                lambda r: httpx.Response(
                    200, headers={"Content-Type": "text/html"}, content=b"<html/>"
                )
            ),
            **{k: v for k, v in kw.items() if k != "transport"},
        ),
    )
    with pytest.raises(UnsupportedContentTypeError):
        fetch_untrusted_bytes("https://a.example/x", allowed_content_types=("image/png",))

    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kw: original(
            transport=httpx.MockTransport(
                lambda r: httpx.Response(
                    200, headers={"Content-Type": "image/png"}, content=b"x" * 20
                )
            ),
            **{k: v for k, v in kw.items() if k != "transport"},
        ),
    )
    with pytest.raises(ResponseTooLargeError):
        fetch_untrusted_bytes("https://a.example/x", max_bytes=10)

    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kw: original(
            transport=httpx.MockTransport(lambda r: httpx.Response(500, text="boom")),
            **{k: v for k, v in kw.items() if k != "transport"},
        ),
    )
    with pytest.raises(UpstreamStatusError) as exc_info:
        fetch_untrusted_bytes("https://a.example/x")
    assert exc_info.value.status_code == 500


async def test_afetch_untrusted_bytes_enforces_redirects_and_network_errors(monkeypatch):
    monkeypatch.setattr(
        "quickquip.common.http_client.async_resolve_public_ips",
        AsyncMock(return_value=("93.184.216.34",)),
    )
    original = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: original(
            transport=httpx.MockTransport(
                lambda r: httpx.Response(302, headers={"Location": "https://a.example/next"})
            ),
            **{k: v for k, v in kw.items() if k != "transport"},
        ),
    )
    with pytest.raises(UnsafeRedirectError):
        await afetch_untrusted_bytes("https://a.example/start", max_redirects=1)

    def fail(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: original(
            transport=httpx.MockTransport(fail),
            **{k: v for k, v in kw.items() if k != "transport"},
        ),
    )
    with pytest.raises(HttpNetworkError):
        await afetch_untrusted_bytes("https://a.example/start")


def test_request_upstream_json_blocks_metadata_and_redirects(monkeypatch):
    with pytest.raises(UnsafeUrlError):
        request_upstream_json("GET", "http://169.254.169.254/latest/meta-data/")
    with pytest.raises(UnsafeUrlError):
        request_upstream_json("GET", "file:///etc/passwd")

    monkeypatch.setattr(
        "quickquip.common.http_client.resolve_non_metadata_ips",
        lambda host, port: ("127.0.0.1",),
    )
    original = httpx.Client
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kw: original(
            transport=httpx.MockTransport(
                lambda r: httpx.Response(200, json={"ok": True})
            ),
            **{k: v for k, v in kw.items() if k != "transport"},
        ),
    )
    assert request_upstream_json("GET", "http://127.0.0.1:8080/health") == {"ok": True}

    monkeypatch.setattr(
        "quickquip.common.http_client.resolve_non_metadata_ips",
        lambda host, port: ("127.0.0.1",),
    )
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kw: original(
            transport=httpx.MockTransport(
                lambda r: httpx.Response(302, headers={"Location": "http://169.254.169.254/"})
            ),
            **{k: v for k, v in kw.items() if k != "transport"},
        ),
    )
    with pytest.raises(UnsafeRedirectError):
        request_upstream_bytes("GET", "http://127.0.0.1:8080/redir")


async def test_arequest_upstream_json_allows_private_and_caps_bytes(monkeypatch):
    monkeypatch.setattr(
        "quickquip.common.http_client.async_resolve_non_metadata_ips",
        AsyncMock(return_value=("127.0.0.1",)),
    )
    original = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: original(
            transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"hello": "world"})),
            **{k: v for k, v in kw.items() if k != "transport"},
        ),
    )
    assert await arequest_upstream_json("GET", "http://127.0.0.1:11434/api/tags") == {
        "hello": "world"
    }
    with pytest.raises(ResponseTooLargeError):
        await arequest_upstream_bytes("GET", "http://127.0.0.1:11434/api/tags", max_bytes=4)
