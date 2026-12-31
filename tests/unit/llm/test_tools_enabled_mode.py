from __future__ import annotations

import logging

from quickquip.llm.config import (
    AutoSearchConfig, LLMConfig, ProviderConfig, RuntimeConfig, ToolsConfig, load_llm_config,
)
from quickquip.llm.history_tools import HISTORY_TOOLS
from quickquip.llm.service_parts.constants import DEFAULT_ENABLED_TOOLS
from quickquip.llm.sticker_tools import STICKER_TOOL_NAMES
from quickquip.llm.mcp.types import MCPToolBinding
from quickquip.llm.surface_plan import admit_surface_plan, measure_surface_candidates
from quickquip.llm.tool_registry import ToolRegistry
from quickquip.llm.tools import LLMToolSpec

# #72 群历史工具与表情包工具均登记进默认面，但默认双开关未开时被过滤；
# 「完整默认面」断言需同时以 history_enabled=True, stickers_enabled=True 调用，
# 其余场景按关闭口径 = DEFAULT_ENABLED_TOOLS − HISTORY_TOOLS − STICKER_TOOL_NAMES。
_CONDITIONAL_DEFAULT_OFF = set(HISTORY_TOOLS) | set(STICKER_TOOL_NAMES)
DEFAULT_FACE_HISTORY_OFF = [
    n for n in DEFAULT_ENABLED_TOOLS if n not in _CONDITIONAL_DEFAULT_OFF
]

_BUILTIN_TOOLS = [*DEFAULT_ENABLED_TOOLS, "draw_svg", "get_group_stats", "get_rule_status"]

_MINIMAL_SPEC = {"type": "object", "properties": {}}


class _FakeHost:

    def __init__(
        self,
        tools: ToolsConfig,
        mcp_names: set[str],
        providers: dict[str, ProviderConfig] | None = None,
        *,
        auto_search_enabled: bool = True,
    ) -> None:
        self.config = LLMConfig(
            tools=tools, providers=providers or {},
            runtime=RuntimeConfig(tool_calling_enabled=True),
            auto_search=AutoSearchConfig(enabled=auto_search_enabled),
        )
        self.bindings = {name: MCPToolBinding(name, name, "read", "", _MINIMAL_SPEC)
                         for name in mcp_names}
        self.tool_registry = ToolRegistry()
        for name in [*_BUILTIN_TOOLS, *sorted(mcp_names)]:
            self.tool_registry.register(
                LLMToolSpec(name=name, description="", input_schema=_MINIMAL_SPEC),
                lambda arguments, context: "",
            )


    def names(
        self,
        chat_type="group",
        *,
        provider_id="",
        history_enabled=False,
        stickers_enabled=False,
    ):
        provider = self.config.providers.get(provider_id) or _openai_provider(False)
        plan = admit_surface_plan(measure_surface_candidates(
            self.config, self.tool_registry, provider, chat_type=chat_type,
            history_enabled=history_enabled, stickers_enabled=stickers_enabled,
            mcp_bindings=self.bindings,
            declared_skill_names=("example",),
        ))
        return [spec.name for spec in plan.tool_specs]


def _tools(enabled: list[str], mode: str = "append") -> ToolsConfig:
    return ToolsConfig(enabled=enabled, enabled_mode=mode)


def test_empty_enabled_keeps_default_plus_mcp():
    host = _FakeHost(_tools([]), {"mcp_a", "mcp_b"})
    names = host.names()
    # 条件工具（群历史/表情包）默认关：默认面按关闭口径裁剪
    assert set(DEFAULT_FACE_HISTORY_OFF) <= set(names)
    assert {"mcp_a", "mcp_b"} <= set(names)
    # 双开后完整默认面可见
    assert set(DEFAULT_ENABLED_TOOLS) <= set(
        host.names(history_enabled=True, stickers_enabled=True)
    )
    assert not set(HISTORY_TOOLS) & set(names)
    assert not set(STICKER_TOOL_NAMES) & set(names)


def test_append_mode_unions_defaults_mcp_and_extras():
    host = _FakeHost(_tools(["draw_svg", "search_web"]), {"mcp_a"})
    names = host.names()
    assert set(DEFAULT_FACE_HISTORY_OFF) <= set(names)
    assert "mcp_a" in names
    assert "draw_svg" in names
    assert names.count("search_web") == 1  # 去重保序


def test_replace_mode_filters_exactly():
    host = _FakeHost(_tools(["search_web", "mcp_a"], mode="replace"), {"mcp_a", "mcp_b"})
    names = host.names()
    assert names == ["search_web", "mcp_a"]


def test_demoted_tools_require_opt_in():
    """get_group_stats/get_rule_status 已移出默认面，opt-in 后才可用。"""
    host = _FakeHost(_tools([]), set())
    names = host.names()
    assert "get_group_stats" not in names
    assert "get_rule_status" not in names

    opted_in = _FakeHost(_tools(["get_group_stats"]), set())
    assert "get_group_stats" in opted_in.names()


def test_private_chat_filters_unavailable_tools():
    host = _FakeHost(_tools(["draw_svg", "get_group_stats"]), set())
    assert "get_group_stats" in host.names()
    names = host.names(chat_type="private")
    assert "get_group_stats" not in names
    assert "get_rule_status" not in names
    assert "query_group_quotes" not in names
    assert "draw_svg" in names


