"""Configuration round trips, reconciliation and side effects through the real local API."""

import json
import os
import sqlite3
import stat
import subprocess
import sys

import pytest

from quickquip.configuration.activity import offline, service_guard
from quickquip.configuration.errors import ConfigError
from quickquip.config_workspace.codec import decode, encode, parse, render_table
from quickquip.config_workspace.layout import read_tree
from quickquip.configuration import snapshot as content
from quickquip.llm.config_store import dumps, project_document


def provider(workspace):
    return next((workspace.storage.directory / "db/llm/providers").glob("*.toml"))


def edit(path, change):
    raw = path.read_bytes()
    value = decode(parse(raw, path.name))
    change(value)
    path.write_bytes(render_table(encode(value), raw))


def files(root):
    return {
        str(path.relative_to(root)): path.read_bytes() for path in root.rglob("*") if path.is_file()
    }


def local_mode(root):
    path = root / ".env"
    path.write_text(path.read_text().replace("LOCATION=cloud", "LOCATION=local"))


def test_roundtrip_keeps_values_text_and_runtime_and_is_idempotent(workspace, project):
    root, service = project
    before = content.read(root)
    runtime = (root / "data/config_runtime.db").read_bytes()
    assert content.validate(read_tree(workspace.storage.directory).snapshot) == before
    assert b"[value]" not in provider(workspace).read_bytes()
    revision = service.read()["revision"]
    unpacked = files(workspace.storage.directory)
    first = workspace.pack()
    assert first["phase"] == "unchanged"
    second = workspace.pack()
    assert second == first
    assert service.read()["revision"] == revision
    assert content.read(root) == before
    assert (root / "data/config_runtime.db").read_bytes() == runtime
    assert files(workspace.storage.directory) == unpacked


def test_unpacked_default_provider_concurrency_has_no_workspace_changes(workspace, project):
    _, service = project
    assert service.read()["document"]["providers"][0]["max_concurrency"] is None
    path = provider(workspace)
    assert "max_concurrency" not in decode(parse(path.read_bytes(), path.name))
    assert workspace.refresh()["workspace_changes"] == []


@pytest.mark.parametrize("action", ["pack", "unpack"])
def test_reconcile_provider_concurrency_changed_only_in_source(workspace, project, action):
    _, service = project
    draft = service.read()
    draft["document"]["providers"][0]["max_concurrency"] = 4
    saved = service.replace(draft["document"], draft["revision"])

    preview = workspace.refresh()
    getattr(workspace, action)()
    assert preview["conflicts"] == []
    assert preview["workspace_changes"] == []

    path = provider(workspace)
    assert decode(parse(path.read_bytes(), path.name))["max_concurrency"] == 4
    current = service.read()
    assert current["document"]["providers"][0]["max_concurrency"] == 4
    assert current["revision"] == saved["revision"]
    assert workspace.refresh()["source_changes"] == []


def test_field_merge_retains_independent_changes_and_refresh_is_readonly(workspace, project):
    root, service = project
    path = provider(workspace)
    path.write_bytes(b"# local explanation\n" + path.read_bytes())
    edit(path, lambda value: value["parameters"].update(temperature=0.7))
    draft = service.read()
    draft["document"]["providers"][0]["parameters"]["timeout_seconds"] = 45.0
    service.replace(draft["document"], draft["revision"])
    before = files(root)
    result = workspace.refresh()
    assert not result["conflicts"]
    assert files(root) == before
    assert any("temperature" in row.get("field", "") for row in result["workspace_changes"])
    assert any("timeout_seconds" in row.get("field", "") for row in result["source_changes"])
    assert workspace.pack()["destination"] == "source"
    parameters = service.read()["document"]["providers"][0]["parameters"]
    assert parameters["temperature"] == 0.7
    assert parameters["timeout_seconds"] == 45.0
    assert provider(workspace).read_bytes().startswith(b"# local explanation\n")
    assert workspace.refresh()["write_changes"] == []


