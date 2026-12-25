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


async def test_modern_http_session_handles_gzip_without_double_decompression():
    import gzip
    import json

    payload = json.dumps(
        {"jsonrpc": "2.0", "id": 1, "result": {"supportedVersions": ["2026-07-28"]}}
    ).encode()
    compressed = gzip.compress(payload)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={
                "content-type": "application/json",
                "content-encoding": "gzip",
                "content-length": str(len(compressed)),
            },
            stream=httpx.ByteStream(compressed),
        )

    session = ModernHttpSession(MCPServerConfig(id="gz", transport="http", url="https://mcp.example/rpc"))
    session._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        result = await session.discover(
            protocol_version="2026-07-28",
            supported_versions=["2026-07-28"],
        )
        assert result["supportedVersions"] == ["2026-07-28"]
    finally:
        await session.aclose()


async def test_streamable_http_drops_excess_notifications_and_keeps_response():
    import json

    lines = [
        "data: "
        + json.dumps({"jsonrpc": "2.0", "method": "notifications/progress", "params": {"i": i}})
        + "\n\n"
        for i in range(300)
    ]
    lines.append(f"data: {json.dumps({'jsonrpc': '2.0', 'id': 7, 'result': {'ok': True}})}\n\n")
    sse_body = "".join(lines).encode()

    transport = StreamableHttpTransport(
        MCPServerConfig(id="stream", transport="http", url="https://mcp.example/rpc")
    )
    transport._client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda r: httpx.Response(
                200, headers={"content-type": "text/event-stream"}, content=sse_body
            )
        )
    )
    try:
        await transport.send({"jsonrpc": "2.0", "id": 7, "method": "tools/list", "params": {}})
        # Drain inbox: response id=7 must be preserved even though >256 notifications arrived.
        items = []
        while not transport._inbox.empty():
            items.append(transport._inbox.get_nowait())
        assert any(item.get("id") == 7 for item in items)
    finally:
        await transport.aclose()


async def test_jsonrpc_session_fails_fast_when_closed_or_reader_done():
    from quickquip.llm.mcp.jsonrpc import JsonRpcSession

    transport = StdioTransport(MCPServerConfig(id="closed", transport="stdio", command="true"))
    session = JsonRpcSession(transport, server_id="closed", timeout_seconds=5)
    with pytest.raises(MCPError, match="已断开"):
        await session.request("tools/list", {})


async def test_provider_stream_and_json_reject_3xx_cleanly(monkeypatch):
    from quickquip.llm.provider.openai import OpenAIProviderClient
    from tests.fixtures.client_fingerprints import protocol_only_config

    original = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: original(
            transport=httpx.MockTransport(
                lambda r: httpx.Response(
                    302, headers={"location": "http://169.254.169.254/"}, request=r
                )
            ),
            **{k: v for k, v in kw.items() if k != "transport"},
        ),
    )
    monkeypatch.setattr(
        "quickquip.llm.provider.base.begin_http_trace",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        "quickquip.llm.provider.base.finish_http_trace",
        AsyncMock(return_value=None),
    )
    client = OpenAIProviderClient(
        protocol_only_config(
            ProviderConfig(
                id="p",
                protocol="openai",
                base_url="https://api.example/v1",
                api_key_env="TEST_KEY",
                default_model="m",
                models=["m"],
            )
        )
    )
    with pytest.raises(LLMProviderError, match="不允许 HTTP 重定向"):
        await client._post_stream_sse("https://api.example/v1/chat/completions", {}, {"model": "m"})
    with pytest.raises(LLMProviderError, match="不允许 HTTP 重定向"):
        await client._post_json("https://api.example/v1/chat/completions", {}, {"model": "m"})


