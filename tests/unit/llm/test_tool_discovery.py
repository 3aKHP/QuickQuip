"""tool_discovery 的显式点名语义:select: 前缀、裸名快路径、no-op 防抖。"""

from __future__ import annotations

import json
import logging

from quickquip.llm.config import ProviderConfig, RuntimeConfig
from quickquip.llm.provider.base import LLMRequest, LLMResponse
from quickquip.llm.tool_discovery import (
    ToolDiscovery,
    parse_tool_select_query,
    resolve_explicit_tool_names,
)
from quickquip.llm.tool_loop import run_tool_call_loop
from quickquip.llm.tool_registry import ToolRegistry
from quickquip.llm.tools import LLMToolCall, LLMToolSpec, ToolExecutionContext


def _call(query: str):
    class _Call:
        arguments_json = json.dumps({"query": query})

    return _Call()


def _list_load_call(names: list[str], mode: str = "load"):
    class _Call:
        arguments_json = json.dumps({"mode": mode, "names": names})

    return _Call()


def _registry(*names: str) -> ToolRegistry:
    registry = ToolRegistry()

    async def _handler(arguments, context):
        return "stub"

    for name in names:
        registry.register(
            LLMToolSpec(name=name, description=f"{name} 工具", input_schema={"type": "object"}),
            _handler,
        )
    return registry


def _discovery(enabled: list[str], initial: list[str] | None = None, **kwargs):
    registry = _registry(*enabled)
    return ToolDiscovery(
        enabled=True,
        tool_registry=registry,
        tool_search_name="tool_search",
        tool_list_name="tool_list",
        enabled_tool_names=list(enabled),
        initial_tool_names=initial,
        search_limit=5,
        max_loaded_tools=kwargs.get("max_loaded", 12),
        request_tools=[],
    )


def test_parse_tool_select_query():
    assert parse_tool_select_query("select:a,b,c") == ["a", "b", "c"]
    assert parse_tool_select_query("SELECT: A , B ") == ["A", "B"]
    assert parse_tool_select_query("select:") is None
    assert parse_tool_select_query("普通关键词") is None
    assert parse_tool_select_query("") is None


def test_resolve_explicit_names_covers_select_and_bare_name():
    enabled = ["tool_search", "draw_svg", "get_group_stats"]
    assert resolve_explicit_tool_names("select:draw_svg,get_group_stats", enabled) == [
        "draw_svg",
        "get_group_stats",
    ]
    # 裸名快路径 + 大小写规范化到启用名单(唯一命中才容错)
    assert resolve_explicit_tool_names("DRAW_SVG", enabled) == ["draw_svg"]
    # 非显式形态返回 None(走关键词搜索)
    assert resolve_explicit_tool_names("画图", enabled) is None


def test_resolve_explicit_names_case_collision_prefers_exact_match():
    """仅大小写不同的两个合法工具名:精确匹配优先,静默装错必须被杜绝。"""
    enabled = ["mcp_demo_Read", "mcp_demo_read"]
    # 精确大小写命中各自的目标,不被 by_lower 覆盖
    assert resolve_explicit_tool_names("select:mcp_demo_Read", enabled) == ["mcp_demo_Read"]
    assert resolve_explicit_tool_names("select:mcp_demo_read", enabled) == ["mcp_demo_read"]
    assert resolve_explicit_tool_names("mcp_demo_Read", enabled) == ["mcp_demo_Read"]
    # 大小写歧义(小写命中两个候选)时不容错:select 原样返回(加载侧
    # 报未找到),裸名不触发快路径(走关键词搜索)
    assert resolve_explicit_tool_names("select:mcp_demo_READ", enabled) == ["mcp_demo_READ"]
    assert resolve_explicit_tool_names("mcp_demo_READ", enabled) is None


def test_load_from_search_call_select_loads_named_tools():
    discovery = _discovery(
        ["tool_search", "tool_list", "draw_svg", "get_group_stats"],
        initial=["tool_search", "tool_list"],
    )
    loaded, skipped = discovery.load_from_search_call(_call("select:draw_svg,get_group_stats"))
    assert loaded == ["draw_svg", "get_group_stats"]
    assert skipped == []
    assert discovery.is_loaded("draw_svg") and discovery.is_loaded("get_group_stats")


