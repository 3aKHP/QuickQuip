"""/ops/api/tieba/imgproxy SSRF/XSS/size/MIME hardening tests."""
from __future__ import annotations

import socket
from contextlib import contextmanager

import httpx
import pytest
from fastapi import HTTPException

from quickquip.app.web.routes import tieba
from quickquip.common import http_client

_PNG_MAGIC = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
_JPEG_MAGIC = b"\xff\xd8\xff\xe0" + b"\x00" * 16
_GIF_MAGIC = b"GIF89a" + b"\x00" * 16
_WEBP_MAGIC = b"RIFF\x10\x00\x00\x00WEBP" + b"\x00" * 8
_BMP_MAGIC = b"BM" + b"\x00" * 16
_AVIF_MAGIC = b"\x00\x00\x00\x18ftypavif" + b"\x00" * 12

_PUBLIC_ADDRINFO = [
    (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("110.242.68.66", 443))
]


class _FakeResponse:
    def __init__(
        self,
        *,
        status_code: int = 200,
        headers: dict[str, str] | None = None,
        chunks: list[bytes] | None = None,
    ):
        self.status_code = status_code
        self.headers = httpx.Headers(headers or {})
        self._chunks = chunks if chunks is not None else [_PNG_MAGIC]

    @property
    def has_redirect_location(self) -> bool:
        return "location" in self.headers

    def iter_bytes(self):
        yield from self._chunks

    def iter_raw(self, chunk_size=None):
        yield from self._chunks


def _install_fake_client(monkeypatch, response: _FakeResponse | Exception, captured: dict):
    class _FakeClient:
        def __init__(self, **kwargs):
            captured["client_kwargs"] = kwargs

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        @contextmanager
        def stream(self, method: str, url: str, headers=None):
            captured["method"] = method
            captured["url"] = url
            captured["headers"] = headers
            if isinstance(response, Exception):
                raise response
            yield response

    monkeypatch.setattr(http_client.httpx, "Client", _FakeClient)


@pytest.fixture
def public_dns(monkeypatch):
    monkeypatch.setattr(http_client.socket, "getaddrinfo", lambda *args, **kwargs: _PUBLIC_ADDRINFO)


@pytest.mark.parametrize(
    "url",
    [
        "https://baidu.com/pic.png",
        "https://imgsrc.baidu.com/forum/pic/item/a.png",
        "https://imgsrc.baidu.com./forum/pic/item/a.png",
        "http://tiebapic.baidu.com:80/a.png",
        "https://a.bdimg.com:443/a.png",
        "https://ss0.bdstatic.com/a.png",
        "https://bucket.bcebos.com/a.png",
    ],
)
def test_proxy_image_allows_listed_domains_and_sets_sandbox_headers(
    monkeypatch, public_dns, url
):
    captured: dict = {}
    _install_fake_client(
        monkeypatch,
        _FakeResponse(headers={"Content-Type": "IMAGE/PNG; charset=utf-8"}, chunks=[_PNG_MAGIC]),
        captured,
    )

    resp = tieba.proxy_image(url=url)

    assert resp.status_code == 200
    assert resp.body == _PNG_MAGIC
    assert resp.media_type == "image/png"
    assert resp.headers["content-security-policy"] == "default-src 'none'; sandbox"
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers["content-disposition"] == "inline"
    assert captured["client_kwargs"]["follow_redirects"] is False
    assert captured["client_kwargs"]["trust_env"] is False
    assert 0 < captured["client_kwargs"]["timeout"] <= 10.0
    if "imgsrc.baidu.com." in url:
        assert captured["url"] == "https://imgsrc.baidu.com/forum/pic/item/a.png"
    backend = captured["client_kwargs"]["transport"]._pool._network_backend
    assert isinstance(backend, http_client.PinnedSyncBackend)
    assert backend._pinned_ips == ("110.242.68.66",)


@pytest.mark.parametrize(
    "url",
    [
        "https://evilbaidu.com/a.png",
        "https://baidu.com.evil.com/a.png",
        "https://user@baidu.com/a.png",
        "https://user:pass@imgsrc.baidu.com/a.png",
        "ftp://imgsrc.baidu.com/a.png",
        "file:///etc/passwd",
        "javascript:alert(1)",
        "https://imgsrc.baidu.com:8080/a.png",
        "https://imgsrc.baidu.com:abc/a.png",
        "https://imgsrc.baidu.com/a.png\r\nX-Test: 1",
        "https://imgsrc.baidu.com/a b.png",
        "https://evil.com\\@imgsrc.baidu.com/a.png",
        "https://127.0.0.1/a.png",
        "https://169.254.169.254/latest/meta-data/",
        "https://[::1]/a.png",
    ],
)
def test_proxy_image_rejects_disallowed_urls(monkeypatch, url):
    called = False

    def _fail_getaddrinfo(*args, **kwargs):
        nonlocal called
        called = True
        return _PUBLIC_ADDRINFO

    monkeypatch.setattr(http_client.socket, "getaddrinfo", _fail_getaddrinfo)
    with pytest.raises(HTTPException) as exc:
        tieba.proxy_image(url=url)
    assert exc.value.status_code == 422
    assert called is False


