"""表情包旁路自动采集管线（五道零成本漏斗 + 双层 LRU 热度 + 撤回联动 + 优雅启停）。

严格保持 stickers 纯业务域边界：不导入 ``quickquip.llm.*`` 或 ``quickquip.adapters.*``，
通过 ``StickerVlmJudge`` / ``RecallChecker`` Protocol 接受上层注入。
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict, deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
import logging
import time
from typing import Literal, Protocol

from quickquip.common.animated_media import STICKER_BUDGET, AnimatedBudgetExceeded
from quickquip.common.image_safety import ImageValidationError
from quickquip.stickers.config import StickersConfig
from quickquip.stickers.models import PUBLIC_SCOPE_KEY
from quickquip.stickers.preview import prepare_sticker_media
from quickquip.stickers.service import StickerService

logger = logging.getLogger(__name__)

MAX_HEAT_KEYS_PER_GROUP = 256
MAX_HEAT_KEYS_GLOBAL = 4096
TRANSIENT_COOLDOWN_SECONDS = 20 * 60
OVERSIZED_NEGATIVE_TTL_SECONDS = 7 * 86400
BACKOFF_AFTER_THROTTLE_SECONDS = 60.0


@dataclass(frozen=True, slots=True)
class StickerVlmVerdict:
    status: Literal["accept", "reject", "transient_error", "unavailable"]
    label: str = ""
    desc: str = ""
    tags: tuple[str, ...] = ()
    emotion: str = ""
    use_when: str = ""
    avoid: str = ""
    reason: str = ""


class StickerVlmJudge(Protocol):
    async def judge_sticker(
        self,
        *,
        scope_key: str,
        preview_bytes: bytes,
        is_animated: bool,
        frame_count: int,
        preview_truncated: bool,
        summary: str,
        context_lines: Sequence[str],
        usage_feature: str = "sticker_curate",
    ) -> StickerVlmVerdict: ...


class RecallChecker(Protocol):
    def is_recalled(self, scope_key: str, message_id: str) -> bool: ...


@dataclass(frozen=True, slots=True)
class ObservedMediaItem:
    url: str
    media_key: str
    is_emoji_segment: bool
    summary: str = ""


@dataclass(frozen=True, slots=True)
class _HeatEntry:
    user_id: str
    message_id: str
    ts: float


@dataclass(slots=True)
class _CuratorJob:
    scope_key: str
    media_key: str
    url: str
    summary: str
    message_ids: tuple[str, ...]
    latest_message_id: str
    context_lines: tuple[str, ...]
    use_public_pool: bool
    enqueued_at: float = field(default_factory=time.time)


class _DualLevelHeatTracker:
    """按每群 256 键、全局 4096 键有界 LRU 维护 (scope_key, media_key) 热度。"""

    def __init__(
        self,
        *,
        max_per_group: int = MAX_HEAT_KEYS_PER_GROUP,
        max_global: int = MAX_HEAT_KEYS_GLOBAL,
    ) -> None:
        self._max_per_group = max(1, max_per_group)
        self._max_global = max(1, max_global)
        # 保留全局访问顺序：key=(scope_key, media_key) -> list[_HeatEntry]
        self._entries: OrderedDict[tuple[str, str], list[_HeatEntry]] = OrderedDict()
        # 每群内访问顺序：scope_key -> OrderedDict[media_key, None]
        self._group_keys: dict[str, OrderedDict[str, None]] = {}

    def record(
        self,
        *,
        scope_key: str,
        media_key: str,
        user_id: str,
        message_id: str,
        window_seconds: float,
        now: float,
    ) -> tuple[int, int, tuple[str, ...]]:
        """登记一次出现并返回窗口内 ``(seen_count, unique_senders, message_ids)``。"""
        composite = (scope_key, media_key)
        cutoff = now - max(1.0, float(window_seconds))
        bucket = [e for e in self._entries.get(composite, []) if e.ts >= cutoff]
        # 同一条消息内重复附同图不重复计次
        if not any(e.message_id == message_id and message_id for e in bucket):
            bucket.append(_HeatEntry(user_id=user_id, message_id=message_id, ts=now))
        self._entries[composite] = bucket
        self._entries.move_to_end(composite)

        gmap = self._group_keys.setdefault(scope_key, OrderedDict())
        gmap[media_key] = None
        gmap.move_to_end(media_key)

        while len(gmap) > self._max_per_group:
            old_mk, _ = gmap.popitem(last=False)
            self._entries.pop((scope_key, old_mk), None)

        while len(self._entries) > self._max_global:
            (evict_scope, evict_mk), _ = self._entries.popitem(last=False)
            evict_gmap = self._group_keys.get(evict_scope)
            if evict_gmap is not None:
                evict_gmap.pop(evict_mk, None)
                if not evict_gmap:
                    self._group_keys.pop(evict_scope, None)

        unique_senders = len({e.user_id for e in bucket if e.user_id})
        msg_ids = tuple(e.message_id for e in bucket if e.message_id)
        return len(bucket), unique_senders, msg_ids

    def pop_key(self, scope_key: str, media_key: str) -> None:
        self._entries.pop((scope_key, media_key), None)
        gmap = self._group_keys.get(scope_key)
        if gmap is not None:
            gmap.pop(media_key, None)
            if not gmap:
                self._group_keys.pop(scope_key, None)

    def revoke_message(self, scope_key: str, message_id: str) -> int:
        """撤回联动：移除该 message_id 贡献的热度记录。返回受影响键数。"""
        if not message_id:
            return 0
        gmap = self._group_keys.get(scope_key)
        if not gmap:
            return 0
        affected = 0
        empty_keys: list[str] = []
        for mk in list(gmap.keys()):
            composite = (scope_key, mk)
            bucket = self._entries.get(composite)
            if not bucket:
                empty_keys.append(mk)
                continue
            filtered = [e for e in bucket if e.message_id != message_id]
            if len(filtered) != len(bucket):
                affected += 1
                if filtered:
                    self._entries[composite] = filtered
                else:
                    self._entries.pop(composite, None)
                    empty_keys.append(mk)
        for mk in empty_keys:
            gmap.pop(mk, None)
        if not gmap:
            self._group_keys.pop(scope_key, None)
        return affected

    @property
    def total_keys(self) -> int:
        return len(self._entries)

    def group_key_count(self, scope_key: str) -> int:
        gmap = self._group_keys.get(scope_key)
        return len(gmap) if gmap else 0


class StickerCurator:
    """旁路五道零成本漏斗与有界异步采集调度器。"""

    def __init__(
        self,
        service: StickerService,
        *,
        get_config: Callable[[], StickersConfig],
        vlm_judge: StickerVlmJudge | None = None,
        recall_checker: RecallChecker | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.service = service
        self._get_config = get_config
        self._vlm_judge = vlm_judge
        self._recall_checker = recall_checker
        self._clock = clock

        self._heat = _DualLevelHeatTracker()
        self._backoff_until: dict[tuple[str, str], float] = {}
        self._group_last_vlm: dict[str, float] = {}
        self._group_vlm_timestamps: dict[str, deque[float]] = {}
        self._global_vlm_timestamps: deque[float] = deque()

        self._queue: asyncio.Queue[_CuratorJob] | None = None
        self._download_sem: asyncio.Semaphore | None = None
        self._tag_sem: asyncio.Semaphore | None = None
        self._workers: list[asyncio.Task[None]] = []
        self._inflight_keys: set[tuple[str, str]] = set()
        self._active_tasks: dict[tuple[str, str], tuple[_CuratorJob, asyncio.Task[None]]] = {}
        self._recalled_local: OrderedDict[tuple[str, str], float] = OrderedDict()
        self._started = False
        self._stopping = False
        self._unavailable_warned_at = 0.0

    def set_vlm_judge(self, judge: StickerVlmJudge | None) -> None:
        self._vlm_judge = judge

    def set_recall_checker(self, checker: RecallChecker | None) -> None:
        self._recall_checker = checker

    def _prune_backoff(self, now: float) -> None:
        if len(self._backoff_until) <= MAX_HEAT_KEYS_GLOBAL:
            return
        for key, until in list(self._backoff_until.items()):
            if until <= now:
                self._backoff_until.pop(key, None)

    def _prune_vlm_windows(self, scope_key: str, now: float) -> None:
        day_cutoff = now - 86400.0
        while self._global_vlm_timestamps and self._global_vlm_timestamps[0] < day_cutoff:
            self._global_vlm_timestamps.popleft()
        g_deque = self._group_vlm_timestamps.get(scope_key)
        if g_deque is not None:
            while g_deque and g_deque[0] < day_cutoff:
                g_deque.popleft()
            if not g_deque:
                self._group_vlm_timestamps.pop(scope_key, None)

    def _can_spend_vlm_budget(self, scope_key: str, cfg: StickersConfig, now: float) -> bool:
        self._prune_vlm_windows(scope_key, now)
        if cfg.auto_global_daily_limit <= 0 or cfg.auto_group_daily_limit <= 0:
            return False
        if cfg.auto_group_hourly_limit <= 0:
            return False
        if len(self._global_vlm_timestamps) >= cfg.auto_global_daily_limit:
            return False
        last = self._group_last_vlm.get(scope_key)
        if last is not None and now - last < cfg.auto_group_cooldown_seconds:
            return False
        g_deque = self._group_vlm_timestamps.get(scope_key)
        if g_deque:
            if len(g_deque) >= cfg.auto_group_daily_limit:
                return False
            hour_cutoff = now - 3600.0
            hourly = sum(1 for ts in g_deque if ts >= hour_cutoff)
            if hourly >= cfg.auto_group_hourly_limit:
                return False
        return True

    def _record_vlm_spend(self, scope_key: str, now: float) -> None:
        self._prune_vlm_windows(scope_key, now)
        self._group_last_vlm[scope_key] = now
        self._group_vlm_timestamps.setdefault(scope_key, deque()).append(now)
        self._global_vlm_timestamps.append(now)

    def _is_message_recalled(self, scope_key: str, message_id: str) -> bool:
        if not message_id:
            return False
        if (scope_key, message_id) in self._recalled_local:
            return True
        if self._recall_checker is not None:
            try:
                if self._recall_checker.is_recalled(scope_key, message_id):
                    return True
            except Exception:
                logger.warning("stickers curator: recall_checker failed", exc_info=True)
        return False

    def notify_recall(self, scope_key: str, message_id: str) -> None:
        """同步撤回联动：撤销热度计数，并取消关联的在途旁路任务。"""
        if not scope_key or not message_id:
            return
        self._recalled_local[(scope_key, message_id)] = self._clock()
        self._recalled_local.move_to_end((scope_key, message_id))
        while len(self._recalled_local) > 2048:
            self._recalled_local.popitem(last=False)

        self._heat.revoke_message(scope_key, message_id)

        for key, (job, task) in list(self._active_tasks.items()):
            if job.scope_key == scope_key and (
                job.latest_message_id == message_id or message_id in job.message_ids
            ):
                if not task.done():
                    task.cancel()

    async def startup(self) -> None:
        if self._started:
            return
        self._stopping = False
        cfg = self._get_config()
        now = self._clock()
        # 恢复重启前的全局 24h 旁路 VLM 计数，并做一次低频孤儿清扫
        try:
            recent_count = await asyncio.to_thread(
                self.service.store.count_recent_auto_activity,
                window_seconds=86400.0,
                now=now,
            )
            self._global_vlm_timestamps.clear()
            for _ in range(min(recent_count, max(cfg.auto_global_daily_limit, 5000))):
                self._global_vlm_timestamps.append(now - 1.0)
        except Exception:
            logger.warning("stickers curator: failed to recover 24h budget", exc_info=True)

        try:
            removed = await asyncio.to_thread(self.service.store.sweep_orphans, now=now)
            if removed:
                logger.info("stickers curator: startup orphan sweep cleaned %d items", removed)
        except Exception:
            logger.warning("stickers curator: startup orphan sweep failed", exc_info=True)

        self._queue = asyncio.Queue(maxsize=max(1, cfg.auto_queue_max))
        self._download_sem = asyncio.Semaphore(max(1, cfg.auto_download_concurrency))
        self._tag_sem = asyncio.Semaphore(max(1, cfg.auto_tag_concurrency))
        worker_count = max(1, min(8, max(cfg.auto_download_concurrency, cfg.auto_tag_concurrency)))
        self._workers = [
            asyncio.create_task(self._worker_loop(), name=f"sticker-curator-{idx}")
            for idx in range(worker_count)
        ]
        self._started = True

    async def shutdown(self, *, timeout: float = 3.0) -> None:
        self._stopping = True
        workers = list(self._workers)
        self._workers.clear()
        self._started = False
        for _, (_, task) in list(self._active_tasks.items()):
            if not task.done():
                task.cancel()
        for worker in workers:
            if not worker.done():
                worker.cancel()
        if workers:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*workers, return_exceptions=True),
                    timeout=timeout,
                )
            except asyncio.TimeoutError:
                logger.warning("stickers curator: shutdown timed out after %.1fs", timeout)
        self._inflight_keys.clear()
        self._active_tasks.clear()
        self._queue = None

    def observe_message(
        self,
        *,
        scope_key: str,
        user_id: str,
        message_id: str,
        candidates: Sequence[ObservedMediaItem],
        context_lines: Sequence[str] = (),
        now: float | None = None,
    ) -> int:
        """热路径同步非阻塞入口（仅内存漏斗与有界入队，不做网络/SQLite I/O）。"""
        if self._stopping or not candidates or not scope_key or scope_key.startswith("private:"):
            return 0
        cfg = self._get_config()
        flags = self.service.resolve_scope_flags(scope_key, cfg)
        if not flags.enabled or not flags.auto_collect_enabled:
            return 0

        ts = self._clock() if now is None else now
        self._prune_backoff(ts)
        enqueued = 0
        ctx_tuple = tuple(str(line).strip() for line in context_lines if str(line).strip())[-3:]

        for cand in candidates:
            # 漏斗 1：范围预筛与稳定键校验
            if cfg.capture_scope == "emoji_only" and not cand.is_emoji_segment:
                continue
            if not cand.media_key or not cand.url:
                continue

            # 漏斗 2：双层 LRU 热度门槛
            seen_count, unique_senders, msg_ids = self._heat.record(
                scope_key=scope_key,
                media_key=cand.media_key,
                user_id=str(user_id or ""),
                message_id=str(message_id or ""),
                window_seconds=cfg.auto_seen_window_seconds,
                now=ts,
            )
            if seen_count < cfg.auto_min_seen_count or unique_senders < cfg.auto_min_unique_senders:
                continue

            composite = (scope_key, cand.media_key)
            if composite in self._inflight_keys:
                continue
            if self._backoff_until.get(composite, 0.0) > ts:
                continue

            # 漏斗 3（内存快检）：群冷却与时/日/全局上限
            if not self._can_spend_vlm_budget(scope_key, cfg, ts):
                self._backoff_until[composite] = ts + BACKOFF_AFTER_THROTTLE_SECONDS
                continue

            if self._queue is None:
                continue

            job = _CuratorJob(
                scope_key=scope_key,
                media_key=cand.media_key,
                url=cand.url,
                summary=cand.summary,
                message_ids=msg_ids,
                latest_message_id=str(message_id or ""),
                context_lines=ctx_tuple,
                use_public_pool=flags.use_public_pool,
                enqueued_at=ts,
            )
            try:
                self._queue.put_nowait(job)
            except asyncio.QueueFull:
                self._backoff_until[composite] = ts + BACKOFF_AFTER_THROTTLE_SECONDS
                continue

            self._inflight_keys.add(composite)
            enqueued += 1

        return enqueued

    async def _worker_loop(self) -> None:
        assert self._queue is not None
        while not self._stopping:
            try:
                job = await self._queue.get()
            except asyncio.CancelledError:
                break
            composite = (job.scope_key, job.media_key)
            task = asyncio.create_task(self._process_job(job))
            self._active_tasks[composite] = (job, task)
            try:
                await task
            except asyncio.CancelledError:
                if self._stopping:
                    break
            except Exception:
                logger.warning(
                    "stickers curator: job failed scope=%s media_key=%s",
                    job.scope_key,
                    job.media_key,
                    exc_info=True,
                )
            finally:
                self._active_tasks.pop(composite, None)
                self._inflight_keys.discard(composite)
                self._queue.task_done()

    def _job_recalled(self, job: _CuratorJob) -> bool:
        if job.latest_message_id and self._is_message_recalled(
            job.scope_key, job.latest_message_id
        ):
            return True
        if job.message_ids and all(
            self._is_message_recalled(job.scope_key, mid) for mid in job.message_ids
        ):
            return True
        return False

    async def _process_job(self, job: _CuratorJob) -> None:
        cfg = self._get_config()
        now = self._clock()
        flags = self.service.resolve_scope_flags(job.scope_key, cfg)
        if not flags.enabled or not flags.auto_collect_enabled:
            return
        if self._job_recalled(job):
            return

        # 漏斗 3（DB 验活短路）
        hit_kind, _ = await asyncio.to_thread(
            self.service.store.lookup_media_key,
            job.scope_key,
            job.media_key,
            include_public=flags.use_public_pool,
            now=now,
        )
        if hit_kind is not None:
            self._heat.pop_key(job.scope_key, job.media_key)
            return

        if not self._can_spend_vlm_budget(job.scope_key, cfg, now):
            self._backoff_until[(job.scope_key, job.media_key)] = (
                now + BACKOFF_AFTER_THROTTLE_SECONDS
            )
            return

        if self._vlm_judge is None:
            return

        # 漏斗 4：受限并发下载 + 媒体解析与二次去重
        dl_sem = self._download_sem or asyncio.Semaphore(max(1, cfg.auto_download_concurrency))
        async with dl_sem:
            if self._job_recalled(job):
                return
            try:
                raw_bytes = await self.service.download_image_bytes(job.url)
            except Exception as exc:
                logger.debug(
                    "stickers curator: download skipped scope=%s media_key=%s: %s",
                    job.scope_key,
                    job.media_key,
                    exc,
                )
                self._backoff_until[(job.scope_key, job.media_key)] = (
                    self._clock() + BACKOFF_AFTER_THROTTLE_SECONDS
                )
                return

        try:
            assets = await asyncio.to_thread(
                prepare_sticker_media,
                raw_bytes,
                allow_truncated_animated=False,
                budget=STICKER_BUDGET,
            )
        except AnimatedBudgetExceeded:
            await asyncio.to_thread(
                self.service.store.add_negative,
                scope_key=job.scope_key,
                sha256="",
                dhash=None,
                is_animated=True,
                media_key=job.media_key,
                reason="oversized_animated",
                ttl_seconds=OVERSIZED_NEGATIVE_TTL_SECONDS,
                max_per_scope=cfg.max_negative_per_scope,
                now=self._clock(),
            )
            self._heat.pop_key(job.scope_key, job.media_key)
            return
        except (ImageValidationError, ValueError):
            return

        # 二次判重（SHA-256 / dHash / 公共池 / 负库），避免为重复图烧 VLM
        dup_status = await asyncio.to_thread(
            self._check_pre_vlm_duplicates,
            job,
            assets,
            flags.use_public_pool,
            self._clock(),
        )
        if dup_status:
            self._heat.pop_key(job.scope_key, job.media_key)
            return

        # 漏斗 5：低优 VLM 判定与容错分级
        now = self._clock()
        if not self._can_spend_vlm_budget(job.scope_key, cfg, now):
            self._backoff_until[(job.scope_key, job.media_key)] = (
                now + BACKOFF_AFTER_THROTTLE_SECONDS
            )
            return
        self._record_vlm_spend(job.scope_key, now)

        tag_sem = self._tag_sem or asyncio.Semaphore(max(1, cfg.auto_tag_concurrency))
        async with tag_sem:
            if self._job_recalled(job):
                return
            verdict = await self._vlm_judge.judge_sticker(
                scope_key=job.scope_key,
                preview_bytes=assets.preview_jpeg,
                is_animated=assets.is_animated,
                frame_count=assets.frame_count,
                preview_truncated=assets.preview_truncated,
                summary=job.summary,
                context_lines=job.context_lines,
                usage_feature="sticker_curate",
            )

        now = self._clock()
        if verdict.status == "unavailable":
            if now - self._unavailable_warned_at >= 300.0:
                logger.warning(
                    "stickers curator: no vision model available for auto-curation (%s)",
                    verdict.reason,
                )
                self._unavailable_warned_at = now
            self._backoff_until[(job.scope_key, job.media_key)] = (
                now + TRANSIENT_COOLDOWN_SECONDS
            )
            return

        if verdict.status == "transient_error":
            await asyncio.to_thread(
                self.service.store.add_negative,
                scope_key=job.scope_key,
                sha256=assets.sha256,
                dhash=assets.dhash,
                is_animated=assets.is_animated,
                media_key=job.media_key,
                reason="transient_cooldown",
                ttl_seconds=TRANSIENT_COOLDOWN_SECONDS,
                max_per_scope=cfg.max_negative_per_scope,
                now=now,
            )
            self._heat.pop_key(job.scope_key, job.media_key)
            return

        if verdict.status == "reject":
            await asyncio.to_thread(
                self.service.store.add_negative,
                scope_key=job.scope_key,
                sha256=assets.sha256,
                dhash=assets.dhash,
                is_animated=assets.is_animated,
                media_key=job.media_key,
                reason=verdict.reason or "not_sticker",
                ttl_seconds=cfg.negative_ttl_days * 86400,
                max_per_scope=cfg.max_negative_per_scope,
                now=now,
            )
            self._heat.pop_key(job.scope_key, job.media_key)
            return

        # 落盘前二次复核撤回状态
        if self._job_recalled(job):
            return

        outcome = await asyncio.to_thread(
            self.service.collect_from_bytes,
            scope_key=job.scope_key,
            raw_bytes=raw_bytes,
            label=verdict.label,
            desc=verdict.desc,
            tags=verdict.tags,
            emotion=verdict.emotion,
            use_when=verdict.use_when,
            avoid=verdict.avoid,
            source_kind="auto",
            source_message_id=job.latest_message_id,
            media_key=job.media_key,
            use_public_pool=flags.use_public_pool,
            config=cfg,
            status="active",
            allow_truncated_animated=False,
            now=self._clock(),
        )
        if outcome.status == "created" and outcome.sticker is not None:
            logger.info(
                "stickers curator: auto-collected scope=%s label=%s animated=%s",
                job.scope_key,
                outcome.sticker.label,
                outcome.sticker.is_animated,
            )
        self._heat.pop_key(job.scope_key, job.media_key)

    def _check_pre_vlm_duplicates(
        self,
        job: _CuratorJob,
        assets,
        use_public_pool: bool,
        now: float,
    ) -> bool:
        local_hit = self.service.store.find_similar_sticker(
            job.scope_key,
            sha256=assets.sha256,
            dhash=assets.dhash,
            first_frame_dhash=assets.first_frame_dhash,
            is_animated=assets.is_animated,
            width=assets.width,
            height=assets.height,
            max_hamming=2,
        )
        if local_hit is not None:
            if local_hit.status != "disabled" and job.media_key:
                self.service.store.bind_media_key(
                    job.scope_key,
                    job.media_key,
                    target_kind="sticker",
                    target_id=local_hit.id,
                    now=now,
                )
            return True

        if use_public_pool and job.scope_key != PUBLIC_SCOPE_KEY:
            pub_hit = self.service.store.find_similar_sticker(
                PUBLIC_SCOPE_KEY,
                sha256=assets.sha256,
                dhash=assets.dhash,
                first_frame_dhash=assets.first_frame_dhash,
                is_animated=assets.is_animated,
                width=assets.width,
                height=assets.height,
                max_hamming=2,
            )
            if pub_hit is not None and pub_hit.status == "active":
                return True

        neg = self.service.store.find_active_negative(
            job.scope_key,
            sha256=assets.sha256,
            dhash=assets.dhash,
            is_animated=assets.is_animated,
            media_key=job.media_key,
            max_hamming=1,
            now=now,
        )
        if neg is not None:
            if job.media_key:
                self.service.store.bind_media_key(
                    job.scope_key,
                    job.media_key,
                    target_kind="negative",
                    target_id=neg.id,
                    now=now,
                )
            return True

        return False


__all__ = [
    "MAX_HEAT_KEYS_GLOBAL",
    "MAX_HEAT_KEYS_PER_GROUP",
    "OVERSIZED_NEGATIVE_TTL_SECONDS",
    "ObservedMediaItem",
    "RecallChecker",
    "StickerCurator",
    "StickerVlmJudge",
    "StickerVlmVerdict",
    "TRANSIENT_COOLDOWN_SECONDS",
]
