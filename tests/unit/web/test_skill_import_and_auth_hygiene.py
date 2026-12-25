"""Tests for skill import guards, stash hygiene, auth binding, SSE caps, and body limits."""
from __future__ import annotations

import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import os
import sqlite3
import threading
import time
import types
from unittest.mock import MagicMock
import zipfile
import zlib

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from quickquip.app.web import (
    app as web_app,
    auth,
    skill_import,
    skill_import_github,
    skill_import_stash,
)
from quickquip.app.web.routes import environment as env_routes
from quickquip.app.web.routes import logs as logs_routes
from quickquip.app.web.routes import skills as skills_routes
from quickquip.app.web.routes import tieba as tieba_routes
from quickquip.app.web.session_store import WebAdminSessionStore
from quickquip.environment.store import Store


def _skill_md(name: str, description: str = "A test skill") -> bytes:
    return f"---\nname: {name}\ndescription: {description}\n---\n\nBody text.\n".encode()


def _make_zip(files: dict[str, bytes], *, dirs: tuple[str, ...] = ()) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for d in dirs:
            zf.writestr(d if d.endswith("/") else f"{d}/", b"")
        for path, data in files.items():
            zf.writestr(path, data)
    return buf.getvalue()


def _make_zip_with_duplicates(entries: list[tuple[str, bytes]]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path, data in entries:
            zf.writestr(path, data)
    return buf.getvalue()


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _forge_zip_header_file_size(zip_bytes: bytes, entry_name: str, fake_size: int) -> bytes:
    """Rewrite uncompressed size fields in local & central headers for a stored/deflated entry."""
    data = bytearray(zip_bytes)
    name_bytes = entry_name.encode("utf-8")
    # Local file header signature PK\x03\x04
    lpos = data.find(b"PK\x03\x04")
    while lpos != -1:
        nlen = int.from_bytes(data[lpos + 26 : lpos + 28], "little")
        ename = bytes(data[lpos + 30 : lpos + 30 + nlen])
        if ename == name_bytes:
            data[lpos + 22 : lpos + 26] = fake_size.to_bytes(4, "little")
        lpos = data.find(b"PK\x03\x04", lpos + 4)
    # Central directory header signature PK\x01\x02
    cpos = data.find(b"PK\x01\x02")
    while cpos != -1:
        nlen = int.from_bytes(data[cpos + 28 : cpos + 30], "little")
        ename = bytes(data[cpos + 46 : cpos + 46 + nlen])
        if ename == name_bytes:
            data[cpos + 24 : cpos + 28] = fake_size.to_bytes(4, "little")
        cpos = data.find(b"PK\x01\x02", cpos + 4)
    return bytes(data)


# ── QQ-V03: ZIP bomb streaming, raw entry cap, corrupt stream ───────


def test_ingest_zip_bomb_forged_file_size_rejected_streaming(monkeypatch):
    monkeypatch.setattr(skill_import, "MAX_IMPORT_FILE_BYTES", 1024)
    monkeypatch.setattr(skill_import, "MAX_IMPORT_TOTAL_BYTES", 2048)
    raw = _make_zip({"bomb.txt": b"A" * 16_384})
    assert len(raw) < 512
    forged = _forge_zip_header_file_size(raw, "bomb.txt", 10)

    # Forged smaller header size triggers zipfile Bad CRC-32 -> HTTP 422
    with pytest.raises(skill_import.HTTPException) as exc:
        skill_import.ingest_zip_bytes(forged)
    assert exc.value.status_code == 422

    # Stream returning more bytes than declared header is stopped at MAX_IMPORT_FILE_BYTES + 1
    class _BombStream:
        def __init__(self):
            self.reads = 0

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, size=-1):
            self.reads += 1
            return b"A" * size

    real_zip = zipfile.ZipFile
    bomb_stream = _BombStream()

    class _PatchedZip(real_zip):
        def open(self, name, mode="r", pwd=None, *, force_zip64=False):
            return bomb_stream

    small_zip = _make_zip({"bomb.txt": b"small"})
    monkeypatch.setattr(skill_import.zipfile, "ZipFile", _PatchedZip)
    with pytest.raises(skill_import.HTTPException) as exc2:
        skill_import.ingest_zip_bytes(small_zip)
    assert exc2.value.status_code == 422
    assert "per-file limit" in exc2.value.detail
    assert bomb_stream.reads == 1


