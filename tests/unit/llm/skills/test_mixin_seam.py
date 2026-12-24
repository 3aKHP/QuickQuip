"""SkillsToolMixin 接缝：注册、惰性注册、catalog 块、format_skill_list。"""
from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest

from quickquip.common.sensitive_filter import SensitiveFilter
from quickquip.llm.epoch import EpochKey
from quickquip.llm.skills import catalog as skill_catalog
from quickquip.llm.tools import ToolExecutionContext

from tests.fixtures.configs import MIN_LLM_CONFIG_TOML, write_llm_config_bundle
from tests.fixtures.sensitive_filter import make_sensitive_filter
from tests.unit.llm.skills.conftest import write_skill
from plugins.llm_runtime import LLMService

_TOOL_NAMES = (
    "activate_skill",
    "read_skill_resource",
    "search_skill_resources",
    "run_skill_script",
)


def _service(tmp_path, skills_toml: str) -> LLMService:
    bundle = write_llm_config_bundle(
        tmp_path, config_toml=f"{MIN_LLM_CONFIG_TOML}\n{skills_toml}"
    )
    return LLMService(**bundle)


@pytest.fixture(autouse=True)
def _isolate_skills_dir(monkeypatch, tmp_path):
    monkeypatch.setattr(skill_catalog, "SKILLS_DIR", tmp_path / "skills")


def _context() -> ToolExecutionContext:
    return ToolExecutionContext(
        group_id=1001,
        user_id=2002,
        sender_name="测试",
        provider_id="openai-main",
        model="gpt-test",
        chat_type="group",
    )


def test_empty_catalog_dir_registers_nothing(tmp_path):
    catalog = tmp_path / "skills"
    catalog.mkdir()
    svc = _service(tmp_path, '[skills]\ncatalog_dir = "skills"\n')
    for name in _TOOL_NAMES:
        assert not svc.tool_registry.has_tool(name)
    assert svc._skills_catalog_block(provider=None, model="gpt-test") == ""


def test_nonempty_catalog_registers_at_startup(tmp_path):
    catalog = tmp_path / "skills"
    write_skill(catalog, "demo", "演示。", body="正文\n")
    svc = _service(tmp_path, '[skills]\ncatalog_dir = "skills"\n')
    for name in _TOOL_NAMES:
        assert svc.tool_registry.has_tool(name)
    block = svc._skills_catalog_block(provider=None, model="gpt-test")
    assert '<skill_catalog hash="' in block
    assert "- demo: 演示。" in block
    # activate 的 name enum 即当前名单
    (spec,) = svc.tool_registry.get_specs(["activate_skill"])
    assert spec.input_schema["properties"]["name"]["enum"] == ["demo"]


def test_hot_deploy_registers_lazily(tmp_path):
    catalog = tmp_path / "skills"
    catalog.mkdir()
    svc = _service(tmp_path, '[skills]\ncatalog_dir = "skills"\n')
    assert not svc.tool_registry.has_tool("activate_skill")
    write_skill(catalog, "late", "热部署。")
    block = svc._skills_catalog_block(provider=None, model="gpt-test")
    assert "- late: 热部署。" in block
    for name in _TOOL_NAMES:
        assert svc.tool_registry.has_tool(name)


def test_prepare_for_turn_registers_before_specs(tmp_path):
    """prepare_surface_skills：specs 计算前的生产入口（一轮一次扫描）。

    热部署当轮：prepare 返回渲染块并完成惰性注册，随后计算的 enabled tool
    specs 即含 4 个 skill 工具（广告面零滞后）。
    """
    catalog = tmp_path / "skills"
    catalog.mkdir()
    svc = _service(tmp_path, '[skills]\ncatalog_dir = "skills"\n')
    assert svc.prepare_surface_skills(provider=None, model="gpt-test")[0] == ""
    write_skill(catalog, "late", "热部署。")
    block, _, _ = svc.prepare_surface_skills(provider=None, model="gpt-test")
    assert "- late: 热部署。" in block
    plan = svc.compile_surface_plan(svc.config.providers["openai-main"], record=False)
    spec_names = plan.tool_names
    for name in _TOOL_NAMES:
        assert name in spec_names


