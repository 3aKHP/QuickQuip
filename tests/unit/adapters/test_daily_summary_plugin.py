from __future__ import annotations

from datetime import datetime
import types
from zoneinfo import ZoneInfo

import pytest

from quickquip.adapters.nonebot import daily_summary_plugin as daily_summary_plugin
from quickquip.chat import summary_jobs


LOCAL_TZ = ZoneInfo("Asia/Shanghai")


class _FixedDateTime(datetime):
    @classmethod
    def now(cls, tz=None):
        current = cls(2026, 5, 4, 6, 0, tzinfo=LOCAL_TZ)
        return current if tz is None else current.astimezone(tz)


@pytest.mark.asyncio
async def test_job_generate_summaries_dispatches_enabled_groups(monkeypatch):
    calls: list[tuple[str, float, float, str, str]] = []

    async def fake_generate_one(group_id, start_ts, end_ts, date_label, summary_date, **kw):
        calls.append((group_id, start_ts, end_ts, date_label, summary_date))

    class _EnabledGroups:
        @staticmethod
        def all_groups():
            return ["10001", "10002"]

    monkeypatch.setattr(summary_jobs, "datetime", _FixedDateTime)
    monkeypatch.setattr(summary_jobs, "generate_summary_one", fake_generate_one)

    await summary_jobs.generate_summaries_job(
        svc=None, collector=None, store=None,
        enabled_groups=_EnabledGroups(), stats_tracker=None,
    )

    assert [group_id for group_id, *_ in calls] == ["10001", "10002"]
    assert all(summary_date == "2026-05-03" for *_, summary_date in calls)
    assert all(
        date_label == "2026年05月03日 06:00 至 05月04日 06:00"
        for *_, date_label, _summary_date in calls
    )


@pytest.mark.asyncio
async def test_send_daily_summary_now_reuses_manual_generation(monkeypatch):
    calls: list[tuple[str, float, float, str]] = []

    class _EnabledGroups:
        @staticmethod
        def contains(group_id):
            return group_id == "123456"

    async def fake_run_generation(group_id, start_ts, end_ts, date_label, **kw):
        calls.append((group_id, start_ts, end_ts, date_label))
        return "summary text", "model-a"

    sent: list[tuple[int, str]] = []

    async def fake_send_long_message(_bot, group_id, content):
        sent.append((group_id, content))

    monkeypatch.setattr(daily_summary_plugin, "datetime", _FixedDateTime)
    monkeypatch.setattr(daily_summary_plugin, "daily_enabled_groups", _EnabledGroups())
    monkeypatch.setattr(
        daily_summary_plugin.chat_archive, "read_window", lambda *args, **kwargs: ["m1", "m2"]
    )
    monkeypatch.setattr(
        daily_summary_plugin,
        "get_llm_service",
        lambda: types.SimpleNamespace(
            config=types.SimpleNamespace(
                daily_summary=types.SimpleNamespace(min_messages=1)
            )
        ),
    )
    monkeypatch.setattr(daily_summary_plugin, "_on_cooldown", lambda group_id: False)
    monkeypatch.setattr(daily_summary_plugin, "_mark_triggered", lambda group_id: None)
    monkeypatch.setattr(summary_jobs, "run_summary_generation", fake_run_generation)
    monkeypatch.setattr(daily_summary_plugin, "_send_long_message", fake_send_long_message)
    before_generate_calls: list[str] = []

    async def before_generate():
        before_generate_calls.append("called")

    result = await daily_summary_plugin.send_daily_summary_now(
        "123456", types.SimpleNamespace(), before_generate
    )

    assert result == {"model_used": "model-a", "char_count": len("summary text")}
    assert sent == [(123456, "summary text")]
    assert before_generate_calls == ["called"]
    assert calls[0][0] == "123456"
    assert calls[0][3] == "2026年05月03日 06:00 至 05月04日 06:00"


# ── characterization: v1.12.1 生成编排契约钉住（P11 下沉后编排归 chat.summary_jobs） ──


def _fixed_datetime(year, month, day, hour, minute=0):
    class _Fixed(datetime):
        @classmethod
        def now(cls, tz=None):
            current = cls(year, month, day, hour, minute, tzinfo=LOCAL_TZ)
            return current if tz is None else current.astimezone(tz)

    return _Fixed


def _make_run_generation_deps(monkeypatch, *, messages, min_messages=5, personas=None,
                              persona_id="p1", stats=None):
    """构造 run_summary_generation 的注入依赖并打桩 LLM 入口，返回 (captured, deps)。"""
    captured: dict = {"generate_calls": []}

    if personas is None:
        personas = {"p1": object()}

    svc = types.SimpleNamespace(
        config=types.SimpleNamespace(
            daily_summary=types.SimpleNamespace(min_messages=min_messages),
            personas=personas,
        ),
        get_group_settings=lambda gid: types.SimpleNamespace(
            persona_id=persona_id, provider_id="prov-1", model="model-1",
        ),
    )
    collector = types.SimpleNamespace(read_window=lambda gid, s, e, **_kw: list(messages))
    stats_tracker = types.SimpleNamespace(get_stats=lambda gid: stats)

    async def fake_generate(**kw):
        captured["generate_calls"].append(kw)
        return ("日报正文", "model-1")

    monkeypatch.setattr(summary_jobs, "generate_daily_summary", fake_generate)
    deps = types.SimpleNamespace(svc=svc, collector=collector, stats_tracker=stats_tracker)
    return captured, deps