def test_ingest_zip_bomb_total_limit_streaming_preserves_ingest_limit_error(monkeypatch):
    monkeypatch.setattr(skill_import, "MAX_IMPORT_FILE_BYTES", 64 * 1024)
    monkeypatch.setattr(skill_import, "MAX_IMPORT_TOTAL_BYTES", 10_000)
    raw = _make_zip({"a.bin": b"A" * 8_000, "b.bin": b"B" * 8_000})

    with pytest.raises(skill_import.IngestLimitError) as exc:
        skill_import.ingest_zip_bytes(raw)

    assert exc.value.status_code == 422
    assert "total limit" in exc.value.detail


def test_ingest_zip_raw_entry_scan_limit(monkeypatch):
    monkeypatch.setattr(skill_import, "MAX_IMPORT_RAW_ENTRIES", 5)
    raw = _make_zip({f"outside/f{i}.txt": b"x" for i in range(6)})

    with pytest.raises(skill_import.HTTPException) as exc:
        skill_import.ingest_zip_bytes(raw, scope="skills/foo")

    assert exc.value.status_code == 422
    assert "raw entries" in exc.value.detail


def test_ingest_zip_corrupt_zlib_stream_returns_422(monkeypatch):
    raw = _make_zip({"a.txt": b"hello world"})

    class _ExplodingStream:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, size=-1):
            raise zlib.error("bad stream")

    real_zip = zipfile.ZipFile

    class _PatchedZip(real_zip):
        def open(self, name, mode="r", pwd=None, *, force_zip64=False):
            return _ExplodingStream()

    monkeypatch.setattr(skill_import.zipfile, "ZipFile", _PatchedZip)
    with pytest.raises(skill_import.HTTPException) as exc:
        skill_import.ingest_zip_bytes(raw)

    assert exc.value.status_code == 422
    assert "cannot be extracted" in exc.value.detail


# ── QQ-V04 & R102: duplicates, file/dir collisions, manifest binding ─


def test_ingest_zip_rejects_duplicate_file_entry():
    raw = _make_zip_with_duplicates([("s/SKILL.md", _skill_md("s")), ("s/SKILL.md", b"evil")])
    with pytest.raises(skill_import.HTTPException) as exc:
        skill_import.ingest_zip_bytes(raw)
    assert exc.value.status_code == 422
    assert "duplicate" in exc.value.detail


@pytest.mark.parametrize(
    ("entries", "dirs"),
    [
        ([("a", b"file"), ("a/b", b"nested")], ()),
        ([("a/b", b"nested"), ("a", b"file")], ()),
        ([("a", b"file")], ("a/",)),
        ([("a", b"file")], ("a/b/",)),
    ],
)
def test_ingest_zip_rejects_file_dir_collisions(entries, dirs):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for path, data in entries:
            zf.writestr(path, data)
        for d in dirs:
            zf.writestr(d, b"")
    with pytest.raises(skill_import.HTTPException) as exc:
        skill_import.ingest_zip_bytes(buf.getvalue())
    assert exc.value.status_code == 422
    assert "collides" in exc.value.detail


def test_ingest_folder_rejects_file_dir_collision():
    with pytest.raises(skill_import.HTTPException) as exc:
        skill_import.ingest_folder({"a": _b64(b"file"), "a/b": _b64(b"nested")})
    assert exc.value.status_code == 422
    assert "collides" in exc.value.detail

    with pytest.raises(skill_import.HTTPException) as exc:
        skill_import.ingest_folder({"a/b": _b64(b"nested"), "a": _b64(b"file")})
    assert exc.value.status_code == 422
    assert "collides" in exc.value.detail