def test_enum_refreshes_when_catalog_changes(tmp_path):
    catalog = tmp_path / "skills"
    write_skill(catalog, "aaa", "一。")
    svc = _service(tmp_path, '[skills]\ncatalog_dir = "skills"\n')
    assert svc._skill_registered_names == ["aaa"]
    write_skill(catalog, "bbb", "二。")
    svc._skills_catalog_block(provider=None, model="gpt-test")
    assert svc._skill_registered_names == ["aaa", "bbb"]
    (spec,) = svc.tool_registry.get_specs(["activate_skill"])
    assert spec.input_schema["properties"]["name"]["enum"] == ["aaa", "bbb"]


def test_disabled_skills_everything_off(tmp_path):
    catalog = tmp_path / "skills"
    write_skill(catalog, "demo", "演示。")
    svc = _service(tmp_path, '[skills]\nenabled = false\ncatalog_dir = "skills"\n')
    for name in _TOOL_NAMES:
        assert not svc.tool_registry.has_tool(name)
    assert svc._skills_catalog_block(provider=None, model="gpt-test") == ""
    # handler fail-closed
    result = svc._tool_activate_skill({"name": "demo"}, _context())
    assert result.is_error
    assert "未启用" in result.content


def test_catalog_block_budget_uses_context_window(tmp_path):
    catalog = tmp_path / "skills"
    write_skill(catalog, "aaa", "a" * 200)
    write_skill(catalog, "bbb", "b" * 200)
    svc = _service(tmp_path, '[skills]\ncatalog_dir = "skills"\n')
    provider = SimpleNamespace(model_context_windows={"gpt-test": 1_000_000})
    large = svc._skills_catalog_block(provider=provider, model="gpt-test")
    assert "- aaa:" in large and "- bbb:" in large
    provider.model_context_windows["gpt-test"] = 2_000
    small = svc._skills_catalog_block(provider=provider, model="gpt-test")
    assert "- aaa:" in small and "- bbb:" not in small


def test_emptied_catalog_block_disappears_and_handler_fails_closed(tmp_path):
    catalog = tmp_path / "skills"
    root = write_skill(catalog, "demo", "演示。", body="正文\n")
    svc = _service(tmp_path, '[skills]\ncatalog_dir = "skills"\n')
    assert svc._skills_catalog_block(provider=None, model="gpt-test") != ""
    # 目录清空：块消失；handler 对不存在的名字 fail-closed（不抛异常）
    for child in root.iterdir():
        child.unlink()
    root.rmdir()
    assert svc._skills_catalog_block(provider=None, model="gpt-test") == ""
    result = svc._tool_activate_skill({"name": "demo"}, _context())
    assert result.is_error
    assert "未安装" in result.content


def test_activate_handler_records_activation(tmp_path):
    catalog = tmp_path / "skills"
    write_skill(catalog, "demo", "演示。", body="正文内容\n")
    svc = _service(tmp_path, '[skills]\ncatalog_dir = "skills"\n')
    result = svc._tool_activate_skill({"name": "demo"}, _context())
    assert isinstance(result, str)
    assert 'status="activated"' in result
    scope = svc.build_chat_scope_key(1001, "group")
    assert svc._skill_activations.is_active(scope, "demo")


def test_format_skill_list(tmp_path):
    catalog = tmp_path / "skills"
    write_skill(catalog, "demo", "演示。")
    svc = _service(tmp_path, '[skills]\ncatalog_dir = "skills"\n')
    text = svc.format_skill_list(1001, chat_type="group")
    assert "已安装 Skill（1）：" in text
    assert "- demo：演示。" in text
    assert "当前会话已激活：（无）" in text
    # 激活后反映到列表
    scope = svc.build_chat_scope_key(1001, "group")
    svc._skill_activations.record(scope, "demo", "h")
    assert "当前会话已激活：demo" in svc.format_skill_list(1001, chat_type="group")


def test_format_skill_list_disabled(tmp_path):
    svc = _service(tmp_path, "[skills]\nenabled = false\n")
    assert "未启用" in svc.format_skill_list(1001, chat_type="group")


