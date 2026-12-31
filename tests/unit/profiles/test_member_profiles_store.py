"""Member profiles DDL, CRUD, merge/tombstones, optimistic locks, and linearized notify_recall."""

from __future__ import annotations

import ast
from pathlib import Path
import sqlite3
import threading

import pytest

from quickquip.profiles.config import GLOBAL_SCOPE_KEY, MemberProfilesConfig
from quickquip.profiles.models import (
    ProfileConflictError,
    ProfileRecallBlockedError,
)
from quickquip.profiles.permissions import ProfileActor, ProfileStickyLevel
from quickquip.profiles.service import ProfileService
from quickquip.profiles.store import ProfileStore, SCHEMA_VERSION

_GLOBAL_ADMIN = ProfileActor(
    user_id="900001",
    tier=ProfileStickyLevel.GLOBAL_ADMIN,
    writer="admin",
    source_kind="manual",
)
_GROUP_ADMIN = ProfileActor(
    user_id="800001",
    tier=ProfileStickyLevel.GROUP_ADMIN,
    writer="command",
    source_kind="manual",
)
_ARCHIVIST_ADMIN = ProfileActor(
    user_id="800001",
    tier=ProfileStickyLevel.GROUP_ADMIN,
    writer="archivist",
    source_kind="chat_evidence",
)


