"""Unit tests for Claude same-loop built-in web_search continuation."""
from __future__ import annotations

import logging
from copy import deepcopy
from typing import Any

import pytest

from quickquip.llm.agent_records import LoopStatus, TriggerKind
from quickquip.llm.config import LLMConfig, RuntimeConfig, ProviderConfig
from quickquip.llm.history_projection import project_loops
from quickquip.llm.provider.base import LLMRequest, LLMResponse
from quickquip.llm.provider.claude import ClaudeProviderClient
from quickquip.llm.provider.owner import build_response_owner
from quickquip.llm.request_budget import RequestBudgetExceeded, enforce_request_budget
from quickquip.llm.service_parts.agent_runtime import RecorderConfig, TurnRecorder
from quickquip.llm.store import LLMStore
from quickquip.llm.store_parts.agent_records import UserTriggerPayload
from quickquip.llm.tool_loop import run_tool_call_loop
from quickquip.llm.tool_registry import ToolRegistry
from quickquip.llm.tools import (
    LLMConversationMessage,
    LLMToolSpec,
    ToolExecutionContext,
)


def _claude_provider() -> ProviderConfig:
    return ProviderConfig(
        id="claude-main",
        protocol="claude",
        base_url="https://api.anthropic.com/v1",
        api_key_env="CLAUDE_KEY",
        default_model="claude-sonnet-5-5",
        models=["claude-sonnet-5-5"],
        builtin_search=True,
        prompt_caching=True,
        client_fingerprint="legacy-claude",
        timeout_seconds=10,
    )


def _step1_search_and_tool_body() -> dict[str, Any]:
    return {
        "model": "claude-sonnet-5-5",
        "stop_reason": "tool_use",
        "content": [
            {"type": "thinking", "thinking": "先内置搜索再抓页面。", "signature": "sig-step1"},
            {
                "type": "server_tool_use",
                "id": "srvtoolu_1",
                "name": "web_search",
                "input": {"query": "QuickQuip release"},
            },
            {
                "type": "web_search_tool_result",
                "tool_use_id": "srvtoolu_1",
                "content": [
                    {
                        "type": "web_search_result",
                        "title": "QuickQuip Docs",
                        "url": "https://example.com/qq",
                        "encrypted_content": "SECRET_SEARCH_PAYLOAD_1",
                    }
                ],
            },
            {
                "type": "text",
                "text": "已检索到链接，正在抓取详情。",
                "citations": [
                    {
                        "type": "web_search_result_location",
                        "url": "https://example.com/qq",
                        "title": "QuickQuip Docs",
                        "cited_text": "QuickQuip Docs",
                        "encrypted_index": "enc_idx_1",
                    }
                ],
            },
            {
                "type": "tool_use",
                "id": "toolu_fetch_1",
                "name": "fetch_page",
                "input": {"url": "https://example.com/qq"},
            },
        ],
        "usage": {
            "input_tokens": 100,
            "output_tokens": 30,
            "server_tool_use": {"web_search_requests": 1},
        },
    }


def _step2_final_body() -> dict[str, Any]:
    return {
        "model": "claude-sonnet-5-5",
        "stop_reason": "end_turn",
        "content": [{"type": "text", "text": "最终结论：已结合搜索与抓取完成确认。"}],
        "usage": {"input_tokens": 200, "output_tokens": 25},
    }


class _RecordingClaudeClient(ClaudeProviderClient):
    """Captures real serialized Claude wire payloads across tool-loop rounds."""

    def __init__(self, config: ProviderConfig, scripted_bodies: list[dict[str, Any]]) -> None:
        super().__init__(config)
        self._scripted = list(scripted_bodies)
        self.payloads: list[dict[str, Any]] = []

    def _get_api_key(self) -> str:
        return "test-key"

    async def complete(self, request: LLMRequest) -> LLMResponse:
        _, _, payload = await self._build_request_parts(request)
        self.payloads.append(deepcopy(payload))
        body = self._scripted.pop(0)
        resp = self._parse_response(body, request.model)
        resp.owner = build_response_owner(
            self.config, "https://api.anthropic.com/v1/messages?beta=true", request.model
        )
        return resp


