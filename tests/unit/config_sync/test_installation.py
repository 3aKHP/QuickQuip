"""Receiver transactions preserve drafts, stopped state and unrelated runtime progress."""

from copy import deepcopy
import json
import uuid

import pytest

from quickquip.config_sync.capture import read
from quickquip.config_sync.installation import Installation
from quickquip.configuration.activity import service_guard, stopped_service
from quickquip.configuration.errors import ConfigError
from quickquip.configuration.inventory import entry
from quickquip.llm.config_service import ConfigService
from quickquip.llm.config_store import project_document


@pytest.fixture
def receiver(tmp_path):
    service = ConfigService(tmp_path / "config/managed/config.db")
    service.initialize()
    (tmp_path / ".env").write_text(
        "QUICKQUIP_DEPLOY_LOCATION=local\nQUICKQUIP_DEPLOY_RUNTIME=source\n", encoding="utf-8"
    )
    return Installation(tmp_path), service


def test_offline_install_rebases_draft_and_preserves_history_and_runtime_on_restore(receiver):
    install, service = receiver
    draft = service.read()["document"]
    draft["settings"]["runtime"]["memory_limit"] = 17
    service.replace(draft, 1, note="unfinished edits")
    before = read(install.layout, "published")
    target = deepcopy(before["snapshot"])
    target["document"]["settings"]["runtime"]["history_limit"] = 19
    target["text_modes"] = {"123456789": "safe"}
    target["files"]["config/admins.toml"] = entry(b"superusers=[]\n")
    operation = uuid.uuid4().hex
    install.prepare(operation, before, target, publish=True)
    install.install(operation)
    install.verify(operation)
    assert service.read("published")["document"] == target["document"]
    assert service.read()["document"]["settings"]["runtime"]["memory_limit"] == 17
    assert service.read()["document"]["settings"]["runtime"]["history_limit"] == 19
    # Runtime task history must survive recovery, including records written after installation.
    with service.execution.connect(write=True) as connection:
        connection.execute(
            "INSERT INTO config_operations(id,request_id,kind,target_revision,status,stage,payload,"
            "created_at,updated_at) VALUES('other','other','probe',1,"
            "'succeeded','finished','{}',1,1)"
        )
    install.restore(operation)
    install.recovered(operation)
    assert read(install.layout, "published")["snapshot"] == before["snapshot"]
    assert service.read()["document"] == before["draft"]
    assert service.tasks.get("other")["status"] == "succeeded"
    with service.store.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM config_revisions").fetchone()[0] > 2
    assert not (install.root / "data/config-sync/maintenance.json").exists()


def test_retry_after_files_written_and_pin_saved_is_idempotent(receiver, monkeypatch):
    install, service = receiver
    before = read(install.layout, "published")
    target = deepcopy(before["snapshot"])
    target["document"]["settings"]["runtime"]["history_limit"] = 19
    target["files"]["config/admins.toml"] = entry(b"superusers=[]\n")
    operation = uuid.uuid4().hex
    install.prepare(operation, before, target, publish=True)
    original = ConfigService.publish_offline

    def interrupted(*args, **kwargs):
        raise OSError("interrupted before publication")

    monkeypatch.setattr(ConfigService, "publish_offline", interrupted)
    with pytest.raises(OSError):
        install.install(operation)
    with pytest.raises(ConfigError, match="Repeat qqsync"):
        with service_guard(install.root, "bot"):
            pass
    monkeypatch.setattr(ConfigService, "publish_offline", original)
    install.install(operation)
    install.install(operation)
    install.verify(operation)
    install.confirm(operation)
    assert read(install.layout, "published")["snapshot"] == target
    assert len(service.tasks.list()) == 1
    with service_guard(install.root, "bot"):
        pass


def test_independent_draft_conflict_is_reported_before_any_file_write(receiver):
    install, service = receiver
    draft = service.read()["document"]
    draft["settings"]["runtime"]["history_limit"] = 31
    service.replace(draft, 1)
    before = read(install.layout, "published")
    target = deepcopy(before["snapshot"])
    target["document"]["settings"]["runtime"]["history_limit"] = 19
    with pytest.raises(ConfigError) as error:
        install.prepare(uuid.uuid4().hex, before, target, publish=True)
    assert error.value.code == "draft_conflict"
    assert read(install.layout, "published") == before
    assert not (install.root / "data/config-sync/maintenance.json").exists()


