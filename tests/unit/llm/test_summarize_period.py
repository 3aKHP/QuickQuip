from __future__ import annotations

from zoneinfo import ZoneInfo

import pytest

from quickquip.llm.config import LLMConfig, PersonaConfig, ProviderConfig, RuntimeConfig
from quickquip.llm.provider import LLMResponse
from quickquip.llm.summarize import generate_period_report


LOCAL_TZ = ZoneInfo("Asia/Shanghai")


class _StubClient:
    def __init__(self, response: LLMResponse):
        self.response = response
        self.requests: list = []

    async def complete(self, request):
        self.requests.append(request)
        return self.response


def _llm_config() -> LLMConfig:
    provider_a = ProviderConfig(
        id="a", protocol="openai", base_url="https://example.test/v1",
        api_key_env="A_KEY", default_model="m1", models=["m1"],
    )
    provider_b = ProviderConfig(
        id="b", protocol="openai", base_url="https://example.test/v1",
        api_key_env="B_KEY", default_model="m2", models=["m2"],
    )
    return LLMConfig(
        runtime=RuntimeConfig(default_provider="a", default_persona="default"),
        providers={"a": provider_a, "b": provider_b},
        personas={
            "default": PersonaConfig(
                id="default", display_name="默认", system_prompt="你是测试人格。"
            )
        },
    )




def _sample_messages(n: int = 5) -> list[dict]:
    return [
        {"ts": 1600000000.0 + i * 3600, "sender": f"u{i}", "text": f"消息{i}"} for i in range(n)
    ]


@pytest.mark.asyncio
async def test_period_report_success_first_provider(monkeypatch):
    """首个 provider 正常返回 stop 时直接采用。"""
    stub = _StubClient(LLMResponse(text="这是一份周报", model="m1", finish_reason="stop"))

    def _builder(provider):
        return stub

    monkeypatch.setattr("quickquip.llm.summarize.build_provider_client", _builder)

    content, model_used = await generate_period_report(
        _sample_messages(),
        PersonaConfig(id="default", display_name="默认", system_prompt="你是测试人格。"),
        "10001",
        period_label="2026 年第 24 周",
        period_kind="weekly",
        name_table={},
        length_hint=2000,
        model_cascade=["a/m1"],
        llm_config=_llm_config(),
        default_provider_id="a",
        default_model="m1",
        local_tz=LOCAL_TZ,
    )

    assert content == "这是一份周报"
    assert model_used == "a/m1"
    # period report 输出 token 上限应为 8192（日报为 16384）


@pytest.mark.asyncio
async def test_period_report_usage_scope_carries_persona(monkeypatch):
    calls: list[tuple] = []

    def _record(feature, **kwargs):
        calls.append((feature, kwargs))

    monkeypatch.setattr("quickquip.llm.summarize.set_usage_scope", _record)
    monkeypatch.setattr(
        "quickquip.llm.summarize.build_provider_client",
        lambda provider: _StubClient(LLMResponse(text="周报", model="m1", finish_reason="stop")),
    )

    await generate_period_report(
        _sample_messages(),
        PersonaConfig(id="archivist", display_name="档案员", system_prompt="你是测试人格。"),
        "10001",
        period_label="2026 年第 24 周",
        period_kind="weekly",
        name_table={},
        length_hint=2000,
        model_cascade=["a/m1"],
        llm_config=_llm_config(),
        default_provider_id="a",
        default_model="m1",
        local_tz=LOCAL_TZ,
    )

    assert len(calls) == 1
    feature, kwargs = calls[0]
    assert feature == "period_report"
    assert kwargs["group_id"] == "10001"
    assert kwargs["persona_id"] == "archivist"
    assert kwargs["run_id"]  # 每次生成携带非空 run_id


@pytest.mark.asyncio
async def test_daily_summary_usage_scope_carries_persona(monkeypatch):
    from quickquip.llm.config import DailySummaryConfig
    from quickquip.llm.summarize import generate_daily_summary

    calls: list[tuple] = []

    def _record(feature, **kwargs):
        calls.append((feature, kwargs))

    monkeypatch.setattr("quickquip.llm.summarize.set_usage_scope", _record)
    monkeypatch.setattr(
        "quickquip.llm.summarize.build_provider_client",
        lambda provider: _StubClient(LLMResponse(text="日报", model="m1", finish_reason="stop")),
    )

    await generate_daily_summary(
        _sample_messages(),
        PersonaConfig(id="archivist", display_name="档案员", system_prompt="你是测试人格。"),
        "10001",
        date_label="2026-06-14",
        name_table={},
        summary_config=DailySummaryConfig(),
        llm_config=_llm_config(),
        default_provider_id="a",
        default_model="m1",
        local_tz=LOCAL_TZ,
    )

    assert len(calls) == 1
    feature, kwargs = calls[0]
    assert feature == "summary"
    assert kwargs["group_id"] == "10001"
    assert kwargs["persona_id"] == "archivist"
    assert kwargs["run_id"]  # 每次生成携带非空 run_id