async def test_draft_probe_by_int_revision_and_health_probe_never_persist_trace(
    llm_service, monkeypatch, tmp_path
):
    persistent = trace_module.LLMTraceStore(tmp_path / "draft-check.db")
    monkeypatch.setattr(trace_module, "trace_store", persistent)
    monkeypatch.setattr("quickquip.llm.provider.trace_store", persistent)
    flag_file = tmp_path / "trace.flag"
    flag_file.write_text("1", encoding="utf-8")
    monkeypatch.setattr(trace_module, "_TRACE_FLAG_FILE", str(flag_file))
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic")
    original = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: original(
            transport=httpx.MockTransport(
                lambda r: httpx.Response(
                    200,
                    json={
                        "model": "gpt-test",
                        "choices": [{
                            "finish_reason": "stop",
                            "message": {"role": "assistant", "content": "ok"},
                        }],
                        "usage": {"prompt_tokens": 1, "completion_tokens": 1},
                    },
                    request=r,
                )
            ),
            **{k: v for k, v in kw.items() if k != "transport"},
        ),
    )

    service = llm_service.config_service
    draft = service.read("draft")
    draft["document"]["providers"][0]["base_url"] = "https://api.openai.com/v1"
    service.replace(draft["document"], draft["revision"])

    # Draft sample probe stays in-memory with full schema keys and no raw SSE text.
    sample_op = service.probe(
        "draft", "openai-main", "gpt-test", "int-draft-sample",
        payload={"user_prompt": "hi", "stream": False, "max_output_tokens": 16},
    )
    await ConfigRuntimeWorker(service, llm_service).tick()
    row = service.tasks.get(sample_op["id"])
    assert row["status"] == "succeeded"
    assert row["result"]["trace_call_ids"] == []
    call = row["result"]["trace_calls"][0]
    assert call["id"] == 0
    assert call["call_id"].startswith("mem-")
    assert call["agent_loop_id"]
    assert call["loop_sequence"] >= 1
    assert "response_raw_text" not in call
    assert persistent.count_calls() == 0

    # Plain health probe on draft revision must not write to trace_store even with global flag on.
    health_op = service.probe("draft", "openai-main", "gpt-test", "int-draft-health")
    await ConfigRuntimeWorker(service, llm_service).tick()
    assert service.tasks.get(health_op["id"])["status"] == "succeeded"
    assert persistent.count_calls() == 0
    await llm_service.shutdown()


def test_generation_validate_base_url_blocks_env_bypass_and_metadata():
    assert _validate_base_url("p", "${FOO}") is not None
    assert _validate_base_url("p", "file:///etc/passwd?${X}") is not None
    assert _validate_base_url("p", "http://169.254.169.254/v1") is not None
    assert _validate_base_url("p", "http://metadata.google.internal/v1") is not None


async def test_generation_download_image_offloads_inspect_to_thread(monkeypatch):
    from io import BytesIO
    from PIL import Image
    from quickquip.common.http_client import HttpResponse
    from quickquip.generation import image as gen_image

    buf = BytesIO()
    Image.new("RGB", (2, 2), (1, 2, 3)).save(buf, format="PNG")
    raw = buf.getvalue()

    monkeypatch.setattr(
        gen_image,
        "afetch_untrusted_bytes",
        AsyncMock(
            return_value=HttpResponse(
                url="https://cdn.example/a.png",
                status_code=200,
                headers={"content-type": "image/png"},
                media_type="image/png",
                body=raw,
            )
        ),
    )
    called_in_thread = []
    import asyncio as _asyncio

    orig_to_thread = _asyncio.to_thread

    async def spy_to_thread(fn, *args, **kwargs):
        called_in_thread.append(fn)
        return await orig_to_thread(fn, *args, **kwargs)

    monkeypatch.setattr(gen_image.asyncio, "to_thread", spy_to_thread)
    result = await gen_image.download_image("https://cdn.example/a.png")
    assert result.data == raw
    assert gen_image.inspect_image_bytes in called_in_thread


