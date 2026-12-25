from __future__ import annotations

import pytest
from dataclasses import replace

from plugins.llm_config import ProviderConfig
from plugins.llm_provider import LLMRequest, _detect_stainless_os
from plugins.llm_tools import LLMConversationMessage, LLMToolSpec

from tests.fixtures.provider_fakes import FakeClaudeClient


def _provider_config() -> ProviderConfig:
    return ProviderConfig(
        id="fake-claude",
        protocol="claude",
        client_fingerprint="legacy-claude",
        base_url="https://example.test/v1",
        api_key_env="ANTHROPIC_API_KEY",
        default_model="claude-test",
        models=["claude-test"],
    )


def _tool_call_request() -> LLMRequest:
    return LLMRequest(
        model="claude-test",
        system_prompt="系统提示",
        messages=[LLMConversationMessage(role="user", content="查一下", image_urls=[])],
        temperature=0.2,
        max_output_tokens=128,
        tools=[
            LLMToolSpec(
                name="get_identity",
                description="身份查询",
                input_schema={
                    "type": "object",
                    "properties": {"query": {"type": "string"}},
                    "required": ["query"],
                },
            )
        ],
        allow_tool_calls=True,
    )


async def test_claude_tool_use_payload_and_response():
    response_data = {
        "model": "claude-test",
        "stop_reason": "tool_use",
        "content": [
            {"type": "text", "text": ""},
            {
                "type": "tool_use",
                "id": "tool_claude_1",
                "name": "get_identity",
                "input": {"query": "哈基镜"},
            },
        ],
        "usage": {"input_tokens": 10, "output_tokens": 5},
    }
    client = FakeClaudeClient(_provider_config(), response_data)
    response = await client.complete(_tool_call_request())

    # Claude's tools payload is flat (no nested "function" wrapper)
    assert client.last_payload["tools"][0]["name"] == "get_identity"
    assert response.tool_calls[0].name == "get_identity"
    # Claude sends input as dict, client serializes to JSON
    assert response.tool_calls[0].arguments_json == '{"query": "哈基镜"}'


async def test_legacy_claude_code_fingerprint_headers():
    """Legacy Claude provider preserves the captured wire-format fingerprint
    captured from a real claude-cli 2.1.150 (external, cli) client on Linux."""
    response_data = {
        "model": "claude-test",
        "stop_reason": "end_turn",
        "content": [{"type": "text", "text": "ok"}],
        "usage": {"input_tokens": 1, "output_tokens": 1},
    }
    client = FakeClaudeClient(_provider_config(), response_data)
    await client.complete(_tool_call_request())
    headers = client.last_headers

    assert headers["anthropic-version"] == "2023-06-01"
    assert "claude-code-20250219" in headers["anthropic-beta"]
    assert headers["accept"] == "application/json"
    assert headers["accept-encoding"] == "gzip, deflate"
    # Stainless runtime fingerprint marks this as a Node.js SDK client
    assert headers["x-stainless-lang"] == "js"
    assert headers["x-stainless-runtime"] == "node"
    assert headers["x-app"] == "cli"
    assert headers["anthropic-dangerous-direct-browser-access"] == "true"
    # x-stainless-os reflects the host OS (real CC reports the actual OS)
    assert headers["x-stainless-os"] == _detect_stainless_os()
    assert client.last_url.endswith("/messages?beta=true")


async def test_claude_fingerprint_user_override_lowercase():
    """ProviderConfig.headers overrides fingerprint defaults case-insensitively."""
    from dataclasses import replace

    config = replace(
        _provider_config(),
        headers={"anthropic-version": "2025-03-26"},
    )
    response_data = {
        "model": "claude-test",
        "stop_reason": "end_turn",
        "content": [{"type": "text", "text": "ok"}],
        "usage": {"input_tokens": 1, "output_tokens": 1},
    }
    client = FakeClaudeClient(config, response_data)
    await client.complete(_tool_call_request())

    assert client.last_headers["anthropic-version"] == "2025-03-26"
    # Non-overridden fingerprint headers still applied
    assert client.last_headers["x-app"] == "cli"


async def test_claude_fingerprint_user_override_mixed_case():
    """Mixed-case header keys in config.headers still suppress the matching default."""
    from dataclasses import replace

    config = replace(
        _provider_config(),
        headers={"Anthropic-Version": "2025-03-26"},
    )
    response_data = {
        "model": "claude-test",
        "stop_reason": "end_turn",
        "content": [{"type": "text", "text": "ok"}],
        "usage": {"input_tokens": 1, "output_tokens": 1},
    }
    client = FakeClaudeClient(config, response_data)
    await client.complete(_tool_call_request())

    # The mixed-case user key should be present and the lowercase default absent
    assert client.last_headers["Anthropic-Version"] == "2025-03-26"
    assert "anthropic-version" not in client.last_headers