@pytest.mark.asyncio
async def test_run_generation_skips_when_below_min_messages(monkeypatch):
    """钉住：窗口消息数 < min_messages 时返回 None 且不调用 LLM。"""
    captured, deps = _make_run_generation_deps(monkeypatch, messages=["m1", "m2"], min_messages=5)

    result = await summary_jobs.run_summary_generation("10001", 1.0, 2.0, "label", **vars(deps))

    assert result is None
    assert captured["generate_calls"] == []


@pytest.mark.asyncio
async def test_run_generation_proceeds_at_exact_min_messages(monkeypatch):
    """钉住：消息数恰好等于 min_messages 时照常生成（边界含等号）。"""
    captured, deps = _make_run_generation_deps(
        monkeypatch, messages=["m1", "m2", "m3"], min_messages=3,
    )

    result = await summary_jobs.run_summary_generation("10001", 1.0, 2.0, "label", **vars(deps))

    assert result == ("日报正文", "model-1")
    assert len(captured["generate_calls"]) == 1


@pytest.mark.asyncio
async def test_run_generation_falls_back_to_first_persona(monkeypatch):
    """钉住：群 persona_id 不在 personas 表时回退到字典里第一个 persona。"""
    first, second = object(), object()
    captured, deps = _make_run_generation_deps(
        monkeypatch, messages=["m1"], min_messages=1,
        personas={"a": first, "b": second}, persona_id="missing",
    )

    result = await summary_jobs.run_summary_generation("10001", 1.0, 2.0, "label", **vars(deps))

    assert result == ("日报正文", "model-1")
    assert captured["generate_calls"][0]["persona"] is first


@pytest.mark.asyncio
async def test_run_generation_returns_none_when_no_persona_available(monkeypatch):
    """钉住：personas 为空表时返回 None 且不调用 LLM。"""
    captured, deps = _make_run_generation_deps(
        monkeypatch, messages=["m1"], min_messages=1, personas={},
    )

    result = await summary_jobs.run_summary_generation("10001", 1.0, 2.0, "label", **vars(deps))

    assert result is None
    assert captured["generate_calls"] == []


@pytest.mark.asyncio
async def test_run_generation_name_table_empty_when_stats_missing(monkeypatch):
    """钉住：stats_tracker 无该群统计时 name_table 为空 dict。"""
    captured, deps = _make_run_generation_deps(
        monkeypatch, messages=["m1"], min_messages=1, stats=None,
    )

    await summary_jobs.run_summary_generation("10001", 1.0, 2.0, "label", **vars(deps))

    assert captured["generate_calls"][0]["name_table"] == {}


@pytest.mark.asyncio
async def test_run_generation_name_table_from_stats_user_names(monkeypatch):
    """钉住：name_table 取自 stats.user_names（成员昵称映射）。"""
    stats = types.SimpleNamespace(user_names={"123": "小明"})
    captured, deps = _make_run_generation_deps(
        monkeypatch, messages=["m1"], min_messages=1, stats=stats,
    )

    await summary_jobs.run_summary_generation("10001", 1.0, 2.0, "label", **vars(deps))

    assert captured["generate_calls"][0]["name_table"] == {"123": "小明"}


@pytest.mark.asyncio
async def test_run_generation_swallows_llm_exception(monkeypatch):
    """钉住：generate_daily_summary 抛异常时返回 None（不外抛）。"""
    _captured, deps = _make_run_generation_deps(monkeypatch, messages=["m1"], min_messages=1)

    async def boom(**kw):
        raise RuntimeError("llm down")

    monkeypatch.setattr(summary_jobs, "generate_daily_summary", boom)

    result = await summary_jobs.run_summary_generation("10001", 1.0, 2.0, "label", **vars(deps))

    assert result is None


@pytest.mark.asyncio
async def test_generate_one_persists_on_success(monkeypatch):
    """钉住：_generate_one 生成成功时以 summary_date 入库。"""
    upserts: list[tuple] = []
    store = types.SimpleNamespace(upsert=lambda *a, **kw: upserts.append((a, kw)))

    async def fake_run(group_id, start_ts, end_ts, date_label, **kw):
        return ("正文", "model-x")

    monkeypatch.setattr(summary_jobs, "run_summary_generation", fake_run)

    await summary_jobs.generate_summary_one(
        "10001", 1.0, 2.0, "label", "2026-05-03",
        svc=None, collector=None, store=store, stats_tracker=None,
    )

    assert upserts == [(("10001", "2026-05-03", "正文", "model-x"), {"run_id": None})]


