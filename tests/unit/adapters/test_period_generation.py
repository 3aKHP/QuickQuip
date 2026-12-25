from __future__ import annotations

import contextlib
import types

import pytest

from quickquip.adapters.nonebot import daily_summary_plugin as plugin
from quickquip.chat import summary_jobs


def _patch_period_deps(monkeypatch, *, msg_count: int = 50, stats=None):
    """构造周期生成编排的注入依赖并打桩 LLM/采样入口。返回 (counts, deps)。"""
    class _Counts:
        def __init__(self):
            self.read = 0
            self.generate = 0
            self.upsert = 0
            self.send = 0

    counts = _Counts()

    def fake_read_window(gid, start_ts, end_ts, **_kw):
        counts.read += 1
        return [
            {"ts": float(start_ts) + i, "user_id": str(i % 5), "raw": f"msg{i}"}
            for i in range(msg_count)
        ]

    def fake_upsert(*a, **kw):
        counts.upsert += 1

    settings = types.SimpleNamespace(persona_id="p1", provider_id="prov-1", model="model-1")
    from quickquip.llm.identity import IdentityIndex

    svc = types.SimpleNamespace(
        group_identities=lambda gid: IdentityIndex(),
        config=types.SimpleNamespace(
            weekly_report=types.SimpleNamespace(
                min_messages=5, length_hint=200, model_cascade=["model-1"],
            ),
            monthly_report=types.SimpleNamespace(
                min_messages=5, length_hint=300, model_cascade=["model-1"],
                input_char_budget=240_000,
            ),
            personas={"p1": object()},
        ),
        get_group_settings=lambda gid: settings,
    )

    async def fake_generate(sampled, persona, group_id, **kw):
        counts.generate += 1
        return ("周期报告正文", "model-1")

    monkeypatch.setattr(summary_jobs, "generate_period_report", fake_generate)

    deps = types.SimpleNamespace(
        svc=svc,
        collector=types.SimpleNamespace(read_window=fake_read_window),
        stats_tracker=types.SimpleNamespace(get_stats=lambda gid: stats),
        store=types.SimpleNamespace(upsert=fake_upsert),
    )
    return counts, deps


def _bind_plugin_deps(monkeypatch, counts, deps):
    """把同一组 fake 绑到 plugin 模块全局，供 send_period_report_now 命令路径使用。"""
    async def fake_send(*a, **kw):
        counts.send += 1

    monkeypatch.setattr(plugin, "_ensure_llm_bindings", lambda: None)
    monkeypatch.setattr(plugin, "get_llm_service", lambda: deps.svc)
    monkeypatch.setattr(plugin, "stats_tracker", deps.stats_tracker)
    monkeypatch.setattr(plugin, "chat_archive", deps.collector)
    monkeypatch.setattr(plugin, "period_store", deps.store)
    monkeypatch.setattr(plugin, "send_long_group_message", fake_send)
    monkeypatch.setattr(plugin, "bot_action_trace", lambda **kw: contextlib.nullcontext())


@pytest.mark.asyncio
async def test_send_period_report_now_does_not_persist(monkeypatch):
    """回归 Bot MEDIUM：命令触发的 send_period_report_now 不应入库。
    旧实现经 _generate_period_one 触发 upsert（published_at=NULL），定时 publish job 会重复发布。
    """
    counts, deps = _patch_period_deps(monkeypatch, msg_count=50)
    _bind_plugin_deps(monkeypatch, counts, deps)
    monkeypatch.setattr(plugin, "_period_enabled_groups", lambda pt: types.SimpleNamespace(
        contains=lambda gid: True, all_groups=lambda: [],
        add=lambda gid: None, remove=lambda gid: None,
    ))
    monkeypatch.setattr(plugin, "_on_period_cooldown", lambda gid: False)
    monkeypatch.setattr(plugin, "_mark_period_triggered", lambda gid: None)

    await plugin.send_period_report_now(10001, plugin.PERIOD_WEEKLY, bot=object())

    assert counts.upsert == 0    # 不入库
    assert counts.send == 1      # 但确实发送了