@pytest.mark.parametrize(
    "addrinfo",
    [
        [],
        [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))],
        [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", 443))],
        [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("172.16.0.1", 443))],
        [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.1.10", 443))],
        [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 443))],
        [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("100.64.0.1", 443))],
        [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("0.0.0.0", 443))],
        [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("224.0.0.1", 443))],
        [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("240.0.0.1", 443))],
        [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::1", 443, 0, 0))],
        [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::ffff:127.0.0.1", 443, 0, 0))],
        [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::ffff:169.254.169.254", 443, 0, 0))],
        [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("fe80::1", 443, 0, 0))],
        [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("fc00::1", 443, 0, 0))],
        [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("110.242.68.66", 443)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.1", 443)),
        ],
    ],
)
def test_proxy_image_rejects_non_public_dns_results(monkeypatch, addrinfo):
    monkeypatch.setattr(http_client.socket, "getaddrinfo", lambda *args, **kwargs: addrinfo)
    with pytest.raises(HTTPException) as exc:
        tieba.proxy_image(url="https://imgsrc.baidu.com/a.png")
    assert exc.value.status_code == 422


def test_proxy_image_fails_closed_on_dns_error(monkeypatch):
    def _raise(*args, **kwargs):
        raise socket.gaierror("name not resolved")

    monkeypatch.setattr(http_client.socket, "getaddrinfo", _raise)
    with pytest.raises(HTTPException) as exc:
        tieba.proxy_image(url="https://imgsrc.baidu.com/a.png")
    assert exc.value.status_code == 422


@pytest.mark.parametrize("status_code", [301, 302, 303, 307, 308])
def test_proxy_image_rejects_redirects(monkeypatch, public_dns, status_code):
    captured: dict = {}
    _install_fake_client(
        monkeypatch,
        _FakeResponse(status_code=status_code, headers={"Location": "http://127.0.0.1/secret"}),
        captured,
    )
    with pytest.raises(HTTPException) as exc:
        tieba.proxy_image(url="https://imgsrc.baidu.com/a.png")
    assert exc.value.status_code == 422


@pytest.mark.parametrize(
    "content_type",
    [
        "",
        "image/svg+xml",
        "text/html; charset=utf-8",
        "application/xhtml+xml",
        "application/javascript",
        "application/octet-stream",
    ],
)
def test_proxy_image_rejects_non_bitmap_content_types(monkeypatch, public_dns, content_type):
    captured: dict = {}
    _install_fake_client(
        monkeypatch,
        _FakeResponse(headers={"Content-Type": content_type}, chunks=[_PNG_MAGIC]),
        captured,
    )
    with pytest.raises(HTTPException) as exc:
        tieba.proxy_image(url="https://imgsrc.baidu.com/a.png")
    assert exc.value.status_code == 415


@pytest.mark.parametrize(
    "payload",
    [
        b"<html><body>xss</body></html>",
        b"<!DOCTYPE html><script>alert(1)</script>",
        b"   <svg xmlns='http://www.w3.org/2000/svg'></svg>",
        b"<?xml version='1.0'?><svg/>",
        b"<script>alert(1)</script>",
        b"not actually a png",
    ],
)
def test_proxy_image_rejects_spoofed_image_payload(monkeypatch, public_dns, payload):
    captured: dict = {}
    _install_fake_client(
        monkeypatch,
        _FakeResponse(headers={"Content-Type": "image/png"}, chunks=[payload]),
        captured,
    )
    with pytest.raises(HTTPException) as exc:
        tieba.proxy_image(url="https://imgsrc.baidu.com/a.png")
    assert exc.value.status_code == 415


@pytest.mark.parametrize(
    "content_type, payload",
    [
        ("image/jpeg", _JPEG_MAGIC),
        ("image/jpg", _JPEG_MAGIC),
        ("image/png", _PNG_MAGIC),
        ("image/gif", _GIF_MAGIC),
        ("image/webp", _WEBP_MAGIC),
        ("image/bmp", _BMP_MAGIC),
        ("image/avif", _AVIF_MAGIC),
    ],
)
def test_proxy_image_accepts_valid_bitmap_magic(monkeypatch, public_dns, content_type, payload):
    captured: dict = {}
    _install_fake_client(
        monkeypatch,
        _FakeResponse(headers={"Content-Type": content_type}, chunks=[payload]),
        captured,
    )
    resp = tieba.proxy_image(url="https://imgsrc.baidu.com/a.img")
    assert resp.status_code == 200
    assert resp.media_type == content_type
    assert resp.body == payload


