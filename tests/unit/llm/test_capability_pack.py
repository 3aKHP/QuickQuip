from __future__ import annotations

import asyncio
import json
from dataclasses import asdict
from time import monotonic

import pytest

from quickquip.common.sensitive_filter import SensitiveFilter
from quickquip.llm import capability_pack as capability
from quickquip.llm import usage
from quickquip.llm.agent_records import TriggerKind
from quickquip.llm.capability_pack import (
    SUBAGENT_FORBIDDEN_TOOLS, USE_CAPABILITY_SPEC, CapabilityPackResult,
    render_capability_result, resolve_pack_bindings, run_capability_pack,
)
from quickquip.llm.config import (
    CapabilityPackConfig, CapabilityPacksConfig, LLMConfig, PersonaConfig, ProviderConfig,
)
from quickquip.llm.config_document import (
    ConfigError, compile_document, dependencies, empty_document, validate_document,
)
from quickquip.llm.config_legacy import load_llm_config
from quickquip.llm.config_store import DOCUMENT_ONLY_SETTINGS
from quickquip.llm.image_preprocessor import ImageDescription, ImagePreprocessor
from quickquip.llm.loop_budget import LoopBudget, loop_budget_scope
from quickquip.llm.mcp import MCPClientManager, MCPToolBinding
from quickquip.llm.prompting import build_system_prompt
from quickquip.llm.provider import LLMProviderError, LLMResponse
from quickquip.llm.provider import trace
from quickquip.llm.provider.openai import OpenAIProviderClient
from quickquip.llm.service import LLMService
from quickquip.llm.session import SessionInvalidated
from quickquip.llm.token_estimate import estimate_tokens
from quickquip.llm.tools import LLMInlineImage, LLMToolCall, LLMToolOutput, ToolExecutionContext

from tests.fixtures.configs import write_llm_config_bundle


@pytest.fixture
def document():
    doc = empty_document()
    doc["providers"] = [{
        "id": "lookup", "protocol": "openai", "base_url": "https://example.test/v1",
        "api_key_env": "TEST_KEY", "default_model": "test",
        "models": [{"model": "test"}],
    }]
    doc["settings"]["mcp"]["servers"] = [{"id": "wiki"}]
    doc["settings"]["capability_packs"] = {
        "enabled": True,
        "provider_id": "lookup",
        "model": "test",
        "packs": [{"id": "wiki", "mcp_server_id": "wiki", "allowed_tools": ["read"]}],
    }
    return doc


def test_document_only_config_defaults_and_dependencies(document, tmp_path):
    normalized = validate_document(document)
    assert {"field_path": "settings.capability_packs", "target": {
        "provider_id": "lookup", "model": "test",
    }} in dependencies(normalized)
    compiled = compile_document(normalized, tmp_path).capability_packs
    assert isinstance(compiled.packs[0], CapabilityPackConfig)
    assert asdict(compiled) == normalized["settings"]["capability_packs"]
    assert DOCUMENT_ONLY_SETTINGS["capability_packs"] == asdict(compiled).keys()
    document["settings"].pop("capability_packs")
    assert compile_document(document, tmp_path).capability_packs == CapabilityPacksConfig()


@pytest.mark.parametrize(("patch", "field"), [
    ({"id": ""}, "id"),
    ({"id": "Bad.Pack"}, "id"),
    ({"id": "a" * 33}, "id"),
    ({"allowed_tools": []}, "allowed_tools"),
    ({"allowed_tools": [" "]}, "allowed_tools"),
    ({"allowed_tools": [1]}, "allowed_tools"),
    ({"allowed_tools": ["read", "list"], "max_tools": 1}, "allowed_tools"),
    ({"max_tools": 0}, "max_tools"),
    ({"max_tools": 65}, "max_tools"),
    ({"mcp_server_id": " "}, "mcp_server_id"),
    ({"unknown": True}, "unknown"),
])
def test_invalid_pack_fields(document, patch, field):
    document["settings"]["capability_packs"]["packs"][0].update(patch)
    with pytest.raises(ConfigError) as error:
        validate_document(document)
    assert error.value.field_path == f"settings.capability_packs.packs[0].{field}"


@pytest.mark.parametrize("setting", [
    "timeout_seconds", "max_model_calls", "max_tool_calls", "max_input_tokens", "max_total_tokens",
    "max_concurrent_global", "max_concurrent_per_scope", "report_max_tokens",
])
def test_invalid_global_ranges(document, setting):
    document["settings"]["capability_packs"][setting] = 0
    with pytest.raises(ConfigError) as error:
        validate_document(document)
    assert error.value.field_path == f"settings.capability_packs.{setting}"


