"""PR 1 tests for Auto-Dream LLMStore tables, tombstones, watermarks, recall cleanup, and wiring."""

from __future__ import annotations

import logging
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from quickquip.adapters.nonebot import recall_handler, web_admin_actions
from quickquip.app.identities import IdentityRepository
from quickquip.app.web.action_queue import WebAdminAction, WebAdminActionQueue
from quickquip.app.web.routes import memory as memory_routes
from quickquip.chat.archive import ChatArchive
from quickquip.common.admins import ActorRole
from quickquip.common.record_content import legacy
from quickquip.llm.service import LLMService
from quickquip.llm.service_parts.memory_tools import MemoryTools
from quickquip.llm.store import LLMStore, MemoryConflict
from quickquip.llm.store_parts.auto_dream import normalize_tombstone_text, tombstone_sha256
from quickquip.llm.tools import ToolExecutionContext

G1 = "10001"
G2 = "10002"
PRIV = "private:100001"
U1 = "100001"
U2 = "100002"
ADMIN_U = "888001"


def _make_store(tmp_path: Path) -> LLMStore:
    ident_path = tmp_path / "identities.yaml"
    ident_path.write_text("people: []\n", encoding="utf-8")
    repo = IdentityRepository(ident_path, tmp_path / "stats.json")
    return LLMStore(tmp_path / "llm.db", identity_repository=repo)


def _make_memory_tools(store: LLMStore) -> MemoryTools:
    return MemoryTools(
        store,
        settings=lambda gid, chat_type: SimpleNamespace(memory_enabled=True),
        capacity=lambda: 1000,
        enabled=lambda op, ctx: True,
    )


def _ctx(
    *,
    group_id: str = G1,
    user_id: str = U1,
    sender_role: str = "MEMBER",
    message_id: str = "msg_1",
    chat_type: str = "group",
) -> ToolExecutionContext:
    return ToolExecutionContext(
        group_id=group_id,
        user_id=user_id,
        sender_name="TestUser",
        provider_id="test_provider",
        model="test_model",
        chat_type=chat_type,
        chat_scope=group_id if chat_type == "group" else f"private:{group_id}",
        sender_role=sender_role,
        message_id=message_id,
    )


# ── 1. Recall cleanup for memories (single/multi-source, edge cases, protected) ──