def test_clear_context_clears_activations(tmp_path):
    """清空会话上下文后激活登记同步作废：重新激活重新注入正文。"""
    catalog = tmp_path / "skills"
    write_skill(catalog, "demo", "演示。", body="正文内容\n")
    svc = _service(tmp_path, '[skills]\ncatalog_dir = "skills"\n')
    ctx = _context()
    first = svc._tool_activate_skill({"name": "demo"}, ctx)
    assert 'status="activated"' in first
    again = svc._tool_activate_skill({"name": "demo"}, ctx)
    assert 'status="already-active"' in again

    svc.clear_context(1001, chat_type="group")
    scope = svc.build_chat_scope_key(1001, "group")
    assert not svc._skill_activations.is_active(scope, "demo")
    third = svc._tool_activate_skill({"name": "demo"}, _context())
    assert 'status="activated"' in third
    assert "正文内容" in third


def test_epoch_advance_clears_activations(tmp_path, monkeypatch):
    """锚点推进（冷场/触顶/行数兜底）时激活注入可能出窗，登记同步清。"""
    catalog = tmp_path / "skills"
    write_skill(catalog, "demo", "演示。", body="正文内容\n")
    svc = _service(tmp_path, '[skills]\ncatalog_dir = "skills"\n')
    scope = svc.build_chat_scope_key(1001, "group")
    svc._skill_activations.record(scope, "demo", "h")

    provider = svc.config.providers["openai-main"]
    epoch_key = EpochKey(
        scope_key=scope, provider_id=provider.id, model="gpt-test"
    )
    epoch_params = svc.config.resolve_epoch_params(provider)

    def _load():
        return svc._load_scrubbed_history_and_participants(
            chat_id=1001,
            chat_type="group",
            scope_key=scope,
            settings=svc.get_chat_settings(1001),
            sensitive=SensitiveFilter.empty(),
            user_id=2002,
            sender_name="测试",
            recent_messages=[],
            message_id=None,
            quoted_sender_name="",
            quoted_user_id="",
            epoch_key=epoch_key,
            epoch_params=epoch_params,
        )

    # 未推进：登记保留
    svc._epochs.maybe_advance(epoch_key, store=svc.store, params=epoch_params)
    monkeypatch.setattr(svc._epochs, "maybe_advance", lambda *a, **k: None)
    _load()
    assert svc._skill_activations.is_active(scope, "demo")

    # 发生推进：登记清空
    monkeypatch.setattr(svc._epochs, "maybe_advance", lambda *a, **k: object())
    _load()
    assert not svc._skill_activations.is_active(scope, "demo")


def test_catalog_drops_blocked_descriptions(tmp_path, monkeypatch):
    """description 命中拦截词：整只 skill 从 catalog 块、enum 与激活面同步消失。"""
    catalog = tmp_path / "skills"
    write_skill(catalog, "clean", "正常描述。")
    write_skill(catalog, "dirty", "含 blocked 词。")
    svc = _service(tmp_path, '[skills]\ncatalog_dir = "skills"\n')
    sensitive = make_sensitive_filter(tmp_path, "block")
    monkeypatch.setattr(
        "quickquip.llm.service_parts.skills._get_sensitive_filter", lambda: sensitive
    )

    block, _, _ = svc.prepare_surface_skills(provider=None, model="gpt-test")
    assert "- clean: 正常描述。" in block
    assert "dirty" not in block
    (spec,) = svc.tool_registry.get_specs(["activate_skill"])
    assert spec.input_schema["properties"]["name"]["enum"] == ["clean"]
    result = svc._tool_activate_skill({"name": "dirty"}, _context())
    assert result.is_error
    assert "未安装" in result.content


def test_catalog_descriptions_kept_when_filter_not_loaded(tmp_path, monkeypatch):
    catalog = tmp_path / "skills"
    write_skill(catalog, "dirty", "含 blocked 词。")
    svc = _service(tmp_path, '[skills]\ncatalog_dir = "skills"\n')
    monkeypatch.setattr(
        "quickquip.llm.service_parts.skills._get_sensitive_filter",
        lambda: SensitiveFilter.empty(),
    )
    block, _, _ = svc.prepare_surface_skills(provider=None, model="gpt-test")
    assert "- dirty: 含 blocked 词。" in block


def test_catalog_block_silent_when_tool_calling_disabled(tmp_path):
    """工具面关闭时 catalog 块静默：块文本指引模型用 activate_skill 激活，
    而该工具不会进入广告面——注入即误导（Deep-CR L1-2）。"""
    catalog = tmp_path / "skills"
    write_skill(catalog, "demo", "演示。", body="正文\n")
    disabled = MIN_LLM_CONFIG_TOML.replace(
        "tool_calling_enabled = true", "tool_calling_enabled = false"
    )
    bundle = write_llm_config_bundle(
        tmp_path, config_toml=f'{disabled}\n[skills]\ncatalog_dir = "skills"\n'
    )
    svc = LLMService(**bundle)
    assert svc._skills_catalog_block(provider=None, model="gpt-test") == ""


