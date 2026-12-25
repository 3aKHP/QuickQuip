from __future__ import annotations

import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from quickquip.llm.config import (
    LLMConfig,
    ProviderConfig,
    RuntimeConfig,
    provider_builtin_search_active,
)
from quickquip.llm.config_document import compile_document, validate_document
from quickquip.llm.config_errors import ConfigError
from quickquip.llm.config_legacy import load_llm_config
from quickquip.llm.config_migration import migrate_legacy
from quickquip.llm.provider.base import LLMRequest, SessionIdentity
from quickquip.llm.provider.openai_responses.client import OpenAIResponsesProviderClient
from quickquip.llm.provider.openai_responses.profiles import resolve_profile
from quickquip.llm.provider.openai_responses.request import build_responses_payload
from quickquip.llm.search_policy import resolve_search_mode
from quickquip.llm.standalone_search import WebRun, prepare_web_run
from quickquip.llm.surface_plan import admit_surface_plan, measure_surface_candidates
from quickquip.llm.token_estimate import estimate_tokens
from quickquip.llm.tool_registry import ToolRegistry
from quickquip.llm.tools import LLMConversationMessage, LLMToolSpec
from quickquip.search.responses_web import (
    COMPACT_DESCRIPTION,
    DEFAULT_DIRECTED_TOKEN_BUDGET,
    DESCRIPTION,
    PROFILE_ID,
    TOOL_NAME,
    WEBRUN_PROFILE_ID,
    command_schema,
    namespace_spec,
    select_directed_output,
    select_web_description,
)


def _webrun_provider(**overrides) -> ProviderConfig:
    base = ProviderConfig(
        id="p1",
        protocol="openai_responses",
        base_url="https://relay.test/v1",
        api_key_env="TEST_API_KEY",
        default_model="cpa/gpt-6.3-astra",
        models=["cpa/gpt-6.3-astra", "cpa/gpt-6.2-sol", "cpa/gpt-6.1-terra"],
        responses_profile=WEBRUN_PROFILE_ID,
    )
    return replace(base, **overrides)


def test_new_profile_inherits_hosted_relay_bits_and_keeps_legacy_profiles_intact():
    hosted = resolve_profile("codex-relay-hosted-tools")
    legacy_standalone = resolve_profile(PROFILE_ID)
    webrun = resolve_profile(WEBRUN_PROFILE_ID)

    assert webrun.wire_efforts == hosted.wire_efforts
    assert webrun.service_tier == hosted.service_tier
    assert webrun.recognize_relay_events is hosted.recognize_relay_events
    assert webrun.reconcile_relay_items is hosted.reconcile_relay_items
    assert webrun.hosted_tools == frozenset({"image_generation"})
    assert hosted.hosted_tools == frozenset({"image_generation", "web_search"})
    assert legacy_standalone.hosted_tools == frozenset({"image_generation"})

    provider = _webrun_provider()
    assert provider_builtin_search_active(provider) is True
    assert resolve_search_mode(provider, tools_allowed=True, local_search_enabled=True) == (
        "responses_standalone"
    )
    assert resolve_search_mode(provider, tools_allowed=False, local_search_enabled=True) == "none"


