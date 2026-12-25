from __future__ import annotations

import pytest

from quickquip.chat.scheduled_messages import ScheduledMessageStore
from quickquip.llm.service_parts import schedule_messages_tool as smt
from quickquip.llm.service_parts.schedule_messages_tool import ScheduleMessagesToolMixin
from quickquip.llm.tools import ToolExecutionContext
from tests.fixtures.scheduled_cron import future_one_shot_cron


class _FakeService(ScheduleMessagesToolMixin):
    """只满足 manage_scheduled_messages handler 依赖的最小宿主（无需任何属性）。"""


def _make_context(
    group_id: int | str = 100,
    chat_type: str = "group",
) -> ToolExecutionContext:
    return ToolExecutionContext(
        group_id=group_id, user_id=42, sender_name="tester",
        provider_id="p", model="m", chat_type=chat_type,
    )


@pytest.fixture()
def tool_env(monkeypatch, tmp_path):
    """store 指向 tmp_path；调度重注册替换为记录仪（不触发 nonebot 适配层）。"""
    store = ScheduledMessageStore(tmp_path / "scheduled_messages.json")
    monkeypatch.setattr(smt, "ScheduledMessageStore", lambda: store)
    reloads: list[None] = []
    monkeypatch.setattr(smt, "_reload_scheduled_message_jobs", lambda: reloads.append(None))
    return type("ScheduleToolEnv", (), {"store": store, "reloads": reloads})()


def test_input_schema_descriptions_are_strings(llm_service):
    """schema 契约守卫：description 等说明字段必须是 str。

    隐式字符串拼接折叠时的尾逗号会把 description 变成单元素元组，
    经 json 序列化成数组发往 provider（E501 折行 PR 曾引入，CR 拦截）。
    """
    def _walk(node):
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "properties":
                    for schema in value.values():
                        _walk(schema)
                    continue
                if key in ("description", "type", "enum") and not isinstance(value, (str, list)):
                    raise AssertionError(
                        f"schema {key} is {type(value).__name__}, expected str/list"
                    )
                _walk(value)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    for spec in llm_service.tool_registry.list_specs():
        _walk(spec.input_schema)


async def test_private_chat_rejected(tool_env):
    svc = _FakeService()
    await svc._tool_manage_scheduled_messages(
        {"action": "create", "cron": "0 9 * * *", "message": "禁止创建"},
        _make_context(chat_type="private")
    )
    assert tool_env.store.list() == []
    assert tool_env.reloads == []


async def test_create_success_persists_and_confirms(tool_env):
    svc = _FakeService()
    out = await svc._tool_manage_scheduled_messages(
        {"action": "create", "cron": "0 9 * * *", "message": "早上好"},
        _make_context(group_id=100),
    )
    jobs = tool_env.store.list()
    assert len(jobs) == 1
    job = jobs[0]
    assert job.cron == "0 9 * * *"
    assert job.group_ids == ["100"]
    assert job.message == "早上好"
    assert job.enabled is True
    assert job.origin == "llm"
    # 默认值兼容：不传 kind / recurring 时为 text + 周期任务
    assert job.kind == "text"
    assert job.recurring is True
    assert job.id in out
    assert "0 9 * * *" in out
    assert len(tool_env.reloads) == 1


async def test_create_llm_kind(tool_env):
    svc = _FakeService()
    out = await svc._tool_manage_scheduled_messages(
        {"action": "create", "cron": "0 9 * * *", "message": "提醒大家交周报", "kind": "llm"},
        _make_context(group_id=100),
    )
    job = tool_env.store.list()[0]
    assert job.id in out
    assert job.kind == "llm"
    assert job.recurring is True
    assert len(tool_env.reloads) == 1


async def test_create_one_shot(tool_env):
    """一次性提醒：recurring=false + cron 锚到动态计算的未来日期，避免钉死日期的过期时间炸弹。"""
    svc = _FakeService()
    cron = future_one_shot_cron()
    out = await svc._tool_manage_scheduled_messages(
        {
            "action": "create",
            "cron": cron,
            "message": "提醒我看 KPL",
            "kind": "llm",
            "recurring": False,
        },
        _make_context(group_id=100),
    )
    job = tool_env.store.list()[0]
    assert job.id in out
    assert job.kind == "llm"
    assert job.recurring is False
    assert job.cron == cron
    assert len(tool_env.reloads) == 1


