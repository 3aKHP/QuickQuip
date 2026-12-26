"""PR 1.17.5-B security & isolation regression tests.

Covers:
- QUICKQUIP_WEB_ADMIN_STATE_DIR isolation (sessions, HMAC key, audit migration, skill stash)
- HMAC-SHA256 session storage & key rotation invalidation
- AuditLogger WAL mode, thread safety, and retry after transient init failure
- Uvicorn UDS socket binding mode (0660), stale cleanup, non-socket refusal, real AF_UNIX HTTP
- _request_scheme rightmost X-Forwarded-Proto & untrusted rejection; ignores X-Forwarded-Host
- AllowedHostMiddleware DNS rebinding defense & Cache-Control: no-store on /ops/api/*
- Concurrent thread safety of login rate limiter
"""
from __future__ import annotations

import hashlib
import hmac
import http.client
import os
import socket
import sqlite3
import stat
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.datastructures import Headers, URL

from quickquip.app.web import app as web_app
from quickquip.app.web import audit as audit_mod
from quickquip.app.web import auth
from quickquip.app.web import settings
from quickquip.app.web.routes import skills as skills_routes
from quickquip.app.web.session_store import WebAdminSessionStore
from quickquip.common import paths


@pytest.fixture(autouse=True)
def _hermetic_env(monkeypatch):
    monkeypatch.setattr(settings, "load_web_env", lambda: None)
    for key in (
        "QUICKQUIP_WEB_ADMIN_STATE_DIR",
        "WEB_ADMIN_SESSION_SECRET",
        "WEB_ADMIN_UDS",
        "WEB_ADMIN_UDS_MODE",
        "WEB_ADMIN_TRUSTED_PROXIES",
        "WEB_ADMIN_TRUST_PROXY_HEADERS",
        "WEB_ADMIN_ALLOWED_HOSTS",
    ):
        monkeypatch.delenv(key, raising=False)


