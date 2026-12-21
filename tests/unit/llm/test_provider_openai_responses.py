"""OpenAI Responses 协议后端：序列化 / 终态解析 / 流折叠 / 档位映射 / 接线。

契约来源：1.16.0 主题 PR-A（ROADMAP「OpenAI Responses 协议后端」条目）；
模块级 docstring 与 docs/dev/llm-module.md 的 provider 节为公开契约面。
"""
from __future__ import annotations

import base64
from copy import deepcopy
import json
import logging
import textwrap
from pathlib import Path

import pytest
from plugins.llm_config import ProviderConfig
from plugins.llm_provider import (
    LLMImageInput,
    LLMProviderError,
    LLMRequest,
    OpenAIResponsesProviderClient,
    build_provider_client,
)
from plugins.llm_tools import LLMConversationMessage, LLMToolCall, LLMToolSpec

from quickquip.llm.config import load_llm_config
from quickquip.llm.provider.base import TOOL_IMAGE_FLUSH_NOTICE
from quickquip.llm.provider.openai_responses.profiles import (
    PROFILES,
    REASONING_EFFORT_TIERS,
    resolve_profile,
)
from quickquip.llm.provider.openai_responses.request import (
    HOSTED_TOOL_WIRE,
    _append_hosted_tools,
    build_responses_payload,
    reasoning_control,
    serialize_input_items,
)
from quickquip.llm.provider.openai_responses.response import (
    blocks_replay_valid,
    parse_responses_body,
)
from quickquip.llm.provider.openai_responses.stream import fold_stream_events
from quickquip.llm.token_estimate import (
    NATIVE_ENCRYPTED_TOKENS_DEFAULT,
    encrypted_payload_flat_tokens,
    estimate_native_block_tokens,
)
from tests.fixtures.provider_fakes import FakeOpenAIResponsesClient
from tests.fixtures.stream_chunks import (
    RESPONSES_RELAY_TOOL_CHUNKS,
    RESPONSES_TEXT_CHUNKS,
    RESPONSES_TOOL_CHUNKS,
)
from tests.fixtures.client_fingerprints import protocol_only_config


def _config(**overrides) -> ProviderConfig:
    kwargs = dict(
        id="fake",
        protocol="openai_responses",
        base_url="https://example.test/v1",
        api_key_env="OPENAI_API_KEY",
        default_model="gpt-test",
        models=["gpt-test"],
    )
    kwargs.update(overrides)
    return protocol_only_config(ProviderConfig(**kwargs))


def _request(messages: list[LLMConversationMessage], **overrides) -> LLMRequest:
    kwargs = dict(
        model="gpt-test",
        system_prompt="系统提示",
        messages=messages,
        temperature=0.2,
        max_output_tokens=128,
    )
    kwargs.update(overrides)
    return LLMRequest(**kwargs)


def _payload(request: LLMRequest, config: ProviderConfig | None = None) -> dict:
    images: list[list] = [[] for _ in request.messages]
    return build_responses_payload(
        request, config or _config(), stream=False, prepared_images=images
    )


def _tool_spec() -> LLMToolSpec:
    return LLMToolSpec(
        name="get_identity",
        description="身份查询",
        input_schema={
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        },
    )


_NATIVE_TOOL_ITEMS = [
    {
        "type": "reasoning",
        "id": "rs_1",
        "summary": [{"type": "summary_text", "text": "需要先查询身份。"}],
        "encrypted_content": "gAAAAABoGogL0EiS",
    },
    {
        "type": "function_call",
        "id": "fc_1",
        "call_id": "call_1",
        "name": "get_identity",
        "arguments": '{"query":"哈基镜"}',
    },
]


# ── 请求形状 ───────────────────────────────────────────────────────────────


def test_payload_store_false_include_and_instructions():
    payload = _payload(_request([LLMConversationMessage(role="user", content="hi")]))
    assert payload["store"] is False
    assert payload["include"] == ["reasoning.encrypted_content"]
    assert payload["instructions"] == "系统提示"
    assert payload["input"] == [{"role": "user", "content": "hi"}]
    assert payload["stream"] is False
    assert payload["service_tier"] == "auto"  # openai-public 默认
    assert "reasoning" not in payload  # 未配置档位不发送
    assert "tools" not in payload
    assert "previous_response_id" not in payload


@pytest.mark.parametrize("profile", sorted(PROFILES))
def test_developer_prompt_only_changes_the_outbound_prefix(profile):
    from copy import deepcopy

    request = _history_replay_request()
    request.system_prompt = "  保留空白\n第二行\n"
    original = deepcopy(request)
    base = _payload(request, _config(responses_profile=profile))
    assert base["instructions"] == request.system_prompt
    config = _config(responses_profile=profile, responses_system_prompt_placement="developer_input")
    expected = {
        **base, "instructions": "",
        "input": [{"role": "developer", "content": request.system_prompt}, *base["input"]],
    }
    assert _payload(request, config) == _payload(request, config) == expected
    assert request == original
    request.system_prompt = ""
    empty = _payload(request, config)
    assert "instructions" not in empty and empty["input"] == base["input"]


def test_developer_prompt_separates_owners_without_invalidating_old_history():
    from dataclasses import asdict
    from quickquip.llm.provider.owner import build_response_owner, owner_matches

    def owner(mode):
        config = _config(responses_system_prompt_placement=mode)
        return build_response_owner(config, config.base_url + "/responses", "gpt-test")

    old = owner("instructions")
    assert old.profile_fingerprint == "37493a681a4fceea6324c2d550efdec1"
    new = owner("developer_input")
    assert owner_matches(asdict(new), owner("developer_input"))
    assert not owner_matches(asdict(old), new)
    assert not owner_matches(asdict(new), old)
    with_placeholder = build_response_owner(
        _config(
            responses_system_prompt_placement="developer_input",
            responses_instructions_placeholder="Follow the developer instructions.",
        ),
        _config().base_url + "/responses",
        "gpt-test",
    )
    assert owner_matches(asdict(new), with_placeholder)


@pytest.mark.parametrize("profile", sorted(PROFILES))
def test_developer_prompt_placeholder_matrix_across_profiles(profile):
    placeholder = "Follow the developer instructions."
    request = _history_replay_request()
    request.system_prompt = "Stable system prompt."

    # instructions mode ignores placeholder
    inst_cfg = _config(
        responses_profile=profile,
        responses_system_prompt_placement="instructions",
        responses_instructions_placeholder=placeholder,
    )
    inst_payload = _payload(request, inst_cfg)
    assert inst_payload["instructions"] == request.system_prompt
    assert not (inst_payload["input"] and inst_payload["input"][0].get("role") == "developer")

    # developer_input + non-empty placeholder
    dev_cfg = _config(
        responses_profile=profile,
        responses_system_prompt_placement="developer_input",
        responses_instructions_placeholder=f"  {placeholder}  ",
    )
    dev_payload = _payload(request, dev_cfg)
    assert dev_payload["instructions"] == placeholder
    assert dev_payload["input"][0] == {"role": "developer", "content": request.system_prompt}
    # Does not mutate ProviderConfig in place
    assert dev_cfg.responses_instructions_placeholder == f"  {placeholder}  "

    # empty system_prompt omits both instructions and developer item even when placeholder is set
    request.system_prompt = ""
    empty_payload = _payload(request, dev_cfg)
    assert "instructions" not in empty_payload
    assert empty_payload["input"] == inst_payload["input"]


@pytest.mark.parametrize("bad", ["   ", "line1\nline2", "trailing\n", "a\tb", "x" * 257])
async def test_developer_prompt_rejects_invalid_placeholder_before_key_and_image_io(
    bad, monkeypatch,
):
    config = _config(
        responses_system_prompt_placement="developer_input",
        responses_instructions_placeholder=bad,
    )
    client = FakeOpenAIResponsesClient(config, [])
    monkeypatch.setattr(client, "_get_api_key", lambda: pytest.fail("unexpected api key lookup"))
    monkeypatch.setattr(client, "_download_image", lambda url: pytest.fail("unexpected image GET"))
    message = LLMConversationMessage("user", "hi", image_urls=["https://example.test/img"])
    with pytest.raises(LLMProviderError):
        await client.complete(_request([message]))
    assert not client.payloads


@pytest.mark.parametrize("stream", [False, True])
async def test_developer_prompt_placeholder_preserved_on_400_reasoning_downgrade(stream):
    placeholder = "Follow the developer instructions."
    cfg = _config(
        stream_enabled=stream,
        responses_system_prompt_placement="developer_input",
        responses_instructions_placeholder=placeholder,
    )
    ok_body = _completed_body([
        {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "ok"}]}
    ])

    class _DowngradeFake(FakeOpenAIResponsesClient):
        def __init__(self, config):
            super().__init__(config, [ok_body])
            self.failed_once = False
            self.sent_payloads: list[dict] = []

        async def _post_json(self, url, headers, payload):
            self.sent_payloads.append(payload)
            if not self.failed_once:
                self.failed_once = True
                raise LLMProviderError("HTTP 400 bad request", status_code=400, http_reject=True)
            return self.response_bodies.pop(0)

        async def _post_stream_sse(self, url, headers, payload):
            self.sent_payloads.append(payload)
            if not self.failed_once:
                self.failed_once = True
                raise LLMProviderError("HTTP 400 bad request", status_code=400, http_reject=True)
            return [{"type": "response.completed", "response": self.response_bodies.pop(0)}]

    client = _DowngradeFake(cfg)
    result = await client.complete(_history_replay_request())
    assert result.text == "ok"
    assert len(client.sent_payloads) == 2
    for sent in client.sent_payloads:
        assert sent["instructions"] == placeholder
        assert sent["input"][0]["role"] == "developer"
        assert sum(item.get("role") == "developer" for item in sent["input"]) == 1


@pytest.mark.parametrize("key,value", [("input", []), ("instructions", None)])
async def test_developer_prompt_rejects_body_override_before_dispatch(key, value, monkeypatch):
    config = _config(responses_system_prompt_placement="developer_input", extra_body={key: value})
    client = FakeOpenAIResponsesClient(config, [])
    monkeypatch.setattr(client, "_download_image", lambda url: pytest.fail("unexpected image GET"))
    message = LLMConversationMessage("user", "hi", image_urls=["https://example.test/img"])
    with pytest.raises(LLMProviderError, match=f"extra_body[.]{key}"):
        await client.complete(_request([message]))
    assert not client.payloads


def test_payload_relay_profile_omits_service_tier():
    payload = _payload(
        _request([LLMConversationMessage(role="user", content="hi")]),
        _config(responses_profile="codex-http-relay"),
    )
    assert "service_tier" not in payload


def test_payload_tools_declaration():
    payload = _payload(
        _request(
            [LLMConversationMessage(role="user", content="查一下")],
            tools=[_tool_spec()],
            allow_tool_calls=True,
        )
    )
    assert payload["tools"] == [
        {
            "type": "function",
            "name": "get_identity",
            "description": "身份查询",
            "parameters": _tool_spec().input_schema,
            "strict": False,
        }
    ]
    assert payload["tool_choice"] == "auto"
    assert payload["parallel_tool_calls"] is True


_HOSTED_IMAGE_TOOL = {"type": "image_generation", "output_format": "png"}


def test_payload_hosted_tools_declaration_appends_image_and_search_tools():
    """hosted profile 在 function specs 后追加生图和搜索声明。"""
    payload = _payload(
        _request(
            [LLMConversationMessage(role="user", content="画一只猫")],
            tools=[_tool_spec()],
            allow_tool_calls=True, builtin_search=True,
        ),
        _config(responses_profile="codex-relay-hosted-tools"),
    )
    assert payload["tools"] == [
        {
            "type": "function",
            "name": "get_identity",
            "description": "身份查询",
            "parameters": _tool_spec().input_schema,
            "strict": False,
        },
        _HOSTED_IMAGE_TOOL,
        {"type": "web_search"},
    ]
    assert payload["tool_choice"] == "auto"
    assert payload["parallel_tool_calls"] is True
    assert "service_tier" not in payload  # 继承 codex-http-relay


def test_payload_hosted_tools_declares_on_bare_request():
    """裸请求（无 function specs）也声明 hosted 工具，形状对齐旧中转注入
    的 no-tools 分支：只带 tools 数组，不发 tool_choice/parallel。"""
    payload = _payload(
        _request(
            [LLMConversationMessage(role="user", content="画一只猫")],
            tools=[],
            allow_tool_calls=True, builtin_search=True,
        ),
        _config(responses_profile="codex-relay-hosted-tools"),
    )
    assert payload["tools"] == [_HOSTED_IMAGE_TOOL, {"type": "web_search"}]
    assert "tool_choice" not in payload
    assert "parallel_tool_calls" not in payload


def test_payload_hosted_tools_skipped_when_tool_calls_disallowed():
    """工具总开关关闭时不声明 hosted 工具（quick_judge 等裸链路不受影响）。"""
    payload = _payload(
        _request([LLMConversationMessage(role="user", content="画一只猫")]),
        _config(responses_profile="codex-relay-hosted-tools"),
    )
    assert "tools" not in payload


# ── reasoning 档位映射 ─────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("tier", "expected_effort"),
    [
        ("low", "low"),
        ("medium", "medium"),
        ("high", "high"),
        ("xhigh", "xhigh"),
        ("max", "xhigh"),  # 超出官方已核对词表，降档到最高支持档
        ("ultra", "xhigh"),  # 超出官方已核对词表，降档到最高支持档
    ],
)
def test_reasoning_effort_mapping(tier, expected_effort):
    control = reasoning_control(
        _config(reasoning_effort=tier), resolve_profile("openai-public")
    )
    assert control == {"effort": expected_effort, "summary": "auto"}
    payload = _payload(
        _request([LLMConversationMessage(role="user", content="hi")]),
        _config(reasoning_effort=tier),
    )
    assert payload["reasoning"] == control


def test_reasoning_effort_invalid_tier_fail_closed():
    with pytest.raises(LLMProviderError):
        reasoning_control(
            _config(reasoning_effort="extreme"), resolve_profile("openai-public")
        )


def test_unknown_profile_fail_closed():
    with pytest.raises(LLMProviderError):
        _payload(
            _request([LLMConversationMessage(role="user", content="hi")]),
            _config(responses_profile="mimo-subset"),
        )


# ── input items 序列化与 call_id 记账 ──────────────────────────────────────


def test_portable_assistant_projects_function_call_items():
    messages = [
        LLMConversationMessage(role="user", content="查一下"),
        LLMConversationMessage(
            role="assistant",
            content="我先查。",
            tool_calls=[
                LLMToolCall(id="call_1", name="get_identity", arguments_json='{"query":"x"}')
            ],
        ),
        LLMConversationMessage(
            role="tool", content="镜子", tool_call_id="call_1", tool_name="get_identity"
        ),
    ]
    items = serialize_input_items(messages, [[] for _ in messages], provider_id="fake")
    assert items == [
        {"role": "user", "content": "查一下"},
        {"role": "assistant", "content": "我先查。"},
        {"type": "function_call", "call_id": "call_1", "name": "get_identity",
         "arguments": '{"query":"x"}'},
        {"type": "function_call_output", "call_id": "call_1", "output": "镜子"},
    ]


def test_native_items_replayed_verbatim_once():
    """当前循环 assistant 原生批次：原顺序回放（含密文），通用字段不二次投影。"""
    native = [dict(item) for item in _NATIVE_TOOL_ITEMS]
    messages = [
        LLMConversationMessage(role="user", content="查一下"),
        LLMConversationMessage(
            role="assistant",
            content="",
            tool_calls=[
                LLMToolCall(id="call_1", name="get_identity", arguments_json='{"query":"x"}')
            ],
            native_content=native,
        ),
        LLMConversationMessage(
            role="tool", content="镜子", tool_call_id="call_1", tool_name="get_identity"
        ),
    ]
    items = serialize_input_items(messages, [[] for _ in messages], provider_id="fake")
    assert items == [
        {"role": "user", "content": "查一下"},
        *_NATIVE_TOOL_ITEMS,
        {"type": "function_call_output", "call_id": "call_1", "output": "镜子"},
    ]
    # 回放是深拷贝：后续修改原生批次不影响已序列化结果
    assert items[1] is not native[0]