def test_install_from_stash_rejects_tampered_payload_and_manifest(tmp_path):
    stash_base = tmp_path / "stash"
    catalog = tmp_path / "skills"
    catalog.mkdir()

    # Tampered file content
    entries = [skill_import.IngestEntry(path="vendor/SKILL.md", data=_skill_md("safe-skill"))]
    token = skill_import_stash.stash_payload(stash_base, entries, kind="zip")
    (stash_base / token / "tree" / "vendor" / "SKILL.md").write_bytes(_skill_md("evil-skill"))
    with pytest.raises(skill_import.HTTPException) as exc:
        skill_import.install_from_stash(stash_base, token, "vendor", catalog)
    assert exc.value.status_code in {409, 422}
    assert not (catalog / "evil-skill").exists()
    assert not (stash_base / token).exists()

    # Missing manifest entry in meta.json
    token2 = skill_import_stash.stash_payload(stash_base, entries, kind="zip")
    meta_path = stash_base / token2 / "meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta.pop("candidates_manifest", None)
    meta_path.write_text(json.dumps(meta), encoding="utf-8")
    with pytest.raises(skill_import.HTTPException) as exc:
        skill_import.install_from_stash(stash_base, token2, "vendor", catalog)
    assert exc.value.status_code == 422
    assert not (stash_base / token2).exists()

    # Name mismatch even if sha256 matches
    token3 = skill_import_stash.stash_payload(stash_base, entries, kind="zip")
    meta_path3 = stash_base / token3 / "meta.json"
    meta3 = json.loads(meta_path3.read_text(encoding="utf-8"))
    meta3["candidates_manifest"]["vendor"]["name"] = "different-name"
    meta_path3.write_text(json.dumps(meta3), encoding="utf-8")
    with pytest.raises(skill_import.HTTPException) as exc:
        skill_import.install_from_stash(stash_base, token3, "vendor", catalog)
    assert exc.value.status_code == 409
    assert not (stash_base / token3).exists()


# ── R095: GitHub URL dot segments & bounded download ────────────────


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/./repo",
        "https://github.com/../repo",
        "https://github.com/owner/.",
        "https://github.com/owner/..",
        "https://github.com/owner/repo/tree/./sub",
        "https://github.com/owner/repo/tree/../sub",
        "https://github.com/owner/repo/tree/main/../secret",
        "https://github.com/owner/repo/tree/main/skills/./foo",
    ],
)
def test_parse_github_url_rejects_dot_segments(url):
    with pytest.raises(skill_import.HTTPException) as exc:
        skill_import_github.parse_github_url(url)
    assert exc.value.status_code == 422


def test_github_download_uses_trust_env_and_wall_timeout(monkeypatch):
    seen_kwargs = {}

    class _FakeResp:
        status_code = 200
        is_redirect = False
        headers = {}
        is_stream_consumed = False

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def iter_raw(self, chunk_size=4096):
            yield b"PK\x05\x06" + b"\x00" * 18

    class _FakeClient:
        def __init__(self, *args, **kwargs):
            seen_kwargs.update(kwargs)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def stream(self, method, url, **kwargs):
            return _FakeResp()

    monkeypatch.setattr(
        skill_import_github,
        "httpx",
        types.SimpleNamespace(
            Client=_FakeClient,
            TimeoutException=httpx.TimeoutException,
            HTTPError=httpx.HTTPError,
        ),
    )
    data = skill_import_github.download_github_zip(
        skill_import_github.GithubTarget(owner="o", repo="r")
    )
    assert data.startswith(b"PK")
    assert seen_kwargs.get("trust_env") is True
    assert seen_kwargs.get("follow_redirects") is False

    # Wall timeout enforcement during streaming
    class _SlowResp(_FakeResp):
        def iter_raw(self, chunk_size=4096):
            time.sleep(0.05)
            yield b"chunk"

    class _SlowClient(_FakeClient):
        def stream(self, method, url, **kwargs):
            return _SlowResp()

    monkeypatch.setattr(skill_import_github, "_GITHUB_WALL_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(
        skill_import_github,
        "httpx",
        types.SimpleNamespace(
            Client=_SlowClient,
            TimeoutException=httpx.TimeoutException,
            HTTPError=httpx.HTTPError,
        ),
    )
    with pytest.raises(skill_import.HTTPException) as exc:
        skill_import_github.download_github_zip(
            skill_import_github.GithubTarget(owner="o", repo="r")
        )
    assert exc.value.status_code == 502
    assert "timed out" in exc.value.detail


