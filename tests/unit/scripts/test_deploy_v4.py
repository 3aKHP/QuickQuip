"""Isolated deployment transactions; no SSH or real Docker daemon access."""

from __future__ import annotations

from copy import deepcopy
import io
import json
import os
from pathlib import Path
import runpy
import shutil
import sqlite3
import subprocess
import sys
import tarfile

import pytest


PROJECT = Path(__file__).resolve().parents[3]
TEMPLATE = PROJECT / "scripts/deploy"
STATE = runpy.run_path(str(TEMPLATE / "server/deploy-state.py"))
OLD = "20260907-010000-aaaaaaaaaaaa"
NEW = "20260907-020000-bbbbbbbbbbbb"


@pytest.fixture
def deployment(tmp_path):
    root = tmp_path / "server"
    root.mkdir()
    (root / ".env").write_text("ONEBOT_ACCESS_TOKEN=old\n")
    (root / ".env").chmod(0o600)
    (root / "prod").mkdir()
    inbox = root / ".deploy/incoming" / NEW
    inbox.mkdir(parents=True)
    for name in ("deploy-state.py", "remote-deploy-v4.sh"):
        shutil.copyfile(TEMPLATE / "server" / name, inbox / name)
    tree = inbox / "tree"
    (tree / "prod").mkdir(parents=True)
    (tree / "prod/docker-compose.yml").write_text("services: {}\n")
    shared = inbox / "shared"
    shared.mkdir()
    (shared / ".env").write_text("ONEBOT_ACCESS_TOKEN=new\n")
    old = root / "releases" / OLD
    (old / "prod").mkdir(parents=True)
    (old / "prod/docker-compose.yml").write_text("services: {}\n")
    (root / "current").symlink_to(f"releases/{OLD}")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text(
        f"#!{sys.executable}\n"
        + """
import json, os, pathlib, sys
args = sys.argv[1:]
root = pathlib.Path(os.environ["TEST_ROOT"])
with (root / "calls").open("a") as log:
    log.write(json.dumps(args) + "\\n")
if args[0] == "compose":
    release = pathlib.Path(args[args.index("-f") + 1]).parents[1].name
    if "config" in args:
        if "--images" in args:
            print("quickquip-app:" + release)
        elif pathlib.Path(args[args.index("-f") + 1]).parents[1] == root:
            print(json.dumps({"services": {
                name: {"container_name": name, "environment": {"TOKEN": "${TOKEN:-}"}}
                for name in ("llbot", "quickquip", "web-admin")
            }}))
        elif "--format" in args:
            if os.environ.get("FAIL_CONFIG_JSON") == "1":
                print("invalid-json")
                sys.exit(0)
            source = os.environ.get("TEST_SKILL_BIND")
            volumes = []
            if source:
                path = (root / "skills" if source.startswith("shared")
                        else root / "releases" / release / "skills")
                if source == "shared-child":
                    path /= "demo"
                volumes = [{"type": "bind", "source": str(path), "target": "/app/skills"}]
            print(json.dumps(
                {"services": {"quickquip": {
                    "environment": {"ONEBOT_ACCESS_TOKEN": "new"}, "volumes": volumes,
                }}}
            ))
    elif "run" in args and "migrate-storage" in args:
        from quickquip.configuration.migration import migrate, rollback
        if "--rollback" in args:
            print(json.dumps(rollback(root, args[args.index("--rollback") + 1],
                                      services_stopped=True)))
        else:
            print(json.dumps(migrate(root, services_stopped=True)))
    elif "build" in args:
        import yaml
        directory = root / "releases" / release
        config = yaml.safe_load((directory / "prod/docker-compose.yml").read_text())
        build = config.get("services", {}).get("quickquip", {}).get("build")
        if build and not (directory / build["dockerfile"]).is_file():
            sys.exit("Build Dockerfile missing")
        if os.environ.get("FAIL_BUILD") == "1":
            sys.exit(1)
    elif "stage" in args and os.environ.get("STAGED_COMPOSE"):
        target = args[args.index("--release") + 1] if "--release" in args else release
        (root / "releases" / target / "prod/docker-compose.yml").write_text(
            os.environ["STAGED_COMPOSE"]
        )
    elif "run" in args and os.environ.get("FAIL_CONFIG_INIT") == "1":
        sys.exit(1)
    elif "run" in args and "candidate-commit" in args and os.environ.get("KILL_COMMIT") == "1":
        os.kill(os.getppid(), 9)
    elif "run" in args and "confirm" in args and os.environ.get("FAIL_CONFIRM") == "1":
        sys.exit(1)
    elif "up" in args:
        if os.environ.get("FAIL_UP") == "all" or (
            os.environ.get("FAIL_UP") == "new" and release == os.environ["TEST_NEW"]
        ):
            sys.exit(1)
    elif "ps" in args:
        print("test-container")
    elif "logs" in args:
        print("Bot 123456 connected")
    elif "exec" in args and "quickquip.llm.config_cli" in args and "status" in args:
        import argparse
        # The previous release supports require-loaded but no timestamp argument.
        parser = argparse.ArgumentParser()
        parser.add_argument("--require-loaded", action="store_true")
        parser.parse_args(args[args.index("status") + 1:])
        print(json.dumps({"bot": {"heartbeat_at": float(os.environ.get("BOT_HEARTBEAT", "2"))}}))
elif args[0] == "run":
    if "stage" in args and os.environ.get("STAGED_COMPOSE"):
        target = (
            args[args.index("--release") + 1]
            if "--release" in args
            else os.environ["TEST_NEW"]
        )
        (root / "releases" / target / "prod/docker-compose.yml").write_text(
            os.environ["STAGED_COMPOSE"]
        )
    if "candidate-commit" in args and os.environ.get("KILL_COMMIT") == "1":
        os.kill(os.getppid(), 9)
    if "confirm" in args and os.environ.get("FAIL_CONFIRM") == "1":
        sys.exit(1)
elif args[0] == "inspect":
    print("1970-01-01T00:00:01Z" if "{{.State.StartedAt}}" in args else "true")
"""
    )
    docker.chmod(0o700)
    env = dict(
        os.environ,
        PATH=f"{bin_dir}:{os.environ['PATH']}",
        TEST_ROOT=str(root),
        TEST_NEW=NEW,
        PYTHONPATH=os.pathsep.join((
            str(PROJECT / "src"), os.environ.get("PYTHONPATH", ""),
        )),
    )
    return root, inbox, env


def run_deploy(deployment, action="deploy", target="", **overrides):
    root, inbox, env = deployment
    return subprocess.run(
        ["bash", str(inbox / "remote-deploy-v4.sh"), str(root), NEW, "4", action, target],
        env=env | overrides,
        text=True,
        capture_output=True,
        timeout=20,
    )


def test_success_commits_environment_and_previous(deployment):
    root, inbox, _ = deployment
    result = run_deploy(deployment)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (root / "current").readlink() == Path("releases") / NEW
    assert (root / "previous").readlink() == Path("releases") / OLD
    assert (root / ".env").read_text() == "ONEBOT_ACCESS_TOKEN=new\n"
    assert (root / ".env").stat().st_mode & 0o777 == 0o600
    assert not inbox.exists()
    calls = [json.loads(line) for line in (root / "calls").read_text().splitlines()]
    assert all("llbot" not in call and "--remove-orphans" not in call for call in calls)


@pytest.mark.parametrize("exit_code", [0, 17])
def test_private_hook_runs_after_activation_without_changing_release_result(deployment, exit_code):
    root, inbox, _ = deployment
    hook = inbox / "shared/prod/hooks/deployment.sh"
    hook.parent.mkdir(parents=True)
    hook.write_text(
        '#!/bin/bash\n'
        'printf "%s:%s" "$1" "$(readlink "$QUICKQUIP_ROOT/current")" '
        '> "$QUICKQUIP_ROOT/hook-result"\n'
        f'exit {exit_code}\n'
    )
    result = run_deploy(deployment)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (root / "hook-result").read_text() == "deploy:releases/" + NEW
    assert (root / "current").readlink() == Path("releases") / NEW
    assert (root / ".env").read_text() == "ONEBOT_ACCESS_TOKEN=new\n"
    assert not inbox.exists()


def test_private_hook_ignoring_termination_cannot_hold_deployment_lock(deployment):
    root, inbox, env = deployment
    hook = inbox / "shared/prod/hooks/deployment.sh"
    hook.parent.mkdir(parents=True)
    hook.write_text("trap '' TERM\nwhile :; do sleep 1; done\n")
    # Scale the real timeout arguments down; preserve signal/grace semantics.
    timeout = Path(env["PATH"].split(os.pathsep)[0]) / "timeout"
    timeout.write_text(
        f'#!{sys.executable}\nimport os,sys\n'
        'args = ["--kill-after=0.1" if arg == "--kill-after=5" else '
        '"0.1" if arg == "30" else arg for arg in sys.argv[1:]]\n'
        f'os.execv({shutil.which("timeout")!r}, ["timeout", *args])\n'
    )
    timeout.chmod(0o700)
    result = run_deploy(deployment)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "private deployment hook failed" in result.stdout
    assert (root / "current").readlink() == Path("releases") / NEW
    assert not inbox.exists()
    # A separate process must be able to acquire the released deployment lock.
    acquired = subprocess.run(["flock", "-n", str(root / ".deploy/lock"), "true"])
    assert acquired.returncode == 0