@pytest.mark.asyncio
async def test_period_report_cascade_on_provider_error(monkeypatch):
    """首个 provider 抛错时应级联到下一个。"""
    class _FailingClient:
        async def complete(self, request):
            from quickquip.llm.provider import LLMProviderError
            raise LLMProviderError("service unavailable")

    stub = _StubClient(LLMResponse(text="备用周报", model="m2", finish_reason="stop"))

    def _builder(provider):
        return _FailingClient() if provider.id == "a" else stub

    monkeypatch.setattr("quickquip.llm.summarize.build_provider_client", _builder)

    content, model_used = await generate_period_report(
        _sample_messages(),
        PersonaConfig(id="default", display_name="默认", system_prompt="你是测试人格。"),
        "10001",
        period_label="2026 年第 24 周",
        period_kind="weekly",
        name_table={},
        length_hint=2000,
        model_cascade=["a/m1", "b/m2"],
        llm_config=_llm_config(),
        default_provider_id="a",
        default_model="m1",
        local_tz=LOCAL_TZ,
    )

    assert content == "备用周报"
    assert model_used == "b/m2"


@pytest.mark.asyncio
async def test_period_report_cascade_on_non_normal_finish(monkeypatch):
    """首个 provider 返回非正常 finish_reason（如 SAFETY）时应级联。"""
    stubs = {
        "a": _StubClient(LLMResponse(text="残稿", model="m1", finish_reason="SAFETY")),
        "b": _StubClient(LLMResponse(text="完整周报", model="m2", finish_reason="stop")),
    }

    def _builder(provider):
        return stubs[provider.id]

    monkeypatch.setattr("quickquip.llm.summarize.build_provider_client", _builder)

    content, model_used = await generate_period_report(
        _sample_messages(),
        PersonaConfig(id="default", display_name="默认", system_prompt="你是测试人格。"),
        "10001",
        period_label="2026 年第 24 周",
        period_kind="weekly",
        name_table={},
        length_hint=2000,
        model_cascade=["a/m1", "b/m2"],
        llm_config=_llm_config(),
        default_provider_id="a",
        default_model="m1",
        local_tz=LOCAL_TZ,
    )

    assert content == "完整周报"
    assert model_used == "b/m2"


@pytest.mark.asyncio
async def test_period_report_all_fail_raises(monkeypatch):
    """所有 provider 都失败时应抛 RuntimeError。"""
    class _FailingClient:
        async def complete(self, request):
            from quickquip.llm.provider import LLMProviderError
            raise LLMProviderError("down")

    monkeypatch.setattr("quickquip.llm.summarize.build_provider_client", lambda p: _FailingClient())

    with pytest.raises(RuntimeError, match="所有模型均调用失败"):
        await generate_period_report(
            _sample_messages(),
            PersonaConfig(id="default", display_name="默认", system_prompt="你是测试人格。"),
            "10001",
            period_label="2026 年第 24 周",
            period_kind="weekly",
            name_table={},
            length_hint=2000,
            model_cascade=["a/m1", "b/m2"],
            llm_config=_llm_config(),
            default_provider_id="a",
            default_model="m1",
            local_tz=LOCAL_TZ,
        )


@pytest.mark.asyncio
async def test_period_report_at_default_placeholder(monkeypatch):
    """cascade 中的 @default 占位符应解析为 default provider/model。"""
    stub = _StubClient(LLMResponse(text="默认周报", model="m1", finish_reason="stop"))

    def _builder(provider):
        return stub

    monkeypatch.setattr("quickquip.llm.summarize.build_provider_client", _builder)

    content, model_used = await generate_period_report(
        _sample_messages(),
        PersonaConfig(id="default", display_name="默认", system_prompt="你是测试人格。"),
        "10001",
        period_label="2026 年 6 月",
        period_kind="monthly",
        name_table={},
        length_hint=2500,
        model_cascade=["@default"],
        llm_config=_llm_config(),
        default_provider_id="a",
        default_model="m1",
        local_tz=LOCAL_TZ,
    )

    assert content == "默认周报"
    assert model_used == "a/m1"