@pytest.mark.parametrize(
    ("messages", "detail"),
    [
        # 未声明先输出
        (
            [
                LLMConversationMessage(
                    role="tool", content="x", tool_call_id="call_missing",
                    tool_name="t",
                )
            ],
            "没有前置声明",
        ),
        # 重复应答
        (
            [
                LLMConversationMessage(
                    role="assistant",
                    tool_calls=[LLMToolCall(id="call_1", name="t", arguments_json="{}")],
                ),
                LLMConversationMessage(
                    role="tool", content="x", tool_call_id="call_1", tool_name="t"
                ),
                LLMConversationMessage(
                    role="tool", content="y", tool_call_id="call_1", tool_name="t"
                ),
            ],
            "重复应答",
        ),
        # 声明无应答
        (
            [
                LLMConversationMessage(
                    role="assistant",
                    tool_calls=[LLMToolCall(id="call_1", name="t", arguments_json="{}")],
                ),
                LLMConversationMessage(
                    role="tool", content="x", tool_call_id="call_1", tool_name="t"
                ),
                LLMConversationMessage(
                    role="assistant",
                    tool_calls=[LLMToolCall(id="call_2", name="t", arguments_json="{}")],
                ),
            ],
            "没有对应结果",
        ),
    ],
)
def test_call_id_accounting_fail_closed(messages, detail):
    with pytest.raises(LLMProviderError, match=detail):
        serialize_input_items(messages, [[] for _ in messages], provider_id="fake")
    with pytest.raises(LLMProviderError, match=detail):
        _payload(_request(messages), _config(responses_system_prompt_placement="developer_input"))


def test_duplicate_declaration_fail_closed():
    messages = [
        LLMConversationMessage(
            role="assistant",
            tool_calls=[
                LLMToolCall(id="call_1", name="t", arguments_json="{}"),
                LLMToolCall(id="call_1", name="t", arguments_json="{}"),
            ],
        ),
    ]
    with pytest.raises(LLMProviderError, match="重复声明"):
        serialize_input_items(messages, [[] for _ in messages], provider_id="fake")


def test_tool_images_flushed_after_complete_batch():
    """工具产出图片不能挂 function_call_output：完整批次后合成 user 消息。"""
    messages = [
        LLMConversationMessage(role="user", content="画一张"),
        LLMConversationMessage(
            role="assistant",
            tool_calls=[LLMToolCall(id="call_1", name="draw", arguments_json="{}")],
        ),
        LLMConversationMessage(
            role="tool", content="已生成", tool_call_id="call_1", tool_name="draw"
        ),
        LLMConversationMessage(role="user", content="再画一张"),
    ]
    images = [
        [],
        [],
        [LLMImageInput(
            source_url="tool://1", media_type="image/png", data_base64="AAAA"
        )],
        [],
    ]
    items = serialize_input_items(messages, images, provider_id="fake")
    flush = items[-2]
    assert flush["role"] == "user"
    assert flush["content"][0]["type"] == "input_image"
    assert flush["content"][0]["image_url"] == "data:image/png;base64,AAAA"
    assert flush["content"][1]["type"] == "input_text"
    assert flush["content"][1]["text"] == TOOL_IMAGE_FLUSH_NOTICE
    assert items[-1] == {"role": "user", "content": "再画一张"}


# ── 终态解析 ───────────────────────────────────────────────────────────────


def _completed_body(output: list[dict], **extra) -> dict:
    body = {
        "id": "resp_1",
        "model": "gpt-test",
        "status": "completed",
        "output": output,
        "usage": {
            "input_tokens": 300,
            "output_tokens": 40,
            "input_tokens_details": {"cached_tokens": 250},
            "output_tokens_details": {"reasoning_tokens": 15},
        },
    }
    body.update(extra)
    return body


def test_parse_body_happy_path_with_reasoning_and_tool_call():
    body = _completed_body(_NATIVE_TOOL_ITEMS)
    response = parse_responses_body(body, provider_id="fake", fallback_model="gpt-test")
    assert response.text == ""
    assert response.finish_reason == "completed"
    assert [(c.id, c.name) for c in response.tool_calls] == [("call_1", "get_identity")]
    assert response.thinking_blocks == [
        {"type": "reasoning", "reasoning_content": "需要先查询身份。"}
    ]
    assert response.native_blocks == _NATIVE_TOOL_ITEMS
    assert response.input_tokens == 300
    assert response.output_tokens == 40
    assert response.cache_read_tokens == 250
    assert response.thinking_tokens == 15


def test_parse_body_message_text_and_refusal():
    body = _completed_body(
        [
            {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "回答"}],
            }
        ]
    )
    response = parse_responses_body(body, provider_id="fake", fallback_model="gpt-test")
    assert response.text == "回答"
    assert response.tool_calls == []


def test_parse_body_requires_completion():
    with pytest.raises(LLMProviderError):
        parse_responses_body(
            _completed_body([], status="failed", error={"message": "boom"}),
            provider_id="fake",
            fallback_model="gpt-test",
        )


@pytest.mark.parametrize("status", ["in_progress", "incomplete"])
def test_tool_item_requires_completed_status_if_supplied(status):
    item = {
        "type": "function_call", "call_id": "call_a", "name": "sample",
        "arguments": "{}", "status": status,
    }
    with pytest.raises(LLMProviderError, match="工具条目未完成") as caught:
        parse_responses_body(_completed_body([item]), provider_id="fake", fallback_model="test")
    assert not caught.value.transport and not caught.value.http_reject


@pytest.mark.parametrize("arguments", ["", "  ", "{}"])
def test_tool_argument_projection_preserves_empty_object_distinction(arguments):
    item = {
        "type": "function_call", "call_id": "call_a", "name": "sample",
        "arguments": arguments,
    }
    response = parse_responses_body(
        _completed_body([item]), provider_id="fake", fallback_model="test"
    )
    assert response.native_blocks == [item]
    (call,) = response.tool_calls
    if arguments == "{}":
        assert json.loads(call.arguments_json) == {}
    else:
        assert call.arguments_json and not call.arguments_json.strip()


@pytest.mark.parametrize(
    "output",
    [
        [
            {"type": "web_search_call", "id": "ws_1", "status": "completed", "action": {}},
            {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "ok"}],
            },
        ],  # action 缺少 type
        [{"type": "message", "role": "user", "content": []}],  # 非 assistant
        [{"type": "function_call", "call_id": "", "name": "t", "arguments": "{}"}],
        [
            {"type": "function_call", "call_id": "c1", "name": "t", "arguments": "{}"},
            {"type": "function_call", "call_id": "c1", "name": "t", "arguments": "{}"},
        ],
        [],  # 无正文无调用
    ],
)
def test_parse_body_fail_closed_on_bad_items(output):
    with pytest.raises(LLMProviderError):
        parse_responses_body(
            _completed_body(output), provider_id="fake", fallback_model="gpt-test"
        )


# ── 流折叠 ────────────────────────────────────────────────────────────────


def _fold(chunks, profile_id="openai-public"):
    return fold_stream_events(
        chunks,
        provider_id="fake",
        fallback_model="gpt-test",
        profile=resolve_profile(profile_id),
    )


def test_stream_fold_text_chunks():
    response = _fold(RESPONSES_TEXT_CHUNKS)
    assert response.text == "你好，世界"
    assert response.input_tokens == 300
    assert response.cache_read_tokens == 250
    assert response.thinking_tokens == 15


def test_stream_fold_tool_round_cross_validated():
    response = _fold(RESPONSES_TOOL_CHUNKS)
    assert [(c.id, c.name) for c in response.tool_calls] == [
        ("call_1", "get_identity"),
        ("call_2", "search_web"),
    ]
    assert response.native_blocks[0]["encrypted_content"] == "gAAAAABoGogL0EiS"
    assert response.thinking_blocks[0]["reasoning_content"] == "需要先查询身份。"


def test_stream_fold_preserves_parameters_and_order_for_interleaved_calls():
    items = [
        {"type": "function_call", "call_id": "call_a", "name": "alpha", "arguments": '{"n":17}'},
        {"type": "function_call", "call_id": "call_b", "name": "beta", "arguments": '{"n":29}'},
    ]
    fragments = [(1, '{"n":'), (0, '{"n":1'), (1, '29}'), (0, '7}')]
    events = [
        {"type": "response.function_call_arguments.delta", "sequence_number": number,
         "output_index": index, "delta": delta}
        for number, (index, delta) in enumerate(fragments)
    ]
    events.append({
        "type": "response.completed", "sequence_number": len(events),
        "response": _completed_body(items),
    })

    response = _fold(events)
    assert [(c.id, c.name, c.arguments_json) for c in response.tool_calls] == [
        (item["call_id"], item["name"], item["arguments"]) for item in items
    ]


def test_stream_fold_relay_reconciliation():
    response = _fold(RESPONSES_RELAY_TOOL_CHUNKS, profile_id="codex-http-relay")
    # 终态缺省可选字段：以流式完整 item 为准（summary: [] 保留）
    assert response.native_blocks[0] == {
        "type": "reasoning",
        "id": "rs_1",
        "summary": [],
        "encrypted_content": "gAAAAABrelay",
    }
    assert response.tool_calls[0].id == "call_1"


def test_stream_relay_events_do_not_enable_public_reconciliation():
    response = _fold(RESPONSES_RELAY_TOOL_CHUNKS, profile_id="openai-public")
    assert response.tool_calls[0].id == "call_1"
    assert "summary" not in response.native_blocks[0]


@pytest.mark.parametrize("numbered", [True, False])
@pytest.mark.parametrize("profile_id", ["openai-public", "codex-http-relay"])
def test_stream_moderation_metadata_preserves_response(numbered, profile_id):
    chunks = deepcopy(RESPONSES_TEXT_CHUNKS)
    metadata = {
        "type": "response.metadata",
        "response_id": "resp_1",
        "metadata": {
            "openai_chatgpt_moderation_metadata": {
                "prompt": {}, "generation": {}, "tool_call": {}, "tool_response": {},
            }
        },
    }
    if numbered:
        metadata["sequence_number"] = chunks[-1]["sequence_number"]
        chunks[-1]["sequence_number"] += 1
    chunks.insert(-1, metadata)

    response = _fold(chunks, profile_id=profile_id)
    assert response.text == "你好，世界"
    assert response.input_tokens == 300
    assert response.cache_read_tokens == 250
    assert response.thinking_tokens == 15
    assert [item["type"] for item in response.native_blocks] == ["message"]


@pytest.mark.parametrize("invalid", ["sequence_gap", "after_terminal", "text_mismatch"])
@pytest.mark.parametrize("profile_id", ["openai-public", "codex-http-relay"])
def test_stream_unknown_event_keeps_stream_validation(invalid, profile_id):
    chunks = deepcopy(RESPONSES_TEXT_CHUNKS)
    metadata = {"type": "response.future_metadata", "sequence_number": 5, "metadata": {}}
    if invalid == "after_terminal":
        metadata["sequence_number"] = 6
        chunks.append(metadata)
        error = "终态事件后"
    else:
        chunks.insert(-1, metadata)
        chunks[-1]["sequence_number"] = 7 if invalid == "sequence_gap" else 6
        if invalid == "text_mismatch":
            chunks[2]["delta"] = "不匹配"
        error = "序号" if invalid == "sequence_gap" else "正文"
    with pytest.raises(LLMProviderError, match=error):
        _fold(chunks, profile_id=profile_id)


def test_stream_sequence_jump_fail_closed():
    chunks = [dict(e) for e in RESPONSES_TEXT_CHUNKS]
    del chunks[2]  # 制造序号跳变
    with pytest.raises(LLMProviderError, match="序号"):
        _fold(chunks)


def test_stream_event_after_terminal_fail_closed():
    chunks = [
        *RESPONSES_TEXT_CHUNKS,
        {"type": "response.in_progress"},
    ]
    with pytest.raises(LLMProviderError, match="终态事件后"):
        _fold(chunks)


@pytest.mark.parametrize("profile_id", ["openai-public", "codex-http-relay"])
@pytest.mark.parametrize(
    "event_type", ["response.future_shiny_event", "response.future_text.delta"]
)
def test_stream_unknown_event_uses_validated_terminal(event_type, profile_id):
    terminal = deepcopy(RESPONSES_TOOL_CHUNKS[-1])
    chunks = [
        {"type": "response.created", "sequence_number": 0},
        {"type": event_type, "sequence_number": 1, "delta": "附加内容"},
        {**terminal, "sequence_number": 2},
    ]
    response = _fold(chunks, profile_id=profile_id)
    assert [(c.id, c.name) for c in response.tool_calls] == [
        ("call_1", "get_identity"),
        ("call_2", "search_web"),
    ]
    assert response.native_blocks[0]["encrypted_content"] == "gAAAAABoGogL0EiS"
    assert response.thinking_blocks[0]["reasoning_content"] == "需要先查询身份。"


def test_stream_unknown_event_requires_terminal():
    chunks = [
        {"type": "response.created"},
        {"type": "response.future_shiny_event"},
    ]
    with pytest.raises(LLMProviderError, match="response.completed") as excinfo:
        _fold(chunks)
    assert excinfo.value.transport


@pytest.mark.parametrize("profile_id", ["openai-public", "codex-http-relay"])
@pytest.mark.parametrize("item_type", ["custom_tool_call", "web_search_call"])
def test_stream_unknown_event_does_not_hide_unsupported_output(profile_id, item_type):
    terminal = deepcopy(RESPONSES_TEXT_CHUNKS[-1]["response"])
    terminal["output"].append(
        {"type": item_type, "call_id": "call_new", "name": "new_tool", "input": "hello"}
    )
    with pytest.raises(LLMProviderError, match="不支持.*output item|畸形 web_search_call"):
        _fold(
            [
                {"type": "response.future_progress"},
                {"type": "response.completed", "response": terminal},
            ],
            profile_id=profile_id,
        )


@pytest.mark.parametrize("event_type", ["error", "response.failed"])
def test_stream_unknown_event_does_not_hide_errors(event_type):
    error = {"code": "insufficient_quota", "message": "quota"}
    failure = {"type": event_type}
    if event_type == "error":
        failure["error"] = error
    else:
        failure["response"] = {"status": "failed", "error": error}
    with pytest.raises(LLMProviderError, match="insufficient_quota") as excinfo:
        _fold(
            [
                {"type": "response.future_progress"},
                failure,
                RESPONSES_TEXT_CHUNKS[-1],
            ]
        )
    assert excinfo.value.status_code == 400


@pytest.mark.parametrize("event", [[], {}, {"type": ""}, {"type": 123}])
def test_stream_unknown_event_does_not_hide_malformed_events(event):
    with pytest.raises(LLMProviderError, match="流畸形"):
        _fold([{"type": "response.future_progress"}, event])


@pytest.mark.parametrize(
    "event",
    [
        {"type": "response.output_text.delta", "delta": None},
        {"type": "response.reasoning_summary_text.delta", "delta": []},
        {"type": "response.function_call_arguments.delta", "output_index": 0, "delta": 1},
    ],
)
def test_stream_unknown_event_does_not_hide_malformed_known_delta(event):
    with pytest.raises(LLMProviderError, match="畸形"):
        _fold([{"type": "response.future_progress"}, event])


def test_stream_unknown_event_logs_are_bounded_and_exclude_payloads(caplog):
    caplog.set_level(logging.WARNING, logger="quickquip.llm.provider.openai_responses.stream")
    long_type = "response.future\n" + "x" * 200 + "EVENT_NAME_TAIL_SENTINEL"
    types = [long_type, *(f"response.future_{i}" for i in range(12))]
    chunks = [
        {"type": event_type, "metadata": {"private": "RAW_PAYLOAD_SECRET_SENTINEL"}}
        for event_type in types
        for _ in range(3)
    ]
    chunks.append(deepcopy(RESPONSES_TEXT_CHUNKS[-1]))
    for index, chunk in enumerate(chunks):
        chunk["sequence_number"] = index
    response = _fold(chunks)
    assert response.text == "你好，世界"
    assert len(caplog.records) == 8
    assert len({record.getMessage() for record in caplog.records}) == 8
    assert all("\n" not in record.getMessage() for record in caplog.records)
    assert "RAW_PAYLOAD_SECRET_SENTINEL" not in caplog.text
    assert "EVENT_NAME_TAIL_SENTINEL" not in caplog.text


def test_stream_terminal_text_mismatch():
    chunks = [dict(e) for e in RESPONSES_TEXT_CHUNKS]
    for chunk in chunks:
        if chunk.get("type") == "response.output_text.delta":
            chunk["delta"] = "被篡改的"
    with pytest.raises(LLMProviderError, match="正文"):
        _fold(chunks)