# ── QQ-V14: zero-candidate skip, stash quotas, atomic claim & cleanup ─


def test_zero_candidate_local_inspect_creates_no_stash_dir(monkeypatch, tmp_path):
    stash_dir = tmp_path / "stash"
    catalog = tmp_path / "skills"
    catalog.mkdir()
    monkeypatch.setattr(skills_routes, "_STASH_DIR", stash_dir)
    monkeypatch.setattr(skills_routes, "_effective_catalog_dir", lambda: catalog)

    archive = _make_zip({"README.md": b"not a skill\n"})
    res = skills_routes.inspect_import(
        skills_routes.ImportInspectBody(kind="zip", archive_b64=_b64(archive))
    )
    assert res == {"token": "", "candidates": []}
    assert not stash_dir.exists()


def test_stash_quota_fifo_eviction_and_507(monkeypatch, tmp_path):
    base = tmp_path / "stash"
    monkeypatch.setattr(skill_import_stash, "MAX_STASH_COUNT", 2)
    monkeypatch.setattr(skill_import_stash, "MAX_STASH_TOTAL_BYTES", 1024 * 1024)

    e1 = [skill_import.IngestEntry(path="a/SKILL.md", data=b"x" * 40)]
    e2 = [skill_import.IngestEntry(path="b/SKILL.md", data=b"y" * 40)]
    e3 = [skill_import.IngestEntry(path="c/SKILL.md", data=b"z" * 40)]
    t1 = skill_import_stash.stash_payload(base, e1, kind="zip")
    t2 = skill_import_stash.stash_payload(base, e2, kind="zip")
    t3 = skill_import_stash.stash_payload(base, e3, kind="zip")

    assert not (base / t1).exists()
    assert (base / t2).exists()
    assert (base / t3).exists()

    # Byte-quota FIFO eviction (each payload is 4 KiB; cap is 10 KiB -> oldest evicted)
    base_bytes = tmp_path / "stash-bytes"
    monkeypatch.setattr(skill_import_stash, "MAX_STASH_COUNT", 16)
    monkeypatch.setattr(skill_import_stash, "MAX_STASH_TOTAL_BYTES", 10_000)
    b1 = [skill_import.IngestEntry(path="a/SKILL.md", data=b"a" * 4_096)]
    b2 = [skill_import.IngestEntry(path="b/SKILL.md", data=b"b" * 4_096)]
    b3 = [skill_import.IngestEntry(path="c/SKILL.md", data=b"c" * 4_096)]
    bt1 = skill_import_stash.stash_payload(base_bytes, b1, kind="zip")
    bt2 = skill_import_stash.stash_payload(base_bytes, b2, kind="zip")
    bt3 = skill_import_stash.stash_payload(base_bytes, b3, kind="zip")
    assert not (base_bytes / bt1).exists()
    assert (base_bytes / bt2).exists()
    assert (base_bytes / bt3).exists()

    # Single payload exceeding total cap -> 507
    monkeypatch.setattr(skill_import_stash, "MAX_STASH_COUNT", 2)
    monkeypatch.setattr(skill_import_stash, "MAX_STASH_TOTAL_BYTES", 10_000)
    oversized = [skill_import.IngestEntry(path="big/SKILL.md", data=b"w" * 10_001)]
    with pytest.raises(skill_import.HTTPException) as exc:
        skill_import_stash.stash_payload(base, oversized, kind="zip")
    assert exc.value.status_code == 507

    # Actively claimed dirs filling MAX_STASH_COUNT -> 507
    c2, _ = skill_import_stash.claim_stash(base, t2)
    c3, _ = skill_import_stash.claim_stash(base, t3)
    try:
        with pytest.raises(skill_import.HTTPException) as exc:
            skill_import_stash.stash_payload(base, e1, kind="zip")
        assert exc.value.status_code == 507
    finally:
        skill_import_stash.release_claimed_stash(base, t2, c2, restore=False)
        skill_import_stash.release_claimed_stash(base, t3, c3, restore=False)