def test_skill_list_drops_blocked_descriptions(tmp_path, monkeypatch):
    """/skill list 与 catalog 路径同一剔除面：description 命中拦截词的
    skill 不出现在命令回复里（Deep-CR L2-2/L4-1，此前仅 AI 面剔除）。"""
    catalog = tmp_path / "skills"
    write_skill(catalog, "clean", "正常描述。")
    write_skill(catalog, "dirty", "含 blocked 词。")
    svc = _service(tmp_path, '[skills]\ncatalog_dir = "skills"\n')
    sensitive = make_sensitive_filter(tmp_path, "block")
    monkeypatch.setattr(
        "quickquip.llm.service_parts.skills._get_sensitive_filter", lambda: sensitive
    )
    listing = svc.format_skill_list(3001)
    assert "clean" in listing and "正常描述。" in listing
    assert "dirty" not in listing and "blocked" not in listing

def test_reactivate_after_window_shrink_reinjects_body(tmp_path):
    """Deep-CR L1-3/L3-1(真实链路):/llm context_limit 行数兜底使生效锚点
    越过激活尾部,_load_scrubbed_history_and_participants 的守卫巡检清登记,
    重新激活走完整注入而非"正文不再重复注入"的假陈述。

    删掉 service.py 守卫行本测试必须失败(生产挂点约束)。"""
    from quickquip.common.sensitive_filter import SensitiveFilter
    from quickquip.llm.epoch import EpochKey, EpochParams
    from quickquip.llm.settings import ResolvedGroupSettings

    catalog = tmp_path / "skills"
    write_skill(catalog, "demo", "演示。", body="独特正文标记 XYZ\n")
    svc = _service(tmp_path, '[skills]\ncatalog_dir = "skills"\n')
    ctx = _context()  # group_id=1001, chat_type="group"
    scope = svc.build_chat_scope_key(ctx.group_id, ctx.chat_type)

    # 预置 2 行 → 激活(登记尾部=2)→ 同 hash 去重短路 → 再预置 8 行(共 10)
    for i in range(2):
        svc.store.append_conversation_message(ctx.group_id, 2002, "user", f"预热{i}")
    first = svc._tool_activate_skill({"name": "demo"}, ctx)
    assert "独特正文标记" in str(first)
    second = svc._tool_activate_skill({"name": "demo"}, ctx)
    assert "不再重复注入" in str(second)
    for i in range(8):
        svc.store.append_conversation_message(ctx.group_id, 2002, "user", f"填充{i}")
    assert svc._skill_activations.is_active(scope, "demo")

    # history_limit=3:行数兜底锚点=第 8 行,越过登记尾部(2)→ 守卫清登记
    svc._load_scrubbed_history_and_participants(
        chat_id=ctx.group_id,
        chat_type=ctx.chat_type,
        scope_key=scope,
        settings=ResolvedGroupSettings(
            enabled=True,
            memory_enabled=True,
            auto_memory_enabled=False,
            provider_id="openai-main",
            model="gpt-test",
            persona_id="default",
            trigger_prefix="/ai",
            allow_prefix=True,
            allow_at=True,
            history_limit=3,
        ),
        sensitive=SensitiveFilter.empty(),
        user_id=2002,
        sender_name="测试",
        recent_messages=None,
        message_id=None,
        quoted_sender_name="",
        quoted_user_id="",
        epoch_key=EpochKey(
            scope_key=scope, provider_id="openai-main", model="gpt-test"
        ),
        epoch_params=EpochParams(),
    )
    assert not svc._skill_activations.is_active(scope, "demo")
    third = svc._tool_activate_skill({"name": "demo"}, _context())
    assert "独特正文标记" in str(third)


# ── 预置漂移巡检 ─────────────────────────────────────────────────


def _drift_warnings(caplog):
    return [
        record
        for record in caplog.records
        if record.name == "quickquip.llm.service_parts.skills" and "分叉" in record.getMessage()
    ]


