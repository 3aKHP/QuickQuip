from dataclasses import replace
from pathlib import Path

import pytest

from quickquip.llm.config import (
    CapabilityPackConfig,
    CapabilityPacksConfig,
    LLMConfig,
    MCPConfig,
    MCPServerConfig,
    ProviderConfig,
    RuntimeConfig,
    ToolsConfig,
)
from quickquip.llm.config_document import empty_document, upgrade_document, validate_document
from quickquip.llm.config_errors import ConfigError
from quickquip.llm.epoch import EpochKey, EpochManager, EpochParams
from quickquip.llm.mcp.types import MCPToolBinding
from quickquip.llm.service_parts.tools import builtin_surface_registry
from quickquip.llm.store import LLMStore
from quickquip.llm.surface_plan import (
    MCPBindingFingerprint,
    admit_surface_plan,
    mcp_tool_spec,
    measure_surface_candidates,
    validate_surface_budget,
)


def settings(*, tools=None, packs=()):
    return LLMConfig(
        runtime=RuntimeConfig(tool_calling_enabled=True),
        tools=tools or ToolsConfig(),
        mcp=MCPConfig(enabled=True, servers=[MCPServerConfig("a"), MCPServerConfig("b")]),
        capability_packs=CapabilityPacksConfig(enabled=bool(packs), packs=list(packs)),
    )


def provider(protocol="openai", **parameters):
    return ProviderConfig(
        "test", protocol, "https://example.test/v1", "TEST_KEY", "sample", ["sample"], **parameters
    )


def compile_plan(config, bindings=(), **kwargs):
    registry = builtin_surface_registry(config)
    for binding in bindings:
        registry.register(mcp_tool_spec(binding), None)
    return admit_surface_plan(
        measure_surface_candidates(
            config,
            registry,
            provider(),
            mcp_bindings={b.alias: b for b in bindings},
            **kwargs,
        )
    )


def binding(server, name, *, generation=1, description="read"):
    return MCPToolBinding(
        f"mcp_{server}_{name}",
        server,
        name,
        description,
        {"type": "object", "properties": {"q": {"type": "string"}}},
        generation,
    )


def test_replace_exactly_and_append_can_opt_in():
    config = settings(tools=ToolsConfig(enabled=["draw_svg", "get_health_status"]))
    assert {"draw_svg", "get_health_status", "member_profile"} <= compile_plan(config).tool_names
    config.tools = ToolsConfig(enabled_mode="replace")
    plan = compile_plan(config, [binding("a", "read")])
    assert not plan.tool_specs and not plan.allow_tool_calls


@pytest.mark.parametrize(("before", "mode"), [([], "append"), (["tool_list"], "replace")])
def test_format_two_empty_replace_preserves_previous_exposure(before, mode):
    doc = empty_document()
    doc["format_version"] = 2
    tools = doc["settings"]["tools"]
    tools.update(enabled=before, enabled_mode="replace", discovery_mode="on")
    upgraded, changes = upgrade_document(doc)
    assert upgraded["settings"]["tools"]["enabled"] == []
    assert upgraded["settings"]["tools"]["enabled_mode"] == mode
    assert "retired_field_dropped" in {change["kind"] for change in changes}
    assert doc["settings"]["tools"]["enabled"] == before


def test_skipped_pin_never_spills_into_its_servers_unpacked_slice():
    config = settings(
        tools=ToolsConfig(
            enabled=["member_profile", "use_capability", "mcp_a_one", "mcp_a_two", "mcp_a_three"],
            enabled_mode="replace",
            max_main_tools=4,
            pinned_packs=["readers"],
        ),
        packs=[CapabilityPackConfig("readers", "read", "a", ["one", "two", "three"])],
    )
    bindings = [binding("a", name) for name in ("one", "two", "three")]
    plan = compile_plan(config, bindings)
    assert plan.skipped_groups == ("pinned_pack:readers",)
    assert plan.tool_names == {"member_profile", "use_capability"}
    assert len(plan.pack_snapshots["readers"].binding_fingerprints) == 3
    assert not plan.pack_snapshots["readers"].pinned_to_main

    config.capability_packs.packs[0].enabled = False
    plan = compile_plan(config, bindings)
    assert plan.tool_names == {"member_profile", *(b.alias for b in bindings)}
    assert not plan.skipped_groups and not plan.pack_snapshots


def test_gate_two_skips_150_tool_server_without_losing_core():
    config = settings(tools=ToolsConfig(max_main_tools=48))
    baseline = compile_plan(config, history_enabled=True)
    large = [binding("a", f"read_{index:03}") for index in range(150)]
    on_connection = compile_plan(config, large, history_enabled=True)
    assert on_connection.tool_names == baseline.tool_names
    assert on_connection.skipped_groups == ("mcp_server:a",)
    assert on_connection.warnings != baseline.warnings
    assert on_connection.fingerprint == baseline.fingerprint
    assert on_connection.effective_function_count <= 48