def test_model_matched_web_description_and_preserved_schema_operations(monkeypatch):
    monkeypatch.setenv("TEST_API_KEY", "sk-test")

    # Compact for Sol/Astra on new profile; full for Terra/unknown and legacy profile.
    assert select_web_description("cpa/gpt-6.3-astra", profile_id=WEBRUN_PROFILE_ID) == (
        COMPACT_DESCRIPTION
    )
    assert select_web_description("gpt-6.2-sol", profile_id=WEBRUN_PROFILE_ID) == (
        COMPACT_DESCRIPTION
    )
    assert select_web_description("gpt-6.1-terra", profile_id=WEBRUN_PROFILE_ID) == DESCRIPTION
    assert select_web_description("unknown-model", profile_id=WEBRUN_PROFILE_ID) == DESCRIPTION
    assert select_web_description("cpa/gpt-6.3-astra", profile_id=PROFILE_ID) == DESCRIPTION

    # All 11 schema operations (including time/weather/finance/sports) remain available.
    ns = namespace_spec(wire_model="cpa/gpt-6.3-astra", profile_id=WEBRUN_PROFILE_ID)
    props = set(ns["tools"][0]["parameters"]["properties"])
    assert {"time", "weather", "finance", "sports", "search_query", "open", "find"} <= props

    # Request serialization and client guard agree on exact model-matched namespace_spec.
    provider = _webrun_provider()
    request = LLMRequest(
        model="cpa/gpt-6.3-astra",
        system_prompt="",
        messages=[LLMConversationMessage(role="user", content="查一下资料")],
        temperature=None,
        max_output_tokens=1024,
        allow_tool_calls=True,
        builtin_search=True,
        tools=[LLMToolSpec(TOOL_NAME, DESCRIPTION, command_schema())],
        session=SessionIdentity(
            id="00000000-0000-0000-0000-000000000001",
            created_at="2026-12-17T00:00:00Z",
        ),
    )
    payload = build_responses_payload(request, provider, stream=False, prepared_images=[[]])
    tool_types = [t["type"] for t in payload["tools"]]
    assert "image_generation" in tool_types
    assert "web_search" not in tool_types
    ns_tool = next(t for t in payload["tools"] if t["type"] == "namespace")
    assert ns_tool["tools"][0]["description"] == COMPACT_DESCRIPTION

    client = OpenAIResponsesProviderClient(provider)
    _, _, guarded = asyncio.run(client._build_request_parts(request))
    assert guarded["tools"] == payload["tools"]

    for profile in (PROFILE_ID, WEBRUN_PROFILE_ID):
        disabled = _webrun_provider(responses_profile=profile, responses_image_generation=False)
        client = OpenAIResponsesProviderClient(disabled)
        _, _, body = asyncio.run(client._build_request_parts(request))
        assert body["tools"] == [namespace_spec(wire_model=request.model, profile_id=profile)]

    # extra_body model override crossing compact/full family boundary must stay consistent.
    override_provider = _webrun_provider(extra_body={"model": "cpa/gpt-6.3-astra"})
    terra_req = replace(request, model="cpa/gpt-6.1-terra")
    override_client = OpenAIResponsesProviderClient(override_provider)
    _, _, override_payload = asyncio.run(override_client._build_request_parts(terra_req))
    override_ns = next(t for t in override_payload["tools"] if t["type"] == "namespace")
    assert override_ns["tools"][0]["description"] == COMPACT_DESCRIPTION

    # SurfacePlan measures the compact tool for Astra on new profile.
    cfg = LLMConfig(
        providers={"p1": provider},
        runtime=RuntimeConfig(default_provider="p1", tool_calling_enabled=True),
    )
    registry = ToolRegistry()
    registry.register(
        LLMToolSpec(TOOL_NAME, DESCRIPTION, command_schema()),
        lambda args, ctx: None,
        category="search",
    )
    plan = admit_surface_plan(
        measure_surface_candidates(cfg, registry, provider, model="cpa/gpt-6.3-astra")
    )
    assert plan.search_mode == "responses_standalone"
    assert plan.builtin_search_active is True


