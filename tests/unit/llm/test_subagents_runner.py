"""Unit tests for the thin SubAgent foundation and tool_registry cancellation propagation."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from time import monotonic

import pytest

from quickquip.llm.config import (
    LLMConfig,
    ProviderConfig,
    RuntimeConfig,
    SubAgentRoleConfig,
    SubAgentsConfig,
)
from quickquip.llm.loop_budget import LoopBudget, current_loop_budget, loop_budget_scope
from quickquip.llm.provider import LLMRequest, LLMResponse
from quickquip.llm.provider.scheduler import (
    CallPriority,
    current_call_priority,
    provider_call_priority,
)
from quickquip.llm.provider.trace import current_agent_loop_id, trace_agent_loop
from quickquip.llm.service import _degraded_llm_service
from quickquip.llm.session import ParentCancelled, SessionInvalidated
from quickquip.llm.subagents import (
    ARCHIVIST_SPEC,
    AUTO_DREAM_SPEC,
    SubAgentBudget,
    SubAgentCancelled,
    SubAgentConcurrencyPool,
    SubAgentRunner,
    SubAgentSpec,
    resolve_subagent_budget,
    resolve_subagent_route,
)
from quickquip.llm.tool_registry import ToolRegistry
from quickquip.llm.tools import (
    LLMToolCall,
    LLMToolOutput,
    LLMToolSpec,
    ToolExecutionContext,
)
from quickquip.llm.usage import (
    _ENVELOPE_TOKENS,
    _EPOCH_HISTORY_ROWS,
    _EPOCH_HISTORY_TOKENS,
    _MEDIA_IMAGE_COUNT,
    _PATCH_TOKENS,
    _record_usage,
    current_usage_run_id,
    envelope_meter,
    epoch_meter,
    epoch_rows_meter,
    media_meter,
    patch_meter,
    usage_scope,
)
from quickquip.llm.usage_store import LLMUsageStore


def _make_provider(
    provider_id: str,
    *,
    model: str = "fast-model",
    models: list[str] | None = None,
    enabled: bool = True,
    extra_body: dict | None = None,
    retry_max_attempts: int = 5,
    retry_base_delay: float = 2.0,
) -> ProviderConfig:
    model_list = list(models or [model])
    return ProviderConfig(
        id=provider_id,
        protocol="openai",
        base_url="https://api.example.test/v1",
        api_key_env=f"{provider_id.upper()}_KEY",
        default_model=model,
        models=model_list,
        enabled=enabled,
        extra_body=dict(extra_body or {}),
        retry_max_attempts=retry_max_attempts,
        retry_base_delay=retry_base_delay,
    )


def _make_config(
    *,
    subagents: SubAgentsConfig | None = None,
    providers: dict[str, ProviderConfig] | None = None,
    default_provider: str = "main",
) -> LLMConfig:
    provs = providers if providers is not None else {
        "main": _make_provider("main", model="main-model", models=["main-model", "main-fast"]),
        "fast": _make_provider("fast", model="fast-model", models=["fast-model", "fast-mini"]),
        "dream": _make_provider("dream", model="dream-model", models=["dream-model"]),
        "legacy": _make_provider("legacy", model="legacy-model", models=["legacy-model"]),
    }
    return LLMConfig(
        runtime=RuntimeConfig(enabled=True, default_provider=default_provider),
        providers=provs,
        subagents=subagents or SubAgentsConfig(),
    )


def _dummy_spec(name: str) -> LLMToolSpec:
    return LLMToolSpec(
        name=name,
        description=f"tool {name}",
        input_schema={
            "type": "object",
            "properties": {"q": {"type": "string"}},
            "additionalProperties": False,
        },
    )


# ---------------------------------------------------------------------------
# tool_registry.execute() cancellation propagation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exc_cls",
    [SessionInvalidated, ParentCancelled, SubAgentCancelled],
)
async def test_tool_registry_execute_reraises_cancel_exceptions(exc_cls):
    registry = ToolRegistry()

    async def handler(arguments, context):
        raise exc_cls("stop now")

    registry.register(_dummy_spec("cancel_probe"), handler)
    call = LLMToolCall(id="c1", name="cancel_probe", arguments_json="{}")
    ctx = ToolExecutionContext(
        group_id="10001",
        user_id="20001",
        sender_name="tester",
        provider_id="main",
        model="main-model",
    )

    with pytest.raises(exc_cls, match="stop now"):
        await registry.execute(call, ctx)


@pytest.mark.asyncio
async def test_tool_registry_execute_still_wraps_ordinary_errors():
    registry = ToolRegistry()

    async def handler(arguments, context):
        raise ValueError("bad input")

    registry.register(_dummy_spec("err_probe"), handler)
    call = LLMToolCall(id="c1", name="err_probe", arguments_json="{}")
    ctx = ToolExecutionContext(
        group_id="10001",
        user_id="20001",
        sender_name="tester",
        provider_id="main",
        model="main-model",
    )

    result = await registry.execute(call, ctx)
    assert result.is_error is True
    assert "bad input" in result.content


@pytest.mark.asyncio
async def test_parent_cancelled_from_tool_cancels_generate_reply_silently(
    llm_service, patch_provider_builder,
):
    from quickquip.llm.agent_records import LoopStatus

    class Client:
        async def complete(self, request):
            return LLMResponse(
                text="",
                model=request.model,
                tool_calls=[
                    LLMToolCall(
                        id="call-parent-cancel",
                        name="cancel_parent_tool",
                        arguments_json="{}",
                    ),
                ],
            )

    executed = False

    async def cancel_tool(arguments, context):
        nonlocal executed
        executed = True
        raise ParentCancelled("parent session cancelled during tool")

    llm_service.tool_registry.register(_dummy_spec("cancel_parent_tool"), cancel_tool)
    llm_service.config = replace(
        llm_service.config,
        runtime=replace(llm_service.config.runtime, tool_calling_enabled=True),
        tools=replace(
            llm_service.config.tools,
            enabled=["cancel_parent_tool"],
            enabled_mode="replace",
        ),
    )
    patch_provider_builder(lambda _provider: Client())

    result = await llm_service.generate_reply(
        group_id=1001,
        user_id="2002",
        sender_name="tester",
        prompt="run cancel probe",
        message_id="msg-parent-cancel-1",
        recent_messages=[],
    )

    assert executed is True
    assert result["reply"] == ""
    assert "LLM 调用异常" not in result["reply"]
    assert result["llm_used"] is False
    assert result["cancelled_reason"] == "session_invalidated"

    with llm_service.store._connect() as conn:
        loop_row = conn.execute("SELECT status, terminal_reason FROM agent_loops").fetchone()
    assert loop_row is not None
    assert loop_row["status"] == LoopStatus.INTERRUPTED.value
    assert loop_row["terminal_reason"] == "session_invalidated"


# ---------------------------------------------------------------------------
# Route & budget resolution
# ---------------------------------------------------------------------------


def test_resolve_subagent_route_precedence_and_sanitization():
    providers = {
        "main": _make_provider(
            "main",
            model="main-model",
            models=["main-model", "main-fast"],
            extra_body={"tools": ["injected"], "max_tokens": 99999, "safe_flag": True},
            retry_max_attempts=6,
            retry_base_delay=3.0,
        ),
        "fast": _make_provider("fast", model="fast-model", models=["fast-model", "fast-mini"]),
        "rolep": _make_provider("rolep", model="role-model", models=["role-model"]),
        "legacy": _make_provider("legacy", model="legacy-model", models=["legacy-model"]),
    }
    config = _make_config(
        providers=providers,
        subagents=SubAgentsConfig(
            default_provider_id="fast",
            default_model="fast-mini",
            default_reasoning_effort="low",
            roles={
                "archivist": SubAgentRoleConfig(
                    provider_id="rolep",
                    model="role-model",
                    reasoning_effort="medium",
                ),
            },
        ),
    )

    # 1. Legacy explicit beats role and default
    legacy_route = resolve_subagent_route(
        config,
        "archivist",
        parent_provider_id="main",
        parent_model="main-model",
        mode="sync",
        legacy_provider_id="legacy",
        legacy_model="legacy-model",
    )
    assert legacy_route.provider.id == "legacy"
    assert legacy_route.model == "legacy-model"
    assert legacy_route.retry_policy.max_attempts == 2  # archivist max_retries=1 => <= 2

    # 2. Role config beats global subagents.default_*
    role_route = resolve_subagent_route(
        config, "archivist", parent_provider_id="main", parent_model="main-model", mode="sync",
    )
    assert role_route.provider.id == "rolep"
    assert role_route.model == "role-model"
    assert role_route.reasoning_effort == "medium"

    # 3. Default beats sync parent inheritance
    default_route = resolve_subagent_route(
        config, "other_role", parent_provider_id="main", parent_model="main-model", mode="sync",
    )
    assert default_route.provider.id == "fast"
    assert default_route.model == "fast-mini"
    assert default_route.reasoning_effort == "low"

    # 4. Sync inherits parent when both role & default are empty; strips private extra_body
    config_empty = _make_config(providers=providers, subagents=SubAgentsConfig())
    sync_route = resolve_subagent_route(
        config_empty,
        "archivist",
        parent_provider_id="main",
        parent_model="main-fast",
        mode="sync",
    )
    assert sync_route.provider.id == "main"
    assert sync_route.model == "main-fast"
    assert sync_route.provider.extra_body == {"safe_flag": True}
    assert sync_route.retry_policy.max_attempts == 2
    assert sync_route.retry_policy.base_delay <= 1.0

    # 5. background_silent falls back to runtime.default_provider, NOT parent route
    bg_route = resolve_subagent_route(
        config_empty,
        "auto_dream",
        parent_provider_id="fast",
        parent_model="fast-mini",
        mode="background_silent",
    )
    assert bg_route.provider.id == "main"
    assert bg_route.model == "main-model"
    assert bg_route.retry_policy.max_attempts == 3  # auto_dream max_retries=2 => <= 3


def test_resolve_subagent_budget_override_hierarchy():
    config = _make_config(
        subagents=SubAgentsConfig(
            timeout_seconds=45,
            max_model_calls=7,
            max_tool_calls=15,
            max_concurrent_global=2,
            max_concurrent_per_scope=1,
            default_reasoning_effort="low",
            roles={
                "archivist": SubAgentRoleConfig(
                    timeout_seconds=12,
                    max_tool_calls=4,
                    reasoning_effort="medium",
                ),
            },
        )
    )
    resolved = resolve_subagent_budget(config, ARCHIVIST_SPEC)
    assert resolved.budget.timeout_seconds == 12
    assert resolved.budget.max_tool_calls == 4
    # Non-overridden fields inherit ARCHIVIST_SPEC.default_budget
    assert resolved.budget.max_model_calls == ARCHIVIST_SPEC.default_budget.max_model_calls
    assert resolved.budget.max_input_tokens == ARCHIVIST_SPEC.default_budget.max_input_tokens
    assert resolved.budget.reasoning_effort == "medium"
    # Role concurrency capped by global SubAgentsConfig limit (min(3, 2) == 2)
    assert resolved.max_concurrent_global == 2
    assert resolved.max_concurrent_per_scope == 1


# ---------------------------------------------------------------------------
# Concurrency pool & busy admission
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_concurrency_pool_busy_per_scope_and_global():
    pool = SubAgentConcurrencyPool()
    assert pool.try_acquire(
        "archivist", "g1", max_concurrent_global=2, max_concurrent_per_scope=1,
    )
    # Same scope rejected immediately
    assert not pool.try_acquire(
        "archivist", "g1", max_concurrent_global=2, max_concurrent_per_scope=1,
    )
    # Second scope accepted up to role global cap
    assert pool.try_acquire(
        "archivist", "g2", max_concurrent_global=2, max_concurrent_per_scope=1,
    )
    # Third scope rejected by role global cap
    assert not pool.try_acquire(
        "archivist", "g3", max_concurrent_global=2, max_concurrent_per_scope=1,
    )
    pool.release("archivist", "g1")
    assert pool.try_acquire(
        "archivist", "g3", max_concurrent_global=2, max_concurrent_per_scope=1,
    )


@pytest.mark.asyncio
async def test_runner_returns_busy_immediately_when_scope_saturated():
    runner = SubAgentRunner()
    config = _make_config()
    entered = asyncio.Event()
    release = asyncio.Event()

    class BlockingClient:
        async def complete(self, request: LLMRequest) -> LLMResponse:
            entered.set()
            await release.wait()
            return LLMResponse(text="done", model=request.model, input_tokens=10, output_tokens=5)

    first = asyncio.create_task(
        runner.run(
            config=config,
            spec=ARCHIVIST_SPEC,
            scope_key="10001",
            system_prompt="sys",
            user_prompt="update profile",
            parent_provider_id="main",
            parent_model="main-model",
            build_provider_client_fn=lambda provider: BlockingClient(),
        )
    )
    await entered.wait()

    second = await runner.run(
        config=config,
        spec=ARCHIVIST_SPEC,
        scope_key="10001",
        system_prompt="sys",
        user_prompt="concurrent update",
        parent_provider_id="main",
        parent_model="main-model",
        build_provider_client_fn=lambda provider: BlockingClient(),
    )
    assert second.status == "busy"
    assert second.error_code == "busy"

    release.set()
    first_result = await first
    assert first_result.status == "completed"
    assert runner.pool.active_count() == 0


# ---------------------------------------------------------------------------
# LoopBudget isolation, CallPriority.BACKGROUND, blacklist & anti-recursion
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_loop_budget_isolation_and_background_priority():
    runner = SubAgentRunner()
    config = _make_config()
    observed: dict[str, object] = {}

    class InspectingClient:
        async def complete(self, request: LLMRequest) -> LLMResponse:
            observed["priority"] = current_call_priority()
            observed["child_budget"] = current_loop_budget()
            observed["session_id"] = request.session.id
            observed["epoch_id"] = request.epoch_id
            return LLMResponse(text="ok", model=request.model, input_tokens=20, output_tokens=10)

    parent_deadline = monotonic() + 60.0
    parent_budget = LoopBudget(
        max_tool_rounds=2,
        max_model_calls=2,
        max_physical_attempts=4,
        deadline_monotonic=parent_deadline,
    )

    with (
        loop_budget_scope(parent_budget),
        provider_call_priority(CallPriority.EXPLICIT),
    ):
        result = await runner.run(
            config=config,
            spec=ARCHIVIST_SPEC,
            scope_key="10001",
            system_prompt="sys",
            user_prompt="hello",
            parent_provider_id="main",
            parent_model="main-model",
            build_provider_client_fn=lambda provider: InspectingClient(),
        )
        assert current_call_priority() == CallPriority.EXPLICIT
        assert current_loop_budget() is parent_budget

    assert result.status == "completed"
    assert result.text == "ok"
    assert observed["priority"] == CallPriority.BACKGROUND
    assert observed["child_budget"] is not parent_budget
    # Parent budget counters must remain completely untouched
    assert parent_budget.model_calls == 0
    assert parent_budget.tool_rounds == 0
    assert parent_budget.physical_attempts == 0


@pytest.mark.asyncio
async def test_loop_budget_deadline_clamped_to_tighter_parent_deadline():
    runner = SubAgentRunner()
    config = _make_config()

    class SlowClient:
        async def complete(self, request: LLMRequest) -> LLMResponse:
            await asyncio.sleep(2.0)
            return LLMResponse(text="late", model=request.model)

    parent_budget = LoopBudget(
        max_tool_rounds=4,
        max_model_calls=4,
        max_physical_attempts=4,
        deadline_monotonic=monotonic() + 0.05,
    )
    with loop_budget_scope(parent_budget):
        result = await runner.run(
            config=config,
            spec=ARCHIVIST_SPEC,
            scope_key="10001",
            system_prompt="sys",
            user_prompt="slow",
            parent_provider_id="main",
            parent_model="main-model",
            build_provider_client_fn=lambda provider: SlowClient(),
        )

    assert result.status == "timeout"
    assert result.error_code == "timeout"
    assert parent_budget.model_calls == 0


@pytest.mark.asyncio
async def test_blacklist_and_anti_recursion_enforcement():
    runner = SubAgentRunner()
    config = _make_config()
    registry = ToolRegistry()
    for name in (
        "archivist_get_member",
        "write_memory",
        "delete_memory",
        "use_capability",
        "investigate_group_history",
        "member_profile",
        "send_sticker",
        "custom_blocked",
    ):
        registry.register(_dummy_spec(name), lambda args, ctx: "ok")

    seen_tools: list[list[str]] = []

    class CaptureToolsClient:
        async def complete(self, request: LLMRequest) -> LLMResponse:
            seen_tools.append(sorted(spec.name for spec in request.tools))
            return LLMResponse(text="ok", model=request.model, input_tokens=15, output_tokens=5)

    # Archivist strips all forbidden tools including write_memory and entry tools
    res_arch = await runner.run(
        config=config,
        spec=replace(ARCHIVIST_SPEC, forbidden_tools=frozenset({"custom_blocked"})),
        scope_key="10001",
        system_prompt="sys",
        user_prompt="check",
        tool_registry=registry,
        parent_provider_id="main",
        parent_model="main-model",
        build_provider_client_fn=lambda provider: CaptureToolsClient(),
    )
    assert res_arch.status == "completed"
    assert seen_tools[-1] == ["archivist_get_member"]

    # Auto-dream allows write_memory / delete_memory, still strips entry tools even if misconfigured
    misconfigured_dream = replace(
        AUTO_DREAM_SPEC,
        allowed_mutation_tools=frozenset({
            "write_memory", "delete_memory", "member_profile", "use_capability",
        }),
        forbidden_tools=frozenset({"custom_blocked"}),
    )
    res_dream = await runner.run(
        config=config,
        spec=misconfigured_dream,
        scope_key="10001",
        system_prompt="sys",
        user_prompt="dream",
        tool_registry=registry,
        build_provider_client_fn=lambda provider: CaptureToolsClient(),
    )
    assert res_dream.status == "completed"
    assert seen_tools[-1] == ["archivist_get_member", "delete_memory", "write_memory"]


@pytest.mark.asyncio
async def test_tool_budget_cap_marks_partial_and_token_budget_fails():
    runner = SubAgentRunner()
    config = _make_config()
    registry = ToolRegistry()
    registry.register(_dummy_spec("archivist_read"), lambda args, ctx: LLMToolOutput("found"))

    spec = SubAgentSpec(
        id="archivist",
        mode="sync",
        default_budget=SubAgentBudget(
            timeout_seconds=10,
            max_model_calls=4,
            max_tool_calls=1,
            max_input_tokens=24_000,
            max_total_tokens=48_000,
        ),
        max_concurrent_global=2,
        max_concurrent_per_scope=1,
    )

    calls = 0

    class MultiRoundClient:
        async def complete(self, request: LLMRequest) -> LLMResponse:
            nonlocal calls
            calls += 1
            if calls == 1:
                return LLMResponse(
                    text="",
                    model=request.model,
                    tool_calls=[
                        LLMToolCall(id="t1", name="archivist_read", arguments_json="{}"),
                        LLMToolCall(id="t2", name="archivist_read", arguments_json="{}"),
                    ],
                    input_tokens=20,
                    output_tokens=10,
                )
            return LLMResponse(
                text="wrapped up with partial data",
                model=request.model,
                input_tokens=30,
                output_tokens=10,
            )

    res = await runner.run(
        config=config,
        spec=spec,
        scope_key="10001",
        system_prompt="sys",
        user_prompt="read twice",
        tool_registry=registry,
        parent_provider_id="main",
        parent_model="main-model",
        build_provider_client_fn=lambda provider: MultiRoundClient(),
    )
    assert res.status == "partial"
    assert res.error_code == "budget_exceeded"
    assert res.tool_calls == 1
    assert res.model_calls == 2

    # Tiny input token budget fails before calling provider
    tight_spec = replace(
        spec,
        default_budget=replace(spec.default_budget, max_input_tokens=1, max_total_tokens=2),
    )
    res_tight = await runner.run(
        config=config,
        spec=tight_spec,
        scope_key="10001",
        system_prompt="sys " * 50,
        user_prompt="huge prompt",
        parent_provider_id="main",
        parent_model="main-model",
        build_provider_client_fn=lambda provider: MultiRoundClient(),
    )
    assert res_tight.status == "failed"
    assert res_tight.error_code == "budget_exceeded"


# ---------------------------------------------------------------------------
# Cancellation (message / scope / watchdog / shutdown) & degraded LLMService
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cancel_for_message_and_cancel_for_scope():
    runner = SubAgentRunner()
    config = _make_config()
    started_a = asyncio.Event()
    started_b = asyncio.Event()

    class WaitForeverClient:
        def __init__(self, marker: asyncio.Event):
            self._marker = marker

        async def complete(self, request: LLMRequest) -> LLMResponse:
            self._marker.set()
            await asyncio.Future()
            raise AssertionError("unreachable")

    task_a = asyncio.create_task(
        runner.run(
            config=config,
            spec=ARCHIVIST_SPEC,
            scope_key="10001",
            system_prompt="sys",
            user_prompt="a",
            trigger_message_id="msg-1",
            parent_provider_id="main",
            parent_model="main-model",
            build_provider_client_fn=lambda provider: WaitForeverClient(started_a),
        )
    )
    task_b = asyncio.create_task(
        runner.run(
            config=config,
            spec=AUTO_DREAM_SPEC,
            scope_key="10002",
            system_prompt="sys",
            user_prompt="b",
            build_provider_client_fn=lambda provider: WaitForeverClient(started_b),
        )
    )
    await asyncio.gather(started_a.wait(), started_b.wait())
    assert runner.active_task_count == 2

    # Cancelling msg-1 cancels task_a without touching task_b
    assert runner.cancel_for_message("10001", "msg-1") == 1
    result_a = await task_a
    assert result_a.status == "cancelled"
    assert result_a.error_code == "cancelled"
    assert not task_b.done()

    # Cancelling scope 10002 cancels task_b
    assert runner.cancel_for_scope("10002") == 1
    result_b = await task_b
    assert result_b.status == "cancelled"
    assert runner.active_task_count == 0
    assert runner.pool.active_count() == 0


@pytest.mark.asyncio
async def test_parent_watchdog_cancels_in_flight_subagent():
    runner = SubAgentRunner()
    config = _make_config()
    entered = asyncio.Event()
    invalidated = False

    def parent_check() -> None:
        if invalidated:
            raise SessionInvalidated("parent cleared")

    class SlowClient:
        async def complete(self, request: LLMRequest) -> LLMResponse:
            entered.set()
            await asyncio.sleep(5.0)
            return LLMResponse(text="too late", model=request.model)

    task = asyncio.create_task(
        runner.run(
            config=config,
            spec=ARCHIVIST_SPEC,
            scope_key="10001",
            system_prompt="sys",
            user_prompt="watch",
            parent_provider_id="main",
            parent_model="main-model",
            parent_cancel_check=parent_check,
            watchdog_interval=0.03,
            build_provider_client_fn=lambda provider: SlowClient(),
        )
    )
    await entered.wait()
    invalidated = True
    result = await task
    assert result.status == "cancelled"
    assert result.error_code == "cancelled"


@pytest.mark.asyncio
async def test_runner_shutdown_drains_tasks_and_degraded_service_safe():
    degraded = _degraded_llm_service(RuntimeError("boot failed"))
    assert hasattr(degraded, "subagent_runner")

    config = _make_config()
    entered = asyncio.Event()
    order: list[str] = []

    class HangingClient:
        async def complete(self, request: LLMRequest) -> LLMResponse:
            entered.set()
            try:
                await asyncio.Future()
            finally:
                order.append("subagent_cancelled")
            raise AssertionError("unreachable")

    orig_aclose = degraded.mcp_manager.aclose

    async def tracked_aclose():
        order.append("mcp_closed")
        await orig_aclose()

    degraded.mcp_manager.aclose = tracked_aclose  # type: ignore[method-assign]

    task = asyncio.create_task(
        degraded.subagent_runner.run(
            config=config,
            spec=AUTO_DREAM_SPEC,
            scope_key="10001",
            system_prompt="sys",
            user_prompt="drain me",
            build_provider_client_fn=lambda provider: HangingClient(),
        )
    )
    await entered.wait()

    await degraded.shutdown(timeout=2.0)
    res = await task
    assert res.status == "cancelled"
    assert order == ["subagent_cancelled", "mcp_closed"]

    # After shutdown, new subagent runs are immediately rejected as cancelled
    after = await degraded.subagent_runner.run(
        config=config,
        spec=ARCHIVIST_SPEC,
        scope_key="10001",
        system_prompt="sys",
        user_prompt="after shutdown",
        parent_provider_id="main",
        parent_model="main-model",
        build_provider_client_fn=lambda provider: HangingClient(),
    )
    assert after.status == "cancelled"


# ---------------------------------------------------------------------------
# Real LLMUsageStore.epoch_series() zero ghost sawtooth regression test
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_subagent_zeros_five_parent_meters_and_injects_no_ghost_epoch_series(
    tmp_path, monkeypatch,
):
    store = LLMUsageStore(tmp_path / "usage.db")
    monkeypatch.setattr("quickquip.llm.usage_store.usage_store", store)

    runner = SubAgentRunner()
    config = _make_config()
    parent_provider = config.providers["main"]
    seen_child_loop_id: list[str | None] = []
    seen_child_run_id: list[str | None] = []

    class FakeClientWrapper:
        def __init__(self, provider: ProviderConfig):
            self.config = provider

        async def complete(self, request: LLMRequest) -> LLMResponse:
            seen_child_loop_id.append(current_agent_loop_id())
            seen_child_run_id.append(current_usage_run_id())
            resp = LLMResponse(
                text="profile updated",
                model=request.model,
                input_tokens=120,
                output_tokens=30,
            )
            await _record_usage(
                self, request, resp, monotonic() - 0.01, False, "ok",
            )
            return resp

    parent_loop_ids: list[str | None] = []

    @trace_agent_loop
    async def run_parent_turn():
        parent_loop_ids.append(current_agent_loop_id())
        parent_client = FakeClientWrapper(parent_provider)
        parent_req = LLMRequest(
            model="main-model",
            system_prompt="p",
            messages=[],
            temperature=0.0,
            max_output_tokens=128,
        )
        parent_resp = LLMResponse(
            text="parent", model="main-model", input_tokens=500, output_tokens=80,
        )
        with (
            usage_scope("chat", group_id="10001", persona_id="p1", run_id="run-abc"),
            envelope_meter(420),
            epoch_meter(9800),
            epoch_rows_meter(14),
            media_meter(2),
            patch_meter(260),
        ):
            await _record_usage(
                parent_client, parent_req, parent_resp, monotonic() - 0.02, False, "ok",
            )
            sub_result = await runner.run(
                config=config,
                spec=ARCHIVIST_SPEC,
                scope_key="10001",
                system_prompt="sys",
                user_prompt="update",
                parent_provider_id="main",
                parent_model="main-model",
                build_provider_client_fn=lambda provider: FakeClientWrapper(provider),
            )
            # Parent ContextVars must be fully restored after subagent completes
            assert _ENVELOPE_TOKENS.get() == 420
            assert _EPOCH_HISTORY_TOKENS.get() == 9800
            assert _EPOCH_HISTORY_ROWS.get() == 14
            assert _MEDIA_IMAGE_COUNT.get() == 2
            assert _PATCH_TOKENS.get() == 260
            return sub_result

    sub_result = await run_parent_turn()
    assert sub_result.status == "completed"
    assert seen_child_loop_id[0] is not None
    assert seen_child_loop_id[0] != parent_loop_ids[0]
    assert seen_child_run_id[0] == "run-abc"

    # Both rows exist in llm_usage_events, with child having NULL for all 5 meters
    with store.connect() as conn:
        rows = [
            dict(row)
            for row in conn.execute("SELECT * FROM llm_usage_events ORDER BY id ASC").fetchall()
        ]
    assert len(rows) == 2
    parent_row, child_row = rows
    assert parent_row["feature"] == "chat"
    assert parent_row["envelope_tokens"] == 420
    assert parent_row["epoch_history_tokens"] == 9800
    assert parent_row["epoch_history_rows"] == 14
    assert parent_row["media_image_count"] == 2
    assert parent_row["patch_tokens"] == 260

    assert child_row["feature"] == "subagent:archivist"
    assert child_row["group_id"] == "10001"
    assert child_row["persona_id"] is None
    assert child_row["run_id"] == "run-abc"
    assert child_row["agent_loop_id"] == seen_child_loop_id[0]
    assert child_row["envelope_tokens"] is None
    assert child_row["epoch_history_tokens"] is None
    assert child_row["epoch_history_rows"] is None
    assert child_row["media_image_count"] is None
    assert child_row["patch_tokens"] is None

    # Critical regression check: epoch_series MUST contain ONLY the parent point (no ghost sawtooth)
    series = store.epoch_series(cutoff="2000-01-01T00:00:00+00:00", group_id="10001")
    assert len(series) == 1
    assert series[0]["agent_loop_id"] == parent_loop_ids[0]
    assert series[0]["epoch_history_tokens"] == 9800


def test_subagents_package_dependency_boundaries():
    import ast
    from pathlib import Path

    pkg_dir = Path(__file__).resolve().parents[3] / "src/quickquip/llm/subagents"
    py_files = sorted(pkg_dir.rglob("*.py"))
    assert py_files, "expected Python modules in quickquip.llm.subagents"

    forbidden_prefixes = (
        "nonebot",
        "fastapi",
        "quickquip.app",
        "quickquip.adapters",
        "quickquip.llm.capability_pack",
        "quickquip.llm.service",
        "quickquip.llm.service_parts",
        "quickquip.llm.archivist_tools",
        "quickquip.profiles",
    )
    for path in py_files:
        rel_name = path.relative_to(pkg_dir).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith(forbidden_prefixes), (
                        f"{rel_name} imports forbidden module {alias.name}"
                    )
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith(forbidden_prefixes), (
                    f"{rel_name} imports from forbidden module {node.module}"
                )

    # Guard that definition.py remains a superset of capability_pack's guard sets
    # without introducing a runtime import from quickquip.llm.subagents.
    from quickquip.llm.capability_pack import (
        SUBAGENT_FORBIDDEN_TOOLS,
        _PRIVATE_REQUEST_FIELDS,
    )
    from quickquip.llm.subagents.definition import (
        BASE_SUBAGENT_FORBIDDEN_TOOLS,
        PRIVATE_REQUEST_FIELDS,
    )

    assert BASE_SUBAGENT_FORBIDDEN_TOOLS >= SUBAGENT_FORBIDDEN_TOOLS
    assert PRIVATE_REQUEST_FIELDS >= _PRIVATE_REQUEST_FIELDS