def test_unknown_tool_names_dropped():
    host = _FakeHost(_tools(["draw_svg", "no_such_tool"], mode="replace"), set())
    assert host.names() == ["draw_svg"]


def test_config_parses_enabled_mode(tmp_path):
    config_path = tmp_path / "llm.toml"
    config_path.write_text(
        '[tools]\nenabled = ["draw_svg"]\nenabled_mode = "replace"\n',
        encoding="utf-8",
    )
    loaded = load_llm_config(config_path)
    assert loaded.tools.enabled == ["draw_svg"]
    assert loaded.tools.enabled_mode == "replace"


def test_config_enabled_mode_defaults_to_append(tmp_path):
    config_path = tmp_path / "llm.toml"
    config_path.write_text('[tools]\nenabled = []\n', encoding="utf-8")
    loaded = load_llm_config(config_path)
    assert loaded.tools.enabled_mode == "append"


def test_config_invalid_enabled_mode_falls_back_to_append(tmp_path):
    config_path = tmp_path / "llm.toml"
    config_path.write_text('[tools]\nenabled_mode = "merge"\n', encoding="utf-8")
    loaded = load_llm_config(config_path)
    assert loaded.tools.enabled_mode == "append"


def test_config_warns_when_enabled_nonempty_without_mode(tmp_path, caplog):
    """升级部署语义提示：enabled 非空且未显式设置 enabled_mode 时告警（append 默认）。"""
    config_path = tmp_path / "llm.toml"
    config_path.write_text('[tools]\nenabled = ["draw_svg"]\n', encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger="quickquip.llm.config"):
        loaded = load_llm_config(config_path)
    assert loaded.tools.enabled == ["draw_svg"]
    assert any("enabled_mode" in record.message for record in caplog.records)


def test_config_no_append_semantics_warning_with_explicit_mode(tmp_path, caplog):
    config_path = tmp_path / "llm.toml"
    config_path.write_text(
        '[tools]\nenabled = ["draw_svg"]\nenabled_mode = "append"\n', encoding="utf-8"
    )
    with caplog.at_level(logging.WARNING, logger="quickquip.llm.config"):
        load_llm_config(config_path)
    assert not any("enabled_mode" in record.message for record in caplog.records)


def test_config_no_append_semantics_warning_when_enabled_empty(tmp_path, caplog):
    config_path = tmp_path / "llm.toml"
    config_path.write_text('[tools]\nenabled = []\n', encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger="quickquip.llm.config"):
        load_llm_config(config_path)
    assert not any("enabled_mode" in record.message for record in caplog.records)


def _gemini_provider(builtin: bool = True) -> ProviderConfig:
    return ProviderConfig(
        id="gemini-main",
        protocol="gemini",
        base_url="https://example.test/v1beta",
        api_key_env="GEMINI_KEY",
        default_model="gemini-x",
        models=["gemini-x"],
        builtin_search=builtin,
    )


def _openai_provider(builtin: bool = True) -> ProviderConfig:
    return ProviderConfig(
        id="openai-main",
        protocol="openai",
        base_url="https://example.test/v1",
        api_key_env="OPENAI_KEY",
        default_model="gpt-x",
        models=["gpt-x"],
        builtin_search=builtin,
    )


def test_builtin_search_provider_session_removes_search_web():
    host = _FakeHost(_tools([]), set(), providers={"gemini-main": _gemini_provider()})

    names = host.names(provider_id="gemini-main")

    assert "search_web" not in names
    assert "member_profile" in names  # 其余工具不受影响


def test_builtin_search_mutual_exclusion_is_provider_scoped():
    host = _FakeHost(_tools([]), set(), providers={"gemini-main": _gemini_provider()})

    # 不传 provider_id（默认视图）与指向其他 provider 的会话不受影响
    assert "search_web" in host.names()
    assert "search_web" in host.names(provider_id="someone-else")


def test_builtin_search_inactive_provider_keeps_search_web():
    host = _FakeHost(_tools([]), set(), providers={"gemini-main": _gemini_provider(builtin=False)})

    assert "search_web" in host.names(provider_id="gemini-main")


def test_builtin_search_on_non_gemini_protocol_is_inert():
    # openai provider 误配 builtin_search = true：请求级与互斥层均不生效
    host = _FakeHost(_tools([]), set(), providers={"openai-main": _openai_provider(builtin=True)})

    assert "search_web" in host.names(provider_id="openai-main")


def test_builtin_search_removes_search_web_in_replace_mode():
    host = _FakeHost(
        _tools(["search_web", "member_profile"], mode="replace"),
        set(),
        providers={"gemini-main": _gemini_provider()},
    )

    names = host.names(provider_id="gemini-main")

    assert "search_web" not in names
    assert names == ["member_profile"]


def test_auto_search_disabled_removes_search_web():
    append_host = _FakeHost(_tools([]), {"mcp_tavily_search"}, auto_search_enabled=False)
    append_names = append_host.names()
    assert "search_web" not in append_names
    assert "mcp_tavily_search" in append_names

    replace_host = _FakeHost(
        _tools(["search_web", "mcp_tavily_search"], mode="replace"),
        {"mcp_tavily_search"},
        auto_search_enabled=False,
    )
    assert replace_host.names() == ["mcp_tavily_search"]