def test_directed_reading_isolates_per_source_commands_and_slices_long_lines():
    page0_lines = [
        f"L{k}: " + ("filler " * 12) + ("target_page0_hit" if k == 40 else "")
        for k in range(80)
    ]
    # Page 1 has an ultra-long line with the target at the very end.
    page1_lines = [
        f"L{k}: " + (("topic " * 600 + "evidence_tail_hit") if k == 10 else ("noise " * 12))
        for k in range(80)
    ]
    text = (
        "Doc0 (https://example.org/0)\n\ue200cite\ue202turn0view0\ue201\n"
        + "\n".join(page0_lines)
        + "\nDoc1 (https://example.org/1)\n\ue200cite\ue202turn0view1\ue201\n"
        + "\n".join(page1_lines)
    )
    results = [
        {"type": "webpage", "ref_id": "turn0view0", "url": "https://example.org/0"},
        {"type": "webpage", "ref_id": "turn0view1", "url": "https://example.org/1"},
    ]
    commands = {
        "open": [{"ref_id": "turn0view0", "lineno": 40}],
        "find": [{"ref_id": "turn0view1", "pattern": "evidence_tail_hit"}],
    }
    res = select_directed_output(
        text, commands, results, token_budget=600, estimate_tokens_fn=estimate_tokens,
    )
    assert estimate_tokens(res.text) <= 600
    assert "target_page0_hit" in res.text
    assert "evidence_tail_hit" in res.text
    # Page 0 open(lineno=40) must NOT match line 40 of Page 1.
    assert "turn0view0" in res.retained_ranges
    assert any(a <= 40 <= b for a, b in res.retained_ranges["turn0view0"])
    assert "turn0view1" in res.retained_ranges
    assert any(a <= 10 <= b for a, b in res.retained_ranges["turn0view1"])
    assert not any(a <= 40 <= b for a, b in res.retained_ranges["turn0view1"])


def test_directed_reading_distinguishes_missing_nomatch_and_noncontiguous_gaps():
    lines = [
        f"L{k}: " + ("alpha_hit" if k == 5 else "beta_hit" if k == 60 else "pad " * 20)
        for k in range(80)
    ]
    text = "Doc (https://example.org/a)\n\ue200cite\ue202turn0view0\ue201\n" + "\n".join(lines)
    commands = {
        "find": [
            {"ref_id": "turn0view0", "pattern": "alpha_hit"},
            {"ref_id": "turn0view0", "pattern": "beta_hit"},
            {"ref_id": "turn0view99", "pattern": "missing_ref"},
        ],
        "open": [{"ref_id": "turn0view0", "lineno": 999}],
    }
    res = select_directed_output(
        text, commands, [], token_budget=300, estimate_tokens_fn=estimate_tokens,
    )
    assert "alpha_hit" in res.text
    assert "beta_hit" in res.text
    assert "…[省略未展示行]" in res.text
    reasons = {(u["op"], u["reason"]) for u in res.unmet_operations}
    assert ("find", "endpoint_missing") in reasons
    assert ("open", "endpoint_missing") in reasons

    # Explicit no_match when find pattern is absent on an existing page.
    res_nomatch = select_directed_output(
        text,
        {"find": [{"ref_id": "turn0view0", "pattern": "nonexistent_term"}]},
        [],
        token_budget=300,
        estimate_tokens_fn=estimate_tokens,
    )
    assert any(u["reason"] == "no_match" for u in res_nomatch.unmet_operations)
    assert "未找到指定命中行" in res_nomatch.text

    # When final_clipped drops a trailing section, retained_ranges must not claim it.
    big_title = "T" * 500
    two_pages = (
        f"{big_title} (https://example.org/p0)\n\ue200cite\ue202turn0view0\ue201\nL10: hit0\n"
        f"{big_title} (https://example.org/p1)\n\ue200cite\ue202turn0view1\ue201\nL11: hit1\n"
    )
    res_clipped = select_directed_output(
        two_pages,
        {
            "find": [
                {"ref_id": "turn0view0", "pattern": "hit0"},
                {"ref_id": "turn0view1", "pattern": "hit1"},
            ]
        },
        [],
        token_budget=180,
        estimate_tokens_fn=estimate_tokens,
    )
    if "hit1" not in res_clipped.text:
        assert "turn0view1" not in res_clipped.retained_ranges