@pytest.mark.asyncio
async def test_generate_one_passes_scope_run_id_to_upsert(monkeypatch):
    """钉住接缝：真实生成路径 set_usage_scope 的 run_id 经 current_usage_run_id 传入 upsert。"""
    from quickquip.llm.usage import set_usage_scope

    upserts: list[tuple] = []
    store = types.SimpleNamespace(upsert=lambda *a, **kw: upserts.append((a, kw)))

    async def fake_run(group_id, start_ts, end_ts, date_label, **kw):
        set_usage_scope("summary", group_id=group_id, run_id="r-1")
        return ("正文", "model-x")

    monkeypatch.setattr(summary_jobs, "run_summary_generation", fake_run)

    await summary_jobs.generate_summary_one(
        "10001", 1.0, 2.0, "label", "2026-05-03",
        svc=None, collector=None, store=store, stats_tracker=None,
    )

    assert upserts == [(("10001", "2026-05-03", "正文", "model-x"), {"run_id": "r-1"})]


@pytest.mark.asyncio
async def test_generate_one_skips_persist_when_generation_returns_none(monkeypatch):
    """钉住：_run_generation 返回 None 时不入库。"""
    upserts: list[tuple] = []
    store = types.SimpleNamespace(upsert=lambda *a: upserts.append(a))

    async def fake_run(group_id, start_ts, end_ts, date_label, **kw):
        return None

    monkeypatch.setattr(summary_jobs, "run_summary_generation", fake_run)

    await summary_jobs.generate_summary_one(
        "10001", 1.0, 2.0, "label", "2026-05-03",
        svc=None, collector=None, store=store, stats_tracker=None,
    )

    assert upserts == []


@pytest.mark.asyncio
async def test_job_generate_summaries_window_at_exactly_0600(monkeypatch):
    """钉住：恰好 06:00 触发时窗口为 [昨日06:00, 今日06:00)。"""
    calls: list[tuple] = []

    async def fake_generate_one(group_id, start_ts, end_ts, date_label, summary_date, **kw):
        calls.append((group_id, start_ts, end_ts, date_label, summary_date))

    monkeypatch.setattr(summary_jobs, "datetime", _fixed_datetime(2026, 5, 4, 6, 0))
    monkeypatch.setattr(summary_jobs, "generate_summary_one", fake_generate_one)

    await summary_jobs.generate_summaries_job(
        svc=None, collector=None, store=None,
        enabled_groups=types.SimpleNamespace(all_groups=lambda: ["10001"]),
        stats_tracker=None,
    )

    expected_start = datetime(2026, 5, 3, 6, 0, tzinfo=LOCAL_TZ).timestamp()
    expected_end = datetime(2026, 5, 4, 6, 0, tzinfo=LOCAL_TZ).timestamp()
    assert calls == [(
        "10001", expected_start, expected_end,
        "2026年05月03日 06:00 至 05月04日 06:00", "2026-05-03",
    )]


@pytest.mark.asyncio
async def test_job_generate_summaries_window_crosses_month_boundary(monkeypatch):
    """钉住：月初 06:00 触发时窗口跨月，summary_date 取上月最后一天。"""
    calls: list[tuple] = []

    async def fake_generate_one(group_id, start_ts, end_ts, date_label, summary_date, **kw):
        calls.append((group_id, start_ts, end_ts, date_label, summary_date))

    monkeypatch.setattr(summary_jobs, "datetime", _fixed_datetime(2026, 6, 1, 6, 0))
    monkeypatch.setattr(summary_jobs, "generate_summary_one", fake_generate_one)

    await summary_jobs.generate_summaries_job(
        svc=None, collector=None, store=None,
        enabled_groups=types.SimpleNamespace(all_groups=lambda: ["10001"]),
        stats_tracker=None,
    )

    assert calls[0][1] == datetime(2026, 5, 31, 6, 0, tzinfo=LOCAL_TZ).timestamp()
    assert calls[0][2] == datetime(2026, 6, 1, 6, 0, tzinfo=LOCAL_TZ).timestamp()
    assert calls[0][3] == "2026年05月31日 06:00 至 06月01日 06:00"
    assert calls[0][4] == "2026-05-31"


@pytest.mark.asyncio
async def test_job_generate_summaries_window_when_fired_before_0600(monkeypatch):
    """钉住现状：00:30 触发时窗口 end 仍是"今天 06:00"（未来时刻），
    summary_date 取昨天。这是当前实现的实际行为（cron 正常不会此时触发）。"""
    calls: list[tuple] = []

    async def fake_generate_one(group_id, start_ts, end_ts, date_label, summary_date, **kw):
        calls.append((group_id, start_ts, end_ts, date_label, summary_date))

    monkeypatch.setattr(summary_jobs, "datetime", _fixed_datetime(2026, 5, 4, 0, 30))
    monkeypatch.setattr(summary_jobs, "generate_summary_one", fake_generate_one)

    await summary_jobs.generate_summaries_job(
        svc=None, collector=None, store=None,
        enabled_groups=types.SimpleNamespace(all_groups=lambda: ["10001"]),
        stats_tracker=None,
    )

    assert calls[0][1] == datetime(2026, 5, 3, 6, 0, tzinfo=LOCAL_TZ).timestamp()
    assert calls[0][2] == datetime(2026, 5, 4, 6, 0, tzinfo=LOCAL_TZ).timestamp()
    assert calls[0][4] == "2026-05-03"


