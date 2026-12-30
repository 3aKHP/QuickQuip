"""表情包统一出站闸门（只读预检 can_send + 送达确认后提交 commit_send）。

所有内存冷却与滑窗表均设 4096 键上限防长跑内存膨胀。
"""

from __future__ import annotations

from collections import OrderedDict, deque
from dataclasses import dataclass
import threading
import time
from typing import Callable

_MAX_TRACKED_KEYS = 4096


@dataclass(frozen=True, slots=True)
class GateDecision:
    allowed: bool
    reason: str = ""
    retry_after_seconds: float = 0.0


class StickerOutboundGate:
    """群级/同图冷却与小时/日预算出站闸门（严格两阶段 Reserve → Commit）。"""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._last_scope_send: OrderedDict[str, float] = OrderedDict()
        self._last_sticker_send: OrderedDict[tuple[str, str], float] = OrderedDict()
        self._scope_send_history: OrderedDict[str, deque[float]] = OrderedDict()

    @staticmethod
    def _prune_ordered(mapping: OrderedDict, max_size: int = _MAX_TRACKED_KEYS) -> None:
        while len(mapping) > max_size:
            mapping.popitem(last=False)

    @staticmethod
    def _prune_history(history: deque[float], now: float) -> None:
        day_ago = now - 86400.0
        while history and history[0] <= day_ago:
            history.popleft()

    def can_send(
        self,
        *,
        scope_key: str,
        sha256: str,
        group_cooldown_seconds: float,
        same_sticker_cooldown_seconds: float,
        hourly_limit: int,
        daily_limit: int,
    ) -> GateDecision:
        """工具执行期只读预检：绝不修改任何冷却状态。"""
        now = self._clock()
        with self._lock:
            if group_cooldown_seconds > 0:
                last_scope = self._last_scope_send.get(scope_key)
                if last_scope is not None:
                    elapsed = now - last_scope
                    if elapsed < group_cooldown_seconds:
                        return GateDecision(
                            allowed=False,
                            reason="group_cooldown",
                            retry_after_seconds=round(group_cooldown_seconds - elapsed, 1),
                        )

            if same_sticker_cooldown_seconds > 0 and sha256:
                last_same = self._last_sticker_send.get((scope_key, sha256))
                if last_same is not None:
                    elapsed = now - last_same
                    if elapsed < same_sticker_cooldown_seconds:
                        return GateDecision(
                            allowed=False,
                            reason="same_sticker_cooldown",
                            retry_after_seconds=round(
                                same_sticker_cooldown_seconds - elapsed, 1
                            ),
                        )

            history = self._scope_send_history.get(scope_key)
            if history is not None:
                self._prune_history(history, now)
                if hourly_limit > 0:
                    hour_ago = now - 3600.0
                    hour_count = sum(1 for ts in history if ts > hour_ago)
                    if hour_count >= hourly_limit:
                        return GateDecision(
                            allowed=False,
                            reason="hourly_limit",
                        )
                if daily_limit > 0 and len(history) >= daily_limit:
                    return GateDecision(
                        allowed=False,
                        reason="daily_limit",
                    )

        return GateDecision(allowed=True)

    def commit_send(self, *, scope_key: str, sha256: str) -> None:
        """仅在协议端返回可信 message_id 后提交冷却与滑窗计数。"""
        now = self._clock()
        with self._lock:
            self._last_scope_send[scope_key] = now
            self._last_scope_send.move_to_end(scope_key)
            self._prune_ordered(self._last_scope_send)

            if sha256:
                pair = (scope_key, sha256)
                self._last_sticker_send[pair] = now
                self._last_sticker_send.move_to_end(pair)
                self._prune_ordered(self._last_sticker_send)

            history = self._scope_send_history.get(scope_key)
            if history is None:
                history = deque()
                self._scope_send_history[scope_key] = history
            self._prune_history(history, now)
            history.append(now)
            self._scope_send_history.move_to_end(scope_key)
            self._prune_ordered(self._scope_send_history)

    def reset(self) -> None:
        with self._lock:
            self._last_scope_send.clear()
            self._last_sticker_send.clear()
            self._scope_send_history.clear()


__all__ = [
    "GateDecision",
    "StickerOutboundGate",
]
