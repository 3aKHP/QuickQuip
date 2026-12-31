"""Regression tests for identities.yaml retirement from qqconf/qqsync and vocab validation."""

from __future__ import annotations

from copy import deepcopy
import json

import pytest

from quickquip.config_sync import bundle as sync_bundle
from quickquip.config_sync.client import Synchronizer
from quickquip.config_sync.endpoint import Endpoint
from quickquip.config_sync.planning import plan
from quickquip.config_sync.rpc import execute
from quickquip.config_workspace import transactions
from quickquip.config_workspace.service import Workspace
from quickquip.configuration import inventory, snapshot
from quickquip.configuration.activity import service_guard
from quickquip.configuration.errors import ConfigError
from quickquip.configuration.files import write_json
from quickquip.configuration.validation import validate_asset_tree
from quickquip.llm.config_service import ConfigService


def _init_project(root):
    root.mkdir(parents=True, exist_ok=True)
    service = ConfigService(root / "config/managed/config.db", config_dir=root / "config")
    service.initialize()
    document = service.read()["document"]
    document["providers"] = [
        {
            "id": "alpha",
            "protocol": "openai",
            "base_url": "https://example.test/v1",
            "api_key_env": "SYNTHETIC_API_KEY",
            "default_model": "first",
            "models": [{"model": "first"}],
        }
    ]
    service.replace(document, 1)
    (root / ".env").write_text(
        'SYNTHETIC_API_KEY="secret"\n'
        "QUICKQUIP_DEPLOY_LOCATION=cloud\n"
        "QUICKQUIP_DEPLOY_RUNTIME=source\n",
        encoding="utf-8",
    )
    (root / ".env").chmod(0o600)
    (root / "config/chat_rules.toml").write_text("[defaults]\nweight=1\n", encoding="utf-8")
    for role in ("bot", "web"):
        with service_guard(root, role):
            pass
    return service


def _init_sync_endpoint(root):
    root.mkdir(parents=True, exist_ok=True)
    (root / "config").mkdir(parents=True, exist_ok=True)
    service = ConfigService(root / "config/managed/config.db", config_dir=root / "config")
    service.initialize()
    return Endpoint(root)


class _InProcessRemote:
    def __init__(self, endpoint):
        self.endpoint = endpoint
        self.host = "inprocess"
        self.root = str(endpoint.root)

    def call(self, action, body=None):
        return execute(self.endpoint, action, body or {})

    def start(self, operation, recover=False):
        if recover:
            self.endpoint.recover(operation, services_stopped=True)
            return
        self.endpoint.commit(operation)
        self.endpoint.wait(operation, timeout=5)

    def deployment_status(self, release):
        return "0"


def test_identities_yaml_removed_from_inventory_and_bundle_scope(tmp_path):
    assert not inventory.in_scope("llm_about/identities.yaml")
    assert not inventory.in_scope("llm_about/123456/identities.yaml")
    assert inventory.in_scope("llm_about/vocab.yaml")
    assert inventory.in_scope("llm_about/123456/vocab.yaml")

    assert not sync_bundle.in_scope("llm_about/identities.yaml")
    assert not sync_bundle.in_scope("llm_about/123456/identities.yaml")
    assert not sync_bundle.allowed("llm_about/identities.yaml")
    assert not sync_bundle.allowed("llm_about/123456/identities.yaml")
    assert sync_bundle.in_scope("llm_about/vocab.yaml")
    assert sync_bundle.in_scope("llm_about/123456/vocab.yaml")

    (tmp_path / "llm_about/123456").mkdir(parents=True)
    (tmp_path / "llm_about/identities.yaml").write_text("people:\n  - name: A\n", encoding="utf-8")
    (tmp_path / "llm_about/123456/identities.yaml").write_text(
        "people:\n  - name: B\n", encoding="utf-8"
    )
    (tmp_path / "llm_about/vocab.yaml").write_text("部分黑话解析:\n  梗: 解释\n", encoding="utf-8")
    (tmp_path / "llm_about/123456/vocab.yaml").write_text("{}\n", encoding="utf-8")

    inv_files = inventory.read_files(tmp_path)
    bundle_assets = sync_bundle.read_assets(tmp_path)
    for mapping in (inv_files, bundle_assets):
        assert "llm_about/identities.yaml" not in mapping
        assert "llm_about/123456/identities.yaml" not in mapping
        assert "llm_about/vocab.yaml" in mapping
        assert "llm_about/123456/vocab.yaml" in mapping

    # install_assets must never unlink existing identities.yaml files on disk.
    sync_bundle.install_assets(
        tmp_path, {"llm_about/vocab.yaml": bundle_assets["llm_about/vocab.yaml"]}
    )
    assert (tmp_path / "llm_about/identities.yaml").exists()
    assert (tmp_path / "llm_about/123456/identities.yaml").exists()
    assert not (tmp_path / "llm_about/123456/vocab.yaml").exists()


