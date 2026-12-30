"""Regression tests for config_sync and configuration hardening (PR 1.17.5-A)."""

from __future__ import annotations

from copy import deepcopy
import json
import os
import subprocess
import sys
import uuid

import pytest

from quickquip.config_sync.bundle import digest as bundle_digest
from quickquip.config_sync.capture import read as capture_read
from quickquip.config_sync.compose import Compose
from quickquip.config_sync.compose_environment import resolve as resolve_compose_env
from quickquip.config_sync.deployment_worker import execute as worker_execute
from quickquip.config_sync.installation import Installation
from quickquip.config_sync.native import Native
from quickquip.config_sync.peers import Local
from quickquip.config_sync.session import Session
from quickquip.config_sync.state import State
from quickquip.config_sync.transport import SSHRemote
from quickquip.configuration import deployment as deploy_cfg, inventory, process_control
from quickquip.configuration.errors import ConfigError
from quickquip.configuration.inventory import entry
from quickquip.configuration.process_supervisor import Supervisor
from quickquip.llm.config_service import ConfigService


def _init_project(root, *, location="cloud", runtime="source"):
    root.mkdir(parents=True, exist_ok=True)
    service = ConfigService(root / "config/managed/config.db")
    service.initialize()
    (root / ".env").write_text(
        f"QUICKQUIP_DEPLOY_LOCATION={location}\n"
        f"QUICKQUIP_DEPLOY_RUNTIME={runtime}\n"
        "SECRET_TOKEN=super-secret-value\n",
        encoding="utf-8",
    )
    (root / "prod").mkdir(exist_ok=True)
    (root / "prod/sendkey.env").write_text("SENDKEY=sendkey-secret\n", encoding="utf-8")
    return service


def test_qqsync_state_isolated_in_dot_config_sync_and_secrets_scrubbed(tmp_path):
    left, right = tmp_path / "left", tmp_path / "right"
    local = _init_project(left)
    _init_project(right)
    session = Session(left, remote_factory=lambda *_: Local(right))
    assert session.run("push")["phase"] == "unchanged"

    doc = local.read()["document"]
    doc["settings"]["runtime"]["history_limit"] = 41
    local.replace(doc, 1)
    assert session.run("push")["phase"] == "confirmed"

    # Sensitive qqsync state must live under .config-sync/, never data/config-sync/qqsync/.
    assert not (left / "data/config-sync/qqsync").exists()
    assert not (right / "data/config-sync/qqsync").exists()
    client_path = left / ".config-sync/client.json"
    assert client_path.is_file()
    if os.name != "nt":
        assert ((left / ".config-sync").stat().st_mode & 0o777) == 0o700
        assert (client_path.stat().st_mode & 0o777) == 0o600
    client_text = client_path.read_text(encoding="utf-8")
    assert "super-secret-value" not in client_text
    assert "sendkey-secret" not in client_text
    client = json.loads(client_text)
    assert client["target"]["files"][".env"]["redacted"] is True
    assert "sha256" in client["target"]["files"][".env"]
    assert client["target"]["files"]["prod/sendkey.env"]["redacted"] is True

    op_files = list((right / ".config-sync/operations").glob("*.json"))
    assert len(op_files) == 1
    op_record = json.loads(op_files[0].read_text(encoding="utf-8"))
    assert op_record["phase"] == "confirmed"
    assert op_record["target"]["files"][".env"]["redacted"] is True
    assert op_record["before"]["snapshot"]["files"]["prod/sendkey.env"]["redacted"] is True
    assert "content" not in op_record["target"]["files"][".env"]


def test_legacy_qqsync_peers_migrated_and_cleaned_up(tmp_path):
    legacy = tmp_path / "data/config-sync/qqsync"
    legacy.mkdir(parents=True)
    peers = [{"route": {"host": "h", "root": "/r", "runtime": "docker"}, "base": {"files": {}}}]
    (legacy / "peers.json").write_text(json.dumps(peers), encoding="utf-8")
    (legacy / "client.json").write_text(json.dumps({"phase": "confirmed"}), encoding="utf-8")

    state = State(tmp_path / "data", private=tmp_path / ".config-sync")
    assert state.read("qqsync/peers.json") == peers
    assert (tmp_path / ".config-sync/peers.json").is_file()
    assert not legacy.exists()


