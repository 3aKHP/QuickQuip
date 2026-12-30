"""Regression tests for deploy-state.py, remote-deploy-v4.sh, cron_check_bot.sh and host_metrics."""

from __future__ import annotations

import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys

import pytest

PROJECT = Path(__file__).resolve().parents[3]
STATE_PATH = PROJECT / "scripts/deploy/server/deploy-state.py"
DEPLOY_SH = PROJECT / "scripts/deploy/server/remote-deploy-v4.sh"
CRON_CHECK = PROJECT / "scripts/ops/cron_check_bot.sh"
HOST_METRICS = PROJECT / "scripts/ops/host_metrics_collector.py"
STATE = runpy.run_path(str(STATE_PATH))

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux host script tests")


def test_deploy_state_rejects_parent_symlink_escape(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "prod").symlink_to(outside, target_is_directory=True)

    with pytest.raises(ValueError, match="symlink"):
        STATE["checked_path"](root, "prod/sendkey.env")

    incoming = tmp_path / "incoming"
    (incoming / "shared/prod").mkdir(parents=True)
    (incoming / "shared/prod/sendkey.env").write_text("SENDKEY=1\n", encoding="utf-8")
    (incoming / "candidate-compose.json").write_text(
        json.dumps({"services": {"quickquip": {}}}), encoding="utf-8"
    )
    with pytest.raises(ValueError, match="symlink"):
        STATE["snapshot_shared"](root, incoming, incoming / "backup")


