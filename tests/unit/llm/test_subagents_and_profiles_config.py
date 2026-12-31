"""Unit tests for Format-3 settings.subagents & settings.member_profiles configuration."""

from __future__ import annotations

import json
import time
from copy import deepcopy
from dataclasses import asdict
from pathlib import Path

import pytest

from quickquip.app.web.llm_configuration_schema import configuration_openapi
from quickquip.config_workspace.layout import workspace_files
from quickquip.config_workspace.service import Workspace
from quickquip.llm.config import (
    MemberProfilesConfig,
    SubAgentRoleConfig,
    SubAgentsConfig,
)
from quickquip.llm.config_document import (
    ConfigError,
    compile_document,
    dependencies,
    empty_document,
    validate_document,
)
from quickquip.llm.config_fields import SETTINGS, field_registry
from quickquip.llm.config_preflight import validate_runtime_configuration
from quickquip.llm.config_service import ConfigService
from quickquip.llm.config_store import (
    DOCUMENT_ONLY_SETTINGS,
    SCHEMA_VERSION,
    declared_schema,
    dumps,
    expected_schema_objects,
    projection_consistent,
)


def _doc_with_providers():
    doc = empty_document()
    doc["providers"] = [
        {
            "id": "p1",
            "protocol": "openai",
            "base_url": "https://api1.example.test/v1",
            "api_key_env": "P1_KEY",
            "default_model": "m1",
            "models": [{"model": "m1"}, {"model": "m1-fast"}],
        },
        {
            "id": "p2",
            "protocol": "openai",
            "base_url": "https://api2.example.test/v1",
            "api_key_env": "P2_KEY",
            "default_model": "m2",
            "models": [
                {"model": "m2"},
                {"model": "m2-disabled", "enabled": False},
            ],
        },
        {
            "id": "p_off",
            "protocol": "openai",
            "base_url": "https://api3.example.test/v1",
            "api_key_env": "POFF_KEY",
            "default_model": "m3",
            "enabled": False,
            "models": [{"model": "m3"}],
        },
    ]
    return doc


# ---------------------------------------------------------------------------
# Schema / DOCUMENT_ONLY_SETTINGS / OpenAPI contract
# ---------------------------------------------------------------------------


def test_subagents_and_member_profiles_have_zero_schema_projection(monkeypatch):
    assert SCHEMA_VERSION == 4
    assert DOCUMENT_ONLY_SETTINGS["subagents"] == asdict(SubAgentsConfig()).keys()
    assert DOCUMENT_ONLY_SETTINGS["member_profiles"] == asdict(MemberProfilesConfig()).keys()

    current_schema = declared_schema()
    current_objects = expected_schema_objects()
    expected_schema_objects.cache_clear()
    try:
        with monkeypatch.context() as patch:
            patch.delitem(SETTINGS, "subagents")
            patch.delitem(SETTINGS, "member_profiles")
            assert declared_schema() == current_schema
            assert expected_schema_objects() == current_objects
    finally:
        expected_schema_objects.cache_clear()