@pytest.mark.asyncio
async def test_recall_memories_single_and_multi_source_and_edge_cases(tmp_path: Path):
    store = _make_store(tmp_path)

    # Single-source auto_dream memory with @mention -> deleted on recall, NO tombstone, refs cleaned
    body = legacy("[CQ:at,qq=100001,name=小王] 喜欢周六联机")
    single_id = store.add_memory(
        G1,
        "",
        content_parts=body,
        writer="auto_dream",
        source="dream",
        source_role="MEMBER",
        origin_role="MEMBER",
        source_message_id="msg_1",
        evidence_refs=["msg_1"],
    )

    # Prefix-overlapping message IDs must NOT be false-matched
    overlap_id = store.add_memory(
        G1,
        "前缀重叠记忆",
        writer="model",
        source="model",
        source_message_id="msg_10",
        evidence_refs=["msg_10", "msg_100"],
    )

    # Special characters (quotes, backslash, SQL LIKE wildcards) & non-ASCII message IDs
    special_mid = 'm"1%2_\\3'
    non_ascii_mid = "消息_撤回_①"
    multi_id = store.add_memory(
        G1,
        "多源特殊字符记忆",
        writer="auto_dream",
        source="dream",
        source_message_id=special_mid,
        evidence_refs=[special_mid, non_ascii_mid],
    )

    # Protected writers (web / command / legacy) must remain immune
    web_id = store.add_memory(
        G1,
        "Web 记忆",
        writer="web",
        source_message_id="msg_1",
        evidence_refs=["msg_1"],
    )
    cmd_id = store.add_memory(
        G1,
        "Command 记忆",
        writer="command",
        source_message_id="msg_1",
        evidence_refs=["msg_1"],
    )
    legacy_id = store.add_memory(
        G1,
        "Legacy 记忆",
        writer="legacy",
        source_message_id="msg_1",
        evidence_refs=["msg_1"],
    )
    # Private scope must remain immune
    priv_id = store.add_memory(
        PRIV,
        "私聊记忆",
        writer="model",
        source_message_id="msg_1",
        evidence_refs=["msg_1"],
    )

    # Miss returns 0/0 cleanly
    assert store.recall_memories_by_message_id(G1, "nonexistent_mid") == {
        "deleted": 0,
        "updated": 0,
    }
    assert store.recall_memories_by_message_id(PRIV, "msg_1") == {
        "deleted": 0,
        "updated": 0,
    }

    # Recall msg_1: deletes single_id ONLY, leaves overlap/protected/private intact, 0 tombstones
    res1 = store.recall_memories_by_message_id(G1, "msg_1")
    assert res1 == {"deleted": 1, "updated": 0}
    with pytest.raises(ValueError, match="记忆不存在"):
        store.read_memory(G1, single_id)
    assert store.list_active_tombstones(G1) == []
    # Trigger cleared memories_member_refs
    with store._connect() as conn:
        refs_left = conn.execute(
            "SELECT * FROM memories_member_refs WHERE record_id = ?", (single_id,)
        ).fetchall()
    assert refs_left == []
    assert store.read_memory(G1, overlap_id)["content"] == "前缀重叠记忆"
    assert store.read_memory(G1, web_id)["content"] == "Web 记忆"
    assert store.read_memory(G1, cmd_id)["content"] == "Command 记忆"
    assert store.read_memory(G1, legacy_id)["content"] == "Legacy 记忆"
    assert store.read_memory(PRIV, priv_id)["content"] == "私聊记忆"

    # Recall non-ASCII ref from multi-source -> updates row, bumps version, preserves special_mid
    res2 = store.recall_memories_by_message_id(G1, non_ascii_mid)
    assert res2 == {"deleted": 0, "updated": 1}
    multi_after = store.read_memory(G1, multi_id)
    assert multi_after["version"] == 2
    assert multi_after["source_message_id"] == special_mid
    assert multi_after["evidence_refs"] == [special_mid]

    # Recall remaining special-char ref -> deletes row with 0 tombstones
    res3 = store.recall_memories_by_message_id(G1, special_mid)
    assert res3 == {"deleted": 1, "updated": 0}
    with pytest.raises(ValueError, match="记忆不存在"):
        store.read_memory(G1, multi_id)
    assert store.list_active_tombstones(G1) == []


@pytest.mark.asyncio
async def test_memory_tools_preserves_source_message_id_and_allows_member_on_auto_dream(
    tmp_path: Path,
):
    store = _make_store(tmp_path)
    tools = _make_memory_tools(store)

    # 1. Create via MemoryTools.write with message_id="m_init"
    await tools.write({"content": "成员写的笔记"}, _ctx(message_id="m_init"))
    item = store.list_memories(G1)[0]
    assert item["source_message_id"] == "m_init"
    assert item["evidence_refs"] == ["m_init"]

    # 2. Update via MemoryTools.write with EMPTY context.message_id -> source_message_id backfilled!
    await tools.write(
        {"id": item["id"], "version": item["version"], "content": "补充后的笔记"},
        _ctx(message_id=""),
    )
    updated = store.read_memory(G1, item["id"])
    assert updated["source_message_id"] == "m_init"
    assert updated["evidence_refs"] == ["m_init"]

    # 3. Recall m_init still matches idx_memories_recall and deletes it!
    assert store.recall_memories_by_message_id(G1, "m_init") == {"deleted": 1, "updated": 0}

    # 4. G5 fix: MEMBER can manage own memory compacted by auto_dream (owner_user_id preserved)
    dream_id = store.add_memory(
        G1,
        "被整理过的成员笔记",
        writer="auto_dream",
        source="dream",
        source_role="MEMBER",
        origin_role="MEMBER",
        owner_user_id=U1,
    )
    await tools.write(
        {"id": dream_id, "version": 1, "content": "成员再次修订"},
        _ctx(user_id=U1, sender_role="MEMBER", message_id="m_edit"),
    )
    assert store.read_memory(G1, dream_id)["content"] == "成员再次修订"

    # Another MEMBER still cannot edit it
    with pytest.raises(ValueError, match="无权"):
        await tools.write(
            {"id": dream_id, "version": 2, "content": "别人乱改"},
            _ctx(user_id=U2, sender_role="MEMBER", message_id="m_bad"),
        )


# ── 2. Tombstone normalization, 90d TTL, clear boundaries & private isolation ──