class TestPrivateStateDirAndHmacSessions:
    def test_default_state_dir_falls_back_to_data_dir(self):
        assert paths.get_web_admin_state_dir() == paths.DATA_DIR
        assert settings.get_web_admin_session_db_path() == paths.DATA_DIR / "web_admin_sessions.db"
        assert settings.get_web_admin_audit_db_path() == paths.DATA_DIR / "audit.db"
        assert settings.get_web_admin_skill_stash_dir() == paths.DATA_DIR / "tmp" / "skill-import"
        # Shared bot/web DB remains in DATA_DIR
        assert paths.WEB_ADMIN_ACTIONS_DB_PATH == paths.DATA_DIR / "web_admin_actions.db"

    def test_private_state_dir_isolates_web_exclusive_state(self, monkeypatch, tmp_path):
        state_dir = tmp_path / "web-private-state"
        monkeypatch.setenv("QUICKQUIP_WEB_ADMIN_STATE_DIR", str(state_dir))
        assert paths.get_web_admin_state_dir() == state_dir
        assert settings.get_web_admin_session_db_path() == state_dir / "web_admin_sessions.db"
        assert settings.get_web_admin_audit_db_path() == state_dir / "audit.db"
        assert settings.get_web_admin_skill_stash_dir() == state_dir / "tmp" / "skill-import"
        monkeypatch.setattr(skills_routes, "_STASH_DIR", None)
        assert skills_routes._effective_stash_dir() == state_dir / "tmp" / "skill-import"
        # Shared DB must NOT move into private web state dir
        assert paths.WEB_ADMIN_ACTIONS_DB_PATH == paths.DATA_DIR / "web_admin_actions.db"

    def test_hmac_key_created_0600_and_rotation_invalidates_sessions(self, tmp_path):
        state_dir = tmp_path / "state"
        db_path = state_dir / "web_admin_sessions.db"
        store1 = WebAdminSessionStore(db_path)
        key_path = state_dir / "session_hmac.key"
        assert key_path.exists()
        assert len(key_path.read_bytes()) == 32
        if os.name == "posix":
            assert stat.S_IMODE(key_path.stat().st_mode) == 0o600

        created = store1.create_session(expires_at="2099-01-01T00:00:00+00:00")
        raw_id = created["session_id"]
        expected_digest = hmac.new(
            key_path.read_bytes(), raw_id.encode("utf-8"), hashlib.sha256
        ).hexdigest()
        with sqlite3.connect(db_path) as conn:
            row = conn.execute("SELECT session_id FROM admin_sessions").fetchone()
        assert row is not None and row[0] == expected_digest
        assert row[0] != hashlib.sha256(raw_id.encode("utf-8")).hexdigest()
        assert store1.get_session_readonly(raw_id) is not None

        # Rotating the key invalidates lookup of existing sessions
        key_path.write_bytes(b"R" * 32)
        store2 = WebAdminSessionStore(db_path)
        assert store2.get_session_readonly(raw_id) is None

    def test_env_session_secret_overrides_key_file(self, monkeypatch, tmp_path):
        monkeypatch.setenv("WEB_ADMIN_SESSION_SECRET", "env-override-secret")
        db_path = tmp_path / "sessions.db"
        store = WebAdminSessionStore(db_path)
        assert not (tmp_path / "session_hmac.key").exists()
        created = store.create_session(expires_at="2099-01-01T00:00:00+00:00")
        with sqlite3.connect(db_path) as conn:
            row = conn.execute("SELECT session_id FROM admin_sessions").fetchone()
        assert row[0] == hmac.new(
            b"env-override-secret", created["session_id"].encode("utf-8"), hashlib.sha256
        ).hexdigest()

    def test_weak_env_session_secret_logs_warning(self, monkeypatch, tmp_path, caplog):
        import logging

        for weak in ("true", "short-key"):
            caplog.clear()
            monkeypatch.setenv("WEB_ADMIN_SESSION_SECRET", weak)
            with caplog.at_level(logging.WARNING, logger="quickquip.app.web.session_store"):
                WebAdminSessionStore(tmp_path / f"weak-{weak}.db")
            assert any("weak or boolean-like" in rec.message for rec in caplog.records)

    def test_auth_session_store_cache_keys_on_state_dir_and_secret(self, monkeypatch, tmp_path):
        auth._session_store.cache_clear()
        dir_a = tmp_path / "dir_a"
        dir_b = tmp_path / "dir_b"
        monkeypatch.setenv("QUICKQUIP_WEB_ADMIN_STATE_DIR", str(dir_a))
        store_a1 = auth._session_store()
        assert store_a1.path == dir_a / "web_admin_sessions.db"

        monkeypatch.setenv("QUICKQUIP_WEB_ADMIN_STATE_DIR", str(dir_b))
        store_b = auth._session_store()
        assert store_b.path == dir_b / "web_admin_sessions.db"
        assert store_b is not store_a1

        monkeypatch.setenv("WEB_ADMIN_SESSION_SECRET", "a-new-strong-secret-value-1234")
        store_b_secret = auth._session_store()
        assert store_b_secret is not store_b
        assert store_b_secret._secret == b"a-new-strong-secret-value-1234"
        auth._session_store.cache_clear()