def _make_registry() -> tuple[ToolRegistry, list[str]]:
    executed: list[str] = []
    registry = ToolRegistry()

    async def _fetch(arguments: dict[str, Any], _context: ToolExecutionContext) -> str:
        executed.append(str(arguments.get("url", "")))
        return "page body content"

    registry.register(
        LLMToolSpec(
            name="fetch_page",
            description="Fetch a web page",
            input_schema={"type": "object", "properties": {"url": {"type": "string"}}},
        ),
        _fetch,
    )
    return registry, executed


@pytest.mark.asyncio
async def test_claude_loop_preserves_search_blocks_in_wire_payload_but_not_in_store(tmp_path):
    provider = _claude_provider()
    client = _RecordingClaudeClient(
        provider, [_step1_search_and_tool_body(), _step2_final_body()]
    )
    registry, executed = _make_registry()

    store = LLMStore(tmp_path / "agent.db")
    handle = store.begin_loop(
        "group:1",
        0,
        TriggerKind.GROUP_DIRECT,
        UserTriggerPayload(
            user_id="10001",
            sender_name="tester",
            canonical_name="tester",
            content="帮我查一下 QuickQuip",
            message_id="msg-1",
        ),
    )
    recorder = TurnRecorder(
        store=store,
        handle=handle,
        config=RecorderConfig(),
        sink=None,
    )

    request = LLMRequest(
        model=provider.default_model,
        system_prompt="系统提示",
        messages=[LLMConversationMessage(role="user", content="帮我查一下 QuickQuip")],
        tools=registry.list_specs(),
        allow_tool_calls=True,
        builtin_search=True,
        temperature=0.7,
        max_output_tokens=256,
    )
    final_resp = await run_tool_call_loop(
        provider=provider,
        request=request,
        context=ToolExecutionContext(
            group_id="1",
            user_id="10001",
            sender_name="tester",
            provider_id=provider.id,
            model=provider.default_model,
        ),
        build_provider_client=lambda _p: client,
        tool_registry=registry,
        runtime_config=RuntimeConfig(tool_max_rounds=3, tool_max_calls_per_round=4),
        logger=logging.getLogger(__name__),
        search_tool_name="web_search",
        search_failsafe_max_rounds=6,
        search_failsafe_max_calls_per_round=4,
        turn_recorder=recorder,
    )
    store.close_loop(handle, LoopStatus.COMPLETED, None)

    assert final_resp.text == "最终结论：已结合搜索与抓取完成确认。"
    assert executed == ["https://example.com/qq"]
    assert len(client.payloads) == 2

    # Second round wire payload preserves exact original order including search ciphertext
    round2_messages = client.payloads[1]["messages"]
    assert [m["role"] for m in round2_messages] == ["user", "assistant", "user"]
    assistant_content = round2_messages[1]["content"]
    assert [b["type"] for b in assistant_content] == [
        "thinking",
        "server_tool_use",
        "web_search_tool_result",
        "text",
        "tool_use",
    ]
    assert assistant_content[2]["content"][0]["encrypted_content"] == "SECRET_SEARCH_PAYLOAD_1"
    assert len(assistant_content[3]["citations"]) == 1
    # User tool_result only answers the client tool_use, never server_tool_use
    tool_results = round2_messages[2]["content"]
    assert [b["tool_use_id"] for b in tool_results] == ["toolu_fetch_1"]

    # Persisted agent store must have exactly 2 turns and NO search blocks/ciphertext
    loaded_loops = store.load_closed_loops_by_ids("group:1", [handle.loop_id])
    assert len(loaded_loops) == 1
    assert len(loaded_loops[0].turns) == 2
    turn1 = loaded_loops[0].turns[0]
    assert turn1.native_state is not None
    persisted_blocks = turn1.native_state["blocks"]
    assert [b["type"] for b in persisted_blocks] == ["thinking", "text", "tool_use"]
    assert "SECRET_SEARCH_PAYLOAD_1" not in str(persisted_blocks)

    # Cross-turn projection still selects native path cleanly (not downgraded to archive)
    owner = build_response_owner(
        provider, "https://api.anthropic.com/v1/messages?beta=true", provider.default_model
    )
    projected = project_loops(
        loaded_loops,
        target=owner,
        protocol="claude",
    )
    seg = projected.segments[handle.loop_id]
    assert seg[1].native_content is not None
    assert [b["type"] for b in seg[1].native_content] == ["thinking", "text", "tool_use"]


