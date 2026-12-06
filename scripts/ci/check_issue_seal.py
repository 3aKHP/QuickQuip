#!/usr/bin/env python3
"""Verify consistency across issue-seal manifest, public key, and Pages encryptor."""

from __future__ import annotations

import hashlib
import json
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
MANIFEST_PATH = ROOT / ".github/issue-seal.json"
PUBKEY_PATH = ROOT / ".github/private-context.pub"
PAGE_HTML_PATH = ROOT / ".github/pages/seal/index.html"
PAGE_JS_PATH = ROOT / ".github/pages/seal/seal.js"
VENDOR_JS_PATH = ROOT / ".github/pages/seal/vendor-crypto.js"
LICENSES_PATH = ROOT / ".github/pages/seal/THIRD-PARTY-LICENSES.txt"


def main() -> int:
    errors: list[str] = []

    for path in (
        MANIFEST_PATH,
        PUBKEY_PATH,
        PAGE_HTML_PATH,
        PAGE_JS_PATH,
        VENDOR_JS_PATH,
        LICENSES_PATH,
    ):
        if not path.is_file():
            errors.append(f"Missing required file: {path.relative_to(ROOT).as_posix()}")
    if errors:
        for err in errors:
            print(err, file=sys.stderr)
        return 1

    try:
        manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        rel = MANIFEST_PATH.relative_to(ROOT).as_posix()
        print(f"Invalid JSON in {rel}: {exc}", file=sys.stderr)
        return 1

    keys = manifest.get("keys")
    if not isinstance(keys, list) or not keys:
        errors.append("Manifest must contain a non-empty 'keys' list.")
        keys = []

    active_keys = [k for k in keys if isinstance(k, dict) and k.get("status") == "active"]
    if len(active_keys) != 1:
        errors.append(f"Expected exactly 1 active key in manifest, found {len(active_keys)}.")

    pubkey = PUBKEY_PATH.read_text(encoding="utf-8").strip()
    page_js = PAGE_JS_PATH.read_text(encoding="utf-8")
    page_html = PAGE_HTML_PATH.read_text(encoding="utf-8")

    if len(active_keys) == 1:
        active = active_keys[0]
        recipient = str(active.get("recipient", ""))
        fingerprint = str(active.get("fingerprint_sha256", ""))
        key_id = str(active.get("key_id", ""))
        repo_id = str(manifest.get("repo_id", ""))
        repo = str(manifest.get("repo", ""))

        expected_fp = hashlib.sha256(recipient.encode("utf-8")).hexdigest()
        if fingerprint != expected_fp:
            errors.append(
                f"Active key fingerprint_sha256 mismatch: manifest has {fingerprint!r}, "
                f"computed {expected_fp!r}."
            )

        if pubkey != recipient:
            errors.append(
                ".github/private-context.pub does not match manifest active key recipient."
            )

        for label, needle in (
            ("repo_id", repo_id),
            ("repo", repo),
            ("key_id", key_id),
            ("recipient", recipient),
            ("fingerprint_sha256", fingerprint),
        ):
            if not needle or needle not in page_js:
                errors.append(f".github/pages/seal/seal.js is missing active manifest {label}.")

        for key in keys:
            if isinstance(key, dict) and key.get("status") != "active":
                inactive_recipient = str(key.get("recipient", ""))
                if (
                    inactive_recipient
                    and inactive_recipient != recipient
                    and inactive_recipient in page_js
                ):
                    errors.append(
                        f".github/pages/seal/seal.js still embeds non-active key "
                        f"{key.get('key_id', '<unknown>')}."
                    )

    if 'spellcheck="false"' not in page_html:
        errors.append('.github/pages/seal/index.html must disable spellcheck on plaintext input.')
    if "connect-src 'none'" not in page_html:
        errors.append(".github/pages/seal/index.html must enforce CSP connect-src 'none'.")

    if errors:
        for err in errors:
            print(err, file=sys.stderr)
        return 1

    print("OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
