from __future__ import annotations

import json
import logging
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier

import pytest

from plugins.tieba_store import TiebaStore, TiebaThread


def _make_threads() -> list[TiebaThread]:
    return [
        TiebaThread(
            tid="100",
            title="第一条",
            thread_url="https://tieba.baidu.com/p/100",
            author_name="楼主 A",
            main_post_text="主楼内容 A",
            cover_image_url="https://example.com/a.jpg",
            image_urls=["https://example.com/a.jpg"],
            fetched_at=1,
        ),
        TiebaThread(
            tid="101",
            title="第二条",
            thread_url="https://tieba.baidu.com/p/101",
            main_post_text="主楼内容 B",
            fetched_at=2,
        ),
        TiebaThread(
            tid="102",
            title="第三条",
            thread_url="https://tieba.baidu.com/p/102",
            main_post_text="主楼内容 C",
            cover_image_url="https://example.com/c.jpg",
            image_urls=["https://example.com/c.jpg"],
            fetched_at=3,
        ),
    ]


def test_record_sync_success_sets_state(tmp_path: Path):
    store = TiebaStore(tmp_path / "pool.db", max_threads=3, recent_sent_limit=3)
    updated = store.record_sync_success("测试", _make_threads(), completed_at=10)
    assert updated == 3
    assert store.count(("测试",)) == 3
    assert store.count() == 3

    state = store.get_forum_state("测试")
    assert state.last_sync_status == "ok"
    assert state.login_required is False


def test_random_thread_prefers_images_and_avoids_recent(tmp_path: Path):
    store = TiebaStore(tmp_path / "pool.db", max_threads=3, recent_sent_limit=3)
    store.record_sync_success("测试", _make_threads(), completed_at=10)
    store.mark_sent("100", "测试")
    store.mark_sent("102", "测试")

    selected = store.choose_random_thread(
        forum_keywords=("测试",), prefer_images=True, avoid_recent=2
    )
    assert selected is not None
    # 100 / 102 are in recent_sent with avoid_recent=2 -> excluded. Only 101 remains.
    assert selected.tid == "101"
    assert selected.forum_keyword == "测试"


def test_multi_source_counts_are_per_forum(tmp_path: Path):
    store = TiebaStore(tmp_path / "pool.db", max_threads=3, recent_sent_limit=3)
    store.record_sync_success("测试", _make_threads(), completed_at=10)
    store.record_sync_success(
        "第二",
        [
            TiebaThread(
                tid="200",
                title="第二池第一条",
                thread_url="https://tieba.baidu.com/p/200",
                forum_keyword="第二",
                main_post_text="第二池内容",
                fetched_at=4,
            )
        ],
        completed_at=12,
    )
    assert store.count(("第二",)) == 1
    assert store.count(("测试",)) == 3


def test_record_sync_failure_sets_login_required(tmp_path: Path):
    store = TiebaStore(tmp_path / "pool.db", max_threads=3, recent_sent_limit=3)
    store.record_sync_success("测试", _make_threads(), completed_at=10)
    store.record_sync_failure("第二", "需要登录", login_required=True, failed_at=20)

    state = store.get_forum_state("第二")
    assert state.last_sync_status == "login_required"
    assert state.login_required is True
    assert store.any_login_required(("第二",)) is True


