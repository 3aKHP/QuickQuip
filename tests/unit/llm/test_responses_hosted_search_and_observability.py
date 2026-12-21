from __future__ import annotations

import asyncio
from dataclasses import replace
import json

import pytest

from quickquip.llm.agent_records import ResponseOwner
from quickquip.llm.config import (
    AutoSearchConfig,
    LLMConfig,
    ProviderConfig,
    RuntimeConfig,
    provider_builtin_search_active,
)
from quickquip.llm.config_document import (
    compile_document,
    validate_document,
)
from quickquip.llm.config_errors import ConfigError
from quickquip.llm.config_legacy import load_llm_config
from quickquip.llm.config_migration import migrate_legacy
from quickquip.llm.health import build_health_report
from quickquip.llm.history_projection import PATH_STRUCTURED, project_loops
from quickquip.llm.provider.base import (
    LLMProviderError,
    LLMRequest,
    LLMResponse,
    SessionIdentity,
)
from quickquip.llm.provider.openai_responses.client import OpenAIResponsesProviderClient
from quickquip.llm.search_observability import (
    ACTION_DETAIL_UNKNOWN,
    build_continuation_stage,
    finalize_filtered_telemetry,
    summarize_round_search_activity,
)
from quickquip.llm.search_policy import resolve_search_mode
from quickquip.llm.standalone_search import WebRun
from quickquip.llm.store_parts.agent_records import LoadedLoop, LoadedTurn
from quickquip.llm.surface_plan import admit_surface_plan, measure_surface_candidates
from quickquip.llm.tool_registry import ToolRegistry
from quickquip.llm.tools import LLMConversationMessage, LLMToolCall, LLMToolSpec


def _hosted_provider(**overrides) -> ProviderConfig:
    base = ProviderConfig(
        id="p1",
        protocol="openai_responses",
        base_url="https://relay.test/v1",
        api_key_env="TEST_API_KEY",
        default_model="gpt-6.3-astra",
        models=["gpt-6.3-astra"],
        responses_profile="codex-relay-hosted-tools",
    )
    return replace(base, **overrides)


def _minimal_doc(provider_overrides: dict | None = None) -> dict:
    provider = {
        "id": "p1",
        "protocol": "openai_responses",
        "base_url": "https://relay.test/v1",
        "api_key_env": "TEST_API_KEY",
        "default_model": "gpt-6.3-astra",
        "parameters": {"responses_profile": "codex-relay-hosted-tools"},
        "models": [{"model": "gpt-6.3-astra", "enabled": True, "vision": True, "parameters": {}}],
    }
    if provider_overrides:
        provider.update(provider_overrides)
    return {
        "format_version": 2,
        "providers": [provider],
        "settings": {"runtime": {"default_provider": "p1"}},
    }


def test_policy_matrix_for_responses_hosted_search():
    for profile in ("codex-relay-hosted-tools", "codex-relay-standalone-search"):
        for hosted_flag in (True, False):
            for tools_allowed in (True, False):
                for local_enabled in (True, False):
                    provider = _hosted_provider(
                        responses_profile=profile,
                        responses_hosted_search=hosted_flag,
                    )
                    mode = resolve_search_mode(
                        provider,
                        tools_allowed=tools_allowed,
                        local_search_enabled=local_enabled,
                    )
                    if profile == "codex-relay-standalone-search":
                        expected = "responses_standalone" if tools_allowed else "none"
                        assert provider_builtin_search_active(provider) is True
                    else:
                        assert provider_builtin_search_active(provider) is hosted_flag
                        expected = (
                            "responses_hosted" if (tools_allowed and hosted_flag) else "none"
                        )
                    assert mode == expected


@pytest.mark.parametrize("search", [False, True])
@pytest.mark.parametrize("image", [False, True])
def test_independent_hosted_tools(monkeypatch, search, image):
    monkeypatch.setenv("TEST_API_KEY", "sk-test")
    provider = _hosted_provider(responses_hosted_search=search, responses_image_generation=image)
    request = LLMRequest(
        model="gpt-6.3-astra",
        system_prompt="",
        messages=[LLMConversationMessage(role="user", content="画一只猫")],
        temperature=None,
        max_output_tokens=1024,
        allow_tool_calls=True,
        builtin_search=provider_builtin_search_active(provider),
        tools=[LLMToolSpec("mcp_tavily_search", "search", {"type": "object", "properties": {}})],
        session=SessionIdentity(
            id="00000000-0000-0000-0000-000000000001",
            created_at="2026-12-17T00:00:00Z",
        ),
    )
    client = OpenAIResponsesProviderClient(provider)
    _, _, payload = asyncio.run(client._build_request_parts(request))
    types = [tool["type"] for tool in payload["tools"]]
    assert types.count("web_search") == int(search)
    assert types.count("image_generation") == int(image)
    assert "function" in types
    assert ("web_search_call.action.sources" in payload["include"]) is search
    activity = summarize_round_search_activity(
        request=request, response=LLMResponse("ok", request.model), protocol=provider.protocol,
        responses_profile=provider.responses_profile, search_tool_name="search_web",
        responses_image_generation=image,
    )
    assert activity["declared"]["hosted_image_generation"] is image
    assert activity["declared"]["hosted_web_search"] is search
    if not image:
        provider.extra_body = {"tools": [*payload["tools"], {"type": "image_generation"}]}
        with pytest.raises(LLMProviderError, match="image_generation"):
            asyncio.run(client._build_request_parts(request))