@pytest.mark.asyncio
async def test_claude_native_continuation_batch_limit_fails_closed_while_plain_truncates():
    provider = _claude_provider()
    registry, executed = _make_registry()

    # Case 1: With built-in search continuation_blocks, >max_calls fails closed
    over_limit_search_body = _step1_search_and_tool_body()
    over_limit_search_body["content"].append(
        {
            "type": "tool_use",
            "id": "toolu_fetch_2",
            "name": "fetch_page",
            "input": {"url": "https://example.com/second"},
        }
    )
    client_fail_closed = _RecordingClaudeClient(provider, [over_limit_search_body])
    req = LLMRequest(
        model=provider.default_model,
        system_prompt="系统提示",
        messages=[LLMConversationMessage(role="user", content="查两条")],
        tools=registry.list_specs(),
        allow_tool_calls=True,
        builtin_search=True,
        temperature=0.7,
        max_output_tokens=256,
    )
    resp = await run_tool_call_loop(
        provider=provider,
        request=req,
        context=ToolExecutionContext(
            group_id="1",
            user_id="10001",
            sender_name="tester",
            provider_id=provider.id,
            model=provider.default_model,
        ),
        build_provider_client=lambda _p: client_fail_closed,
        tool_registry=registry,
        runtime_config=RuntimeConfig(tool_max_rounds=3, tool_max_calls_per_round=1),
        logger=logging.getLogger(__name__),
        search_tool_name="web_search",
        search_failsafe_max_rounds=6,
        search_failsafe_max_calls_per_round=4,
    )
    assert executed == []
    assert "拒绝执行不完整的 Claude 工具批次" in resp.text
    assert len(client_fail_closed.payloads) == 1

    # Case 2: Ordinary Claude response (no server search) keeps existing partial truncation
    plain_over_limit = {
        "model": "claude-sonnet-5-5",
        "stop_reason": "tool_use",
        "content": [
            {
                "type": "tool_use",
                "id": "toolu_a",
                "name": "fetch_page",
                "input": {"url": "https://example.com/a"},
            },
            {
                "type": "tool_use",
                "id": "toolu_b",
                "name": "fetch_page",
                "input": {"url": "https://example.com/b"},
            },
        ],
    }
    client_plain = _RecordingClaudeClient(provider, [plain_over_limit, _step2_final_body()])
    resp_plain = await run_tool_call_loop(
        provider=provider,
        request=req,
        context=ToolExecutionContext(
            group_id="1",
            user_id="10001",
            sender_name="tester",
            provider_id=provider.id,
            model=provider.default_model,
        ),
        build_provider_client=lambda _p: client_plain,
        tool_registry=registry,
        runtime_config=RuntimeConfig(tool_max_rounds=3, tool_max_calls_per_round=1),
        logger=logging.getLogger(__name__),
        search_tool_name="web_search",
        search_failsafe_max_rounds=6,
        search_failsafe_max_calls_per_round=4,
    )
    assert executed == ["https://example.com/a"]
    assert resp_plain.text == "最终结论：已结合搜索与抓取完成确认。"


