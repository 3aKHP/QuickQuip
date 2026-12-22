"""Integration tests for quickquip.app.message_pipeline.

Covers the resolve_reply dispatch chain: rules take priority over timezone
fallback, rate-limit buckets are set correctly, and the global rule switch
integrates without leaking state between tests.
"""
from __future__ import annotations

import pytest

import quickquip.app.message_pipeline as message_pipeline
from quickquip.chat import config as chat_config
from quickquip.chat import context_rules as context_rules_module
from quickquip.chat import rule_switch as rule_switch_module
from quickquip.chat import text_rules as text_rules_module
from quickquip.chat import timezone_reply as timezone_reply_module
from quickquip.chat.repeat_detector import RepeatAction
from quickquip.chat.timezone_data import TimezoneConfig
from quickquip.games import game_scores as domain_game_scores
from quickquip.app.message_pipeline import (
    build_reply,
    build_timezone_reply,
    detect_kind,
    resolve_reply,
    rule_switch as global_rule_switch,
)

_SYNTHETIC_RULES: list[dict] = [
    {
        "name": "itest_arrival",
        "patterns": ["神临", "降临"],
        "reply_template": "{current_time}，@{sender_name} 驾到",
        "rate_limit_key": "itest_arrival",
        "priority": 100,
    },
    {
        "name": "itest_arrival_fallback",
        "patterns": ["神临"],
        "reply_template": "低优先级接住了",
        "rate_limit_key": "itest_arrival",
        "priority": 50,
    },
    {
        "name": "itest_start",
        "patterns": [r"^(.+?)[，,]\s*启动[！!]*$"],
        "reply_template": "该启动$1了",
        "rate_limit_key": "itest_meme",
        "priority": 95,
    },
    {
        "name": "itest_play",
        "patterns": [r"玩(?P<target>.+?)玩的"],
        "reply_template": "{target}怎么你了",
        "rate_limit_key": "itest_meme",
        "priority": 85,
    },
    {
        "name": "itest_sandwich",
        "patterns": [r"^([\u4e00-\u9fa5])(.{2,})\1的$"],
        "reply_template": "$2怎么你了！",
        "rate_limit_key": "itest_meme",
        "priority": 75,
    },
    {
        "name": "itest_like",
        "patterns": [r"^我喜欢(.+)$"],
        "reply_template": "还在$1",
        "rate_limit_key": "itest_meme",
        "priority": 60,
    },
]


@pytest.fixture(autouse=True)
def _isolate_pipeline_state(monkeypatch):
    saved_disabled = {k: set(v) for k, v in global_rule_switch.disabled.items()}
    saved_repeat_states = message_pipeline.repeat_detector.states.copy()
    saved_text = list(chat_config.TEXT_REPLY_RULES)
    saved_ctx = list(chat_config.CONTEXT_REPLY_RULES)
    saved_rates = dict(chat_config.RATE_LIMIT_RULES)
    saved_tz = chat_config.TIMEZONE_CONFIG

    global_rule_switch.disabled.clear()
    message_pipeline.repeat_detector.states.clear()
    chat_config.RATE_LIMIT_RULES.clear()
    chat_config.RATE_LIMIT_RULES.update(chat_config._BUILTIN_RATE_LIMIT_RULES)
    chat_config.TEXT_REPLY_RULES[:] = list(_SYNTHETIC_RULES)
    chat_config.CONTEXT_REPLY_RULES[:] = []
    chat_config.TIMEZONE_CONFIG = TimezoneConfig(enabled=True, city_selection="deterministic")
    text_rules_module.recompile_patterns()
    context_rules_module.recompile_patterns()
    timezone_reply_module.recompile_patterns()
    rule_switch_module.rebuild_switchable_rules()
    try:
        yield
    finally:
        global_rule_switch.disabled.clear()
        global_rule_switch.disabled.update(saved_disabled)
        message_pipeline.repeat_detector.states.clear()
        message_pipeline.repeat_detector.states.update(saved_repeat_states)
        chat_config.RATE_LIMIT_RULES.clear()
        chat_config.RATE_LIMIT_RULES.update(saved_rates)
        chat_config.TEXT_REPLY_RULES[:] = saved_text
        chat_config.CONTEXT_REPLY_RULES[:] = saved_ctx
        chat_config.TIMEZONE_CONFIG = saved_tz
        text_rules_module.recompile_patterns()
        context_rules_module.recompile_patterns()
        timezone_reply_module.recompile_patterns()
        rule_switch_module.rebuild_switchable_rules()


def test_detect_kind_wake_sleep_none():
    assert detect_kind("早安") == "wake"
    assert detect_kind("晚安") == "sleep"
    assert detect_kind("你好") is None


