"""Unit tests for scripts/ops/check_bot.sh status probing and token precedence."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading

import pytest


PROJECT = Path(__file__).resolve().parents[3]
CHECK_BOT = PROJECT / "scripts/ops/check_bot.sh"

pytestmark = pytest.mark.skipif(
    sys.platform != "linux",
    reason="scripts/ops/check_bot.sh requires Linux /proc/net/tcp and bash",
)


class _OneBotServer:
    def __init__(self, *, expected_token: str, online: bool = True, good: bool = True,
                 user_id: int = 123456):
        self.expected_token = expected_token
        self.online = online
        self.good = good
        self.user_id = user_id
        self.seen_tokens: list[str] = []
        server_ref = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                auth = self.headers.get("Authorization", "")
                server_ref.seen_tokens.append(auth)
                if server_ref.expected_token and auth != f"Bearer {server_ref.expected_token}":
                    self.send_response(401)
                    self.end_headers()
                    return
                if self.path == "/get_status":
                    payload = {"status": "ok", "data": {
                        "online": server_ref.online,
                        "good": server_ref.good,
                    }}
                elif self.path == "/get_login_info":
                    payload = {"status": "ok", "data": {"user_id": server_ref.user_id}}
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                body = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format, *args):
                return

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *args):
        self._httpd.shutdown()
        self._httpd.server_close()


def _install_docker_stub(
    tmp_path: Path,
    container_env: dict[str, str],
    *,
    running: bool = True,
    container_id: str = "cid-qq",
    inspect_ip: str = "",
    exec_log: Path | None = None,
) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    env_file = tmp_path / "container_env.json"
    env_file.write_text(json.dumps(container_env), encoding="utf-8")
    log_path = str(exec_log) if exec_log is not None else ""
    docker = bin_dir / "docker"
    docker.write_text(
        f"#!{sys.executable}\n"
        + f"""
import json, os, subprocess, sys
args = sys.argv[1:]
if args[0] == "compose":
    print({container_id!r})
elif args[0] == "inspect":
    if "{{{{.State.Running}}}}" in args:
        print({"true" if running else "false"!r})
    elif {inspect_ip!r}:
        print({inspect_ip!r})
    else:
        sys.exit(1)
elif args[0] == "exec":
    if {log_path!r}:
        with open({log_path!r}, "a", encoding="utf-8") as log:
            log.write(json.dumps({{"args": args, "stdin": sys.stdin.read()}}) + "\\n")
    idx = args.index("-c")
    probe = args[idx + 1]
    url = args[idx + 2]
    env = dict(os.environ)
    for key in list(env):
        if key.startswith("ONEBOT_") or key == "QQ_ACCOUNT":
            del env[key]
    env.update(json.loads(open({str(env_file)!r}, encoding="utf-8").read()))
    proc = subprocess.run([sys.executable, "-c", probe, url], env=env)
    sys.exit(proc.returncode)
else:
    sys.exit(1)
