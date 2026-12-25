from __future__ import annotations

from plugins.llm_config import ProviderConfig
from plugins.llm_provider import LLMRequest
from plugins.llm_tools import LLMConversationMessage, LLMToolSpec

from tests.fixtures.provider_fakes import FakeOpenAIClient
from tests.fixtures.client_fingerprints import protocol_only_config


def _provider_config() -> ProviderConfig:
    return protocol_only_config(ProviderConfig(
        id="fake",
        protocol="openai",
        base_url="https://example.test/v1",
        api_key_env="OPENAI_API_KEY",
        default_model="gpt-test",
        models=["gpt-test"],
    ))


def _tool_call_request() -> LLMRequest:
    return LLMRequest(
        model="gpt-test",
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


async def test_openai_tool_call_payload_and_response():
    response_data = {
        "model": "gpt-test",
        "choices": [
            {
                "finish_reason": "tool_calls",
                "message": {
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "tool_openai_1",
                            "type": "function",
                            "function": {
                                "name": "get_identity",
                                "arguments": '{"query":"哈基镜"}',
                            },
                        }
                    ],
                },
            }
        ],
        "usage": {"prompt_tokens": 10, "completion_tokens": 4},
    }
    client = FakeOpenAIClient(_provider_config(), response_data)
    response = await client.complete(_tool_call_request())

    assert client.last_payload["tools"][0]["function"]["name"] == "get_identity"
    assert response.tool_calls[0].name == "get_identity"
    assert response.tool_calls[0].arguments_json == '{"query":"哈基镜"}'


async def test_openai_cache_thinking_tokens_parsed():
    """cached_tokens/reasoning_tokens 从 usage.details 解析（inclusive：cached ⊆ prompt）。"""
    request = LLMRequest(
        model="gpt-test", system_prompt="系统提示",
        messages=[LLMConversationMessage(role="user", content="hi", image_urls=[])],
        temperature=0.2, max_output_tokens=128,
    )
    data = {"model": "gpt-test",
            "choices": [{"finish_reason": "stop", "message": {"content": "ok"}}],
            "usage": {"prompt_tokens": 300, "completion_tokens": 40,
                      "prompt_tokens_details": {"cached_tokens": 250},
                      "completion_tokens_details": {"reasoning_tokens": 15}}}
    resp = await FakeOpenAIClient(_provider_config(), data).complete(request)
    assert resp.cache_read_tokens == 250
    assert resp.thinking_tokens == 15
    assert resp.cache_creation_tokens is None


async def test_openai_stream_cache_thinking_tokens_parsed():
    """流式末块 usage.details 解析（stream_enabled 默认 True，生产主路径）。"""
    chunks = [
        {"choices": [{"delta": {"content": "ok"}, "finish_reason": None}]},
        {"choices": [{"delta": {}, "finish_reason": "stop"}],
         "usage": {"prompt_tokens": 300, "completion_tokens": 40,
                   "prompt_tokens_details": {"cached_tokens": 250},
                   "completion_tokens_details": {"reasoning_tokens": 15}}},
    ]
    resp = FakeOpenAIClient._assemble_stream_response(chunks, "gpt-test")
    assert resp.cache_read_tokens == 250
    assert resp.thinking_tokens == 15
    assert resp.output_tokens == 40


async def test_openai_client_ignores_builtin_search_flag():
    """builtin_search 仅在 gemini 协议有请求级效果；openai 载荷不受该字段影响。"""
    client = FakeOpenAIClient(
        _provider_config(),
        {"choices": [{"finish_reason": "stop", "message": {"content": "ok"}}]},
    )
    request = _tool_call_request()
    request.builtin_search = True

    await client.complete(request)

    assert "google_search" not in str(client.last_payload)
    assert "web_search" not in str(client.last_payload)


# ── 思考档位（resolve_thinking 接线） ────────────────────────────


