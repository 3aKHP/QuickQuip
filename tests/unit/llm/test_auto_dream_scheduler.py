"""Unit tests for AutoDreamScheduler 8-step funnel, fair scheduling, manual dispatch & adapters."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
import sys
import types

from apscheduler.schedulers.asyncio import AsyncIOScheduler
import pytest

from quickquip.adapters.nonebot import auto_dream_jobs, group_messages
from quickquip.adapters.nonebot.config_control import replace_report_schedules
from quickquip.chat.archive import ChatArchive
from quickquip.chat.history_query import HistoryQueryService
from quickquip.llm.auto_dream import (
    AutoDreamConfig,
    AutoDreamScheduler,
    AutoDreamService,
    is_meaningful_human_message,
)
from quickquip.llm.config import (
    LLMConfig,
    MemberProfilesConfig,
    ProviderConfig,
    RuntimeConfig,
    SubAgentsConfig,
)
from quickquip.llm.mcp import MCPClientManager
from quickquip.llm.provider import LLMResponse
from quickquip.llm.service import LLMService
from quickquip.llm.store import LLMStore
from quickquip.llm.subagents import SubAgentRunner
from quickquip.profiles.service import ProfileService
from quickquip.profiles.store import ProfileStore

G1 = "10001"
G2 = "10002"
G3 = "10003"
BOT_ID = "99999"


def _make_config(**ad_overrides) -> LLMConfig:
    ad = AutoDreamConfig(**ad_overrides)
    return LLMConfig(
        runtime=RuntimeConfig(enabled=True, default_provider="p1", memory_enabled=True),
        subagents=SubAgentsConfig(
            enabled=True, max_concurrent_global=4, max_concurrent_per_scope=1
        ),
        member_profiles=MemberProfilesConfig(enabled=False, archivist_write_enabled=False),
        auto_dream=ad,
        providers={
            "p1": ProviderConfig(
                id="p1",
                protocol="openai",
                base_url="https://api.example.test/v1",
                api_key_env="P1_KEY",
                default_model="m1",
                models=["m1"],
            )
        },
    )


def _seed_human_messages(archive: ChatArchive, group_id: str, count: int, *, base_ts: float):
    for i in range(count):
        archive.record(
            group_id,
            f"用户{i % 3}",
            f"这是一条有意义的长聊消息编号 {i}",
            ts=base_ts + i,
            user_id=f"10000{i % 3}",
            message_id=f"m_{group_id}_{i}",
        )


def test_meaningful_human_message_filter():
    assert is_meaningful_human_message(
        {"user_id": "100001", "text": "正常聊天内容"}, bot_self_id=BOT_ID
    )
    assert not is_meaningful_human_message(
        {"user_id": BOT_ID, "text": "Bot 自己的发言"}, bot_self_id=BOT_ID
    )
    assert not is_meaningful_human_message(
        {"user_id": None, "text": "无 user_id 历史回灌"}, bot_self_id=BOT_ID
    )
    assert not is_meaningful_human_message(
        {"user_id": "100001", "text": "[图片][动画表情] "}, bot_self_id=BOT_ID
    )
    assert not is_meaningful_human_message(
        {"user_id": "100001", "text": "/llm dream status"}, bot_self_id=BOT_ID
    )
    assert not is_meaningful_human_message(
        {"user_id": "100001", "text": "好"}, bot_self_id=BOT_ID
    )


@pytest.mark.asyncio
async def test_scheduler_eight_step_funnel_tail_anchor_and_fair_order(tmp_path: Path):
    store = LLMStore(tmp_path / "llm.db")
    archive = ChatArchive(tmp_path / "chat_archive.db")
    hq = HistoryQueryService(archive)
    p_store = ProfileStore(tmp_path / "member_profiles.db")
    p_store.set_bot_self_id(BOT_ID)
    p_svc = ProfileService(p_store)

    now_box = {"ts": 1_800_000_000.0}
    idle_ts = now_box["ts"] - 3600.0  # 1 hour ago (> 20m idle)

    # Seed 3 groups with enough idle meaningful messages; G1 has 35 (> max_scan_messages=25)
    _seed_human_messages(archive, G1, 35, base_ts=idle_ts - 100)
    _seed_human_messages(archive, G2, 10, base_ts=idle_ts - 100)
    _seed_human_messages(archive, G3, 10, base_ts=idle_ts - 100)
    # Add noise messages to G2 (bot / slash / media-only) that must not inflate count
    archive.record(G2, "Bot", "机器人消息", ts=idle_ts, user_id=BOT_ID, message_id="m_noise_1")
    archive.record(G2, "甲", "[图片]", ts=idle_ts, user_id="100001", message_id="m_noise_2")
    archive.record(G2, "甲", "/help", ts=idle_ts, user_id="100001", message_id="m_noise_3")

    # Opt-in G1, G2, G3 explicitly while global enabled=False
    store.set_auto_dream_group_flag(G1, True)
    store.set_auto_dream_group_flag(G2, True)
    store.set_auto_dream_group_flag(G3, True)
    # G1 ran more recently (20h ago), G2 never ran (0), G3 ran 30h ago -> fair order: G2, G3, G1
    store.update_auto_dream_state(G1, last_run_at=now_box["ts"] - 20 * 3600)
    store.update_auto_dream_state(G3, last_run_at=now_box["ts"] - 30 * 3600)

    cfg = _make_config(
        enabled=False,
        min_new_messages=10,
        max_scan_messages=25,
        idle_minutes=20,
        min_interval_hours=12,
        max_group_runs_per_day=2,
        max_global_runs_per_day=10,
    )
    dispatched_order: list[str] = []

    class _NoopClient:
        async def complete(self, request):
            return LLMResponse(text="整理完成。", model="m1")

    memory_enabled_box = {"enabled": True}
    svc = AutoDreamService(
        get_config=lambda: cfg,
        get_store=lambda: store,
        chat_archive=archive,
        history_query=hq,
        subagent_runner=SubAgentRunner(),
        get_profile_service=lambda: p_svc,
        get_memory_enabled=lambda _gid: memory_enabled_box["enabled"],
        build_provider_client_fn=lambda provider, **kw: _NoopClient(),
        now_fn=lambda: now_box["ts"],
    )
    orig_run = svc.run_group_once

    async def _tracked_run(group_id, **kwargs):
        dispatched_order.append(str(group_id))
        return await orig_run(group_id, **kwargs)

    svc.run_group_once = _tracked_run  # type: ignore[method-assign]
    sched = AutoDreamScheduler(svc, now_fn=lambda: now_box["ts"])

    # AUTO_DREAM_SPEC.max_concurrent_global = 2 -> top 2 by last_run_at ASC: G2, G3
    tick1 = await sched.tick()
    assert tick1["dispatched"] == [G2, G3]
    await asyncio.gather(*list(sched._active_tasks))
    assert dispatched_order == [G2, G3]

    # Next tick dispatches G1 (G2 & G3 are now within 12h min_interval)
    tick2 = await sched.tick()
    assert tick2["dispatched"] == [G1]
    await asyncio.gather(*list(sched._active_tasks))

    # G1 hit max_scan_messages=25 out of 35 -> skipped_older == 10!
    g1_runs = store.list_auto_dream_runs(group_id=G1)
    assert len(g1_runs) == 1
    assert g1_runs[0]["scanned_messages"] == 25
    assert g1_runs[0]["skipped_older"] == 10

    # Active group gate: add a fresh message in G1 -> group_active
    now_box["ts"] += 13 * 3600
    archive.record(
        G1, "甲", "刚刚发了一条热聊消息",
        ts=now_box["ts"] - 60, user_id="100001", message_id="m_hot",
    )
    assert sched.evaluate_group(G1, now=now_box["ts"]).reason == "group_active"

    # Dual-domain disabled short-circuit via public constructor hooks (scheduler + manual run)
    memory_enabled_box["enabled"] = False
    assert sched.evaluate_group(G1, now=now_box["ts"]).reason == "domains_disabled"
    disabled_manual = svc.start_manual_run(G1)
    assert disabled_manual.ok is False and disabled_manual.status == "disabled"


@pytest.mark.asyncio
async def test_scheduler_daily_cleanup_and_manual_run_non_blocking_exclusivity(tmp_path: Path):
    store = LLMStore(tmp_path / "llm.db")
    archive = ChatArchive(tmp_path / "chat_archive.db")
    hq = HistoryQueryService(archive)
    archive.record(G1, "甲", "测试手动触发消息", ts=1000.0, user_id="100001", message_id="m1")

    # Seed expired tombstone and expired run
    mid = store.add_memory(G1, "过期墓碑内容", writer="command")
    store.delete_memory(G1, mid, version=1, deleted_by="command", tombstone_ttl_days=1)
    store.create_auto_dream_run(
        run_id="dr_old", group_id=G1, trigger_kind="manual", started_at=100.0
    )
    store.update_auto_dream_run("dr_old", status="completed", finished_at=200.0)

    entered = asyncio.Event()
    gate = asyncio.Event()

    class _BlockingClient:
        async def complete(self, request):
            entered.set()
            await gate.wait()
            return LLMResponse(text="done", model="m1")

    now_ts = 1_900_000_000.0
    cfg = _make_config(enabled=False, run_retention_days=7)
    svc = AutoDreamService(
        get_config=lambda: cfg,
        get_store=lambda: store,
        chat_archive=archive,
        history_query=hq,
        subagent_runner=SubAgentRunner(),
        build_provider_client_fn=lambda provider, **kw: _BlockingClient(),
        now_fn=lambda: now_ts,
    )
    sched = AutoDreamScheduler(svc, now_fn=lambda: now_ts)

    # Tick runs daily cleanup once per Beijing date
    t1 = await sched.tick()
    assert t1["cleanup"]["tombstones"] >= 1
    assert t1["cleanup"]["runs"] == 1
    t2 = await sched.tick()
    assert t2["cleanup"] == {"tombstones": 0, "runs": 0}

    # Private scope rejected immediately
    priv = svc.start_manual_run("private:100001")
    assert priv.ok is False and priv.status == "invalid_scope"

    # Non-blocking manual run returns run_id immediately; concurrent same-group call returns busy
    start1 = svc.start_manual_run(G1)
    assert start1.ok is True and start1.status == "started" and start1.run_id.startswith("dr_")
    start2 = svc.start_manual_run(G1)
    assert start2.ok is False and start2.status == "busy"
    assert len(store.list_auto_dream_runs(group_id=G1)) == 1  # no noise row for busy!

    # Wait until the background task deterministically reaches the blocked provider call
    await asyncio.wait_for(entered.wait(), timeout=1.0)

    # Shutdown drains scheduler + service cleanly even while model is blocked
    await sched.shutdown(timeout=1.0)
    assert sched.active_task_count == 0
    assert len(svc._managed_tasks) == 0


@pytest.mark.asyncio
async def test_manual_run_gate_rejection_after_preclaim_releases_lock_and_closes_run(
    tmp_path: Path,
):
    """If config toggles off between start_manual_run() pre-claim and task execution,
    both the in-memory group claim and the pre-created running row must be cleaned up."""
    store = LLMStore(tmp_path / "llm.db")
    archive = ChatArchive(tmp_path / "chat_archive.db")
    hq = HistoryQueryService(archive)
    cfg = _make_config(enabled=True)
    runner = SubAgentRunner()

    svc = AutoDreamService(
        get_config=lambda: cfg,
        get_store=lambda: store,
        chat_archive=archive,
        history_query=hq,
        subagent_runner=runner,
        get_memory_enabled=lambda _gid: True,
    )

    started = svc.start_manual_run(G1)
    assert started.ok is True and started.status == "started"
    assert store.has_running_auto_dream_run(G1) is True

    # Simulate hot-reload disabling subagents BEFORE the scheduled task runs its first step
    cfg.subagents.enabled = False
    pending = list(svc._managed_tasks)
    assert len(pending) == 1
    result = await pending[0]
    assert result["ok"] is False
    assert result["error_code"] == "subagents_disabled"
    assert store.has_running_auto_dream_run(G1) is False
    closed = store.get_auto_dream_run(started.run_id)
    assert closed is not None
    assert closed["status"] == "failed"
    assert closed["error_code"] == "subagents_disabled"

    # Re-enabling allows immediate re-claim (no leaked _running_groups lock)
    cfg.subagents.enabled = True
    assert svc._try_claim_group(G1) is True
    svc._release_group(G1)


@pytest.mark.asyncio
async def test_llm_service_shutdown_order_and_adapter_wiring(tmp_path: Path, monkeypatch):
    # 1. LLMService.shutdown drains auto_dream_scheduler BEFORE subagent_runner
    order: list[str] = []

    class _FakeDreamScheduler:
        async def shutdown(self, *, timeout=None):
            order.append("auto_dream_scheduler")

    class _FakeRunner:
        async def shutdown(self, *, timeout=None):
            order.append("subagent_runner")

    svc = LLMService.__new__(LLMService)
    svc._auto_dream_service = None
    svc._auto_dream_scheduler = None
    svc.mcp_manager = MCPClientManager()
    svc.subagent_runner = _FakeRunner()  # type: ignore[assignment]
    svc._init_mcp_lifecycle()
    svc.bind_auto_dream(object(), _FakeDreamScheduler())
    assert svc.auto_dream_scheduler is not None
    await svc.shutdown(timeout=2.0)
    assert order == ["auto_dream_scheduler", "subagent_runner"]

    # 2. ProfileStore.observe_group_member_role + group_messages._observe_group_role_cache:
    #    - ordinary member messages cause zero SQLite writes
    #    - demotion after replace_group_roles() (api_refresh) clears SQLite
    #    - demotion after fresh ProfileStore instance (process restart) clears SQLite
    db_path = tmp_path / "member_profiles.db"
    p_store = ProfileStore(db_path)
    write_calls: list[tuple] = []
    orig_upsert = p_store.upsert_group_member_role

    def _spy_upsert(*args, **kwargs):
        write_calls.append(args)
        return orig_upsert(*args, **kwargs)

    monkeypatch.setattr(p_store, "upsert_group_member_role", _spy_upsert)
    monkeypatch.setattr(group_messages, "profile_store", p_store)

    def _ev(uid: str, role: str):
        return types.SimpleNamespace(
            group_id=int(G1),
            self_id=int(BOT_ID),
            user_id=int(uid),
            sender=types.SimpleNamespace(role=role),
        )

    group_messages._observe_group_role_cache(_ev("100001", "member"))
    assert p_store.get_bot_self_id() == BOT_ID
    assert write_calls == []  # ordinary member message -> zero role table write!

    group_messages._observe_group_role_cache(_ev("800001", "admin"))
    group_messages._observe_group_role_cache(_ev("800001", "admin"))  # deduped!
    assert len(write_calls) == 1
    assert p_store.get_group_roles(G1) == (set(), {"800001"})

    group_messages._observe_group_role_cache(_ev("800001", "member"))  # demoted -> cleared!
    assert len(write_calls) == 2
    assert p_store.get_group_roles(G1) == (set(), set())

    # After api_refresh (replace_group_roles), demotion via event clears SQLite immediately
    p_store.replace_group_roles(G1, owners=["800002"], admins=["800003"], source="api_refresh")
    group_messages._observe_group_role_cache(_ev("800003", "member"))
    assert p_store.get_group_roles(G1) == ({"800002"}, set())

    # After simulated process restart (new ProfileStore instance), demotion still clears SQLite
    restarted_store = ProfileStore(db_path)
    restart_writes: list[tuple] = []
    orig_restart_upsert = restarted_store.upsert_group_member_role

    def _spy_restart_upsert(*args, **kwargs):
        restart_writes.append(args)
        return orig_restart_upsert(*args, **kwargs)

    monkeypatch.setattr(restarted_store, "upsert_group_member_role", _spy_restart_upsert)
    monkeypatch.setattr(group_messages, "profile_store", restarted_store)
    group_messages._observe_group_role_cache(_ev("100001", "member"))
    assert restart_writes == []  # ordinary member after restart -> zero write!
    group_messages._observe_group_role_cache(_ev("800002", "member"))  # former owner demoted!
    assert len(restart_writes) == 1
    assert restarted_store.get_group_roles(G1) == (set(), set())

    # 3. Blocking #1 regression: real LLMService.get_group_settings(gid) wired via message_pipeline
    from quickquip.app import message_pipeline

    real_svc = LLMService(db_path=tmp_path / "llm_wire.db", config=_make_config(enabled=True))
    monkeypatch.setattr(message_pipeline, "_llm_bindings_done", False)
    monkeypatch.setattr(message_pipeline, "auto_dream_service", None)
    monkeypatch.setattr(message_pipeline, "auto_dream_scheduler", None)
    monkeypatch.setattr(message_pipeline, "get_llm_service", lambda: real_svc)
    monkeypatch.setattr(message_pipeline, "ensure_profiles_initialized", lambda: None)
    message_pipeline._ensure_llm_bindings()
    assert real_svc.auto_dream_service is not None
    can_mem, can_prof = real_svc.auto_dream_service.resolve_write_domains(G1)
    assert can_mem is True
    assert can_prof is False

    # 4. config_control reschedules auto_dream_scan when tick_interval_minutes changes
    ap_sched = AsyncIOScheduler()
    monkeypatch.setitem(
        sys.modules, "nonebot_plugin_apscheduler", types.SimpleNamespace(scheduler=ap_sched)
    )
    old_cfg = LLMConfig(auto_dream=AutoDreamConfig(tick_interval_minutes=15))
    new_cfg = replace(old_cfg, auto_dream=AutoDreamConfig(tick_interval_minutes=30))
    auto_dream_jobs.register_auto_dream_scan_job(15)
    ap_sched.start(paused=True)
    try:
        rollback = replace_report_schedules(old_cfg, new_cfg)
        job = ap_sched.get_job("auto_dream_scan")
        assert job is not None
        assert int(job.trigger.interval.total_seconds()) == 30 * 60
        rollback()
        job_back = ap_sched.get_job("auto_dream_scan")
        assert job_back is not None
        assert int(job_back.trigger.interval.total_seconds()) == 15 * 60
    finally:
        ap_sched.shutdown(wait=False)
        await asyncio.sleep(0)