class TestAuditLoggerMigrationAndConcurrency:
    def test_one_time_legacy_audit_db_migration(self, monkeypatch, tmp_path):
        legacy_dir = tmp_path / "legacy_data"
        legacy_dir.mkdir()
        legacy_db = legacy_dir / "audit.db"
        with sqlite3.connect(legacy_db) as conn:
            conn.execute(
                """
                CREATE TABLE audit_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    operator TEXT NOT NULL,
                    action TEXT NOT NULL,
                    target_type TEXT NOT NULL,
                    target_id TEXT NOT NULL,
                    summary_before TEXT,
                    summary_after TEXT
                )
                """
            )
            conn.execute(
                """
                INSERT INTO audit_log (timestamp, operator, action, target_type, target_id)
                VALUES ('2026-01-01T00:00:00+00:00', '127.0.0.1', 'update', 'config', 'legacy-item')
                """
            )
            conn.commit()

        state_dir = tmp_path / "web_private"
        monkeypatch.setattr(audit_mod, "DATA_DIR", legacy_dir)
        monkeypatch.setenv("QUICKQUIP_WEB_ADMIN_STATE_DIR", str(state_dir))

        logger = audit_mod.AuditLogger()
        items, total = logger.query()
        assert total == 1
        assert items[0]["target_id"] == "legacy-item"
        assert (state_dir / "audit.db").exists()
        # Legacy DB left intact for rollback safety
        assert legacy_db.exists()

    def test_audit_logger_uses_wal_and_recovers_after_transient_error(self, monkeypatch, tmp_path):
        db_path = tmp_path / "audit.db"
        logger = audit_mod.AuditLogger(db_path)

        calls = 0
        real_enable_wal = audit_mod.enable_wal

        def _flaky_wal(conn, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise sqlite3.OperationalError("database is locked")
            return real_enable_wal(conn, **kwargs)

        monkeypatch.setattr(audit_mod, "enable_wal", _flaky_wal)
        req = SimpleNamespace(client=SimpleNamespace(host="127.0.0.1"), headers=Headers())
        # First attempt fails transiently without raising
        logger.log(req, "create", "rule", "r1")
        assert logger._init_retry.unavailable is True

        # Expire cooldown so next call retries and recovers cleanly
        logger._init_retry._retry_after = 0.0
        logger.log(req, "create", "rule", "r2")
        assert logger._init_retry.unavailable is False
        items, total = logger.query()
        assert total == 1
        assert items[0]["target_id"] == "r2"

        with sqlite3.connect(db_path) as conn:
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        assert mode.lower() == "wal"

    def test_audit_logger_concurrent_writes(self, tmp_path):
        logger = audit_mod.AuditLogger(tmp_path / "concurrent_audit.db")
        req = SimpleNamespace(client=SimpleNamespace(host="127.0.0.1"), headers=Headers())

        def _write(i: int) -> None:
            logger.log(req, "update", "rule", f"rule-{i}")

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(_write, range(40)))

        items, total = logger.query(limit=100)
        assert total == 40
        assert len(items) == 40

    def test_audit_logger_handles_transient_oserror_on_retry_and_recovers(
        self, monkeypatch, tmp_path
    ):
        db_path = tmp_path / "audit_oserr.db"
        logger = audit_mod.AuditLogger(db_path)
        calls = 0
        real_init = logger._init_database

        def _flaky_init(target):
            nonlocal calls
            calls += 1
            if calls in {1, 2}:
                raise OSError("temporary permission denied")
            return real_init(target)

        monkeypatch.setattr(logger, "_init_database", _flaky_init)
        req = SimpleNamespace(client=SimpleNamespace(host="127.0.0.1"), headers=Headers())

        # First call fails with OSError (contained)
        logger.log(req, "create", "rule", "r1")
        assert logger._init_retry.unavailable is True

        # Second call during retry also raises OSError (must NOT escape query/log)
        logger._init_retry._retry_after = 0.0
        items, total = logger.query()
        assert (items, total) == ([], 0)
        assert logger._init_retry.unavailable is True

        # Third call succeeds and recovers cleanly
        logger._init_retry._retry_after = 0.0
        logger.log(req, "create", "rule", "r2")
        assert logger._init_retry.unavailable is False
        items, total = logger.query()
        assert total == 1
        assert items[0]["target_id"] == "r2"


