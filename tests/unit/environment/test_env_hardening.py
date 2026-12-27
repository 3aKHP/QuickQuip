"""Regression tests for env-agent state isolation, integrity, blocklist and socket modes."""

from __future__ import annotations

import hashlib
import json
import os
import pytest

from quickquip.common.runtime_environment import STARTUP
from quickquip.environment import catalog, store as store_mod, transport
from quickquip.environment.store import EnvironmentError, MAX_OPERATIONS, Store


def _save(store: Store, changes: list[dict], request_id: str = "req1") -> dict:
    return store.execute(
        "changes",
        {
            "expected_version": store.execute("list")["version"],
            "request_id": request_id,
            "changes": changes,
        },
    )


def test_env_state_dir_isolates_journal_and_rejects_symlinks(tmp_path, monkeypatch):
    root = tmp_path / "project"
    root.mkdir()
    (root / ".env").write_text("EXAMPLE_KEY=old\n", encoding="utf-8")
    state_dir = tmp_path / "private-env-state"
    monkeypatch.setenv("QUICKQUIP_ENV_STATE_DIR", str(state_dir))

    store = Store(root)
    assert store.directory == state_dir
    _save(store, [{"name": "EXAMPLE_KEY", "action": "replace", "value": "new"}])
    assert (state_dir / "state.json").is_file()
    assert (state_dir / "operations.json").is_file()
    for leaked in ("state.json", "operations.json", "active.json", "candidate.env"):
        assert not (root / "data/environment" / leaked).exists()

    # Symlink on state dir parent must be rejected.
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    sym_parent = tmp_path / "sym-parent"
    sym_parent.symlink_to(real_dir, target_is_directory=True)
    with pytest.raises(EnvironmentError, match="symbolic links"):
        Store(root, state_dir=sym_parent / "state").execute("snapshot")

    # Symlink on .env must be rejected.
    sym_root = tmp_path / "sym-root"
    sym_root.mkdir()
    target_env = tmp_path / "outside.env"
    target_env.write_text("A=1\n", encoding="utf-8")
    (sym_root / ".env").symlink_to(target_env)
    with pytest.raises(EnvironmentError, match="symbolic links"):
        Store(sym_root, state_dir=tmp_path / "sym-root-state").execute("snapshot")

    # Symlink on state file inside state_dir must be rejected.
    bad_state = tmp_path / "bad-state"
    bad_state.mkdir()
    (bad_state / "state.json").symlink_to(target_env)
    with pytest.raises(EnvironmentError, match="symbolic links"):
        Store(root, state_dir=bad_state).execute("snapshot")