def test_pack_objects_and_unique_ids(document):
    packs = document["settings"]["capability_packs"]["packs"]
    packs.append(packs[0].copy())
    with pytest.raises(ConfigError, match="ID"):
        validate_document(document)
    packs[1] = "bad"
    with pytest.raises(ConfigError) as error:
        validate_document(document)
    assert error.value.field_path == "settings.capability_packs.packs[1]"


@pytest.mark.parametrize("field", ["provider_id", "model", "mcp_server_id"])
def test_pack_dependency_conflict(document, field):
    section = document["settings"]["capability_packs"]
    target = section["packs"][0] if field == "mcp_server_id" else section
    target[field] = "missing"
    with pytest.raises(ConfigError) as error:
        validate_document(document)
    assert error.value.code == "dependency_conflict"


def test_pack_inactive_reference_and_model_only_override(document):
    section = document["settings"]["capability_packs"]
    section["provider_id"] = ""
    section["model"] = "resolved-at-runtime"
    section["packs"][0].update(enabled=False, mcp_server_id="offline", allowed_tools=[])
    assert validate_document(document)["settings"]["capability_packs"]["model"] == section["model"]
    section["enabled"] = False
    section["packs"][0].update(enabled=True, allowed_tools=["read"])
    assert validate_document(document)["settings"]["capability_packs"]["packs"][0]["enabled"]


def test_legacy_toml_optional_capabilities(tmp_path):
    path = tmp_path / "llm.toml"
    path.write_text("", encoding="utf-8")
    assert load_llm_config(path).capability_packs == CapabilityPacksConfig()
    path.write_text(
        '[capability_packs]\nenabled = true\n'
        '[[capability_packs.packs]]\nid = "wiki"\nmcp_server_id = "wiki"\n'
        'allowed_tools = ["read"]\n',
        encoding="utf-8",
    )
    loaded = load_llm_config(path).capability_packs
    assert loaded.enabled and loaded.packs[0].allowed_tools == ["read"]


def binding(alias, name=None, server_id="wiki"):
    return MCPToolBinding(alias, server_id, name or alias, "查询条目", {"type": "object"})


@pytest.fixture
def service(tmp_path):
    service = LLMService(**write_llm_config_bundle(tmp_path))
    from quickquip.llm.config import MCPConfig, MCPServerConfig

    service.config.mcp = MCPConfig(enabled=True, servers=[
        MCPServerConfig("wiki"), MCPServerConfig("other"), MCPServerConfig("offline"),
    ])
    service.config.capability_packs = CapabilityPacksConfig(enabled=True, packs=[
        CapabilityPackConfig("wiki", "百科查询", "wiki", ["read", "mcp_wiki_list"]),
        CapabilityPackConfig("off", "禁用包", "wiki", ["off"], enabled=False),
        CapabilityPackConfig("offline", "未连接", "offline", ["read"]),
    ])
    service.mcp_manager._bindings = {item.alias: item for item in [
        binding("mcp_wiki_read", "read"), binding("mcp_wiki_list", "list"),
        binding("mcp_wiki_new", "new"), binding("mcp_other_read", "read", "other"),
    ]}
    service.config = service.config
    service._register_mcp_tools()
    return service


@pytest.fixture
def context():
    return ToolExecutionContext(
        1001, 1002, "测试", "openai-main", "gpt-test",
        chat_scope="1001", persona_id="default", trigger_kind=TriggerKind.GROUP_DIRECT,
    )


def _frozen_surface(service):
    return service.compile_surface_plan(service.config.providers["openai-main"], record=False)


def test_permissions_blacklist_and_replace_intersection(service):
    pack = service.config.capability_packs.packs[0]
    for name in SUBAGENT_FORBIDDEN_TOOLS:
        service.mcp_manager._bindings[name] = binding(name)
        pack.allowed_tools.append(name)
    assert [b.alias for b in resolve_pack_bindings(
        service.mcp_manager, pack, service.config.tools,
    )] == ["mcp_wiki_list", "mcp_wiki_read"]
    tools = service.config.tools
    tools.enabled_mode = "replace"
    tools.enabled = ["mcp_wiki_read", "mcp_other_read", "mcp_wiki_new", "write_memory"]
    assert [b.alias for b in resolve_pack_bindings(service.mcp_manager, pack, tools)] == [
        "mcp_wiki_read",
    ]
    assert USE_CAPABILITY_SPEC.name not in _frozen_surface(service).tool_names
    tools.enabled.clear()
    assert resolve_pack_bindings(service.mcp_manager, pack, tools) == []
    assert USE_CAPABILITY_SPEC.name not in _frozen_surface(service).tool_names
    tools.enabled = [USE_CAPABILITY_SPEC.name, "mcp_wiki_read"]
    assert _frozen_surface(service).tool_names == {USE_CAPABILITY_SPEC.name}
    pack.max_tools = 1
    tools.enabled_mode = "append"
    with pytest.raises(ValueError, match="max_tools"):
        resolve_pack_bindings(service.mcp_manager, pack, tools)