""",
        encoding="utf-8",
    )
    docker.chmod(0o700)
    return bin_dir


def _run_check(
    tmp_path: Path,
    bin_dir: Path,
    sendkey_lines: list[str],
    root_env_lines: list[str] | None = None,
) -> str:
    remote_dir = tmp_path / "remote"
    (remote_dir / "prod").mkdir(parents=True, exist_ok=True)
    (remote_dir / ".env").write_text(
        ("\n".join(root_env_lines) + "\n") if root_env_lines else "",
        encoding="utf-8",
    )
    (remote_dir / "prod/docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
    sendkey = remote_dir / "prod/sendkey.env"
    if sendkey_lines:
        sendkey.write_text("\n".join(sendkey_lines) + "\n", encoding="utf-8")
    elif sendkey.exists():
        sendkey.unlink()
    env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}", REMOTE_DIR=str(remote_dir))
    for key in ("ONEBOT_STATUS_API_URL", "ONEBOT_STATUS_API_TOKEN", "QUICKQUIP_OPS_RELEASE"):
        env.pop(key, None)
    result = subprocess.run(
        ["bash", str(CHECK_BOT), "status"],
        env=env,
        text=True,
        capture_output=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout.strip()


def _established_loopback_peer():
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]
    client = socket.create_connection(("127.0.0.1", port), timeout=2)
    accepted, _ = listener.accept()
    return listener, client, accepted, port


def test_unconfigured_without_status_api_url(tmp_path):
    bin_dir = _install_docker_stub(tmp_path, {})
    assert _run_check(tmp_path, bin_dir, []) == "UNCONFIGURED"


def test_online_and_token_precedence_without_passing_secrets_to_container(tmp_path):
    listener, client, accepted, ws_port = _established_loopback_peer()
    exec_log = tmp_path / "exec.jsonl"
    try:
        with _OneBotServer(expected_token="v11-secret", user_id=123456) as api:
            bin_dir = _install_docker_stub(
                tmp_path,
                {
                    "ONEBOT_V11_WS_URLS": json.dumps([f"ws://127.0.0.1:{ws_port}/"]),
                },
                exec_log=exec_log,
            )
            status = _run_check(
                tmp_path,
                bin_dir,
                [f"ONEBOT_STATUS_API_URL=http://127.0.0.1:{api.port}"],
                root_env_lines=[
                    "ONEBOT_V11_ACCESS_TOKEN=v11-secret",
                    "ONEBOT_ACCESS_TOKEN=",
                    "QQ_ACCOUNT=123456",
                ],
            )
            assert status == "ONLINE"
            assert api.seen_tokens == ["Bearer v11-secret", "Bearer v11-secret"]

        with _OneBotServer(expected_token="override-secret", user_id=123456) as api:
            bin_dir = _install_docker_stub(
                tmp_path,
                {
                    "ONEBOT_WS_URLS": json.dumps([f"ws://127.0.0.1:{ws_port}/"]),
                },
                exec_log=exec_log,
            )
            status = _run_check(
                tmp_path,
                bin_dir,
                [
                    f"ONEBOT_STATUS_API_URL=http://127.0.0.1:{api.port}",
                    "ONEBOT_STATUS_API_TOKEN=override-secret",
                ],
                root_env_lines=[
                    "ONEBOT_V11_ACCESS_TOKEN=v11-secret",
                    "ONEBOT_ACCESS_TOKEN=base-secret",
                ],
            )
            assert status == "ONLINE"
            assert api.seen_tokens == ["Bearer override-secret", "Bearer override-secret"]
        exec_entries = [json.loads(line) for line in exec_log.read_text().splitlines()]
        assert exec_entries
        for entry in exec_entries:
            assert "-i" not in entry["args"]
            assert entry["stdin"] == ""
            assert "override-secret" not in " ".join(entry["args"])
            assert "v11-secret" not in " ".join(entry["args"])
    finally:
        for sock in (client, accepted, listener):
            sock.close()


@pytest.mark.parametrize(
    ("server_kwargs", "qq_account", "connect_ws", "expected"),
    [
        ({"online": True, "good": True, "user_id": 123456}, "123456", False, "OFFLINE"),
        ({"online": False, "good": True, "user_id": 123456}, "123456", True, "OFFLINE"),
        ({"online": True, "good": False, "user_id": 123456}, "123456", True, "OFFLINE"),
        ({"online": True, "good": True, "user_id": 654321}, "123456", True, "OFFLINE"),
    ],
)
def test_offline_conditions(tmp_path, server_kwargs, qq_account, connect_ws, expected):
    listener, client, accepted, ws_port = _established_loopback_peer()
    try:
        if not connect_ws:
            client.close()
            accepted.close()
        with _OneBotServer(expected_token="tok", **server_kwargs) as api:
            bin_dir = _install_docker_stub(tmp_path, {
                "ONEBOT_WS_URLS": json.dumps([f"ws://127.0.0.1:{ws_port}/"]),
            })
            status = _run_check(
                tmp_path,
                bin_dir,
                [
                    f"ONEBOT_STATUS_API_URL=http://127.0.0.1:{api.port}",
                    "ONEBOT_STATUS_API_TOKEN=tok",
                ],
                root_env_lines=[f"QQ_ACCOUNT={qq_account}"],
            )
            assert status == expected
    finally:
        for sock in (client, accepted, listener):
            sock.close()


def test_unknown_on_reverse_ws_or_auth_failure(tmp_path):
    listener, client, accepted, ws_port = _established_loopback_peer()
    try:
        with _OneBotServer(expected_token="right-token", user_id=123456) as api:
            bin_dir = _install_docker_stub(tmp_path, {
                "ONEBOT_WS_URLS": "[]",
            })
            assert _run_check(
                tmp_path,
                bin_dir,
                [
                    f"ONEBOT_STATUS_API_URL=http://127.0.0.1:{api.port}",
                    "ONEBOT_STATUS_API_TOKEN=right-token",
                ],
            ) == "UNKNOWN"

            bin_dir = _install_docker_stub(tmp_path, {
                "ONEBOT_WS_URLS": json.dumps([f"ws://127.0.0.1:{ws_port}/"]),
            })
            assert _run_check(
                tmp_path,
                bin_dir,
                [
                    f"ONEBOT_STATUS_API_URL=http://127.0.0.1:{api.port}",
                    "ONEBOT_STATUS_API_TOKEN=wrong-token",
                ],
            ) == "UNKNOWN"
    finally:
        for sock in (client, accepted, listener):
            sock.close()


def test_sendkey_env_is_never_shell_evaluated(tmp_path):
    pwned = tmp_path / "pwned"
    bin_dir = _install_docker_stub(tmp_path, {})
    status = _run_check(tmp_path, bin_dir, [
        f"SENDKEY=$(touch {pwned})",
        f"SERVER3_URL=`touch {pwned}`",
    ])
    assert status == "UNCONFIGURED"
    assert not pwned.exists()


def _run_storage(
    remote_dir: Path,
    *,
    app_uid: int | None = None,
    app_gid: int | None = None,
    extra_env: dict[str, str] | None = None,
) -> str:
    uid = os.getuid() if app_uid is None else app_uid
    gid = os.getgid() if app_gid is None else app_gid
    env = dict(
        os.environ,
        REMOTE_DIR=str(remote_dir),
        QUICKQUIP_STORAGE_APP_UID=str(uid),
        QUICKQUIP_STORAGE_APP_GID=str(gid),
    )
    if extra_env:
        env.update(extra_env)
    result = subprocess.run(
        ["bash", str(CHECK_BOT), "storage"],
        env=env,
        text=True,
        capture_output=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout.strip()


def _create_sqlite_db(path: Path, *, wal: bool) -> None:
    import sqlite3

    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    try:
        conn.execute(f"PRAGMA journal_mode={'WAL' if wal else 'DELETE'}")
        conn.execute("CREATE TABLE t (x INT)")
        conn.commit()
    finally:
        conn.close()


def test_storage_check_ok_and_detects_wal_dir_group_write(tmp_path):
    remote = tmp_path / "remote"
    data_dir = remote / "data"
    _create_sqlite_db(data_dir / "chat_archive.db", wal=True)
    data_dir.chmod(0o755)
    assert _run_storage(remote) == "OK"

    # Enabling group-write on WAL parent dir must immediately report DEGRADED.
    data_dir.chmod(0o775)
    out = _run_storage(remote)
    assert out.startswith("DEGRADED:")
    assert "WAL parent dir data" in out

    # Non-WAL DB (header 01 01) in a g+w dir must not falsely trigger WAL parent dir error.
    remote_nonwal = tmp_path / "remote_nonwal"
    nonwal_dir = remote_nonwal / "data"
    _create_sqlite_db(nonwal_dir / "config_runtime.db", wal=False)
    nonwal_dir.chmod(0o775)
    assert _run_storage(remote_nonwal) == "OK"


def test_storage_check_detects_cross_uid_sidecars_and_readonly_files(tmp_path):
    remote = tmp_path / "remote"
    data_dir = remote / "data"
    db = data_dir / "chat_archive.db"
    _create_sqlite_db(db, wal=True)
    data_dir.chmod(0o755)
    db.chmod(0o644)

    # Simulate sidecar owned by current UID (e.g. 1000) while expected app UID is 10001.
    wal = data_dir / "chat_archive.db-wal"
    wal.write_bytes(b"")
    wal.chmod(0o644)
    out = _run_storage(remote, app_uid=10001, app_gid=10001)
    assert out.startswith("DEGRADED:")
    assert "chat_archive.db-wal" in out


def test_storage_check_detects_archive_status_and_recent_readonly_logs(tmp_path):
    from datetime import datetime, timedelta, timezone

    remote = tmp_path / "remote"
    data_dir = remote / "data"
    _create_sqlite_db(data_dir / "chat_archive.db", wal=True)
    data_dir.chmod(0o755)

    # 1) Cross-process chat_archive_status.json degraded
    status_file = data_dir / "chat_archive_status.json"
    status_file.write_text(
        json.dumps(
            {
                "schema": "quickquip.chat-archive-status/1",
                "updated_at": datetime.now(tz=timezone.utc).isoformat(timespec="seconds"),
                "write_degraded": True,
                "consecutive_write_failures": 4,
                "last_write_error": "attempt to write a readonly database",
            }
        ),
        encoding="utf-8",
    )
    out = _run_storage(remote)
    assert out.startswith("DEGRADED:")
    assert "chat_archive write_degraded" in out
    status_file.unlink()

    # 2) Recent readonly error in logs (within window) triggers DEGRADED; old log does not.
    logs_dir = data_dir / "logs"
    logs_dir.mkdir()
    now_local = datetime.now()
    old_local = now_local - timedelta(hours=2)
    log_file = logs_dir / f"quickquip_{now_local.strftime('%Y-%m-%d')}.log"
    log_file.write_text(
        f"{old_local.strftime('%m-%d %H:%M:%S')} [WARNING] logging | chat_archive: "
        "failed to write message: attempt to write a readonly database\n",
        encoding="utf-8",
    )
    assert _run_storage(remote) == "OK"

    log_file.write_text(
        f"{now_local.strftime('%m-%d %H:%M:%S')} [WARNING] logging | chat_archive: "
        "failed to write message: attempt to write a readonly database\n",
        encoding="utf-8",
    )
    out_log = _run_storage(remote)
    assert out_log.startswith("DEGRADED:")
    assert "recent readonly SQLite errors" in out_log


def test_storage_check_reports_unknown_on_incomplete_or_unreadable_roots(tmp_path):
    # 1) Missing deployment root / missing data/ dir -> UNKNOWN (never false OK)
    missing = tmp_path / "does-not-exist"
    out_missing = _run_storage(missing)
    assert out_missing.startswith("UNKNOWN:")

    # 2) Existing data/ dir with zero SQLite databases -> UNKNOWN
    empty_remote = tmp_path / "empty_remote"
    (empty_remote / "data").mkdir(parents=True)
    out_empty = _run_storage(empty_remote)
    assert out_empty.startswith("UNKNOWN:")
    assert "no SQLite databases" in out_empty

    # 3) Unreadable data/ dir (non-root) -> UNKNOWN
    if os.geteuid() != 0:
        unreadable_remote = tmp_path / "unreadable_remote"
        data_dir = unreadable_remote / "data"
        _create_sqlite_db(data_dir / "chat_archive.db", wal=True)
        data_dir.chmod(0o000)
        try:
            out_unreadable = _run_storage(unreadable_remote)
            assert out_unreadable.startswith("UNKNOWN:")
        finally:
            data_dir.chmod(0o755)

        # 4) Unreadable DB header without sidecars under 0775 dir must report UNKNOWN (not OK)
        hdr_remote = tmp_path / "unreadable_hdr_remote"
        hdr_data = hdr_remote / "data"
        hdr_db = hdr_data / "chat_archive.db"
        _create_sqlite_db(hdr_db, wal=True)
        for suffix in ("-wal", "-shm"):
            Path(str(hdr_db) + suffix).unlink(missing_ok=True)
        hdr_data.chmod(0o775)
        hdr_db.chmod(0o000)
        try:
            out_hdr = _run_storage(hdr_remote, app_uid=0, app_gid=0)
            assert out_hdr.startswith("UNKNOWN:")
            assert "db header unreadable" in out_hdr
        finally:
            hdr_db.chmod(0o644)
            hdr_data.chmod(0o755)


def test_storage_check_parses_explicit_tz_offsets_and_container_tz(tmp_path):
    from datetime import datetime, timedelta, timezone

    remote = tmp_path / "remote_tz"
    data_dir = remote / "data"
    _create_sqlite_db(data_dir / "chat_archive.db", wal=True)
    data_dir.chmod(0o755)
    logs_dir = data_dir / "logs"
    logs_dir.mkdir()

    now_utc = datetime.now(tz=timezone.utc)
    log_file = logs_dir / f"quickquip_{now_utc.strftime('%Y-%m-%d')}.log"

    # 1) Old error 120 minutes ago formatted in UTC+8 under a UTC host must NOT alert
    tz_plus8 = timezone(timedelta(hours=8))
    old_plus8 = (now_utc - timedelta(minutes=120)).astimezone(tz_plus8)
    log_file.write_text(
        f"{old_plus8.isoformat(timespec='seconds')} [WARNING] logging | "
        "attempt to write a readonly database\n",
        encoding="utf-8",
    )
    assert _run_storage(remote, extra_env={"TZ": "UTC"}) == "OK"

    # 2) Implausibly future timestamp (+2h) must be ignored rather than triggering alert
    future_utc = now_utc + timedelta(hours=2)
    log_file.write_text(
        f"{future_utc.isoformat(timespec='seconds')} [WARNING] logging | "
        "attempt to write a readonly database\n",
        encoding="utf-8",
    )
    assert _run_storage(remote, extra_env={"TZ": "UTC"}) == "OK"

    # 3) Recent error 2 minutes ago formatted in UTC-5 under a UTC host MUST alert DEGRADED
    tz_minus5 = timezone(timedelta(hours=-5))
    recent_minus5 = (now_utc - timedelta(minutes=2)).astimezone(tz_minus5)
    log_file.write_text(
        f"{recent_minus5.isoformat(timespec='seconds')} [WARNING] logging | "
        "attempt to write a readonly database\n",
        encoding="utf-8",
    )
    out_minus5 = _run_storage(remote, extra_env={"TZ": "UTC"})
    assert out_minus5.startswith("DEGRADED:")
    assert "recent readonly SQLite errors" in out_minus5

    # 4) Short/naive timestamp interpreted via QUICKQUIP_STORAGE_LOG_TZ on UTC host
    # Name the rotated log file using the container timezone date (avoid Dec 31 UTC rollover).
    log_file.unlink()
    recent_plus8 = (now_utc - timedelta(minutes=2)).astimezone(tz_plus8)
    tz_log_file = logs_dir / f"quickquip_{recent_plus8.strftime('%Y-%m-%d')}.log"
    tz_log_file.write_text(
        f"{recent_plus8.strftime('%m-%d %H:%M:%S')} [WARNING] logging | "
        "attempt to write a readonly database\n",
        encoding="utf-8",
    )
    out_tz = _run_storage(
        remote,
        extra_env={"TZ": "UTC", "QUICKQUIP_STORAGE_LOG_TZ": "Asia/Shanghai"},
    )
    assert out_tz.startswith("DEGRADED:")


def test_storage_check_reports_unknown_on_malformed_archive_status_and_handles_private_app_db(
    tmp_path,
):
    from datetime import datetime, timezone

    remote = tmp_path / "remote_malformed"
    data_dir = remote / "data"
    _create_sqlite_db(data_dir / "chat_archive.db", wal=True)
    data_dir.chmod(0o755)
    status_file = data_dir / "chat_archive_status.json"

    # Valid healthy status -> OK
    status_file.write_text(
        json.dumps(
            {
                "schema": "quickquip.chat-archive-status/1",
                "updated_at": datetime.now(tz=timezone.utc).isoformat(timespec="seconds"),
                "write_degraded": False,
                "consecutive_write_failures": 0,
                "pid": 1234,
            }
        ),
        encoding="utf-8",
    )
    assert _run_storage(remote) == "OK"

    # Malformed / empty / invalid UTF-8 / incomplete status -> UNKNOWN (never false OK)
    for bad_payload in (
        b"",
        b"{broken json",
        b"\xff\xfe\xfd",
        b"[]",
        json.dumps({"write_degraded": "false", "updated_at": "2026-12-30T00:00:00Z"}).encode(),
        json.dumps({"write_degraded": False}).encode(),
        json.dumps({"write_degraded": False, "updated_at": "not-a-timestamp"}).encode(),
        json.dumps(
            {
                "write_degraded": False,
                "updated_at": "2026-12-30T00:00:00Z",
                "consecutive_write_failures": True,
            }
        ).encode(),
        json.dumps(
            {"write_degraded": False, "updated_at": "2026-12-30T00:00:00Z", "pid": 0}
        ).encode(),
        (
            b'{"write_degraded": false, "updated_at": "2026-12-30T00:00:00Z", '
            b'"dropped_since_unavailable": NaN}'
        ),
        (
            '{"write_degraded": false, "updated_at": "2026-12-30T00:00:00Z", '
            f'"write_failures": {"9" * 4600}}}'
        ).encode(),
    ):
        status_file.write_bytes(bad_payload)
        out = _run_storage(remote)
        assert out.startswith("UNKNOWN:"), f"expected UNKNOWN for {bad_payload!r}, got {out!r}"
        assert "chat_archive_status.json malformed" in out

    from quickquip.chat.archive import read_archive_status_file

    status_file.write_bytes(
        b'{"write_degraded": false, "updated_at": "2026-12-30T00:00:00Z", '
        b'"dropped_since_unavailable": NaN}'
    )
    assert read_archive_status_file(status_file) is None
    status_file.write_bytes(
        (
            '{"write_degraded": false, "updated_at": "2026-12-30T00:00:00Z", '
            f'"write_failures": {"9" * 4600}}}'
        ).encode()
    )
    assert read_archive_status_file(status_file) is None

    # Symlink status file -> DEGRADED
    status_file.unlink()
    target = tmp_path / "elsewhere.json"
    target.write_text("{}", encoding="utf-8")
    status_file.symlink_to(target)
    out_sym = _run_storage(remote)
    assert out_sym.startswith("DEGRADED:")
    assert "symlink chat_archive_status.json" in out_sym
    status_file.unlink()

    # Carbon B1: non-root host user hitting EACCES on 0600 app-owned DB (llm_usage.db)
    # without sidecars must return OK when parent dir is 0755, and UNKNOWN when 0775.
    script_text = CHECK_BOT.read_text(encoding="utf-8")
    marker = (
        'python3 - "$REMOTE_DIR" "$app_uid" "$app_gid" '
        '"$container_started_at" "$container_tz" <<\'PY\' || '
        'echo "UNKNOWN: storage check failed"\n'
    )
    py_body = script_text.split(marker, 1)[1].split("\nPY\n", 1)[0]

    def _run_simulated_private_db(
        parent_mode: int, *, db_mode: int = 0o600, db_uid: int = 10001
    ) -> str:
        sim_remote = tmp_path / f"sim_{parent_mode:o}_{db_mode:o}_{db_uid}"
        sim_data = sim_remote / "data"
        _create_sqlite_db(sim_data / "llm_usage.db", wal=True)
        for suffix in ("-wal", "-shm"):
            Path(str(sim_data / "llm_usage.db") + suffix).unlink(missing_ok=True)
        sim_data.chmod(parent_mode)
        harness = f"""