async def test_claude_user_agent_no_duplicate():
    """When config.user_agent AND a User-Agent header are both set, only one
    user-agent key survives (regression test for the duplicate-header bug)."""
    from dataclasses import replace

    config = replace(
        _provider_config(),
        user_agent="config-ua-field",
        headers={"User-Agent": "header-ua"},
    )
    response_data = {
        "model": "claude-test",
        "stop_reason": "end_turn",
        "content": [{"type": "text", "text": "ok"}],
        "usage": {"input_tokens": 1, "output_tokens": 1},
    }
    client = FakeClaudeClient(config, response_data)
    await client.complete(_tool_call_request())

    ua_keys = [k for k in client.last_headers if k.lower() == "user-agent"]
    assert len(ua_keys) == 1
    assert client.last_headers["user-agent"] == "config-ua-field"


@pytest.mark.parametrize("system, expected", [
    ("Windows", "Windows"), ("Darwin", "MacOS"), ("Linux", "Linux"),
])
def test_detect_stainless_os_matches_platform(monkeypatch, system, expected):
    monkeypatch.setattr("platform.system", lambda: system)
    assert _detect_stainless_os() == expected


async def test_claude_cache_control_ttl_when_configured():
    """cache_ttl='1h' 给所有 cache_control 块加 ttl；空则维持默认 ephemeral（5min）。"""
    request = LLMRequest(
        model="claude-test",
        system_prompt="系统提示",
        messages=[LLMConversationMessage(role="user", content="hi", image_urls=[])],
        temperature=0.2,
        max_output_tokens=128,
    )
    base = _provider_config()

    on = FakeClaudeClient(replace(base, prompt_caching=True, cache_ttl="1h"), {"content": []})
    await on.complete(request)
    assert on.last_payload["system"][-1]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}

    default = FakeClaudeClient(replace(base, prompt_caching=True, cache_ttl=""), {"content": []})
    await default.complete(request)
    assert default.last_payload["system"][-1]["cache_control"] == {"type": "ephemeral"}


async def test_claude_cache_tokens_parsed():
    """cache_creation/cache_read 从 usage 解析；5m/1h 细分求和；thinking 计入 output 无独立字段。"""
    request = LLMRequest(
        model="claude-test",
        system_prompt="系统提示",
        messages=[LLMConversationMessage(role="user", content="hi", image_urls=[])],
        temperature=0.2,
        max_output_tokens=128,
    )
    base = _provider_config()

    data = {"model": "claude-test", "content": [{"type": "text", "text": "ok"}],
            "usage": {"input_tokens": 100, "output_tokens": 50,
                      "cache_creation_input_tokens": 80, "cache_read_input_tokens": 200}}
    resp = await FakeClaudeClient(base, data).complete(request)
    assert resp.cache_creation_tokens == 80
    assert resp.cache_read_tokens == 200
    assert resp.thinking_tokens is None

    # 5m/1h 细分求和回退（无顶层 cache_creation_input_tokens 时）
    data2 = {"model": "claude-test", "content": [{"type": "text", "text": "ok"}],
             "usage": {"input_tokens": 100, "output_tokens": 50,
                       "cache_creation": {"ephemeral_5m_input_tokens": 30,
                                         "ephemeral_1h_input_tokens": 50}}}
    resp2 = await FakeClaudeClient(base, data2).complete(request)
    assert resp2.cache_creation_tokens == 80
    assert resp2.cache_read_tokens is None


async def test_claude_stream_cache_tokens_parsed():
    """流式 message_start.usage 的 cache token 解析（stream_enabled 默认 True，生产主路径）。"""
    chunks = [
        {"_sse_event": "message_start", "message": {"model": "claude-test",
            "usage": {"input_tokens": 100, "cache_creation_input_tokens": 80,
                      "cache_read_input_tokens": 200}}},
        {"_sse_event": "message_delta", "delta": {"stop_reason": "end_turn"},
            "usage": {"output_tokens": 50}},
    ]
    resp = FakeClaudeClient._assemble_stream_response(chunks, "claude-test")
    assert resp.cache_creation_tokens == 80
    assert resp.cache_read_tokens == 200
    assert resp.output_tokens == 50


async def test_claude_stream_preserves_redacted_thinking():
    """流式组装必须保留 redacted_thinking 块（完整载荷只在 content_block_start，无 delta），
    否则回放 assistant 轮缺块，thinking+tool_use 场景遭上游 400。"""
    chunks = [
        {"_sse_event": "message_start", "message": {"model": "claude-test",
            "usage": {"input_tokens": 10}}},
        {"_sse_event": "content_block_start", "index": 0,
            "content_block": {"type": "redacted_thinking", "data": "sig-abc"}},
        {"_sse_event": "content_block_start", "index": 1,
            "content_block": {"type": "thinking", "thinking": ""}},
        {"_sse_event": "content_block_delta", "index": 1,
            "delta": {"type": "thinking_delta", "thinking": "想一下"}},
        {"_sse_event": "content_block_delta", "index": 1,
            "delta": {"type": "signature_delta", "signature": "sig-1"}},
        {"_sse_event": "content_block_start", "index": 2,
            "content_block": {"type": "text", "text": ""}},
        {"_sse_event": "content_block_delta", "index": 2,
            "delta": {"type": "text_delta", "text": "好的"}},
        {"_sse_event": "message_delta", "delta": {"stop_reason": "end_turn"},
            "usage": {"output_tokens": 5}},
    ]

    resp = FakeClaudeClient._assemble_stream_response(chunks, "claude-test")

    # 与 buffered _parse_response 同形状，顺序即 wire 顺序
    assert resp.thinking_blocks == [
        {"type": "redacted_thinking", "data": "sig-abc"},
        {"type": "thinking", "thinking": "想一下", "signature": "sig-1"},
    ]
    assert resp.text == "好的"
    assert resp.finish_reason == "end_turn"


