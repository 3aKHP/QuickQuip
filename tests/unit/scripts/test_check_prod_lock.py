from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from scripts.ci.check_prod_lock import validate_prod_lock

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT = REPO_ROOT / "scripts" / "ci" / "check_prod_lock.py"
VALID_HASH = "sha256:" + "a" * 64


def _write(path: Path, content: str) -> Path:
    path.write_text(content, encoding="utf-8")
    return path


def _sample_requirements() -> str:
    return (
        "filelock>=3.12.0\n"
        "jieba>=0.42.1\n"
        'pywin32>=300; sys_platform == "win32"\n'
        'uvloop>=0.20; sys_platform == "linux" and python_version == "3.12"\n'
    )


def _sample_lock(extra: str = "") -> str:
    return (
        "# Target platform: Linux x86_64, Python 3.12\n"
        "# See docs/dev/workflow.md for update policy.\n"
        "filelock==4.7.0 \\\n"
        f"    --hash={VALID_HASH}\n"
        "    # via -r requirements.txt\n"
        "jieba==0.42.1 \\\n"
        f"    --hash={VALID_HASH}\n"
        "uvloop==0.24.0 \\\n"
        f"    --hash={VALID_HASH}\n"
        f"{extra}"
    )


def test_repo_prod_lock_passes_cli():
    result = subprocess.run(
        [sys.executable, str(SCRIPT)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert "OK (" in result.stdout
    assert "requirements.txt" in result.stdout


def test_valid_fixture_allows_public_docs_dev_and_skips_non_linux_markers(tmp_path: Path):
    reqs = _write(tmp_path / "requirements.txt", _sample_requirements())
    lock = _write(tmp_path / "requirements-prod.txt", _sample_lock())

    count, errors = validate_prod_lock(lock, reqs)
    assert count == 3
    assert errors == []


def test_rejects_private_dev_path_comment(tmp_path: Path):
    reqs = _write(tmp_path / "requirements.txt", _sample_requirements())
    private_dir = "d" + "ev"
    private_sub = "sand" + "box"
    lock = _write(
        tmp_path / "requirements-prod.txt",
        _sample_lock(f"    #   -c {private_dir}/{private_sub}/example/pinned.txt\n"),
    )

    _, errors = validate_prod_lock(lock, reqs)
    assert any("private dev/ path" in err for err in errors)


def test_rejects_missing_sha256_hash(tmp_path: Path):
    reqs = _write(tmp_path / "requirements.txt", "filelock>=3.12.0\n")
    lock = _write(tmp_path / "requirements-prod.txt", "filelock==4.7.0\n")

    _, errors = validate_prod_lock(lock, reqs)
    assert any("missing --hash=sha256:" in err for err in errors)


def test_rejects_non_exact_pin_and_unsatisfied_constraint(tmp_path: Path):
    reqs = _write(tmp_path / "requirements.txt", "filelock>=4.0.0\njieba>=0.42.1\n")
    lock = _write(
        tmp_path / "requirements-prod.txt",
        f"filelock==3.20.3 --hash={VALID_HASH}\njieba>=0.42.1 --hash={VALID_HASH}\n",
    )

    _, errors = validate_prod_lock(lock, reqs)
    assert any("does not satisfy" in err for err in errors)
    assert any("exact == pin" in err for err in errors)


def test_rejects_duplicate_normalized_package_names(tmp_path: Path):
    reqs = _write(tmp_path / "requirements.txt", "PyYAML>=6.0\n")
    lock = _write(
        tmp_path / "requirements-prod.txt",
        f"PyYAML==6.0.5 --hash={VALID_HASH}\npyyaml==6.0.5 --hash={VALID_HASH}\n",
    )

    _, errors = validate_prod_lock(lock, reqs)
    assert any("duplicate package entry: pyyaml" in err for err in errors)


def test_rejects_disallowed_options_paths_and_urls(tmp_path: Path):
    reqs = _write(tmp_path / "requirements.txt", "filelock>=3.12.0\n")
    lock = _write(
        tmp_path / "requirements-prod.txt",
        "\n".join(
            [
                "-c constraints.txt",
                "-r other.txt",
                "-e .",
                "filelock @ https://example.com/filelock-4.7.0.whl",
                f"filelock==4.7.0 --hash={VALID_HASH}",
                "./local_pkg",
            ]
        )
        + "\n",
    )

    _, errors = validate_prod_lock(lock, reqs)
    assert any("-c constraints.txt" in err for err in errors)
    assert any("-r other.txt" in err for err in errors)
    assert any("-e ." in err for err in errors)
    assert any("local path or URL" in err for err in errors)
    assert any("./local_pkg" in err for err in errors)


def test_rejects_missing_direct_linux_dependency(tmp_path: Path):
    reqs = _write(tmp_path / "requirements.txt", _sample_requirements())
    lock = _write(
        tmp_path / "requirements-prod.txt",
        f"filelock==4.7.0 --hash={VALID_HASH}\njieba==0.42.1 --hash={VALID_HASH}\n",
    )

    _, errors = validate_prod_lock(lock, reqs)
    assert any("missing direct Linux/Python 3.12 dependency: uvloop" in err for err in errors)


def test_rejects_environment_marker_and_extras(tmp_path: Path):
    reqs = _write(tmp_path / "requirements.txt", "filelock>=3.12.0\njieba>=0.42.1\n")
    lock = _write(
        tmp_path / "requirements-prod.txt",
        "\n".join(
            [
                f'filelock==4.7.0; sys_platform == "win32" --hash={VALID_HASH}',
                f"jieba[extra]==0.42.1 --hash={VALID_HASH}",
            ]
        )
        + "\n",
    )

    _, errors = validate_prod_lock(lock, reqs)
    assert any("disallowed environment marker" in err and "filelock" in err for err in errors)
    assert any("disallowed extras" in err and "jieba" in err for err in errors)
