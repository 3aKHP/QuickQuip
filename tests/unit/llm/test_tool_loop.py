from __future__ import annotations

import base64
from copy import deepcopy
import json
import logging
from time import monotonic
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from quickquip.llm.config import ProviderConfig, RuntimeConfig
from quickquip.llm.loop_budget import LoopBudget, LoopBudgetExceeded, loop_budget_scope
from quickquip.llm.provider import LLMProviderError, LLMRequest, LLMResponse
from quickquip.llm.provider.openai_responses.client import OpenAIResponsesProviderClient
from quickquip.llm.tool_loop import run_tool_call_loop
from quickquip.llm.tool_registry import ToolRegistry
from quickquip.llm.tools import (
    LLMConversationMessage,
    LLMToolCall,
    LLMToolSpec,
    ToolExecutionContext,
)
from tests.fixtures.client_fingerprints import protocol_only_config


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


_TINY_PNG_B64 = base64.b64encode(
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc`\x00\x00"
    b"\x00\x02\x00\x01H\xaf\xa4q\x00\x00\x00\x00IEND\xaeB`\x82"
).decode("ascii")


class _SyntheticResponsesClient(OpenAIResponsesProviderClient):
    """Plays synthetic SSE event lists or JSON bodies through the real Responses client."""

    def __init__(
        self, config: ProviderConfig, outcomes: list[Any], *, single_dispatch: bool = False
    ):
        super().__init__(config, single_dispatch=single_dispatch)
        self.outcomes = list(outcomes)
        self.stream_payloads: list[dict[str, Any]] = []
        self.json_payloads: list[dict[str, Any]] = []

    async def _prepare_image_inputs(self, image_urls, inline_images=None, *, budget=None):
        return []

    def _get_api_key(self) -> str:
        return "test-key"

    async def _post_stream_sse(self, url, headers, payload):
        self.stream_payloads.append(payload)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    async def _post_json(self, url, headers, payload):
        self.json_payloads.append(payload)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


def _responses_provider(
    *, stream: bool = True, responses_profile: str = "codex-relay-hosted-tools"
) -> ProviderConfig:
    return protocol_only_config(
        ProviderConfig(
            id="test-resp",
            protocol="openai_responses",
            base_url="https://example.test/v1",
            api_key_env="K",
            default_model="gpt-test",
            models=["gpt-test"],
            stream_enabled=stream,
            responses_profile=responses_profile,
        )
    )


def _fc_item(
    name: str,
    call_id: str,
    item_id: str,
    arguments: str = '{"x":1}',
    *,
    status: str = "completed",
    namespace: str | None = None,
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "type": "function_call",
        "id": item_id,
        "call_id": call_id,
        "name": name,
        "arguments": arguments,
        "status": status,
    }
    if namespace is not None:
        item["namespace"] = namespace
    return item