@pytest.mark.parametrize(
    "content",
    [
        "",
        "# 仅注释：本群暂无黑话\n# second comment\n",
        "{}\n",
        "部分黑话解析: {}\n",
        "部分黑话解析:\n  黑话A: 解释A\n",
        "核心成员:\n  张三: [老张] # 群友\n",
        "次核心成员:\n  李四: [老李]\n次核心成员追加:\n  王五: [小王]\n",
        "核心成员:\n  张三: [老张]\n部分黑话解析:\n  黑话B: 解释B\n",
    ],
)
def test_vocab_validation_lenient_accepts_empty_comments_and_legacy_sections(tmp_path, content):
    (tmp_path / "llm_about/123456").mkdir(parents=True)
    (tmp_path / "llm_about/vocab.yaml").write_text(content, encoding="utf-8")
    (tmp_path / "llm_about/123456/vocab.yaml").write_text(content, encoding="utf-8")
    # Retired identities.yaml is ignored even if unparseable or non-standard.
    (tmp_path / "llm_about/identities.yaml").write_text(":::not-validated:::\n", encoding="utf-8")
    (tmp_path / "llm_about/123456/identities.yaml").write_text("[]\n", encoding="utf-8")

    validate_asset_tree(tmp_path)


@pytest.mark.parametrize(
    "bad_content",
    [
        "unknown_section:\n  foo: bar\n",
        "- not_a_mapping\n",
        "部分黑话解析:\n  [unclosed\n",
    ],
)
def test_vocab_validation_still_rejects_invalid_vocab(tmp_path, bad_content):
    (tmp_path / "llm_about").mkdir(parents=True)
    (tmp_path / "llm_about/vocab.yaml").write_text(bad_content, encoding="utf-8")
    with pytest.raises(ConfigError) as exc_info:
        validate_asset_tree(tmp_path)
    assert exc_info.value.code == "invalid_asset"


def test_snapshot_and_bundle_validate_strip_retired_identities_but_reject_unknown(tmp_path):
    root = tmp_path / "proj"
    _init_project(root)
    snap = snapshot.read(root)
    legacy_entry = inventory.entry(b"people:\n  - name: Legacy\n", 0o600)
    snap["files"]["llm_about/identities.yaml"] = legacy_entry
    snap["files"]["llm_about/123456/identities.yaml"] = legacy_entry

    validated = snapshot.validate(snap)
    assert "llm_about/identities.yaml" not in validated["files"]
    assert "llm_about/123456/identities.yaml" not in validated["files"]

    bad_snap = deepcopy(validated)
    bad_snap["files"]["llm_about/not_numeric/identities.yaml"] = legacy_entry
    with pytest.raises(ConfigError) as exc_info:
        snapshot.validate(bad_snap)
    assert exc_info.value.code == "invalid_configuration"

    ep = _init_sync_endpoint(tmp_path / "ep")
    bundle = ep.capture()["bundle"]
    bundle["assets"]["llm_about/identities.yaml"] = legacy_entry
    bundle["assets"]["llm_about/123456/identities.yaml"] = legacy_entry

    validated_bundle = sync_bundle.validate_bundle(bundle)
    assert "llm_about/identities.yaml" not in validated_bundle["assets"]
    assert "llm_about/123456/identities.yaml" not in validated_bundle["assets"]

    bad_bundle = deepcopy(validated_bundle)
    bad_bundle["assets"]["llm_about/not_numeric/identities.yaml"] = legacy_entry
    with pytest.raises(ConfigError) as bundle_exc:
        sync_bundle.validate_bundle(bad_bundle)
    assert bundle_exc.value.code == "invalid_asset"


