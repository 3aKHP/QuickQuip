from __future__ import annotations

import logging
from time import monotonic
from unittest.mock import AsyncMock

import pytest

from quickquip.llm.config import ProviderConfig, RuntimeConfig
from quickquip.llm.loop_budget import LoopBudget, LoopBudgetExceeded, loop_budget_scope
from quickquip.llm.provider import LLMProviderError, LLMRequest, LLMResponse
from quickquip.llm.tool_loop import run_tool_call_loop
from quickquip.llm.tool_registry import ToolRegistry
from quickquip.llm.tools import (
    LLMConversationMessage,
    LLMToolCall,
    LLMToolSpec,
    ToolExecutionContext,
)


async def test_provider_rejection_stops_before_any_registered_handler():
    registry = ToolRegistry()
    handlers = [AsyncMock(), AsyncMock()]
    specs = [
        LLMToolSpec(name=name, description="Synthetic tool", input_schema={"type": "object"})
        for name in ("alpha", "beta")
    ]
    for spec, handler in zip(specs, handlers, strict=True):
        registry.register(spec, handler)
    client = AsyncMock()
    client.complete.side_effect = LLMProviderError("Response was rejected")
    request = LLMRequest(
        model="test", system_prompt="", messages=[LLMConversationMessage("user", "Question")],
        tools=specs, allow_tool_calls=True, temperature=0.2, max_output_tokens=128,
    )

    with pytest.raises(LLMProviderError, match="Response was rejected"):
        await run_tool_call_loop(
            provider=ProviderConfig(
                id="test", protocol="openai_responses", base_url="https://example.test/v1",
                api_key_env="K", default_model="test", models=["test"],
            ),
            request=request,
            context=ToolExecutionContext(
                group_id="1", user_id="2", sender_name="Member", provider_id="test", model="test",
            ),
            build_provider_client=lambda _provider: client,
            tool_registry=registry,
            runtime_config=RuntimeConfig(tool_max_rounds=2),
            logger=logging.getLogger(__name__),
            search_tool_name="search_web",
            search_failsafe_max_rounds=3,
            search_failsafe_max_calls_per_round=3,
        )
    client.complete.assert_awaited_once()
    for handler in handlers:
        handler.assert_not_called()


async def test_budget_caps_model_completions_for_uncounted_tool_rounds():
    tool_name = "search_web"
    tool = AsyncMock(return_value="tool result")
    registry = ToolRegistry()
    spec = LLMToolSpec(
        name=tool_name, description="Test tool", input_schema={"type": "object"},
    )
    registry.register(spec, tool)
    request = LLMRequest(
        model="test", system_prompt="", messages=[LLMConversationMessage("user", "Question")],
        tools=[spec], allow_tool_calls=True, temperature=0.2, max_output_tokens=128,
    )
    client = AsyncMock()
    client.complete.side_effect = [
        LLMResponse(
            text="", model="test",
            tool_calls=[LLMToolCall(id=f"call-{i}", name=tool_name, arguments_json="{}")],
        )
        for i in range(7)
    ]
    budget = LoopBudget(4, 6, 10, monotonic() + 10)
    with loop_budget_scope(budget), pytest.raises(LoopBudgetExceeded, match="model_call_limit"):
        await run_tool_call_loop(
            provider=ProviderConfig(
                id="test", protocol="openai", base_url="https://example.test/v1",
                api_key_env="K", default_model="test", models=["test"],
            ),
            request=request,
            context=ToolExecutionContext(
                group_id="1", user_id="2", sender_name="Member", provider_id="test", model="test",
            ),
            build_provider_client=lambda _provider: client,
            tool_registry=registry,
            runtime_config=RuntimeConfig(tool_max_rounds=4),
            logger=logging.getLogger(__name__),
            search_tool_name="search_web",
            search_failsafe_max_rounds=64,
            search_failsafe_max_calls_per_round=64,
        )
    assert client.complete.await_count == 6
    assert tool.await_count == 5


async def test_hosted_search_logging_handles_missing_null_action_and_null_sources():
    tool = AsyncMock(return_value="ok")
    registry = ToolRegistry()
    spec = LLMToolSpec(
        name="get_identity", description="Test tool", input_schema={"type": "object"},
    )
    registry.register(spec, tool)
    provider = ProviderConfig(
        id="test-resp",
        protocol="openai_responses",
        base_url="https://example.test/v1",
        api_key_env="K",
        default_model="gpt-test",
        models=["gpt-test"],
        responses_profile="codex-relay-hosted-tools",
    )
    request = LLMRequest(
        model="gpt-test",
        system_prompt="",
        messages=[LLMConversationMessage("user", "画一张图")],
        tools=[spec],
        allow_tool_calls=True,
        builtin_search=True,
        temperature=0.2,
        max_output_tokens=128,
    )
    native_blocks = [
        {"type": "web_search_call", "id": "ws_missing", "status": "completed"},
        {"type": "web_search_call", "id": "ws_null", "status": "completed", "action": None},
        {
            "type": "web_search_call",
            "id": "ws_null_sources",
            "status": "completed",
            "action": {"type": "search", "query": "q", "sources": None},
        },
        {
            "type": "function_call",
            "call_id": "call_1",
            "name": "get_identity",
            "arguments": "{}",
        },
    ]
    client = AsyncMock()
    client.complete.side_effect = [
        LLMResponse(
            text="",
            model="gpt-test",
            tool_calls=[LLMToolCall(id="call_1", name="get_identity", arguments_json="{}")],
            native_blocks=native_blocks,
        ),
        LLMResponse(text="完成", model="gpt-test"),
    ]
    result = await run_tool_call_loop(
        provider=provider,
        request=request,
        context=ToolExecutionContext(
            group_id="1", user_id="2", sender_name="Member",
            provider_id="test-resp", model="gpt-test",
        ),
        build_provider_client=lambda _provider: client,
        tool_registry=registry,
        runtime_config=RuntimeConfig(tool_max_rounds=2),
        logger=logging.getLogger(__name__),
        search_tool_name="search_web",
        search_failsafe_max_rounds=3,
        search_failsafe_max_calls_per_round=3,
    )
    assert result.text == "完成"
    assert tool.await_count == 1
    assert client.complete.await_count == 2
    second_request = client.complete.call_args_list[1].args[0]
    assert second_request.messages[1].native_content == native_blocks