@pytest.mark.asyncio
async def test_tombstones_normalization_ttl_and_clear_boundaries(tmp_path: Path):
    store = _make_store(tmp_path)
    tools = _make_memory_tools(store)

    # NFKC + whitespace folding + casefold equivalence
    assert normalize_tombstone_text("  ＦＯＯ\t\nbar  ") == "foo bar"
    assert tombstone_sha256("  ＦＯＯ\nbar ") == tombstone_sha256("foo BAR")

    # MemoryTools.delete writes tombstone with deleted_by="model"
    mem_id = store.add_memory(
        G1,
        "周六下午三点打游戏",
        writer="model",
        source_role="MEMBER",
        origin_role="MEMBER",
        owner_user_id=U1,
    )
    await tools.delete({"id": mem_id, "version": 1}, _ctx(user_id=U1, sender_role="MEMBER"))
    tombstones = store.list_active_tombstones(G1)
    assert len(tombstones) == 1
    assert tombstones[0]["deleted_by"] == "model"
    assert tombstones[0]["expires_at"] - tombstones[0]["created_at"] == pytest.approx(
        90 * 86400.0, abs=1.0
    )
    assert store.has_active_tombstone(G1, "  周六下午三点打游戏  ") is True

    # Main conversation MemoryTools.write MUST NOT clear existing tombstones (even for GLOBAL_ADMIN)
    await tools.write(
        {"content": "周六下午三点打游戏"},
        _ctx(user_id=ADMIN_U, sender_role="GLOBAL_ADMIN", message_id="m_readd"),
    )
    assert store.has_active_tombstone(G1, "周六下午三点打游戏") is True

    # Explicit clear_tombstone=True (used by /remember & Web POST) clears matching tombstone
    store.add_memory(G1, "  周六下午三点打游戏\n", writer="command", clear_tombstone=True)
    assert store.has_active_tombstone(G1, "周六下午三点打游戏") is False

    # Private scope deletions NEVER write tombstones
    priv_id = store.add_memory(PRIV, "私聊秘密", writer="model")
    store.delete_memory(PRIV, priv_id, version=1, deleted_by="model")
    assert store.list_active_tombstones(PRIV) == []

    # 90-day expiry & purge_expired_tombstones
    m2 = store.add_memory(G1, "即将过期条", writer="command")
    store.delete_memory(G1, m2, version=1, deleted_by="command", tombstone_ttl_days=7)
    now_future = time.time() + 8 * 86400.0
    assert store.has_active_tombstone(G1, "即将过期条", now=now_future) is False
    assert store.list_active_tombstones(G1, now=now_future) == []
    assert store.purge_expired_tombstones(now=now_future) == 1


# ── 3. sync_archive_uuid 5 branches ──


def test_sync_archive_uuid_five_branches(tmp_path: Path, caplog):
    store = _make_store(tmp_path)

    # Branch 1: current_uuid == "" -> skips without writing state
    assert store.sync_archive_uuid(G1, "", 50) is None
    assert store.get_auto_dream_state(G1) is None

    # Branch 2: missing row (cold start) -> INSERT(current_uuid, 0, 0)
    st1 = store.sync_archive_uuid(G1, "uuid_a", 120, now=1000.0)
    assert st1 is not None
    assert st1["archive_uuid"] == "uuid_a"
    assert st1["last_archive_id"] == 0
    assert st1["cleared_before_archive_id"] == 0

    # Branch 3: matching uuid -> read-only fast path (zero write lock, updated_at unchanged)
    st2 = store.sync_archive_uuid(G1, "uuid_a", 999, now=2000.0)
    assert st2 is not None
    assert st2["updated_at"] == 1000.0

    # Branch 4a & 4b: unbound row (archive_uuid == "")
    store.update_auto_dream_state(
        G2, archive_uuid="", last_archive_id=40, cleared_before_archive_id=20, now=1000.0
    )
    # 4a: in-bounds preserves both watermarks
    st_in = store.sync_archive_uuid(G2, "uuid_a", 100, now=1100.0)
    assert st_in["archive_uuid"] == "uuid_a"
    assert st_in["last_archive_id"] == 40
    assert st_in["cleared_before_archive_id"] == 20

    # 4b: out-of-bounds clamps to current_max_row_id and logs WARNING
    store.update_auto_dream_state(
        "10003", archive_uuid="", last_archive_id=500, cleared_before_archive_id=300, now=1000.0
    )
    with caplog.at_level(logging.WARNING):
        st_clamped = store.sync_archive_uuid("10003", "uuid_a", 80, now=1200.0)
    assert st_clamped["archive_uuid"] == "uuid_a"
    assert st_clamped["last_archive_id"] == 80
    assert st_clamped["cleared_before_archive_id"] == 80
    assert any("clamped" in rec.message for rec in caplog.records)

    # Branch 5a: drift with cleared_before_archive_id == 0 -> last=max_id, cleared stays 0
    store.update_auto_dream_state(
        G1, last_archive_id=200, cleared_before_archive_id=0, now=1500.0
    )
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        st_drift_no_clear = store.sync_archive_uuid(G1, "uuid_b", 55, now=1600.0)
    assert st_drift_no_clear["archive_uuid"] == "uuid_b"
    assert st_drift_no_clear["last_archive_id"] == 55
    assert st_drift_no_clear["cleared_before_archive_id"] == 0
    assert any("drift" in rec.message for rec in caplog.records)

    # Branch 5b: drift with cleared_before_archive_id > 0:
    # - replaced by DB with old backup rows -> cleared aligned to max_id (prevents resurrection)
    # - replaced by empty DB (max_id == 0) -> cleared aligned to 0 (prevents deadlock)
    store.update_auto_dream_state(
        G2, archive_uuid="uuid_a", last_archive_id=100, cleared_before_archive_id=90, now=1500.0
    )
    st_drift_backup = store.sync_archive_uuid(G2, "uuid_c", 77, now=1700.0)
    assert st_drift_backup["archive_uuid"] == "uuid_c"
    assert st_drift_backup["last_archive_id"] == 77
    assert st_drift_backup["cleared_before_archive_id"] == 77

    st_drift_empty = store.sync_archive_uuid(G2, "uuid_d", 0, now=1800.0)
    assert st_drift_empty["archive_uuid"] == "uuid_d"
    assert st_drift_empty["last_archive_id"] == 0
    assert st_drift_empty["cleared_before_archive_id"] == 0