@pytest.mark.asyncio
async def test_job_generate_summaries_single_group_failure_isolated(monkeypatch):
    """钉住：单群生成抛异常不影响其他群，job 本身不外抛。"""
    calls: list[str] = []

    async def fake_generate_one(group_id, start_ts, end_ts, date_label, summary_date, **kw):
        calls.append(group_id)
        if group_id == "10001":
            raise RuntimeError("boom")

    monkeypatch.setattr(summary_jobs, "datetime", _fixed_datetime(2026, 5, 4, 6, 0))
    monkeypatch.setattr(summary_jobs, "generate_summary_one", fake_generate_one)

    await summary_jobs.generate_summaries_job(
        svc=None, collector=None, store=None,
        enabled_groups=types.SimpleNamespace(all_groups=lambda: ["10001", "10002"]),
        stats_tracker=None,
    )

    assert sorted(calls) == ["10001", "10002"]


def _make_publish_deps():
    """构造 publish_summary_one / publish_summaries_job 的 send 回调，返回事件日志。"""
    events: list = []

    async def fake_send(row):
        events.append(("send", int(row["group_id"])))

    return events, fake_send


@pytest.mark.asyncio
async def test_publish_one_marks_published_in_order(monkeypatch):
    """钉住发布顺序：send → mark_published；归档永不删除（1.15.2 契约）。"""
    events, fake_send = _make_publish_deps()
    store = types.SimpleNamespace(
        mark_published=lambda gid, d, **kw: events.append(("mark", gid, d)),
    )

    row = {"group_id": "10001", "summary_date": "2026-05-03", "content": "正文", "model_used": "m"}
    await summary_jobs.publish_summary_one(row, store=store, send=fake_send)

    assert events == [
        ("send", 10001),
        ("mark", "10001", "2026-05-03"),
    ]


@pytest.mark.asyncio
async def test_publish_one_send_failure_keeps_store_and_files(monkeypatch):
    """钉住：发送失败时不 mark_published，异常不外抛。"""
    events, _fake_send = _make_publish_deps()

    async def failing_send(row):
        events.append(("send", int(row["group_id"])))
        raise RuntimeError("network down")

    store = types.SimpleNamespace(
        mark_published=lambda gid, d, **kw: events.append(("mark", gid, d)),
    )

    row = {"group_id": "10001", "summary_date": "2026-05-03", "content": "正文", "model_used": "m"}
    await summary_jobs.publish_summary_one(row, store=store, send=failing_send)

    assert events == [("send", 10001)]


@pytest.mark.asyncio
async def test_job_publish_summaries_only_publishes_enabled_groups(monkeypatch):
    """钉住：发布 job 只处理仍在启用集合里的群；已禁用群的未发布行被跳过。"""
    monkeypatch.setattr(summary_jobs, "datetime", _FixedDateTime)
    events, fake_send = _make_publish_deps()
    rows = [
        {"group_id": "10001", "summary_date": "2026-05-03", "content": "a", "model_used": "m"},
        {"group_id": "10002", "summary_date": "2026-05-03", "content": "b", "model_used": "m"},
    ]
    store = types.SimpleNamespace(
        get_unpublished=lambda: rows,
        mark_published=lambda gid, d, **kw: events.append(("mark", gid, d)),
    )
    enabled_groups = types.SimpleNamespace(all_groups=lambda: ["10001"])

    await summary_jobs.publish_summaries_job(
        store=store, enabled_groups=enabled_groups, send=fake_send,
    )

    sends = [e for e in events if e[0] == "send"]
    assert sends == [("send", 10001)]


@pytest.mark.asyncio
async def test_job_publish_summaries_skips_expired_and_exhausted_rows(monkeypatch):
    """超过补发窗口或达到重试上限的历史未发布记录会被跳过。"""
    monkeypatch.setattr(summary_jobs, "datetime", _fixed_datetime(2026, 11, 22, 10, 0))
    sent_dates: list[str] = []

    async def fake_send(row):
        sent_dates.append(row["summary_date"])

    rows = [
        {
            "group_id": "10001", "summary_date": "2026-05-25",
            "content": "old", "model_used": "m", "publish_attempts": 0,
        },
        {
            "group_id": "10001", "summary_date": "2026-11-20",
            "content": "exhausted", "model_used": "m", "publish_attempts": 3,
        },
        {
            "group_id": "10001", "summary_date": "2026-11-21",
            "content": "fresh", "model_used": "m", "publish_attempts": 1,
        },
    ]
    marked: list[tuple[str, str]] = []
    store = types.SimpleNamespace(
        get_unpublished=lambda: rows,
        mark_published=lambda gid, d, **kw: marked.append((gid, d)),
    )

    await summary_jobs.publish_summaries_job(
        store=store,
        enabled_groups=types.SimpleNamespace(all_groups=lambda: ["10001"]),
        send=fake_send,
    )

    assert sent_dates == ["2026-11-21"]
    assert marked == [("10001", "2026-11-21")]