def test_recover_refuses_tampered_or_unhashed_candidate(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    (root / ".env").write_text("EXAMPLE_KEY=safe\n", encoding="utf-8")
    store = Store(root, state_dir=tmp_path / "state")
    store.execute("initialize")
    before = store.path.read_bytes()
    before_sha = hashlib.sha256(before).hexdigest()
    state, _ = store._state()

    # Tampered candidate.env must not overwrite .env.
    tampered = b"EXAMPLE_KEY=evil\n"
    expected_candidate = b"EXAMPLE_KEY=good\n"
    store.directory.mkdir(parents=True, exist_ok=True)
    (store.directory / "candidate.env").write_bytes(tampered)
    (store.directory / "active.json").write_text(
        json.dumps(
            {
                "state": state,
                "operations": {},
                "before": before_sha,
                "candidate_sha256": hashlib.sha256(expected_candidate).hexdigest(),
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(EnvironmentError, match="integrity check failed"):
        store.execute("snapshot")
    assert store.path.read_bytes() == before

    # Missing candidate_sha256 must also refuse recovery.
    (store.directory / "active.json").write_text(
        json.dumps({"state": state, "operations": {}, "before": before_sha}),
        encoding="utf-8",
    )
    with pytest.raises(EnvironmentError, match="integrity check failed"):
        store.execute("snapshot")
    assert store.path.read_bytes() == before


def test_replace_non_root_skips_chown_and_root_uses_pre_replace_fchown(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text("PORT=8080\n", encoding="utf-8")
    store = Store(tmp_path, state_dir=tmp_path / "state")

    chown_calls = []
    fchown_calls = []
    monkeypatch.setattr(os, "chown", lambda *args: chown_calls.append(args), raising=False)
    if hasattr(os, "fchown"):
        monkeypatch.setattr(os, "fchown", lambda *args: fchown_calls.append(args), raising=False)

    # Non-root: neither chown nor fchown may be called.
    monkeypatch.setattr(os, "geteuid", lambda: 1000, raising=False)
    store._replace(b"PORT=8081\n")
    assert chown_calls == []
    assert fchown_calls == []

    # Root: fchown runs on temp file descriptor before os.replace (never post-replace os.chown).
    if hasattr(os, "fchown"):
        events = []
        real_replace = os.replace
        monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
        monkeypatch.setattr(
            os, "fchown", lambda fd, uid, gid: events.append(("fchown", uid, gid)), raising=False
        )
        def spy_replace(src, dst):
            events.append(("replace",))
            return real_replace(src, dst)

        monkeypatch.setattr(os, "replace", spy_replace)
        stat_info = store.path.stat()
        store._replace(b"PORT=8082\n")
        assert chown_calls == []
        assert events == [("fchown", stat_info.st_uid, stat_info.st_gid), ("replace",)]


def test_operations_history_is_bounded_and_replay_computes_superseded(tmp_path):
    (tmp_path / ".env").write_text("K=v0\n", encoding="utf-8")
    store = Store(tmp_path, state_dir=tmp_path / "state")
    first_body = {
        "expected_version": store.execute("list")["version"],
        "request_id": "op-000",
        "changes": [{"name": "K", "action": "replace", "value": "first"}],
    }
    first_result = store.execute("changes", first_body)
    assert first_result["phase"] == "saved"

    # Overwrite K so op-000 is now superseded.
    _save(store, [{"name": "K", "action": "replace", "value": "second"}], request_id="op-001")
    replay = store.execute("changes", first_body)
    assert replay["phase"] == "superseded"
    assert replay["phase"] == store.execute("operation", {"id": "op-000"})["phase"]

    # Exceed MAX_OPERATIONS and verify history stays capped.
    for idx in range(2, MAX_OPERATIONS + 15):
        _save(
            store,
            [{"name": "K", "action": "replace", "value": f"v{idx}"}],
            request_id=f"op-{idx:03d}",
        )
    operations = json.loads((store.directory / "operations.json").read_text(encoding="utf-8"))
    assert len(operations) == MAX_OPERATIONS
    assert "op-000" not in operations
    assert f"op-{MAX_OPERATIONS + 14:03d}" in operations


@pytest.mark.parametrize(
    "name",
    [
        "PYTHONPATH",
        "pythonpath",
        "LD_PRELOAD",
        "COMPOSE_FILE",
        "DOCKER_HOST",
        "PIP_INDEX_URL",
        "PLAYWRIGHT_BASE_IMAGE",
        "QUICKQUIP_DEPLOY_LOCATION",
        "QUICKQUIP_ENV_STATE_DIR",
        "QUICKQUIP_WEB_ADMIN_STATE_DIR",
        "QUICKQUIP_EGRESS_PROXY",
        "QUICKQUIP_CONFIG_SYNC_ROOT",
        "QUICKQUIP_MANAGED_CONTAINER",
        "PATH",
        "HOME",
        "SHELL",
        "ENV",
        "BASH_ENV",
        "NODE_OPTIONS",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
        "UV_INDEX_URL",
        "EGRESS_ALLOW_INTERNAL_TARGETS",
        "WEB_ADMIN_UDS",
        "WEB_ADMIN_UDS_MODE",
        "WEB_ADMIN_SESSION_SECRET",
        "WEB_ADMIN_TRUSTED_PROXIES",
        "WEB_ADMIN_TRUST_PROXY_HEADERS",
        "SEARXNG_PORT",
        "QUICKQUIP_ROOT",
    ],
)
def test_server_side_blocklist_rejects_dangerous_variables(tmp_path, name):
    (tmp_path / ".env").write_text("SAFE_KEY=1\n", encoding="utf-8")
    store = Store(tmp_path, state_dir=tmp_path / "state")
    version = store.execute("list")["version"]
    with pytest.raises(EnvironmentError, match="blocked_variable"):
        store.execute(
            "changes",
            {
                "expected_version": version,
                "request_id": "blocked",
                "changes": [{"name": name, "action": "create", "value": "x"}],
            },
        )
    assert store_mod.is_blocked_variable(name) is True


def test_bot_snapshot_filters_admin_only_secrets(tmp_path):
    (tmp_path / ".env").write_text(
        "API_KEY=keep\n"
        "WEB_ADMIN_PASSWORD=admin-pw\n"
        "WEB_ADMIN_SESSION_SECRET=session-sec\n"
        "# quickquip:deleted WEB_ADMIN_SESSION_SECRET\n",
        encoding="utf-8",
    )
    store = Store(tmp_path, state_dir=tmp_path / "state")
    for body in ({}, {"role": "bot"}, {"role": "unknown"}):
        snap = store.execute("snapshot", body)
        assert snap["values"] == {"API_KEY": "keep"}
        assert "WEB_ADMIN_PASSWORD" not in snap["deleted"]
        assert "WEB_ADMIN_SESSION_SECRET" not in snap["deleted"]

    web_snap = store.execute("snapshot", {"role": "web"})
    assert web_snap["values"]["WEB_ADMIN_PASSWORD"] == "admin-pw"
    assert web_snap["values"]["WEB_ADMIN_SESSION_SECRET"] == "session-sec"


def test_transport_routes_web_calls_to_write_socket(tmp_path, monkeypatch):
    import socket
    import threading

    if not hasattr(socket, "AF_UNIX"):
        pytest.skip("Unix sockets unavailable")
    ro_sock = tmp_path / "ro.sock"
    rw_sock = tmp_path / "rw.sock"
    monkeypatch.setenv("QUICKQUIP_ENV_MANAGEMENT_ENABLED", "true")
    monkeypatch.setenv("QUICKQUIP_ENV_SOCKET", str(ro_sock))
    monkeypatch.setenv("QUICKQUIP_ENV_WRITE_SOCKET", str(rw_sock))

    seen = []
    ready_ro = threading.Event()
    ready_rw = threading.Event()

    def serve(path, label, ready):
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            srv.bind(str(path))
            srv.listen(4)
            ready.set()
            for _ in range(2):
                conn, _ = srv.accept()
                with conn:
                    data = conn.recv(4096)
                    seen.append((label, json.loads(data.decode())))
                    conn.sendall(b'{"ok":true}\n')
        finally:
            ready.set()
            srv.close()

    t_ro = threading.Thread(target=serve, args=(ro_sock, "ro", ready_ro), daemon=True)
    t_rw = threading.Thread(target=serve, args=(rw_sock, "rw", ready_rw), daemon=True)
    t_ro.start()
    t_rw.start()
    assert ready_ro.wait(timeout=5)
    assert ready_rw.wait(timeout=5)
    try:
        transport.call("snapshot", {"role": "bot"})
        transport.call("snapshot")
        transport.call("snapshot", {"role": "web"})
        transport.call("list")
    finally:
        t_ro.join(timeout=2)
        t_rw.join(timeout=2)
    ro_actions = [item for item in seen if item[0] == "ro"]
    rw_actions = [item for item in seen if item[0] == "rw"]
    assert len(ro_actions) == 2
    assert len(rw_actions) == 2
    assert {item[1]["action"] for item in rw_actions} == {"snapshot", "list"}


def test_check_writable_observes_env_state_dir_and_pending_marker(tmp_path, monkeypatch):
    from quickquip.common.config_writes import ConfigurationBusy, check_writable

    state_dir = tmp_path / "isolated-state"
    state_dir.mkdir()
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    monkeypatch.setenv("QUICKQUIP_ENV_STATE_DIR", str(state_dir))
    (state_dir / "active.json").write_text('{"pending":true}\n', encoding="utf-8")
    with pytest.raises(ConfigurationBusy):
        check_writable(data_dir)
    (state_dir / "active.json").unlink()
    check_writable(data_dir)


def test_blocked_variables_excluded_from_suggestions_and_directory_actions(tmp_path):
    (tmp_path / ".env").write_text("SAFE=1\n", encoding="utf-8")
    (tmp_path / ".env.example").write_text(
        "SAFE=1\nLD_PRELOAD=/evil.so\nCUSTOM_KEY=ok\n", encoding="utf-8"
    )
    store = Store(tmp_path, state_dir=tmp_path / "state")
    listing = store.execute("list", {"include_directory": True})
    assert "LD_PRELOAD" not in listing["suggestions"]
    assert "CUSTOM_KEY" in listing["suggestions"]
    by_name = {item["name"]: item for item in listing["directory"]}
    assert by_name["QUICKQUIP_ENV_STATE_DIR"]["allowed_actions"] == []
    assert by_name["PIP_INDEX_URL"]["allowed_actions"] == []


def test_transport_socket_mode_validation():
    assert transport.resolve_socket_mode("0600") == (0o600, 0o700, 0o177)
    assert transport.resolve_socket_mode("0660") == (0o660, 0o750, 0o117)
    for bad in ("0666", "0644", "0770", "0777", "abc", ""):
        with pytest.raises(EnvironmentError, match="QUICKQUIP_ENV_SOCKET_MODE"):
            transport.resolve_socket_mode(bad)


def test_catalog_skips_escaped_double_dollar_and_syncs_startup():
    assert catalog._find_interpolations("$${NOT_A_VAR}") == []
    assert catalog._find_interpolations("$${NOT_A_VAR:-fallback}") == []
    assert catalog._find_interpolations("$$$${NOT_A_VAR:-def}") == []
    assert catalog._find_interpolations("$$${REAL_VAR:-def}") == [("REAL_VAR", ":-")]
    assert catalog._find_interpolations("${A:?req}-${B:-opt}") == [("A", ":?"), ("B", ":-")]
    missing = set(STARTUP) - set(catalog.CATALOG)
    assert not missing, missing
    for required in (
        "ONEBOT_SECRET",
        "ONEBOT_API_ROOTS",
        "SUPERUSERS",
        "WEB_ADMIN_UDS",
        "WEB_ADMIN_UDS_MODE",
        "WEB_ADMIN_ALLOWED_HOSTS",
        "WEB_ADMIN_TRUSTED_PROXIES",
        "WEB_ADMIN_TRUST_PROXY_HEADERS",
        "WEB_ADMIN_SESSION_SECRET",
        "QUICKQUIP_WEB_ADMIN_STATE_DIR",
        "QUICKQUIP_ENV_STATE_DIR",
        "QUICKQUIP_ENV_SOCKET_MODE",
        "QUICKQUIP_EGRESS_PROXY",
        "EGRESS_ALLOW_INTERNAL_TARGETS",
    ):
        assert required in STARTUP
        assert required in catalog.CATALOG


def test_transport_ensure_socket_parent_skips_chmod_for_non_owner(tmp_path, monkeypatch):
    if os.name == "nt" or not hasattr(os, "geteuid"):
        pytest.skip("POSIX ownership checks only")
    sock_dir = tmp_path / "env-sock"
    sock_dir.mkdir(mode=0o750)
    sock_path = sock_dir / "control.sock"

    real_lstat = os.lstat

    class FakeStat:
        def __init__(self, base, uid):
            self._base = base
            self.st_uid = uid

        def __getattr__(self, name):
            return getattr(self._base, name)

    chmod_calls = []
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.setattr(os, "lstat", lambda p: FakeStat(real_lstat(p), 10001))
    monkeypatch.setattr(os, "chmod", lambda p, m: chmod_calls.append((str(p), m)))
    monkeypatch.setattr(os, "access", lambda p, mode: True)

    transport._ensure_socket_parent(sock_path, 0o750)
    assert chmod_calls == []

    monkeypatch.setattr(os, "access", lambda p, mode: False)
    with pytest.raises(PermissionError, match="not accessible"):
        transport._ensure_socket_parent(sock_path, 0o750)


def test_store_state_dir_and_pending_marker_cross_uid_modes(tmp_path, monkeypatch):
    if os.name == "nt" or not hasattr(os, "geteuid"):
        pytest.skip("POSIX ownership checks only")
    root = tmp_path / "project"
    root.mkdir()
    (root / ".env").write_text("API_KEY=old\n", encoding="utf-8")
    state_dir = tmp_path / "env-state"
    state_dir.mkdir(mode=0o770)

    real_lstat = os.lstat

    class FakeStat:
        def __init__(self, base, uid):
            self._base = base
            self.st_uid = uid

        def __getattr__(self, name):
            return getattr(self._base, name)

    chmod_calls = []
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.setattr(
        os,
        "lstat",
        lambda p: FakeStat(real_lstat(p), 10001 if str(p) == str(state_dir) else 1000),
    )
    monkeypatch.setattr(os, "chmod", lambda p, m: chmod_calls.append((str(p), m)))
    monkeypatch.setattr(os, "access", lambda p, mode: True)

    store = Store(root, state_dir=state_dir)
    store._ensure_state_dir()
    assert not any(path == str(state_dir) for path, _ in chmod_calls)

    store._set_pending_marker()
    marker = root / "data/environment/active.json"
    assert marker.is_file()
    assert (marker.parent.stat().st_mode & 0o7777) == 0o2770 or any(
        path == str(marker.parent) and mode == 0o2770 for path, mode in chmod_calls
    )
    assert (marker.stat().st_mode & 0o7777) == 0o660


def test_policy_read_llm_documents_wal_readonly_fallback(tmp_path, monkeypatch):
    import sqlite3
    from quickquip.environment import policy

    root = tmp_path / "project"
    db_path = root / "config/managed/config.db"
    db_path.parent.mkdir(parents=True)
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE config_meta (document TEXT)")
    doc = {"providers": [{"id": "openai", "api_key_env": "OPENAI_API_KEY"}]}
    conn.execute("INSERT INTO config_meta VALUES (?)", (json.dumps(doc),))
    conn.commit()
    # Keep connection open so WAL holds the committed row cleanly.
    try:
        def fail_connect_ro(path):
            raise sqlite3.OperationalError("attempt to write a readonly database")

        monkeypatch.setattr(policy, "_connect_ro", fail_connect_ro)
        docs = policy.read_llm_documents(root)
        assert docs == [("draft", doc)]
        assert policy.provider_references(root) == {"OPENAI_API_KEY": ["openai"]}
    finally:
        conn.close()


def test_policy_cross_uid_reads_snapshot_without_opening_live_db(tmp_path, monkeypatch):
    import sqlite3
    from quickquip.environment import policy

    root = tmp_path / "project"
    db_path = root / "config/managed/config.db"
    db_path.parent.mkdir(parents=True)
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE config_meta (document TEXT)")
    doc = {"providers": [{"id": "openai", "api_key_env": "OPENAI_API_KEY"}]}
    conn.execute("INSERT INTO config_meta VALUES (?)", (json.dumps(doc),))
    conn.commit()
    conn.close()
    # Idle WAL DB has no sidecars; cross-UID reader must NOT open live DB directly.
    assert not (db_path.parent / "config.db-wal").exists()
    assert not (db_path.parent / "config.db-shm").exists()

    def forbid_direct_connect(path):
        raise AssertionError("_connect_ro must not be called for cross-UID database")

    monkeypatch.setattr(policy, "_same_owner_uid", lambda p: False)
    monkeypatch.setattr(policy, "_connect_ro", forbid_direct_connect)
    docs = policy.read_llm_documents(root)
    assert docs == [("draft", doc)]
    assert not (db_path.parent / "config.db-wal").exists()
    assert not (db_path.parent / "config.db-shm").exists()


def test_configuration_write_preserves_write_lock_mode_0660_after_acquire(tmp_path):
    if os.name == "nt":
        pytest.skip("POSIX file modes only")
    from quickquip.common.config_writes import configuration_write

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    with configuration_write(data_dir):
        pass
    lock_path = data_dir / "config-sync" / "write.lock"
    assert lock_path.is_file()
    assert (lock_path.stat().st_mode & 0o777) == 0o660
    assert (lock_path.parent.stat().st_mode & 0o7777) == 0o2770
