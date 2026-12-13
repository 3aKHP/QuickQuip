"""Capability pack compatibility with existing schema-4 configuration databases."""

from dataclasses import asdict
import pytest
import time

from quickquip.llm.config import CapabilityPacksConfig
from quickquip.llm.config_document import compile_document, empty_document
from quickquip.llm.config_fields import SETTINGS
from quickquip.llm.config_service import ConfigService
from quickquip.llm.config_store import (
    SCHEMA_VERSION, declared_schema, dumps, expected_schema_objects, projection_consistent,
)


def test_capability_settings_have_no_schema_projection(monkeypatch):
    assert SCHEMA_VERSION == 4
    current_schema = declared_schema()
    current_objects = expected_schema_objects()
    expected_schema_objects.cache_clear()
    try:
        with monkeypatch.context() as patch:
            patch.delitem(SETTINGS, "capability_packs")
            assert declared_schema() == current_schema
            assert expected_schema_objects() == current_objects
    finally:
        expected_schema_objects.cache_clear()


def test_open_and_restore_snapshot_written_before_capability_packs(tmp_path):
    service = ConfigService(tmp_path / "config.db", config_dir=tmp_path / "config")
    prior = empty_document()
    prior["settings"].pop("capability_packs")
    service.store.create(prior)
    service.execution.create(1, dumps(prior), time.time())

    original = service.initialize()
    assert "capability_packs" not in original["document"]["settings"]
    with service.store.connect() as conn:
        projection_consistent(conn)
    published = service.read("published")
    assert not compile_document(published["document"], tmp_path).capability_packs.enabled
    service.apply(1, "apply-old-snapshot")

    restored = service.restore_snapshot(1, original["revision"])
    assert restored["document"]["settings"]["capability_packs"] == asdict(CapabilityPacksConfig())
    with service.store.connect() as conn:
        projection_consistent(conn)
        assert conn.execute(
            "SELECT schema_version FROM config_meta WHERE singleton=1"
        ).fetchone()[0] == 4
    assert "capability_packs" not in service.read(1)["document"]["settings"]


def _legacy_document(version, customized):
    prior = empty_document()
    prior["format_version"] = version
    prior["settings"]["tools"] = {
        "enabled": ["tool_list"] if customized else [],
        "enabled_mode": "replace" if customized else "append",
        "discovery_mode": "on" if customized else "auto",
        "discovery_min_tools": 9 if customized else 6,
        "discovery_min_schema_tokens": 934,
        "discovery_search_limit": 8 if customized else 5,
        "discovery_max_loaded_tools": 16 if customized else 12,
        "always_loaded": ["get_identity"] if customized else [],
    }
    return prior


@pytest.mark.parametrize(("version", "customized"), [(1, False), (2, False), (2, True)])
def test_legacy_projection_survives_restore_sync_and_first_save(tmp_path, version, customized):
    from quickquip.config_sync.endpoint import Endpoint
    from quickquip.llm.config_errors import ConfigError

    root = tmp_path / "project"
    endpoint = Endpoint(root)
    service = endpoint.service
    prior = _legacy_document(version, customized)
    service.store.create(prior)
    service.execution.create(1, dumps(prior), time.time())
    initial = service.initialize()
    assert initial["document"]["format_version"] == 3
    assert service.read("published")["document"] == initial["document"]
    with service.store.connect() as connection:
        projection_consistent(connection)
        old_ddl = connection.execute(
            "SELECT sql FROM sqlite_master WHERE name='tools_settings'"
        ).fetchone()[0]
        assert old_ddl == (
            'CREATE TABLE "tools_settings" (singleton INTEGER PRIMARY KEY CHECK(singleton=1), '
            '"enabled" TEXT, "enabled_mode" TEXT, "discovery_mode" TEXT, '
            '"discovery_min_tools" INTEGER, "discovery_search_limit" INTEGER, '
            '"discovery_max_loaded_tools" INTEGER, "always_loaded" TEXT)'
        )
        assert tuple(connection.execute(
            "SELECT discovery_mode,discovery_min_tools,discovery_search_limit,"
            "discovery_max_loaded_tools,always_loaded FROM tools_settings"
        ).fetchone()) == (("on", 9, 8, 16, '["get_identity"]') if customized
                        else ("auto", 6, 5, 12, "[]"))
    backup = service.backup(tmp_path / "old.db")
    saved = service.replace(initial["document"], 1)
    assert saved["revision"] == 2
    with service.store.connect() as connection:
        projection_consistent(connection)
        mode = connection.execute("SELECT discovery_mode FROM tools_settings").fetchone()[0]
        assert mode == "auto"
    service.restore_database(backup, stopped=True)
    captured = endpoint.capture()
    assert captured["bundle"]["document"]["format_version"] == 3
    assert captured["version"] == endpoint.version()

    with service.store.connect(write=True) as connection:
        connection.execute("UPDATE tools_settings SET discovery_min_tools=42")
    with pytest.raises(ConfigError) as tampered:
        endpoint.capture()
    assert tampered.value.code == "projection_mismatch"
    assert tampered.value.field_path == "tools_settings"