def test_sqlite_proxy_creates_store_on_first_use_and_reuses_it():
    from unittest.mock import Mock

    store = Mock()
    factory = Mock(return_value=store)
    proxy = message_pipeline._LazyStoreProxy(factory)
    proxy.close()
    factory.assert_not_called()
    proxy.count()
    proxy.count()
    factory.assert_called_once_with()
    assert store.count.call_count == 2
    proxy.close()
    store.close.assert_called_once_with()


def test_game_scores_uses_domain_singleton():
    assert message_pipeline.game_scores is domain_game_scores


async def test_close_persistent_stores_closes_sqlite_stores(monkeypatch):
    calls: list[str] = []

    class FakeStore:
        def __init__(self, name: str):
            self.name = name

        def close(self) -> None:
            calls.append(self.name)

    monkeypatch.setattr(message_pipeline, "offline_message_store", FakeStore("offline"))
    monkeypatch.setattr(message_pipeline, "group_quote_store", FakeStore("quotes"))

    await message_pipeline.close_persistent_stores()

    assert calls == ["offline", "quotes"]


def test_build_timezone_reply_wake(frozen_now):
    info = build_timezone_reply("早安", sender_name="测试用户", now=frozen_now)
    assert info["rate_limit_key"] == "timezone_wake"
    reply = info["reply"]
    assert "2026-03-16 09:19" in reply
    assert "@测试用户 " in reply


def test_build_timezone_reply_sleep(frozen_now):
    info = build_timezone_reply("晚安", sender_name="测试用户", now=frozen_now)
    assert info["rate_limit_key"] == "timezone_sleep"
    reply = info["reply"]
    assert "@测试用户 " in reply


async def test_resolve_reply_rule_beats_timezone(frozen_now):
    result = await resolve_reply("神临早安", user_id=1, sender_name="测试用户", now=frozen_now)
    assert result is not None
    assert result["rate_limit_key"] == "itest_arrival"
    assert result["reply"]
    assert "@测试用户" in result["reply"]
    assert "2026-03-16 09:19" in result["reply"]


async def test_resolve_reply_falls_back_to_timezone(frozen_now):
    result = await resolve_reply("早安", user_id=1, sender_name="测试用户", now=frozen_now)
    assert result is not None
    assert result["rate_limit_key"] == "timezone_wake"
    assert "@测试用户 " in result["reply"]


async def test_build_reply_returns_plain_text(frozen_now):
    reply = await build_reply("早安", user_id=1, sender_name="测试用户", now=frozen_now)
    assert reply is not None
    assert "@测试用户 " in reply


async def test_resolve_reply_none_for_unrelated_message(frozen_now):
    assert await resolve_reply(
        "今天天气不错", user_id=1, sender_name="测试用户", now=frozen_now
    ) is None
    assert await build_reply(
        "今天天气不错", user_id=1, sender_name="测试用户", now=frozen_now
    ) is None


async def test_repeat_fingerprint_never_becomes_reply_text():
    fingerprint = "[CQ:face,id=264][CQ:face,id=264]"
    assert await resolve_reply("", user_id=1, group_id=7001, repeat_fingerprint=fingerprint) is None

    result = await resolve_reply("", user_id=2, group_id=7001, repeat_fingerprint=fingerprint)

    assert result is not None
    assert result["repeat_action"] == RepeatAction.COPY_ORIGINAL
    assert result["reply"] == ""
    assert "[CQ:" not in result["reply"]


async def test_single_rich_segment_still_reaches_fourth_repeat_warning():
    fingerprint = "[CQ:face,id=264]"

    assert await resolve_reply("", user_id=1, group_id=7002, repeat_fingerprint=fingerprint) is None
    second = await resolve_reply("", user_id=1, group_id=7002, repeat_fingerprint=fingerprint)
    assert second is not None
    assert second["repeat_action"] == RepeatAction.TRIM_LAST
    assert await resolve_reply("", user_id=1, group_id=7002, repeat_fingerprint=fingerprint) is None
    fourth = await resolve_reply("", user_id=1, group_id=7002, repeat_fingerprint=fingerprint)

    assert fourth is not None
    assert fourth["rule_name"] == "repeat_same_user_warning"
    assert fourth["at_user_id"] == "1"


@pytest.mark.parametrize(
    ("group_id", "text", "rule_name"),
    [
        (7101, "@群友，启动", "itest_start"),
        (7102, "玩@群友玩的", "itest_play"),
        (7103, "哈@群友哈的", "itest_sandwich"),
        (7104, "我喜欢@群友", "itest_like"),
    ],
)
async def test_capture_rules_only_echo_safe_projected_text(group_id, text, rule_name):
    result = await resolve_reply(
        text,
        user_id=1,
        group_id=group_id,
        repeat_fingerprint=text.replace("@群友", "[CQ:at,qq=10001]"),
    )

    assert result is not None
    assert result["rule_name"] == rule_name
    assert "[CQ:" not in result["reply"]