def test_replace_keeps_pack_alias_visible_until_entry_is_enabled(service):
    tools = service.config.tools
    tools.enabled_mode = "replace"
    tools.enabled = ["mcp_wiki_read"]
    assert _frozen_surface(service).tool_names == {"mcp_wiki_read"}
    tools.enabled.append(USE_CAPABILITY_SPEC.name)
    assert _frozen_surface(service).tool_names == {USE_CAPABILITY_SPEC.name}


def test_hide_from_main_keeps_other_mcp(service):
    enabled = _frozen_surface(service).tool_names
    assert {"mcp_other_read", "mcp_wiki_new", "use_capability"} <= enabled
    assert not {"mcp_wiki_read", "mcp_wiki_list"}.intersection(enabled)
    service.config.capability_packs.packs[0].hide_from_main = False
    assert "mcp_wiki_read" in _frozen_surface(service).tool_names
    service.config.tools.enabled.append("use_capability")
    service.config.capability_packs.enabled = False
    assert "use_capability" not in _frozen_surface(service).tool_names


@pytest.mark.parametrize(("args", "kind", "code"), [
    ({}, TriggerKind.GROUP_DIRECT, "invalid_arguments"),
    ({"pack": 2, "task": "look"}, TriggerKind.GROUP_DIRECT, "invalid_arguments"),
    ({"pack": "wiki", "task": ""}, TriggerKind.GROUP_DIRECT, "invalid_arguments"),
    (
        {"pack": "wiki", "task": "look", "context": None},
        TriggerKind.GROUP_DIRECT, "invalid_arguments",
    ),
    ({"pack": "missing", "task": "look"}, TriggerKind.PRIVATE_DIRECT, "unknown_pack"),
    ({"pack": "off", "task": "look"}, TriggerKind.GROUP_DIRECT, "pack_disabled"),
    ({"pack": "offline", "task": "look"}, TriggerKind.SCHEDULED_LLM, "passive_forbidden"),
    ({"pack": "wiki", "task": "look"}, TriggerKind.GROUP_PASSIVE, "passive_forbidden"),
    ({"pack": "wiki", "task": "look"}, TriggerKind.BOREDOM, "passive_forbidden"),
])
async def test_tool_argument_and_entry_errors(service, context, args, kind, code):
    context.trigger_kind = kind
    context.surface_plan = _frozen_surface(service)
    output = await service._tool_use_capability(args, context)
    assert output.is_error
    assert f"错误码: {code}" in output.content
    assert not output.images


async def test_registry_reports_malformed_arguments(service, context):
    result = await service.tool_registry.execute(LLMToolCall("1", "use_capability", "{"), context)
    assert result.is_error and "invalid_arguments" in result.content


async def test_no_tools_after_permission_filter(service, context):
    service.config.tools.enabled_mode = "replace"
    service.config.tools.enabled = ["use_capability"]
    service.config = service.config
    context.surface_plan = _frozen_surface(service)
    output = await service._tool_use_capability({"pack": "wiki", "task": "look"}, context)
    assert output.is_error and "no_tools_available" in output.content


async def test_concurrency_admission_and_release_after_exception(service, context, monkeypatch):
    entered = asyncio.Event()
    release = asyncio.Event()
    settings = service.config.capability_packs
    settings.max_concurrent_per_scope = 1
    settings.max_concurrent_global = 1

    async def runner(**kwargs):
        assert len(kwargs["task"]) == 2000
        assert len(kwargs["context_note"]) == 4000
        entered.set()
        await release.wait()
        raise RuntimeError("test failure")

    monkeypatch.setattr("quickquip.llm.service_parts.tools.run_capability_pack", runner)
    arguments = {"pack": "wiki", "task": "a" * 2100, "context": "b" * 4100}
    context.surface_plan = _frozen_surface(service)
    first = asyncio.create_task(service._tool_use_capability(arguments, context))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        for chat_scope in ("1001", "private:1001"):
            other = ToolExecutionContext(1001, 1002, "", "openai-main", "gpt-test", chat_scope)
            other.surface_plan = context.surface_plan
            result = await asyncio.wait_for(service._tool_use_capability(arguments, other), 0.2)
            assert result.is_error and "状态: busy" in result.content
    finally:
        release.set()
        with pytest.raises(RuntimeError, match="test failure"):
            await first
    assert service._capability_pack_pool.try_acquire("1001", settings)
    service._capability_pack_pool.release("1001")
    settings.max_concurrent_global = 2
    pool = service._capability_pack_pool
    assert pool.try_acquire("1001", settings)
    assert not pool.try_acquire("1001", settings)
    assert pool.try_acquire("1002", settings)
    pool.release("1001")
    pool.release("1002")