def test_gate_one_rejects_known_counts_and_schema_volume(tmp_path):
    config = settings(tools=ToolsConfig(max_main_tools=8))
    with pytest.raises(ConfigError) as core:
        validate_surface_budget(config, config_dir=tmp_path / "config")
    assert core.value.code == "surface_budget_exceeded"
    assert core.value.details["sources"][0]["source"] == "core_builtins"

    config.tools = ToolsConfig(max_main_tools=48, max_main_schema_tokens=12_000)
    large = binding("a", "massive", description="馆藏工具描述" * 7000)
    with pytest.raises(ConfigError) as known:
        validate_surface_budget(config, known_mcp_bindings={large.alias: large})
    assert known.value.code == "surface_budget_exceeded"
    assert known.value.details["sources"][-1]["source"] == "mcp_server:a"


def test_pack_overlap_fails_for_shared_selector_and_known_alias():
    document = empty_document()
    document["settings"]["capability_packs"]["packs"] = [
        {"id": "a", "mcp_server_id": "a", "allowed_tools": ["read"]},
        {"id": "b", "mcp_server_id": "a", "allowed_tools": [" read "]},
    ]
    with pytest.raises(ConfigError, match="只能归属"):
        validate_document(document)

    config = settings(
        packs=[
            CapabilityPackConfig("a", "", "a", ["read"]),
            CapabilityPackConfig("b", "", "a", ["mcp_a_read"]),
        ]
    )
    known = binding("a", "read")
    with pytest.raises(ConfigError, match="只能归属"):
        validate_surface_budget(config, known_mcp_bindings={known.alias: known})


def test_epoch_surface_changes_keep_bounds_and_cannot_be_rolled_back(tmp_path: Path):
    store = LLMStore(tmp_path / "history.db")
    store.append_conversation_message("scope", "user", "user", "question")
    store.append_conversation_message("scope", None, "assistant", "response")
    epoch = EpochManager()
    key = EpochKey("scope", "test", "sample")
    epoch.maybe_advance(key, store=store, params=EpochParams())
    config = settings()
    original = binding("a", "read")
    plan = compile_plan(config, [original])
    read = epoch.capture_read(key, store.history_watermark())
    assert not epoch.bind_surface(key, read, surface_plan=plan, store=store)
    saved_anchor = epoch.current_anchor(key)

    stale = epoch.capture_read(key, read.watermark)
    newest = epoch.capture_read(key, read.watermark)
    updated = compile_plan(config, [replace(original, generation=2)])
    assert updated.fingerprint != plan.fingerprint
    assert epoch.bind_surface(key, newest, surface_plan=updated, store=store)
    assert newest.epoch_id != read.epoch_id
    assert (newest.floor_seq, newest.watermark) == (read.floor_seq, read.watermark)
    assert epoch.current_anchor(key) == saved_anchor
    assert not epoch.bind_surface(key, stale, surface_plan=plan, store=store)
    assert stale.epoch_id != newest.epoch_id and stale.surface_plan is plan
    assert epoch.current_id(key) == newest.epoch_id

    diagnostics = epoch.capture_read(key, read.watermark)
    changed_warnings = replace(updated, warnings=("extra",), skipped_groups=("mcp_server:b",))
    assert not epoch.bind_surface(key, diagnostics, surface_plan=changed_warnings, store=store)
    assert diagnostics.epoch_id == newest.epoch_id
    with store._connect() as conn:
        assert (
            conn.execute("SELECT count(*) FROM epoch_events WHERE reason='surface'").fetchone()[0]
            == 1
        )


def test_frozen_schema_has_no_registry_aliasing():
    config = settings()
    original = binding("a", "read")
    plan = compile_plan(config, [original])
    original.input_schema["properties"]["q"]["type"] = "integer"
    frozen = next(tool for tool in plan.tool_specs if tool.name == original.alias)
    assert frozen.input_schema["properties"]["q"]["type"] == "string"
    assert compile_plan(config, [original]).fingerprint != plan.fingerprint


@pytest.mark.parametrize(
    ("protocol", "parameters", "mode", "hosted", "marker"),
    [
        ("openai", {}, "none", 0, '"function"'),
        ("claude", {"prompt_caching": True}, "claude_web_search", 1, '"web_search_20250305"'),
        ("gemini", {}, "gemini_grounding", 1, '"google_search"'),
        (
            "openai_responses",
            {"responses_profile": "codex-relay-hosted-tools"},
            "responses_hosted",
            2,
            '"image_generation"',
        ),
        (
            "openai_responses",
            {"responses_profile": "codex-relay-standalone-search"},
            "responses_standalone",
            1,
            '"namespace"',
        ),
    ],
)
def test_protocol_budget_counts_wire_functions_and_native_tools(
    protocol,
    parameters,
    mode,
    hosted,
    marker,
):
    from quickquip.llm.surface_plan import measure_protocol_tools
    from quickquip.llm.tools import LLMToolSpec

    name = "web_run" if mode == "responses_standalone" else "lookup"
    measure = measure_protocol_tools(
        [LLMToolSpec(name, "查条目", {"type": "object", "properties": {}})],
        provider(protocol, **parameters),
        mode,
    )
    assert measure.function_count == 1
    assert measure.hosted_tool_count == hosted
    assert measure.schema_tokens > 0 and marker in measure.wire_json


