"""Admission queues for chat loops. All transitions run on the event loop."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

from quickquip.llm.agent_records import TriggerKind

PASSIVE_TRIGGER_KINDS = frozenset({TriggerKind.GROUP_PASSIVE, TriggerKind.BOREDOM})
_BACKGROUND_KINDS = PASSIVE_TRIGGER_KINDS | {TriggerKind.SCHEDULED_LLM}
logger = logging.getLogger(__name__)

_REAP_INTERVAL_S = 300.0
_IDLE_KEEP_S = 900.0


class QueuePatienceExceeded(Exception):
    """A passive request expired before admission."""


class PassivePreempted(Exception):
    """An explicit request displaced a passive loop."""


@dataclass(eq=False, slots=True)
class _Waiter:
    ready: asyncio.Future[None]
    task: asyncio.Task
    user_id: str | None
    explicit: bool
    passive: bool
    preempted: bool = False


@dataclass(slots=True)
class _GateEntry:
    limit: int = 1
    private: bool = False
    released_at: float = 0.0
    active: set[_Waiter] = field(default_factory=set)
    pending: deque[_Waiter] = field(default_factory=deque)
    users: dict[str, deque[_Waiter]] = field(default_factory=dict)


@dataclass(slots=True)
class GateHold:
    waited_s: float


class ScopeGate:
    """Prioritize eligible explicit requests, then admit background work in order."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._entries: dict[str, _GateEntry] = {}
        self._last_reap = clock()
        self.bypassed_count = 0

    def record_bypass(self, scope_key: str, detail: str) -> None:
        self.bypassed_count += 1
        logger.error("[scope-gate-alarm] record bypass scope=%s: %s", scope_key, detail)

    @property
    def tracked_scope_count(self) -> int:
        return len(self._entries)

    def update_group_limit(self, limit: int) -> None:
        for entry in self._entries.values():
            if not entry.private:
                entry.limit = max(1, limit)
                self._dispatch(entry)

    def _reap(self, now: float) -> None:
        if now - self._last_reap < _REAP_INTERVAL_S:
            return
        self._last_reap = now
        for key, entry in list(self._entries.items()):
            if not entry.active and not entry.pending and now - entry.released_at > _IDLE_KEEP_S:
                del self._entries[key]

    @staticmethod
    def _dispatch(entry: _GateEntry) -> None:
        explicit = [waiter for waiter in entry.pending
                    if waiter.explicit and not waiter.ready.done()]
        passive = next((waiter for waiter in entry.active if waiter.passive), None)
        if passive and not passive.preempted and any(
            entry.limit == 1 or (
                waiter.user_id is not None and waiter.user_id == passive.user_id
            ) for waiter in explicit
        ):
            passive.preempted = True
            passive.task.cancel()

        for waiter in (*explicit, *(w for w in entry.pending if not w.explicit)):
            if len(entry.active) >= entry.limit:
                break
            if waiter.ready.done():
                continue
            if waiter.explicit:
                if passive and passive.preempted and (
                    entry.limit == 1 or waiter.user_id == passive.user_id
                ):
                    continue
            if waiter.passive and (
                passive is not None or len(entry.active) >= max(1, entry.limit - 1)
                or any(active.explicit and active.user_id == waiter.user_id
                       for active in entry.active if waiter.user_id is not None)
            ):
                continue
            entry.pending.remove(waiter)
            entry.active.add(waiter)
            waiter.ready.set_result(None)
            if waiter.passive:
                passive = waiter

    @asynccontextmanager
    async def guarded(
        self, scope_key: str, *,
        limit: int = 1,
        chat_type: str | None = None,
        user_id: int | str | None = None,
        trigger_kind: TriggerKind | None = None,
        patience_s: float | None = None,
    ) -> AsyncIterator[GateHold]:
        now = self._clock()
        self._reap(now)
        entry = self._entries.setdefault(scope_key, _GateEntry())
        entry.private = chat_type == "private" or scope_key.startswith("private:")
        entry.limit = 1 if entry.private else max(1, limit)
        task = asyncio.current_task()
        assert task is not None
        waiter = _Waiter(
            asyncio.get_running_loop().create_future(), task,
            str(user_id) if user_id not in (None, "") and not entry.private else None,
            explicit=trigger_kind not in _BACKGROUND_KINDS,
            passive=trigger_kind in PASSIVE_TRIGGER_KINDS,
        )
        if waiter.explicit and waiter.user_id:
            users = entry.users.setdefault(waiter.user_id, deque())
            users.append(waiter)
            if len(users) == 1:
                entry.pending.append(waiter)
        else:
            entry.pending.append(waiter)
        self._dispatch(entry)
        try:
            queue_timeout = asyncio.timeout(patience_s)
            try:
                async with queue_timeout:
                    await waiter.ready
            except TimeoutError as exc:
                if queue_timeout.expired():
                    raise QueuePatienceExceeded from exc
                raise
            yield GateHold(waited_s=self._clock() - now)
        except asyncio.CancelledError:
            if waiter.preempted and task.uncancel() == 0:
                raise PassivePreempted from None
            raise
        finally:
            if waiter in entry.active:
                entry.active.remove(waiter)
            elif waiter in entry.pending:
                entry.pending.remove(waiter)
            if waiter.explicit and waiter.user_id:
                users = entry.users[waiter.user_id]
                was_head = users[0] is waiter
                users.remove(waiter)
                if not users:
                    del entry.users[waiter.user_id]
                elif was_head:
                    entry.pending.append(users[0])
            entry.released_at = self._clock()
            self._dispatch(entry)