def test_stream_terminal_arguments_mismatch():
    chunks = [dict(e) for e in RESPONSES_TOOL_CHUNKS]
    for chunk in chunks:
        if chunk.get("type") == "response.function_call_arguments.delta":
            chunk["delta"] = '{"tampered":1}'
    chunks.insert(0, {"type": "response.future_progress"})
    with pytest.raises(LLMProviderError, match="arguments"):
        _fold(chunks)


def test_stream_failed_event_fatal_code_not_retryable():
    chunks = [
        {
            "type": "response.failed",
            "response": {"error": {"code": "insufficient_quota", "message": "quota"}},
        }
    ]
    with pytest.raises(LLMProviderError) as excinfo:
        _fold(chunks)
    assert excinfo.value.status_code == 400  # 不可重试


def test_stream_failed_event_server_error_retryable():
    chunks = [
        {
            "type": "response.failed",
            "response": {"error": {"code": "server_error", "message": "boom"}},
        }
    ]
    with pytest.raises(LLMProviderError) as excinfo:
        _fold(chunks)
    assert excinfo.value.status_code == 500  # 基座 _is_retryable 判可重试


@pytest.mark.parametrize("sequence", [1, 3])
def test_stream_incomplete_event_folds_to_length_finish(sequence):
    """流式 incomplete 终态照常折叠：max_output_tokens 归一 length。"""
    chunks = [
        {
            "type": "response.output_text.delta",
            "sequence_number": 0,
            "delta": "截断前的一半",
        },
        {
            "type": "response.incomplete",
            "sequence_number": sequence,
            "response": {
                "id": "resp_4",
                "model": "gpt-test",
                "status": "incomplete",
                "incomplete_details": {"reason": "max_output_tokens"},
                "output": [
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [
                            {"type": "output_text", "text": "截断前的一半"}
                        ],
                    }
                ],
            },
        },
    ]
    response = _fold(chunks)
    assert response.finish_reason == "length"
    assert response.text == "截断前的一半"


def test_stream_unnumbered_event_does_not_suppress_subsequent_gaps():
    """普通无序号事件不关闭后续跳号检查：无完成项时拒绝，中转有匹配完成项才放行，回跳仍拒。"""
    terminal = deepcopy(RESPONSES_TEXT_CHUNKS[-1]["response"])
    msg_item = terminal["output"][0]
    unverified_gap = [
        {"type": "response.created", "sequence_number": 0},
        {"type": "codex.rate_limits"},  # 普通无序号事件不得抹掉后续跳号
        {"type": "response.in_progress", "sequence_number": 2},
        {"type": "response.output_text.delta", "sequence_number": 3, "delta": "你好"},
        {"type": "response.output_text.delta", "sequence_number": 4, "delta": "，世界"},
        {"type": "response.completed", "sequence_number": 5, "response": terminal},
    ]
    with pytest.raises(LLMProviderError, match="缺口"):
        _fold(unverified_gap, profile_id="codex-http-relay")

    verified_relay_gap = [
        *unverified_gap[:-1],
        {
            "type": "response.output_item.done",
            "sequence_number": 5,
            "output_index": 0,
            "item": deepcopy(msg_item),
        },
        {"type": "response.completed", "sequence_number": 6, "response": terminal},
    ]
    assert _fold(verified_relay_gap, profile_id="codex-http-relay").text == "你好，世界"
    with pytest.raises(LLMProviderError, match="缺口"):
        _fold(verified_relay_gap, profile_id="openai-public")

    backward = [
        {"type": "response.created", "sequence_number": 0},
        {"type": "codex.rate_limits"},
        {"type": "response.in_progress", "sequence_number": 0},  # 回跳
    ]
    with pytest.raises(LLMProviderError, match="回跳"):
        _fold(backward, profile_id="codex-http-relay")


def test_stream_error_event_fatal_code_not_retryable():
    """error 事件携带致命码（与 response.failed 共用判据）直接终态拒绝。"""
    chunks = [
        {
            "type": "error",
            "error": {"code": "insufficient_quota", "message": "quota"},
        }
    ]
    with pytest.raises(LLMProviderError) as excinfo:
        _fold(chunks)
    assert excinfo.value.status_code == 400
    assert excinfo.value.transport is False


# ── client 编排 ────────────────────────────────────────────────────────────


async def test_client_non_stream_round_trip():
    body = _completed_body(
        [
            {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "回答"}],
            }
        ]
    )
    client = FakeOpenAIResponsesClient(_config(), [body])
    response = await client.complete(
        _request([LLMConversationMessage(role="user", content="hi")])
    )
    assert response.text == "回答"
    assert response.owner is not None
    assert client.payloads[0]["store"] is False
    assert client.payloads[0]["stream"] is False


async def test_client_stream_round_trip():
    """流式主路径：payload 带 stream:true，折叠结果与终态一致。"""

    class _StreamFake(FakeOpenAIResponsesClient):
        def __init__(self, config, chunks):
            super().__init__(config, [])
            self.config.stream_enabled = True
            self.stream_chunks = chunks
            self.stream_calls: list[tuple[str, dict]] = []

        async def _post_stream_sse(self, url, headers, payload):
            self.stream_calls.append((url, payload))
            return list(self.stream_chunks)

    chunks = deepcopy(RESPONSES_TOOL_CHUNKS)
    chunks.insert(-1, {"type": "response.future_progress"})
    for index, chunk in enumerate(chunks):
        chunk["sequence_number"] = index
    client = _StreamFake(_config(), chunks)
    response = await client.complete(
        _request([LLMConversationMessage(role="user", content="hi")])
    )
    assert [c.id for c in response.tool_calls] == ["call_1", "call_2"]
    url, payload = client.stream_calls[0]
    assert url == "https://example.test/v1/responses"
    assert payload["stream"] is True
    assert len(client.stream_calls) == 1
    assert client.payloads == []


def test_factory_builds_responses_client():
    client = build_provider_client(_config())
    assert isinstance(client, OpenAIResponsesProviderClient)


# ── 配置面与词表同步 ───────────────────────────────────────────────────────


def test_profiles_registry_matches_config_vocabulary():
    """profiles 注册表/档位词表与 config 单源常量双向同步（防词表漂移剪错 provider）。"""
    from quickquip.llm.config import (
        REASONING_EFFORT_CHOICES,
        RESPONSES_PROFILE_IDS,
    )

    assert set(PROFILES) == set(RESPONSES_PROFILE_IDS)
    assert REASONING_EFFORT_TIERS == REASONING_EFFORT_CHOICES
    # profile 词表必须是六档的子集（降档规则以词表为边界派生）
    for profile in PROFILES.values():
        assert profile.wire_efforts <= set(REASONING_EFFORT_TIERS)
        assert profile.wire_efforts
        # hosted 工具类型必须有 wire 形状（失配 = 静态编程错误）
        assert profile.hosted_tools <= set(HOSTED_TOOL_WIRE)


def test_codex_relay_hosted_tools_inherits_relay_bits():
    """codex-relay-hosted-tools 完整继承 codex-http-relay 四能力位，不漂移。"""
    relay = PROFILES["codex-http-relay"]
    hosted = PROFILES["codex-relay-hosted-tools"]
    assert (
        hosted.wire_efforts,
        hosted.service_tier,
        hosted.recognize_relay_events,
        hosted.reconcile_relay_items,
    ) == (
        relay.wire_efforts,
        relay.service_tier,
        relay.recognize_relay_events,
        relay.reconcile_relay_items,
    )
    assert hosted.hosted_tools == frozenset({"image_generation", "web_search"})


def test_append_hosted_tools_dedupes_existing_type():
    """契约守卫：请求侧已含同型条目时不重复声明（防 tools 表达扩展叠加）。"""
    tools = _append_hosted_tools(
        [dict(_HOSTED_IMAGE_TOOL)], frozenset({"image_generation", "web_search"})
    )
    assert tools == [_HOSTED_IMAGE_TOOL, {"type": "web_search"}]


def _load_config(tmp_path: Path, provider_body: str):
    body = f"""
    [runtime]
    enabled = true
    default_provider = "rp"

    [[providers]]
    {provider_body}

    [[personas]]
    id = "p1"
    display_name = "P1"
    system_prompt = "hello"
    """
    path = tmp_path / "llm.toml"
    path.write_text(textwrap.dedent(body).strip(), encoding="utf-8")
    return load_llm_config(path)


def test_config_accepts_responses_provider(tmp_path: Path):
    loaded = _load_config(
        tmp_path,
        """
        id = "rp"
        protocol = "openai_responses"
        base_url = "https://api.example.test/v1"
        api_key_env = "RP_KEY"
        default_model = "gpt-5.2"
        models = ["gpt-5.2"]
        reasoning_effort = "high"
        responses_system_prompt_placement = "developer_input"
        """,
    )
    provider = loaded.providers["rp"]
    assert provider.responses_system_prompt_placement == "developer_input"
    assert provider.protocol == "openai_responses"
    assert provider.responses_profile == "openai-public"  # 缺省
    assert provider.reasoning_effort == "high"


@pytest.mark.parametrize(
    "extra",
    [
        'responses_profile = "mimo-subset"',
        'responses_system_prompt_placement = "unknown"',
        'responses_system_prompt_placement = "developer_input"\nextra_body = {input = []}',
        'reasoning_effort = "extreme"',
    ],
)
def test_config_prunes_invalid_responses_keys(tmp_path: Path, extra):
    loaded = _load_config(
        tmp_path,
        f"""
        id = "rp"
        protocol = "openai_responses"
        base_url = "https://api.example.test/v1"
        api_key_env = "RP_KEY"
        default_model = "gpt-5.2"
        models = ["gpt-5.2"]
        {extra}
        """,
    )
    assert "rp" not in loaded.providers
    assert loaded.load_error


# ── 预算口径 ───────────────────────────────────────────────────────────────


def test_encrypted_content_per_effort_token_estimate():
    """密文估算跟着思考层级走：per-effort 固定档 + 大条目字节下限保护。

    同档下常规尺寸条目估算与具体字节数无关（固定档）；超出 max(档位值,
    b64/4) 下限的大条目按字节口径计（防档位表低估 256KiB 级大密文）。
    """
    small = {
        "type": "reasoning",
        "id": "rs_1",
        "encrypted_content": "A" * 100,
    }
    medium = {
        "type": "reasoning",
        "id": "rs_1",
        "encrypted_content": "A" * 200,
    }
    big = {
        "type": "reasoning",
        "id": "rs_1",
        "encrypted_content": "A" * 100_000,
    }
    # 固定档内：常规尺寸条目估算不随字节数变化
    assert estimate_native_block_tokens(small) == estimate_native_block_tokens(medium)
    # 档位梯度：高档预留更大
    assert estimate_native_block_tokens(small, effort="max") > estimate_native_block_tokens(
        small, effort="low"
    )
    # 字节下限：max 档固定档 8192 < 100_000/4，大条目按字节口径
    bare = {"type": "reasoning", "id": "rs_1"}
    assert estimate_native_block_tokens(big, effort="max") - estimate_native_block_tokens(
        bare, effort="max"
    ) == 100_000 // 4
    # 未知/留空档按默认档画像
    assert encrypted_payload_flat_tokens(None, 0) == NATIVE_ENCRYPTED_TOKENS_DEFAULT
    assert encrypted_payload_flat_tokens("bogus", 0) == NATIVE_ENCRYPTED_TOKENS_DEFAULT


def test_native_items_enter_request_budget_estimate():
    """循环内原生 items 经 native_content 计入请求预算（request_budget 通用路径）。"""
    from quickquip.llm.request_budget import estimate_request_tokens

    base = _request(
        [
            LLMConversationMessage(role="user", content="hi"),
            LLMConversationMessage(
                role="assistant",
                native_content=[dict(item) for item in _NATIVE_TOOL_ITEMS],
            ),
        ]
    )
    without_native = _request(
        [
            LLMConversationMessage(role="user", content="hi"),
            LLMConversationMessage(role="assistant", content=""),
        ]
    )
    delta = estimate_request_tokens(base) - estimate_request_tokens(without_native)
    # reasoning 密文 per-effort 固定档（默认档）+ function_call 参数字符估算都计入
    assert delta >= NATIVE_ENCRYPTED_TOKENS_DEFAULT


def test_zero_impact_existing_protocols_unchanged():
    """不配置新 protocol 时既有协议行为不变：factory 分支与序列化互不干扰。"""
    for protocol, client_name in (
        ("openai", "OpenAIProviderClient"),
        ("claude", "ClaudeProviderClient"),
        ("gemini", "GeminiProviderClient"),
    ):
        client = build_provider_client(
            _config(protocol=protocol, base_url="https://example.test/v1")
        )
        assert type(client).__name__ == client_name


def test_response_owner_endpoint_branch():
    from quickquip.llm.provider.owner import primary_endpoint_url

    assert (
        primary_endpoint_url(_config(), "gpt-test")
        == "https://example.test/v1/responses"
    )


# ── Deep-CR 补充用例 ───────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "body",
    [
        _completed_body([], status="failed", error="boom"),  # error 非对象
        _completed_body(
            [],
            status="cancelled",
            incomplete_details="max_output_tokens",  # 非 incomplete 状态不宽限
        ),
    ],
)
def test_parse_body_non_dict_failure_fields_fail_closed(body):
    """failed/cancelled 状态的非 dict 失败字段按 LLMProviderError 终止
    （不得 AttributeError 逃逸成 complete() 的非流式 fallback）。"""
    with pytest.raises(LLMProviderError):
        parse_responses_body(body, provider_id="fake", fallback_model="gpt-test")


def test_parse_body_incomplete_max_output_tokens_normalized_to_length():
    """incomplete 是正常截断：max_output_tokens 归一为兄弟协议的 length
    终值照常返回（可空正文——截断可能发生在可见输出之前）。"""
    body = _completed_body(
        [
            {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "截断前的一半"}],
            }
        ],
        status="incomplete",
        incomplete_details={"reason": "max_output_tokens"},
    )
    response = parse_responses_body(body, provider_id="fake", fallback_model="m")
    assert response.finish_reason == "length"
    assert response.text == "截断前的一半"

    empty = _completed_body(
        [{"type": "reasoning", "id": "rs_1", "encrypted_content": "x"}],
        status="incomplete",
        incomplete_details={"reason": "max_output_tokens"},
    )
    assert parse_responses_body(empty, provider_id="fake", fallback_model="m").text == ""


def test_parse_body_incomplete_other_reasons_pass_through():
    body = _completed_body(
        [],
        status="incomplete",
        incomplete_details={"reason": "content_filter"},
    )
    response = parse_responses_body(body, provider_id="fake", fallback_model="m")
    assert response.finish_reason == "content_filter"


@pytest.mark.parametrize(
    "event",
    [
        {"type": "response.failed", "response": "boom"},
        {"type": "response.incomplete", "response": 42},
        {"type": "error", "error": "oops"},
    ],
)
def test_stream_non_dict_failure_payloads_fail_closed(event):
    """失败事件的载荷形状先守卫：畸形载荷以 LLMProviderError 终止。"""
    with pytest.raises(LLMProviderError):
        _fold([event])


def test_stream_failed_without_error_object_not_retryable():
    """无 error 对象的 failed 是终态失败（对齐移植源），不做满额重发。"""
    with pytest.raises(LLMProviderError) as excinfo:
        _fold([{"type": "response.failed", "response": {}}])
    assert excinfo.value.status_code == 400


def test_stream_error_event_transport_retryable():
    """error 事件（中转瞬断）按传输层失败归类，交基座退避重试。"""
    with pytest.raises(LLMProviderError) as excinfo:
        _fold([{"type": "error", "error": {"code": "EIO", "message": "断流"}}])
    assert excinfo.value.transport is True


def test_stream_missing_terminal_transport_retryable():
    with pytest.raises(LLMProviderError) as excinfo:
        _fold([{"type": "response.created"}, {"type": "response.in_progress"}])
    assert excinfo.value.transport is True


def test_stream_reasoning_delta_terminal_mismatch():
    chunks = [dict(e) for e in RESPONSES_TOOL_CHUNKS]
    for chunk in chunks:
        if chunk.get("type") == "response.reasoning_summary_text.delta":
            chunk["delta"] = "被篡改的思考"
    with pytest.raises(LLMProviderError, match="reasoning"):
        _fold(chunks)