def test_save_and_load_round_trip(tmp_path: Path):
    pool_path = tmp_path / "pool.db"
    store = TiebaStore(pool_path, recent_sent_limit=3)
    store.record_sync_success("测试", _make_threads(), completed_at=10)
    store.mark_sent("100", "测试")
    store.mark_sent("102", "测试")
    store.record_sync_failure("第二", "需要登录", login_required=True, failed_at=20)
    cached = store.get_forum_state("测试")
    assert cached is not None
    cached.threads["100"].title = "手动修改"
    del cached.threads["101"]
    cached.threads["103"] = TiebaThread("103", "手动添加", "https://tieba.baidu.com/p/103")
    cached.last_sync_status = "manual"
    other = TiebaStore(pool_path)
    other.mark_sent("101", "测试")
    other.record_sync_success(
        "测试", [TiebaThread("104", "并发添加", "https://tieba.baidu.com/p/104")]
    )
    store.save()

    restored = TiebaStore(pool_path, recent_sent_limit=3)
    restored.load()
    state = restored.get_forum_state("测试")
    assert state is not None
    assert set(state.threads) == {"100", "102", "103", "104"}
    assert state.threads["100"].title == "手动修改"
    assert state.last_sync_status == "manual"
    assert restored.get_forum_state("第二").last_error == "需要登录"
    assert list(state.recent_sent_ids) == ["100", "102", "101"]


def test_limits_apply_per_forum_and_mark_sent_persists(tmp_path: Path):
    pool_path = tmp_path / "pool.db"
    store = TiebaStore(pool_path, max_threads=3)
    store.record_sync_success("测试", _make_threads(), completed_at=10)
    store.record_sync_success("第二", _make_threads(), completed_at=10)
    for tid in ("100", "101", "102"):
        store.mark_sent(tid, "测试")
    store.set_recent_sent_limit(2)
    assert list(store.get_forum_state("测试").recent_sent_ids) == ["101", "102"]

    # Adding a fourth thread should evict the oldest (tid=100, earliest fetched_at)
    store.record_sync_success(
        "测试",
        [
            TiebaThread(
                tid="103",
                title="第四条",
                thread_url="https://tieba.baidu.com/p/103",
                main_post_text="主楼内容 D",
                fetched_at=11,
            )
        ],
        completed_at=30,
    )
    store.mark_sent(" 103 ")

    restored = TiebaStore(pool_path)
    assert [thread.tid for thread in restored.list_threads(("测试",))] == ["103", "102", "101"]
    assert restored.count(("第二",)) == 3
    assert "100" in restored.get_forum_state("第二").threads
    assert list(restored.get_forum_state("测试").recent_sent_ids) == ["102", "103"]
    assert not restored.get_forum_state("第二").recent_sent_ids


def test_init_and_reads_do_not_create_pool(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db = tmp_path / "tieba" / "pool.db"

    def unexpected_io(*args, **kwargs):
        pytest.fail("TiebaStore construction accessed the filesystem")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "stat", unexpected_io)
        patch.setattr(Path, "mkdir", unexpected_io)
        patch.setattr(sqlite3, "connect", unexpected_io)
        store = TiebaStore(db)

    assert store.get_forum_state("甲") is None
    assert store.list_forum_keywords() == []
    assert store.count() == 0
    assert store.list_threads() == []
    assert store.any_login_required() is False
    assert store.choose_random_thread() is None
    assert not db.parent.exists()

    store.load()
    assert db.is_file()
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        assert conn.execute("PRAGMA user_version").fetchone() == (1,)