@pytest.mark.parametrize("field", ["responses_hosted_search", "responses_image_generation"])
def test_config_document_and_legacy_validation_for_hosted_tools(tmp_path, field):
    # Default True is omitted on validation and compiles to True.
    validated = validate_document(
        _minimal_doc({field: True}), config_dir=tmp_path,
    )
    assert field not in validated["providers"][0]
    compiled = compile_document(validated, config_dir=tmp_path)
    assert getattr(compiled.providers["p1"], field) is True

    # Explicit False on openai_responses persists and compiles to False.
    validated_false = validate_document(
        _minimal_doc({field: False}), config_dir=tmp_path,
    )
    assert validated_false["providers"][0][field] is False
    compiled_false = compile_document(validated_false, config_dir=tmp_path)
    assert getattr(compiled_false.providers["p1"], field) is False

    # Explicit False on non-Responses protocol is rejected.
    with pytest.raises(ConfigError):
        validate_document(
            _minimal_doc({
                "protocol": "openai",
                "parameters": {},
                field: False,
            }),
            config_dir=tmp_path,
        )

    # Non-bool values are rejected.
    for bad in ("false", 0, None):
        with pytest.raises(ConfigError):
            validate_document(
                _minimal_doc({field: bad}), config_dir=tmp_path,
            )

    # Model-level override is rejected.
    doc_model_override = _minimal_doc()
    doc_model_override["providers"][0]["models"][0]["parameters"] = {
        field: False
    }
    with pytest.raises(ConfigError):
        validate_document(doc_model_override, config_dir=tmp_path)

    # Legacy TOML parse & migration round-trip.
    legacy_toml = f"""
[runtime]
default_provider = "p1"

[[providers]]
id = "p1"
protocol = "openai_responses"
base_url = "https://relay.test/v1"
api_key_env = "TEST_API_KEY"
default_model = "gpt-6.3-astra"
models = ["gpt-6.3-astra"]
responses_profile = "codex-relay-hosted-tools"
{field} = false
"""
    source = tmp_path / "llm.toml"
    source.write_text(legacy_toml, encoding="utf-8")
    parsed = load_llm_config(source)
    assert getattr(parsed.providers["p1"], field) is False
    migrated, report = migrate_legacy(source)
    assert migrated["providers"][0][field] is False
    hosted_warnings = [
        w for w in report["warnings"] if field in w.get("field_path", "")
    ]
    assert not hosted_warnings


def test_surface_plan_and_health_reflect_hosted_search_disabled(monkeypatch, tmp_path):
    from quickquip.llm.settings import ResolvedGroupSettings

    monkeypatch.delenv("SEARXNG_BASE_URL", raising=False)
    p_on = _hosted_provider(responses_hosted_search=True)
    p_off = _hosted_provider(responses_hosted_search=False)

    cfg_on = LLMConfig(
        providers={"p1": p_on},
        runtime=RuntimeConfig(default_provider="p1", tool_calling_enabled=True),
        auto_search=AutoSearchConfig(enabled=True),
    )
    cfg_off = LLMConfig(
        providers={"p1": p_off},
        runtime=RuntimeConfig(default_provider="p1", tool_calling_enabled=True),
        auto_search=AutoSearchConfig(enabled=True),
    )

    plan_on = admit_surface_plan(measure_surface_candidates(cfg_on, ToolRegistry(), p_on))
    plan_off = admit_surface_plan(measure_surface_candidates(cfg_off, ToolRegistry(), p_off))
    assert plan_on.search_mode == "responses_hosted"
    assert plan_on.builtin_search_active is True
    assert plan_off.search_mode == "none"
    assert plan_off.builtin_search_active is False
    assert plan_on.fingerprint != plan_off.fingerprint

    settings = ResolvedGroupSettings(
        enabled=True,
        memory_enabled=False,
        auto_memory_enabled=False,
        provider_id="p1",
        model="gpt-6.3-astra",
        persona_id="default",
        trigger_prefix="",
        allow_prefix=True,
        allow_at=True,
    )
    report = asyncio.run(
        build_health_report(
            config=cfg_off,
            settings=settings,
            scope_key="group:1",
            chat_type="group",
            db_path=tmp_path / "llm.db",
            vocab_path=tmp_path / "vocab.toml",
            identity_path=tmp_path / "identities.toml",
            tool_names=[],
            mcp_status_summary="未启用",
            mcp_enabled=False,
            mcp_tool_count=0,
            recent_buffer_bound=False,
            stats_bound=False,
            rule_switch_bound=False,
            include_generation=False,
            image_preprocessor_bound=False,
            probe_provider=False,
        )
    )
    search_item = next(item for item in report.items if item.name == "search")
    assert search_item.status == "ok"
    assert search_item.details["mode"] == "none"
    assert search_item.details["hosted_search_disabled"] is True
    assert "显式关闭" in search_item.summary