# ── 4. /forget_all (partial skip) + private:* isolation + service wiring ──


def test_clear_memories_partial_skip_watermark_and_service_wiring(tmp_path: Path):
    store = _make_store(tmp_path)
    archive = ChatArchive(tmp_path / "chat_archive.db")
    archive.record(G1, "Alice", "hi 1", ts=1_750_000_001.0, user_id=U1, message_id="m1")
    archive.record(G1, "Bob", "hi 2", ts=1_750_000_002.0, user_id=U2, message_id="m2")

    # Seed one MEMBER memory and one Web (GLOBAL_ADMIN) memory
    store.add_memory(G1, "普通记忆", writer="model", source_role="MEMBER", origin_role="MEMBER")
    store.add_memory(
        G1, "超管保护记忆", writer="web", source_role="GLOBAL_ADMIN", origin_role="GLOBAL_ADMIN"
    )

    cancelled_scopes: list[str] = []
    svc = LLMService.__new__(LLMService)
    svc.store = store
    svc.config = SimpleNamespace(runtime=SimpleNamespace(memory_max_items_per_group=1000))
    svc.subagent_runner = SimpleNamespace(
        cancel_for_scope=lambda scope: cancelled_scopes.append(scope) or 1
    )
    svc.group_history_service = SimpleNamespace(archive=archive)

    # GROUP_ADMIN /forget_all -> deletes 1, skips 1, STILL cancels subagent & advances watermark
    deleted, skipped = svc.clear_memories(
        G1,
        chat_type="group",
        actor_user_id="666001",
        actor_role=ActorRole.GROUP_ADMIN,
        return_skipped=True,
    )
    assert (deleted, skipped) == (1, 1)
    assert cancelled_scopes == [G1]
    st = store.get_auto_dream_state(G1)
    assert st is not None
    assert st["archive_uuid"] == archive.archive_uuid
    assert st["cleared_before_archive_id"] == 2
    assert st["last_archive_id"] == 2

    # Private scope clear_memories MUST NOT cancel subagent or create auto_dream_state
    store.add_memory(PRIV, "私聊条目", writer="command")
    priv_deleted = svc.clear_memories(U1, chat_type="private")
    assert priv_deleted == 1
    assert cancelled_scopes == [G1]
    assert store.get_auto_dream_state(PRIV) is None

    # /remember clears matching tombstone in group scope
    m_forget = svc.remember_memory(G1, "需要忘记的梗", chat_type="group")
    assert m_forget > 0
    assert svc.forget_memories(G1, "忘记的梗", chat_type="group") == 1
    assert store.has_active_tombstone(G1, "需要忘记的梗") is True
    svc.remember_memory(G1, "  需要忘记的梗 ", chat_type="group")
    assert store.has_active_tombstone(G1, "需要忘记的梗") is False


