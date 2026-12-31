"""LLM 回复消息拼装：文本 + 出站提及解析 + 引用段 + 生产 DeliverySink。

群聊两个触发路径与私聊路径共用，保证带图回复的拼装逻辑只写一份。
"""

from __future__ import annotations

import asyncio
import base64
import logging
import math
import re
import time
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any, Awaitable, Callable
from weakref import WeakValueDictionary

from nonebot.exception import ActionFailed

from quickquip.common.bot_action_trace import bot_action_trace, log_bot_action_trace
from quickquip.common.rate_limit import RateLimitDecision
from quickquip.llm.agent_records import DeliveryReceipt, DeliveryStatus
from quickquip.llm.session import SessionInvalidated

if TYPE_CHECKING:
    from nonebot.adapters.onebot.v11 import Message as OneBotMessage
    from nonebot.adapters.onebot.v11 import MessageSegment as OneBotMessageSegment

    from quickquip.common.identity_sources import IdentitySnapshot

logger = logging.getLogger(__name__)

# 模型可能沿用输入形态输出「@QQ 号」（裸数字艾特）；发送前切分为真实
# at 段，保证被艾特成员在客户端得到高亮与名字而非纯数字文本。
# 右边界 (?!\d)：超过 12 位的数字串（幻觉长号）不切分，保持原文本。
_OUTBOUND_AT_QQ_PATTERN = re.compile(r"@QQ(\d{5,12})(?!\d)")

# 名字通道（「@名字」→ 真实艾特）的护栏：
# - 单条消息真实艾特数量上限（数字通道与名字通道合计），超出降级为文本；
# - 同一 (scope, qq) 在冷却窗内只真实艾特一次，窗内后续提及降级为文本；
# - 候选名最长探测长度（超出长度的名字不参与解析）。
_DEFAULT_MAX_MENTIONS = 3
_MENTION_COOLDOWN_SECONDS = 600.0
_MAX_MENTION_NAME_LENGTH = 24
# 冷却表上限：超出时先淘汰过期项，仍超则逐出最旧条目（与 rule_switch 的
# max_groups 范式一致，长跑多群场景不无界增长）。
_LAST_MENTION_AT_MAX = 4096
_LAST_MENTION_AT: dict[tuple[str, int], float] = {}


def _prune_mention_cooldowns(now: float, cooldown_seconds: float) -> None:
    if len(_LAST_MENTION_AT) <= _LAST_MENTION_AT_MAX:
        return
    for key, ts in list(_LAST_MENTION_AT.items()):
        if now - ts >= cooldown_seconds:
            del _LAST_MENTION_AT[key]
    while len(_LAST_MENTION_AT) > _LAST_MENTION_AT_MAX:
        oldest = min(_LAST_MENTION_AT, key=lambda key: _LAST_MENTION_AT[key])
        del _LAST_MENTION_AT[oldest]


