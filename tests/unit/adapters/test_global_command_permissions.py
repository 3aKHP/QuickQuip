"""Permission matrix and cooldown tests for global Bot management commands."""
from __future__ import annotations

import json
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from quickquip.adapters.nonebot.command_parts import llm as llm_cmd_mod
from quickquip.adapters.nonebot.command_parts import rules as rules_cmd_mod
from quickquip.common import admins

_GLOBAL_ADMIN = "100001"
_ORDINARY_USER = "200002"
_GROUP_ID = 900001


class _FinishSignal(BaseException):
    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


class _FakeMatcher:
    def __init__(self):
        self.handler = None
        self.sent: list[str] = []
        self.finished: list[str] = []

    def handle(self):
        def deco(fn):
            self.handler = fn
            return fn

        return deco

    async def send(self, message: str):
        self.sent.append(message)

    async def finish(self, message: str):
        self.finished.append(message)
        raise _FinishSignal(message)


class _FakeMessage(list):
    pass


class _FakeSegment:
    @staticmethod
    def text(value):
        return ("text", value)


def _private_event(user_id: str, text: str):
    return SimpleNamespace(
        message_type="private",
        group_id=None,
        user_id=user_id,
        sender=SimpleNamespace(role=None),
        get_message=lambda: text,
        reply=None,
    )


def _group_event(user_id: str, text: str, *, role: str | None = "member"):
    return SimpleNamespace(
        message_type="group",
        group_id=_GROUP_ID,
        user_id=user_id,
        sender=SimpleNamespace(role=role),
        get_message=lambda: text,
        reply=None,
    )


def _write_admins_toml(path: Path, entries: list[str]) -> Path:
    listed = ", ".join(f'"{entry}"' for entry in entries)
    path.write_text(f"global_admins = [{listed}]\n", encoding="utf-8")
    return path


def _trace_payloads(records: list[str]) -> list[dict]:
    out = []
    for line in records:
        if line.startswith("ADMIN_TRACE "):
            out.append(json.loads(line[len("ADMIN_TRACE "):]))
    return out


@pytest.fixture
def admin_trace(monkeypatch):
    captured: list[str] = []

    class _Capture:
        def info(self, message, *args):
            captured.append(message % args if args else message)

    monkeypatch.setattr(admins, "_logger", _Capture())
    yield captured


@pytest.fixture(autouse=True)
def _reset_state(tmp_path, monkeypatch):
    admins.configure(_write_admins_toml(tmp_path / "admins.toml", [_GLOBAL_ADMIN]))
    llm_cmd_mod.reset_probe_cooldown()
    yield
    admins.reset()
    llm_cmd_mod.reset_probe_cooldown()


def _register_matchers():
    matchers: dict[str, _FakeMatcher] = {}

    def on_command(name: str, **_kwargs):
        matcher = _FakeMatcher()
        matchers[name] = matcher
        return matcher

    llm_cmd_mod.register_llm_commands(on_command, _FakeMessage, _FakeSegment)
    rules_cmd_mod.register_rules_commands(on_command, _FakeMessage, _FakeSegment)
    return matchers


async def _invoke(matcher: _FakeMatcher, event) -> str:
    try:
        await matcher.handler(event)
    except _FinishSignal as sig:
        return sig.message
    raise AssertionError("command handler did not call finish()")


def _fake_llm_service():
    return SimpleNamespace(
        format_provider_probe=AsyncMock(return_value="probe-ok"),
        reload_mcp=AsyncMock(return_value=None),
        format_mcp_status=lambda: "mcp-ok",
        reset_chat_history_limit=lambda *_a, **_kw: None,
        reload_runtime=AsyncMock(return_value=SimpleNamespace(load_error="")),
        format_current_provider_probe=AsyncMock(return_value="current-probe-ok"),
        reload_personas=lambda: (2, ""),
        config=SimpleNamespace(runtime=SimpleNamespace(default_persona="default")),
        start_private_session=lambda *_a, **_kw: None,
        clear_context=lambda *_a, **_kw: 3,
        set_chat_reasoning_effort=lambda *_a, **_kw: None,
        format_effort_status=lambda *_a, **_kw: "effort-ok",
    )


