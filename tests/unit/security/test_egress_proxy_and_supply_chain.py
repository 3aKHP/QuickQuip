"""Regression tests for explicit egress proxy mode, Squid entrypoint, Compose, and CI pinning."""
from __future__ import annotations

import os
from pathlib import Path
import re
import stat
import subprocess
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import yaml

from quickquip.common.http_client import (
    HttpResponse,
    ResponseTooLargeError,
    UnsafeRedirectError,
    UnsafeUrlError,
    afetch_untrusted_bytes,
    fetch_untrusted_bytes,
    get_egress_proxy_url,
    host_matches_no_proxy,
)
from quickquip.llm.config import MCPServerConfig
from quickquip.llm.mcp.modern_session import ModernHttpSession
from quickquip.llm.mcp.transport import (
    SseTransport,
    StreamableHttpTransport,
    _validate_mcp_http_url,
    build_mcp_http_client_kwargs,
)
from quickquip.llm.mcp.types import MCPError
from quickquip.search.web_search import SearXNGSearchClient, SearXNGSearchError
from quickquip.tieba.crawler import TiebaCrawler, _build_playwright_proxy
from quickquip.tieba.errors import TiebaServiceError

REPO_ROOT = Path(__file__).resolve().parents[3]


class TestEgressProxyUrlAndNoProxy:
    def test_get_egress_proxy_url_unset_or_valid(self, monkeypatch):
        monkeypatch.delenv("QUICKQUIP_EGRESS_PROXY", raising=False)
        assert get_egress_proxy_url() is None

        monkeypatch.setenv("QUICKQUIP_EGRESS_PROXY", "  http://egress-proxy:3128  ")
        assert get_egress_proxy_url() == "http://egress-proxy:3128"

        monkeypatch.setenv("QUICKQUIP_EGRESS_PROXY", "https://egress-proxy.internal:3129")
        assert get_egress_proxy_url() == "https://egress-proxy.internal:3129"

    @pytest.mark.parametrize(
        "bad_proxy",
        [
            "socks5://egress-proxy:1080",
            "ftp://egress-proxy:21",
            "http://169.254.169.254:80",
            "http://100.100.100.200:80",
            "http://metadata.google.internal:80",
            "http://[::ffff:169.254.169.254]:80",
            "not-a-url",
        ],
    )
    def test_get_egress_proxy_url_rejects_invalid_or_metadata(self, monkeypatch, bad_proxy: str):
        monkeypatch.setenv("QUICKQUIP_EGRESS_PROXY", bad_proxy)
        with pytest.raises(UnsafeUrlError):
            get_egress_proxy_url()

    @pytest.mark.parametrize(
        ("no_proxy", "host", "port", "expected"),
        [
            ("localhost,127.0.0.1,::1,searxng", "searxng", 8080, True),
            ("localhost,127.0.0.1,::1,searxng", "evilsearxng", 8080, False),
            ("localhost,127.0.0.1,::1,searxng", "::1", 8080, True),
            ("localhost,127.0.0.1,::1,searxng", "127.0.0.1", 5104, True),
            ("example.com", "sub.example.com", 443, True),
            (".example.com", "example.com", 443, True),
            (".example.com", "a.b.example.com", 443, True),
            ("searxng:8080", "searxng", 8080, True),
            ("searxng:8080", "searxng", 9090, False),
            ("10.0.0.0/8", "10.1.2.3", 80, True),
            ("10.0.0.0/8", "93.184.216.34", 80, False),
            ("*", "anything.example", 443, True),
            ("", "searxng", 8080, False),
        ],
    )
    def test_host_matches_no_proxy(
        self, monkeypatch, no_proxy: str, host: str, port: int, expected: bool
    ):
        monkeypatch.setenv("NO_PROXY", no_proxy)
        monkeypatch.delenv("no_proxy", raising=False)
        assert host_matches_no_proxy(host, port) is expected

    def test_whitespace_no_proxy_falls_back_to_lowercase(self, monkeypatch):
        monkeypatch.setenv("NO_PROXY", "   ")
        monkeypatch.setenv("no_proxy", "searxng")
        assert host_matches_no_proxy("searxng", 8080) is True