@pytest.mark.asyncio
async def test_job_publish_summaries_serializes_same_group_and_continues_on_failure(monkeypatch):
    """同群多条待发日报按日期升序串行发送，且单条失败记录尝试次数但不阻断后续日期。"""
    import asyncio

    monkeypatch.setattr(summary_jobs, "datetime", _fixed_datetime(2026, 11, 22, 10, 0))
    in_flight = 0
    max_in_flight = 0
    order: list[str] = []

    async def fake_send(row):
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        order.append(f"start:{row['summary_date']}")
        await asyncio.sleep(0.01)
        order.append(f"end:{row['summary_date']}")
        in_flight -= 1
        if row["summary_date"] == "2026-11-20":
            raise RuntimeError("delivery unconfirmed")

    rows = [
        {"group_id": "10001", "summary_date": "2026-11-21", "content": "new", "model_used": "m"},
        {"group_id": "10001", "summary_date": "2026-11-20", "content": "prev", "model_used": "m"},
    ]
    marked: list[tuple[str, str]] = []
    failures: list[tuple[str, str, str]] = []
    store = types.SimpleNamespace(
        get_unpublished=lambda: rows,
        mark_published=lambda gid, d, **kw: marked.append((gid, d)),
        record_publish_failure=lambda gid, d, err, **kw: (failures.append((gid, d, err)) or 1),
    )

    await summary_jobs.publish_summaries_job(
        store=store,
        enabled_groups=types.SimpleNamespace(all_groups=lambda: ["10001"]),
        send=fake_send,
    )

    assert max_in_flight == 1
    assert order == [
        "start:2026-11-20",
        "end:2026-11-20",
        "start:2026-11-21",
        "end:2026-11-21",
    ]
    assert failures == [("10001", "2026-11-20", "delivery unconfirmed")]
    assert marked == [("10001", "2026-11-21")]


def test_daily_summary_store_publish_failure_counter_and_reset(tmp_path):
    """验证 DailySummaryStore 的失败计数递增、upsert 重置与 mark_published 清理错误。"""
    from quickquip.chat.daily_summary import DailySummaryStore

    store = DailySummaryStore(tmp_path / "daily.db")
    store.upsert("10001", "2026-11-20", "正文", "model-a")

    assert store.record_publish_failure("10001", "2026-11-20", "err-1") == 1
    assert store.record_publish_failure("10001", "2026-11-20", "err-2") == 2
    row = store.get("10001", "2026-11-20")
    assert row["publish_attempts"] == 2
    assert row["last_publish_error"] == "err-2"

    store.upsert("10001", "2026-11-20", "重新生成", "model-b")
    row = store.get("10001", "2026-11-20")
    assert row["publish_attempts"] == 0
    assert row["last_publish_error"] is None

    store.record_publish_failure("10001", "2026-11-20", "err-3")
    store.mark_published("10001", "2026-11-20")
    row = store.get("10001", "2026-11-20")
    assert row["published_at"] is not None
    assert row["last_publish_error"] is None


@pytest.mark.asyncio
async def test_job_publish_summaries_noop_without_unpublished(monkeypatch):
    """钉住：无未发布记录时不发送任何消息。"""
    events, fake_send = _make_publish_deps()
    store = types.SimpleNamespace(get_unpublished=lambda: [])

    await summary_jobs.publish_summaries_job(
        store=store,
        enabled_groups=types.SimpleNamespace(all_groups=lambda: []),
        send=fake_send,
    )

    assert events == []


@pytest.mark.asyncio
async def test_send_daily_summary_now_window_starts_yesterday_0600(monkeypatch):
    """钉住：手动触发窗口为 [昨日06:00, 当前时刻)，date_label 按此刻渲染。"""
    read_calls: list[tuple] = []

    def fake_read_window(group_id, start_ts, end_ts, **_kw):
        read_calls.append((group_id, start_ts, end_ts))
        return ["m1"]

    run_calls: list[tuple] = []

    async def fake_run_generation(group_id, start_ts, end_ts, date_label, **kw):
        run_calls.append((group_id, start_ts, end_ts, date_label))
        return ("正文", "model-a")

    monkeypatch.setattr(daily_summary_plugin, "datetime", _fixed_datetime(2026, 5, 4, 15, 30))
    monkeypatch.setattr(
        daily_summary_plugin,
        "daily_enabled_groups",
        types.SimpleNamespace(contains=lambda gid: True),
    )
    monkeypatch.setattr(daily_summary_plugin.chat_archive, "read_window", fake_read_window)
    monkeypatch.setattr(
        daily_summary_plugin,
        "get_llm_service",
        lambda: types.SimpleNamespace(
            config=types.SimpleNamespace(daily_summary=types.SimpleNamespace(min_messages=1)),
        ),
    )
    monkeypatch.setattr(daily_summary_plugin, "_on_cooldown", lambda gid: False)
    monkeypatch.setattr(daily_summary_plugin, "_mark_triggered", lambda gid: None)
    monkeypatch.setattr(summary_jobs, "run_summary_generation", fake_run_generation)
    async def fake_send_long(*a, **kw):
        return None

    monkeypatch.setattr(daily_summary_plugin, "_send_long_message", fake_send_long)

    await daily_summary_plugin.send_daily_summary_now("10001", types.SimpleNamespace())

    expected_start = datetime(2026, 5, 3, 6, 0, tzinfo=LOCAL_TZ).timestamp()
    expected_end = datetime(2026, 5, 4, 15, 30, tzinfo=LOCAL_TZ).timestamp()
    assert read_calls == [("10001", expected_start, expected_end)]
    assert run_calls[0][3] == "2026年05月03日 06:00 至 05月04日 15:30"