def test_preset_drift_warns_on_transition_and_dedupes(
    tmp_path, monkeypatch, caplog, preset_pair
):
    """分叉名单变化才 WARNING：同状态重复扫描静默，消解记 INFO，再分叉再报。"""
    catalog, example = preset_pair
    write_skill(example, "self-docs", "一致。")
    write_skill(catalog, "self-docs", "一致。")
    monkeypatch.setattr("quickquip.llm.service_parts.skills.SKILLS_EXAMPLE_DIR", example)
    svc = _service(tmp_path, '[skills]\ncatalog_dir = "skills"\n')

    write_skill(example, "self-docs", "预置 v2。")
    with caplog.at_level(logging.WARNING):
        svc._skills_catalog_block(provider=None, model="gpt-test")
        svc._skills_catalog_block(provider=None, model="gpt-test")
    warnings = _drift_warnings(caplog)
    assert len(warnings) == 1
    assert "self-docs" in warnings[0].getMessage()
    assert "sync_preset_skills.py" in warnings[0].getMessage()

    caplog.clear()
    write_skill(catalog, "self-docs", "预置 v2。")
    with caplog.at_level(logging.INFO):
        svc._skills_catalog_block(provider=None, model="gpt-test")
    infos = [
        record
        for record in caplog.records
        if record.name == "quickquip.llm.service_parts.skills" and "回归" in record.getMessage()
    ]
    assert len(infos) == 1
    assert not _drift_warnings(caplog)

    caplog.clear()
    write_skill(example, "self-docs", "预置 v3。")
    with caplog.at_level(logging.WARNING):
        svc._skills_catalog_block(provider=None, model="gpt-test")
    assert len(_drift_warnings(caplog)) == 1


def test_preset_drift_fail_open_without_example_dir(tmp_path, monkeypatch, caplog):
    """skills.example/ 缺失（pip 安装形态）：巡检静默跳过，catalog 照常。"""
    catalog = tmp_path / "skills"
    write_skill(catalog, "self-docs", "本地副本。")
    monkeypatch.setattr(
        "quickquip.llm.service_parts.skills.SKILLS_EXAMPLE_DIR", tmp_path / "no-example"
    )
    svc = _service(tmp_path, '[skills]\ncatalog_dir = "skills"\n')
    with caplog.at_level(logging.WARNING):
        block = svc._skills_catalog_block(provider=None, model="gpt-test")
    assert "- self-docs: 本地副本。" in block
    assert not _drift_warnings(caplog)


def test_format_skill_list_marks_preset_drift(tmp_path, monkeypatch, preset_pair):
    catalog, example = preset_pair
    write_skill(example, "self-docs", "预置 v2。")
    write_skill(catalog, "self-docs", "预置 v1。")
    monkeypatch.setattr("quickquip.llm.service_parts.skills.SKILLS_EXAMPLE_DIR", example)
    svc = _service(tmp_path, '[skills]\ncatalog_dir = "skills"\n')
    text = svc.format_skill_list(1001, chat_type="group")
    assert (
        "- self-docs：预置 v1。"
        "（与当前版本预置不同，可运行 scripts/maintenance/sync_preset_skills.py 更新）" in text
    )


def test_post_publish_dangling_symlink_fails_closed_at_boot_and_scan(tmp_path, caplog):
    skills_root = tmp_path / "skills"
    custom = skills_root / "custom"
    write_skill(custom, "demo", "演示。")
    bundle = write_llm_config_bundle(
        tmp_path, config_toml=f'{MIN_LLM_CONFIG_TOML}\n[skills]\ncatalog_dir = "skills/custom"\n'
    )
    # Replace published subdirectory with a dangling symlink after publish.
    import shutil
    shutil.rmtree(custom)
    custom.symlink_to(tmp_path / "missing-target", target_is_directory=True)

    with caplog.at_level(logging.WARNING):
        svc = LLMService(**bundle)
        block, installed, blocked = svc.prepare_surface_skills(provider=None, model="gpt-test")
        skill_list = svc.format_skill_list(1001, chat_type="group")

    assert block == ""
    assert installed == frozenset()
    assert blocked == frozenset()
    assert "demo" not in skill_list
    assert any("fail-closed" in rec.getMessage() for rec in caplog.records)