@pytest.mark.asyncio
async def test_period_report_prompt_contains_period_context(monkeypatch):
    """system prompt 和 user content 应包含周期标签与"周报/月报"语境。"""
    stub = _StubClient(LLMResponse(text="ok", model="m1", finish_reason="stop"))
    monkeypatch.setattr("quickquip.llm.summarize.build_provider_client", lambda p: stub)

    await generate_period_report(
        _sample_messages(),
        PersonaConfig(id="default", display_name="默认", system_prompt="你是测试人格。"),
        "10001",
        period_label="2026 年第 24 周",
        period_kind="weekly",
        name_table={},
        length_hint=2000,
        model_cascade=["a/m1"],
        llm_config=_llm_config(),
        default_provider_id="a",
        default_model="m1",
        local_tz=LOCAL_TZ,
    )

    system_prompt = stub.requests[0].system_prompt
    user_content = stub.requests[0].messages[0].content
    assert "周报" in system_prompt
    assert "2026 年第 24 周" in system_prompt
    assert "周报" in user_content
    # 1.15.2 起聊天记录经压缩序列化（分钟块/连发合并），分隔信封不变
    assert "消息0" in user_content
    assert "消息4" in user_content


@pytest.mark.asyncio
async def test_envelope_message_count_excludes_skipped_empty(monkeypatch):
    """信封「共 N 条」按序列化后的有效消息计（空文本被 _clean_entries 跳过）。"""
    from datetime import datetime

    stub = _StubClient(LLMResponse(text="ok", model="m1", finish_reason="stop"))
    monkeypatch.setattr("quickquip.llm.summarize.build_provider_client", lambda p: stub)

    base = datetime(2026, 9, 8, 8, 0, 0, tzinfo=LOCAL_TZ).timestamp()
    messages = [
        {"ts": base, "sender": "张三", "text": "有效", "user_id": "1001"},
        {"ts": base + 1, "sender": "李四", "text": "   ", "user_id": "1002"},
        {"ts": base + 2, "sender": "王五", "text": "", "user_id": "1003"},
        {"ts": base + 3, "sender": "张三", "text": "又一条", "user_id": "1001"},
    ]

    await generate_period_report(
        messages,
        PersonaConfig(id="default", display_name="默认", system_prompt="s"),
        "10001",
        period_label="2026 年第 36 周",
        period_kind="weekly",
        name_table={},
        length_hint=2000,
        model_cascade=["a/m1"],
        llm_config=_llm_config(),
        default_provider_id="a",
        default_model="m1",
        local_tz=LOCAL_TZ,
    )
    weekly_user = stub.requests[0].messages[0].content
    assert "共 2 条消息" in weekly_user
    assert "共 4 条消息" not in weekly_user

    from quickquip.llm.config import DailySummaryConfig
    from quickquip.llm.summarize import generate_daily_summary

    stub2 = _StubClient(LLMResponse(text="日报", model="m1", finish_reason="stop"))
    monkeypatch.setattr("quickquip.llm.summarize.build_provider_client", lambda p: stub2)
    await generate_daily_summary(
        messages,
        PersonaConfig(id="default", display_name="默认", system_prompt="s"),
        "10001",
        date_label="2026-09-08",
        name_table={},
        summary_config=DailySummaryConfig(),
        llm_config=_llm_config(),
        default_provider_id="a",
        default_model="m1",
        local_tz=LOCAL_TZ,
    )
    daily_user = stub2.requests[0].messages[0].content
    assert "共 2 条消息" in daily_user