@pytest.mark.parametrize("direction", ["off", "push", "pull"])
def test_legacy_compose_builds_with_tracked_dockerfile(deployment, direction):
    root, inbox = _sync_candidate(deployment)
    dockerfile = inbox / "tree/docker/Dockerfile.prod"
    dockerfile.parent.mkdir()
    dockerfile.write_text("FROM synthetic-current-source\n")
    legacy = "services:\n  quickquip:\n    build:\n      dockerfile: prod/Dockerfile\n"
    compose = inbox / "tree/prod/docker-compose.yml"
    compose.write_text(legacy if direction != "pull" else legacy.replace(
        "prod/Dockerfile", "docker/Dockerfile.prod"
    ))
    options = {"CONFIG_SYNC": direction}
    if direction != "off":
        options |= {"SYNC_OPERATION": "a" * 32, "CONFIG_SYNC_PROTOCOL": "2"}
    if direction == "pull":
        # The remote stage replaces even an already updated local Compose.
        options["STAGED_COMPOSE"] = legacy
    result = run_deploy(deployment, **options)
    assert result.returncode == 0, result.stdout + result.stderr
    release = root / "releases" / NEW
    assert (release / "prod/docker-compose.yml").read_text() == legacy
    assert (release / "prod/Dockerfile").read_text() == "FROM synthetic-current-source\n"
    assert not (root / "prod/Dockerfile").exists()


@pytest.mark.parametrize("existing", [False, True])
def test_bootstrap_keeps_search_configuration_for_first_pull(deployment, tmp_path, existing):
    root, inbox, _ = deployment
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    manifest = TEMPLATE / "deploy-manifest.txt"
    for name in manifest.read_text().splitlines():
        path = checkout / name
        if (PROJECT / name).is_dir():
            path.mkdir(parents=True, exist_ok=True)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("synthetic release file\n")
    relative = Path("docker/searxng/settings.yml")
    default = "general:\n  instance_name: synthetic-default\n"
    (checkout / relative).parent.mkdir(parents=True, exist_ok=True)
    (checkout / relative).write_text(default)
    (checkout / "prod/docker-compose.yml").write_text("services: {}\n")
    marker = checkout / "src/quickquip/config_sync/rpc.py"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("# bootstrap configuration preservation marker\n")
    production = "general:\n  instance_name: synthetic-production\n"
    if existing:
        previous = root / "releases" / OLD / relative
        previous.parent.mkdir(parents=True, exist_ok=True)
        previous.write_text(production)
    subprocess.run(
        ["tar", "-czf", str(inbox / "release.tar.gz"), "-T", str(manifest)],
        cwd=checkout, check=True, capture_output=True,
    )
    shutil.rmtree(inbox / "tree")
    result = run_deploy(deployment, CONFIG_SYNC="off")
    assert result.returncode == 0, result.stdout + result.stderr
    assert (root / "releases" / NEW / relative).read_text() == (
        production if existing else default
    )