async def test_claude_redacted_thinking_round_trips_into_replay():
    """thinking_blocks 里的 redacted_thinking 块原样进入下一轮请求的 assistant content。"""
    request = LLMRequest(
        model="claude-test",
        system_prompt="系统提示",
        messages=[
            LLMConversationMessage(role="user", content="你好", image_urls=[]),
            LLMConversationMessage(
                role="assistant",
                content="上次回复",
                thinking_blocks=[{"type": "redacted_thinking", "data": "sig-abc"}],
            ),
            LLMConversationMessage(role="user", content="继续", image_urls=[]),
        ],
        temperature=0.2,
        max_output_tokens=128,
    )
    client = FakeClaudeClient(
        _provider_config(),
        {"model": "claude-test", "content": [{"type": "text", "text": "ok"}]},
    )

    await client.complete(request)

    assistant_content = client.last_payload["messages"][1]["content"]
    assert assistant_content[0] == {"type": "redacted_thinking", "data": "sig-abc"}
    assert assistant_content[1] == {"type": "text", "text": "上次回复"}


# ── 思考档位（resolve_thinking 接线） ────────────────────────────


def _simple_request(
    model: str, *, effort: str | None = None, temperature: float = 1.0
) -> LLMRequest:
    return LLMRequest(
        model=model,
        system_prompt="系统提示",
        messages=[LLMConversationMessage(role="user", content="hi", image_urls=[])],
        temperature=temperature,
        max_output_tokens=64000,
        reasoning_effort=effort,
    )


def _text_body() -> dict:
    return {"model": "m", "content": [{"type": "text", "text": "ok"}]}


async def test_claude_adaptive_effort_on_new_models():
    config = _provider_config()
    config.reasoning_effort = "xhigh"
    client = FakeClaudeClient(config, _text_body())
    await client.complete(_simple_request("claude-opus-4-7"))
    assert client.last_payload["thinking"] == {"type": "adaptive"}
    assert client.last_payload["output_config"] == {"effort": "xhigh"}


async def test_claude_46_clamps_xhigh_to_high():
    config = _provider_config()
    config.reasoning_effort = "xhigh"
    client = FakeClaudeClient(config, _text_body())
    await client.complete(_simple_request("claude-sonnet-4-6"))
    assert client.last_payload["output_config"] == {"effort": "high"}


async def test_claude_legacy_budget_on_45():
    config = _provider_config()
    config.reasoning_effort = "high"
    client = FakeClaudeClient(config, _text_body())
    await client.complete(_simple_request("claude-sonnet-4-5"))
    assert client.last_payload["thinking"] == {"type": "enabled", "budget_tokens": 8000}
    assert "output_config" not in client.last_payload


async def test_claude_thinking_drops_non_default_temperature():
    config = _provider_config()
    config.reasoning_effort = "high"
    client = FakeClaudeClient(config, _text_body())
    await client.complete(_simple_request("claude-opus-4-7", temperature=0.2))
    assert "temperature" not in client.last_payload
    # 默认温度照常发送（显式 1.0 与上游默认一致）
    client2 = FakeClaudeClient(config, _text_body())
    await client2.complete(_simple_request("claude-opus-4-7", temperature=1.0))
    assert client2.last_payload["temperature"] == 1.0


async def test_claude_non_anthropic_backend_sends_adaptive_thinking_params():
    """非 Claude 家族挂 claude 兼容协议：fail-open 照发 adaptive + effort。"""
    config = _provider_config()
    config.reasoning_effort = "high"
    client = FakeClaudeClient(config, _text_body())
    await client.complete(_simple_request("kimi-for-coding"))
    assert client.last_payload["thinking"] == {"type": "adaptive"}
    assert client.last_payload["output_config"] == {"effort": "high"}


async def test_claude_non_anthropic_backend_drops_non_default_temperature():
    """外族照发即适用 Anthropic 温度契约：非默认 temperature 随思考开启下掉。"""
    config = _provider_config()
    config.reasoning_effort = "high"
    client = FakeClaudeClient(config, _text_body())
    await client.complete(_simple_request("kimi-for-coding", temperature=0.2))
    assert "temperature" not in client.last_payload


async def test_claude_no_effort_sends_nothing():
    client = FakeClaudeClient(_provider_config(), _text_body())
    await client.complete(_simple_request("claude-opus-4-7"))
    assert "thinking" not in client.last_payload


