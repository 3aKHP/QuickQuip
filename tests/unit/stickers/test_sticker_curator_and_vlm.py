"""PR 2 测试：Format-3 配置与校验、StickerVlmJudge 与 StickerCurator 旁路五道漏斗。"""

from __future__ import annotations

import asyncio
import io
from pathlib import Path

from PIL import Image
import pytest

from quickquip.llm.config import LLMConfig, ProviderConfig, RuntimeConfig
from quickquip.llm.config_document import (
    compile_document,
    dependencies,
    empty_document,
    restore_runtime_defaults,
    validate_document,
)
from quickquip.llm.config_errors import ConfigError
from quickquip.llm.config_preflight import validate_runtime_configuration
from quickquip.llm.config_service import ConfigService
from quickquip.llm.config_store import ConfigStore, expected_schema_objects
from quickquip.llm.sticker_vlm import parse_vlm_verdict, resolve_sticker_vlm_route
from quickquip.stickers.config import StickersConfig
from quickquip.stickers.curator import (
    ObservedMediaItem,
    StickerCurator,
    StickerVlmVerdict,
)
from quickquip.stickers.service import StickerService
from quickquip.stickers.store import StickerStore


def _png_bytes(
    color: tuple[int, int, int] = (200, 120, 80), size: tuple[int, int] = (64, 64)
) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


def _base_doc_with_provider(*, vision: bool = True) -> dict:
    doc = empty_document()
    doc["providers"].append(
        {
            "id": "p1",
            "protocol": "openai",
            "base_url": "https://api.example.com/v1",
            "api_key_env": "TEST_API_KEY",
            "default_model": "m1",
            "enabled": True,
            "models": [
                {
                    "model": "m1",
                    "enabled": True,
                    "vision": vision,
                    "context_window": 32768,
                    "parameters": {},
                },
                {
                    "model": "m-novis",
                    "enabled": True,
                    "vision": False,
                    "context_window": 32768,
                    "parameters": {},
                },
            ],
            "aliases": [],
            "parameters": {},
        }
    )
    doc["settings"]["runtime"]["default_provider"] = "p1"
    return doc


# ── 配置与 Format-3 校验 ──────────────────────────────────────────────────────


def test_stickers_config_document_only_no_schema_table(tmp_path: Path):
    objs = expected_schema_objects()
    assert ("table", "stickers_settings") not in objs

    db = tmp_path / "config.db"
    store = ConfigStore(db)
    doc = _base_doc_with_provider()
    doc["settings"]["stickers"]["enabled"] = True
    doc["settings"]["runtime"]["animated_media_collage_enabled"] = False
    store.create(doc)
    store.verify()
    loaded = ConfigService(db).read("draft")["document"]
    assert loaded["settings"]["stickers"]["enabled"] is True
    assert loaded["settings"]["runtime"]["animated_media_collage_enabled"] is False


def test_restore_runtime_defaults_backfills_stickers_and_collage():
    doc = empty_document()
    doc["settings"].pop("stickers")
    doc["settings"]["runtime"].pop("animated_media_collage_enabled")
    restore_runtime_defaults(doc)
    assert doc["settings"]["stickers"]["enabled"] is False
    assert doc["settings"]["stickers"]["capture_scope"] == "emoji_only"
    assert doc["settings"]["runtime"]["animated_media_collage_enabled"] is True


def test_validate_document_rejects_vlm_model_without_provider_and_non_vision():
    doc = _base_doc_with_provider()
    doc["settings"]["stickers"]["vlm_model"] = "m1"
    with pytest.raises(ConfigError) as exc_info:
        validate_document(doc, check_skills_filesystem=False)
    assert exc_info.value.field_path == "settings.stickers.vlm_provider_id"

    doc2 = _base_doc_with_provider()
    doc2["settings"]["stickers"]["vlm_provider_id"] = "p1"
    doc2["settings"]["stickers"]["vlm_model"] = "m-novis"
    with pytest.raises(ConfigError) as exc_info2:
        validate_document(doc2, check_skills_filesystem=False)
    assert exc_info2.value.code == "vision_required"