def test_stream_relay_reconcile_mismatch_fail_closed():
    """中转终态 output 与流式 done items 语义不一致（非子集）时 fail-closed。"""
    chunks = deepcopy(RESPONSES_RELAY_TOOL_CHUNKS)
    # 终态把 function_call 的 arguments 改成不同值：非子集关系
    chunks[-1]["response"]["output"][-1]["arguments"] = '{"query":"tampered"}'
    with pytest.raises(LLMProviderError, match="不一致"):
        _fold(chunks, profile_id="codex-http-relay")


def test_reasoning_effort_relay_profile_mapping():
    """Codex 形态中转五档恒等；ultra 经降档规则落 max（2026-10-03 实测拒绝 ultra）。"""
    for tier in ("low", "medium", "high", "xhigh", "max"):
        control = reasoning_control(
            _config(reasoning_effort=tier), resolve_profile("codex-http-relay")
        )
        assert control == {"effort": tier, "summary": "auto"}
    assert reasoning_control(
        _config(reasoning_effort="ultra"), resolve_profile("codex-http-relay")
    ) == {"effort": "max", "summary": "auto"}


def test_combine_stream_trace_annotations():
    combine = OpenAIResponsesProviderClient._combine_stream_trace
    completed = [
        {"type": "response.completed", "response": {"id": "r1", "status": "completed"}}
    ]
    assert combine(completed, "m") == {"id": "r1", "status": "completed"}
    failed = [
        {
            "type": "response.failed",
            "response": {"error": {"code": "server_error", "message": "x"}},
        }
    ]
    assert combine(failed, "m")["status"] == "failed"
    assert combine(failed, "m")["error"]["code"] == "server_error"
    assert combine([{"type": "response.created"}], "m")["status"] == (
        "stream_ended_without_terminal"
    )


def test_sse_wire_format_end_to_end():
    """真实 wire 形状（event:/data: 行、无 [DONE]）从基座 SSE 解析到折叠全链。"""
    from quickquip.llm.provider.base import _parse_sse_text

    raw = "\n".join(
        f"event: {chunk['type']}\ndata: {json.dumps(chunk)}\n"
        for chunk in RESPONSES_TEXT_CHUNKS
    )
    events = _parse_sse_text(raw)
    response = _fold(events)
    assert response.text == "你好，世界"
    assert response.input_tokens == 300


def test_cross_round_call_id_reuse_fail_closed():
    """跨原生批次复用 call_id（模型/中转异常形态）按重复声明 fail-closed。"""
    messages = [
        LLMConversationMessage(
            role="assistant",
            native_content=[dict(item) for item in _NATIVE_TOOL_ITEMS],
        ),
        LLMConversationMessage(
            role="tool", content="镜子", tool_call_id="call_1", tool_name="get_identity"
        ),
        LLMConversationMessage(
            role="assistant",
            native_content=[dict(item) for item in _NATIVE_TOOL_ITEMS],
        ),
        LLMConversationMessage(
            role="tool", content="再来", tool_call_id="call_1", tool_name="get_identity"
        ),
    ]
    with pytest.raises(LLMProviderError, match="重复声明"):
        serialize_input_items(messages, [[] for _ in messages], provider_id="fake")


def test_completed_finish_reason_accepted_by_summary_policy():
    """completed 进入正常终值词表：总结族功能用 Responses provider 不误杀。"""
    from quickquip.llm.response_acceptance import classify_response

    response = parse_responses_body(
        _completed_body(
            [
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "总结正文"}],
                }
            ]
        ),
        provider_id="fake",
        fallback_model="gpt-test",
    )
    assert response.finish_reason == "completed"
    assert classify_response(response) == "accepted"


def test_wire_items_native_no_double_count():
    """native_content 消息按原生块单计（不叠加 tool_calls/thinking_blocks），
    与 estimate_request_tokens 的单计口径一致。"""
    from quickquip.llm.request_budget import count_wire_items

    native_request = _request(
        [
            LLMConversationMessage(role="user", content="hi"),
            LLMConversationMessage(
                role="assistant",
                content="",
                tool_calls=[
                    LLMToolCall(id="call_1", name="t", arguments_json="{}")
                ],
                thinking_blocks=[{"type": "reasoning", "reasoning_content": "x"}],
                native_content=[dict(item) for item in _NATIVE_TOOL_ITEMS],
            ),
        ]
    )
    portable_request = _request(
        [
            LLMConversationMessage(role="user", content="hi"),
            LLMConversationMessage(
                role="assistant",
                content="",
                tool_calls=[
                    LLMToolCall(id="call_1", name="t", arguments_json="{}")
                ],
                thinking_blocks=[{"type": "reasoning", "reasoning_content": "x"}],
            ),
        ]
    )
    native_count = count_wire_items(native_request) - count_wire_items(
        _request([LLMConversationMessage(role="user", content="hi")])
    )
    portable_count = count_wire_items(portable_request) - count_wire_items(
        _request([LLMConversationMessage(role="user", content="hi")])
    )
    # 原生路径：1 条消息 + 2 个原生块；通用路径：1 条消息 + 1 call + 1 thinking
    assert native_count == 3
    assert portable_count == 3


def test_usage_metering_input_semantics_inclusive():
    """usage 落库行口径：openai_responses 标 inclusive（三处核对之一落测试）。"""
    from quickquip.llm.pricing import normalize_usage

    usage = normalize_usage("openai_responses", 300, 40, None, 250)
    assert usage.prompt == 300  # inclusive：不叠加 cache_read
    assert usage.cache_read == 250
    assert usage.fresh_input == 50


# ── 历史降级重试（PR-B：portable checkpoint 移植） ─────────────────────────


_HISTORY_NATIVE = [
    {
        "type": "reasoning",
        "id": "rs_hist",
        "summary": [{"type": "summary_text", "text": "历史思考。"}],
        "encrypted_content": "gAAA-hist-cipher",
    },
    {
        "type": "message",
        "id": "msg_hist",
        "role": "assistant",
        "content": [{"type": "output_text", "text": "历史回答。"}],
    },
]

# 仅含 message item 的历史批次（无可剥 reasoning 的显式前提）。
_HISTORY_MESSAGE_ONLY = {
    "type": "message",
    "id": "msg_hist",
    "role": "assistant",
    "content": [{"type": "output_text", "text": "历史回答。"}],
}

_CURRENT_LOOP_NATIVE = [
    {
        "type": "reasoning",
        "id": "rs_cur",
        "summary": [{"type": "summary_text", "text": "当前思考。"}],
        "encrypted_content": "gAAA-current-cipher",
    },
    {
        "type": "function_call",
        "id": "fc_cur",
        "call_id": "call_cur",
        "name": "get_identity",
        "arguments": '{"query":"镜子"}',
    },
]


def _history_replay_request() -> LLMRequest:
    """历史原生批次（最后 user 之前）+ 当前循环原生批次（其后）。"""
    return _request(
        [
            LLMConversationMessage(role="user", content="旧问题"),
            LLMConversationMessage(
                role="assistant", content="历史回答。", native_content=list(_HISTORY_NATIVE)
            ),
            LLMConversationMessage(role="user", content="新问题"),
            LLMConversationMessage(
                role="assistant", content="", native_content=list(_CURRENT_LOOP_NATIVE)
            ),
            LLMConversationMessage(
                role="tool", content="镜子是群友。", tool_call_id="call_cur",
                tool_name="get_identity",
            ),
        ]
    )


class _RejectingThenOkFake(FakeOpenAIResponsesClient):
    """第一次 _post_json 抛指定错误，之后回放正常响应体。"""

    def __init__(self, config, error: LLMProviderError, bodies: list[dict]):
        super().__init__(config, bodies)
        self.error = error

    async def _post_json(self, url, headers, payload):
        self.payloads.append(payload)
        if self.error is not None:
            error = self.error
            self.error = None
            raise error
        return self.response_bodies.pop(0)


_OK_BODY = _completed_body(
    [{"type": "message", "role": "assistant",
      "content": [{"type": "output_text", "text": "降级后回答"}]}]
)


@pytest.mark.parametrize("placement", ["instructions", "developer_input"])
async def test_client_400_history_reasoning_degrades_and_retries(placement, caplog):
    client = _RejectingThenOkFake(
        _config(responses_system_prompt_placement=placement),
        LLMProviderError("HTTP 400 bad request", status_code=400, http_reject=True),
        [_OK_BODY],
    )
    with caplog.at_level("WARNING", logger="quickquip.llm.provider.openai_responses.client"):
        response = await client.complete(_history_replay_request())
    assert response.text == "降级后回答"
    assert len(client.payloads) == 2
    if placement == "developer_input":
        for payload in client.payloads:
            assert payload["input"][0]["role"] == "developer"
            assert sum(i.get("role") == "developer" for i in payload["input"]) == 1
    first_input = client.payloads[0]["input"]
    second_input = client.payloads[1]["input"]
    assert any(item.get("type") == "reasoning" for item in first_input)
    # 降级请求：历史 reasoning 剥除、历史 message 保留（工具事实/正文不丢）。
    assert not any(
        item.get("id") == "rs_hist" for item in second_input
    )
    assert any(item.get("id") == "msg_hist" for item in second_input)
    # 当前循环批次不受降级影响（协议要求原样回传）。
    assert {
        item.get("id") for item in second_input if item.get("type") == "reasoning"
    } == {"rs_cur"}
    assert any(item.get("call_id") == "call_cur" for item in second_input)


async def test_client_400_without_history_reasoning_surfaces():
    client = _RejectingThenOkFake(
        _config(),
        LLMProviderError("HTTP 400 bad request", status_code=400, http_reject=True),
        [_OK_BODY],
    )
    plain = _request(
        [
            LLMConversationMessage(role="user", content="问题"),
            LLMConversationMessage(
                role="assistant", content="历史回答。",
                native_content=[dict(_HISTORY_MESSAGE_ONLY)],
            ),
            LLMConversationMessage(role="user", content="新问题"),
        ]
    )
    with pytest.raises(LLMProviderError):
        await client.complete(plain)
    # 无历史密文可剥：不重试。
    assert len(client.payloads) == 1


async def test_client_non_400_error_not_degrade_retried():
    client = _RejectingThenOkFake(
        _config(), LLMProviderError("HTTP 403 forbidden", status_code=403), [_OK_BODY]
    )
    with pytest.raises(LLMProviderError):
        await client.complete(_history_replay_request())
    assert len(client.payloads) == 1


async def test_client_degrade_retry_second_failure_surfaces():
    class _Always400Fake(FakeOpenAIResponsesClient):
        async def _post_json(self, url, headers, payload):
            self.payloads.append(payload)
            raise LLMProviderError("HTTP 400 bad request", status_code=400, http_reject=True)

    client = _Always400Fake(_config(), [])
    with pytest.raises(LLMProviderError):
        await client.complete(_history_replay_request())
    assert len(client.payloads) == 2


async def test_client_protocol_level_400_not_degrade_retried():
    """协议层归一的 400（failed/cancelled 终态、流致命码）不触发降级重试：
    该类失败与请求历史形状无关，重试只会加倍成本与延迟。"""
    client = _RejectingThenOkFake(
        _config(),
        LLMProviderError("Provider 响应未完成：cyber_policy", status_code=400),
        [_OK_BODY],
    )
    with pytest.raises(LLMProviderError):
        await client.complete(_history_replay_request())
    assert len(client.payloads) == 1


async def test_client_transport_error_not_degrade_retried():
    from quickquip.llm.provider.retry import RetryPolicy

    class _TransportFake(FakeOpenAIResponsesClient):
        def __init__(self, config):
            super().__init__(config, [])
            self.retry_policy = RetryPolicy(max_attempts=1)

        async def _post_json(self, url, headers, payload):
            self.payloads.append(payload)
            raise LLMProviderError("网络错误：断连", transport=True)

    client = _TransportFake(_config())
    with pytest.raises(LLMProviderError):
        await client.complete(_history_replay_request())
    # 传输错误走基座退避轨道，不触发降级重试。
    assert len(client.payloads) == 1


async def test_client_degrade_pure_reasoning_batch_gets_placeholder():
    """纯 reasoning 历史批次剥空后退通用表达并补占位（空 content item
    部分端点会拒）。"""
    client = _RejectingThenOkFake(
        _config(), LLMProviderError("HTTP 400 x", status_code=400, http_reject=True),
        [_OK_BODY],
    )
    request = _request(
        [
            LLMConversationMessage(role="user", content="旧问题"),
            LLMConversationMessage(
                role="assistant", content="", native_content=[
                    dict(_HISTORY_NATIVE[0]),
                ],
            ),
            LLMConversationMessage(role="user", content="新问题"),
        ]
    )
    await client.complete(request)
    second = client.payloads[1]["input"]
    assert not any(item.get("type") == "reasoning" for item in second)
    degraded = [item for item in second if item.get("role") == "assistant"]
    assert any(
        isinstance(item.get("content"), str) and item["content"].strip()
        for item in degraded
    ), "剥空批次必须有非空占位正文"


async def test_client_degrade_retry_metering_two_rows(monkeypatch):
    """降级重试的计量口径（有意为之）：两次 complete() 各落一行 usage
    （error + ok）——对应两次真实 HTTP 交互与两条 trace；与基座退避轨道
    "被吸收的失败不产生额外行"（test_provider_retry）是两条不同契约。"""
    from quickquip.llm.usage import drain_usage_tasks

    calls = []

    async def spy(
        client, request, response, started, stream_used, state,
        error_msg="", finished_at=None,
    ):
        calls.append((state, response is not None))

    monkeypatch.setattr("quickquip.llm.usage._record_usage", spy)
    client = _RejectingThenOkFake(
        _config(),
        LLMProviderError("HTTP 400 bad request", status_code=400, http_reject=True),
        [_OK_BODY],
    )
    await client.complete(_history_replay_request())
    await drain_usage_tasks()
    assert calls == [("error", False), ("ok", True)]


@pytest.mark.parametrize("placement", ["instructions", "developer_input"])
async def test_client_stream_400_history_reasoning_degrades_and_retries(placement):
    """流式主路径（生产默认）的降级重试：SSE 传输抛 HTTP 400 后剥历史
    reasoning 重试一次，非流式端点不被触碰。"""

    class _StreamRejectingThenOkFake(FakeOpenAIResponsesClient):
        def __init__(self, config, error, bodies):
            super().__init__(config, bodies)
            self.config.stream_enabled = True
            self.error = error
            self.stream_payloads: list[dict] = []

        async def _post_stream_sse(self, url, headers, payload):
            self.stream_payloads.append(payload)
            if self.error is not None:
                error = self.error
                self.error = None
                raise error
            # 复用非流式成功体构造流事件序列。
            body = self.response_bodies.pop(0)
            return [{"type": "response.completed", "response": body}]

    client = _StreamRejectingThenOkFake(
        _config(responses_system_prompt_placement=placement),
        LLMProviderError("HTTP 400 bad request", status_code=400, http_reject=True),
        [_OK_BODY],
    )
    response = await client.complete(_history_replay_request())
    assert response.text == "降级后回答"
    assert len(client.stream_payloads) == 2
    if placement == "developer_input":
        for payload in client.stream_payloads:
            assert payload["input"][0]["role"] == "developer"
            assert sum(i.get("role") == "developer" for i in payload["input"]) == 1
    assert not client.payloads, "非流式端点不被触碰"
    second = client.stream_payloads[1]["input"]
    assert not any(item.get("id") == "rs_hist" for item in second)
    assert any(item.get("id") == "rs_cur" for item in second)


# ── 内置 image_generation 条目（服务端注入工具） ──────────────────────────

_PNG_BASE64 = base64.b64encode(b"\x89PNG-fake-bytes").decode()

_IMAGE_CALL_ITEM = {
    "type": "image_generation_call",
    "id": "ig_1",
    "status": "completed",
    "size": "1024x1024",
    "output_format": "png",
    "result": _PNG_BASE64,
}

_TEXT_ITEM = {
    "type": "message",
    "role": "assistant",
    "content": [{"type": "output_text", "text": "画好了！", "annotations": []}],
}


def test_parse_body_extracts_image_generation_call():
    response = parse_responses_body(
        _completed_body([dict(_IMAGE_CALL_ITEM), dict(_TEXT_ITEM)]),
        provider_id="fake",
        fallback_model="gpt-test",
    )
    assert response.text == "画好了！"
    assert len(response.generated_images) == 1
    image = response.generated_images[0]
    assert image.data == b"\x89PNG-fake-bytes"
    assert image.media_type == "image/png"
    assert image.source == "responses.image_generation"
    # 图片条目剥除出原生回放批次：base64 不进 native_blocks
    assert [item["type"] for item in (response.native_blocks or [])] == ["message"]


