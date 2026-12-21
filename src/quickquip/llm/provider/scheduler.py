"""Schedule physical POSTs by provider ID within the current event loop."""
from __future__ import annotations

import asyncio
import logging
import math
from asyncio import sleep
from collections.abc import AsyncIterator, Iterator, Mapping, Sequence
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from enum import IntEnum
from time import monotonic
from types import MappingProxyType
from urllib.parse import urlsplit
from weakref import WeakKeyDictionary

from quickquip.llm.loop_budget import LoopBudgetExceeded, current_loop_budget, limit_loop_time
from quickquip.llm.provider.metrics import current_provider_metrics

logger = logging.getLogger(__name__)

_PRIORITY_AGING_SECONDS = 30.0
_DEFAULT_COOLDOWN_SECONDS = 2.0


class CallPriority(IntEnum):
    EXPLICIT = 0
    PASSIVE = 1
    BACKGROUND = 2


_PRIORITY: ContextVar[CallPriority | None] = ContextVar("provider_call_priority", default=None)


@contextmanager
def provider_call_priority(priority: CallPriority, *, default: bool = False) -> Iterator[None]:
    """Set inherited priority, preserving an outer choice when used as a default."""
    if default and _PRIORITY.get() is not None:
        yield
        return
    token = _PRIORITY.set(priority)
    try:
        yield
    finally:
        _PRIORITY.reset(token)


def current_call_priority() -> CallPriority:
    priority = _PRIORITY.get()
    return CallPriority.EXPLICIT if priority is None else priority


def endpoint_key(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc.rsplit('@', 1)[-1].lower()}"


def retry_after_seconds(value: str | None, *, now: datetime | None = None) -> float:
    """Read delta-seconds or an HTTP date, with bounded shared cooldowns."""
    if value is None:
        return _DEFAULT_COOLDOWN_SECONDS
    try:
        seconds = float(value)
    except ValueError:
        try:
            date = parsedate_to_datetime(value)
            if date.tzinfo is None:
                date = date.replace(tzinfo=timezone.utc)
            seconds = (date - (now or datetime.now(timezone.utc))).total_seconds()
        except (ValueError, TypeError, OverflowError):
            return _DEFAULT_COOLDOWN_SECONDS
    if not math.isfinite(seconds):
        return _DEFAULT_COOLDOWN_SECONDS
    return min(60.0, max(0.5, seconds))


class EndpointCoolingDown(Exception):
    """The selected endpoint entered cooldown before a slot was available."""


@dataclass(slots=True)
class AttemptWait:
    queue_wait_ms: float = 0.0
    cooldown_wait_ms: float = 0.0
    _reported: bool = field(default=False, init=False)

    def report(self, provider_id: str) -> None:
        if self._reported or not (self.queue_wait_ms or self.cooldown_wait_ms):
            return
        self._reported = True
        metrics = current_provider_metrics()
        if metrics is not None:
            metrics.provider_queue_wait_ms += self.queue_wait_ms + self.cooldown_wait_ms
        logger.info(
            "provider scheduler waited provider=%s priority=%s queue_ms=%.1f cooldown_ms=%.1f",
            provider_id, current_call_priority().name, self.queue_wait_ms, self.cooldown_wait_ms,
        )


_ATTEMPT_WAIT: ContextVar[tuple[str, AttemptWait] | None] = ContextVar(
    "provider_attempt_wait", default=None,
)


@dataclass(frozen=True, slots=True)
class ProviderSchedulerStats:
    limit: int | None
    active: int
    queued: int
    cooldown_endpoints: Mapping[str, float]


@dataclass(eq=False, slots=True)
class _Waiter:
    endpoint: str
    priority: CallPriority
    enqueued_at: float
    ready: asyncio.Event = field(default_factory=asyncio.Event)

    def order(self, now: float) -> tuple[int, float]:
        promotions = int((now - self.enqueued_at) / _PRIORITY_AGING_SECONDS)
        return max(0, self.priority - promotions), self.enqueued_at


