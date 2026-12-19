"""请求预算（§8.3）单测：原生块计量、预算解析优先级与重放预算推导。"""
from __future__ import annotations

import pytest

from quickquip.llm.config import (
    AGENT_REPLAY_LOOP_TOKENS_CEILING, AGENT_REPLAY_LOOP_TOKENS_FLOOR,
    LLMConfig, ProviderConfig,
)
from quickquip.llm.context_windows import (
    lookup_builtin_context_window,
    resolve_context_window,
)
from quickquip.llm.provider import LLMRequest
from quickquip.llm.request_budget import (
    RequestBudgetExceeded,
    check_request_budget,
    count_wire_items,
    derive_replay_budget,
    enforce_request_budget,
    estimate_request_tokens,
    resolve_input_budget,
)
from quickquip.llm.tools import LLMConversationMessage
from quickquip.llm.token_estimate import (
    NATIVE_ENCRYPTED_TOKENS_BY_EFFORT, NATIVE_MEDIA_FLAT_TOKENS, estimate_tokens,
)


def _provider(**overrides) -> ProviderConfig:
    defaults = dict(
        id="p1",
        protocol="openai",
        base_url="https://example.test",
        api_key_env="K",
        default_model="custom-model-x",
        models=["custom-model-x"],
    )
    defaults.update(overrides)
    return ProviderConfig(**defaults)


def _request(messages, *, model: str = "custom-model-x", max_output: int = 800) -> LLMRequest:
    return LLMRequest(
        model=model,
        system_prompt="",
        messages=messages,
        temperature=0.8,
        max_output_tokens=max_output,
    )


# ── 原生块计量 ───────────────────────────────────────────────────


def test_estimate_request_tokens_counts_native_content():
    thinking = "思" * 4000
    native_msg = LLMConversationMessage(
        role="assistant",
        content="",
        native_content=[{"type": "thinking", "thinking": thinking, "signature": "sig"}],
    )
    plain_msg = LLMConversationMessage(role="assistant", content="")
    with_native = estimate_request_tokens(_request([native_msg]))
    without_native = estimate_request_tokens(_request([plain_msg]))
    assert with_native >= without_native + estimate_tokens(thinking)


def test_estimate_request_tokens_counts_thinking_blocks():
    thinking = "理" * 2000
    msg = LLMConversationMessage(
        role="assistant", content="",
        thinking_blocks=[{"type": "reasoning", "reasoning_content": thinking}],
    )
    base = estimate_request_tokens(_request([LLMConversationMessage(role="assistant", content="")]))
    assert estimate_request_tokens(_request([msg])) >= base + estimate_tokens(thinking)


def test_estimate_request_tokens_cipher_follows_per_message_source_effort():
    """密文计量按消息标注的密文来源档（native_effort），未标注回落
    当前请求档（effort 形参）——切档混档历史的 per-item 计价口径。"""
    cipher = {"type": "reasoning", "id": "rs_1", "summary": [], "encrypted_content": "xx"}
    low_msg = LLMConversationMessage(
        role="assistant", native_content=[cipher], native_effort="low"
    )
    max_msg = LLMConversationMessage(
        role="assistant", native_content=[cipher], native_effort="max"
    )
    unmarked = LLMConversationMessage(role="assistant", native_content=[cipher])

    # 标注来源档覆盖当前请求档：low 标注在低/高当前档下计量一致
    assert estimate_request_tokens(_request([low_msg]), effort="high") == estimate_request_tokens(
        _request([low_msg]), effort="low"
    )
    # 高档来源档计量显著高于低档（短密文由固定档主导）
    assert estimate_request_tokens(_request([max_msg]), effort="low") - estimate_request_tokens(
        _request([low_msg]), effort="low"
    ) == NATIVE_ENCRYPTED_TOKENS_BY_EFFORT["max"] - NATIVE_ENCRYPTED_TOKENS_BY_EFFORT["low"]
    # 未标注消息回落当前请求档
    assert estimate_request_tokens(_request([unmarked]), effort="high") > estimate_request_tokens(
        _request([unmarked]), effort="low"
    )


def test_check_request_budget_cipher_fallback_follows_request_effort():
    """循环内续接的未标注密文按请求生效档回落（群覆盖优先于 provider
    配置档）——provider 配 low + 请求 max 时不得按 low 低估。"""
    cipher = {"type": "reasoning", "id": "rs_1", "summary": [], "encrypted_content": "xx"}
    provider = _provider(reasoning_effort="low")
    request = LLMRequest(
        model="custom-model-x",
        system_prompt="",
        messages=[LLMConversationMessage(role="assistant", native_content=[cipher])],
        temperature=0.8,
        max_output_tokens=800,
        reasoning_effort="max",
    )
    check = check_request_budget(LLMConfig(), provider, request)
    assert check.estimated_input_tokens >= NATIVE_ENCRYPTED_TOKENS_BY_EFFORT["max"]