@pytest.mark.asyncio
async def test_claude_continuation_respects_request_budget_guard_without_truncating():
    provider = _claude_provider()
    provider.request_input_token_budget = 2_000
    huge_body = _step1_search_and_tool_body()
    huge_body["content"][2]["content"][0]["encrypted_content"] = "X" * 40_000
    client = _RecordingClaudeClient(provider, [huge_body, _step2_final_body()])
    registry, _ = _make_registry()
    llm_config = LLMConfig()

    req = LLMRequest(
        model=provider.default_model,
        system_prompt="系统提示",
        messages=[LLMConversationMessage(role="user", content="hi")],
        tools=registry.list_specs(),
        allow_tool_calls=True,
        builtin_search=True,
        temperature=0.7,
        max_output_tokens=256,
    )
    with pytest.raises(RequestBudgetExceeded):
        await run_tool_call_loop(
            provider=provider,
            request=req,
            context=ToolExecutionContext(
                group_id="1",
                user_id="10001",
                sender_name="tester",
                provider_id=provider.id,
                model=provider.default_model,
            ),
            build_provider_client=lambda _p: client,
            tool_registry=registry,
            runtime_config=RuntimeConfig(tool_max_rounds=3, tool_max_calls_per_round=4),
            logger=logging.getLogger(__name__),
            search_tool_name="web_search",
            search_failsafe_max_rounds=6,
            search_failsafe_max_calls_per_round=4,
            request_guard=lambda r: enforce_request_budget(llm_config, provider, r),
        )
    # Round 2 HTTP request was never sent
    assert len(client.payloads) == 1