@pytest.mark.asyncio
async def test_run_period_generation_populates_name_table_from_stats(monkeypatch):
    """回归 Bot LOW #9：name_table 应从 stats_tracker.user_names 填充，
    否则周报/月报里成员会显示 QQ 号而非昵称。
    """
    _counts, deps = _patch_period_deps(
        monkeypatch, msg_count=50,
        stats=types.SimpleNamespace(user_names={"123": "小明", "456": "小红"}),
    )

    captured: dict = {}

    async def capture_generate(sampled, persona, group_id, **kw):
        captured["name_table"] = kw["name_table"]
        return ("正文", "model-1")

    monkeypatch.setattr(summary_jobs, "generate_period_report", capture_generate)

    await summary_jobs.run_period_generation(
        "10001", plugin.PERIOD_WEEKLY, 1_000.0, 100_000.0, "2026-W26",
        svc=deps.svc, collector=deps.collector, stats_tracker=deps.stats_tracker,
    )

    assert captured["name_table"] == {"123": "小明", "456": "小红"}


@pytest.mark.asyncio
async def test_send_period_report_now_raises_not_enabled(monkeypatch):
    """回归 Bot LOW #5：未开启抛 PeriodReportNotEnabledError（非通用 RuntimeError）。"""
    _patch_period_deps(monkeypatch)
    monkeypatch.setattr(plugin, "_period_enabled_groups", lambda pt: types.SimpleNamespace(
        contains=lambda gid: False, all_groups=lambda: [],
        add=lambda gid: None, remove=lambda gid: None,
    ))
    with pytest.raises(plugin.PeriodReportNotEnabledError):
        await plugin.send_period_report_now(10001, plugin.PERIOD_WEEKLY, bot=object())


@pytest.mark.asyncio
async def test_send_period_report_now_raises_cooldown(monkeypatch):
    """回归 Bot LOW #5：冷却中抛 PeriodReportCooldownError。"""
    _patch_period_deps(monkeypatch)
    monkeypatch.setattr(plugin, "_period_enabled_groups", lambda pt: types.SimpleNamespace(
        contains=lambda gid: True, all_groups=lambda: [],
        add=lambda gid: None, remove=lambda gid: None,
    ))
    monkeypatch.setattr(plugin, "_on_period_cooldown", lambda gid: True)
    with pytest.raises(plugin.PeriodReportCooldownError):
        await plugin.send_period_report_now(10001, plugin.PERIOD_WEEKLY, bot=object())


@pytest.mark.asyncio
async def test_send_period_report_now_raises_generation_failed(monkeypatch):
    """回归 Bot LOW #5：生成失败（_run_period_generation 返回 None）抛 GenerationFailedError。"""
    counts, deps = _patch_period_deps(monkeypatch)
    _bind_plugin_deps(monkeypatch, counts, deps)
    monkeypatch.setattr(plugin, "_period_enabled_groups", lambda pt: types.SimpleNamespace(
        contains=lambda gid: True, all_groups=lambda: [],
        add=lambda gid: None, remove=lambda gid: None,
    ))
    monkeypatch.setattr(plugin, "_on_period_cooldown", lambda gid: False)
    monkeypatch.setattr(plugin, "_mark_period_triggered", lambda gid: None)

    async def fake_run_gen(*a, **kw):
        return None

    monkeypatch.setattr(summary_jobs, "run_period_generation", fake_run_gen)
    with pytest.raises(plugin.PeriodReportGenerationFailedError):
        await plugin.send_period_report_now(10001, plugin.PERIOD_WEEKLY, bot=object())


def test_period_cooldown_independent_of_daily():
    """回归 Bot MEDIUM：周报/月报冷却字典独立于每日总结，同群两类"立即生成"不互相阻挡。"""
    plugin._last_manual_trigger.clear()
    plugin._last_period_manual_trigger.clear()
    try:
        plugin._mark_triggered("10001")
        assert plugin._on_cooldown("10001")
        assert not plugin._on_period_cooldown("10001")
        plugin._mark_period_triggered("10002")
        assert plugin._on_period_cooldown("10002")
        assert not plugin._on_cooldown("10002")
    finally:
        plugin._last_manual_trigger.clear()
        plugin._last_period_manual_trigger.clear()