async def test_claude_builtin_search_declared_alone_and_alongside_custom_tools():
    config = _provider_config()
    config.prompt_caching = True

    # 1. Declared alone even when allow_tool_calls=False
    req = _simple_request("claude-sonnet-5-5")
    req.builtin_search = True
    req.allow_tool_calls = False
    client = FakeClaudeClient(config, _text_body())
    await client.complete(req)
    assert client.last_payload["tools"] == [
        {
            "type": "web_search_20250305",
            "name": "web_search",
            "max_uses": 5,
            "cache_control": {"type": "ephemeral"},
        }
    ]

    # 2. Declared alongside custom client tools; cache_control lands on the final tool
    req_with_tools = LLMRequest(
        model="claude-sonnet-5-5",
        system_prompt="系统提示",
        messages=[LLMConversationMessage(role="user", content="查一下")],
        temperature=0.2,
        max_output_tokens=128,
        tools=[
            LLMToolSpec(
                name="get_time",
                description="获取时间",
                input_schema={"type": "object", "properties": {}},
            )
        ],
        allow_tool_calls=True,
        builtin_search=True,
    )
    client2 = FakeClaudeClient(config, _text_body())
    await client2.complete(req_with_tools)
    assert len(client2.last_payload["tools"]) == 2
    assert client2.last_payload["tools"][0]["name"] == "get_time"
    assert "cache_control" not in client2.last_payload["tools"][0]
    assert client2.last_payload["tools"][1] == {
        "type": "web_search_20250305",
        "name": "web_search",
        "max_uses": 5,
        "cache_control": {"type": "ephemeral"},
    }


async def test_claude_builtin_search_non_stream_and_stream_parse_and_trace():
    from quickquip.llm.provider.claude import ClaudeProviderClient

    non_stream_body = {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": "claude-sonnet-5-5",
        "stop_reason": "end_turn",
        "content": [
            {
                "type": "server_tool_use",
                "id": "srvtoolu_1",
                "name": "web_search",
                "input": {"query": "Python 3.13 release"},
            },
            {
                "type": "web_search_tool_result",
                "tool_use_id": "srvtoolu_1",
                "content": [
                    {
                        "type": "web_search_result",
                        "title": "Python 3.13.18",
                        "url": "https://www.python.org/downloads/release/python-31318/",
                        "encrypted_content": "CIPHER",
                    }
                ],
            },
            {"type": "text", "text": "Latest is Python 3.13."},
            {
                "type": "text",
                "text": "18.",
                "citations": [
                    {
                        "type": "web_search_result_location",
                        "url": "https://www.python.org/downloads/release/python-31318/",
                        "title": "Python 3.13.18",
                        "cited_text": "Python 3.13.18",
                        "encrypted_index": "enc_idx_1",
                    }
                ],
            },
        ],
        "usage": {
            "input_tokens": 100,
            "output_tokens": 20,
            "server_tool_use": {"web_search_requests": 1, "web_fetch_requests": 0},
        },
    }
    resp = ClaudeProviderClient._parse_response(non_stream_body, "claude-sonnet-5-5")
    assert resp.text == "Latest is Python 3.13.18."
    assert resp.web_search is not None
    assert resp.web_search.queries == ["Python 3.13 release"]
    assert resp.web_search.link_urls is True
    assert [(s.title, s.url) for s in resp.web_search.sources] == [
        ("Python 3.13.18", "https://www.python.org/downloads/release/python-31318/")
    ]
    # Native replay blocks must not retain bulky server_tool_use / web_search_tool_result.
    assert [b["type"] for b in (resp.native_blocks or [])] == ["text", "text"]

    sse_chunks = [
        {
            "_sse_event": "message_start",
            "message": {
                "id": "msg_2",
                "model": "claude-sonnet-5-5",
                "usage": {"input_tokens": 100},
            },
        },
        {
            "_sse_event": "content_block_start",
            "index": 0,
            "content_block": {
                "type": "server_tool_use",
                "id": "srvtoolu_2",
                "name": "web_search",
                "input": {},
            },
        },
        {
            "_sse_event": "content_block_delta",
            "index": 0,
            "delta": {"type": "input_json_delta", "partial_json": '{"query": "Python 3.13'},
        },
        {
            "_sse_event": "content_block_delta",
            "index": 0,
            "delta": {"type": "input_json_delta", "partial_json": ' release"}'},
        },
        {
            "_sse_event": "content_block_start",
            "index": 1,
            "content_block": {
                "type": "web_search_tool_result",
                "tool_use_id": "srvtoolu_2",
                "content": [
                    {
                        "type": "web_search_result",
                        "title": "Python 3.13.18",
                        "url": "https://www.python.org/downloads/release/python-31318/",
                        "encrypted_content": "CIPHER",
                    }
                ],
            },
        },
        {
            "_sse_event": "content_block_start",
            "index": 2,
            "content_block": {"type": "text", "text": ""},
        },
        {
            "_sse_event": "content_block_delta",
            "index": 2,
            "delta": {"type": "text_delta", "text": "Latest is Python 3.13.18."},
        },
        {
            "_sse_event": "content_block_delta",
            "index": 2,
            "delta": {
                "type": "citations_delta",
                "citation": {
                    "type": "web_search_result_location",
                    "url": "https://www.python.org/downloads/release/python-31318/",
                    "title": "Python 3.13.18",
                },
            },
        },
        {
            "_sse_event": "message_delta",
            "delta": {"stop_reason": "end_turn"},
            "usage": {
                "output_tokens": 20,
                "server_tool_use": {"web_search_requests": 1, "web_fetch_requests": 0},
            },
        },
    ]
    combined = ClaudeProviderClient._combine_stream_trace(sse_chunks, "claude-sonnet-5-5")
    assert combined["content"][0]["input"] == {"query": "Python 3.13 release"}
    assert combined["content"][1]["type"] == "web_search_tool_result"
    assert len(combined["content"][2]["citations"]) == 1

    stream_resp = ClaudeProviderClient._assemble_stream_response(sse_chunks, "claude-sonnet-5-5")
    assert stream_resp.text == "Latest is Python 3.13.18."
    assert stream_resp.web_search is not None
    assert stream_resp.web_search.queries == ["Python 3.13 release"]
    assert [(s.title, s.url) for s in stream_resp.web_search.sources] == [
        ("Python 3.13.18", "https://www.python.org/downloads/release/python-31318/")
    ]
    assert [b["type"] for b in (stream_resp.native_blocks or [])] == ["text"]