def test_web_run_selects_late_evidence_before_byte_limit():
    text = (
        "Doc (https://example.org/d)\n\ue200cite\ue202turn0view0\ue201\n"
        "L1: head " + "正文" * 5000 + " tail\nL2: late_hit"
    )

    async def post(payload):
        return {"output": text}

    run = WebRun(post, "session", "model", [], directed_reading=True, token_budget=32768)
    found = asyncio.run(run.execute({"find": [{"ref_id": "turn0view0", "pattern": "late_hit"}]}))
    assert "late_hit" in found.content
    assert len(found.content.encode()) <= 24_576
    assert found.search_metadata["truncated"]
    assert "no_match" not in found.search_metadata["telemetry"].get("unmet_reasons", [])

    run.soft_token_budget = 500
    opened = asyncio.run(run.execute({"open": [{"ref_id": "turn0view0", "lineno": 1}]}))
    assert "head" in opened.content and "tail" in opened.content
    assert "省略" in opened.content
    assert estimate_tokens(opened.content) <= 500


def test_web_run_directed_mode_budget_split_and_repeat_guard():
    seen_payloads: list[dict] = []
    lines = [f"L{k}: " + ("match_target" if k == 15 else "filler " * 25) for k in range(80)]
    raw_doc = "Doc (https://example.org/d)\n\ue200cite\ue202turn0view0\ue201\n" + "\n".join(lines)

    async def fake_post(payload):
        seen_payloads.append(payload)
        return {
            "output": raw_doc,
            "results": [
                {"type": "webpage", "ref_id": "turn0view0", "url": "https://example.org/d"}
            ],
        }

    provider = _webrun_provider(responses_web_run_token_budget=500)
    request = LLMRequest(
        model="cpa/gpt-6.3-astra",
        system_prompt="",
        messages=[LLMConversationMessage(role="user", content="查资料")],
        temperature=None,
        max_output_tokens=1024,
        allow_tool_calls=True,
        builtin_search=True,
        session=SessionIdentity(
            id="00000000-0000-0000-0000-000000000001",
            created_at="2026-12-17T00:00:00Z",
        ),
    )

    class _DummyClient:
        async def search_web(self, payload, req):
            return await fake_post(payload)

    run = prepare_web_run(provider, request, _DummyClient())
    assert isinstance(run, WebRun)
    assert run.directed_reading is True
    assert run.soft_token_budget == 500
    run.token_budget = 6000

    # Endpoint max_output_tokens uses real remaining budget (min(4096, 6000) = 4096),
    # while client output is bounded by soft_token_budget (500).
    cmd = {"find": [{"ref_id": "turn0view0", "pattern": "match_target"}]}
    out1 = asyncio.run(run.execute(cmd))
    assert seen_payloads[0]["max_output_tokens"] == 4096
    assert "match_target" in out1.content
    assert estimate_tokens(out1.content) <= 500
    assert "连续重复" not in out1.content

    # Second consecutive identical call with no new evidence emits full repeat notice.
    out2 = asyncio.run(run.execute(cmd))
    assert "连续重复" in out2.content
    assert "请更换定位位置、来源，或直接说明未核实项。" in out2.content
    assert estimate_tokens(out2.content) <= 500

    # Consecutive no_match repeats (empty retained_ranges) must also trigger repeat notice.
    nomatch_cmd = {"find": [{"ref_id": "turn0view0", "pattern": "does_not_exist_anywhere"}]}
    out_nm1 = asyncio.run(run.execute(nomatch_cmd))
    assert "连续重复" not in out_nm1.content
    out_nm2 = asyncio.run(run.execute(nomatch_cmd))
    assert "连续重复" in out_nm2.content
    assert "无新增命中行" in out_nm2.content

    # Legacy standalone profile keeps directed_reading=False.
    legacy_provider = _webrun_provider(responses_profile=PROFILE_ID)
    legacy_run = prepare_web_run(legacy_provider, request, _DummyClient())
    assert isinstance(legacy_run, WebRun)
    assert legacy_run.directed_reading is False
    assert legacy_run.soft_token_budget is None

    # Default soft budget on new profile is DEFAULT_DIRECTED_TOKEN_BUDGET.
    default_run = prepare_web_run(_webrun_provider(), request, _DummyClient())
    assert default_run is not None
    assert default_run.soft_token_budget == DEFAULT_DIRECTED_TOKEN_BUDGET