def test_dependencies_and_preflight_for_stickers_vlm(tmp_path: Path):
    doc = _base_doc_with_provider()
    doc["settings"]["stickers"]["vlm_provider_id"] = "p1"
    doc["settings"]["stickers"]["vlm_model"] = "m1"
    validated = validate_document(doc, check_skills_filesystem=False)
    edges = dependencies(validated)
    assert any(
        e["field_path"] == "settings.stickers"
        and e["target"] == {"provider_id": "p1", "model": "m1"}
        for e in edges
    )

    cfg = compile_document(validated, config_dir=tmp_path, check_skills_filesystem=False)
    validate_runtime_configuration(
        cfg, validated, environment={"TEST_API_KEY": "sk-test"}, config_dir=tmp_path
    )


# ── VLM 路由解析与输出解析 ────────────────────────────────────────────────────


def test_resolve_sticker_vlm_route_skips_non_vision():
    p_novis = ProviderConfig(
        id="novis",
        protocol="openai",
        base_url="https://a.example/v1",
        api_key_env="K",
        default_model="text-only",
        models=["text-only"],
        non_vision_models=["text-only"],
    )
    p_vis = ProviderConfig(
        id="vis",
        protocol="openai",
        base_url="https://b.example/v1",
        api_key_env="K",
        default_model="vision-m",
        models=["vision-m"],
        non_vision_models=[],
    )
    cfg = LLMConfig(
        runtime=RuntimeConfig(default_provider="vis"),
        stickers=StickersConfig(vlm_provider_id="novis", vlm_model="text-only"),
        providers={"novis": p_novis, "vis": p_vis},
    )
    route = resolve_sticker_vlm_route(cfg)
    assert route is not None
    prov, model = route
    assert prov.id == "vis"
    assert model == "vision-m"


def test_parse_vlm_verdict_fences_reject_transient_and_no_emotion_false_positive():
    v_ok = parse_vlm_verdict(
        '```json\n{"accept": true, "label": "无奈猫猫", "desc": "一只满脸无奈不知道怎么办的猫",'
        ' "tags": ["无奈", "不知道", "抱歉"], "emotion": "无奈", "use_when": "无语摊手时"}\n```'
    )
    assert v_ok.status == "accept"
    assert v_ok.label == "无奈猫猫"
    assert v_ok.emotion == "无奈"
    assert "不知道" in v_ok.tags

    v_rej = parse_vlm_verdict('{"accept": false, "reason": "real_photo"}')
    assert v_rej.status == "reject"
    assert v_rej.reason == "real_photo"

    v_bad = parse_vlm_verdict("不好意思，无法读取图片内容，画面全黑")
    assert v_bad.status == "transient_error"
    assert v_bad.reason == "vision_unreadable"

    v_broken = parse_vlm_verdict("not json at all")
    assert v_broken.status == "transient_error"
    assert v_broken.reason == "invalid_json"


# ── StickerCurator 旁路五道漏斗、撤回与容错分层 ───────────────────────────────


class _FakeJudge:
    def __init__(self, verdict: StickerVlmVerdict):
        self.verdict = verdict
        self.calls: list[dict] = []

    async def judge_sticker(self, **kwargs) -> StickerVlmVerdict:
        self.calls.append(kwargs)
        return self.verdict


class _FakeRecallChecker:
    def __init__(self) -> None:
        self.recalled: set[tuple[str, str]] = set()

    def is_recalled(self, scope_key: str, message_id: str) -> bool:
        return (scope_key, message_id) in self.recalled


async def _make_curator(tmp_path: Path, verdict: StickerVlmVerdict, cfg: StickersConfig):
    store = StickerStore(tmp_path / "stickers.db", tmp_path / "stickers")
    svc = StickerService(store, is_sensitive_blocked=lambda text, scope: "违禁词" in text)
    raw = _png_bytes()

    async def _fake_download(url: str) -> bytes:
        return raw

    svc.download_image_bytes = _fake_download  # type: ignore[method-assign]
    judge = _FakeJudge(verdict)
    recall = _FakeRecallChecker()
    curator = StickerCurator(
        svc,
        get_config=lambda: cfg,
        vlm_judge=judge,
        recall_checker=recall,
    )
    await curator.startup()
    return store, svc, judge, recall, curator