async def test_provider_stream_gzip_400_no_double_decompression_or_duplicate_trace(monkeypatch):
    import gzip
    from quickquip.llm.provider.openai import OpenAIProviderClient
    from tests.fixtures.client_fingerprints import protocol_only_config

    err_payload = gzip.compress(b'{"error":{"message":"bad gzipped request"}}')

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            headers={
                "content-type": "application/json",
                "content-encoding": "gzip",
                "content-length": str(len(err_payload)),
            },
            stream=httpx.ByteStream(err_payload),
            request=request,
        )

    finish_mock = AsyncMock(return_value=None)
    monkeypatch.setattr("quickquip.llm.provider.base.trace_active", lambda: True)
    monkeypatch.setattr(
        "quickquip.llm.provider.base.begin_http_trace",
        AsyncMock(return_value="call-gz-400"),
    )
    monkeypatch.setattr("quickquip.llm.provider.base.finish_http_trace", finish_mock)
    monkeypatch.setattr(
        BaseProviderClient,
        "_client_kwargs",
        lambda self, **kw: {"transport": httpx.MockTransport(handler)},
    )
    client = OpenAIProviderClient(
        protocol_only_config(
            ProviderConfig(
                id="p",
                protocol="openai",
                base_url="https://api.example/v1",
                api_key_env="TEST_KEY",
                default_model="m",
                models=["m"],
            )
        )
    )
    with pytest.raises(LLMProviderError) as exc_info:
        await client._post_stream_sse(
            "https://api.example/v1/chat/completions", {}, {"model": "m"}
        )
    assert exc_info.value.status_code == 400
    assert exc_info.value.http_reject is True
    assert "bad gzipped request" in str(exc_info.value)
    assert isinstance(exc_info.value.__cause__, httpx.HTTPStatusError)
    assert exc_info.value.__cause__.response.text == '{"error":{"message":"bad gzipped request"}}'
    assert finish_mock.await_count == 1


async def test_provider_physical_post_preserves_env_proxy_and_blocks_metadata(monkeypatch):
    from quickquip.llm.provider import base as provider_base

    validate_mock = AsyncMock(return_value=(None, None, True))
    monkeypatch.setattr(provider_base, "validate_upstream_and_proxy_async", validate_mock)
    seen_kwargs: dict = {}

    class _FakeClient:
        post = provider_base._ORIGINAL_ASYNC_POST
        stream = provider_base._ORIGINAL_ASYNC_STREAM

        def __init__(self, **kw):
            seen_kwargs.update(kw)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    monkeypatch.setattr(provider_base.httpx, "AsyncClient", _FakeClient)
    monkeypatch.setattr(provider_base, "_ORIGINAL_ASYNC_CLIENT", _FakeClient)

    client = BaseProviderClient(
        ProviderConfig(
            id="p",
            protocol="openai",
            base_url="https://api.example/v1",
            api_key_env="TEST_KEY",
            default_model="m",
            models=["m"],
        )
    )
    async with client._physical_post("https://api.example/v1/chat/completions", 10):
        pass
    validate_mock.assert_awaited_once_with(
        "https://api.example/v1/chat/completions", None, trust_env=True
    )
    assert "transport" not in seen_kwargs

    # Metadata env proxy failure surfaces as LLMProviderError.
    from quickquip.common.http_client import UnsafeUrlError

    monkeypatch.setattr(
        provider_base,
        "validate_upstream_and_proxy_async",
        AsyncMock(side_effect=UnsafeUrlError("proxy host targets cloud metadata IP address")),
    )
    with pytest.raises(LLMProviderError, match="metadata"):
        async with client._physical_post("https://api.example/v1/chat/completions", 10):
            pass


async def test_probe_provider_blocks_dns_metadata_via_physical_post(monkeypatch):
    import asyncio
    import socket

    monkeypatch.setenv("TEST_KEY", "k")
    monkeypatch.setattr(
        asyncio.get_running_loop(),
        "getaddrinfo",
        AsyncMock(
            return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 443))]
        ),
    )
    provider = ProviderConfig(
        id="dns-meta",
        protocol="openai",
        base_url="https://rebind-meta.invalid/v1",
        api_key_env="TEST_KEY",
        default_model="m",
        models=["m"],
    )
    result = await probe_provider(provider)
    assert result.status == "error"
    assert result.error == "LLMProviderError"