def test_parse_body_image_generation_bad_payload_stripped_silently():
    output = [
        {"type": "image_generation_call", "id": "ig_1", "status": "failed", "result": "%%%"},
        dict(_TEXT_ITEM),
    ]
    response = parse_responses_body(
        _completed_body(output), provider_id="fake", fallback_model="gpt-test"
    )
    assert response.generated_images == []
    assert response.text == "画好了！"
    assert [item["type"] for item in (response.native_blocks or [])] == ["message"]


def test_parse_body_image_only_response_not_malformed():
    response = parse_responses_body(
        _completed_body([dict(_IMAGE_CALL_ITEM)]),
        provider_id="fake",
        fallback_model="gpt-test",
    )
    assert response.text == ""
    assert len(response.generated_images) == 1


def test_stream_fold_with_builtin_image_generation_events():
    terminal = _completed_body(
        [dict(_IMAGE_CALL_ITEM), dict(_TEXT_ITEM)], id="resp_ig"
    )
    chunks = [
        {"type": "response.created", "sequence_number": 0, "response": {"id": "resp_ig"}},
        {"type": "response.in_progress", "sequence_number": 1},
        {"type": "response.output_item.added", "sequence_number": 2, "output_index": 0},
        {
            "type": "response.image_generation_call.in_progress",
            "sequence_number": 3,
            "output_index": 0,
            "item_id": "ig_1",
        },
        {
            "type": "response.image_generation_call.generating",
            "sequence_number": 4,
            "output_index": 0,
            "item_id": "ig_1",
        },
        {
            "type": "response.image_generation_call.completed",
            "sequence_number": 5,
            "output_index": 0,
            "item_id": "ig_1",
        },
        {
            "type": "response.output_item.done",
            "sequence_number": 6,
            "output_index": 0,
            "item": dict(_IMAGE_CALL_ITEM),
        },
        {
            "type": "response.output_text.delta",
            "sequence_number": 7,
            "item_id": "msg_1",
            "output_index": 1,
            "content_index": 0,
            "delta": "画好了！",
        },
        {"type": "response.output_text.done", "sequence_number": 8, "text": "画好了！"},
        {"type": "response.completed", "sequence_number": 9, "response": terminal},
    ]
    response = _fold(chunks)
    assert response.text == "画好了！"
    assert len(response.generated_images) == 1
    assert response.generated_images[0].source == "responses.image_generation"
    assert [item["type"] for item in (response.native_blocks or [])] == ["message"]


def test_stream_relay_keepalive_events_tolerated_on_relay_profile():
    terminal = _completed_body(
        [
            {
                "type": "message",
                "role": "assistant",
                "content": [
                    {"type": "output_text", "text": "保活也画好了", "annotations": []}
                ],
            }
        ],
        id="resp_ka",
    )
    chunks = [
        {"type": "response.created", "sequence_number": 0, "response": {"id": "resp_ka"}},
        {"type": "response.in_progress", "sequence_number": 1},
        {"type": "keepalive", "sequence_number": 2},
        {"type": "keepalive", "sequence_number": 3},
        {
            "type": "response.output_text.delta",
            "sequence_number": 4,
            "item_id": "msg_1",
            "output_index": 0,
            "content_index": 0,
            "delta": "保活也画好了",
        },
        {"type": "response.output_text.done", "sequence_number": 5, "text": "保活也画好了"},
        {"type": "response.completed", "sequence_number": 6, "response": terminal},
    ]
    response = _fold(chunks, profile_id="codex-http-relay")
    assert response.text == "保活也画好了"


def test_stream_keepalive_on_public_profile_waits_for_terminal():
    chunks = [
        {"type": "response.created", "sequence_number": 0, "response": {"id": "resp_ka"}},
        {"type": "keepalive", "sequence_number": 1},
        {
            "type": "response.completed",
            "sequence_number": 2,
            "response": deepcopy(RESPONSES_TEXT_CHUNKS[-1]["response"]),
        },
    ]
    assert _fold(chunks, profile_id="openai-public").text == "你好，世界"


def test_reasoning_effort_request_scope_overrides_provider_config():
    """scope 覆盖档（request.reasoning_effort）优先于 provider 配置档。"""
    payload = _payload(
        _request(
            [LLMConversationMessage(role="user", content="hi")],
            reasoning_effort="low",
        ),
        _config(reasoning_effort="high"),
    )
    assert payload["reasoning"] == {"effort": "low", "summary": "auto"}


def _search_item(action=None):
    return {"type": "web_search_call", "id": "ws_1", "status": "completed",
            "action": action or {"type": "search", "queries": ["天气"],
                "sources": [{"type": "url", "url": "https://example.test/weather"}]}}


@pytest.mark.parametrize("action", [
    None, {"type": "open_page", "url": "https://example.test/weather"},
    {"type": "find_in_page", "url": "https://example.test/weather", "pattern": "天气"},
])
def test_search_response_preserves_native_items_and_replays(action):
    item = _search_item(action)
    message = {"type": "message", "role": "assistant", "content": [{
        "type": "output_text", "text": "天气晴朗。", "annotations": [{
            "type": "url_citation", "url": "https://example.test/weather",
            "title": "天气", "start_index": 0, "end_index": 4,
        }],
    }]}
    body = _completed_body([item, message])
    response = parse_responses_body(body, provider_id="fake", fallback_model="test")
    assert "https://example.test/weather" in response.text
    assert [(s.title, s.url) for s in response.web_search.sources] == [
        ("天气", "https://example.test/weather")]
    assert response.native_blocks == [item, message]
    replay = LLMConversationMessage(role="assistant", content=response.text,
                                   native_content=response.native_blocks)
    payload = _payload(_request([replay], allow_tool_calls=True, builtin_search=True),
                       _config(responses_profile="codex-relay-hosted-tools"))
    assert payload["input"] == [item, message]
    events = [
        {"type": "response.output_text.delta", "delta": "天气晴朗。"},
        {"type": "response.completed", "response": body},
    ]
    streamed = fold_stream_events(events, provider_id="fake", fallback_model="test",
                                  profile=resolve_profile("openai-public"))
    assert streamed.web_search == response.web_search


def test_hosted_search_include_follows_tool_gate():
    for enabled in (False, True):
        payload = _payload(_request([LLMConversationMessage(role="user", content="搜索")],
                                   allow_tool_calls=enabled, builtin_search=True),
                           _config(responses_profile="codex-relay-hosted-tools"))
        assert ("web_search_call.action.sources" in payload["include"]) == enabled
        assert "reasoning.encrypted_content" in payload["include"]


def test_hosted_profile_drops_web_search_and_rejects_replay_when_builtin_search_false():
    cfg = _config(responses_profile="codex-relay-hosted-tools")
    payload = _payload(
        _request([LLMConversationMessage(role="user", content="画一只猫")],
                 allow_tool_calls=True, builtin_search=False),
        cfg,
    )
    assert payload["tools"] == [{"type": "image_generation", "output_format": "png"}]
    assert "web_search_call.action.sources" not in payload["include"]

    replay = LLMConversationMessage(role="assistant", content="", native_content=[_search_item()])
    with pytest.raises(LLMProviderError, match="搜索未启用"):
        _payload(_request([replay], allow_tool_calls=True, builtin_search=False), cfg)


@pytest.mark.parametrize(
    "action",
    [
        {},
        "bad",
        123,
        {"type": ""},
        {"type": "   "},
        {"type": "search", "queries": "bad"},
        {"type": "search", "queries": [123]},
        {"type": "search", "sources": "bad"},
        {"type": "open_page", "url": 123},
        {"type": "find_in_page", "url": "https://example.test/weather"},
    ],
)
def test_search_rejects_malformed_actions(action):
    item = {"type": "web_search_call", "id": "ws_1", "status": "completed", "action": action}
    message = {
        "type": "message", "role": "assistant",
        "content": [{"type": "output_text", "text": "正文"}],
    }
    with pytest.raises(LLMProviderError, match="畸形 web_search_call"):
        parse_responses_body(
            _completed_body([item, message]), provider_id="fake", fallback_model="test"
        )


@pytest.mark.parametrize(
    ("search_item", "expected_call_meta"),
    [
        (
            {"type": "web_search_call", "id": "ws_missing", "status": "completed"},
            {"type": "web_search_call"},
        ),
        (
            {"type": "web_search_call", "id": "ws_null", "status": "completed", "action": None},
            {"type": "web_search_call"},
        ),
        (
            {
                "type": "web_search_call",
                "id": "ws_opaque",
                "status": "completed",
                "action": {"type": "other", "extra_secret": "do-not-copy"},
            },
            {"type": "web_search_call", "action": {"type": "other"}},
        ),
    ],
)
def test_search_accepts_optional_and_opaque_actions_and_demotes_cross_turn(
    search_item, expected_call_meta, caplog
):
    message = {
        "type": "message",
        "role": "assistant",
        "content": [{"type": "output_text", "text": "完成"}],
    }
    body = _completed_body([deepcopy(search_item), message])
    with caplog.at_level("WARNING"):
        response = parse_responses_body(body, provider_id="fake", fallback_model="test")
    assert response.text == "完成"
    assert response.web_search is not None
    assert response.web_search.queries == []
    assert response.web_search.sources == []
    assert response.web_search.raw_metadata["calls"] == [expected_call_meta]
    assert blocks_replay_valid(response.native_blocks) is False
    if isinstance(search_item.get("action"), dict):
        assert any("opaque web_search_call action type" in r.message for r in caplog.records)

    events = [
        {"type": "response.output_item.done", "output_index": 0, "item": deepcopy(search_item)},
        {"type": "response.output_text.delta", "delta": "完成"},
        {"type": "response.output_item.done", "output_index": 1, "item": deepcopy(message)},
        {"type": "response.completed", "response": deepcopy(body)},
    ]
    streamed = fold_stream_events(
        events,
        provider_id="fake",
        fallback_model="test",
        profile=resolve_profile("codex-relay-hosted-tools"),
    )
    assert streamed.text == "完成"
    assert streamed.web_search == response.web_search

    # 循环内续接（含 reasoning 与本地 function_call）：保留原序，显式 action=None 发包时省略。
    reasoning = {"type": "reasoning", "summary": [], "encrypted_content": "enc_1"}
    fn_call = {
        "type": "function_call",
        "call_id": "call_1",
        "name": "get_identity",
        "arguments": "{}",
    }
    native_batch = [reasoning, deepcopy(search_item), fn_call]
    messages = [
        LLMConversationMessage(role="assistant", content="", native_content=native_batch),
        LLMConversationMessage(role="tool", content="ok", tool_call_id="call_1"),
    ]
    payload = _payload(
        _request(messages, allow_tool_calls=True, builtin_search=True),
        _config(responses_profile="codex-relay-hosted-tools"),
    )
    replayed_ws = payload["input"][1]
    assert replayed_ws["id"] == search_item["id"]
    if search_item.get("action") is None:
        assert "action" not in replayed_ws
    else:
        assert replayed_ws["action"] == search_item["action"]
    # 发送副本裁剪不影响原始 native_content
    assert ("action" in native_batch[1]) == ("action" in search_item)


def test_search_optional_action_with_generated_image_and_empty_text():
    items = [
        {
            "type": "web_search_call", "id": "ws_0", "status": "completed",
            "action": {"type": "search", "query": "ref query", "queries": ["ref query"]},
        },
        {
            "type": "web_search_call", "id": "ws_1", "status": "completed",
            "action": {
                "type": "search",
                "query": "details",
                "queries": ["details"],
                "sources": [{"type": "url", "url": "https://example.test/gallery"}],
            },
        },
        {
            "type": "web_search_call", "id": "ws_2", "status": "completed",
            "action": {"type": "open_page", "url": "https://example.test/gallery"},
        },
        {"type": "web_search_call", "id": "ws_3", "status": "completed"},
        {"type": "web_search_call", "id": "ws_4", "status": "completed"},
        {**_IMAGE_CALL_ITEM, "action": "edit"},
        {
            "type": "message", "role": "assistant", "status": "completed",
            "content": [{"type": "output_text", "text": "", "annotations": []}],
        },
    ]
    body = _completed_body(items)
    parsed = parse_responses_body(body, provider_id="fake", fallback_model="test")
    assert parsed.text == ""
    assert len(parsed.generated_images) == 1
    assert sum(b.get("type") == "web_search_call" for b in parsed.native_blocks) == 5
    assert parsed.web_search is not None
    assert parsed.web_search.queries == ["ref query", "details"]
    assert [s.url for s in parsed.web_search.sources] == ["https://example.test/gallery"]
    assert len(parsed.web_search.raw_metadata["calls"]) == 5
    assert parsed.web_search.raw_metadata["calls"][3] == {"type": "web_search_call"}
    assert blocks_replay_valid(parsed.native_blocks) is False

    def _done(seq: int, idx: int) -> dict:
        return {
            "type": "response.output_item.done",
            "sequence_number": seq,
            "output_index": idx,
            "item": items[idx],
        }

    events = [
        {"type": "response.created", "sequence_number": 0, "response": {"status": "in_progress"}},
        _done(1, 0),
        _done(2, 1),
        _done(3, 2),
        {
            "type": "response.web_search_call.in_progress",
            "sequence_number": 4, "item_id": "ws_3", "output_index": 3,
        },
        {
            "type": "response.web_search_call.searching",
            "sequence_number": 5, "item_id": "ws_3", "output_index": 3,
        },
        {
            "type": "response.web_search_call.completed",
            "sequence_number": 6, "item_id": "ws_3", "output_index": 3,
        },
        _done(7, 3),
        _done(8, 4),
        {"type": "keepalive", "sequence_number": 9},
        _done(10, 5),
        _done(11, 6),
        {"type": "response.completed", "sequence_number": 12, "response": body},
    ]
    streamed = fold_stream_events(
        events,
        provider_id="fake",
        fallback_model="test",
        profile=resolve_profile("codex-relay-hosted-tools"),
    )
    assert len(streamed.generated_images) == 1
    assert streamed.text == ""
    assert streamed.web_search == parsed.web_search


def test_search_action_null_queries_and_sources_accepted():
    item = {
        "type": "web_search_call",
        "id": "ws_1",
        "status": "completed",
        "action": {"type": "search", "query": "天气", "queries": None, "sources": None},
    }
    message = {
        "type": "message",
        "role": "assistant",
        "content": [{"type": "output_text", "text": "晴"}],
    }
    response = parse_responses_body(
        _completed_body([item, message]), provider_id="fake", fallback_model="test"
    )
    assert response.text == "晴"
    assert response.web_search is not None
    assert response.web_search.queries == ["天气"]
    assert response.web_search.sources == []
    assert blocks_replay_valid(response.native_blocks) is True

    replay = LLMConversationMessage(
        role="assistant", content=response.text, native_content=response.native_blocks
    )
    payload = _payload(
        _request([replay], allow_tool_calls=True, builtin_search=True),
        _config(responses_profile="codex-relay-hosted-tools"),
    )
    replayed_action = payload["input"][0]["action"]
    assert replayed_action == {"type": "search", "query": "天气"}
    # 发送副本裁剪不影响原始 native_blocks
    assert response.native_blocks[0]["action"]["queries"] is None
    assert response.native_blocks[0]["action"]["sources"] is None


def test_relay_search_and_function_call_reconcile_and_pair_replay():
    items = [_search_item(), {"type": "function_call", "call_id": "call_1",
                             "name": "get_identity", "arguments": "{}"}]
    body = _completed_body(items)
    events = [{"type": "response.output_item.done", "output_index": i, "item": item}
              for i, item in enumerate(items)]
    events.append({"type": "response.completed", "response": body})
    response = fold_stream_events(events, provider_id="fake", fallback_model="test",
                                 profile=resolve_profile("codex-relay-hosted-tools"))
    assert [c.id for c in response.tool_calls] == ["call_1"]
    assert response.web_search.queries == ["天气"]
    messages = [LLMConversationMessage(role="assistant", content="",
                                      native_content=response.native_blocks),
                LLMConversationMessage(role="tool", content="结果", tool_call_id="call_1")]
    request = _request(messages, allow_tool_calls=True, builtin_search=True)
    config = _config(responses_profile="codex-relay-hosted-tools")
    original = _payload(request, config)
    assert original["input"][:2] == items
    config.responses_system_prompt_placement = "developer_input"
    prefixed = _payload(request, config)
    assert prefixed["input"][1:] == original["input"]
    assert prefixed["tools"] == original["tools"]
    assert prefixed["include"] == original["include"]
    corrupted = deepcopy(events)
    corrupted[-1]["response"] = deepcopy(body)
    corrupted[-1]["response"]["output"][0]["id"] = "other"
    with pytest.raises(LLMProviderError):
        fold_stream_events(corrupted, provider_id="fake", fallback_model="test",
                           profile=resolve_profile("codex-relay-hosted-tools"))