def test_proxy_image_enforces_5mib_cap(monkeypatch, public_dns):
    exact = _PNG_MAGIC + b"\x00" * (tieba._MAX_IMAGE_BYTES - len(_PNG_MAGIC))
    captured: dict = {}
    _install_fake_client(
        monkeypatch,
        _FakeResponse(headers={"Content-Type": "image/png"}, chunks=[exact]),
        captured,
    )
    resp = tieba.proxy_image(url="https://imgsrc.baidu.com/exact.png")
    assert resp.status_code == 200
    assert len(resp.body) == tieba._MAX_IMAGE_BYTES

    _install_fake_client(
        monkeypatch,
        _FakeResponse(headers={"Content-Type": "image/png"}, chunks=[exact, b"\x00"]),
        captured,
    )
    with pytest.raises(HTTPException) as exc:
        tieba.proxy_image(url="https://imgsrc.baidu.com/too-big.png")
    assert exc.value.status_code == 413

    _install_fake_client(
        monkeypatch,
        _FakeResponse(
            headers={
                "Content-Type": "image/png",
                "Content-Length": str(tieba._MAX_IMAGE_BYTES + 1),
            },
            chunks=[_PNG_MAGIC],
        ),
        captured,
    )
    with pytest.raises(HTTPException) as exc:
        tieba.proxy_image(url="https://imgsrc.baidu.com/header-too-big.png")
    assert exc.value.status_code == 413


def test_proxy_image_handles_empty_status_and_network_errors(monkeypatch, public_dns):
    captured: dict = {}
    _install_fake_client(
        monkeypatch,
        _FakeResponse(headers={"Content-Type": "image/png"}, chunks=[]),
        captured,
    )
    with pytest.raises(HTTPException) as exc:
        tieba.proxy_image(url="https://imgsrc.baidu.com/empty.png")
    assert exc.value.status_code == 502

    _install_fake_client(
        monkeypatch,
        _FakeResponse(status_code=404, headers={"Content-Type": "image/png"}),
        captured,
    )
    with pytest.raises(HTTPException) as exc:
        tieba.proxy_image(url="https://imgsrc.baidu.com/missing.png")
    assert exc.value.status_code == 502

    _install_fake_client(monkeypatch, httpx.ConnectError("boom"), captured)
    with pytest.raises(HTTPException) as exc:
        tieba.proxy_image(url="https://imgsrc.baidu.com/err.png")
    assert exc.value.status_code == 502


def test_pinned_dns_backend_connects_to_pinned_ip_and_checks_host(monkeypatch):
    import httpcore

    calls: list[tuple[str, int]] = []

    def _fake_connect(self, host, port, timeout=None, local_address=None, socket_options=None):
        calls.append((host, port))
        return object()

    monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", _fake_connect)
    backend = http_client.PinnedSyncBackend("imgsrc.baidu.com", ("110.242.68.66",))
    backend.connect_tcp("imgsrc.baidu.com.", 443)
    assert calls == [("110.242.68.66", 443)]

    with pytest.raises(httpcore.ConnectError):
        backend.connect_tcp("evil.example", 443)


def test_proxy_image_accepts_avif_compatible_brands_and_rejects_mp4(monkeypatch, public_dns):
    captured: dict = {}
    miaf_avif = b"\x00\x00\x00\x18ftypmiaf\x00\x00\x00\x00mif1avif"
    _install_fake_client(
        monkeypatch,
        _FakeResponse(headers={"Content-Type": "image/avif"}, chunks=[miaf_avif]),
        captured,
    )
    resp = tieba.proxy_image(url="https://imgsrc.baidu.com/a.avif")
    assert resp.status_code == 200
    assert resp.media_type == "image/avif"

    mp4_only = b"\x00\x00\x00\x18ftypmp41\x00\x00\x00\x00isommp41"
    _install_fake_client(
        monkeypatch,
        _FakeResponse(headers={"Content-Type": "image/avif"}, chunks=[mp4_only]),
        captured,
    )
    with pytest.raises(HTTPException) as exc:
        tieba.proxy_image(url="https://imgsrc.baidu.com/fake.avif")
    assert exc.value.status_code == 415


def test_proxy_image_unwraps_public_ipv4_mapped_ipv6_for_pinning(monkeypatch):
    monkeypatch.setattr(
        http_client.socket,
        "getaddrinfo",
        lambda *args, **kwargs: [
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::ffff:110.242.68.66", 443, 0, 0))
        ],
    )
    normalized = http_client.validate_http_url(
        "https://imgsrc.baidu.com./pic.png",
        allowed_ports=(80, 443),
        allowed_domains=tieba._ALLOWED_IMAGE_DOMAINS,
    )
    pinned_ips = http_client.resolve_public_ips(normalized.host, normalized.effective_port)
    assert normalized.url == "https://imgsrc.baidu.com/pic.png"
    assert normalized.host == "imgsrc.baidu.com"
    assert pinned_ips == ("110.242.68.66",)
