from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
import time

from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient
import pytest

from quickquip.app.web import app as web_app_module
from quickquip.app.web import auth
from quickquip.app.web.auth_credentials import (
    CredentialConflictError,
    DEFAULT_PRINCIPAL_ID,
    commit_totp_disable,
    commit_totp_init,
    commit_totp_rotate,
    credentials_path,
    inspect_credentials_file,
    resolve_step_up_status,
)
from quickquip.app.web.routes.llm_configuration import ConfigurationRoute
from quickquip.app.web.session_store import WebAdminSessionStore
from quickquip.app.web.settings import (
    get_web_admin_sudo_ttl_minutes,
    is_web_admin_step_up_required,
)
from quickquip.app.web.totp import (
    build_otpauth_uri,
    compute_totp,
    decode_secret_b32,
    generate_secret_b32,
    normalize_totp_code,
    time_step_for_timestamp,
    verify_totp_code,
)
from quickquip.app.web.totp_cli import main as totp_cli_main, render_ascii_qr
from quickquip.common.runtime_environment import STARTUP
from quickquip.environment.catalog import CATALOG
from quickquip.environment.store import ADMIN_ONLY_SECRETS, BLOCKED_NAMES, is_blocked_variable


def _reset_auth_rate_limits() -> None:
    with auth._login_lock:
        auth._login_fails.clear()
        auth._login_bans.clear()
    with auth._totp_ip_lock:
        auth._totp_ip_fails.clear()
        auth._totp_ip_bans.clear()


@pytest.fixture
def isolated_web_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    state_dir = tmp_path / "web-state"
    state_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("QUICKQUIP_WEB_ADMIN_STATE_DIR", str(state_dir))
    monkeypatch.setenv("WEB_ADMIN_PASSWORD", "test-secret-password")
    monkeypatch.delenv("WEB_ADMIN_SUDO_TTL_MINUTES", raising=False)
    monkeypatch.delenv("WEB_ADMIN_STEP_UP_REQUIRED", raising=False)
    monkeypatch.setattr(auth, "load_web_env", lambda: None)
    monkeypatch.setattr("quickquip.app.web.settings.load_web_env", lambda: None)
    auth._session_store.cache_clear()
    _reset_auth_rate_limits()
    yield state_dir
    auth._session_store.cache_clear()
    _reset_auth_rate_limits()


def _build_test_app() -> FastAPI:
    app = FastAPI()

    @app.exception_handler(auth.WebAdminAuthError)
    async def _auth_err_handler(request, exc):
        return auth.auth_error_response(exc)

    app.add_middleware(web_app_module.RequestBodyLimitMiddleware)
    app.include_router(auth.router, prefix="/ops/api")

    regular_router = APIRouter()

    @regular_router.get("/secret-regular", dependencies=auth.sudo_dependencies)
    def secret_regular():
        return {"ok": True}

    config_router = APIRouter(route_class=ConfigurationRoute)

    @config_router.post("/secret-config", dependencies=auth.sudo_dependencies)
    def secret_config():
        return {"ok": True}

    app.include_router(
        regular_router, prefix="/ops/api", dependencies=auth.protected_dependencies
    )
    app.include_router(
        config_router, prefix="/ops/api", dependencies=auth.protected_dependencies
    )
    return app


def _same_origin_headers() -> dict[str, str]:
    return {"Origin": "http://testserver"}


# ---------------------------------------------------------------------------
# 1. RFC 6238 TOTP Core Primitives
# ---------------------------------------------------------------------------


def test_rfc6238_sha1_test_vectors():
    # RFC 6238 Appendix B: 20-byte ASCII seed "12345678901234567890"
    secret = b"12345678901234567890"
    secret_b32 = base64.b32encode(secret).decode("ascii")
    vectors = [
        (59, "94287082"),
        (1_111_111_109, "07081804"),
        (1_111_111_111, "14050471"),
        (1_234_567_890, "89005924"),
        (2_000_000_000, "69279037"),
    ]
    for ts, expected_8 in vectors:
        step = time_step_for_timestamp(ts, period=30)
        assert compute_totp(secret, step, digits=8, algorithm="SHA1") == expected_8
        code_6 = expected_8[-6:]
        assert compute_totp(secret, step, digits=6, algorithm="SHA1") == code_6
        assert verify_totp_code(secret_b32, code_6, timestamp=ts) == step


