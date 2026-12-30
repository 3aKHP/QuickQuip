"""ChatArchive：忠实归档、去重与窗口读取（1.15.2 A 线）。"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest

from quickquip.chat.archive import ChatArchive, RecordResult


def _ts(minutes: float) -> float:
    return datetime(2026, 9, 9, 6, 0, tzinfo=timezone.utc).timestamp() + minutes * 60


def test_record_and_read_window_round_trip(tmp_path: Path):
    archive = ChatArchive(tmp_path / "a.db")
    archive.record("10001", "张三", "第一条", ts=_ts(0), user_id="1", message_id="m1")
    archive.record("10001", "李四", "第二条", ts=_ts(1), user_id="2", message_id="m2", image_urls=["https://img/1.png"])
    archive.record("10002", "王五", "别群", ts=_ts(2), user_id="3", message_id="m3")

    window = archive.read_window("10001", _ts(-1), _ts(10))
    assert [m["text"] for m in window] == ["第一条", "第二条"]
    assert window[0]["user_id"] == "1"
    assert window[1]["image_count"] == 1
    # 窗口边界 [start, end)
    assert archive.read_window("10001", _ts(0.5), _ts(10))[-1]["text"] == "第二条"
    assert archive.read_window("10001", _ts(1), _ts(10))[0]["text"] == "第二条"


def test_dedupe_by_message_id(tmp_path: Path):
    archive = ChatArchive(tmp_path / "a.db")
    assert archive.record("10001", "n", "内容", ts=_ts(0), message_id="m1") is True
    assert archive.record("10001", "n", "内容", ts=_ts(0), message_id="m1") is False
    assert len(archive.read_all("10001")) == 1


def test_startup_adds_speaker_index_to_existing_archive(tmp_path: Path):
    path = tmp_path / "a.db"
    archive = ChatArchive(path)
    archive.record("10001", "张三", "已存档", ts=_ts(0), user_id="1")
    with sqlite3.connect(path) as conn:
        conn.execute("DROP INDEX IF EXISTS idx_archive_group_user_ts")

    reopened = ChatArchive(path)
    with sqlite3.connect(path) as conn:
        columns = conn.execute("PRAGMA index_info(idx_archive_group_user_ts)").fetchall()
    assert [column[2] for column in columns] == ["group_id", "user_id", "ts"]
    assert [row["text"] for row in reopened.read_all("10001")] == ["已存档"]


def test_dedupe_by_content_hash_without_message_id(tmp_path: Path):
    # 回灌等无 message_id 来源：同 group|ts|sender|text 视为同一条。
    archive = ChatArchive(tmp_path / "a.db")
    assert archive.record("10001", "n", "重复内容", ts=_ts(0)) is True
    assert archive.record("10001", "n", "重复内容", ts=_ts(0)) is False
    # ts 不同则不是同一条
    assert archive.record("10001", "n", "重复内容", ts=_ts(1)) is True
    assert len(archive.read_all("10001")) == 2


def test_blank_text_skipped_and_bad_group_rejected(tmp_path: Path):
    archive = ChatArchive(tmp_path / "a.db")
    archive.record("10001", "n", "   ")
    assert archive.read_all("10001") == []
    with pytest.raises(ValueError):
        archive.record("not-a-number", "n", "hello")


def test_image_urls_and_stats(tmp_path: Path):
    archive = ChatArchive(tmp_path / "a.db")
    archive.record("10001", "n", "带图", ts=_ts(0), message_id="m1", image_urls=["u1", "u2"])
    stats = archive.stats()
    assert stats["available"] is True
    assert stats["messages"] == 1
    assert stats["groups"] == 1


def test_dedupe_same_ts_same_text_without_message_id(tmp_path: Path):
    """Bot Review 建议：ts 与 text 完全相同的无 ID 写入仍应去重（回灌双源）。"""
    archive = ChatArchive(tmp_path / "a.db")
    assert archive.record("10001", "n", "刷屏", ts=_ts(0)) is True
    assert archive.record("10001", "n", "刷屏", ts=_ts(0)) is False
    # 同秒同文但出现序号不同（occurrence）是不同消息，保留
    assert archive.record("10001", "n", "刷屏", ts=_ts(0), occurrence=1) is True
    assert len(archive.read_all("10001")) == 2


def test_read_window_excludes_bot_rows(tmp_path: Path):
    """exclude_user_ids 供统计口径消费侧剔除 bot 行；不传则保全量。"""
    archive = ChatArchive(tmp_path / "a.db")
    base = 1_700_000_000.0
    archive.record("10001", "张三", "用户消息", ts=base, user_id="1001")
    archive.record("10001", "QuickQuip", "bot 消息", ts=base + 1, user_id="9999")
    archive.record("10001", "路人", "无归因消息", ts=base + 2)

    full = archive.read_window("10001", base, base + 10)
    assert [m["text"] for m in full] == ["用户消息", "bot 消息", "无归因消息"]

    filtered = archive.read_window(
        "10001", base, base + 10, exclude_user_ids={"9999"}
    )
    assert [m["text"] for m in filtered] == ["用户消息", "无归因消息"]

    # user_id 为空/None 的行（回灌历史形态）不受过滤影响
    assert archive.read_all("10001", exclude_user_ids={"9999"}) == filtered

    # 空集合不改变行为
    assert archive.read_window("10001", base, base + 10, exclude_user_ids=set()) == full


def test_record_result_distinguishes_insert_backfill_and_duplicate(tmp_path: Path):
    archive = ChatArchive(tmp_path / "a.db")
    kwargs = {"group_id": "10001", "sender_name": "n", "text": "内容", "ts": _ts(0)}

    assert archive.record_result(**kwargs) is RecordResult.INSERTED
    assert archive.record_result(**kwargs, user_id="1") is RecordResult.BACKFILLED
    assert archive.record_result(**kwargs, user_id="1") is RecordResult.DUPLICATE
    assert archive.record(**kwargs) is False


def test_unavailable_archive_retries_with_monotonic_clock(tmp_path: Path, monkeypatch):
    import sqlite3
    from unittest.mock import patch

    import quickquip.chat.archive as archive_module

    clock = [1.0]
    monkeypatch.setattr(archive_module, "monotonic", lambda: clock[0])
    with patch.object(
        ChatArchive, "_connect", side_effect=sqlite3.OperationalError("database is locked")
    ):
        archive = ChatArchive(tmp_path / "a.db")
        assert archive.record_result(
            "10001", "n", "暂时不可用", message_id="m1"
        ) is RecordResult.FAILED
    # The first failed retry starts the cooldown; the hot path remains fail-soft.
    assert archive.record("10001", "n", "冷却中", message_id="m2") is False
    clock[0] = 62.0
    assert archive.record("10001", "n", "恢复后的消息", message_id="m3") is True
    assert [row["message_id"] for row in archive.read_all("10001")] == ["m3"]


def test_record_result_reports_connection_failure(tmp_path: Path):
    import sqlite3
    from unittest.mock import patch

    archive = ChatArchive(tmp_path / "a.db")
    with patch.object(
        archive, "_connect", side_effect=sqlite3.OperationalError("database is locked")
    ):
        assert archive.record_result("10001", "n", "未写入", message_id="m1") is RecordResult.FAILED
    assert archive.read_all("10001") == []


def test_list_groups_counts_distinct_asia_shanghai_dates(tmp_path: Path):
    archive = ChatArchive(tmp_path / "a.db")
    before_midnight = datetime(2026, 9, 9, 15, 59, tzinfo=timezone.utc).timestamp()
    after_midnight = datetime(2026, 9, 9, 16, 1, tzinfo=timezone.utc).timestamp()
    archive.record("10001", "n", "第一条", ts=before_midnight, message_id="m1")
    archive.record("10001", "n", "同日第二条", ts=before_midnight + 30, message_id="m2")
    archive.record("10001", "n", "次日", ts=after_midnight, message_id="m3")

    assert archive.list_groups()[0]["days"] == 2


def test_readonly_write_failures_exposed_while_reads_still_succeed(tmp_path: Path, monkeypatch):
    """WAL cross-UID readonly: reads succeed while writes fail must report degradation."""
    from unittest.mock import patch
    import quickquip.chat.archive as archive_module
    from quickquip.chat.archive import read_archive_status_file

    clock = [100.0]
    monkeypatch.setattr(archive_module, "monotonic", lambda: clock[0])

    db_path = tmp_path / "chat_archive.db"
    status_path = tmp_path / "chat_archive_status.json"
    archive = ChatArchive(db_path, status_path=status_path)
    res = archive.record_result("10001", "张三", "正常消息", message_id="m1")
    assert res is RecordResult.INSERTED

    initial = archive.stats()
    assert initial["available"] is True
    assert initial["write_degraded"] is False
    assert initial["write_failures"] == 0
    assert initial["consecutive_write_failures"] == 0
    assert initial["last_write_ok_at"] is not None

    real_connect = archive._connect

    def _readonly_connect():
        conn = real_connect()
        conn.execute("PRAGMA query_only = ON")
        return conn

    with patch.object(archive, "_connect", side_effect=_readonly_connect):
        r1 = archive.record_result("10001", "张三", "漏写1", message_id="m2")
        assert r1 is RecordResult.FAILED
        # First transition to degraded flushes immediately.
        first_persisted = read_archive_status_file(status_path)
        assert first_persisted is not None
        assert first_persisted["write_degraded"] is True
        assert first_persisted["write_failures"] == 1

        # Advance past failure debounce window so subsequent failures flush updated counters.
        clock[0] += 10.0
        r2 = archive.record_result("10001", "张三", "漏写2", message_id="m3")
        assert r2 is RecordResult.FAILED
        clock[0] += 10.0
        assert archive.record_recall("10001", "m1") is False

        # Reads still work, yet stats() must explicitly report write_degraded.
        degraded = archive.stats()
        assert degraded["available"] is True
        assert degraded["messages"] == 1
        assert degraded["write_degraded"] is True
        assert degraded["write_failures"] == 2
        assert degraded["recall_write_failures"] == 1
        assert degraded["consecutive_write_failures"] == 3
        assert "readonly" in (degraded["last_write_error"] or "").lower()
        assert degraded["last_write_error_at"] is not None

    # Cross-process status file persisted updated counts after debounce interval.
    persisted = read_archive_status_file(status_path)
    assert persisted is not None
    assert persisted["write_degraded"] is True
    assert persisted["write_failures"] == 2
    assert persisted["recall_write_failures"] == 1
    assert persisted["consecutive_write_failures"] == 3

    # Secondary reader (e.g. web-admin) initializing on status_path must NOT clobber it.
    _reader_archive = ChatArchive(db_path, status_path=status_path)
    still_degraded = read_archive_status_file(status_path)
    assert still_degraded is not None and still_degraded["write_degraded"] is True

    # Once writes recover, consecutive failures reset and status file updates to healthy.
    rec = archive.record_result("10001", "张三", "恢复后", message_id="m4")
    assert rec is RecordResult.INSERTED
    recovered = archive.stats()
    assert recovered["available"] is True
    assert recovered["write_degraded"] is False
    assert recovered["consecutive_write_failures"] == 0
    assert recovered["write_failures"] == 2
    persisted_ok = read_archive_status_file(status_path)
    assert persisted_ok is not None
    assert persisted_ok["write_degraded"] is False
    assert persisted_ok["consecutive_write_failures"] == 0

    # Init failure on corrupted DB must immediately flush write_degraded status
    # without waiting for subsequent messages, AND default status_path=None (Web Admin)
    # must NEVER overwrite an existing Bot status file.
    corrupt_db = tmp_path / "corrupt_archive.db"
    corrupt_db.write_bytes(b"not a valid sqlite file")
    corrupt_status = tmp_path / "corrupt_status.json"
    bot_archive = ChatArchive(corrupt_db)
    assert bot_archive._unavailable is True
    assert not corrupt_status.exists()
    bot_archive.enable_status_reporting(corrupt_status)
    persisted_init_fail = read_archive_status_file(corrupt_status)
    assert persisted_init_fail is not None
    assert persisted_init_fail["write_degraded"] is True
    assert persisted_init_fail["last_write_error"]
    # Subsecond precision must be present in updated_at (Astra R6 S4)
    assert "." in (persisted_init_fail["updated_at"] or "")
    # Secondary process (Web Admin) constructing ChatArchive(corrupt_db) without
    # enable_status_reporting() must not clobber Bot's persisted status file, AND once the
    # DB recovers, Web Admin stats() must retry init and return available=True without
    # touching the Bot's status file (Astra R7 S2).
    orig_raw = corrupt_status.read_text(encoding="utf-8")
    web_archive = ChatArchive(corrupt_db)
    assert web_archive._unavailable is True
    assert corrupt_status.read_text(encoding="utf-8") == orig_raw
    corrupt_db.unlink()
    healthy_bot = ChatArchive(corrupt_db, status_path=corrupt_status)
    assert healthy_bot.record_result("10001", "张三", "恢复消息", message_id="m-rec") is (
        RecordResult.INSERTED
    )
    bot_recovered_raw = corrupt_status.read_text(encoding="utf-8")
    clock[0] += 120.0
    web_stats = web_archive.stats()
    assert web_stats["available"] is True
    assert web_stats["write_degraded"] is False
    assert web_stats["messages"] == 1
    assert corrupt_status.read_text(encoding="utf-8") == bot_recovered_raw


def test_status_file_write_oserror_is_fail_soft(tmp_path: Path, monkeypatch):
    import quickquip.chat.archive as archive_module

    archive = ChatArchive(tmp_path / "a.db", status_path=tmp_path / "status.json")

    def boom(*args, **kwargs):
        raise OSError("read-only filesystem")

    monkeypatch.setattr(archive_module, "durable_write", boom)
    res = archive.record_result("10001", "张三", "仍可写入主库", message_id="m1")
    assert res is RecordResult.INSERTED
    assert archive.stats()["messages"] == 1
