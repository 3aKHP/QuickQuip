from __future__ import annotations

import json
import os
import sqlite3
import stat
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

from quickquip.common.config_writes import ConfigurationBusy, check_writable
from quickquip.common.fs_durability import durable_write, ensure_directory, sync_directory
from quickquip.common.persistence import save_json
from quickquip.common.sqlite_utils import (
    SqliteInitRetry,
    configure_connection,
    enable_wal,
)
from quickquip.llm import config_durability


def test_config_durability_reexports_common_helpers():
    assert config_durability.sync_directory is sync_directory
    assert config_durability.durable_write is durable_write
    assert callable(config_durability.ensure_directory)


def test_durable_write_atomic_and_mode(tmp_path: Path):
    target = tmp_path / "nested" / "secret.json"
    durable_write(target, b'{"ok": true}\n', mode=0o600)
    assert target.read_bytes() == b'{"ok": true}\n'
    assert not list(target.parent.glob("*.tmp"))
    if os.name != "nt":
        assert stat.S_IMODE(target.stat().st_mode) == 0o600


def test_durable_write_cleans_temp_on_replace_error(tmp_path: Path):
    target = tmp_path / "data.json"
    ensure_directory(tmp_path)
    with patch("quickquip.common.fs_durability.os.replace", side_effect=OSError("disk full")):
        with pytest.raises(OSError, match="disk full"):
            durable_write(target, b"payload")
    assert not list(tmp_path.glob("*.tmp"))
    assert not target.exists()


def test_save_json_uses_durable_write(tmp_path: Path):
    target = tmp_path / "state.json"
    calls: list[tuple[Path, bytes]] = []

    def _spy(path: Path, content: bytes, *, mode=None):
        calls.append((path, content))
        durable_write(path, content, mode=mode)

    with patch("quickquip.common.persistence.durable_write", side_effect=_spy):
        save_json(target, {"a": 1})
    assert len(calls) == 1
    assert json.loads(target.read_text(encoding="utf-8")) == {"a": 1}


def test_enable_wal_retries_extended_busy_and_locked_codes(tmp_path: Path):
    db_path = tmp_path / "test.db"
    conn = sqlite3.connect(db_path)
    try:
        attempts = {"count": 0}
        real_execute = conn.execute

        class _FakeConn:
            def execute(self, sql, *args):
                if sql == "PRAGMA journal_mode=WAL":
                    attempts["count"] += 1
                    if attempts["count"] == 1:
                        err = sqlite3.OperationalError("database is locked")
                        err.sqlite_errorcode = sqlite3.SQLITE_BUSY | (1 << 8)
                        raise err
                    if attempts["count"] == 2:
                        err = sqlite3.OperationalError("table is locked")
                        err.sqlite_errorcode = sqlite3.SQLITE_LOCKED | (2 << 8)
                        raise err
                return real_execute(sql, *args)

        enable_wal(
            _FakeConn(),
            busy_timeout_ms=5000,
            retry_attempts=5,
            retry_delay=0.0,
            synchronous="NORMAL",
        )
        assert attempts["count"] == 3
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        timeout = conn.execute("PRAGMA busy_timeout").fetchone()[0]
        assert mode.lower() == "wal"
        assert timeout == 5000
    finally:
        conn.close()


def test_enable_wal_rejects_invalid_synchronous(tmp_path: Path):
    conn = sqlite3.connect(tmp_path / "bad.db")
    try:
        with pytest.raises(ValueError, match="Unsupported SQLite synchronous mode"):
            enable_wal(conn, synchronous="BOGUS")
    finally:
        conn.close()


def test_configure_connection_skips_journal_mode(tmp_path: Path):
    conn = sqlite3.connect(tmp_path / "cfg.db")
    try:
        executed: list[str] = []
        real_execute = conn.execute

        class _SpyConn:
            def execute(self, sql, *args):
                executed.append(sql)
                return real_execute(sql, *args)

        configure_connection(_SpyConn(), busy_timeout_ms=4321, synchronous="FULL")
        assert all("journal_mode" not in sql for sql in executed)
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 4321
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 2
    finally:
        conn.close()


def test_sqlite_init_retry_recovers_after_cooldown():
    retry = SqliteInitRetry(cooldown_seconds=60.0)
    calls = 0

    def _flaky():
        nonlocal calls
        calls += 1
        if calls == 1:
            raise sqlite3.OperationalError("transient lock")

    retry.mark_unavailable()
    # Immediately inside cooldown: should not invoke init_fn yet.
    assert retry.maybe_retry(_flaky, label="test") is False
    assert calls == 0

    # After cooldown expires: first retry fails and stays unavailable.
    with patch("quickquip.common.sqlite_utils.time.monotonic", return_value=retry._retry_after + 1):
        assert retry.maybe_retry(_flaky, label="test") is False
        assert calls == 1
        assert retry.unavailable is True

    # Next cooldown expiry: retry succeeds and clears unavailable.
    with patch("quickquip.common.sqlite_utils.time.monotonic", return_value=retry._retry_after + 1):
        assert retry.maybe_retry(_flaky, label="test") is True
        assert calls == 2
        assert retry.unavailable is False


def test_sqlite_init_retry_is_thread_safe():
    retry = SqliteInitRetry(cooldown_seconds=0.0)
    retry.mark_unavailable()
    calls = 0
    lock = threading.Lock()
    barrier = threading.Barrier(6)

    def _init():
        nonlocal calls
        with lock:
            calls += 1

    def _worker():
        barrier.wait()
        retry.maybe_retry(_init, label="concurrent")

    threads = [threading.Thread(target=_worker) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert calls == 1
    assert retry.unavailable is False


@pytest.mark.parametrize(
    "rel_path,content",
    [
        ("qqconf/active.json", "{not-json"),
        ("qqconf/active.json", "[]"),
        ("qqconf/active.json", "{}"),
        ("qqconf/active.json", json.dumps({"workspace": 123})),
        ("config-sync/maintenance.json", "{bad"),
        ("config-sync/maintenance.json", '"str"'),
        ("config-sync/maintenance.json", "{}"),
        ("config-sync/maintenance.json", json.dumps({"token": None})),
    ],
)
def test_check_writable_turns_corrupt_markers_into_configuration_busy(
    tmp_path: Path, rel_path: str, content: str
):
    marker = tmp_path / rel_path
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(content, encoding="utf-8")
    with pytest.raises(ConfigurationBusy):
        check_writable(tmp_path)