@pytest.fixture
def run_setup(context):
    pack = CapabilityPackConfig("wiki", "只读查询", "wiki", ["read"])
    provider = ProviderConfig(
        "openai-main", "openai", "https://example.test", "TEST_KEY", "gpt-test", ["gpt-test"],
        max_output_tokens=256,
    )
    manager = MCPClientManager()
    tool = binding("mcp_wiki_read", "read")
    manager._bindings = {tool.alias: tool}
    config = LLMConfig(capability_packs=CapabilityPacksConfig(enabled=True, packs=[pack]))

    async def execute(alias, args, child):
        return LLMToolOutput("已取得第一条资料")

    manager.execute = execute
    return dict(config=config, pack=pack, provider=provider, model="gpt-test",
                mcp_manager=manager, bindings=[tool], parent_context=context,
                scope_key="1001", task="查询条目")


def patch_completions(monkeypatch, *completions):
    class Client:
        async def complete(self, request):
            requests.append(request)
            return await next(steps)(request)

    requests = []
    steps = iter(completions)
    monkeypatch.setattr(capability, "build_provider_client", lambda *args, **kw: Client())
    return requests


async def lookup(request):
    return LLMResponse("", request.model, [LLMToolCall("1", "mcp_wiki_read", "{}")],
                       input_tokens=90, output_tokens=10)


async def wait_forever(request):
    await asyncio.Future()


@pytest.mark.parametrize("status_code", [429, 503])
async def test_provider_retry_stays_within_one_logical_model_call(
    run_setup, monkeypatch, status_code,
):
    provider = run_setup["provider"]
    provider.stream_enabled = False
    provider.retry_max_attempts = 2
    provider.retry_base_delay = 0
    provider.retry_jitter = 0
    run_setup["config"].capability_packs.max_model_calls = 1
    attempts = []

    async def complete(client, request):
        attempts.append(request)
        if len(attempts) == 1:
            raise LLMProviderError("retryable test response", status_code=status_code)
        return LLMResponse("恢复完成", request.model, input_tokens=90, output_tokens=10)

    monkeypatch.setattr(OpenAIProviderClient, "_complete_non_stream", complete)
    result = await run_capability_pack(**run_setup)
    assert result.status == "completed"
    assert result.model_calls == 1
    assert len(attempts) == 2


@pytest.mark.parametrize(("limit", "code"), [
    ("models", "budget_exceeded"), ("tools", "budget_exceeded"),
    ("total", "budget_exceeded"), ("timeout", "timeout"), ("parent_deadline", "timeout"),
])
async def test_partial_preserves_completed_tool_result(run_setup, monkeypatch, limit, code):
    settings = run_setup["config"].capability_packs
    first = lookup
    second = lookup
    parent = None
    if limit == "models":
        settings.max_model_calls = 1
    elif limit == "tools":
        settings.max_tool_calls = 1
    elif limit == "total":
        settings.max_total_tokens = 2048

        async def expensive_lookup(request):
            return LLMResponse("", request.model, [LLMToolCall("1", "mcp_wiki_read", "{}")],
                               input_tokens=1950, output_tokens=80)

        first = expensive_lookup
    else:
        second = wait_forever
        if limit == "timeout":
            settings.timeout_seconds = 0.05
        else:
            parent = LoopBudget(4, 4, 4, monotonic() + 0.05)
    requests = patch_completions(monkeypatch, first, second)
    with loop_budget_scope(parent):
        result = await run_capability_pack(**run_setup)
    assert (result.status, result.error_code, result.tool_calls) == ("partial", code, 1)
    assert result.model_calls == len(requests)
    assert "已取得第一条资料" in result.report_text
    if limit == "tools":
        assert "额度已用尽" in requests[1].messages[-1].content


async def test_tool_budget_refuses_excess_batch_calls_and_keeps_report(run_setup, monkeypatch):
    run_setup["config"].capability_packs.max_tool_calls = 1
    long_report = "已核对的结论：" + ("干员档案与技能说明。" * 150)

    async def batch(request):
        response = await lookup(request)
        response.tool_calls.append(LLMToolCall("2", "mcp_wiki_read", "{}"))
        return response

    async def conclude(request):
        assert request.messages[-1].is_tool_error
        assert "额度已用尽" in request.messages[-1].content
        return LLMResponse(long_report, request.model, output_tokens=1200)

    patch_completions(monkeypatch, batch, conclude)
    result = await run_capability_pack(**run_setup)
    assert result.status == "partial"
    assert result.error_code == "budget_exceeded"
    assert result.tool_calls == 1
    assert result.report_text == long_report


