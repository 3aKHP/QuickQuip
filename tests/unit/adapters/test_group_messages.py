"""Adapter-layer tests for the group message handler's LLM paths.

Covers the passive awakening input contract (#75): the current message must
not re-enter ``recent_messages`` on the passive path while still appearing
exactly once as the prompt's user text, explicit triggers keep their
pre-save context behavior, and voice transcripts participate in passive
trigger checks.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from nonebot.adapters.onebot.v11 import Message, MessageSegment

import quickquip.adapters.nonebot.group_messages as gm
import quickquip.chat.awakening.config as awakening_config_module
import quickquip.chat.awakening.state as awakening_state_module
from quickquip.adapters.nonebot._llm_reply import reset_mention_cooldowns
from quickquip.chat.repeat_detector import RepeatAction
from quickquip.chat.rule_switch import GroupRuleSwitch
from quickquip.chat.awakening import (
    AwakeningConfig,
    AwakeningDefaults,
    AwakeningState,
)
from quickquip.common.recent_message_buffer import RecentMessageBuffer
from quickquip.llm.identity import IdentityIndex
from quickquip.llm.service import QuickJudgeResult
from tests.fixtures.onebot import DummyMessage, DummySegment, at_seg, face_seg, record_seg, text_seg


class RecordingMatcher:
    def __init__(self) -> None:
        self.handlers = []
        self.sent = []

    def handle(self):
        def deco(fn):
            self.handlers.append(fn)
            return fn

        return deco

    async def send(self, message):
        self.sent.append(message)
        return {"message_id": "sent-1"}

    async def finish(self, message):
        self.sent.append(message)
        return {"message_id": "sent-1"}


class DummyGroupEvent:
    def __init__(self, message, group_id=100, user_id=1, self_id=999, message_id="m1"):
        self.message = message
        self.group_id = group_id
        self.user_id = user_id
        self.self_id = self_id
        self.message_id = message_id
        self.message_type = "group"
        self.to_me = False
        self.reply = None

    def get_message(self):
        return self.message


class FakeDedup:
    def is_duplicate(self, group_id, message_id):
        return False


class FakeRateLimiter:
    def __init__(self):
        self.allow_calls = []

    def allow(self, *args, **kwargs):
        self.allow_calls.append((args, kwargs))
        return True

    def can_allow(self, *args, **kwargs):
        return True


class FakeRuleSwitch:
    def __init__(self, disabled=()):
        self.disabled = set(disabled)

    def is_enabled(self, group_id, rule):
        return rule not in self.disabled


class FakeStats:
    def record_message(self, *args, **kwargs):
        pass

    def record_trigger(self, *args, **kwargs):
        pass


def _llm_settings(**overrides):
    settings = SimpleNamespace(
        enabled=True,
        allow_prefix=False,
        trigger_prefix="/ai",
        allow_at=False,
        persona_id="p1",
    )
    settings.__dict__.update(overrides)
    return settings


def _make_svc(settings):
    identities = IdentityIndex()
    return SimpleNamespace(
        identities=identities,
        group_identities=lambda group_id, _idx=identities: _idx,
        config=SimpleNamespace(
            quick_judge=SimpleNamespace(
                provider_id="prov", model="test-model", timeout=2.0, max_tokens=64
            ),
            runtime=SimpleNamespace(default_provider="prov"),
            load_error=None,
            personas={},
        ),
        get_group_settings=lambda group_id: settings,
        generate_reply=AsyncMock(
            return_value={
                "reply": "Kubernetes 部署我看看",
                "llm_used": True,
                "provider_id": "prov",
                "model": "test-model",
            }
        ),
        quick_judge=AsyncMock(return_value='{"trigger": true}'),
        quick_judge_detailed=AsyncMock(
            return_value=QuickJudgeResult(
                text='{"trigger": true}', outcome="ok", provider_id="prov", model="test-model"
            )
        ),
        store=SimpleNamespace(update_last_assistant_message_id=lambda *a, **k: None),
        recent_message_buffer=RecentMessageBuffer(),
    )


class Harness:
    def __init__(self, monkeypatch, settings):
        self.recorder = RecordingMatcher()
        self.svc = _make_svc(settings)
        self.recent = RecentMessageBuffer()
        self.awakening_state = AwakeningState()

        monkeypatch.setattr(gm, "_ensure_llm_bindings", lambda: None)
        monkeypatch.setattr(gm, "get_llm_service", lambda: self.svc)
        monkeypatch.setattr(gm, "message_deduper", FakeDedup())
        self.rate_limiter = FakeRateLimiter()
        monkeypatch.setattr(gm, "rate_limiter", self.rate_limiter)
        monkeypatch.setattr(gm, "rule_switch", FakeRuleSwitch())
        monkeypatch.setattr(gm, "stats_tracker", FakeStats())
        monkeypatch.setattr(
            gm, "offline_message_store", SimpleNamespace(pop_pending=lambda g, u: None)
        )
        monkeypatch.setattr(gm, "recent_messages", self.recent)
        monkeypatch.setattr(gm, "awakening_state", self.awakening_state)
        monkeypatch.setattr(gm, "record_chat_message", lambda *a, **k: None)
        monkeypatch.setattr(gm, "get_sender_name", lambda event: "Alice")
        monkeypatch.setattr(gm, "resolve_reply", AsyncMock(return_value=None))
        monkeypatch.setattr(awakening_state_module, "_state", self.awakening_state)
        monkeypatch.setattr(
            awakening_config_module,
            "_config",
            AwakeningConfig(
                defaults=AwakeningDefaults(relevance_threshold=0.5, qa_threshold=1.0)
            ),
        )

        def _on_message(**kwargs):
            return self.recorder

        self.matcher = gm.register_message_matcher(_on_message, DummyMessage, DummySegment)

    async def handle(self, event):
        handler = self.recorder.handlers[0]
        await handler(None, event)


@pytest.fixture
def harness_factory(monkeypatch):
    def _factory(settings=None):
        return Harness(monkeypatch, settings or _llm_settings())

    return _factory


def _seed_recent(harness, texts):
    for index, text in enumerate(texts):
        harness.recent.add_message(100, 50 + index, f"member-{index}", f"member-{index}", text)


def _segment_snapshot(message):
    return [(segment.type, dict(segment.data)) for segment in message]


def test_repeat_original_preserves_allowlisted_segments_and_blocks_rich():
    incoming = Message([
        MessageSegment.at(10001),
        MessageSegment.face(264),
        MessageSegment.image("same.jpg"),
        MessageSegment.text("hi"),
    ])
    before = _segment_snapshot(incoming)

    reply = gm._build_rule_reply_message(
        {"repeat_action": RepeatAction.COPY_ORIGINAL, "reply": "safe preview"},
        incoming,
        Message,
        MessageSegment,
    )

    assert isinstance(reply, Message)
    assert _segment_snapshot(reply) == before
    assert _segment_snapshot(incoming) == before
    assert reply is not incoming
    assert all(left is not right for left, right in zip(reply, incoming))

    for unsafe_type in ("marketface", "json", "xml", "markdown", "forward", "node", "record"):
        unsafe = Message([MessageSegment(unsafe_type, {"data": "x"})])
        assert (
            gm._build_rule_reply_message(
                {"repeat_action": RepeatAction.COPY_ORIGINAL, "reply": "safe preview"},
                unsafe,
                Message,
                MessageSegment,
            )
            is None
        )


@pytest.mark.parametrize(
    ("incoming", "expected"),
    [
        (Message([MessageSegment.text("晚安")]), [("text", {"text": "晚"})]),
        (
            Message([MessageSegment.at(10001), MessageSegment.at(10002)]),
            [("at", {"qq": "10001"})],
        ),
        (
            Message([MessageSegment.face(264), MessageSegment.text("晚安")]),
            [("face", {"id": "264"}), ("text", {"text": "晚"})],
        ),
        (
            Message([MessageSegment.text("hello"), MessageSegment.face(264)]),
            [("text", {"text": "hello"})],
        ),
    ],
)
def test_repeat_trim_removes_rightmost_content_unit(incoming, expected):
    before = _segment_snapshot(incoming)

    reply = gm._build_rule_reply_message(
        {"repeat_action": RepeatAction.TRIM_LAST, "reply": "safe preview"},
        incoming,
        Message,
        MessageSegment,
    )

    assert _segment_snapshot(reply) == expected
    assert _segment_snapshot(incoming) == before


def test_repeat_trim_suppresses_empty_message():
    incoming = Message([MessageSegment.face(264)])

    reply = gm._build_rule_reply_message(
        {"repeat_action": RepeatAction.TRIM_LAST, "reply": ""},
        incoming,
        Message,
        MessageSegment,
    )

    assert reply is None
    assert _segment_snapshot(incoming) == [("face", {"id": "264"})]


def test_plain_rule_reply_cq_literal_stays_text():
    reply = gm._build_rule_reply_message(
        {"reply": "[CQ:at,qq=10001]"},
        Message([MessageSegment.text("trigger")]),
        Message,
        MessageSegment,
    )
    outbound = Message()
    outbound += reply

    assert _segment_snapshot(outbound) == [("text", {"text": "[CQ:at,qq=10001]"})]


async def test_qa_judge_receives_prior_human_mention(harness_factory, monkeypatch):
    h = harness_factory()
    monkeypatch.setattr(
        awakening_config_module, "_config",
        AwakeningConfig(defaults=AwakeningDefaults(qa_threshold=0.5)),
    )
    monkeypatch.setattr(gm, "fetch_mention_names", AsyncMock(return_value={"42": "小周"}))
    h.svc.quick_judge_detailed.return_value = QuickJudgeResult(
        text='{"score": 0.1}', outcome="ok", provider_id="prov", model="test-model",
    )

    await h.handle(DummyGroupEvent(DummyMessage([
        at_seg("42"), text_seg(" 然后我上传了文件"),
    ]), message_id="previous"))
    await h.handle(DummyGroupEvent(
        DummyMessage([text_seg("怎么识别")]), message_id="current",
    ))

    h.svc.quick_judge_detailed.assert_awaited_once()
    prompt = h.svc.quick_judge_detailed.await_args.args[0]
    assert "然后我上传了文件" in prompt
    assert "QQ42" in prompt and "当前发言人" in prompt and "距当前秒数" in prompt
    assert prompt.count("怎么识别") == 1
    h.svc.generate_reply.assert_not_awaited()
    assert h.recorder.sent == []


async def test_passive_trigger_excludes_current_message_from_context(harness_factory):
    h = harness_factory()
    h.awakening_state.bot_messages.add(
        100, "the Kubernetes deployment failed with ImagePullBackOff"
    )
    _seed_recent(h, ["早上好", "今天吃什么", "周末去哪玩"])

    event = DummyGroupEvent(DummyMessage([text_seg("Kubernetes ImagePullBackOff again?")]))
    await h.handle(event)

    h.svc.generate_reply.assert_awaited_once()
    kwargs = h.svc.generate_reply.await_args.kwargs
    # 现场补丁由 service 自取（list_patch 按 message_id 去重，集成测试覆盖），
    # 适配层不再传 recent_messages 快照
    assert "recent_messages" not in kwargs
    assert kwargs["prompt"].count("Kubernetes ImagePullBackOff again?") == 1
    assert kwargs["raw_user_text"] == "Kubernetes ImagePullBackOff again?"


async def test_explicit_trigger_keeps_pre_save_context(harness_factory):
    h = harness_factory(_llm_settings(allow_prefix=True))
    _seed_recent(h, ["早上好", "今天吃什么", "周末去哪玩"])

    event = DummyGroupEvent(DummyMessage([text_seg("/ai Kubernetes 部署怎么样")]))
    await h.handle(event)

    h.svc.generate_reply.assert_awaited_once()
    kwargs = h.svc.generate_reply.await_args.kwargs
    assert "recent_messages" not in kwargs  # service 自取补丁
    assert kwargs["prompt"] == "Kubernetes 部署怎么样"
    h.svc.quick_judge_detailed.assert_not_awaited()


async def test_voice_transcript_can_hit_passive_trigger(harness_factory):
    h = harness_factory()
    h.awakening_state.bot_messages.add(100, "Kubernetes ImagePullBackOff warnings")
    _seed_recent(h, ["早上好"])

    message = DummyMessage(
        [record_seg("voice.silk", text="Kubernetes ImagePullBackOff 又 warnings 了吗")]
    )
    await h.handle(DummyGroupEvent(message))

    h.svc.quick_judge_detailed.assert_awaited_once()
    h.svc.generate_reply.assert_awaited_once()
    kwargs = h.svc.generate_reply.await_args.kwargs
    assert "[语音转文字：Kubernetes ImagePullBackOff 又 warnings 了吗]" in kwargs["prompt"]
    assert kwargs["prompt"].count("Kubernetes ImagePullBackOff") == 1
    assert "recent_messages" not in kwargs  # service 自取补丁
    assert kwargs["raw_user_text"] == "Kubernetes ImagePullBackOff 又 warnings 了吗"


async def test_passive_rules_receive_safe_text_and_separate_repeat_fingerprint(harness_factory):
    h = harness_factory()
    message = DummyMessage([
        text_seg("玩"),
        at_seg("10001"),
        text_seg("玩的"),
    ])

    await h.handle(DummyGroupEvent(message))

    h.svc.generate_reply.assert_not_awaited()
    gm.resolve_reply.assert_awaited_once()
    args, kwargs = gm.resolve_reply.await_args
    assert "[CQ:" not in args[0]
    assert "@" in args[0]
    assert kwargs["repeat_fingerprint"] == "玩[CQ:at,qq=10001]玩的"


async def test_face_segment_does_not_enter_passive_rule_text(harness_factory):
    h = harness_factory()
    message = DummyMessage([text_seg("我喜欢"), face_seg()])

    await h.handle(DummyGroupEvent(message))

    gm.resolve_reply.assert_awaited_once()
    args, kwargs = gm.resolve_reply.await_args
    assert args[0] == "我喜欢"
    assert kwargs["repeat_fingerprint"] == "我喜欢[CQ:face]"


async def test_empty_trimmed_repeat_does_not_send_or_consume_rate_limit(harness_factory):
    h = harness_factory()
    gm.resolve_reply.return_value = {
        "repeat_action": RepeatAction.TRIM_LAST,
        "reply": "",
        "rate_limit_key": "repeat_trim_last",
        "rule_name": "repeat_trim_last",
    }

    await h.handle(DummyGroupEvent(DummyMessage([face_seg()])))

    assert h.recorder.sent == []
    assert h.rate_limiter.allow_calls == []


# ── 1.15.2：bot 自产消息入归档（不进触发/统计链路） ────────────────────────


async def test_self_message_archived_without_trigger(harness_factory, monkeypatch):
    """自消息只入归档：record_chat_message 收到全参，LLM/快判不被触碰。"""
    h = harness_factory()
    recorded: list = []
    monkeypatch.setattr(gm, "record_chat_message", lambda *a, **k: recorded.append((a, k)))

    event = DummyGroupEvent(
        DummyMessage([text_seg("bot 自产言论")]), user_id=999, self_id=999
    )
    await h.handle(event)

    assert len(recorded) == 1
    args, kwargs = recorded[0]
    assert args[0] == 100
    assert args[1] == 999
    assert args[2] == "Alice"  # harness 打桩 get_sender_name → 固定返回
    assert args[3] == "bot 自产言论"
    assert kwargs.get("message_id") == "m1"
    h.svc.generate_reply.assert_not_awaited()
    h.svc.quick_judge_detailed.assert_not_awaited()


async def test_self_message_archive_failure_does_not_propagate(harness_factory, monkeypatch):
    """归档写入抛错时 handler 静默返回（不阻断消息主链路）。"""
    h = harness_factory()

    def boom(*args, **kwargs):
        raise RuntimeError("archive down")

    monkeypatch.setattr(gm, "record_chat_message", boom)

    event = DummyGroupEvent(
        DummyMessage([text_seg("x")]), user_id=999, self_id=999
    )
    await h.handle(event)  # 不抛即通过

    h.svc.generate_reply.assert_not_awaited()


async def test_group_identity_index_used_for_at_rendering_and_mentioned_ids(
    harness_factory, monkeypatch
):
    """入口渲染用群合并身份索引：@ 已登记成员渲染标准身份、mentioned_qq_ids 随 prompt 传服务层。"""
    from quickquip.llm.identity import IdentityEntry, IdentityIndex

    group_index = IdentityIndex(
        entries=[
            IdentityEntry(canonical_name="镜子", qq_ids=["2002"], aliases=[], note=""),
        ]
    )
    group_index._build_indexes()

    h = harness_factory(_llm_settings(allow_at=True, allow_prefix=False))
    h.svc.group_identities = lambda group_id: group_index

    async def _no_fetch(bot, group_id, qqs, *, is_registered):
        return {}

    monkeypatch.setattr(gm, "fetch_mention_names", _no_fetch)

    event = DummyGroupEvent(
        DummyMessage([at_seg("2002"), text_seg(" 看看这个"), at_seg("3003")])
    )
    event.to_me = True
    await h.handle(event)

    h.svc.generate_reply.assert_awaited_once()
    kwargs = h.svc.generate_reply.await_args.kwargs
    assert "@镜子" in kwargs["prompt"]
    assert kwargs["mentioned_qq_ids"] == ["2002", "3003"]


async def test_unregistered_at_falls_back_to_member_card(harness_factory, monkeypatch):
    """未登记 @ 退化群名片：卡片预取注入 mention_names，渲染 @名片 而非 @QQ 数字。"""
    h = harness_factory(_llm_settings(allow_at=True, allow_prefix=False))

    async def _fetch(bot, group_id, qqs, *, is_registered):
        assert "3003" in qqs
        return {"3003": "小透明"}

    monkeypatch.setattr(gm, "fetch_mention_names", _fetch)

    event = DummyGroupEvent(DummyMessage([at_seg("3003"), text_seg(" 在吗")]))
    event.to_me = True
    await h.handle(event)

    h.svc.generate_reply.assert_awaited_once()
    kwargs = h.svc.generate_reply.await_args.kwargs
    assert "@小透明" in kwargs["prompt"]
    assert "@QQ3003" not in kwargs["prompt"]


# ── 出站引用与艾特（llm_quote_reply / llm_at_mention） ────────────────


@pytest.fixture(autouse=True)
def _clean_mention_cooldowns():
    reset_mention_cooldowns()
    yield
    reset_mention_cooldowns()


def _snap_with_jingzi():
    from quickquip.common.identity_sources import IdentitySnapshot
    from quickquip.llm.identity import IdentityEntry, IdentityIndex

    index = IdentityIndex(
        entries=[
            IdentityEntry(canonical_name="镜子", qq_ids=["2002"], aliases=[], note=""),
        ]
    )
    index._build_indexes()
    return IdentitySnapshot(index=index, names={})


@pytest.mark.parametrize("explicit", [True, False], ids=["explicit", "passive"])
@pytest.mark.parametrize("quote_enabled", [True, False], ids=["default", "disabled"])
async def test_quote_switch_controls_each_turn_and_final_reply(
    harness_factory, monkeypatch, explicit, quote_enabled,
):
    h = harness_factory(_llm_settings(allow_prefix=explicit))
    h.svc.config.runtime.reply_send_interval_ms = 0
    switches = GroupRuleSwitch()
    monkeypatch.setattr(gm, "rule_switch", switches)
    if not quote_enabled:
        assert switches.disable(100, "llm_quote_reply")

    if explicit:
        text = "/ai 你好"
    else:
        h.awakening_state.bot_messages.add(
            100, "the Kubernetes deployment failed with ImagePullBackOff"
        )
        _seed_recent(h, ["早上好", "今天吃什么"])
        text = "Kubernetes ImagePullBackOff again?"

    batches = (("第一轮第一段", "第一轮第二段"), ("第二轮第一段", "第二轮第二段"))

    async def generate_reply(*, delivery_sink, **kwargs):
        for turn, chunks in enumerate(batches):
            async with delivery_sink.turn_batch() as send:
                for index, chunk in enumerate(chunks):
                    await send(f"chunk-{turn}-{index}", {"text": chunk})
        return {"reply": "最终答复", "llm_used": True}

    h.svc.generate_reply.side_effect = generate_reply
    event = DummyGroupEvent(DummyMessage([text_seg(text)]), message_id="12345")
    await h.handle(event)

    h.svc.generate_reply.assert_awaited_once()
    quote = [("reply", {"id": "12345"})] if quote_enabled else []
    assert [_segment_snapshot(message) for message in h.recorder.sent] == [
        [*quote, ("text", {"text": "第一轮第一段"})],
        [("text", {"text": "第一轮第二段"})],
        [*quote, ("text", {"text": "第二轮第一段"})],
        [("text", {"text": "第二轮第二段"})],
        [*quote, ("text", {"text": "最终答复"})],
    ]


def _enable_at_mention(h, monkeypatch):
    """名字通道公共装配：登记「镜子」的身份快照 + 模型输出「@名字」。"""
    snapshot = _snap_with_jingzi()
    monkeypatch.setattr(
        gm, "stored_identities", SimpleNamespace(snapshot=lambda gid: snapshot)
    )
    h.svc.generate_reply.return_value = {
        "reply": "@镜子 说得对",
        "llm_used": True,
        "provider_id": "prov",
        "model": "test-model",
    }


async def test_at_mention_resolves_registered_name(harness_factory, monkeypatch):
    """llm_at_mention 开启：模型输出「@名字」转成真实 at 段。"""
    h = harness_factory(_llm_settings(allow_prefix=True))
    _enable_at_mention(h, monkeypatch)

    event = DummyGroupEvent(
        DummyMessage([text_seg("/ai 评价一下")]), message_id="12345"
    )
    await h.handle(event)

    sent = h.recorder.sent[-1]
    kinds = [(seg.type, dict(seg.data)) for seg in sent]
    assert ("at", {"qq": "2002"}) in kinds


@pytest.mark.parametrize("message_id", [None, 0, " "])
async def test_missing_send_receipt_does_not_consume_mention_cooldown(
    harness_factory, monkeypatch, message_id,
):
    h = harness_factory(_llm_settings(allow_prefix=True))
    _enable_at_mention(h, monkeypatch)

    async def send(message):
        h.recorder.sent.append(message)
        return {"message_id": message_id}

    monkeypatch.setattr(h.recorder, "send", send)
    for event_id in ("12345", "12346"):
        await h.handle(DummyGroupEvent(
            DummyMessage([text_seg("/ai 评价一下")]), message_id=event_id,
        ))
    for sent in h.recorder.sent[-2:]:
        assert any(seg.type == "at" and seg.data["qq"] == "2002" for seg in sent)


async def test_at_mention_switch_off_keeps_name_as_text(harness_factory, monkeypatch):
    """llm_at_mention 关闭：「@名字」保留为纯文本。"""
    h = harness_factory(_llm_settings(allow_prefix=True))
    monkeypatch.setattr(gm, "rule_switch", FakeRuleSwitch(disabled={"llm_at_mention"}))
    _enable_at_mention(h, monkeypatch)

    event = DummyGroupEvent(
        DummyMessage([text_seg("/ai 评价一下")]), message_id="12345"
    )
    await h.handle(event)

    sent = h.recorder.sent[-1]
    assert all(seg.type != "at" for seg in sent)
    text = "".join(seg.data.get("text", "") for seg in sent)
    assert "@镜子 说得对" in text


# ── 显式 LLM 限流：按群隔离、可观测性（日志 + BOT_ACTION_TRACE）与冷却提示 ──


async def test_explicit_llm_rate_limit_isolates_groups_and_notifies_with_cooldown(
    harness_factory, monkeypatch, caplog,
):
    import quickquip.adapters.nonebot._llm_reply as llm_reply_module
    from quickquip.common.rate_limit import KeyedRateLimiter

    llm_reply_module.reset_rate_limit_notice_cooldowns()
    llm_reply_module.reset_delivery_throttle()
    try:
        h = harness_factory(_llm_settings(allow_prefix=True))
        h.svc.config.runtime.reply_send_interval_ms = 0
        limiter = KeyedRateLimiter(
            rule_limits={
                "llm_chat": {"global_limit": 2, "user_limit": 1, "scope": "group", "window": 60},
            },
            window_seconds=60,
        )
        monkeypatch.setattr(gm, "rate_limiter", limiter)
        traces: list[dict] = []
        monkeypatch.setattr(
            llm_reply_module,
            "log_bot_action_trace",
            lambda **kwargs: traces.append(kwargs) or {},
        )

        # Group 100: u1 and u2 fill global_limit=2.
        await h.handle(
            DummyGroupEvent(
                DummyMessage([text_seg("/ai 一")]), group_id=100, user_id=1, message_id="101",
            )
        )
        await h.handle(
            DummyGroupEvent(
                DummyMessage([text_seg("/ai 二")]), group_id=100, user_id=2, message_id="102",
            )
        )
        assert h.svc.generate_reply.await_count == 2
        sent_before = len(h.recorder.sent)

        # Group 100: u3 hits global_limit -> blocked, logged, traced, and sends one notice.
        with caplog.at_level("WARNING", logger=llm_reply_module.__name__):
            await h.handle(
                DummyGroupEvent(
                    DummyMessage([text_seg("/ai 三")]), group_id=100, user_id=3, message_id="103",
                )
            )
            # u4 also hits global_limit within cooldown -> blocked & traced, no duplicate notice.
            await h.handle(
                DummyGroupEvent(
                    DummyMessage([text_seg("/ai 四")]), group_id=100, user_id=4, message_id="104",
                )
            )

        assert h.svc.generate_reply.await_count == 2
        assert len(h.recorder.sent) == sent_before + 1
        notice_text = "".join(seg.data.get("text", "") for seg in h.recorder.sent[-1])
        assert "群内提问太密集" in notice_text
        assert len(traces) == 2
        assert all(t["outcome"] == "rate_limited" for t in traces)
        assert "reason=global_limit" in caplog.text

        # Group 200 stays unaffected by Group 100's saturation.
        await h.handle(
            DummyGroupEvent(
                DummyMessage([text_seg("/ai 别群")]), group_id=200, user_id=3, message_id="201",
            )
        )
        assert h.svc.generate_reply.await_count == 3
    finally:
        llm_reply_module.reset_rate_limit_notice_cooldowns()
        llm_reply_module.reset_delivery_throttle()


async def test_private_explicit_llm_rate_limit_isolates_users_and_notifies(monkeypatch, caplog):
    import quickquip.adapters.nonebot._llm_reply as llm_reply_module
    import quickquip.adapters.nonebot.private_messages as pm
    from quickquip.common.rate_limit import KeyedRateLimiter

    llm_reply_module.reset_rate_limit_notice_cooldowns()
    llm_reply_module.reset_delivery_throttle()
    try:
        recorder = RecordingMatcher()
        svc = _make_svc(_llm_settings(allow_prefix=True))
        svc.config.runtime.reply_send_interval_ms = 0
        svc.build_chat_scope_key = lambda cid, chat_type="private": f"private:{cid}"
        svc.get_chat_settings = lambda cid, chat_type="private": _llm_settings(enabled=True)
        svc.generate_private_reply = AsyncMock(
            return_value={
                "reply": "私聊回复",
                "llm_used": True,
                "provider_id": "prov",
                "model": "test-model",
            }
        )
        limiter = KeyedRateLimiter(
            rule_limits={
                "llm_chat": {"global_limit": 24, "user_limit": 1, "scope": "group", "window": 60},
            },
            window_seconds=60,
        )
        monkeypatch.setattr(pm, "_ensure_llm_bindings", lambda: None)
        monkeypatch.setattr(pm, "get_llm_service", lambda: svc)
        monkeypatch.setattr(pm, "message_deduper", FakeDedup())
        monkeypatch.setattr(pm, "rate_limiter", limiter)
        monkeypatch.setattr(pm, "recent_messages", RecentMessageBuffer())
        monkeypatch.setattr(pm, "get_sender_name", lambda event: "Alice")
        traces: list[dict] = []
        monkeypatch.setattr(
            llm_reply_module,
            "log_bot_action_trace",
            lambda **kwargs: traces.append(kwargs) or {},
        )

        pm.register_private_message_matcher(lambda **kwargs: recorder)
        handler = recorder.handlers[0]

        class DummyPrivateEvent:
            def __init__(self, text, user_id, message_id):
                self._msg = Message([MessageSegment.text(text)])
                self.group_id = None
                self.message_type = "private"
                self.user_id = user_id
                self.self_id = 999
                self.message_id = message_id
                self.reply = None

            def get_message(self):
                return self._msg

        await handler(None, DummyPrivateEvent("你好", user_id=11, message_id="p1"))
        assert svc.generate_private_reply.await_count == 1
        sent_before = len(recorder.sent)

        # Second hit by user 11 trips user_limit -> blocked, traced, sends notice once.
        with caplog.at_level("WARNING", logger=llm_reply_module.__name__):
            await handler(None, DummyPrivateEvent("再问一次", user_id=11, message_id="p2"))
            await handler(None, DummyPrivateEvent("第三次", user_id=11, message_id="p3"))

        assert svc.generate_private_reply.await_count == 1
        assert len(recorder.sent) == sent_before + 1
        assert len(traces) == 2
        assert all(t["outcome"] == "rate_limited" for t in traces)
        assert "reason=user_limit" in caplog.text

        # Another private user is unaffected.
        await handler(None, DummyPrivateEvent("换人问", user_id=22, message_id="p4"))
        assert svc.generate_private_reply.await_count == 2
    finally:
        llm_reply_module.reset_rate_limit_notice_cooldowns()
        llm_reply_module.reset_delivery_throttle()


async def test_rate_limit_notice_serializes_with_scope_send_lock(monkeypatch):
    import asyncio
    import quickquip.adapters.nonebot._llm_reply as llm_reply_module
    from quickquip.common.rate_limit import RateLimitDecision

    llm_reply_module.reset_rate_limit_notice_cooldowns()
    llm_reply_module.reset_delivery_throttle()
    try:
        monkeypatch.setattr(llm_reply_module, "log_bot_action_trace", lambda **kwargs: {})
        events: list[str] = []
        notice_entered = asyncio.Event()

        async def send_notice(message):
            events.append("notice")
            notice_entered.set()
            return {"message_id": "n1"}

        decision = RateLimitDecision(
            allowed=False,
            reason="user_limit",
            retry_after_seconds=12.0,
            user_used=4,
            user_limit=4,
            window_seconds=60,
        )

        # Hold the scope send lock as an active chunked reply would.
        async with llm_reply_module._scope_send_lock("100"):
            events.append("batch_start")
            task = asyncio.create_task(
                llm_reply_module.notify_llm_chat_rate_limited(
                    decision,
                    chat_type="group",
                    scope_key="100",
                    group_id=100,
                    user_id=7,
                    incoming_message_id="m7",
                    incoming_preview="/ai hi",
                    trigger_source="prefix",
                    source="group_message.explicit_llm",
                    send=send_notice,
                    Message=DummyMessage,
                    MessageSegment=DummySegment,
                    interval_ms=0,
                )
            )
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            assert not notice_entered.is_set()
            events.append("batch_end")

        sent = await task
        assert sent is True
        assert events == ["batch_start", "batch_end", "notice"]
    finally:
        llm_reply_module.reset_rate_limit_notice_cooldowns()
        llm_reply_module.reset_delivery_throttle()


@pytest.mark.asyncio
async def test_group_message_lazy_forward_expansion(harness_factory, monkeypatch):
    from tests.fixtures.onebot import forward_seg

    calls = []

    async def fake_extract(**kwargs):
        calls.append(kwargs)
        return "转发内容", ["https://example.test/f.png"]

    monkeypatch.setattr(gm, "extract_forward_content", fake_extract)

    # 1. Non-triggered group message -> never expands forward.
    h = harness_factory(_llm_settings(allow_prefix=True, trigger_prefix="/ai", allow_at=False))
    await h.handle(DummyGroupEvent(DummyMessage([forward_seg("fid1"), text_seg("普通群聊")])))
    assert calls == []

    # 2. Triggered but llm_chat rule disabled -> never expands forward.
    monkeypatch.setattr(gm, "rule_switch", FakeRuleSwitch(disabled={"llm_chat"}))
    await h.handle(DummyGroupEvent(DummyMessage([text_seg("/ai 看下"), forward_seg("fid2")])))
    assert calls == []

    # 3. Triggered and enabled, but roll_reply returns False -> never expands forward.
    monkeypatch.setattr(gm, "rule_switch", FakeRuleSwitch())
    monkeypatch.setattr(gm, "roll_reply", lambda *a, **k: False)
    await h.handle(DummyGroupEvent(DummyMessage([text_seg("/ai 看下"), forward_seg("fid3")])))
    assert calls == []

    # 4. Triggered, enabled, roll passes, rate limited -> never expands forward.
    monkeypatch.setattr(gm, "roll_reply", lambda *a, **k: True)
    monkeypatch.setattr(
        gm,
        "check_llm_chat_rate_limit",
        lambda *a, **k: SimpleNamespace(allowed=False, retry_after=5.0, rule_name="llm_chat"),
    )
    monkeypatch.setattr(gm, "notify_llm_chat_rate_limited", AsyncMock())
    await h.handle(DummyGroupEvent(DummyMessage([text_seg("/ai 看下"), forward_seg("fid4")])))
    assert calls == []

    # 5. All gates pass -> expands forward once and passes it to generate_reply.
    monkeypatch.setattr(
        gm,
        "check_llm_chat_rate_limit",
        lambda *a, **k: SimpleNamespace(allowed=True),
    )
    await h.handle(DummyGroupEvent(DummyMessage([text_seg("/ai 看下"), forward_seg("fid5")])))
    assert len(calls) == 1
    assert h.svc.generate_reply.await_args.kwargs["forward_text"] == "转发内容"
    assert h.svc.generate_reply.await_args.kwargs["forward_image_urls"] == [
        "https://example.test/f.png"
    ]


@pytest.mark.asyncio
async def test_private_message_lazy_forward_and_empty_bare_forward(monkeypatch):
    import quickquip.adapters.nonebot.private_messages as pm
    from tests.fixtures.onebot import forward_seg

    settings = _llm_settings(enabled=True, allow_prefix=False, allow_at=False)
    identities = IdentityIndex()
    svc = SimpleNamespace(
        identities=identities,
        config=SimpleNamespace(load_error=None, personas={}),
        build_chat_scope_key=lambda uid, chat_type="private": f"private:{uid}",
        get_chat_settings=lambda uid, chat_type="private": settings,
        generate_private_reply=AsyncMock(
            return_value={"reply": "收到", "llm_used": True, "provider_id": "p", "model": "m"}
        ),
        store=SimpleNamespace(update_last_assistant_message_id=lambda *a, **k: None),
    )
    recorder = RecordingMatcher()
    forward_calls = []

    async def fake_extract(**kwargs):
        forward_calls.append(kwargs)
        msg = kwargs.get("message")
        fid = getattr(msg[0], "data", {}).get("id") if msg else None
        return ("", []) if fid == "empty" else ("展开了", [])

    monkeypatch.setattr(pm, "_ensure_llm_bindings", lambda: None)
    monkeypatch.setattr(pm, "get_llm_service", lambda: svc)
    monkeypatch.setattr(pm, "message_deduper", FakeDedup())
    monkeypatch.setattr(pm, "rate_limiter", FakeRateLimiter())
    monkeypatch.setattr(pm, "recent_messages", RecentMessageBuffer())
    monkeypatch.setattr(pm, "get_sender_name", lambda event: "Alice")
    monkeypatch.setattr(pm, "transcribe_message_records", AsyncMock(return_value=[]))
    monkeypatch.setattr(pm, "extract_forward_content", fake_extract)
    monkeypatch.setattr(pm, "notify_llm_chat_rate_limited", AsyncMock())
    monkeypatch.setattr(pm, "send_final_reply", AsyncMock(return_value={"message_id": "1"}))
    monkeypatch.setattr(pm, "record_final_receipt", lambda *a, **k: None)

    pm.register_private_message_matcher(lambda **kw: recorder)
    handler = recorder.handlers[0]

    def _dm_event(msg):
        return SimpleNamespace(
            group_id=None,
            message_type="private",
            user_id=7,
            self_id=999,
            message_id="dm1",
            reply=None,
            get_message=lambda: msg,
        )

    # 1. Rate-limited bare forward -> never expands forward.
    monkeypatch.setattr(pm, "roll_reply", lambda *a, **k: True)
    monkeypatch.setattr(
        pm,
        "check_llm_chat_rate_limit",
        lambda *a, **k: SimpleNamespace(allowed=False, retry_after=5.0, rule_name="llm_chat"),
    )
    await handler(None, _dm_event(DummyMessage([forward_seg("blocked")])))
    assert forward_calls == []
    svc.generate_private_reply.assert_not_awaited()

    # 2. Bare forward that expands to empty -> does not invoke LLM.
    monkeypatch.setattr(
        pm,
        "check_llm_chat_rate_limit",
        lambda *a, **k: SimpleNamespace(allowed=True),
    )
    await handler(None, _dm_event(DummyMessage([forward_seg("empty")])))
    assert len(forward_calls) == 1
    svc.generate_private_reply.assert_not_awaited()

    # 3. Bare forward that expands non-empty -> invokes LLM with expanded content.
    await handler(None, _dm_event(DummyMessage([forward_seg("ok")])))
    assert len(forward_calls) == 2
    svc.generate_private_reply.assert_awaited_once()
    assert svc.generate_private_reply.await_args.kwargs["forward_text"] == "展开了"