def test_remote_deploy_stops_prev_before_snapshot_and_skips_hardlinks_for_config(tmp_path):
    old = "20260907-010000-aaaaaaaaaaaa"
    new = "20260907-020000-bbbbbbbbbbbb"
    root = tmp_path / "server"
    root.mkdir()
    (root / ".env").write_text("TOKEN=old\n", encoding="utf-8")
    (root / "prod").mkdir()
    (root / "prod/sendkey.env").write_text(
        f"ONEBOT_STATUS_API_URL=$(touch {tmp_path / 'pwn'})\n",
        encoding="utf-8",
    )
    inbox = root / ".deploy/incoming" / new
    inbox.mkdir(parents=True)
    shutil.copyfile(STATE_PATH, inbox / "deploy-state.py")
    shutil.copyfile(DEPLOY_SH, inbox / "remote-deploy-v4.sh")
    tree = inbox / "tree"
    (tree / "prod").mkdir(parents=True)
    (tree / "prod/docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
    (tree / "config").mkdir()
    (tree / "config/admins.toml").write_text("global_admins=[]\n", encoding="utf-8")
    (tree / "llm_about").mkdir()
    (tree / "llm_about/vocab.yaml").write_text("terms: []\n", encoding="utf-8")
    shared = inbox / "shared"
    shared.mkdir()
    (shared / ".env").write_text("TOKEN=new\n", encoding="utf-8")

    old_dir = root / "releases" / old
    (old_dir / "prod").mkdir(parents=True)
    (old_dir / "prod/docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
    for rel, content in (
        ("config/admins.toml", "global_admins=[]\n"),
        ("llm_about/vocab.yaml", "terms: []\n"),
    ):
        p = old_dir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        p.chmod(0o644)
        src = tree / rel
        src.chmod(0o644)
        st = p.stat()
        os.utime(src, ns=(st.st_atime_ns, st.st_mtime_ns))
    (root / "current").symlink_to(f"releases/{old}")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text(
        f"#!{sys.executable}\n"
        """
import json, os, pathlib, sys
args = sys.argv[1:]
root = pathlib.Path(os.environ["TEST_ROOT"])
with (root / "calls").open("a") as log:
    log.write(json.dumps(args) + "\\n")
if args[0] == "compose":
    if "config" in args:
        if "--images" in args:
            print("quickquip-app:test")
        elif "--format" in args:
            print(json.dumps({"services": {"quickquip": {"environment": {}}}}))
    elif "ps" in args:
        print("cid")
    elif "logs" in args:
        print("Bot 123456 connected")
elif args[0] == "inspect":
    print("true")
"""
    )
    docker.chmod(0o700)
    result = subprocess.run(
        ["bash", str(inbox / "remote-deploy-v4.sh"), str(root), new, "4", "deploy"],
        env=dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}", TEST_ROOT=str(root)),
        text=True,
        capture_output=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert not (tmp_path / "pwn").exists()
    hm_dir = root / "data" / "host_metrics"
    assert hm_dir.is_dir()
    assert (hm_dir.stat().st_mode & 0o777) == 0o755
    # Freshly created data/, config/, and config/managed/ must be 0755 (not 0700 under umask 077).
    assert ((root / "data").stat().st_mode & 0o777) == 0o755
    assert ((root / "config").stat().st_mode & 0o777) == 0o755
    assert ((root / "config" / "managed").stat().st_mode & 0o777) == 0o755
    # config/ and llm_about/ must NOT share inodes across releases.
    for rel in ("config/admins.toml", "llm_about/vocab.yaml"):
        assert (root / "releases" / new / rel).stat().st_ino != (
            root / "releases" / old / rel
        ).stat().st_ino
    # Stop of previous release must happen before applying new release.
    calls = [json.loads(line) for line in (root / "calls").read_text().splitlines()]
    stop_idx = next(i for i, c in enumerate(calls) if "stop" in c and old in " ".join(c))
    up_idx = next(i for i, c in enumerate(calls) if "up" in c and new in " ".join(c))
    assert stop_idx < up_idx


def test_remote_deploy_tightens_existing_group_writable_sqlite_dirs(tmp_path):
    """Pre-existing 0775 data/ and config/managed/ must lose group/other write even on same-UID."""
    root = tmp_path / "server"
    (root / "data").mkdir(parents=True)
    (root / "config" / "managed").mkdir(parents=True)
    (root / "data").chmod(0o775)
    (root / "config" / "managed").chmod(0o775)
    (root / "skills").mkdir()
    uid, gid = os.getuid(), os.getgid()
    script_text = DEPLOY_SH.read_text(encoding="utf-8")
    body = script_text.split("prepare_runtime_dirs() {", 1)[1].split(
        "\ncleanup_root_socket_volumes() {", 1
    )[0]
    harness = (
        "set -euo pipefail\n"
        "umask 077\n"
        f"Root={str(root)!r}\n"
        "OriginalCurrent=''\n"
        "step() { echo \"$*\"; }\n"
        "fail() { echo \"FAIL: $*\" >&2; exit 1; }\n"
        "compose_mounts_target() { return 1; }\n"
        "ensure_shared_skills_dir() { mkdir -p \"$Root/skills\"; }\n"
        f"prepare_runtime_dirs() {{{body}\n"
        f"prepare_runtime_dirs '{uid}:{gid}' 'rel1'\n"
    )
    proc = subprocess.run(["bash", "-c", harness], capture_output=True, text=True, timeout=10)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert ((root / "data").stat().st_mode & 0o022) == 0
    assert ((root / "config" / "managed").stat().st_mode & 0o022) == 0
    assert ((root / "data" / "host_metrics").stat().st_mode & 0o777) == 0o755


def test_remote_deploy_restores_preexisting_dir_modes_on_failed_upgrade(tmp_path):
    """Rolling back a failed upgrade restores pre-existing data/ mode for legacy collector."""
    root = tmp_path / "server"
    old = "20260907-010000-aaaaaaaaaaaa"
    new = "20260907-020000-bbbbbbbbbbbb"
    (root / "releases" / old / "prod").mkdir(parents=True)
    (root / "releases" / old / "prod/docker-compose.yml").write_text("services: {}\n")
    (root / "current").symlink_to(f"releases/{old}")
    (root / ".env").write_text("PORT=5000\n")
    (root / "prod").mkdir()
    (root / "prod/docker-compose.yml").write_text("services: {}\n")
    (root / "scripts/ops").mkdir(parents=True)
    (root / "scripts/ops/host_metrics_collector.py").write_text("# legacy 1.17.6 collector\n")
    (root / "data").mkdir(parents=True)
    (root / "data").chmod(0o775)
    (root / "config" / "managed").mkdir(parents=True)
    (root / "config" / "managed").chmod(0o775)
    (root / "skills").mkdir()

    inbox = root / ".deploy/incoming" / new
    (inbox / "tree/prod").mkdir(parents=True)
    (inbox / "tree/prod/docker-compose.yml").write_text("services: {}\n")
    (inbox / "shared/scripts/ops").mkdir(parents=True)
    (inbox / "shared/prod").mkdir(parents=True)
    (inbox / "shared/.env").write_text("PORT=5000\n")
    (inbox / "shared/prod/docker-compose.yml").write_text("services: {}\n")
    (inbox / "shared/scripts/ops/host_metrics_collector.py").write_text("# new 1.17.7 collector\n")
    shutil.copy2(STATE_PATH, inbox / "deploy-state.py")
    shutil.copy2(DEPLOY_SH, inbox / "remote-deploy-v4.sh")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    compose_cfg = json.dumps(
        {
            "services": {
                "quickquip": {
                    "image": "quickquip-app:test",
                    "build": {"context": "."},
                    "environment": {},
                },
                "web-admin": {"image": "quickquip-app:test", "environment": {}},
            }
        }
    )
    # Fail up on candidate while succeeding on previous release so rollback completes.
    docker.write_text(
        f"""#!{sys.executable}
import sys
args = sys.argv[1:]
if args[:1] == ["compose"]:
    if "config" in args:
        if "--images" in args:
            print("quickquip-app:test")
        elif "--services" in args:
            print("quickquip\\nweb-admin")
        elif "--format" in args:
            print({compose_cfg!r})
    elif "up" in args and "{new}" in " ".join(args):
        sys.exit(1)
    elif "ps" in args:
        print("cid")
    elif "logs" in args:
        print("Bot 123456 connected")
elif args[0] == "inspect":
    print("true")
"""
    )
    docker.chmod(0o700)
    result = subprocess.run(
        ["bash", str(inbox / "remote-deploy-v4.sh"), str(root), new, "4", "deploy"],
        env=dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}", DEPLOY_HEALTH_TIMEOUT="5"),
        text=True,
        capture_output=True,
        timeout=20,
    )
    assert result.returncode != 0
    assert "RECOVERY SUCCEEDED" in result.stdout
    assert "legacy 1.17.6 collector" in (
        root / "scripts/ops/host_metrics_collector.py"
    ).read_text(encoding="utf-8")
    assert ((root / "data").stat().st_mode & 0o777) == 0o775
    assert ((root / "config" / "managed").stat().st_mode & 0o777) == 0o775

    # Interrupted deployment recovery reads persisted tightened_modes from transaction.json
    (root / "data").chmod(0o755)
    (root / "config" / "managed").chmod(0o755)
    (root / ".deploy").mkdir(parents=True, exist_ok=True)
    sync_op = "b" * 32
    rec_inbox = root / ".deploy/incoming" / new
    rec_inbox.mkdir(parents=True, exist_ok=True)
    shutil.copy2(STATE_PATH, rec_inbox / "deploy-state.py")
    shutil.copy2(DEPLOY_SH, rec_inbox / "remote-deploy-v4.sh")
    tightened_spec = f"{root / 'data'}:775,{root / 'config' / 'managed'}:775"
    tx = subprocess.run(
        [
            sys.executable,
            str(STATE_PATH),
            "transaction",
            str(root),
            new,
            old,
            "",
            old,
            "0",
            "0",
            "0",
            sync_op,
            "0",
            tightened_spec,
        ],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert tx.returncode == 0, tx.stderr
    read_tx = subprocess.run(
        [sys.executable, str(STATE_PATH), "read-transaction", str(root), new],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert read_tx.returncode == 0, read_tx.stderr
    assert read_tx.stdout.splitlines()[8] == tightened_spec
    rec = subprocess.run(
        ["bash", str(rec_inbox / "remote-deploy-v4.sh"), str(root), new, "4", "recover"],
        env=dict(
            os.environ,
            PATH=f"{bin_dir}:{os.environ['PATH']}",
            SYNC_OPERATION=sync_op,
            CONFIG_SYNC="push",
            DEPLOY_HEALTH_TIMEOUT="5",
        ),
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert rec.returncode != 0
    assert ((root / "data").stat().st_mode & 0o777) == 0o775
    assert ((root / "config" / "managed").stat().st_mode & 0o777) == 0o775

    # Interrupted deployment with --config-sync off (empty sync_operation serialized as "_")
    # must also pass recovery check and reload persisted tightened_modes.
    (root / "data").chmod(0o755)
    (root / "config" / "managed").chmod(0o755)
    rec_inbox.mkdir(parents=True, exist_ok=True)
    shutil.copy2(STATE_PATH, rec_inbox / "deploy-state.py")
    shutil.copy2(DEPLOY_SH, rec_inbox / "remote-deploy-v4.sh")
    tx_off = subprocess.run(
        [
            sys.executable,
            str(STATE_PATH),
            "transaction",
            str(root),
            new,
            old,
            "",
            old,
            "0",
            "0",
            "0",
            "",
            "0",
            tightened_spec,
        ],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert tx_off.returncode == 0, tx_off.stderr
    rec_off = subprocess.run(
        ["bash", str(rec_inbox / "remote-deploy-v4.sh"), str(root), new, "4", "recover"],
        env=dict(
            os.environ,
            PATH=f"{bin_dir}:{os.environ['PATH']}",
            SYNC_OPERATION="",
            CONFIG_SYNC="off",
            DEPLOY_HEALTH_TIMEOUT="5",
        ),
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert rec_off.returncode != 0
    assert "recovering interrupted deployment" in rec_off.stdout
    assert "recovery operation mismatch" not in rec_off.stderr
    assert ((root / "data").stat().st_mode & 0o777) == 0o775
    assert ((root / "config" / "managed").stat().st_mode & 0o777) == 0o775


def test_cron_check_bot_uses_pure_parser_curl_config_and_private_flag(tmp_path):
    remote = tmp_path / "remote"
    (remote / "prod").mkdir(parents=True)
    (remote / "scripts/ops").mkdir(parents=True)
    pwned = tmp_path / "pwned"
    (remote / "prod/sendkey.env").write_text(
        f"SENDKEY=secret-key-xyz\nSERVER3_URL=$(touch {pwned})\n", encoding="utf-8"
    )
    check = remote / "scripts/ops/check_bot.sh"
    check.write_text("#!/bin/bash\necho OFFLINE\n", encoding="utf-8")
    check.chmod(0o700)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    curl_log = tmp_path / "curl.jsonl"
    curl = bin_dir / "curl"
    curl.write_text(
        f"#!{sys.executable}\n"
        f"import json, sys\n"
        f"with open({str(curl_log)!r}, 'a', encoding='utf-8') as log:\n"
        f"    log.write(json.dumps({{'args': sys.argv[1:], 'stdin': sys.stdin.read()}}) + '\\n')\n"
        f"print('{{\"code\":0}}\\n200', end='')\n"
    )
    curl.chmod(0o700)

    result = subprocess.run(
        ["bash", str(CRON_CHECK)],
        env=dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}", REMOTE_DIR=str(remote)),
        text=True,
        capture_output=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert not pwned.exists()
    assert (remote / ".deploy/bot-offline.flag").is_file()
    entries = [json.loads(line) for line in curl_log.read_text(encoding="utf-8").splitlines()]
    assert len(entries) == 2
    for recorded in entries:
        assert "--config" in recorded["args"]
        assert "--fail" in recorded["args"]
        assert "--max-time" in recorded["args"]
        assert "secret-key-xyz" not in " ".join(recorded["args"])
    assert "secret-key-xyz" in entries[0]["stdin"]


def test_host_metrics_collector_refuses_symlink_dir(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    root = tmp_path / "root"
    root.mkdir()
    (root / "data").symlink_to(outside, target_is_directory=True)
    result = subprocess.run(
        [sys.executable, str(HOST_METRICS)],
        env=dict(os.environ, QUICKQUIP_ROOT=str(root)),
        text=True,
        capture_output=True,
        timeout=10,
    )
    assert result.returncode != 0
    assert not (outside / "host_metrics.json").exists()
    assert not (outside / "host_metrics" / "host_metrics.json").exists()


def test_host_metrics_collector_writes_isolated_subdir_and_refuses_subdir_symlink(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    result = subprocess.run(
        [sys.executable, str(HOST_METRICS)],
        env=dict(os.environ, QUICKQUIP_ROOT=str(root)),
        text=True,
        capture_output=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    target = root / "data" / "host_metrics" / "host_metrics.json"
    assert target.is_file()
    assert not (root / "data" / "host_metrics.json").exists()
    payload = json.loads(target.read_text(encoding="utf-8"))
    assert payload["schema"] == "quickquip.host-metrics/1"

    # Symlink on host_metrics subdir must also be rejected.
    outside = tmp_path / "outside2"
    outside.mkdir()
    root2 = tmp_path / "root2"
    (root2 / "data").mkdir(parents=True)
    (root2 / "data" / "host_metrics").symlink_to(outside, target_is_directory=True)
    bad = subprocess.run(
        [sys.executable, str(HOST_METRICS)],
        env=dict(os.environ, QUICKQUIP_ROOT=str(root2)),
        text=True,
        capture_output=True,
        timeout=10,
    )
    assert bad.returncode != 0
    assert not (outside / "host_metrics.json").exists()


def test_deploy_state_preserves_permission_error(tmp_path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir()

    def deny(*args, **kwargs):
        raise PermissionError("denied")

    monkeypatch.setattr(os, "open", deny)
    with pytest.raises(PermissionError):
        STATE["_read_file_and_mode_at"](root, ".env")


def test_quote_aware_dotenv_parser_in_check_bot(tmp_path):
    check_bot = PROJECT / "scripts/ops/check_bot.sh"
    body = (
        check_bot.read_text(encoding="utf-8")
        .split("read_env_key() {", 1)[1]
        .split("\n}\n", 1)[0]
    )
    fn_block = "read_env_key() {" + body + "\n}\n"
    env_file = tmp_path / "sample.env"
    env_file.write_text(
        'LIT="a$$b # c" # quickquip:literal\n'
        'HASHED="a # b" # trailing comment\n'
        "SINGLE='literal # val' # comment\n"
        "PLAIN=hello # inline comment\n",
        encoding="utf-8",
    )
    for key, expected in (
        ("LIT", "a$b # c"),
        ("HASHED", "a # b"),
        ("SINGLE", "literal # val"),
        ("PLAIN", "hello"),
    ):
        proc = subprocess.run(
            ["bash", "-c", f"{fn_block}\nread_env_key {str(env_file)!r} {key}"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout == expected


def test_cron_check_bot_skips_curl_for_unset_target(tmp_path):
    remote = tmp_path / "remote"
    (remote / "prod").mkdir(parents=True)
    (remote / "scripts/ops").mkdir(parents=True)
    (remote / "prod/sendkey.env").write_text("SENDKEY=only-sendkey\n", encoding="utf-8")
    check = remote / "scripts/ops/check_bot.sh"
    check.write_text("#!/bin/bash\necho OFFLINE\n", encoding="utf-8")
    check.chmod(0o700)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    curl_log = tmp_path / "curl.jsonl"
    curl = bin_dir / "curl"
    curl.write_text(
        f"#!{sys.executable}\n"
        f"import json, sys\n"
        f"with open({str(curl_log)!r}, 'a', encoding='utf-8') as log:\n"
        f"    log.write(json.dumps({{'args': sys.argv[1:], 'stdin': sys.stdin.read()}}) + '\\n')\n"
        f"print('{{\"code\":0}}\\n200', end='')\n"
    )
    curl.chmod(0o700)

    result = subprocess.run(
        ["bash", str(CRON_CHECK)],
        env=dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}", REMOTE_DIR=str(remote)),
        text=True,
        capture_output=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stderr == ""
    entries = [json.loads(line) for line in curl_log.read_text(encoding="utf-8").splitlines()]
    assert len(entries) == 1
    assert "only-sendkey" in entries[0]["stdin"]


def test_cron_check_bot_notifies_and_recovers_on_storage_degradation(tmp_path):
    remote = tmp_path / "remote"
    (remote / "prod").mkdir(parents=True)
    (remote / "scripts/ops").mkdir(parents=True)
    (remote / "prod/sendkey.env").write_text("SENDKEY=storage-key\n", encoding="utf-8")
    state_file = tmp_path / "storage_state"
    state_file.write_text(
        "DEGRADED: WAL parent dir data allows group/other write (mode 2775)\n",
        encoding="utf-8",
    )
    check = remote / "scripts/ops/check_bot.sh"
    check.write_text(
        "#!/bin/bash\n"
        'if [ "${1:-status}" = storage ]; then\n'
        f'    cat "{state_file}"\n'
        "else\n"
        "    echo ONLINE\n"
        "fi\n",
        encoding="utf-8",
    )
    check.chmod(0o700)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    curl_log = tmp_path / "curl.jsonl"
    curl = bin_dir / "curl"
    curl.write_text(
        f"#!{sys.executable}\n"
        f"import json, sys\n"
        f"with open({str(curl_log)!r}, 'a', encoding='utf-8') as log:\n"
        f"    log.write(json.dumps({{'args': sys.argv[1:], 'stdin': sys.stdin.read()}}) + '\\n')\n"
        f"print('{{\"code\":0}}\\n200', end='')\n"
    )
    curl.chmod(0o700)

    env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}", REMOTE_DIR=str(remote))
    # First degraded run alerts and creates storage-degraded.flag.
    r1 = subprocess.run(
        ["bash", str(CRON_CHECK)], env=env, text=True, capture_output=True, timeout=10
    )
    assert r1.returncode == 0, r1.stdout + r1.stderr
    assert (remote / ".deploy/storage-degraded.flag").is_file()
    entries = [json.loads(line) for line in curl_log.read_text(encoding="utf-8").splitlines()]
    assert len(entries) == 1
    assert "QuickQuip storage degraded" in entries[0]["stdin"]

    # Second degraded run is deduplicated (no second notification).
    r2 = subprocess.run(
        ["bash", str(CRON_CHECK)], env=env, text=True, capture_output=True, timeout=10
    )
    assert r2.returncode == 0
    entries = [json.loads(line) for line in curl_log.read_text(encoding="utf-8").splitlines()]
    assert len(entries) == 1

    # Recovery clears storage-degraded.flag.
    state_file.write_text("OK\n", encoding="utf-8")
    r3 = subprocess.run(
        ["bash", str(CRON_CHECK)], env=env, text=True, capture_output=True, timeout=10
    )
    assert r3.returncode == 0
    assert not (remote / ".deploy/storage-degraded.flag").exists()

    # Delivery failure must NOT create storage-degraded.flag so subsequent runs retry
    state_file.write_text("DEGRADED: cross-UID sidecar\n", encoding="utf-8")
    curl.write_text(f"#!{sys.executable}\nimport sys\nsys.exit(22)\n")
    curl.chmod(0o700)
    r4 = subprocess.run(
        ["bash", str(CRON_CHECK)], env=env, text=True, capture_output=True, timeout=10
    )
    assert r4.returncode == 0
    assert not (remote / ".deploy/storage-degraded.flag").exists()

    # HTTP 302 redirect (curl exits 0 without delivering) must NOT create flag
    curl.write_text(f"#!{sys.executable}\nprint('\\n302', end='')\n")
    curl.chmod(0o700)
    r5 = subprocess.run(
        ["bash", str(CRON_CHECK)], env=env, text=True, capture_output=True, timeout=10
    )
    assert r5.returncode == 0
    assert not (remote / ".deploy/storage-degraded.flag").exists()

    # HTTP 200 with provider rejection JSON {"code": 40001} must NOT create flag
    curl.write_text(
        f"#!{sys.executable}\nprint('{{\"code\":40001,\"message\":\"bad key\"}}\\n200', end='')\n"
    )
    curl.chmod(0o700)
    r6 = subprocess.run(
        ["bash", str(CRON_CHECK)], env=env, text=True, capture_output=True, timeout=10
    )
    assert r6.returncode == 0
    assert not (remote / ".deploy/storage-degraded.flag").exists()

    # HTTP 200 plain text / valid ack succeeds and creates flag
    curl.write_text(f"#!{sys.executable}\nprint('OK\\n200', end='')\n")
    curl.chmod(0o700)
    r7 = subprocess.run(
        ["bash", str(CRON_CHECK)], env=env, text=True, capture_output=True, timeout=10
    )
    assert r7.returncode == 0
    assert (remote / ".deploy/storage-degraded.flag").is_file()


def test_sync_rpc_uses_candidate_worker_against_previous_release_on_recover(tmp_path):
    """Astra R6 B1: Protocol 2 recover runs candidate ($Id) worker code targeting $Prev layout."""
    root = tmp_path / "server"
    old = "20260907-010000-aaaaaaaaaaaa"
    new = "20260907-020000-bbbbbbbbbbbb"
    for rel in (old, new):
        (root / "releases" / rel / "src").mkdir(parents=True)
        (root / "releases" / rel / "prod").mkdir(parents=True)
        (root / "releases" / rel / "prod/docker-compose.yml").write_text(
            f"services:\n  web-admin:\n    image: quickquip-app:{rel}\n",
            encoding="utf-8",
        )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls_file = tmp_path / "docker-calls.jsonl"
    docker = bin_dir / "docker"
    docker.write_text(
        f"#!{sys.executable}\n"
        f"import json, sys\n"
        f"args = sys.argv[1:]\n"
        f"with open({str(calls_file)!r}, 'a', encoding='utf-8') as fh:\n"
        f"    fh.write(json.dumps(args) + '\\n')\n"
        f"if args[:2] == ['compose', '--env-file']:\n"
        f"    for rel in ({old!r}, {new!r}):\n"
        f"        if rel in ' '.join(args):\n"
        f"            img = f'quickquip-app:{{rel}}'\n"
        f"            print(json.dumps({{'services': {{'web-admin': {{'image': img}}}}}}))\n"
        f"            break\n"
    )
    docker.chmod(0o700)
    script_text = DEPLOY_SH.read_text(encoding="utf-8")
    sync_fn = script_text.split("sync_rpc() {", 1)[1].split("\ncompose_service_image() {", 1)[0]
    img_fn = script_text.split("compose_service_image() {", 1)[1].split(
        "\ncompose_has_service() {", 1
    )[0]
    harness = (
        "set -euo pipefail\n"
        f"Root={str(root)!r}\n"
        f"Id={new!r}\n"
        f"Python={sys.executable!r}\n"
        "QUICKQUIP_ENV_FILE=/dev/null\n"
        "ConfigSyncProtocol=2\n"
        "SyncTargetDigest=''\n"
        "compose() {\n"
        '  local release="$1"; shift\n'
        '  docker compose --env-file "$QUICKQUIP_ENV_FILE" '
        '-f "$Root/releases/$release/prod/docker-compose.yml" "$@"\n'
        "}\n"
        f"sync_rpc() {{{sync_fn}\n"
        f"compose_service_image() {{{img_fn}\n"
        f"sync_rpc {old!r} recover --operation op123 --services-stopped\n"
    )
    proc = subprocess.run(
        ["bash", "-c", harness],
        env=dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}"),
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    calls = [json.loads(line) for line in calls_file.read_text(encoding="utf-8").splitlines()]
    run_call = next(c for c in calls if c[:1] == ["run"])
    joined = " ".join(run_call)
    assert f"quickquip-app:{new}" in joined
    assert f"{root}/releases/{new}/src:/app/src:ro" in joined
    assert f"--application-release {old}" in joined