def test_search_action_sources_provide_links_without_annotations():
    response = parse_responses_body(_completed_body([
        _search_item(), {"type": "message", "role": "assistant", "content": [
            {"type": "output_text", "text": "晴朗"}]}]),
        provider_id="fake", fallback_model="test")
    from quickquip.llm.rendering import append_web_search_source_block
    delivered = append_web_search_source_block(response.text, response.web_search)
    assert "https://example.test/weather" in delivered
    assert delivered.count("来源：") == 1


@pytest.mark.parametrize("field", ["status", "action_type"])
@pytest.mark.parametrize("value", [[], {}, 1, None])
async def test_malformed_search_enum_does_not_fall_back_to_second_request(field, value):
    item = _search_item()
    if field == "status":
        item["status"] = value
    else:
        item["action"]["type"] = value
    body = _completed_body([item])
    with pytest.raises(LLMProviderError):
        parse_responses_body(body, provider_id="fake", fallback_model="test")

    class MalformedSearchClient(OpenAIResponsesProviderClient):
        fallback_calls = 0

        async def _complete_stream(self, request):
            return fold_stream_events([{"type": "response.completed", "response": body}],
                                      provider_id="fake", fallback_model="test",
                                      profile=resolve_profile("codex-relay-hosted-tools"))

        async def _complete_non_stream(self, request):
            self.fallback_calls += 1
            raise AssertionError("Malformed semantic output must not dispatch another request")

    client = MalformedSearchClient(_config(stream_enabled=True))
    with pytest.raises(LLMProviderError):
        await client.complete(_request([LLMConversationMessage("user", "搜索")]))
    assert client.fallback_calls == 0


@pytest.mark.parametrize(("fragment", "title", "label"), [
    ("\ue200cite\ue202turn0search0\ue201", "天气来源", "天气来源"),
    ("\ue200cite\ue202turn0search0\ue201", "", "来源"),
    ("天气晴朗", "不同的来源标题", "天气晴朗"),
])
def test_citation_marker_uses_title_and_plain_text_is_preserved(fragment, title, label):
    from quickquip.llm.provider.openai_responses.web_search import cited_text
    prefix, suffix = "开头：", "。后文保留"
    text = prefix + fragment + suffix
    part = {"type": "output_text", "text": text, "annotations": [{
        "type": "url_citation", "url": "https://example.test/weather", "title": title,
        "start_index": len(prefix), "end_index": len(prefix) + len(fragment),
    }]}
    assert cited_text(part) == prefix + label + " (https://example.test/weather)" + suffix
    assert part["text"] == text


@pytest.mark.parametrize("allowed,search", [(False, False), (False, True), (True, False)])
def test_disabled_search_cannot_replay_native_batch(allowed, search):
    messages = [LLMConversationMessage(role="assistant", content="回答",
                                      native_content=[_search_item()])]
    with pytest.raises(LLMProviderError, match="搜索未启用"):
        _payload(_request(messages, allow_tool_calls=allowed, builtin_search=search),
                 _config(responses_profile="codex-relay-hosted-tools"))


def test_search_sources_render_once_with_total_supplement_budget():
    from quickquip.llm.rendering import append_web_search_source_block
    item = _search_item({"type": "search", "query": "single query", "sources": [
        {"type": "url", "url": f"https://example.test/{n}"} for n in range(6)]})
    item["encrypted_content"] = "opaque-search-token"
    original = deepcopy(item)
    response = parse_responses_body(_completed_body([item, {
        "type": "message", "role": "assistant", "content": [
            {"type": "output_text", "text": "回答 https://example.test/0"}]}]),
        provider_id="fake", fallback_model="test")
    assert response.web_search.queries == ["single query"]
    assert "来源：" not in response.text
    delivered = append_web_search_source_block(response.text, response.web_search)
    assert delivered.count("来源：") == 1
    assert delivered.count("https://") == 4
    payload = _payload(_request([LLMConversationMessage(
        role="assistant", content=delivered, native_content=response.native_blocks)],
        allow_tool_calls=True, builtin_search=True),
        _config(responses_profile="codex-relay-hosted-tools"))
    assert payload["input"][0] == original


@pytest.mark.parametrize("extra", [
    {"input": [_search_item()]}, {"tools": [{"type": "web_search"}]},
    {"tools": [None]}, {"tools": [{"type": []}]}, {"input": "bad"},
    {"include": ["web_search_call.action.sources"]},
])
async def test_final_body_overrides_cannot_enable_search(extra, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    client = OpenAIResponsesProviderClient(_config(extra_body=extra))
    with pytest.raises(LLMProviderError):
        await client._build_request_parts(_request([
            LLMConversationMessage(role="user", content="hello")]))


@pytest.mark.parametrize("alias", ["web_search_preview", "web_search_preview_2025_03_11"])
async def test_final_body_cannot_enable_search_through_preview_alias(alias, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    client = OpenAIResponsesProviderClient(_config(extra_body={"tools": [{"type": alias}]}))
    with pytest.raises(LLMProviderError):
        await client._build_request_parts(_request([
            LLMConversationMessage(role="user", content="hello")], allow_tool_calls=True))


# ── responses-plaintext-reasoning（Issue #355）──────────────────────────────


def _plaintext_reasoning_item(
    text: str = "合成推理文本",
    *,
    summary: list[dict[str, object]] | None = None,
    encrypted_content: str | None = None,
) -> dict[str, object]:
    item: dict[str, object] = {
        "type": "reasoning",
        "id": "rs_plain",
        "summary": [] if summary is None else summary,
        "content": [{"type": "reasoning_text", "text": text}],
    }
    if encrypted_content is not None:
        item["encrypted_content"] = encrypted_content
    return item


def test_plaintext_reasoning_profile_contract_and_payload():
    profile = resolve_profile("responses-plaintext-reasoning")
    assert profile.allow_plaintext_reasoning is True
    assert profile.service_tier is None
    assert profile.wire_efforts == frozenset({"low", "medium", "high", "xhigh"})
    assert profile.recognize_relay_events is False
    assert profile.reconcile_relay_items is False
    assert profile.hosted_tools == frozenset()
    for other_id in (
        "openai-public",
        "codex-http-relay",
        "codex-relay-hosted-tools",
        "codex-relay-standalone-search",
    ):
        assert resolve_profile(other_id).allow_plaintext_reasoning is False

    payload = _payload(
        _request([LLMConversationMessage(role="user", content="hi")], reasoning_effort="max"),
        _config(responses_profile="responses-plaintext-reasoning"),
    )
    assert "service_tier" not in payload
    assert payload["store"] is False
    assert payload["include"] == ["reasoning.encrypted_content"]
    assert payload["reasoning"] == {"effort": "xhigh", "summary": "auto"}


def test_plaintext_reasoning_parse_completed_incomplete_and_hybrid():
    profile = resolve_profile("responses-plaintext-reasoning")
    completed = _completed_body([
        _plaintext_reasoning_item("先核对条件"),
        {
            "type": "message",
            "id": "msg_1",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "正常回复正文"}],
        },
    ])
    response = parse_responses_body(
        completed, provider_id="cmdc", fallback_model="m", profile=profile
    )
    assert response.text == "正常回复正文"
    assert response.finish_reason == "completed"
    assert response.thinking_blocks == [
        {"type": "reasoning", "reasoning_content": "先核对条件"}
    ]

    incomplete = _completed_body(
        [_plaintext_reasoning_item("思考耗尽上限")],
        status="incomplete",
        incomplete_details={"reason": "max_output_tokens"},
        usage={
            "input_tokens": 100,
            "output_tokens": 800,
            "output_tokens_details": {"reasoning_tokens": 797},
        },
    )
    truncated = parse_responses_body(
        incomplete, provider_id="cmdc", fallback_model="m", profile=profile
    )
    assert truncated.finish_reason == "length"
    assert truncated.text == ""
    assert truncated.output_tokens == 800
    assert truncated.thinking_tokens == 797

    hybrid = _completed_body([
        _plaintext_reasoning_item(
            "详细明文推理",
            summary=[{"type": "summary_text", "text": "简短摘要"}],
        ),
        {
            "type": "message",
            "id": "msg_2",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "正文"}],
        },
    ])
    hybrid_resp = parse_responses_body(
        hybrid, provider_id="cmdc", fallback_model="m", profile=profile
    )
    assert hybrid_resp.thinking_blocks == [
        {"type": "reasoning", "reasoning_content": "简短摘要"},
        {"type": "reasoning_text", "reasoning_content": "详细明文推理"},
    ]


@pytest.mark.parametrize(
    "profile_id",
    [
        "openai-public",
        "codex-http-relay",
        "codex-relay-hosted-tools",
        "codex-relay-standalone-search",
    ],
)
def test_existing_profiles_still_reject_plaintext_reasoning(profile_id):
    body = _completed_body([
        _plaintext_reasoning_item(),
        {
            "type": "message",
            "id": "msg_1",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "正文"}],
        },
    ])
    with pytest.raises(LLMProviderError, match="reasoning content"):
        parse_responses_body(
            body, provider_id="fake", fallback_model="m", profile=resolve_profile(profile_id)
        )


@pytest.mark.parametrize(
    "bad_content",
    [
        "raw-string",
        [{"type": "output_text", "text": "wrong-type"}],
        [{"type": "reasoning_text", "text": 123}],
        ["not-a-dict"],
    ],
)
def test_plaintext_reasoning_profile_rejects_malformed_content(bad_content):
    body = _completed_body([
        {"type": "reasoning", "id": "rs_bad", "summary": [], "content": bad_content},
        {
            "type": "message",
            "id": "msg_1",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "正文"}],
        },
    ])
    with pytest.raises(LLMProviderError, match="reasoning content"):
        parse_responses_body(
            body,
            provider_id="cmdc",
            fallback_model="m",
            profile=resolve_profile("responses-plaintext-reasoning"),
        )


@pytest.mark.parametrize(
    ("delta_event", "done_event"),
    [
        ("response.reasoning_text.delta", "response.reasoning_text.done"),
        ("response.reasoning.delta", "response.reasoning.done"),
    ],
)
def test_stream_plaintext_reasoning_official_and_cmd_aliases(delta_event, done_event):
    terminal = _completed_body([
        _plaintext_reasoning_item(
            "第一段第二段",
            summary=[{"type": "summary_text", "text": "摘要A"}],
        ),
        {
            "type": "message",
            "id": "msg_1",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "最终回答"}],
        },
    ])
    events = [
        {"type": "response.created", "sequence_number": 0},
        {"type": "response.reasoning_summary_text.delta", "sequence_number": 1, "delta": "摘要A"},
        {"type": "response.reasoning_summary_text.done", "sequence_number": 2},
        {"type": delta_event, "sequence_number": 3, "delta": "第一段"},
        {"type": delta_event, "sequence_number": 4, "delta": "第二段"},
        {"type": done_event, "sequence_number": 5},
        {"type": "response.output_text.delta", "sequence_number": 6, "delta": "最终回答"},
        {"type": "response.completed", "sequence_number": 7, "response": terminal},
    ]
    response = _fold(events, profile_id="responses-plaintext-reasoning")
    assert response.text == "最终回答"
    assert response.thinking_blocks == [
        {"type": "reasoning", "reasoning_content": "摘要A"},
        {"type": "reasoning_text", "reasoning_content": "第一段第二段"},
    ]

    tampered = deepcopy(events)
    tampered[4]["delta"] = "被篡改"
    with pytest.raises(LLMProviderError, match="明文 reasoning"):
        _fold(tampered, profile_id="responses-plaintext-reasoning")


def test_plaintext_reasoning_tool_loop_replay_and_owner_isolation():
    from quickquip.llm.provider.openai_responses.response import blocks_replay_valid
    from quickquip.llm.provider.owner import profile_fingerprint

    plain_loop_blocks = [
        _plaintext_reasoning_item("先查资料"),
        {
            "type": "function_call",
            "call_id": "call_1",
            "name": "get_identity",
            "arguments": '{"query":"a"}',
        },
    ]
    messages = [
        LLMConversationMessage(role="user", content="查一下"),
        LLMConversationMessage(role="assistant", native_content=plain_loop_blocks),
        LLMConversationMessage(
            role="tool", tool_call_id="call_1", tool_name="get_identity", content="ok"
        ),
    ]
    payload = _payload(
        _request(messages),
        _config(responses_profile="responses-plaintext-reasoning"),
    )
    assert payload["input"][1] == plain_loop_blocks[0]
    assert payload["input"][2] == plain_loop_blocks[1]

    with pytest.raises(LLMProviderError, match="reasoning content"):
        _payload(_request(messages), _config(responses_profile="openai-public"))

    # 无 encrypted_content 的明文 reasoning 在已关闭历史不具备原生回放资格，退回通用投影。
    assert blocks_replay_valid(plain_loop_blocks) is False
    # 同时携带有效密文和合法 reasoning_text 时，允许同 Profile 归属下原生回放。
    hybrid_blocks = [
        _plaintext_reasoning_item("先查资料", encrypted_content="cipher_xyz"),
        plain_loop_blocks[1],
    ]
    assert blocks_replay_valid(hybrid_blocks) is True
    assert profile_fingerprint(_config(responses_profile="openai-public")) != (
        profile_fingerprint(_config(responses_profile="responses-plaintext-reasoning"))
    )


def test_responses_optional_temperature_omitted_when_none():
    messages = [LLMConversationMessage(role="user", content="hi")]
    payload_none = _payload(_request(messages, temperature=None))
    assert "temperature" not in payload_none

    payload_zero = _payload(_request(messages, temperature=0.0))
    assert payload_zero["temperature"] == 0.0


@pytest.mark.parametrize("event_type", ["error", "response.failed"])
@pytest.mark.parametrize("code", ["server_error", "insufficient_quota"])
def test_gap_before_error_preserves_classification(event_type, code, caplog):
    error = {"code": code, "message": "provider detail"}
    body = {"error": error}
    event = body if event_type == "error" else {"response": body}
    with pytest.raises(LLMProviderError, match=code) as exc:
        _fold([{"type": "response.created", "sequence_number": 0},
               {"type": "response.in_progress", "sequence_number": 2},
               {"type": event_type, "sequence_number": 4, **event}], "codex-http-relay")
    if code == "insufficient_quota":
        assert exc.value.status_code == 400
    elif event_type == "error":
        assert exc.value.transport
    else:
        assert exc.value.status_code == 500
    assert "outcome=rejected reason=upstream_failure" in caplog.text
    assert "gaps=2 first_expected=1 first_received=2" in caplog.text
    assert code not in caplog.text
    assert error["message"] not in caplog.text


@pytest.mark.parametrize("damage", ["missing_done", "partial", "text", "args", "duplicate",
                                    "backwards", "bool", "missing_output", "missing_index"])
def test_relay_gap_requires_complete_matching_output(damage):
    chunks = deepcopy(RESPONSES_TEXT_CHUNKS)
    terminal = chunks.pop()
    output = terminal["response"]["output"]
    output.append({"type": "function_call", "name": "read", "arguments": "{}", "call_id": "c"})
    chunks.extend([
        {"type": "response.output_item.done", "sequence_number": 6,
         "output_index": 0, "item": deepcopy(output[0])},
        {"type": "response.function_call_arguments.delta", "sequence_number": 7,
         "output_index": 1, "delta": "{}"},
        {"type": "response.output_item.done", "sequence_number": 8,
         "output_index": 1, "item": deepcopy(output[1])},
        {**terminal, "sequence_number": 9},
    ])
    if damage == "missing_done":
        chunks.pop(-2)
    elif damage == "partial":
        del output[1]["arguments"]
    elif damage == "missing_output":
        output.clear()
    elif damage == "text":
        chunks[2]["delta"] = "错"
    elif damage == "args":
        chunks[-3]["delta"] = "{"
    elif damage == "missing_index":
        del chunks[-2]["output_index"]
    else:
        chunks[-2]["sequence_number"] = {"bool": True, "duplicate": 7, "backwards": 3}[damage]
    with pytest.raises(LLMProviderError, match="流畸形"):
        _fold(chunks, "codex-http-relay")


