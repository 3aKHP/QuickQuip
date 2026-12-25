from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest

from quickquip.adapters.nonebot.command_parts import pin
from quickquip.adapters.nonebot.command_parts.pin import (
    EMOJI_PIN_RULE_NAME,
    extract_reply_message_id,
    is_supported_unicode_emoji,
    parse_pin_emoji,
    parse_pinid_args,
    register_pin_commands,
)
from quickquip.chat.config import _BUILTIN_RATE_LIMIT_RULES
from quickquip.chat.rule_switch import GroupRuleSwitch, SWITCHABLE_RULES
from quickquip.chat.message_stats import GroupStatsTracker
from quickquip.common.rate_limit import KeyedRateLimiter


class _Finished(Exception):
    """模拟 NoneBot 的 FinishedException。"""


class _Skipped(Exception):
    """模拟 NoneBot 的 SkippedException。"""


class _RecordingMatcher:
    def __init__(self, *, support_skip: bool = True):
        self.handlers = []
        self.sent = []
        self.finish_calls = 0
        self.skipped = False
        self._support_skip = support_skip

    def handle(self):
        def deco(fn):
            self.handlers.append(fn)
            return fn

        return deco

    async def finish(self, message=None):
        self.finish_calls += 1
        if message is not None:
            self.sent.append(message)
        raise _Finished()

    def skip(self):
        if self._support_skip:
            self.skipped = True
            raise _Skipped()


class _FakeMessage(list):
    pass


class _FakeSegment:
    def __init__(self, seg_type: str, data: dict):
        self.type = seg_type
        self.data = data

    @classmethod
    def text(cls, value: str):
        return value

    @classmethod
    def seg_text(cls, value: str):
        return cls("text", {"text": value})

    @classmethod
    def seg_face(cls, face_id):
        return cls("face", {"id": face_id})

    @classmethod
    def seg_image(cls, url: str = "https://example.com/a.png"):
        return cls("image", {"url": url})


class _FakeBot:
    def __init__(self, *, fail_with: Exception | None = None):
        self.calls: list[tuple[str, dict]] = []
        self.fail_with = fail_with

    async def call_api(self, api: str, **kwargs):
        self.calls.append((api, kwargs))
        if self.fail_with is not None:
            raise self.fail_with
        return {"status": "ok"}


class _FakeEvent:
    def __init__(
        self,
        segments,
        *,
        message_type: str = "group",
        group_id: int | None = 10001,
        user_id: int = 20001,
        reply=None,
        role: str = "member",
    ):
        self.message_type = message_type
        self.group_id = group_id
        self.user_id = user_id
        self.self_id = 99999
        self.reply = reply
        self.sender = SimpleNamespace(role=role, card="群友", nickname="群友")
        self._segments = segments

    def get_message(self):
        return self._segments


def _setup_pin(monkeypatch, *, limits: dict | None = None, is_admin_flag: bool = False):
    limiter = KeyedRateLimiter(limits or _BUILTIN_RATE_LIMIT_RULES)
    switch = GroupRuleSwitch()
    stats = GroupStatsTracker()

    monkeypatch.setattr(pin, "rate_limiter", limiter)
    monkeypatch.setattr(pin, "rule_switch", switch)
    monkeypatch.setattr(pin, "stats_tracker", stats)
    monkeypatch.setattr(pin, "_is_admin", lambda event: is_admin_flag)

    matchers: dict[str, _RecordingMatcher] = {}

    def on_command(name, **kwargs):
        matcher = _RecordingMatcher()
        matchers[name] = matcher
        return matcher

    register_pin_commands(on_command, _FakeMessage, _FakeSegment)
    return matchers, limiter, switch, stats


# ── 注册与内置规则 ────────────────────────────────────────────────────────────


def test_builtin_rule_and_rate_limit_registered():
    assert EMOJI_PIN_RULE_NAME in SWITCHABLE_RULES
    assert _BUILTIN_RATE_LIMIT_RULES[EMOJI_PIN_RULE_NAME] == {
        "global_limit": 30,
        "user_limit": 15,
        "scope": "group",
    }


