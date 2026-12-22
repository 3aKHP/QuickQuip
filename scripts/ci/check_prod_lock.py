"""Validate requirements-prod.txt against repo lockfile invariants.

Checks that the Linux x86_64 / Python 3.12 runtime production lockfile:
1. Contains no references to private repository-root ``dev/`` paths (allowing
   public ``docs/dev/`` references).
2. Pins every dependency with an exact ``==`` version and at least one
   ``--hash=sha256:`` digest.
3. Contains no option lines (such as ``-c``, ``-r``, ``-e``, index flags),
   local filesystem paths, or URL / direct references.
4. Covers every direct dependency in ``requirements.txt`` applicable to Linux
   x86_64 on Python 3.12 and satisfies its version specifier.
5. Contains no duplicate normalized package names.

Usage::

    python scripts/ci/check_prod_lock.py
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_LOCK = ROOT / "requirements-prod.txt"
DEFAULT_REQUIREMENTS = ROOT / "requirements.txt"

LINUX_PY312_ENV: dict[str, str] = {
    "implementation_name": "cpython",
    "implementation_version": "3.12.0",
    "os_name": "posix",
    "platform_machine": "x86_64",
    "platform_python_implementation": "CPython",
    "platform_release": "6.0.0",
    "platform_system": "Linux",
    "platform_version": "#1 SMP",
    "python_full_version": "3.12.0",
    "python_version": "3.12",
    "sys_platform": "linux",
}

# Reject repository-root dev/ paths while permitting public docs/dev/ paths.
PRIVATE_DEV_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_./-])(?:\./)?dev/"
    r"|(?<!docs)(?<!/docs)/dev/(?:archive|sandbox|tools|docs|changelog|drafts|scripts)\b"
)
HASH_TOKEN_RE = re.compile(r"(?<!\S)--hash=([^\s]+)")
SHA256_HASH_RE = re.compile(r"^sha256:[0-9a-fA-F]{64}$")
LOCAL_PATH_PREFIXES = ("/", "./", "../", "~/")


def _strip_comment(line: str) -> str:
    stripped = line.lstrip()
    if stripped.startswith("#"):
        return ""
    # In pip requirements files, inline comments must be preceded by whitespace.
    parts = re.split(r"\s+#", line, maxsplit=1)
    return parts[0].strip()


def _iter_logical_lines(text: str) -> list[tuple[int, str]]:
    """Collapse backslash line continuations into (start_lineno, logical_line)."""
    logical: list[tuple[int, str]] = []
    buffer: list[str] = []
    start_lineno = 0

    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        without_comment = _strip_comment(raw_line)
        if not without_comment:
            if buffer:
                logical.append((start_lineno, " ".join(buffer).strip()))
                buffer.clear()
            continue

        if not buffer:
            start_lineno = lineno

        if without_comment.endswith("\\"):
            buffer.append(without_comment[:-1].strip())
        else:
            buffer.append(without_comment)
            logical.append((start_lineno, " ".join(buffer).strip()))
            buffer.clear()

    if buffer:
        logical.append((start_lineno, " ".join(buffer).strip()))

    return logical


def _parse_direct_requirements(
    req_path: Path,
) -> tuple[dict[str, Requirement], list[str]]:
    errors: list[str] = []
    if not req_path.is_file():
        return {}, [f"Missing requirements file: {req_path}"]

    try:
        text = req_path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        return {}, [f"Invalid UTF-8 in {req_path}: {exc}"]

    direct: dict[str, Requirement] = {}
    for lineno, line in _iter_logical_lines(text):
        if line.startswith("-"):
            errors.append(
                f"{req_path.name}:{lineno}: unexpected option line in requirements: {line}"
            )
            continue
        try:
            req = Requirement(line)
        except InvalidRequirement as exc:
            errors.append(f"{req_path.name}:{lineno}: invalid requirement {line!r}: {exc}")
            continue
        if req.marker is not None and not req.marker.evaluate(LINUX_PY312_ENV):
            continue
        canonical = canonicalize_name(req.name)
        direct[canonical] = req

    return direct, errors


def _parse_lock_file(lock_path: Path) -> tuple[dict[str, Version], list[str]]:
    errors: list[str] = []
    if not lock_path.is_file():
        return {}, [f"Missing lockfile: {lock_path}"]

    try:
        text = lock_path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        return {}, [f"Invalid UTF-8 in {lock_path}: {exc}"]

    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        match = PRIVATE_DEV_PATH_RE.search(raw_line)
        if match:
            errors.append(
                f"{lock_path.name}:{lineno}: disallowed private dev/ path reference: "
                f"{raw_line.strip()}"
            )

    locked: dict[str, Version] = {}
    for lineno, line in _iter_logical_lines(text):
        if line.startswith("-"):
            errors.append(
                f"{lock_path.name}:{lineno}: disallowed option/include line: {line}"
            )
            continue

        hashes = HASH_TOKEN_RE.findall(line)
        req_text = HASH_TOKEN_RE.sub("", line).strip()

        if req_text.startswith("-") or re.search(r"\s--?[A-Za-z]", req_text):
            errors.append(
                f"{lock_path.name}:{lineno}: disallowed option flag in requirement: {line}"
            )
            continue

        if req_text.startswith(LOCAL_PATH_PREFIXES) or "://" in req_text or "@" in req_text:
            errors.append(
                f"{lock_path.name}:{lineno}: disallowed local path or URL reference: {req_text}"
            )
            continue

        try:
            req = Requirement(req_text)
        except InvalidRequirement as exc:
            errors.append(
                f"{lock_path.name}:{lineno}: invalid requirement {req_text!r}: {exc}"
            )
            continue

        if req.url is not None:
            errors.append(
                f"{lock_path.name}:{lineno}: disallowed URL reference for {req.name}: {req.url}"
            )
            continue

        if req.marker is not None:
            errors.append(
                f"{lock_path.name}:{lineno}: disallowed environment marker for "
                f"{req.name}: {req.marker}"
            )
            continue

        if req.extras:
            extras = ", ".join(sorted(req.extras))
            errors.append(
                f"{lock_path.name}:{lineno}: disallowed extras for {req.name}: [{extras}]"
            )
            continue

        specs = list(req.specifier)
        if len(specs) != 1 or specs[0].operator != "==" or "*" in specs[0].version:
            errors.append(
                f"{lock_path.name}:{lineno}: dependency must use an exact == pin: {req_text}"
            )
            continue

        try:
            version = Version(specs[0].version)
        except InvalidVersion as exc:
            errors.append(
                f"{lock_path.name}:{lineno}: invalid version for {req.name}: {exc}"
            )
            continue

        if not hashes:
            errors.append(
                f"{lock_path.name}:{lineno}: missing --hash=sha256: digest for "
                f"{req.name}=={version}"
            )
        else:
            for digest in hashes:
                if not SHA256_HASH_RE.match(digest):
                    errors.append(
                        f"{lock_path.name}:{lineno}: invalid hash format for {req.name}: {digest}"
                    )

        canonical = canonicalize_name(req.name)
        if canonical in locked:
            errors.append(
                f"{lock_path.name}:{lineno}: duplicate package entry: {canonical}"
            )
            continue
        locked[canonical] = version

    return locked, errors


def validate_prod_lock(lock_path: Path, requirements_path: Path) -> tuple[int, list[str]]:
    """Validate ``lock_path`` against ``requirements_path``.

    Returns ``(locked_package_count, errors)``.
    """
    direct, req_errors = _parse_direct_requirements(requirements_path)
    locked, lock_errors = _parse_lock_file(lock_path)
    errors = [*req_errors, *lock_errors]

    for canonical, req in sorted(direct.items()):
        version = locked.get(canonical)
        if version is None:
            errors.append(
                f"{lock_path.name}: missing direct Linux/Python 3.12 dependency: {req.name}"
            )
            continue
        if version not in req.specifier:
            errors.append(
                f"{lock_path.name}: {req.name}=={version} does not satisfy "
                f"{requirements_path.name} constraint {req.specifier}"
            )

    return len(locked), errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate requirements-prod.txt invariants.")
    parser.add_argument(
        "--lock",
        type=Path,
        default=DEFAULT_LOCK,
        help="Path to requirements-prod.txt (default: repo root).",
    )
    parser.add_argument(
        "--requirements",
        type=Path,
        default=DEFAULT_REQUIREMENTS,
        help="Path to requirements.txt (default: repo root).",
    )
    args = parser.parse_args(argv)

    count, errors = validate_prod_lock(args.lock, args.requirements)
    if errors:
        for err in errors:
            print(f"FAIL {err}", file=sys.stderr)
        print(f"\n{len(errors)} lockfile validation error(s).", file=sys.stderr)
        return 1

    print(f"OK ({count} packages verified against {args.requirements.name})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