def test_config_validation_for_responses_web_run_token_budget(tmp_path):
    def _doc(extra: dict | None = None) -> dict:
        p = {
            "id": "p1",
            "protocol": "openai_responses",
            "base_url": "https://relay.test/v1",
            "api_key_env": "TEST_API_KEY",
            "default_model": "cpa/gpt-6.3-astra",
            "parameters": {"responses_profile": WEBRUN_PROFILE_ID},
            "models": [
                {"model": "cpa/gpt-6.3-astra", "enabled": True, "vision": True, "parameters": {}}
            ],
        }
        if extra:
            p.update(extra)
        return {
            "format_version": 2,
            "providers": [p],
            "settings": {"runtime": {"default_provider": "p1"}},
        }

    # Default None is omitted.
    v_none = validate_document(_doc({"responses_web_run_token_budget": None}), config_dir=tmp_path)
    assert "responses_web_run_token_budget" not in v_none["providers"][0]
    assert (
        compile_document(v_none, config_dir=tmp_path).providers["p1"].responses_web_run_token_budget
        is None
    )

    # Valid int compiles cleanly.
    v_int = validate_document(_doc({"responses_web_run_token_budget": 3200}), config_dir=tmp_path)
    assert v_int["providers"][0]["responses_web_run_token_budget"] == 3200
    assert (
        compile_document(v_int, config_dir=tmp_path).providers["p1"].responses_web_run_token_budget
        == 3200
    )

    # Rejects bool, out-of-range, non-Responses, and model-level override.
    for bad in (True, 100, 100_000, "2400"):
        with pytest.raises(ConfigError):
            validate_document(_doc({"responses_web_run_token_budget": bad}), config_dir=tmp_path)

    with pytest.raises(ConfigError):
        validate_document(
            _doc({"protocol": "openai", "parameters": {}, "responses_web_run_token_budget": 2400}),
            config_dir=tmp_path,
        )

    doc_override = _doc()
    doc_override["providers"][0]["models"][0]["parameters"] = {
        "responses_web_run_token_budget": 2400
    }
    with pytest.raises(ConfigError):
        validate_document(doc_override, config_dir=tmp_path)

    # Legacy TOML load & migration.
    source = tmp_path / "llm.toml"
    source.write_text(
        f"""
[runtime]
default_provider = "p1"

[[providers]]
id = "p1"
protocol = "openai_responses"
base_url = "https://relay.test/v1"
api_key_env = "TEST_API_KEY"
default_model = "cpa/gpt-6.3-astra"
models = ["cpa/gpt-6.3-astra"]
responses_profile = "{WEBRUN_PROFILE_ID}"
responses_web_run_token_budget = 2400
""",
        encoding="utf-8",
    )
    assert load_llm_config(source).providers["p1"].responses_web_run_token_budget == 2400
    migrated, _ = migrate_legacy(source)
    assert migrated["providers"][0]["responses_web_run_token_budget"] == 2400