def test_claude_builtin_search_policy_and_config_active():
    from quickquip.llm.config import provider_builtin_search_active
    from quickquip.llm.search_policy import resolve_search_mode

    cfg = _provider_config()
    cfg.builtin_search = True
    assert provider_builtin_search_active(cfg) is True
    assert (
        resolve_search_mode(cfg, tools_allowed=True, local_search_enabled=True)
        == "claude_web_search"
    )
    assert (
        resolve_search_mode(cfg, tools_allowed=False, local_search_enabled=False)
        == "claude_web_search"
    )


def test_claude_stream_preserves_start_input_and_isolates_server_and_client_tool_calls():
    from quickquip.llm.provider.claude import ClaudeProviderClient

    chunks = [
        {
            "_sse_event": "message_start",
            "message": {
                "id": "msg_mix",
                "model": "claude-sonnet-5-5",
                "usage": {"input_tokens": 50},
            },
        },
        # Relay provides full input directly in content_block_start without input_json_delta
        {
            "_sse_event": "content_block_start",
            "index": 0,
            "content_block": {
                "type": "server_tool_use",
                "id": "srvtoolu_direct",
                "name": "web_search",
                "input": {"query": "direct query"},
            },
        },
        {
            "_sse_event": "content_block_start",
            "index": 1,
            "content_block": {
                "type": "tool_use",
                "id": "toolu_client_1",
                "name": "get_time",
                "input": {},
            },
        },
        {
            "_sse_event": "content_block_delta",
            "index": 1,
            "delta": {"type": "input_json_delta", "partial_json": '{"tz":"Asia/Shanghai"}'},
        },
        {
            "_sse_event": "message_delta",
            "delta": {"stop_reason": "tool_use"},
            "usage": {"output_tokens": 12},
        },
    ]
    combined = ClaudeProviderClient._combine_stream_trace(chunks, "claude-sonnet-5-5")
    assert combined["content"][0]["input"] == {"query": "direct query"}
    assert combined["content"][1]["input"] == {"tz": "Asia/Shanghai"}

    resp = ClaudeProviderClient._assemble_stream_response(chunks, "claude-sonnet-5-5")
    assert [(tc.id, tc.name, tc.arguments_json) for tc in resp.tool_calls] == [
        ("toolu_client_1", "get_time", '{"tz":"Asia/Shanghai"}')
    ]
    assert resp.web_search is not None
    assert resp.web_search.queries == ["direct query"]
    assert [b["type"] for b in (resp.native_blocks or [])] == ["tool_use"]


async def test_claude_optional_temperature_omitted_when_none():
    # Without thinking
    client = FakeClaudeClient(_provider_config(), _text_body())
    req = LLMRequest(
        model="claude-sonnet-5-5",
        system_prompt="系统提示",
        messages=[LLMConversationMessage(role="user", content="hi")],
        temperature=None,
        max_output_tokens=128,
    )
    await client.complete(req)
    assert "temperature" not in client.last_payload

    # With thinking enabled and temperature=None (must not fail or emit temperature)
    cfg = _provider_config()
    cfg.reasoning_effort = "high"
    client_think = FakeClaudeClient(cfg, _text_body())
    await client_think.complete(req)
    assert "temperature" not in client_think.last_payload
    assert client_think.last_payload["thinking"] == {"type": "adaptive"}

    # Explicit 0.0 without thinking sends 0.0
    client_zero = FakeClaudeClient(_provider_config(), _text_body())
    req_zero = LLMRequest(
        model="claude-sonnet-5-5",
        system_prompt="系统提示",
        messages=[LLMConversationMessage(role="user", content="hi")],
        temperature=0.0,
        max_output_tokens=128,
    )
    await client_zero.complete(req_zero)
    assert client_zero.last_payload["temperature"] == 0.0