# ── 5. Run/Mutation ledger, crash recovery, and revert_memory_mutation ──


def test_run_ledger_crash_recovery_and_revert_memory_mutation(tmp_path: Path):
    store = _make_store(tmp_path)

    # Group flags CRUD
    assert store.get_auto_dream_group_flag(G1) is None
    store.set_auto_dream_group_flag(G1, True)
    assert store.get_auto_dream_group_flag(G1) is True
    assert store.list_auto_dream_group_flags() == {G1: True}
    assert store.delete_auto_dream_group_flag(G1) is True
    assert store.get_auto_dream_group_flag(G1) is None

    # Crash recovery marks orphaned runs failed & applied=0 dry_run=0 mutations indeterminate
    store.create_auto_dream_run(
        run_id="dr_old_boot",
        group_id=G1,
        trigger_kind="scheduled",
        boot_id="boot_1",
        started_at=1000.0,
    )
    mut_applied = store.create_auto_dream_mutation(
        run_id="dr_old_boot",
        seq=1,
        group_id=G1,
        target_domain="memory",
        action="create",
        target_id="1",
        applied=True,
        created_at=1001.0,
    )
    mut_intent = store.create_auto_dream_mutation(
        run_id="dr_old_boot",
        seq=2,
        group_id=G1,
        target_domain="member_fact",
        action="create",
        target_id="pending",
        applied=False,
        dry_run=False,
        created_at=1002.0,
    )
    store.create_auto_dream_run(
        run_id="dr_curr_boot",
        group_id=G2,
        trigger_kind="manual",
        boot_id="boot_2",
        started_at=1005.0,
    )

    rec = store.recover_unfinished_runs("boot_2", now=2000.0)
    assert rec == {"recovered_runs": 1, "indeterminate_mutations": 1}
    old_run = store.get_auto_dream_run("dr_old_boot")
    assert old_run["status"] == "failed"
    assert old_run["error_code"] == "interrupted_by_restart"
    assert store.get_auto_dream_run("dr_curr_boot")["status"] == "running"

    muts = {m["id"]: m for m in store.list_auto_dream_mutations("dr_old_boot")}
    assert muts[mut_applied]["revert_status"] == "none"
    assert muts[mut_intent]["revert_status"] == "failed"
    assert muts[mut_intent]["revert_detail"] == "indeterminate_before_commit_ack"

    # purge_expired_runs cascades auto_dream_mutations via foreign_keys=ON
    purged = store.purge_expired_runs(retention_days=1, now=2000.0 + 2 * 86400.0)
    assert purged == 1
    assert store.list_auto_dream_mutations("dr_old_boot") == []

    # revert_memory_mutation: create / update / delete (bypasses capacity & tombstones)
    mem_id = store.add_memory(
        G1,
        "自动整理新建",
        writer="auto_dream",
        source="dream",
        source_message_id="m1",
        evidence_refs=["m1"],
    )
    # Version conflict rejected
    with pytest.raises(MemoryConflict):
        store.revert_memory_mutation(G1, action="create", memory_id=mem_id, expected_version=99)

    # Revert update
    before_snap = store.read_memory(G1, mem_id)
    store.update_memory(
        G1,
        mem_id,
        version=1,
        content="更新后内容",
        provenance={"writer": "auto_dream", "source_message_id": "m2"},
    )
    upd_res = store.revert_memory_mutation(
        G1,
        action="update",
        memory_id=mem_id,
        expected_version=2,
        before_snapshot=before_snap,
    )
    assert upd_res == {"action": "restored", "id": mem_id, "version": 3}
    assert store.read_memory(G1, mem_id)["content"] == "自动整理新建"

    # Revert create -> deletes without tombstone
    cre_res = store.revert_memory_mutation(
        G1, action="create", memory_id=mem_id, expected_version=3
    )
    assert cre_res == {"action": "deleted", "id": mem_id}
    assert store.list_active_tombstones(G1) == []

    # Revert delete -> recreates even when tombstone exists, preserving original ID or remapping
    body = legacy("[CQ:at,qq=100001,name=小王] 原条目")
    del_target = store.add_memory(
        G1, "", content_parts=body, writer="model", source_message_id="m9"
    )
    snap = store.read_memory(G1, del_target)
    store.delete_memory(G1, del_target, version=1, deleted_by="web")
    assert store.has_active_tombstone(G1, snap["content"]) is True

    rec_res = store.revert_memory_mutation(
        G1, action="delete", memory_id=del_target, expected_version=1, before_snapshot=snap
    )
    assert rec_res == {"action": "recreated", "id": del_target, "version": 2, "remapped": False}
    restored = store.read_memory(G1, del_target)
    assert restored["content"] == snap["content"]
    # If original id is already occupied, allocates a new id and marks remapped=True
    rec_remap = store.revert_memory_mutation(
        G1, action="delete", memory_id=del_target, expected_version=1, before_snapshot=snap
    )
    assert rec_remap["remapped"] is True
    assert rec_remap["id"] != del_target