class TestFetchUntrustedWithEgressProxy:
    def test_sync_fetch_routes_via_proxy_and_ignores_no_proxy(self, monkeypatch):
        monkeypatch.setenv("QUICKQUIP_EGRESS_PROXY", "http://egress-proxy:3128")
        monkeypatch.setenv("NO_PROXY", "*")

        seen_kwargs: list[dict] = []
        real_client = httpx.Client

        def fake_client(**kw):
            seen_kwargs.append(dict(kw))
            return real_client(
                transport=httpx.MockTransport(
                    lambda req: httpx.Response(
                        200,
                        headers={"content-type": "image/png"},
                        content=b"\x89PNG\r\n\x1a\n",
                        request=req,
                    )
                )
            )

        monkeypatch.setattr(httpx, "Client", fake_client)
        monkeypatch.setattr(
            "quickquip.common.http_client.resolve_public_ips",
            lambda *a, **kw: (_ for _ in ()).throw(AssertionError("must not resolve locally")),
        )

        resp = fetch_untrusted_bytes(
            "https://cdn.example.com/a.png",
            allowed_domains=("example.com",),
        )
        assert resp.status_code == 200
        assert seen_kwargs[0]["proxy"] == "http://egress-proxy:3128"
        assert seen_kwargs[0]["trust_env"] is False
        assert "transport" not in seen_kwargs[0]

    def test_sync_fetch_blocks_literal_private_ip_and_redirect_cap_with_proxy(self, monkeypatch):
        monkeypatch.setenv("QUICKQUIP_EGRESS_PROXY", "http://egress-proxy:3128")

        for bad_url in (
            "http://127.0.0.1/secret",
            "http://169.254.169.254/latest/meta-data/",
            "http://10.0.0.1/internal",
            "http://metadata.google.internal/computeMetadata/v1/",
            "http://evil.other/a.png",
        ):
            with pytest.raises(UnsafeUrlError):
                fetch_untrusted_bytes(
                    bad_url,
                    allowed_domains=(
                        "example.com",
                        "127.0.0.1",
                        "10.0.0.1",
                        "169.254.169.254",
                        "metadata.google.internal",
                    ),
                )

        real_client = httpx.Client
        monkeypatch.setattr(
            httpx,
            "Client",
            lambda **kw: real_client(
                transport=httpx.MockTransport(
                    lambda req: httpx.Response(
                        302, headers={"Location": "https://cdn.example.com/next"}, request=req
                    )
                )
            ),
        )
        with pytest.raises(UnsafeRedirectError, match="too many redirects"):
            fetch_untrusted_bytes("https://cdn.example.com/start", max_redirects=1)

        monkeypatch.setattr(
            httpx,
            "Client",
            lambda **kw: real_client(
                transport=httpx.MockTransport(
                    lambda req: httpx.Response(200, content=b"x" * 64, request=req)
                )
            ),
        )
        with pytest.raises(ResponseTooLargeError):
            fetch_untrusted_bytes("https://cdn.example.com/big", max_bytes=16)

    async def test_async_fetch_routes_via_proxy_without_local_dns(self, monkeypatch):
        monkeypatch.setenv("QUICKQUIP_EGRESS_PROXY", "http://egress-proxy:3128")
        seen_kwargs: list[dict] = []
        real_async = httpx.AsyncClient

        def fake_async(**kw):
            seen_kwargs.append(dict(kw))
            return real_async(
                transport=httpx.MockTransport(
                    lambda req: httpx.Response(
                        200, headers={"content-type": "text/plain"}, content=b"ok", request=req
                    )
                )
            )

        monkeypatch.setattr(httpx, "AsyncClient", fake_async)
        monkeypatch.setattr(
            "quickquip.common.http_client.async_resolve_public_ips",
            AsyncMock(side_effect=AssertionError("must not resolve locally")),
        )

        resp = await afetch_untrusted_bytes("https://cdn.example.com/ok")
        assert resp.body == b"ok"
        assert seen_kwargs[0]["proxy"] == "http://egress-proxy:3128"
        assert seen_kwargs[0]["trust_env"] is False
        assert "transport" not in seen_kwargs[0]

    async def test_async_fetch_blocks_literal_ip_redirect_cap_and_strips_cross_origin_headers(
        self, monkeypatch
    ):
        monkeypatch.setenv("QUICKQUIP_EGRESS_PROXY", "http://egress-proxy:3128")
        for bad_url in (
            "http://127.0.0.1/secret",
            "http://169.254.169.254/latest/meta-data/",
            "http://[::1]/secret",
        ):
            with pytest.raises(UnsafeUrlError):
                await afetch_untrusted_bytes(bad_url)

        seen_headers: list[dict[str, str]] = []
        real_async = httpx.AsyncClient

        def handler(req: httpx.Request) -> httpx.Response:
            seen_headers.append(dict(req.headers))
            if req.url.host == "a.example.com":
                return httpx.Response(
                    302, headers={"Location": "https://b.example.com/final"}, request=req
                )
            return httpx.Response(200, content=b"done", request=req)

        monkeypatch.setattr(
            httpx,
            "AsyncClient",
            lambda **kw: real_async(transport=httpx.MockTransport(handler)),
        )
        resp = await afetch_untrusted_bytes(
            "https://a.example.com/start",
            headers={"Authorization": "Bearer secret", "X-Api-Key": "k", "User-Agent": "qq"},
        )
        assert resp.body == b"done"
        assert "authorization" in {k.lower() for k in seen_headers[0]}
        assert "authorization" not in {k.lower() for k in seen_headers[1]}
        assert "x-api-key" not in {k.lower() for k in seen_headers[1]}
        assert seen_headers[1].get("user-agent") == "qq"

        monkeypatch.setattr(
            httpx,
            "AsyncClient",
            lambda **kw: real_async(
                transport=httpx.MockTransport(
                    lambda req: httpx.Response(
                        302, headers={"Location": "https://a.example.com/loop"}, request=req
                    )
                )
            ),
        )
        with pytest.raises(UnsafeRedirectError, match="too many redirects"):
            await afetch_untrusted_bytes("https://a.example.com/start", max_redirects=1)

    def test_sync_fetch_uses_pinned_backend_when_egress_proxy_unset(self, monkeypatch):
        monkeypatch.delenv("QUICKQUIP_EGRESS_PROXY", raising=False)
        resolved = []

        def fake_resolve(host, port):
            resolved.append((host, port))
            raise UnsafeUrlError("stop-after-resolve")

        monkeypatch.setattr("quickquip.common.http_client.resolve_public_ips", fake_resolve)
        with pytest.raises(UnsafeUrlError, match="stop-after-resolve"):
            fetch_untrusted_bytes("https://cdn.example.com/a.png")
        assert resolved == [("cdn.example.com", 443)]


