"""Request-scoped provider timings shared by nested model and tool calls."""
from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import wraps

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class ProviderRequestMetrics:
    scope_wait_ms: float = 0.0
    provider_queue_wait_ms: float = 0.0
    upstream_http_ms: float = 0.0
    physical_attempts: int = 0
    request_bytes: int = 0


_METRICS: ContextVar[ProviderRequestMetrics | None] = ContextVar("provider_request_metrics",
                                                                 default=None)


def current_provider_metrics() -> ProviderRequestMetrics | None:
    return _METRICS.get()


@contextmanager
def provider_request_metrics() -> Iterator[ProviderRequestMetrics]:
    """Accumulate into the outer request when one already exists."""
    existing = _METRICS.get()
    if existing is not None:
        yield existing
        return

    metrics = ProviderRequestMetrics()
    token = _METRICS.set(metrics)
    try:
        yield metrics
    finally:
        _METRICS.reset(token)
        if metrics.physical_attempts or metrics.provider_queue_wait_ms:
            logger.info(
                "LLM request timing: scope_wait_ms=%.1f provider_queue_wait_ms=%.1f "
                "upstream_http_ms=%.1f physical_attempts=%d request_bytes=%d",
                metrics.scope_wait_ms, metrics.provider_queue_wait_ms, metrics.upstream_http_ms,
                metrics.physical_attempts, metrics.request_bytes,
            )


def measure_provider_request(func):
    """Open a metrics scope for an async request or a standalone tool loop."""
    @wraps(func)
    async def wrapped(*args, **kwargs):
        with provider_request_metrics():
            return await func(*args, **kwargs)
    return wrapped