def test_history_projection_falls_back_safely_when_hosted_search_disabled():
    owner = ResponseOwner(
        provider_id="p1",
        protocol="openai_responses",
        wire_model="gpt-6.3-astra",
        display_model="gpt-6.3-astra",
        endpoint_fingerprint="ef-1",
        profile_fingerprint="pf-1",
    )
    owner_dict = {
        "provider_id": owner.provider_id,
        "protocol": owner.protocol,
        "wire_model": owner.wire_model,
        "display_model": owner.display_model,
        "endpoint_fingerprint": owner.endpoint_fingerprint,
        "profile_fingerprint": owner.profile_fingerprint,
    }
    loop = LoadedLoop(
        loop_id="loop-1",
        scope_key="group:1",
        anchor_row_id=1,
        trigger_kind="mention",
        started_at="2026-12-17T00:00:00Z",
        closed_at="2026-12-17T00:00:05Z",
        status="completed",
        terminal_reason=None,
        legacy=False,
        replay_revision=1,
        record_bytes=256,
        user_row={"id": 1, "role": "user", "content": "查一下 PEP 680"},
        turns=(
            LoadedTurn(
                turn_id="turn-1",
                turn_index=0,
                message_row_id=None,
                delivery_policy="final_only",
                deliveries=(),
                text="PEP 680 引入了 tomllib。",
                text_policy="visible",
                output_status="completed",
                finish_reason="stop",
                parts=(),
                native_state={
                    "version": 1,
                    "owner": owner_dict,
                    "blocks": [
                        {
                            "type": "web_search_call",
                            "id": "ws_1",
                            "status": "completed",
                            "action": {"type": "search", "query": "PEP 680"},
                        },
                        {
                            "type": "message",
                            "id": "msg_1",
                            "status": "completed",
                            "role": "assistant",
                            "content": [
                                {"type": "output_text", "text": "PEP 680 引入了 tomllib。"}
                            ],
                        },
                    ],
                },
                native_omission_reason=None,
                owner=owner_dict,
                tools=(),
            ),
        ),
    )
    result = project_loops(
        [loop],
        target=owner,
        protocol="openai_responses",
        responses_search_enabled=False,
    )
    assert result.decisions[0].path == PATH_STRUCTURED
    assert result.decisions[0].reason == "native_search_disabled"
    assert not any(
        item.get("type") == "web_search_call"
        for msg in result.messages
        for item in (msg.native_content or [])
    )