async def test_curator_five_stage_funnel_and_recall_revokes_heat(tmp_path: Path):
    cfg = StickersConfig(
        enabled=True,
        auto_collect_enabled=True,
        capture_scope="emoji_only",
        auto_min_seen_count=2,
        auto_min_unique_senders=2,
        auto_group_cooldown_seconds=0,
    )
    store, svc, judge, recall, curator = await _make_curator(
        tmp_path,
        StickerVlmVerdict(
            status="accept",
            label="自动猫猫",
            desc="开心猫猫",
            tags=("猫", "开心"),
            emotion="开心",
            use_when="庆祝时",
        ),
        cfg,
    )
    try:
        # 非表情图在 emoji_only 下被漏斗 1 过滤
        n0 = curator.observe_message(
            scope_key="g1",
            user_id="u1",
            message_id="m0",
            candidates=[
                ObservedMediaItem(
                    url="https://x/a.png", media_key="k0", is_emoji_segment=False
                )
            ],
        )
        assert n0 == 0

        # 第 1 个发送者发送 → 热度未达标
        cand = ObservedMediaItem(url="https://x/e.png", media_key="k1", is_emoji_segment=True)
        assert (
            curator.observe_message(
                scope_key="g1", user_id="u1", message_id="m1", candidates=[cand]
            )
            == 0
        )
        # 撤回 m1 → 热度被撤销，第 2 个发送者再发仍只有 1 次热度，不会入队
        curator.notify_recall("g1", "m1")
        assert (
            curator.observe_message(
                scope_key="g1", user_id="u2", message_id="m2", candidates=[cand]
            )
            == 0
        )
        # 第 3 个发送者再发 → 满足 2 次 & 2 个不同发送者，入队并完成入库
        assert (
            curator.observe_message(
                scope_key="g1", user_id="u3", message_id="m3", candidates=[cand]
            )
            == 1
        )

        assert curator._queue is not None
        await asyncio.wait_for(curator._queue.join(), timeout=5.0)
        assert len(judge.calls) == 1
        rec = store.get_by_label("g1", "自动猫猫")
        assert rec is not None
        assert rec.source_kind == "auto"
        assert rec.status == "active"
    finally:
        await curator.shutdown(timeout=2.0)


async def test_curator_transient_error_uses_short_cooldown_not_30d_negative(tmp_path: Path):
    cfg = StickersConfig(
        enabled=True,
        auto_collect_enabled=True,
        auto_min_seen_count=1,
        auto_min_unique_senders=1,
        auto_group_cooldown_seconds=0,
    )
    store, _, _, _, curator = await _make_curator(
        tmp_path,
        StickerVlmVerdict(status="transient_error", reason="timeout"),
        cfg,
    )
    try:
        cand = ObservedMediaItem(url="https://x/t.png", media_key="kt", is_emoji_segment=True)
        assert (
            curator.observe_message(
                scope_key="g1", user_id="u1", message_id="m1", candidates=[cand]
            )
            == 1
        )
        assert curator._queue is not None
        await asyncio.wait_for(curator._queue.join(), timeout=5.0)
        negs, total = store.list_negatives(scope_key="g1")
        assert total == 1 and len(negs) == 1
        assert negs[0].reason == "transient_cooldown"
        assert 1000 <= (negs[0].expires_at - negs[0].created_at) <= 1300
    finally:
        await curator.shutdown(timeout=2.0)


async def test_curator_reject_writes_long_negative_and_recovers_global_24h_budget(tmp_path: Path):
    cfg = StickersConfig(
        enabled=True,
        auto_collect_enabled=True,
        auto_min_seen_count=1,
        auto_min_unique_senders=1,
        auto_group_cooldown_seconds=0,
        auto_global_daily_limit=1,
    )
    store, svc, judge, _, curator = await _make_curator(
        tmp_path,
        StickerVlmVerdict(status="reject", reason="qr_code"),
        cfg,
    )
    try:
        cand = ObservedMediaItem(url="https://x/r.png", media_key="kr", is_emoji_segment=True)
        assert (
            curator.observe_message(
                scope_key="g1", user_id="u1", message_id="m1", candidates=[cand]
            )
            == 1
        )
        assert curator._queue is not None
        await asyncio.wait_for(curator._queue.join(), timeout=5.0)
        negs, total = store.list_negatives(scope_key="g1")
        assert total == 1 and len(negs) == 1
        assert negs[0].reason == "qr_code"
    finally:
        await curator.shutdown(timeout=2.0)

    # 重启新 curator：从 DB 恢复近 24h 全局配额（已用 1 / 上限 1），应阻止继续入队
    curator2 = StickerCurator(svc, get_config=lambda: cfg, vlm_judge=judge)
    await curator2.startup()
    try:
        cand2 = ObservedMediaItem(url="https://x/r2.png", media_key="kr2", is_emoji_segment=True)
        assert (
            curator2.observe_message(
                scope_key="g2", user_id="u2", message_id="m2", candidates=[cand2]
            )
            == 0
        )
    finally:
        await curator2.shutdown(timeout=2.0)