def _build_responses_stream(
    items: list[dict[str, Any]],
    *,
    terminal_event: str = "response.completed",
    body_status: str = "completed",
    incomplete_details: dict[str, Any] | None = None,
    include_arg_deltas: bool = True,
) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = [{"type": "response.created"}]
    for index, item in enumerate(items):
        added_item = deepcopy(item)
        if item.get("type") == "function_call":
            added_item["status"] = "in_progress"
            added_item["arguments"] = ""
        events.append(
            {"type": "response.output_item.added", "output_index": index, "item": added_item}
        )
        if item.get("type") == "function_call":
            args = item["arguments"]
            if include_arg_deltas:
                events.append(
                    {
                        "type": "response.function_call_arguments.delta",
                        "output_index": index,
                        "item_id": item["id"],
                        "delta": args,
                    }
                )
            events.append(
                {
                    "type": "response.function_call_arguments.done",
                    "output_index": index,
                    "item_id": item["id"],
                    "arguments": args,
                }
            )
        elif item.get("type") == "message":
            for c_idx, part in enumerate(item.get("content", [])):
                text = part["text"]
                events.append(
                    {
                        "type": "response.output_text.delta",
                        "output_index": index,
                        "content_index": c_idx,
                        "item_id": item["id"],
                        "delta": text,
                    }
                )
                events.append(
                    {
                        "type": "response.output_text.done",
                        "output_index": index,
                        "content_index": c_idx,
                        "item_id": item["id"],
                        "text": text,
                    }
                )
        elif item.get("type") == "reasoning" and item.get("summary"):
            text = item["summary"][0]["text"]
            events.append(
                {
                    "type": "response.reasoning_summary_text.delta",
                    "output_index": index,
                    "item_id": item["id"],
                    "summary_index": 0,
                    "delta": text,
                }
            )
            events.append(
                {
                    "type": "response.reasoning_summary_text.done",
                    "output_index": index,
                    "item_id": item["id"],
                    "summary_index": 0,
                    "text": text,
                }
            )
        events.append(
            {"type": "response.output_item.done", "output_index": index, "item": deepcopy(item)}
        )
    response_body: dict[str, Any] = {
        "id": "resp_syn",
        "model": "gpt-test",
        "status": body_status,
        "output": deepcopy(items),
    }
    if incomplete_details is not None:
        response_body["incomplete_details"] = incomplete_details
    events.append({"type": terminal_event, "response": response_body})
    for seq, event in enumerate(events):
        event["sequence_number"] = seq
    return events