def test_totp_window_and_normalization():
    secret_b32 = generate_secret_b32()
    secret = decode_secret_b32(secret_b32)
    base_ts = 1_700_000_010.0
    step = time_step_for_timestamp(base_ts)

    assert normalize_totp_code(" 123 456 ") == "123456"
    assert normalize_totp_code("123-456") == "123456"
    assert normalize_totp_code("12345") is None
    assert normalize_totp_code("abcdef") is None

    for offset in (-1, 0, 1):
        code = compute_totp(secret, step + offset)
        assert verify_totp_code(secret_b32, f" {code[:3]}-{code[3:]} ", timestamp=base_ts) == (
            step + offset
        )

    for offset in (-2, 2):
        code = compute_totp(secret, step + offset)
        assert verify_totp_code(secret_b32, code, timestamp=base_ts) is None

    uri = build_otpauth_uri(secret_b32, issuer="QuickQuip", account="admin")
    assert uri.startswith("otpauth://totp/QuickQuip:admin?")
    assert f"secret={secret_b32}" in uri
    qr = render_ascii_qr(uri)
    assert qr is not None and "\n" in qr


# ---------------------------------------------------------------------------
# 2. Four-State Credential Model & File Integrity
# ---------------------------------------------------------------------------


def test_four_state_model_and_fail_closed(isolated_web_env: Path, monkeypatch: pytest.MonkeyPatch):
    state_dir = isolated_web_env
    store = WebAdminSessionStore(state_dir / "web_admin_sessions.db")

    # State 1: uninitialized
    st = resolve_step_up_status(state_dir, db_state=store.get_step_up_state_readonly())
    assert st.state == "uninitialized"
    assert st.enabled is False

    # Required policy forces unavailable even when uninitialized
    st_req = resolve_step_up_status(
        state_dir, db_state=store.get_step_up_state_readonly(), required_policy=True
    )
    assert st_req.state == "unavailable"
    assert st_req.reason == "step_up_required_by_policy"

    # State 2: enabled
    secret_b32 = generate_secret_b32()
    creds = commit_totp_init(
        state_dir, session_store=store, expected_generation=0, secret_b32=secret_b32
    )
    assert creds.generation == 1
    st_en = resolve_step_up_status(state_dir, db_state=store.get_step_up_state_readonly())
    assert st_en.state == "enabled"
    assert st_en.enabled is True
    assert st_en.methods == ("totp",)

    # Corrupt file -> unavailable
    cpath = credentials_path(state_dir)
    saved_bytes = cpath.read_bytes()
    cpath.write_text("{broken json", encoding="utf-8")
    st_corrupt = resolve_step_up_status(state_dir, db_state=store.get_step_up_state_readonly())
    assert st_corrupt.state == "unavailable"

    # Permissive POSIX mode -> unavailable
    cpath.write_bytes(saved_bytes)
    if os.name == "posix":
        os.chmod(cpath, 0o644)
        st_mode = resolve_step_up_status(state_dir, db_state=store.get_step_up_state_readonly())
        assert st_mode.state == "unavailable"
        assert "permissions_too_open" in (st_mode.reason or "")
        os.chmod(cpath, 0o600)

    # Symlink -> unavailable
    if os.name == "posix":
        real_copy = state_dir / "real_creds.json"
        real_copy.write_bytes(saved_bytes)
        os.chmod(real_copy, 0o600)
        cpath.unlink()
        cpath.symlink_to(real_copy)
        st_link = resolve_step_up_status(state_dir, db_state=store.get_step_up_state_readonly())
        assert st_link.state == "unavailable"
        cpath.unlink()
        cpath.write_bytes(saved_bytes)
        os.chmod(cpath, 0o600)

    # File deleted after enablement -> unavailable (no silent downgrade!)
    cpath.unlink()
    st_missing = resolve_step_up_status(state_dir, db_state=store.get_step_up_state_readonly())
    assert st_missing.state == "unavailable"
    assert st_missing.reason == "credentials_missing_after_enable"

    # Restore gen 1 file, rotate to gen 2, then rollback file to gen 1 -> unavailable
    cpath.write_bytes(saved_bytes)
    os.chmod(cpath, 0o600)
    secret_b32_2 = generate_secret_b32()
    creds2 = commit_totp_rotate(
        state_dir, session_store=store, expected_generation=1, secret_b32=secret_b32_2
    )
    assert creds2.generation == 2
    cpath.write_bytes(saved_bytes)
    os.chmod(cpath, 0o600)
    st_rollback = resolve_step_up_status(state_dir, db_state=store.get_step_up_state_readonly())
    assert st_rollback.state == "unavailable"
    assert st_rollback.reason == "credentials_generation_rollback"

    # Restore gen 2 and disable -> disabled (compat)
    commit_totp_init(
        state_dir,
        session_store=store,
        expected_generation=1,
        secret_b32=secret_b32_2,
        force=True,
    )
    curr_gen = inspect_credentials_file(state_dir).credentials.generation  # type: ignore[union-attr]
    disabled_creds = commit_totp_disable(
        state_dir, session_store=store, expected_generation=curr_gen
    )
    assert disabled_creds.generation == curr_gen + 1
    st_dis = resolve_step_up_status(state_dir, db_state=store.get_step_up_state_readonly())
    assert st_dis.state == "disabled"
    assert st_dis.enabled is False