class TestWebSearchEgressProxy:
    async def test_searxng_uses_proxy_and_respects_no_proxy(self, monkeypatch):
        captured: list[dict] = []

        async def fake_request(method, url, **kwargs):
            captured.append(kwargs)
            return HttpResponse(
                url=url,
                status_code=200,
                headers={"content-type": "application/json"},
                media_type="application/json",
                body=b'{"query": "q", "results": []}',
            )

        monkeypatch.setattr("quickquip.search.web_search.arequest_upstream_bytes", fake_request)
        monkeypatch.setenv("QUICKQUIP_EGRESS_PROXY", "http://egress-proxy:3128")
        monkeypatch.setenv("NO_PROXY", "localhost,127.0.0.1,::1,searxng")

        await SearXNGSearchClient(instance_url="https://search.external.test").search("q")
        assert captured[-1]["trust_env"] is True
        assert captured[-1]["proxy"] == "http://egress-proxy:3128"

        await SearXNGSearchClient(instance_url="http://searxng:8080").search("q")
        assert captured[-1]["trust_env"] is False
        assert "proxy" not in captured[-1]

    async def test_searxng_rejects_invalid_egress_proxy(self, monkeypatch):
        monkeypatch.setenv("QUICKQUIP_EGRESS_PROXY", "http://169.254.169.254:80")
        with pytest.raises(SearXNGSearchError, match="代理配置"):
            await SearXNGSearchClient(instance_url="https://search.external.test").search("q")