# ── characterization: v1.12.1 生成编排契约钉住（P11 下沉后编排归 chat.summary_jobs） ──


@pytest.mark.asyncio
async def test_run_period_generation_skips_below_min_messages(monkeypatch):
    """钉住：窗口消息数 < min_messages 时返回 None 且不调用 LLM。"""
    counts, deps = _patch_period_deps(monkeypatch, msg_count=3)  # min_messages=5

    result = await summary_jobs.run_period_generation(
        "10001", plugin.PERIOD_WEEKLY, 1_000.0, 100_000.0, "2026-W26",
        svc=deps.svc, collector=deps.collector, stats_tracker=deps.stats_tracker,
    )

    assert result is None
    assert counts.generate == 0


@pytest.mark.asyncio
async def test_run_period_generation_proceeds_at_exact_min_messages(monkeypatch):
    """钉住：消息数恰好等于 min_messages 时照常生成（边界含等号）。"""
    counts, deps = _patch_period_deps(monkeypatch, msg_count=5)  # min_messages=5

    result = await summary_jobs.run_period_generation(
        "10001", plugin.PERIOD_WEEKLY, 1_000.0, 100_000.0, "2026-W26",
        svc=deps.svc, collector=deps.collector, stats_tracker=deps.stats_tracker,
    )

    assert result == ("周期报告正文", "model-1")
    assert counts.generate == 1


@pytest.mark.asyncio
async def test_run_period_generation_monthly_full_volume_without_sampling(monkeypatch):
    """钉住：1.15.3 起月报也全量进入序列化层，不再按天采样。"""
    counts, deps = _patch_period_deps(monkeypatch, msg_count=50)

    captured: dict = {}

    async def capture_generate(sampled, persona, group_id, **kw):
        captured["sampled_count"] = len(sampled)
        captured["input_char_budget"] = kw.get("input_char_budget")
        return ("正文", "model-1")

    monkeypatch.setattr(summary_jobs, "generate_period_report", capture_generate)

    result = await summary_jobs.run_period_generation(
        "10001", plugin.PERIOD_MONTHLY, 1_000.0, 100_000.0, "2026-05",
        svc=deps.svc, collector=deps.collector, stats_tracker=deps.stats_tracker,
    )

    assert result == ("正文", "model-1")
    assert captured["sampled_count"] == 50
    assert captured["input_char_budget"] == 240_000


@pytest.mark.asyncio
async def test_run_period_generation_weekly_full_volume_without_sampling(monkeypatch):
    """钉住：1.15.2 起周报全量进压缩序列化器，不再按天采样。"""
    counts, deps = _patch_period_deps(monkeypatch, msg_count=50)

    captured: dict = {}

    async def capture_generate(sampled, persona, group_id, **kw):
        captured["sampled_count"] = len(sampled)
        return ("正文", "model-1")

    monkeypatch.setattr(summary_jobs, "generate_period_report", capture_generate)

    result = await summary_jobs.run_period_generation(
        "10001", plugin.PERIOD_WEEKLY, 1_000.0, 100_000.0, "2026-W26",
        svc=deps.svc, collector=deps.collector, stats_tracker=deps.stats_tracker,
    )

    assert result == ("正文", "model-1")
    assert captured["sampled_count"] == 50  # 全量透传


@pytest.mark.asyncio
async def test_run_period_generation_passes_bot_ids_from_env(monkeypatch):
    """钉住：bot 账号从 QQ_ACCOUNT 环境变量解析并透传给序列化器。"""
    _counts, deps = _patch_period_deps(monkeypatch, msg_count=50)
    monkeypatch.setenv("QQ_ACCOUNT", "12345, 678")

    captured: dict = {}

    async def capture_generate(sampled, persona, group_id, **kw):
        captured["bot_user_ids"] = kw["bot_user_ids"]
        return ("正文", "model-1")

    monkeypatch.setattr(summary_jobs, "generate_period_report", capture_generate)

    await summary_jobs.run_period_generation(
        "10001", plugin.PERIOD_WEEKLY, 1_000.0, 100_000.0, "2026-W26",
        svc=deps.svc, collector=deps.collector, stats_tracker=deps.stats_tracker,
    )

    assert captured["bot_user_ids"] == frozenset({"12345", "678"})