import errno, io, os, stat, sys
from contextlib import redirect_stdout
from pathlib import Path

orig_lstat = Path.lstat
orig_open = os.open
target_db = Path({str(sim_data / "llm_usage.db")!r})
target_dir = Path({str(sim_data)!r})

class _FakeStat:
    def __init__(self, st, *, mode=None, uid=None, gid=None):
        self.st_mode = st.st_mode if mode is None else mode
        self.st_uid = st.st_uid if uid is None else uid
        self.st_gid = st.st_gid if gid is None else gid
        self.st_size = st.st_size

def fake_lstat(self):
    st = orig_lstat(self)
    if self == target_db:
        return _FakeStat(st, mode=stat.S_IFREG | {db_mode}, uid={db_uid}, gid=10001)
    if self == target_dir:
        return _FakeStat(st, mode=stat.S_IFDIR | {parent_mode}, uid=10001, gid=10001)
    return st

def fake_open(path, flags, *args, **kwargs):
    if Path(path) == target_db:
        raise PermissionError(errno.EACCES, "Permission denied", str(path))
    return orig_open(path, flags, *args, **kwargs)

Path.lstat = fake_lstat
os.open = fake_open
os.geteuid = lambda: 1000
sys.argv = ["storage", {str(sim_remote)!r}, "10001", "10001", "", "UTC"]
buf = io.StringIO()
with redirect_stdout(buf):
    exec(compile({py_body!r}, "check_bot_storage", "exec"), {{}})