# ── 纯解析：Unicode Emoji 与 face 段 ─────────────────────────────────────────


@pytest.mark.parametrize(
    ("segments", "expected_id"),
    [
        ([_FakeSegment.seg_text("/pin ㊗\ufe0f")], "12951"),
        ([_FakeSegment.seg_text("/pin ㊗"), _FakeSegment.seg_text("\ufe0f")], "12951"),
        ([_FakeSegment.seg_text("/pin ㊗")], "12951"),
        ([_FakeSegment.seg_text("/pin ㊗\ufe0e")], "12951"),
        ([_FakeSegment.seg_text("/pin 🐷")], "128055"),
        ([_FakeSegment.seg_text("/pin🐷")], "128055"),
        ([_FakeSegment.seg_text("/pin 👍")], "128077"),
        ([_FakeSegment.seg_text("/pin ❤\ufe0f")], "10084"),
        ([_FakeSegment.seg_text("/pin ⭐")], "11088"),
        ([_FakeSegment.seg_text("/pin "), _FakeSegment.seg_face("46")], "46"),
        ([_FakeSegment.seg_text("/pin"), _FakeSegment.seg_face("46")], "46"),
        ([_FakeSegment.seg_text("/pin "), _FakeSegment.seg_face(76)], "76"),
        ([_FakeSegment.seg_text("/pin "), _FakeSegment.seg_face("0")], "0"),
        ([_FakeSegment.seg_text("/pin "), _FakeSegment.seg_face("046")], "46"),
    ],
)
def test_parse_pin_emoji_accepts_valid_inputs(segments, expected_id):
    result = parse_pin_emoji(segments, "pin")
    assert result.ignored is False
    assert result.error is None
    assert result.set_like is True
    assert result.emoji_id == expected_id


def test_parse_unpin_sets_false():
    result = parse_pin_emoji([_FakeSegment.seg_text("/unpin ㊗\ufe0f")], "unpin")
    assert result.error is None
    assert result.emoji_id == "12951"
    assert result.set_like is False


@pytest.mark.parametrize(
    ("raw_text", "expected_fragment"),
    [
        ("/pin", "用法"),
        ("/pin   ", "用法"),
        ("/pin a", "暂不支持该字符"),
        ("/pin 12951", "暂不支持该字符"),
        ("/pin 猪", "暂不支持该字符"),
        ("/pin 。", "暂不支持该字符"),
        ("/pin ©\ufe0f", "暂不支持该字符"),
        ("/pin ®\ufe0f", "暂不支持该字符"),
        ("/pin \U0001FAFF", "暂不支持该字符"),
        ("/pin \ufe0f", "暂不支持该字符"),
        ("/pin 👨\u200d👩\u200d👧", "暂不支持组合表情"),
        ("/pin 👍🏻", "暂不支持组合表情"),
        ("/pin 🇨🇳", "暂不支持组合表情"),
        ("/pin 1\ufe0f\u20e3", "暂不支持组合表情"),
        ("/pin ㊗\ufe0f\ufe0f", "暂不支持组合表情"),
        ("/pin 🏻", "暂不支持组合表情"),
        ("/pin 🇨", "暂不支持组合表情"),
        ("/pin 🐷👍", "一次只能指定一个表情"),
        ("/pin 🐷 👍", "一次只能指定一个表情"),
        ("/pin ㊗\ufe0f 🐷", "一次只能指定一个表情"),
    ],
)
def test_parse_pin_emoji_rejects_invalid_text(raw_text, expected_fragment):
    result = parse_pin_emoji([_FakeSegment.seg_text(raw_text)], "pin")
    assert result.ignored is False
    assert result.emoji_id is None
    assert result.error is not None
    assert expected_fragment in result.error