def test_legacy_qqsync_migrates_in_flight_operation_and_scrubs_terminal(tmp_path):
    legacy = tmp_path / "data/config-sync/qqsync"
    legacy_ops = legacy / "operations"
    legacy_ops.mkdir(parents=True)
    active_op = "a" * 32
    done_op = "b" * 32
    (legacy_ops / f"{active_op}.json").write_text(
        json.dumps({"id": active_op, "phase": "installing"}), encoding="utf-8"
    )
    (legacy_ops / f"{done_op}.json").write_text(
        json.dumps(
            {
                "id": done_op,
                "phase": "confirmed",
                "target": {"files": {".env": entry(b"SECRET=leak\n")}},
            }
        ),
        encoding="utf-8",
    )
    (legacy / "client.json").write_text(
        json.dumps({"id": active_op, "phase": "installing"}), encoding="utf-8"
    )
    state = State(tmp_path / "data", private=tmp_path / ".config-sync")
    assert state.read("qqsync/client.json")["id"] == active_op
    assert state.read(f"qqsync/operations/{active_op}.json")["phase"] == "installing"
    scrubbed = state.read(f"qqsync/operations/{done_op}.json")
    assert scrubbed["target"]["files"][".env"]["redacted"] is True
    assert "content" not in scrubbed["target"]["files"][".env"]
    assert not legacy.exists()


def test_verify_and_recovered_are_idempotent_after_secret_scrubbing(tmp_path):
    previous = "20261025-000000-111111111111"
    old = tmp_path / "releases" / previous
    old.mkdir(parents=True)
    (tmp_path / "current").symlink_to(old, target_is_directory=True)
    (tmp_path / ".env").write_text(
        "QUICKQUIP_DEPLOY_LOCATION=cloud\nQUICKQUIP_DEPLOY_RUNTIME=docker\nPORT=5000\n",
        encoding="utf-8",
    )
    service = ConfigService(
        tmp_path / "config/managed/config.db", config_dir=old / "config", data_dir=tmp_path / "data"
    )
    service.initialize()
    receiver = Installation(tmp_path)
    before = capture_read(receiver.layout, "published")
    target = deepcopy(before["snapshot"])
    target["files"][".env"] = entry(b"QUICKQUIP_DEPLOY_LOCATION=cloud\nPORT=5001\n")
    op = uuid.uuid4().hex
    receiver.prepare(op, before, target, publish=True)
    receiver.install(op)
    receiver.verify(op)
    receiver.confirm(op)
    # Must remain idempotent even though SECRET_FILES are now scrubbed.
    assert receiver.verify(op)["phase"] == "confirmed"

    # Recovery path must also remain idempotent after scrubbing.
    op2 = uuid.uuid4().hex
    before2 = capture_read(receiver.layout, "published")
    target2 = deepcopy(before2["snapshot"])
    target2["files"][".env"] = entry(b"QUICKQUIP_DEPLOY_LOCATION=cloud\nPORT=5002\n")
    receiver.prepare(op2, before2, target2, publish=True)
    receiver.install(op2)
    receiver.restore(op2)
    receiver.recovered(op2)
    assert receiver.recovered(op2)["phase"] == "recovered"


