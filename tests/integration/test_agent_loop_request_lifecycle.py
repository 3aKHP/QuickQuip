"""Request cancellation and trigger attribution across the real service/store boundary."""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

import quickquip.llm.service as service_module
from quickquip.llm.agent_records import TriggerKind
from quickquip.llm.provider import LLMResponse
from quickquip.llm.tools import LLMToolCall
from tests.fixtures.agent_loop import CollectingSink


async def _reply(service, *, private=False, **kwargs):
    args = dict(user_id="2002", sender_name="Tester", prompt="Check the result.", **kwargs)
    if private:
        return await service.generate_private_reply(**args)
    return await service.generate_reply(group_id=1001, **args)


@pytest.mark.parametrize(
    ("stage", "delivery_enabled", "private"),
    [
        ("first_provider", True, False),
        ("first_provider", False, False),
        ("first_provider", True, True),
        ("next_provider", True, False),
        ("tool", True, False),
        ("delivery", True, False),
    ],
)
async def test_cancellation_closes_loop_preserves_facts_and_allows_next_request(
    llm_service, patch_provider_builder, monkeypatch, stage, delivery_enabled, private
):
    if private:
        llm_service.start_private_session(2002)
    runtime = llm_service.config.runtime
    monkeypatch.setattr(runtime, "agent_delivery_intermediate_enabled", delivery_enabled)
    monkeypatch.setattr(runtime, "agent_delivery_final_enabled", delivery_enabled)
    monkeypatch.setattr(runtime, "reply_split_threshold_chars", 120)
    monkeypatch.setattr(runtime, "reply_chunk_max_chars", 240)
    text = "A" * 120 + "\n\n" + "B" * 120 + "\n\n" + "C" * 120
    blocked = asyncio.Event()

    async def wait_for_cancellation():
        blocked.set()
        await asyncio.Future()

    async def complete(request):
        if stage == "first_provider" or client.complete.await_count == 2:
            await wait_for_cancellation()
        return LLMResponse(
            text=text, model=request.model, finish_reason="tool_calls",
            tool_calls=[
                LLMToolCall(
                    id=f"call-{i}",
                    name="member_profile",
                    arguments_json='{"action":"lookup","query":"2002"}',
                )
                for i in range(2)
            ],
        )

    client = AsyncMock()
    client.complete.side_effect = complete
    patch_provider_builder(lambda provider: client)
    async def execute(arguments, context):
        if stage == "tool" and execute_mock.await_count == 2:
            await wait_for_cancellation()
        return await llm_service._tool_member_profile(arguments, context)

    execute_mock = AsyncMock(side_effect=execute)
    spec = llm_service.tool_registry.get_specs(["member_profile"])[0]
    llm_service.tool_registry.register(spec, execute_mock)
    sink = CollectingSink()

    async def deliver(delivery_id, payload):
        if stage == "delivery" and delivery_mock.await_count == 2:
            await wait_for_cancellation()
        return await sink(delivery_id, payload)

    delivery_mock = AsyncMock(side_effect=deliver)
    task = asyncio.create_task(
        _reply(llm_service, private=private, delivery_sink=delivery_mock)
    )
    try:
        await asyncio.wait_for(blocked.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        if not task.done():
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    with llm_service.store._connect() as conn:
        loop = dict(conn.execute("SELECT * FROM agent_loops").fetchone())
        turns = [dict(row) for row in conn.execute("SELECT * FROM agent_turns")]
        tools = [dict(row) for row in conn.execute(
            "SELECT * FROM agent_tool_executions ORDER BY call_index"
        )]
        deliveries = [dict(row) for row in conn.execute(
            "SELECT * FROM agent_deliveries ORDER BY delivery_index"
        )]
        attempts = [dict(row) for row in conn.execute(
            "SELECT * FROM agent_delivery_attempts ORDER BY rowid"
        )]

    assert task.cancelled()
    assert loop["status"] == "interrupted"
    assert loop["closed_at"] is not None
    assert loop["terminal_reason"] == "request_cancelled"
    assert loop["scope_key"] == ("private:2002" if private else "1001")
    if stage == "first_provider":
        assert turns == tools == deliveries == attempts == []
        assert execute_mock.await_count == delivery_mock.await_count == 0
    else:
        assert len(turns) == 1
        assert [row["status"] for row in tools] == {
            "next_provider": ["succeeded", "succeeded"],
            "tool": ["succeeded", "indeterminate"],
            "delivery": ["not_executed", "not_executed"],
        }[stage]
        assert [row["status"] for row in deliveries] == (
            ["sent", "unknown", "skipped"] if stage == "delivery" else ["sent"] * 3
        )
        assert [row["status"] for row in attempts] == (
            ["sent", "unknown"] if stage == "delivery" else ["sent"] * 3
        )
        assert execute_mock.await_count == (0 if stage == "delivery" else 2)
        assert delivery_mock.await_count == (2 if stage == "delivery" else 3)
        assert all(row["result_json"] for row in tools if row["status"] == "succeeded")
    assert client.complete.await_count == (2 if stage == "next_provider" else 1)

    client.complete.side_effect = None
    client.complete.return_value = LLMResponse(text=text, model="gpt-test")
    next_sink = CollectingSink()
    tool_attempts_before = execute_mock.await_count
    delivery_attempts_before = delivery_mock.await_count
    result = await _reply(llm_service, private=private, delivery_sink=next_sink)

    assert result["agent_turn_row_id"] is not None
    assert result["reply"] == ("" if delivery_enabled else text)
    assert len(next_sink.deliveries) == (3 if delivery_enabled else 0)
    assert execute_mock.await_count == tool_attempts_before
    assert delivery_mock.await_count == delivery_attempts_before
    with llm_service.store._connect() as conn:
        loops = [dict(row) for row in conn.execute("SELECT * FROM agent_loops ORDER BY rowid")]
        assert len(loops) == 2
        assert loops[0] == loop
        assert loops[1]["status"] == "completed"
        assert loops[1]["closed_at"] is not None
        assert [dict(row) for row in conn.execute(
            "SELECT * FROM agent_turns WHERE loop_id = ?", (loop["loop_id"],)
        )] == turns
        assert [dict(row) for row in conn.execute(
            "SELECT * FROM agent_tool_executions ORDER BY call_index"
        )] == tools
        assert [dict(row) for row in conn.execute(
            "SELECT * FROM agent_deliveries WHERE loop_id = ? ORDER BY delivery_index",
            (loop["loop_id"],),
        )] == deliveries


@pytest.mark.parametrize(
    ("private", "trigger", "expected"),
    [
        (False, TriggerKind.GROUP_PASSIVE, "group_passive"),
        (False, TriggerKind.GROUP_DIRECT, "group_direct"),
        (False, None, "group_direct"),
        (True, TriggerKind.PRIVATE_DIRECT, "private_direct"),
        (True, None, "private_direct"),
    ],
)
async def test_request_trigger_is_persisted(
    llm_service, patch_provider_builder, private, trigger, expected
):
    if private:
        llm_service.start_private_session(2002)
    client = AsyncMock()
    client.complete.return_value = LLMResponse(text="Done.", model="gpt-test")
    patch_provider_builder(lambda provider: client)
    result = await _reply(llm_service, private=private, trigger_kind=trigger)

    assert result["reply"] == "Done."
    assert result["agent_turn_row_id"] is not None
    with llm_service.store._connect() as conn:
        row = conn.execute("SELECT trigger_kind, status FROM agent_loops").fetchone()
    assert row["trigger_kind"] == expected
    assert row["status"] == "completed"
    loops = llm_service.store.load_closed_loops("private:2002" if private else "1001")
    assert len(loops) == 1
    assert loops[0].trigger_kind == expected


@pytest.mark.parametrize(
    ("trigger", "executions", "reason"),
    [
        (TriggerKind.GROUP_PASSIVE, 4, "passive_budget_exceeded"),
        (TriggerKind.BOREDOM, 4, "passive_budget_exceeded"),
        (TriggerKind.GROUP_DIRECT, 7, "tool_round_limit"),
    ],
)
async def test_tool_round_cap_and_intermediate_delivery(
    llm_service, patch_provider_builder, monkeypatch, trigger, executions, reason,
):
    runtime = llm_service.config.runtime
    monkeypatch.setattr(runtime, "tool_max_rounds", 7)
    monkeypatch.setattr(runtime, "agent_delivery_intermediate_enabled", True)
    client = AsyncMock()

    async def complete(request):
        return LLMResponse(
            text="我再看一下。", model=request.model, finish_reason="tool_calls",
            tool_calls=[LLMToolCall(
                id=f"call-{client.complete.await_count}", name="member_profile",
                arguments_json='{"action":"lookup","query":"2002"}',
            )],
        )

    client.complete.side_effect = complete
    patch_provider_builder(lambda provider: client)
    execute = AsyncMock(return_value="已查询")
    spec = llm_service.tool_registry.get_specs(["member_profile"])[0]
    llm_service.tool_registry.register(spec, execute)
    sink = CollectingSink()

    result = await _reply(llm_service, trigger_kind=trigger, delivery_sink=sink)

    assert result["llm_used"] is True
    assert client.complete.await_count == executions + 1
    assert execute.await_count == executions
    with llm_service.store._connect() as conn:
        loop = conn.execute("SELECT status, terminal_reason FROM agent_loops").fetchone()
        assert tuple(loop) == ("interrupted", reason)
    if trigger is TriggerKind.GROUP_DIRECT:
        assert result["reply"] == "我再看一下。"
        assert "cancelled_reason" not in result
        assert len(sink.deliveries) == executions
    else:
        assert result["reply"] == "" and result["cancelled_reason"] == reason
        assert sink.deliveries == []


@pytest.mark.parametrize("stage", ["tool", "final_delivery"])
async def test_passive_deadline_converges_inflight_audit(
    llm_service, patch_provider_builder, monkeypatch, stage,
):
    monkeypatch.setattr(service_module, "PASSIVE_LOOP_WALL_CLOCK_BUDGET_S", 1.0)
    runtime = llm_service.config.runtime
    monkeypatch.setattr(runtime, "agent_delivery_intermediate_enabled", True)
    monkeypatch.setattr(runtime, "agent_delivery_final_enabled", True)
    monkeypatch.setattr(runtime, "reply_split_threshold_chars", 120)
    monkeypatch.setattr(runtime, "reply_chunk_max_chars", 240)
    entered = asyncio.Event()
    cleaned_up = asyncio.Event()
    sink = CollectingSink()
    text = "A" * 120 + "\n\n" + "B" * 120 + "\n\n" + "C" * 120
    client = AsyncMock()

    async def stall():
        entered.set()
        try:
            await asyncio.Future()
        finally:
            cleaned_up.set()

    async def complete(request):
        return LLMResponse(
            text=text, model=request.model,
            tool_calls=(
                [
                    LLMToolCall(
                        id="running-tool",
                        name="member_profile",
                        arguments_json='{"action":"lookup","query":"2002"}',
                    )
                ]
                if stage == "tool"
                else []
            ),
        )

    async def execute(arguments, context):
        await stall()

    async def deliver(delivery_id, payload):
        if sink.deliveries:
            await stall()
        return await sink(delivery_id, payload)

    client.complete.side_effect = complete
    patch_provider_builder(lambda provider: client)
    spec = llm_service.tool_registry.get_specs(["member_profile"])[0]
    llm_service.tool_registry.register(spec, execute)
    result = await asyncio.wait_for(
        _reply(llm_service, trigger_kind=TriggerKind.GROUP_PASSIVE, delivery_sink=deliver),
        timeout=5,
    )

    assert entered.is_set() and cleaned_up.is_set()
    assert result["reply"] == "" and result["cancelled_reason"] == "passive_budget_exceeded"
    assert result["llm_used"] is True
    assert client.complete.await_count == 1
    with llm_service.store._connect() as conn:
        loop = conn.execute("SELECT status, terminal_reason, closed_at FROM agent_loops").fetchone()
        assert tuple(loop)[:2] == ("interrupted", "passive_budget_exceeded")
        assert loop["closed_at"] is not None
        tools = [r[0] for r in conn.execute("SELECT status FROM agent_tool_executions")]
        deliveries = [r[0] for r in conn.execute(
            "SELECT status FROM agent_deliveries ORDER BY delivery_index"
        )]
    if stage == "tool":
        assert tools == ["indeterminate"]
        assert deliveries and set(deliveries) == {"suppressed"}
        assert sink.deliveries == []
    else:
        assert tools == []
        assert deliveries == ["sent", "unknown", "skipped"]
        assert len(sink.deliveries) == 1


@pytest.mark.parametrize("stage", ["queue", "preprocessing"])
async def test_passive_deadline_before_agent_loop(
    llm_service, patch_provider_builder, monkeypatch, stage,
):
    monkeypatch.setattr(service_module, "PASSIVE_LOOP_WALL_CLOCK_BUDGET_S", 0.5)
    client = AsyncMock()
    patch_provider_builder(lambda provider: client)
    entered = asyncio.Event()

    async def stall_preprocessing(**kwargs):
        entered.set()
        await asyncio.Future()

    if stage == "queue":
        monkeypatch.setattr(llm_service.config.runtime, "group_max_concurrency", 1)
        async with llm_service._scope_gate.guarded("1001"):
            result = await asyncio.wait_for(
                _reply(llm_service, trigger_kind=TriggerKind.GROUP_PASSIVE), timeout=5,
            )
    else:
        monkeypatch.setattr(llm_service, "_preprocess_images_for_model", stall_preprocessing)
        result = await asyncio.wait_for(
            _reply(llm_service, trigger_kind=TriggerKind.GROUP_PASSIVE,
                   image_urls=["https://example.test/image.png"]), timeout=5,
        )
        assert entered.is_set()
    assert result["reply"] == "" and result["cancelled_reason"] == "passive_budget_exceeded"
    assert result["llm_used"] is False
    client.complete.assert_not_awaited()
    assert llm_service.store.load_closed_loops("1001") == []