class TestMcpEgressProxyValidation:
    async def test_skips_local_dns_when_proxied_and_checks_when_bypassed(self, monkeypatch):
        resolver = AsyncMock(return_value=("10.0.0.2",))
        monkeypatch.setattr("quickquip.llm.mcp.transport.async_resolve_non_metadata_ips", resolver)
        monkeypatch.setenv("QUICKQUIP_EGRESS_PROXY", "http://egress-proxy:3128")
        monkeypatch.setenv("NO_PROXY", "localhost,mcp-internal")

        assert (
            await _validate_mcp_http_url("ext", "https://mcp.example.com/sse")
            == "https://mcp.example.com/sse"
        )
        resolver.assert_not_awaited()

        with pytest.raises(MCPError):
            await _validate_mcp_http_url("meta", "http://169.254.169.254/latest")

        await _validate_mcp_http_url("int", "http://mcp-internal:8080/sse")
        resolver.assert_awaited_once_with("mcp-internal", 8080)

        resolver.reset_mock()
        monkeypatch.delenv("QUICKQUIP_EGRESS_PROXY", raising=False)
        await _validate_mcp_http_url("direct", "https://mcp.example.com/sse")
        resolver.assert_awaited_once_with("mcp.example.com", 443)

    async def test_all_mcp_http_transports_apply_proxy_and_disable_trust_env(self, monkeypatch):
        monkeypatch.setenv("QUICKQUIP_EGRESS_PROXY", "http://egress-proxy:3128")
        monkeypatch.setenv("NO_PROXY", "mcp-internal,10.0.0.0/8")

        ext_kwargs = build_mcp_http_client_kwargs("https://mcp.example.com/sse")
        assert ext_kwargs["trust_env"] is False
        assert ext_kwargs["proxy"] == "http://egress-proxy:3128"

        cidr_kwargs = build_mcp_http_client_kwargs("http://10.1.2.3:8080/mcp")
        assert cidr_kwargs["trust_env"] is False
        assert "proxy" not in cidr_kwargs

        seen: list[dict] = []
        real_async = httpx.AsyncClient

        def fake_async(**kw):
            seen.append(dict(kw))
            return real_async(
                transport=httpx.MockTransport(
                    lambda req: httpx.Response(
                        200,
                        headers={"content-type": "text/event-stream"},
                        content=b"event: endpoint\ndata: /messages\n\n",
                        request=req,
                    )
                )
            )

        monkeypatch.setattr(httpx, "AsyncClient", fake_async)

        streamable = StreamableHttpTransport(
            MCPServerConfig(id="st", transport="http", url="https://mcp.example.com/mcp")
        )
        await streamable.start()
        await streamable.aclose()

        modern = ModernHttpSession(
            MCPServerConfig(id="md", transport="http", url="https://mcp.example.com/mcp")
        )
        await modern.start()
        await modern.aclose()

        sse = SseTransport(
            MCPServerConfig(id="ss", transport="sse", url="https://mcp.example.com/sse")
        )
        await sse.start()
        await sse.aclose()

        assert len(seen) == 3
        for kwargs in seen:
            assert kwargs["trust_env"] is False
            assert kwargs["proxy"] == "http://egress-proxy:3128"