def test_field_registry_and_openapi_roles_schema():
    registry = field_registry()
    assert "roles" not in registry["settings"]["subagents"]
    assert "default_provider_id" in registry["settings"]["subagents"]
    assert "envelope_max_tokens" in registry["settings"]["member_profiles"]

    openapi = configuration_openapi()
    doc_settings = openapi["components"]["schemas"]["ConfigDocument"]["properties"]["settings"][
        "properties"
    ]
    roles_schema = doc_settings["subagents"]["properties"]["roles"]
    assert roles_schema["type"] == "object"
    assert roles_schema["propertyNames"]["pattern"] == "^[a-z0-9][a-z0-9_-]{0,31}$"
    role_props = roles_schema["additionalProperties"]["properties"]
    for nullable_int_field in (
        "timeout_seconds",
        "max_model_calls",
        "max_tool_calls",
        "max_input_tokens",
        "max_total_tokens",
    ):
        assert role_props[nullable_int_field]["type"] == ["integer", "null"]
        assert role_props[nullable_int_field]["minimum"] >= 1

    artifact = Path(__file__).resolve().parents[3] / "docs/dev/llm-configuration.openapi.json"
    assert json.loads(json.dumps(openapi)) == json.loads(artifact.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# Validation, compilation & dependencies
# ---------------------------------------------------------------------------


def test_subagents_and_member_profiles_roundtrip_and_dependencies(tmp_path):
    doc = _doc_with_providers()
    doc["settings"]["subagents"] = {
        "enabled": True,
        "default_provider_id": "p1",
        "default_model": "m1-fast",
        "default_reasoning_effort": "low",
        "timeout_seconds": 25,
        "max_model_calls": 6,
        "max_tool_calls": 12,
        "max_input_tokens": 16_000,
        "max_total_tokens": 48_000,
        "max_concurrent_global": 3,
        "max_concurrent_per_scope": 1,
        "roles": {
            "archivist": {
                "enabled": True,
                "provider_id": "p2",
                "model": "m2",
                "reasoning_effort": "medium",
                "timeout_seconds": 15,
                "max_model_calls": None,
                "max_tool_calls": 5,
                "max_input_tokens": None,
                "max_total_tokens": 32_000,
            },
            "auto_dream": {
                "enabled": False,
                "provider_id": "p1",
                "model": "",
            },
        },
    }
    doc["settings"]["member_profiles"] = {
        "enabled": True,
        "archivist_write_enabled": False,
        "self_bio_enabled": True,
        "envelope_max_participants": 8,
        "envelope_max_summary_chars": 50,
        "envelope_max_tokens": 300,
        "max_facts_per_member": 25,
        "max_self_facts_per_member": 8,
    }

    normalized = validate_document(doc)
    compiled = compile_document(normalized, tmp_path)
    assert compiled.subagents.default_provider_id == "p1"
    assert compiled.subagents.default_model == "m1-fast"
    assert compiled.subagents.roles["archivist"] == SubAgentRoleConfig(
        enabled=True,
        provider_id="p2",
        model="m2",
        reasoning_effort="medium",
        timeout_seconds=15,
        max_model_calls=None,
        max_tool_calls=5,
        max_input_tokens=None,
        max_total_tokens=32_000,
    )
    assert compiled.subagents.roles["auto_dream"].enabled is False
    assert compiled.member_profiles == MemberProfilesConfig(
        enabled=True,
        archivist_write_enabled=False,
        self_bio_enabled=True,
        envelope_max_participants=8,
        envelope_max_summary_chars=50,
        envelope_max_tokens=300,
        max_facts_per_member=25,
        max_self_facts_per_member=8,
    )

    edges = dependencies(normalized)
    assert {
        "field_path": "settings.subagents",
        "target": {"provider_id": "p1", "model": "m1-fast"},
    } in edges
    assert {
        "field_path": "settings.subagents.roles.archivist",
        "target": {"provider_id": "p2", "model": "m2"},
    } in edges
    assert {
        "field_path": "settings.subagents.roles.auto_dream",
        "target": {"provider_id": "p1"},
    } in edges


@pytest.mark.parametrize("bad_role", ["", "Archivist", "_lead", "-lead", "bad role", "a" * 33])
def test_subagents_rejects_invalid_role_keys(bad_role):
    doc = _doc_with_providers()
    doc["settings"]["subagents"]["roles"] = {bad_role: {"enabled": True}}
    with pytest.raises(ConfigError) as exc:
        validate_document(doc)
    assert exc.value.field_path == f"settings.subagents.roles.{bad_role}"


def test_subagents_rejects_model_without_provider_id():
    # Global default_model without default_provider_id
    doc_global = _doc_with_providers()
    doc_global["settings"]["subagents"]["default_model"] = "m1"
    with pytest.raises(ConfigError) as exc_global:
        validate_document(doc_global)
    assert exc_global.value.field_path == "settings.subagents.default_provider_id"

    # Role model without role provider_id
    doc_role = _doc_with_providers()
    doc_role["settings"]["subagents"]["roles"] = {
        "archivist": {"provider_id": "", "model": "m1"},
    }
    with pytest.raises(ConfigError) as exc_role:
        validate_document(doc_role)
    assert exc_role.value.field_path == "settings.subagents.roles.archivist.provider_id"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("timeout_seconds", 0),
        ("timeout_seconds", 601),
        ("max_model_calls", 0),
        ("max_tool_calls", -1),
        ("max_input_tokens", 512),
        ("max_total_tokens", 1024),
        ("reasoning_effort", "turbo"),
    ],
)
def test_subagents_role_nullable_override_range_and_enum_validation(field, value):
    doc = _doc_with_providers()
    doc["settings"]["subagents"]["roles"] = {"archivist": {field: value}}
    with pytest.raises(ConfigError) as exc:
        validate_document(doc)
    assert exc.value.field_path == f"settings.subagents.roles.archivist.{field}"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("envelope_max_participants", -1),
        ("envelope_max_participants", 99),
        ("envelope_max_summary_chars", 200),
        ("envelope_max_tokens", 5000),
        ("max_facts_per_member", 0),
        ("max_self_facts_per_member", -1),
    ],
)
def test_member_profiles_range_validation(field, value):
    doc = _doc_with_providers()
    doc["settings"]["member_profiles"][field] = value
    with pytest.raises(ConfigError) as exc:
        validate_document(doc)
    assert exc.value.field_path == f"settings.member_profiles.{field}"