def test_installation_and_deployment_worker_reject_tampered_target(tmp_path):
    previous = "20261025-000000-111111111111"
    release = "20261026-000000-222222222222"
    old, new = [tmp_path / "releases" / name for name in (previous, release)]
    old.mkdir(parents=True)
    new.mkdir()
    (tmp_path / "current").symlink_to(old, target_is_directory=True)
    (tmp_path / ".env").write_text(
        "QUICKQUIP_DEPLOY_LOCATION=cloud\nQUICKQUIP_DEPLOY_RUNTIME=docker\nPORT=5000\n",
        encoding="utf-8",
    )
    service = ConfigService(
        tmp_path / "config/managed/config.db", config_dir=old / "config", data_dir=tmp_path / "data"
    )
    service.initialize()
    receiver = Installation(tmp_path)
    before = capture_read(receiver.layout, "published")
    target = deepcopy(before["snapshot"])
    target["files"][".env"] = entry(b"QUICKQUIP_DEPLOY_LOCATION=cloud\nPORT=5001\n")
    op = uuid.uuid4().hex
    receiver.prepare(op, before, target, publish=True)

    # Tamper stored target on disk after prepare().
    record = receiver.read(op)
    record["target"]["files"][".env"] = entry(b"QUICKQUIP_DEPLOY_LOCATION=cloud\nPORT=9999\n")
    receiver.save(record)

    with pytest.raises(ConfigError) as exc:
        receiver.install(op)
    assert exc.value.code == "target_tampered"
    assert b"PORT=5000" in (tmp_path / ".env").read_bytes()

    with pytest.raises(ConfigError) as exc:
        worker_execute(tmp_path, previous, "bind-deployment", op, release)
    assert exc.value.code == "target_tampered"

    # Reject deployment records missing target_digest.
    record["target"] = target
    record.pop("target_digest", None)
    record["deployment"] = release
    receiver.save(record)
    with pytest.raises(ConfigError) as exc:
        worker_execute(tmp_path, previous, "stage", op, release)
    assert exc.value.code == "target_tampered"

    # Also verify caller-supplied target_digest mismatch is rejected even when record is intact.
    record["target_digest"] = bundle_digest(target)
    receiver.save(record)
    with pytest.raises(ConfigError) as exc:
        worker_execute(
            tmp_path, previous, "bind-deployment", op, release, target_digest="0" * 64
        )
    assert exc.value.code == "target_tampered"


def test_native_relaunch_ignores_untrusted_command_and_validates_root(tmp_path, monkeypatch):
    launched = []
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kwargs: launched.append(cmd))
    native = Native(tmp_path)
    native._relaunch(
        "bot",
        {
            "managed": True,
            "record": {
                "root": str(tmp_path.resolve()),
                "command": ["/bin/sh", "-c", "evil"],
            },
        },
    )
    assert launched == [[sys.executable, str(tmp_path.resolve() / "bot.py")]]

    native._relaunch(
        "web",
        {
            "managed": True,
            "record": {"root": str(tmp_path.resolve()), "command": ["evil"]},
        },
    )
    assert launched[-1] == [sys.executable, str(tmp_path.resolve() / "web_api.py")]

    with pytest.raises(ConfigError, match="another project"):
        native._relaunch(
            "bot",
            {"managed": True, "record": {"root": str(tmp_path / "other"), "command": ["x"]}},
        )
    with pytest.raises(ConfigError, match="Unknown service role"):
        native._relaunch("admin", {"managed": True, "record": {"root": str(tmp_path)}})


def test_process_control_starting_state_not_reported_running(tmp_path, monkeypatch):
    monkeypatch.setattr(process_control, "supervisor_running", lambda root, role: True)
    monkeypatch.setattr(process_control, "held", lambda path: False)
    monkeypatch.setattr(
        process_control,
        "read_control",
        lambda path: {
            "format": 1,
            "role": "bot",
            "id": "sup1",
            "root": str(tmp_path.resolve()),
            "state": "starting",
        },
    )
    assert process_control.status(tmp_path, "bot")["running"] is False


def test_supervisor_preserves_failed_state_in_finally(tmp_path, monkeypatch):
    with open(os.devnull, "r+b") as devnull:
        monkeypatch.setattr(sys, "stdin", devnull)
        monkeypatch.setattr(sys, "stdout", devnull)
        monkeypatch.setattr(sys, "stderr", devnull)
        sup = Supervisor(tmp_path, "bot", [sys.executable, "-c", "import sys; sys.exit(7)"])
        assert sup.run() == 7
    saved = process_control.read_control(
        process_control.control_path(tmp_path, "bot", "supervisor.json")
    )
    assert saved["state"] == "failed"