def test_conflicts_do_not_write_and_preference_only_selects_conflicting_fields(workspace, project):
    root, service = project
    edit(provider(workspace), lambda value: value["parameters"].update(temperature=0.3))
    draft = service.read()
    draft["document"]["providers"][0]["parameters"].update(temperature=0.9, timeout_seconds=47.0)
    service.replace(draft["document"], draft["revision"])
    before = files(root)
    assert workspace.refresh()["conflicts"]
    with pytest.raises(ConfigError, match="conflicting"):
        workspace.pack()
    assert files(root) == before
    workspace.pack(prefer="workspace")
    values = service.read()["document"]["providers"][0]["parameters"]
    assert values["temperature"] == 0.3
    assert values["timeout_seconds"] == 47.0


@pytest.mark.parametrize("role", ["bot", "web"])
def test_running_service_creates_complete_candidate_without_changing_source(
    workspace, project, role
):
    root, service = project
    local_mode(root)
    original = content.read(root)
    edit(provider(workspace), lambda value: value["parameters"].update(temperature=0.4))
    with service_guard(root, role):
        result = workspace.pack()
    assert result["destination"] == "candidate"
    assert content.read(root) == original
    candidate = content.read(root / ".config-staging")
    assert candidate["document"]["providers"][0]["parameters"]["temperature"] == 0.4
    assert not (root / ".config-staging/data/config_runtime.db").exists()
    assert (root / ".config-staging/.env").read_bytes() == (root / ".env").read_bytes()
    state = workspace.storage.state()
    assert state["base"] == original
    preview = workspace.refresh()
    assert preview["candidate_pending"]
    assert preview["candidate_matches_workspace"]
    assert service.read("published")["revision"] == 1
    with service_guard(root, role):
        before = files(root / ".config-staging")
        assert workspace.pack()["phase"] == "unchanged"
        assert files(root / ".config-staging") == before


def test_cloud_pack_uses_real_files_without_previous_service_records(workspace, project):
    root, _ = project
    (root / "data/qqconf/services/web.json").unlink()
    edit(provider(workspace), lambda value: value["parameters"].update(temperature=0.2))
    assert workspace.pack()["destination"] == "source"


def test_unpack_uses_actual_source_and_keeps_pending_workspace_changes(workspace, project):
    root, service = project
    local_mode(root)
    edit(provider(workspace), lambda value: value["parameters"].update(temperature=0.6))
    with service_guard(root, "web"):
        workspace.pack()
    draft = service.read()
    draft["document"]["providers"][0]["parameters"]["timeout_seconds"] = 60.0
    service.replace(draft["document"], draft["revision"])
    workspace.unpack()
    values = read_tree(workspace.storage.directory).snapshot["document"]["providers"][0][
        "parameters"
    ]
    assert values["temperature"] == 0.6
    assert values["timeout_seconds"] == 60.0
    assert workspace.storage.state()["base"] == content.read(root)


def test_discovery_rename_order_and_new_draft_references_are_atomic(workspace, project):
    root, service = project
    first = provider(workspace)
    value = decode(parse(first.read_bytes(), first.name))
    value["id"] = "beta"
    (first.parent / "new.toml").write_bytes(render_table(encode(value)))
    first.rename(first.with_name("renamed.toml"))
    order = workspace.storage.directory / "db/llm/order.toml"
    order.write_text('providers=["beta","alpha"]\n')
    scope = workspace.storage.directory / "db/scopes/groups/12345.toml"
    scope.parent.mkdir(parents=True)
    scope.write_text('id="12345"\nprovider_id="beta"\nmodel="first"\n')
    workspace.pack()
    assert [p["id"] for p in service.read()["document"]["providers"]] == ["beta", "alpha"]
    assert service.scope_settings.get_group_settings("12345").provider_id == "beta"
    assert service.read("published")["document"]["providers"] == []
    assert first.with_name("renamed.toml").exists()
    assert not list(first.parent.glob("*hash*"))