@pytest.mark.asyncio
async def test_period_report_compact_log_and_format_note(monkeypatch):
    """1.15.2：周/月报输入用压缩序列化（分钟块/连发合并/bot 标记），
    system prompt 附格式说明。"""
    from datetime import datetime

    stub = _StubClient(LLMResponse(text="ok", model="m1", finish_reason="stop"))
    monkeypatch.setattr(
        "quickquip.llm.summarize.build_provider_client", lambda p: stub
    )

    base = datetime(2026, 9, 8, 8, 12, 0, tzinfo=LOCAL_TZ).timestamp()
    messages = [
        {"ts": base, "sender": "张三", "text": "早", "user_id": "1001"},
        {"ts": base + 10, "sender": "张三", "text": "都起了没", "user_id": "1001"},
        {"ts": base + 15, "sender": "QuickQuip", "text": "我来了", "user_id": "999"},
    ]

    await generate_period_report(
        messages,
        PersonaConfig(id="default", display_name="默认", system_prompt="你是测试人格。"),
        "10001",
        period_label="2026 年第 24 周",
        period_kind="weekly",
        name_table={},
        length_hint=2000,
        model_cascade=["a/m1"],
        llm_config=_llm_config(),
        default_provider_id="a",
        default_model="m1",
        local_tz=LOCAL_TZ,
        bot_user_ids=frozenset({"999"}),
    )

    user_content = stub.requests[0].messages[0].content
    assert "[08:12] 张三：早 / 都起了没" in user_content
    assert "QuickQuip(bot)：我来了" in user_content
    assert "【09-08 周二】" in user_content



@pytest.mark.asyncio
async def test_period_report_monthly_uses_week_budget_assembly(monkeypatch):
    """1.15.3：月报走分周预算组装，system prompt 注明周节与抽稀语义。"""
    from datetime import datetime

    stub = _StubClient(LLMResponse(text="月报", model="m1", finish_reason="stop"))
    monkeypatch.setattr("quickquip.llm.summarize.build_provider_client", lambda p: stub)

    messages = []
    for day in (1, 8, 15):
        base = datetime(2026, 9, day, 9, 0, 0, tzinfo=LOCAL_TZ).timestamp()
        messages.extend(
            {"ts": base + i, "sender": f"u{i}", "text": f"消息{day}-{i}"} for i in range(3)
        )

    await generate_period_report(
        messages,
        PersonaConfig(id="default", display_name="默认", system_prompt="你是测试人格。"),
        "10001",
        period_label="2026 年 9 月",
        period_kind="monthly",
        name_table={},
        length_hint=2500,
        model_cascade=["a/m1"],
        llm_config=_llm_config(),
        default_provider_id="a",
        default_model="m1",
        local_tz=LOCAL_TZ,
        input_char_budget=50_000,
    )

    user_content = stub.requests[0].messages[0].content
    assert "【第1周" in user_content
    assert "【09-01 周二】" in user_content
    system_prompt = stub.requests[0].system_prompt
    assert "月报" in system_prompt


@pytest.mark.asyncio
async def test_daily_summary_uses_compact_serializer(monkeypatch):
    """日报输入与周月报同源：压缩序列化 + (bot) 标记 + 格式说明。"""
    from datetime import datetime

    from quickquip.llm.config import DailySummaryConfig
    from quickquip.llm.summarize import generate_daily_summary

    stub = _StubClient(LLMResponse(text="日报", model="m1", finish_reason="stop"))
    monkeypatch.setattr(
        "quickquip.llm.summarize.build_provider_client", lambda p: stub
    )

    base = datetime(2026, 9, 8, 8, 12, 0, tzinfo=LOCAL_TZ).timestamp()
    messages = [
        {"ts": base, "sender": "张三", "text": "早", "user_id": "1001"},
        {"ts": base + 10, "sender": "张三", "text": "都起了没", "user_id": "1001"},
        {"ts": base + 15, "sender": "QuickQuip", "text": "我来了", "user_id": "999"},
    ]

    await generate_daily_summary(
        messages,
        PersonaConfig(id="default", display_name="默认", system_prompt="你是测试人格。"),
        "10001",
        date_label="2026-09-08",
        name_table={},
        summary_config=DailySummaryConfig(),
        llm_config=_llm_config(),
        default_provider_id="a",
        default_model="m1",
        local_tz=LOCAL_TZ,
        bot_user_ids=frozenset({"999"}),
    )

    user_content = stub.requests[0].messages[0].content
    assert "【09-08 周二】" in user_content
    assert "[08:12] 张三：早 / 都起了没" in user_content
    assert "QuickQuip(bot)：我来了" in user_content


