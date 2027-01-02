"""Unit tests for Format-3 settings.auto_dream configuration, qqconf, OpenAPI & schemas."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict
import json
from pathlib import Path
import time

import pytest

from quickquip.chat.archive import ChatArchive
from quickquip.chat.history_query import HistoryQueryService
from quickquip.config_workspace.layout import workspace_files
from quickquip.config_workspace.service import Workspace
from quickquip.llm.auto_dream import (
    AUTO_DREAM_RANGES,
    AutoDreamConfig,
    AutoDreamRunLedger,
    AutoDreamToolset,
    AutoDreamToolsetDeps,
    EvidenceResolver,
)
from quickquip.llm.config import LLMConfig
from quickquip.llm.config_document import (
    ConfigError,
    compile_document,
    empty_document,
    restore_runtime_defaults,
    validate_document,
)
from quickquip.llm.subagents.definition import AUTO_DREAM_SPEC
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
from quickquip.llm.config_validation import validation_report
from quickquip.llm.provider.base import sanitize_gemini_schema
from quickquip.llm.store import LLMStore
from quickquip.profiles.service import ProfileService
from quickquip.profiles.store import ProfileStore


def _doc_with_provider():
    doc = empty_document()
    doc["providers"] = [
        {
            "id": "p1",
            "protocol": "openai",
            "base_url": "https://api1.example.test/v1",
            "api_key_env": "P1_KEY",
            "default_model": "m1",
            "models": [{"model": "m1"}, {"model": "m1-disabled", "enabled": False}],
        },
        {
            "id": "p2",
            "protocol": "openai",
            "base_url": "https://api2.example.test/v1",
            "api_key_env": "P2_KEY",
            "default_model": "m2",
            "models": [{"model": "m2"}],
        },
    ]
    return doc


def test_auto_dream_zero_schema_projection_and_field_registry(monkeypatch):
    assert SCHEMA_VERSION == 4
    assert DOCUMENT_ONLY_SETTINGS["auto_dream"] == asdict(AutoDreamConfig()).keys()
    assert AUTO_DREAM_SPEC.default_budget.timeout_seconds == 120
    assert AUTO_DREAM_SPEC.default_budget.max_model_calls == 12
    assert AUTO_DREAM_SPEC.default_budget.max_tool_calls == 24
    assert AUTO_DREAM_SPEC.default_budget.max_input_tokens == 64_000
    assert AUTO_DREAM_SPEC.default_budget.max_total_tokens == 256_000

    current_schema = declared_schema()
    current_objects = expected_schema_objects()
    expected_schema_objects.cache_clear()
    try:
        with monkeypatch.context() as patch:
            patch.delitem(SETTINGS, "auto_dream")
            assert declared_schema() == current_schema
            assert expected_schema_objects() == current_objects
    finally:
        expected_schema_objects.cache_clear()

    registry = field_registry()
    ad_fields = registry["settings"]["auto_dream"]
    assert set(ad_fields.keys()) == asdict(AutoDreamConfig()).keys()
    for field_name, (low, high) in AUTO_DREAM_RANGES.items():
        assert ad_fields[field_name]["minimum"] == low
        assert ad_fields[field_name]["maximum"] == high


def test_validate_document_auto_dream_defaults_types_and_ranges(tmp_path):
    base = _doc_with_provider()
    compiled_default = compile_document(validate_document(base), tmp_path)
    default_cfg = compiled_default.auto_dream
    assert default_cfg == AutoDreamConfig()
    assert default_cfg.enabled is False
    assert default_cfg.idle_consolidation_enabled is False

    doc_non_dict = deepcopy(base)
    doc_non_dict["settings"]["auto_dream"] = ["bad"]
    with pytest.raises(ConfigError) as exc_non_dict:
        validate_document(doc_non_dict)
    assert exc_non_dict.value.field_path == "settings.auto_dream"

    doc_unknown = deepcopy(base)
    doc_unknown["settings"]["auto_dream"]["unknown_field"] = 1
    with pytest.raises(ConfigError) as exc_unknown:
        validate_document(doc_unknown)
    assert exc_unknown.value.field_path == "settings.auto_dream.unknown_field"

    doc_bool_as_int = deepcopy(base)
    doc_bool_as_int["settings"]["auto_dream"]["tick_interval_minutes"] = True
    with pytest.raises(ConfigError) as exc_bool_as_int:
        validate_document(doc_bool_as_int)
    assert exc_bool_as_int.value.field_path == "settings.auto_dream.tick_interval_minutes"

    doc_int_as_bool = deepcopy(base)
    doc_int_as_bool["settings"]["auto_dream"]["enabled"] = 1
    with pytest.raises(ConfigError) as exc_int_as_bool:
        validate_document(doc_int_as_bool)
    assert exc_int_as_bool.value.field_path == "settings.auto_dream.enabled"

    for field_name, (low, high) in AUTO_DREAM_RANGES.items():
        doc_low_ok = deepcopy(base)
        doc_low_ok["settings"]["auto_dream"][field_name] = low
        compiled_low = compile_document(validate_document(doc_low_ok), tmp_path)
        assert getattr(compiled_low.auto_dream, field_name) == low

        doc_high_ok = deepcopy(base)
        doc_high_ok["settings"]["auto_dream"][field_name] = high
        compiled_high = compile_document(validate_document(doc_high_ok), tmp_path)
        assert getattr(compiled_high.auto_dream, field_name) == high

        doc_too_low = deepcopy(base)
        doc_too_low["settings"]["auto_dream"][field_name] = low - 1
        with pytest.raises(ConfigError) as exc_low:
            validate_document(doc_too_low)
        assert exc_low.value.field_path == f"settings.auto_dream.{field_name}"

        doc_too_high = deepcopy(base)
        doc_too_high["settings"]["auto_dream"][field_name] = high + 1
        with pytest.raises(ConfigError) as exc_high:
            validate_document(doc_too_high)
        assert exc_high.value.field_path == f"settings.auto_dream.{field_name}"


def test_validate_compile_warnings_reschedule_and_preflight(tmp_path):
    base = validate_document(_doc_with_provider())
    updated = deepcopy(base)
    updated["settings"]["auto_dream"].update({
        "enabled": True,
        "tick_interval_minutes": 30,
        "min_new_messages": 100,
        "max_scan_messages": 50,
    })
    updated["settings"]["subagents"]["roles"]["auto_dream"] = {
        "enabled": True,
        "provider_id": "p2",
        "model": "m2",
    }

    report = validation_report(updated, before=base)
    assert report["valid"] is True
    assert "auto_dream" in report["components"]["reschedule"]
    assert any(w["code"] == "auto_dream_threshold_clamped" for w in report["warnings"])

    compiled = compile_document(updated, tmp_path)
    assert isinstance(compiled, LLMConfig)
    assert compiled.auto_dream.enabled is True
    assert compiled.auto_dream.tick_interval_minutes == 30

    # Preflight checks roles.auto_dream env key and disabled model
    with pytest.raises(ConfigError) as exc_env:
        validate_runtime_configuration(compiled, updated, environment={"P1_KEY": "ok"})
    assert exc_env.value.code == "missing_environment"
    assert "P2_KEY" in exc_env.value.details["variables"]

    validate_runtime_configuration(
        compiled, updated, environment={"P1_KEY": "ok", "P2_KEY": "ok"}
    )

    bad_role = deepcopy(updated)
    bad_role["settings"]["subagents"]["roles"]["auto_dream"] = {
        "enabled": True,
        "provider_id": "p1",
        "model": "m1-disabled",
    }
    compiled_bad = compile_document(bad_role, tmp_path)
    with pytest.raises(ConfigError) as exc_disabled:
        validate_runtime_configuration(
            compiled_bad, bad_role, environment={"P1_KEY": "ok", "P2_KEY": "ok"}
        )
    assert exc_disabled.value.code == "disabled_model"
    assert exc_disabled.value.field_path == "settings.subagents.roles.auto_dream"


def test_openapi_includes_auto_dream_and_matches_artifact():
    from quickquip.app.web.llm_configuration_schema import configuration_openapi

    artifact = Path(__file__).resolve().parents[3] / "docs/dev/llm-configuration.openapi.json"
    expected = json.loads(artifact.read_text(encoding="utf-8"))
    generated = json.loads(json.dumps(configuration_openapi()))
    assert generated == expected

    ad_schema = generated["components"]["schemas"]["ConfigDocument"]["properties"]["settings"][
        "properties"
    ]["auto_dream"]
    assert ad_schema["additionalProperties"] is False
    assert set(ad_schema["properties"].keys()) == asdict(AutoDreamConfig()).keys()
    assert ad_schema["properties"]["tick_interval_minutes"] == {
        "type": "integer",
        "minimum": 5,
        "maximum": 1440,
    }


def test_legacy_config_db_without_auto_dream_causes_zero_qqconf_pseudo_dirty(tmp_path):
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
    prior = validate_document(_doc_with_provider())
    prior["providers"] = prior["providers"][:1]
    prior["settings"].pop("auto_dream")
    service.store.create(prior)
    service.execution.create(1, dumps(prior), time.time())

    initialized = service.initialize()
    assert "auto_dream" not in initialized["document"]["settings"]
    with service.store.connect() as conn:
        projection_consistent(conn)

    compiled = compile_document(service.read("published")["document"], root / "config")
    assert compiled.auto_dream == AutoDreamConfig()

    ws_dir = tmp_path / "ws"
    ws = Workspace(ws_dir, root)
    ws.unpack()
    refresh_1 = ws.refresh()
    assert refresh_1["conflicts"] == []
    assert refresh_1["workspace_changes"] == []
    assert refresh_1["source_changes"] == []
    assert ws.pack()["phase"] == "unchanged"

    # Older workspace state lacking settings.auto_dream also remains clean
    state = ws.storage.state()
    old_state = deepcopy(state)
    for key in ("base", "packed"):
        if key in old_state:
            old_state[key]["document"]["settings"].pop("auto_dream", None)
    ws.storage.save(
        workspace_files(state["base"]),
        workspace_files(old_state["base"]),
        old_state,
    )
    refresh_2 = ws.refresh()
    assert refresh_2["conflicts"] == []
    assert refresh_2["workspace_changes"] == []
    assert refresh_2["source_changes"] == []


def test_v118_dev2_config_db_partial_auto_dream_backfills_new_keys_zero_pseudo_dirty(tmp_path):
    """Existing 1.18.0-dev.2 config.db with 12-field auto_dream backfills 3 new keys cleanly."""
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
    prior = validate_document(_doc_with_provider())
    prior["providers"] = prior["providers"][:1]
    for new_key in ("auto_create_members", "auto_create_min_messages", "auto_create_max_per_run"):
        prior["settings"]["auto_dream"].pop(new_key)

    # restore_runtime_defaults fills only the 3 missing keys without clobbering existing ones
    prior["settings"]["auto_dream"]["enabled"] = True
    prior["settings"]["auto_dream"]["min_new_messages"] = 40
    restored_copy = deepcopy(prior)
    restore_runtime_defaults(restored_copy)
    assert restored_copy["settings"]["auto_dream"]["enabled"] is True
    assert restored_copy["settings"]["auto_dream"]["min_new_messages"] == 40
    assert restored_copy["settings"]["auto_dream"]["auto_create_members"] is True
    assert restored_copy["settings"]["auto_dream"]["auto_create_min_messages"] == 10
    assert restored_copy["settings"]["auto_dream"]["auto_create_max_per_run"] == 3
    validated = validate_document(restored_copy)
    assert validated["settings"]["auto_dream"]["auto_create_max_per_run"] == 3

    service.store.create(prior)
    service.execution.create(1, dumps(prior), time.time())
    service.initialize()
    with service.store.connect() as conn:
        projection_consistent(conn)

    compiled = compile_document(service.read("published")["document"], root / "config")
    assert compiled.auto_dream.enabled is True
    assert compiled.auto_dream.min_new_messages == 40
    assert compiled.auto_dream.auto_create_members is True
    assert compiled.auto_dream.auto_create_min_messages == 10
    assert compiled.auto_dream.auto_create_max_per_run == 3

    ws = Workspace(tmp_path / "ws", root)
    ws.unpack()
    refresh_1 = ws.refresh()
    assert refresh_1["conflicts"] == []
    assert refresh_1["workspace_changes"] == []
    assert refresh_1["source_changes"] == []
    assert ws.pack()["phase"] == "unchanged"

    # Older workspace state lacking the 3 new auto_create_* keys also stays clean
    state = ws.storage.state()
    old_state = deepcopy(state)
    for key in ("base", "packed"):
        if key in old_state:
            ad = old_state[key]["document"]["settings"].get("auto_dream")
            if isinstance(ad, dict):
                for new_key in (
                    "auto_create_members",
                    "auto_create_min_messages",
                    "auto_create_max_per_run",
                ):
                    ad.pop(new_key, None)
    ws.storage.save(
        workspace_files(state["base"]),
        workspace_files(old_state["base"]),
        old_state,
    )
    refresh_2 = ws.refresh()
    assert refresh_2["conflicts"] == []
    assert refresh_2["workspace_changes"] == []
    assert refresh_2["source_changes"] == []


def test_auto_dream_tool_schemas_are_strictly_flat_and_gemini_compatible(tmp_path):
    store = LLMStore(tmp_path / "llm.db")
    archive = ChatArchive(tmp_path / "chat_archive.db")
    hq = HistoryQueryService(archive)
    p_service = ProfileService(ProfileStore(tmp_path / "member_profiles.db"))
    ledger = AutoDreamRunLedger(run_id="dr_schema_test", group_id="10001", store=store)
    resolver = EvidenceResolver(
        group_id="10001",
        chat_archive=archive,
        history_query=hq,
        initial_archive_uuid=archive.archive_uuid,
    )
    toolset = AutoDreamToolset(
        AutoDreamToolsetDeps(
            group_id="10001",
            store=store,
            chat_archive=archive,
            history_query=hq,
            evidence_resolver=resolver,
            ledger=ledger,
            initial_archive_uuid=archive.archive_uuid,
            initial_cleared_before_archive_id=0,
            can_write_memory=True,
            can_write_profiles=True,
            profile_service=p_service,
        )
    )

    def _assert_flat(node):
        if isinstance(node, dict):
            for forbidden in ("oneOf", "anyOf", "allOf", "additionalProperties"):
                assert forbidden not in node
            for val in node.values():
                _assert_flat(val)
        elif isinstance(node, list):
            for item in node:
                _assert_flat(item)

    specs = [spec for spec, _ in toolset.build_tool_specs()]
    assert {s.name for s in specs} == {
        "list_memories",
        "read_memory",
        "write_memory",
        "delete_memory",
        "archivist_search_members",
        "archivist_get_member",
        "archivist_upsert_fact",
        "archivist_retire_fact",
        "search_group_history",
        "read_group_history",
    }
    for spec in specs:
        _assert_flat(spec.input_schema)
        sanitized = sanitize_gemini_schema(spec.input_schema)
        assert sanitized["type"] == "object"

    # When auto_create_members=True, archivist_create_member is registered & strictly flat
    toolset_with_create = AutoDreamToolset(
        AutoDreamToolsetDeps(
            group_id="10001",
            store=store,
            chat_archive=archive,
            history_query=hq,
            evidence_resolver=resolver,
            ledger=ledger,
            initial_archive_uuid=archive.archive_uuid,
            initial_cleared_before_archive_id=0,
            can_write_memory=True,
            can_write_profiles=True,
            profile_service=p_service,
            auto_create_members=True,
        )
    )
    specs_create = [spec for spec, _ in toolset_with_create.build_tool_specs()]
    assert "archivist_create_member" in {s.name for s in specs_create}
    for spec in specs_create:
        _assert_flat(spec.input_schema)
        sanitized = sanitize_gemini_schema(spec.input_schema)
        assert sanitized["type"] == "object"
