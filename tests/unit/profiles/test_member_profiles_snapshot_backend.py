"""Tests for ProfileSnapshotBackend (?mode=ro, data_version, os.replace st_ino, multithread)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import sqlite3

from quickquip.common.identity_sources import IdentityRepository
from quickquip.profiles.config import GLOBAL_SCOPE_KEY
from quickquip.profiles.permissions import ProfileActor, ProfileStickyLevel
from quickquip.profiles.service import ProfileService
from quickquip.profiles.snapshot_backend import ProfileSnapshotBackend
from quickquip.profiles.store import ProfileStore

_GLOBAL_ADMIN = ProfileActor(user_id="900001", tier=ProfileStickyLevel.GLOBAL_ADMIN)
_GROUP_ADMIN = ProfileActor(user_id="800001", tier=ProfileStickyLevel.GROUP_ADMIN)


def test_observer_init_does_not_open_or_create_db_and_falls_back_to_yaml(tmp_path: Path):
    db_path = tmp_path / "nonexistent" / "member_profiles.db"
    yaml_path = tmp_path / "identities.yaml"
    yaml_path.write_text(
        'people:\n  - canonical_name: YAML回退\n    qq_ids:\n      - "10001"\n',
        encoding="utf-8",
    )

    backend = ProfileSnapshotBackend(db_path)
    assert not db_path.exists()
    assert not db_path.parent.exists()

    repo = IdentityRepository(path=yaml_path, stats_path=tmp_path / "stats.json")
    repo.bind_backend(backend)
    try:
        # DB absent -> backend returns None -> YAML fallback works seamlessly.
        snap = repo.snapshot("100")
        assert snap.name("10001") == "YAML回退"
        assert not db_path.exists()
    finally:
        repo.close()


def test_observer_instant_refresh_scoped_invalidation_and_checkpoint_non_blocking(tmp_path: Path):
    db_path = tmp_path / "member_profiles.db"
    store = ProfileStore(db_path)
    svc = ProfileService(store)
    backend = ProfileSnapshotBackend(db_path)
    repo = IdentityRepository(path=tmp_path / "missing.yaml", stats_path=tmp_path / "stats.json")
    repo.bind_backend(backend)

    try:
        svc.create_member("100", actor=_GROUP_ADMIN, canonical_name="群100成员", qq_ids=["10001"])
        svc.create_member("200", actor=_GROUP_ADMIN, canonical_name="群200成员", qq_ids=["20001"])

        idx100_a = repo.snapshot("100").index
        idx200_a = repo.snapshot("200").index
        assert idx100_a.resolve_user("10001").canonical_name == "群100成员"
        assert idx200_a.resolve_user("20001").canonical_name == "群200成员"

        # Observer connection must stay autocommit (in_transaction=False) & read-only.
        assert backend._conn is not None
        assert backend._conn.in_transaction is False

        # WAL checkpoint(TRUNCATE) must NOT be blocked by the open observer connection.
        with store.read_conn() as chk_conn:
            busy, _log, _ck = chk_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            assert busy == 0

        # Mutate ONLY group 200 -> data_version bumps, group 200 reloads, group 100 cache stays hit!
        m200 = svc.get_member_by_qq("200", "20001")
        assert m200 is not None
        svc.update_member_scalars(
            "200", m200.member_id, actor=_GROUP_ADMIN, canonical_name="群200新名"
        )

        idx100_b = repo.snapshot("100").index
        idx200_b = repo.snapshot("200").index
        assert idx100_b is idx100_a  # unaffected scope stayed cached!
        assert idx200_b is not idx200_a
        assert idx200_b.resolve_user("20001").canonical_name == "群200新名"

        # Mutate global -> invalidates ALL cached scopes immediately!
        svc.create_member(
            GLOBAL_SCOPE_KEY, actor=_GLOBAL_ADMIN, canonical_name="全局新成员", qq_ids=["30001"]
        )
        idx100_c = repo.snapshot("100").index
        assert idx100_c is not idx100_b
        assert idx100_c.resolve_user("30001").canonical_name == "全局新成员"
        # Private scope reads global only (never leaks group 100 member)
        priv_idx = repo.snapshot("private:10001").index
        assert priv_idx.resolve_user("30001").canonical_name == "全局新成员"
        assert priv_idx.resolve_user("10001").is_registered is False
    finally:
        repo.close()
        assert backend._conn is None


def test_observer_detects_os_replace_inode_swap(tmp_path: Path):
    db_path = tmp_path / "member_profiles.db"
    store1 = ProfileStore(db_path)
    ProfileService(store1).create_member(
        GLOBAL_SCOPE_KEY, actor=_GLOBAL_ADMIN, canonical_name="旧库成员", qq_ids=["10001"]
    )

    backend = ProfileSnapshotBackend(db_path)
    try:
        idx_before = backend.load_scope_index("100")
        assert idx_before is not None
        assert idx_before.resolve_user("10001").canonical_name == "旧库成员"

        # Build a brand new DB at a different path (distinct st_ino) and atomically os.replace!
        replacement_path = tmp_path / "replacement.db"
        store2 = ProfileStore(replacement_path)
        ProfileService(store2).create_member(
            GLOBAL_SCOPE_KEY, actor=_GLOBAL_ADMIN, canonical_name="替换后新成员", qq_ids=["10001"]
        )
        # Checkpoint replacement DB so its standalone file carries all rows before swap.
        conn2 = sqlite3.connect(str(replacement_path))
        conn2.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn2.close()

        os.replace(replacement_path, db_path)
        for suffix in ("-wal", "-shm"):
            sidecar = Path(f"{db_path}{suffix}")
            if sidecar.exists():
                sidecar.unlink()

        idx_after = backend.load_scope_index("100")
        assert idx_after is not None
        assert idx_after.resolve_user("10001").canonical_name == "替换后新成员"
    finally:
        backend.close()


def test_observer_multithreaded_concurrent_reads_and_writes(tmp_path: Path):
    """Stress check_same_thread=False + self._lock under concurrent reader/writer threads."""
    db_path = tmp_path / "member_profiles.db"
    store = ProfileStore(db_path)
    svc = ProfileService(store)
    m = svc.create_member("100", actor=_GROUP_ADMIN, canonical_name="初始名", qq_ids=["10001"])

    backend = ProfileSnapshotBackend(db_path)
    errors: list[Exception] = []

    def _writer(step: int) -> None:
        try:
            svc.update_member_scalars(
                "100", m.member_id, actor=_GROUP_ADMIN, canonical_name=f"并发名{step}"
            )
        except Exception as exc:
            errors.append(exc)

    def _reader(_i: int) -> str:
        idx = backend.load_scope_index("100")
        assert idx is not None
        return idx.resolve_user("10001").canonical_name

    try:
        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = []
            for i in range(20):
                futures.append(pool.submit(_writer, i))
                futures.append(pool.submit(_reader, i))
                futures.append(pool.submit(_reader, i + 100))
            for fut in futures:
                fut.result(timeout=10.0)
        assert not errors
        final_idx = backend.load_scope_index("100")
        assert final_idx is not None
        assert final_idx.resolve_user("10001").canonical_name.startswith("并发名")
    finally:
        backend.close()
