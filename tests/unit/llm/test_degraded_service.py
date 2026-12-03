"""Regression tests for degraded LLMService runtime boundaries."""

from __future__ import annotations

import pytest

from quickquip.chat import summary_jobs
from quickquip.llm.epoch_snapshot import build_epoch_snapshot
from quickquip.llm.service import _degraded_llm_service


@pytest.mark.asyncio
async def test_degraded_llm_service_handles_runtime_and_admin_entry_points():
    svc = _degraded_llm_service(RuntimeError("corrupted config.db"))

    # Group & private settings lookup (group_messages.py / private_messages.py)
    group_settings = svc.get_group_settings("123456")
    assert group_settings.enabled is True or group_settings.enabled is False
    private_settings = svc.get_chat_settings("654321", chat_type="private")
    assert private_settings.enabled is False
    assert private_settings.allow_at is False

    # Recall & context clearing (recall_handler.py / web_admin_actions.py / commands)
    assert svc.delete_message_from_context("group:123456", "msg-1") is False
    assert svc.clear_context("123456") == 0

    # Status, health report, skills list & epoch snapshot
    status_text = svc.format_status("123456")
    assert "corrupted config.db" in status_text
    health = await svc.build_health_report("123456", probe_provider=False)
    assert health is not None
    skill_text = svc.format_skill_list("123456")
    assert isinstance(skill_text, str)
    snapshot = build_epoch_snapshot(svc)
    assert snapshot["keys"] == []
    assert snapshot["envelopes"] == []

    # Reload runtime & reply paths
    reloaded = await svc.reload_runtime(background=True)
    assert reloaded.load_error == "corrupted config.db"

    reply = await svc.generate_reply(
        group_id="123456", user_id="10001", sender_name="Alice", prompt="hello"
    )
    assert "corrupted config.db" in reply["reply"]
    private_reply = await svc.generate_private_reply(
        user_id="10001", sender_name="Alice", prompt="hello"
    )
    assert "corrupted config.db" in private_reply["reply"]

    await svc.startup()
    await svc.shutdown()


@pytest.mark.asyncio
async def test_summary_jobs_skip_cleanly_when_llm_service_is_degraded():
    svc = _degraded_llm_service(RuntimeError("config unavailable"))

    class _DummyCollector:
        def read_window(self, *_args, **_kwargs):
            return [{"sender_name": "Alice", "text": "hi"}] * 50

    class _DummyStats:
        def get_stats(self, _group_id):
            return None

    daily = await summary_jobs.run_summary_generation(
        svc=svc,
        group_id="123456",
        collector=_DummyCollector(),
        stats_tracker=_DummyStats(),
        start_ts=0.0,
        end_ts=100.0,
        date_label="2026-12-04",
    )
    assert daily is None

    weekly = await summary_jobs.run_period_generation(
        svc=svc,
        group_id="123456",
        period_type="weekly",
        collector=_DummyCollector(),
        stats_tracker=_DummyStats(),
        start_ts=0.0,
        end_ts=100.0,
        period_label="2026-W49",
    )
    assert weekly is None