def test_assets_and_secrets_merge_by_field_without_expanding_references(workspace, project):
    root, _ = project
    local = workspace.storage.directory / ".env"
    local.write_text(local.read_text().replace("PORT=5000", "PORT=5100") + 'NEW="${PORT}"\n')
    (root / ".env").write_text(
        (root / ".env").read_text().replace("private-sentinel", "new-secret")
    )
    preview = json.dumps(workspace.refresh())
    assert "private-sentinel" not in preview
    assert "new-secret" not in preview
    assert "new-secret" in json.dumps(workspace.refresh(show_secrets=True))
    rules = workspace.storage.directory / "config/chat_rules.toml"
    edit(rules, lambda value: value["defaults"].update(chance=0.8))
    (root / "config/chat_rules.toml").write_text(
        "# source comment\n[defaults]\nweight=2\nchance=0.5\n"
    )
    workspace.pack()
    assert "PORT=5100" in (root / ".env").read_text()
    assert "${PORT}" in (root / ".env").read_text()
    assert "new-secret" in (root / ".env").read_text()
    assert "# keep" in (root / ".env").read_text()
    rules = parse((root / "config/chat_rules.toml").read_bytes(), "")
    assert rules["defaults"] == {"weight": 2, "chance": 0.8}


def test_runtime_skill_and_trace_files_are_not_managed(workspace, project):
    root, _ = project
    for name in (
        "skills/demo/SKILL.md",
        "data/pending_scheduled_messages.json",
        "data/trace.enabled",
        "prod/llbot-data/default_config.json",
    ):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("private runtime bytes")
    workspace.unpack()
    for name in (
        "skills",
        "data/pending_scheduled_messages.json",
        "data/trace.enabled",
        "prod/llbot-data",
    ):
        assert not (workspace.storage.directory / name).exists()


def test_scope_game_and_recurring_configuration_keep_business_data(workspace, project):
    root, service = project
    runtime = (root / "data/config_runtime.db").read_bytes()
    (root / "data/llm.db").write_bytes(b"conversation sentinel")
    base = workspace.storage.directory
    scope = base / "db/scopes/private/67890.toml"
    scope.parent.mkdir(parents=True)
    scope.write_text('id="67890"\nhistory_limit=0\n')
    edit(base / "db/games/niuniu.toml", lambda value: value["groups"].update({"12345": "safe"}))
    (base / "data").mkdir(exist_ok=True)
    (base / "data/daily_summary_groups.json").write_text('{"enabled":["12345"]}\n')
    (base / "config/managed").mkdir(parents=True, exist_ok=True)
    (base / "config/managed/scheduled_messages.json").write_text('{"jobs":[]}\n')
    revision = service.read()["revision"]
    workspace.pack()
    assert service.read()["revision"] == revision
    assert service.scope_settings.get_group_settings("private:67890").history_limit == 0
    with sqlite3.connect(root / "config/managed/config.db") as connection:
        assert connection.execute("SELECT * FROM niuniu_group_text").fetchone() == ("12345", "safe")
    assert (root / "data/llm.db").read_bytes() == b"conversation sentinel"
    assert (root / "data/config_runtime.db").read_bytes() == runtime