def test_historical_invalid_catalog_dir_degrades_cleanly_at_boot(tmp_path, monkeypatch, caplog):
    from copy import deepcopy
    from quickquip.llm.config_service import ConfigService

    bundle = write_llm_config_bundle(tmp_path, config_toml=MIN_LLM_CONFIG_TOML)
    real_read = ConfigService.read

    def _legacy_read(self, revision="draft"):
        snapshot = real_read(self, revision)
        if revision == "published":
            snapshot = deepcopy(snapshot)
            snapshot["document"]["settings"]["skills"]["catalog_dir"] = "/srv/skills"
        return snapshot

    monkeypatch.setattr(ConfigService, "read", _legacy_read)
    with caplog.at_level(logging.WARNING):
        svc = LLMService(**bundle)

    assert svc.config.skills.enabled is False
    assert svc.config.skills.catalog_dir == ""
    assert not svc.tool_registry.has_tool("activate_skill")
    assert any("降级启动" in rec.getMessage() for rec in caplog.records)


@pytest.mark.parametrize("bad_catalog_dir,expect_degraded", [
    ("/srv/skills", True),
    ("skills/dangling", False),
])
def test_published_readers_handle_legacy_or_dangling_catalog_dir(
    tmp_path, monkeypatch, caplog, bad_catalog_dir, expect_degraded
):
    from copy import deepcopy
    from quickquip.app.web.routes import group_settings, mcp_dashboard
    from quickquip.llm.config_document import compile_published_document
    from quickquip.llm.config_service import ConfigService
    from quickquip.llm.skills.catalog import read_configured_catalog_dir

    skills_root = tmp_path / "skills"
    skills_root.mkdir(exist_ok=True)
    (skills_root / "dangling").symlink_to(tmp_path / "missing-target")

    bundle = write_llm_config_bundle(tmp_path, config_toml=MIN_LLM_CONFIG_TOML)
    svc = LLMService(**bundle)
    real_read = ConfigService.read

    def _legacy_read(self, revision="draft"):
        snapshot = real_read(self, revision)
        if revision == "published":
            snapshot = deepcopy(snapshot)
            snapshot["document"]["settings"]["skills"]["enabled"] = True
            snapshot["document"]["settings"]["skills"]["catalog_dir"] = bad_catalog_dir
        return snapshot

    monkeypatch.setattr(ConfigService, "read", _legacy_read)
    monkeypatch.setattr(group_settings, "get_config_service", lambda: svc.config_service)
    monkeypatch.setattr(mcp_dashboard, "get_config_service", lambda: svc.config_service)
    monkeypatch.setattr(mcp_dashboard, "_STATUS_PATH", tmp_path / "missing-mcp-status.json")

    raw_published = svc.config_service.read("published")
    original_snapshot = deepcopy(raw_published["document"])

    with caplog.at_level(logging.WARNING):
        compiled = compile_published_document(
            raw_published["document"],
            config_dir=svc.config_dir,
            revision=7,
        )
        reloaded = svc.reload_config()
        configured = read_configured_catalog_dir(svc.config_path)
        options = group_settings.get_options()
        dashboard = mcp_dashboard.get_mcp_dashboard()

    assert raw_published["document"] == original_snapshot
    assert compiled.revision == 7
    if expect_degraded:
        assert compiled.skills.enabled is False
        assert compiled.skills.catalog_dir == ""
        assert reloaded.skills.enabled is False
        assert reloaded.skills.catalog_dir == ""
        assert configured == ""
        assert any("降级启动" in rec.getMessage() for rec in caplog.records)
    else:
        assert compiled.skills.enabled is True
        assert compiled.skills.catalog_dir == "skills/dangling"
        assert reloaded.skills.catalog_dir == "skills/dangling"
        assert configured == "skills/dangling"

    assert options["load_error"] is None
    assert options["providers"]
    assert "servers" in dashboard


def test_compile_published_document_reraises_unrelated_config_error(tmp_path):
    from quickquip.llm.config_document import compile_published_document
    from quickquip.llm.config_errors import ConfigError
    from quickquip.llm.config_service import ConfigService

    config_service = ConfigService(tmp_path / "config.db")
    config_service.initialize()
    document = config_service.read("published")["document"]
    document["settings"]["runtime"]["history_limit"] = -1

    with pytest.raises(ConfigError) as exc_info:
        compile_published_document(document, config_dir=config_service.config_dir, revision=3)
    assert exc_info.value.field_path != "settings.skills.catalog_dir"