async def test_disabled_high_priority_rule_falls_through_to_low_priority(frozen_now):
    global_rule_switch.disable(6001, "itest_arrival")
    result = await resolve_reply(
        "神临", user_id=123, sender_name="n", group_id=6001, now=frozen_now
    )
    assert result is not None
    assert result["rule_name"] == "itest_arrival_fallback"


async def test_rule_switch_blocks_when_all_matching_rules_disabled(frozen_now):
    global_rule_switch.disable(6002, "itest_arrival")
    global_rule_switch.disable(6002, "itest_arrival_fallback")
    blocked = await resolve_reply(
        "神临", user_id=123, sender_name="n", group_id=6002, now=frozen_now
    )
    assert blocked is None


async def test_rule_switch_not_applied_without_group_id(frozen_now):
    global_rule_switch.disable(6003, "itest_arrival")
    result = await resolve_reply("神临", user_id=123, sender_name="n", now=frozen_now)
    assert result is not None
    assert result["rule_name"] == "itest_arrival"


def test_repeat_output_silences_blocked_copy_and_trim(monkeypatch, tmp_path):
    from quickquip.common import sensitive_filter as sf_module
    from tests.fixtures.sensitive_filter import make_sensitive_filter

    monkeypatch.setattr(
        sf_module, "get_filter", lambda: make_sensitive_filter(tmp_path, "block", "违禁词")
    )

    assert message_pipeline.resolve_repeat_reply("包含违禁词", user_id=1, group_id=7201) is None
    assert message_pipeline.resolve_repeat_reply("包含违禁词", user_id=2, group_id=7201) is None

    assert message_pipeline.resolve_repeat_reply("违禁词尾巴", user_id=1, group_id=7202) is None
    assert message_pipeline.resolve_repeat_reply("违禁词尾巴", user_id=1, group_id=7202) is None

    # Trailing rich segment may be trimmed instead of text[-1], leaving text intact.
    fp = "包含违禁词[CQ:face,id=264]"
    assert message_pipeline.resolve_repeat_reply(
        "包含违禁词", user_id=1, group_id=7203, repeat_fingerprint=fp
    ) is None
    assert message_pipeline.resolve_repeat_reply(
        "包含违禁词", user_id=1, group_id=7203, repeat_fingerprint=fp
    ) is None

    assert message_pipeline.resolve_repeat_reply("普通复读", user_id=1, group_id=7204) is None
    copy_ok = message_pipeline.resolve_repeat_reply("普通复读", user_id=2, group_id=7204)
    assert copy_ok is not None
    assert copy_ok["repeat_action"] == RepeatAction.COPY_ORIGINAL
    assert copy_ok["reply"] == "普通复读"

    assert message_pipeline.resolve_repeat_reply("普通复读啊", user_id=1, group_id=7205) is None
    trim_ok = message_pipeline.resolve_repeat_reply("普通复读啊", user_id=1, group_id=7205)
    assert trim_ok is not None
    assert trim_ok["repeat_action"] == RepeatAction.TRIM_LAST
    assert trim_ok["reply"] == "普通复读"


def test_repeat_output_allows_soft_hit_and_logs_channel(monkeypatch, tmp_path, caplog):
    from quickquip.common import sensitive_filter as sf_module
    from tests.fixtures.sensitive_filter import make_sensitive_filter

    monkeypatch.setattr(
        sf_module, "get_filter", lambda: make_sensitive_filter(tmp_path, "soft", "敏感词")
    )

    with caplog.at_level("INFO", logger=sf_module.__name__):
        assert message_pipeline.resolve_repeat_reply("包含敏感词", user_id=1, group_id=7206) is None
        result = message_pipeline.resolve_repeat_reply("包含敏感词", user_id=2, group_id=7206)

    assert result is not None
    assert result["repeat_action"] == RepeatAction.COPY_ORIGINAL
    assert result["reply"] == "包含敏感词"
    assert "sensitive_filter[repeat_output] soft-flagged scope=7206" in caplog.text