@pytest.mark.asyncio
async def test_period_report_and_daily_summary_render_v3_persona(monkeypatch):
    from datetime import datetime
    from quickquip.llm.config import DailySummaryConfig
    from quickquip.llm.summarize import generate_daily_summary

    stub = _StubClient(LLMResponse(text="总结正文", model="m1", finish_reason="stop"))
    monkeypatch.setattr("quickquip.llm.summarize.build_provider_client", lambda p: stub)

    v3_persona = PersonaConfig(
        id="v3",
        display_name="三版记录员",
        system_prompt="",
        style_prompt="",
        extras={
            "schema_version": 3,
            "identity": {"name": "三版记录员", "role": "档案整理员"},
            "portrait": {"appearance": "银白长发", "attire": "深蓝风衣"},
            "mind": {"core_drive": "认真记下真实发生过的事"},
            "voice": {"register": "清静直白短句"},
            "appearance": {"variants": {"hidden": {"description": "SUMMARY_HIDDEN_ARCHIVE"}}},
        },
    )
    base = datetime(2026, 9, 8, 8, 12, 0, tzinfo=LOCAL_TZ).timestamp()
    msgs = [{"ts": base, "sender": "张三", "text": "早", "user_id": "1001"}]

    await generate_daily_summary(
        msgs,
        v3_persona,
        "10001",
        date_label="2026-09-08",
        name_table={},
        summary_config=DailySummaryConfig(),
        llm_config=_llm_config(),
        default_provider_id="a",
        default_model="m1",
        local_tz=LOCAL_TZ,
    )
    await generate_period_report(
        _sample_messages(),
        v3_persona,
        "10001",
        period_label="2026 年第 24 周",
        period_kind="weekly",
        name_table={},
        length_hint=2000,
        model_cascade=["a/m1"],
        llm_config=_llm_config(),
        default_provider_id="a",
        default_model="m1",
        local_tz=LOCAL_TZ,
    )

    for req in stub.requests:
        assert "银白长发" in req.system_prompt
        assert "深蓝风衣" in req.system_prompt
        assert "清静直白短句" in req.system_prompt
        assert "SUMMARY_HIDDEN_ARCHIVE" not in req.system_prompt


@pytest.mark.parametrize("kind", ["daily", "weekly", "monthly"])
async def test_summary_scrubs_archive_and_names_and_rerolls_blocked_output(
    monkeypatch, tmp_path, caplog, kind,
):
    from quickquip.common.sensitive_filter import SCRUB_PLACEHOLDER
    from quickquip.llm import summarize
    from quickquip.llm.config import DailySummaryConfig
    from tests.fixtures.sensitive_filter import make_sensitive_filter

    sensitive = make_sensitive_filter(tmp_path, "block", "foob")
    monkeypatch.setattr(summarize, "get_filter", lambda: sensitive)
    stub = _StubClient(LLMResponse(text="总结包含 FoOb", model="m1", finish_reason="stop"))
    clean = _StubClient(LLMResponse(text="安全正文", model="m1", finish_reason="stop"))
    clients = iter([stub, clean])
    monkeypatch.setattr(summarize, "build_provider_client", lambda provider: next(clients))
    archive = [{"ts": 1600000000.0, "sender": "Archive Name", "text": "Original FoOb Text"}]
    names = {"10002": "Display FoOb Name"}
    config = _llm_config()
    kwargs = dict(
        name_table=names, llm_config=config, default_provider_id="a", default_model="m1",
        local_tz=LOCAL_TZ,
    )

    if kind == "daily":
        result = await summarize.generate_daily_summary(
            archive, config.personas["default"], "10001", date_label="测试日期",
            summary_config=DailySummaryConfig(), **kwargs,
        )
    else:
        result = await generate_period_report(
            archive, config.personas["default"], "10001", period_label="测试日期",
            period_kind=kind, length_hint=100, model_cascade=["a/m1"], **kwargs,
        )

    assert result == ("安全正文", "a/m1")
    assert clean.requests == stub.requests
    assert clean.requests[0] is not stub.requests[0]
    request, = stub.requests
    assert f"Original {SCRUB_PLACEHOLDER} Text" in request.messages[0].content
    assert f"10002 → Display {SCRUB_PLACEHOLDER} Name" in request.system_prompt
    assert archive[0]["text"] == "Original FoOb Text"
    assert names["10002"] == "Display FoOb Name"
    assert "sensitive_filter[summary_output] blocked scope=10001" in caplog.text
    assert "foob" not in caplog.text.lower()