@pytest.mark.parametrize("provider_cap", [False, True])
async def test_input_budget_rejects_before_dispatch(run_setup, monkeypatch, provider_cap):
    if provider_cap:
        run_setup["provider"].request_input_token_budget = 1024
    else:
        run_setup["config"].capability_packs.max_input_tokens = 1024
    run_setup["task"] = "查询" * 1200
    requests = patch_completions(monkeypatch)
    result = await run_capability_pack(**run_setup)
    assert result.status == "failed"
    assert result.error_code == "budget_exceeded"
    assert result.model_calls == 0
    assert requests == []


async def test_filtered_mcp_results_cannot_be_used_as_fallback_evidence(
    tmp_path, run_setup, monkeypatch,
):
    words = tmp_path / "test_words.toml"
    words.write_text('[block.fixture]\nwords = ["unsupported-fixture-content"]\n', encoding="utf-8")
    filter_ = SensitiveFilter.from_toml(words)
    monkeypatch.setattr("quickquip.llm.tool_result_pipeline._get_sensitive_filter", lambda: filter_)

    async def execute(alias, args, child):
        return LLMToolOutput("unsupported-fixture-content", [LLMInlineImage(b"img", "image/png")])

    run_setup["mcp_manager"].execute = execute
    run_setup["config"].capability_packs.max_model_calls = 1
    patch_completions(monkeypatch, lookup)
    result = await run_capability_pack(**run_setup)
    assert (result.status, result.error_code, result.tool_calls) == ("failed", "budget_exceeded", 1)
    assert not result.images
    assert "unsupported-fixture-content" not in result.report_text


async def test_parent_session_watchdog_cancels_pending_provider(run_setup, monkeypatch):
    invalidated = asyncio.Event()
    provider_cancelled = asyncio.Event()

    async def response(request):
        invalidated.set()
        try:
            await asyncio.Future()
        finally:
            provider_cancelled.set()

    def check():
        if invalidated.is_set():
            raise SessionInvalidated("test")

    run_setup["parent_context"].parent_cancel_check = check
    patch_completions(monkeypatch, response)
    result = await asyncio.wait_for(run_capability_pack(**run_setup), timeout=2)
    assert (result.status, result.error_code) == ("cancelled", "cancelled")
    assert provider_cancelled.is_set()


@pytest.mark.parametrize("child_vision", [True, False])
async def test_evidence_isolation_usage_and_trace(run_setup, monkeypatch, child_vision):
    images = [LLMInlineImage(bytes([i]), "image/png", str(i)) for i in range(3)]
    attribution = []
    configuration = run_setup["config"].capability_packs
    configuration.report_max_tokens = 128
    request_context = run_setup["parent_context"]
    if not child_vision:
        run_setup["provider"].non_vision_models = [run_setup["model"]]

    async def execute(alias, args, child):
        assert child is not request_context
        child.outbound_images.append(images[2])
        return LLMToolOutput("工具资料", images)

    async def conclude(request):
        assert bool(request.messages[-1].inline_images) is child_vision
        attribution.append((usage._USAGE_SCOPE.get(), trace._AGENT_LOOP_TRACE.get()))
        return LLMResponse("图文证据" * 1000, request.model, input_tokens=100, output_tokens=40)

    run_setup["mcp_manager"].execute = execute
    patch_completions(monkeypatch, lookup, conclude)
    with trace.agent_loop_trace_boundary() as parent_trace:
        with usage.usage_scope("chat", run_id="run-42"):
            result = await run_capability_pack(**run_setup)
            assert trace.current_agent_loop_id() == parent_trace.loop_id
            assert usage._USAGE_SCOPE.get().feature == "chat"
    assert result.status == "completed"
    assert result.images == images[:2] and request_context.outbound_images == []
    assert result.total_tokens >= 240
    report = render_capability_result(result, configuration.report_max_tokens)
    assert report.startswith("[能力包: wiki | 状态: completed | 工具调用: 1]")
    assert estimate_tokens(report) <= configuration.report_max_tokens
    sub_usage, sub_trace = attribution[0]
    assert sub_usage == usage.UsageScope("capability_pack:wiki", "1001", "default", "run-42")
    assert sub_trace.parent_loop_id == parent_trace.loop_id
    assert sub_trace.loop_id != parent_trace.loop_id


def test_chinese_report_clipping_uses_estimated_tokens_including_header():
    text = "证" * 2000
    result = CapabilityPackResult("wiki", "completed", report_text=text)
    report = render_capability_result(result, 2000)
    assert report.endswith(text)

    result.report_text *= 2
    clipped = render_capability_result(result, 2000)
    assert clipped.startswith(report)
    assert estimate_tokens(clipped) <= 2000 < estimate_tokens(clipped + "证")