def test_concurrent_cli_rotate_conflict(isolated_web_env: Path):
    state_dir = isolated_web_env
    store = WebAdminSessionStore(state_dir / "web_admin_sessions.db")
    commit_totp_init(
        state_dir, session_store=store, expected_generation=0, secret_b32=generate_secret_b32()
    )
    commit_totp_rotate(
        state_dir, session_store=store, expected_generation=1, secret_b32=generate_secret_b32()
    )
    with pytest.raises(CredentialConflictError):
        commit_totp_rotate(
            state_dir,
            session_store=store,
            expected_generation=1,
            secret_b32=generate_secret_b32(),
        )


# ---------------------------------------------------------------------------
# 3. Atomic Replay Protection, Concurrency, and Generation Monotonicity
# ---------------------------------------------------------------------------


def test_concurrent_same_step_totp_only_one_succeeds(isolated_web_env: Path):
    state_dir = isolated_web_env
    store = WebAdminSessionStore(state_dir / "web_admin_sessions.db")
    secret_b32 = generate_secret_b32()
    creds = commit_totp_init(
        state_dir, session_store=store, expected_generation=0, secret_b32=secret_b32
    )
    fixed_now = datetime(2026, 12, 30, 5, 30, 10, tzinfo=timezone.utc)
    step = time_step_for_timestamp(fixed_now.timestamp())
    code = compute_totp(decode_secret_b32(secret_b32), step)

    def attempt():
        return store.create_session_with_totp(
            credentials=creds,
            raw_code=code,
            session_ttl=timedelta(hours=24),
            session_max_age=timedelta(hours=24),
            sudo_ttl=timedelta(hours=2),
            password_fingerprint="fp-abc",
            now_dt=fixed_now,
        )

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: attempt(), range(8)))

    successes = [r for r in results if r.ok]
    assert len(successes) == 1
    assert successes[0].matched_step == step

    # Re-opening SQLite store still rejects replay of same step
    store2 = WebAdminSessionStore(state_dir / "web_admin_sessions.db")
    replay = store2.create_session_with_totp(
        credentials=creds,
        raw_code=code,
        session_ttl=timedelta(hours=24),
        session_max_age=timedelta(hours=24),
        sudo_ttl=timedelta(hours=2),
        password_fingerprint="fp-abc",
        now_dt=fixed_now,
    )
    assert not replay.ok
    assert replay.error_code in {"invalid_totp", "totp_rate_limited"}


def test_elevate_after_concurrent_logout_does_not_consume_code(isolated_web_env: Path):
    state_dir = isolated_web_env
    store = WebAdminSessionStore(state_dir / "web_admin_sessions.db")
    secret_b32 = generate_secret_b32()
    creds = commit_totp_init(
        state_dir, session_store=store, expected_generation=0, secret_b32=secret_b32
    )
    fixed_now = datetime(2026, 12, 30, 5, 30, 10, tzinfo=timezone.utc)
    step = time_step_for_timestamp(fixed_now.timestamp())
    code = compute_totp(decode_secret_b32(secret_b32), step)

    # Session already deleted -> must reject with session_expired and NOT consume step
    res = store.elevate_session_with_totp(
        credentials=creds,
        raw_code=code,
        session_id="deleted-session-id",
        expected_password_fingerprint="fp-abc",
        session_max_age=timedelta(hours=24),
        sudo_ttl=timedelta(hours=2),
        now_dt=fixed_now,
    )
    assert not res.ok
    assert res.error_code == "session_expired"

    # Same code still succeeds for a live session
    live = store.create_session(
        expires_at=(fixed_now + timedelta(hours=2)).isoformat(),
        password_fingerprint="fp-abc",
    )
    res2 = store.elevate_session_with_totp(
        credentials=creds,
        raw_code=code,
        session_id=str(live["session_id"]),
        expected_password_fingerprint="fp-abc",
        session_max_age=timedelta(hours=24),
        sudo_ttl=timedelta(hours=2),
        now_dt=fixed_now,
    )
    assert res2.ok