@pytest.mark.parametrize(("outputs", "expected"), [
    (["正常"], "a"),
    (["鲜花生长", "正常"], "aa"),
    (["花生", "花生", "正常"], "aab"),
    (["error", "花生", "正常"], "abb"),
    (["花生", "error", "正常"], "aab"),
    (["花生", "花生", "花生"], "aab"),
    (["花生", "cancel"], "aa"),
])
async def test_report_attempt_budget_and_metering(tmp_path, monkeypatch, outputs, expected):
    import asyncio
    from quickquip.llm import summarize, usage
    from quickquip.llm.config import PricingRates
    from quickquip.llm.provider import LLMProviderError
    from quickquip.llm.provider.base import BaseProviderClient
    from quickquip.llm.usage_store import LLMUsageStore
    from tests.fixtures.sensitive_filter import make_sensitive_filter

    store = LLMUsageStore(tmp_path / "usage.db")
    monkeypatch.setattr("quickquip.llm.usage_store.usage_store", store)
    sf = make_sensitive_filter(tmp_path, "block", "花生")
    monkeypatch.setattr(summarize, "get_filter", lambda: sf)
    from unittest.mock import Mock

    scan = Mock(wraps=summarize.scan_and_log)
    monkeypatch.setattr(summarize, "scan_and_log", scan)
    calls = []

    class Client(BaseProviderClient):
        async def _complete_non_stream(self, request):
            calls.append(self.config.id)
            text = outputs[len(calls) - 1]
            if text == "error":
                raise LLMProviderError("offline")
            if text == "cancel":
                raise asyncio.CancelledError()
            return LLMResponse(text=text, model=request.model, input_tokens=100, output_tokens=50)

    monkeypatch.setattr(summarize, "build_provider_client", Client)
    config = _llm_config()
    for key in [("a", "m1"), ("b", "m2")]:
        config.pricing_references[key] = PricingRates(input_per_mtok=1.0, output_per_mtok=2.0)
    task = generate_period_report(
        _sample_messages(), config.personas["default"], "10001",
        period_label="测试日期", period_kind="weekly", name_table={}, length_hint=200,
        model_cascade=["a/m1", "b/m2"], llm_config=config,
        default_provider_id="a", default_model="m1", local_tz=LOCAL_TZ,
    )
    if outputs[-1] == "正常":
        assert (await task)[0] == "正常"
    else:
        with pytest.raises(asyncio.CancelledError if outputs[-1] == "cancel"
                           else summarize.ReportBlocked):
            await task
    await usage.drain_usage_tasks()
    assert "".join(calls) == expected
    assert scan.call_count == sum(text not in ("error", "cancel") for text in outputs)
    hops = store.list_generation_hops(run_id=usage.current_usage_run_id())
    outcomes = {"正常": "accepted", "error": "provider_error", "cancel": "cancelled"}
    assert [h["response_outcome"] for h in hops] == [
        outcomes.get(text, "discarded_sensitive") for text in outputs
    ]
    for text, hop in zip(outputs, hops):
        if text not in ("error", "cancel"):
            assert hop["state"] == "ok"
            assert hop["cost_usd"] == pytest.approx(0.0002)


@pytest.mark.parametrize("mode", ["soft", "blocked", "scan_error"])
async def test_single_candidate_report_filter_boundaries(monkeypatch, tmp_path, mode):
    from quickquip.llm import summarize
    from tests.fixtures.sensitive_filter import make_sensitive_filter

    sf = make_sensitive_filter(tmp_path, "soft" if mode == "soft" else "block", "花生")
    monkeypatch.setattr(summarize, "get_filter", lambda: sf)
    if mode == "scan_error":
        def broken(*args, **kwargs):
            raise RuntimeError("scan failed")

        monkeypatch.setattr(summarize, "scan_and_log", broken)
    config = _llm_config()
    stub = _StubClient(LLMResponse(text="花生", model="m1"))
    monkeypatch.setattr(summarize, "build_provider_client", lambda _: stub)
    task = generate_period_report(
        _sample_messages(), config.personas["default"], "10001",
        period_label="测试日期", period_kind="monthly", name_table={}, length_hint=200,
        model_cascade=["a/m1"], llm_config=config,
        default_provider_id="a", default_model="m1", local_tz=LOCAL_TZ,
    )
    if mode == "soft":
        assert await task == ("花生", "a/m1")
    else:
        with pytest.raises(summarize.ReportBlocked):
            await task
    assert len(stub.requests) == (2 if mode == "blocked" else 1)