def test_claude_continuation_blocks_non_stream_and_stream_parity():
    from quickquip.llm.provider.claude import ClaudeProviderClient

    non_stream_body = {
        "model": "claude-sonnet-5-5",
        "stop_reason": "tool_use",
        "content": [
            {"type": "thinking", "thinking": "先搜一下。", "signature": "sig-part1-part2"},
            {
                "type": "server_tool_use",
                "id": "srvtoolu_1",
                "name": "web_search",
                "input": {"query": "Python 3.13 release"},
            },
            {
                "type": "web_search_tool_result",
                "tool_use_id": "srvtoolu_1",
                "content": [
                    {
                        "type": "web_search_result",
                        "title": "Python 3.13.18",
                        "url": "https://www.python.org/downloads/release/python-31318/",
                        "encrypted_content": "OPAQUE_CIPHER_1",
                    }
                ],
            },
            {
                "type": "text",
                "text": "找到了线索，继续抓页面。",
                "citations": [
                    {
                        "type": "web_search_result_location",
                        "url": "https://www.python.org/downloads/release/python-31318/",
                        "title": "Python 3.13.18",
                        "cited_text": "Python 3.13.18",
                        "encrypted_index": "enc_idx_1",
                    }
                ],
            },
            {
                "type": "tool_use",
                "id": "toolu_fetch_1",
                "name": "fetch_page",
                "input": {"url": "https://www.python.org/downloads/release/python-31318/"},
            },
        ],
        "usage": {
            "input_tokens": 120,
            "output_tokens": 35,
            "server_tool_use": {"web_search_requests": 1, "web_fetch_requests": 0},
        },
    }
    non_stream = ClaudeProviderClient._parse_response(non_stream_body, "claude-sonnet-5-5")

    sse_chunks = [
        {
            "_sse_event": "message_start",
            "message": {
                "id": "msg_cont_1",
                "model": "claude-sonnet-5-5",
                "usage": {"input_tokens": 120},
            },
        },
        {
            "_sse_event": "content_block_start",
            "index": 0,
            "content_block": {"type": "thinking", "thinking": ""},
        },
        {
            "_sse_event": "content_block_delta",
            "index": 0,
            "delta": {"type": "thinking_delta", "thinking": "先搜一下。"},
        },
        {
            "_sse_event": "content_block_delta",
            "index": 0,
            "delta": {"type": "signature_delta", "signature": "sig-part1"},
        },
        {
            "_sse_event": "content_block_delta",
            "index": 0,
            "delta": {"type": "signature_delta", "signature": "-part2"},
        },
        {
            "_sse_event": "content_block_start",
            "index": 1,
            "content_block": {
                "type": "server_tool_use",
                "id": "srvtoolu_1",
                "name": "web_search",
                "input": {},
            },
        },
        {
            "_sse_event": "content_block_delta",
            "index": 1,
            "delta": {"type": "input_json_delta", "partial_json": '{"query": "Python 3.13'},
        },
        {
            "_sse_event": "content_block_delta",
            "index": 1,
            "delta": {"type": "input_json_delta", "partial_json": ' release"}'},
        },
        {
            "_sse_event": "content_block_start",
            "index": 2,
            "content_block": {
                "type": "web_search_tool_result",
                "tool_use_id": "srvtoolu_1",
                "content": [
                    {
                        "type": "web_search_result",
                        "title": "Python 3.13.18",
                        "url": "https://www.python.org/downloads/release/python-31318/",
                        "encrypted_content": "OPAQUE_CIPHER_1",
                    }
                ],
            },
        },
        {
            "_sse_event": "content_block_start",
            "index": 3,
            "content_block": {"type": "text", "text": ""},
        },
        {
            "_sse_event": "content_block_delta",
            "index": 3,
            "delta": {"type": "text_delta", "text": "找到了线索，继续抓页面。"},
        },
        {
            "_sse_event": "content_block_delta",
            "index": 3,
            "delta": {
                "type": "citations_delta",
                "citation": {
                    "type": "web_search_result_location",
                    "url": "https://www.python.org/downloads/release/python-31318/",
                    "title": "Python 3.13.18",
                    "cited_text": "Python 3.13.18",
                    "encrypted_index": "enc_idx_1",
                },
            },
        },
        {
            "_sse_event": "content_block_start",
            "index": 4,
            "content_block": {
                "type": "tool_use",
                "id": "toolu_fetch_1",
                "name": "fetch_page",
                "input": {},
            },
        },
        {
            "_sse_event": "content_block_delta",
            "index": 4,
            "delta": {
                "type": "input_json_delta",
                "partial_json": '{"url": "https://www.python.org/downloads/release/python-31318/"}',
            },
        },
        {
            "_sse_event": "message_delta",
            "delta": {"stop_reason": "tool_use"},
            "usage": {
                "output_tokens": 35,
                "server_tool_use": {"web_search_requests": 1, "web_fetch_requests": 0},
            },
        },
    ]
    stream = ClaudeProviderClient._assemble_stream_response(sse_chunks, "claude-sonnet-5-5")

    expected_types = [
        "thinking",
        "server_tool_use",
        "web_search_tool_result",
        "text",
        "tool_use",
    ]
    for resp in (non_stream, stream):
        assert [b["type"] for b in (resp.native_blocks or [])] == ["thinking", "text", "tool_use"]
        assert "citations" not in (resp.native_blocks or [])[1]
        assert resp.continuation_blocks is not None
        assert [b["type"] for b in resp.continuation_blocks] == expected_types
        assert resp.continuation_blocks[0]["signature"] == "sig-part1-part2"
        assert resp.continuation_blocks[2]["content"][0]["encrypted_content"] == "OPAQUE_CIPHER_1"
        assert len(resp.continuation_blocks[3]["citations"]) == 1
        assert [(tc.id, tc.name) for tc in resp.tool_calls] == [("toolu_fetch_1", "fetch_page")]
        assert resp.input_tokens == 120
        assert resp.output_tokens == 35
    assert stream.continuation_blocks == non_stream.continuation_blocks