# ── LLMStickerVlmJudge.judge_sticker 边界测试 ────────────────────────────────


async def test_vlm_judge_uses_background_priority_yields_when_busy_and_handles_errors():
    from quickquip.llm.provider.base import LLMProviderError, LLMResponse
    from quickquip.llm.provider.scheduler import (
        CallPriority,
        current_call_priority,
        provider_slot_pool,
    )
    from quickquip.llm.sticker_vlm import LLMStickerVlmJudge

    provider = ProviderConfig(
        id="vis-judge-test",
        protocol="openai",
        base_url="https://v.example/v1",
        api_key_env="K",
        default_model="v1",
        models=["v1"],
        max_concurrency=1,
    )
    cfg = LLMConfig(
        runtime=RuntimeConfig(default_provider="vis-judge-test"),
        stickers=StickersConfig(vlm_timeout_seconds=10.0),
        providers={"vis-judge-test": provider},
    )
    seen_priorities: list[CallPriority] = []

    class _FakeClient:
        def __init__(self, outcome):
            self._outcome = outcome

        async def complete(self, req):
            seen_priorities.append(current_call_priority())
            if isinstance(self._outcome, Exception):
                raise self._outcome
            return LLMResponse(text=self._outcome, model=req.model)

    # 1. 正常调用：须在 CallPriority.BACKGROUND 下执行
    judge_ok = LLMStickerVlmJudge(
        lambda: cfg,
        client_builder=lambda prov, **kw: _FakeClient(
            '{"accept": true, "label": "摸鱼猫", "desc": "摸鱼", "tags": ["摸鱼"], '
            '"emotion": "摸鱼", "use_when": "划水"}'
        ),
    )
    verdict = await judge_ok.judge_sticker(
        scope_key="g1",
        preview_bytes=_png_bytes(),
        is_animated=False,
        frame_count=1,
        preview_truncated=False,
        summary="[动画表情]",
        context_lines=["上班摸鱼中"],
    )
    assert verdict.status == "accept"
    assert verdict.label == "摸鱼猫"
    assert seen_priorities == [CallPriority.BACKGROUND]

    # 2. Provider 异常 → transient_error（不误写 30 天负库）
    judge_err = LLMStickerVlmJudge(
        lambda: cfg,
        client_builder=lambda prov, **kw: _FakeClient(LLMProviderError("rate limited")),
    )
    verdict_err = await judge_err.judge_sticker(
        scope_key="g1",
        preview_bytes=_png_bytes(),
        is_animated=False,
        frame_count=1,
        preview_truncated=False,
        summary="",
        context_lines=[],
    )
    assert verdict_err.status == "transient_error"
    assert verdict_err.reason == "provider_error"

    # 3. 并发槽已满且存在排队者 → 主动退让返回 provider_busy，不调客户端
    pool = provider_slot_pool("vis-judge-test", 1)
    pool.active = 1
    pool._waiters.append(object())  # type: ignore[arg-type]
    called = False
    try:
        def _fail_if_called(prov, **kw):
            nonlocal called
            called = True
            return _FakeClient("{}")

        judge_busy = LLMStickerVlmJudge(lambda: cfg, client_builder=_fail_if_called)
        verdict_busy = await judge_busy.judge_sticker(
            scope_key="g1",
            preview_bytes=_png_bytes(),
            is_animated=False,
            frame_count=1,
            preview_truncated=False,
            summary="",
            context_lines=[],
        )
        assert verdict_busy.status == "transient_error"
        assert verdict_busy.reason == "provider_busy"
        assert called is False
    finally:
        pool.active = 0
        pool._waiters.clear()