def test_stash_cleanup_removes_stale_tmp_and_claiming_dirs(tmp_path):
    base = tmp_path / "stash"
    old_ts = time.time() - skill_import_stash.STASH_TTL_SECONDS - 60
    stale_tmp = base / ".tmp-old123"
    stale_tmp.mkdir(parents=True)
    os.utime(stale_tmp, (old_ts, old_ts))
    stale_claim = base / ".claiming-tok-old"
    stale_claim.mkdir(parents=True)
    os.utime(stale_claim, (old_ts, old_ts))
    fresh_claim = base / ".claiming-tok-fresh"
    fresh_claim.mkdir(parents=True)

    skill_import_stash.cleanup_stash(base)

    assert not stale_tmp.exists()
    assert not stale_claim.exists()
    assert fresh_claim.exists()


def test_stash_atomic_creation_leaves_no_tmp_on_error(tmp_path):
    base = tmp_path / "stash"

    class _BadEntry:
        path = "../escape.txt"
        data = b"x"

    with pytest.raises(ValueError):
        skill_import_stash.stash_payload(base, [_BadEntry()], kind="zip")

    assert not [p for p in base.iterdir() if p.name.startswith(".tmp-")]


def test_concurrent_confirm_allows_exactly_one_install(tmp_path):
    stash_base = tmp_path / "stash"
    catalog = tmp_path / "skills"
    catalog.mkdir()
    entries = [skill_import.IngestEntry(path="vendor/SKILL.md", data=_skill_md("race-skill"))]
    token = skill_import_stash.stash_payload(stash_base, entries, kind="zip")

    barrier = threading.Barrier(4)

    def _attempt(_):
        barrier.wait()
        try:
            name, _ = skill_import.install_from_stash(stash_base, token, "vendor", catalog)
            return ("ok", name)
        except skill_import.HTTPException as exc:
            return ("http", exc.status_code)

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(_attempt, range(4)))

    successes = [r for r in results if r[0] == "ok"]
    failures = [r for r in results if r[0] == "http"]
    assert len(successes) == 1
    assert successes[0] == ("ok", "race-skill")
    assert len(failures) == 3
    assert all(code in {404, 409} for _, code in failures)
    assert not (stash_base / token).exists()


# ── QQ-V22 & R066: UTF-8 password compare, fail-closed, rotation ────


@pytest.fixture
def auth_env(tmp_path, monkeypatch):
    monkeypatch.setattr(auth, "_login_fails", {})
    monkeypatch.setattr(auth, "_login_bans", {})
    monkeypatch.setattr(auth, "_login_last_sweep", 0.0)
    sessions = WebAdminSessionStore(tmp_path / "sessions.db")
    monkeypatch.setattr(auth, "_session_store", lambda: sessions)
    state = {"password": "admin-password"}
    monkeypatch.setattr(auth, "get_web_admin_password", lambda: state["password"])
    monkeypatch.setattr(env_routes, "get_web_admin_password", lambda: state["password"])
    monkeypatch.setattr(env_routes, "environment_management_enabled", lambda: True)
    env_store = Store(tmp_path)
    (tmp_path / ".env").write_text("KEY=val\n", encoding="utf-8")
    monkeypatch.setattr(env_routes, "call", env_store.execute)
    monkeypatch.setattr(env_routes.audit_logger, "log", lambda *a, **k: None)

    app = FastAPI()
    app.include_router(auth.router, prefix="/ops/api")
    app.include_router(
        env_routes.router, prefix="/ops/api", dependencies=auth.protected_dependencies
    )
    with TestClient(app, headers={"origin": "http://testserver"}) as client:
        yield client, sessions, state


def test_non_ascii_password_login_and_rate_limit(auth_env):
    client, _, state = auth_env
    # Non-ASCII configured password
    state["password"] = "密码🔑test"
    assert client.post("/ops/api/auth/login", json={"password": "wrong"}).status_code == 401
    assert client.post("/ops/api/auth/login", json={"password": "密码🔑test"}).status_code == 200

    # Non-ASCII submitted password against ASCII configured password -> 401 & triggers 429 ban
    state["password"] = "ascii-pass"
    for _ in range(auth._LOGIN_MAX_FAILS):
        res = client.post("/ops/api/auth/login", json={"password": "密码错误"})
        assert res.status_code == 401
    assert client.post("/ops/api/auth/login", json={"password": "ascii-pass"}).status_code == 429