def test_is_global_admin_and_audit_log(admin_trace):
    assert admins.is_global_admin(_private_event(_ORDINARY_USER, "/llm probe")) is False
    assert admins.is_global_admin(_private_event(_GLOBAL_ADMIN, "/llm probe")) is True
    assert admins.is_global_admin(_group_event(_GLOBAL_ADMIN, "/llm probe", role="member")) is True

    assert admins.check_global_admin_authority(
        _private_event(_ORDINARY_USER, "/llm probe"), command="/llm probe",
    ) is False
    assert admins.check_global_admin_authority(
        _private_event(_GLOBAL_ADMIN, "/llm probe"), command="/llm probe",
    ) is True

    cmd_traces = [p for p in _trace_payloads(admin_trace) if p["kind"] == "global_admin_command"]
    assert len(cmd_traces) == 1
    assert cmd_traces[0]["user_id"] == _GLOBAL_ADMIN
    assert cmd_traces[0]["chat_type"] == "private"
    assert cmd_traces[0]["group_id"] is None
    assert cmd_traces[0]["command"] == "/llm probe"


@pytest.mark.parametrize(
    ("matcher_name", "command_text"),
    [
        ("llm", "/llm probe"),
        ("llm", "/llm mcp reload"),
        ("llm", "/llm reload"),
        ("reload_rules", "/reload_rules"),
        ("reload_personas", "/reload_personas"),
    ],
)
async def test_global_commands_permission_matrix(
    monkeypatch, admin_trace, matcher_name, command_text,
):
    fake_svc = _fake_llm_service()
    reload_rules_mock = lambda: {  # noqa: E731
        "text_rules": 1, "context_rules": 2, "chain_games": 3, "rate_limit_rules": 4,
    }
    monkeypatch.setattr(llm_cmd_mod, "_ensure_llm_bindings", lambda: None)
    monkeypatch.setattr(llm_cmd_mod, "get_llm_service", lambda: fake_svc)
    monkeypatch.setattr(rules_cmd_mod, "_ensure_llm_bindings", lambda: None)
    monkeypatch.setattr(rules_cmd_mod, "get_llm_service", lambda: fake_svc)
    monkeypatch.setattr(rules_cmd_mod, "reload_chat_rules_pipeline", reload_rules_mock)

    matchers = _register_matchers()
    matcher = matchers[matcher_name]

    # 1. Private ordinary user -> rejected with global-admin message.
    reply = await _invoke(matcher, _private_event(_ORDINARY_USER, command_text))
    assert reply == "仅全局管理员可在私聊执行此操作"
    assert fake_svc.format_provider_probe.await_count == 0
    assert fake_svc.reload_mcp.await_count == 0
    assert fake_svc.reload_runtime.await_count == 0

    # 2. Private global admin -> allowed + emits ADMIN_TRACE.
    admin_trace.clear()
    llm_cmd_mod.reset_probe_cooldown()
    reply = await _invoke(matcher, _private_event(_GLOBAL_ADMIN, command_text))
    assert "仅全局管理员" not in reply and "仅管理员" not in reply
    cmd_traces = [p for p in _trace_payloads(admin_trace) if p["kind"] == "global_admin_command"]
    assert len(cmd_traces) == 1
    assert cmd_traces[0]["user_id"] == _GLOBAL_ADMIN
    assert cmd_traces[0]["chat_type"] == "private"
    assert cmd_traces[0]["group_id"] is None
    assert cmd_traces[0]["command"] == command_text

    # 3. Group ordinary member -> rejected with standard admin message.
    reply = await _invoke(matcher, _group_event(_ORDINARY_USER, command_text, role="member"))
    assert reply == "仅管理员可执行此操作"

    # 4. Group admin / owner / global admin -> allowed (Option A).
    for user_id, role in (
        (_ORDINARY_USER, "admin"),
        (_ORDINARY_USER, "owner"),
        (_GLOBAL_ADMIN, "member"),
    ):
        llm_cmd_mod.reset_probe_cooldown()
        reply = await _invoke(matcher, _group_event(user_id, command_text, role=role))
        assert "仅全局管理员" not in reply and "仅管理员" not in reply


async def test_private_single_session_commands_still_allowed_for_ordinary_user(monkeypatch):
    fake_svc = _fake_llm_service()
    monkeypatch.setattr(llm_cmd_mod, "_ensure_llm_bindings", lambda: None)
    monkeypatch.setattr(llm_cmd_mod, "get_llm_service", lambda: fake_svc)
    matchers = _register_matchers()
    matcher = matchers["llm"]

    for text in ("/llm on", "/llm clear_context", "/llm effort high"):
        reply = await _invoke(matcher, _private_event(_ORDINARY_USER, text))
        assert "仅全局管理员" not in reply and "仅管理员" not in reply


