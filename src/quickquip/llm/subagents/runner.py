"""Thin SubAgent runner with strict budget, priority, meter and lifecycle isolation."""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections import Counter
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, replace
from threading import Lock
from time import monotonic
from typing import TYPE_CHECKING, Any

from quickquip.llm.config import LLMConfig, ProviderConfig
from quickquip.llm.config_document import resolve_model_provider
from quickquip.llm.config_errors import ConfigError
from quickquip.llm.epoch import create_epoch_id
from quickquip.llm.loop_budget import (
    LoopBudget,
    LoopBudgetExceeded,
    current_loop_budget,
    loop_budget_scope,
)
from quickquip.llm.pricing import normalize_usage
from quickquip.llm.provider import LLMRequest, LLMResponse, RetryPolicy, build_provider_client
from quickquip.llm.provider.scheduler import CallPriority, provider_call_priority
from quickquip.llm.provider.trace import agent_loop_trace_boundary, current_agent_loop_id
from quickquip.llm.request_budget import estimate_request_tokens, resolve_input_budget
from quickquip.llm.session import SessionInvalidated, create_session_identity
from quickquip.llm.subagents.definition import (
    BASE_SUBAGENT_FORBIDDEN_TOOLS,
    BUILTIN_SUBAGENT_SPECS,
    PRIVATE_REQUEST_FIELDS,
    ParentCancelled,
    SubAgentBudget,
    SubAgentMode,
    SubAgentResult,
    SubAgentSpec,
    SubAgentStatus,
)
from quickquip.llm.tool_loop import run_tool_call_loop
from quickquip.llm.tool_registry import ToolRegistry
from quickquip.llm.tools import (
    LLMConversationMessage,
    LLMToolOutput,
    LLMToolResult,
    ToolExecutionContext,
)
from quickquip.llm.usage import (
    current_usage_run_id,
    envelope_meter,
    epoch_meter,
    epoch_rows_meter,
    media_meter,
    patch_meter,
    usage_scope,
)

if TYPE_CHECKING:
    from quickquip.llm.image_preprocessor import ImagePreprocessor

logger = logging.getLogger(__name__)

_TOOL_CAP_NOTICE = "工具调用额度已用尽，请基于已取得的资料直接完成回复。"
_OUTPUT_LIMIT_REASONS = frozenset({"length", "max_tokens", "MAX_TOKENS"})


def _shared_forbidden_tools() -> frozenset[str]:
    from quickquip.llm.capability_pack import SUBAGENT_FORBIDDEN_TOOLS

    return BASE_SUBAGENT_FORBIDDEN_TOOLS | SUBAGENT_FORBIDDEN_TOOLS


def _private_request_fields() -> frozenset[str]:
    from quickquip.llm.capability_pack import _PRIVATE_REQUEST_FIELDS

    return PRIVATE_REQUEST_FIELDS | _PRIVATE_REQUEST_FIELDS


@dataclass(frozen=True, slots=True)
class ResolvedSubAgentRoute:
    """Validated provider, model, retry policy and reasoning effort for a SubAgent run."""

    provider: ProviderConfig
    model: str
    retry_policy: RetryPolicy
    reasoning_effort: str = ""


@dataclass(frozen=True, slots=True)
class ResolvedSubAgentBudget:
    """Effective runtime budget and concurrency limits resolved for a SubAgent role."""

    budget: SubAgentBudget
    max_concurrent_global: int
    max_concurrent_per_scope: int
    total_concurrent_global: int