@pytest.mark.asyncio
async def test_send_daily_summary_now_raises_typed_not_enabled_and_cooldown(monkeypatch):
    """未开启与冷却分别抛出对应类型的异常。"""
    monkeypatch.setattr(
        daily_summary_plugin,
        "daily_enabled_groups",
        types.SimpleNamespace(contains=lambda gid: False),
    )
    with pytest.raises(daily_summary_plugin.DailySummaryNotEnabledError):
        await daily_summary_plugin.send_daily_summary_now("10001", types.SimpleNamespace())

    monkeypatch.setattr(
        daily_summary_plugin,
        "daily_enabled_groups",
        types.SimpleNamespace(contains=lambda gid: True),
    )
    monkeypatch.setattr(daily_summary_plugin, "_on_cooldown", lambda gid: True)
    with pytest.raises(daily_summary_plugin.DailySummaryCooldownError):
        await daily_summary_plugin.send_daily_summary_now("10001", types.SimpleNamespace())


@pytest.mark.asyncio
async def test_send_daily_summary_now_insufficient_messages_carries_counts(monkeypatch):
    """钉住：消息不足抛 DailySummaryInsufficientMessagesError，携带 current/minimum 属性。"""
    monkeypatch.setattr(daily_summary_plugin, "datetime", _fixed_datetime(2026, 5, 4, 15, 30))
    monkeypatch.setattr(
        daily_summary_plugin,
        "daily_enabled_groups",
        types.SimpleNamespace(contains=lambda gid: True),
    )
    monkeypatch.setattr(
        daily_summary_plugin.chat_archive, "read_window",
        lambda *a, **kw: ["m1", "m2", "m3"],
    )
    monkeypatch.setattr(
        daily_summary_plugin,
        "get_llm_service",
        lambda: types.SimpleNamespace(
            config=types.SimpleNamespace(daily_summary=types.SimpleNamespace(min_messages=10)),
        ),
    )
    monkeypatch.setattr(daily_summary_plugin, "_on_cooldown", lambda gid: False)
    monkeypatch.setattr(daily_summary_plugin, "_mark_triggered", lambda gid: None)

    with pytest.raises(daily_summary_plugin.DailySummaryInsufficientMessagesError) as exc_info:
        await daily_summary_plugin.send_daily_summary_now("10001", types.SimpleNamespace())
    assert exc_info.value.current == 3
    assert exc_info.value.minimum == 10


@pytest.mark.asyncio
async def test_send_daily_summary_now_raises_when_generation_returns_none(monkeypatch):
    """钉住：_run_generation 返回 None 时抛 DailySummaryGenerationFailedError。"""
    monkeypatch.setattr(daily_summary_plugin, "datetime", _fixed_datetime(2026, 5, 4, 15, 30))
    monkeypatch.setattr(
        daily_summary_plugin,
        "daily_enabled_groups",
        types.SimpleNamespace(contains=lambda gid: True),
    )
    monkeypatch.setattr(
        daily_summary_plugin.chat_archive, "read_window",
        lambda *a, **kw: ["m1"],
    )
    monkeypatch.setattr(
        daily_summary_plugin,
        "get_llm_service",
        lambda: types.SimpleNamespace(
            config=types.SimpleNamespace(daily_summary=types.SimpleNamespace(min_messages=1)),
        ),
    )
    monkeypatch.setattr(daily_summary_plugin, "_on_cooldown", lambda gid: False)
    monkeypatch.setattr(daily_summary_plugin, "_mark_triggered", lambda gid: None)

    async def fake_run(*a, **kw):
        return None

    monkeypatch.setattr(summary_jobs, "run_summary_generation", fake_run)

    with pytest.raises(daily_summary_plugin.DailySummaryGenerationFailedError):
        await daily_summary_plugin.send_daily_summary_now("10001", types.SimpleNamespace())


@pytest.mark.asyncio
async def test_job_publish_summaries_wiring_matches_signature(monkeypatch):
    """钉住生产接线（Deep-CR：旧 collector kwarg 曾逃过单测直达定时任务）。"""
    monkeypatch.setattr(summary_jobs, "datetime", _FixedDateTime)
    sent: list[dict] = []

    class _Bot:
        pass

    class _NoneBotStub:
        @staticmethod
        def get_bot():
            return _Bot()

    monkeypatch.setattr(daily_summary_plugin, "nonebot", _NoneBotStub)
    async def _fake_send_long(bot, gid, content):
        sent.append({"gid": gid, "content": content})

    monkeypatch.setattr(
        daily_summary_plugin, "_send_long_message", _fake_send_long,
    )
    rows = [{"group_id": "10001", "summary_date": "2026-05-03", "content": "a", "model_used": "m"}]
    marked: list[tuple] = []
    monkeypatch.setattr(
        daily_summary_plugin.daily_store, "get_unpublished",
        lambda: rows, raising=False,
    )
    monkeypatch.setattr(
        daily_summary_plugin.daily_store, "mark_published",
        lambda gid, d, **kw: marked.append((gid, d)), raising=False,
    )
    monkeypatch.setattr(
        daily_summary_plugin.daily_enabled_groups,
        "all_groups", lambda: ["10001"], raising=False,
    )
    await daily_summary_plugin._job_publish_summaries()
    assert sent == [{"gid": 10001, "content": "a"}]
    assert marked == [("10001", "2026-05-03")]