def test_load_from_search_call_select_is_idempotent_noop():
    discovery = _discovery(
        ["tool_search", "tool_list", "draw_svg"], initial=["tool_search", "tool_list", "draw_svg"]
    )
    # 已加载工具重复点名:无害 no-op,不报错、不重复入集、不计未装载
    loaded, skipped = discovery.load_from_search_call(_call("select:draw_svg"))
    assert loaded == [] and skipped == []
    assert discovery.is_loaded("draw_svg")


def test_load_from_search_call_reports_cap_skipped_names():
    discovery = _discovery(
        ["tool_search", "a", "b", "c"], initial=["tool_search"], max_loaded=2
    )
    # 上限 2:初始 1 个,select 三个只装 1 个;被截断的名字进未装载清单
    loaded, skipped = discovery.load_from_search_call(_call("select:a,b,c"))
    assert loaded == ["a"]
    assert skipped == ["b", "c"]
    assert not discovery.is_loaded("c")


def test_load_from_search_call_bare_name_fast_path():
    discovery = _discovery(
        ["tool_search", "tool_list", "draw_svg"], initial=["tool_search", "tool_list"]
    )
    loaded, _ = discovery.load_from_search_call(_call("draw_svg"))
    assert loaded == ["draw_svg"]


def test_load_from_search_call_keyword_path_unchanged():
    discovery = _discovery(
        ["tool_search", "draw_svg"], initial=["tool_search"]
    )
    # 关键词路径不受影响:按描述命中
    loaded, skipped = discovery.load_from_search_call(_call("draw_svg 工具"))
    assert loaded == ["draw_svg"] and skipped == []


def test_load_from_list_call_reports_cap_skipped_names():
    discovery = _discovery(
        ["tool_search", "tool_list", "a", "b", "c"],
        initial=["tool_search", "tool_list"],
        max_loaded=3,
    )
    loaded, skipped = discovery.load_from_list_call(_list_load_call(["a", "b", "c"]))
    assert loaded == ["a"]
    assert skipped == ["b", "c"]
    assert discovery.is_loaded("a")
    assert not discovery.is_loaded("b")


def test_load_from_list_call_ignores_already_loaded_and_missing():
    discovery = _discovery(
        ["tool_search", "tool_list", "a", "b"],
        initial=["tool_search", "tool_list", "a"],
        max_loaded=3,
    )
    loaded, skipped = discovery.load_from_list_call(
        _list_load_call(["a", "nonexistent", "b", "b"])
    )
    assert loaded == []
    assert skipped == ["b"]


async def test_tool_loop_appends_cap_notice_for_tool_list_load():
    registry = _registry("tool_search", "tool_list", "a", "b")
    requests = []

    class Client:
        async def complete(self, request):
            requests.append(request)
            if len(requests) == 1:
                return LLMResponse(
                    text="",
                    model="model",
                    tool_calls=[
                        LLMToolCall(
                            id="call-list-load",
                            name="tool_list",
                            arguments_json=json.dumps({"mode": "load", "names": ["a", "b"]}),
                        )
                    ],
                )
            return LLMResponse(text="done", model="model")

    await run_tool_call_loop(
        provider=ProviderConfig(
            id="test",
            protocol="openai",
            base_url="https://example.test/v1",
            api_key_env="TEST_KEY",
            default_model="model",
            models=["model"],
        ),
        request=LLMRequest(
            model="model",
            system_prompt="",
            messages=[],
            temperature=0.2,
            max_output_tokens=100,
            tools=registry.get_specs(["tool_search", "tool_list"]),
            allow_tool_calls=True,
        ),
        context=ToolExecutionContext(
            group_id="scope",
            user_id="user",
            sender_name="测试",
            provider_id="test",
            model="model",
        ),
        build_provider_client=lambda config: Client(),
        tool_registry=registry,
        runtime_config=RuntimeConfig(tool_max_rounds=2),
        logger=logging.getLogger(__name__),
        search_tool_name="search_web",
        search_failsafe_max_rounds=4,
        search_failsafe_max_calls_per_round=3,
        tool_discovery_enabled=True,
        enabled_tool_names=["tool_search", "tool_list", "a", "b"],
        initial_tool_names=["tool_search", "tool_list"],
        tool_discovery_max_loaded_tools=3,
    )

    assert len(requests) == 2
    assert {spec.name for spec in requests[1].tools} == {"tool_search", "tool_list", "a"}
    tool_msg = requests[1].messages[-1]
    assert tool_msg.tool_name == "tool_list"
    assert "未加载（已达加载上限或不可用）：b" in tool_msg.content
