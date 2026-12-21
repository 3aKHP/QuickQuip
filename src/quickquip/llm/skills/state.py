"""Track Skill activation for an individual request or the operator status view."""

from __future__ import annotations

_TAIL_UNKNOWN = 0


class SkillActivationState:
    """(scope, name) → (content hash, 激活时会话尾部行 id) 的激活登记表。"""

    def __init__(self) -> None:
        self._records: dict[tuple[str, str], tuple[str, int]] = {}

    def is_duplicate(self, scope: str, name: str, content_hash: str) -> bool:
        return self._records.get((scope, name), ("", _TAIL_UNKNOWN))[0] == content_hash

    def record(
        self, scope: str, name: str, content_hash: str, tail_row_id: int = _TAIL_UNKNOWN
    ) -> None:
        self._records[(scope, name)] = (content_hash, max(int(tail_row_id), 0))

    def is_active(self, scope: str, name: str) -> bool:
        return (scope, name) in self._records

    def clear_scope(self, scope: str) -> None:
        """会话上下文作废（清空/纪元推进）时抹掉该 scope 的全部激活登记。"""
        doomed = [key for key in self._records if key[0] == scope]
        for key in doomed:
            del self._records[key]

    def drop_outdated(self, scope: str, anchor_row_id: int) -> None:
        """窗口守卫：登记的激活尾部早于生效锚点 → 激活轮已出窗，清登记。

        尾部未知的旧登记（tail_row_id=0）不参与判定，维持既有行为。
        """
        doomed = [
            key
            for key, (_hash, tail) in self._records.items()
            if key[0] == scope and tail > _TAIL_UNKNOWN and tail < anchor_row_id
        ]
        for key in doomed:
            del self._records[key]

    def activated_names(self, scope: str) -> list[str]:
        return sorted(name for key_scope, name in self._records if key_scope == scope)