def test_migrates_multi_forum_pool_and_keeps_backup(tmp_path: Path):
    db = tmp_path / "pool.db"
    legacy = tmp_path / "pool.json"
    backup = tmp_path / "pool.json.migrated"
    threads = [thread.to_dict() for thread in _make_threads()]
    legacy_data = {
        "forums": [
            {
                "forum_keyword": " 甲吧 ",
                "last_sync_started_at": 5,
                "last_sync_completed_at": 10,
                "last_sync_status": "login_required",
                "last_error": "需要登录",
                "login_required": True,
                "recent_sent_ids": ["100", "101", " 102 "],
                "threads": [
                    *threads,
                    {**threads[0], "tid": "103", "title": "无效-百度贴吧", "fetched_at": 20},
                ],
            },
            {"forum_keyword": "乙", "threads": [threads[0]]},
        ],
    }
    legacy.write_text(json.dumps(legacy_data, ensure_ascii=False), encoding="utf-8")
    store = TiebaStore(db, max_threads=2, recent_sent_limit=2)
    store.load()

    assert store.list_forum_keywords() == ["乙", "甲"]
    assert [(thread.tid, thread.forum_keyword) for thread in store.list_threads(("甲",))] == [
        ("102", "甲"),
        ("101", "甲"),
    ]
    assert store.count(("乙",)) == 1
    state = store.get_forum_state("甲吧")
    assert state is not None
    assert state.last_sync_started_at == 5
    assert state.last_sync_completed_at == 10
    assert state.last_sync_status == "login_required"
    assert state.last_error == "需要登录"
    assert state.login_required is True
    assert list(state.recent_sent_ids) == ["101", "102"]
    assert not legacy.exists()
    assert json.loads(backup.read_text(encoding="utf-8")) == legacy_data

    store.mark_sent("103", "甲")
    legacy.write_text(json.dumps({"forum_keyword": "丙", "threads": threads}), encoding="utf-8")
    store.load()
    assert store.list_forum_keywords() == ["乙", "甲"]
    assert list(store.get_forum_state("甲").recent_sent_ids) == ["102", "103"]
    assert legacy.is_file()
    assert json.loads(backup.read_text(encoding="utf-8")) == legacy_data


def test_first_write_migrates_single_forum_and_preserves_existing_backup(tmp_path: Path):
    db = tmp_path / "pool.db"
    legacy = tmp_path / "custom.json"
    backup = tmp_path / "custom.json.migrated"
    backup.write_text("earlier backup", encoding="utf-8")
    threads = [thread.to_dict() for thread in _make_threads()]
    legacy.write_text(json.dumps({"forum_keyword": " 甲吧 ", "threads": threads}), encoding="utf-8")

    store = TiebaStore(db, legacy_json_path=legacy)
    store.record_sync_started("乙", started_at=10)

    assert store.count(("甲",)) == 3
    state = store.get_forum_state("乙")
    assert state is not None
    assert state.last_sync_started_at == 10
    assert state.last_sync_status == "running"
    assert not legacy.exists()
    assert backup.read_text(encoding="utf-8") == "earlier backup"
    assert len(list(tmp_path.glob("custom.json.migrated*"))) == 2


@pytest.mark.parametrize(
    "content", [b"{invalid", b"\xff", b'{"forums": null}', rb'{"forum_keyword": "\ud800"}']
)
def test_corrupt_legacy_pool_is_preserved(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, content: bytes
):
    legacy = tmp_path / "pool.json"
    legacy.write_bytes(content)
    store = TiebaStore(tmp_path / "pool.db")

    with caplog.at_level(logging.WARNING, logger="quickquip.tieba.store"):
        store.load()

    assert store.count() == 0
    assert legacy.read_bytes() == content
    assert not (tmp_path / "pool.json.migrated").exists()
    assert any("Could not migrate legacy Tieba pool" in record.message for record in caplog.records)
    store.record_sync_success("甲", _make_threads())
    assert store.count(("甲",)) == 3


def test_instances_observe_each_others_writes(tmp_path: Path):
    db = tmp_path / "pool.db"
    first = TiebaStore(db)
    second = TiebaStore(db)
    first.load()
    second.load()
    first.record_sync_success("甲", _make_threads(), completed_at=10)
    second.record_sync_failure("乙", "需要登录", login_required=True, failed_at=20)

    assert first.list_forum_keywords() == ["乙", "甲"]
    assert first.any_login_required(("乙",))
    assert second.count(("甲",)) == 3
    assert second.choose_random_thread(forum_keywords=("甲",)).forum_keyword == "甲"

    first.mark_sent("100", "甲")
    second.mark_sent("101", "甲")
    first.record_sync_failure("甲", "需要登录", login_required=True, failed_at=21)
    second.set_recent_sent_limit(1)
    second.record_sync_started("甲", started_at=22)
    patch = TiebaThread("100", "新标题", "https://tieba.baidu.com/p/100")
    invalid = TiebaThread("103", "无效-百度贴吧", "https://tieba.baidu.com/p/103")
    second.record_sync_success("甲", [patch, invalid], completed_at=24)

    state = first.get_forum_state("甲")
    assert state is not None
    assert list(state.recent_sent_ids) == ["100", "101"]
    assert state.last_sync_started_at == 22
    assert state.last_sync_completed_at == 24
    assert state.last_sync_status == "ok"
    assert state.last_error == ""
    assert state.login_required is False
    assert "103" not in state.threads
    thread = state.threads["100"]
    original = _make_threads()[0]
    assert thread.title == "新标题"
    assert thread.last_seen_at == thread.fetched_at == 24
    assert (thread.author_name, thread.main_post_text) == (
        original.author_name,
        original.main_post_text,
    )
    assert thread.cover_image_url == original.cover_image_url
    assert thread.image_urls == original.image_urls