@pytest.mark.parametrize("phase", ["installed", "restored"])
def test_retry_finishes_start_fence_after_completion_receipt(receiver, monkeypatch, phase):
    install, _ = receiver
    before = read(install.layout, "published")
    target = deepcopy(before["snapshot"])
    target["document"]["settings"]["runtime"]["history_limit"] = 19
    operation = uuid.uuid4().hex
    install.prepare(operation, before, target, publish=True)
    marker = install._marker

    def interrupt(record, **kwargs):
        if record["phase"] == phase:
            raise OSError("lost start-fence acknowledgement")
        marker(record, **kwargs)

    monkeypatch.setattr(install, "_marker", interrupt)
    if phase == "restored":
        install.install(operation)
    method = install.install if phase == "installed" else install.restore
    with pytest.raises(OSError):
        method(operation)
    monkeypatch.setattr(install, "_marker", marker)
    method(operation)
    with service_guard(install.root, "bot"):
        pass


def test_recovery_reuses_committed_revision_with_an_independent_draft(receiver, monkeypatch):
    install, service = receiver
    draft = service.read()["document"]
    draft["settings"]["runtime"]["memory_limit"] = 17
    service.replace(draft, 1)
    before = read(install.layout, "published")
    target = deepcopy(before["snapshot"])
    target["document"]["settings"]["runtime"]["history_limit"] = 19
    operation = uuid.uuid4().hex
    install.prepare(operation, before, target, publish=True)
    install.install(operation)
    save = install.save

    def interrupt(record):
        if record["phase"] == "restored":
            raise OSError("lost recovery acknowledgement")
        save(record)

    monkeypatch.setattr(install, "save", interrupt)
    with pytest.raises(OSError):
        install.restore(operation)
    revision = service.read("published")["revision"]
    monkeypatch.setattr(install, "save", save)
    install.restore(operation)
    install.recovered(operation)
    assert service.read("published")["revision"] == revision
    assert service.read()["document"] == before["draft"]


def test_preparation_establishes_ownership_before_receipt_can_be_interrupted(receiver, monkeypatch):
    install, service = receiver
    before = read(install.layout, "published")
    target = deepcopy(before["snapshot"])
    target["document"]["settings"]["runtime"]["history_limit"] = 19
    operation = uuid.uuid4().hex
    save = install.save
    monkeypatch.setattr(install, "save", lambda _: (_ for _ in ()).throw(OSError("crash")))
    with pytest.raises(OSError):
        install.prepare(operation, before, target, publish=True)
    with pytest.raises(ConfigError) as error:
        service.update_group_override("123456789", history_limit=33)
    assert error.value.code == "configuration_busy"
    monkeypatch.setattr(install, "save", save)
    install.prepare(operation, before, target, publish=True)
    install.install(operation)
    install.verify(operation)
    install.confirm(operation)