def test_claude_continuation_blocks_error_result_and_malformed_fail_safe():
    from quickquip.llm.provider.claude import ClaudeProviderClient

    # Error dict result from web_search_tool_result is valid for continuation
    error_body = {
        "model": "claude-sonnet-5-5",
        "stop_reason": "tool_use",
        "content": [
            {
                "type": "server_tool_use",
                "id": "srvtoolu_err",
                "name": "web_search",
                "input": {"query": "test"},
            },
            {
                "type": "web_search_tool_result",
                "tool_use_id": "srvtoolu_err",
                "content": {
                    "type": "web_search_tool_result_error",
                    "error_code": "max_uses_exceeded",
                },
            },
            {
                "type": "tool_use",
                "id": "toolu_1",
                "name": "get_time",
                "input": {},
            },
        ],
    }
    ok_err = ClaudeProviderClient._parse_response(error_body, "claude-sonnet-5-5")
    assert ok_err.continuation_blocks is not None
    assert [b["type"] for b in ok_err.continuation_blocks] == [
        "server_tool_use",
        "web_search_tool_result",
        "tool_use",
    ]

    # Deferred server_tool_use (not yet executed in this response) is valid for continuation
    deferred = {
        "model": "claude-sonnet-5-5",
        "stop_reason": "tool_use",
        "content": [
            {
                "type": "server_tool_use",
                "id": "srvtoolu_deferred",
                "name": "web_search",
                "input": {"query": "deferred"},
            },
            {"type": "tool_use", "id": "toolu_1", "name": "get_time", "input": {}},
        ],
    }
    deferred_resp = ClaudeProviderClient._parse_response(deferred, "claude-sonnet-5-5")
    assert deferred_resp.continuation_blocks is not None
    assert [b["type"] for b in deferred_resp.continuation_blocks] == [
        "server_tool_use",
        "tool_use",
    ]

    # Malformed web_search_tool_result items, invalid error dict, padded IDs, missing
    # encrypted_index on citations, and non-dict input (both non-stream & SSE) fail safe
    malformed_cases = [
        # Non-dict item inside result list
        [
            {
                "type": "server_tool_use",
                "id": "srv_1",
                "name": "web_search",
                "input": {"query": "q"},
            },
            {"type": "web_search_tool_result", "tool_use_id": "srv_1", "content": [42]},
        ],
        # Missing encrypted_content on web_search_result
        [
            {
                "type": "server_tool_use",
                "id": "srv_1",
                "name": "web_search",
                "input": {"query": "q"},
            },
            {
                "type": "web_search_tool_result",
                "tool_use_id": "srv_1",
                "content": [
                    {
                        "type": "web_search_result",
                        "title": "t",
                        "url": "https://example.com",
                    }
                ],
            },
        ],
        # Invalid error object
        [
            {
                "type": "server_tool_use",
                "id": "srv_1",
                "name": "web_search",
                "input": {"query": "q"},
            },
            {
                "type": "web_search_tool_result",
                "tool_use_id": "srv_1",
                "content": {"type": "other_error"},
            },
        ],
        # Whitespace-padded ID (must match exact wire string)
        [
            {
                "type": "server_tool_use",
                "id": " srv_1 ",
                "name": "web_search",
                "input": {"query": "q"},
            },
            {"type": "web_search_tool_result", "tool_use_id": "srv_1", "content": []},
        ],
        # Missing encrypted_index on web_search_result_location citation
        [
            {
                "type": "server_tool_use",
                "id": "srv_1",
                "name": "web_search",
                "input": {"query": "q"},
            },
            {"type": "web_search_tool_result", "tool_use_id": "srv_1", "content": []},
            {
                "type": "text",
                "text": "hi",
                "citations": [
                    {
                        "type": "web_search_result_location",
                        "url": "https://example.com",
                        "title": "t",
                        "cited_text": "hi",
                    }
                ],
            },
        ],
        # Non-dict input on server_tool_use
        [
            {
                "type": "server_tool_use",
                "id": "srv_1",
                "name": "web_search",
                "input": [],
            },
        ],
    ]
    for content_blocks in malformed_cases:
        bad = {"model": "claude-sonnet-5-5", "content": content_blocks}
        assert (
            ClaudeProviderClient._parse_response(bad, "claude-sonnet-5-5").continuation_blocks
            is None
        )

    # SSE start block with malformed input: [] and no input_json_delta must NOT be rewritten to {}
    sse_bad_input = [
        {
            "_sse_event": "content_block_start",
            "index": 0,
            "content_block": {
                "type": "server_tool_use",
                "id": "srv_bad_list",
                "name": "web_search",
                "input": [],
            },
        },
        {
            "_sse_event": "content_block_start",
            "index": 1,
            "content_block": {
                "type": "web_search_tool_result",
                "tool_use_id": "srv_bad_list",
                "content": [],
            },
        },
    ]
    sse_bad_resp = ClaudeProviderClient._assemble_stream_response(
        sse_bad_input, "claude-sonnet-5-5"
    )
    assert sse_bad_resp.continuation_blocks is None

    # Malformed streamed JSON input on server_tool_use -> fail safe (None)
    malformed_stream = [
        {
            "_sse_event": "content_block_start",
            "index": 0,
            "content_block": {
                "type": "server_tool_use",
                "id": "srvtoolu_bad",
                "name": "web_search",
                "input": {},
            },
        },
        {
            "_sse_event": "content_block_delta",
            "index": 0,
            "delta": {"type": "input_json_delta", "partial_json": '{"query": broken'},
        },
        {
            "_sse_event": "content_block_start",
            "index": 1,
            "content_block": {
                "type": "web_search_tool_result",
                "tool_use_id": "srvtoolu_bad",
                "content": [],
            },
        },
    ]
    malformed_resp = ClaudeProviderClient._assemble_stream_response(
        malformed_stream, "claude-sonnet-5-5"
    )
    assert malformed_resp.continuation_blocks is None

    # Ordinary response without server search -> continuation_blocks is None
    plain = {
        "model": "claude-sonnet-5-5",
        "content": [{"type": "tool_use", "id": "toolu_1", "name": "get_time", "input": {}}],
    }
    plain_resp = ClaudeProviderClient._parse_response(plain, "claude-sonnet-5-5")
    assert plain_resp.continuation_blocks is None


