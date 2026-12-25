from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
import logging
import re
from typing import Any
import unicodedata

from quickquip.adapters.nonebot.command_parts._chat_utils import _is_private_chat
from quickquip.app.message_pipeline import rate_limiter, rule_switch, stats_tracker
from quickquip.common.event_utils import is_admin as _is_admin

logger = logging.getLogger(__name__)

EMOJI_PIN_RULE_NAME = "emoji_pin"
MAX_EMOJI_ID = 0x10FFFF
INT32_MIN = -(2**31)
INT32_MAX = 2**31 - 1

_UNSIGNED_INT_RE = re.compile(r"^[0-9]+$")
_SIGNED_INT_RE = re.compile(r"^-?[0-9]+$")
_VARIATION_SELECTORS = frozenset({"\ufe0e", "\ufe0f"})
_GENDER_MODIFIERS = frozenset({"\u2640", "\u2642"})
_DIRECTION_RIGHT_MODIFIER = "\u27a1"
_SKIN_TONE_MIN = 0x1F3FB
_SKIN_TONE_MAX = 0x1F3FF
_INVISIBLE_PADDING_CHARS = "\u200b\ufeff"

# 单码点基础 Unicode Emoji 区间（>= U+2000，避开 ASCII 与 Latin-1 字符
# 以防 1-3 位码点与 QQ 系统小黄脸 ID 碰撞）。
_UNICODE_EMOJI_RANGES: tuple[tuple[int, int], ...] = (
    (0x203C, 0x203C),  # ‼️
    (0x2049, 0x2049),  # ⁉️
    (0x2122, 0x2122),  # ™️
    (0x2139, 0x2139),  # ℹ️
    (0x2194, 0x2199),  # ↔️..↙️
    (0x21A9, 0x21AA),  # ↩️, ↪️
    (0x231A, 0x231B),  # ⌚, ⌛
    (0x2328, 0x2328),  # ⌨️
    (0x23CF, 0x23CF),  # ⏏️
    (0x23E9, 0x23F3),  # ⏩..⏳
    (0x23F8, 0x23FA),  # ⏸️..⏺️
    (0x24C2, 0x24C2),  # Ⓜ️
    (0x25AA, 0x25AB),  # ▪️, ▫️
    (0x25B6, 0x25B6),  # ▶️
    (0x25C0, 0x25C0),  # ◀️
    (0x25FB, 0x25FE),  # ◻️..◾
    (0x2600, 0x27BF),  # Misc Symbols & Dingbats
    (0x2934, 0x2935),  # ⤴️, ⤵️
    (0x2B05, 0x2B07),  # ⬅️, ⬆️, ⬇️
    (0x2B1B, 0x2B1C),  # ⬛, ⬜
    (0x2B50, 0x2B50),  # ⭐
    (0x2B55, 0x2B55),  # ⭕
    (0x3030, 0x3030),  # 〰️
    (0x303D, 0x303D),  # 〽️
    (0x3297, 0x3297),  # ㊗️
    (0x3299, 0x3299),  # ㊙️
    (0x1F004, 0x1F004),  # 🀄
    (0x1F0CF, 0x1F0CF),  # 🃏
    (0x1F170, 0x1F171),  # 🅰️, 🅱️
    (0x1F17E, 0x1F17F),  # 🅾️, 🅿️
    (0x1F18E, 0x1F18E),  # 🆎
    (0x1F191, 0x1F19A),  # 🆑..🆚
    (0x1F201, 0x1F202),  # 🈁, 🈂️
    (0x1F21A, 0x1F21A),  # 🈚
    (0x1F22F, 0x1F22F),  # 🈯
    (0x1F232, 0x1F23A),  # 🈲..🈺
    (0x1F250, 0x1F251),  # 🉐, 🉑
    (0x1F300, 0x1F3FA),  # Misc Symbols and Pictographs (before skin-tone modifiers)
    (0x1F400, 0x1F6FF),  # Pictographs, Emoticons, Ornamental, Transport
    (0x1F7E0, 0x1F7EB),  # Colored circles & squares
    (0x1F7F0, 0x1F7F0),  # Heavy equals sign
    (0x1F900, 0x1F9FF),  # Supplemental Symbols and Pictographs
    (0x1FA70, 0x1FAFF),  # Symbols and Pictographs Extended-A
)