def test_sync_plan_and_client_strip_retired_identities_without_remote_delete(tmp_path):
    local = _init_sync_endpoint(tmp_path / "local")
    remote = _init_sync_endpoint(tmp_path / "remote")
    local_id = local.initialize_identity()["id"]
    remote_id = remote.initialize_identity()["id"]

    # Place real identities.yaml files on remote to ensure they are never unlinked.
    (remote.root / "llm_about/123456").mkdir(parents=True)
    (remote.root / "llm_about/identities.yaml").write_text(
        "people:\n  - name: RemoteGlobal\n", encoding="utf-8"
    )
    (remote.root / "llm_about/123456/identities.yaml").write_text(
        "people:\n  - name: RemoteGroup\n", encoding="utf-8"
    )

    legacy_global = inventory.entry(b"people:\n  - name: RemoteGlobal\n", 0o600)
    legacy_group = inventory.entry(b"people:\n  - name: RemoteGroup\n", 0o600)

    clean_local = local.capture()["bundle"]
    legacy_base = deepcopy(clean_local)
    legacy_base["assets"]["llm_about/identities.yaml"] = legacy_global
    legacy_base["assets"]["llm_about/123456/identities.yaml"] = legacy_group
    legacy_remote = deepcopy(legacy_base)

    # Direct three-way plan: local=None, remote==baseline must NOT emit a remote delete.
    planned = plan(legacy_base, clean_local, legacy_remote, mode="auto")
    assert planned["conflicts"] == []
    assert planned["changes"] == []
    assert "llm_about/identities.yaml" not in planned["bundle"]["assets"]
    assert "llm_about/123456/identities.yaml" not in planned["bundle"]["assets"]

    # Persisted baselines: local has legacy keys, remote has clean baseline (and vice versa).
    op_id = "1" * 32
    local.state.acknowledge(remote_id, legacy_base, op_id)
    remote.state.acknowledge(local_id, clean_local, op_id)

    sync = Synchronizer(local, _InProcessRemote(remote))
    preview, _, _ = sync.preview(mode="auto")
    assert preview["conflicts"] == []
    assert preview["changes"] == []
    assert "llm_about/identities.yaml" not in preview["bundle"]["assets"]
    assert "llm_about/123456/identities.yaml" not in preview["bundle"]["assets"]

    # Simulate an older v1.17 remote still returning identities.yaml in read() bundle & base.
    remote.state.acknowledge(local_id, legacy_base, "2" * 32)
    old_remote = _InProcessRemote(remote)
    original_call = old_remote.call

    def legacy_remote_call(action, body=None):
        resp = original_call(action, body)
        if action == "read":
            resp["bundle"] = deepcopy(legacy_remote)
            resp["base"] = deepcopy(legacy_base)
        return resp

    old_remote.call = legacy_remote_call
    sync_legacy_peer = Synchronizer(local, old_remote)
    preview_legacy, _, _ = sync_legacy_peer.preview(mode="auto")
    assert preview_legacy["conflicts"] == []
    assert preview_legacy["changes"] == []
    assert (remote.root / "llm_about/identities.yaml").exists()
    assert (remote.root / "llm_about/123456/identities.yaml").exists()