def test_parse_pin_emoji_rejects_bad_segments_and_multiple_faces():
    r_two_faces = parse_pin_emoji(
        [_FakeSegment.seg_text("/pin "), _FakeSegment.seg_face("46"), _FakeSegment.seg_face("76")],
        "pin",
    )
    assert r_two_faces.emoji_id is None and "一次只能指定一个表情" in (r_two_faces.error or "")

    r_mixed = parse_pin_emoji(
        [_FakeSegment.seg_text("/pin "), _FakeSegment.seg_face("46"), _FakeSegment.seg_text(" 🐷")],
        "pin",
    )
    assert r_mixed.emoji_id is None and "一次只能指定一个表情" in (r_mixed.error or "")

    r_bad_face = parse_pin_emoji(
        [_FakeSegment.seg_text("/pin "), _FakeSegment.seg_face("-1")],
        "pin",
    )
    assert r_bad_face.emoji_id is None and "无法识别" in (r_bad_face.error or "")

    r_bool_face = parse_pin_emoji(
        [_FakeSegment.seg_text("/pin "), _FakeSegment.seg_face(True)],
        "pin",
    )
    assert r_bool_face.emoji_id is None and "无法识别" in (r_bool_face.error or "")

    r_image = parse_pin_emoji(
        [_FakeSegment.seg_text("/pin "), _FakeSegment.seg_image()],
        "pin",
    )
    assert r_image.emoji_id is None and "暂不支持该类型的表情" in (r_image.error or "")


def test_parse_ignores_non_matching_ascii_word_continuation():
    assert parse_pin_emoji([_FakeSegment.seg_text("/ping")], "pin").ignored is True
    assert parse_pin_emoji([_FakeSegment.seg_text("/pin_test")], "pin").ignored is True
    assert parse_pin_emoji([_FakeSegment.seg_text("/unping")], "unpin").ignored is True
    assert parse_pinid_args([_FakeSegment.seg_text("/pinidx 123")]).ignored is True


def test_parse_pinid_args():
    r_add = parse_pinid_args([_FakeSegment.seg_text("/pinid 12951")])
    assert r_add.error is None and r_add.emoji_id == "12951" and r_add.set_like is True

    r_zero = parse_pinid_args([_FakeSegment.seg_text("/pinid 0")])
    assert r_zero.error is None and r_zero.emoji_id == "0" and r_zero.set_like is True

    r_pad = parse_pinid_args([_FakeSegment.seg_text("/pinid 046")])
    assert r_pad.error is None and r_pad.emoji_id == "46" and r_pad.set_like is True

    r_off = parse_pinid_args([_FakeSegment.seg_text("/pinid OFF 46")])
    assert r_off.error is None and r_off.emoji_id == "46" and r_off.set_like is False

    for bad in (
        "/pinid",
        "/pinid -1",
        "/pinid 9999999",
        "/pinid abc",
        "/pinid del 46",
        "/pinid 1 2",
    ):
        res = parse_pinid_args([_FakeSegment.seg_text(bad)])
        assert res.emoji_id is None and res.error is not None

    r_face = parse_pinid_args([_FakeSegment.seg_text("/pinid "), _FakeSegment.seg_face("46")])
    assert r_face.emoji_id is None and "用法" in (r_face.error or "")


def test_extract_reply_message_id_validation():
    assert extract_reply_message_id(SimpleNamespace(reply=None)) == (None, None)
    assert extract_reply_message_id(SimpleNamespace(reply=SimpleNamespace(message_id=12345))) == (
        12345,
        None,
    )
    assert extract_reply_message_id(
        SimpleNamespace(reply=SimpleNamespace(message_id=-2147483648))
    ) == (-2147483648, None)
    assert extract_reply_message_id(SimpleNamespace(reply={"message_id": "-42"})) == (-42, None)

    for bad_mid in (0, "0", True, False, None, "abc", "+12", 2**31, -(2**31) - 1, 1.5):
        mid, err = extract_reply_message_id(
            SimpleNamespace(reply=SimpleNamespace(message_id=bad_mid))
        )
        assert mid is None and err is not None