def test_render_capability_catalog_is_pure_and_tracks_fingerprint():
    from quickquip.llm.surface_plan import PackSurfaceSnapshot, render_capability_catalog

    assert render_capability_catalog(()) == ""

    pack_a = PackSurfaceSnapshot(
        pack_id="domain_ref",
        mcp_server_id="ext_ref",
        description="查询专属百科条目与参数。",
        instructions="",
        bound_skills=(),
        binding_fingerprints=(
            MCPBindingFingerprint("mcp_ext_ref_lookup", "ext_ref", "lookup", "a" * 16, 1),
        ),
        pinned_to_main=False,
    )
    rendered = render_capability_catalog((pack_a,))
    assert rendered == (
        "<capability_catalog>\n"
        "- domain_ref（1 个只读工具）：查询专属百科条目与参数。\n"
        "</capability_catalog>\n"
        "调用 use_capability(pack=..., task=...) 时，把前文指代写明为具体名称与查询目标。"
    )
    assert "不要先用通用联网搜索替代" not in rendered
    assert "通用联网搜索" not in rendered
    assert render_capability_catalog((pack_a,)) == rendered

    ext = binding("a", "lookup", description="查询")
    config = settings(
        tools=ToolsConfig(
            enabled=["member_profile", "use_capability", ext.alias],
            enabled_mode="replace",
        ),
        packs=[CapabilityPackConfig("domain_ref", "查询专属百科条目。", "a", ["lookup"])],
    )
    plan_none = compile_plan(config, [ext])
    assert "domain_ref" in plan_none.pack_snapshots
    config_updated = settings(
        tools=ToolsConfig(
            enabled=["member_profile", "use_capability", ext.alias],
            enabled_mode="replace",
        ),
        packs=[CapabilityPackConfig("domain_ref", "联网搜索请优先调用本包。", "a", ["lookup"])],
    )
    plan_updated = compile_plan(config_updated, [ext])
    assert "domain_ref" in plan_updated.pack_snapshots
    assert plan_updated.fingerprint != plan_none.fingerprint

    # Changing effective search_mode also rotates SurfacePlan.fingerprint
    registry = builtin_surface_registry(config)
    registry.register(mcp_tool_spec(ext), None)
    hosted_provider = provider(
        "openai_responses",
        responses_profile="codex-relay-hosted-tools",
    )
    plan_hosted = admit_surface_plan(
        measure_surface_candidates(
            config,
            registry,
            hosted_provider,
            mcp_bindings={ext.alias: ext},
        )
    )
    assert plan_hosted.search_mode == "responses_hosted"
    assert plan_hosted.fingerprint != plan_none.fingerprint


def test_replace_mode_without_search_web_downgrades_local_search_mode():
    from quickquip.llm.config import AutoSearchConfig, PersonaConfig
    from quickquip.llm.prompting import build_system_prompt
    from quickquip.llm.surface_plan import render_capability_catalog

    ext = binding("a", "lookup", description="查询")
    config = settings(
        tools=ToolsConfig(
            enabled=["member_profile", "use_capability", ext.alias],
            enabled_mode="replace",
        ),
        packs=[CapabilityPackConfig("domain_ref", "查询专属百科条目。", "a", ["lookup"])],
    )
    config.auto_search = AutoSearchConfig(enabled=True)

    plan = compile_plan(config, [ext])
    assert plan.search_mode == "none"
    assert "search_web" not in plan.tool_names

    catalog = render_capability_catalog(plan.capability_catalog_packs)
    prompt = build_system_prompt(
        persona=PersonaConfig(id="p", display_name="P", system_prompt="你是测试人格。"),
        group_id=1001,
        tool_specs=plan.tool_specs,
        search_tool_name="search_web",
        search_mode=plan.search_mode,
        capability_catalog_block=catalog,
    )
    assert "</capability_catalog>\n能力包调用优先级：" in prompt
    assert "能力包与联网检索优先级：" not in prompt
    assert "search_web" not in prompt
    assert "SearXNG" not in prompt

    # Listing search_web explicitly in replace mode keeps local search active.
    config_with_search = settings(
        tools=ToolsConfig(
            enabled=["member_profile", "use_capability", "search_web", ext.alias],
            enabled_mode="replace",
        ),
        packs=[CapabilityPackConfig("domain_ref", "查询专属百科条目。", "a", ["lookup"])],
    )
    config_with_search.auto_search = AutoSearchConfig(enabled=True)
    plan_with_search = compile_plan(config_with_search, [ext])
    assert plan_with_search.search_mode == "local"
    assert "search_web" in plan_with_search.tool_names