def test_profiles_package_strict_dependency_dag():
    """profiles/ must not import llm/chat/adapters/app; common/ must not import profiles/."""
    repo_root = Path(__file__).resolve().parents[3]
    profiles_dir = repo_root / "src" / "quickquip" / "profiles"
    forbidden_prefixes = (
        "quickquip.llm",
        "quickquip.chat",
        "quickquip.adapters",
        "quickquip.app",
    )
    for py_file in sorted(profiles_dir.glob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith(forbidden_prefixes), (
                        f"{py_file.name} must not import {alias.name}"
                    )
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith(forbidden_prefixes), (
                    f"{py_file.name} must not import {node.module}"
                )

    id_sources = repo_root / "src" / "quickquip" / "common" / "identity_sources.py"
    tree = ast.parse(id_sources.read_text(encoding="utf-8"), filename=str(id_sources))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("quickquip.profiles")
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith("quickquip.profiles")


def test_ddl_tables_indexes_wal_and_user_version(tmp_path: Path):
    db_path = tmp_path / "member_profiles.db"
    store = ProfileStore(db_path)

    with store.read_conn() as conn:
        journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        user_version = conn.execute("PRAGMA user_version").fetchone()[0]
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        indexes = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            ).fetchall()
        }

    assert str(journal_mode).lower() == "wal"
    assert int(user_version) == SCHEMA_VERSION
    assert {
        "profile_meta",
        "scope_revisions",
        "member_profile_group_flags",
        "legacy_import_ledger",
        "members",
        "member_scope_overrides",
        "member_qq_bindings",
        "member_aliases",
        "member_facts",
    }.issubset(tables)
    assert {
        "idx_members_scope_status",
        "idx_members_bio_recall",
        "idx_overrides_bio_recall",
        "uq_qq_active_per_scope",
        "uq_qq_primary_per_member_scope",
        "uq_fact_key_active",
        "idx_facts_recall",
    }.issubset(indexes)

    # DB-level CHECK forbids '*' in member_aliases even on raw SQL insert.
    m = ProfileService(store).create_member(
        GLOBAL_SCOPE_KEY, actor=_GLOBAL_ADMIN, canonical_name="张三", qq_ids=["10001"]
    )
    with pytest.raises(sqlite3.IntegrityError):
        with store.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO member_aliases(
                    member_id, scope_key, alias, alias_norm, status, sticky_level,
                    writer, source_kind, created_at, updated_at
                )
                VALUES (?, 'global', '三*', '三*', 'active', 0, 'admin', 'manual', 1.0, 1.0)
                """,
                (m.member_id,),
            )


def test_global_to_group_merge_tombstones_primary_order_and_zero_qq_hiding(tmp_path: Path):
    store = ProfileStore(tmp_path / "member_profiles.db")
    svc = ProfileService(store)

    # Global member with 2 QQs (primary = 99999, secondary = 11111) + aliases + global fact
    gm = svc.create_member(
        GLOBAL_SCOPE_KEY,
        actor=_GLOBAL_ADMIN,
        canonical_name="张三",
        bio="全局简介",
        qq_ids=["99999", "11111"],
        aliases=["三哥", "老三"],
    )
    gfact = svc.upsert_fact(
        GLOBAL_SCOPE_KEY,
        gm.member_id,
        actor=_GLOBAL_ADMIN,
        content="喜欢喝美式",
        category="preference",
        fact_key="coffee",
    )
    # Also create a genuine 0-QQ global member (must remain visible in runtime!)
    zero_qq = svc.create_member(
        GLOBAL_SCOPE_KEY,
        actor=_GLOBAL_ADMIN,
        canonical_name="传说中的老王",
        qq_ids=[],
        aliases=["老王"],
    )

    # In group 100: override bio to explicit empty "", promote secondary QQ 11111 to group primary,
    # tombstone alias "老三", add group alias "群三哥", override fact.
    svc.update_member_scalars(
        "100", gm.member_id, actor=_GROUP_ADMIN, bio="", expected_version=gm.version
    )
    svc.set_primary_qq("100", gm.member_id, "11111", actor=_GROUP_ADMIN)
    svc.remove_alias("100", gm.member_id, "老三", actor=_GROUP_ADMIN)
    svc.add_alias("100", gm.member_id, "群三哥", actor=_GROUP_ADMIN)
    svc.upsert_fact(
        "100",
        gm.member_id,
        actor=_GROUP_ADMIN,
        fact_id=gfact.id,
        content="本群改喝拿铁",
        category="preference",
        fact_key="coffee",
    )

    eff = svc.get_member("100", gm.member_id)
    assert eff is not None
    assert eff.canonical_name == "张三"  # inherited
    assert eff.bio == ""  # explicit clear, not inherited!
    assert eff.qq_ids == ("11111", "99999")  # group primary > global primary
    assert set(eff.aliases) == {"三哥", "群三哥"}
    assert [f.content for f in eff.facts] == ["本群改喝拿铁"]
    assert {"bio", "qq_ids", "aliases", "facts"}.issubset(eff.overridden_fields)

    # Global remains untouched.
    g_after = svc.get_member(GLOBAL_SCOPE_KEY, gm.member_id)
    assert g_after is not None
    assert g_after.bio == "全局简介"
    assert g_after.qq_ids == ("99999", "11111")
    assert [f.content for f in g_after.facts] == ["喜欢喝美式"]

    # Genuine 0-QQ member is visible in group runtime list.
    runtime_members = svc.list_members("100", include_hidden=False)
    assert any(m.member_id == zero_qq.member_id for m in runtime_members)

    # Now tombstone BOTH QQs of gm in group 200 -> hidden_by_zero_qq in runtime, explicit in admin!
    svc.remove_qq_binding("200", gm.member_id, "99999", actor=_GROUP_ADMIN)
    svc.remove_qq_binding("200", gm.member_id, "11111", actor=_GROUP_ADMIN)
    assert all(m.member_id != gm.member_id for m in svc.list_members("200", include_hidden=False))
    admin_view = svc.get_member("200", gm.member_id, include_hidden=True)
    assert admin_view is not None
    assert admin_view.hidden_by_zero_qq is True
    assert admin_view.is_override_deleted is False
    assert admin_view.qq_ids == ()

    # Member-level tombstone (is_deleted=1) in group 300
    svc.delete_member("300", gm.member_id, actor=_GROUP_ADMIN)
    assert all(m.member_id != gm.member_id for m in svc.list_members("300", include_hidden=False))
    tomb = svc.get_member("300", gm.member_id, include_hidden=True)
    assert tomb is not None
    assert tomb.is_override_deleted is True

    # Reset group override restores global inheritance completely.
    restored = svc.reset_group_override("300", gm.member_id, actor=_GROUP_ADMIN)
    assert restored.is_override_deleted is False
    assert restored.bio == "全局简介"
    assert restored.qq_ids == ("99999", "11111")


def test_integer_optimistic_locks_and_granular_split(tmp_path: Path):
    store = ProfileStore(tmp_path / "member_profiles.db")
    svc = ProfileService(store)

    m = svc.create_member(
        "100", actor=_GROUP_ADMIN, canonical_name="李四", bio="初始", qq_ids=["20001"]
    )
    assert m.version == 1

    # Adding an alias or fact does NOT bump scalar members.version (granular split locks!).
    svc.add_alias("100", m.member_id, "四哥", actor=_GROUP_ADMIN)
    fact = svc.upsert_fact("100", m.member_id, actor=_GROUP_ADMIN, content="爱打游戏")
    assert fact.version == 1

    # Scalar update with expected_version=1 still succeeds!
    m2 = svc.update_member_scalars(
        "100", m.member_id, actor=_GROUP_ADMIN, bio="新简介", expected_version=1
    )
    assert m2.version == 2

    # Stale scalar version raises ProfileConflictError.
    with pytest.raises(ProfileConflictError) as exc_info:
        svc.update_member_scalars(
            "100", m.member_id, actor=_GROUP_ADMIN, bio="冲突", expected_version=1
        )
    assert exc_info.value.expected_version == 1
    assert exc_info.value.actual_version == 2

    # Fact-level independent optimistic lock.
    f2 = svc.upsert_fact(
        "100",
        m.member_id,
        actor=_GROUP_ADMIN,
        fact_id=fact.id,
        expected_version=1,
        content="爱打主机游戏",
    )
    assert f2.version == 2
    with pytest.raises(ProfileConflictError):
        svc.upsert_fact(
            "100",
            m.member_id,
            actor=_GROUP_ADMIN,
            fact_id=fact.id,
            expected_version=1,
            content="旧版本写入",
        )


def test_linearized_notify_recall_partial_indexes_zero_wal_on_miss_and_bio_revert(tmp_path: Path):
    db_path = tmp_path / "member_profiles.db"
    store = ProfileStore(db_path)

    recalled: set[tuple[str, str]] = set()

    class _RecallChecker:
        def is_recalled(self, scope_key: str, message_id: str) -> bool:
            return (scope_key, message_id) in recalled

    svc = ProfileService(store, recall_checker=_RecallChecker())

    # 1. Global member with global bio + group member with initial bio
    gm = svc.create_member(
        GLOBAL_SCOPE_KEY,
        actor=_GLOBAL_ADMIN,
        canonical_name="阿强",
        bio="全局旧简介",
        qq_ids=["30001"],
    )
    lm = svc.create_member(
        "500", actor=_GROUP_ADMIN, canonical_name="阿珍", bio="本群旧简介", qq_ids=["30002"]
    )

    # Dialogue-written bio override on global member + dialogue-written bio on group member
    svc.update_member_scalars(
        "500",
        gm.member_id,
        actor=_ARCHIVIST_ADMIN,
        bio="聊天听来的简介",
        bio_source_message_id="msg_bio_1",
    )
    svc.update_member_scalars(
        "500",
        lm.member_id,
        actor=_ARCHIVIST_ADMIN,
        bio="群友刚说的简介",
        bio_source_message_id="msg_bio_2",
    )
    # Single-source archivist fact + multi-source archivist fact
    single_fact = svc.upsert_fact(
        "500",
        lm.member_id,
        actor=_ARCHIVIST_ADMIN,
        content="刚买了新键盘",
        source_message_id="msg_fact_single",
        evidence_refs=["msg_fact_single"],
    )
    multi_fact = svc.upsert_fact(
        "500",
        lm.member_id,
        actor=_ARCHIVIST_ADMIN,
        content="经常熬夜写代码",
        source_message_id="msg_multi_1",
        evidence_refs=["msg_multi_1", "msg_multi_2"],
    )

    # Verify recall queries use the 3 partial indexes via EXPLAIN QUERY PLAN (with bound params)
    with store.read_conn() as conn:
        p1 = " ".join(
            str(r[3])
            for r in conn.execute(
                "EXPLAIN QUERY PLAN SELECT * FROM member_facts "
                "WHERE scope_key = ? AND source_message_id = ? AND source_message_id != ''",
                ("500", "x"),
            ).fetchall()
        )
        p2 = " ".join(
            str(r[3])
            for r in conn.execute(
                "EXPLAIN QUERY PLAN SELECT * FROM members "
                "WHERE owner_scope = ? AND bio_source_message_id = ? "
                "AND bio_source_message_id != ''",
                ("500", "x"),
            ).fetchall()
        )
        p3 = " ".join(
            str(r[3])
            for r in conn.execute(
                "EXPLAIN QUERY PLAN SELECT * FROM member_scope_overrides "
                "WHERE scope_key = ? AND bio_source_message_id = ? "
                "AND bio_source_message_id != ''",
                ("500", "x"),
            ).fetchall()
        )
    assert "idx_facts_recall" in p1
    assert "idx_members_bio_recall" in p2
    assert "idx_overrides_bio_recall" in p3

    # 2. Miss path: ROLLBACK immediately -> revision and data_version MUST NOT increment!
    rev_before = store.get_scope_revision("500")
    observer_conn = sqlite3.connect(
        f"{db_path.resolve().as_uri()}?mode=ro", uri=True, isolation_level=None
    )
    try:
        dv_before = observer_conn.execute("PRAGMA data_version").fetchone()[0]
        miss = svc.notify_recall("500", "non_existent_msg")
        dv_after = observer_conn.execute("PRAGMA data_version").fetchone()[0]
    finally:
        observer_conn.close()
    assert miss.hit is False
    assert store.get_scope_revision("500") == rev_before
    assert dv_after == dv_before

    # 3. Single-source fact recall -> marked stale (invisible in runtime reads!)
    r_single = svc.notify_recall("500", "msg_fact_single")
    assert r_single.hit is True
    assert r_single.affected_facts == 1
    assert store.get_fact_record(single_fact.id).status == "stale"
    assert all(f.id != single_fact.id for f in svc.get_member("500", lm.member_id).facts)

    # 4. Multi-source fact recall: first ref removed -> still active; second ref removed -> stale!
    r_m1 = svc.notify_recall("500", "msg_multi_1")
    assert r_m1.affected_facts == 1
    f_mid = store.get_fact_record(multi_fact.id)
    assert f_mid.status == "active"
    assert f_mid.source_message_id == "msg_multi_2"
    assert f_mid.evidence_refs == ("msg_multi_2",)

    r_m2 = svc.notify_recall("500", "msg_multi_2")
    assert r_m2.affected_facts == 1
    assert store.get_fact_record(multi_fact.id).status == "stale"

    # 5. Bio lossless revert via bio_prev_value (group override reverts to NULL -> inherits global!)
    r_bio1 = svc.notify_recall("500", "msg_bio_1")
    assert r_bio1.reverted_bios == 1
    assert svc.get_member("500", gm.member_id).bio == "全局旧简介"

    r_bio2 = svc.notify_recall("500", "msg_bio_2")
    assert r_bio2.reverted_bios == 1
    assert svc.get_member("500", lm.member_id).bio == "本群旧简介"

    # 6. Pre-commit recall check inside BEGIN IMMEDIATE blocks write cleanly!
    recalled.add(("500", "msg_recalled_now"))
    with pytest.raises(ProfileRecallBlockedError):
        svc.upsert_fact(
            "500",
            lm.member_id,
            actor=_ARCHIVIST_ADMIN,
            content="不该落库的事实",
            source_message_id="msg_recalled_now",
            evidence_refs=["msg_recalled_now"],
        )

    # 7. Serialization race: an in-flight writer holding BEGIN IMMEDIATE commits a fact,
    # and concurrent notify_recall blocks on BEGIN IMMEDIATE until commit, then invalidates it!
    entered_tx = threading.Event()
    release_tx = threading.Event()

    def _writer():
        with store.write_tx() as conn:
            entered_tx.set()
            release_tx.wait(timeout=5.0)
            ProfileStore.upsert_fact_tx(
                conn,
                member_id=lm.member_id,
                scope_key="500",
                content="竞态写入事实",
                source_message_id="msg_race_99",
                evidence_refs=["msg_race_99"],
                writer="archivist",
                source_kind="chat_evidence",
            )
            ProfileStore.bump_scope_revision(conn, "500")

    recall_result_box: list = []

    def _recaller():
        entered_tx.wait(timeout=5.0)
        recall_result_box.append(svc.notify_recall("500", "msg_race_99"))

    t_w = threading.Thread(target=_writer)
    t_r = threading.Thread(target=_recaller)
    t_w.start()
    t_r.start()
    entered_tx.wait(timeout=5.0)
    release_tx.set()
    t_w.join(timeout=5.0)
    t_r.join(timeout=5.0)

    assert len(recall_result_box) == 1
    assert recall_result_box[0].affected_facts == 1
    assert all(f.content != "竞态写入事实" for f in svc.get_member("500", lm.member_id).facts)


def test_group_flags_tri_state_and_private_isolation(tmp_path: Path):
    store = ProfileStore(tmp_path / "member_profiles.db")
    svc = ProfileService(store)
    cfg = MemberProfilesConfig(enabled=True, archivist_write_enabled=True, self_bio_enabled=True)

    # Default inherits config
    f0 = svc.resolve_effective_flags("100", cfg)
    assert f0.enabled is True
    assert f0.archivist_write_enabled is True

    # Disable write only
    svc.set_group_flags("100", archivist_write_enabled=False)
    f1 = svc.resolve_effective_flags("100", cfg)
    assert f1.enabled is True
    assert f1.archivist_write_enabled is False

    # Reset back to NULL (inherit)
    svc.set_group_flags("100", archivist_write_enabled=None)
    assert svc.get_group_flags("100").archivist_write_enabled is None
    assert svc.resolve_effective_flags("100", cfg).archivist_write_enabled is True

    # Private scope never allows writes
    priv = svc.resolve_effective_flags("private:10001", cfg)
    assert priv.archivist_write_enabled is False
    assert priv.self_bio_enabled is False