# ── 6. Web routes + non-coalesced auto_dream_cancel_scope + web_admin_actions + recall_handler ──


def test_web_memory_routes_tombstone_watermark_and_non_coalesced_cancel(
    tmp_path: Path, monkeypatch
):
    db_path = tmp_path / "llm.db"
    archive_path = tmp_path / "chat_archive.db"
    queue = WebAdminActionQueue(tmp_path / "actions.db")

    archive = ChatArchive(archive_path)
    archive.record(G1, "Alice", "hello", ts=1_750_000_001.0, user_id=U1, message_id="m1")
    archive.record(G2, "Bob", "world", ts=1_750_000_002.0, user_id=U2, message_id="m2")

    ident_path = tmp_path / "identities.yaml"
    ident_path.write_text("people: []\n", encoding="utf-8")

    monkeypatch.setattr(memory_routes, "_capacity", lambda: 1000)
    monkeypatch.setattr(memory_routes, "_DB", db_path)
    monkeypatch.setattr(memory_routes, "_CHAT_ARCHIVE_DB_PATH", archive_path)
    monkeypatch.setattr(memory_routes, "action_queue", queue)
    monkeypatch.setattr(
        memory_routes, "web_identities", IdentityRepository(ident_path, tmp_path / "stats.json")
    )
    monkeypatch.setattr(memory_routes.audit_logger, "log", lambda *a, **k: None)

    app = FastAPI()
    app.include_router(memory_routes.router, prefix="/api")

    with TestClient(app) as client:
        # POST -> DELETE single -> writes tombstone (deleted_by="web") -> POST again clears it
        c1 = client.post(f"/api/memory/{G1}", json={"content": "群内公共约定"})
        assert c1.status_code == 201
        mid = c1.json()["id"]
        assert client.delete(f"/api/memory/{G1}/{mid}?version=1").status_code == 200
        store = LLMStore(db_path)
        tombstones = store.list_active_tombstones(G1)
        assert len(tombstones) == 1 and tombstones[0]["deleted_by"] == "web"

        c2 = client.post(f"/api/memory/{G1}", json={"content": "群内公共约定"})
        assert c2.status_code == 201
        assert store.list_active_tombstones(G1) == []

        # Concurrent multi-group DELETE /memory/{gid} MUST NOT coalesce auto_dream_cancel_scope!
        assert client.delete(f"/api/memory/{G1}").status_code == 200
        assert client.delete(f"/api/memory/{G2}").status_code == 200
        # Private clear MUST NOT enqueue cancel or touch auto_dream_state
        assert client.delete(f"/api/memory/{PRIV}").status_code == 200

    claimed = queue.claim(limit=10)
    assert [a.action_type for a in claimed] == [
        "auto_dream_cancel_scope",
        "auto_dream_cancel_scope",
    ]
    assert [a.payload for a in claimed] == [{"group_id": G1}, {"group_id": G2}]

    store = LLMStore(db_path)
    assert store.get_auto_dream_state(G1)["cleared_before_archive_id"] == 1
    assert store.get_auto_dream_state(G2)["cleared_before_archive_id"] == 2
    assert store.get_auto_dream_state(PRIV) is None