@pytest.mark.asyncio
async def test_publish_summaries_job_skips_expired_before_max_attempts_warning(caplog):
    """过期且已达重试上限的历史记录应走过期分支，不持续刷 WARNING。"""
    store = types.SimpleNamespace(
        get_unpublished=lambda: [
            {
                "group_id": "10001",
                "summary_date": "2026-05-01",
                "content": "old",
                "publish_attempts": summary_jobs.MAX_PUBLISH_ATTEMPTS,
            },
        ],
        mark_published=lambda *a: None,
    )
    enabled = types.SimpleNamespace(all_groups=lambda: ["10001"])
    sent: list[dict] = []

    async def _send(row: dict) -> None:
        sent.append(row)

    with caplog.at_level("INFO", logger="quickquip.chat.summary_jobs"):
        await summary_jobs.publish_summaries_job(
            store=store,
            enabled_groups=enabled,
            send=_send,
            now=datetime(2026, 5, 10, 9, 0, tzinfo=LOCAL_TZ),
        )

    assert sent == []
    assert any("skipping expired summary" in rec.message for rec in caplog.records)
    assert not any(rec.levelname == "WARNING" for rec in caplog.records)


@pytest.mark.parametrize("kind", ["daily", "weekly"])
async def test_scheduled_publish_blocks_without_sending_or_overwriting(tmp_path, monkeypatch, kind):
    from quickquip.chat.daily_summary import DailySummaryStore
    from quickquip.chat.period_report import PeriodReportStore
    from quickquip.common.bot_action_trace import current_bot_action_trace
    from quickquip.common.sensitive_filter import DEFAULT_OUTPUT_FALLBACK
    from tests.fixtures.sensitive_filter import make_sensitive_filter

    original = "Previously generated FoOb summary"
    sensitive = make_sensitive_filter(tmp_path, "block", "foob")
    monkeypatch.setattr("quickquip.common.sensitive_filter.get_filter", lambda: sensitive)
    sent = []

    async def send_group_msg(*, group_id, message):
        sent.append((group_id, str(message), current_bot_action_trace().reply_preview))

    bot = types.SimpleNamespace(send_group_msg=send_group_msg)
    enabled_groups = types.SimpleNamespace(all_groups=lambda: ["10001"])
    monkeypatch.setattr(daily_summary_plugin, "nonebot", types.SimpleNamespace(get_bot=lambda: bot))
    if kind == "daily":
        store = DailySummaryStore(tmp_path / "daily.db")
        key = ("10001", _FixedDateTime.now().date().isoformat())
        store.upsert(*key, original, "model", "run-id")
        monkeypatch.setattr(summary_jobs, "datetime", _FixedDateTime)
        monkeypatch.setattr(daily_summary_plugin, "daily_store", store)
        monkeypatch.setattr(daily_summary_plugin, "daily_enabled_groups", enabled_groups)
        await daily_summary_plugin._job_publish_summaries()
    else:
        store = PeriodReportStore(tmp_path / "period.db")
        key = ("10001", kind, "2026-W18")
        store.upsert(*key, original, "model", "run-id")
        monkeypatch.setattr(daily_summary_plugin, "period_store", store)
        monkeypatch.setattr(daily_summary_plugin, "weekly_enabled_groups", enabled_groups)
        await daily_summary_plugin._job_publish_period_reports(kind)

    assert sent == []
    stored = store.get(*key)
    assert stored["published_at"] is None
    assert stored["content"] == original
    assert stored["last_publish_error"] == "sensitive_output_blocked"
    assert stored["publish_attempts"] == 0
    args = () if kind == "daily" else (kind,)
    assert store.get_unpublished(*args) == []
    store.upsert(*key, DEFAULT_OUTPUT_FALLBACK)
    assert store.get_unpublished(*args) == []
    store.upsert(*key, "Clean", "model", "run-id")
    assert [row["content"] for row in store.get_unpublished(*args)] == ["Clean"]
    assert stored["model_used"] == "model"
    assert stored["run_id"] == "run-id"


async def test_filtered_delivery_does_not_overwrite_a_regenerated_summary(tmp_path):
    from quickquip.chat.daily_summary import DailySummaryStore

    store = DailySummaryStore(tmp_path / "daily.db")
    key = ("10001", "2026-05-03")
    store.upsert(*key, "Original FoOb text", "old-model")
    old_row = store.get(*key)

    async def send(row):
        store.upsert(*key, "Regenerated clean text", "new-model")
        return False

    await summary_jobs.publish_summary_one(old_row, store=store, send=send)

    current = store.get(*key)
    assert current["content"] == "Regenerated clean text"
    assert current["published_at"] is None


