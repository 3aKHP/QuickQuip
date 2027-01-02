"""PR 1 tests for ChatArchive Auto-Dream queries, readonly head, and HistoryQuery min_row_id."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from quickquip.chat.archive import ChatArchive, read_group_head_readonly
from quickquip.chat.history_query import HistoryQueryService, HistorySession, QueryStatus

G1 = "10001"
G2 = "10002"
BASE_TS = 1_750_000_000.0


def test_archive_index_list_group_ids_head_and_latest_ts(tmp_path: Path):
    db_path = tmp_path / "chat_archive.db"
    archive = ChatArchive(db_path)

    # Verify idx_archive_group_id exists
    conn = sqlite3.connect(str(db_path))
    try:
        indexes = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='archive_messages'"
            ).fetchall()
        }
    finally:
        conn.close()
    assert "idx_archive_group_id" in indexes

    # Empty archive queries
    assert archive.list_group_ids() == []
    assert archive.max_row_id_for_group(G1) == 0
    assert archive.group_latest_ts(G1) is None
    uuid0, head0 = archive.read_group_head(G1)
    assert uuid0 == archive.archive_uuid and len(uuid0) == 32
    assert head0 == 0

    archive.record(G1, "Alice", "hello 1", ts=BASE_TS + 10, user_id="20001", message_id="m1")
    archive.record(G2, "Bob", "other group", ts=BASE_TS + 20, user_id="20002", message_id="m2")
    archive.record(G1, "Alice", "hello 2", ts=BASE_TS + 30, user_id="20001", message_id="m3")

    assert archive.list_group_ids() == [G1, G2]
    assert archive.max_row_id_for_group(G1) == 3
    assert archive.max_row_id_for_group(G2) == 2
    assert archive.group_latest_ts(G1) == BASE_TS + 30
    assert archive.group_latest_ts(G2) == BASE_TS + 20
    assert archive.read_group_head(G1) == (uuid0, 3)
    assert archive.read_group_head(G2) == (uuid0, 2)


def test_archive_incremental_window_count_range_and_fetch_by_ids(tmp_path: Path):
    archive = ChatArchive(tmp_path / "chat_archive.db")
    for idx in range(1, 9):
        archive.record(
            G1,
            f"User{idx}",
            f"message {idx}",
            ts=BASE_TS + idx * 10,
            user_id=str(20000 + idx),
            message_id=f"m{idx}",
        )
    # Interleave another group row and recall m6
    archive.record(G2, "Other", "noise", ts=BASE_TS + 99, user_id="30001", message_id="m9")
    archive.record_recall(G1, "m6")

    # Tail-anchored window excluding recalled: latest 3 non-recalled after row 1 -> [5, 7, 8] in ASC
    window = archive.fetch_incremental_window(G1, 1, limit=3, include_recalled=False)
    assert [row["row_id"] for row in window] == [5, 7, 8]
    assert [row["text"] for row in window] == ["message 5", "message 7", "message 8"]
    assert all(row["recalled"] is False for row in window)

    # With max_row_id snapshot upper bound
    bounded = archive.fetch_incremental_window(
        G1, 1, limit=3, include_recalled=False, max_row_id=7
    )
    assert [row["row_id"] for row in bounded] == [4, 5, 7]

    # Including recalled
    with_recalled = archive.fetch_incremental_window(G1, 5, limit=5, include_recalled=True)
    assert [row["row_id"] for row in with_recalled] == [6, 7, 8]
    assert with_recalled[0]["recalled"] is True

    # count_rows_in_id_range: pure covering index (does NOT exclude recalled)
    assert archive.count_rows_in_id_range(G1, 1, 8) == 6  # rows 2,3,4,5,6,7
    assert archive.count_rows_in_id_range(G1, 5, 6) == 0
    assert archive.count_rows_in_id_range(G1, 7, 3) == 0

    # fetch_rows_by_ids enforces group isolation and include_recalled flag
    fetched = archive.fetch_rows_by_ids(G1, [2, 6, 9, 8], include_recalled=False)
    assert [row["row_id"] for row in fetched] == [2, 8]
    fetched_all = archive.fetch_rows_by_ids(G1, [2, 6, 9, 8], include_recalled=True)
    assert [row["row_id"] for row in fetched_all] == [2, 6, 8]
    assert fetched_all[1]["recalled"] is True


def test_read_group_head_readonly_missing_file_creates_nothing(tmp_path: Path):
    missing_dir = tmp_path / "nonexistent_subdir"
    missing_db = missing_dir / "chat_archive.db"

    assert read_group_head_readonly(missing_db, G1) == ("", 0)
    assert not missing_dir.exists()
    assert not missing_db.exists()
    assert not (missing_dir / "chat_archive.db-wal").exists()
    assert not (missing_dir / "chat_archive.db-shm").exists()

    # Invalid / private scope returns ("", 0)
    assert read_group_head_readonly(missing_db, "private:10001") == ("", 0)

    # Valid archive returns exact (archive_uuid, max_id)
    valid_db = tmp_path / "valid.db"
    archive = ChatArchive(valid_db)
    archive.record(G1, "Alice", "hello", ts=BASE_TS + 1, user_id="20001", message_id="m1")
    archive.record(G1, "Bob", "world", ts=BASE_TS + 2, user_id="20002", message_id="m2")
    assert read_group_head_readonly(valid_db, G1) == (archive.archive_uuid, 2)
    assert read_group_head_readonly(valid_db, G2) == (archive.archive_uuid, 0)

    # Corrupted file returns ("", 0) without raising
    bad_db = tmp_path / "corrupt.db"
    bad_db.write_bytes(b"not a sqlite file")
    assert read_group_head_readonly(bad_db, G1) == ("", 0)


def test_read_archive_uuid_and_decode_ref_detect_disk_replacement(tmp_path: Path):
    db_path = tmp_path / "chat_archive.db"
    archive = ChatArchive(db_path)
    archive.record(G1, "Alice", "before replace", ts=BASE_TS + 1, user_id="20001", message_id="m1")
    old_uuid = archive.archive_uuid
    svc = HistoryQueryService(archive)
    old_ref = svc.encode_ref(1)
    assert svc.decode_ref(old_ref) == 1

    # Simulate hot-replacement of chat_archive.db on disk by another process
    replacement_path = tmp_path / "replacement.db"
    replacement = ChatArchive(replacement_path)
    replacement.record(G1, "Bob", "new db", ts=BASE_TS + 100, user_id="20002", message_id="m1")
    new_uuid = replacement.archive_uuid
    assert new_uuid != old_uuid
    replacement_path.replace(db_path)
    for suffix in ("-wal", "-shm"):
        p = Path(f"{db_path}{suffix}")
        if p.exists():
            p.unlink()

    # Same ChatArchive instance detects the new on-disk UUID and refreshes cache
    assert svc.decode_ref(old_ref) is None
    assert archive.read_archive_uuid() == new_uuid
    assert archive.archive_uuid == new_uuid
    assert archive.read_group_head(G1) == (new_uuid, 1)
    assert svc.decode_ref(svc.encode_ref(1)) == 1


def test_history_query_service_min_row_id_enforced_across_all_methods(tmp_path: Path):
    archive = ChatArchive(tmp_path / "chat_archive.db")
    for idx in range(1, 9):
        archive.record(
            G1,
            "Alice",
            f"topic keyword row {idx}",
            ts=BASE_TS + idx * 10,
            user_id="20001",
            message_id=f"m{idx}",
        )

    svc = HistoryQueryService(archive)
    session = HistorySession()

    # 1. search + search_continue with min_row_id=4 (only rows 5..8 allowed)
    s1 = svc.search(
        G1,
        session,
        terms=["topic"],
        start_ts=BASE_TS,
        end_ts=BASE_TS + 1000,
        max_hits=2,
        min_row_id=4,
    )
    assert s1.status == QueryStatus.OK
    assert [m.row_id for m in s1.hits] == [8, 7]
    assert s1.cursor_token is not None

    s2 = svc.search_continue(G1, session, cursor_token=s1.cursor_token)
    assert s2.status == QueryStatus.OK
    assert [m.row_id for m in s2.hits] == [6, 5]
    if s2.cursor_token is not None:
        s3 = svc.search_continue(G1, session, cursor_token=s2.cursor_token)
        assert s3.hits == []

    # 2. read_range + read_continue with min_row_id=4
    r1 = svc.read_range(
        G1,
        session,
        start_ts=BASE_TS,
        end_ts=BASE_TS + 1000,
        max_messages=2,
        min_row_id=4,
    )
    assert r1.status == QueryStatus.OK
    assert [m.row_id for m in r1.messages] == [5, 6]
    assert r1.newer_cursor is not None

    r2 = svc.read_continue(G1, session, cursor_token=r1.newer_cursor)
    assert [m.row_id for m in r2.messages] == [7, 8]

    # Mid-session caller-raised min_row_id=7 on read_continue overrides lower cursor floor
    r2_raised = svc.read_continue(G1, session, cursor_token=r1.newer_cursor, min_row_id=7)
    assert [m.row_id for m in r2_raised.messages] == [8]

    # 3. read_anchor rejects anchor <= min_row_id and clamps older side > min_row_id
    blocked = svc.read_anchor(
        G1, session, ref=svc.encode_ref(4), direction="around", radius=3, min_row_id=4
    )
    assert blocked.status == QueryStatus.INVALID_REQUEST
    assert blocked.detail == "anchor_unavailable"

    around = svc.read_anchor(
        G1, session, ref=svc.encode_ref(6), direction="around", radius=5, min_row_id=4
    )
    assert around.status == QueryStatus.OK
    assert [m.row_id for m in around.messages] == [5, 6, 7, 8]
    assert around.older_cursor is None


def test_is_recalled_readonly_and_list_group_ids_readonly_zero_create(tmp_path):
    from quickquip.chat.archive import is_recalled_readonly, list_group_ids_readonly

    missing = tmp_path / "does_not_exist.db"
    assert is_recalled_readonly(missing, G1, "m1") is False
    assert list_group_ids_readonly(missing) == []
    assert not missing.exists()

    db = tmp_path / "archive.db"
    archive = ChatArchive(db)
    archive.record(G1, "Alice", "hello", ts=BASE_TS, user_id="10001", message_id="m1")
    archive.record(G1, "Alice", "recalled", ts=BASE_TS + 1, user_id="10001", message_id="m2")
    archive.record_recall(G1, "m2")

    assert list_group_ids_readonly(db) == [G1]
    assert is_recalled_readonly(db, G1, "m1") is False
    assert is_recalled_readonly(db, G1, "m2") is True
    assert is_recalled_readonly(db, G1, "") is False
    assert is_recalled_readonly(db, "private:10001", "m2") is False


def test_count_valid_messages_by_users_respects_watermark_recall_and_group(tmp_path: Path):
    archive = ChatArchive(tmp_path / "chat_archive.db")
    assert archive.count_valid_messages_by_users(G1, []) == {}

    # Seed messages across two users & two groups
    archive.record(G1, "NewA", "before clear", ts=BASE_TS + 1, user_id="20001", message_id="m1")
    archive.record(G1, "NewA", "valid 1", ts=BASE_TS + 2, user_id="20001", message_id="m2")
    archive.record(G1, "NewA", "recalled", ts=BASE_TS + 3, user_id="20001", message_id="m3")
    archive.record(G1, "NewA", "valid 2", ts=BASE_TS + 4, user_id="20001", message_id="m4")
    archive.record(G1, "NewB", "valid b", ts=BASE_TS + 5, user_id="20002", message_id="m5")
    archive.record(G2, "NewA", "other group", ts=BASE_TS + 6, user_id="20001", message_id="m6")
    archive.record_recall(G1, "m3")

    counts_all = archive.count_valid_messages_by_users(G1, ["20001", "20002", "20003"])
    assert counts_all == {"20001": 3, "20002": 1, "20003": 0}

    counts_after = archive.count_valid_messages_by_users(
        G1, ["20001", "20002", "20003"], after_row_id=1
    )
    assert counts_after == {"20001": 2, "20002": 1, "20003": 0}