@pytest.mark.parametrize("failure", ["build", "up"])
def test_failure_restores_original_files_and_links(deployment, failure):
    root, inbox, _ = deployment
    result = run_deploy(
        deployment, **({"FAIL_BUILD": "1"} if failure == "build" else {"FAIL_UP": "new"})
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert (root / ".env").read_text() == "ONEBOT_ACCESS_TOKEN=old\n"
    assert (root / "current").readlink() == Path("releases") / OLD
    assert not (root / "previous").exists()
    assert not inbox.exists()
    if failure == "up":
        assert "RECOVERY SUCCEEDED" in result.stdout


def test_failed_recovery_retains_private_backup_and_reports_failure(deployment):
    root, inbox, _ = deployment
    result = run_deploy(deployment, FAIL_UP="all")
    assert result.returncode == 2
    assert "RECOVERY FAILED" in result.stdout
    assert (inbox / "backup/.env").read_text() == "ONEBOT_ACCESS_TOKEN=old\n"
    assert (inbox / "backup").stat().st_mode & 0o777 == 0o700
    assert (root / "current").readlink() == Path("releases") / OLD


def test_upgrade_failure_recovers_legacy_configuration_health(deployment):
    root, _, _ = deployment
    cli = root / "releases" / OLD / "src/quickquip/llm/config_cli.py"
    cli.parent.mkdir(parents=True)
    cli.write_text("# Previous release with status --require-loaded.\n")
    result = run_deploy(deployment, FAIL_UP="new", DEPLOY_HEALTH_TIMEOUT="1")
    assert result.returncode == 1, result.stdout + result.stderr
    assert "RECOVERY SUCCEEDED" in result.stdout
    assert (root / "current").readlink() == Path("releases") / OLD


def test_rollback_checks_legacy_configuration_health(deployment):
    root, _, _ = deployment
    target = root / "releases" / NEW
    (target / "prod").mkdir(parents=True)
    (target / "prod/docker-compose.yml").write_text("services: {}\n")
    cli = target / "src/quickquip/llm/config_cli.py"
    cli.parent.mkdir(parents=True)
    cli.write_text("# Previous release with status --require-loaded.\n")
    (root / "previous").symlink_to(f"releases/{NEW}")
    result = run_deploy(deployment, action="rollback", DEPLOY_HEALTH_TIMEOUT="1")
    assert result.returncode == 0, result.stdout + result.stderr
    assert (root / "current").readlink() == Path("releases") / NEW


def test_lock_rejects_second_action_before_live_mutation(deployment):
    import fcntl

    root, _, _ = deployment
    with (root / ".deploy/lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = run_deploy(deployment)
    assert result.returncode == 1
    assert "another deployment is active" in result.stderr
    assert (root / ".env").read_text() == "ONEBOT_ACCESS_TOKEN=old\n"
    assert not (root / "calls").exists()


@pytest.mark.parametrize(
    "args",
    [["--rollback", "--dry-run"], ["--status", "--migrate"], ["--status", "--skip-health"]],
)
def test_bash_rejects_invalid_modes_before_side_effects(args):
    result = subprocess.run(
        ["bash", str(TEMPLATE / "deploy-v4.sh"), *args], capture_output=True, text=True
    )
    assert result.returncode != 0
    assert "FAILED:" in result.stderr


@pytest.mark.parametrize(
    "legacy",
    [
        "-DryRun",
        "-Status",
        "-Rollback",
        "-Migrate",
        "-SkipHealth",
        "-HostAlias",
        "-RemoteDir",
        "-KeepReleases",
        "-LocalCheck",
    ],
)
def test_bash_rejects_legacy_single_dash_aliases(legacy):
    result = subprocess.run(
        ["bash", str(TEMPLATE / "deploy-v4.sh"), legacy], capture_output=True, text=True
    )
    assert result.returncode == 2
    assert "Unknown argument" in result.stderr


@pytest.mark.parametrize("bundled_llbot", [False, True])
def test_shared_transaction_restores_token_and_missing_files(tmp_path, bundled_llbot):
    root = tmp_path / "root"
    root.mkdir()
    incoming = tmp_path / "incoming"
    (incoming / "shared/prod").mkdir(parents=True)
    (incoming / "shared/.env").write_text("ONEBOT_ACCESS_TOKEN=new\r\n")
    (incoming / "shared/prod/sendkey.env").write_text("SENDKEY=synthetic\n")
    services = {"quickquip": {"environment": {"ONEBOT_ACCESS_TOKEN": "new"}}}
    if bundled_llbot:
        services["llbot"] = {}
    (incoming / "candidate-compose.json").write_text(json.dumps({"services": services}))
    path = root / "prod/llbot-data/default_config.json"
    path.parent.mkdir(parents=True)
    original = b'{"ob11":{"connect":[{}, {"token":"old","url":"old-url"}]}}'
    path.write_bytes(original)
    backup = incoming / "backup"
    STATE["snapshot_shared"](root, incoming, backup)
    STATE["apply_shared"](root, incoming, backup)
    if bundled_llbot:
        assert json.loads(path.read_text())["ob11"]["connect"][1]["token"] == "new"
    else:
        assert path.read_bytes() == original
        assert not (backup / "prod/llbot-data").exists()
    assert (root / ".env").read_bytes() == b"ONEBOT_ACCESS_TOKEN=new\n"
    STATE["restore_shared"](root, backup)
    assert path.read_bytes() == original
    assert not (root / ".env").exists()
    assert not (root / "prod/sendkey.env").exists()


def test_archive_rejects_escape_and_links(tmp_path):
    for index, name in enumerate(("../escape", "link")):
        archive = tmp_path / f"bundle-{index}.tar.gz"
        with tarfile.open(archive, "w:gz") as bundle:
            member = tarfile.TarInfo(name)
            if name == "link":
                member.type = tarfile.SYMTYPE
                member.linkname = "/etc/passwd"
            bundle.addfile(member, io.BytesIO())
        with pytest.raises(ValueError):
            STATE["extract"](archive, tmp_path / f"tree-{index}")


def test_migration_build_failure_keeps_flat_files_and_no_current(deployment):
    root, _, _ = deployment
    (root / "current").unlink()
    (root / "prod/docker-compose.yml").write_text("services: {}\n")
    (root / "src").mkdir()
    (root / "src/server.txt").write_text("original server code")
    result = run_deploy(deployment, action="migrate", FAIL_BUILD="1")
    assert result.returncode == 1, result.stdout + result.stderr
    assert not (root / "current").is_symlink()
    assert (root / "src/server.txt").read_text() == "original server code"
    baseline = root / "releases" / (NEW + "-baseline")
    assert (baseline / "src/server.txt").read_text() == "original server code"
    config = json.loads((baseline / "prod/docker-compose.yml").read_text())
    assert config["services"]["quickquip"]["env_file"] == [str(root / ".env")]
    assert config["services"]["quickquip"]["environment"]["TOKEN"] == "${TOKEN:-}"
    calls = [json.loads(line) for line in (root / "calls").read_text().splitlines()]
    assert not any("up" in call for call in calls)
    assert (root / ".env").read_text() == "ONEBOT_ACCESS_TOKEN=old\n"


def test_sudo_atomic_write_assigns_new_owner_and_preserves_existing(tmp_path, monkeypatch):
    owners = []
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(os, "fchown", lambda fd, uid, gid: owners.append((uid, gid)))
    path = tmp_path / "new/ops/sendkey.env"
    STATE["atomic_write"](path, b"synthetic", 0o600, (1234, 5678))
    assert owners == [(1234, 5678)] * 3
    assert path.parent.stat().st_mode & 0o777 == 0o755
    assert path.parent.parent.stat().st_mode & 0o777 == 0o755
    existing = path.stat()
    STATE["atomic_write"](path, b"updated", 0o600, (1234, 5678))
    assert owners[-1] == (existing.st_uid, existing.st_gid)


def test_sudo_new_shared_file_uses_invoking_user(tmp_path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir()
    incoming = tmp_path / "incoming"
    (incoming / "shared").mkdir(parents=True)
    (incoming / "shared/.env").write_text("TOKEN=synthetic\n")
    (incoming / "candidate-compose.json").write_text('{"services":{"quickquip":{}}}')
    backup = incoming / "backup"
    STATE["snapshot_shared"](root, incoming, backup)
    owners = []
    monkeypatch.setenv("SUDO_UID", "1234")
    monkeypatch.setenv("SUDO_GID", "5678")
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(os, "fchown", lambda fd, uid, gid: owners.append((uid, gid)))
    STATE["apply_shared"](root, incoming, backup)
    assert owners == [(1234, 5678)]


def _write_fake_docker_for_baseline(
    bin_dir: Path, source: str = "../skills", *, bundled_llbot=True,
) -> None:
    services = {
        "services": {
            "quickquip": {
                "container_name": "quickquip",
                "volumes": [{"type": "bind", "source": source, "target": "/app/skills"}],
            },
            "web-admin": {"container_name": "web-admin"},
        }
    }
    if bundled_llbot:
        services["services"]["llbot"] = {"container_name": "llbot"}
    else:
        services["services"]["env-agent"] = {
            "volumes": [{
                "type": "bind", "source": "..", "target": "/host/project",
            }],
        }
    uninterpolated = deepcopy(services)
    for spec in uninterpolated["services"].values():
        for volume in spec.get("volumes", []):
            volume["type"] = "volume"
            volume["source"] = volume["source"].replace("..", "${QUICKQUIP_ROOT:-..}", 1)
    docker = bin_dir / "docker"
    docker.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "args = sys.argv[1:]\n"
        'if args[0] == "compose" and "config" in args and "--no-interpolate" in args:\n'
        f"    print({json.dumps(uninterpolated)!r})\n"
        'elif args[0] == "compose" and "config" in args and "--format" in args:\n'
        f"    print({json.dumps(services)!r})\n"
        'elif args[0] == "compose" and "ps" in args and args[-1] == "env-agent":\n'
        '    print("env-agent-container-id")\n'
        'elif args[0] == "inspect":\n'
        '    print("sha256:fake")\n'
    )
    docker.chmod(0o700)


def _minimal_server_root(tmp_path) -> Path:
    root = tmp_path / "server"
    (root / "prod").mkdir(parents=True)
    (root / ".env").write_text("TOKEN=synthetic\n")
    (root / "prod/docker-compose.yml").write_text("services: {}\n")
    return root


def _write_skill(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def _write_fake_sudo(bin_dir: Path, available: bool) -> None:
    sudo = bin_dir / "sudo"
    if available:
        sudo.write_text(
            "#!/bin/bash\n"
            '[ "$1" = "-n" ] && shift\n'
            'echo "$@" >> "$TEST_ROOT/sudo-calls"\n'
            'case "$1" in\n'
            "    true) exit 0 ;;\n"
            '    cp) chmod -R u+w "$TEST_ROOT/skills" ;;\n'
            "    chown) exit 0 ;;\n"
            "esac\n"
            'exec "$@"\n'
        )
    else:
        sudo.write_text("#!/bin/bash\nexit 1\n")
    sudo.chmod(0o700)


@pytest.mark.parametrize(("shared", "bundled_llbot"), [
    ("skills", True), ("config/managed", False), ("config/managed/child", True),
])
def test_capture_baseline_keeps_shared_volumes_on_root(
    tmp_path, monkeypatch, shared, bundled_llbot,
):
    root = _minimal_server_root(tmp_path)
    _write_skill(root / "skills/demo/SKILL.md", "---\nname: demo\ndescription: 演示\n---\n正文\n")
    _write_skill(root / shared / "state", "shared content")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _write_fake_docker_for_baseline(
        bin_dir, source="../" + shared, bundled_llbot=bundled_llbot,
    )
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    baseline = tmp_path / "baseline"
    STATE["capture_baseline"](root, baseline)
    assert not (baseline / shared).exists()
    config = json.loads((baseline / "prod/docker-compose.yml").read_text())
    (volume,) = config["services"]["quickquip"]["volumes"]
    assert volume["source"] == str(root / shared)
    assert config["services"]["quickquip"]["image"] == f"quickquip-quickquip:{baseline.name}"
    if not bundled_llbot:
        agent = config["services"]["env-agent"]
        assert agent["volumes"][0]["source"] == str(root)
        assert "env_file" not in agent
        assert set(config["services"]) == {"quickquip", "web-admin", "env-agent"}


def test_capture_baseline_rejects_external_bind_mount(tmp_path, monkeypatch):
    root = _minimal_server_root(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _write_fake_docker_for_baseline(bin_dir, source=str(tmp_path / "external"))
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    with pytest.raises(ValueError, match="external bind mount requires manual migration"):
        STATE["capture_baseline"](root, tmp_path / "baseline")


def test_seed_skips_existing_shared_skills(deployment):
    root, inbox, _ = deployment
    marker = root / "skills/marker.txt"
    marker.parent.mkdir()
    marker.write_text("web-installed")
    (root / "releases" / OLD / "skills/old-skill").mkdir(parents=True)
    result = run_deploy(deployment)
    assert result.returncode == 0, result.stdout + result.stderr
    assert marker.read_text() == "web-installed"
    assert not (root / "skills/old-skill").exists()


def test_seed_prefers_previous_current_release(deployment):
    root, inbox, _ = deployment
    _write_skill(root / "releases" / OLD / "skills/old-skill/SKILL.md", "old")
    _write_skill(inbox / "tree/skills/new-skill/SKILL.md", "new")
    _write_skill(inbox / "tree/skills/old-skill/SKILL.md", "new-version")
    result = run_deploy(deployment)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (root / "skills/old-skill/SKILL.md").read_text() == "old"
    assert (root / "skills/new-skill/SKILL.md").read_text() == "new"
    assert f"seeded shared skills/ from previous release {OLD}" in result.stdout
    assert f"merged release {NEW} skills/ into shared catalog" in result.stdout


def test_seed_empty_then_merges_uploaded_release(deployment):
    root, inbox, _ = deployment
    _write_skill(inbox / "tree/skills/new-skill/SKILL.md", "new")
    result = run_deploy(deployment)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (root / "skills/new-skill/SKILL.md").read_text() == "new"
    assert "created empty shared skills/ directory" in result.stdout
    assert f"merged release {NEW} skills/ into shared catalog" in result.stdout


def test_merge_adds_repo_skills_without_overwriting(deployment):
    root, inbox, _ = deployment
    _write_skill(root / "skills/web-skill/SKILL.md", "web-edited")
    _write_skill(inbox / "tree/skills/repo-skill/SKILL.md", "repo")
    _write_skill(inbox / "tree/skills/web-skill/SKILL.md", "repo-version")
    result = run_deploy(deployment)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (root / "skills/repo-skill/SKILL.md").read_text() == "repo"
    assert (root / "skills/web-skill/SKILL.md").read_text() == "web-edited"


def test_merge_falls_back_to_sudo_for_root_owned_skills(deployment):
    root, inbox, env = deployment
    _write_skill(root / "skills/web-skill/SKILL.md", "web-edited")
    _write_skill(inbox / "tree/skills/repo-skill/SKILL.md", "repo")
    (root / "skills").chmod(0o555)
    bin_dir = Path(env["PATH"].split(os.pathsep)[0])
    _write_fake_sudo(bin_dir, available=True)
    result = run_deploy(deployment)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (root / "skills/repo-skill/SKILL.md").read_text() == "repo"
    assert "with sudo; catalog ownership restored" in result.stdout
    calls = (root / "sudo-calls").read_text()
    assert "cp -an" in calls
    owner = f"{os.getuid()}:{os.getgid()}"
    assert f"chown -R {owner} {os.path.realpath(root)}/skills" in calls


def test_merge_without_sudo_prints_chown_guidance(deployment):
    root, inbox, env = deployment
    _write_skill(root / "skills/web-skill/SKILL.md", "web-edited")
    _write_skill(inbox / "tree/skills/repo-skill/SKILL.md", "repo")
    (root / "skills").chmod(0o555)
    bin_dir = Path(env["PATH"].split(os.pathsep)[0])
    _write_fake_sudo(bin_dir, available=False)
    result = run_deploy(deployment)
    (root / "skills").chmod(0o755)
    assert result.returncode == 1, result.stdout + result.stderr
    owner = f"{os.getuid()}:{os.getgid()}"
    guidance = f"sudo chown -R {owner} {os.path.realpath(root)}/skills"
    assert guidance in result.stderr


def test_seed_creates_empty_directory_without_sources(deployment):
    root, _, _ = deployment
    result = run_deploy(deployment)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (root / "skills").is_dir()
    assert list((root / "skills").iterdir()) == []
    assert "created empty shared skills/ directory" in result.stdout


@pytest.mark.parametrize("bind", ["shared", "shared-child"])
def test_rollback_keeps_shared_skills_and_merges_target(deployment, bind):
    root, _, _ = deployment
    marker = root / "skills/marker.txt"
    marker.parent.mkdir()
    marker.write_text("web-installed")
    target = root / "releases" / NEW
    (target / "prod").mkdir(parents=True)
    (target / "prod/docker-compose.yml").write_text("services: {}\n")
    _write_skill(target / "skills/rollback-skill/SKILL.md", "rollback")
    (root / "previous").symlink_to(f"releases/{NEW}")
    result = run_deploy(deployment, action="rollback", TEST_SKILL_BIND=bind)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (root / "current").readlink() == Path("releases") / NEW
    assert marker.read_text() == "web-installed"
    assert (root / "skills/rollback-skill/SKILL.md").read_text() == "rollback"


@pytest.mark.parametrize("bind", ["local", "shared"])
def test_rollback_requires_catalog_merge_only_for_shared_mount(deployment, bind):
    root, _, env = deployment
    _write_skill(root / "skills/marker.txt", "web-installed")
    target = root / "releases" / NEW
    (target / "prod").mkdir(parents=True)
    (target / "prod/docker-compose.yml").write_text("services: {}\n")
    _write_skill(target / "skills/rollback-skill/SKILL.md", "rollback")
    (root / "previous").symlink_to(f"releases/{NEW}")
    bin_dir = Path(env["PATH"].split(os.pathsep)[0])
    _write_fake_sudo(bin_dir, available=False)
    cp = bin_dir / "cp"
    cp.write_text('#!/bin/bash\ntouch "$TEST_ROOT/merge-attempt"\nexit 1\n')
    cp.chmod(0o700)

    result = run_deploy(deployment, action="rollback", TEST_SKILL_BIND=bind)
    calls = [json.loads(line) for line in (root / "calls").read_text().splitlines()]
    target_started = any(
        "up" in call and str(target / "prod/docker-compose.yml") in call for call in calls
    )
    assert (root / "skills/marker.txt").read_text() == "web-installed"
    assert (target / "skills/rollback-skill/SKILL.md").read_text() == "rollback"
    if bind == "local":
        assert result.returncode == 0, result.stdout + result.stderr
        assert target_started
        assert not (root / "merge-attempt").exists()
        assert (root / "current").readlink() == Path("releases") / NEW
    else:
        assert result.returncode == 1, result.stdout + result.stderr
        assert not target_started
        assert (root / "merge-attempt").exists()
        assert (root / "current").readlink() == Path("releases") / OLD
        assert "RECOVERY SUCCEEDED" in result.stdout


def test_rollback_rejects_unknown_mount_layout(deployment):
    root, _, _ = deployment
    target = root / "releases" / NEW
    (target / "prod").mkdir(parents=True)
    (target / "prod/docker-compose.yml").write_text("services: {}\n")
    (root / "previous").symlink_to(f"releases/{NEW}")
    result = run_deploy(deployment, action="rollback", FAIL_CONFIG_JSON="1")
    assert result.returncode == 1
    assert "layout could not be resolved" in result.stderr
    assert (root / "current").readlink() == Path("releases") / OLD
    calls = [json.loads(line) for line in (root / "calls").read_text().splitlines()]
    assert not any(
        "up" in call and str(target / "prod/docker-compose.yml") in call for call in calls
    )


def _add_config_initializer(deployment):
    root, inbox, _ = deployment
    marker = inbox / "tree/src/quickquip/llm/config_cli.py"
    marker.parent.mkdir(parents=True)
    marker.write_text("# isolated configuration initializer marker\n")
    old = root / "releases" / OLD / "config"
    old.mkdir()
    (old / "llm.toml").write_text("[runtime]\nenabled = false\n")
    candidate = inbox / "tree/config"
    candidate.mkdir()
    return old, candidate


def test_previous_bot_heartbeat_cannot_acknowledge_new_container(deployment):
    root, _, _ = deployment
    _add_config_initializer(deployment)
    result = run_deploy(deployment, BOT_HEARTBEAT="0", DEPLOY_HEALTH_TIMEOUT="1")
    assert result.returncode == 1, result.stdout + result.stderr
    assert "RECOVERY SUCCEEDED" in result.stdout
    assert (root / "current").readlink() == Path("releases") / OLD


def test_config_migration_selects_server_assets_before_initializer(deployment):
    root, _, _ = deployment
    old, candidate = _add_config_initializer(deployment)
    (candidate / "generation.toml").write_text("[image]\nenabled = false\n")
    (candidate / "personas").mkdir()
    (candidate / "personas/local.toml").write_text('id="local"\n')
    result = run_deploy(deployment)
    assert result.returncode == 0, result.stdout + result.stderr
    config = root / "releases" / NEW / "config"
    assert (config / "llm.toml").read_bytes() == (old / "llm.toml").read_bytes()
    assert not (config / "generation.toml").exists()
    assert (config / ".llm-upgrade-generation.toml").exists()
    assert not (config / "personas/local.toml").exists()
    calls = [json.loads(line) for line in (root / "calls").read_text().splitlines()]
    build = next(i for i, call in enumerate(calls) if "build" in call)
    initialize = next(
        i for i, call in enumerate(calls) if "config_cli" in " ".join(call) and "init" in call
    )
    activate = next(i for i, call in enumerate(calls) if "up" in call)
    assert build < initialize < activate


def test_config_initialization_failure_preserves_current_release(deployment):
    root, _, _ = deployment
    _add_config_initializer(deployment)
    result = run_deploy(deployment, FAIL_CONFIG_INIT="1")
    assert result.returncode != 0
    assert (root / "current").readlink() == Path("releases") / OLD
    assert not (root / "data/llm_config.db").exists()
    assert not any("up" in json.loads(line) for line in (root / "calls").read_text().splitlines())


def test_profile_assets_survive_upgrade_with_candidate_priority(deployment):
    root, _, _ = deployment
    old, candidate = _add_config_initializer(deployment)
    (old / "client_profiles").mkdir()
    (candidate / "client_profiles").mkdir()
    (old / "client_profiles/quickquip.toml").write_text('id="quickquip"\n')
    (old / "client_profiles/custom.toml").write_text('id="custom"\nlabel="server"\n')
    selected = candidate / "client_profiles/custom.toml"
    selected.write_text('id="custom"\nlabel="candidate"\n')
    candidate_bytes = selected.read_bytes()
    result = run_deploy(deployment)
    assert result.returncode == 0, result.stdout + result.stderr
    copied = root / "releases" / NEW / "config/client_profiles"
    assert (copied / "quickquip.toml").read_bytes() == (
        old / "client_profiles/quickquip.toml"
    ).read_bytes()
    assert (copied / "custom.toml").read_bytes() == candidate_bytes
    assert 'label="server"' in (old / "client_profiles/custom.toml").read_text()


def test_first_migration_breaks_candidate_generation_hardlink(deployment):
    root, _, _ = deployment
    old, candidate = _add_config_initializer(deployment)
    body = "[image]\nenabled = true\n"
    (old / "generation.toml").write_text(body)
    (candidate / "generation.toml").write_text(body)
    (candidate / "generation.toml").chmod(0o644)
    (old / "generation.toml").chmod(0o644)
    # Force matching timestamps so the release driver chooses rsync's hardlink path.
    source_stat = (old / "generation.toml").stat()
    os.utime(candidate / "generation.toml", ns=(source_stat.st_atime_ns, source_stat.st_mtime_ns))
    result = run_deploy(deployment)
    assert result.returncode == 0, result.stdout + result.stderr
    current = root / "releases" / NEW / "config/generation.toml"
    assert current.read_text() == body
    assert (old / "generation.toml").read_text() == body
    assert current.stat().st_ino != (old / "generation.toml").stat().st_ino


@pytest.mark.parametrize("asset", ["persona", "generation"])
def test_unreadable_configuration_asset_stops_before_activation(deployment, asset):
    root, _, env = deployment
    old, _ = _add_config_initializer(deployment)
    (root / "data").mkdir()
    (root / "data/llm_config.db").write_text("existing-db-marker")
    path = old / "generation.toml"
    if asset == "persona":
        path = old / "personas/migrated-protected.toml"
        path.parent.mkdir()
    path.write_text('id="synthetic"\n')
    path.chmod(0)
    _write_fake_sudo(Path(env["PATH"].split(os.pathsep)[0]), available=False)
    try:
        result = run_deploy(deployment)
        assert result.returncode != 0, result.stdout + result.stderr
        assert (root / "current").readlink() == Path("releases") / OLD
        calls = [json.loads(line) for line in (root / "calls").read_text().splitlines()]
        assert not any("run" in call or "up" in call for call in calls)
        assert "configuration asset copy failed with sudo" in result.stderr
        assert path.stat().st_mode & 0o777 == 0
    finally:
        path.chmod(0o600)


def _inject_configuration_copy_permission(deployment, *, failure="permission", discovery=False):
    """Inject errors at real filesystem I/O; execute the production copy program unchanged."""
    root, _, env = deployment
    bin_dir = Path(env["PATH"].split(os.pathsep)[0])
    protected = str(root / "releases" / OLD / "config")
    interpreter = bin_dir / "python3.13"
    interpreter.write_text(
        f"#!{sys.executable}\n"
        "import os, sys\n"
        'if len(sys.argv) > 2 and sys.argv[1] == "-c" and "def copy_personas" in sys.argv[2]:\n'
        "    program = sys.argv[2]\n"
        "    sys.argv = [sys.argv[0], *sys.argv[3:]]\n"
        f"    protected = {protected!r}\n"
        f"    failure = {failure!r}\n"
        f"    discovery = {discovery!r}\n"
        '    privileged = os.environ.get("TEST_COPY_SUDO") == "1"\n'
        "    real_open, real_scandir = os.open, os.scandir\n"
        "    def denied(path):\n"
        "        if str(path).startswith(protected) and not privileged:\n"
        '            if failure == "permission":\n'
        '                raise PermissionError("synthetic protected source")\n'
        '            raise OSError("synthetic I/O failure")\n'
        "    def guarded_open(path, *args, **kwargs):\n"
        "        if not discovery:\n"
        "            denied(path)\n"
        "        return real_open(path, *args, **kwargs)\n"
        "    def guarded_scandir(path):\n"
        "        if discovery:\n"
        "            denied(path)\n"
        "        return real_scandir(path)\n"
        "    os.open, os.scandir = guarded_open, guarded_scandir\n"
        "    if privileged:\n"
        "        os.geteuid = lambda: 0\n"
        "        real_fchown, real_chown = os.fchown, os.chown\n"
        "        def record(path, uid, gid):\n"
        '            with open(os.environ["TEST_ROOT"] + "/asset-owners", "a") as log:\n'
        '                log.write(str(path) + " " + str(uid) + ":" + str(gid) + "\\n")\n'
        "        def fchown(fd, uid, gid):\n"
        '            record(os.readlink("/proc/self/fd/" + str(fd)), uid, gid)\n'
        "            return real_fchown(fd, uid, gid)\n"
        "        def chown(path, uid, gid):\n"
        "            record(path, uid, gid)\n"
        "            return real_chown(path, uid, gid)\n"
        "        os.fchown, os.chown = fchown, chown\n"
        '    exec(compile(program, "configuration-copy", "exec"), {})\n'
        "else:\n"
        "    os.execv(sys.executable, [sys.executable, *sys.argv[1:]])\n"
    )
    interpreter.chmod(0o700)
    sudo = bin_dir / "sudo"
    sudo.write_text(
        '#!/bin/bash\n[ "$1" = "-n" ] || exit 1\nshift\n'
        'echo "noninteractive configuration copy" >> "$TEST_ROOT/asset-sudo"\n'
        'TEST_COPY_SUDO=1 exec "$@"\n'
    )
    sudo.chmod(0o700)


def test_configuration_asset_sudo_copy_keeps_candidate_and_old_release(deployment):
    root, _, _ = deployment
    old, candidate = _add_config_initializer(deployment)
    (root / "data").mkdir()
    (root / "data/llm_config.db").write_text("existing-db-marker")
    (old / "personas").mkdir()
    (candidate / "personas").mkdir()
    original = old / "personas/migrated-protected.toml"
    original.write_text('id="default"\nsystem_prompt="server"\n')
    original.chmod(0o600)
    generation = old / "generation.toml"
    generation.write_text("[image]\nenabled=false\n")
    generation.chmod(0o600)
    kept = old / "personas/migrated-kept.toml"
    kept.write_text('id="kept"\nsystem_prompt="candidate-priority"\n')
    kept.chmod(0o644)
    os.link(kept, candidate / "personas" / kept.name)
    before = [(path.read_bytes(), path.stat()) for path in (original, generation, kept)]
    _inject_configuration_copy_permission(deployment)
    result = run_deploy(deployment)
    assert result.returncode == 0, result.stdout + result.stderr
    copied = root / "releases" / NEW / "config"
    for path, (content, metadata) in zip((original, generation, kept), before):
        assert path.read_bytes() == content
        after = path.stat()
        assert (after.st_uid, after.st_gid, after.st_mode, after.st_mtime_ns) == (
            metadata.st_uid, metadata.st_gid, metadata.st_mode, metadata.st_mtime_ns
        )
    for path in (copied / "personas" / original.name, copied / generation.name):
        assert path.stat().st_uid == os.getuid()
        assert path.stat().st_gid == os.getgid()
        assert path.stat().st_mode & 0o777 == 0o600
    assert (copied / "personas" / original.name).read_bytes() == original.read_bytes()
    assert (copied / generation.name).read_bytes() == generation.read_bytes()
    assert (copied / "personas" / kept.name).stat().st_ino != kept.stat().st_ino
    assert (copied / "personas" / kept.name).read_bytes() == kept.read_bytes()
    assert len((root / "asset-sudo").read_text().splitlines()) == 2
    owners = (root / "asset-owners").read_text().splitlines()
    assert len(owners) == 2
    assert all(str(copied) in entry for entry in owners)
    assert all(entry.endswith(f" {os.getuid()}:{os.getgid()}") for entry in owners)


@pytest.mark.parametrize("discovery", [False, True])
def test_configuration_copy_io_failure_stops_before_activation(deployment, discovery):
    root, _, _ = deployment
    old, _ = _add_config_initializer(deployment)
    (root / "data").mkdir()
    (root / "data/llm_config.db").write_text("existing-db-marker")
    (old / "personas").mkdir()
    (old / "personas/migrated-protected.toml").write_text('id="synthetic"\n')
    _inject_configuration_copy_permission(deployment, failure="io", discovery=discovery)
    result = run_deploy(deployment)
    assert result.returncode != 0, result.stdout + result.stderr
    assert (root / "current").readlink() == Path("releases") / OLD
    assert not (root / "asset-sudo").exists()
    calls = [json.loads(line) for line in (root / "calls").read_text().splitlines()]
    assert not any("run" in call or "up" in call for call in calls)


def test_first_migration_copies_protected_assets_as_deployment_user(deployment):
    root, _, _ = deployment
    old, _ = _add_config_initializer(deployment)
    (old / "personas").mkdir()
    (old / "personas/default.toml").write_text('id="default"\n')
    (old / "generation.toml").write_text("[image]\nenabled=false\n")
    _inject_configuration_copy_permission(deployment)
    result = run_deploy(deployment)
    assert result.returncode == 0, result.stdout + result.stderr
    config = root / "releases" / NEW / "config"
    for relative in ("llm.toml", "personas/default.toml", "generation.toml"):
        source, copied = old / relative, config / relative
        assert copied.read_bytes() == source.read_bytes()
        assert copied.stat().st_ino != source.stat().st_ino
        assert (copied.stat().st_uid, copied.stat().st_gid) == (os.getuid(), os.getgid())
    assert (config / "personas").stat().st_uid == os.getuid()
    assert len((root / "asset-sudo").read_text().splitlines()) == 3
    owners = (root / "asset-owners").read_text().splitlines()
    assert len(owners) == 4
    assert all(str(config) in entry for entry in owners)


def _sync_candidate(deployment):
    root, inbox, _ = deployment
    marker = inbox / 'tree/src/quickquip/config_sync/rpc.py'
    marker.parent.mkdir(parents=True)
    marker.write_text('# isolated configuration protocol marker\n')
    return root, inbox


def test_sync_deployment_preserves_selected_environment(deployment):
    root, _ = _sync_candidate(deployment)
    result = run_deploy(deployment, CONFIG_SYNC='auto', SYNC_OPERATION='a' * 32,
                        ENV_SOURCE='server')
    assert result.returncode == 0, result.stdout + result.stderr
    assert (root / '.env').read_text() == 'ONEBOT_ACCESS_TOKEN=old\n'
    calls = [json.loads(line) for line in (root / 'calls').read_text().splitlines()]
    stage = next(i for i, call in enumerate(calls) if 'stage' in call)
    commit = next(i for i, call in enumerate(calls) if 'candidate-commit' in call)
    application_up = next(i for i, call in enumerate(calls) if '--force-recreate' in call)
    assert stage < application_up < commit
    assert any('wait' in call for call in calls[commit:])


def test_sync_failure_restores_database_before_previous_containers(deployment):
    root, _ = _sync_candidate(deployment)
    result = run_deploy(deployment, CONFIG_SYNC='auto', SYNC_OPERATION='a' * 32,
                        FAIL_UP='new')
    assert result.returncode == 1, result.stdout + result.stderr
    calls = [json.loads(line) for line in (root / 'calls').read_text().splitlines()]
    restore = next(i for i, call in enumerate(calls) if 'recover' in call)
    old_up = next(i for i, call in enumerate(calls)
                  if 'up' in call and any(OLD in value for value in call))
    verified = next(i for i, call in enumerate(calls) if 'recovery-verified' in call)
    assert restore < old_up < verified


def test_sync_exact_assets_do_not_reinherit_deleted_files(deployment):
    root, inbox = _sync_candidate(deployment)
    initializer = inbox / 'tree/src/quickquip/llm/config_cli.py'
    initializer.parent.mkdir(parents=True)
    initializer.write_text('# initializer marker\n')
    old = root / 'releases' / OLD / 'config'
    (old / 'personas').mkdir(parents=True)
    (old / 'client_profiles').mkdir()
    (old / 'personas/migrated-removed.toml').write_text('id="removed"\n')
    (old / 'client_profiles/removed.toml').write_text('id="removed"\n')
    (old / 'generation.toml').write_text('[image]\nenabled=false\n')
    (root / 'data').mkdir()
    (root / 'data/llm_config.db').write_text('existing marker')
    result = run_deploy(deployment, CONFIG_SYNC='auto', SYNC_OPERATION='a' * 32)
    assert result.returncode == 0, result.stdout + result.stderr
    candidate = root / 'releases' / NEW / 'config'
    assert not (candidate / 'personas/migrated-removed.toml').exists()
    assert not (candidate / 'client_profiles/removed.toml').exists()
    assert not (candidate / 'generation.toml').exists()


def test_interrupted_deployment_recovers_using_durable_journal(deployment):
    root, inbox = _sync_candidate(deployment)
    result = run_deploy(deployment, CONFIG_SYNC='auto', SYNC_OPERATION='a' * 32, KILL_COMMIT='1')
    assert result.returncode == -9
    assert (root / 'current').readlink() == Path('releases') / NEW
    assert (root / '.deploy' / f'{NEW}.transaction.json').exists()
    result = run_deploy(deployment, action='recover', CONFIG_SYNC='auto', SYNC_OPERATION='a' * 32)
    assert result.returncode == 1, result.stdout + result.stderr
    assert (root / 'current').readlink() == Path('releases') / OLD
    assert (root / '.env').read_text() == 'ONEBOT_ACCESS_TOKEN=old\n'
    assert not inbox.exists()


@pytest.mark.parametrize("failure", ["", "new", "migration"])
def test_storage_migration_precedes_start_and_reverses_before_old_release(deployment, failure):
    root, _, _ = deployment
    _add_config_initializer(deployment)
    (root / "data").mkdir()
    with sqlite3.connect(root / "data/niuniu.db") as connection:
        connection.executescript(
            "CREATE TABLE players(uid TEXT PRIMARY KEY,score INTEGER);"
            "INSERT INTO players VALUES('player',99);"
            "CREATE TABLE niuniu_group_text(group_id TEXT PRIMARY KEY,text_mode TEXT);"
            "INSERT INTO niuniu_group_text VALUES('12345','safe');"
        )
    if failure == "migration":
        (root / "data/scheduled_messages.json").write_text("invalid JSON")
    result = run_deploy(deployment, MIGRATE_STORAGE="1", FAIL_UP=failure)
    calls = [json.loads(line) for line in (root / "calls").read_text().splitlines()]
    migration = next(i for i, call in enumerate(calls) if "migrate-storage" in call)
    old_compose = str(root / "releases" / OLD / "prod/docker-compose.yml")
    old_stop = next(i for i, call in enumerate(calls)
                    if "stop" in call and old_compose in call)
    assert old_stop < migration
    if not failure:
        assert result.returncode == 0, result.stdout + result.stderr
        assert (root / "config/managed/config.db").exists()
        start = next(i for i, call in enumerate(calls) if "up" in call)
        assert migration < start
        assert (root / "current").readlink() == Path("releases") / NEW
    else:
        assert result.returncode == 1, result.stdout + result.stderr
        assert not (root / "config/managed/config.db").exists()
        assert (root / "current").readlink() == Path("releases") / OLD
        if failure == "new":
            reverse = next(i for i, call in enumerate(calls) if "--rollback" in call)
            restart = next(i for i, call in enumerate(calls)
                           if "up" in call and old_compose in call)
            assert migration < reverse < restart
    with sqlite3.connect(root / "data/niuniu.db") as connection:
        assert connection.execute("SELECT score FROM players").fetchone()[0] == 99
        if failure:
            assert connection.execute("SELECT text_mode FROM niuniu_group_text").fetchone() == (
                "safe",
            )


def test_configuration_rollback_stops_candidate_with_its_staged_environment(tmp_path):
    script = (
        Path(__file__).resolve().parents[3] / 'scripts/deploy/server/remote-deploy-v4.sh'
    ).read_text()
    finish = script[script.index('finish() {'):script.index('\ntrap finish EXIT')]
    root = tmp_path / 'root'
    incoming = root / '.deploy/incoming/new'
    (incoming / 'shared').mkdir(parents=True)
    (incoming / 'shared/.env').write_text('NEW_REQUIRED=present\n')
    (root / '.env').write_text('NEW_REQUIRED=present\n')
    trace = tmp_path / 'trace'
    import shlex
    program = f'''
Root={shlex.quote(str(root))}
Incoming={shlex.quote(str(incoming))}
Trace={shlex.quote(str(trace))}
Backup="$Incoming/backup"
Action=deploy; RecoveryReady=0; Succeeded=0; StorageBackup=""
SyncOperation=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
ConfigSyncProtocol=2; Changed=1; Activated=1; ServicesStopped=1
Prev=old; Id=new; OriginalCurrent=old; PrevPrevious=older; SharedSudo=0
step() {{ echo "$*"; }}
compose() {{
    if [ "$1" = new ] && ! grep -q NEW_REQUIRED "$QUICKQUIP_ENV_FILE"; then return 1; fi
    echo "stop:$1" >> "$Trace"
}}
shared_state() {{ printf 'OLD=present\\n' > "$Root/.env"; }}
sync_rpc() {{ echo "config:$2" >> "$Trace"; }}
set_link() {{ echo "link:$1:$2" >> "$Trace"; }}
verify_release() {{ return 0; }}
up() {{ echo "start:$1" >> "$Trace"; }}
health() {{ return 0; }}
{finish}
trap finish EXIT
exit 1
'''
    result = subprocess.run(['bash', '-c', program], text=True, capture_output=True, timeout=10)
    assert result.returncode == 1, result.stdout + result.stderr
    events = trace.read_text().splitlines()
    assert events.count('stop:new') == 1
    assert 'config:recover' in events
    assert 'start:old' in events
    assert 'config:recovery-verified' in events


def test_retention_failure_keeps_commit_and_finishes_confirmation(deployment):
    root, inbox = _sync_candidate(deployment)
    for index in range(5):
        stale = root / 'releases' / f'20260901-00000{index}-cccccccccccc'
        stale.mkdir()
        (stale / '.complete').touch()
    binary = Path(deployment[2]['PATH'].split(os.pathsep)[0])
    real_rm = shutil.which('rm')
    (binary / 'rm').write_text(
        '#!/bin/bash\n'
        'case "$*" in *20260901*) exit 1;; esac\n'
        f'exec {real_rm} "$@"\n'
    )
    (binary / 'rm').chmod(0o700)
    (binary / 'sudo').write_text('#!/bin/sh\nexit 1\n')
    (binary / 'sudo').chmod(0o700)
    result = run_deploy(deployment, CONFIG_SYNC='push', CONFIG_SYNC_PROTOCOL='2',
                        SYNC_OPERATION='a' * 32)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (root / 'current').readlink().name == NEW
    journal = json.loads((root / '.deploy' / f'{NEW}.transaction.json').read_text())
    assert journal['committed'] is True
    calls = [json.loads(line) for line in (root / 'calls').read_text().splitlines()]
    assert any('confirm' in call for call in calls)
    assert 'cleanup pending:' in result.stdout
    assert not inbox.exists()


def test_confirmation_failure_retains_commit_and_recovery_material(deployment):
    root, inbox = _sync_candidate(deployment)
    result = run_deploy(deployment, CONFIG_SYNC='push', CONFIG_SYNC_PROTOCOL='2',
                        SYNC_OPERATION='a' * 32, FAIL_CONFIRM='1')
    assert result.returncode == 1
    assert (root / 'current').readlink().name == NEW
    assert json.loads((root / '.deploy' / f'{NEW}.transaction.json').read_text())['committed']
    assert (inbox / 'backup/index.json').exists()
    assert (inbox / 'remote-deploy-v4.sh').exists()
    calls = [json.loads(line) for line in (root / 'calls').read_text().splitlines()]
    assert not any('recover' in call for call in calls)


@pytest.mark.parametrize("legacy_status", ["IDLE", "OFFLINE"])
def test_rollback_recovery_ignores_restored_legacy_check_bot(deployment, legacy_status):
    root, inbox, _ = deployment
    legacy_ops = root / "scripts/ops"
    legacy_ops.mkdir(parents=True)
    legacy_script = legacy_ops / "check_bot.sh"
    legacy_script.write_text(f"#!/bin/bash\necho {legacy_status}\n")
    legacy_script.chmod(0o700)
    incoming_ops = inbox / "shared/scripts/ops"
    incoming_ops.mkdir(parents=True)
    incoming_script = incoming_ops / "check_bot.sh"
    incoming_script.write_text("#!/bin/bash\n# ONEBOT_STATUS_API_URL\necho ONLINE\n")
    incoming_script.chmod(0o700)

    result = run_deploy(deployment, FAIL_UP="new", DEPLOY_HEALTH_TIMEOUT="3")
    assert result.returncode == 1, result.stdout + result.stderr
    assert "RECOVERY SUCCEEDED" in result.stdout
    assert "RECOVERY FAILED" not in result.stdout
    assert (root / "current").readlink() == Path("releases") / OLD
    assert legacy_script.read_text() == f"#!/bin/bash\necho {legacy_status}\n"


def test_connection_health_uses_incoming_check_bot_when_configured(deployment):
    root, inbox, _ = deployment
    (root / "prod/sendkey.env").write_text("ONEBOT_STATUS_API_URL=http://onebot.test:3000\n")
    legacy_ops = root / "scripts/ops"
    legacy_ops.mkdir(parents=True)
    (legacy_ops / "check_bot.sh").write_text("#!/bin/bash\necho OFFLINE\n")
    incoming_ops = inbox / "shared/scripts/ops"
    incoming_ops.mkdir(parents=True)
    trace = root / "check-trace"
    incoming_script = incoming_ops / "check_bot.sh"
    incoming_script.write_text(
        "#!/bin/bash\n"
        "# ONEBOT_STATUS_API_URL\n"
        f'echo "$QUICKQUIP_OPS_RELEASE:$1" >> "{trace}"\n'
        'echo "${TEST_CHECK_STATUS:-ONLINE}"\n'
    )
    incoming_script.chmod(0o700)

    ok = run_deploy(deployment, TEST_CHECK_STATUS="ONLINE", DEPLOY_HEALTH_TIMEOUT="3")
    assert ok.returncode == 0, ok.stdout + ok.stderr
    assert f"{NEW}:status" in trace.read_text().splitlines()


def test_connection_health_fails_deploy_when_configured_check_bot_reports_offline(deployment):
    root, inbox, _ = deployment
    (root / "prod/sendkey.env").write_text("ONEBOT_STATUS_API_URL=http://onebot.test:3000\n")
    incoming_ops = inbox / "shared/scripts/ops"
    incoming_ops.mkdir(parents=True)
    incoming_script = incoming_ops / "check_bot.sh"
    incoming_script.write_text(
        "#!/bin/bash\n"
        "# ONEBOT_STATUS_API_URL\n"
        'if [ "$QUICKQUIP_OPS_RELEASE" = "' + NEW + '" ]; then echo OFFLINE; else echo ONLINE; fi\n'
    )
    incoming_script.chmod(0o700)

    failed = run_deploy(deployment, DEPLOY_HEALTH_TIMEOUT="1")
    assert failed.returncode == 1, failed.stdout + failed.stderr
    assert "health FAILED" in failed.stdout
    assert "RECOVERY SUCCEEDED" in failed.stdout
    assert (root / "current").readlink() == Path("releases") / OLD


@pytest.mark.parametrize("in_inbox", [False, True])
def test_release_excludes_packaging_and_cache_residue_from_inbox_and_link_dest(
    deployment, in_inbox
):
    root, inbox, _ = deployment
    residue = (
        "src/quickquip.egg-info/PKG-INFO",
        "src/sample-1.0.dist-info/METADATA",
        "src/quickquip/legacy.pyo",
        "src/.pytest_cache/v/cache/nodeids",
        "src/.mypy_cache/3.12/cache.json",
        "src/.ruff_cache/content",
    )
    old_app = root / "releases" / OLD / "src/quickquip/app.py"
    old_app.parent.mkdir(parents=True)
    old_app.write_text("print('ok')\n")
    old_app.chmod(0o644)
    new_app = inbox / "tree/src/quickquip/app.py"
    new_app.parent.mkdir(parents=True)
    new_app.write_text("print('ok')\n")
    new_app.chmod(0o644)
    app_stat = old_app.stat()
    os.utime(new_app, ns=(app_stat.st_atime_ns, app_stat.st_mtime_ns))

    for rel in residue:
        stale = root / "releases" / OLD / rel
        stale.parent.mkdir(parents=True, exist_ok=True)
        stale.write_text("stale\n")
        if in_inbox:
            incoming = inbox / "tree" / rel
            incoming.parent.mkdir(parents=True, exist_ok=True)
            incoming.write_text("incoming\n")

    result = run_deploy(deployment)
    assert result.returncode == 0, result.stdout + result.stderr
    release = root / "releases" / NEW
    assert (release / "src/quickquip/app.py").stat().st_ino == old_app.stat().st_ino
    assert (root / "releases" / OLD / "src/quickquip.egg-info/PKG-INFO").exists()
    for rel in residue:
        assert not (release / rel).exists()
        top_entry = Path(rel).parts[1]
        if top_entry != "quickquip":
            assert not (release / "src" / top_entry).exists()


@pytest.mark.parametrize("case", ["protocol2", "storage_backup"])
def test_finish_sets_services_stopped_before_rollback_stop(tmp_path, case):
    import shlex

    script = (
        Path(__file__).resolve().parents[3] / 'scripts/deploy/server/remote-deploy-v4.sh'
    ).read_text()
    finish = script[script.index('finish() {'):script.index('\ntrap finish EXIT')]
    root = tmp_path / 'root'
    incoming = root / '.deploy/incoming/new'
    (incoming / 'shared').mkdir(parents=True)
    (incoming / 'shared/.env').write_text('NEW_REQUIRED=present\n')
    (root / '.env').write_text('NEW_REQUIRED=present\n')
    trace = tmp_path / 'trace'
    storage_backup = '/tmp/backup' if case == 'storage_backup' else ''
    protocol = 2 if case == 'protocol2' else 1
    changed = 1 if case == 'protocol2' else 0
    sync_op = 'a' * 32 if case == 'protocol2' else ''
    program = f'''
Root={shlex.quote(str(root))}
Incoming={shlex.quote(str(incoming))}
Trace={shlex.quote(str(trace))}
Backup="$Incoming/backup"
Action=deploy; RecoveryReady=0; Succeeded=0; StorageBackup={shlex.quote(storage_backup)}
SyncOperation={shlex.quote(sync_op)}
ConfigSyncProtocol={protocol}; Changed={changed}; Activated=0; ServicesStopped=0
Prev=old; Id=new; OriginalCurrent=old; PrevPrevious=older; SharedSudo=0
step() {{ echo "$*"; }}
compose() {{ echo "compose:$*" >> "$Trace"; }}
shared_state() {{ echo "shared:$2" >> "$Trace"; }}
sync_rpc() {{ shift; echo "config:$*" >> "$Trace"; }}
set_link() {{ echo "link:$1:$2" >> "$Trace"; }}
verify_release() {{ return 0; }}
up() {{ echo "start:$1" >> "$Trace"; }}
health() {{ echo "health:$1" >> "$Trace"; }}
{finish}
trap finish EXIT
exit 1
'''
    result = subprocess.run(['bash', '-c', program], text=True, capture_output=True, timeout=10)
    assert result.returncode == 1, result.stdout + result.stderr
    events = trace.read_text().splitlines()
    assert 'start:old' in events
    assert 'health:old' in events
    if case == 'protocol2':
        recover_idx = next(i for i, e in enumerate(events) if e.startswith('config:recover '))
        assert '--services-stopped' in events[recover_idx]
        start_idx = events.index('start:old')
        health_idx = events.index('health:old')
        verified_idx = next(
            i for i, e in enumerate(events) if e.startswith('config:recovery-verified')
        )
        assert recover_idx < start_idx < health_idx < verified_idx


def test_release_gc_ignores_malicious_names_symlinks_and_protects_links(tmp_path):
    import shlex

    script = (
        Path(__file__).resolve().parents[3] / 'scripts/deploy/server/remote-deploy-v4.sh'
    ).read_text()
    gc_block = script[script.index('# Only collect completed deployments;'):]
    root = tmp_path / 'root'
    releases = root / 'releases'
    releases.mkdir(parents=True)
    names = [
        '20260901-000001-aaaaaaaaaaaa',
        '20260901-000002-bbbbbbbbbbbb',
        '20260901-000003-cccccccccccc',
        '20260901-000004-dddddddddddd',
    ]
    for name in names:
        d = releases / name
        d.mkdir()
        (d / '.complete').touch()
    # Invalid release containing a newline must never be deleted or affect Keep count.
    evil = releases / '20990101-000000-eeeeeeeeeeee\n20260901-000004-dddddddddddd'
    evil.mkdir()
    (evil / '.complete').touch()
    # Symlink matching release name pattern must never be followed/removed.
    real_target = tmp_path / 'outside'
    real_target.mkdir()
    (real_target / '.complete').touch()
    sym = releases / '20250101-000000-ffffffffffff'
    sym.symlink_to(real_target, target_is_directory=True)
    # Protect current/previous even if older than Keep.
    (root / 'current').symlink_to(releases / names[3])
    (root / 'previous').symlink_to(releases / names[0])
    program = f'''
Root={shlex.quote(str(root))}
Release={shlex.quote(str(releases / names[3]))}
Id={shlex.quote(names[3])}
Prev={shlex.quote(names[2])}
Keep=2
step() {{ echo "$*"; }}
release_id() {{
    local p="$Root/$1"
    [ -L "$p" ] || return 0
    basename "$(readlink "$p")"
}}
docker() {{ return 0; }}
sudo() {{ return 1; }}
{gc_block}
'''
    result = subprocess.run(['bash', '-c', program], text=True, capture_output=True, timeout=10)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (releases / names[3]).exists()
    assert (releases / names[2]).exists()
    assert (releases / names[0]).exists()  # protected by previous symlink
    assert not (releases / names[1]).exists()  # stale valid release removed
    assert evil.exists()  # skipped invalid name
    assert sym.is_symlink() and real_target.exists()  # skipped symlink


def test_service_image_selects_web_admin_over_alphabetically_earlier_egress_proxy(deployment):
    root, inbox, env = deployment
    marker = inbox / "tree/src/quickquip/config_sync/rpc.py"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("# rpc preserve marker\n")

    bin_dir = Path(env["PATH"].split(os.pathsep)[0])
    docker = bin_dir / "docker"
    # Simulate Docker Compose v2 behavior: `config --images <service>` ignores
    # the service filter and lists all service images sorted alphabetically,
    # putting `egress-proxy` ahead of `web-admin`.
    docker.write_text(
        f"#!{sys.executable}\n"
        + """
import json, os, pathlib, sys
args = sys.argv[1:]
root = pathlib.Path(os.environ["TEST_ROOT"])
with (root / "calls").open("a") as log:
    log.write(json.dumps(args) + "\\n")
if args[0] == "compose":
    release = pathlib.Path(args[args.index("-f") + 1]).parents[1].name
    if "config" in args:
        if "--images" in args:
            print("quickquip-egress-proxy:" + release)
            print("quickquip-app:" + release)
        elif "--format" in args:
            print(json.dumps({"services": {
                "egress-proxy": {"image": "quickquip-egress-proxy:" + release},
                "quickquip": {"image": "quickquip-app:" + release},
                "web-admin": {"image": "quickquip-app:" + release},
            }}))
    elif "ps" in args:
        print("test-container")
    elif "logs" in args:
        print("Bot 123456 connected")
elif args[0] == "run":
    if any(arg.startswith("quickquip-egress-proxy:") for arg in args):
        sys.exit("egress-proxy image does not contain python")
elif args[0] == "inspect":
    print("1970-01-01T00:00:01Z" if "{{.State.StartedAt}}" in args else "true")
"""
    )
    docker.chmod(0o700)

    result = run_deploy(deployment, CONFIG_SYNC="off")
    assert result.returncode == 0, result.stdout + result.stderr
    calls = [json.loads(line) for line in (root / "calls").read_text().splitlines()]
    preserve_calls = [
        call for call in calls
        if call and call[0] == "run" and "preserve" in call
    ]
    assert len(preserve_calls) == 1
    assert f"quickquip-app:{NEW}" in preserve_calls[0]
    assert not any("quickquip-egress-proxy:" in arg for arg in preserve_calls[0])


def test_service_image_protocol2_sync_rpc_ignores_egress_proxy_image(deployment):
    root, inbox, env = deployment
    bin_dir = Path(env["PATH"].split(os.pathsep)[0])
    docker = bin_dir / "docker"
    docker.write_text(
        f"#!{sys.executable}\n"
        + """
import json, os, pathlib, sys
args = sys.argv[1:]
root = pathlib.Path(os.environ["TEST_ROOT"])
with (root / "calls").open("a") as log:
    log.write(json.dumps(args) + "\\n")
if args[0] == "compose":
    release = pathlib.Path(args[args.index("-f") + 1]).parents[1].name
    if "config" in args:
        if "--images" in args:
            print("quickquip-egress-proxy:" + release)
            print("custom-web-admin:" + release)
        elif "--format" in args:
            print(json.dumps({"services": {
                "egress-proxy": {"image": "quickquip-egress-proxy:" + release},
                "web-admin": {"image": "custom-web-admin:" + release},
                "quickquip": {"image": "custom-web-admin:" + release},
            }}))
    elif "ps" in args:
        print("test-container")
    elif "logs" in args:
        print("Bot 123456 connected")
elif args[0] == "run":
    if any(arg.startswith("quickquip-egress-proxy:") for arg in args):
        sys.exit("egress-proxy image selected for sync_rpc")
elif args[0] == "inspect":
    print("1970-01-01T00:00:01Z" if "{{.State.StartedAt}}" in args else "true")
"""
    )
    docker.chmod(0o700)

    result = run_deploy(
        deployment,
        CONFIG_SYNC="push",
        SYNC_OPERATION="a" * 32,
        CONFIG_SYNC_PROTOCOL="2",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    calls = [json.loads(line) for line in (root / "calls").read_text().splitlines()]
    worker_calls = [
        call for call in calls
        if call and call[0] == "run" and "quickquip.config_sync.deployment_worker" in call
    ]
    assert worker_calls
    assert all(
        f"custom-web-admin:{OLD}" in call or f"custom-web-admin:{NEW}" in call
        for call in worker_calls
    )


def test_nonroot_initialize_configuration_aligns_release_config_before_init(deployment):
    root, inbox, env = deployment
    old, candidate = _add_config_initializer(deployment)
    (candidate / "generation.toml").write_text("[image]\nenabled = false\n")
    (candidate / "personas").mkdir()
    (candidate / "personas/local.toml").write_text('id="local"\n')
    (inbox / "tree/llm_about").mkdir()
    (inbox / "tree/llm_about/vocab.yaml").write_text("entries: []\n")

    bin_dir = Path(env["PATH"].split(os.pathsep)[0])
    _write_fake_sudo(bin_dir, available=True)
    docker = bin_dir / "docker"
    docker.write_text(
        f"#!{sys.executable}\n"
        + """
import json, os, pathlib, sys
args = sys.argv[1:]
root = pathlib.Path(os.environ["TEST_ROOT"])
with (root / "calls").open("a") as log:
    log.write(json.dumps(args) + "\\n")
if args[0] == "compose":
    release = pathlib.Path(args[args.index("-f") + 1]).parents[1].name
    if "config" in args:
        if "--images" in args:
            print("quickquip-app:" + release)
        elif "--format" in args:
            print(json.dumps({"services": {
                "quickquip": {"image": "quickquip-app:" + release, "user": "10001:10001"},
                "web-admin": {"image": "quickquip-app:" + release, "user": "10001:10001"},
            }}))
    elif "ps" in args:
        print("test-container")
    elif "logs" in args:
        print("Bot 123456 connected")
    elif "exec" in args and "quickquip.llm.config_cli" in args and "status" in args:
        print(json.dumps({"bot": {"heartbeat_at": 2.0}}))
elif args[0] == "inspect":
    print("1970-01-01T00:00:01Z" if "{{.State.StartedAt}}" in args else "true")
"""
    )
    docker.chmod(0o700)

    result = run_deploy(deployment, CONFIG_SYNC="off")
    assert result.returncode == 0, result.stdout + result.stderr
    release_config = root / "releases" / NEW / "config"
    assert (release_config / "llm.toml").read_bytes() == (old / "llm.toml").read_bytes()
    assert (release_config / ".llm-upgrade-generation.toml").exists()
    assert (release_config / ".llm-upgrade-personas/local.toml").exists()
    sudo_calls = (root / "sudo-calls").read_text().splitlines()
    real_release = os.path.realpath(root / "releases" / NEW)
    assert f"chown -R 10001:10001 {real_release}/config" in sudo_calls
    assert f"chown -R 10001:10001 {real_release}/llm_about" in sudo_calls


def test_deploy_preserves_legacy_identity_seeds_without_clobber_or_mutating_prev(deployment):
    root, inbox, _ = deployment
    prev_llm = root / "releases" / OLD / "llm_about"
    (prev_llm / "123456").mkdir(parents=True)
    (prev_llm / "999999").mkdir(parents=True)
    (prev_llm / "_example").mkdir(parents=True)
    global_seed = prev_llm / "identities.yaml"
    group_existing = prev_llm / "123456/identities.yaml"
    group_missing = prev_llm / "999999/identities.yaml"
    example_seed = prev_llm / "_example/identities.yaml"
    global_seed.write_text("people:\n  - name: GlobalUser\n", encoding="utf-8")
    group_existing.write_text("people:\n  - name: OldGroupUser\n", encoding="utf-8")
    group_missing.write_text("people:\n  - name: PreservedGroupUser\n", encoding="utf-8")
    example_seed.write_text("people:\n  - name: ExampleShouldNotCopy\n", encoding="utf-8")

    # Candidate release already ships a newer 123456/identities.yaml; preserve must not clobber it.
    candidate_existing = inbox / "tree/llm_about/123456/identities.yaml"
    candidate_existing.parent.mkdir(parents=True)
    candidate_existing.write_text("people:\n  - name: CandidateWins\n", encoding="utf-8")

    result = run_deploy(deployment, CONFIG_SYNC="off")
    assert result.returncode == 0, result.stdout + result.stderr

    new_llm = root / "releases" / NEW / "llm_about"
    assert (new_llm / "identities.yaml").read_text(encoding="utf-8") == global_seed.read_text(
        encoding="utf-8"
    )
    assert (new_llm / "999999/identities.yaml").read_text(
        encoding="utf-8"
    ) == group_missing.read_text(encoding="utf-8")
    assert (new_llm / "123456/identities.yaml").read_text(
        encoding="utf-8"
    ) == "people:\n  - name: CandidateWins\n"
    assert not (new_llm / "_example/identities.yaml").exists()

    # Fresh inodes (not cross-release hardlinks) and previous release untouched.
    assert (new_llm / "identities.yaml").stat().st_ino != global_seed.stat().st_ino
    assert (new_llm / "999999/identities.yaml").stat().st_ino != group_missing.stat().st_ino
    assert global_seed.read_text(encoding="utf-8") == "people:\n  - name: GlobalUser\n"
    assert group_existing.read_text(encoding="utf-8") == "people:\n  - name: OldGroupUser\n"
    assert group_missing.read_text(encoding="utf-8") == "people:\n  - name: PreservedGroupUser\n"


def test_deploy_preserves_legacy_identity_seeds_under_sync_push_and_nonroot_owner(deployment):
    root, inbox, env = deployment
    prev_llm = root / "releases" / OLD / "llm_about"
    (prev_llm / "424242").mkdir(parents=True)
    (prev_llm / "identities.yaml").write_text("people:\n  - name: SyncGlobal\n", encoding="utf-8")
    (prev_llm / "424242/identities.yaml").write_text(
        "people:\n  - name: SyncGroup\n", encoding="utf-8"
    )

    bin_dir = Path(env["PATH"].split(os.pathsep)[0])
    _write_fake_sudo(bin_dir, available=True)
    docker = bin_dir / "docker"
    docker.write_text(
        f"#!{sys.executable}\n"
        + """
import json, os, pathlib, sys
args = sys.argv[1:]
root = pathlib.Path(os.environ["TEST_ROOT"])
with (root / "calls").open("a") as log:
    log.write(json.dumps(args) + "\\n")
if args[0] == "compose":
    release = pathlib.Path(args[args.index("-f") + 1]).parents[1].name
    if "config" in args:
        if "--images" in args:
            print("quickquip-app:" + release)
        elif "--format" in args:
            print(json.dumps({"services": {
                "quickquip": {"image": "quickquip-app:" + release, "user": "10001:10001"},
                "web-admin": {"image": "quickquip-app:" + release, "user": "10001:10001"},
            }}))
    elif "ps" in args:
        print("test-container")
    elif "logs" in args:
        print("Bot 123456 connected")
elif args[0] == "inspect":
    print("1970-01-01T00:00:01Z" if "{{.State.StartedAt}}" in args else "true")
"""
    )
    docker.chmod(0o700)

    result = run_deploy(
        deployment,
        CONFIG_SYNC="push",
        SYNC_OPERATION="a" * 32,
        CONFIG_SYNC_PROTOCOL="2",
    )
    assert result.returncode == 0, result.stdout + result.stderr

    new_llm = root / "releases" / NEW / "llm_about"
    assert (new_llm / "identities.yaml").read_text(encoding="utf-8") == (
        "people:\n  - name: SyncGlobal\n"
    )
    assert (new_llm / "424242/identities.yaml").read_text(encoding="utf-8") == (
        "people:\n  - name: SyncGroup\n"
    )
    sudo_calls = (root / "sudo-calls").read_text().splitlines()
    real_release = os.path.realpath(root / "releases" / NEW)
    assert f"chown -R 10001:10001 {real_release}/llm_about" in sudo_calls


@pytest.mark.parametrize(
    "case",
    ["root_symlink", "global_file_symlink", "group_dir_symlink", "group_file_symlink"],
)
def test_deploy_rejects_symlinked_legacy_identity_seeds(deployment, tmp_path, case):
    root, _, _ = deployment
    outside_secret = tmp_path / "outside-secret.yaml"
    outside_secret.write_text("secret: leaked\n", encoding="utf-8")
    outside_dir = tmp_path / "outside-dir"
    outside_dir.mkdir()
    (outside_dir / "identities.yaml").write_text("secret: leaked-dir\n", encoding="utf-8")

    prev_llm = root / "releases" / OLD / "llm_about"
    if case == "root_symlink":
        prev_llm.symlink_to(outside_dir, target_is_directory=True)
    elif case == "global_file_symlink":
        prev_llm.mkdir(parents=True)
        (prev_llm / "identities.yaml").symlink_to(outside_secret)
    elif case == "group_dir_symlink":
        prev_llm.mkdir(parents=True)
        (prev_llm / "123456").symlink_to(outside_dir, target_is_directory=True)
    else:
        (prev_llm / "123456").mkdir(parents=True)
        (prev_llm / "123456/identities.yaml").symlink_to(outside_secret)

    result = run_deploy(deployment, CONFIG_SYNC="off")
    assert result.returncode != 0
    assert "legacy identity seed preservation failed" in (result.stdout + result.stderr)
    new_llm = root / "releases" / NEW / "llm_about"
    assert not (new_llm / "identities.yaml").exists()
    assert not (new_llm / "123456/identities.yaml").exists()