@pytest.mark.asyncio
async def test_claude_deferred_server_tool_use_pairs_across_rounds_non_stream_and_sse():
    """Round 1 emits deferred server_tool_use + client tool_use; Round 2 returns its result."""
    provider = _claude_provider()
    registry, executed = _make_registry()

    round1_non_stream = {
        "model": "claude-sonnet-5-5",
        "stop_reason": "tool_use",
        "content": [
            {
                "type": "server_tool_use",
                "id": "srvtoolu_def_1",
                "name": "web_search",
                "input": {"query": "deferred search"},
            },
            {
                "type": "tool_use",
                "id": "toolu_fetch_1",
                "name": "fetch_page",
                "input": {"url": "https://example.com/one"},
            },
        ],
    }
    round2_non_stream = {
        "model": "claude-sonnet-5-5",
        "stop_reason": "tool_use",
        "content": [
            {
                "type": "web_search_tool_result",
                "tool_use_id": "srvtoolu_def_1",
                "content": [
                    {
                        "type": "web_search_result",
                        "title": "Deferred Result",
                        "url": "https://example.com/deferred",
                        "encrypted_content": "DEFERRED_CIPHER",
                    }
                ],
            },
            {
                "type": "tool_use",
                "id": "toolu_fetch_2",
                "name": "fetch_page",
                "input": {"url": "https://example.com/deferred"},
            },
        ],
    }

    client = _RecordingClaudeClient(
        provider, [round1_non_stream, round2_non_stream, _step2_final_body()]
    )
    req = LLMRequest(
        model=provider.default_model,
        system_prompt="系统提示",
        messages=[LLMConversationMessage(role="user", content="延后搜索测试")],
        tools=registry.list_specs(),
        allow_tool_calls=True,
        builtin_search=True,
        temperature=0.7,
        max_output_tokens=256,
    )
    resp = await run_tool_call_loop(
        provider=provider,
        request=req,
        context=ToolExecutionContext(
            group_id="1",
            user_id="10001",
            sender_name="tester",
            provider_id=provider.id,
            model=provider.default_model,
        ),
        build_provider_client=lambda _p: client,
        tool_registry=registry,
        runtime_config=RuntimeConfig(tool_max_rounds=4, tool_max_calls_per_round=4),
        logger=logging.getLogger(__name__),
        search_tool_name="web_search",
        search_failsafe_max_rounds=6,
        search_failsafe_max_calls_per_round=4,
    )
    assert resp.text == "最终结论：已结合搜索与抓取完成确认。"
    assert executed == ["https://example.com/one", "https://example.com/deferred"]
    assert len(client.payloads) == 3
    # Round 2 wire payload retains the deferred server_tool_use
    assert [b["type"] for b in client.payloads[1]["messages"][1]["content"]] == [
        "server_tool_use",
        "tool_use",
    ]
    # Round 3 wire payload retains the cross-round web_search_tool_result
    assert [b["type"] for b in client.payloads[2]["messages"][3]["content"]] == [
        "web_search_tool_result",
        "tool_use",
    ]

    # Verify identical SSE assembly for deferred server_tool_use + cross-round result
    sse_r1 = [
        {
            "_sse_event": "content_block_start",
            "index": 0,
            "content_block": {
                "type": "server_tool_use",
                "id": "srvtoolu_def_1",
                "name": "web_search",
                "input": {"query": "deferred search"},
            },
        },
        {
            "_sse_event": "content_block_start",
            "index": 1,
            "content_block": {
                "type": "tool_use",
                "id": "toolu_fetch_1",
                "name": "fetch_page",
                "input": {"url": "https://example.com/one"},
            },
        },
    ]
    sse_r2 = [
        {
            "_sse_event": "content_block_start",
            "index": 0,
            "content_block": {
                "type": "web_search_tool_result",
                "tool_use_id": "srvtoolu_def_1",
                "content": [
                    {
                        "type": "web_search_result",
                        "title": "Deferred Result",
                        "url": "https://example.com/deferred",
                        "encrypted_content": "DEFERRED_CIPHER",
                    }
                ],
            },
        },
        {
            "_sse_event": "content_block_start",
            "index": 1,
            "content_block": {
                "type": "tool_use",
                "id": "toolu_fetch_2",
                "name": "fetch_page",
                "input": {"url": "https://example.com/deferred"},
            },
        },
    ]
    r1_stream = ClaudeProviderClient._assemble_stream_response(sse_r1, "claude-sonnet-5-5")
    r2_stream = ClaudeProviderClient._assemble_stream_response(sse_r2, "claude-sonnet-5-5")
    assert r1_stream.continuation_blocks == round1_non_stream["content"]
    assert r2_stream.continuation_blocks == round2_non_stream["content"]


@pytest.mark.asyncio
async def test_claude_duplicate_client_tool_ids_rejected_before_execution():
    provider = _claude_provider()
    registry, executed = _make_registry()

    dup_body = _step1_search_and_tool_body()
    dup_body["content"].append(
        {
            "type": "tool_use",
            "id": "toolu_fetch_1",
            "name": "fetch_page",
            "input": {"url": "https://example.com/dup"},
        }
    )
    client = _RecordingClaudeClient(provider, [dup_body])
    req = LLMRequest(
        model=provider.default_model,
        system_prompt="系统提示",
        messages=[LLMConversationMessage(role="user", content="重复 ID")],
        tools=registry.list_specs(),
        allow_tool_calls=True,
        builtin_search=True,
        temperature=0.7,
        max_output_tokens=256,
    )
    resp = await run_tool_call_loop(
        provider=provider,
        request=req,
        context=ToolExecutionContext(
            group_id="1",
            user_id="10001",
            sender_name="tester",
            provider_id=provider.id,
            model=provider.default_model,
        ),
        build_provider_client=lambda _p: client,
        tool_registry=registry,
        runtime_config=RuntimeConfig(tool_max_rounds=3, tool_max_calls_per_round=4),
        logger=logging.getLogger(__name__),
        search_tool_name="web_search",
        search_failsafe_max_rounds=6,
        search_failsafe_max_calls_per_round=4,
    )
    assert executed == []
    assert "重复的工具调用 ID" in resp.text
    assert len(client.payloads) == 1