def test_old_generation_does_not_reset_watermark(isolated_web_env: Path):
    state_dir = isolated_web_env
    store = WebAdminSessionStore(state_dir / "web_admin_sessions.db")
    s1 = generate_secret_b32()
    c1 = commit_totp_init(state_dir, session_store=store, expected_generation=0, secret_b32=s1)
    s2 = generate_secret_b32()
    c2 = commit_totp_rotate(state_dir, session_store=store, expected_generation=1, secret_b32=s2)
    fixed_now = datetime(2026, 12, 30, 5, 30, 10, tzinfo=timezone.utc)
    step = time_step_for_timestamp(fixed_now.timestamp())
    code2 = compute_totp(decode_secret_b32(s2), step)
    ok2 = store.create_session_with_totp(
        credentials=c2,
        raw_code=code2,
        session_ttl=timedelta(hours=24),
        session_max_age=timedelta(hours=24),
        sudo_ttl=timedelta(hours=2),
        password_fingerprint="fp-abc",
        now_dt=fixed_now,
    )
    assert ok2.ok

    # Stale c1 request must be rejected with step_up_unavailable and must NOT reset c2 watermark
    code1 = compute_totp(decode_secret_b32(s1), step)
    stale = store.create_session_with_totp(
        credentials=c1,
        raw_code=code1,
        session_ttl=timedelta(hours=24),
        session_max_age=timedelta(hours=24),
        sudo_ttl=timedelta(hours=2),
        password_fingerprint="fp-abc",
        now_dt=fixed_now,
    )
    assert not stale.ok
    assert stale.error_code == "step_up_unavailable"
    db_state = store.get_step_up_state_readonly()
    assert db_state is not None
    assert db_state["known_generation"] == 2
    assert db_state["last_used_step"] == step


def test_sudo_bounded_by_session_max_age_and_touch_preserves_sudo(isolated_web_env: Path):
    state_dir = isolated_web_env
    store = WebAdminSessionStore(state_dir / "web_admin_sessions.db")
    secret_b32 = generate_secret_b32()
    creds = commit_totp_init(
        state_dir, session_store=store, expected_generation=0, secret_b32=secret_b32
    )
    fixed_now = datetime(2026, 12, 30, 5, 30, 10, tzinfo=timezone.utc)
    step = time_step_for_timestamp(fixed_now.timestamp())
    code = compute_totp(decode_secret_b32(secret_b32), step)

    # Session max_age is 1 hour, sudo_ttl is 2 hours -> sudo_until clamped to 1 hour
    res = store.create_session_with_totp(
        credentials=creds,
        raw_code=code,
        session_ttl=timedelta(hours=1),
        session_max_age=timedelta(hours=1),
        sudo_ttl=timedelta(hours=2),
        password_fingerprint="fp-abc",
        now_dt=fixed_now,
    )
    assert res.ok and res.session is not None
    assert res.session["sudo_until"] == (fixed_now + timedelta(hours=1)).isoformat()

    # touch_session must never overwrite sudo_* columns
    store.touch_session(
        str(res.session["session_id"]),
        expires_at=(fixed_now + timedelta(minutes=59)).isoformat(),
    )
    loaded = store.get_session_readonly(str(res.session["session_id"]))
    assert loaded is not None
    assert loaded["sudo_until"] == res.session["sudo_until"]
    assert loaded["sudo_method"] == "totp"
    assert loaded["sudo_generation"] == creds.generation


# ---------------------------------------------------------------------------
# 4. HTTP Endpoints, ConfigurationRoute Passthrough, Rate Limits, Body Limit
# ---------------------------------------------------------------------------