@dataclass(frozen=True, slots=True)
class PinParseResult:
    emoji_id: str | None = None
    set_like: bool = True
    error: str | None = None
    ignored: bool = False


def is_supported_unicode_emoji(codepoint: int) -> bool:
    """判断单个 Unicode 码点是否属于受支持的基础 Emoji 区间且已分配。"""
    if codepoint < 0x2000 or codepoint > MAX_EMOJI_ID:
        return False
    for low, high in _UNICODE_EMOJI_RANGES:
        if low <= codepoint <= high:
            return unicodedata.category(chr(codepoint)) != "Cn"
    return False


def _is_composite_emoji_codepoint(codepoint: int) -> bool:
    return (
        codepoint == 0x200D  # ZWJ
        or codepoint == 0x20E3  # Combining Enclosing Keycap
        or 0x1F3FB <= codepoint <= 0x1F3FF  # Skin-tone modifiers
        or 0x1F1E6 <= codepoint <= 0x1F1FF  # Regional indicator symbols
        or 0xE0020 <= codepoint <= 0xE007F  # Tag characters
    )


def _normalize_segments(message: Any) -> list[tuple[str, dict[str, Any]]]:
    if message is None:
        return []
    if isinstance(message, str) or not isinstance(message, Iterable):
        return [("text", {"text": str(message)})]

    result: list[tuple[str, dict[str, Any]]] = []
    for seg in message:
        if isinstance(seg, str):
            result.append(("text", {"text": seg}))
            continue
        if isinstance(seg, dict):
            seg_type = str(seg.get("type", "") or "")
            raw_data = seg.get("data")
            data = raw_data if isinstance(raw_data, dict) else {}
        else:
            seg_type = str(getattr(seg, "type", "") or "")
            raw_data = getattr(seg, "data", None)
            data = raw_data if isinstance(raw_data, dict) else {}
        result.append((seg_type, data))
    return result


def _strip_command_prefix_from_segments(
    message: Any,
    command_name: str,
) -> tuple[list[tuple[str, dict[str, Any]]], bool]:
    """从首个非空 text 段剥离命令前缀，并校验 ASCII 词边界。

    若命令名后紧贴 ASCII 字母/数字/下划线且无空白分隔（如 `/ping` 命中 `pin`），
    返回 ``ignored=True``，避免误拦截其他斜杠词。
    """
    segments = _normalize_segments(message)
    prefixes = (f"/{command_name}", f"!{command_name}", command_name)
    out: list[tuple[str, dict[str, Any]]] = []
    stripped_command = False

    for seg_type, data in segments:
        if stripped_command:
            out.append((seg_type, data))
            continue
        if seg_type != "text":
            stripped_command = True
            out.append((seg_type, data))
            continue

        raw_text = str(data.get("text", "") or "")
        leading_stripped = raw_text.lstrip()
        if not leading_stripped:
            continue

        stripped_command = True
        matched_prefix = next(
            (prefix for prefix in prefixes if leading_stripped.startswith(prefix)),
            None,
        )
        if matched_prefix is None:
            out.append((seg_type, {"text": leading_stripped}))
            continue

        rest = leading_stripped[len(matched_prefix) :]
        if rest and rest[0].isascii() and (rest[0].isalnum() or rest[0] == "_"):
            return [], True
        if rest:
            out.append(("text", {"text": rest}))

    return out, False


def _parse_face_id(raw_id: Any) -> str | None:
    if isinstance(raw_id, bool) or raw_id is None:
        return None
    if isinstance(raw_id, int):
        if 0 <= raw_id <= MAX_EMOJI_ID:
            return str(raw_id)
        return None
    if isinstance(raw_id, str):
        text = raw_id.strip()
        if len(text) > 16 or not _UNSIGNED_INT_RE.fullmatch(text):
            return None
        value = int(text)
        if 0 <= value <= MAX_EMOJI_ID:
            return str(value)
    return None


def _is_skin_tone_modifier(ch: str) -> bool:
    cp = ord(ch)
    return _SKIN_TONE_MIN <= cp <= _SKIN_TONE_MAX