def test_web_run_cross_turn_ref_id_matching_and_repeat_guard():
    """Turn 0 search_query yields turn0search0; Turn 1 find/open uses turn0search0 while
    upstream returns a freshly numbered turn1view0 section for the same URL."""
    search_page = (
        "Doc A (https://example.org/article/)\n\ue200cite\ue202turn0search0\ue201\n"
        "summary snippet"
    )
    page_lines = [
        f"L{k}: " + ("deep_evidence_hit" if k == 55 else "pad " * 25)
        for k in range(90)
    ]
    turn1_page = (
        "Doc A (https://example.org/article#section)\n\ue200cite\ue202turn1view0\ue201\n"
        + "\n".join(page_lines)
    )
    turn2_page = (
        "Doc A (https://example.org/article)\n\ue200cite\ue202turn2view0\ue201\n"
        + "\n".join(page_lines)
    )
    responses = iter([
        {
            "output": search_page,
            "results": [
                {
                    "type": "text_result",
                    "ref_id": "turn0search0",
                    "title": "Doc A",
                    "url": "https://example.org/article/",
                }
            ],
        },
        {
            "output": turn1_page,
            "results": [
                {
                    "type": "text_result",
                    "ref_id": "turn1view0",
                    "title": "Doc A",
                    "url": "https://example.org/article#section",
                }
            ],
        },
        {
            "output": turn2_page,
            "results": [
                {
                    "type": "text_result",
                    "ref_id": "turn2view0",
                    "title": "Doc A",
                    "url": "https://example.org/article",
                }
            ],
        },
    ])

    async def fake_post(payload):
        return next(responses)

    run = WebRun(
        fake_post,
        "session",
        "cpa/gpt-6.3-astra",
        [],
        directed_reading=True,
        soft_token_budget=500,
    )
    res0 = asyncio.run(run.execute({"search_query": [{"q": "article"}]}))
    assert not res0.is_error

    # Turn 1 references turn0search0; upstream responds with turn1view0 + #section anchor.
    res1 = asyncio.run(
        run.execute({"find": [{"ref_id": "turn0search0", "pattern": "deep_evidence_hit"}]})
    )
    assert not res1.is_error
    assert "deep_evidence_hit" in res1.content
    assert "endpoint_missing" not in res1.search_metadata["telemetry"].get("unmet_reasons", [])
    assert "连续重复" not in res1.content

    # Turn 2 repeats the same target via the newly returned ref_id turn1view0.
    res2 = asyncio.run(
        run.execute({"find": [{"ref_id": "turn1view0", "pattern": "deep_evidence_hit"}]})
    )
    assert "deep_evidence_hit" in res2.content
    assert "连续重复" in res2.content


def test_directed_reading_handles_leading_and_middle_error_sections():
    """Leading Internal Error () must not trip untrusted_boundaries or starve valid pages."""
    valid_lines = [
        f"L{k}: " + ("valid_page_target" if k == 48 else "filler " * 20)
        for k in range(80)
    ]
    leading_error_output = (
        "Internal Error ()\n\ue200cite\ue202turn8view0\ue201\n"
        "Upstream fetch failed for first link\n"
        "Valid Doc (https://example.org/good)\n\ue200cite\ue202turn8view1\ue201\n"
        + "\n".join(valid_lines)
    )
    res = select_directed_output(
        leading_error_output,
        {"find": [{"ref_id": "turn0search1", "pattern": "valid_page_target"}]},
        [
            {"type": "text_result", "ref_id": "turn8view0", "title": "Internal Error", "url": ""},
            {
                "type": "text_result",
                "ref_id": "turn8view1",
                "title": "Valid Doc",
                "url": "https://example.org/good",
            },
        ],
        token_budget=500,
        estimate_tokens_fn=estimate_tokens,
        known_ref_to_url={"turn0search1": "https://example.org/good"},
    )
    assert "边界未识别" not in res.text
    assert "Internal Error ()" in res.text
    assert "valid_page_target" in res.text
    assert "turn8view1" in res.retained_ranges
    assert "turn8view0" not in res.retained_ranges
    assert not any(u["reason"] == "endpoint_missing" for u in res.unmet_operations)

    # Middle error section must stay separate and not swallow or starve neighboring pages.
    middle_error_output = (
        "Doc 0 (https://example.org/p0)\n\ue200cite\ue202turn9view0\ue201\n"
        + "\n".join(f"L{k}: " + ("hit_zero" if k == 50 else "pad " * 16) for k in range(70))
        + "\nInternal Error ()\n\ue200cite\ue202turn9view1\ue201\n"
        "Transient error on middle item\n"
        "Doc 2 (https://example.org/p2)\n\ue200cite\ue202turn9view2\ue201\n"
        + "\n".join(f"L{k}: " + ("hit_two" if k == 50 else "pad " * 16) for k in range(70))
    )
    res_mid = select_directed_output(
        middle_error_output,
        {
            "find": [
                {"ref_id": "turn9view0", "pattern": "hit_zero"},
                {"ref_id": "turn9view2", "pattern": "hit_two"},
            ]
        },
        [],
        token_budget=600,
        estimate_tokens_fn=estimate_tokens,
    )
    assert "hit_zero" in res_mid.text
    assert "hit_two" in res_mid.text
    assert "Internal Error ()" in res_mid.text
    assert "turn9view1" not in res_mid.retained_ranges