def test_environment_changes_empty_password_fails_closed_500(auth_env):
    client, _sessions, state = auth_env
    login = client.post("/ops/api/auth/login", json={"password": "admin-password"})
    assert login.status_code == 200
    state["password"] = ""
    client.app.dependency_overrides[auth.require_admin_session] = lambda: {"role": "admin"}
    res = client.post(
        "/ops/api/environment/changes",
        json={
            "expected_version": "",
            "request_id": "req-1",
            "password": "anything",
            "changes": [{"name": "NEW_VAR", "action": "create", "value": "v"}],
        },
    )
    assert res.status_code == 500


def test_password_rotation_and_legacy_empty_fingerprint_invalidate_session(auth_env):
    client, sessions, state = auth_env
    res = client.post("/ops/api/auth/login", json={"password": "admin-password"})
    assert res.status_code == 200
    sid = res.cookies[auth.COOKIE_NAME]
    assert auth.is_session_active(sid) is True

    # Rotate password -> both HTTP and SSE helper immediately reject
    state["password"] = "rotated-password"
    assert auth.is_session_active(sid) is False
    assert client.get("/ops/api/auth/me").status_code == 401

    # Legacy empty-fingerprint row fails closed
    legacy = sessions.create_session(
        expires_at=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        password_fingerprint="",
    )
    assert auth.is_session_active(legacy["session_id"]) is False
    client.cookies.set(auth.COOKIE_NAME, legacy["session_id"])
    assert client.get("/ops/api/auth/me").status_code == 401

    # Non-ASCII corrupted fingerprint row fails closed without UnicodeEncodeError
    corrupt = sessions.create_session(
        expires_at=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        password_fingerprint="非ASCII指纹",
    )
    assert auth.is_session_active(corrupt["session_id"]) is False


def test_session_store_migrates_legacy_table_and_readonly_skips_writes(tmp_path):
    db_path = tmp_path / "legacy.db"
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE admin_sessions (
                session_id TEXT PRIMARY KEY,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                last_seen_at TEXT NOT NULL,
                client_ip TEXT,
                user_agent TEXT
            )
            """
        )
        conn.execute(
            """
            INSERT INTO admin_sessions
                (session_id, created_at, expires_at, last_seen_at, client_ip, user_agent)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                hashlib.sha256(b"expired-id").hexdigest(),
                "2020-01-01T00:00:00+00:00",
                "2020-01-01T01:00:00+00:00",
                "2020-01-01T00:00:00+00:00",
                "127.0.0.1",
                "pytest",
            ),
        )
    store = WebAdminSessionStore(db_path)
    # Expired row is still present after readonly query (no purge_expired_sessions!)
    row = store.get_session_readonly("expired-id")
    assert row is not None
    assert row["password_fingerprint"] == ""
    assert row["last_seen_at"] == "2020-01-01T00:00:00+00:00"
    # Active get_session purges expired row
    assert store.get_session("expired-id") is None


# ── QQ-V05 & R101: SSE session re-check, concurrency caps, cursor ───


@pytest.fixture
def reset_sse_slots():
    with logs_routes._sse_slots_lock:
        logs_routes._sse_active_global = 0
        logs_routes._sse_active_by_session.clear()
    yield
    with logs_routes._sse_slots_lock:
        logs_routes._sse_active_global = 0
        logs_routes._sse_active_by_session.clear()