def _renumber_stream(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    for seq, event in enumerate(events):
        event["sequence_number"] = seq
    return events


def _make_counting_registry() -> tuple[
    ToolRegistry, list[LLMToolSpec], dict[str, AsyncMock], list[str]
]:
    registry = ToolRegistry()
    order: list[str] = []

    def _make_handler(name: str):
        async def _handler(args: dict[str, Any], _ctx: ToolExecutionContext) -> str:
            order.append(name)
            return f"{name}:{json.dumps(args, sort_keys=True)}"

        return _handler

    alpha_spec = LLMToolSpec(
        name="alpha",
        description="First synthetic counting tool",
        input_schema={
            "type": "object",
            "properties": {"x": {"type": "integer"}},
            "additionalProperties": False,
        },
    )
    beta_spec = LLMToolSpec(
        name="beta",
        description="Second synthetic counting tool",
        input_schema={
            "type": "object",
            "properties": {"x": {"type": "integer"}},
            "required": ["x"],
            "additionalProperties": False,
        },
    )
    alpha_handler = AsyncMock(side_effect=_make_handler("alpha"))
    beta_handler = AsyncMock(side_effect=_make_handler("beta"))
    registry.register(alpha_spec, alpha_handler)
    registry.register(beta_spec, beta_handler)
    return registry, [alpha_spec, beta_spec], {"alpha": alpha_handler, "beta": beta_handler}, order


def _make_turn_recorder() -> MagicMock:
    recorder = MagicMock()
    recorder.handle = None
    recorder.on_turn = MagicMock(return_value=[])
    recorder.deliver_turn = AsyncMock()
    return recorder


def _mutate_two_tool_stream(conflict: str, position: str) -> list[dict[str, Any]]:
    idx = 0 if position == "first" else 1
    other_idx = 1 - idx
    base_items = [
        _fc_item("alpha", "call_a", "fc_a", '{"x":1}'),
        _fc_item("beta", "call_b", "fc_b", '{"x":2}'),
    ]
    if conflict == "args_done_without_delta":
        events = _build_responses_stream(base_items, include_arg_deltas=False)
        target = next(
            e for e in events
            if e["type"] == "response.function_call_arguments.done" and e["output_index"] == idx
        )
        target["arguments"] = '{"x":99}'
        return events

    events = _build_responses_stream(base_items)
    terminal_out = events[-1]["response"]["output"]
    added_ev = next(
        e for e in events if e["type"] == "response.output_item.added" and e["output_index"] == idx
    )
    delta_ev = next(
        e for e in events
        if e["type"] == "response.function_call_arguments.delta" and e["output_index"] == idx
    )
    args_done_ev = next(
        e for e in events
        if e["type"] == "response.function_call_arguments.done" and e["output_index"] == idx
    )
    done_ev = next(
        e for e in events if e["type"] == "response.output_item.done" and e["output_index"] == idx
    )

    if conflict == "incomplete_with_calls":
        events[-1]["type"] = "response.incomplete"
        events[-1]["response"]["status"] = "incomplete"
        events[-1]["response"]["incomplete_details"] = {"reason": "max_output_tokens"}
    elif conflict == "completed_with_incomplete_status":
        events[-1]["response"]["status"] = "incomplete"
    elif conflict == "incomplete_with_completed_status":
        events[-1]["type"] = "response.incomplete"
    elif conflict == "item_incomplete":
        terminal_out[idx]["status"] = "incomplete"
        done_ev["item"]["status"] = "incomplete"
    elif conflict == "empty_terminal":
        terminal_out.clear()
    elif conflict == "missing_terminal_output":
        events[-1]["response"].pop("output")
    elif conflict == "added_type_conflict":
        added_ev["item"] = {
            "type": "message", "id": added_ev["item"]["id"], "role": "assistant", "content": [],
        }
    elif conflict == "added_id_conflict":
        added_ev["item"]["id"] = "fc_wrong"
    elif conflict == "added_missing_id":
        added_ev["item"].pop("id")
    elif conflict == "added_name_conflict":
        added_ev["item"]["name"] = "other_tool"
    elif conflict == "added_namespace_conflict":
        added_ev["item"]["namespace"] = "web"
    elif conflict == "added_call_id_conflict":
        added_ev["item"]["call_id"] = "call_wrong"
    elif conflict == "done_name_conflict":
        done_ev["item"]["name"] = "other_tool"
    elif conflict == "done_namespace_conflict":
        done_ev["item"]["namespace"] = "web"
    elif conflict == "done_call_id_conflict":
        done_ev["item"]["call_id"] = "call_wrong"
    elif conflict == "done_id_conflict":
        done_ev["item"]["id"] = "fc_wrong"
    elif conflict == "args_done_with_delta":
        args_done_ev["arguments"] = '{"x":99}'
    elif conflict == "args_delta_after_args_done":
        pos = events.index(args_done_ev) + 1
        events.insert(pos, dict(delta_ev, delta=""))
        _renumber_stream(events)
    elif conflict == "args_delta_after_item_done":
        pos = events.index(done_ev) + 1
        events.insert(pos, dict(delta_ev, delta=""))
        _renumber_stream(events)
    elif conflict == "duplicate_args_done":
        pos = events.index(args_done_ev) + 1
        events.insert(pos, dict(args_done_ev))
        _renumber_stream(events)
    elif conflict == "bool_output_index_delta":
        delta_ev["output_index"] = bool(idx)
    elif conflict == "bool_output_index_done":
        args_done_ev["output_index"] = bool(idx)
    elif conflict == "negative_output_index_added":
        added_ev["output_index"] = -1
    elif conflict == "duplicate_call_id":
        dup_id = terminal_out[other_idx]["call_id"]
        added_ev["item"]["call_id"] = done_ev["item"]["call_id"] = terminal_out[idx]["call_id"] = (
            dup_id
        )
    elif conflict == "duplicate_item_id":
        dup_id = terminal_out[other_idx]["id"]
        added_ev["item"]["id"] = done_ev["item"]["id"] = terminal_out[idx]["id"] = dup_id
        delta_ev["item_id"] = args_done_ev["item_id"] = dup_id
    elif conflict == "non_string_name":
        added_ev["item"]["name"] = done_ev["item"]["name"] = terminal_out[idx]["name"] = 42
    elif conflict == "null_item_id_on_args":
        events.remove(added_ev)
        done_ev["item"].pop("id")
        terminal_out[idx].pop("id")
        delta_ev["item_id"] = None
        args_done_ev["item_id"] = None
        _renumber_stream(events)
    else:
        raise AssertionError(f"Unknown conflict kind: {conflict}")
    return events


@pytest.mark.parametrize("position", ["first", "last"])
@pytest.mark.parametrize(
    "conflict",
    [
        "incomplete_with_calls",
        "completed_with_incomplete_status",
        "incomplete_with_completed_status",
        "item_incomplete",
        "empty_terminal",
        "missing_terminal_output",
        "added_type_conflict",
        "added_id_conflict",
        "added_missing_id",
        "added_name_conflict",
        "added_namespace_conflict",
        "added_call_id_conflict",
        "done_name_conflict",
        "done_namespace_conflict",
        "done_call_id_conflict",
        "done_id_conflict",
        "args_done_with_delta",
        "args_done_without_delta",
        "args_delta_after_args_done",
        "args_delta_after_item_done",
        "duplicate_args_done",
        "bool_output_index_delta",
        "bool_output_index_done",
        "negative_output_index_added",
        "duplicate_call_id",
        "duplicate_item_id",
        "non_string_name",
        "null_item_id_on_args",
    ],
)
async def test_responses_stream_tool_conflict_rejects_entire_batch(conflict, position):
    registry, specs, handlers, _ = _make_counting_registry()
    provider = _responses_provider(stream=True)
    events = _mutate_two_tool_stream(conflict, position)
    client = _SyntheticResponsesClient(provider, [events])
    recorder = _make_turn_recorder()
    context = ToolExecutionContext(
        group_id="1", user_id="2", sender_name="Member",
        provider_id=provider.id, model=provider.default_model,
    )
    request = LLMRequest(
        model="gpt-test",
        system_prompt="",
        messages=[LLMConversationMessage("user", "Run both tools")],
        tools=specs,
        allow_tool_calls=True,
        temperature=0.2,
        max_output_tokens=128,
    )

    with pytest.raises(LLMProviderError) as exc:
        await run_tool_call_loop(
            provider=provider,
            request=request,
            context=context,
            build_provider_client=lambda _p: client,
            tool_registry=registry,
            runtime_config=RuntimeConfig(tool_max_rounds=2),
            logger=logging.getLogger(__name__),
            search_tool_name="search_web",
            search_failsafe_max_rounds=3,
            search_failsafe_max_calls_per_round=3,
            turn_recorder=recorder,
        )

    assert not exc.value.transport
    assert not exc.value.http_reject
    assert len(client.stream_payloads) == 1
    assert len(client.json_payloads) == 0
    assert handlers["alpha"].await_count == 0
    assert handlers["beta"].await_count == 0
    assert context.outbound_images == []
    assert recorder.on_turn.call_count == 0
    assert recorder.deliver_turn.await_count == 0


async def test_responses_rejected_tool_batch_with_image_delivers_no_media():
    registry, specs, handlers, _ = _make_counting_registry()
    provider = _responses_provider(stream=True)
    items = [
        {
            "type": "image_generation_call",
            "id": "ig_1",
            "status": "completed",
            "output_format": "png",
            "result": _TINY_PNG_B64,
        },
        _fc_item("alpha", "call_a", "fc_a", '{"x":1}'),
        _fc_item("beta", "call_b", "fc_b", '{"x":2}', status="incomplete"),
    ]
    events = _build_responses_stream(items)
    client = _SyntheticResponsesClient(provider, [events])
    recorder = _make_turn_recorder()
    context = ToolExecutionContext(
        group_id="1", user_id="2", sender_name="Member",
        provider_id=provider.id, model=provider.default_model,
    )
    request = LLMRequest(
        model="gpt-test",
        system_prompt="",
        messages=[LLMConversationMessage("user", "Draw and run")],
        tools=specs,
        allow_tool_calls=True,
        temperature=0.2,
        max_output_tokens=128,
    )

    with pytest.raises(LLMProviderError):
        await run_tool_call_loop(
            provider=provider,
            request=request,
            context=context,
            build_provider_client=lambda _p: client,
            tool_registry=registry,
            runtime_config=RuntimeConfig(tool_max_rounds=2),
            logger=logging.getLogger(__name__),
            search_tool_name="search_web",
            search_failsafe_max_rounds=3,
            search_failsafe_max_calls_per_round=3,
            turn_recorder=recorder,
        )

    assert len(client.stream_payloads) == 1
    assert handlers["alpha"].await_count == 0
    assert handlers["beta"].await_count == 0
    assert context.outbound_images == []
    assert recorder.on_turn.call_count == 0


@pytest.mark.parametrize(
    ("body_status", "items"),
    [
        (
            "incomplete",
            [_fc_item("alpha", "call_a", "fc_a", '{"x":1}'), _fc_item("beta", "call_b", "fc_b")],
        ),
        (
            "completed",
            [
                _fc_item("alpha", "call_a", "fc_a", '{"x":1}'),
                _fc_item("beta", "call_b", "fc_b", '{"x":2}', status="incomplete"),
            ],
        ),
        (
            "completed",
            [
                _fc_item("alpha", "call_a", "fc_a", '{"x":1}'),
                {
                    "type": "function_call", "id": "fc_b", "call_id": "call_b",
                    "name": 42, "arguments": '{"x":2}', "status": "completed",
                },
            ],
        ),
        (
            "completed",
            [
                _fc_item("alpha", "call_a", "fc_a", '{"x":1}'),
                _fc_item("beta", "call_a", "fc_b", '{"x":2}'),
            ],
        ),
    ],
)
async def test_responses_non_stream_tool_conflict_rejects_before_handlers(body_status, items):
    registry, specs, handlers, _ = _make_counting_registry()
    provider = _responses_provider(stream=False)
    body = {"id": "resp_ns", "model": "gpt-test", "status": body_status, "output": items}
    client = _SyntheticResponsesClient(provider, [body])
    request = LLMRequest(
        model="gpt-test",
        system_prompt="",
        messages=[LLMConversationMessage("user", "Run both")],
        tools=specs,
        allow_tool_calls=True,
        temperature=0.2,
        max_output_tokens=128,
    )

    with pytest.raises(LLMProviderError) as exc:
        await run_tool_call_loop(
            provider=provider,
            request=request,
            context=ToolExecutionContext(
                group_id="1", user_id="2", sender_name="Member",
                provider_id=provider.id, model=provider.default_model,
            ),
            build_provider_client=lambda _p: client,
            tool_registry=registry,
            runtime_config=RuntimeConfig(tool_max_rounds=2),
            logger=logging.getLogger(__name__),
            search_tool_name="search_web",
            search_failsafe_max_rounds=3,
            search_failsafe_max_calls_per_round=3,
        )

    assert not exc.value.transport
    assert len(client.json_payloads) == 1
    assert handlers["alpha"].await_count == 0
    assert handlers["beta"].await_count == 0


@pytest.mark.parametrize("bad_args", ["", "   ", '{"x":', '{"x":"not_int"}'])
async def test_responses_consistent_invalid_args_reach_registry_with_zero_execution(bad_args):
    registry, specs, handlers, order = _make_counting_registry()
    provider = _responses_provider(stream=True)
    round1 = _build_responses_stream(
        [
            _fc_item("alpha", "call_bad", "fc_a", bad_args),
            _fc_item("beta", "call_ok", "fc_b", '{"x":2}'),
        ]
    )
    round2 = _build_responses_stream(
        [
            {
                "type": "message",
                "id": "msg_done",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": "已处理反馈"}],
            }
        ]
    )
    client = _SyntheticResponsesClient(provider, [round1, round2])
    request = LLMRequest(
        model="gpt-test",
        system_prompt="",
        messages=[LLMConversationMessage("user", "Try args")],
        tools=specs,
        allow_tool_calls=True,
        temperature=0.2,
        max_output_tokens=128,
    )

    result = await run_tool_call_loop(
        provider=provider,
        request=request,
        context=ToolExecutionContext(
            group_id="1", user_id="2", sender_name="Member",
            provider_id=provider.id, model=provider.default_model,
        ),
        build_provider_client=lambda _p: client,
        tool_registry=registry,
        runtime_config=RuntimeConfig(tool_max_rounds=2),
        logger=logging.getLogger(__name__),
        search_tool_name="search_web",
        search_failsafe_max_rounds=3,
        search_failsafe_max_calls_per_round=3,
    )

    assert result.text == "已处理反馈"
    assert handlers["alpha"].await_count == 0
    assert handlers["beta"].await_count == 1
    assert order == ["beta"]
    assert len(client.stream_payloads) == 2
    outputs = [
        item for item in client.stream_payloads[1]["input"]
        if item.get("type") == "function_call_output"
    ]
    assert [item["call_id"] for item in outputs] == ["call_bad", "call_ok"]
    assert "失败" in outputs[0]["output"]
    assert outputs[1]["output"] == 'beta:{"x": 2}'


async def test_responses_valid_empty_object_unknown_tool_multi_tool_order_and_cipher_replay():
    registry, specs, handlers, order = _make_counting_registry()
    provider = _responses_provider(stream=True)
    reasoning_item = {
        "type": "reasoning",
        "id": "rs_turn1",
        "summary": [{"type": "summary_text", "text": "规划工具"}],
        "encrypted_content": "enc_current_turn_secret",
    }
    round1 = _build_responses_stream(
        [
            reasoning_item,
            _fc_item("alpha", "call_1", "fc_1", "{}"),
            _fc_item("unknown_tool", "call_u", "fc_u", "{}"),
            _fc_item("beta", "call_2", "fc_2", '{"x":7}'),
        ]
    )
    round2 = _build_responses_stream(
        [
            {
                "type": "message",
                "id": "msg_final",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": "全部完成"}],
            }
        ]
    )
    client = _SyntheticResponsesClient(provider, [round1, round2])
    request = LLMRequest(
        model="gpt-test",
        system_prompt="",
        messages=[LLMConversationMessage("user", "Run valid tools")],
        tools=specs,
        allow_tool_calls=True,
        temperature=0.2,
        max_output_tokens=128,
    )

    result = await run_tool_call_loop(
        provider=provider,
        request=request,
        context=ToolExecutionContext(
            group_id="1", user_id="2", sender_name="Member",
            provider_id=provider.id, model=provider.default_model,
        ),
        build_provider_client=lambda _p: client,
        tool_registry=registry,
        runtime_config=RuntimeConfig(tool_max_rounds=2),
        logger=logging.getLogger(__name__),
        search_tool_name="search_web",
        search_failsafe_max_rounds=3,
        search_failsafe_max_calls_per_round=3,
    )

    assert result.text == "全部完成"
    assert order == ["alpha", "beta"]
    assert handlers["alpha"].await_count == 1
    assert handlers["beta"].await_count == 1
    second_input = client.stream_payloads[1]["input"]
    replayed_reasoning = [item for item in second_input if item.get("type") == "reasoning"]
    assert replayed_reasoning == [reasoning_item]
    outputs = [item for item in second_input if item.get("type") == "function_call_output"]
    assert [item["call_id"] for item in outputs] == ["call_1", "call_u", "call_2"]
    assert outputs[0]["output"] == "alpha:{}"
    assert "unknown_tool" in outputs[1]["output"]
    assert outputs[2]["output"] == 'beta:{"x": 7}'


async def test_responses_plain_text_incomplete_and_400_downgrade_with_budget_controls():
    registry, specs, handlers, _ = _make_counting_registry()
    provider = _responses_provider(stream=True)
    truncated = _build_responses_stream(
        [
            {
                "type": "message",
                "id": "msg_trunc",
                "role": "assistant",
                "status": "incomplete",
                "content": [{"type": "output_text", "text": "半截正文"}],
            }
        ],
        terminal_event="response.incomplete",
        body_status="incomplete",
        incomplete_details={"reason": "max_output_tokens"},
    )
    history_reasoning = {
        "type": "reasoning",
        "id": "rs_old",
        "summary": [],
        "encrypted_content": "enc_closed_history",
    }
    history_msg = {
        "type": "message",
        "id": "msg_old",
        "role": "assistant",
        "status": "completed",
        "content": [{"type": "output_text", "text": "旧回答"}],
    }
    client = _SyntheticResponsesClient(
        provider,
        [
            LLMProviderError("HTTP 400 bad request", status_code=400, http_reject=True),
            truncated,
        ],
    )
    request = LLMRequest(
        model="gpt-test",
        system_prompt="",
        messages=[
            LLMConversationMessage("user", "Earlier"),
            LLMConversationMessage(
                "assistant", "旧回答", native_content=[history_reasoning, history_msg]
            ),
            LLMConversationMessage("user", "Continue"),
        ],
        tools=specs,
        allow_tool_calls=True,
        temperature=0.2,
        max_output_tokens=128,
    )
    budget = LoopBudget(4, 6, 10, monotonic() + 10)
    with loop_budget_scope(budget):
        result = await run_tool_call_loop(
            provider=provider,
            request=request,
            context=ToolExecutionContext(
                group_id="1", user_id="2", sender_name="Member",
                provider_id=provider.id, model=provider.default_model,
            ),
            build_provider_client=lambda _p: client,
            tool_registry=registry,
            runtime_config=RuntimeConfig(tool_max_rounds=2),
            logger=logging.getLogger(__name__),
            search_tool_name="search_web",
            search_failsafe_max_rounds=3,
            search_failsafe_max_calls_per_round=3,
        )

    assert result.text == "半截正文"
    assert result.finish_reason == "length"
    assert handlers["alpha"].await_count == 0
    assert handlers["beta"].await_count == 0
    assert len(client.stream_payloads) == 2
    assert any(item.get("type") == "reasoning" for item in client.stream_payloads[0]["input"])
    assert not any(item.get("type") == "reasoning" for item in client.stream_payloads[1]["input"])

    # Semantic tool conflict must NOT trigger 400 downgrade and consumes single model call.
    conflict_events = _mutate_two_tool_stream("item_incomplete", "first")
    client2 = _SyntheticResponsesClient(provider, [conflict_events], single_dispatch=True)
    budget2 = LoopBudget(4, 6, 10, monotonic() + 10)
    with loop_budget_scope(budget2), pytest.raises(LLMProviderError):
        await run_tool_call_loop(
            provider=provider,
            request=LLMRequest(
                model="gpt-test",
                system_prompt="",
                messages=request.messages,
                tools=specs,
                allow_tool_calls=True,
                temperature=0.2,
                max_output_tokens=128,
            ),
            context=ToolExecutionContext(
                group_id="1", user_id="2", sender_name="Member",
                provider_id=provider.id, model=provider.default_model,
            ),
            build_provider_client=lambda _p: client2,
            tool_registry=registry,
            runtime_config=RuntimeConfig(tool_max_rounds=2),
            logger=logging.getLogger(__name__),
            search_tool_name="search_web",
            search_failsafe_max_rounds=3,
            search_failsafe_max_calls_per_round=3,
        )
    assert len(client2.stream_payloads) == 1
    assert budget2.model_calls == 1


class _PositionalFakeRecorder:
    """Minimal TurnRecorder stand-in exposing last_execution_ids."""

    def __init__(self) -> None:
        self.handle = MagicMock(loop_id="loop-dup")
        self.last_execution_ids: tuple[str, ...] = ()
        self.started: list[str] = []
        self.finished: list[tuple[str, str]] = []
        self.skipped: list[tuple[str, str]] = []

    def on_turn(self, _response, *, declared_calls, executable_calls, has_more_rounds,
                native_state_omission=None):
        exec_ids = [f"exec-{i}" for i in range(len(declared_calls))]
        self.last_execution_ids = tuple(exec_ids)
        return {call.id: eid for call, eid in zip(declared_calls, exec_ids, strict=True)}

    async def deliver_turn(self) -> None:
        return None

    def mark_interrupted(self, _reason: str) -> None:
        return None

    def on_tool_started(self, execution_id: str) -> None:
        self.started.append(execution_id)

    def on_tool_finished(self, execution_id: str, result, *, retention: str = "bounded") -> None:
        self.finished.append((execution_id, result.content))

    def on_tool_skipped(self, execution_id: str, reason) -> None:
        self.skipped.append((execution_id, str(reason)))


async def test_duplicate_provider_call_ids_execute_and_skip_by_position():
    registry = ToolRegistry()
    spec = LLMToolSpec(name="echo", description="Echo", input_schema={"type": "object"})
    registry.register(spec, AsyncMock(side_effect=["first", "second"]))
    request = LLMRequest(
        model="test",
        system_prompt="",
        messages=[LLMConversationMessage("user", "hi")],
        tools=[spec],
        allow_tool_calls=True,
        temperature=0.0,
        max_output_tokens=128,
    )
    client = AsyncMock()
    client.complete.side_effect = [
        LLMResponse(
            text="",
            model="test",
            tool_calls=[
                LLMToolCall(id="dup", name="echo", arguments_json="{}"),
                LLMToolCall(id="dup", name="echo", arguments_json="{}"),
            ],
        ),
        LLMResponse(text="done", model="test"),
    ]
    recorder = _PositionalFakeRecorder()
    result = await run_tool_call_loop(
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
        runtime_config=RuntimeConfig(tool_max_rounds=2, tool_max_calls_per_round=1),
        logger=logging.getLogger(__name__),
        search_tool_name="search_web",
        search_failsafe_max_rounds=3,
        search_failsafe_max_calls_per_round=3,
        turn_recorder=recorder,
    )
    assert result.text == "done"
    assert recorder.started == ["exec-0"]
    assert recorder.finished == [("exec-0", "first")]
    assert recorder.skipped == [("exec-1", "limit")]


async def test_claude_duplicate_call_ids_mark_all_declared_executions_blocked():
    registry = ToolRegistry()
    spec = LLMToolSpec(name="echo", description="Echo", input_schema={"type": "object"})
    registry.register(spec, AsyncMock(return_value="nope"))
    request = LLMRequest(
        model="claude-test",
        system_prompt="",
        messages=[LLMConversationMessage("user", "hi")],
        tools=[spec],
        allow_tool_calls=True,
        temperature=0.0,
        max_output_tokens=128,
    )
    client = AsyncMock()
    client.complete.return_value = LLMResponse(
        text="",
        model="claude-test",
        tool_calls=[
            LLMToolCall(id="dup", name="echo", arguments_json="{}"),
            LLMToolCall(id="dup", name="echo", arguments_json="{}"),
        ],
    )
    recorder = _PositionalFakeRecorder()
    result = await run_tool_call_loop(
        provider=ProviderConfig(
            id="claude", protocol="claude", base_url="https://example.test/v1",
            api_key_env="K", default_model="claude-test", models=["claude-test"],
        ),
        request=request,
        context=ToolExecutionContext(
            group_id="1", user_id="2", sender_name="Member", provider_id="claude",
            model="claude-test",
        ),
        build_provider_client=lambda _provider: client,
        tool_registry=registry,
        runtime_config=RuntimeConfig(tool_max_rounds=2, tool_max_calls_per_round=4),
        logger=logging.getLogger(__name__),
        search_tool_name="search_web",
        search_failsafe_max_rounds=3,
        search_failsafe_max_calls_per_round=3,
        turn_recorder=recorder,
    )
    assert "重复的工具调用 ID" in result.text
    assert recorder.started == []
    assert recorder.skipped == [("exec-0", "blocked"), ("exec-1", "blocked")]