def test_is_supported_unicode_emoji_boundaries():
    assert is_supported_unicode_emoji(0x3297) is True
    assert is_supported_unicode_emoji(0x1F437) is True
    assert is_supported_unicode_emoji(0x00A9) is False
    assert is_supported_unicode_emoji(0x4E2D) is False
    assert is_supported_unicode_emoji(0x1F3FB) is False
    assert is_supported_unicode_emoji(0x1F1E8) is False


# ── Handler 行为测试 ──────────────────────────────────────────────────────────


async def test_pin_silent_success_and_stats(monkeypatch):
    matchers, _, _, stats = _setup_pin(monkeypatch)
    bot = _FakeBot()
    event = _FakeEvent(
        [_FakeSegment.seg_text("/pin ㊗\ufe0f")],
        reply=SimpleNamespace(message_id=-98765),
    )

    with pytest.raises(_Finished):
        await matchers["pin"].handlers[0](event, bot=bot)

    assert bot.calls == [
        ("set_msg_emoji_like", {"message_id": -98765, "emoji_id": "12951", "set": True})
    ]
    assert matchers["pin"].sent == []
    assert matchers["pin"].finish_calls == 1
    assert stats.get_stats(10001).rule_triggers[EMOJI_PIN_RULE_NAME] == 1


async def test_unpin_calls_set_false_silently(monkeypatch):
    matchers, _, _, _ = _setup_pin(monkeypatch)
    bot = _FakeBot()
    event = _FakeEvent(
        [_FakeSegment.seg_text("/unpin "), _FakeSegment.seg_face("46")],
        reply=SimpleNamespace(message_id=555),
    )

    with pytest.raises(_Finished):
        await matchers["unpin"].handlers[0](event, bot=bot)

    assert bot.calls == [
        ("set_msg_emoji_like", {"message_id": 555, "emoji_id": "46", "set": False})
    ]
    assert matchers["unpin"].sent == []


async def test_pin_rejects_private_chat(monkeypatch):
    matchers, _, _, _ = _setup_pin(monkeypatch)
    bot = _FakeBot()
    event = _FakeEvent(
        [_FakeSegment.seg_text("/pin 🐷")],
        message_type="private",
        group_id=None,
        reply=SimpleNamespace(message_id=101),
    )

    with pytest.raises(_Finished):
        await matchers["pin"].handlers[0](event, bot=bot)

    assert bot.calls == []
    assert matchers["pin"].sent == ["该命令仅支持群聊"]


async def test_pin_requires_reply_and_does_not_burn_quota(monkeypatch):
    matchers, limiter, _, _ = _setup_pin(
        monkeypatch,
        limits={EMOJI_PIN_RULE_NAME: {"global_limit": 1, "user_limit": 1, "scope": "group"}},
    )
    bot = _FakeBot()
    event_no_reply = _FakeEvent([_FakeSegment.seg_text("/pin 🐷")], reply=None)

    with pytest.raises(_Finished):
        await matchers["pin"].handlers[0](event_no_reply, bot=bot)

    assert bot.calls == []
    assert "引用" in matchers["pin"].sent[0]
    assert limiter.can_allow(EMOJI_PIN_RULE_NAME, 20001, group_id=10001) is True


async def test_pin_respects_rule_switch(monkeypatch):
    matchers, _, switch, _ = _setup_pin(monkeypatch)
    assert switch.disable(10001, EMOJI_PIN_RULE_NAME) is True
    bot = _FakeBot()
    event = _FakeEvent(
        [_FakeSegment.seg_text("/pin 🐷")],
        reply=SimpleNamespace(message_id=101),
    )

    with pytest.raises(_Finished):
        await matchers["pin"].handlers[0](event, bot=bot)

    assert bot.calls == []
    assert "已关闭" in matchers["pin"].sent[0]