def test_web_run_ref_cache_eviction_is_bounded():
    run = WebRun(AsyncMock(), "session", "model", [])
    run._remember_refs({f"turn0view{i}": f"https://example.org/{i}" for i in range(600)})
    assert len(run._ref_to_url) == 512
    assert "turn0view0" not in run._ref_to_url
    assert "turn0view599" in run._ref_to_url


def test_section_header_regex_is_linear_on_malicious_digits():
    import time
    from quickquip.search.responses_web import assess_result, extract_ref_url_map

    # Unclosed cite marker with 20,000 digits must not trigger quadratic backtracking.
    malicious = "Title (https://example.org/x)\n\ue200cite\ue202turn" + ("0" * 20_000)
    started = time.monotonic()
    assess_result({"output": malicious, "results": []})
    extract_ref_url_map(malicious, [])
    select_directed_output(
        malicious, {}, [], token_budget=500, estimate_tokens_fn=estimate_tokens,
    )
    elapsed = time.monotonic() - started
    assert elapsed < 0.5


def test_many_leading_error_sections_do_not_starve_valid_section():
    error_blocks = [
        f"Internal Error ()\n\ue200cite\ue202turn1view{i}\ue201\nerr detail {i}"
        for i in range(24)
    ]
    valid_lines = [
        f"L{k}: " + ("critical_answer_line" if k == 30 else "noise " * 12)
        for k in range(60)
    ]
    text = (
        "\n".join(error_blocks)
        + "\nGood Doc (https://example.org/final)\n\ue200cite\ue202turn1view24\ue201\n"
        + "\n".join(valid_lines)
    )
    res = select_directed_output(
        text,
        {"find": [{"ref_id": "turn1view24", "pattern": "critical_answer_line"}]},
        [],
        token_budget=300,
        estimate_tokens_fn=estimate_tokens,
    )
    assert "critical_answer_line" in res.text
    assert "turn1view24" in res.retained_ranges
    assert "上游错误节已按预算省略" in res.text
    assert estimate_tokens(res.text) <= 300


def test_repeat_notice_clipping_sets_truncated_and_subrange_counts_as_repeat():
    # Craft a doc that fits inside reading_budget on Turn 1 (unclipped), then gets clipped
    # only when repeat_notice is appended on Turn 2.
    lines = [f"L{k}: " + ("hit_here " if k == 5 else "word " * 10) for k in range(20)]
    doc = "Doc (https://example.org/r)\n\ue200cite\ue202turn0view0\ue201\n" + "\n".join(lines)
    doc_tokens = estimate_tokens(doc)

    async def fake_post(payload):
        return {
            "output": doc,
            "results": [
                {"type": "text_result", "ref_id": "turn0view0", "url": "https://example.org/r"}
            ],
        }

    # Budget leaves room for doc + sources + 16 reserve, but NOT doc + repeat_notice.
    run = WebRun(
        fake_post,
        "session",
        "cpa/gpt-6.3-astra",
        [],
        directed_reading=True,
        soft_token_budget=doc_tokens + 65,
    )
    cmd = {"find": [{"ref_id": "turn0view0", "pattern": "hit_here"}]}
    out1 = asyncio.run(run.execute(cmd))
    assert not out1.search_metadata["truncated"]

    # Turn 2: repeat_notice forces clipping -> truncated flags must flip to True.
    out2 = asyncio.run(run.execute(cmd))
    assert "连续重复" in out2.content
    assert out2.search_metadata["truncated"] is True
    assert out2.search_metadata["telemetry"]["filtered_budgeted"]["truncated"] is True

    # Turn 3 with tighter budget yielding a strict sub-range must still trigger repeat_notice.
    run.soft_token_budget = max(120, doc_tokens - 40)
    out3 = asyncio.run(run.execute(cmd))
    assert "连续重复" in out3.content


