"""Tracked deployment clients preserve private connection settings and upload their worker."""

import base64
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[3]


@pytest.mark.parametrize("shell", ["bash", "powershell"])
@pytest.mark.parametrize("override", [False, True])
def test_status_uses_project_connection_and_tracked_worker(tmp_path, shell, override):
    executable = shutil.which("pwsh" if shell == "powershell" else "bash")
    if not executable or (shell == "bash" and os.name == "nt"):
        pytest.skip("Client shell is unavailable on this platform")
    project = tmp_path / "private project"
    directory = project / "scripts/deploy"
    (directory / "server").mkdir(parents=True)
    for name in (
        "deploy-v4.sh",
        "deploy-v4.ps1",
        "server/remote-deploy-v4.sh",
        "server/deploy-state.py",
    ):
        shutil.copyfile(ROOT / "scripts/deploy" / name, directory / name)
    (project / ".env").write_text(
        "QUICKQUIP_DEPLOY_SSH_HOST=configured-host\nQUICKQUIP_DEPLOY_REMOTE_DIR=/srv/configured\n"
    )
    binary = tmp_path / "bin"
    binary.mkdir()
    trace = tmp_path / "transport.jsonl"
    for name in ("ssh", "scp"):
        helper = binary / (name + ".py" if os.name == "nt" else name)
        helper.write_text(
            f"#!{sys.executable}\n"
            "import json,os,sys\n"
            "with open(os.environ['TRANSPORT_TRACE'],'a') as f:\n"
            f"    f.write(json.dumps([{name!r},sys.argv[1:]])+'\\n')\n"
            "if sys.argv[-1].startswith('cat '): print('0')\n"
        )
        helper.chmod(0o700)
        if os.name == "nt":
            (binary / (name + ".cmd")).write_text(
                f'@echo off\n"{sys.executable}" "{helper}" %*\nexit /b %errorlevel%\n'
            )
    if os.name == "nt":
        (binary / "python3.cmd").write_text(
            f'@echo off\n"{sys.executable}" %*\nexit /b %errorlevel%\n'
        )
    else:
        python = binary / "python3"
        python.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
        python.chmod(0o700)
    if shell == "bash":
        command = [
            executable,
            str(directory / "deploy-v4.sh"),
            "--status",
            "--message",
            "Owner's 更新",
        ]
        if override:
            command += ["--host-alias", "explicit-host", "--remote-dir", "/srv/explicit"]
    else:
        command = [
            executable,
            "-NoProfile",
            "-File",
            str(directory / "deploy-v4.ps1"),
            "-Status",
            "-Message",
            "Owner's 更新",
        ]
        if override:
            command += ["-HostAlias", "explicit-host", "-RemoteDir", "/srv/explicit"]
    result = subprocess.run(
        command,
        cwd=tmp_path,
        env={
            **os.environ,
            "PATH": str(binary) + os.pathsep + os.environ["PATH"],
            "PYTHONPATH": str(ROOT / "src"),
            "TRANSPORT_TRACE": str(trace),
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    calls = [json.loads(line) for line in trace.read_text().splitlines()]
    host = "explicit-host" if override else "configured-host"
    remote = "/srv/explicit" if override else "/srv/configured"
    assert all(host in args for name, args in calls if name == "ssh")
    upload = next(args for name, args in calls if name == "scp")
    assert str(directory / "server/remote-deploy-v4.sh") in upload
    assert any(value.startswith(host + ":" + remote + "/.deploy/incoming/") for value in upload)
    encoded = base64.b64encode("Owner's 更新".encode()).decode()
    assert any(
        "DEPLOY_NOTE_B64='" + encoded + "'" in args[-1] for name, args in calls if name == "ssh"
    )


EXCLUDED_RESIDUE = (
    "src/quickquip.egg-info/PKG-INFO",
    "src/sample-1.0.dist-info/METADATA",
    "src/quickquip/legacy.pyo",
    "src/.pytest_cache/v/cache/nodeids",
    "src/.mypy_cache/3.12/cache.json",
    "src/.ruff_cache/content",
)


def _setup_deploy_project(tmp_path: Path) -> tuple[Path, Path]:
    project = tmp_path / "project"
    directory = project / "scripts/deploy"
    (directory / "server").mkdir(parents=True)
    for name in (
        "deploy-v4.sh",
        "deploy-v4.ps1",
        "deploy-manifest.txt",
        "server/remote-deploy-v4.sh",
        "server/deploy-state.py",
    ):
        shutil.copyfile(ROOT / "scripts/deploy" / name, directory / name)
    for entry in (directory / "deploy-manifest.txt").read_text().splitlines():
        target = project / entry
        if (ROOT / entry).is_dir():
            target.mkdir(parents=True, exist_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("synthetic\n")
    (project / "pyproject.toml").write_text('[project]\nversion = "1.17.1"\n')
    (project / ".env").write_text(
        "QUICKQUIP_DEPLOY_SSH_HOST=configured-host\nQUICKQUIP_DEPLOY_REMOTE_DIR=/srv/configured\n"
    )
    (project / "frontend").mkdir(exist_ok=True)
    for script in ("check_bot.sh", "cron_check_bot.sh"):
        (project / "scripts/ops" / script).write_text("#!/bin/sh\nexit 0\n")
    (project / "src/quickquip").mkdir(parents=True, exist_ok=True)
    (project / "src/quickquip/app.py").write_text("print('ok')\n")
    # Retired local identities.yaml must never be uploaded and mask server $Prev seeds,
    # while _example/identities.yaml, identities.yaml.example, and vocab.yaml remain uploaded.
    (project / "llm_about/identities.yaml").write_text(
        "people:\n  - name: LocalStale\n", encoding="utf-8"
    )
    (project / "llm_about/123456").mkdir(parents=True, exist_ok=True)
    (project / "llm_about/123456/identities.yaml").write_text(
        "people:\n  - name: LocalGroup\n", encoding="utf-8"
    )
    (project / "llm_about/123456/vocab.yaml").write_text(
        "部分黑话解析: {}\n", encoding="utf-8"
    )
    (project / "llm_about/_example").mkdir(parents=True, exist_ok=True)
    (project / "llm_about/_example/identities.yaml").write_text("people: []\n", encoding="utf-8")
    (project / "llm_about/identities.yaml.example").write_text("people: []\n", encoding="utf-8")
    (project / "llm_about/vocab.yaml").write_text("部分黑话解析: {}\n", encoding="utf-8")
    for rel in EXCLUDED_RESIDUE:
        path = project / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("residue\n")

    binary = tmp_path / "bin"
    binary.mkdir()
    if os.name == "nt":
        (binary / "pnpm.cmd").write_text("@echo off\nexit /b 0\n")
        (binary / "python3.cmd").write_text(
            f'@echo off\n"{sys.executable}" %*\nexit /b %errorlevel%\n'
        )
    else:
        for name, body in (
            ("pnpm", "#!/bin/sh\nexit 0\n"),
            ("python3", f'#!/bin/sh\nexec "{sys.executable}" "$@"\n'),
            ("scp", "#!/bin/sh\nexit 0\n"),
            (
                "ssh",
                "#!/bin/sh\n"
                "for last; do :; done\n"
                'case "$last" in cat\\ *) echo 0 ;; esac\n',
            ),
        ):
            helper = binary / name
            helper.write_text(body)
            helper.chmod(0o700)
    real_rsync = shutil.which("rsync")
    if real_rsync and os.name != "nt":
        rsync_wrapper = binary / "rsync"
        rsync_wrapper.write_text(
            f"#!{sys.executable}\n"
            "import os, sys\n"
            "args, skip = [], False\n"
            "for arg in sys.argv[1:]:\n"
            "    if skip:\n"
            "        skip = False\n"
            "        continue\n"
            '    if arg == "--rsh":\n'
            "        skip = True\n"
            "        continue\n"
            '    if arg.endswith("/tree/"):\n'
            '        arg = os.environ["RSYNC_TREE_DEST"] + "/"\n'
            '    elif arg.endswith("/shared/"):\n'
            '        arg = os.environ["RSYNC_SHARED_DEST"] + "/"\n'
            "    args.append(arg)\n"
            f"os.execv({real_rsync!r}, [{real_rsync!r}, *args])\n"
        )
        rsync_wrapper.chmod(0o700)
    return project, binary


@pytest.mark.parametrize("dry_run", [True, False])
def test_bash_deploy_excludes_packaging_and_cache_artifacts(tmp_path, dry_run):
    if os.name == "nt" or not shutil.which("bash"):
        pytest.skip("bash is unavailable on this platform")
    if not shutil.which("tar") or (not dry_run and not shutil.which("rsync")):
        pytest.skip("tar or rsync is unavailable on this platform")
    project, binary = _setup_deploy_project(tmp_path)
    tree_dest = tmp_path / "tree-dest"
    shared_dest = tmp_path / "shared-dest"
    tree_dest.mkdir()
    shared_dest.mkdir()
    cmd = ["bash", str(project / "scripts/deploy/deploy-v4.sh")]
    cmd += ["--dry-run"] if dry_run else ["--config-sync", "off", "--env", "local"]
    result = subprocess.run(
        cmd,
        cwd=tmp_path,
        env={
            **os.environ,
            "PATH": str(binary) + os.pathsep + os.environ["PATH"],
            "PYTHONPATH": str(ROOT / "src"),
            "RSYNC_TREE_DEST": str(tree_dest),
            "RSYNC_SHARED_DEST": str(shared_dest),
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    if dry_run:
        listing = result.stdout + result.stderr
        listing_lines = {line.strip().lstrip("./") for line in listing.splitlines()}
        assert "src/quickquip/app.py" in listing
        assert "llm_about/_example/identities.yaml" in listing_lines
        assert "llm_about/identities.yaml.example" in listing_lines
        assert "llm_about/vocab.yaml" in listing_lines
        assert "llm_about/123456/vocab.yaml" in listing_lines
        assert "llm_about/identities.yaml" not in listing_lines
        assert "llm_about/123456/identities.yaml" not in listing_lines
        for rel in EXCLUDED_RESIDUE:
            assert rel not in listing
            top_entry = Path(rel).parts[1]
            if top_entry != "quickquip":
                assert top_entry not in listing
    else:
        assert (tree_dest / "src/quickquip/app.py").read_text() == "print('ok')\n"
        assert (tree_dest / "llm_about/_example/identities.yaml").exists()
        assert (tree_dest / "llm_about/identities.yaml.example").exists()
        assert (tree_dest / "llm_about/vocab.yaml").exists()
        assert (tree_dest / "llm_about/123456/vocab.yaml").exists()
        assert not (tree_dest / "llm_about/identities.yaml").exists()
        assert not (tree_dest / "llm_about/123456/identities.yaml").exists()
        for rel in EXCLUDED_RESIDUE:
            assert not (tree_dest / rel).exists()
            top_entry = Path(rel).parts[1]
            if top_entry != "quickquip":
                assert not (tree_dest / "src" / top_entry).exists()


def test_powershell_deploy_dry_run_excludes_packaging_and_cache_artifacts(tmp_path):
    pwsh = shutil.which("pwsh")
    if not pwsh or not shutil.which("tar"):
        pytest.skip("pwsh or tar is unavailable on this platform")
    project, binary = _setup_deploy_project(tmp_path)
    (project / "src/quickquip/foo.pyc").write_text("compiled\n")
    result = subprocess.run(
        [
            pwsh,
            "-NoProfile",
            "-File",
            str(project / "scripts/deploy/deploy-v4.ps1"),
            "-DryRun",
        ],
        cwd=tmp_path,
        env={
            **os.environ,
            "PATH": str(binary) + os.pathsep + os.environ["PATH"],
            "PYTHONPATH": str(ROOT / "src"),
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    listing = result.stdout + result.stderr
    listing_lines = {line.strip().lstrip("./") for line in listing.splitlines()}
    assert "src/quickquip/app.py" in listing
    assert "foo.pyc" not in listing
    assert "llm_about/_example/identities.yaml" in listing_lines
    assert "llm_about/identities.yaml.example" in listing_lines
    assert "llm_about/vocab.yaml" in listing_lines
    assert "llm_about/123456/vocab.yaml" in listing_lines
    assert "llm_about/identities.yaml" not in listing_lines
    assert "llm_about/123456/identities.yaml" not in listing_lines
    for rel in EXCLUDED_RESIDUE:
        assert rel not in listing
        top_entry = Path(rel).parts[1]
        if top_entry != "quickquip":
            assert top_entry not in listing