def test_observability_accounting_dedup_unknown_action_and_continuation():
    request = LLMRequest(
        model="gpt-6.3-astra",
        system_prompt="",
        messages=[
            LLMConversationMessage(
                role="assistant",
                content="prev",
                native_content=[
                    {"type": "web_search_call", "id": "ws_hist_1"},
                    {"type": "web_search_call", "id": "ws_hist_1"},  # duplicate in history
                    {"type": "function_call", "namespace": "web", "call_id": "fc_hist_1"},
                ],
            ),
            LLMConversationMessage(role="user", content="follow-up"),
        ],
        temperature=None,
        max_output_tokens=1024,
        allow_tool_calls=True,
        builtin_search=True,
        tools=[LLMToolSpec("mcp_tavily_search", "tavily", {"type": "object", "properties": {}})],
    )
    response = LLMResponse(
        text="answer",
        model="gpt-6.3-astra",
        native_blocks=[
            {"type": "web_search_call", "id": "ws_cur_1", "action": {"type": "search"}},
            {"type": "web_search_call", "id": "ws_cur_1", "action": {"type": "search"}},  # dup
            {"type": "web_search_call", "id": "ws_cur_2"},  # missing action
        ],
        tool_calls=[
            LLMToolCall(id="call_1", name="mcp_tavily_search", arguments_json='{"query":"secret"}'),
            LLMToolCall(id="call_1", name="mcp_tavily_search", arguments_json='{"query":"secret"}'),
        ],
    )
    summary = summarize_round_search_activity(
        request=request,
        response=response,
        protocol="openai_responses",
        responses_profile="codex-relay-hosted-tools",
        search_tool_name="search_web",
    )
    assert summary["declared"] == {
        "hosted_web_search": True,
        "hosted_image_generation": True,
        "standalone_web_run": False,
        "local_search_web": False,
        "mcp_tool_count": 1,
    }
    assert summary["history"] == {
        "hosted_web_search_calls": 1,
        "standalone_web_run_calls": 1,
        "local_search_web_calls": 0,
    }
    assert summary["actual"]["hosted_web_search_calls"] == 2
    assert summary["actual"]["hosted_actions"] == {"search": 1, ACTION_DETAIL_UNKNOWN: 1}
    assert summary["actual"]["mcp_calls"] == 1
    assert "secret" not in json.dumps(summary, ensure_ascii=False)

    # Continuation stage preserves None when usage is absent.
    cont_missing = build_continuation_stage(
        call_ids=["c1", "c1", "c2"],
        response=LLMResponse(text="ok", model="m", finish_reason="stop"),
    )
    assert cont_missing["call_ids"] == ["c1", "c2"]
    assert cont_missing["input_tokens"] is None
    assert cont_missing["cached_tokens"] is None
    assert cont_missing["uncached_tokens"] is None

    cont_present = build_continuation_stage(
        call_ids=["c1"],
        response=LLMResponse(
            text="ok",
            model="m",
            input_tokens=1000,
            cache_read_tokens=800,
            output_tokens=50,
            finish_reason="stop",
        ),
    )
    assert cont_present["uncached_tokens"] == 200
    assert cont_present["output_tokens"] == 50


def test_web_run_populates_three_stage_telemetry_and_pipeline_finalizes():
    async def fake_post(payload):
        return {
            "output": "【1†PEP 680†peps.python.org】\nL1: tomllib added in Python 3.11.",
            "results": [{"type": "webpage", "ref_id": "1", "title": "PEP 680", "url": "https://peps.python.org/pep-0680/"}],
        }

    run = WebRun(fake_post, "sess", "gpt-6.3-astra", [], token_budget=2048)
    out = asyncio.run(run.execute({"search_query": [{"q": "PEP 680"}]}))
    telemetry = out.search_metadata["telemetry"]
    assert telemetry["endpoint"]["status"] == "completed"
    assert telemetry["endpoint"]["bytes"] > 0
    assert telemetry["byte_bounded"]["truncated"] is False
    assert telemetry["filtered_budgeted"]["status"] == "completed"
    assert telemetry["operation_counts"] == {"search_query": 1}

    updated = finalize_filtered_telemetry(
        out.search_metadata, content="[已过滤]", is_error=True,
    )
    assert updated["status"] == "failed"
    assert updated["telemetry"]["filtered_budgeted"]["status"] == "failed"
    assert updated["telemetry"]["filtered_budgeted"]["bytes"] == len("[已过滤]".encode("utf-8"))
    # Old metadata without telemetry remains untouched.
    legacy = {"version": 1, "mode": "responses_standalone", "status": "completed"}
    assert finalize_filtered_telemetry(legacy, content="x", is_error=False) == legacy

    # Oversized sources + telemetry still fits within the 4096-byte persistence cap.
    async def fake_post_big_sources(payload):
        return {
            "output": "【1†标题†example.com】\nL1: body",
            "results": [
                {
                    "type": "webpage",
                    "ref_id": str(i),
                    "title": "中" * 400,
                    "url": f"https://example.com/{i}/" + ("a" * 300),
                }
                for i in range(5)
            ],
        }

    run_big = WebRun(fake_post_big_sources, "sess", "gpt-6.3-astra", [], token_budget=2048)
    out_big = asyncio.run(run_big.execute({"search_query": [{"q": "big"}]}))
    serialized = json.dumps(out_big.search_metadata, ensure_ascii=False, separators=(",", ":"))
    assert len(serialized.encode("utf-8")) <= 4096
    assert "telemetry" in out_big.search_metadata
    assert out_big.search_metadata.get("sources_truncated") is True

    # Boundary check: adding sources_truncated flag must not push past max_bytes.
    from quickquip.llm.search_observability import bound_search_metadata

    boundary = bound_search_metadata(
        {
            "version": 1,
            "sources": [
                {"ref_id": "1", "url": "https://e.co/" + "a" * 80},
                {"ref_id": "2", "url": "https://e.co/" + "b" * 80},
            ],
        },
        max_bytes=150,
    )
    boundary_bytes = len(
        json.dumps(boundary, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    )
    assert boundary_bytes <= 150
