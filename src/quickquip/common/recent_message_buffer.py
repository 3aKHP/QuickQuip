from __future__ import annotations

from collections import OrderedDict, deque
from collections.abc import Callable
from dataclasses import dataclass, field
from itertools import count
from time import time
from typing import Any
from weakref import WeakSet


@dataclass(slots=True)
class RecentMessage:
    user_id: str
    sender_name: str
    canonical_name: str
    text: str
    created_at: float
    message_id: str = ""
    image_urls: list[str] = field(default_factory=list)
    media_candidates: tuple[dict[str, object], ...] = ()
    sender_role: str = "unknown"
    mentioned_qq_ids: tuple[str, ...] = ()
    seq: int = 0


@dataclass(eq=False, slots=True, weakref_slot=True)
class RecentSceneSnapshot:
    scope: str
    watermark: int
    messages: list[dict[str, Any]]


class RecentMessageBuffer:
    def __init__(
        self,
        *,
        max_groups: int = 1024,
        max_messages_per_group: int = 20,
        ttl_seconds: int = 1800,
    ):
        self.max_groups = max_groups
        self.max_messages_per_group = max_messages_per_group
        self.ttl_seconds = ttl_seconds
        self.messages: OrderedDict[str, deque[RecentMessage]] = OrderedDict()
        # A shared counter keeps each scope monotonic across eviction and clearing.
        self._sequence = count(1)
        self._patch_cursors: dict[str, int] = {}
        self._snapshots: WeakSet[RecentSceneSnapshot] = WeakSet()
        self._moderation_cutoffs: dict[tuple[str, str], float] = {}

    def _now(self, now_ts: float | None = None) -> float:
        return time() if now_ts is None else now_ts

    @staticmethod
    def _item_to_dict(
        item: RecentMessage, *, include_created_at: bool = False
    ) -> dict[str, Any]:
        row = {
            "user_id": item.user_id,
            "sender_name": item.sender_name,
            "canonical_name": item.canonical_name,
            "text": item.text,
            "message_id": item.message_id,
            "image_urls": list(item.image_urls),
            "sender_role": item.sender_role,
        }
        if include_created_at:
            row["created_at"] = item.created_at
        if item.mentioned_qq_ids:
            row["mentioned_qq_ids"] = list(item.mentioned_qq_ids)
        if item.media_candidates:
            row["media_candidates"] = [dict(c) for c in item.media_candidates]
        return row

    def _touch_group(self, group_key: str) -> None:
        if group_key in self.messages:
            self.messages.move_to_end(group_key)

    def _prune_groups(self) -> None:
        while len(self.messages) > self.max_groups:
            self.messages.popitem(last=False)

    def _prune_expired(self, group_key: str, now_ts: float) -> None:
        queue = self.messages.get(group_key)
        if queue is None:
            return
        expires_before = now_ts - self.ttl_seconds
        while queue and queue[0].created_at < expires_before:
            queue.popleft()
        if not queue:
            self.messages.pop(group_key, None)

    def add_message(
        self,
        group_id: int | str,
        user_id: int | str,
        sender_name: str,
        canonical_name: str,
        text: str,
        *,
        sender_role: str = "unknown",
        message_id: str = "",
        image_urls: list[str] | None = None,
        media_candidates: list[dict[str, object]] | tuple[dict[str, object], ...] | None = None,
        mentioned_qq_ids: tuple[str, ...] = (),
        now_ts: float | None = None,
    ) -> None:
        normalized = text.strip()
        if not normalized:
            return

        current_ts = self._now(now_ts)
        group_key = str(group_id)
        self._prune_expired(group_key, current_ts)

        queue = self.messages.get(group_key)
        if queue is None:
            queue = deque(maxlen=self.max_messages_per_group)
            self.messages[group_key] = queue

        normalized_image_urls = [u.strip() for u in (image_urls or []) if u.strip()]
        normalized_media_list: list[dict[str, object]] = []
        for item in list(media_candidates or ())[:6]:
            if isinstance(item, dict):
                entry = dict(item)
            elif hasattr(item, "to_dict") and callable(item.to_dict):
                converted = item.to_dict()
                entry = dict(converted) if isinstance(converted, dict) else {}
            else:
                continue
            if str(entry.get("url", "") or "").strip():
                normalized_media_list.append(entry)
        normalized_media = tuple(normalized_media_list)
        queue.append(
            RecentMessage(
                user_id=str(user_id),
                sender_role=sender_role,
                sender_name=sender_name.strip() or str(user_id),
                canonical_name=canonical_name.strip(),
                text=normalized,
                created_at=current_ts,
                message_id=str(message_id) if message_id else "",
                image_urls=normalized_image_urls,
                media_candidates=normalized_media,
                mentioned_qq_ids=mentioned_qq_ids,
                seq=next(self._sequence),
            )
        )
        self._touch_group(group_key)
        self._prune_groups()

    def list_recent(
        self,
        group_id: int | str,
        *,
        limit: int | None = None,
        now_ts: float | None = None,
        min_created_at_exclusive: float | None = None,
        include_created_at: bool = False,
    ) -> list[dict[str, Any]]:
        current_ts = self._now(now_ts)
        group_key = str(group_id)
        self._prune_expired(group_key, current_ts)
        queue = self.messages.get(group_key)
        if queue is None:
            return []

        self._touch_group(group_key)
        items = [
            item for item in queue
            if min_created_at_exclusive is None or item.created_at > min_created_at_exclusive
        ]
        if limit is not None:
            items = items[-int(limit):]
        return [self._item_to_dict(item, include_created_at=include_created_at) for item in items]

    def list_patch(
        self,
        group_id: int | str,
        *,
        exclude_message_ids: set[str] | frozenset[str] = frozenset(),
        budget_tokens: int,
        floor_seconds: float,
        token_estimator: Callable[[str], int],
        now_ts: float | None = None,
        min_created_at_exclusive: float | None = None,
    ) -> list[dict[str, Any]]:
        """LLM 请求路径专用的增量补丁读取（区别于 list_recent 的全量快照）。

        候选 = （上次服役之后的新消息）∪（floor_seconds 滑动保底窗内的消息），
        剔除 exclude_message_ids（history 已覆盖者与当前触发消息）；
        无 message_id 的消息也按序号计算增量。
        之后按 token_estimator 从最新往回截到 budget_tokens（至少保留最新一条）。

        本方法不推进游标。调用方在成功后提交读取时的序号。
        返回 dict 在 list_recent 形态上附加 created_at 键。
        """
        current_ts = self._now(now_ts)
        group_key = str(group_id)
        self._prune_expired(group_key, current_ts)
        queue = self.messages.get(group_key)
        if queue is None:
            return []

        self._touch_group(group_key)
        served_until = self._patch_cursors.get(group_key, 0)
        floor_from = current_ts - floor_seconds
        candidates = [
            item
            for item in queue
            if (item.seq > served_until or item.created_at >= floor_from)
            and (min_created_at_exclusive is None or item.created_at > min_created_at_exclusive)
            and (not item.message_id or item.message_id not in exclude_message_ids)
        ]

        kept: list[RecentMessage] = []
        total = 0
        for item in reversed(candidates):
            cost = max(0, int(token_estimator(item.text)))
            if kept and total + cost > budget_tokens:
                break
            kept.append(item)
            total += cost
        kept.reverse()

        return [self._item_to_dict(item, include_created_at=True) for item in kept]

    def snapshot_patch(self, group_id: int | str, **options: Any) -> RecentSceneSnapshot:
        scope = str(group_id)
        return self._capture(scope, self.list_patch(scope, **options))

    def snapshot_recent(self, group_id: int | str, **options: Any) -> RecentSceneSnapshot:
        scope = str(group_id)
        return self._capture(scope, self.list_recent(scope, **options))

    def _capture(self, scope: str, messages: list[dict[str, Any]]) -> RecentSceneSnapshot:
        queue = self.messages.get(scope)
        snapshot = RecentSceneSnapshot(scope, queue[-1].seq if queue else 0, messages)
        self._snapshots.add(snapshot)
        return snapshot

    def note_patch_served(
        self, group_id: int | str, now_ts: float | None = None, *, upto_seq: int | None = None,
    ) -> None:
        """Advance to the entry watermark once the request completes successfully."""
        group_key = str(group_id)
        if upto_seq is None:
            upto_seq = max(
                (item.seq for item in self.messages.get(group_key, ())
                 if now_ts is None or item.created_at <= now_ts),
                default=0,
            )
        if group_key not in self.messages:
            return
        self._patch_cursors[group_key] = max(self._patch_cursors.get(group_key, 0), upto_seq)
        if len(self._patch_cursors) > self.max_groups:
            for key in list(self._patch_cursors):
                if key not in self.messages:
                    del self._patch_cursors[key]

    def clear_scope(self, group_id: int | str) -> bool:
        group_key = str(group_id)
        self._patch_cursors.pop(group_key, None)
        for snapshot in self._snapshots:
            if snapshot.scope == group_key:
                snapshot.messages.clear()
        for key in list(self._moderation_cutoffs):
            if key[0] == group_key:
                del self._moderation_cutoffs[key]
        return self.messages.pop(group_key, None) is not None

    def get_moderation_cutoff(self, group_id: int | str, provider_id: str) -> float | None:
        return self._moderation_cutoffs.get((str(group_id), provider_id))

    def note_moderation_cutoff(
        self, group_id: int | str, provider_id: str, cutoff_ts: float
    ) -> None:
        """Remember the newest stripped context confirmed by a successful retry."""
        key = (str(group_id), provider_id)
        self._moderation_cutoffs[key] = max(
            self._moderation_cutoffs.get(key, float("-inf")), float(cutoff_ts)
        )
        if len(self._moderation_cutoffs) > self.max_groups * 4:
            for stale_key in list(self._moderation_cutoffs):
                if stale_key[0] not in self.messages:
                    del self._moderation_cutoffs[stale_key]

    def remove_by_message_id(self, group_id: int | str, message_id: str) -> bool:
        group_key = str(group_id)
        msg_key = str(message_id)
        for snapshot in self._snapshots:
            if snapshot.scope == group_key:
                snapshot.messages[:] = [
                    item for item in snapshot.messages if item["message_id"] != msg_key
                ]
        queue = self.messages.get(group_key)
        if queue is None:
            return False
        remaining = [m for m in queue if m.message_id != msg_key]
        if len(remaining) == len(queue):
            return False
        new_queue: deque[RecentMessage] = deque(remaining, maxlen=self.max_messages_per_group)
        if new_queue:
            self.messages[group_key] = new_queue
        else:
            self.messages.pop(group_key, None)
        return True