async def test_service_preprocesses_images_for_text_only_pack_and_returns_raw_evidence(
    service, context, monkeypatch,
):
    images = [LLMInlineImage(bytes([i]), "image/png", f"portrait-{i}") for i in range(3)]
    service.config.providers[context.provider_id].non_vision_models = [context.model]

    class PortraitPreprocessor(ImagePreprocessor):
        async def describe_inline_images(self, inline_images, *, session=None, epoch_id=None):
            assert inline_images == images
            assert session is not None and epoch_id is not None
            return [
                ImageDescription(image.source_label, "画面描述：蓝色披肩", True)
                for image in inline_images
            ]

    async def execute(alias, args, child):
        return LLMToolOutput("立绘资料", images)

    async def conclude(request):
        evidence = request.messages[-1]
        assert "画面描述：蓝色披肩" in evidence.content
        assert evidence.inline_images == []
        return LLMResponse("立绘中有蓝色披肩", request.model, output_tokens=15)

    service.image_preprocessor = PortraitPreprocessor()
    monkeypatch.setattr(service.mcp_manager, "execute", execute)
    patch_completions(monkeypatch, lookup, conclude)
    context.surface_plan = _frozen_surface(service)
    output = await service._tool_use_capability({"pack": "wiki", "task": "查询立绘"}, context)
    assert not output.is_error
    assert "立绘中有蓝色披肩" in output.content
    assert output.images == images[:2]
    assert context.outbound_images == []


@pytest.mark.parametrize("persona_version", [1, 3])
def test_catalog_order_and_default_omission(service, persona_version):
    settings = service.config.capability_packs
    persona = PersonaConfig("default", "默认", "测试人格", extras={
        "schema_version": persona_version, "identity": {"name": "测试人格"},
    })
    args = dict(persona=persona, group_id=1001,
                tool_specs=[USE_CAPABILITY_SPEC], search_tool_name="search_web")
    from quickquip.llm.surface_plan import render_capability_catalog

    def prompt():
        catalog = render_capability_catalog(_frozen_surface(service).capability_catalog_packs)
        return build_system_prompt(**args, capability_catalog_block=catalog)

    first = prompt()
    settings.packs.reverse()
    assert prompt() == first
    assert "<capability_catalog>\n- wiki（2 个只读工具）：百科查询\n</capability_catalog>" in first
    assert "- off（" not in first
    assert "- offline（" not in first
    if persona_version == 3:
        host_contract = first.split("<host_contract>")[1].split("</host_contract>")[0]
        assert "<capability_catalog>" in host_contract
    assert "enum" not in json.dumps(USE_CAPABILITY_SPEC.input_schema)
    settings.enabled = False
    assert prompt() == build_system_prompt(**args)
    assert "invalid_arguments" in render_capability_result(
        CapabilityPackResult("wiki", "failed", "invalid_arguments"), 128,
    )


def test_sop_snapshot_diagnostics_and_sensitive_filter(tmp_path, monkeypatch):
    from quickquip.common.sensitive_filter import SensitiveFilter
    from quickquip.llm.skills import scan_skills
    from quickquip.llm.surface_plan import text_digest
    from tests.unit.llm.skills.conftest import write_skill

    root = tmp_path / "skills"
    write_skill(root, "guide", body="approved example softenme")
    write_skill(root, "blocked", body="blockme")
    write_skill(root, "pruned", body="unreachable guide")
    words = tmp_path / "words.toml"
    words.write_text(
        '[block.test]\nwords = ["blockme"]\n[soft.test]\nwords = ["softenme"]\n', encoding="utf-8",
    )
    sensitive = SensitiveFilter()
    sensitive.load_toml(words)
    monkeypatch.setattr(capability, "get_filter", lambda: sensitive)
    skills = {skill.name: skill for skill in scan_skills(root)}
    pack = CapabilityPackConfig(
        "wiki", "", "wiki", ["read"], instructions="softenme before execution",
        skills=["guide", "blocked", "pruned", "missing"],
    )
    catalog = {name: skills[name] for name in ("guide", "blocked")}
    instructions, sops, warnings = capability.snapshot_pack_text(
        pack, catalog, frozenset(skills), frozenset(), skills_enabled=True,
    )
    assert "before execution" in instructions and "softenme" not in instructions
    assert warnings == (
        "skill_sensitive_blocked:blocked", "skill_catalog_pruned:pruned",
        "skill_not_installed:missing",
    )
    assert len(sops) == 1 and sops[0].name == "guide"
    sop = sops[0]
    assert sop.body_sha256 == skills["guide"].body_sha256
    assert sop.injected_sha256 == text_digest(sop.rendered_block)
    assert "softenme" not in sop.rendered_block and '<skill_sop name="guide"' in sop.rendered_block

    pack.instructions = "blockme"
    instructions, sops, warnings = capability.snapshot_pack_text(
        pack, catalog, frozenset(skills), frozenset(), skills_enabled=False,
    )
    assert instructions == "" and not sops
    assert warnings == ("instructions_sensitive_blocked:wiki",)