class TestTiebaPlaywrightProxy:
    def test_build_playwright_proxy(self, monkeypatch):
        for k in (
            "QUICKQUIP_EGRESS_PROXY",
            "HTTPS_PROXY",
            "https_proxy",
            "HTTP_PROXY",
            "http_proxy",
            "NO_PROXY",
            "no_proxy",
        ):
            monkeypatch.delenv(k, raising=False)
        assert _build_playwright_proxy() is None

        monkeypatch.setenv("QUICKQUIP_EGRESS_PROXY", "http://egress-proxy:3128")
        monkeypatch.setenv("NO_PROXY", "localhost,searxng")
        assert _build_playwright_proxy() == {
            "server": "http://egress-proxy:3128",
            "bypass": "localhost,searxng",
        }

        monkeypatch.delenv("QUICKQUIP_EGRESS_PROXY")
        monkeypatch.setenv("HTTPS_PROXY", "http://fallback-proxy:3128")
        assert _build_playwright_proxy() == {
            "server": "http://fallback-proxy:3128",
            "bypass": "localhost,searxng",
        }

        monkeypatch.setenv("QUICKQUIP_EGRESS_PROXY", "http://169.254.169.254:80")
        with pytest.raises(TiebaServiceError):
            _build_playwright_proxy()

    def test_build_playwright_proxy_userinfo_and_socks5h(self, monkeypatch):
        for k in (
            "QUICKQUIP_EGRESS_PROXY",
            "HTTPS_PROXY",
            "https_proxy",
            "HTTP_PROXY",
            "http_proxy",
            "NO_PROXY",
            "no_proxy",
        ):
            monkeypatch.delenv(k, raising=False)

        monkeypatch.setenv("HTTPS_PROXY", "http://alice:p%40ss@proxy.example:3128")
        assert _build_playwright_proxy() == {
            "server": "http://proxy.example:3128",
            "username": "alice",
            "password": "p@ss",
        }

        monkeypatch.setenv("HTTPS_PROXY", "socks5h://proxy.example:1080")
        assert _build_playwright_proxy() == {"server": "socks5://proxy.example:1080"}

        monkeypatch.setenv("HTTPS_PROXY", "socks5h://alice:secret@proxy.example:1080")
        with pytest.raises(TiebaServiceError, match="SOCKS5"):
            _build_playwright_proxy()

    async def test_interactive_login_passes_proxy_to_playwright(self, tmp_path: Path, monkeypatch):
        from plugins.tieba_service import TiebaConfig

        monkeypatch.setenv("QUICKQUIP_EGRESS_PROXY", "http://egress-proxy:3128")
        monkeypatch.setenv("NO_PROXY", "localhost")
        config = TiebaConfig(
            enabled=True,
            sync_interval_seconds=900,
            max_pool_size=10,
            recent_sent_limit=5,
            detail_fetch_limit=1,
            random_avoid_recent=1,
            prefer_image_threads=False,
            browser_headless=False,
            browser_channel="",
            profile_dir=tmp_path / "p",
            crawler_profile_dir=tmp_path / "cp",
            state_path=tmp_path / "state.json",
            store_path=tmp_path / "pool.db",
            forum_keyword="测试",
            forum_keywords=("测试",),
        )
        crawler = TiebaCrawler(config)
        captured: dict = {}
        mock_ctx = AsyncMock()
        mock_ctx.pages = [AsyncMock()]
        mock_ctx.close = AsyncMock()
        mock_ctx.storage_state = AsyncMock()

        def fake_launch(**kwargs):
            captured.update(kwargs)
            return mock_ctx

        mock_pw = MagicMock()
        mock_pw.chromium.launch_persistent_context = AsyncMock(side_effect=fake_launch)

        class FakeAsyncPwCtx:
            async def __aenter__(self):
                return mock_pw

            async def __aexit__(self, *args):
                return False

        monkeypatch.setattr("quickquip.tieba.crawler.async_playwright", FakeAsyncPwCtx)
        monkeypatch.setattr(crawler, "goto", AsyncMock())
        monkeypatch.setattr(crawler, "ensure_accessible_page", AsyncMock())
        monkeypatch.setattr("builtins.input", lambda *args: "")

        await crawler.interactive_login("测试")
        assert captured["proxy"] == {
            "server": "http://egress-proxy:3128",
            "bypass": "localhost",
        }

    async def test_collect_threads_passes_proxy_to_playwright(self, tmp_path: Path, monkeypatch):
        from plugins.tieba_service import TiebaConfig

        monkeypatch.setenv("QUICKQUIP_EGRESS_PROXY", "http://egress-proxy:3128")
        monkeypatch.setenv("NO_PROXY", "localhost,searxng")
        config = TiebaConfig(
            enabled=True,
            sync_interval_seconds=900,
            max_pool_size=10,
            recent_sent_limit=5,
            detail_fetch_limit=1,
            random_avoid_recent=1,
            prefer_image_threads=False,
            browser_headless=True,
            browser_channel="",
            profile_dir=tmp_path / "p",
            crawler_profile_dir=tmp_path / "cp",
            state_path=tmp_path / "state.json",
            store_path=tmp_path / "pool.db",
            forum_keyword="测试",
            forum_keywords=("测试",),
        )
        crawler = TiebaCrawler(config)
        captured: dict = {}
        mock_ctx = AsyncMock()
        mock_ctx.pages = []
        mock_ctx.new_page = AsyncMock(return_value=AsyncMock())

        def fake_launch(**kwargs):
            captured.update(kwargs)
            return mock_ctx

        mock_pw = MagicMock()
        mock_pw.chromium.launch_persistent_context = AsyncMock(side_effect=fake_launch)
        mock_pw.stop = AsyncMock()

        class FakeAsyncPw:
            async def start(self):
                return mock_pw

        monkeypatch.setattr("quickquip.tieba.crawler.async_playwright", FakeAsyncPw)
        monkeypatch.setattr(
            crawler,
            "load_forum_feed_data",
            AsyncMock(return_value={"page_data": {"feed_list": []}}),
        )
        with pytest.raises(TiebaServiceError):
            await crawler.collect_threads("测试")
        assert captured["proxy"] == {
            "server": "http://egress-proxy:3128",
            "bypass": "localhost,searxng",
        }