def commit_mentions(
    scope_key: str,
    message,
    *,
    cooldown_seconds: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    """送达确认后提交艾特冷却：扫描消息中的 at 段并记账。

    仅在发送方拿到可信 message_id 后调用；解析侧（make_mention_resolver）
    只读冷却，发送失败/未知不消耗冷却名额。cooldown 为 0 时跳过写入。
    """
    cooldown = _MENTION_COOLDOWN_SECONDS if cooldown_seconds is None else float(cooldown_seconds)
    if cooldown <= 0:
        return
    now = clock()
    wrote = False
    for segment in message:
        if getattr(segment, "type", "") != "at":
            continue
        try:
            qq_int = int(str(getattr(segment, "data", {}).get("qq", "")).strip())
        except (TypeError, ValueError):
            continue
        _LAST_MENTION_AT[(scope_key, qq_int)] = now
        wrote = True
    if wrote:
        _prune_mention_cooldowns(now, cooldown)


def split_outbound_mentions(
    text: str,
    Message: type[OneBotMessage],
    MessageSegment: type[OneBotMessageSegment],
    *,
    resolve_mention: Callable[[str], tuple[int, int] | None] | None = None,
    max_mentions: int = _DEFAULT_MAX_MENTIONS,
) -> list[Any]:
    """把文本中的提及标记切分为 ``MessageSegment.at`` 与文本段。

    两个通道：数字通道（``@QQ号``，恒生效）与名字通道（``@名字``，
    需注入 ``resolve_mention``）。resolver 接收 @ 后的文本，返回
    ``(qq, 消耗字符数)`` 或 None（该位置原样保留文本）。真实艾特总数
    达到 ``max_mentions`` 后，其余提及一律保留为文本。
    """
    segments: list[Any] = []
    cursor = 0
    pos = 0
    mentions = 0
    while mentions < max_mentions:
        at = text.find("@", pos)
        if at < 0:
            break
        target: tuple[int, int] | None = None
        match = _OUTBOUND_AT_QQ_PATTERN.match(text, at)
        if match:
            target = (int(match.group(1)), match.end())
        elif resolve_mention is not None:
            resolved = resolve_mention(text[at + 1 :])
            if resolved is not None:
                target = (resolved[0], at + 1 + resolved[1])
        if target is None:
            pos = at + 1
            continue
        qq, end = target
        if at > cursor:
            segments.append(MessageSegment.text(text[cursor:at]))
        segments.append(MessageSegment.at(qq))
        mentions += 1
        cursor = pos = end
    if cursor < len(text):
        segments.append(MessageSegment.text(text[cursor:]))
    return segments or [MessageSegment.text(text)]


def make_mention_resolver(
    snapshot: IdentitySnapshot,
    *,
    scope_key: str,
    bot_qq: str | int | None = None,
    cooldown_seconds: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> Callable[[str], tuple[int, int] | None]:
    """构建「@名字」解析器：输入 @ 后的文本，返回 ``(qq, 消耗字符数)``。

    在身份快照的已知名字（``IdentitySnapshot.mentionable_names``：标准身份、
    别名、观察名片）上做最长匹配；命中已知名字后不再向更短名字回退——歧义、
    艾特 bot 自身、冷却窗内重复艾特同一人都使整段提及保留为文本。at-all 在
    结构上不可达：本解析器只产出快照内的 int QQ。纯数字与 ``QQ<数字>`` 形态的
    名字不参与解析（数字通道由扫描器的 @QQ 正则独占，防幻觉长号）。

    冷却只读不提交：命中冷却窗时降级为文本，但写账由发送侧
    ``commit_mentions`` 在确认送达后执行——发送失败不消耗冷却名额。
    """
    cooldown = _MENTION_COOLDOWN_SECONDS if cooldown_seconds is None else float(cooldown_seconds)
    names = {
        name
        for name in snapshot.mentionable_names()
        if len(name) <= _MAX_MENTION_NAME_LENGTH
        and not name.isdigit()
        and not (name.startswith("QQ") and name[2:].isdigit())
    }
    lengths = sorted({len(name) for name in names}, reverse=True)
    bot_key = str(bot_qq or "")

    def resolve(text_after_at: str) -> tuple[int, int] | None:
        if not text_after_at:
            return None
        for length in lengths:
            if length > len(text_after_at):
                continue
            candidate = text_after_at[:length]
            if candidate not in names:
                continue
            try:
                qqs = snapshot.candidates(candidate)
                if not qqs or snapshot.ambiguous_query(candidate):
                    return None
                qq = snapshot.primary_qq(qqs)
                if not qq:
                    return None
            except Exception:
                logger.warning("出站提及解析失败：%r", candidate, exc_info=True)
                return None
            if bot_key and qq == bot_key:
                return None
            try:
                qq_int = int(qq)
            except (TypeError, ValueError):
                return None
            if cooldown > 0:
                last = _LAST_MENTION_AT.get((scope_key, qq_int))
                if last is not None and clock() - last < cooldown:
                    logger.debug(
                        "艾特冷却窗内降级为文本：name=%r qq=%s scope=%s",
                        candidate, qq_int, scope_key,
                    )
                    return None
            return (qq_int, length)
        return None

    return resolve


def reset_mention_cooldowns() -> None:
    """测试隔离用：清空艾特冷却表。"""
    _LAST_MENTION_AT.clear()


def mention_cooldown_seconds(svc: Any) -> float:
    """读取 mention_cooldown_seconds；svc 为测试桩时回落默认值。"""
    try:
        return float(
            getattr(svc.config.runtime, "mention_cooldown_seconds", _MENTION_COOLDOWN_SECONDS)
        )
    except (AttributeError, TypeError, ValueError):
        return _MENTION_COOLDOWN_SECONDS


def _normalize_reply_id(reply_to_message_id: Any) -> int | None:
    """把 OneBot message_id 归一化为 int；非法值按无引用处理。"""
    if reply_to_message_id is None:
        return None
    if isinstance(reply_to_message_id, int):
        return reply_to_message_id
    try:
        return int(str(reply_to_message_id).strip())
    except (TypeError, ValueError):
        logger.warning("引用消息 id 非法，按无引用发送：%r", reply_to_message_id)
        return None


async def send_with_reply_fallback(
    send: Callable[[Any], Awaitable[Any]],
    message: OneBotMessage,
    *,
    reply_to_message_id: Any,
    Message: type[OneBotMessage],
    MessageSegment: type[OneBotMessageSegment],
    check_current: Callable[[], None] | None = None,
) -> Any:
    """带引用段发送：协议端显式拒绝（ActionFailed）时去段重发，正文必达。

    超时等传输层异常不重试（消息可能已发出，重发会导致重复），沿用
    DeliverySink 对超时的既有 UNKNOWN 语义。
    """
    reply_id = _normalize_reply_id(reply_to_message_id)
    if reply_id is None:
        return await send(message)
    quoted = Message([MessageSegment.reply(reply_id), *message])
    try:
        return await send(quoted)
    except ActionFailed:
        logger.warning("引用段发送被协议端拒绝，去引用重发正文", exc_info=True)
        if check_current is not None:
            check_current()
        return await send(message)


def build_llm_reply_message(
    result: dict[str, Any],
    Message: type[OneBotMessage],
    MessageSegment: type[OneBotMessageSegment],
    *,
    resolve_mention: Callable[[str], tuple[int, int] | None] | None = None,
) -> OneBotMessage:
    """把 ``generate_reply`` 的结果转为可发送内容，恒为 Message。

    无图也返回单 text 段的 Message：裸 str 直调 bot.send_* API 时会被服务端
    按 CQ 码解析（matcher.send 才会安全包装 str），恒返回 Message 让直发与
    matcher 路径的传输语义一致（array 段格式）。
    """
    segments = split_outbound_mentions(
        str(result["reply"]), Message, MessageSegment, resolve_mention=resolve_mention
    )
    segments.extend(
        MessageSegment.image(f"base64://{b64}") for b64 in result.get("images") or []
    )
    return Message(segments)


# 同 scope 相邻发送开始时间的最小间隔（§6.2）：进程内节流表。
_LAST_SEND_AT: dict[str, float] = {}
_SEND_LOCKS: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()


def _scope_send_lock(scope_key: str) -> asyncio.Lock:
    lock = _SEND_LOCKS.get(scope_key)
    if lock is None:
        lock = _SEND_LOCKS[scope_key] = asyncio.Lock()
    return lock


async def _wait_for_send(scope_key: str, interval_ms: int) -> None:
    last = _LAST_SEND_AT.get(scope_key)
    if last is not None and interval_ms > 0:
        wait = interval_ms / 1000 - (time.monotonic() - last)
        if wait > 0:
            await asyncio.sleep(wait)

_DEFAULT_INTERVAL_MS = 800


def reply_interval_ms(svc: Any) -> int:
    """读取 reply_send_interval_ms；svc 为测试桩时回落默认值。"""
    try:
        return int(getattr(svc.config.runtime, "reply_send_interval_ms", _DEFAULT_INTERVAL_MS))
    except (AttributeError, TypeError, ValueError):
        return _DEFAULT_INTERVAL_MS


async def send_final_reply(
    svc, result: dict[str, Any], *, scope_key: str, send, message,
    Message, MessageSegment, reply_to_message_id: Any = None,
) -> Any:
    """Serialize the final single send with Turn batches in the same scope."""
    fence = result.get("delivery_fence")

    def check_current() -> None:
        if fence is not None:
            svc.assert_reply_current(fence)

    async with _scope_send_lock(scope_key):
        await _wait_for_send(scope_key, reply_interval_ms(svc))
        try:
            check_current()
            _LAST_SEND_AT[scope_key] = time.monotonic()
            return await send_with_reply_fallback(
                send, message, reply_to_message_id=reply_to_message_id,
                Message=Message, MessageSegment=MessageSegment, check_current=check_current,
            )
        except SessionInvalidated:
            return None


def build_sticker_message(
    raw_bytes: bytes,
    Message: type[OneBotMessage],
    MessageSegment: type[OneBotMessageSegment],
) -> OneBotMessage:
    """构造独立表情气泡消息段（OneBot v11 sub_type=1 / subType=1 兼容双写）。"""
    b64 = base64.b64encode(raw_bytes).decode("ascii")
    return Message(
        [
            MessageSegment(
                "image",
                {
                    "file": f"base64://{b64}",
                    "sub_type": 1,
                    "subType": 1,
                    "summary": "[动画表情]",
                },
            )
        ]
    )


async def send_outbound_stickers(
    svc,
    result: dict[str, Any],
    *,
    scope_key: str,
    send: Callable[[Any], Awaitable[Any]],
    Message: type[OneBotMessage],
    MessageSegment: type[OneBotMessageSegment],
    reply_to_message_id: Any = None,
    has_text_reply: bool = True,
) -> list[str]:
    """独立发送本轮预留的表情气泡，拿到可信 message_id 后执行第二阶段 Commit。"""
    stickers = result.get("stickers") or []
    if not stickers:
        return []
    fence = result.get("delivery_fence")
    sticker_svc = getattr(svc, "sticker_service", None)

    def check_current() -> None:
        if fence is not None:
            svc.assert_reply_current(fence)

    sent_ids: list[str] = []
    async with _scope_send_lock(scope_key):
        for idx, outbound in enumerate(stickers):
            raw_bytes = getattr(outbound, "raw_bytes", b"")
            if not raw_bytes:
                continue
            await _wait_for_send(scope_key, reply_interval_ms(svc))
            try:
                check_current()
                _LAST_SEND_AT[scope_key] = time.monotonic()
                msg = build_sticker_message(raw_bytes, Message, MessageSegment)
                quote_id = reply_to_message_id if (not has_text_reply and idx == 0) else None
                resp = await send_with_reply_fallback(
                    send,
                    msg,
                    reply_to_message_id=quote_id,
                    Message=Message,
                    MessageSegment=MessageSegment,
                    check_current=check_current,
                )
            except SessionInvalidated:
                return sent_ids
            except Exception:
                logger.warning(
                    "stickers: 独立表情气泡发送失败 scope=%s label=%s",
                    scope_key,
                    getattr(outbound, "display_label", ""),
                    exc_info=True,
                )
                continue
            sent_msg_id = (
                str(resp.get("message_id", "") or "").strip() if isinstance(resp, dict) else ""
            )
            if sent_msg_id:
                sent_ids.append(sent_msg_id)
                if sticker_svc is not None:
                    sticker_svc.commit_outbound_delivery(outbound)
    return sent_ids


def reset_delivery_throttle() -> None:
    """测试隔离用：清空节流表。"""
    _LAST_SEND_AT.clear()


_RATE_LIMIT_NOTICE_COOLDOWN_SECONDS = 30.0
_RATE_LIMIT_NOTICE_MAX_KEYS = 4096
_LAST_RATE_LIMIT_NOTICE_AT: dict[tuple[str, str], float] = {}


def _prune_rate_limit_notice_cooldowns(now: float, cooldown_seconds: float) -> None:
    if len(_LAST_RATE_LIMIT_NOTICE_AT) <= _RATE_LIMIT_NOTICE_MAX_KEYS:
        return
    for key, ts in list(_LAST_RATE_LIMIT_NOTICE_AT.items()):
        if now - ts >= cooldown_seconds:
            del _LAST_RATE_LIMIT_NOTICE_AT[key]
    while len(_LAST_RATE_LIMIT_NOTICE_AT) > _RATE_LIMIT_NOTICE_MAX_KEYS:
        oldest = min(_LAST_RATE_LIMIT_NOTICE_AT, key=lambda k: _LAST_RATE_LIMIT_NOTICE_AT[k])
        del _LAST_RATE_LIMIT_NOTICE_AT[oldest]


def reset_rate_limit_notice_cooldowns() -> None:
    """测试隔离用：清空显式 LLM 限流提示冷却表。"""
    _LAST_RATE_LIMIT_NOTICE_AT.clear()


def check_llm_chat_rate_limit(
    limiter: Any,
    user_id: int | str,
    *,
    group_id: int | str | None = None,
) -> RateLimitDecision:
    """检查显式 LLM 限流并返回结构化决策；兼容仅实现 allow() 的测试替身。"""
    check_fn = getattr(limiter, "check_and_allow", None)
    if callable(check_fn):
        return check_fn("llm_chat", user_id, group_id=group_id)
    allowed = bool(limiter.allow("llm_chat", user_id, group_id=group_id))
    return RateLimitDecision(allowed=allowed, reason="" if allowed else "rate_limited")


def format_llm_rate_limit_notice(decision: RateLimitDecision, *, chat_type: str) -> str:
    wait_s = math.ceil(decision.retry_after_seconds) if decision.retry_after_seconds > 0 else 0
    if decision.reason == "global_limit":
        prefix = "当前群内提问太密集啦" if chat_type == "group" else "当前提问太密集啦"
    else:
        prefix = "提问太频繁啦"
    if wait_s > 0:
        return f"{prefix}，稍等约 {wait_s} 秒再试吧。"
    return f"{prefix}，稍等片刻再试吧。"


async def notify_llm_chat_rate_limited(
    decision: RateLimitDecision,
    *,
    chat_type: str,
    scope_key: str,
    group_id: int | str | None,
    user_id: int | str,
    incoming_message_id: str,
    incoming_preview: str,
    trigger_source: str,
    source: str,
    send: Callable[[Any], Awaitable[Any]],
    Message: type[OneBotMessage],
    MessageSegment: type[OneBotMessageSegment],
    reply_to_message_id: Any = None,
    interval_ms: int = _DEFAULT_INTERVAL_MS,
    cooldown_seconds: float = _RATE_LIMIT_NOTICE_COOLDOWN_SECONDS,
    clock: Callable[[], float] = time.monotonic,
) -> bool:
    """显式 LLM 命中限流时的可观测性记录与带冷却轻量提示。"""
    reason = decision.reason or "rate_limited"
    logger.warning(
        "llm_chat rate limited: chat_type=%s scope=%s user_id=%s incoming_message_id=%s "
        "reason=%s global=%d/%d user=%d/%d window=%ds retry_after=%.1fs",
        chat_type,
        scope_key,
        user_id,
        incoming_message_id,
        reason,
        decision.global_used,
        decision.global_limit,
        decision.user_used,
        decision.user_limit,
        decision.window_seconds,
        decision.retry_after_seconds,
    )
    reason_code = (
        f"llm_chat.rate_limited.{decision.reason}"
        if decision.reason and decision.reason != "rate_limited"
        else "llm_chat.rate_limited"
    )
    reason_detail = (
        f"显式 LLM 触发（{trigger_source}）命中限流：{reason}"
        f"（global={decision.global_used}/{decision.global_limit}, "
        f"user={decision.user_used}/{decision.user_limit}, "
        f"window={decision.window_seconds}s）"
    )
    with bot_action_trace(
        trigger_kind="explicit_llm",
        reason_code=reason_code,
        reason_detail=reason_detail,
        rule_name="llm_chat",
        chat_type=chat_type,
        group_id=group_id,
        user_id=user_id,
        incoming_message_id=incoming_message_id,
        incoming_preview=incoming_preview,
        llm_used=False,
        source=source,
    ):
        log_bot_action_trace(
            api="rate_limit",
            data={
                "group_id": group_id,
                "user_id": user_id,
                "message_type": chat_type,
            },
            outcome="rate_limited",
        )

    cooldown_target = "__global__" if decision.reason == "global_limit" else str(user_id)
    cooldown_key = (scope_key, cooldown_target)
    now = clock()
    last = _LAST_RATE_LIMIT_NOTICE_AT.get(cooldown_key)
    if cooldown_seconds > 0 and last is not None and now - last < cooldown_seconds:
        return False
    if cooldown_seconds > 0:
        _LAST_RATE_LIMIT_NOTICE_AT[cooldown_key] = now
        _prune_rate_limit_notice_cooldowns(now, cooldown_seconds)

    notice_text = format_llm_rate_limit_notice(decision, chat_type=chat_type)
    notice_message = Message([MessageSegment.text(notice_text)])
    try:
        async with _scope_send_lock(scope_key):
            await _wait_for_send(scope_key, max(0, int(interval_ms)))
            _LAST_SEND_AT[scope_key] = time.monotonic()
            with bot_action_trace(
                trigger_kind="explicit_llm",
                reason_code="llm_chat.rate_limit_notice",
                reason_detail=reason_detail,
                rule_name="llm_chat",
                chat_type=chat_type,
                group_id=group_id,
                user_id=user_id,
                incoming_message_id=incoming_message_id,
                incoming_preview=incoming_preview,
                reply_preview=notice_text,
                llm_used=False,
                source=source,
            ):
                await send_with_reply_fallback(
                    send,
                    notice_message,
                    reply_to_message_id=reply_to_message_id,
                    Message=Message,
                    MessageSegment=MessageSegment,
                )
    except Exception:
        logger.warning("llm_chat 限流提示发送失败 scope=%s", scope_key, exc_info=True)
        return False
    return True


class OneBotDeliverySink:
    """生产 DeliverySink（§5.1/§6.2）。

    ``send`` 是适配层注入的单条文本发送协程（matcher.send 或
    bot.send_group_msg/send_private_msg 的薄包装），回执分类：

    - dict 且含可信 ``message_id`` → ``sent``；
    - 响应缺 message_id / 超时类异常 → ``unknown``（不自动重发）；
    - 其余显式失败 → ``failed``。

    正文经 ``MessageSegment.text`` 构造，不进 CQ 解析器。相邻发送按
    ``reply_send_interval_ms`` 节流，不并发发送同一 scope 的片段。
    """

    def __init__(
        self,
        send: Callable[[str], Awaitable[Any]] | None = None,
        *,
        scope_key: str,
        interval_ms: int = 800,
        send_chunk: Callable[[str, bool, Callable[[], None] | None], Awaitable[Any]] | None = None,
    ) -> None:
        if send_chunk is None:
            assert send is not None

            async def send_chunk(text, first, check_current):
                return await send(text)

        self._send_chunk = send_chunk
        self._scope_key = scope_key
        self._interval_ms = max(0, int(interval_ms))
        self.sent_texts: list[str] = []

    @asynccontextmanager
    async def turn_batch(self, check_current: Callable[[], None] | None = None):
        async with _scope_send_lock(self._scope_key):
            first = True

            async def send(delivery_id: str, payload: dict[str, Any]) -> DeliveryReceipt:
                nonlocal first
                await _wait_for_send(self._scope_key, self._interval_ms)
                if check_current is not None:
                    check_current()
                _LAST_SEND_AT[self._scope_key] = time.monotonic()
                receipt = await self._deliver(str(payload.get("text", "")), first, check_current)
                first = False
                return receipt

            yield send

    async def __call__(self, delivery_id: str, payload: dict[str, Any]) -> DeliveryReceipt:
        async with self.turn_batch() as send:
            return await send(delivery_id, payload)

    async def _deliver(
        self, text: str, first: bool, check_current: Callable[[], None] | None,
    ) -> DeliveryReceipt:
        try:
            resp = await self._send_chunk(text, first, check_current)
        except (asyncio.CancelledError, SessionInvalidated):
            raise
        except Exception as exc:
            lowered = str(exc).lower()
            if "timeout" in lowered or "timed out" in lowered:
                return DeliveryReceipt(status=DeliveryStatus.UNKNOWN, error_code=type(exc).__name__)
            return DeliveryReceipt(status=DeliveryStatus.FAILED, error_code=type(exc).__name__)
        message_id = ""
        if isinstance(resp, dict):
            message_id = str(resp.get("message_id", "") or "").strip()
        if message_id:
            # Only a trusted message id confirms a visible delivery.  An
            # otherwise successful transport response without one is unknown
            # and must not feed cooldowns, previews, or delivery statistics.
            self.sent_texts.append(text)
            return DeliveryReceipt(status=DeliveryStatus.SENT, message_id=message_id)
        return DeliveryReceipt(status=DeliveryStatus.UNKNOWN, error_code="missing_message_id")


def text_only_message(
    text: str,
    Message: type[OneBotMessage],
    MessageSegment: type[OneBotMessageSegment],
    *,
    resolve_mention: Callable[[str], tuple[int, int] | None] | None = None,
) -> OneBotMessage:
    """纯文本 Message（§6.2）：分段正文不经 CQ 解析器。

    正文中的提及标记在此出口切分为真实 at 段（分段交付与
    定时/唤醒等全部 sink 路径共用本出口）。
    """
    return Message(
        split_outbound_mentions(text, Message, MessageSegment, resolve_mention=resolve_mention)
    )


def make_matcher_sink(
    matcher,
    Message,
    MessageSegment,
    *,
    scope_key: str,
    interval_ms: int,
    reply_to_message_id: Any = None,
    resolve_mention: Callable[[str], tuple[int, int] | None] | None = None,
    cooldown_seconds: float | None = None,
) -> OneBotDeliverySink:
    reply_id = _normalize_reply_id(reply_to_message_id)

    async def _send(text: str, first: bool, check_current):
        message = text_only_message(text, Message, MessageSegment, resolve_mention=resolve_mention)
        resp = await send_with_reply_fallback(
            matcher.send, message,
            reply_to_message_id=reply_id if first else None,
            Message=Message, MessageSegment=MessageSegment, check_current=check_current,
        )
        if (
            resolve_mention is not None
            and isinstance(resp, dict)
            and str(resp.get("message_id", "") or "").strip()
        ):
            commit_mentions(scope_key, message, cooldown_seconds=cooldown_seconds)
        return resp

    return OneBotDeliverySink(scope_key=scope_key, interval_ms=interval_ms,
                              send_chunk=_send)


def make_group_bot_sink(
    bot,
    Message,
    MessageSegment,
    *,
    group_id: int | str,
    interval_ms: int,
    reply_to_message_id: Any = None,
    resolve_mention: Callable[[str], tuple[int, int] | None] | None = None,
    cooldown_seconds: float | None = None,
) -> OneBotDeliverySink:
    reply_id = _normalize_reply_id(reply_to_message_id)

    async def _send_message(message) -> Any:
        return await bot.send_group_msg(group_id=int(group_id), message=message)

    async def _send(text: str, first: bool, check_current):
        message = text_only_message(text, Message, MessageSegment, resolve_mention=resolve_mention)
        resp = await send_with_reply_fallback(
            _send_message, message,
            reply_to_message_id=reply_id if first else None,
            Message=Message, MessageSegment=MessageSegment, check_current=check_current,
        )
        if (
            resolve_mention is not None
            and isinstance(resp, dict)
            and str(resp.get("message_id", "") or "").strip()
        ):
            commit_mentions(
                str(group_id), message, cooldown_seconds=cooldown_seconds
            )
        return resp

    return OneBotDeliverySink(scope_key=str(group_id), interval_ms=interval_ms,
                              send_chunk=_send)


def make_private_bot_sink(
    bot, Message, MessageSegment, *, user_id: int | str, interval_ms: int
) -> OneBotDeliverySink:
    async def _send(text: str):
        return await bot.send_private_msg(
            user_id=int(user_id),
            message=text_only_message(text, Message, MessageSegment),
        )

    return OneBotDeliverySink(_send, scope_key=f"private:{user_id}", interval_ms=interval_ms)


def record_final_receipt(svc, result: dict[str, Any], sent_msg_id: str) -> None:
    """关闭开关模式下的最终单发回执：新链路用确切 row_id 回填兼容列（§4.1）。"""
    import logging as _logging

    row_id = result.get("assistant_row_id") or result.get("agent_turn_row_id")
    if row_id and sent_msg_id:
        try:
            svc.store.set_first_chunk_message_id(int(row_id), sent_msg_id)
            return
        except Exception:
            _logging.getLogger(__name__).warning(
                "final receipt backfill failed for row %s", row_id, exc_info=True
            )
            return
    if sent_msg_id and "delivery_fence" not in result:
        scope_key = str(result.get("scope_key", "")) or None
        if scope_key:
            svc.store.update_last_assistant_message_id(scope_key, sent_msg_id)