def test_workspace_strips_retired_identities_from_state_and_candidate_without_deleting_disk(
    tmp_path,
):
    root = tmp_path / "proj"
    _init_project(root)
    (root / "llm_about/123456").mkdir(parents=True)
    (root / "llm_about/identities.yaml").write_text(
        "people:\n  - name: LiveGlobal\n", encoding="utf-8"
    )
    (root / "llm_about/123456/identities.yaml").write_text(
        "people:\n  - name: LiveGroup\n", encoding="utf-8"
    )
    (root / "llm_about/vocab.yaml").write_text("{}\n", encoding="utf-8")

    ws = Workspace(root=root)
    ws.unpack()

    # Inject legacy identities.yaml into persisted state.json (base & packed) and workspace tree.
    legacy_global = inventory.entry(b"people:\n  - name: LiveGlobal\n", 0o600)
    legacy_group = inventory.entry(b"people:\n  - name: LiveGroup\n", 0o600)
    state_path = ws.storage.private / "state.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["base"]["files"]["llm_about/identities.yaml"] = legacy_global
    state["base"]["files"]["llm_about/123456/identities.yaml"] = legacy_group
    state["packed"] = deepcopy(state["base"])
    write_json(state_path, state)

    (ws.storage.directory / "llm_about/123456").mkdir(parents=True, exist_ok=True)
    (ws.storage.directory / "llm_about/identities.yaml").write_text(
        "people:\n  - name: OldUnpacked\n", encoding="utf-8"
    )

    refreshed = ws.refresh()
    assert refreshed["conflicts"] == []
    assert refreshed["source_changes"] == []
    assert refreshed["workspace_changes"] == []
    assert refreshed["write_changes"] == []

    packed = ws.pack()
    assert packed["phase"] == "unchanged"
    # On-disk identities.yaml must NOT be deleted.
    assert (root / "llm_about/identities.yaml").read_text(encoding="utf-8") == (
        "people:\n  - name: LiveGlobal\n"
    )
    assert (root / "llm_about/123456/identities.yaml").read_text(encoding="utf-8") == (
        "people:\n  - name: LiveGroup\n"
    )
    saved_state = ws.storage.state()
    assert "llm_about/identities.yaml" not in saved_state["base"]["files"]
    assert "llm_about/123456/identities.yaml" not in saved_state["base"]["files"]

    # Local mode candidate.json containing legacy identities.yaml in base/managed/deleted_files.
    env_path = root / ".env"
    env_path.write_text(
        env_path.read_text(encoding="utf-8").replace("LOCATION=cloud", "LOCATION=local"),
        encoding="utf-8",
    )
    ws.unpack()
    with service_guard(root, "web"):
        (ws.storage.directory / "llm_about/vocab.yaml").write_text(
            "部分黑话解析:\n  测试梗: 测试含义\n", encoding="utf-8"
        )
        res = ws.pack()
    assert res["destination"] == "candidate"

    candidate_manifest_path = root / ".config-staging/candidate.json"
    manifest = json.loads(candidate_manifest_path.read_text(encoding="utf-8"))
    manifest["base"]["files"]["llm_about/identities.yaml"] = legacy_global
    manifest["base"]["files"]["llm_about/123456/identities.yaml"] = legacy_group
    manifest["managed_files"].append("llm_about/identities.yaml")
    manifest["deleted_files"].append("llm_about/123456/identities.yaml")
    write_json(candidate_manifest_path, manifest)

    normalized_manifest = transactions.read_candidate_manifest(candidate_manifest_path)
    assert "llm_about/identities.yaml" not in normalized_manifest["base"]["files"]
    assert "llm_about/123456/identities.yaml" not in normalized_manifest["base"]["files"]
    assert "llm_about/identities.yaml" not in normalized_manifest["managed_files"]
    assert "llm_about/123456/identities.yaml" not in normalized_manifest["deleted_files"]

    refreshed_local = ws.refresh()
    assert refreshed_local["candidate_present"] is True
    assert refreshed_local["candidate_stale"] is False
    assert refreshed_local["candidate_matches_workspace"] is True

    with service_guard(root, "web"):
        assert ws.pack()["phase"] == "unchanged"
    assert (root / "llm_about/identities.yaml").exists()
    assert (root / "llm_about/123456/identities.yaml").exists()


def test_recover_source_ignores_retired_identities_in_legacy_receipt(tmp_path):
    root = tmp_path / "proj"
    _init_project(root)
    (root / "llm_about").mkdir(parents=True)
    id_file = root / "llm_about/identities.yaml"
    id_file.write_text("people:\n  - name: KeepMe\n", encoding="utf-8")

    ws = Workspace(root=root)
    ws.unpack()
    before_files = inventory.read_files(root)
    legacy_entry = inventory.entry(b"people:\n  - name: OldReceipt\n", 0o600)
    db_bytes = inventory.entry((root / "config/managed/config.db").read_bytes(), 0o600)
    write_json(
        root / "data/qqconf/active.json",
        {
            "workspace": str(ws.storage.directory),
            "state_after": {"receipt": "uncommitted"},
            "files_before": {**before_files, "llm_about/identities.yaml": legacy_entry},
            "files_after": before_files,
            "db_before": db_bytes,
            "db_after": db_bytes,
        },
    )

    transactions.recover_source(root, ws.storage)
    assert not (root / "data/qqconf/active.json").exists()
    # Must NOT overwrite or delete the live identities.yaml even though receipt had OldReceipt.
    assert id_file.read_text(encoding="utf-8") == "people:\n  - name: KeepMe\n"