def test_sse_stream_closes_on_session_revocation_without_touch(
    tmp_path, monkeypatch, reset_sse_slots
):
    sessions = WebAdminSessionStore(tmp_path / "sessions.db")
    monkeypatch.setattr(auth, "_session_store", lambda: sessions)
    monkeypatch.setattr(auth, "get_web_admin_password", lambda: "secret")
    touch_calls = []
    real_touch = sessions.touch_session

    def _spy_touch(*args, **kwargs):
        touch_calls.append((args, kwargs))
        return real_touch(*args, **kwargs)

    monkeypatch.setattr(sessions, "touch_session", _spy_touch)

    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    (log_dir / "quickquip_2026-05-10.log").write_text("hello\n", encoding="utf-8")
    monkeypatch.setattr(logs_routes, "_LOGS_DIR", log_dir)
    monkeypatch.setattr(logs_routes, "_STREAM_SESSION_RECHECK_SECONDS", 0.0)
    monkeypatch.setattr(logs_routes, "_STREAM_POLL_SECONDS", 0.01)

    created = sessions.create_session(
        expires_at=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        password_fingerprint=auth.password_fingerprint("secret"),
    )
    sid = created["session_id"]

    class _FakeRequest:
        headers = {}
        state = types.SimpleNamespace(admin_session_id=sid)

        async def is_disconnected(self):
            return False

    # Revoke before streaming begins checking
    sessions.delete_session(sid)

    async def _collect():
        resp = logs_routes._stream_log_lines(_FakeRequest(), tail=10)
        chunks = []
        async for item in resp.body_iterator:
            chunks.append(item.decode("utf-8") if isinstance(item, bytes) else item)
        return "".join(chunks)

    output = asyncio.run(_collect())
    assert "event: session_expired" in output
    assert touch_calls == []
    assert logs_routes._sse_active_global == 0


def test_sse_concurrency_caps_per_session_and_global(monkeypatch, reset_sse_slots):
    monkeypatch.setattr(logs_routes, "_MAX_SSE_STREAMS_PER_SESSION", 4)
    monkeypatch.setattr(logs_routes, "_MAX_SSE_STREAMS_GLOBAL", 16)

    # Per-session cap of 4
    keys = [logs_routes._sse_slot_key("sess-a") for _ in range(4)]
    for k in keys:
        logs_routes._acquire_sse_slot(k)
    with pytest.raises(logs_routes.HTTPException) as exc:
        logs_routes._acquire_sse_slot(logs_routes._sse_slot_key("sess-a"))
    assert exc.value.status_code == 429

    # Global cap of 16 across sessions
    for i in range(12):
        logs_routes._acquire_sse_slot(logs_routes._sse_slot_key(f"sess-{i}"))
    with pytest.raises(logs_routes.HTTPException) as exc:
        logs_routes._acquire_sse_slot(logs_routes._sse_slot_key("sess-overflow"))
    assert exc.value.status_code == 429

    # Release restores slot availability
    logs_routes._release_sse_slot(logs_routes._sse_slot_key("sess-a"))
    logs_routes._acquire_sse_slot(logs_routes._sse_slot_key("sess-a"))


def test_trace_stream_non_ascii_last_event_id_does_not_crash(monkeypatch, reset_sse_slots):
    monkeypatch.setattr(
        logs_routes,
        "trace_store",
        types.SimpleNamespace(list_events=lambda **kwargs: []),
    )

    class _FakeRequest:
        headers = {"last-event-id": "²"}
        state = types.SimpleNamespace(admin_session_id="")

        async def is_disconnected(self):
            return True

    resp = logs_routes.stream_trace_logs(_FakeRequest(), after_event_id=None)
    assert resp.status_code == 200

    async def _drain():
        async for _ in resp.body_iterator:
            pass

    asyncio.run(_drain())
    assert logs_routes._sse_active_global == 0


def test_tieba_sync_sse_closes_on_invalidated_session(monkeypatch):
    class _FakeTieba:
        async def sync_now(self, *, force, forum_keyword, on_progress):
            on_progress("step 1")

    monkeypatch.setattr("quickquip.app.message_pipeline.tieba_service", _FakeTieba())
    monkeypatch.setattr(tieba_routes.auth, "is_session_active", lambda sid: False)

    req = MagicMock()
    req.state.admin_session_id = "revoked-sid"

    async def _collect():
        resp = await tieba_routes.sync_tieba(req, forum="测试")
        chunks = []
        async for item in resp.body_iterator:
            chunks.append(item.decode("utf-8") if isinstance(item, bytes) else item)
        return "".join(chunks)

    assert "event: session_expired" in asyncio.run(_collect())


# ── R067: Global ASGI RequestBodyLimitMiddleware ────────────────────