# ---------------------------------------------------------------------------
# config_preflight: subagents + group_history.investigation_* + capability_packs
# ---------------------------------------------------------------------------


def test_preflight_validates_subagents_enabled_roles_and_env(tmp_path):
    doc = _doc_with_providers()
    doc["settings"]["subagents"]["default_provider_id"] = "p1"
    doc["settings"]["subagents"]["default_model"] = "m1-fast"
    doc["settings"]["subagents"]["roles"] = {
        "archivist": {"enabled": True, "provider_id": "p2", "model": "m2"},
        "auto_dream": {"enabled": False, "provider_id": "p_off", "model": "m3"},
    }
    normalized = validate_document(doc)
    compiled = compile_document(normalized, tmp_path)

    # Missing P2_KEY rejected
    with pytest.raises(ConfigError) as exc:
        validate_runtime_configuration(compiled, normalized, environment={"P1_KEY": "ok"})
    assert exc.value.code == "missing_environment"
    assert "P2_KEY" in exc.value.details["variables"]
    # Disabled role's provider env is NOT required
    assert "POFF_KEY" not in exc.value.details["variables"]

    # Providing both active keys passes (disabled auto_dream pointing at p_off does not block)
    validate_runtime_configuration(
        compiled, normalized, environment={"P1_KEY": "ok", "P2_KEY": "ok"},
    )

    # Enabling role pointing at disabled model fails preflight
    doc["settings"]["subagents"]["roles"]["archivist"]["model"] = "m2-disabled"
    normalized_bad = validate_document(doc)
    compiled_bad = compile_document(normalized_bad, tmp_path)
    with pytest.raises(ConfigError) as exc_disabled:
        validate_runtime_configuration(
            compiled_bad, normalized_bad, environment={"P1_KEY": "ok", "P2_KEY": "ok"},
        )
    assert exc_disabled.value.code == "disabled_model"
    assert exc_disabled.value.field_path == "settings.subagents.roles.archivist"

    # Disabling subagents globally skips all subagent preflight checks
    doc["settings"]["subagents"]["enabled"] = False
    normalized_off = validate_document(doc)
    compiled_off = compile_document(normalized_off, tmp_path)
    validate_runtime_configuration(compiled_off, normalized_off, environment={})


