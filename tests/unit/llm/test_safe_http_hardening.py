"""Focused regression tests for safe HTTP hardening across LLM, MCP, and adapters."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from quickquip.adapters.nonebot.command_parts._content import (
    MAX_DRAW_REFERENCE_IMAGES,
    _extract_image_urls,
    _resolve_message_content,
)
from quickquip.chat.config import _BUILTIN_RATE_LIMIT_RULES
from quickquip.common.http_client import UpstreamStatusError
from quickquip.generation.config import _validate_base_url
from quickquip.llm.config import MCPServerConfig, ProviderConfig
from quickquip.llm.config_document import ConfigError, empty_document, validate_document
from quickquip.llm.config_runtime import ConfigRuntimeWorker
from quickquip.llm.mcp.modern_session import ModernHttpSession
from quickquip.llm.mcp.transport import (
    SseTransport,
    StdioTransport,
    StreamableHttpTransport,
    _MAX_INBOX_SIZE,
    _MAX_STDIO_CONTENT_LENGTH,
    _iter_sse_events,
)
from quickquip.llm.mcp.types import MCP_FAILURE_AUTH, MCPError
from quickquip.llm.message_segments import render_segment_leaf
from quickquip.llm.provider.base import BaseProviderClient, LLMProviderError
from quickquip.llm.provider import trace as trace_module
from quickquip.llm.provider_health import probe_provider
from quickquip.tieba.config import is_allowed_tieba_image_url


def _minimal_llm_doc() -> dict:
    doc = empty_document()
    doc["providers"] = [{
        "id": "main",
        "protocol": "openai",
        "base_url": "https://api.openai.com/v1",
        "api_key_env": "OPENAI_API_KEY",
        "default_model": "gpt-test",
        "models": [{"model": "gpt-test"}],
    }]
    return doc


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("base_url", "file:///etc/passwd"),
        ("base_url", "http://169.254.169.254/latest"),
        ("base_url", "http://[::ffff:169.254.169.254]/v1"),
        ("base_url", "https://api.openai.com/v1\r\nX-Evil: 1"),
        ("fallback_urls", ["ftp://example.com/v1"]),
        ("proxy", "http://169.254.169.254:80"),
        ("proxy", "ftp://proxy.local:21"),
    ],
)
def test_config_document_rejects_unsafe_provider_urls(field: str, value):
    doc = _minimal_llm_doc()
    doc["providers"][0][field] = value
    with pytest.raises(ConfigError):
        validate_document(doc, check_skills_filesystem=False)


def test_config_document_accepts_socks_proxy_and_local_ollama():
    doc = _minimal_llm_doc()
    doc["providers"][0]["base_url"] = "http://127.0.0.1:11434/v1"
    doc["providers"][0]["proxy"] = "socks5h://127.0.0.1:1080"
    validated = validate_document(doc, check_skills_filesystem=False)
    assert validated["providers"][0]["base_url"] == "http://127.0.0.1:11434/v1"


@pytest.mark.parametrize("bad_url", ["file:///etc/passwd", "http://169.254.169.254/mcp"])
def test_config_document_rejects_unsafe_mcp_url(bad_url: str):
    doc = _minimal_llm_doc()
    doc["settings"]["mcp"] = {
        "enabled": True,
        "servers": [{"id": "s1", "transport": "http", "url": bad_url}],
    }
    with pytest.raises(ConfigError):
        validate_document(doc, check_skills_filesystem=False)


async def test_probe_provider_blocks_cloud_metadata(monkeypatch):
    monkeypatch.setenv("TEST_KEY", "k")
    provider = ProviderConfig(
        id="meta",
        protocol="openai",
        base_url="http://169.254.169.254/v1",
        api_key_env="TEST_KEY",
        default_model="m",
        models=["m"],
    )
    res = await probe_provider(provider)
    assert res.status == "error"
    assert "metadata" in res.error.lower()


async def test_draft_probe_keeps_trace_in_memory_and_sanitizes_errors(
    llm_service, monkeypatch, tmp_path
):
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic")
    persistent = trace_module.LLMTraceStore(tmp_path / "persistent-trace.db")
    monkeypatch.setattr(trace_module, "trace_store", persistent)
    monkeypatch.setattr("quickquip.llm.provider.trace_store", persistent)

    original = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: original(
            transport=httpx.MockTransport(
                lambda r: httpx.Response(500, text="SECRET_RAW_UPSTREAM_BODY_12345", request=r)
            ),
            **{k: v for k, v in kw.items() if k != "transport"},
        ),
    )
    monkeypatch.setattr(
        "quickquip.llm.provider_health.async_resolve_non_metadata_ips",
        AsyncMock(return_value=("127.0.0.1",)),
    )
    service = llm_service.config_service
    queued = service.probe(
        "draft", "openai-main", "gpt-test", "draft-fail-once",
        payload={"user_prompt": "hi", "stream": False, "max_output_tokens": 16},
    )
    await ConfigRuntimeWorker(service, llm_service).tick()
    task = service.tasks.get(queued["id"])
    assert task["status"] == "failed"
    assert "SECRET_RAW_UPSTREAM_BODY_12345" not in str(task["error"])
    assert persistent.count_calls() == 0
    await llm_service.shutdown()


def test_sse_transport_endpoint_same_origin_and_locked():
    transport = SseTransport(MCPServerConfig(id="s", transport="sse", url="https://mcp.example/sse"))
    transport._set_endpoint("https://evil.example/post")
    assert transport._post_url is None
    assert transport._endpoint_error is not None

    transport2 = SseTransport(MCPServerConfig(id="s", transport="sse", url="https://mcp.example/sse"))
    transport2._set_endpoint("/messages?a=1")
    assert transport2._post_url == "https://mcp.example/messages?a=1"
    transport2._set_endpoint("/hijacked")
    assert transport2._post_url == "https://mcp.example/messages?a=1"


async def test_sse_transport_fails_fast_on_eof_and_classifies_401(monkeypatch):
    monkeypatch.setattr(
        "quickquip.llm.mcp.transport.async_resolve_non_metadata_ips",
        AsyncMock(return_value=("93.184.216.34",)),
    )
    original = httpx.AsyncClient

    # Early EOF without endpoint event
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: original(
            transport=httpx.MockTransport(
                lambda r: httpx.Response(
                    200, headers={"content-type": "text/event-stream"}, content=b""
                )
            ),
            **{k: v for k, v in kw.items() if k != "transport"},
        ),
    )
    eof_transport = SseTransport(
        MCPServerConfig(id="eof", transport="sse", url="https://mcp.example/sse", timeout_seconds=5)
    )
    with pytest.raises(MCPError, match="endpoint"):
        await eof_transport.start()
    assert eof_transport._client is None

    # 401 classified as auth
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: original(
            transport=httpx.MockTransport(lambda r: httpx.Response(401, text="denied")),
            **{k: v for k, v in kw.items() if k != "transport"},
        ),
    )
    auth_transport = SseTransport(
        MCPServerConfig(
            id="auth", transport="sse", url="https://mcp.example/sse", timeout_seconds=5
        )
    )
    with pytest.raises(MCPError) as exc_info:
        await auth_transport.start()
    assert exc_info.value.failure_kind == MCP_FAILURE_AUTH
    assert exc_info.value.http_status == 401


def test_stdio_content_length_cap_and_bounded_inbox():
    t = StdioTransport(MCPServerConfig(id="stdio", transport="stdio", command="true"))
    assert t._inbox.maxsize == _MAX_INBOX_SIZE == 256
    with pytest.raises(MCPError):
        t._parse_content_length(f"Content-Length: {_MAX_STDIO_CONTENT_LENGTH + 1}".encode())


async def test_sse_iter_caps_event_size():
    async def big_lines():
        yield "data: " + ("a" * 64)
        yield ""

    with pytest.raises(MCPError, match="bytes limit"):
        async for _ in _iter_sse_events(big_lines(), max_event_bytes=32):
            pass


async def test_mcp_http_and_modern_session_reject_unsafe_urls():
    for cls in (StreamableHttpTransport, ModernHttpSession):
        for bad_url in ("file:///etc/passwd", "http://169.254.169.254/mcp"):
            session = cls(MCPServerConfig(id="bad", transport="http", url=bad_url))
            with pytest.raises(MCPError):
                await session.start()


async def test_provider_download_image_does_not_echo_body_or_use_proxy(monkeypatch):
    seen_kwargs: dict = {}

    async def fake_fetch(url, **kwargs):
        seen_kwargs.update(kwargs)
        raise UpstreamStatusError("HTTP 403", status_code=403, detail="SENSITIVE_TOKEN_BODY")

    monkeypatch.setattr("quickquip.llm.provider.base.afetch_untrusted_bytes", fake_fetch)
    client = BaseProviderClient(
        ProviderConfig(
            id="p",
            protocol="openai",
            base_url="https://api.openai.com/v1",
            api_key_env="K",
            default_model="m",
            models=["m"],
            proxy="http://127.0.0.1:7890",
        )
    )
    with pytest.raises(LLMProviderError) as exc_info:
        await client._download_image_uncached("https://cdn.example/a.png")
    assert "SENSITIVE_TOKEN_BODY" not in str(exc_info.value)
    assert "proxy" not in seen_kwargs


def test_render_segment_leaf_rejects_non_http_image_urls():
    _, urls, _ = render_segment_leaf({"type": "image", "data": {"url": "file:///etc/passwd"}})
    assert urls == []
    _, urls, _ = render_segment_leaf({"type": "image", "data": {"url": "javascript:alert(1)"}})
    assert urls == []
    _, urls, _ = render_segment_leaf(
        {"type": "image", "data": {"url": "https://cdn.example/a.png"}}
    )
    assert urls == ["https://cdn.example/a.png"]


async def test_draw_content_strict_urls_and_cap():
    segs = [
        SimpleNamespace(type="image", data={"url": "httpevil://bad"}),
        SimpleNamespace(type="image", data={"url": "file:///etc/passwd"}),
        *[
            SimpleNamespace(type="image", data={"url": f"https://cdn.example/{i}.png"})
            for i in range(6)
        ],
    ]
    assert len(_extract_image_urls(segs)) == MAX_DRAW_REFERENCE_IMAGES == 4
    _, urls = await _resolve_message_content(object(), segs)
    assert len(urls) == 4
    assert all(u.startswith("https://cdn.example/") for u in urls)


def test_builtin_asr_voice_rate_limit_and_generation_url_validation():
    assert _BUILTIN_RATE_LIMIT_RULES["asr_voice"] == {
        "global_limit": 10,
        "user_limit": 3,
        "window": 60,
    }
    assert _validate_base_url("p", "https://api.example/v1") is None
    assert _validate_base_url("p", "file:///etc/passwd") is not None


def test_tieba_image_url_allowlist():
    assert is_allowed_tieba_image_url("https://imgsrc.baidu.com/pic.jpg") is True
    assert is_allowed_tieba_image_url("http://a.bdimg.com:80/pic.png") is True
    assert is_allowed_tieba_image_url("https://evil.example/pic.jpg") is False
    assert is_allowed_tieba_image_url("https://imgsrc.baidu.com:8443/pic.jpg") is False
    assert is_allowed_tieba_image_url(None) is False
