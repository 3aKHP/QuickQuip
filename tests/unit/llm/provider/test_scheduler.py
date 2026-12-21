"""Priority, cancellation and live capacity for the per-loop provider pool."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from time import monotonic

import pytest

from quickquip.llm.loop_budget import (
    LoopBudget,
    LoopBudgetExceeded,
    limit_loop_time,
    loop_budget_scope,
)
from quickquip.llm.provider import scheduler
from quickquip.llm.provider.scheduler import (
    CallPriority,
    apply_provider_limits,
    get_provider_scheduler_stats,
    provider_call_priority,
    provider_slot_pool,
    retry_after_seconds,
)

URL = "https://primary.test/v1"


async def _start(func: Callable[..., Awaitable[None]], *args) -> asyncio.Task[None]:
    ready = asyncio.Event()

    async def run():
        ready.set()
        await func(*args)

    task = asyncio.create_task(run())
    await asyncio.wait_for(ready.wait(), 3)
    return task


@pytest.mark.parametrize(("age_seconds", "expected"), [
    (0.0, ["explicit", "passive", "background"]),
    (60.0, ["background", "explicit", "passive"]),
])
async def test_priority_and_aging(monkeypatch, age_seconds, expected):
    clock = 100.0
    monkeypatch.setattr(scheduler, "monotonic", lambda: clock)
    pool = provider_slot_pool("test", 1)
    order = []

    async def enter(priority):
        with provider_call_priority(priority):
            async with pool.post_slot(URL):
                order.append(priority.name.lower())

    async with pool.post_slot(URL):
        background = await _start(enter, CallPriority.BACKGROUND)
        clock += age_seconds
        passive = await _start(enter, CallPriority.PASSIVE)
        explicit = await _start(enter, CallPriority.EXPLICIT)
        assert get_provider_scheduler_stats()["test"].queued == 3
    await asyncio.wait_for(asyncio.gather(background, passive, explicit), 3)

    assert order == expected


async def test_deadline_and_cancellation_remove_waiters_without_losing_wakeup(monkeypatch):
    pool = provider_slot_pool("test", 1)
    entered = []

    async def enter(name):
        async with pool.post_slot(URL):
            entered.append(name)

    budget = LoopBudget(1, 1, 1, monotonic() + 300)
    armed = asyncio.get_running_loop().create_future()

    @asynccontextmanager
    async def capture_timeout(active_budget):
        async with limit_loop_time(active_budget) as timeout:
            if active_budget is budget:
                armed.set_result(timeout)
            yield timeout

    monkeypatch.setattr(scheduler, "limit_loop_time", capture_timeout)

    async def time_out():
        with loop_budget_scope(budget):
            await enter("expired")

    async with pool.post_slot(URL):
        expired = asyncio.create_task(time_out())
        timeout = await asyncio.wait_for(armed, 3)
        cancelled = await _start(enter, "cancelled")
        survivor = await _start(enter, "survivor")
        assert get_provider_scheduler_stats()["test"].queued == 3
        timeout.reschedule(asyncio.get_running_loop().time())
        with pytest.raises(LoopBudgetExceeded, match="deadline"):
            await asyncio.wait_for(expired, 3)
        assert get_provider_scheduler_stats()["test"].queued == 2
    # Cancel after release signals this waiter but before it claims the slot.
    cancelled.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled
    await asyncio.wait_for(survivor, 3)

    assert entered == ["survivor"]
    stats = get_provider_scheduler_stats()["test"]
    assert (stats.active, stats.queued) == (0, 0)
    assert budget.physical_attempts == 0


async def test_live_capacity_increases_decreases_and_disables_without_reviving_old_caps():
    apply_provider_limits({"test": 1})
    events = [asyncio.Event() for _ in range(4)]
    finishing = [asyncio.Event() for _ in events]
    released = [asyncio.Event() for _ in events]

    async def run(index):
        # Simulate a request pinned to the config that was active when it began.
        pool = provider_slot_pool("test", 1)
        async with pool.post_slot(URL):
            events[index].set()
            await finishing[index].wait()
        released[index].set()

    async with asyncio.TaskGroup() as group:
        async with asyncio.timeout(3):
            for index in range(len(events)):
                queued = asyncio.Event()

                async def submit(i=index, ready=queued):
                    ready.set()
                    await run(i)

                group.create_task(submit())
                await queued.wait()
            assert get_provider_scheduler_stats()["test"].queued == 3

            apply_provider_limits({"test": 2})
            await events[1].wait()
            apply_provider_limits({"test": 1})
            finishing[0].set()
            await released[0].wait()
            stats = get_provider_scheduler_stats()["test"]
            assert (stats.limit, stats.active, stats.queued) == (1, 1, 2)
            assert not events[2].is_set()

            apply_provider_limits({"test": None})
            await events[2].wait()
            await events[3].wait()
            async with provider_slot_pool("test", 1).post_slot(URL):
                assert get_provider_scheduler_stats()["test"].limit is None
            for finish in finishing:
                finish.set()


def test_registry_is_isolated_across_event_loops():
    async def configure_first():
        pool = provider_slot_pool("test", 1)
        pool.note_rate_limit(URL, "20")
        assert get_provider_scheduler_stats()["test"].cooldown_endpoints

    async def configure_second():
        assert not get_provider_scheduler_stats()
        async with provider_slot_pool("test", None).post_slot(URL):
            stats = get_provider_scheduler_stats()["test"]
            assert stats.limit is None and stats.active == 1
            assert not stats.cooldown_endpoints

    with asyncio.Runner() as first, asyncio.Runner() as second:
        first.run(configure_first())
        second.run(configure_second())


@pytest.mark.parametrize(("header", "seconds"), [
    (None, 2.0),
    ("invalid", 2.0),
    ("NaN", 2.0),
    ("12", 12.0),
    ("1.25", 1.25),
    ("0", 0.5),
    ("999", 60.0),
    ("Wed, 01 Jan 2025 00:00:05 GMT", 5.0),
    ("Tue, 31 Dec 2024 23:59:59 GMT", 0.5),
    ("Wed, 01 Jan 2025 00:01:01 GMT", 60.0),
])
def test_retry_after(header, seconds):
    now = datetime(2025, 1, 1, tzinfo=timezone.utc)
    assert retry_after_seconds(header, now=now) == seconds