@pytest.mark.parametrize("sequence", [0, 2])
@pytest.mark.parametrize("event", [
    {"type": "response.incomplete", "response": {"status": "incomplete", "output": [{"type": []}]}},
    {"type": "response.failed", "response": {"error": {"code": []}}},
    {"type": "error", "error": {"code": {}}},
])
async def test_invalid_terminal_types_do_not_trigger_nonstream_retry(sequence, event):
    class InvalidTerminalClient(OpenAIResponsesProviderClient):
        fallback_calls = 0

        async def _complete_stream(self, request):
            return _fold([{**event, "sequence_number": sequence}], "codex-http-relay")

        async def _complete_non_stream(self, request):
            self.fallback_calls += 1
            raise AssertionError("Malformed terminals must not cause a second request")

    client = InvalidTerminalClient(_config(stream_enabled=True))
    with pytest.raises(LLMProviderError):
        await client.complete(_request([LLMConversationMessage("user", "test")]))
    assert client.fallback_calls == 0


def _shared_text_sequence():
    chunks = deepcopy(RESPONSES_TEXT_CHUNKS)
    terminal = chunks.pop()
    item = terminal["response"]["output"][0]
    item["id"] = "msg_1"
    chunks[-1].update(sequence_number=3, item_id="msg_1", output_index=0, content_index=0)
    chunks.extend([
        {"type": "response.output_item.done", "sequence_number": 4, "output_index": 0,
         "item": deepcopy(item)},
        terminal,
    ])
    return chunks


def test_verified_text_done_can_share_sequence_only_on_relay(caplog):
    caplog.set_level("DEBUG", logger=fold_stream_events.__module__)
    chunks = _shared_text_sequence()
    assert _fold(chunks, "codex-http-relay").text == "你好，世界"
    with pytest.raises(LLMProviderError, match="序号"):
        _fold(chunks, "openai-public")
    fold_logs = [r for r in caplog.records if r.name == fold_stream_events.__module__]
    verified, rejected = fold_logs
    assert verified.levelno == logging.DEBUG
    assert "outcome=verified reason=verified" in verified.getMessage()
    assert "shared_text_done=True" in verified.getMessage()
    assert rejected.levelno == logging.WARNING
    assert "outcome=rejected reason=invalid_sequence" in rejected.getMessage()
    for value in ("你好，世界", "msg_1", "fake", "gpt-test"):
        assert all(value not in record.getMessage() for record in fold_logs)


def test_stream_fold_log_failure_preserves_business_result(monkeypatch):
    def fail_log(*args, **kwargs):
        raise RuntimeError("sink unavailable")

    monkeypatch.setattr(
        f"{fold_stream_events.__module__}.logger.log", fail_log,
    )
    assert _fold(RESPONSES_TEXT_CHUNKS).text == "你好，世界"
    with pytest.raises(LLMProviderError) as exc:
        _fold([])
    assert exc.value.transport


def test_shared_text_sequence_after_a_completed_reasoning_item():
    chunks = _shared_text_sequence()
    for event in chunks[2:]:
        event["sequence_number"] += 1
        if "output_index" in event:
            event["output_index"] += 1
    reasoning = {
        "type": "reasoning", "id": "rs_first", "summary": [],
        "encrypted_content": "synthetic-reasoning",
    }
    chunks.insert(2, {
        "type": "response.output_item.done", "sequence_number": 2,
        "output_index": 0, "item": deepcopy(reasoning),
    })
    chunks[-1]["response"]["output"].insert(0, reasoning)

    response = _fold(chunks, "codex-http-relay")
    assert response.text == "你好，世界"
    assert response.native_blocks == chunks[-1]["response"]["output"]


@pytest.mark.parametrize("sequence_gap", [False, True])
@pytest.mark.parametrize("repeated_summary", [False, True])
def test_relay_summary_reconciliation_four_cell_matrix(sequence_gap, repeated_summary, caplog):
    caplog.set_level(logging.WARNING, logger="quickquip.llm.provider.openai_responses.stream")
    summary = [{"type": "summary_text", "text": "Checked sources"}]
    items = [
        {"type": "reasoning", "id": "rs_a", "summary": [], "encrypted_content": "opaque-a"},
        {"type": "reasoning", "id": "rs_b", "summary": summary, "encrypted_content": "opaque-b"},
        {"type": "message", "id": "msg_a", "role": "assistant", "content": [
            {"type": "output_text", "text": "Here is the result."},
        ]},
    ]
    events = [
        {"type": "response.created"},
        {"type": "response.reasoning_summary_text.delta", "item_id": "rs_b", "output_index": 1,
         "summary_index": 0, "delta": "Checked sources"},
        {"type": "response.output_text.delta", "item_id": "msg_a", "output_index": 2,
         "content_index": 0, "delta": "Here is the result."},
    ]
    for position, item in enumerate(items):
        events.append({"type": "response.output_item.done", "output_index": position, "item": item})
    terminal_items = deepcopy(items)
    if repeated_summary:
        terminal_items[0]["summary"] = [{"text": "Checked sources", "type": "summary_text"}]
    events.append({"type": "response.completed", "response": _completed_body(terminal_items)})
    for sequence, event in enumerate(events):
        event["sequence_number"] = sequence + int(sequence_gap and sequence > 0)

    snapshot = deepcopy(events)
    response = _fold(events, "codex-http-relay")
    assert events == snapshot  # Original trace payload stays untouched.
    assert response.text == "Here is the result."
    assert response.native_blocks == items
    assert response.thinking_blocks == [
        {"type": "reasoning", "reasoning_content": "Checked sources"}
    ]
    assert response.tool_calls == []
    if sequence_gap or repeated_summary:
        (record,) = caplog.records
        assert record.levelno == logging.WARNING
        assert "outcome=verified reason=verified" in record.getMessage()
        assert f"reconciled_duplicate_summary={repeated_summary}" in record.getMessage()
        if sequence_gap:
            assert "gaps=1 first_expected=1 first_received=2" in record.getMessage()
        for private_value in ("Checked sources", "Here is the result.", "opaque-a", "rs_b"):
            assert private_value not in record.getMessage()

    if repeated_summary:
        for non_relay in ("openai-public", "responses-plaintext-reasoning"):
            with pytest.raises(LLMProviderError):
                _fold(deepcopy(events), non_relay)


@pytest.mark.parametrize("damage", [
    "item_id", "content_index", "output_index", "bool_index", "first_delta", "done_text",
    "missing_index", "missing_done", "partial_terminal", "other_item", "backwards",
    "not_adjacent", "duplicate_delta", "wrong_part", "empty_id", "missing_text",
    "finished_item", "incomplete", "later_delta",
])
def test_unverified_shared_sequence_fails_closed(damage):
    chunks = _shared_text_sequence()
    done, item, terminal = chunks[-3:]
    if damage in ("item_id", "content_index", "output_index"):
        done[damage] = "other" if damage == "item_id" else 1
    elif damage == "bool_index":
        done["content_index"] = False
    elif damage == "first_delta":
        chunks[2]["item_id"] = "other"
    elif damage == "done_text":
        done["text"] = "，世界"
    elif damage == "missing_index":
        del item["output_index"]
    elif damage == "missing_done":
        chunks.pop(-2)
    elif damage == "partial_terminal":
        terminal["response"]["output"] = []
    elif damage == "other_item":
        item["item"]["id"] = terminal["response"]["output"][0]["id"] = "other"
    elif damage == "backwards":
        done["sequence_number"] = 2
    elif damage == "not_adjacent":
        chunks.insert(-3, {"type": "response.metadata"})
    elif damage == "duplicate_delta":
        chunks.insert(-3, dict(chunks[3], delta=""))
    elif damage == "wrong_part":
        for event in chunks[2:5]:
            event["content_index"] = 1
    elif damage == "empty_id":
        for event in chunks[2:5]:
            event["item_id"] = ""
        item["item"]["id"] = terminal["response"]["output"][0]["id"] = ""
    elif damage == "finished_item":
        chunks.pop(-2)
        chunks.insert(2, item)
        for index, event in enumerate(chunks[:5]):
            event["sequence_number"] = index
        done["sequence_number"] = 4
    elif damage == "incomplete":
        terminal["type"] = "response.incomplete"
        terminal["response"]["status"] = "incomplete"
    elif damage == "later_delta":
        chunks.insert(-2, dict(chunks[3], sequence_number=4, delta=""))
        item["sequence_number"] = 5
        terminal["sequence_number"] = 6
    elif damage == "missing_text":
        del done["text"]
    with pytest.raises(LLMProviderError):
        _fold(chunks, "codex-relay-hosted-tools")


@pytest.mark.parametrize(("item_id", "content_index"), [("other", 0), ("other", 1), ("msg_1", 1)])
def test_shared_sequence_checks_later_parts_even_when_combined_text_matches(item_id, content_index):
    chunks = _shared_text_sequence()
    for message in (chunks[-2]["item"], chunks[-1]["response"]["output"][0]):
        message["content"].append({"type": "output_text", "text": "！"})
    chunks.insert(-2, dict(chunks[3], sequence_number=4, delta="！",
                           item_id=item_id, content_index=content_index))
    chunks[-2]["sequence_number"] = 5
    chunks[-1]["sequence_number"] = 6
    if item_id == "msg_1":
        assert _fold(chunks, "codex-http-relay").text == "你好，世界！"
    else:
        with pytest.raises(LLMProviderError):
            _fold(chunks, "codex-http-relay")


# ── PR 3a: 统一条目/分段坐标校验与限定空保活隔离 ──────────────────────────────


def _keepalive_stream(prelude_overrides: dict | None = None) -> list[dict]:
    prelude: dict = {
        "type": "response.output_text.delta",
        "item_id": "SSE-Keep-Alive",
        "output_index": 0,
        "content_index": 0,
        "delta": "",
        "SSE-Keep-Alive": True,
    }
    if prelude_overrides:
        prelude.update(prelude_overrides)
    msg = {
        "type": "message",
        "id": "msg_ka_1",
        "role": "assistant",
        "status": "completed",
        "content": [{"type": "output_text", "text": "保活正文", "annotations": []}],
    }
    return [
        prelude,
        {"type": "response.created", "sequence_number": 0},
        {
            "type": "response.output_item.added",
            "sequence_number": 1,
            "output_index": 0,
            "item": msg,
        },
        {
            "type": "response.output_text.delta",
            "sequence_number": 2,
            "output_index": 0,
            "content_index": 0,
            "item_id": "msg_ka_1",
            "delta": "保活正文",
        },
        {
            "type": "response.output_text.done",
            "sequence_number": 3,
            "output_index": 0,
            "content_index": 0,
            "item_id": "msg_ka_1",
            "text": "保活正文",
        },
        {"type": "response.output_item.done", "sequence_number": 4, "output_index": 0, "item": msg},
        {
            "type": "response.completed",
            "sequence_number": 5,
            "response": _completed_body([msg]),
        },
    ]


@pytest.mark.parametrize(
    ("profile_id", "should_pass"),
    [
        ("codex-http-relay", True),
        ("codex-relay-hosted-tools", True),
        ("codex-relay-standalone-search", True),
        ("codex-relay-hosted-tools-with-webrun", True),
        ("openai-public", False),
        ("responses-plaintext-reasoning", False),
    ],
)
def test_verified_keepalive_prelude_only_exempt_on_relay_profiles(profile_id, should_pass, caplog):
    caplog.set_level(logging.DEBUG, logger="quickquip.llm.provider.openai_responses.stream")
    events = _keepalive_stream()
    if should_pass:
        response = _fold(events, profile_id)
        assert response.text == "保活正文"
        assert "keepalive_prelude=True" in caplog.text
    else:
        with pytest.raises(LLMProviderError):
            _fold(events, profile_id)
        assert "keepalive_prelude=False" in caplog.text


@pytest.mark.parametrize(
    "mutation",
    [
        "non_empty_delta",
        "keepalive_false",
        "keepalive_string",
        "keepalive_int",
        "seq_zero",
        "seq_one",
        "output_index_one",
        "content_index_one",
        "bool_output_index",
        "next_not_created",
        "next_created_seq_one",
        "not_leading",
    ],
)
def test_keepalive_prelude_variants_cannot_borrow_exemption(mutation):
    events = _keepalive_stream()
    if mutation == "non_empty_delta":
        events[0]["delta"] = "x"
    elif mutation == "keepalive_false":
        events[0]["SSE-Keep-Alive"] = False
    elif mutation == "keepalive_string":
        events[0]["SSE-Keep-Alive"] = "true"
    elif mutation == "keepalive_int":
        events[0]["SSE-Keep-Alive"] = 1
    elif mutation == "seq_zero":
        events[0]["sequence_number"] = 0
    elif mutation == "seq_one":
        events[0]["sequence_number"] = 1
    elif mutation == "output_index_one":
        events[0]["output_index"] = 1
    elif mutation == "content_index_one":
        events[0]["content_index"] = 1
    elif mutation == "bool_output_index":
        events[0]["output_index"] = False
    elif mutation == "next_not_created":
        events[1]["type"] = "response.in_progress"
    elif mutation == "next_created_seq_one":
        events[1]["sequence_number"] = 1
    elif mutation == "not_leading":
        ka = events.pop(0)
        events.insert(1, ka)
    with pytest.raises(LLMProviderError):
        _fold(events, "codex-relay-hosted-tools")


def _coordinated_text_stream(*, refusal: bool = False) -> list[dict]:
    part_type = "refusal" if refusal else "output_text"
    val_key = "refusal" if refusal else "text"
    msg = {
        "type": "message",
        "id": "msg_c",
        "role": "assistant",
        "status": "completed",
        "content": [
            {"type": part_type, val_key: "A"},
            {"type": part_type, val_key: "B"},
        ],
    }
    return [
        {"type": "response.created", "sequence_number": 0},
        {
            "type": "response.output_item.added",
            "sequence_number": 1,
            "output_index": 0,
            "item": msg,
        },
        {
            "type": f"response.{part_type}.delta",
            "sequence_number": 2,
            "output_index": 0,
            "content_index": 0,
            "item_id": "msg_c",
            "delta": "A",
        },
        {
            "type": f"response.{part_type}.done",
            "sequence_number": 3,
            "output_index": 0,
            "content_index": 0,
            "item_id": "msg_c",
            val_key: "A",
        },
        {
            "type": "response.content_part.done",
            "sequence_number": 4,
            "output_index": 0,
            "content_index": 0,
            "item_id": "msg_c",
            "part": {"type": part_type, val_key: "A"},
        },
        {
            "type": f"response.{part_type}.delta",
            "sequence_number": 5,
            "output_index": 0,
            "content_index": 1,
            "item_id": "msg_c",
            "delta": "B",
        },
        {
            "type": f"response.{part_type}.done",
            "sequence_number": 6,
            "output_index": 0,
            "content_index": 1,
            "item_id": "msg_c",
            val_key: "B",
        },
        {"type": "response.output_item.done", "sequence_number": 7, "output_index": 0, "item": msg},
        {
            "type": "response.completed",
            "sequence_number": 8,
            "response": _completed_body([msg]),
        },
    ]


@pytest.mark.parametrize("refusal", [False, True])
@pytest.mark.parametrize(
    "damage",
    [
        "bool_content_index",
        "negative_content_index",
        "bool_output_index",
        "negative_output_index",
        "wrong_item_id",
        "cross_part_index",
        "done_conflict",
        "done_conflict_without_delta",
        "content_part_done_conflict",
        "write_after_part_done",
        "write_after_item_done",
    ],
)
def test_unified_text_and_refusal_coordinate_checks_fail_closed(refusal, damage):
    events = _coordinated_text_stream(refusal=refusal)
    val_key = "refusal" if refusal else "text"
    assert _fold(deepcopy(events), "openai-public").text == "AB"

    if damage == "bool_content_index":
        events[2]["content_index"] = False
    elif damage == "negative_content_index":
        events[2]["content_index"] = -1
    elif damage == "bool_output_index":
        events[2]["output_index"] = False
    elif damage == "negative_output_index":
        events[2]["output_index"] = -1
    elif damage == "wrong_item_id":
        events[2]["item_id"] = "msg_other"
    elif damage == "cross_part_index":
        events[2]["content_index"] = 1
    elif damage == "done_conflict":
        events[3][val_key] = "X"
    elif damage == "done_conflict_without_delta":
        events.pop(2)
        events[2][val_key] = "X"
        for seq, ev in enumerate(events):
            ev["sequence_number"] = seq
    elif damage == "content_part_done_conflict":
        events[4]["part"][val_key] = "X"
    elif damage == "write_after_part_done":
        events.insert(5, dict(events[2], delta=""))
        for seq, ev in enumerate(events):
            ev["sequence_number"] = seq
    elif damage == "write_after_item_done":
        events.insert(8, dict(events[5], delta=""))
        for seq, ev in enumerate(events):
            ev["sequence_number"] = seq

    with pytest.raises(LLMProviderError):
        _fold(events, "openai-public")


