"""Run the service and real wire adapters against in-process MCP and provider fixtures."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import time

import pytest
from PIL import Image

from quickquip.llm.config_document import empty_document, validate_document
from quickquip.llm.config_runtime import ConfigRuntimeWorker
from quickquip.llm.config_service import ConfigService
from quickquip.llm.config_store import dumps
from quickquip.llm.mcp.types import _format_tool_result
from quickquip.llm.provider.base import BaseProviderClient
from quickquip.llm.service import LLMService
from quickquip.llm.token_estimate import estimate_tokens

from tests.fixtures.configs import write_llm_config_bundle


TOOL_NAMES = ["find_entry", "read_entry", "get_portrait", *[f"lookup_{i:02}" for i in range(23)]]
ALIASES = {name: f"mcp_archive_{name}" for name in TOOL_NAMES}
SCHEMA = {
    "type": "object",
    "properties": {"entry": {"type": "string", "description": "Archive entry name"}},
    "required": ["entry"],
}
ARGUMENTS = {"entry": "示例馆员"}


def wire_response(protocol, number, *, name=None, arguments=None, text=""):
    call_id = f"call_{number}"
    arguments = arguments or {}
    if protocol == "openai":
        message = {"role": "assistant", "content": text}
        if name:
            message["tool_calls"] = [{
                "id": call_id, "type": "function",
                "function": {"name": name, "arguments": json.dumps(arguments)},
            }]
        return {
            "choices": [{"message": message, "finish_reason": "tool_calls" if name else "stop"}],
            "usage": {"prompt_tokens": 110, "completion_tokens": 25},
        }
    if protocol == "claude":
        block = (
            {"type": "tool_use", "id": call_id, "name": name, "input": arguments}
            if name else {"type": "text", "text": text}
        )
        return {
            "content": [block], "stop_reason": "tool_use" if name else "end_turn",
            "usage": {"input_tokens": 110, "output_tokens": 25},
        }
    if protocol == "gemini":
        part = (
            {"functionCall": {"id": call_id, "name": name, "args": arguments}}
            if name else {"text": text}
        )
        return {
            "candidates": [{"content": {"role": "model", "parts": [part]}, "finishReason": "STOP"}],
            "usageMetadata": {"promptTokenCount": 110, "candidatesTokenCount": 25},
        }
    if name:
        output = {
            "id": f"fc_{number}", "type": "function_call", "status": "completed",
            "call_id": call_id, "name": name, "arguments": json.dumps(arguments),
        }
    else:
        output = {
            "id": f"msg_{number}", "type": "message", "role": "assistant", "status": "completed",
            "content": [{"type": "output_text", "text": text, "annotations": []}],
        }
    return {
        "status": "completed", "output": [output],
        "usage": {"input_tokens": 110, "output_tokens": 25},
    }


def wire_tools(protocol, payload):
    tools = payload["tools"]
    if protocol == "openai":
        return {tool["function"]["name"]: tool["function"]["parameters"] for tool in tools}
    if protocol == "claude":
        return {tool["name"]: tool["input_schema"] for tool in tools if "input_schema" in tool}
    if protocol == "gemini":
        return {
            entry["name"]: entry.get("parametersJsonSchema", entry.get("parameters"))
            for tool in tools for entry in tool.get("functionDeclarations", ())
        }
    return {tool["name"]: tool["parameters"] for tool in tools if tool["type"] == "function"}


def serialized(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


class ArchiveMcp:
    def __init__(self):
        self.calls = []
        self.closed = asyncio.Event()
        image = io.BytesIO()
        Image.new("RGB", (16, 16), (20, 90, 100)).save(image, format="PNG")
        self.portrait = base64.b64encode(image.getvalue()).decode("ascii")

    async def call_tool(self, name, arguments):
        assert not self.closed.is_set()
        assert arguments == ARGUMENTS
        self.calls.append(name)
        content = [{"type": "text", "text": f"馆藏证据 {name}"}]
        if name == "get_portrait":
            content.extend(
                {"type": "image", "mimeType": "image/png", "data": self.portrait} for _ in range(3)
            )
        return _format_tool_result({"content": content})

    async def aclose(self):
        self.closed.set()


@pytest.fixture
async def archive_service(tmp_path, monkeypatch):
    services = []
    monkeypatch.setenv("CAPABILITY_TEST_KEY", "test-key")

    async def build(
        protocol, *, parent_vision=True, search=True, responses_profile="codex-relay-hosted-tools",
        **overrides,
    ):
        paths = write_llm_config_bundle(tmp_path)
        doc = empty_document()
        settings = doc["settings"]
        settings["runtime"].update(
            enabled=True, tool_calling_enabled=True, default_provider="main",
        )
        from quickquip.llm.skills import catalog as skill_catalog
        from tests.unit.llm.skills.conftest import write_skill

        skills_dir = tmp_path / "skills"
        monkeypatch.setattr(skill_catalog, "SKILLS_DIR", skills_dir)
        write_skill(skills_dir, "archive-guide", body="引用馆藏指南正文。")
        settings["skills"]["catalog_dir"] = "skills"
        settings["mcp"] = {
            "enabled": True,
            "servers": [{"id": "archive", "command": "archive-mcp"}],
        }
        settings["capability_packs"] = {
            "enabled": True,
            "provider_id": "lookup",
            "report_max_tokens": 256,
            "packs": [{
                "id": "archive", "description": "查询馆藏条目和立绘",
                "mcp_server_id": "archive", "allowed_tools": TOOL_NAMES,
            }],
            **overrides,
        }
        for ident in ("main", "lookup"):
            params = {"max_output_tokens": 512, "stream_enabled": False}
            if ident == "main" and search:
                params["builtin_search"] = True
                if protocol == "claude":
                    params["prompt_caching"] = True
            if protocol == "openai_responses":
                params["responses_profile"] = (
                    responses_profile if ident == "main" else "openai-public"
                )
            doc["providers"].append({
                "id": ident, "protocol": protocol, "base_url": f"https://{ident}.example.test/v1",
                "api_key_env": "CAPABILITY_TEST_KEY", "default_model": f"{ident}-model",
                "parameters": params,
                "models": [{"model": f"{ident}-model", "vision": ident != "main" or parent_vision}],
            })
        config_service = ConfigService(
            paths["config_path"], config_dir=tmp_path / "config",
            runtime_path=tmp_path / "archive-runtime.db",
        )
        doc = validate_document(doc, config_dir=config_service.config_dir)
        config_service.store.create(doc)
        config_service.execution.create(1, dumps(doc), time.time())
        service = LLMService(**paths, config_service=config_service)
        services.append(service)
        manager = service.mcp_manager
        archive = ArchiveMcp()

        async def sync(config, *, force_pull=False):
            bindings = manager._build_bindings(config.servers[0], [
                {"name": name, "description": f"Read archive via {name}", "inputSchema": SCHEMA}
                for name in reversed(TOOL_NAMES)
            ])
            manager._bindings = {binding.alias: binding for binding in bindings}
            manager._clients = {"archive": archive}
            return bindings

        monkeypatch.setattr(manager, "sync", sync)
        await service.startup()
        return service, archive

    yield build
    for service in services:
        await service.shutdown()


async def chat(service):
    return await service.generate_reply(
        group_id=1051, user_id=1052, sender_name="测试", prompt="查询示例馆员的条目和立绘",
        recent_messages=[],
    )


def delegate(protocol, pack="archive"):
    return wire_response(protocol, 1, name="use_capability",
                         arguments={"pack": pack, "task": "查询示例馆员条目和立绘"})


@pytest.mark.parametrize(("protocol", "parent_vision"), [
    ("openai", True), ("claude", True), ("gemini", True), ("openai_responses", True),
    ("openai", False),
])
async def test_26_tool_pack_has_stable_main_wire_schema_and_model_evidence(
    protocol, parent_vision, archive_service, monkeypatch,
):
    service, archive = await archive_service(protocol, parent_vision=parent_vision)
    main_requests = []
    sub_requests = []
    guard = []
    long_report = "查到示例馆员的立绘和条目。 " * 100

    async def post(client, url, headers, payload):
        if client.config.id == "main":
            wire = client._prepare_http_attempt(url, headers, payload, stream=False)
            main_requests.append(wire.payload)
            if len(main_requests) == 1:
                return delegate(protocol), url
            return wire_response(protocol, 2, text="查到了馆员的条目和立绘"), url
        sub_requests.append(payload)
        step = len(sub_requests)
        if step <= 3:
            return wire_response(
                protocol, step + 2, name=ALIASES[TOOL_NAMES[step - 1]], arguments=ARGUMENTS,
            ), url
        return wire_response(protocol, 6, text=long_report), url

    from quickquip.llm.tool_result_pipeline import ToolResultPipeline

    process_result = ToolResultPipeline.process_result

    async def observe_pipeline(pipeline, call, result):
        processed = await process_result(pipeline, call, result)
        if call.name == "use_capability":
            guard.append(processed)
        return processed

    monkeypatch.setattr(BaseProviderClient, "_post_json_candidate", post)
    monkeypatch.setattr(ToolResultPipeline, "process_result", observe_pipeline)
    result = await chat(service)

    assert result["reply"] == "查到了馆员的条目和立绘"
    assert result["images"] == []
    assert archive.calls == TOOL_NAMES[:3]
    assert len(main_requests) == 2
    assert "<capability_catalog>" in serialized(main_requests[0])
    assert "archive（26 个只读工具）" in serialized(main_requests[0])
    from quickquip.llm.config_document import resolve_model_provider
    from quickquip.llm.surface_plan import measure_protocol_tools

    main_specs = wire_tools(protocol, main_requests[0])
    provider = resolve_model_provider(service.config, "main", "main-model")
    plan = service.compile_surface_plan(provider, model="main-model", record=False)
    measurement = measure_protocol_tools(plan.tool_specs, provider, plan.search_mode)
    assert main_requests[0]["tools"] == json.loads(measurement.wire_json)
    assert main_specs.keys() == plan.tool_names
    assert main_specs["activate_skill"]["properties"]["name"]["enum"] == ["archive-guide"]
    if protocol in ("claude", "gemini", "openai_responses"):
        assert measurement.hosted_tool_count >= 1
    assert "use_capability" in main_specs
    assert {"tool_search", "tool_list"}.isdisjoint(main_specs)
    assert set(ALIASES.values()).isdisjoint(main_specs)
    assert serialized(main_requests[0]["tools"]) == serialized(main_requests[1]["tools"])
    static_system = {
        "openai": lambda body: body["messages"][0],
        "claude": lambda body: body["system"],
        "gemini": lambda body: body["systemInstruction"],
        "openai_responses": lambda body: body["instructions"],
    }[protocol]
    assert serialized(static_system(main_requests[0])) == serialized(
        static_system(main_requests[1])
    )
    assert len(sub_requests) == 4
    for payload in sub_requests:
        specs = wire_tools(protocol, payload)
        assert list(specs) == sorted(ALIASES.values())
        assert all(schema == SCHEMA for schema in specs.values())
        if protocol == "openai_responses":
            assert all(spec["type"] == "function" for spec in payload["tools"])
    assert "馆藏证据 find_entry" in serialized(sub_requests[1])
    assert archive.portrait in serialized(sub_requests[3])
    assert len(guard) == 1 and len(guard[0].images) == (2 if parent_vision else 0)
    assert estimate_tokens(guard[0].content.split("\n工具返回了图片", 1)[0]) <= 256
    assert "[能力包: archive | 状态: completed | 工具调用: 3]" in serialized(main_requests[1])
    assert (archive.portrait in serialized(main_requests[1])) is parent_vision
    if not parent_vision:
        assert "当前模型无法直接读取图片" in serialized(main_requests[1])


@pytest.mark.parametrize(("scenario", "error", "status", "calls"), [
    ("unknown", "unknown_pack", "failed", []),
    ("model_budget", "budget_exceeded", "partial", ["find_entry"]),
    ("slow_channels", "timeout", "partial", ["find_entry"]),
])
async def test_main_receives_typed_failure_or_partial_report(
    scenario, error, status, calls, archive_service, monkeypatch,
):
    options = {}
    if scenario == "model_budget":
        options["max_model_calls"] = 1
    if scenario == "slow_channels":
        options["timeout_seconds"] = 1
    service, archive = await archive_service("openai", **options)
    parent_requests = []
    child_cancelled = asyncio.Event()

    async def post(client, url, headers, payload):
        if client.config.id == "main":
            parent_requests.append(payload)
            if len(parent_requests) == 1:
                return delegate("openai", "wrong" if scenario == "unknown" else "archive"), url
            return wire_response("openai", 2, text="已收到查询结果"), url
        if not archive.calls:
            return wire_response(
                "openai", 3, name=ALIASES["find_entry"], arguments=ARGUMENTS,
            ), url
        assert scenario == "slow_channels"
        try:
            await asyncio.Future()
        finally:
            child_cancelled.set()

    monkeypatch.setattr(BaseProviderClient, "_post_json_candidate", post)
    result = await chat(service)
    assert result["reply"] == "已收到查询结果"
    assert archive.calls == calls
    assert len(parent_requests) == 2
    report = serialized(parent_requests[1])
    assert f"错误码: {error}" in report
    assert f"状态: {status}" in report
    if calls:
        assert "馆藏证据 find_entry" in report
    if scenario == "slow_channels":
        assert child_cancelled.is_set()


@pytest.mark.parametrize("waiting", ["parent", "child"])
async def test_apply_revokes_bindings_while_model_waits(archive_service, monkeypatch, waiting):
    service, archive = await archive_service("openai")
    config_service = service.config_service
    worker = ConfigRuntimeWorker(config_service, service)
    paused, resume = asyncio.Event(), asyncio.Event()
    main_rounds = child_rounds = 0
    child_results = []

    async def post(client, url, headers, payload):
        nonlocal main_rounds, child_rounds
        if client.config.id == "main":
            main_rounds += 1
            if main_rounds == 1:
                if waiting == "parent":
                    paused.set()
                    await resume.wait()
                return delegate("openai"), url
            expected = "pack_disabled" if waiting == "parent" else "binding_revoked"
            assert expected in serialized(payload["messages"])
            return wire_response("openai", 2, text="权限已更新"), url
        child_rounds += 1
        if child_rounds == 1:
            paused.set()
            await resume.wait()
            return wire_response(
                "openai", 3, name=ALIASES["get_portrait"], arguments=ARGUMENTS,
            ), url
        child_results.extend(message["content"] for message in payload["messages"]
                             if message["role"] == "tool")
        return wire_response("openai", 4, text="无法读取立绘"), url

    monkeypatch.setattr(BaseProviderClient, "_post_json_candidate", post)
    work = asyncio.create_task(chat(service))
    try:
        await asyncio.wait_for(paused.wait(), 5)
        draft = config_service.read()
        settings = draft["document"]["settings"]
        if waiting == "parent":
            settings["capability_packs"]["enabled"] = False
        else:
            settings["capability_packs"]["packs"][0]["allowed_tools"] = ["find_entry"]
        saved = config_service.replace(draft["document"], draft["revision"])
        task = config_service.apply(saved["revision"], f"revoke-{waiting}")
        await worker.tick()
        assert config_service.tasks.get(task["id"])["status"] == "succeeded"
        assert service.config.revision == saved["revision"]
        assert not archive.closed.is_set()
    finally:
        resume.set()
        result = await asyncio.wait_for(work, 5)
    assert result["reply"] == "权限已更新"
    assert archive.calls == []
    if waiting == "child":
        assert any("binding_revoked" in content for content in child_results)
    else:
        assert child_rounds == 0


async def test_apply_replace_revokes_direct_mcp_while_parent_waits(archive_service, monkeypatch):
    service, archive = await archive_service("openai")
    config_service = service.config_service
    worker = ConfigRuntimeWorker(config_service, service)
    paused, resume = asyncio.Event(), asyncio.Event()
    requests = []

    async def post(client, url, headers, payload):
        requests.append(payload)
        if len(requests) == 1:
            assert ALIASES["find_entry"] in wire_tools("openai", payload)
            paused.set()
            await resume.wait()
            return wire_response("openai", 1, name=ALIASES["find_entry"], arguments=ARGUMENTS), url
        assert "binding_revoked" in serialized(payload["messages"])
        return wire_response("openai", 2, text="权限已更新"), url

    draft = config_service.read()
    draft["document"]["settings"]["capability_packs"]["packs"][0]["hide_from_main"] = False
    saved = config_service.replace(draft["document"], draft["revision"])
    task = config_service.apply(saved["revision"], "expose-direct")
    await worker.tick()
    assert config_service.tasks.get(task["id"])["status"] == "succeeded"

    monkeypatch.setattr(BaseProviderClient, "_post_json_candidate", post)
    work = asyncio.create_task(chat(service))
    try:
        await asyncio.wait_for(paused.wait(), 5)
        draft = config_service.read()
        draft["document"]["settings"]["tools"].update(
            enabled_mode="replace", enabled=["member_profile"],
        )
        saved = config_service.replace(draft["document"], draft["revision"])
        task = config_service.apply(saved["revision"], "revoke-direct")
        await worker.tick()
        assert config_service.tasks.get(task["id"])["status"] == "succeeded"
    finally:
        resume.set()
        result = await asyncio.wait_for(work, 5)
    assert result["reply"] == "权限已更新"
    assert archive.calls == []
    assert requests[0]["tools"] == requests[1]["tools"]


async def test_online_gate_rejects_known_mcp_overflow_before_publication(archive_service):
    service, _ = await archive_service("openai")
    config_service = service.config_service
    worker = ConfigRuntimeWorker(config_service, service)
    draft = config_service.read()
    draft["document"]["settings"]["capability_packs"]["enabled"] = False
    draft["document"]["settings"]["tools"]["max_main_tools"] = 20
    saved = config_service.replace(draft["document"], draft["revision"])
    task = config_service.apply(saved["revision"], "known-surface-overflow")
    await worker.tick()
    operation = config_service.tasks.get(task["id"])
    assert operation["status"] == "failed"
    assert operation["error"]["code"] == "surface_budget_exceeded"
    assert service.config.revision == config_service.read("published")["revision"] == 1


async def test_skill_activation_keeps_responses_namespace_and_static_surface(
    archive_service, monkeypatch,
):
    from quickquip.llm.config_document import resolve_model_provider
    from quickquip.llm.surface_plan import measure_protocol_tools

    protocol = "openai_responses"
    service, archive = await archive_service(
        protocol, responses_profile="codex-relay-standalone-search",
    )
    requests = []

    async def post(client, url, headers, payload):
        requests.append(client._prepare_http_attempt(url, headers, payload, stream=False).payload)
        if len(requests) == 1:
            return wire_response(
                protocol, 1, name="activate_skill", arguments={"name": "archive-guide"},
            ), url
        return wire_response(protocol, 2, text="已经阅读馆藏指南"), url

    monkeypatch.setattr(BaseProviderClient, "_post_json_candidate", post)
    assert (await chat(service))["reply"] == "已经阅读馆藏指南"
    assert len(requests) == 2 and not archive.calls
    first, second = requests
    assert serialized(first["tools"]) == serialized(second["tools"])
    assert first["instructions"].encode("utf-8") == second["instructions"].encode("utf-8")
    assert "引用馆藏指南正文" in serialized(second["input"])
    provider = resolve_model_provider(service.config, "main", "main-model")
    plan = service.compile_surface_plan(provider, model="main-model", record=False)
    expected = measure_protocol_tools(plan.tool_specs, provider, plan.search_mode)
    assert first["tools"] == json.loads(expected.wire_json)
    assert any(tool["type"] == "namespace" and tool["name"] == "web" for tool in first["tools"])