async def test_sop_respects_actual_small_model_budget_with_large_pack_limit(run_setup, monkeypatch):
    from quickquip.llm.request_budget import estimate_request_tokens
    from quickquip.llm.surface_plan import PackSurfaceSnapshot, SkillSOPSnapshot, text_digest

    provider = run_setup["provider"]
    provider.request_input_token_budget = 3300
    run_setup["config"].capability_packs.max_input_tokens = 32_000
    run_setup["context_note"] = "查询背景" * 70
    body = "仅查目录，引用条目编号。" * 2000
    block = f'<skill_sop name="guide" sha256="{text_digest(body)[:12]}">\n{body}\n</skill_sop>'
    skill = SkillSOPSnapshot("guide", text_digest(body), text_digest(block), block)
    run_setup["pack_snapshot"] = PackSurfaceSnapshot(
        "wiki", "wiki", "", "保留查询来源。", (skill,), (), False,
    )

    async def finish(request):
        return LLMResponse("已找到目录", request.model, output_tokens=10)

    requests = patch_completions(monkeypatch, finish)
    result = await run_capability_pack(**run_setup)
    assert result.status == "completed"
    assert len(requests) == 1
    first = requests[0]
    assert "保留查询来源" in first.system_prompt
    assert "<skill_sop" in first.system_prompt and "</skill_sop>" in first.system_prompt
    assert body not in first.system_prompt
    assert estimate_request_tokens(first) <= 3300 - 2048


@pytest.mark.parametrize("shared_sequence", [False, True])
async def test_relay_gap_retries_failure_then_executes_verified_tool_once(
    run_setup, monkeypatch, shared_sequence,
):
    from quickquip.llm.provider.openai_responses.client import OpenAIResponsesProviderClient

    provider = run_setup["provider"]
    provider.protocol = "openai_responses"
    provider.responses_profile = "codex-relay-hosted-tools"
    provider.stream_enabled = True
    provider.retry_max_attempts = 2
    provider.retry_base_delay = provider.retry_jitter = 0
    monkeypatch.setenv("TEST_KEY", "test")
    message = {"id": "msg", "type": "message", "role": "assistant", "phase": "commentary",
               "content": [{"type": "output_text", "text": "查询"}]}
    call = {"type": "function_call", "call_id": "call_read", "name": "mcp_wiki_read",
            "arguments": "{}"}
    failure = [{"type": "response.in_progress", "sequence_number": i} for i in range(8)]
    failure.append({"type": "response.failed", "sequence_number": 9,
                    "response": {"error": {"code": "server_error", "message": "busy"}}})
    tool_round = [
        {"type": "response.created", "sequence_number": 0},
        {"type": "response.in_progress", "sequence_number": 1},
        {"type": "response.output_item.added", "sequence_number": 2},
        {"type": "response.content_part.added", "sequence_number": 3},
        {"type": "response.output_text.delta", "sequence_number": 5, "delta": "查询"},
        {"type": "response.output_item.done", "sequence_number": 6, "output_index": 0,
         "item": message},
        {"type": "response.function_call_arguments.delta", "sequence_number": 9,
         "output_index": 1, "delta": "{}"},
        {"type": "response.output_item.done", "sequence_number": 10, "output_index": 1,
         "item": call},
        {"type": "response.completed", "sequence_number": 11,
         "response": {"status": "completed", "output": [message, call]}},
    ]
    final = [{"type": "response.completed", "sequence_number": 0,
              "response": {"status": "completed", "output": [
                  {"type": "message", "role": "assistant",
                   "content": [{"type": "output_text", "text": "资料已取得"}]},
              ]}}]
    if shared_sequence:
        part = {"item_id": "msg", "output_index": 0, "content_index": 0}
        tool_round[4].update(part)
        tool_round.insert(5, {"type": "response.output_text.done", "sequence_number": 5,
                              "text": "查询", **part})
    streams = iter([failure, tool_round, final])
    requests = []

    async def post(client, url, headers, payload):
        requests.append(payload)
        return next(streams), url

    monkeypatch.setattr(OpenAIResponsesProviderClient, "_post_stream_sse_candidate", post)
    result = await run_capability_pack(**run_setup)
    assert result.status == "completed"
    assert result.model_calls == 2 and result.tool_calls == 1
    assert len(requests) == 3
    outputs = [i for i in requests[-1]["input"] if i.get("type") == "function_call_output"]
    assert len(outputs) == 1 and "已取得第一条资料" in outputs[0]["output"]