class SubAgentConcurrencyPool:
    """Queue-free immediate concurrency admission guarded by a threading lock."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._total_active = 0
        self._role_active: Counter[str] = Counter()
        self._role_scopes: Counter[tuple[str, str]] = Counter()

    def try_acquire(
        self,
        role_id: str,
        scope_key: str,
        *,
        max_concurrent_global: int,
        max_concurrent_per_scope: int,
        total_concurrent_global: int | None = None,
    ) -> bool:
        with self._lock:
            if (
                total_concurrent_global is not None
                and self._total_active >= total_concurrent_global
            ):
                return False
            if self._role_active[role_id] >= max_concurrent_global:
                return False
            if self._role_scopes[(role_id, scope_key)] >= max_concurrent_per_scope:
                return False
            self._total_active += 1
            self._role_active[role_id] += 1
            self._role_scopes[(role_id, scope_key)] += 1
            return True

    def release(self, role_id: str, scope_key: str) -> None:
        with self._lock:
            self._total_active = max(0, self._total_active - 1)
            if self._role_active[role_id] <= 1:
                self._role_active.pop(role_id, None)
            else:
                self._role_active[role_id] -= 1
            key = (role_id, scope_key)
            if self._role_scopes[key] <= 1:
                self._role_scopes.pop(key, None)
            else:
                self._role_scopes[key] -= 1

    def active_count(self, role_id: str | None = None) -> int:
        with self._lock:
            if role_id is None:
                return self._total_active
            return self._role_active.get(role_id, 0)


def resolve_subagent_budget(config: LLMConfig, spec: SubAgentSpec) -> ResolvedSubAgentBudget:
    """Resolve effective budget: roles[id] non-None override > spec.default_budget > global."""
    global_cfg = config.subagents
    role_cfg = global_cfg.roles.get(spec.id)
    base = spec.default_budget

    def pick_int(field_name: str) -> int:
        role_val = getattr(role_cfg, field_name) if role_cfg is not None else None
        if role_val is not None:
            return role_val
        spec_val = getattr(base, field_name)
        if spec_val > 0:
            return spec_val
        return getattr(global_cfg, field_name)

    reasoning_effort = (
        (role_cfg.reasoning_effort if role_cfg is not None else "")
        or global_cfg.default_reasoning_effort
        or base.reasoning_effort
    )
    budget = SubAgentBudget(
        timeout_seconds=pick_int("timeout_seconds"),
        max_model_calls=pick_int("max_model_calls"),
        max_tool_calls=pick_int("max_tool_calls"),
        max_input_tokens=pick_int("max_input_tokens"),
        max_total_tokens=pick_int("max_total_tokens"),
        reasoning_effort=reasoning_effort,
    )
    total_global = max(1, global_cfg.max_concurrent_global)
    role_global = (
        min(spec.max_concurrent_global, total_global)
        if spec.max_concurrent_global > 0
        else total_global
    )
    global_per_scope = max(1, global_cfg.max_concurrent_per_scope)
    role_per_scope = (
        min(spec.max_concurrent_per_scope, global_per_scope)
        if spec.max_concurrent_per_scope > 0
        else global_per_scope
    )
    return ResolvedSubAgentBudget(
        budget=budget,
        max_concurrent_global=max(1, role_global),
        max_concurrent_per_scope=max(1, role_per_scope),
        total_concurrent_global=total_global,
    )


def resolve_subagent_route(
    config: LLMConfig,
    role_id: str,
    *,
    parent_provider_id: str = "",
    parent_model: str = "",
    mode: SubAgentMode = "sync",
    legacy_provider_id: str = "",
    legacy_model: str = "",
    max_retries: int | None = None,
) -> ResolvedSubAgentRoute:
    """Resolve and validate the SubAgent provider/model route.

    Precedence:
      1. Explicit legacy override (``legacy_provider_id`` / ``legacy_model``)
      2. ``settings.subagents.roles[role_id]``
      3. ``settings.subagents.default_*``
      4. ``mode == "sync"`` -> inherit parent route (fallback ``runtime.default_provider``);
         ``mode == "background_silent"`` -> ``runtime.default_provider``.
    """
    subagents_cfg = config.subagents
    role_cfg = subagents_cfg.roles.get(role_id)
    runtime_default_provider = config.runtime.default_provider or ""

    if legacy_provider_id:
        provider_id = legacy_provider_id
        selected_model = legacy_model
    elif legacy_model:
        provider_id = parent_provider_id if (mode == "sync" and parent_provider_id) else (
            runtime_default_provider
        )
        selected_model = legacy_model
    elif role_cfg is not None and role_cfg.provider_id:
        provider_id = role_cfg.provider_id
        selected_model = role_cfg.model
    elif subagents_cfg.default_provider_id:
        provider_id = subagents_cfg.default_provider_id
        selected_model = subagents_cfg.default_model
    elif mode == "sync" and parent_provider_id:
        provider_id = parent_provider_id
        selected_model = parent_model
    else:
        provider_id = runtime_default_provider
        selected_model = ""

    resolved = resolve_model_provider(config, provider_id, selected_model)
    wire_model = resolved.aliases.get(selected_model, selected_model or resolved.default_model)

    builtin_spec = BUILTIN_SUBAGENT_SPECS.get(role_id)
    spec_effort = builtin_spec.default_budget.reasoning_effort if builtin_spec else ""
    reasoning_effort = (
        (role_cfg.reasoning_effort if role_cfg is not None else "")
        or subagents_cfg.default_reasoning_effort
        or spec_effort
        or resolved.reasoning_effort
    )

    retry_cap = (
        max_retries
        if max_retries is not None
        else (builtin_spec.max_retries if builtin_spec is not None else 1)
    )
    effective_attempts = min(max(1, resolved.retry_max_attempts), 1 + max(0, retry_cap))
    effective_base_delay = (
        min(resolved.retry_base_delay, 1.0) if mode == "sync" else resolved.retry_base_delay
    )
    retry_policy = RetryPolicy(
        max_attempts=effective_attempts,
        base_delay=effective_base_delay,
        jitter=resolved.retry_jitter,
    )
    private_fields = _private_request_fields()
    clean_extra_body = {
        key: value
        for key, value in resolved.extra_body.items()
        if key not in private_fields
    }
    clean_provider = replace(
        resolved,
        extra_body=clean_extra_body,
        retry_max_attempts=effective_attempts,
        retry_base_delay=effective_base_delay,
    )
    return ResolvedSubAgentRoute(
        provider=clean_provider,
        model=wire_model,
        retry_policy=retry_policy,
        reasoning_effort=reasoning_effort,
    )


class _SubAgentBudgetExceeded(RuntimeError):
    pass


@dataclass(slots=True)
class _RunState:
    tool_calls: int = 0
    model_calls: int = 0
    total_tokens: int = 0
    tool_budget_hit: bool = False


def _build_client(
    build_fn: Callable[..., Any],
    provider: ProviderConfig,
    retry_policy: RetryPolicy,
) -> Any:
    try:
        params = inspect.signature(build_fn).parameters
    except (TypeError, ValueError):
        return build_fn(provider)
    if "retry_policy" in params or any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
    ):
        return build_fn(provider, retry_policy=retry_policy)
    return build_fn(provider)


class _CountingClient:
    """Wrap provider client to hard-clamp input tokens, total tokens and model calls."""

    def __init__(
        self,
        provider: ProviderConfig,
        budget: SubAgentBudget,
        input_cap: int,
        state: _RunState,
        *,
        build_fn: Callable[..., Any],
        retry_policy: RetryPolicy,
    ) -> None:
        self._client = _build_client(build_fn, provider, retry_policy)
        self._provider = provider
        self._budget = budget
        self._input_cap = input_cap
        self._state = state

    async def complete(self, request: LLMRequest) -> LLMResponse:
        state = self._state
        budget = self._budget
        estimate = estimate_request_tokens(
            request,
            effort=request.reasoning_effort or self._provider.reasoning_effort,
            provider=self._provider,
        )
        remaining_output = budget.max_total_tokens - state.total_tokens - estimate
        if (
            state.model_calls >= budget.max_model_calls
            or estimate > self._input_cap
            or remaining_output <= 0
        ):
            raise _SubAgentBudgetExceeded("token_or_model_budget")
        finishing = state.tool_calls >= budget.max_tool_calls
        max_output = min(request.max_output_tokens, remaining_output)
        state.model_calls += 1
        state.total_tokens += estimate
        response = await self._client.complete(replace(request, max_output_tokens=max_output))
        usage = normalize_usage(
            self._provider.protocol,
            response.input_tokens,
            response.output_tokens,
            response.cache_creation_tokens,
            response.cache_read_tokens,
        )
        state.total_tokens += max(0, (usage.prompt or 0) - estimate)
        state.total_tokens += (
            max(0, usage.completion) if usage.completion is not None else max_output
        )
        if (
            state.total_tokens > budget.max_total_tokens
            or len(response.tool_calls) > 32
            or (finishing and response.tool_calls)
        ):
            raise _SubAgentBudgetExceeded("total_token_or_finishing_budget")
        return response


def _wrap_parent_check(
    parent_cancel_check: Callable[[], None] | None,
) -> Callable[[], None] | None:
    if parent_cancel_check is None:
        return None

    def _check() -> None:
        try:
            parent_cancel_check()
        except (SessionInvalidated, ParentCancelled, asyncio.CancelledError):
            raise
        except Exception as exc:
            raise ParentCancelled(str(exc)) from exc

    return _check


async def _with_parent_watchdog(
    work: Coroutine[object, object, LLMResponse],
    parent_check: Callable[[], None] | None,
    *,
    interval: float = 1.0,
) -> LLMResponse:
    if parent_check is None:
        return await work
    task = asyncio.create_task(work)
    try:
        while not task.done():
            parent_check()
            await asyncio.wait({task}, timeout=interval)
        parent_check()
        return task.result()
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def _build_private_registry(
    source_registry: ToolRegistry | None,
    spec: SubAgentSpec,
    budget: SubAgentBudget,
    state: _RunState,
) -> ToolRegistry:
    forbidden = spec.effective_forbidden_tools(_shared_forbidden_tools())
    private_registry = ToolRegistry()
    if source_registry is None:
        return private_registry
    for registered in source_registry.iter_registered():
        name = registered.spec.name
        if name in forbidden:
            logger.debug("SubAgent %s stripped forbidden tool %s", spec.id, name)
            continue
        original_handler = registered.handler

        async def wrapped_handler(
            arguments: dict[str, Any],
            sub_context: ToolExecutionContext,
            *,
            _handler=original_handler,
        ):
            if state.tool_calls >= budget.max_tool_calls:
                state.tool_budget_hit = True
                return LLMToolOutput(_TOOL_CAP_NOTICE, is_error=True)
            state.tool_calls += 1
            try:
                raw_output = _handler(arguments, sub_context)
                if asyncio.iscoroutine(raw_output):
                    raw_output = await raw_output
            finally:
                sub_context.outbound_images.clear()
            if state.tool_calls == budget.max_tool_calls:
                if isinstance(raw_output, LLMToolOutput):
                    return replace(raw_output, content=f"{raw_output.content}\n{_TOOL_CAP_NOTICE}")
                return f"{raw_output}\n{_TOOL_CAP_NOTICE}"
            return raw_output

        private_registry.register(
            registered.spec,
            wrapped_handler,
            source=registered.source,
            category=registered.category,
            keywords=registered.keywords,
            result_retention=registered.result_retention,
            redact_arguments=registered.redact_arguments,
            invalid_arguments_content=registered.invalid_arguments_content,
        )
    return private_registry


class SubAgentRunner:
    """Lifecycle, admission, isolation and cancellation coordinator for SubAgent runs."""

    def __init__(self, *, pool: SubAgentConcurrencyPool | None = None) -> None:
        self.pool = pool or SubAgentConcurrencyPool()
        self._active_tasks: set[asyncio.Task[Any]] = set()
        self._scope_tasks: dict[str, set[asyncio.Task[Any]]] = {}
        self._message_tasks: dict[tuple[str, str], set[asyncio.Task[Any]]] = {}
        self._cancel_reasons: dict[asyncio.Task[Any], str] = {}
        self._shutting_down = False

    @property
    def active_task_count(self) -> int:
        return len(self._active_tasks)

    def _register_task(
        self,
        task: asyncio.Task[Any],
        *,
        scope_key: str,
        mode: SubAgentMode,
        trigger_message_id: str,
    ) -> None:
        self._active_tasks.add(task)
        self._scope_tasks.setdefault(scope_key, set()).add(task)
        if mode == "sync" and trigger_message_id:
            self._message_tasks.setdefault((scope_key, trigger_message_id), set()).add(task)

    def _unregister_task(
        self,
        task: asyncio.Task[Any],
        *,
        scope_key: str,
        mode: SubAgentMode,
        trigger_message_id: str,
    ) -> None:
        self._active_tasks.discard(task)
        self._cancel_reasons.pop(task, None)
        scoped = self._scope_tasks.get(scope_key)
        if scoped is not None:
            scoped.discard(task)
            if not scoped:
                self._scope_tasks.pop(scope_key, None)
        if mode == "sync" and trigger_message_id:
            key = (scope_key, trigger_message_id)
            by_msg = self._message_tasks.get(key)
            if by_msg is not None:
                by_msg.discard(task)
                if not by_msg:
                    self._message_tasks.pop(key, None)

    def cancel_for_message(self, scope_key: str, message_id: str) -> int:
        """Immediately cancel in-flight sync SubAgent tasks tied to ``(scope_key, message_id)``."""
        if not message_id:
            return 0
        tasks = list(self._message_tasks.get((scope_key, message_id), ()))
        cancelled = 0
        for task in tasks:
            if not task.done():
                self._cancel_reasons[task] = "message_cancelled"
                task.cancel()
                cancelled += 1
        return cancelled

    def cancel_for_scope(self, scope_key: str) -> int:
        """Immediately cancel all active SubAgent tasks belonging to ``scope_key``."""
        tasks = list(self._scope_tasks.get(scope_key, ()))
        cancelled = 0
        for task in tasks:
            if not task.done():
                self._cancel_reasons[task] = "scope_cancelled"
                task.cancel()
                cancelled += 1
        return cancelled

    async def shutdown(self, *, timeout: float | None = 3.0) -> None:
        """Cancel and drain all active SubAgent tasks before MCP/storage teardown."""
        self._shutting_down = True
        tasks = list(self._active_tasks)
        if not tasks:
            return
        for task in tasks:
            self._cancel_reasons[task] = "shutdown"
            if not task.done():
                task.cancel()
        waiter = asyncio.gather(*tasks, return_exceptions=True)
        if timeout is None:
            await waiter
            return
        try:
            await asyncio.wait_for(waiter, timeout=timeout)
        except asyncio.TimeoutError:
            remaining = sum(1 for task in tasks if not task.done())
            logger.warning(
                "SubAgentRunner shutdown timed out with %d active task(s)", remaining,
            )

    async def run(
        self,
        *,
        config: LLMConfig,
        spec: SubAgentSpec,
        scope_key: str,
        system_prompt: str,
        user_prompt: str = "",
        messages: list[LLMConversationMessage] | None = None,
        tool_registry: ToolRegistry | None = None,
        parent_context: ToolExecutionContext | None = None,
        parent_provider_id: str = "",
        parent_model: str = "",
        legacy_provider_id: str = "",
        legacy_model: str = "",
        trigger_message_id: str = "",
        parent_cancel_check: Callable[[], None] | None = None,
        build_provider_client_fn: Callable[..., Any] = build_provider_client,
        image_preprocessor: ImagePreprocessor | None = None,
        on_filtered_tool_result: Callable[[LLMToolResult], None] | None = None,
        watchdog_interval: float = 1.0,
    ) -> SubAgentResult:
        if self._shutting_down:
            return SubAgentResult(spec.id, "cancelled", "cancelled")
        if not config.subagents.enabled:
            return SubAgentResult(spec.id, "failed", "subagents_disabled")
        role_cfg = config.subagents.roles.get(spec.id)
        if role_cfg is not None and not role_cfg.enabled:
            return SubAgentResult(spec.id, "failed", "role_disabled")

        resolved_budget = resolve_subagent_budget(config, spec)
        budget = resolved_budget.budget
        effective_parent_provider = parent_provider_id or (
            parent_context.provider_id if parent_context is not None else ""
        )
        effective_parent_model = parent_model or (
            parent_context.model if parent_context is not None else ""
        )
        try:
            route = resolve_subagent_route(
                config,
                spec.id,
                parent_provider_id=effective_parent_provider,
                parent_model=effective_parent_model,
                mode=spec.mode,
                legacy_provider_id=legacy_provider_id,
                legacy_model=legacy_model,
                max_retries=spec.max_retries,
            )
        except ConfigError as exc:
            return SubAgentResult(spec.id, "failed", exc.code or "route_error")

        if not self.pool.try_acquire(
            spec.id,
            scope_key,
            max_concurrent_global=resolved_budget.max_concurrent_global,
            max_concurrent_per_scope=resolved_budget.max_concurrent_per_scope,
            total_concurrent_global=resolved_budget.total_concurrent_global,
        ):
            return SubAgentResult(spec.id, "busy", "busy")

        state = _RunState()
        parent_budget = current_loop_budget()
        now = monotonic()
        deadline = now + budget.timeout_seconds
        if parent_budget is not None:
            deadline = min(deadline, parent_budget.deadline_monotonic)

        effective_cancel_check = _wrap_parent_check(
            parent_cancel_check
            if parent_cancel_check is not None
            else (parent_context.parent_cancel_check if parent_context is not None else None)
        )

        def make_result(
            status: SubAgentStatus, error_code: str = "", text: str = "",
        ) -> SubAgentResult:
            return SubAgentResult(
                role_id=spec.id,
                status=status,
                error_code=error_code,
                text=text,
                tool_calls=state.tool_calls,
                model_calls=state.model_calls,
                total_tokens=state.total_tokens,
            )

        async def _execute() -> SubAgentResult:
            if deadline <= monotonic():
                return make_result("timeout", "timeout")

            private_registry = _build_private_registry(tool_registry, spec, budget, state)
            input_cap = min(
                budget.max_input_tokens,
                resolve_input_budget(
                    config,
                    route.provider,
                    route.model,
                    max_output_tokens=route.provider.max_output_tokens,
                ),
            )
            request_messages = (
                list(messages)
                if messages is not None
                else [LLMConversationMessage(role="user", content=user_prompt)]
            )
            sub_context = ToolExecutionContext(
                group_id=parent_context.group_id if parent_context is not None else scope_key,
                user_id=parent_context.user_id if parent_context is not None else "0",
                sender_name=(
                    parent_context.sender_name
                    if parent_context is not None
                    else f"subagent:{spec.id}"
                ),
                provider_id=route.provider.id,
                model=route.model,
                chat_scope=scope_key,
                chat_type=parent_context.chat_type if parent_context is not None else "group",
                parent_cancel_check=effective_cancel_check,
            )
            specs = private_registry.list_specs()
            request = LLMRequest(
                session=create_session_identity(),
                epoch_id=create_epoch_id(),
                model=route.model,
                system_prompt=system_prompt,
                messages=request_messages,
                temperature=route.provider.temperature,
                max_output_tokens=route.provider.max_output_tokens,
                reasoning_effort=budget.reasoning_effort or route.reasoning_effort,
                tools=specs,
                allow_tool_calls=bool(specs),
                allow_hosted_tools=False,
            )
            child_runtime = replace(
                config.runtime,
                tool_max_rounds=budget.max_model_calls,
                tool_max_calls_per_round=32,
            )
            effective_attempts = max(1, route.retry_policy.max_attempts)
            child_budget = LoopBudget(
                max_tool_rounds=budget.max_model_calls,
                max_model_calls=budget.max_model_calls,
                max_physical_attempts=max(
                    budget.max_model_calls, budget.max_model_calls * effective_attempts,
                ),
                deadline_monotonic=deadline,
            )

            def check_activity() -> None:
                if effective_cancel_check is not None:
                    effective_cancel_check()
                child_budget.check_deadline()

            def build_client(resolved_provider: ProviderConfig) -> _CountingClient:
                return _CountingClient(
                    resolved_provider,
                    budget,
                    input_cap,
                    state,
                    build_fn=build_provider_client_fn,
                    retry_policy=route.retry_policy,
                )

            timeout = asyncio.timeout(max(0.0, deadline - monotonic()))
            try:
                async with timeout:
                    with (
                        loop_budget_scope(child_budget),
                        provider_call_priority(CallPriority.BACKGROUND),
                        agent_loop_trace_boundary(current_agent_loop_id()),
                        usage_scope(
                            f"subagent:{spec.id}",
                            group_id=scope_key,
                            persona_id=None,
                            run_id=current_usage_run_id(),
                        ),
                        envelope_meter(None),
                        epoch_meter(None),
                        epoch_rows_meter(None),
                        media_meter(None),
                        patch_meter(None),
                    ):
                        response = await _with_parent_watchdog(
                            run_tool_call_loop(
                                provider=route.provider,
                                request=request,
                                context=sub_context,
                                build_provider_client=build_client,
                                tool_registry=private_registry,
                                runtime_config=child_runtime,
                                logger=logger,
                                search_tool_name="",
                                search_failsafe_max_rounds=budget.max_model_calls,
                                search_failsafe_max_calls_per_round=1,
                                turn_recorder=None,
                                on_provider_activity=check_activity,
                                image_preprocessor=image_preprocessor,
                                tool_round_ceiling=budget.max_model_calls,
                                on_filtered_tool_result=on_filtered_tool_result,
                            ),
                            effective_cancel_check,
                            interval=watchdog_interval,
                        )
            except (SessionInvalidated, ParentCancelled):
                return make_result("cancelled", "cancelled")
            except (_SubAgentBudgetExceeded, LoopBudgetExceeded) as exc:
                if isinstance(exc, LoopBudgetExceeded) and str(exc) in (
                    "deadline",
                    "endpoint_cooldown_deadline",
                ):
                    return make_result("timeout", "timeout")
                return make_result("failed", "budget_exceeded")
            except TimeoutError:
                if timeout.expired():
                    return make_result("timeout", "timeout")
                return make_result("failed", "provider_error")
            except Exception as exc:
                logger.warning("SubAgent %s failed (%s)", spec.id, type(exc).__name__)
                return make_result("failed", "provider_error")

            if response.finish_reason in _OUTPUT_LIMIT_REASONS:
                if response.text.strip():
                    return make_result("partial", "budget_exceeded", response.text)
                return make_result("failed", "budget_exceeded")
            if response.tool_calls or not response.text.strip():
                if state.tool_budget_hit:
                    return make_result("failed", "budget_exceeded")
                return make_result("failed", "provider_error")
            if state.tool_budget_hit:
                return make_result("partial", "budget_exceeded", response.text)
            return make_result("completed", text=response.text)

        task = asyncio.create_task(_execute(), name=f"quickquip-subagent-{spec.id}")
        self._register_task(
            task,
            scope_key=scope_key,
            mode=spec.mode,
            trigger_message_id=trigger_message_id,
        )
        try:
            return await task
        except asyncio.CancelledError:
            if task in self._cancel_reasons:
                return make_result("cancelled", "cancelled")
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            raise
        finally:
            self._unregister_task(
                task,
                scope_key=scope_key,
                mode=spec.mode,
                trigger_message_id=trigger_message_id,
            )
            self.pool.release(spec.id, scope_key)


__all__ = [
    "ResolvedSubAgentBudget",
    "ResolvedSubAgentRoute",
    "SubAgentConcurrencyPool",
    "SubAgentRunner",
    "resolve_subagent_budget",
    "resolve_subagent_route",
]