@pytest.mark.parametrize("publish", [False, True])
def test_install_and_restore_handle_legacy_snapshot_missing_runtime_defaults(receiver, publish):
    install, service = receiver
    doc = service.read()["document"]
    doc["providers"] = [
        {
            "id": "demo",
            "protocol": "openai",
            "enabled": True,
            "base_url": "https://example.test/v1",
            "api_key_env": "DEMO_KEY",
            "default_model": "gpt-demo",
            "fallback_urls": [],
            "headers": {},
            "client_fingerprint": "default",
            "parameters": {},
            "models": [{"model": "gpt-demo", "enabled": True, "parameters": {}}],
            "aliases": [],
        }
    ]

    prepared = service.prepare_deployment(doc, 1)
    with stopped_service(install.root, "bot") as stopped:
        service.publish_offline(prepared["revision"], "seed", stopped)

    legacy = service.read()["document"]
    legacy["settings"]["runtime"].pop("group_max_concurrency", None)
    legacy["providers"][0].pop("max_concurrency", None)
    raw = json.dumps(legacy, ensure_ascii=False)

    with service.store.connect(write=True) as conn:
        conn.execute("UPDATE config_meta SET document=? WHERE singleton=1", (raw,))
        project_document(conn, legacy)
    with service.execution.connect(write=True) as conn:
        conn.execute(
            "INSERT INTO execution_snapshots(revision, document, created_at) VALUES(99, ?, 1.0)",
            (raw,),
        )
        conn.execute("UPDATE publication SET published_revision=99 WHERE singleton=1")

    raw_stored = service.read()["document"]
    assert "group_max_concurrency" not in raw_stored["settings"]["runtime"]
    assert "max_concurrency" not in raw_stored["providers"][0]
    source = "published" if publish else "draft"
    before = read(install.layout, source)
    assert "group_max_concurrency" in before["draft"]["settings"]["runtime"]
    assert "group_max_concurrency" in before["published"]["settings"]["runtime"]
    assert "max_concurrency" not in before["snapshot"]["document"]["providers"][0]

    target = deepcopy(before["snapshot"])
    target["document"]["settings"]["runtime"]["history_limit"] = 25
    operation = uuid.uuid4().hex
    install.prepare(operation, before, target, publish=publish)
    install.install(operation)
    install.verify(operation)
    install.restore(operation)
    install.recovered(operation)
    assert not (install.root / "data/config-sync/maintenance.json").exists()
    assert service.read()["document"]["providers"][0]["max_concurrency"] is None

    op2 = uuid.uuid4().hex
    before2 = read(install.layout, source)
    install.prepare(op2, before2, target, publish=publish)
    install.install(op2)
    install.verify(op2)
    install.confirm(op2)
    assert service.read()["document"]["settings"]["runtime"]["history_limit"] == 25

    # 绕过维护锁的真实外部草稿修改仍应被 install 拒绝。
    op3 = uuid.uuid4().hex
    before3 = read(install.layout, source)
    target3 = deepcopy(before3["snapshot"])
    target3["document"]["settings"]["runtime"]["history_limit"] = 30
    install.prepare(op3, before3, target3, publish=publish)
    edited = service.read()["document"]
    edited["settings"]["runtime"]["memory_limit"] = 42
    edited_raw = json.dumps(edited, ensure_ascii=False)
    with service.store.connect(write=True) as conn:
        conn.execute("UPDATE config_meta SET document=? WHERE singleton=1", (edited_raw,))
        project_document(conn, edited)
    with pytest.raises(ConfigError) as exc:
        install.install(op3)
    assert exc.value.code == "revision_conflict"


def test_verify_and_recovered_release_write_lock_during_wait_loaded(receiver, monkeypatch):
    from filelock import FileLock
    from quickquip.llm import config_wait

    install, service = receiver
    before = read(install.layout, "published")
    target = deepcopy(before["snapshot"])
    target["document"]["settings"]["runtime"]["history_limit"] = 22
    operation = uuid.uuid4().hex
    install.prepare(operation, before, target, publish=True)
    install.install(operation)
    lock_path = install.root / "data/config-sync/write.lock"
    observed = []

    def check_unlocked(*args, **kwargs):
        with FileLock(str(lock_path), timeout=0):
            observed.append("unlocked")

    monkeypatch.setattr(config_wait, "wait_loaded", check_unlocked)
    install.verify(operation, running=True)
    install.restore(operation)
    install.recovered(operation, running=True)
    assert observed == ["unlocked", "unlocked"]


def test_verify_compares_sparse_document_and_draft_with_same_document(receiver):
    install, service = receiver
    before = read(install.layout, "published")
    target = deepcopy(before["snapshot"])
    target["document"]["settings"]["runtime"]["history_limit"] = 24
    # Simulate a sparse document missing a default field that restore_runtime_defaults fills.
    target["document"]["settings"]["runtime"].pop("group_max_concurrency", None)
    operation = uuid.uuid4().hex
    install.prepare(operation, before, target, publish=True)
    # Also persist the sparse draft into record to verify verify() tolerates sparse drafts.
    with install.owned(operation) as record:
        record["draft"].get("settings", {}).get("runtime", {}).pop("group_max_concurrency", None)
        install.save(record)
    install.install(operation)
    assert install.verify(operation)["phase"] == "installed"


def test_verify_handles_sparse_recalled_visible_to_llm(receiver):
    install, _ = receiver
    before = read(install.layout, "published")
    target = deepcopy(before["snapshot"])
    target["document"].setdefault("settings", {}).setdefault("group_history", {})[
        "recalled_visible_to_llm"
    ] = True
    operation = uuid.uuid4().hex
    install.prepare(operation, before, target, publish=True)
    install.install(operation)
    # Omitted vs True compares equal under _same_document().
    assert install.verify(operation)["phase"] == "installed"

    # False vs True must fail verification with revision_conflict on document.
    with install.owned(operation) as record:
        record["target"]["document"].setdefault("settings", {}).setdefault(
            "group_history", {}
        )["recalled_visible_to_llm"] = False
        install.save(record)
    with pytest.raises(ConfigError) as exc:
        install.verify(operation)
    assert exc.value.code == "revision_conflict"
    assert "document" in exc.value.details["fields"]
