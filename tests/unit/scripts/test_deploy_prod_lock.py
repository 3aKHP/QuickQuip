"""Tests for locked production dependency wiring in Docker and deployment state."""

from __future__ import annotations

import json
import os
from pathlib import Path
import runpy
import sys

import pytest


PROJECT = Path(__file__).resolve().parents[3]
STATE = runpy.run_path(str(PROJECT / "scripts/deploy/server/deploy-state.py"))


def _write_fake_docker(bin_dir: Path) -> None:
    services = {
        "services": {
            "quickquip": {"container_name": "quickquip"},
            "web-admin": {"container_name": "web-admin"},
        }
    }
    docker = bin_dir / "docker"
    docker.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "args = sys.argv[1:]\n"
        'if args[0] == "compose" and "config" in args and "--format" in args:\n'
        f"    print({json.dumps(services)!r})\n"
        'elif args[0] == "inspect":\n'
        '    print("sha256:fake")\n',
        encoding="utf-8",
    )
    docker.chmod(0o700)


def test_deploy_manifest_includes_requirements_prod() -> None:
    entries = [
        line.strip()
        for line in (PROJECT / "scripts/deploy/deploy-manifest.txt").read_text("utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    assert "requirements-prod.txt" in entries


@pytest.mark.skipif(
    os.name != "posix",
    reason="server deploy-state.py requires POSIX filesystem semantics",
)
@pytest.mark.parametrize("present", [True, False])
def test_capture_baseline_handles_optional_requirements_prod(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, present: bool
) -> None:
    root = tmp_path / "server"
    (root / "prod").mkdir(parents=True)
    (root / ".env").write_text("TOKEN=synthetic\n", encoding="utf-8")
    (root / "prod/docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
    (root / "requirements.txt").write_text("jieba>=0.42.1\n", encoding="utf-8")
    if present:
        (root / "requirements-prod.txt").write_text("jieba==0.42.1\n", encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _write_fake_docker(bin_dir)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")

    baseline = tmp_path / "baseline"
    STATE["capture_baseline"](root, baseline)

    copied = baseline / "requirements-prod.txt"
    assert copied.is_file() is present
    if present:
        assert copied.read_text("utf-8") == "jieba==0.42.1\n"


@pytest.mark.parametrize("rel_path", ["Dockerfile", "docker/Dockerfile.prod"])
def test_dockerfiles_use_opt_venv_and_hashed_lockfile(rel_path: str) -> None:
    content = (PROJECT / rel_path).read_text(encoding="utf-8")
    assert "COPY requirements.txt requirements-prod.txt" in content
    assert "--require-hashes -r requirements-prod.txt" in content
    assert "ENV VIRTUAL_ENV=/opt/venv" in content
    assert 'PATH="/opt/venv/bin:$PATH"' in content
