"""Unit tests for /llm dream group commands and non-blocking auto_dream_now web action."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from quickquip.adapters.nonebot import web_admin_actions
from quickquip.adapters.nonebot.command_parts import auto_dream as auto_dream_cmd_mod
from quickquip.adapters.nonebot.command_parts import llm as llm_cmd_mod
from quickquip.app.web.action_queue import WebAdminAction, WebAdminActionQueue
from quickquip.chat.archive import ChatArchive
from quickquip.chat.history_query import HistoryQueryService
from quickquip.common import admins as admins_mod
from quickquip.llm.auto_dream.models import ManualRunStartResult
from quickquip.llm.auto_dream.service import AutoDreamService
from quickquip.llm.config import AutoDreamConfig, LLMConfig, MemberProfilesConfig, ProviderConfig
from quickquip.llm.service import LLMService
from quickquip.llm.subagents.runner import SubAgentRunner
from quickquip.profiles.service import ProfileService
from quickquip.profiles.store import ProfileStore


class _FinishSignal(Exception):
    def __init__(self, msg: str) -> None:
        self.msg = msg


class _FakeMatcher:
    def __init__(self) -> None:
        self.handler = None
        self.sent: list[str] = []

    def handle(self):
        def _decorator(fn):
            self.handler = fn
            return fn

        return _decorator

    async def send(self, msg) -> None:
        self.sent.append(str(msg))

    async def finish(self, msg) -> None:
        raise _FinishSignal(str(msg))


def _make_event(
    text: str,
    *,
    group_id: int | None = 10001,
    user_id: int = 20001,
    role: str = "member",
):
    return SimpleNamespace(
        message_type="private" if group_id is None else "group",
        group_id=group_id,
        user_id=user_id,
        self_id=999999,
        sender=SimpleNamespace(role=role, card="", nickname=""),
        get_message=lambda: text,
    )


def _register_llm_matcher() -> _FakeMatcher:
    llm_matcher = _FakeMatcher()
    other_matcher = _FakeMatcher()

    def _on_command(name: str, **_kwargs):
        return llm_matcher if name == "llm" else other_matcher

    seg = SimpleNamespace(text=str, image=str, record=str)
    llm_cmd_mod.register_llm_commands(_on_command, list, seg)
    return llm_matcher


def _build_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    admins_toml = tmp_path / "admins.toml"
    admins_toml.write_text('global_admins = ["90001"]\n', encoding="utf-8")
    admins_mod.configure(admins_toml)

    provider = ProviderConfig(
        id="p1",
        protocol="openai",
        base_url="https://api.example.com/v1",
        api_key_env="K",
        default_model="m1",
        models=["m1"],
    )
    cfg = LLMConfig(
        providers={"p1": provider},
        member_profiles=MemberProfilesConfig(enabled=True, archivist_write_enabled=True),
        auto_dream=AutoDreamConfig(
            enabled=False,
            min_new_messages=5,
            max_scan_messages=200,
            max_group_runs_per_day=2,
            max_global_runs_per_day=10,
        ),
    )
    cfg.runtime.enabled = True
    cfg.runtime.default_provider = "p1"
    cfg.runtime.memory_enabled = True

    llm_svc = LLMService(
        config_path=tmp_path / "config.db",
        db_path=tmp_path / "llm.db",
        vocab_path=tmp_path / "vocab.yaml",
        identity_path=tmp_path / "identities.yaml",
        config=cfg,
    )
    profile_store = ProfileStore(tmp_path / "member_profiles.db")
    profile_svc = ProfileService(profile_store, global_admins_provider=lambda: {"90001"})
    llm_svc.bind_profiles(profile_svc)

    archive = ChatArchive(tmp_path / "chat_archive.db")
    history_query = HistoryQueryService(archive)
    runner = SubAgentRunner()
    dream_svc = AutoDreamService(
        get_config=lambda: llm_svc.config,
        get_store=lambda: llm_svc.store,
        chat_archive=archive,
        history_query=history_query,
        subagent_runner=runner,
        get_profile_service=lambda: profile_svc,
        get_memory_enabled=lambda gid: llm_svc.get_chat_settings(
            gid, chat_type="group"
        ).memory_enabled,
        boot_id="boot-test",
    )
    llm_svc.bind_auto_dream(dream_svc, None)

    monkeypatch.setattr(llm_cmd_mod, "_ensure_llm_bindings", lambda: None)
    monkeypatch.setattr(llm_cmd_mod, "get_llm_service", lambda: llm_svc)
    return llm_svc, dream_svc, archive


async def _invoke(matcher: _FakeMatcher, event) -> str:
    try:
        await matcher.handler(event)
    except _FinishSignal as sig:
        return sig.msg
    return ""


@pytest.mark.asyncio
async def test_dream_private_chat_rejected_for_all_subcommands(tmp_path, monkeypatch):
    _build_env(tmp_path, monkeypatch)
    matcher = _register_llm_matcher()

    for cmd in (
        "/llm dream",
        "/llm dream status",
        "/llm dream on",
        "/llm dream off",
        "/llm dream reset",
        "/llm dream history",
        "/llm dream run --dry-run",
    ):
        reply = await _invoke(matcher, _make_event(cmd, group_id=None, user_id=90001, role="owner"))
        assert reply == "后台整理功能仅支持群聊"


@pytest.mark.asyncio
async def test_dream_status_readonly_for_members_and_reports_pending(tmp_path, monkeypatch):
    llm_svc, _dream_svc, archive = _build_env(tmp_path, monkeypatch)
    matcher = _register_llm_matcher()

    # Seed 3 meaningful human messages and 1 bot/command message
    archive.record("10001", "小明", "今晚八点一起开黑", ts=1000.0, user_id="20001", message_id="m1")
    archive.record("10001", "小红", "好的我准时上线", ts=1001.0, user_id="20002", message_id="m2")
    archive.record("10001", "小刚", "我也来凑个局", ts=1002.0, user_id="20003", message_id="m3")
    archive.record("10001", "小刚", "/stats", ts=1003.0, user_id="20003", message_id="m4")

    # Ordinary member can read status; must not create auto_dream_state row
    reply = await _invoke(
        matcher, _make_event("/llm dream", group_id=10001, user_id=20001, role="member")
    )
    assert "继承全局" in reply
    assert "记忆 开 ｜ 成员档案 开" in reply
    assert "待消化新消息：3 条" in reply
    assert llm_svc.store.get_auto_dream_state("10001") is None


@pytest.mark.asyncio
async def test_dream_flag_switches_and_history_permissions(tmp_path, monkeypatch):
    llm_svc, _dream_svc, _archive = _build_env(tmp_path, monkeypatch)
    matcher = _register_llm_matcher()

    # Member denied for on/off/reset/history
    for cmd in ("/llm dream on", "/llm dream off", "/llm dream reset", "/llm dream history"):
        denied = await _invoke(
            matcher, _make_event(cmd, group_id=10001, user_id=20001, role="member")
        )
        assert "仅管理员" in denied

    # Group admin toggles on -> off -> reset
    r_on = await _invoke(
        matcher, _make_event("/llm dream on", group_id=10001, user_id=30001, role="admin")
    )
    assert "显式开启" in r_on
    assert llm_svc.store.get_auto_dream_group_flag("10001") is True

    r_off = await _invoke(
        matcher, _make_event("/llm dream off", group_id=10001, user_id=30001, role="admin")
    )
    assert "显式关闭" in r_off
    assert llm_svc.store.get_auto_dream_group_flag("10001") is False

    r_reset = await _invoke(
        matcher, _make_event("/llm dream reset", group_id=10001, user_id=30001, role="admin")
    )
    assert "继承全局" in r_reset
    assert llm_svc.store.get_auto_dream_group_flag("10001") is None

    # Seed 6 runs and verify history default=5 and cap=10
    for idx in range(6):
        rid = f"dr_00000000000000000000000{idx}"
        llm_svc.store.create_auto_dream_run(
            run_id=rid,
            group_id="10001",
            trigger_kind="manual" if idx % 2 == 0 else "scheduled",
            dry_run=(idx == 5),
            started_at=1000.0 + idx * 10,
        )
        llm_svc.store.update_auto_dream_run(
            rid,
            status="completed",
            memory_created=1,
            member_created=1 if idx == 5 else 0,
            fact_created=2,
            finished_at=1005.0 + idx * 10,
        )

    hist_default = await _invoke(
        matcher, _make_event("/llm dream history", group_id=10001, user_id=30001, role="admin")
    )
    assert "最近 5 次" in hist_default
    assert "试跑" in hist_default
    assert "记忆 +1/~0/-0" in hist_default
    assert "新建成员 1" in hist_default

    hist_all = await _invoke(
        matcher, _make_event("/llm dream history 99", group_id=10001, user_id=30001, role="admin")
    )
    assert "最近 6 次" in hist_all

    hist_bad = await _invoke(
        matcher, _make_event("/llm dream history abc", group_id=10001, user_id=30001, role="admin")
    )
    assert "用法：/llm dream history" in hist_bad


@pytest.mark.asyncio
async def test_dream_run_global_admin_only_and_sends_brief_receipt(tmp_path, monkeypatch):
    _llm_svc, dream_svc, _archive = _build_env(tmp_path, monkeypatch)
    matcher = _register_llm_matcher()

    # Group admin cannot trigger /llm dream run
    denied = await _invoke(
        matcher,
        _make_event("/llm dream run --dry-run", group_id=10001, user_id=30001, role="admin"),
    )
    assert "全局管理员" in denied

    # Global admin with unknown flag gets usage hint
    bad_flag = await _invoke(
        matcher,
        _make_event("/llm dream run --bogus", group_id=10001, user_id=90001, role="member"),
    )
    assert "用法：/llm dream run" in bad_flag

    # Global admin triggers dry-run + --rescan
    dispatched_calls: list[dict] = []
    done_event = asyncio.Event()
    sent_receipts: list[tuple[int, str]] = []

    fake_bot = SimpleNamespace(
        send_group_msg=AsyncMock(
            side_effect=lambda **kw: sent_receipts.append((kw["group_id"], kw["message"]))
        )
    )
    monkeypatch.setattr(auto_dream_cmd_mod, "_get_bot", lambda: fake_bot)

    async def _fake_background():
        await done_event.wait()
        return {
            "ok": True,
            "run_id": "dr_abcd1234567890abcdef1234",
            "status": "completed",
            "memory_created": 2,
            "memory_updated": 1,
            "memory_deleted": 0,
            "member_created": 1,
            "fact_created": 1,
            "fact_updated": 0,
            "fact_retired": 0,
            "summary_text": "SECRET_DETAIL_SHOULD_NOT_LEAK",
        }

    def _fake_start(group_id, *, dry_run=False, rescan_tail=False, max_scan_messages=None):
        dispatched_calls.append(
            {"group_id": group_id, "dry_run": dry_run, "rescan_tail": rescan_tail}
        )
        task = asyncio.create_task(_fake_background())
        return ManualRunStartResult(
            ok=True,
            status="started",
            run_id="dr_abcd1234567890abcdef1234",
            task=task,
        )

    monkeypatch.setattr(dream_svc, "start_manual_run", _fake_start)

    reply = await _invoke(
        matcher,
        _make_event(
            "/llm dream run --dry-run --rescan",
            group_id=10001,
            user_id=90001,
            role="member",
        ),
    )
    assert "dr_abcd1234567890abcdef1234" in reply
    assert "试跑" in reply
    assert "重扫近期窗口" in reply
    assert dispatched_calls == [{"group_id": "10001", "dry_run": True, "rescan_tail": True}]

    # Complete background run and flush receipt task
    done_event.set()
    await asyncio.gather(*list(auto_dream_cmd_mod._DREAM_RECEIPT_TASKS))
    assert len(sent_receipts) == 1
    gid, receipt = sent_receipts[0]
    assert gid == 10001
    assert "dr_abcd1234" in receipt
    assert "试跑" in receipt
    assert "+2 / ~1 / -0" in receipt
    assert "新建成员 1" in receipt
    assert "SECRET_DETAIL_SHOULD_NOT_LEAK" not in receipt

    # Busy rejection returns immediate prompt
    monkeypatch.setattr(
        dream_svc,
        "start_manual_run",
        lambda *_a, **_kw: ManualRunStartResult(
            ok=False, status="busy", message="本群已有进行中的整理任务"
        ),
    )
    busy_reply = await _invoke(
        matcher,
        _make_event("/llm dream run", group_id=10001, user_id=90001, role="member"),
    )
    assert "已有进行中的整理任务" in busy_reply


@pytest.mark.asyncio
async def test_auto_dream_now_action_is_non_blocking_and_validates_params(tmp_path, monkeypatch):
    llm_svc, dream_svc, _archive = _build_env(tmp_path, monkeypatch)
    monkeypatch.setattr(web_admin_actions, "_ensure_llm_bindings", lambda: None)
    monkeypatch.setattr(web_admin_actions, "get_llm_service", lambda: llm_svc)

    # Background run blocks on gate until released -> action must still return immediately!
    release = asyncio.Event()
    started = asyncio.Event()

    async def _slow_run():
        started.set()
        await release.wait()
        return {"ok": True, "status": "completed"}

    def _fake_start(group_id, *, dry_run=False, rescan_tail=False, max_scan_messages=None):
        task = asyncio.create_task(_slow_run())
        return ManualRunStartResult(
            ok=True,
            status="started",
            run_id="dr_nonblocking000000000001",
            task=task,
        )

    monkeypatch.setattr(dream_svc, "start_manual_run", _fake_start)

    result = await asyncio.wait_for(
        web_admin_actions.execute_web_admin_action(
            WebAdminAction(
                id="act1",
                action_type="auto_dream_now",
                payload={
                    "group_id": "10001",
                    "dry_run": True,
                    "rescan_tail": True,
                    "max_scan_messages": 120,
                },
                status="running",
                created_at="",
                updated_at="",
            )
        ),
        timeout=1.0,
    )
    assert result["ok"] is True
    assert result["status"] == "started"
    assert result["run_id"] == "dr_nonblocking000000000001"
    assert result["dry_run"] is True
    assert result["rescan_tail"] is True

    # Release and clean up background task
    release.set()
    await asyncio.sleep(0)

    # Invalid scope (private:*) returns invalid_scope without raising
    bad_scope = await web_admin_actions.execute_web_admin_action(
        WebAdminAction(
            id="act2",
            action_type="auto_dream_now",
            payload={"group_id": "private:20001"},
            status="running",
            created_at="",
            updated_at="",
        )
    )
    assert bad_scope["ok"] is False
    assert bad_scope["status"] == "invalid_scope"

    # Out-of-range max_scan_messages raises ValueError
    with pytest.raises(ValueError, match="max_scan_messages"):
        await web_admin_actions.execute_web_admin_action(
            WebAdminAction(
                id="act3",
                action_type="auto_dream_now",
                payload={"group_id": "10001", "max_scan_messages": 5},
                status="running",
                created_at="",
                updated_at="",
            )
        )

    # Busy / disabled forwarded cleanly
    monkeypatch.setattr(
        dream_svc,
        "start_manual_run",
        lambda *_a, **_kw: ManualRunStartResult(ok=False, status="busy", message="并发池已满"),
    )
    busy_res = await web_admin_actions.execute_web_admin_action(
        WebAdminAction(
            id="act4",
            action_type="auto_dream_now",
            payload={"group_id": "10001"},
            status="running",
            created_at="",
            updated_at="",
        )
    )
    assert busy_res == {
        "ok": False,
        "status": "busy",
        "error": "并发池已满",
        "group_id": "10001",
        "dry_run": False,
    }


@pytest.mark.asyncio
async def test_concurrent_multi_group_auto_dream_actions_not_coalesced(tmp_path, monkeypatch):
    queue = WebAdminActionQueue(tmp_path / "actions.db")
    monkeypatch.setattr(web_admin_actions, "action_queue", queue)
    monkeypatch.setattr(web_admin_actions, "_ensure_llm_bindings", lambda: None)

    cancelled_scopes: list[str] = []
    started_groups: list[str] = []

    class _FakeRunner:
        def cancel_for_scope(self, scope_key: str) -> int:
            cancelled_scopes.append(scope_key)
            return 1

    class _FakeDream:
        def start_manual_run(self, group_id, **_kw):
            started_groups.append(str(group_id))
            return ManualRunStartResult(ok=True, status="started", run_id=f"dr_{group_id}")

    fake_svc = SimpleNamespace(subagent_runner=_FakeRunner(), auto_dream_service=_FakeDream())
    monkeypatch.setattr(web_admin_actions, "get_llm_service", lambda: fake_svc)

    a1 = queue.enqueue("auto_dream_cancel_scope", {"group_id": "10001"})
    a2 = queue.enqueue("auto_dream_cancel_scope", {"group_id": "10002"})
    a3 = queue.enqueue("auto_dream_now", {"group_id": "10001", "dry_run": True})
    a4 = queue.enqueue("auto_dream_now", {"group_id": "10002", "dry_run": False})

    assert len({a1["id"], a2["id"], a3["id"], a4["id"]}) == 4

    await web_admin_actions.process_web_admin_actions(limit=10)

    assert cancelled_scopes == ["10001", "10002"]
    assert started_groups == ["10001", "10002"]
    assert queue.get(a3["id"])["result"]["run_id"] == "dr_10001"
    assert queue.get(a4["id"])["result"]["run_id"] == "dr_10002"