def test_directed_reading_linear_cost_and_deduplicated_omissions():
    lines = [f"L{k}: hit_token item {k} " + ("padding " * 8) for k in range(250)]
    doc = "Doc (https://example.org/big)\n\ue200cite\ue202turn0view0\ue201\n" + "\n".join(lines)
    calls = 0

    def counting_estimate(s: str) -> int:
        nonlocal calls
        calls += 1
        return estimate_tokens(s)

    res = select_directed_output(
        doc,
        {"find": [{"ref_id": "turn0view0", "pattern": "HIT_TOKEN"}]},
        [],
        token_budget=220,
        estimate_tokens_fn=counting_estimate,
    )
    assert estimate_tokens(res.text) <= 220
    # Must not invoke quadratic full-document re-estimates per match/neighbor.
    assert calls < 400
    omissions = [u for u in res.unmet_operations if u["reason"] == "local_omission"]
    find_omissions = [u for u in omissions if u["op"] == "find"]
    assert len(find_omissions) == 1


def test_directed_reading_open_past_local_line_cap_reports_local_omission():
    from quickquip.search.responses_web import _MAX_DIRECTED_LINES_PER_SECTION

    lines = [f"L{k}: body" for k in range(_MAX_DIRECTED_LINES_PER_SECTION + 50)]
    doc = "Doc (https://example.org/cap)\n\ue200cite\ue202turn0view0\ue201\n" + "\n".join(lines)
    res = select_directed_output(
        doc,
        {
            "find": [{"ref_id": "turn0view0", "pattern": "body"}],
            "open": [{"ref_id": "turn0view0", "lineno": _MAX_DIRECTED_LINES_PER_SECTION + 25}],
        },
        [],
        token_budget=200,
        estimate_tokens_fn=estimate_tokens,
    )
    pairs = {(u["op"], u["reason"]) for u in res.unmet_operations}
    assert ("open", "local_omission") in pairs
    assert ("open", "endpoint_missing") not in pairs


def test_directed_reading_pass1_break_records_remaining_kinds():
    lines = [
        f"L{k}: " + ("alpha " if k == 1 else "pad" if k == 2 else "noise")
        for k in range(5)
    ]
    doc = "Doc (https://example.org/k)\n\ue200cite\ue202turn0view0\ue201\n" + "\n".join(lines)

    # Exact char estimator: header consumes almost all of sec_budget (32), so L1 (find)
    # fills/exhausts remaining budget and Pass 1 breaks before L2 (open).
    res = select_directed_output(
        doc,
        {
            "find": [{"ref_id": "turn0view0", "pattern": "alpha"}],
            "open": [{"ref_id": "turn0view0", "lineno": 2}],
        },
        [],
        token_budget=80,
        estimate_tokens_fn=lambda s: len(s),
    )
    pairs = {(u["op"], u["reason"]) for u in res.unmet_operations}
    assert ("find", "local_omission") in pairs
    assert ("open", "local_omission") in pairs


def test_web_run_offloads_select_directed_output_to_thread(monkeypatch):
    import threading

    main_thread = threading.get_ident()
    seen_threads: list[int] = []
    real_select = select_directed_output

    def spy_select(*args, **kwargs):
        seen_threads.append(threading.get_ident())
        return real_select(*args, **kwargs)

    monkeypatch.setattr("quickquip.llm.standalone_search.select_directed_output", spy_select)
    doc = "Doc (https://example.org/t)\n\ue200cite\ue202turn0view0\ue201\nL1: needle\n"

    async def fake_post(payload):
        return {
            "output": doc,
            "results": [
                {"type": "text_result", "ref_id": "turn0view0", "url": "https://example.org/t"}
            ],
        }

    run = WebRun(fake_post, "session", "cpa/gpt-6.3-astra", [], directed_reading=True)
    asyncio.run(run.execute({"find": [{"ref_id": "turn0view0", "pattern": "needle"}]}))
    assert len(seen_threads) == 1
    assert seen_threads[0] != main_thread
