"""Unit tests for auto-dream engine: Decision 3/4, fences, dry_run, revert_run & usage isolation."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

import pytest

from quickquip.chat.archive import ChatArchive
from quickquip.chat.history_query import HistoryQueryService
from quickquip.llm.auto_dream import (
    AutoDreamConfig,
    AutoDreamProfileToolset,
    AutoDreamProfileToolsetDeps,
    AutoDreamRunLedger,
    AutoDreamService,
    AutoDreamToolset,
    AutoDreamToolsetDeps,
    EvidenceResolver,
    RevertError,
    revert_run,
)
from quickquip.llm.config import (
    LLMConfig,
    MemberProfilesConfig,
    ProviderConfig,
    RuntimeConfig,
    SubAgentsConfig,
)
from quickquip.llm.provider import LLMResponse
from quickquip.llm.session import ParentCancelled
from quickquip.llm.store import LLMStore
from quickquip.llm.subagents import SubAgentRunner
from quickquip.llm.tools import LLMToolCall, ToolExecutionContext
from quickquip.llm.usage import _record_usage, envelope_meter, epoch_meter, epoch_rows_meter
from quickquip.llm.usage_store import LLMUsageStore
from quickquip.profiles.permissions import ProfileActor, ProfileStickyLevel
from quickquip.profiles.service import ProfileService
from quickquip.profiles.store import ProfileStore

G1 = "10001"
G2 = "10002"
BOT_ID = "99999"
ALICE_QQ = "100001"
BOB_QQ = "100002"
ADMIN_QQ = "800001"
OWNER_QQ = "800002"
GADMIN_QQ = "900001"


class _MutableRecallChecker:
    def __init__(self) -> None:
        self.recalled: set[tuple[str, str]] = set()
        self.hook = None

    def mark(self, group_id: str, mid: str) -> None:
        self.recalled.add((str(group_id), str(mid)))

    def is_recalled(self, scope_key: str, message_id: str) -> bool:
        if self.hook is not None:
            self.hook(scope_key, message_id)
        return (str(scope_key), str(message_id)) in self.recalled


def _make_config() -> LLMConfig:
    return LLMConfig(
        runtime=RuntimeConfig(enabled=True, default_provider="p1", memory_enabled=True),
        subagents=SubAgentsConfig(enabled=True),
        member_profiles=MemberProfilesConfig(enabled=True, archivist_write_enabled=True),
        auto_dream=AutoDreamConfig(enabled=True),
        providers={
            "p1": ProviderConfig(
                id="p1",
                protocol="openai",
                base_url="https://api.example.test/v1",
                api_key_env="P1_KEY",
                default_model="m1",
                models=["m1"],
            )
        },
    )


def _dummy_ctx(group_id: str = G1) -> ToolExecutionContext:
    return ToolExecutionContext(
        group_id=group_id,
        user_id="0",
        sender_name="subagent:auto_dream",
        provider_id="p1",
        model="m1",
        chat_scope=group_id,
        chat_type="group",
    )


def _seed_profiles(tmp_path: Path, *, recall_checker=None):
    p_store = ProfileStore(tmp_path / "member_profiles.db")
    p_store.set_bot_self_id(BOT_ID)
    p_store.replace_group_roles(G1, owners=[OWNER_QQ], admins=[ADMIN_QQ], now=10_000.0)
    p_svc = ProfileService(
        p_store,
        recall_checker=recall_checker,
        global_admins_provider=lambda: {GADMIN_QQ},
    )
    gadmin_actor = ProfileActor(
        user_id=GADMIN_QQ, tier=ProfileStickyLevel.GLOBAL_ADMIN, writer="web"
    )
    alice = p_svc.create_member(
        G1, actor=gadmin_actor, canonical_name="爱丽丝", qq_ids=[ALICE_QQ]
    )
    admin_m = p_svc.create_member(
        G1, actor=gadmin_actor, canonical_name="群管甲", qq_ids=[ADMIN_QQ]
    )
    locked_m = p_svc.create_member(
        G1, actor=gadmin_actor, canonical_name="已锁成员", qq_ids=["100003"], locked_level=3
    )
    special_m = p_svc.create_member(
        G1,
        actor=gadmin_actor,
        canonical_name="公告机器人",
        account_kind="special_account",
        qq_ids=["100004"],
    )
    bot_m = p_svc.create_member(G1, actor=gadmin_actor, canonical_name="本机", qq_ids=[BOT_ID])
    zero_qq_admin = p_svc.create_member(
        G1, actor=gadmin_actor, canonical_name="无号高权", qq_ids=[GADMIN_QQ]
    )
    p_svc.remove_qq_binding(G1, zero_qq_admin.member_id, GADMIN_QQ, actor=gadmin_actor)
    return p_store, p_svc, {
        "alice": alice,
        "admin": admin_m,
        "locked": locked_m,
        "special": special_m,
        "bot": bot_m,
    }


def _seed_archive_messages(
    archive: ChatArchive, hq: HistoryQueryService, *, now: float = 10_000.0
):
    archive.record(
        G1, "爱丽丝", "我平时用 Rust 写后端",
        ts=now - 300, user_id=ALICE_QQ, message_id="m_alice_1",
    )
    archive.record(
        G1, "鲍勃", "听说群管甲喜欢喝美式",
        ts=now - 250, user_id=BOB_QQ, message_id="m_bob_hearsay",
    )
    archive.record(
        G1, "群管甲", "我自己更习惯早上喝手冲",
        ts=now - 200, user_id=ADMIN_QQ, message_id="m_admin_self",
    )
    archive.record(
        G1, "本机", "机器人复读了一句",
        ts=now - 150, user_id=BOT_ID, message_id="m_bot_1",
    )
    archive.record(
        G2, "外群人", "别的群的消息",
        ts=now - 100, user_id="200001", message_id="m_other_group",
    )
    rows_g1 = archive.fetch_incremental_window(G1, 0, limit=20)
    rows_g2 = archive.fetch_incremental_window(G2, 0, limit=20)
    refs = {r["message_id"]: hq.encode_ref(r["row_id"]) for r in [*rows_g1, *rows_g2]}
    row_ids = {r["message_id"]: r["row_id"] for r in [*rows_g1, *rows_g2]}
    return refs, row_ids


# ── 1. G1 & G2 & Decision 3 (hr1. verification, editable_fields, self-authored & fail-closed) ──


@pytest.mark.asyncio
async def test_archivist_auto_dream_g1_g2_decision3_and_two_step_ledger(tmp_path: Path):
    store = LLMStore(tmp_path / "llm.db")
    archive = ChatArchive(tmp_path / "chat_archive.db")
    hq = HistoryQueryService(archive)
    recall = _MutableRecallChecker()
    _p_store, p_svc, members = _seed_profiles(tmp_path, recall_checker=recall)
    refs, _ = _seed_archive_messages(archive, hq)

    store.sync_archive_uuid(G1, archive.archive_uuid, 10)
    store.create_auto_dream_run(run_id="dr_d3", group_id=G1, trigger_kind="manual")
    ledger = AutoDreamRunLedger(run_id="dr_d3", group_id=G1, store=store)
    resolver = EvidenceResolver(
        group_id=G1,
        chat_archive=archive,
        history_query=hq,
        cleared_before_archive_id=0,
        initial_archive_uuid=archive.archive_uuid,
        bot_self_id=BOT_ID,
        recall_checker=recall,
    )
    archivist = AutoDreamProfileToolset(
        AutoDreamProfileToolsetDeps(
            profile_service=p_svc,
            group_id=G1,
            evidence_resolver=resolver,
            ledger=ledger,
        )
    )
    ctx = _dummy_ctx(G1)

    # G2: editable_fields accurately reflects special_account / bot_self_id / locked / admin
    for key in ("special", "bot", "locked"):
        res = json.loads(
            await archivist.handle_get_member({"member_id": members[key].member_id}, ctx)
        )
        assert res["ok"] is True
        assert res["member"]["editable_fields"] == []
        assert res["member"]["self_authored_required"] is False

    admin_view = json.loads(
        await archivist.handle_get_member({"member_id": members["admin"].member_id}, ctx)
    )
    assert admin_view["member"]["editable_fields"] == ["fact_add"]
    assert admin_view["member"]["self_authored_required"] is True

    alice_view = json.loads(
        await archivist.handle_get_member({"member_id": members["alice"].member_id}, ctx)
    )
    assert alice_view["member"]["editable_fields"] == ["fact_add"]
    assert alice_view["member"]["self_authored_required"] is False

    # G1: legacy "hr1:..." colon format is rejected
    bad_colon = json.loads(
        await archivist.handle_upsert_fact(
            {
                "member_id": members["alice"].member_id,
                "content": "测试旧格式",
                "evidence_refs": ["hr1:abc:1"],
                "reason": "test",
            },
            ctx,
        )
    )
    assert bad_colon["ok"] is False and bad_colon["error"] == "invalid_evidence_ref"

    # Cross-group ref rejected
    cross = json.loads(
        await archivist.handle_upsert_fact(
            {
                "member_id": members["alice"].member_id,
                "content": "跨群证据",
                "evidence_refs": [refs["m_other_group"]],
                "reason": "test",
            },
            ctx,
        )
    )
    assert cross["ok"] is False and cross["error"] == "invalid_evidence_ref"

    # Bot-only evidence rejected
    bot_only = json.loads(
        await archivist.handle_upsert_fact(
            {
                "member_id": members["alice"].member_id,
                "content": "Bot 自证",
                "evidence_refs": [refs["m_bot_1"]],
                "reason": "test",
            },
            ctx,
        )
    )
    assert bot_only["ok"] is False and bot_only["error"] == "bot_only_evidence"

    # Decision 3: hearsay for GROUP_ADMIN rejected; self-authored accepted
    hearsay = json.loads(
        await archivist.handle_upsert_fact(
            {
                "member_id": members["admin"].member_id,
                "content": "喜欢喝美式",
                "evidence_refs": [refs["m_bob_hearsay"]],
                "reason": "转述",
            },
            ctx,
        )
    )
    assert hearsay["ok"] is False and hearsay["error"] == "self_authored_evidence_required"

    self_ok = json.loads(
        await archivist.handle_upsert_fact(
            {
                "member_id": members["admin"].member_id,
                "content": "早上习惯喝手冲咖啡",
                "evidence_refs": [refs["m_admin_self"]],
                "reason": "本人陈述",
            },
            ctx,
        )
    )
    assert self_ok["ok"] is True
    fact_id = self_ok["fact"]["fact_id"]
    # G4: member_facts stores canonical platform message_id; mutation ledger stores raw hr1.*
    assert self_ok["fact"]["source_message_id"] == "m_admin_self"
    muts = store.list_auto_dream_mutations("dr_d3")
    assert len(muts) == 1
    assert muts[0]["applied"] == 1
    assert json.loads(muts[0]["evidence_refs_json"]) == [refs["m_admin_self"]]

    # Inspect serialized fact exposes writer / fact_key / last_verified_at / updated_at
    admin_after = json.loads(
        await archivist.handle_get_member({"member_id": members["admin"].member_id}, ctx)
    )
    fact_info = admin_after["member"]["facts"][0]
    assert fact_info["writer"] == "auto_dream"
    assert "fact_key" in fact_info and "last_verified_at" in fact_info and "updated_at" in fact_info

    # Retire own fact succeeds; wrong version deletes aborted applied=0 intent row!
    bad_ver = json.loads(
        await archivist.handle_retire_fact(
            {
                "member_id": members["admin"].member_id,
                "fact_id": fact_id,
                "expected_version": 99,
                "reason": "wrong version",
            },
            ctx,
        )
    )
    assert bad_ver["ok"] is False and bad_ver["error"] == "version_conflict"
    assert len(store.list_auto_dream_mutations("dr_d3")) == 1  # aborted intent row cleaned up!

    retire_ok = json.loads(
        await archivist.handle_retire_fact(
            {
                "member_id": members["admin"].member_id,
                "fact_id": fact_id,
                "expected_version": 1,
                "status": "superseded",
                "reason": "已变更",
            },
            ctx,
        )
    )
    assert retire_ok["ok"] is True
    assert retire_ok["fact"]["status"] == "superseded"
    assert len(store.list_auto_dream_mutations("dr_d3")) == 2


@pytest.mark.asyncio
async def test_cold_start_role_cache_fail_closed_enforces_self_authored_for_all(tmp_path: Path):
    store = LLMStore(tmp_path / "llm.db")
    archive = ChatArchive(tmp_path / "chat_archive.db")
    hq = HistoryQueryService(archive)
    p_store = ProfileStore(tmp_path / "member_profiles.db")
    # Never synced group_role_sync_meta -> cold start!
    p_svc = ProfileService(p_store)
    gadmin_actor = ProfileActor(user_id=GADMIN_QQ, tier=ProfileStickyLevel.GLOBAL_ADMIN)
    alice = p_svc.create_member(G1, actor=gadmin_actor, canonical_name="爱丽丝", qq_ids=[ALICE_QQ])

    archive.record(G1, "鲍勃", "爱丽丝住在上海", ts=1000.0, user_id=BOB_QQ, message_id="m_bob_1")
    archive.record(
        G1, "爱丽丝", "我确实在上海工作", ts=1001.0, user_id=ALICE_QQ, message_id="m_alice_1"
    )
    rows = archive.fetch_incremental_window(G1, 0, limit=10)
    ref_bob = hq.encode_ref(rows[0]["row_id"])
    ref_alice = hq.encode_ref(rows[1]["row_id"])

    # Fake LLM tries hearsay first, then self-authored
    call_idx = 0

    class _FakeClient:
        async def complete(self, request):
            nonlocal call_idx
            call_idx += 1
            if call_idx == 1:
                return LLMResponse(
                    text="",
                    model="m1",
                    tool_calls=[
                        LLMToolCall(
                            id="c1",
                            name="archivist_upsert_fact",
                            arguments_json=json.dumps({
                                "member_id": alice.member_id,
                                "content": "住在上海",
                                "evidence_refs": [ref_bob],
                                "reason": "他人转述",
                            }),
                        )
                    ],
                )
            if call_idx == 2:
                # Verify first tool call was rejected by fail-closed mode
                last_msg = request.messages[-1].content
                assert "self_authored_evidence_required" in str(last_msg)
                return LLMResponse(
                    text="",
                    model="m1",
                    tool_calls=[
                        LLMToolCall(
                            id="c2",
                            name="archivist_upsert_fact",
                            arguments_json=json.dumps({
                                "member_id": alice.member_id,
                                "content": "在上海工作",
                                "evidence_refs": [ref_alice],
                                "reason": "本人陈述",
                            }),
                        )
                    ],
                )
            return LLMResponse(text="冷启保守模式下完成了本人陈述补记。", model="m1")

    svc = AutoDreamService(
        get_config=_make_config,
        get_store=lambda: store,
        chat_archive=archive,
        history_query=hq,
        subagent_runner=SubAgentRunner(),
        get_profile_service=lambda: p_svc,
        role_roster_fetcher=None,  # offline -> stays unsynced -> fail-closed!
        build_provider_client_fn=lambda provider, **kw: _FakeClient(),
        now_fn=lambda: 2000.0,
    )
    outcome = await svc.run_group_once(G1, trigger_kind="manual")
    assert outcome["ok"] is True
    assert outcome["fact_created"] == 1
    refreshed = p_svc.get_member(G1, alice.member_id)
    assert refreshed is not None
    assert [f.content for f in refreshed.facts] == ["在上海工作"]


# ── 2. Decision 4 Memory Permission Matrix, Conflict Skip, Tombstone & Delete Cap ──


@pytest.mark.asyncio
async def test_decision4_memory_permissions_conflict_tombstone_and_delete_cap(tmp_path: Path):
    store = LLMStore(tmp_path / "llm.db")
    archive = ChatArchive(tmp_path / "chat_archive.db")
    hq = HistoryQueryService(archive)
    recall = _MutableRecallChecker()
    refs, _ = _seed_archive_messages(archive, hq)

    store.sync_archive_uuid(G1, archive.archive_uuid, 10)
    store.create_auto_dream_run(run_id="dr_mem", group_id=G1, trigger_kind="manual")
    ledger = AutoDreamRunLedger(run_id="dr_mem", group_id=G1, store=store)
    resolver = EvidenceResolver(
        group_id=G1,
        chat_archive=archive,
        history_query=hq,
        initial_archive_uuid=archive.archive_uuid,
        bot_self_id=BOT_ID,
        recall_checker=recall,
    )
    toolset = AutoDreamToolset(
        AutoDreamToolsetDeps(
            group_id=G1,
            store=store,
            chat_archive=archive,
            history_query=hq,
            evidence_resolver=resolver,
            ledger=ledger,
            initial_archive_uuid=archive.archive_uuid,
            initial_cleared_before_archive_id=0,
            can_write_memory=True,
            can_write_profiles=False,
            recall_checker=recall,
        )
    )
    ctx = _dummy_ctx(G1)

    # Seed protected and mutable memories
    web_id = store.add_memory(G1, "Web 写入的群规", writer="web", origin_role="MEMBER")
    cmd_id = store.add_memory(G1, "命令写入的群规", writer="command", origin_role="MEMBER")
    admin_model_id = store.add_memory(
        G1, "群管对话记忆", writer="model", origin_role="GROUP_ADMIN", owner_user_id=ADMIN_QQ
    )
    member_model_id = store.add_memory(
        G1,
        "普通成员对话记忆",
        writer="model",
        origin_role="MEMBER",
        owner_user_id=ALICE_QQ,
        source_message_id="m_alice_1",
    )

    # Protected entries hard-denied for update & delete
    mem_tools = toolset.memory_tools
    assert mem_tools is not None
    for pid in (web_id, cmd_id, admin_model_id):
        upd = json.loads(
            await mem_tools.handle_write_memory(
                {"id": pid, "version": 1, "content": "试图覆盖", "reason": "test"}, ctx
            )
        )
        assert upd["ok"] is False and upd["error"] == "permission_denied"
        dlt = json.loads(
            await mem_tools.handle_delete_memory({"id": pid, "version": 1, "reason": "test"}, ctx)
        )
        assert dlt["ok"] is False and dlt["error"] == "permission_denied"

    # Mutable model/MEMBER memory update preserves owner_user_id & origin_role='MEMBER'
    upd_ok = json.loads(
        await mem_tools.handle_write_memory(
            {
                "id": member_model_id,
                "version": 1,
                "content": "精简后的成员对话记忆",
                "evidence_refs": [refs["m_alice_1"]],
                "reason": "精简",
            },
            ctx,
        )
    )
    assert upd_ok["ok"] is True and upd_ok["version"] == 2
    reloaded = store.read_memory(G1, member_model_id)
    assert reloaded["writer"] == "auto_dream"
    assert reloaded["owner_user_id"] == ALICE_QQ
    assert reloaded["origin_role"] == "MEMBER"

    # Version conflict increments skipped_conflict without overwriting
    conflict = json.loads(
        await mem_tools.handle_write_memory(
            {"id": member_model_id, "version": 1, "content": "旧版本写入", "reason": "stale"},
            ctx,
        )
    )
    assert conflict["ok"] is False and conflict["error"] == "version_conflict"
    assert ledger.skipped_conflict == 1

    # Tombstone blocks re-creation
    to_forget = store.add_memory(G1, "被遗忘的敏感话题", writer="command")
    store.delete_memory(G1, to_forget, version=1, deleted_by="command")
    tomb_res = json.loads(
        await mem_tools.handle_write_memory(
            {
                "content": "被遗忘的敏感话题",
                "evidence_refs": [refs["m_alice_1"]],
                "reason": "试图复活",
            },
            ctx,
        )
    )
    assert tomb_res["ok"] is False and tomb_res["error"] == "tombstone_blocked"
    assert ledger.skipped_tombstone == 1

    # Delete guardrail: max 6 deletes per run, 7th rejected
    del_ids = [
        store.add_memory(G1, f"临时可删条目 {i}", writer="auto_dream", origin_role="MEMBER")
        for i in range(7)
    ]
    for idx in range(6):
        res = json.loads(
            await mem_tools.handle_delete_memory(
                {"id": del_ids[idx], "version": 1, "reason": "清理"}, ctx
            )
        )
        assert res["ok"] is True
    seventh = json.loads(
        await mem_tools.handle_delete_memory(
            {"id": del_ids[6], "version": 1, "reason": "超限"}, ctx
        )
    )
    assert seventh["ok"] is False and seventh["error"] == "delete_limit_reached"


# ── 3. In-Lock Recall Race + Cross-Process /forget_all & archive_uuid Hot-Swap Fence ──


@pytest.mark.asyncio
async def test_in_lock_recall_race_and_watermark_archive_uuid_fences(tmp_path: Path):
    store = LLMStore(tmp_path / "llm.db")
    archive = ChatArchive(tmp_path / "chat_archive.db")
    hq = HistoryQueryService(archive)
    refs, _ = _seed_archive_messages(archive, hq)

    # Race: recall flips TRUE only on the 2nd check (inside BEGIN IMMEDIATE, after resolve!)
    checks = {"count": 0}
    recall = _MutableRecallChecker()

    def _flip_on_second_check(scope_key: str, mid: str) -> None:
        checks["count"] += 1
        if checks["count"] >= 2:
            recall.recalled.add((scope_key, mid))

    recall.hook = _flip_on_second_check

    store.sync_archive_uuid(G1, archive.archive_uuid, 10)
    store.create_auto_dream_run(run_id="dr_race", group_id=G1, trigger_kind="manual")
    ledger = AutoDreamRunLedger(run_id="dr_race", group_id=G1, store=store)
    resolver = EvidenceResolver(
        group_id=G1,
        chat_archive=archive,
        history_query=hq,
        initial_archive_uuid=archive.archive_uuid,
        bot_self_id=BOT_ID,
        recall_checker=recall,
    )
    toolset = AutoDreamToolset(
        AutoDreamToolsetDeps(
            group_id=G1,
            store=store,
            chat_archive=archive,
            history_query=hq,
            evidence_resolver=resolver,
            ledger=ledger,
            initial_archive_uuid=archive.archive_uuid,
            initial_cleared_before_archive_id=0,
            can_write_memory=True,
            can_write_profiles=False,
            recall_checker=recall,
        )
    )
    mem_tools = toolset.memory_tools
    assert mem_tools is not None
    res = json.loads(
        await mem_tools.handle_write_memory(
            {
                "content": "撤回竞态测试记忆",
                "evidence_refs": [refs["m_alice_1"]],
                "reason": "race",
            },
            _dummy_ctx(G1),
        )
    )
    assert res["ok"] is False and res["error"] == "source_recalled"
    assert ledger.skipped_recalled == 1
    assert store.count_memories(G1) == 0

    # Cross-process /forget_all advances cleared_before_archive_id mid-run -> ParentCancelled
    recall.hook = None
    recall.recalled.clear()
    store.clear_memories(G1, archive_head=(archive.archive_uuid, 5))
    with pytest.raises(ParentCancelled, match="cleared_watermark"):
        await mem_tools.handle_write_memory(
            {
                "content": "越水位写入",
                "evidence_refs": [refs["m_alice_1"]],
                "reason": "fence",
            },
            _dummy_ctx(G1),
        )

    # Archive hot-swap (disk archive_uuid changes mid-run) -> fence cancels & cursor not written
    store2 = LLMStore(tmp_path / "llm2.db")
    archive2 = ChatArchive(tmp_path / "chat_archive2.db")
    hq2 = HistoryQueryService(archive2)
    archive2.record(G1, "爱丽丝", "这是一条测试消息", ts=1000.0, user_id=ALICE_QQ, message_id="m1")
    old_uuid = archive2.archive_uuid

    class _HotSwapClient:
        async def complete(self, request):
            # Simulate hot-swap of chat_archive.db on disk during model call
            with archive2._connect() as conn:
                conn.execute(
                    "UPDATE archive_meta SET value = 'swapped-uuid-9999' WHERE key = 'archive_uuid'"
                )
                conn.commit()
            return LLMResponse(text="should be fenced", model="m1")

    svc = AutoDreamService(
        get_config=_make_config,
        get_store=lambda: store2,
        chat_archive=archive2,
        history_query=hq2,
        subagent_runner=SubAgentRunner(),
        build_provider_client_fn=lambda provider, **kw: _HotSwapClient(),
        now_fn=lambda: 2000.0,
    )
    outcome = await svc.run_group_once(G1, trigger_kind="manual")
    assert outcome["status"] == "cancelled"
    st = store2.get_auto_dream_state(G1)
    assert st is not None
    assert st["archive_uuid"] == old_uuid
    assert st["last_archive_id"] == 0  # stale cursor NOT advanced!


# ── 4. dry_run Zero Persistence ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_dry_run_records_mutations_with_zero_business_writes(tmp_path: Path):
    store = LLMStore(tmp_path / "llm.db")
    archive = ChatArchive(tmp_path / "chat_archive.db")
    hq = HistoryQueryService(archive)
    _p_store, p_svc, members = _seed_profiles(tmp_path)
    refs, _ = _seed_archive_messages(archive, hq)

    step = 0

    class _DryClient:
        async def complete(self, request):
            nonlocal step
            step += 1
            if step == 1:
                return LLMResponse(
                    text="",
                    model="m1",
                    tool_calls=[
                        LLMToolCall(
                            id="t1",
                            name="write_memory",
                            arguments_json=json.dumps({
                                "content": "试跑群记忆",
                                "evidence_refs": [refs["m_alice_1"]],
                                "reason": "试跑记忆",
                            }),
                        ),
                        LLMToolCall(
                            id="t2",
                            name="archivist_upsert_fact",
                            arguments_json=json.dumps({
                                "member_id": members["alice"].member_id,
                                "content": "平时写 Rust",
                                "evidence_refs": [refs["m_alice_1"]],
                                "reason": "试跑档案",
                            }),
                        ),
                    ],
                )
            return LLMResponse(text="试跑完成：预计新增 1 条记忆、1 条成员事实。", model="m1")

    svc = AutoDreamService(
        get_config=_make_config,
        get_store=lambda: store,
        chat_archive=archive,
        history_query=hq,
        subagent_runner=SubAgentRunner(),
        get_profile_service=lambda: p_svc,
        build_provider_client_fn=lambda provider, **kw: _DryClient(),
        now_fn=lambda: 15_000.0,
    )
    out = await svc.run_group_once(G1, trigger_kind="manual", dry_run=True)
    assert out["ok"] is True
    assert out["dry_run"] is True
    assert out["memory_created"] == 1
    assert out["fact_created"] == 1
    # Zero business table writes & zero cursor advancement
    assert store.count_memories(G1) == 0
    assert p_svc.get_member(G1, members["alice"].member_id).facts == ()
    st = store.get_auto_dream_state(G1)
    assert st["last_archive_id"] == 0
    assert st["last_run_at"] == 0.0
    assert st["daily_runs"] == 0
    # Ledger rows have dry_run=1, applied=0, target_id='dry:*'
    muts = store.list_auto_dream_mutations(out["run_id"])
    assert len(muts) == 2
    assert all(m["dry_run"] == 1 and m["applied"] == 0 for m in muts)
    assert all(m["target_id"].startswith("dry:") for m in muts)

    # Attempting to revert dry_run raises 400
    with pytest.raises(RevertError) as exc:
        revert_run(out["run_id"], store=store, profile_service=p_svc)
    assert exc.value.status_code == 400


# ── 5. revert_run() Chained Reverse Recovery, Conflict Propagation, Recall & rescan_tail ──


@pytest.mark.asyncio
async def test_revert_run_chained_mutations_conflict_propagation_recall_and_rescan_tail(
    tmp_path: Path,
):
    store = LLMStore(tmp_path / "llm.db")
    archive = ChatArchive(tmp_path / "chat_archive.db")
    hq = HistoryQueryService(archive)
    recall = _MutableRecallChecker()
    _p_store, p_svc, members = _seed_profiles(tmp_path, recall_checker=recall)
    refs, _ = _seed_archive_messages(archive, hq)

    # Seed pre-existing memories:
    # A) mem_del_chain: will be updated (v1->v2) then deleted in the Run, and its ID gets occupied!
    mem_del_chain = store.add_memory(
        G1,
        "原始链式删除记忆",
        writer="model",
        origin_role="MEMBER",
        owner_user_id=ALICE_QQ,
        source_message_id="m_alice_1",
    )
    # B) mem_recalled_del: single-source memory deleted in Run, then source recalled before revert
    mem_recalled_del = store.add_memory(
        G1,
        "单源将被撤回的记忆",
        writer="model",
        origin_role="MEMBER",
        owner_user_id=BOB_QQ,
        source_message_id="m_bob_hearsay",
    )

    store.sync_archive_uuid(G1, archive.archive_uuid, 10)
    store.create_auto_dream_run(
        run_id="dr_chain", group_id=G1, trigger_kind="manual", cursor_end_id=5
    )
    ledger = AutoDreamRunLedger(run_id="dr_chain", group_id=G1, store=store)
    resolver = EvidenceResolver(
        group_id=G1,
        chat_archive=archive,
        history_query=hq,
        initial_archive_uuid=archive.archive_uuid,
        bot_self_id=BOT_ID,
        recall_checker=recall,
    )
    toolset = AutoDreamToolset(
        AutoDreamToolsetDeps(
            group_id=G1,
            store=store,
            chat_archive=archive,
            history_query=hq,
            evidence_resolver=resolver,
            ledger=ledger,
            initial_archive_uuid=archive.archive_uuid,
            initial_cleared_before_archive_id=0,
            can_write_memory=True,
            can_write_profiles=True,
            profile_service=p_svc,
            recall_checker=recall,
        )
    )
    ctx = _dummy_ctx(G1)
    mem_tools = toolset.memory_tools
    prof_tools = toolset.profile_tools
    assert mem_tools is not None and prof_tools is not None

    # Chain 1: create -> update (memory)
    c1 = json.loads(
        await mem_tools.handle_write_memory(
            {"content": "新建记忆初版", "evidence_refs": [refs["m_alice_1"]], "reason": "create"},
            ctx,
        )
    )
    m_cu_id = c1["id"]
    u1 = json.loads(
        await mem_tools.handle_write_memory(
            {
                "id": m_cu_id,
                "version": 1,
                "content": "新建记忆修订版",
                "evidence_refs": [refs["m_alice_1"]],
                "reason": "update",
            },
            ctx,
        )
    )
    assert u1["ok"] is True

    # Chain 2: update -> delete (memory)
    u2 = json.loads(
        await mem_tools.handle_write_memory(
            {
                "id": mem_del_chain,
                "version": 1,
                "content": "链式删除记忆中间态",
                "evidence_refs": [refs["m_alice_1"]],
                "reason": "update before delete",
            },
            ctx,
        )
    )
    assert u2["ok"] is True
    d2 = json.loads(
        await mem_tools.handle_delete_memory(
            {"id": mem_del_chain, "version": 2, "reason": "delete"}, ctx
        )
    )
    assert d2["ok"] is True

    # Chain 3: create -> update (memory), then external user edits it -> conflict propagation!
    c3 = json.loads(
        await mem_tools.handle_write_memory(
            {"content": "外部冲突初版", "evidence_refs": [refs["m_alice_1"]], "reason": "c3"},
            ctx,
        )
    )
    m_conflict_id = c3["id"]
    u3 = json.loads(
        await mem_tools.handle_write_memory(
            {
                "id": m_conflict_id,
                "version": 1,
                "content": "外部冲突二版",
                "evidence_refs": [refs["m_alice_1"]],
                "reason": "u3",
            },
            ctx,
        )
    )
    assert u3["ok"] is True

    # Chain 4: delete of single-source memory whose evidence gets recalled before revert
    d4 = json.loads(
        await mem_tools.handle_delete_memory(
            {"id": mem_recalled_del, "version": 1, "reason": "delete recalled"}, ctx
        )
    )
    assert d4["ok"] is True

    # Chain 5: member_fact create -> update -> retire
    f_c = json.loads(
        await prof_tools.handle_upsert_fact(
            {
                "member_id": members["alice"].member_id,
                "content": "Rust 初版",
                "evidence_refs": [refs["m_alice_1"]],
                "reason": "f_create",
            },
            ctx,
        )
    )
    fid = f_c["fact"]["fact_id"]
    f_u = json.loads(
        await prof_tools.handle_upsert_fact(
            {
                "member_id": members["alice"].member_id,
                "fact_id": fid,
                "expected_version": 1,
                "content": "Rust 修订版",
                "evidence_refs": [refs["m_alice_1"]],
                "reason": "f_update",
            },
            ctx,
        )
    )
    assert f_u["ok"] is True
    f_r = json.loads(
        await prof_tools.handle_retire_fact(
            {
                "member_id": members["alice"].member_id,
                "fact_id": fid,
                "expected_version": 2,
                "status": "superseded",
                "reason": "f_retire",
            },
            ctx,
        )
    )
    assert f_r["ok"] is True

    # Mark run completed & advance cursor to 5
    store.update_auto_dream_run("dr_chain", status="completed", finished_at=10_500.0)
    store.update_auto_dream_state(G1, last_archive_id=5)

    # Occupy mem_del_chain's ID, edit m_conflict_id, and recall m_bob_hearsay
    with store._connect() as conn:
        conn.execute(
            """
            INSERT INTO memories (
                id, group_id, scope, content, tags_json, source, confidence,
                created_at, updated_at, title, description, writer, origin_role
            )
            VALUES (?, ?, 'group', '占位记忆', '[]', 'manual', 1.0,
                    '2027-01-01T00:00:00Z', '2027-01-01T00:00:00Z',
                    '占位', '占位', 'command', 'MEMBER')
            """,
            (mem_del_chain, G1),
        )
    store.update_memory(
        G1, m_conflict_id, version=2, content="人类手工修改后的终稿", provenance={"writer": "web"}
    )
    recall.mark(G1, "m_bob_hearsay")

    # Add a tombstone for the original deleted content to prove revert skips tombstones!
    tomb_mem = store.add_memory(G1, "链式删除记忆中间态", writer="command")
    store.delete_memory(G1, tomb_mem, version=1, deleted_by="command")

    # Precondition check: running status rejected with 409
    store.update_auto_dream_run("dr_chain", status="running")
    with pytest.raises(RevertError) as exc_running:
        revert_run("dr_chain", store=store, profile_service=p_svc, recall_checker=recall)
    assert exc_running.value.status_code == 409
    store.update_auto_dream_run("dr_chain", status="completed")

    # Execute revert_run
    sudo_calls = {"n": 0}
    report = revert_run(
        "dr_chain",
        store=store,
        profile_service=p_svc,
        recall_checker=recall,
        actor_label="admin:web",
        before_commit_check=lambda: sudo_calls.__setitem__("n", sudo_calls["n"] + 1),
    )
    assert sudo_calls["n"] > 0
    # 1. Chain 1 (create->update): fully deleted!
    with pytest.raises(ValueError):
        store.read_memory(G1, m_cu_id)

    # 2. Chain 2 (update->delete with occupied ID): remapped & restored to v1 content!
    del_outcome = next(
        o
        for o in report.outcomes
        if o.target_domain == "memory"
        and o.action == "delete"
        and o.target_id == str(mem_del_chain)
    )
    assert del_outcome.status == "reverted"
    assert del_outcome.remapped_id != ""
    remapped_mem = store.read_memory(G1, int(del_outcome.remapped_id))
    assert remapped_mem["content"] == "原始链式删除记忆"
    assert remapped_mem["writer"] == "model"

    # 3. Chain 3 (conflict propagation): both skipped_conflict; human edit untouched!
    c3_outcomes = [o for o in report.outcomes if o.target_id == str(m_conflict_id)]
    assert [o.status for o in c3_outcomes] == ["skipped_conflict", "skipped_conflict"]
    assert c3_outcomes[1].detail == "chained_after_conflict"
    assert store.read_memory(G1, m_conflict_id)["content"] == "人类手工修改后的终稿"

    # 4. Chain 4 (recalled delete): skipped_recalled, never revived!
    d4_outcome = next(o for o in report.outcomes if o.target_id == str(mem_recalled_del))
    assert d4_outcome.status == "skipped_recalled"
    with pytest.raises(ValueError):
        store.read_memory(G1, mem_recalled_del)

    # 5. Chain 5 (fact create->update->retire): reverted back to deleted!
    final_fact = p_svc.store.get_fact_record(fid)
    assert final_fact is not None and final_fact.status == "deleted"

    # 6. Cursor NOT rolled back; duplicate revert raises 409; unknown run raises 404
    assert store.get_auto_dream_state(G1)["last_archive_id"] == 5
    with pytest.raises(RevertError) as exc_dup:
        revert_run("dr_chain", store=store, profile_service=p_svc)
    assert exc_dup.value.status_code == 409
    with pytest.raises(RevertError) as exc_404:
        revert_run("dr_missing", store=store, profile_service=p_svc)
    assert exc_404.value.status_code == 404

    # 7. Post-revert manual run: default scans 0 old messages; rescan_tail=True rescans tail
    class _NoopClient:
        async def complete(self, request):
            return LLMResponse(text="无变更。", model="m1")

    svc = AutoDreamService(
        get_config=_make_config,
        get_store=lambda: store,
        chat_archive=archive,
        history_query=hq,
        subagent_runner=SubAgentRunner(),
        get_profile_service=lambda: p_svc,
        build_provider_client_fn=lambda provider, **kw: _NoopClient(),
        now_fn=lambda: 12_000.0,
    )
    normal_rerun = await svc.run_group_once(G1, trigger_kind="manual", rescan_tail=False)
    assert normal_rerun["scanned_messages"] == 0
    tail_rerun = await svc.run_group_once(G1, trigger_kind="manual", rescan_tail=True)
    assert tail_rerun["scanned_messages"] == 4
    assert store.get_auto_dream_state(G1)["last_archive_id"] >= 5


# ── 6. SubAgentRunner.run(run_id=...) & usage_store.epoch_series Zero Ghost Sawtooth ──


@pytest.mark.asyncio
async def test_auto_dream_usage_run_id_and_epoch_series_no_ghost_sawtooth(
    tmp_path: Path, monkeypatch
):
    usage_db = LLMUsageStore(tmp_path / "llm_usage.db")
    monkeypatch.setattr("quickquip.llm.usage_store.usage_store", usage_db)

    store = LLMStore(tmp_path / "llm.db")
    archive = ChatArchive(tmp_path / "chat_archive.db")
    hq = HistoryQueryService(archive)
    archive.record(
        G1, "爱丽丝", "这是一条普通聊天消息", ts=1000.0, user_id=ALICE_QQ, message_id="m1"
    )

    class _MeterRecordingClient:
        def __init__(self, provider):
            self.config = provider

        async def complete(self, request):
            resp = LLMResponse(
                text="整理完成。", model=request.model, input_tokens=200, output_tokens=30
            )
            await _record_usage(self, request, resp, 0.0, False, "ok")
            return resp

    svc = AutoDreamService(
        get_config=_make_config,
        get_store=lambda: store,
        chat_archive=archive,
        history_query=hq,
        subagent_runner=SubAgentRunner(),
        build_provider_client_fn=lambda provider, **kw: _MeterRecordingClient(provider),
        now_fn=lambda: 2000.0,
    )

    # Even if outer parent context had active epoch/envelope meters, SubAgentRunner zeros them!
    with envelope_meter(900), epoch_meter(4500), epoch_rows_meter(12):
        out = await svc.run_group_once(G1, trigger_kind="manual")

    assert out["ok"] is True
    run_id = out["run_id"]
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    hops = usage_db.list_generation_hops(run_id=run_id)
    assert len(hops) == 1
    events = usage_db.events(cutoff=cutoff, feature="subagent:auto_dream")["items"]
    assert len(events) == 1
    assert events[0]["run_id"] == run_id
    assert events[0]["envelope_tokens"] is None
    assert events[0]["epoch_history_tokens"] is None
    assert events[0]["epoch_history_rows"] is None
    # epoch_series MUST remain empty (zero ghost sawtooth from subagent:auto_dream!)
    assert usage_db.epoch_series(cutoff=cutoff, group_id=G1) == []