def test_preflight_validates_group_history_investigation_and_capability_packs(tmp_path):
    # group_history.investigation_provider_id pointing at disabled provider fails
    doc_hist = _doc_with_providers()
    doc_hist["settings"]["group_history"]["investigation_provider_id"] = "p_off"
    norm_hist = validate_document(doc_hist)
    comp_hist = compile_document(norm_hist, tmp_path)
    with pytest.raises(ConfigError) as exc_hist:
        validate_runtime_configuration(comp_hist, norm_hist, environment={"POFF_KEY": "ok"})
    assert exc_hist.value.code == "disabled_model"
    assert exc_hist.value.field_path == "settings.group_history"

    # group_history.investigation_provider_id with missing env fails
    doc_hist["settings"]["group_history"]["investigation_provider_id"] = "p2"
    norm_hist2 = validate_document(doc_hist)
    comp_hist2 = compile_document(norm_hist2, tmp_path)
    with pytest.raises(ConfigError) as exc_hist_env:
        validate_runtime_configuration(comp_hist2, norm_hist2, environment={})
    assert exc_hist_env.value.code == "missing_environment"
    assert "P2_KEY" in exc_hist_env.value.details["variables"]

    # capability_packs.enabled=False skips disabled provider; enabled=True enforces it
    doc_cap = _doc_with_providers()
    doc_cap["settings"]["capability_packs"]["enabled"] = False
    doc_cap["settings"]["capability_packs"]["provider_id"] = "p_off"
    norm_cap_off = validate_document(doc_cap)
    comp_cap_off = compile_document(norm_cap_off, tmp_path)
    validate_runtime_configuration(comp_cap_off, norm_cap_off, environment={})

    doc_cap["settings"]["capability_packs"]["enabled"] = True
    norm_cap_on = validate_document(doc_cap)
    comp_cap_on = compile_document(norm_cap_on, tmp_path)
    with pytest.raises(ConfigError) as exc_cap:
        validate_runtime_configuration(comp_cap_on, norm_cap_on, environment={"POFF_KEY": "ok"})
    assert exc_cap.value.code == "disabled_model"
    assert exc_cap.value.field_path == "settings.capability_packs"


# ---------------------------------------------------------------------------
# Legacy config.db compatibility & zero qqconf pseudo-dirty
# ---------------------------------------------------------------------------


def test_legacy_config_db_without_new_sections_opens_cleanly_and_has_no_qqconf_dirty(tmp_path):
    root = tmp_path / "project"
    (root / "config/personas").mkdir(parents=True)
    (root / "config/personas/default.toml").write_text(
        'id = "default"\ndisplay_name = "Default"\nsystem_prompt = "hi"\n',
        encoding="utf-8",
    )
    (root / ".env").write_text(
        "QUICKQUIP_DEPLOY_LOCATION=cloud\nQUICKQUIP_DEPLOY_RUNTIME=source\nP1_KEY=synthetic\n",
        encoding="utf-8",
    )

    service = ConfigService(root / "config/managed/config.db", config_dir=root / "config")
    prior = validate_document(_doc_with_providers())
    prior["providers"] = prior["providers"][:1]
    prior["settings"].pop("subagents")
    prior["settings"].pop("member_profiles")
    service.store.create(prior)
    service.execution.create(1, dumps(prior), time.time())

    original = service.initialize()
    assert "subagents" not in original["document"]["settings"]
    assert "member_profiles" not in original["document"]["settings"]
    with service.store.connect() as conn:
        projection_consistent(conn)

    compiled = compile_document(service.read("published")["document"], root / "config")
    assert compiled.subagents == SubAgentsConfig()
    assert compiled.member_profiles == MemberProfilesConfig()

    # Unpack with qqconf workspace from the legacy config.db: must report zero changes
    ws_dir = tmp_path / "ws"
    ws = Workspace(ws_dir, root)
    ws.unpack()
    initial_refresh = ws.refresh()
    assert initial_refresh["conflicts"] == []
    assert initial_refresh["workspace_changes"] == []
    assert initial_refresh["source_changes"] == []
    assert ws.pack()["phase"] == "unchanged"

    # Also verify an older saved workspace state lacking the new sections does not go dirty
    state = ws.storage.state()
    old_state = deepcopy(state)
    for key in ("base", "packed"):
        if key in old_state:
            old_state[key]["document"]["settings"].pop("subagents", None)
            old_state[key]["document"]["settings"].pop("member_profiles", None)
    ws.storage.save(
        workspace_files(state["base"]),
        workspace_files(old_state["base"]),
        old_state,
    )

    refreshed = ws.refresh()
    assert refreshed["conflicts"] == []
    assert refreshed["workspace_changes"] == []
    assert refreshed["source_changes"] == []