def _setup_group_repeat_harness(monkeypatch):
    from types import SimpleNamespace
    from nonebot.adapters.onebot.v11 import Message, MessageSegment
    import quickquip.adapters.nonebot.group_messages as gm
    from quickquip.common.recent_message_buffer import RecentMessageBuffer
    from quickquip.llm.identity import IdentityIndex

    sent: list = []
    allow_calls: list = []
    recorded_triggers: list = []

    class _Matcher:
        def __init__(self):
            self.handler = None

        def handle(self):
            def deco(fn):
                self.handler = fn
                return fn
            return deco

        async def finish(self, message):
            sent.append(message)

    matcher = _Matcher()
    idx = IdentityIndex()
    svc = SimpleNamespace(
        group_identities=lambda gid: idx,
        get_group_settings=lambda gid: SimpleNamespace(
            enabled=False, allow_prefix=False, trigger_prefix="/ai", allow_at=False, persona_id=""
        ),
    )
    monkeypatch.setattr(gm, "_ensure_llm_bindings", lambda: None)
    monkeypatch.setattr(gm, "get_llm_service", lambda: svc)
    monkeypatch.setattr(gm, "message_deduper", SimpleNamespace(is_duplicate=lambda *a: False))
    monkeypatch.setattr(gm, "rate_limiter", SimpleNamespace(
        allow=lambda *a, **k: allow_calls.append(a) or True, can_allow=lambda *a, **k: True
    ))
    monkeypatch.setattr(gm, "rule_switch", global_rule_switch)
    monkeypatch.setattr(gm, "stats_tracker", SimpleNamespace(
        record_message=lambda *a, **k: None,
        record_trigger=lambda *a, **k: recorded_triggers.append(a),
    ))
    monkeypatch.setattr(gm, "offline_message_store", SimpleNamespace(pop_pending=lambda *a: None))
    monkeypatch.setattr(gm, "recent_messages", RecentMessageBuffer())
    monkeypatch.setattr(gm, "awakening_state", SimpleNamespace(record_message=lambda *a: None))
    monkeypatch.setattr(gm, "record_chat_message", lambda *a, **k: None)
    monkeypatch.setattr(gm, "get_sender_name", lambda e: "Alice")

    async def _no_fetch(*a, **k):
        return {}

    async def _no_transcribe(*a, **k):
        return []

    async def _no_forward(**k):
        return "", []

    monkeypatch.setattr(gm, "fetch_mention_names", _no_fetch)
    monkeypatch.setattr(gm, "transcribe_message_records", _no_transcribe)
    monkeypatch.setattr(gm, "extract_forward_content", _no_forward)
    gm.register_message_matcher(lambda **k: matcher, Message, MessageSegment)

    async def send(msg, *, group_id, user_id, msg_id):
        event = SimpleNamespace(
            message_type="group", group_id=group_id, user_id=user_id, self_id=999,
            message_id=msg_id, to_me=False, reply=None, get_message=lambda: msg,
        )
        await matcher.handler(None, event)

    return send, sent, allow_calls, recorded_triggers


async def test_group_messages_repeat_silences_trailing_space_and_rich_ascii(
    monkeypatch, tmp_path, caplog,
):
    from nonebot.adapters.onebot.v11 import Message, MessageSegment
    from quickquip.common import sensitive_filter as sf_module
    from tests.fixtures.sensitive_filter import make_sensitive_filter

    path = tmp_path / "sensitive_repeat.toml"
    path.write_text('[block.test]\nwords = ["违禁词", "badword"]\n', encoding="utf-8")
    sf = make_sensitive_filter(tmp_path, "block", "placeholder")
    sf.load_toml(path)
    monkeypatch.setattr(sf_module, "get_filter", lambda: sf)
    send, sent, allow_calls, triggers = _setup_group_repeat_harness(monkeypatch)

    with caplog.at_level("WARNING", logger=sf_module.__name__):
        # Trailing space TRIM_LAST
        for mid in ("t1", "t2"):
            await send(
                Message([MessageSegment.text("包含违禁词 ")]),
                group_id=7207, user_id=1, msg_id=mid,
            )
        # ASCII word separated from prior text by a face segment (rule_text="foobadword")
        for mid, uid in (("r1", 1), ("r2", 2)):
            await send(
                Message([
                    MessageSegment.text("foo"),
                    MessageSegment.face(264),
                    MessageSegment.text("badword"),
                ]),
                group_id=7208, user_id=uid, msg_id=mid,
            )

    assert sent == []
    assert allow_calls == []
    assert triggers == []
    assert "sensitive_filter[repeat_output] blocked scope=7207" in caplog.text
    assert "sensitive_filter[repeat_output] blocked scope=7208" in caplog.text


async def test_disabled_repeat_rule_skips_repeat_output_log(monkeypatch, tmp_path, caplog):
    from quickquip.common import sensitive_filter as sf_module
    from tests.fixtures.sensitive_filter import make_sensitive_filter

    monkeypatch.setattr(
        sf_module, "get_filter", lambda: make_sensitive_filter(tmp_path, "block", "违禁词")
    )
    global_rule_switch.disable(7210, "repeat_follow_read")

    with caplog.at_level("INFO", logger=sf_module.__name__):
        assert await resolve_reply("包含违禁词", user_id=1, group_id=7210) is None
        assert await resolve_reply("包含违禁词", user_id=2, group_id=7210) is None

    assert "repeat_output" not in caplog.text