def test_http_login_sudo_revoke_and_config_route_passthrough(isolated_web_env: Path):
    state_dir = isolated_web_env
    client = TestClient(_build_test_app())

    # Uninitialized: /options reports uninitialized, /me returns 401
    opt = client.get("/ops/api/auth/options")
    assert opt.status_code == 200
    assert opt.json()["step_up"] == {"state": "uninitialized", "enabled": False, "methods": []}
    assert client.get("/ops/api/auth/me").status_code == 401

    # Enable TOTP via domain commit
    store = auth._session_store()
    secret_b32 = generate_secret_b32()
    creds = commit_totp_init(
        state_dir, session_store=store, expected_generation=0, secret_b32=secret_b32
    )
    assert client.get("/ops/api/auth/options").json()["step_up"] == {
        "state": "enabled",
        "enabled": True,
        "methods": ["totp"],
    }

    # Case A: right password + invalid non-empty TOTP -> atomic 401 invalid_totp, NO cookie issued
    bad_login = client.post(
        "/ops/api/auth/login",
        json={"password": "test-secret-password", "totp_code": "000000"},
        headers=_same_origin_headers(),
    )
    assert bad_login.status_code == 401
    assert bad_login.json()["code"] == "invalid_totp"
    assert auth.COOKIE_NAME not in bad_login.cookies

    # Case B: right password + empty/whitespace TOTP -> normal session (sudo inactive)
    normal_login = client.post(
        "/ops/api/auth/login",
        json={"password": "test-secret-password", "totp_code": "   "},
        headers=_same_origin_headers(),
    )
    assert normal_login.status_code == 200
    data = normal_login.json()
    assert data["ok"] is True
    assert data["authenticated"] is True
    assert data["sudo"]["active"] is False
    assert data["step_up"]["state"] == "enabled"

    # Protected routes (both regular AND ConfigurationRoute) return structured 403 sudo_required
    r_reg = client.get("/ops/api/secret-regular")
    assert r_reg.status_code == 403
    assert r_reg.json()["code"] == "sudo_required"
    assert r_reg.json()["step_up"]["enabled"] is True

    r_cfg = client.post("/ops/api/secret-config", json={}, headers=_same_origin_headers())
    assert r_cfg.status_code == 403
    cfg_body = r_cfg.json()
    assert cfg_body["code"] == "sudo_required"
    assert cfg_body["message"] == "Sudo elevation required"
    assert cfg_body["step_up"]["state"] == "enabled"
    assert cfg_body["details"]["step_up"]["state"] == "enabled"

    # Wrong TOTP on /auth/sudo returns 401 invalid_totp (does not destroy session)
    bad_sudo = client.post(
        "/ops/api/auth/sudo",
        json={"method": "totp", "code": "not-digits"},
        headers=_same_origin_headers(),
    )
    assert bad_sudo.status_code == 401
    assert bad_sudo.json()["code"] == "invalid_totp"
    assert client.get("/ops/api/auth/me").status_code == 200

    # Valid TOTP on /auth/sudo grants Sudo
    step = time_step_for_timestamp(time.time())
    code = compute_totp(decode_secret_b32(secret_b32), step)
    ok_sudo = client.post(
        "/ops/api/auth/sudo",
        json={"method": "totp", "code": code},
        headers=_same_origin_headers(),
    )
    assert ok_sudo.status_code == 200
    assert ok_sudo.json()["sudo"]["active"] is True
    assert ok_sudo.json()["sudo"]["method"] == "totp"

    # Both regular and ConfigurationRoute now pass
    assert client.get("/ops/api/secret-regular").status_code == 200
    r_cfg_ok = client.post("/ops/api/secret-config", json={}, headers=_same_origin_headers())
    assert r_cfg_ok.status_code == 200

    # Revoke Sudo -> immediately back to 403 sudo_required
    rev = client.post("/ops/api/auth/sudo/revoke", headers=_same_origin_headers())
    assert rev.status_code == 200
    assert rev.json()["sudo"]["active"] is False
    assert client.get("/ops/api/secret-regular").status_code == 403

    # Rotate credentials -> login directly with new TOTP grants Sudo immediately
    secret_b32_2 = generate_secret_b32()
    commit_totp_rotate(
        state_dir,
        session_store=store,
        expected_generation=creds.generation,
        secret_b32=secret_b32_2,
    )
    code2 = compute_totp(decode_secret_b32(secret_b32_2), time_step_for_timestamp(time.time()))
    sudo_login = client.post(
        "/ops/api/auth/login",
        json={"password": "test-secret-password", "totp_code": code2},
        headers=_same_origin_headers(),
    )
    assert sudo_login.status_code == 200
    assert sudo_login.json()["sudo"]["active"] is True
    assert client.get("/ops/api/secret-regular").status_code == 200


def test_totp_rate_limit_isolated_from_password_and_body_limit(isolated_web_env: Path):
    state_dir = isolated_web_env
    client = TestClient(_build_test_app())
    store = auth._session_store()
    commit_totp_init(
        state_dir, session_store=store, expected_generation=0, secret_b32=generate_secret_b32()
    )

    # 5 failed TOTP attempts on login lock TOTP (429) while plain password login still works!
    for idx in range(4):
        resp = client.post(
            "/ops/api/auth/login",
            json={"password": "test-secret-password", "totp_code": "111111"},
            headers=_same_origin_headers(),
        )
        assert resp.status_code == 401, f"attempt {idx} expected 401, got {resp.status_code}"

    fifth = client.post(
        "/ops/api/auth/login",
        json={"password": "test-secret-password", "totp_code": "111111"},
        headers=_same_origin_headers(),
    )
    assert fifth.status_code == 429
    assert fifth.json()["code"] == "totp_rate_limited"
    assert int(fifth.headers["Retry-After"]) > 0

    # Plain password login without TOTP is NOT blocked by TOTP lock
    plain = client.post(
        "/ops/api/auth/login",
        json={"password": "test-secret-password"},
        headers=_same_origin_headers(),
    )
    assert plain.status_code == 200

    # /auth/sudo shares the same TOTP lock -> 429
    sudo_blocked = client.post(
        "/ops/api/auth/sudo",
        json={"method": "totp", "code": "222222"},
        headers=_same_origin_headers(),
    )
    assert sudo_blocked.status_code == 429
    assert sudo_blocked.json()["code"] == "totp_rate_limited"

    # Body limit 64 KiB enforced on /ops/api/auth/sudo and subpaths
    oversized = "x" * (65 * 1024)
    r_big = client.post(
        "/ops/api/auth/sudo",
        content=oversized,
        headers={**_same_origin_headers(), "Content-Type": "application/json"},
    )
    assert r_big.status_code == 413
    r_big_sub = client.post(
        "/ops/api/auth/sudo/revoke",
        content=oversized,
        headers={**_same_origin_headers(), "Content-Type": "application/json"},
    )
    assert r_big_sub.status_code == 413