@pytest.mark.skipif(os.name != "posix", reason="Unix domain sockets require POSIX")
class TestUdsEntrypoint:
    def test_bind_uds_sets_exact_mode_and_cleans_stale_socket(self, tmp_path):
        import web_api

        sock_path = tmp_path / "nested" / "web.sock"
        sock_path.parent.mkdir(parents=True)
        # Seed a stale socket first
        stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        stale.bind(str(sock_path))
        stale.close()
        assert stat.S_ISSOCK(os.lstat(sock_path).st_mode)

        sock = web_api._bind_uds_socket(str(sock_path), 0o660)
        try:
            assert stat.S_ISSOCK(os.lstat(sock_path).st_mode)
            assert stat.S_IMODE(sock_path.stat().st_mode) == 0o660
        finally:
            web_api._cleanup_uds_socket(sock, sock_path)
        assert not sock_path.exists()

    def test_refuses_to_unlink_regular_file_or_symlink(self, tmp_path):
        import web_api

        regular = tmp_path / "not_a_socket.txt"
        regular.write_text("keep me", encoding="utf-8")
        with pytest.raises(RuntimeError, match="non-socket"):
            web_api._validate_and_prepare_uds_path(str(regular))
        assert regular.exists()

        link = tmp_path / "link.sock"
        link.symlink_to(regular)
        with pytest.raises(RuntimeError, match="non-socket"):
            web_api._validate_and_prepare_uds_path(str(link))
        assert link.is_symlink()

    def test_uvicorn_serves_http_over_uds_with_mode_0660(self, tmp_path):
        import web_api

        sock_path = tmp_path / "srv.sock"
        mini = FastAPI()

        @mini.get("/ops/api/ping")
        def _ping():
            return {"ok": True}

        sock = web_api._bind_uds_socket(str(sock_path), 0o660)
        config = uvicorn.Config(mini, log_level="error", timeout_graceful_shutdown=5)
        server = uvicorn.Server(config)
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 5.0
            while not server.started and time.monotonic() < deadline:
                time.sleep(0.02)
            assert server.started
            assert stat.S_IMODE(sock_path.stat().st_mode) == 0o660

            class _UnixHTTPConnection(http.client.HTTPConnection):
                def connect(self):
                    self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    self.sock.connect(str(sock_path))

            conn = _UnixHTTPConnection("localhost")
            conn.request("GET", "/ops/api/ping")
            resp = conn.getresponse()
            body = resp.read()
            conn.close()
            assert resp.status == 200
            assert body == b'{"ok":true}'
        finally:
            server.should_exit = True
            thread.join(timeout=5.0)
            web_api._cleanup_uds_socket(sock, sock_path)
        assert not sock_path.exists()

    def test_non_posix_raises_clear_error(self, monkeypatch, tmp_path):
        import web_api

        monkeypatch.setattr(web_api.os, "name", "nt")
        with pytest.raises(RuntimeError, match="POSIX"):
            web_api._validate_and_prepare_uds_path(str(tmp_path / "web.sock"))

    def test_run_uvicorn_disables_proxy_headers_and_cleans_up_in_shutdown(
        self, monkeypatch, tmp_path
    ):
        import asyncio
        import web_api

        # 1. TCP mode passes proxy_headers=False
        tcp_calls: list[dict] = []
        monkeypatch.setattr(uvicorn, "run", lambda app, **kw: tcp_calls.append(kw))
        web_api._run_uvicorn(
            FastAPI(), uds_path="", uds_mode=0o660, host="127.0.0.1", port=5104
        )
        assert len(tcp_calls) == 1
        assert tcp_calls[0]["proxy_headers"] is False
        assert tcp_calls[0]["timeout_graceful_shutdown"] == 15

        # 2. UDS mode passes proxy_headers=False and unlinks socket inside Server.shutdown()
        sock_path = tmp_path / "shutdown_cleanup.sock"
        captured: dict = {}

        async def _fake_super_shutdown(self, sockets=None):
            captured["existed_before_cleanup"] = sock_path.exists()

        def _fake_server_run(self, sockets=None):
            captured["proxy_headers"] = self.config.proxy_headers
            captured["timeout_graceful_shutdown"] = self.config.timeout_graceful_shutdown
            asyncio.run(self.shutdown(sockets=sockets))
            captured["existed_after_shutdown"] = sock_path.exists()

        monkeypatch.setattr(uvicorn.Server, "shutdown", _fake_super_shutdown)
        monkeypatch.setattr(uvicorn.Server, "run", _fake_server_run)

        web_api._run_uvicorn(
            FastAPI(), uds_path=str(sock_path), uds_mode=0o660, host="127.0.0.1", port=5104
        )
        assert captured["proxy_headers"] is False
        assert captured["timeout_graceful_shutdown"] == 15
        assert captured["existed_before_cleanup"] is True
        assert captured["existed_after_shutdown"] is False