def test_cli_module_outputs_human_and_json_without_hashes(workspace, project):
    root, _ = project
    from quickquip.config_workspace.__main__ import main

    assert main(["refresh", "--root", str(root), "--json"]) == 0
    result = subprocess.run(
        [sys.executable, "-m", "quickquip.config_workspace", "refresh", "--root", str(root)],
        text=True,
        capture_output=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    assert "Services: stopped" in result.stdout
    assert "hash" not in result.stdout.lower()
    assert "private-sentinel" not in result.stdout


def test_offline_lease_prevents_service_start(project):
    root, _ = project
    with offline(root) as status:
        assert status == "stopped"
        with pytest.raises(ConfigError):
            with service_guard(root, "web"):
                pass


def test_pack_flushes_writable_files_for_windows(workspace, project, monkeypatch):
    root, _ = project
    fsync = os.fsync

    def require_write_access(descriptor):
        if stat.S_ISREG(os.fstat(descriptor).st_mode):
            # Windows cannot flush a read-only handle; a zero-byte write models that rule.
            os.write(descriptor, b"")
        fsync(descriptor)

    monkeypatch.setattr(os, "fsync", require_write_access)
    edit(provider(workspace), lambda value: value["parameters"].update(temperature=0.2))
    assert workspace.pack()["destination"] == "source"
    local_mode(root)
    edit(provider(workspace), lambda value: value["parameters"].update(temperature=0.3))
    with service_guard(root, "web"):
        assert workspace.pack()["destination"] == "candidate"
    assert content.read(root)["document"]["providers"][0]["parameters"]["temperature"] == 0.2
    staged = content.read(root / ".config-staging")
    assert staged["document"]["providers"][0]["parameters"]["temperature"] == 0.3


def test_group_concurrency_round_trip_and_old_workspace_default(workspace, project):
    root, service = project
    runtime = workspace.storage.directory / "db/llm/settings/runtime.toml"
    assert read_tree(workspace.storage.directory).snapshot["document"]["settings"]["runtime"][
        "group_max_concurrency"
    ] == 3

    # Simulate both the original managed DB and an unpacked workspace predating the field.
    edit(runtime, lambda value: value.pop("group_max_concurrency"))
    state_path = workspace.storage.directory / ".qqconf/state.json"
    state = json.loads(state_path.read_bytes())
    state["base"]["document"]["settings"]["runtime"].pop("group_max_concurrency")
    state_path.write_text(json.dumps(state))
    with sqlite3.connect(root / "config/managed/config.db") as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(runtime_settings)")}
        assert "group_max_concurrency" not in columns
        document = json.loads(conn.execute("SELECT document FROM config_meta").fetchone()[0])
        document["settings"]["runtime"].pop("group_max_concurrency")
        conn.execute("UPDATE config_meta SET document = ?", (dumps(document),))
        project_document(conn, document)

    before = runtime.read_bytes()
    preview = workspace.refresh()
    assert preview["workspace_changes"] == preview["source_changes"] == preview["conflicts"] == []
    revision = service.read()["revision"]
    assert workspace.pack()["phase"] == "unchanged"
    assert runtime.read_bytes() == before and service.read()["revision"] == revision

    edit(runtime, lambda value: value.update(group_max_concurrency=6))
    preview = workspace.refresh()
    assert preview["source_changes"] == preview["conflicts"] == []
    [change] = preview["workspace_changes"]
    assert (change["field"], change["before"], change["after"]) == (
        "document.settings.runtime.group_max_concurrency", 3, 6,
    )
    workspace.pack()
    assert service.read()["document"]["settings"]["runtime"]["group_max_concurrency"] == 6
    assert read_tree(workspace.storage.directory).snapshot["document"]["settings"]["runtime"][
        "group_max_concurrency"
    ] == 6
    assert workspace.refresh()["workspace_changes"] == workspace.refresh()["source_changes"] == []


def test_format_two_workspace_merges_unpacked_edits_and_can_publish(workspace, project):
    from copy import deepcopy
    from quickquip.config_workspace.layout import workspace_files
    from quickquip.config_sync.endpoint import Endpoint

    root, service = project
    state = workspace.storage.state()
    old_state = deepcopy(state)
    doc = old_state["base"]["document"]
    doc["format_version"] = 2
    doc["settings"]["tools"] = {
        "enabled": ["tool_list"], "enabled_mode": "replace",
        "discovery_mode": "on", "discovery_min_tools": 7,
    }
    old_state["base"]["document"]["settings"].pop("capability_packs")
    workspace.storage.save(
        workspace_files(state["base"]), workspace_files(old_state["base"]), old_state,
    )
    provider = workspace.storage.directory / "db/llm/providers/alpha.toml"
    provider.write_text(provider.read_text().replace("temperature = 1.0", "temperature = 0.6"))
    draft = service.read()
    draft["document"]["providers"][0]["parameters"]["timeout_seconds"] = 42
    service.replace(draft["document"], draft["revision"])
    workspace.pack()
    merged = Endpoint(root).capture()["bundle"]["document"]
    assert merged["format_version"] == 3
    params = merged["providers"][0]["parameters"]
    assert params["temperature"] == 0.6 and params["timeout_seconds"] == 42
    assert merged["settings"]["tools"]["enabled_mode"] == "append"
    assert "discovery_mode" not in merged["settings"]["tools"]


def test_pack_cache_roundtrip_and_removal(workspace, project):
    _, service = project
    path = provider(workspace)
    edit(
        path, lambda p: p.update(protocol="openai_responses", responses_capability_pack_cache=True)
    )
    workspace.pack()
    assert service.read()["document"]["providers"][0]["responses_capability_pack_cache"] is True
    edit(path, lambda p: p.pop("responses_capability_pack_cache"))
    workspace.pack()
    assert "responses_capability_pack_cache" not in service.read()["document"]["providers"][0]


def test_subagents_role_nullable_overrides_roundtrip_and_three_way_merge(workspace, project):
    root, service = project
    draft = service.read()
    draft["document"]["settings"]["subagents"]["roles"] = {
        "archivist": {
            "enabled": True,
            "provider_id": "alpha",
            "model": "first",
            "reasoning_effort": "",
            "timeout_seconds": 15,
            "max_model_calls": None,
            "max_tool_calls": 5,
            "max_input_tokens": None,
            "max_total_tokens": None,
        },
    }
    service.replace(draft["document"], draft["revision"])

    # render_tree -> read_tree & qqconf unpack -> refresh must produce zero phantom diff
    workspace.unpack()
    subagents_toml = workspace.storage.directory / "db/llm/settings/subagents.toml"
    parsed_role = decode(parse(subagents_toml.read_bytes(), subagents_toml.name))["roles"][
        "archivist"
    ]
    assert "max_model_calls" not in parsed_role
    assert "max_input_tokens" not in parsed_role
    assert "max_total_tokens" not in parsed_role

    reloaded_role = read_tree(workspace.storage.directory).snapshot["document"]["settings"][
        "subagents"
    ]["roles"]["archivist"]
    assert reloaded_role == content.read(root)["document"]["settings"]["subagents"]["roles"][
        "archivist"
    ]
    assert reloaded_role["max_model_calls"] is None
    assert reloaded_role["max_input_tokens"] is None
    assert reloaded_role["max_total_tokens"] is None

    preview = workspace.refresh()
    assert preview["conflicts"] == []
    assert preview["workspace_changes"] == []
    assert preview["source_changes"] == []
    assert workspace.pack()["phase"] == "unchanged"

    # Web Admin updates a previously-None field: pack and unpack must not see false conflicts
    current = service.read()
    current["document"]["settings"]["subagents"]["roles"]["archivist"]["max_model_calls"] = 6
    service.replace(current["document"], current["revision"])

    after_source_edit = workspace.refresh()
    assert after_source_edit["conflicts"] == []
    assert after_source_edit["workspace_changes"] == []
    assert any(
        "subagents.roles.archivist.max_model_calls" in row.get("field", "")
        for row in after_source_edit["source_changes"]
    )
    workspace.unpack()
    assert (
        read_tree(workspace.storage.directory).snapshot["document"]["settings"]["subagents"][
            "roles"
        ]["archivist"]["max_model_calls"]
        == 6
    )

    # Independent concurrent edits (Web Admin sets max_input_tokens; workspace sets max_tool_calls)
    edit(subagents_toml, lambda s: s["roles"]["archivist"].update(max_tool_calls=8))
    current = service.read()
    current["document"]["settings"]["subagents"]["roles"]["archivist"]["max_input_tokens"] = 16000
    service.replace(current["document"], current["revision"])

    merge_preview = workspace.refresh()
    assert merge_preview["conflicts"] == []
    workspace.pack()

    merged_role = service.read()["document"]["settings"]["subagents"]["roles"]["archivist"]
    assert merged_role["max_model_calls"] == 6
    assert merged_role["max_tool_calls"] == 8
    assert merged_role["max_input_tokens"] == 16000
    assert merged_role["max_total_tokens"] is None
    assert workspace.refresh()["conflicts"] == []
    assert workspace.refresh()["workspace_changes"] == []
    assert workspace.refresh()["source_changes"] == []
