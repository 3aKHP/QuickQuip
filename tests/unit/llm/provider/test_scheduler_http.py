"""Keep scheduler slots and timing on physical HTTP boundaries."""
from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import replace
from time import monotonic
from types import SimpleNamespace

import httpx
import pytest

from quickquip.llm.config import ProviderConfig, RuntimeConfig
from quickquip.llm.loop_budget import LoopBudget, LoopBudgetExceeded, loop_budget_scope
from quickquip.llm.provider import LLMProviderError, LLMRequest, build_provider_client, scheduler
from quickquip.llm.provider import base as provider_base
from quickquip.llm.provider.metrics import provider_request_metrics
from quickquip.llm.provider.scheduler import get_provider_scheduler_stats
from quickquip.llm.tool_loop import run_tool_call_loop
from quickquip.llm.tool_registry import ToolRegistry
from quickquip.llm.tools import LLMConversationMessage, LLMToolSpec, ToolExecutionContext
from tests.fixtures.client_fingerprints import protocol_only_config

PRIMARY = "https://primary.test/v1"
BACKUP = "https://backup.test/v1"


@pytest.fixture
def mock_http(monkeypatch):
    original_client = httpx.AsyncClient
    monkeypatch.setenv("TEST_PROVIDER_KEY", "synthetic")
    monkeypatch.setattr(provider_base, "_schedule_usage_record", lambda *args: None)

    def install(handler):
        transport = httpx.MockTransport(handler)
        monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: original_client(
            transport=transport, **kwargs,
        ))
    return install


def _config(**overrides):
    return replace(protocol_only_config(ProviderConfig(
        id="test", protocol="openai", base_url=PRIMARY,
        api_key_env="TEST_PROVIDER_KEY", default_model="model", models=["model"],
        max_concurrency=1, retry_max_attempts=1, stream_enabled=False,
    )), **overrides)


def _request(text="hello", **overrides):
    return LLMRequest(
        model="model", system_prompt="", messages=[LLMConversationMessage("user", text)],
        temperature=0, max_output_tokens=128, **overrides,
    )


def _success(text="ok"):
    return {"model": "model", "choices": [
        {"message": {"content": text}, "finish_reason": "stop"},
    ]}


def _stats():
    return get_provider_scheduler_stats()["test"]