def test_compose_validates_pythonpath_mount_and_pauses_restarting(tmp_path):
    (tmp_path / ".env").write_text("PORT=5000\n", encoding="utf-8")
    (tmp_path / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
    controller = Compose(tmp_path)
    controller.runner = lambda *args: "sha256:" + "1" * 64 + "\n"

    bad_data_def = {
        "services": {
            "web-admin": {
                "image": "app:1",
                "environment": {"PYTHONPATH": "/app/src"},
                "volumes": [
                    {
                        "type": "bind",
                        "source": str(tmp_path / "data/evil"),
                        "target": "/app/src",
                    }
                ],
            }
        }
    }
    with pytest.raises(ConfigError) as exc:
        controller.image(bad_data_def)
    assert exc.value.code == "invalid_compose"

    bad_ext_def = {
        "services": {
            "web-admin": {
                "image": "app:1",
                "environment": {"PYTHONPATH": "/app/src"},
                "volumes": [
                    {
                        "type": "bind",
                        "source": str(tmp_path.parent / "outside"),
                        "target": "/app/src",
                    }
                ],
            }
        }
    }
    with pytest.raises(ConfigError) as exc:
        controller.image(bad_ext_def)
    assert exc.value.code == "invalid_compose"

    stopped = []

    def docker(command, *args):
        if command[1] == "ps":
            return "\n".join(
                json.dumps(
                    {
                        "ID": cid,
                        "State": state,
                        "Labels": "com.docker.compose.service=web-admin",
                    }
                )
                for cid, state in (("c1", "running"), ("c2", "restarting"), ("c3", "paused"))
            )
        stopped.extend(command[command.index("45") + 1 :])
        return ""

    controller.runner = docker
    controller.pause({"project": "p", "services": {"web-admin": {"running": True}}})
    assert set(stopped) == {"c1", "c2", "c3"}


def test_compose_web_ready_supports_uds(tmp_path):
    (tmp_path / ".env").write_text("PORT=5000\n", encoding="utf-8")
    (tmp_path / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
    controller = Compose(tmp_path)
    captured = []

    def fake_run(args, *a, **kw):
        captured.append(args)
        return "ready\n"

    controller.run = fake_run
    assert controller.web_ready() is True
    assert "WEB_ADMIN_UDS" in captured[0][-1]


def test_compose_environment_uses_posix_keys(tmp_path, monkeypatch):
    app = tmp_path / "app"
    (app / "prod").mkdir(parents=True)
    compose_path = app / "prod/docker-compose.yml"
    compose_path.write_text("services: {}\n", encoding="utf-8")
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **kw: subprocess.CompletedProcess(
            cmd,
            0,
            json.dumps({"name": "proj", "services": {"quickquip": {}, "web-admin": {}}}),
            "",
        ),
    )
    res = resolve_compose_env(
        {"root": str(app), "application": str(app), "compose": str(compose_path), "overrides": []},
        {".env": entry(b"PORT=5000\n"), "prod/docker-compose.yml": entry(b"services: {}\n")},
    )
    assert res["project"] == "proj"


def test_ssh_remote_sets_explicit_timeout(monkeypatch):
    captured = {}

    def fake_run(cmd, **kw):
        captured["timeout"] = kw.get("timeout")
        return subprocess.CompletedProcess(cmd, 0, "ok", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    remote = SSHRemote("prod-host", "/srv/app")
    assert remote._ssh("echo ok") == "ok"
    assert captured["timeout"] == 120


def test_inventory_masks_mode_and_deployment_rejects_double_slash_and_symlink(tmp_path):
    if os.name != "nt":
        cfg = tmp_path / "config"
        cfg.mkdir()
        target = cfg / "admins.toml"
        target.write_text("global_admins=[]\n", encoding="utf-8")
        os.chmod(target, 0o2644)
        files = inventory.read_files(tmp_path)
        assert files["config/admins.toml"]["mode"] == 0o644

    (tmp_path / ".env").write_text(
        "QUICKQUIP_DEPLOY_LOCATION=cloud\n"
        "QUICKQUIP_DEPLOY_RUNTIME=docker\n"
        "QUICKQUIP_DEPLOY_REMOTE_DIR=//\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="Invalid remote project root"):
        deploy_cfg.read(tmp_path)

    sym_root = tmp_path / "sym"
    sym_root.mkdir()
    (sym_root / ".env").symlink_to(tmp_path / ".env")
    with pytest.raises(ConfigError, match="symbolic link"):
        deploy_cfg.read(sym_root)


def test_compose_call_passes_root_user_when_sync_uid_present(tmp_path):
    (tmp_path / ".env").write_text("PORT=5000\n", encoding="utf-8")
    (tmp_path / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
    controller = Compose(tmp_path)
    controller.description["uid"] = 1000
    controller.description["gid"] = 1000
    controller.helper_image = "sha256:" + "2" * 64
    captured = []

    def fake_runner(command, environment, cwd, payload):
        captured.append(command)
        return json.dumps({"phase": "confirmed"})

    controller.runner = fake_runner
    assert controller.call("inspect", {"operation": "a" * 32}) == {"phase": "confirmed"}
    cmd = captured[0]
    assert "--network" in cmd
    assert cmd[cmd.index("--network") + 1] == "none"
    assert "--user" in cmd
    assert cmd[cmd.index("--user") + 1] == "0:0"
    assert "QUICKQUIP_SYNC_UID=1000" in cmd
    assert "QUICKQUIP_SYNC_GID=1000" in cmd


def test_two_domain_ownership_preserves_runtime_dirs_and_restores_host_files(tmp_path, monkeypatch):
    from quickquip.config_sync.host_files import runtime_owner_for
    from quickquip.config_sync.layout import Layout

    root = tmp_path / "proj"
    data_dir = root / "data"
    managed_dir = root / "config/managed"
    data_dir.mkdir(parents=True)
    managed_dir.mkdir(parents=True)
    (root / ".env").write_text("PORT=5000\n", encoding="utf-8")
    (root / "prod").mkdir()
    (root / "prod/docker-compose.yml").write_text("services: {}\n", encoding="utf-8")

    monkeypatch.setenv("QUICKQUIP_SYNC_UID", "1000")
    monkeypatch.setenv("QUICKQUIP_SYNC_GID", "1000")
    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)

    real_stat = os.stat
    data_key = str(data_dir.resolve())
    managed_key = str(managed_dir.resolve())

    class FakeStat:
        def __init__(self, base, uid, gid):
            self._base = base
            self.st_uid = uid
            self.st_gid = gid

        def __getattr__(self, name):
            return getattr(self._base, name)

    def fake_stat(path, *args, **kwargs):
        res = real_stat(path, *args, **kwargs)
        p = str(path)
        if p == data_key:
            return FakeStat(res, 10001, 10001)
        if p == managed_key:
            return FakeStat(res, 10002, 10002)
        return res

    monkeypatch.setattr(os, "stat", fake_stat)
    monkeypatch.setattr("pathlib.Path.stat", lambda self, *a, **kw: fake_stat(self, *a, **kw))

    assert runtime_owner_for(root, root / "data/config-sync/maintenance.json") == (10001, 10001)
    assert runtime_owner_for(root, root / "config/managed/config.db") == (10002, 10002)
    assert runtime_owner_for(root, root / ".env") == (1000, 1000)
    assert runtime_owner_for(root, root / ".config-sync/client.json") == (1000, 1000)

    chowns = {}
    fchowns = []
    monkeypatch.setattr(
        os, "chown", lambda p, u, g: chowns.__setitem__(str(p), (u, g)), raising=False
    )
    monkeypatch.setattr(os, "fchown", lambda fd, u, g: fchowns.append((u, g)), raising=False)

    state = State(data_dir, private=root / ".config-sync")
    state.write("maintenance.json", {"token": "t1"})
    assert fchowns[-1] == (10001, 10001)
    state.write("qqsync/client.json", {"phase": "confirmed"})
    assert fchowns[-1] == (1000, 1000)

    layout = Layout(root)
    before = {
        ".env": entry(b"PORT=5000\n", mode=(root / ".env").stat().st_mode & 0o777),
    }
    after = {
        ".env": entry(b"PORT=5001\n"),
        "data/rule_switch.json": entry(b"{}\n", mode=0o644),
        "config/managed/scheduled_messages.json": entry(b"[]\n", mode=0o644),
    }
    layout.install(before, after)
    assert chowns[str((root / ".env").resolve())] == (1000, 1000)
    assert chowns[str((root / "data/rule_switch.json").resolve())] == (10001, 10001)
    managed_sched = str((root / "config/managed/scheduled_messages.json").resolve())
    assert chowns[managed_sched] == (10002, 10002)


def test_restore_runtime_tree_chowns_locks_and_wal_without_following_symlinks(
    tmp_path, monkeypatch
):
    from quickquip.config_sync.host_files import restore_runtime_tree

    root = tmp_path / "proj"
    data_dir = root / "data"
    managed_dir = root / "config/managed"
    sync_dir = data_dir / "config-sync"
    svc_dir = data_dir / "qqconf/services"
    sync_dir.mkdir(parents=True)
    svc_dir.mkdir(parents=True)
    managed_dir.mkdir(parents=True)

    for rel in (
        "data/config-sync/write.lock",
        "data/config-sync/maintenance.json",
        "data/qqconf/services/bot.lock",
        "data/qqconf/services/web.lock",
        "data/config_runtime.db-wal",
        "config/managed/config.db-wal",
    ):
        (root / rel).write_bytes(b"x")

    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"secret")
    (data_dir / "config-sync/identity.json").symlink_to(outside)

    real_stat = os.stat
    data_key = str(data_dir.resolve())
    managed_key = str(managed_dir.resolve())

    class FakeStat:
        def __init__(self, base, uid, gid):
            self._base = base
            self.st_uid = uid
            self.st_gid = gid

        def __getattr__(self, name):
            return getattr(self._base, name)

    def fake_stat(path, *args, **kwargs):
        res = real_stat(path, *args, **kwargs)
        p = str(path)
        if p == data_key:
            return FakeStat(res, 10001, 10001)
        if p == managed_key:
            return FakeStat(res, 10002, 10002)
        return res

    monkeypatch.setenv("QUICKQUIP_SYNC_UID", "1000")
    monkeypatch.setenv("QUICKQUIP_SYNC_GID", "1000")
    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setattr(os, "stat", fake_stat)
    monkeypatch.setattr("pathlib.Path.stat", lambda self, *a, **kw: fake_stat(self, *a, **kw))

    chowns = {}

    def record_chown(path, uid, gid, **kwargs):
        chowns[str(path)] = (uid, gid, kwargs.get("follow_symlinks"))

    monkeypatch.setattr(os, "chown", record_chown, raising=False)
    restore_runtime_tree(root)

    for rel in (
        "data/config-sync/write.lock",
        "data/config-sync/maintenance.json",
        "data/qqconf/services/bot.lock",
        "data/qqconf/services/web.lock",
        "data/config_runtime.db-wal",
    ):
        assert chowns[str(root / rel)] == (10001, 10001, False)
    assert chowns[str(root / "config/managed/config.db-wal")] == (10002, 10002, False)
    assert str(root / "data/config-sync/identity.json") not in chowns
    assert str(outside) not in chowns


def test_runtime_owner_for_application_config_and_llm_about_and_shared_modes(tmp_path, monkeypatch):
    from quickquip.config_sync.host_files import restore_runtime_tree, runtime_owner_for

    root = tmp_path / "proj"
    data_dir = root / "data"
    env_dir = data_dir / "environment"
    sync_dir = data_dir / "config-sync"
    private_dir = root / ".config-sync"
    app_dir = root / "releases/20261226-000000-aaaaaaaaaaaa"
    (app_dir / "config").mkdir(parents=True)
    (app_dir / "llm_about").mkdir(parents=True)
    env_dir.mkdir(parents=True)
    sync_dir.mkdir(parents=True)
    private_dir.mkdir(parents=True)
    (sync_dir / "write.lock").write_bytes(b"")
    (sync_dir / "maintenance.json").write_bytes(b"{}")
    (env_dir / "active.json").write_bytes(b"{}")
    (private_dir / "client.json").write_bytes(b"{}")
    if os.name != "nt":
        os.chmod(private_dir, 0o700)
        os.chmod(private_dir / "client.json", 0o600)

    real_stat = os.stat
    data_key = str(data_dir.resolve())

    class FakeStat:
        def __init__(self, base, uid, gid):
            self._base = base
            self.st_uid = uid
            self.st_gid = gid

        def __getattr__(self, name):
            return getattr(self._base, name)

    def fake_stat(path, *args, **kwargs):
        res = real_stat(path, *args, **kwargs)
        if str(path) == data_key:
            return FakeStat(res, 10001, 10001)
        return res

    monkeypatch.setenv("QUICKQUIP_SYNC_UID", "1000")
    monkeypatch.setenv("QUICKQUIP_SYNC_GID", "1000")
    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setattr(os, "stat", fake_stat)
    monkeypatch.setattr("pathlib.Path.stat", lambda self, *a, **kw: fake_stat(self, *a, **kw))

    assert runtime_owner_for(root, app_dir / "config/llm.toml", application=app_dir) == (
        10001,
        10001,
    )
    assert runtime_owner_for(root, app_dir / "llm_about/persona.toml", application=app_dir) == (
        10001,
        10001,
    )
    assert runtime_owner_for(root, root / "config/tieba.toml") == (10001, 10001)
    assert runtime_owner_for(root, root / "llm_about/note.md") == (10001, 10001)
    assert runtime_owner_for(root, private_dir / "client.json", application=app_dir) == (
        1000,
        1000,
    )

    chmods = {}
    monkeypatch.setattr(os, "chown", lambda *a, **kw: None, raising=False)
    monkeypatch.setattr(
        os, "chmod", lambda p, m: chmods.__setitem__(str(p), m), raising=False
    )
    restore_runtime_tree(root)
    assert chmods[str(sync_dir)] == 0o2770
    assert chmods[str(env_dir)] == 0o2770
    assert chmods[str(sync_dir / "write.lock")] == 0o660
    assert chmods[str(sync_dir / "maintenance.json")] == 0o660
    assert chmods[str(env_dir / "active.json")] == 0o660
    assert str(private_dir) not in chmods
    assert str(private_dir / "client.json") not in chmods


def test_compose_web_ready_derives_dynamic_probe_host(tmp_path, monkeypatch):
    import http.client
    import socket
    import urllib.request

    (tmp_path / ".env").write_text("PORT=5000\n", encoding="utf-8")
    (tmp_path / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
    controller = Compose(tmp_path)
    scripts = []
    controller.run = lambda args, *a, **kw: scripts.append(args[-1]) or "ready\n"
    assert controller.web_ready() is True
    probe = scripts[0]

    # Exercise the generated probe script for bot.example.com and *.ops.example.com.
    seen_hosts = []

    class FakeResp:
        status = 401

        def read(self):
            return b""

    class FakeConn:
        def __init__(self, host, timeout=1):
            self.host = host
            self.timeout = timeout

        def request(self, method, path, headers=None):
            seen_hosts.append(("uds", self.host, (headers or {}).get("Host")))

        def getresponse(self):
            return FakeResp()

        def close(self):
            pass

    monkeypatch.setattr(http.client, "HTTPConnection", FakeConn)
    monkeypatch.setattr(socket, "socket", lambda *a, **kw: None)

    for allowed, expected in (
        ("bot.example.com", "bot.example.com"),
        ("*.ops.example.com", "probe.ops.example.com"),
        ("bot.example.com,localhost", "localhost"),
    ):
        monkeypatch.setenv("WEB_ADMIN_ALLOWED_HOSTS", allowed)
        monkeypatch.setenv("WEB_ADMIN_UDS", "/run/quickquip-web/web.sock")
        seen_hosts.clear()
        ns = {}
        exec(probe, ns)
        assert seen_hosts == [("uds", expected, expected)]

    monkeypatch.setenv("WEB_ADMIN_UDS", "")
    monkeypatch.setenv("WEB_ADMIN_ALLOWED_HOSTS", "bot.example.com")
    seen_req = []

    class FakeOpener:
        def open(self, req, timeout=1):
            seen_req.append(req.get_header("Host"))
            raise urllib.request.HTTPError(req.full_url, 401, "Unauthorized", {}, None)

    monkeypatch.setattr(urllib.request, "build_opener", lambda *a: FakeOpener())
    exec(probe, {})
    assert seen_req == ["bot.example.com"]