@pytest.fixture
def full_app(monkeypatch):
    monkeypatch.setattr(
        "quickquip.llm.client_fingerprints.catalog.get_catalog", lambda: None
    )
    from quickquip.app import message_pipeline

    monkeypatch.setattr(message_pipeline.tieba_service, "load", lambda: None)
    return web_app.create_app()


def test_body_limit_login_and_default_api_content_length(full_app):
    with TestClient(full_app) as client:
        # /ops/api/auth/login > 64 KiB -> 413
        big_login = b"a" * (64 * 1024 + 1)
        res = client.post(
            "/ops/api/auth/login",
            content=big_login,
            headers={"content-type": "application/json"},
        )
        assert res.status_code == 413
        assert res.json() == {"detail": "请求体过大"}
        assert res.headers.get("x-content-type-options") == "nosniff"

        # Invalid Content-Length -> 400
        for bad_len in ("abc", "-5", "+10"):
            res_bad = client.post(
                "/ops/api/auth/login",
                content=b"{}",
                headers={"content-type": "application/json", "content-length": bad_len},
            )
            assert res_bad.status_code == 400

        # Default /ops/api/* > 4 MiB -> 413
        big_api = b"x" * (4 * 1024 * 1024 + 1)
        res_api = client.post(
            "/ops/api/rules",
            content=big_api,
            headers={"content-type": "application/json"},
        )
        assert res_api.status_code == 413

        # /ops/api/skills/import/inspect allows > 4 MiB (not rejected with 413)
        medium_inspect = b"x" * (5 * 1024 * 1024)
        res_med = client.post(
            "/ops/api/skills/import/inspect",
            content=medium_inspect,
            headers={"content-type": "application/json"},
        )
        assert res_med.status_code != 413
        assert res_med.status_code in {401, 403, 422}

        # /ops/api/skills/import/inspect > 48 MiB -> 413 (via header without allocating 48 MiB)
        res_huge = client.post(
            "/ops/api/skills/import/inspect",
            content=b"{}",
            headers={
                "content-type": "application/json",
                "content-length": str(48 * 1024 * 1024 + 1),
            },
        )
        assert res_huge.status_code == 413

        # GET without body is unaffected
        assert client.get("/ops/api/auth/me").status_code == 401


def test_body_limit_chunked_stream_without_content_length(full_app):
    """Chunked request with NO Content-Length header exceeding 64 KiB on login returns 413."""
    sent_messages = []
    chunks = [b"x" * 32_768, b"x" * 32_768, b"x" * 16]
    idx = 0

    async def receive():
        nonlocal idx
        if idx < len(chunks):
            body = chunks[idx]
            idx += 1
            return {"type": "http.request", "body": body, "more_body": idx < len(chunks)}
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent_messages.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/ops/api/auth/login",
        "raw_path": b"/ops/api/auth/login",
        "query_string": b"",
        "headers": [
            (b"content-type", b"application/json"),
            (b"transfer-encoding", b"chunked"),
            (b"origin", b"http://testserver"),
            (b"host", b"testserver"),
        ],
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
    }

    asyncio.run(full_app(scope, receive, send))

    starts = [m for m in sent_messages if m["type"] == "http.response.start"]
    assert len(starts) == 1
    assert starts[0]["status"] == 413
    body = b"".join(m.get("body", b"") for m in sent_messages if m["type"] == "http.response.body")
    assert json.loads(body.decode("utf-8")) == {"detail": "请求体过大"}

    # Non-ASCII latin-1 Content-Length (e.g. b"\xb2" superscript 2) & duplicate headers -> 400
    for bad_headers in (
        [(b"content-length", b"\xb2")],
        [(b"content-length", b"2"), (b"content-length", b"2")],
    ):
        err_msgs = []

        async def _recv_empty():
            return {"type": "http.request", "body": b"{}", "more_body": False}

        async def _send_err(msg, _out=err_msgs):
            _out.append(msg)

        bad_scope = {**scope, "headers": bad_headers}
        asyncio.run(full_app(bad_scope, _recv_empty, _send_err))
        err_starts = [m for m in err_msgs if m["type"] == "http.response.start"]
        assert len(err_starts) == 1
        assert err_starts[0]["status"] == 400