@pytest.mark.asyncio
async def test_run_period_generation_falls_back_to_first_persona(monkeypatch):
    """钉住：群 persona_id 不在 personas 表时回退到字典里第一个 persona。"""
    first, second = object(), object()
    counts, deps = _patch_period_deps(monkeypatch, msg_count=50)

    deps.svc.config.personas = {"a": first, "b": second}
    deps.svc.get_group_settings = lambda gid: types.SimpleNamespace(
        persona_id="missing", provider_id="prov-1", model="model-1",
    )

    captured: dict = {}

    async def capture_generate(sampled, persona, group_id, **kw):
        captured["persona"] = persona
        return ("正文", "model-1")

    monkeypatch.setattr(summary_jobs, "generate_period_report", capture_generate)

    await summary_jobs.run_period_generation(
        "10001", plugin.PERIOD_WEEKLY, 1_000.0, 100_000.0, "2026-W26",
        svc=deps.svc, collector=deps.collector, stats_tracker=deps.stats_tracker,
    )

    assert captured["persona"] is first


@pytest.mark.asyncio
async def test_run_period_generation_returns_none_when_no_persona(monkeypatch):
    """钉住：personas 为空表时返回 None 且不调用 LLM。"""
    counts, deps = _patch_period_deps(monkeypatch, msg_count=50)
    deps.svc.config.personas = {}

    result = await summary_jobs.run_period_generation(
        "10001", plugin.PERIOD_WEEKLY, 1_000.0, 100_000.0, "2026-W26",
        svc=deps.svc, collector=deps.collector, stats_tracker=deps.stats_tracker,
    )

    assert result is None
    assert counts.generate == 0


@pytest.mark.asyncio
async def test_run_period_generation_swallows_llm_exception(monkeypatch):
    """钉住：generate_period_report 抛异常时返回 None（不外抛）。"""
    _counts, deps = _patch_period_deps(monkeypatch, msg_count=50)

    async def boom(*a, **kw):
        raise RuntimeError("llm down")

    monkeypatch.setattr(summary_jobs, "generate_period_report", boom)

    result = await summary_jobs.run_period_generation(
        "10001", plugin.PERIOD_WEEKLY, 1_000.0, 100_000.0, "2026-W26",
        svc=deps.svc, collector=deps.collector, stats_tracker=deps.stats_tracker,
    )

    assert result is None


@pytest.mark.asyncio
async def test_run_period_generation_monthly_uses_monthly_config(monkeypatch):
    """钉住：monthly 走 monthly_report 配置（独立 min_messages），period_kind 透传。"""
    counts, deps = _patch_period_deps(monkeypatch, msg_count=50)
    # 抬高 monthly 门槛到窗口消息数以上 → monthly 跳过而 weekly 不跳过
    deps.svc.config.monthly_report.min_messages = 100

    result = await summary_jobs.run_period_generation(
        "10001", plugin.PERIOD_MONTHLY, 1_000.0, 100_000.0, "2026-05",
        svc=deps.svc, collector=deps.collector, stats_tracker=deps.stats_tracker,
    )
    assert result is None
    assert counts.generate == 0

    captured: dict = {}

    async def capture_generate(sampled, persona, group_id, **kw):
        captured["period_kind"] = kw["period_kind"]
        captured["length_hint"] = kw["length_hint"]
        return ("正文", "model-1")

    monkeypatch.setattr(summary_jobs, "generate_period_report", capture_generate)
    deps.svc.config.monthly_report.min_messages = 5

    result = await summary_jobs.run_period_generation(
        "10001", plugin.PERIOD_MONTHLY, 1_000.0, 100_000.0, "2026-05",
        svc=deps.svc, collector=deps.collector, stats_tracker=deps.stats_tracker,
    )
    assert result == ("正文", "model-1")
    assert captured["period_kind"] == plugin.PERIOD_MONTHLY
    assert captured["length_hint"] == 300  # monthly_report.length_hint


