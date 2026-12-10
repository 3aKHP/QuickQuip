"""Exercise provider scheduling through independent LLM feature entry points."""
from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import httpx

from quickquip.chat.awakening.judge import llm_judge
from quickquip.llm.provider import base as provider_base, scheduler
from quickquip.llm.provider.scheduler import CallPriority, current_call_priority
from quickquip.llm.service_parts.scope_gate import ScopeGate
from quickquip.llm.summarize import generate_daily_summary


async def test_shared_provider_prioritizes_direct_chat_and_measures_both_queues(
    llm_service, monkeypatch, caplog,
):
    provider = llm_service.config.providers["openai-main"]
    provider.max_concurrency = 1
    llm_service.config.runtime.group_max_concurrency = 1
    provider.stream_enabled = False
    clock = 100.0
    scope_clock = clock
    monkeypatch.setattr(scheduler, "monotonic", lambda: clock)
    monkeypatch.setattr(provider_base, "time", SimpleNamespace(monotonic=lambda: clock))
    monkeypatch.setattr(provider_base, "_schedule_usage_record", lambda *args: None)
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic")
    caplog.set_level(logging.INFO)

    gate = ScopeGate(clock=lambda: scope_clock)
    real_guard = gate.guarded
    scope_entered = asyncio.Event()

    @asynccontextmanager
    async def watch_scope(scope, **kwargs):
        scope_entered.set()
        async with real_guard(scope, **kwargs) as hold:
            yield hold

    monkeypatch.setattr(gate, "guarded", watch_scope)
    monkeypatch.setattr(llm_service, "_scope_gate", gate)

    entering = asyncio.Queue()
    physical_post = provider_base.BaseProviderClient._physical_post

    @asynccontextmanager
    async def watch_post(self, url, request_bytes, **kwargs):
        entering.put_nowait(current_call_priority())
        async with physical_post(self, url, request_bytes, **kwargs) as slot:
            yield slot

    monkeypatch.setattr(provider_base.BaseProviderClient, "_physical_post", watch_post)
    first_post = asyncio.Event()
    release = asyncio.Event()
    posts = []

    async def dispatch(request):
        nonlocal clock
        priority = current_call_priority()
        posts.append((priority, len(request.content)))
        if len(posts) == 1:
            first_post.set()
            await release.wait()
        clock += 0.0625
        return httpx.Response(200, json={"model": "gpt-test", "choices": [{
            "message": {"content": '{"score": 1.0}'}, "finish_reason": "stop",
        }]})

    original_client = httpx.AsyncClient
    transport = httpx.MockTransport(dispatch)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: original_client(
        transport=transport, **kwargs,
    ))

    config = llm_service.config
    async with asyncio.TaskGroup() as group:
        async with asyncio.timeout(6):
            command = group.create_task(llm_service.generate_defectify_reply(
                chat_id=1, chat_type="group", prompt="Explain the synthetic example",
            ))
            await first_post.wait()
            assert await entering.get() == CallPriority.EXPLICIT

            report = group.create_task(generate_daily_summary(
                messages=[], persona=config.personas["default"], group_id=2,
                date_label="Example day", name_table={},
                summary_config=config.daily_summary, llm_config=config,
                default_provider_id=provider.id, default_model=provider.default_model,
                local_tz=ZoneInfo("Asia/Shanghai"),
            ))
            assert await entering.get() == CallPriority.BACKGROUND
            judge = group.create_task(llm_judge(
                llm_service, "Judge this", "Synthetic input", 0.5, 5, 128,
            ))
            assert await entering.get() == CallPriority.PASSIVE

            scope_key = llm_service.build_chat_scope_key(1, "group")
            async with real_guard(scope_key):
                chat = group.create_task(llm_service.generate_reply(
                    group_id=1, user_id=2, sender_name="Member", prompt="A direct question",
                ))
                await scope_entered.wait()
                scope_clock += 0.125
            assert await entering.get() == CallPriority.EXPLICIT

            stats = scheduler.get_provider_scheduler_stats()[provider.id]
            assert (stats.active, stats.queued) == (1, 3)
            assert len(posts) == 1
            clock += 0.25
            release.set()

    assert command.result()["llm_used"] and chat.result()["llm_used"]
    assert judge.result().triggered is True
    assert report.result()[1] == "openai-main/gpt-test"
    assert [priority for priority, _size in posts] == [
        CallPriority.EXPLICIT, CallPriority.EXPLICIT, CallPriority.PASSIVE,
        CallPriority.BACKGROUND,
    ]
    assert (
        "scope_wait_ms=125.0 provider_queue_wait_ms=312.5 upstream_http_ms=62.5 "
        f"physical_attempts=1 request_bytes={posts[1][1]}"
    ) in caplog.text
    assert "priority=EXPLICIT queue_ms=312.5 cooldown_ms=0.0" in caplog.text
    await llm_service.shutdown()