def _strip_emoji_padding(text: str) -> str:
    """剔除首尾常规空白与复制粘贴常见的零宽空白（U+200B / U+FEFF）。"""
    prev = None
    cur = text
    while cur != prev:
        prev = cur
        cur = cur.strip().strip(_INVISIBLE_PADDING_CHARS)
    return cur


def _consume_single_modified_emoji(text: str, start: int) -> int | None:
    """从 ``start`` 起消费单个合法基础 Emoji 及其纯外观修饰层，返回结束下标。

    按 UTS #51 顺序仅允许剥离不改变核心语义的外观修饰：
    - 变体选择符（U+FE0E / U+FE0F）
    - 单次肤色修饰符（U+1F3FB..U+1F3FF）
    - 性别 ZWJ 修饰（U+200D + U+2640/U+2642 + 可选 VS）
    - 向右朝向 ZWJ 修饰（U+200D + U+27A1 + 可选 VS）
    """
    length = len(text)
    if start >= length:
        return None
    base_cp = ord(text[start])
    if not is_supported_unicode_emoji(base_cp):
        return None

    idx = start + 1
    has_vs_before_skin = False
    if idx < length and text[idx] in _VARIATION_SELECTORS:
        has_vs_before_skin = True
        idx += 1

    if idx < length and _is_skin_tone_modifier(text[idx]):
        idx += 1
        if not has_vs_before_skin and idx < length and text[idx] in _VARIATION_SELECTORS:
            idx += 1

    if (
        base_cp not in (0x2640, 0x2642)
        and idx + 1 < length
        and text[idx] == "\u200d"
        and text[idx + 1] in _GENDER_MODIFIERS
    ):
        idx += 2
        if idx < length and text[idx] in _VARIATION_SELECTORS:
            idx += 1

    if (
        base_cp != 0x27A1
        and idx + 1 < length
        and text[idx] == "\u200d"
        and text[idx + 1] == _DIRECTION_RIGHT_MODIFIER
    ):
        idx += 2
        if idx < length and text[idx] in _VARIATION_SELECTORS:
            idx += 1

    return idx


def _looks_like_multiple_emojis(text: str) -> bool:
    """判断文本是否由多个合法单个 Emoji（含纯外观修饰）组成。"""
    count = 0
    idx = 0
    length = len(text)
    while idx < length:
        ch = text[idx]
        if ch.isspace() or ch in _INVISIBLE_PADDING_CHARS:
            idx += 1
            continue
        next_idx = _consume_single_modified_emoji(text, idx)
        if next_idx is None:
            return False
        count += 1
        idx = next_idx
    return count >= 2


def _parse_unicode_emoji_text(text: str, *, set_like: bool) -> PinParseResult:
    if _consume_single_modified_emoji(text, 0) == len(text):
        return PinParseResult(emoji_id=str(ord(text[0])), set_like=set_like)

    if _looks_like_multiple_emojis(text):
        return PinParseResult(error="一次只能指定一个表情")

    stripped = text[:-1] if len(text) >= 2 and text[-1] in _VARIATION_SELECTORS else text
    if len(stripped) == 1:
        if _is_composite_emoji_codepoint(ord(stripped[0])):
            return PinParseResult(error="暂不支持组合表情，请输入单个系统表情或基础 Emoji")
        return PinParseResult(error="暂不支持该字符，请输入 QQ 系统小黄脸或单个 Unicode Emoji")

    if any(_is_composite_emoji_codepoint(ord(ch)) for ch in text) or any(
        ch in _VARIATION_SELECTORS for ch in stripped
    ):
        return PinParseResult(error="暂不支持组合表情，请输入单个系统表情或基础 Emoji")

    return PinParseResult(error="暂不支持该字符，请输入 QQ 系统小黄脸或单个 Unicode Emoji")