async def test_pin_rate_limit_scoped_per_group(monkeypatch):
    matchers, _, _, _ = _setup_pin(
        monkeypatch,
        limits={EMOJI_PIN_RULE_NAME: {"global_limit": 2, "user_limit": 1, "scope": "group"}},
    )
    bot = _FakeBot()
    ev_g1 = _FakeEvent(
        [_FakeSegment.seg_text("/pin 🐷")],
        group_id=10001,
        user_id=20001,
        reply=SimpleNamespace(message_id=101),
    )
    ev_g2 = _FakeEvent(
        [_FakeSegment.seg_text("/pin 🐷")],
        group_id=10002,
        user_id=20001,
        reply=SimpleNamespace(message_id=102),
    )

    with pytest.raises(_Finished):
        await matchers["pin"].handlers[0](ev_g1, bot=bot)
    with pytest.raises(_Finished):
        await matchers["pin"].handlers[0](ev_g1, bot=bot)
    assert len(bot.calls) == 1
    assert "频繁" in matchers["pin"].sent[0]

    # 群 10002 独立配额不受群 10001 影响
    with pytest.raises(_Finished):
        await matchers["pin"].handlers[0](ev_g2, bot=bot)
    assert len(bot.calls) == 2


async def test_pin_action_failed_returns_short_hint_and_logs(monkeypatch, caplog):
    matchers, _, _, stats = _setup_pin(monkeypatch)
    bot = _FakeBot(fail_with=RuntimeError("ActionFailed retcode=100"))
    event = _FakeEvent(
        [_FakeSegment.seg_text("/pin 🐷")],
        reply=SimpleNamespace(message_id=101),
    )

    with caplog.at_level(logging.WARNING, logger=pin.__name__):
        with pytest.raises(_Finished):
            await matchers["pin"].handlers[0](event, bot=bot)

    assert "表情操作失败" in matchers["pin"].sent[0]
    assert "set_msg_emoji_like failed" in caplog.text
    assert stats.get_stats(10001) is None


async def test_pin_ignores_ping_via_skip(monkeypatch):
    matchers, _, _, _ = _setup_pin(monkeypatch)
    bot = _FakeBot()
    event = _FakeEvent([_FakeSegment.seg_text("/ping")], reply=None)

    with pytest.raises(_Skipped):
        await matchers["pin"].handlers[0](event, bot=bot)

    assert matchers["pin"].skipped is True
    assert matchers["pin"].sent == []
    assert bot.calls == []


async def test_pinid_requires_admin_and_supports_add_and_off(monkeypatch):
    matchers_member, _, _, _ = _setup_pin(monkeypatch, is_admin_flag=False)
    bot = _FakeBot()
    ev_member = _FakeEvent(
        [_FakeSegment.seg_text("/pinid 46")],
        reply=SimpleNamespace(message_id=301),
    )

    with pytest.raises(_Finished):
        await matchers_member["pinid"].handlers[0](ev_member, bot=bot)

    assert bot.calls == []
    assert matchers_member["pinid"].sent == ["仅管理员可执行此操作"]

    matchers_admin, _, _, _ = _setup_pin(monkeypatch, is_admin_flag=True)
    ev_add = _FakeEvent(
        [_FakeSegment.seg_text("/pinid 46")],
        reply=SimpleNamespace(message_id=301),
    )
    ev_off = _FakeEvent(
        [_FakeSegment.seg_text("/pinid off 46")],
        reply=SimpleNamespace(message_id=301),
    )

    with pytest.raises(_Finished):
        await matchers_admin["pinid"].handlers[0](ev_add, bot=bot)
    with pytest.raises(_Finished):
        await matchers_admin["pinid"].handlers[0](ev_off, bot=bot)

    assert bot.calls == [
        ("set_msg_emoji_like", {"message_id": 301, "emoji_id": "46", "set": True}),
        ("set_msg_emoji_like", {"message_id": 301, "emoji_id": "46", "set": False}),
    ]
    assert matchers_admin["pinid"].sent == []