class TestEgressProxyEntrypoint:
    def _run_entrypoint(self, tmp_path: Path, raw_targets: str) -> subprocess.CompletedProcess:
        fake_bin = tmp_path / "bin"
        fake_bin.mkdir(exist_ok=True)
        stub = fake_bin / "squid"
        stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
        output = tmp_path / "squid.conf"
        env = os.environ.copy()
        env.update(
            {
                "PATH": f"{fake_bin}:{env['PATH']}",
                "EGRESS_TEMPLATE_PATH": str(REPO_ROOT / "docker/egress-proxy/squid.conf.template"),
                "EGRESS_CONFIG_PATH": str(output),
                "EGRESS_ALLOW_INTERNAL_TARGETS": raw_targets,
            }
        )
        return subprocess.run(
            ["sh", str(REPO_ROOT / "docker/egress-proxy/entrypoint.sh")],
            env=env,
            capture_output=True,
            text=True,
        )

    def test_renders_valid_internal_allow_rules_before_deny_private(self, tmp_path: Path):
        res = self._run_entrypoint(tmp_path, "searxng:8080, 172.20.0.5:443, my_svc:9000")
        assert res.returncode == 0, res.stderr
        rendered = (tmp_path / "squid.conf").read_text(encoding="utf-8")
        assert "acl allow_internal_host_0 dstdomain searxng" in rendered
        assert "acl allow_internal_port_0 port 8080" in rendered
        assert "http_access allow localnet allow_internal_host_0 allow_internal_port_0" in rendered
        assert "acl allow_internal_dom_1 dstdomain -n 172.20.0.5" in rendered
        assert "acl allow_internal_host_1 dst 172.20.0.5/32" in rendered
        assert (
            "http_access allow localnet allow_internal_dom_1 allow_internal_host_1 "
            "allow_internal_port_1"
        ) in rendered
        assert "acl allow_internal_host_2 dstdomain my_svc" in rendered
        assert rendered.index("http_access deny deny_metadata_ip") < rendered.index(
            "allow_internal_host_0"
        )
        assert rendered.index("http_access deny deny_metadata_host") < rendered.index(
            "allow_internal_host_0"
        )
        assert rendered.index("allow_internal_host_0") < rendered.index(
            "http_access deny !Safe_ports"
        )
        assert rendered.index("allow_internal_host_0") < rendered.index(
            "http_access deny deny_private"
        )

    @pytest.mark.parametrize(
        "bad_targets",
        [
            "searxng:8080\nhttp_access allow all",
            "*.internal:8080",
            "searxng.:8080",
            "searxng:0",
            "searxng:080",
            "searxng:65536",
            "searxng:8080,,other:443",
            "bad host:8080",
            "searxng:8080;id",
            "169.254.169.254:80",
            "100.100.100.200:80",
            "999.0.0.1:80",
            "metadata.google.internal:80",
            "METADATA.GOOG:80",
            "instance-data:80",
            "instance-data.ec2.internal:80",
        ],
    )
    def test_rejects_invalid_or_malicious_targets(self, tmp_path: Path, bad_targets: str):
        res = self._run_entrypoint(tmp_path, bad_targets)
        assert res.returncode != 0


