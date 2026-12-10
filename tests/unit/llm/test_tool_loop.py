from __future__ import annotations

import logging
from time import monotonic
from unittest.mock import AsyncMock

import pytest

from quickquip.llm.config import ProviderConfig, RuntimeConfig
from quickquip.llm.loop_budget import LoopBudget, LoopBudgetExceeded, loop_budget_scope
from quickquip.llm.provider import LLMRequest, LLMResponse
from quickquip.llm.tool_loop import run_tool_call_loop
from quickquip.llm.tool_registry import ToolRegistry
from quickquip.llm.tools import (
    LLMConversationMessage,
    LLMToolCall,
    LLMToolSpec,
    ToolExecutionContext,
)


@pytest.mark.parametrize("tool_name", ["search_web", "tool_search", "tool_list"])
async def test_budget_caps_model_completions_for_uncounted_tool_rounds(tool_name):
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