@pytest.mark.asyncio
async def test_web_admin_action_auto_dream_cancel_scope_and_recall_handler(
    tmp_path: Path, monkeypatch
):
    cancelled: list[str] = []
    fake_svc = SimpleNamespace(
        subagent_runner=SimpleNamespace(cancel_for_scope=lambda gid: cancelled.append(gid) or 2)
    )
    monkeypatch.setattr(web_admin_actions, "_ensure_llm_bindings", lambda: None)
    monkeypatch.setattr(web_admin_actions, "get_llm_service", lambda: fake_svc)

    res = await web_admin_actions.execute_web_admin_action(
        WebAdminAction(
            id="c1",
            action_type="auto_dream_cancel_scope",
            payload={"group_id": G1},
            status="running",
            created_at="",
            updated_at="",
        )
    )
    assert res == {"ok": True, "group_id": G1, "cancelled": 2}
    assert cancelled == [G1]

    # Verify recall_handler Phase 2 cleans group memories and isolates exceptions
    store = _make_store(tmp_path)
    mem_id = store.add_memory(
        G1, "撤回触发清理测试", writer="auto_dream", source_message_id="m_rec_1"
    )
    priv_mem_id = store.add_memory(
        PRIV, "私聊不清理", writer="model", source_message_id="m_rec_2"
    )
    handlers = []

    class _FakeMatcher:
        def handle(self):
            def _dec(fn):
                handlers.append(fn)
                return fn

            return _dec

    fake_recall_svc = SimpleNamespace(
        store=store,
        subagent_runner=SimpleNamespace(cancel_for_message=lambda s, m: 0),
        delete_message_from_context=lambda s, m: False,
        build_chat_scope_key=lambda uid, chat_type="private": f"private:{uid}",
    )
    monkeypatch.setattr(recall_handler, "_ensure_llm_bindings", lambda: None)
    monkeypatch.setattr(recall_handler, "get_llm_service", lambda: fake_recall_svc)
    monkeypatch.setattr(recall_handler, "record_group_recall", lambda g, m: None)
    monkeypatch.setattr(
        recall_handler,
        "sticker_curator",
        SimpleNamespace(notify_recall=lambda s, m: None),
    )
    # Even if profile_service.notify_recall raises, memory recall cleanup MUST still run!
    monkeypatch.setattr(
        recall_handler,
        "profile_service",
        SimpleNamespace(notify_recall=lambda s, m: (_ for _ in ()).throw(RuntimeError("boom"))),
    )

    recall_handler.register_recall_handlers(lambda **kw: _FakeMatcher())
    assert len(handlers) == 1
    handler = handlers[0]

    await handler(
        SimpleNamespace(
            notice_type="group_recall",
            group_id=int(G1),
            message_id="m_rec_1",
            operator_id=U1,
        )
    )
    with pytest.raises(ValueError, match="记忆不存在"):
        store.read_memory(G1, mem_id)

    await handler(
        SimpleNamespace(
            notice_type="friend_recall",
            user_id=int(U1),
            message_id="m_rec_2",
        )
    )
    assert store.read_memory(PRIV, priv_mem_id)["content"] == "私聊不清理"