class TestWorkflowsAndCompose:
    def test_all_workflows_valid_and_pinned_to_sha(self):
        sha_re = re.compile(r"^[0-9a-f]{40}$")
        for path in sorted((REPO_ROOT / ".github/workflows").glob("*.yml")):
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
            assert isinstance(data, dict), path.name
            assert isinstance(data.get("permissions"), dict), f"{path.name}: missing permissions"
            assert data["permissions"].get("contents") == "read", path.name
            for job in (data.get("jobs") or {}).values():
                for step in job.get("steps") or []:
                    uses = step.get("uses")
                    if not uses or uses.startswith("./"):
                        continue
                    _, _, ref = uses.partition("@")
                    assert sha_re.fullmatch(ref), f"{path.name}: unpinned action {uses}"

    @pytest.mark.parametrize(
        "rel_path", ["docker-compose.example.yml", "prod.example/docker-compose.yml"]
    )
    def test_compose_templates_hardened(self, rel_path: str):
        data = yaml.safe_load((REPO_ROOT / rel_path).read_text(encoding="utf-8"))
        services = data["services"]
        assert data["networks"]["app-internal"]["internal"] is True
        assert services["egress-proxy"]["read_only"] is True
        assert services["egress-proxy"]["cap_drop"] == ["ALL"]
        assert services["env-agent"]["network_mode"] == "none"
        assert "control.sock" in str(services["env-agent"]["healthcheck"]["test"])
        assert "quickquip-environment-write/control.sock" in str(
            services["env-agent"]["healthcheck"]["test"]
        )
        for svc_name in ("quickquip", "web-admin"):
            svc = services[svc_name]
            assert svc["cap_drop"] == ["ALL"]
            assert "no-new-privileges:true" in svc["security_opt"]
            assert svc["stop_grace_period"] == "35s"
            assert "10001" in svc["user"]
        assert services["quickquip"]["environment"]["WEB_ADMIN_PASSWORD"] == ""
        assert services["quickquip"]["networks"] == ["app-internal"]
        if rel_path == "prod.example/docker-compose.yml":
            assert "args" not in (services["quickquip"].get("build") or {})
            assert "searxng" not in services["quickquip"]["environment"]["NO_PROXY"]
            assert "searxng" not in services["web-admin"]["environment"]["NO_PROXY"]

    def test_deploy_manifest_includes_egress_proxy(self):
        entries = (REPO_ROOT / "scripts/deploy/deploy-manifest.txt").read_text(
            encoding="utf-8"
        ).splitlines()
        assert "docker/egress-proxy" in entries