@pytest.mark.asyncio
async def test_generate_period_one_upserts_with_window_period_key(monkeypatch):
    """钉住：_generate_period_one 用 compute_period_window(now) 的 period_key 入库并返回结果。"""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    counts, deps = _patch_period_deps(monkeypatch, msg_count=50)
    upserts: list[tuple] = []
    store = types.SimpleNamespace(upsert=lambda *a, **kw: upserts.append((a, kw)))

    now = datetime(2026, 5, 4, 9, 0, tzinfo=ZoneInfo("Asia/Shanghai"))  # 周一
    result = await summary_jobs.generate_period_one(
        "10001", plugin.PERIOD_WEEKLY,
        svc=deps.svc, collector=deps.collector, store=store, stats_tracker=deps.stats_tracker,
        now=now,
    )

    assert result == ("周期报告正文", "model-1")
    assert counts.read == 1
    assert upserts == [(
        ("10001", plugin.PERIOD_WEEKLY, "2026-W18", "周期报告正文", "model-1"),
        {"run_id": None},
    )]


@pytest.mark.asyncio
async def test_job_generate_period_reports_noop_without_groups(monkeypatch):
    """钉住：无启用群时不生成、不读窗口。"""
    counts, deps = _patch_period_deps(monkeypatch, msg_count=50)

    await summary_jobs.generate_period_reports_job(
        plugin.PERIOD_WEEKLY,
        svc=deps.svc, collector=deps.collector, store=deps.store,
        enabled_groups=types.SimpleNamespace(all_groups=lambda: []),
        stats_tracker=deps.stats_tracker,
    )

    assert counts.read == 0
    assert counts.generate == 0


@pytest.mark.asyncio
async def test_job_generate_period_reports_single_group_failure_isolated(monkeypatch):
    """钉住：单群生成抛异常不影响其他群，job 本身不外抛。"""
    _counts, deps = _patch_period_deps(monkeypatch, msg_count=50)
    calls: list[str] = []

    async def fake_generate_one(group_id, period_type, *, now=None, **kw):
        calls.append(group_id)
        if group_id == "10001":
            raise RuntimeError("boom")
        return None

    monkeypatch.setattr(summary_jobs, "generate_period_one", fake_generate_one)

    await summary_jobs.generate_period_reports_job(
        plugin.PERIOD_WEEKLY,
        svc=deps.svc, collector=deps.collector, store=deps.store,
        enabled_groups=types.SimpleNamespace(all_groups=lambda: ["10001", "10002"]),
        stats_tracker=deps.stats_tracker,
    )

    assert sorted(calls) == ["10001", "10002"]


def _make_publish_period_deps():
    """构造周期发布 send 回调，返回 (events, send)。"""
    events: list = []

    async def fake_send(row):
        events.append(("send", int(row["group_id"])))

    return events, fake_send


@pytest.mark.asyncio
async def test_publish_period_one_marks_after_send(monkeypatch):
    """钉住：send 成功后才 mark_published。"""
    events, fake_send = _make_publish_period_deps()
    store = types.SimpleNamespace(
        mark_published=lambda gid, pt, key, **kw: events.append(("mark", gid, pt, key)),
    )

    row = {"group_id": "10001", "period_key": "2026-W18", "content": "正文", "model_used": "m"}
    await summary_jobs.publish_period_one(row, plugin.PERIOD_WEEKLY, store=store, send=fake_send)

    assert events == [("send", 10001), ("mark", "10001", plugin.PERIOD_WEEKLY, "2026-W18")]