async def test_llm_probe_cooldown_throttling(monkeypatch):
    fake_svc = _fake_llm_service()
    monkeypatch.setattr(llm_cmd_mod, "_ensure_llm_bindings", lambda: None)
    monkeypatch.setattr(llm_cmd_mod, "get_llm_service", lambda: fake_svc)
    now = [100.0]
    monkeypatch.setattr(llm_cmd_mod.time, "monotonic", lambda: now[0])

    matchers = _register_matchers()
    matcher = matchers["llm"]

    first = await _invoke(matcher, _private_event(_GLOBAL_ADMIN, "/llm probe"))
    assert first == "probe-ok"
    assert fake_svc.format_provider_probe.await_count == 1

    now[0] = 110.0
    second = await _invoke(matcher, _private_event(_GLOBAL_ADMIN, "/llm probe"))
    assert "冷却" in second
    assert fake_svc.format_provider_probe.await_count == 1

    now[0] = 131.0
    third = await _invoke(matcher, _private_event(_GLOBAL_ADMIN, "/llm probe"))
    assert third == "probe-ok"
    assert fake_svc.format_provider_probe.await_count == 2


async def test_llm_health_verbose_guard_and_shared_cooldown(monkeypatch, admin_trace):
    format_health_mock = AsyncMock(return_value="health-ok")
    fake_svc = _fake_llm_service()
    fake_svc.format_health = format_health_mock
    monkeypatch.setattr(llm_cmd_mod, "_ensure_llm_bindings", lambda: None)
    monkeypatch.setattr(llm_cmd_mod, "get_llm_service", lambda: fake_svc)
    now = [200.0]
    monkeypatch.setattr(llm_cmd_mod.time, "monotonic", lambda: now[0])

    matchers = _register_matchers()
    matcher = matchers["llm"]

    # Plain /llm health stays open to ordinary DM user and does not consume probe cooldown.
    plain = await _invoke(matcher, _private_event(_ORDINARY_USER, "/llm health"))
    assert plain == "health-ok"
    assert format_health_mock.await_args.kwargs["verbose"] is False

    # Verbose aliases are blocked for ordinary DM user.
    for sub in ("verbose", "detail", "full"):
        reply = await _invoke(matcher, _private_event(_ORDINARY_USER, f"/llm health {sub}"))
        assert reply == "仅全局管理员可在私聊执行此操作"

    # Global admin is allowed in DM and emits ADMIN_TRACE; triggers shared 30s probe cooldown.
    admin_trace.clear()
    ok = await _invoke(matcher, _private_event(_GLOBAL_ADMIN, "/llm health verbose"))
    assert ok == "health-ok"
    assert format_health_mock.await_args.kwargs["verbose"] is True
    cmd_traces = [p for p in _trace_payloads(admin_trace) if p["kind"] == "global_admin_command"]
    assert len(cmd_traces) == 1
    assert cmd_traces[0]["command"] == "/llm health verbose"
    assert cmd_traces[0]["chat_type"] == "private"

    # Shared cooldown blocks /llm probe immediately afterwards.
    now[0] = 210.0
    cooled = await _invoke(matcher, _private_event(_GLOBAL_ADMIN, "/llm probe"))
    assert "冷却" in cooled
    assert fake_svc.format_provider_probe.await_count == 0


def test_format_health_report_redacts_host_paths_and_api_key_env():
    from quickquip.llm.health import HealthCheckItem, HealthReport, format_health_report

    report = HealthReport(
        status="ok",
        scope_key="1001",
        chat_type="group",
        duration_ms=2.0,
        items=[
            HealthCheckItem(
                name="provider",
                status="ok",
                summary="ok",
                details={
                    "provider_id": "openai-main",
                    "api_key_env": "SECRET_OPENAI_KEY",
                    "api_key_status": "set",
                },
            ),
            HealthCheckItem(
                name="database",
                status="ok",
                summary="ok",
                details={"path": "/opt/secret/llm.db", "exists": True},
            ),
            HealthCheckItem(
                name="knowledge_files",
                status="ok",
                summary="ok",
                details={
                    "vocab_path": "/opt/secret/vocab.yaml",
                    "identity_path": "/opt/secret/identities.yaml",
                    "vocab_exists": True,
                },
            ),
        ],
    )
    rendered = format_health_report(report, verbose=True)
    assert "provider_id: openai-main" in rendered
    assert "api_key_status: set" in rendered
    assert "vocab_exists: True" in rendered
    assert "SECRET_OPENAI_KEY" not in rendered
    assert "api_key_env" not in rendered
    assert "/opt/secret/" not in rendered
    assert "vocab_path" not in rendered
    assert "identity_path" not in rendered


def test_global_command_permissions_uses_no_unexpected_log_errors(caplog):
    with caplog.at_level(logging.ERROR):
        assert admins.is_global_admin(_private_event(_ORDINARY_USER, "/llm probe")) is False
    assert caplog.records == []