def _simple_request(model: str, *, effort: str | None = None) -> LLMRequest:
    return LLMRequest(
        model=model,
        system_prompt="",
        messages=[LLMConversationMessage(role="user", content="hi", image_urls=[])],
        temperature=0.2,
        max_output_tokens=128,
        reasoning_effort=effort,
    )


def _text_body() -> dict:
    return {"choices": [{"finish_reason": "stop", "message": {"content": "ok"}}]}


async def test_openai_effort_passthrough_for_openai_models():
    config = _provider_config()
    config.reasoning_effort = "high"
    client = FakeOpenAIClient(config, _text_body())
    await client.complete(_simple_request("gpt-test"))
    assert client.last_payload["reasoning_effort"] == "high"
    assert "thinking" not in client.last_payload


async def test_openai_effort_absent_by_default():
    client = FakeOpenAIClient(_provider_config(), _text_body())
    await client.complete(_simple_request("gpt-test"))
    assert "reasoning_effort" not in client.last_payload


async def test_openai_deepseek_clamped_and_thinking_switch():
    config = _provider_config()
    config.reasoning_effort = "medium"
    client = FakeOpenAIClient(config, _text_body())
    await client.complete(_simple_request("deepseek-v4-pro"))
    assert client.last_payload["reasoning_effort"] == "high"
    assert client.last_payload["thinking"] == {"type": "enabled"}


async def test_openai_request_scope_effort_overrides_provider_config():
    config = _provider_config()
    config.reasoning_effort = "low"
    client = FakeOpenAIClient(config, _text_body())
    await client.complete(_simple_request("gpt-test", effort="max"))
    assert client.last_payload["reasoning_effort"] == "max"


async def test_openai_optional_temperature_omitted_when_none():
    client = FakeOpenAIClient(_provider_config(), _text_body())
    req = LLMRequest(
        model="gpt-test",
        system_prompt="系统提示",
        messages=[LLMConversationMessage(role="user", content="hi", image_urls=[])],
        temperature=None,
        max_output_tokens=128,
    )
    await client.complete(req)
    assert "temperature" not in client.last_payload

    client2 = FakeOpenAIClient(_provider_config(), _text_body())
    req_zero = LLMRequest(
        model="gpt-test",
        system_prompt="系统提示",
        messages=[LLMConversationMessage(role="user", content="hi", image_urls=[])],
        temperature=0.0,
        max_output_tokens=128,
    )
    await client2.complete(req_zero)
    assert client2.last_payload["temperature"] == 0.0


def test_openai_fallback_tool_id_skips_explicit_collision():
    from quickquip.llm.provider.openai import OpenAIProviderClient

    data = {
        "model": "gpt-test",
        "choices": [
            {
                "finish_reason": "tool_calls",
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {"function": {"name": "a", "arguments": "{}"}},
                        {"id": "tool_1", "function": {"name": "b", "arguments": "{}"}},
                        {"function": {"name": "c", "arguments": "{}"}},
                    ],
                },
            }
        ],
    }
    response = OpenAIProviderClient._parse_response(data, "gpt-test")
    assert [call.id for call in response.tool_calls] == ["tool_2", "tool_1", "tool_3"]

    chunks = [
        {
            "model": "gpt-test",
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "tool_calls": [
                            {"index": 0, "function": {"name": "a", "arguments": "{}"}},
                            {
                                "index": 1,
                                "id": "tool_1",
                                "function": {"name": "b", "arguments": "{}"},
                            },
                            {"index": 2, "function": {"name": "c", "arguments": "{}"}},
                        ]
                    },
                }
            ],
        }
    ]
    streamed = OpenAIProviderClient._assemble_stream_response(chunks, "gpt-test")
    assert [call.id for call in streamed.tool_calls] == ["tool_2", "tool_1", "tool_3"]
    combined = OpenAIProviderClient._combine_stream_trace(chunks, "gpt-test")
    assert [
        item["id"] for item in combined["choices"][0]["message"]["tool_calls"]
    ] == ["tool_2", "tool_1", "tool_3"]