async def test_passive_turn_envelope_forbids_use_capability_without_breaking_prefix(
    service, monkeypatch,
):
    from unittest.mock import AsyncMock

    captured: list = []

    class _CaptureClient:
        async def complete(self, request):
            captured.append(request)
            return LLMResponse(text="收到", model=request.model)

    monkeypatch.setattr(
        "quickquip.llm.service.build_provider_client",
        lambda _provider: _CaptureClient(),
    )
    monkeypatch.setattr(service, "ensure_mcp_ready", AsyncMock())

    async def _run(trigger_kind: TriggerKind):
        captured.clear()
        result = await service.generate_reply(
            group_id=1001,
            user_id=1002,
            prompt="查一下这个设定",
            sender_name="测试",
            trigger_kind=trigger_kind,
        )
        assert result["reply"] == "收到"
        assert len(captured) == 1
        return captured[0]

    # 1. Explicit group turn: no passive restriction in turn envelope.
    direct_req = await _run(TriggerKind.GROUP_DIRECT)
    assert USE_CAPABILITY_SPEC.name in [t.name for t in direct_req.tools]
    assert "不可调用 use_capability" not in direct_req.messages[-1].content

    # 2. Passive group turn & boredom turn with allow_passive=False:
    #    turn envelope includes prohibition, while static system_prompt & tools stay byte-identical.
    for kind in (TriggerKind.GROUP_PASSIVE, TriggerKind.BOREDOM):
        passive_req = await _run(kind)
        assert "不可调用 use_capability" in passive_req.messages[-1].content
        assert passive_req.system_prompt == direct_req.system_prompt
        assert [t.name for t in passive_req.tools] == [t.name for t in direct_req.tools]

    # 3. allow_passive=True disables the prohibition hint.
    service.config.capability_packs.allow_passive = True
    service.config = service.config
    allowed_req = await _run(TriggerKind.GROUP_PASSIVE)
    assert "不可调用 use_capability" not in allowed_req.messages[-1].content

    # 4. No capability packs exposed on surface -> no prohibition hint on passive turns.
    service.config.capability_packs.allow_passive = False
    service.config.capability_packs.enabled = False
    service.config = service.config
    no_pack_req = await _run(TriggerKind.GROUP_PASSIVE)
    assert "不可调用 use_capability" not in no_pack_req.messages[-1].content


def test_turn_request_assembler_retains_passive_hint_across_budget_reassembly(service):
    from datetime import datetime
    from types import SimpleNamespace
    from zoneinfo import ZoneInfo

    from quickquip.llm.epoch import EpochKey, EpochParams, EpochRead
    from quickquip.llm.prompting import build_turn_envelope_segments
    from quickquip.llm.reply_chain import TurnRequestAssembler
    from quickquip.llm.session import create_session_identity

    frozen_now = datetime(2026, 12, 23, 19, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
    vocab_stub = SimpleNamespace(find_matches=lambda _p: [], find_glossary=lambda _p: [])
    provider = service.config.providers["openai-main"]
    assembler = TurnRequestAssembler(
        load_history=lambda **_kw: ([], [], None, {}),
        collect_mention_profiles=lambda **_kw: [],
        build_turn_envelope=lambda _gid, chat_type, prompt, memories, **kw: (
            build_turn_envelope_segments(
                now=frozen_now,
                prompt=prompt,
                memories=memories,
                vocab=vocab_stub,
                chat_type=chat_type,
                **kw,
            )
        ),
        build_messages=service._build_messages,
        chat_id=1001,
        chat_type="group",
        scope_key="1001",
        session=create_session_identity(),
        get_epoch_id=lambda: "epoch-1",
        settings=SimpleNamespace(model="gpt-test", reasoning_effort=None),
        sensitive=SensitiveFilter(),
        user_id=1002,
        sender_name="测试",
        message_id="m1",
        quoted_sender_name="",
        quoted_user_id="",
        epoch_key=EpochKey("1001", provider.id, "gpt-test"),
        epoch_params=EpochParams(),
        provider=provider,
        scene_patch_snapshot=None,
        epoch_read=EpochRead(
            watermark=0,
            floor_seq=0,
            epoch_id="epoch-1",
            history=None,
            shared_history=None,
            shared_epoch_id="epoch-1",
        ),
        check_session=lambda: None,
        get_moderation_cutoff=lambda: None,
        mentioned_qq_ids=None,
        analysis_prompt="hello",
        trimmed_prompt="hello",
        quoted_prompt="",
        memories=[{"content": "旧记忆"}],
        effective_image_urls=[],
        recent_images_source=None,
        recent_image_snapshot=None,
        request_quoted_image_urls=[],
        request_forward_image_urls=[],
        quoted_is_bot_self=False,
        forward_text="",
        image_descriptions=[],
        include_recent_images=False,
        is_non_vision=False,
        surface_plan=_frozen_surface(service),
        system_prompt="sys",
        passive_capability_forbidden=True,
    )
    req1 = assembler.assemble()
    assert "不可调用 use_capability" in req1.messages[-1].content
    # Simulate budget degradation shedding memories and re-assembling.
    assembler.memories = []
    req2 = assembler.assemble()
    assert "不可调用 use_capability" in req2.messages[-1].content