# ---------------------------------------------------------------------------
# 5. qqtotp CLI & Environment Isolation
# ---------------------------------------------------------------------------


def test_qqtotp_cli_lifecycle_and_zero_side_effect_status(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.delenv("WEB_ADMIN_STEP_UP_REQUIRED", raising=False)
    state_dir = tmp_path / "fresh-state"

    # status on non-existent dir must NOT create dir or files
    rc = totp_cli_main(["--state-dir", str(state_dir), "-o", "json", "status"])
    assert rc == 0
    assert not state_dir.exists()
    out = json.loads(capsys.readouterr().out)
    assert out["state"] == "uninitialized"
    assert "secret_b32" not in out

    # Non-TTY init without --no-verify must fail
    rc_nontty = totp_cli_main(
        ["--state-dir", str(state_dir), "init", "--no-qr"], is_tty=False
    )
    assert rc_nontty == 1
    capsys.readouterr()

    # Non-TTY init with --no-verify succeeds and outputs secret in JSON
    rc_init = totp_cli_main(
        ["--state-dir", str(state_dir), "-o", "json", "init", "--no-qr", "--no-verify"],
        is_tty=False,
    )
    assert rc_init == 0
    init_data = json.loads(capsys.readouterr().out)
    assert init_data["ok"] is True
    assert init_data["generation"] == 1
    secret_b32 = init_data["secret_b32"]

    # status after init never exposes secret_b32
    rc_st = totp_cli_main(["--state-dir", str(state_dir), "-o", "json", "status"])
    assert rc_st == 0
    st_data = json.loads(capsys.readouterr().out)
    assert st_data["state"] == "enabled"
    assert st_data["generation"] == 1
    assert "secret_b32" not in st_data

    # verify via hidden prompt (read-only, does not touch DB replay state)
    code = compute_totp(decode_secret_b32(secret_b32), time_step_for_timestamp(time.time()))
    rc_ver = totp_cli_main(
        ["--state-dir", str(state_dir), "-o", "json", "verify"],
        prompt_fn=lambda _: code,
        is_tty=True,
    )
    assert rc_ver == 0
    ver_data = json.loads(capsys.readouterr().out)
    assert ver_data["valid"] is True
    assert ver_data["read_only"] is True

    # Verify DB last_used_step is still -1
    conn = sqlite3.connect(state_dir / "web_admin_sessions.db")
    step_val = conn.execute(
        "SELECT last_used_step FROM auth_step_up_state WHERE principal_id = ?",
        (DEFAULT_PRINCIPAL_ID,),
    ).fetchone()[0]
    conn.close()
    assert step_val == -1

    # disable with --yes
    rc_dis = totp_cli_main(
        ["--state-dir", str(state_dir), "-o", "json", "disable", "--yes"],
        is_tty=False,
    )
    assert rc_dis == 0
    dis_data = json.loads(capsys.readouterr().out)
    assert dis_data["state"] == "disabled"
    assert dis_data["generation"] == 2


def test_sudo_env_settings_and_isolation(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("quickquip.app.web.settings.load_web_env", lambda: None)

    for var in ("WEB_ADMIN_SUDO_TTL_MINUTES", "WEB_ADMIN_STEP_UP_REQUIRED"):
        assert var in BLOCKED_NAMES
        assert var in ADMIN_ONLY_SECRETS
        assert var in STARTUP
        assert var in CATALOG
        assert is_blocked_variable(var)

    monkeypatch.delenv("WEB_ADMIN_SUDO_TTL_MINUTES", raising=False)
    assert get_web_admin_sudo_ttl_minutes() == 120
    monkeypatch.setenv("WEB_ADMIN_SUDO_TTL_MINUTES", "45")
    assert get_web_admin_sudo_ttl_minutes() == 45
    monkeypatch.setenv("WEB_ADMIN_SUDO_TTL_MINUTES", "not-a-number")
    assert get_web_admin_sudo_ttl_minutes() == 120
    monkeypatch.setenv("WEB_ADMIN_SUDO_TTL_MINUTES", "999999")
    assert get_web_admin_sudo_ttl_minutes() == 120
    monkeypatch.setenv("WEB_ADMIN_SUDO_TTL_MINUTES", "0")
    assert get_web_admin_sudo_ttl_minutes() == 120

    monkeypatch.delenv("WEB_ADMIN_STEP_UP_REQUIRED", raising=False)
    assert is_web_admin_step_up_required() is False
    monkeypatch.setenv("WEB_ADMIN_STEP_UP_REQUIRED", "true")
    assert is_web_admin_step_up_required() is True
    monkeypatch.setenv("WEB_ADMIN_STEP_UP_REQUIRED", "bogus")
    assert is_web_admin_step_up_required() is True


def test_review_regressions_qr_v7_v8_db_fail_closed_and_cli_recovery(
    isolated_web_env: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
):
    from quickquip.app.web.totp_cli import _encode_qr_matrix

    # 1. QR V7 & V8 must draw alignment patterns on row/col 6 (timing line)
    for length, expected_size, centers in (
        (140, 45, (6, 22, 38)),
        (170, 49, (6, 24, 42)),
    ):
        matrix = _encode_qr_matrix("A" * length)
        assert matrix is not None
        assert len(matrix) == expected_size
        # Check center (6, centers[1]) and (centers[1], 6) have 5x5 alignment ring
        for ar, ac in ((6, centers[1]), (centers[1], 6)):
            assert matrix[ar][ac] is True
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    expected = max(abs(dr), abs(dc)) != 1
                    assert matrix[ar + dr][ac + dc] is expected

    # 2. build_otpauth_uri encodes spaces with %20 rather than +
    secret = generate_secret_b32()
    uri = build_otpauth_uri(secret, issuer="Quick Quip", account="ops admin")
    assert "issuer=Quick%20Quip" in uri
    assert "+" not in uri

    # 3. get_step_up_status fails closed unconditionally when session DB raises
    class _BrokenStore:
        def get_step_up_state_readonly(self, *_args, **_kwargs):
            raise sqlite3.DatabaseError("corrupt")

    monkeypatch.setattr(auth, "_session_store", lambda: _BrokenStore())
    st_broken = auth.get_step_up_status()
    assert st_broken.state == "unavailable"
    assert st_broken.reason == "session_db_unavailable"
    monkeypatch.undo()
    auth._session_store.cache_clear()

    # 4. Non-TTY init and -o json interactive init reject BEFORE printing secret
    state_dir = isolated_web_env
    assert totp_cli_main(["--state-dir", str(state_dir), "init", "--no-qr"], is_tty=False) == 1
    out_nontty = capsys.readouterr()
    assert "otpauth://" not in out_nontty.out
    assert "Base32" not in out_nontty.out

    assert (
        totp_cli_main(
            ["--state-dir", str(state_dir), "-o", "json", "init", "--no-qr"],
            is_tty=True,
        )
        == 1
    )
    capsys.readouterr()

    # 5. qqtotp disable recovers when credentials file was deleted after enablement
    assert (
        totp_cli_main(
            [
                "--state-dir",
                str(state_dir),
                "-o",
                "json",
                "init",
                "--issuer",
                "CustomOrg",
                "--account",
                "root",
                "--no-qr",
                "--no-verify",
            ],
            is_tty=False,
        )
        == 0
    )
    capsys.readouterr()
    # rotate without --issuer/--account preserves CustomOrg/root
    assert (
        totp_cli_main(
            ["--state-dir", str(state_dir), "-o", "json", "rotate", "--no-qr", "--no-verify"],
            is_tty=False,
        )
        == 0
    )
    rot_out = json.loads(capsys.readouterr().out)
    assert rot_out["issuer"] == "CustomOrg"
    assert rot_out["account"] == "root"

    credentials_path(state_dir).unlink()
    assert totp_cli_main(["--state-dir", str(state_dir), "-o", "json", "status"]) == 2
    capsys.readouterr()

    assert (
        totp_cli_main(
            ["--state-dir", str(state_dir), "-o", "json", "disable", "--yes"],
            is_tty=False,
        )
        == 0
    )
    dis_out = json.loads(capsys.readouterr().out)
    assert dis_out["state"] == "disabled"
    assert dis_out["generation"] == 3
    assert totp_cli_main(["--state-dir", str(state_dir), "-o", "json", "status"]) == 0
    capsys.readouterr()


def test_global_already_locked_does_not_poison_other_ip_ban(isolated_web_env: Path):
    state_dir = isolated_web_env
    store = auth._session_store()
    commit_totp_init(
        state_dir, session_store=store, expected_generation=0, secret_b32=generate_secret_b32()
    )
    client = TestClient(_build_test_app())

    # Trigger global lock via 5 bad attempts
    for _ in range(5):
        client.post(
            "/ops/api/auth/login",
            json={"password": "test-secret-password", "totp_code": "111111"},
            headers=_same_origin_headers(),
        )
    # Clear IP ban to simulate a second clean client IP hitting the existing global lock
    _reset_auth_rate_limits()
    for _ in range(6):
        resp = client.post(
            "/ops/api/auth/login",
            json={"password": "test-secret-password", "totp_code": "111111"},
            headers=_same_origin_headers(),
        )
        assert resp.status_code == 429
    # Clean IP must NOT have accumulated a fresh IP ban from global_already_locked rejections
    assert auth._check_totp_ip_rate_limit("testclient") == 0


def test_aggregation_hardening_s6_to_s12(isolated_web_env: Path):
    """Regression tests for Astra S6, S7, S8, S9, S10, and S12."""
    import base64
    import sqlite3

    state_dir = isolated_web_env
    store = WebAdminSessionStore(state_dir / "web_admin_sessions.db")
    secret_b32 = generate_secret_b32()
    creds = commit_totp_init(
        state_dir, session_store=store, expected_generation=0, secret_b32=secret_b32
    )
    assert creds.generation == 1

    # S8: init --force still rejects concurrent generation changes
    with pytest.raises(CredentialConflictError):
        commit_totp_init(
            state_dir,
            session_store=store,
            expected_generation=0,
            secret_b32=generate_secret_b32(),
            force=True,
        )

    # S10a: strict v1 schema rejects non-SHA1 algorithm and non-20-byte secret
    cpath = credentials_path(state_dir)
    saved = cpath.read_text(encoding="utf-8")
    raw_obj = json.loads(saved)
    raw_obj["totp"]["algorithm"] = "SHA256"
    cpath.write_text(json.dumps(raw_obj), encoding="utf-8")
    assert (
        resolve_step_up_status(
            state_dir, db_state=store.get_step_up_state_readonly()
        ).state
        == "unavailable"
    )
    raw_obj["totp"]["algorithm"] = "SHA1"
    raw_obj["totp"]["secret_b32"] = base64.b32encode(b"1" * 16).decode("ascii").rstrip("=")
    cpath.write_text(json.dumps(raw_obj), encoding="utf-8")
    assert (
        resolve_step_up_status(
            state_dir, db_state=store.get_step_up_state_readonly()
        ).state
        == "unavailable"
    )
    cpath.write_text(saved, encoding="utf-8")
    if os.name == "posix":
        os.chmod(cpath, 0o600)

    # S10b: missing credentials file after explicit disable fails closed via initialized_ever
    commit_totp_disable(state_dir, session_store=store, expected_generation=1)
    cpath.unlink()
    st_deleted_after_disable = resolve_step_up_status(
        state_dir, db_state=store.get_step_up_state_readonly()
    )
    assert st_deleted_after_disable.state == "unavailable"
    assert st_deleted_after_disable.reason == "credentials_missing_after_init"

    # Re-enable for remaining checks
    commit_totp_init(
        state_dir,
        session_store=store,
        expected_generation=0,
        secret_b32=secret_b32,
        force=True,
    )

    # S9: checkpointed WAL DB with no sidecars creates zero sidecars on qqtotp status
    db_file = state_dir / "web_admin_sessions.db"
    conn = sqlite3.connect(str(db_file))
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
    for suffix in ("-wal", "-shm"):
        sidecar = Path(f"{db_file}{suffix}")
        if sidecar.exists():
            sidecar.unlink()
    before_files = set(os.listdir(state_dir))
    assert totp_cli_main(["--state-dir", str(state_dir), "status"]) == 0
    after_files = set(os.listdir(state_dir))
    assert after_files == before_files
    assert not Path(f"{db_file}-shm").exists()

    # S7 & S12: streamed oversized revoke body returns 413; missing code returns 401 invalid_totp
    client = TestClient(_build_test_app())
    login_resp = client.post(
        "/ops/api/auth/login",
        json={"password": "test-secret-password"},
        headers=_same_origin_headers(),
    )
    assert login_resp.status_code == 200
    missing_code = client.post(
        "/ops/api/auth/sudo",
        json={"method": "totp"},
        headers=_same_origin_headers(),
    )
    assert missing_code.status_code == 401
    assert missing_code.json()["code"] == "invalid_totp"

    def _chunks():
        yield b"x" * 33_000
        yield b"y" * 33_000

    streamed = client.post(
        "/ops/api/auth/sudo/revoke",
        content=_chunks(),
        headers={**_same_origin_headers(), "Content-Type": "application/json"},
    )
    assert streamed.status_code == 413