@pytest.mark.parametrize(
    "damage",
    [
        "bool_summary_index",
        "negative_summary_index",
        "summary_done_conflict",
        "summary_write_after_item_done",
        "ciphertext_conflict",
    ],
)
def test_unified_reasoning_coordinate_and_ciphertext_checks_fail_closed(damage):
    r0 = {
        "type": "reasoning",
        "id": "rs_0",
        "summary": [{"type": "summary_text", "text": "S0"}],
        "encrypted_content": "enc_0",
    }
    r1 = {
        "type": "reasoning",
        "id": "rs_1",
        "summary": [{"type": "summary_text", "text": "S1"}],
        "encrypted_content": "enc_1",
    }
    msg = {
        "type": "message",
        "id": "msg_r",
        "role": "assistant",
        "status": "completed",
        "content": [{"type": "output_text", "text": "ok"}],
    }
    events = [
        {"type": "response.created", "sequence_number": 0},
        {
            "type": "response.output_item.added",
            "sequence_number": 1,
            "output_index": 0,
            "item": deepcopy(r0),
        },
        {
            "type": "response.reasoning_summary_text.delta",
            "sequence_number": 2,
            "output_index": 0,
            "summary_index": 0,
            "item_id": "rs_0",
            "delta": "S0",
        },
        {
            "type": "response.reasoning_summary_text.done",
            "sequence_number": 3,
            "output_index": 0,
            "summary_index": 0,
            "item_id": "rs_0",
            "text": "S0",
        },
        {
            "type": "response.output_item.done",
            "sequence_number": 4,
            "output_index": 0,
            "item": deepcopy(r0),
        },
        {
            "type": "response.output_item.added",
            "sequence_number": 5,
            "output_index": 1,
            "item": deepcopy(r1),
        },
        {
            "type": "response.reasoning_summary_text.delta",
            "sequence_number": 6,
            "output_index": 1,
            "summary_index": 0,
            "item_id": "rs_1",
            "delta": "S1",
        },
        {
            "type": "response.reasoning_summary_text.done",
            "sequence_number": 7,
            "output_index": 1,
            "summary_index": 0,
            "item_id": "rs_1",
            "text": "S1",
        },
        {
            "type": "response.output_item.done",
            "sequence_number": 8,
            "output_index": 1,
            "item": deepcopy(r1),
        },
        {
            "type": "response.output_item.done",
            "sequence_number": 9,
            "output_index": 2,
            "item": deepcopy(msg),
        },
        {
            "type": "response.completed",
            "sequence_number": 10,
            "response": _completed_body([deepcopy(r0), deepcopy(r1), deepcopy(msg)]),
        },
    ]
    assert _fold(deepcopy(events), "codex-relay-hosted-tools").text == "ok"

    if damage == "bool_summary_index":
        events[2]["summary_index"] = False
    elif damage == "negative_summary_index":
        events[2]["summary_index"] = -1
    elif damage == "summary_done_conflict":
        events[3]["text"] = "TAMPERED"
    elif damage == "summary_write_after_item_done":
        # Cross-item write targeting already-closed output_index=0.
        events[7]["output_index"] = 0
        events[7]["item_id"] = "rs_0"
    elif damage == "ciphertext_conflict":
        events[-1]["response"]["output"][0]["encrypted_content"] = "enc_tampered"

    with pytest.raises(LLMProviderError):
        _fold(events, "codex-relay-hosted-tools")


@pytest.mark.parametrize("alias", [False, True])
@pytest.mark.parametrize(
    "damage",
    [
        "wrong_item_id",
        "cross_part_index",
        "done_text_conflict",
        "write_after_done",
        "write_after_item_done",
        "item_done_content_conflict",
    ],
)
def test_plaintext_reasoning_coordinate_and_lifecycle_checks_fail_closed(alias, damage):
    prefix = "response.reasoning" if alias else "response.reasoning_text"
    r0 = {
        "type": "reasoning",
        "id": "rs_pt",
        "content": [
            {"type": "reasoning_text", "text": "P1"},
            {"type": "reasoning_text", "text": "P2"},
        ],
    }
    msg = {
        "type": "message",
        "id": "msg_pt",
        "role": "assistant",
        "status": "completed",
        "content": [{"type": "output_text", "text": "ok"}],
    }
    events = [
        {"type": "response.created", "sequence_number": 0},
        {
            "type": "response.output_item.added",
            "sequence_number": 1,
            "output_index": 0,
            "item": deepcopy(r0),
        },
        {
            "type": f"{prefix}.delta",
            "sequence_number": 2,
            "output_index": 0,
            "content_index": 0,
            "item_id": "rs_pt",
            "delta": "P1",
        },
        {
            "type": f"{prefix}.done",
            "sequence_number": 3,
            "output_index": 0,
            "content_index": 0,
            "item_id": "rs_pt",
            "text": "P1",
        },
        {
            "type": f"{prefix}.delta",
            "sequence_number": 4,
            "output_index": 0,
            "content_index": 1,
            "item_id": "rs_pt",
            "delta": "P2",
        },
        {
            "type": f"{prefix}.done",
            "sequence_number": 5,
            "output_index": 0,
            "content_index": 1,
            "item_id": "rs_pt",
            "text": "P2",
        },
        {
            "type": "response.output_item.done",
            "sequence_number": 6,
            "output_index": 0,
            "item": deepcopy(r0),
        },
        {
            "type": "response.output_item.done",
            "sequence_number": 7,
            "output_index": 1,
            "item": deepcopy(msg),
        },
        {
            "type": "response.completed",
            "sequence_number": 8,
            "response": _completed_body([deepcopy(r0), deepcopy(msg)]),
        },
    ]
    ok_res = _fold(deepcopy(events), "responses-plaintext-reasoning")
    assert ok_res.text == "ok"
    assert ok_res.thinking_blocks[0]["reasoning_content"] == "P1P2"

    if damage == "wrong_item_id":
        events[2]["item_id"] = "rs_other"
    elif damage == "cross_part_index":
        events[2]["content_index"] = 1
    elif damage == "done_text_conflict":
        events[3]["text"] = "TAMPERED"
    elif damage == "write_after_done":
        events.insert(4, dict(events[2], delta=""))
        for seq, ev in enumerate(events):
            ev["sequence_number"] = seq
    elif damage == "write_after_item_done":
        events.insert(7, dict(events[4], delta=""))
        for seq, ev in enumerate(events):
            ev["sequence_number"] = seq
    elif damage == "item_done_content_conflict":
        events[6]["item"]["content"][0]["text"] = "TAMPERED"

    with pytest.raises(LLMProviderError):
        _fold(events, "responses-plaintext-reasoning")


@pytest.mark.parametrize("profile_id", ["openai-public", "codex-http-relay"])
def test_non_plaintext_profiles_reject_plaintext_reasoning_stream_alias(profile_id):
    events = [
        {"type": "response.created", "sequence_number": 0},
        {"type": "response.reasoning.delta", "sequence_number": 1, "delta": "step"},
        {"type": "response.reasoning.done", "sequence_number": 2, "text": "step"},
        {
            "type": "response.completed",
            "sequence_number": 3,
            "response": _completed_body(
                [
                    {
                        "type": "reasoning",
                        "id": "rs_np",
                        "content": [{"type": "reasoning_text", "text": "step"}],
                    },
                    {
                        "type": "message",
                        "id": "msg_np",
                        "role": "assistant",
                        "status": "completed",
                        "content": [{"type": "output_text", "text": "ok"}],
                    },
                ]
            ),
        },
    ]
    with pytest.raises(LLMProviderError, match="不支持的 reasoning content"):
        _fold(events, profile_id)


def test_coordinate_less_done_guards_non_iterable_terminal_content():
    for event_type, item_type in (
        ("response.output_text.done", "message"),
        ("response.reasoning_text.done", "reasoning"),
    ):
        events = [
            {"type": "response.created", "sequence_number": 0},
            {"type": event_type, "sequence_number": 1, "text": "x"},
            {
                "type": "response.completed",
                "sequence_number": 2,
                "response": _completed_body(
                    [{"type": item_type, "role": "assistant", "content": 123}]
                ),
            },
        ]
        with pytest.raises(LLMProviderError):
            _fold(events, "responses-plaintext-reasoning")


# ── PR 3b: 重复 reasoning 摘要最小证明与负例边界 ─────────────────────────────


def _duplicated_summary_stream(
    *, with_gap: bool = True, with_shared_text_done: bool = False
) -> list[dict]:
    summary = [{"type": "summary_text", "text": "**核验结果**"}]
    r0_done = {"type": "reasoning", "id": "rs_0", "summary": [], "encrypted_content": "enc_0"}
    r1_done = {"type": "reasoning", "id": "rs_1", "summary": summary, "encrypted_content": "enc_1"}
    msg = {
        "type": "message",
        "id": "msg_2",
        "role": "assistant",
        "status": "completed",
        "content": [{"type": "output_text", "text": "最终回复"}],
    }
    r0_term = {**deepcopy(r0_done), "summary": [{"text": "**核验结果**", "type": "summary_text"}]}
    events: list[dict] = [
        {"type": "response.created"},
        {"type": "response.output_item.added", "output_index": 0, "item": deepcopy(r0_done)},
        {"type": "response.output_item.done", "output_index": 0, "item": deepcopy(r0_done)},
        {"type": "response.output_item.added", "output_index": 1, "item": deepcopy(r1_done)},
        {
            "type": "response.reasoning_summary_text.delta",
            "output_index": 1,
            "summary_index": 0,
            "item_id": "rs_1",
            "delta": "**核验结果**",
        },
        {
            "type": "response.reasoning_summary_text.done",
            "output_index": 1,
            "summary_index": 0,
            "item_id": "rs_1",
            "text": "**核验结果**",
        },
        {"type": "response.output_item.done", "output_index": 1, "item": deepcopy(r1_done)},
        {"type": "response.output_item.added", "output_index": 2, "item": deepcopy(msg)},
        {
            "type": "response.output_text.delta",
            "output_index": 2,
            "content_index": 0,
            "item_id": "msg_2",
            "delta": "最终回复",
        },
        {
            "type": "response.output_text.done",
            "output_index": 2,
            "content_index": 0,
            "item_id": "msg_2",
            "text": "最终回复",
        },
        {"type": "response.output_item.done", "output_index": 2, "item": deepcopy(msg)},
        {
            "type": "response.completed",
            "response": _completed_body([r0_term, deepcopy(r1_done), deepcopy(msg)]),
        },
    ]
    seq = 0
    for idx, ev in enumerate(events):
        if with_gap and idx == 8:
            seq += 4
        if with_shared_text_done and ev["type"] == "response.output_text.done":
            seq -= 1
        ev["sequence_number"] = seq
        seq += 1
    return events


def test_independent_identical_reasoning_summaries_are_both_preserved():
    summary = [{"type": "summary_text", "text": "**同文独立摘要**"}]
    r0 = {
        "type": "reasoning", "id": "rs_0", "summary": deepcopy(summary), "encrypted_content": "e0",
    }
    r1 = {
        "type": "reasoning", "id": "rs_1", "summary": deepcopy(summary), "encrypted_content": "e1",
    }
    msg = {
        "type": "message",
        "id": "msg_2",
        "role": "assistant",
        "status": "completed",
        "content": [{"type": "output_text", "text": "ok"}],
    }
    events = [
        {"type": "response.created", "sequence_number": 0},
        {
            "type": "response.reasoning_summary_text.delta",
            "sequence_number": 1,
            "output_index": 0,
            "summary_index": 0,
            "item_id": "rs_0",
            "delta": "**同文独立摘要**",
        },
        {"type": "response.output_item.done", "sequence_number": 2, "output_index": 0, "item": r0},
        {
            "type": "response.reasoning_summary_text.delta",
            "sequence_number": 3,
            "output_index": 1,
            "summary_index": 0,
            "item_id": "rs_1",
            "delta": "**同文独立摘要**",
        },
        {"type": "response.output_item.done", "sequence_number": 4, "output_index": 1, "item": r1},
        {
            "type": "response.output_text.delta",
            "sequence_number": 5,
            "output_index": 2,
            "content_index": 0,
            "item_id": "msg_2",
            "delta": "ok",
        },
        {"type": "response.output_item.done", "sequence_number": 6, "output_index": 2, "item": msg},
        {
            "type": "response.completed",
            "sequence_number": 7,
            "response": _completed_body([deepcopy(r0), deepcopy(r1), deepcopy(msg)]),
        },
    ]
    response = _fold(events, "codex-relay-hosted-tools")
    assert response.native_blocks[0]["summary"] == summary
    assert response.native_blocks[1]["summary"] == summary
    assert response.thinking_blocks == [
        {"type": "reasoning", "reasoning_content": "**同文独立摘要****同文独立摘要**"}
    ]


def test_duplicated_summary_with_shared_text_done_and_gap():
    events = _duplicated_summary_stream(with_gap=True, with_shared_text_done=True)
    response = _fold(deepcopy(events), "codex-relay-hosted-tools")
    assert response.text == "最终回复"
    assert len(response.native_blocks) == 3
    assert response.native_blocks[0]["summary"] == []
    assert response.thinking_blocks == [{"type": "reasoning", "reasoning_content": "**核验结果**"}]

    # Broken shared text done combined with duplicated summary must still reject.
    broken = deepcopy(events)
    broken[9]["text"] = "被篡改"
    with pytest.raises(LLMProviderError):
        _fold(broken, "codex-relay-hosted-tools")


@pytest.mark.parametrize(
    "damage",
    [
        "cipher_changed_r0",
        "cipher_changed_r1",
        "wrong_attribution_item_id",
        "wrong_attribution_output_index",
        "summary_done_conflict",
        "missing_summary_delta",
        "accompanied_by_tool",
        "accompanied_by_image",
        "missing_done0_summary_key",
        "multi_part_summary",
        "same_reasoning_ids",
    ],
)
def test_duplicated_summary_minimal_proof_rejects_boundary_violations(damage):
    events = _duplicated_summary_stream(with_gap=True)
    if damage == "cipher_changed_r0":
        events[-1]["response"]["output"][0]["encrypted_content"] = "enc_tampered"
    elif damage == "cipher_changed_r1":
        events[-1]["response"]["output"][1]["encrypted_content"] = "enc_tampered"
    elif damage == "wrong_attribution_item_id":
        events[4]["item_id"] = "rs_0"
    elif damage == "wrong_attribution_output_index":
        events[4]["output_index"] = 0
    elif damage == "summary_done_conflict":
        events[5]["text"] = "**冲突摘要**"
    elif damage == "missing_summary_delta":
        events.pop(4)
    elif damage == "accompanied_by_tool":
        fc = {
            "type": "function_call",
            "id": "fc_3",
            "call_id": "call_3",
            "name": "read",
            "arguments": "{}",
            "status": "completed",
        }
        events.insert(
            -1,
            {
                "type": "response.output_item.done",
                "sequence_number": 99,
                "output_index": 3,
                "item": fc,
            },
        )
        events[-1]["sequence_number"] = 100
        events[-1]["response"]["output"].append(deepcopy(fc))
    elif damage == "accompanied_by_image":
        img = {
            "type": "image_generation_call", "id": "ig_3", "status": "completed", "result": "aGk=",
        }
        events.insert(
            -1,
            {
                "type": "response.output_item.done",
                "sequence_number": 99,
                "output_index": 3,
                "item": img,
            },
        )
        events[-1]["sequence_number"] = 100
        events[-1]["response"]["output"].append(deepcopy(img))
    elif damage == "missing_done0_summary_key":
        events[2]["item"].pop("summary")
    elif damage == "multi_part_summary":
        extra = {"type": "summary_text", "text": "**第二段**"}
        events[6]["item"]["summary"].append(deepcopy(extra))
        events[-1]["response"]["output"][1]["summary"].append(deepcopy(extra))
        events[-1]["response"]["output"][0]["summary"].append(deepcopy(extra))
    elif damage == "same_reasoning_ids":
        events[2]["item"]["id"] = events[-1]["response"]["output"][0]["id"] = "rs_1"

    with pytest.raises(LLMProviderError):
        _fold(events, "codex-relay-hosted-tools")