def test_legacy_llm_db_auto_dream_schema_idempotent_migration(tmp_path: Path):
    """Existing llm.db (old CHECK without 'member' & missing member_created) migrates losslessly."""
    db_path = tmp_path / "legacy_llm.db"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(
            """
            PRAGMA foreign_keys = ON;
            CREATE TABLE auto_dream_runs (
                id                TEXT    PRIMARY KEY,
                group_id          TEXT    NOT NULL,
                trigger_kind      TEXT    NOT NULL CHECK (trigger_kind IN ('scheduled', 'manual')),
                dry_run           INTEGER NOT NULL DEFAULT 0 CHECK (dry_run IN (0, 1)),
                status            TEXT    NOT NULL CHECK (
                    status IN ('running', 'completed', 'partial', 'failed', 'timeout', 'cancelled')
                ),
                cursor_start_id   INTEGER NOT NULL DEFAULT 0,
                cursor_end_id     INTEGER NOT NULL DEFAULT 0,
                scanned_messages  INTEGER NOT NULL DEFAULT 0,
                skipped_older     INTEGER NOT NULL DEFAULT 0,
                model_calls       INTEGER NOT NULL DEFAULT 0,
                tool_calls        INTEGER NOT NULL DEFAULT 0,
                total_tokens      INTEGER NOT NULL DEFAULT 0,
                memory_created    INTEGER NOT NULL DEFAULT 0,
                memory_updated    INTEGER NOT NULL DEFAULT 0,
                memory_deleted    INTEGER NOT NULL DEFAULT 0,
                fact_created      INTEGER NOT NULL DEFAULT 0,
                fact_updated      INTEGER NOT NULL DEFAULT 0,
                fact_retired      INTEGER NOT NULL DEFAULT 0,
                skipped_conflict  INTEGER NOT NULL DEFAULT 0,
                skipped_tombstone INTEGER NOT NULL DEFAULT 0,
                skipped_recalled  INTEGER NOT NULL DEFAULT 0,
                summary_text      TEXT    NOT NULL DEFAULT '',
                error_code        TEXT    NOT NULL DEFAULT '',
                error_message     TEXT    NOT NULL DEFAULT '',
                started_at        REAL    NOT NULL,
                finished_at       REAL,
                reverted_at       REAL,
                reverted_by       TEXT    NOT NULL DEFAULT '',
                boot_id           TEXT    NOT NULL DEFAULT ''
            );
            CREATE TABLE auto_dream_mutations (
                id                 INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id             TEXT    NOT NULL REFERENCES auto_dream_runs(id)
                                           ON DELETE CASCADE,
                seq                INTEGER NOT NULL,
                group_id           TEXT    NOT NULL,
                target_domain      TEXT    NOT NULL CHECK (
                    target_domain IN ('memory', 'member_fact')
                ),
                action             TEXT    NOT NULL CHECK (
                    action IN ('create', 'update', 'delete', 'retire')
                ),
                target_id          TEXT    NOT NULL,
                member_id          TEXT    NOT NULL DEFAULT '',
                before_json        TEXT,
                after_json         TEXT,
                evidence_refs_json TEXT    NOT NULL DEFAULT '[]',
                reason             TEXT    NOT NULL DEFAULT '',
                dry_run            INTEGER NOT NULL DEFAULT 0 CHECK (dry_run IN (0, 1)),
                applied            INTEGER NOT NULL DEFAULT 0 CHECK (applied IN (0, 1)),
                revert_status      TEXT    NOT NULL DEFAULT 'none' CHECK (
                    revert_status IN (
                        'none', 'reverted', 'skipped_conflict', 'skipped_recalled', 'failed'
                    )
                ),
                revert_detail      TEXT    NOT NULL DEFAULT '',
                created_at         REAL    NOT NULL,
                UNIQUE (run_id, seq)
            );
            INSERT INTO auto_dream_runs (
                id, group_id, trigger_kind, status, memory_created, started_at, finished_at
            ) VALUES ('dr_legacy_1', '10001', 'manual', 'completed', 2, 1000.0, 1010.0);
            INSERT INTO auto_dream_mutations (
                run_id, seq, group_id, target_domain, action, target_id,
                after_json, evidence_refs_json, reason, applied, created_at
            ) VALUES (
                'dr_legacy_1', 1, '10001', 'memory', 'create', '42',
                '{"content":"历史遗留记忆"}', '["hr1.abcd1234.1"]', '历史原因', 1, 1005.0
            );
            """
        )
        # Verify old constraint rejects 'member' before migration
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO auto_dream_mutations (
                    run_id, seq, group_id, target_domain, action, target_id, created_at
                ) VALUES ('dr_legacy_1', 2, '10001', 'member', 'create', 'm_1', 1006.0)
                """
            )
    finally:
        conn.close()

    # Opening LLMStore triggers automatic atomic migration
    store = LLMStore(db_path)
    legacy_run = store.get_auto_dream_run("dr_legacy_1")
    assert legacy_run is not None
    assert legacy_run["memory_created"] == 2
    assert legacy_run["member_created"] == 0

    legacy_muts = store.list_auto_dream_mutations("dr_legacy_1")
    assert len(legacy_muts) == 1
    assert legacy_muts[0]["target_domain"] == "memory"
    assert legacy_muts[0]["reason"] == "历史原因"
    old_mut_id = legacy_muts[0]["id"]

    # New 'member' mutation and member_created update succeed
    new_mut_id = store.create_auto_dream_mutation(
        run_id="dr_legacy_1",
        seq=2,
        group_id=G1,
        target_domain="member",
        action="create",
        target_id="m_new_1",
        member_id="m_new_1",
        applied=True,
    )
    assert new_mut_id > old_mut_id
    updated_run = store.update_auto_dream_run("dr_legacy_1", member_created=1)
    assert updated_run is not None and updated_run["member_created"] == 1

    # Re-opening LLMStore a second time is idempotent and preserves all rows
    store2 = LLMStore(db_path)
    assert len(store2.list_auto_dream_mutations("dr_legacy_1")) == 2
    assert store2.get_auto_dream_run("dr_legacy_1")["member_created"] == 1