def test_concurrent_first_writes_migrate_once_and_merge_sent_ids(tmp_path: Path):
    db = tmp_path / "pool.db"
    legacy = tmp_path / "pool.json"
    threads = [thread.to_dict() for thread in _make_threads()]
    legacy.write_text(
        json.dumps({"forum_keyword": "甲", "threads": threads}),
        encoding="utf-8",
    )
    start = Barrier(2)

    def mark_sent(tid: str) -> None:
        store = TiebaStore(db)
        start.wait(timeout=5)
        store.mark_sent(tid, "甲")

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(mark_sent, "100")
        second = executor.submit(mark_sent, "101")
        first.result(timeout=10)
        second.result(timeout=10)

    state = TiebaStore(db).get_forum_state("甲")
    assert state is not None
    assert set(state.threads) == {"100", "101", "102"}
    assert sorted(state.recent_sent_ids) == ["100", "101"]
    assert [path.name for path in tmp_path.glob("pool.json*")] == ["pool.json.migrated"]


def test_failed_thread_write_rolls_back_sync(tmp_path: Path):
    db = tmp_path / "pool.db"
    store = TiebaStore(db)
    store.record_sync_started("甲", started_at=10)
    with closing(sqlite3.connect(db)) as conn:
        conn.execute(
            """
            CREATE TRIGGER reject_thread BEFORE INSERT ON tieba_threads
            WHEN NEW.tid = '102'
            BEGIN
                SELECT RAISE(ABORT, 'thread rejected');
            END
            """
        )

    with pytest.raises(sqlite3.IntegrityError, match="thread rejected"):
        store.record_sync_success("甲", _make_threads(), completed_at=20)

    state = TiebaStore(db).get_forum_state("甲")
    assert state is not None
    assert state.last_sync_status == "running"
    assert state.last_sync_completed_at == 0
    assert state.threads == {}


def test_store_connect_retries_extended_sqlite_busy_code(tmp_path: Path, monkeypatch):
    from quickquip.common import sqlite_utils

    busy_recovery = sqlite3.SQLITE_BUSY | (1 << 8)  # SQLITE_BUSY_RECOVERY
    real_connect = sqlite3.connect
    attempts = {"count": 0}

    class _FlakyConn:
        def __init__(self, inner):
            self._inner = inner

        def execute(self, sql, *args, **kwargs):
            if "journal_mode=WAL" in sql and attempts["count"] < 2:
                attempts["count"] += 1
                err = sqlite3.OperationalError("database is locked")
                err.sqlite_errorcode = busy_recovery
                raise err
            return self._inner.execute(sql, *args, **kwargs)

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def __enter__(self):
            self._inner.__enter__()
            return self

        def __exit__(self, *args):
            return self._inner.__exit__(*args)

    monkeypatch.setattr(sqlite_utils.time, "sleep", lambda _s: None)
    monkeypatch.setattr(
        "quickquip.tieba.store.sqlite3.connect",
        lambda *a, **kw: _FlakyConn(real_connect(*a, **kw)),
    )
    store = TiebaStore(tmp_path / "pool.db")
    store.load()
    assert attempts["count"] == 2
