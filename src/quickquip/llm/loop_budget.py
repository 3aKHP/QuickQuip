"""Execution limits shared by a passive reply and its nested model work."""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from time import monotonic


class LoopBudgetExceeded(RuntimeError):
    """The reply cannot continue within its execution budget."""


@dataclass(slots=True)
class LoopBudget:
    max_tool_rounds: int
    max_model_calls: int
    max_physical_attempts: int
    deadline_monotonic: float
    tool_rounds: int = field(default=0, init=False)
    model_calls: int = field(default=0, init=False)
    physical_attempts: int = field(default=0, init=False)

    def remaining_seconds(self) -> float:
        return self.deadline_monotonic - monotonic()

    def check_deadline(self) -> float:
        remaining = self.remaining_seconds()
        if remaining <= 0:
            raise LoopBudgetExceeded("deadline")
        return remaining

    def check_attempt_available(self) -> None:
        self.check_deadline()
        if self.physical_attempts >= self.max_physical_attempts:
            raise LoopBudgetExceeded("physical_attempt_limit")

    def start_attempt(self) -> None:
        self.check_attempt_available()
        self.physical_attempts += 1

    def check_model_available(self) -> None:
        self.check_attempt_available()
        if self.model_calls >= self.max_model_calls:
            raise LoopBudgetExceeded("model_call_limit")

    def start_model_call(self) -> None:
        self.check_model_available()
        self.model_calls += 1

    def start_tool_round(self) -> None:
        self.check_deadline()
        if self.tool_rounds >= self.max_tool_rounds:
            raise LoopBudgetExceeded("tool_round_limit")
        self.tool_rounds += 1


_ACTIVE_BUDGET: ContextVar[LoopBudget | None] = ContextVar("loop_budget", default=None)


def current_loop_budget() -> LoopBudget | None:
    return _ACTIVE_BUDGET.get()


@contextmanager
def loop_budget_scope(budget: LoopBudget | None) -> Iterator[None]:
    token = _ACTIVE_BUDGET.set(budget)
    try:
        yield
    finally:
        _ACTIVE_BUDGET.reset(token)


@asynccontextmanager
async def limit_loop_time(budget: LoopBudget | None) -> AsyncIterator[asyncio.Timeout | None]:
    if budget is None:
        yield None
        return
    timeout = asyncio.timeout(budget.check_deadline())
    try:
        async with timeout:
            yield timeout
    except TimeoutError as exc:
        if timeout.expired():
            raise LoopBudgetExceeded("deadline") from exc
        raise