def parse_pin_emoji(message: Any, command_name: str = "pin") -> PinParseResult:
    """解析 `/pin <表情>` 或 `/unpin <表情>` 的消息段参数。"""
    set_like = command_name != "unpin"
    segments, ignored = _strip_command_prefix_from_segments(message, command_name)
    if ignored:
        return PinParseResult(ignored=True)

    faces: list[str] = []
    text_parts: list[str] = []
    for seg_type, data in segments:
        if seg_type == "text":
            text_parts.append(str(data.get("text", "") or ""))
        elif seg_type == "face":
            face_id = _parse_face_id(data.get("id"))
            if face_id is None:
                return PinParseResult(error="无法识别该系统表情")
            faces.append(face_id)
        else:
            return PinParseResult(
                error="暂不支持该类型的表情，请输入 QQ 系统小黄脸或单个 Unicode Emoji"
            )

    text = _strip_emoji_padding("".join(text_parts))
    if len(faces) > 1 or (faces and text):
        return PinParseResult(error="一次只能指定一个表情")

    if len(faces) == 1:
        return PinParseResult(emoji_id=faces[0], set_like=set_like)

    if not text:
        usage = (
            "用法：引用消息后发送 /unpin <表情>"
            if command_name == "unpin"
            else "用法：引用消息后发送 /pin <表情>（取消用 /unpin <表情>）"
        )
        return PinParseResult(error=usage)

    return _parse_unicode_emoji_text(text, set_like=set_like)


def parse_pinid_args(message: Any) -> PinParseResult:
    """解析管理员命令 `/pinid [off] <数字ID>`。"""
    segments, ignored = _strip_command_prefix_from_segments(message, "pinid")
    if ignored:
        return PinParseResult(ignored=True)

    text_parts: list[str] = []
    for seg_type, data in segments:
        if seg_type != "text":
            return PinParseResult(error="用法：引用消息后发送 /pinid [off] <数字ID>")
        text_parts.append(str(data.get("text", "") or ""))

    tokens = "".join(text_parts).split()
    if len(tokens) == 1:
        set_like, raw_id = True, tokens[0]
    elif len(tokens) == 2 and tokens[0].lower() == "off":
        set_like, raw_id = False, tokens[1]
    else:
        return PinParseResult(error="用法：引用消息后发送 /pinid [off] <数字ID>")

    if len(raw_id) > 16 or not _UNSIGNED_INT_RE.fullmatch(raw_id):
        return PinParseResult(error=f"无效的表情 ID，须为 0~{MAX_EMOJI_ID} 的整数")
    value = int(raw_id)
    if value > MAX_EMOJI_ID:
        return PinParseResult(error=f"无效的表情 ID，须为 0~{MAX_EMOJI_ID} 的整数")
    return PinParseResult(emoji_id=str(value), set_like=set_like)


def extract_reply_message_id(event: Any) -> tuple[int | None, str | None]:
    """提取并校验引用消息的非零 signed int32 ``message_id``。"""
    reply = getattr(event, "reply", None)
    if reply is None:
        return None, None

    raw_mid = (
        reply.get("message_id")
        if isinstance(reply, dict)
        else getattr(reply, "message_id", None)
    )
    if raw_mid is None or isinstance(raw_mid, bool):
        return None, "无法获取被引用消息的有效 ID"

    mid: int
    if isinstance(raw_mid, int):
        mid = raw_mid
    elif isinstance(raw_mid, str):
        text = raw_mid.strip()
        if len(text) > 16 or not _SIGNED_INT_RE.fullmatch(text):
            return None, "无法获取被引用消息的有效 ID"
        mid = int(text)
    else:
        return None, "无法获取被引用消息的有效 ID"

    if mid == 0 or mid < INT32_MIN or mid > INT32_MAX:
        return None, "无法获取被引用消息的有效 ID"
    return mid, None


def _make_command_boundary_rule(command_name: str):
    """在 NoneBot 匹配阶段校验命令词边界，避免 `/ping` 命中 `/pin` 后被 `block=True` 截断。"""

    def _check_boundary(event) -> bool:
        _, ignored = _strip_command_prefix_from_segments(event.get_message(), command_name)
        return not ignored

    return _check_boundary