@pytest.mark.asyncio
async def test_publish_period_one_send_failure_not_marked(monkeypatch):
    """钉住：发送失败时不 mark_published，异常不外抛。"""
    events, _fake_send = _make_publish_period_deps()

    async def failing_send(row):
        events.append(("send", int(row["group_id"])))
        raise RuntimeError("network down")

    store = types.SimpleNamespace(
        mark_published=lambda gid, pt, key, **kw: events.append(("mark", gid, pt, key)),
    )

    row = {"group_id": "10001", "period_key": "2026-W18", "content": "正文", "model_used": "m"}
    await summary_jobs.publish_period_one(row, plugin.PERIOD_WEEKLY, store=store, send=failing_send)

    assert events == [("send", 10001)]


@pytest.mark.asyncio
async def test_job_publish_period_reports_only_enabled_groups(monkeypatch):
    """钉住：周期发布 job 只发仍在启用集合里的群；未发布但已禁用的群被跳过。"""
    events, fake_send = _make_publish_period_deps()
    rows = [
        {"group_id": "10001", "period_key": "2026-W18", "content": "a", "model_used": "m"},
        {"group_id": "10002", "period_key": "2026-W18", "content": "b", "model_used": "m"},
    ]
    store = types.SimpleNamespace(
        get_unpublished=lambda pt: rows,
        mark_published=lambda gid, pt, key, **kw: events.append(("mark", gid, pt, key)),
    )
    enabled_groups = types.SimpleNamespace(all_groups=lambda: ["10001"])

    await summary_jobs.publish_period_reports_job(
        plugin.PERIOD_WEEKLY, store=store, enabled_groups=enabled_groups, send=fake_send,
    )

    sends = [e for e in events if e[0] == "send"]
    assert sends == [("send", 10001)]


@pytest.mark.asyncio
async def test_job_publish_period_reports_skips_expired_and_exhausted_and_serializes(monkeypatch):
    """周期报告同样过滤过期与达到重试上限记录，且同群串行发送。"""
    import asyncio
    from datetime import datetime
    from zoneinfo import ZoneInfo

    now = datetime(2026, 11, 22, 10, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
    in_flight = 0
    max_in_flight = 0
    sent_keys: list[str] = []

    async def fake_send(row):
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        await asyncio.sleep(0.01)
        sent_keys.append(row["period_key"])
        in_flight -= 1

    rows = [
        {
            "group_id": "10001", "period_key": "2026-W20", "content": "expired", "model_used": "m",
            "generated_at": "2026-05-18T00:00:00+00:00", "publish_attempts": 0,
        },
        {
            "group_id": "10001", "period_key": "2026-W45",
            "content": "exhausted", "model_used": "m",
            "generated_at": "2026-11-15T00:00:00+00:00", "publish_attempts": 3,
        },
        {
            "group_id": "10001", "period_key": "2026-W47", "content": "new", "model_used": "m",
            "generated_at": "2026-11-22T00:00:00+00:00", "publish_attempts": 0,
        },
        {
            "group_id": "10001", "period_key": "2026-W46", "content": "prev", "model_used": "m",
            "generated_at": "2026-11-16T00:00:00+00:00", "publish_attempts": 1,
        },
    ]
    marked: list[tuple[str, str, str]] = []
    store = types.SimpleNamespace(
        get_unpublished=lambda pt: rows,
        mark_published=lambda gid, pt, key, **kw: marked.append((gid, pt, key)),
    )

    await summary_jobs.publish_period_reports_job(
        plugin.PERIOD_WEEKLY,
        store=store,
        enabled_groups=types.SimpleNamespace(all_groups=lambda: ["10001"]),
        send=fake_send,
        now=now,
    )

    assert max_in_flight == 1
    assert sent_keys == ["2026-W46", "2026-W47"]
    assert marked == [
        ("10001", plugin.PERIOD_WEEKLY, "2026-W46"),
        ("10001", plugin.PERIOD_WEEKLY, "2026-W47"),
    ]


def test_period_enabled_groups_rejects_unknown_type():
    """钉住：_period_enabled_groups 对未知 period_type 抛 ValueError。"""
    with pytest.raises(ValueError, match="未知 period_type"):
        plugin._period_enabled_groups("yearly")