async def _start_completion(config, text="hello"):
    ready = asyncio.Event()

    async def complete():
        ready.set()
        return await build_provider_client(config).complete(_request(text))

    task = asyncio.create_task(complete())
    await asyncio.wait_for(ready.wait(), 3)
    return task


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("cancel", [False, True])
async def test_shares_slot_until_response_body_closes(mock_http, stream, cancel):
    reading = asyncio.Event()
    released = asyncio.Event()
    closed = asyncio.Event()
    calls = []

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            reading.set()
            await released.wait()
            if stream:
                yield (
                    b'data: {"model":"model","choices":[{"delta":{"content":"first"},'
                    b'"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'
                )
            else:
                yield json.dumps(_success("first")).encode()

        async def aclose(self):
            closed.set()

    async def dispatch(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(200, stream=Body())
        assert closed.is_set()
        return httpx.Response(200, json=_success("second"))

    mock_http(dispatch)
    first = await _start_completion(_config(stream_enabled=stream))
    await asyncio.wait_for(reading.wait(), 3)
    second = await _start_completion(_config())
    assert (_stats().active, _stats().queued, len(calls)) == (1, 1, 1)
    if cancel:
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(first, 3)
    else:
        released.set()
        assert (await asyncio.wait_for(first, 3)).text == "first"

    assert (await asyncio.wait_for(second, 3)).text == "second"
    assert (_stats().active, _stats().queued) == (0, 0)


async def test_retry_backoff_releases_slot_and_wait_time_is_not_recorded_as_http(
    mock_http, monkeypatch,
):
    sleeping = asyncio.Event()
    resumed = asyncio.Event()
    clock = 100.0
    monkeypatch.setattr(provider_base, "time", SimpleNamespace(monotonic=lambda: clock))
    sizes = []

    async def backoff(delay):
        nonlocal clock
        assert delay == 4.0
        sleeping.set()
        await resumed.wait()
        clock += delay

    def dispatch(request):
        nonlocal clock
        clock += 0.125
        if json.loads(request.content)["messages"][-1]["content"] == "retry":
            sizes.append(len(request.content))
            if len(sizes) == 1:
                return httpx.Response(503)
        return httpx.Response(200, json=_success())

    monkeypatch.setattr(asyncio, "sleep", backoff)
    mock_http(dispatch)
    config = _config(retry_max_attempts=2, retry_base_delay=4.0, retry_jitter=0.0)
    with provider_request_metrics() as metrics:
        first = asyncio.create_task(build_provider_client(config).complete(_request("retry")))
    await asyncio.wait_for(sleeping.wait(), 3)
    assert _stats().active == 0
    assert (await build_provider_client(config).complete(_request("other"))).text == "ok"
    resumed.set()
    assert (await asyncio.wait_for(first, 3)).text == "ok"

    assert (metrics.physical_attempts, metrics.request_bytes) == (2, sum(sizes))
    assert metrics.upstream_http_ms == 250
    assert metrics.provider_queue_wait_ms == 0


async def test_tool_execution_releases_slot_for_other_requests(mock_http):
    tool_started = asyncio.Event()
    tool_finished = asyncio.Event()
    requests = []

    async def tool(_args, _context):
        tool_started.set()
        await tool_finished.wait()
        return "tool result"

    spec = LLMToolSpec("lookup", "Test lookup", {"type": "object"})
    registry = ToolRegistry()
    registry.register(spec, tool)

    def dispatch(request):
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(200, json={"model": "model", "choices": [{
                "message": {"tool_calls": [{
                    "id": "call", "type": "function",
                    "function": {"name": "lookup", "arguments": "{}"},
                }]},
                "finish_reason": "tool_calls",
            }]})
        return httpx.Response(200, json=_success())

    mock_http(dispatch)
    config = _config()
    loop_task = asyncio.create_task(run_tool_call_loop(
        provider=config, request=_request(tools=[spec], allow_tool_calls=True),
        context=ToolExecutionContext(
            group_id="1", user_id="2", sender_name="Member", provider_id="test", model="model",
        ),
        build_provider_client=build_provider_client, tool_registry=registry,
        runtime_config=RuntimeConfig(tool_max_rounds=2), logger=logging.getLogger(__name__),
        search_tool_name="search_web", search_failsafe_max_rounds=4,
        search_failsafe_max_calls_per_round=4,
    ))
    await asyncio.wait_for(tool_started.wait(), 3)
    assert _stats().active == 0
    assert (await build_provider_client(config).complete(_request("other"))).text == "ok"
    assert len(requests) == 2
    tool_finished.set()
    assert (await asyncio.wait_for(loop_task, 3)).text == "ok"
    assert json.loads(requests[-1].content)["messages"][-1]["content"] == "tool result"


@pytest.mark.parametrize("stream", [False, True])
async def test_429_cooldown_redirects_queued_and_new_requests_to_healthy_fallback(
    mock_http, stream,
):
    first_started = asyncio.Event()
    return_error = asyncio.Event()
    hosts = []

    async def dispatch(request):
        hosts.append(request.url.host)
        if len(hosts) == 1:
            first_started.set()
            await return_error.wait()
            return httpx.Response(429, headers={"Retry-After": "7.5"}, text="overloaded")
        if json.loads(request.content).get("stream"):
            return httpx.Response(200, content=(
                b'data: {"model":"model","choices":[{"delta":{"content":"fallback"},'
                b'"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'
            ))
        return httpx.Response(200, json=_success("fallback"))

    mock_http(dispatch)
    config = _config(fallback_urls=[BACKUP])
    first = await _start_completion(replace(config, stream_enabled=stream))
    await asyncio.wait_for(first_started.wait(), 3)
    second = await _start_completion(config)
    assert _stats().queued == 1
    return_error.set()
    responses = await asyncio.wait_for(asyncio.gather(first, second), 3)

    assert [response.text for response in responses] == ["fallback", "fallback"]
    assert (await build_provider_client(config).complete(_request())).text == "fallback"
    assert hosts == ["primary.test", "backup.test", "backup.test", "backup.test"]
    assert set(_stats().cooldown_endpoints) == {"https://primary.test"}


async def test_cooldown_waits_outside_slot_selects_earliest_and_respects_budget(
    mock_http, monkeypatch, caplog,
):
    sleeping = asyncio.Event()
    resume = asyncio.Event()
    clock = 100.0
    monkeypatch.setattr(scheduler, "monotonic", lambda: clock)
    monkeypatch.setattr(provider_base, "time", SimpleNamespace(monotonic=lambda: clock))
    calls = []

    async def cooldown_sleep(delay):
        nonlocal clock
        assert delay == 2.0
        deadline = clock + delay
        sleeping.set()
        await resume.wait()
        clock = max(clock, deadline)

    def dispatch(request):
        nonlocal clock
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(429, headers={"Retry-After": "12"})
        if len(calls) == 2:
            return httpx.Response(429, headers={"Retry-After": "2"})
        clock += 0.125
        return httpx.Response(200, json=_success())

    monkeypatch.setattr(scheduler, "sleep", cooldown_sleep)
    mock_http(dispatch)
    config = _config(fallback_urls=[BACKUP])
    with pytest.raises(LLMProviderError, match="HTTP 429"):
        await build_provider_client(config).complete(_request())

    budget = LoopBudget(1, 1, 1, monotonic() + 1)
    with loop_budget_scope(budget), pytest.raises(
        LoopBudgetExceeded, match="endpoint_cooldown_deadline",
    ):
        await build_provider_client(config).complete(_request())
    assert len(calls) == 2 and not sleeping.is_set()
    assert budget.physical_attempts == 0

    caplog.set_level(logging.INFO)
    with provider_request_metrics() as metrics:
        waiting = await _start_completion(config)
    await asyncio.wait_for(sleeping.wait(), 3)
    assert (_stats().active, _stats().queued) == (0, 0)
    assert (await build_provider_client(replace(
        config, base_url="https://other.test/v1", fallback_urls=[],
    )).complete(_request())).text == "ok"
    resume.set()
    assert (await asyncio.wait_for(waiting, 3)).text == "ok"

    assert [request.url.host for request in calls] == [
        "primary.test", "backup.test", "other.test", "backup.test",
    ]
    assert metrics.provider_queue_wait_ms == 2000
    assert metrics.upstream_http_ms == 125
    assert metrics.physical_attempts == 1
    assert metrics.request_bytes == len(calls[-1].content)
    assert "priority=EXPLICIT queue_ms=0.0 cooldown_ms=2000.0" in caplog.text