async def _execute_emoji_like(
    cmd: Any,
    event: Any,
    bot: Any,
    MessageSegment: Any,
    *,
    target_message_id: int,
    emoji_id: str,
    set_like: bool,
) -> None:
    if not rate_limiter.allow(EMOJI_PIN_RULE_NAME, event.user_id, group_id=event.group_id):
        await cmd.finish(MessageSegment.text("贴表情操作过于频繁，请稍后再试"))
    if bot is None:
        await cmd.finish(MessageSegment.text("当前连接不可用，无法执行表情操作"))
    try:
        await bot.call_api(
            "set_msg_emoji_like",
            message_id=target_message_id,
            emoji_id=emoji_id,
            set=set_like,
        )
    except Exception as exc:
        logger.warning(
            "set_msg_emoji_like failed (emoji_id=%s, set=%s): %r",
            emoji_id,
            set_like,
            exc,
        )
        await cmd.finish(
            MessageSegment.text("表情操作失败：目标消息不可用或协议端不支持该动作")
        )
    stats_tracker.record_trigger(event.group_id, EMOJI_PIN_RULE_NAME)
    await cmd.finish()


def register_pin_commands(on_command, Message, MessageSegment) -> None:
    pin_cmd = on_command(
        "pin",
        rule=_make_command_boundary_rule("pin"),
        priority=10,
        block=True,
    )
    unpin_cmd = on_command(
        "unpin",
        rule=_make_command_boundary_rule("unpin"),
        priority=10,
        block=True,
    )
    pinid_cmd = on_command(
        "pinid",
        rule=_make_command_boundary_rule("pinid"),
        priority=10,
        block=True,
    )

    async def _handle_emoji_command(cmd: Any, event: Any, bot: Any, command_name: str) -> None:
        parsed = parse_pin_emoji(event.get_message(), command_name)
        if parsed.ignored:
            return
        if _is_private_chat(event):
            await cmd.finish(MessageSegment.text("该命令仅支持群聊"))
        if not rule_switch.is_enabled(event.group_id, EMOJI_PIN_RULE_NAME):
            await cmd.finish(MessageSegment.text("本群已关闭贴表情功能"))

        target_message_id, mid_error = extract_reply_message_id(event)
        if mid_error is not None:
            await cmd.finish(MessageSegment.text(mid_error))
        if target_message_id is None:
            hint = (
                "请先引用一条消息再使用 /unpin，例如：引用消息后发送 /unpin 🐷"
                if command_name == "unpin"
                else "请先引用一条消息再使用 /pin，例如：引用消息后发送 /pin 🐷"
            )
            await cmd.finish(MessageSegment.text(hint))

        if parsed.error is not None or parsed.emoji_id is None:
            await cmd.finish(MessageSegment.text(parsed.error or "参数无效"))

        await _execute_emoji_like(
            cmd,
            event,
            bot,
            MessageSegment,
            target_message_id=target_message_id,
            emoji_id=parsed.emoji_id,
            set_like=parsed.set_like,
        )

    @pin_cmd.handle()
    async def _(event, bot=None):
        await _handle_emoji_command(pin_cmd, event, bot, "pin")

    @unpin_cmd.handle()
    async def _(event, bot=None):
        await _handle_emoji_command(unpin_cmd, event, bot, "unpin")

    @pinid_cmd.handle()
    async def _(event, bot=None):
        _, ignored = _strip_command_prefix_from_segments(event.get_message(), "pinid")
        if ignored:
            return
        if _is_private_chat(event):
            await pinid_cmd.finish(MessageSegment.text("该命令仅支持群聊"))
        if not _is_admin(event):
            await pinid_cmd.finish(MessageSegment.text("仅管理员可执行此操作"))
        if not rule_switch.is_enabled(event.group_id, EMOJI_PIN_RULE_NAME):
            await pinid_cmd.finish(MessageSegment.text("本群已关闭贴表情功能"))

        parsed = parse_pinid_args(event.get_message())
        if parsed.ignored:
            return

        target_message_id, mid_error = extract_reply_message_id(event)
        if mid_error is not None:
            await pinid_cmd.finish(MessageSegment.text(mid_error))
        if target_message_id is None:
            await pinid_cmd.finish(
                MessageSegment.text(
                    "请先引用一条消息再使用 /pinid，例如：引用消息后发送 /pinid 12951"
                )
            )

        if parsed.error is not None or parsed.emoji_id is None:
            await pinid_cmd.finish(MessageSegment.text(parsed.error or "参数无效"))

        await _execute_emoji_like(
            pinid_cmd,
            event,
            bot,
            MessageSegment,
            target_message_id=target_message_id,
            emoji_id=parsed.emoji_id,
            set_like=parsed.set_like,
        )