print(buf.getvalue().strip())
"""
        proc = subprocess.run(
            [sys.executable, "-c", harness], capture_output=True, text=True, timeout=10
        )
        assert proc.returncode == 0, proc.stderr
        return proc.stdout.strip()

    assert _run_simulated_private_db(0o755) == "OK"
    out_unsafe_dir = _run_simulated_private_db(0o775)
    assert out_unsafe_dir.startswith("UNKNOWN:")
    assert "db header unreadable" in out_unsafe_dir
    # 0660 DB owned by a different UID (accessible only via GID) must NOT qualify as 0600 private DB
    out_non_0600 = _run_simulated_private_db(0o755, db_mode=0o660, db_uid=20002)
    assert out_non_0600.startswith("UNKNOWN:")
    assert "db header unreadable" in out_non_0600

    # Astra R5 S1 + R6 S5: corrupted or truncated (20B / 64B preserved-magic) known business DB
    # alongside a healthy DB must return UNKNOWN instead of silently skipping it and returning OK.
    corrupt_remote = tmp_path / "remote_corrupt_archive"
    corrupt_data = corrupt_remote / "data"
    _create_sqlite_db(corrupt_data / "llm.db", wal=True)
    valid_bytes = (corrupt_data / "llm.db").read_bytes()
    corrupt_data.chmod(0o755)
    for bad_header in (
        b"corrupted header bytes",
        valid_bytes[:20],
        valid_bytes[:64],
        valid_bytes[:100],
    ):
        (corrupt_data / "chat_archive.db").write_bytes(bad_header)
        out_corrupt = _run_storage(corrupt_remote)
        assert out_corrupt.startswith("UNKNOWN:")
        assert "invalid SQLite header (data/chat_archive.db)" in out_corrupt

    # Astra R6 S4: same-second startup failure (fractional container StartedAt vs microsecond
    # or legacy integer-second updated_at) must NOT be discarded as stale.
    (corrupt_data / "chat_archive.db").unlink()
    for ts_val in ("2026-12-30T05:00:00.900000+00:00", "2026-12-30T05:00:00+00:00"):
        (corrupt_data / "chat_archive_status.json").write_text(
            json.dumps(
                {
                    "schema": "quickquip.chat-archive-status/1",
                    "updated_at": ts_val,
                    "write_degraded": True,
                    "consecutive_write_failures": 1,
                    "last_write_error": "disk full",
                }
            ),
            encoding="utf-8",
        )
        proc_s4 = subprocess.run(
            [
                sys.executable,
                "-c",
                f"import sys; sys.argv=['storage', {str(corrupt_remote)!r}, "
                f"'{os.getuid()}', '{os.getgid()}', '2026-12-30T05:00:00.100000Z', 'UTC']; "
                f"exec(compile({py_body!r}, 'check_bot_storage', 'exec'), {{}})",
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert proc_s4.returncode == 0, proc_s4.stderr
        assert proc_s4.stdout.strip().startswith("DEGRADED:"), (ts_val, proc_s4.stdout)

    # v1.18 Stickers: stickers.db is in KNOWN_BUSINESS_DBS and data/stickers/* rejects symlinks
    (corrupt_data / "chat_archive_status.json").unlink()
    (corrupt_data / "stickers.db").write_bytes(b"corrupt")
    out_st_bad = _run_storage(corrupt_remote)
    assert out_st_bad.startswith("UNKNOWN:")
    assert "invalid SQLite header (data/stickers.db)" in out_st_bad
    (corrupt_data / "stickers.db").unlink()
    (corrupt_data / "stickers").mkdir()
    (corrupt_data / "stickers" / "originals").symlink_to(tmp_path)
    out_st_sym = _run_storage(corrupt_remote)
    assert out_st_sym.startswith("DEGRADED:")
    assert "symlink storage dir data/stickers/originals" in out_st_sym

    # v1.18 Member Profiles: absent member_profiles.db is OK; present DB is inspected for
    # corrupt header, symlink, WAL parent-dir permissions, and sidecar issues.
    (corrupt_data / "stickers" / "originals").unlink()
    (corrupt_data / "stickers").rmdir()
    assert _run_storage(corrupt_remote) == "OK"

    (corrupt_data / "member_profiles.db").write_bytes(b"corrupt")
    out_mp_bad = _run_storage(corrupt_remote)
    assert out_mp_bad.startswith("UNKNOWN:")
    assert "invalid SQLite header (data/member_profiles.db)" in out_mp_bad
    (corrupt_data / "member_profiles.db").unlink()

    (corrupt_data / "member_profiles.db").symlink_to(corrupt_data / "llm.db")
    out_mp_sym = _run_storage(corrupt_remote)
    assert out_mp_sym.startswith("DEGRADED:")
    assert "symlink db data/member_profiles.db" in out_mp_sym
    (corrupt_data / "member_profiles.db").unlink()

    _create_sqlite_db(corrupt_data / "member_profiles.db", wal=True)
    assert _run_storage(corrupt_remote) == "OK"

    (corrupt_data / "member_profiles.db-wal").symlink_to(corrupt_data / "llm.db")
    out_mp_wal_sym = _run_storage(corrupt_remote)
    assert out_mp_wal_sym.startswith("DEGRADED:")
    assert "symlink sidecar data/member_profiles.db-wal" in out_mp_wal_sym
    (corrupt_data / "member_profiles.db-wal").unlink()

    corrupt_data.chmod(0o775)
    out_mp_wal_dir = _run_storage(corrupt_remote)
    assert out_mp_wal_dir.startswith("DEGRADED:")
    assert "WAL parent dir data allows group/other write" in out_mp_wal_dir
    corrupt_data.chmod(0o755)

    # Cross-UID sidecar detection on member_profiles.db-wal
    (corrupt_data / "member_profiles.db-wal").write_bytes(b"wal-bytes")
    (corrupt_data / "member_profiles.db-wal").chmod(0o666)
    (corrupt_data / "member_profiles.db").chmod(0o666)
    (corrupt_data / "llm.db").chmod(0o666)
    corrupt_data.chmod(0o755)
    proc_xuid = subprocess.run(
        [
            sys.executable,
            "-c",
            f"import sys; sys.argv=['storage', {str(corrupt_remote)!r}, "
            f"'{os.getuid() + 1}', '{os.getgid()}', '', '']; "
            f"exec(compile({py_body!r}, 'check_bot_storage', 'exec'), {{}})",
        ],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert proc_xuid.returncode == 0, proc_xuid.stderr
    out_xuid = proc_xuid.stdout.strip()
    assert out_xuid.startswith("DEGRADED:")
    assert "cross-UID sidecar data/member_profiles.db-wal" in out_xuid