@pytest.mark.parametrize("delivered", [True, False])
async def test_report_retries_only_state_write(tmp_path, monkeypatch, delivered):
    from unittest.mock import AsyncMock
    from quickquip.chat.daily_summary import DailySummaryStore

    store = DailySummaryStore(tmp_path / "reports.db")
    key = ("10001", "2026-05-03")
    store.upsert(*key, "正文")
    method = "mark_published" if delivered else "mark_blocked"
    mark = getattr(store, method)
    attempts = 0

    def intermittent(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts <= 2:
            raise RuntimeError("temporary failure")
        return mark(*args, **kwargs)

    monkeypatch.setattr(store, method, intermittent)
    send = AsyncMock(return_value=delivered)
    await summary_jobs.publish_summary_one(store.get(*key), store=store, send=send)
    send.assert_awaited_once()
    assert store.get_unpublished() == []
    assert bool(store.get(*key)["published_at"]) is delivered


@pytest.mark.parametrize("result", [True, False, OSError("offline")])
async def test_report_write_lock_leaves_event_loop_free(tmp_path, monkeypatch, result):
    import asyncio
    from contextlib import closing
    from unittest.mock import AsyncMock
    from quickquip.chat.daily_summary import DailySummaryStore

    store = DailySummaryStore(tmp_path / "daily.db")
    key = ("10001", "2026-05-03")
    store.upsert(*key, "正文")
    row = store.get(*key)
    connect = store._connect
    loop = asyncio.get_running_loop()
    writing = asyncio.Event()
    writes = 0

    def trace(sql):
        nonlocal writes
        if sql.startswith("UPDATE"):
            writes += 1
            loop.call_soon_threadsafe(writing.set)

    def traced_connect():
        conn = connect()
        conn.set_trace_callback(trace)
        return conn

    send = AsyncMock(side_effect=[result])
    with closing(connect()) as lock:
        lock.execute("BEGIN IMMEDIATE")
        monkeypatch.setattr(store, "_connect", traced_connect)
        task = asyncio.create_task(summary_jobs.publish_summary_one(row, store=store, send=send))
        try:
            # The loop must be able to release the lock during the first UPDATE.
            await asyncio.wait_for(writing.wait(), timeout=3)
        finally:
            lock.rollback()
            await task
    assert writes == 1
    send.assert_awaited_once()
    saved = store.get(*key)
    assert bool(saved["published_at"]) is (result is True)
    assert saved["publish_attempts"] == int(isinstance(result, OSError))
    assert (saved["last_publish_error"] == "sensitive_output_blocked") is (result is False)


async def test_concurrent_daily_reports_isolate_budget_and_persist_only_clean_results(
    tmp_path, monkeypatch,
):
    import asyncio
    from quickquip.chat.daily_summary import DailySummaryStore
    from quickquip.llm import summarize, usage
    from quickquip.llm.config import DailySummaryConfig
    from quickquip.llm.provider import LLMResponse
    from quickquip.llm.provider.base import BaseProviderClient
    from quickquip.llm.usage_store import LLMUsageStore
    from tests.fixtures.sensitive_filter import make_sensitive_filter
    from quickquip.llm.config import LLMConfig, PersonaConfig, ProviderConfig

    store = DailySummaryStore(tmp_path / "daily.db")
    usage_db = LLMUsageStore(tmp_path / "usage.db")
    monkeypatch.setattr("quickquip.llm.usage_store.usage_store", usage_db)
    sensitive = make_sensitive_filter(tmp_path, "block", "花生")
    monkeypatch.setattr(summarize, "get_filter", lambda: sensitive)
    config = LLMConfig(
        daily_summary=DailySummaryConfig(min_messages=1),
        providers={"a": ProviderConfig(
            id="a", protocol="openai", base_url="https://example.test/v1",
            api_key_env="A_KEY", default_model="m1", models=["m1"],
        )},
        personas={"default": PersonaConfig(
            id="default", display_name="默认", system_prompt="测试",
        )},
    )
    messages = [{"ts": 1600000000.0, "sender": "A", "text": "消息"}]
    counts = {"10001": 0, "10002": 0}
    key = "2026-05-03"
    store.upsert("10002", key, "旧正文", "original", "previous")

    class Client(BaseProviderClient):
        async def _complete_non_stream(self, request):
            await asyncio.sleep(0)
            gid = next(g for g in counts if g in request.messages[0].content)
            counts[gid] += 1
            text = "恢复正文" if gid == "10001" and counts[gid] == 2 else "鲜花生长"
            return LLMResponse(text=text, model=request.model)

    monkeypatch.setattr(summarize, "build_provider_client", Client)
    svc = types.SimpleNamespace(
        config=config,
        get_group_settings=lambda gid: types.SimpleNamespace(
            provider_id="a", model="m1", persona_id="default",
        ),
    )
    await asyncio.gather(*(
        summary_jobs.generate_summary_one(
            gid, 0, 1, gid, key, svc=svc, store=store,
            collector=types.SimpleNamespace(read_window=lambda *args, **_kw: messages),
            stats_tracker=types.SimpleNamespace(get_stats=lambda gid: None),
        )
        for gid in counts
    ))
    await usage.drain_usage_tasks()
    assert counts == {"10001": 2, "10002": 2}
    assert store.get("10001", key)["content"] == "恢复正文"
    assert store.get("10002", key)["content"] == "旧正文"
    assert store.get("10002", key)["run_id"] == "previous"
    with usage_db.connect() as conn:
        rows = conn.execute(
            "SELECT group_id, run_id, response_outcome FROM llm_usage_events"
        ).fetchall()
    assert len(rows) == 4
    assert len({r["run_id"] for r in rows}) == 2
    for row in rows:
        assert (row["run_id"] == store.get("10001", key)["run_id"]) == (row["group_id"] == "10001")