class TestProxyHeadersAndHostAllowlist:
    def _req(self, host: str | None, headers: list[tuple[str, str]], scheme: str = "http"):
        client = SimpleNamespace(host=host) if host is not None else None
        encoded = [(k.encode("latin-1"), v.encode("latin-1")) for k, v in headers]
        return SimpleNamespace(
            client=client,
            headers=Headers(raw=encoded),
            url=URL(f"{scheme}://internal/ops/api/auth/login"),
        )

    def test_request_scheme_rightmost_and_untrusted_ignored(self, monkeypatch):
        # Untrusted TCP ignores spoofed X-Forwarded-Proto
        req_untrusted = self._req("127.0.0.1", [("x-forwarded-proto", "https")])
        assert auth._request_scheme(req_untrusted) == "http"

        # Trusted UDS takes rightmost valid token across multiple headers
        req_uds = self._req(
            None,
            [
                ("x-forwarded-proto", "http"),
                ("x-forwarded-proto", "http, HTTPS "),
            ],
        )
        assert auth._request_scheme(req_uds) == "https"

        # Rejects invalid scheme values
        req_bad = self._req(None, [("x-forwarded-proto", "javascript")])
        assert auth._request_scheme(req_bad) == "http"

        # Trusted TCP respects configured WEB_ADMIN_TRUSTED_PROXIES
        monkeypatch.setenv("WEB_ADMIN_TRUSTED_PROXIES", "172.18.0.1")
        req_trusted_tcp = self._req("172.18.0.1", [("x-forwarded-proto", "http, https")])
        assert auth._request_scheme(req_trusted_tcp) == "https"

    def test_expected_origin_ignores_spoofed_x_forwarded_host(self):
        req = self._req(
            None,
            [
                ("host", "admin.example.com"),
                ("x-forwarded-host", "evil.attacker.example"),
                ("x-forwarded-proto", "https"),
            ],
        )
        assert auth._expected_origin(req) == ("https", "admin.example.com")
        assert auth._origin_matches_request(req, "https://admin.example.com") is True
        assert auth._origin_matches_request(req, "https://evil.attacker.example") is False

    def test_allowed_host_middleware_blocks_dns_rebinding(self, monkeypatch):
        monkeypatch.setattr(
            "quickquip.llm.client_fingerprints.catalog.get_catalog", lambda: None
        )
        from quickquip.app import message_pipeline

        monkeypatch.setattr(message_pipeline.tieba_service, "load", lambda: None)
        app = web_app.create_app()

        with TestClient(app, base_url="http://localhost:5104") as client:
            assert client.get("/ops/api/auth/me").status_code == 401
            assert client.get("/ops/api/auth/me").headers.get("cache-control") == "no-store"

        for allowed in ("http://127.0.0.1:5104", "http://[::1]:5104"):
            with TestClient(app, base_url=allowed) as client:
                assert client.get("/ops/api/auth/me").status_code == 401

        with TestClient(app, base_url="http://evil.example:5104") as client:
            res = client.get("/ops/api/auth/me")
            assert res.status_code == 400
            assert res.json() == {"detail": "Invalid Host header"}
            assert res.headers.get("cache-control") == "no-store"

        monkeypatch.setenv("WEB_ADMIN_ALLOWED_HOSTS", "admin.example.com,*.ops.example.com")
        with TestClient(app, base_url="http://admin.example.com") as client:
            assert client.get("/ops/api/auth/me").status_code == 401
        with TestClient(app, base_url="http://sub.ops.example.com:8443") as client:
            assert client.get("/ops/api/auth/me").status_code == 401
        with TestClient(app, base_url="http://localhost:5104") as client:
            assert client.get("/ops/api/auth/me").status_code == 400

    def test_allowed_host_edge_cases_and_websocket_rejection(self, monkeypatch):
        import asyncio
        import json

        assert settings.normalize_allowed_host_entry("admin.example.com:8443") == (
            "admin.example.com"
        )
        assert settings.normalize_allowed_host_entry("*.") is None
        assert settings.normalize_allowed_host_entry("*..evil.com") is None
        assert settings.normalize_allowed_host_entry("[not-ipv6]") is None
        assert settings.normalize_allowed_host_entry("evil.com,sub.ops.example.com") is None

        # Bare "*." is ignored and does not match arbitrary hosts
        monkeypatch.setenv("WEB_ADMIN_ALLOWED_HOSTS", "*.,admin.example.com:8443")
        assert settings.get_web_admin_allowed_hosts() == ("admin.example.com",)

        app = FastAPI()
        web_app._register_allowed_hosts(app)

        @app.get("/ops/api/ok")
        def _ok():
            return {"ok": True}

        async def _call_http(headers: list[tuple[bytes, bytes]]) -> tuple[int, dict]:
            messages: list[dict] = []

            async def _recv():
                return {"type": "http.request", "body": b"", "more_body": False}

            async def _send(msg):
                messages.append(msg)

            scope = {
                "type": "http",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "method": "GET",
                "scheme": "http",
                "path": "/ops/api/ok",
                "raw_path": b"/ops/api/ok",
                "query_string": b"",
                "headers": headers,
            }
            await app(scope, _recv, _send)
            start = next(m for m in messages if m["type"] == "http.response.start")
            body = b"".join(
                m.get("body", b"") for m in messages if m["type"] == "http.response.body"
            )
            return start["status"], json.loads(body.decode("utf-8"))

        for bad_headers in (
            [],
            [(b"host", b"admin.example.com"), (b"host", b"admin.example.com")],
            [(b"host", b"evil.com,sub.ops.example.com")],
            [(b"host", b"[not-ipv6]")],
            [(b"host", b"anything.example")],
        ):
            status, payload = asyncio.run(_call_http(bad_headers))
            assert status == 400
            assert payload == {"detail": "Invalid Host header"}

        status, payload = asyncio.run(_call_http([(b"host", b"admin.example.com:9443")]))
        assert status == 200
        assert payload == {"ok": True}

        # WebSocket with disallowed Host closes with policy violation code 1008
        async def _call_ws_evil() -> list[dict]:
            messages: list[dict] = []

            async def _recv():
                return {"type": "websocket.connect"}

            async def _send(msg):
                messages.append(msg)

            scope = {
                "type": "websocket",
                "asgi": {"version": "3.0"},
                "scheme": "ws",
                "path": "/ops/api/ws",
                "raw_path": b"/ops/api/ws",
                "query_string": b"",
                "headers": [(b"host", b"evil.example")],
            }
            await app(scope, _recv, _send)
            return messages

        ws_messages = asyncio.run(_call_ws_evil())
        assert ws_messages == [{"type": "websocket.close", "code": 1008}]


class TestLoginRateLimiterThreadSafety:
    def test_concurrent_failures_trigger_ban_cleanly(self, monkeypatch):
        monkeypatch.setattr(auth, "_login_fails", {})
        monkeypatch.setattr(auth, "_login_bans", {})
        monkeypatch.setattr(auth, "_login_last_sweep", 0.0)

        def _fail(_: int) -> None:
            auth._record_login_failure("203.0.113.55")

        with ThreadPoolExecutor(max_workers=10) as pool:
            list(pool.map(_fail, range(20)))

        assert "203.0.113.55" in auth._login_bans
        with pytest.raises(Exception) as exc_info:
            auth._check_login_rate_limit("203.0.113.55")
        assert getattr(exc_info.value, "status_code", None) == 429