class _ProviderSlotPool:
    def __init__(self, provider_id: str, limit: int | None) -> None:
        self.provider_id = provider_id
        self.limit = limit
        self.published = False
        self.active = 0
        self._waiters: list[_Waiter] = []
        self._cooldown_until: dict[str, float] = {}

    def resize(self, limit: int | None) -> None:
        if self.limit != limit:
            self.limit = limit
            self._wake_next()

    def _has_capacity(self) -> bool:
        return self.limit is None or self.active < self.limit

    def _next_waiter(self, now: float) -> _Waiter | None:
        return min(
            (w for w in self._waiters if self._cooldown_until.get(w.endpoint, 0.0) <= now),
            key=lambda w: w.order(now), default=None,
        )

    def _wake_next(self) -> None:
        # A wakeup is a signal. Admission rechecks the current limit and priority order.
        if self._waiters and self._has_capacity():
            waiter = self._next_waiter(monotonic())
            if waiter is not None:
                waiter.ready.set()

    def note_rate_limit(self, url: str, retry_after: str | None) -> None:
        endpoint = endpoint_key(url)
        now = monotonic()
        self._cooldown_until = {
            key: until for key, until in self._cooldown_until.items() if until > now
        }
        until = now + retry_after_seconds(retry_after)
        self._cooldown_until[endpoint] = max(until, self._cooldown_until.get(endpoint, 0.0))
        for waiter in self._waiters:
            if waiter.endpoint == endpoint:
                waiter.ready.set()

    def stats(self) -> ProviderSchedulerStats:
        now = monotonic()
        return ProviderSchedulerStats(
            self.limit, self.active, len(self._waiters),
            MappingProxyType({
                endpoint: until - now
                for endpoint, until in self._cooldown_until.items() if until > now
            }),
        )

    @contextmanager
    def attempt_wait(self) -> Iterator[AttemptWait]:
        wait = AttemptWait()
        token = _ATTEMPT_WAIT.set((self.provider_id, wait))
        try:
            yield wait
        finally:
            _ATTEMPT_WAIT.reset(token)
            wait.report(self.provider_id)

    async def select_endpoint(self, urls: Sequence[str], wait: AttemptWait) -> str:
        """Select the first available candidate or await the earliest cooldown."""
        budget = current_loop_budget()
        while True:
            now = monotonic()
            deadlines = []
            for url in urls:
                until = self._cooldown_until.get(endpoint_key(url), 0.0)
                if until <= now:
                    return url
                deadlines.append(until)
            delay = min(deadlines) - now
            if budget is not None and delay >= budget.check_deadline():
                raise LoopBudgetExceeded("endpoint_cooldown_deadline")
            started = monotonic()
            try:
                async with limit_loop_time(budget):
                    await sleep(delay)
            finally:
                wait.cooldown_wait_ms += (monotonic() - started) * 1000

    async def _acquire(self, endpoint: str, wait: AttemptWait) -> None:
        now = monotonic()
        if self._cooldown_until.get(endpoint, 0.0) > now:
            raise EndpointCoolingDown
        if self._has_capacity() and not self._waiters:
            self.active += 1
            return

        waiter = _Waiter(endpoint, current_call_priority(), now - wait.queue_wait_ms / 1000)
        self._waiters.append(waiter)
        try:
            async with limit_loop_time(current_loop_budget()):
                while True:
                    current = monotonic()
                    if self._cooldown_until.get(endpoint, 0.0) > current:
                        raise EndpointCoolingDown
                    if self._has_capacity() and self._next_waiter(current) is waiter:
                        self.active += 1
                        return
                    waiter.ready.clear()
                    self._wake_next()
                    await waiter.ready.wait()
        finally:
            wait.queue_wait_ms += (monotonic() - now) * 1000
            self._waiters.remove(waiter)
            self._wake_next()

    @asynccontextmanager
    async def post_slot(self, url: str) -> AsyncIterator[AttemptWait]:
        """Acquire one POST slot and yield the wait record for this attempt."""
        selection = _ATTEMPT_WAIT.get()
        if selection is not None and selection[0] == self.provider_id:
            wait = selection[1]
            await self._acquire(endpoint_key(url), wait)
            try:
                wait.report(self.provider_id)
                yield wait
            finally:
                self._release()
            return

        # A pinned endpoint (for example a protocol continuation) can wait for
        # its own cooldown. Fallback chains handle endpoint selection themselves.
        with self.attempt_wait() as wait:
            while True:
                await self.select_endpoint((url,), wait)
                try:
                    await self._acquire(endpoint_key(url), wait)
                except EndpointCoolingDown:
                    continue
                break
            try:
                wait.report(self.provider_id)
                yield wait
            finally:
                self._release()

    def _release(self) -> None:
        self.active -= 1
        self._wake_next()


_POOLS: WeakKeyDictionary[asyncio.AbstractEventLoop, dict[str, _ProviderSlotPool]] = (
    WeakKeyDictionary()
)


def _loop_pools() -> dict[str, _ProviderSlotPool]:
    return _POOLS.setdefault(asyncio.get_running_loop(), {})


def provider_slot_pool(provider_id: str, limit: int | None) -> _ProviderSlotPool:
    pools = _loop_pools()
    pool = pools.get(provider_id)
    if pool is None:
        pool = pools[provider_id] = _ProviderSlotPool(provider_id, limit)
    elif not pool.published:
        # Standalone clients can carry config updates. Managed snapshots publish centrally.
        pool.resize(limit)
    return pool


def apply_provider_limits(limits: Mapping[str, int | None]) -> None:
    """Apply a published configuration and wake queues as capacity changes."""
    for provider_id, limit in limits.items():
        pool = provider_slot_pool(provider_id, limit)
        pool.published = True
        pool.resize(limit)


def get_provider_scheduler_stats() -> Mapping[str, ProviderSchedulerStats]:
    """Return an immutable snapshot with remaining cooldowns in seconds."""
    return MappingProxyType({
        provider_id: pool.stats() for provider_id, pool in _loop_pools().items()
    })