def test_estimate_request_tokens_media_not_double_counted_in_native():
    def measured(data):
        media_block = {"inlineData": {"mimeType": "image/png", "data": data}}
        msg = LLMConversationMessage(role="user", content="", native_content=[media_block])
        return estimate_request_tokens(_request([msg]))

    empty = LLMConversationMessage(role="user", content="", native_content=[{}])
    overhead = estimate_request_tokens(_request([empty]))
    assert measured("A" * 100_000) == measured("A")
    assert measured("A") - overhead == NATIVE_MEDIA_FLAT_TOKENS


def test_count_wire_items_counts_native_and_thinking_parts():
    msg = LLMConversationMessage(
        role="assistant",
        content="",
        thinking_blocks=[{"type": "reasoning", "reasoning_content": "x"}],
        native_content=[{"type": "text", "text": "a"}, {"type": "text", "text": "b"}],
    )
    # 原生路径单计：正文/thinking 已内含于 native 块（serializer 原样发送、
    # 忽略通用字段），与 estimate_request_tokens 的单计口径一致。
    assert count_wire_items(_request([msg])) == 3  # 1 消息 + 2 native parts


# ── 窗口解析 ─────────────────────────────────────────────────────


def test_resolve_context_window_explicit_beats_builtin():
    explicit = {"gpt-4o": 60_000}
    assert resolve_context_window(explicit, "gpt-4o") == 60_000
    assert lookup_builtin_context_window("gpt-4o-mini") == 128_000


def test_resolve_context_window_builtin_prefix_and_unknown():
    assert resolve_context_window({}, "claude-sonnet-4-5-20260101") == 200_000
    assert resolve_context_window({}, "GEMINI-2.5-PRO") == 1_000_000
    assert resolve_context_window({}, "relay-private-model") is None


# ── 输入预算（仲裁者）解析 ────────────────────────────────────────


def test_resolve_input_budget_provider_explicit_wins():
    config = LLMConfig()
    provider = _provider(request_input_token_budget=50_000)
    assert resolve_input_budget(config, provider, "custom-model-x") == 50_000


def test_resolve_input_budget_window_derived_when_known():
    config = LLMConfig()
    provider = _provider(model_context_windows={"custom-model-x": 262_144})
    # 窗口扣除输出预算与安全预留。
    assert resolve_input_budget(config, provider, "custom-model-x") == (
        262_144 - provider.max_output_tokens - 1024
    )


def test_resolve_input_budget_runtime_default_when_unknown():
    config = LLMConfig()
    provider = _provider()
    assert resolve_input_budget(config, provider, "custom-model-x") == (
        config.runtime.request_input_token_budget
    )


def test_resolve_input_budget_window_can_shrink_below_runtime_default():
    config = LLMConfig()
    provider = _provider(model_context_windows={"custom-model-x": 60_000})
    assert resolve_input_budget(config, provider, "custom-model-x") == (
        60_000 - provider.max_output_tokens - 1024
    )


# ── 重放预算推导 ─────────────────────────────────────────────────


def test_derive_replay_budget_provider_override_verbatim():
    config = LLMConfig()
    provider = _provider(agent_replay_loop_tokens=8_192)
    assert derive_replay_budget(config, provider, "custom-model-x") == 8_192


def test_derive_replay_budget_unknown_window_keeps_runtime_value():
    config = LLMConfig()
    provider = _provider()
    # 未知容量的预算受运行时下限约束。
    assert derive_replay_budget(config, provider, "custom-model-x") == (
        config.runtime.agent_replay_loop_tokens
    )


def test_derive_replay_budget_scales_with_window():
    config = LLMConfig()
    provider_256k = _provider(model_context_windows={"custom-model-x": 262_144})
    small = derive_replay_budget(config, provider_256k, "custom-model-x")
    provider_1m = _provider(model_context_windows={"custom-model-x": 1_000_000})
    large = derive_replay_budget(config, provider_1m, "custom-model-x")
    assert large > small > config.runtime.agent_replay_loop_tokens


def test_derive_replay_budget_smaller_epoch_cap_frees_replay():
    config = LLMConfig()
    wide = _provider(
        model_context_windows={"custom-model-x": 262_144},
        epoch_hot_target_tokens=32_000,
        epoch_cap_tokens=64_000,
    )
    narrow = _provider(
        model_context_windows={"custom-model-x": 262_144},
        epoch_hot_target_tokens=16_000,
        epoch_cap_tokens=32_000,
    )
    assert derive_replay_budget(config, narrow, "custom-model-x") > derive_replay_budget(
        config, wide, "custom-model-x"
    )


def test_derive_replay_budget_runtime_value_is_floor():
    config = LLMConfig()
    config.runtime.agent_replay_loop_tokens = 200_000
    provider = _provider()  # capacity unknown：仲裁者 96000，推导值更小
    assert derive_replay_budget(config, provider, "custom-model-x") == 200_000


# ── 检查与拒绝 ───────────────────────────────────────────────────