async def test_claude_cache_control_handles_search_and_non_cacheable_tails():
    from quickquip.llm.client_fingerprints.claude_policy import (
        ClaudeBodyPolicy,
        project_claude_body,
    )

    assistant_blocks = [
        {
            "type": "server_tool_use",
            "id": "srvtoolu_1",
            "name": "web_search",
            "input": {"query": "q"},
        },
        {
            "type": "web_search_tool_result",
            "tool_use_id": "srvtoolu_1",
            "content": [
                {
                    "type": "web_search_result",
                    "title": "t",
                    "url": "https://example.com",
                    "encrypted_content": "CIPHER",
                }
            ],
        },
        {"type": "thinking", "thinking": "tail", "signature": "sig"},
        {"type": "future_unknown_block", "data": "x"},
    ]
    cfg = _provider_config()
    cfg.prompt_caching = True
    client = FakeClaudeClient(cfg, _text_body())
    req = LLMRequest(
        model="claude-sonnet-5-5",
        system_prompt="系统提示",
        messages=[
            LLMConversationMessage(role="user", content="hi"),
            LLMConversationMessage(role="assistant", content="", native_content=assistant_blocks),
        ],
        temperature=0.7,
        max_output_tokens=128,
    )
    _, _, payload = await client._build_request_parts(req)
    tail_blocks = payload["messages"][-1]["content"]
    # Walks backward past unknown & thinking to outer web_search_tool_result
    assert "cache_control" not in tail_blocks[3]
    assert "cache_control" not in tail_blocks[2]
    assert tail_blocks[1]["cache_control"] == {"type": "ephemeral"}
    # Nested web_search_result never gets cache_control
    assert "cache_control" not in tail_blocks[1]["content"][0]

    # Fingerprint policy projection matches the exact same rule
    policy = ClaudeBodyPolicy(
        identity_text="identity",
        metadata_user_id=False,
        cache_system=True,
        cache_tools=False,
        cache_message_tail=True,
        context_management_json="{}",
        field_order=("model", "system", "messages", "max_tokens"),
    )
    projected = project_claude_body(
        policy, payload, user_id=None, use_cache=True, cache_ttl="", stream=False
    )
    proj_tail = projected["messages"][-1]["content"]
    assert "cache_control" not in proj_tail[3]
    assert "cache_control" not in proj_tail[2]
    assert proj_tail[1]["cache_control"] == {"type": "ephemeral"}
    assert "cache_control" not in proj_tail[1]["content"][0]

    # Caching disabled removes all breakpoints
    projected_off = project_claude_body(
        policy, payload, user_id=None, use_cache=False, cache_ttl="", stream=False
    )
    assert all("cache_control" not in b for b in projected_off["messages"][-1]["content"])


def test_claude_fallback_tool_id_skips_explicit_collision():
    from quickquip.llm.provider.claude import ClaudeProviderClient

    data = {
        "model": "claude-sonnet-4-5",
        "content": [
            {"type": "tool_use", "name": "a", "input": {}},
            {"type": "tool_use", "id": "tool_1", "name": "b", "input": {}},
            {"type": "server_tool_use", "id": "tool_2", "name": "web_search", "input": {}},
            {"type": "tool_use", "name": "c", "input": {}},
        ],
    }
    response = ClaudeProviderClient._parse_response(data, "claude-sonnet-4-5")
    assert [call.id for call in response.tool_calls] == ["tool_3", "tool_1", "tool_4"]