async def test_create_unknown_kind_falls_back_to_text(tool_env):
    svc = _FakeService()
    out = await svc._tool_manage_scheduled_messages(
        {"action": "create", "cron": "0 9 * * *", "message": "早上好", "kind": "weird"},
        _make_context(group_id=100),
    )
    job = tool_env.store.list()[0]
    assert job.id in out
    assert job.kind == "text"


async def test_create_invalid_cron_returns_error(tool_env):
    svc = _FakeService()
    await svc._tool_manage_scheduled_messages(
        {"action": "create", "cron": "bad cron", "message": "早上好"},
        _make_context(),
    )
    assert tool_env.store.list() == []
    assert tool_env.reloads == []


async def test_delete_other_group_job_rejected(tool_env):
    other = tool_env.store.add(
        cron="0 9 * * *", group_ids=["200"], message="别群任务", origin="web"
    )
    svc = _FakeService()
    await svc._tool_manage_scheduled_messages(
        {"action": "delete", "job_id": other.id}, _make_context(group_id=100)
    )
    assert tool_env.store.get(other.id) is not None
    assert tool_env.reloads == []


async def test_set_enabled_and_delete_own_group(tool_env):
    own = tool_env.store.add(
        cron="0 9 * * *",
        group_ids=["100"],
        message="本群任务",
        origin="llm",
        owner_user_id="42",
        origin_role="MEMBER",
    )
    svc = _FakeService()
    await svc._tool_manage_scheduled_messages(
        {"action": "set_enabled", "job_id": own.id, "enabled": False},
        _make_context(group_id=100),
    )
    assert tool_env.store.get(own.id).enabled is False
    await svc._tool_manage_scheduled_messages(
        {"action": "delete", "job_id": own.id}, _make_context(group_id=100)
    )
    assert tool_env.store.get(own.id) is None
    assert len(tool_env.reloads) == 2


async def test_set_enabled_requires_explicit_enabled(tool_env):
    """LLM 漏传 enabled 时必须报错，不得把停用任务静默翻回启用。"""
    own = tool_env.store.add(
        cron="0 9 * * *",
        group_ids=["100"],
        message="本群任务",
        enabled=False,
        origin="llm",
        owner_user_id="42",
        origin_role="MEMBER",
    )
    svc = _FakeService()
    out = await svc._tool_manage_scheduled_messages(
        {"action": "set_enabled", "job_id": own.id}, _make_context(group_id=100)
    )
    assert "enabled" in out
    assert tool_env.store.get(own.id).enabled is False  # 状态未被改动
    assert tool_env.reloads == []


async def test_list_filters_current_group_only(tool_env):
    mine = tool_env.store.add(
        cron="0 9 * * *", group_ids=["100"], message="本群任务", origin="llm"
    )
    other = tool_env.store.add(
        cron="30 8 * * *", group_ids=["200"], message="别群任务", origin="web"
    )
    svc = _FakeService()
    out = await svc._tool_manage_scheduled_messages(
        {"action": "list"}, _make_context(group_id=100)
    )
    assert mine.id in out
    assert "本群任务" in out
    assert other.id not in out
    assert "别群任务" not in out


async def test_list_empty_group_returns_hint_without_side_effects(tool_env):
    """他群有任务但本群为空：走空列表早退分支，不串显、不写盘、不重注册。"""
    tool_env.store.add(
        cron="30 8 * * *", group_ids=["200"], message="别群任务", origin="web"
    )
    svc = _FakeService()
    out = await svc._tool_manage_scheduled_messages(
        {"action": "list"}, _make_context(group_id=100)
    )
    assert out.strip()
    assert "别群任务" not in out
    assert len(tool_env.store.list()) == 1  # 未创建任何任务
    assert tool_env.reloads == []  # 空列表早退不触发重注册


def test_description_points_to_turn_envelope():
    """时间戳移出 system 后，一次性任务日期推算的时间来源说明必须指向
    当轮 user 消息头部的【轮次上下文】信封——锚定措辞防漂移回「系统提示词」。"""
    desc = smt.SCHEDULE_MESSAGES_TOOL_SPEC.description
    assert "【轮次上下文】" in desc
    assert "系统提示词中提供了当前北京时间" not in desc