def test_check_request_budget_capacity_flag_and_margin():
    config = LLMConfig()
    unknown = _request(
        [LLMConversationMessage(role="user", content="a" * 10_000)]
    )
    check = check_request_budget(config, _provider(), unknown)
    assert check.capacity_unknown is True
    assert check.context_window is None

    known_provider = _provider(model_context_windows={"custom-model-x": 200_000})
    check = check_request_budget(config, known_provider, unknown)
    assert check.capacity_unknown is False
    # 比例余量：窗口 − 输出预留 − max(1024, 10% 估算)
    margin = max(1024, int(check.estimated_input_tokens * 0.10))
    assert check.context_window == (
        200_000 - known_provider.max_output_tokens - 1024 - margin
    )


def test_enforce_rejects_over_budget_payload():
    config = LLMConfig()
    provider = _provider(request_input_token_budget=2_000)
    request = _request([LLMConversationMessage(role="user", content="a" * 100_000)])
    with pytest.raises(RequestBudgetExceeded, match="超出应用输入预算"):
        enforce_request_budget(config, provider, request)


def test_enforce_rejects_native_payload_over_window():
    config = LLMConfig()
    # 窗口 8k + 显式预算放宽到 50k：原生块计量后超窗口，走窗口拒绝路径。
    provider = _provider(
        request_input_token_budget=50_000,
        model_context_windows={"custom-model-x": 8_000},
    )
    request = _request(
        [
            LLMConversationMessage(
                role="assistant",
                content="",
                native_content=[
                    {"type": "thinking", "thinking": "思" * 60_000, "signature": "sig"}
                ],
            )
        ]
    )
    with pytest.raises(RequestBudgetExceeded, match="模型上下文余量"):
        enforce_request_budget(config, provider, request)


def test_estimate_request_tokens_no_double_count_for_native_messages():
    body = "正文内容。" * 50
    native_msg = LLMConversationMessage(
        role="assistant",
        content=body,
        native_content=[{"type": "text", "text": body}],
    )
    with_body = estimate_request_tokens(_request([native_msg]))
    without_body = estimate_request_tokens(
        _request(
            [
                LLMConversationMessage(
                    role="assistant",
                    content="",
                    native_content=[{"type": "text", "text": body}],
                )
            ]
        )
    )
    assert with_body == without_body, "native 消息的通用正文不得双计"


def test_derive_replay_budget_provider_override_clamped():
    config = LLMConfig()
    huge = _provider(agent_replay_loop_tokens=99_999_999)
    assert derive_replay_budget(config, huge, "custom-model-x") == AGENT_REPLAY_LOOP_TOKENS_CEILING
    tiny = _provider(agent_replay_loop_tokens=1)
    assert derive_replay_budget(config, tiny, "custom-model-x") == AGENT_REPLAY_LOOP_TOKENS_FLOOR


def test_builtin_table_conservative_entries():
    # Deep-CR 修正后的保守条目（存疑取低）：直连构造也按界钳制。
    assert lookup_builtin_context_window("glm-4.5-air") == 128_000
    assert lookup_builtin_context_window("glm-4.6") == 200_000
    assert lookup_builtin_context_window("kimi-k2-0905") == 128_000
    assert lookup_builtin_context_window("kimi-k2-thinking") == 256_000
    assert lookup_builtin_context_window("qwen3-235b-a22b") == 32_768
    assert lookup_builtin_context_window("qwen3-2507") == 262_144


def test_request_budget_counts_developer_input_placeholder_only_when_active():
    placeholder = "Follow the developer instructions."
    msg = LLMConversationMessage(role="user", content="hello")
    req_with_sys = LLMRequest(
        model="custom-model-x",
        system_prompt="System prompt.",
        messages=[msg],
        temperature=None,
        max_output_tokens=800,
    )
    req_empty_sys = _request([msg])

    base_provider = _provider(
        protocol="openai_responses",
        responses_system_prompt_placement="developer_input",
        responses_instructions_placeholder="",
    )
    active_provider = _provider(
        protocol="openai_responses",
        responses_system_prompt_placement="developer_input",
        responses_instructions_placeholder=placeholder,
    )
    inst_provider = _provider(
        protocol="openai_responses",
        responses_system_prompt_placement="instructions",
        responses_instructions_placeholder=placeholder,
    )

    base_est = estimate_request_tokens(req_with_sys, provider=base_provider)
    active_est = estimate_request_tokens(req_with_sys, provider=active_provider)
    assert active_est == base_est + estimate_tokens(placeholder)
    # Inactive when placement is instructions or system_prompt is empty
    assert estimate_request_tokens(req_with_sys, provider=inst_provider) == base_est
    assert estimate_request_tokens(req_empty_sys, provider=active_provider) == (
        estimate_request_tokens(req_empty_sys, provider=base_provider)
    )
    # Propagates into check_request_budget
    base_check = check_request_budget(LLMConfig(), base_provider, req_with_sys)
    active_check = check_request_budget(LLMConfig(), active_provider, req_with_sys)
    expected_delta = estimate_tokens(placeholder)
    assert active_check.estimated_input_tokens == (
        base_check.estimated_input_tokens + expected_delta
    )
