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


# ── 7. Active Unregistered Member Auto-Creation, Dry-Run & Chained Revert ────


@pytest.mark.asyncio
async def test_auto_dream_active_member_creation_guards_dry_run_and_chained_revert(
    tmp_path: Path,
):
    from quickquip.llm.auto_dream.context_builder import select_unregistered_candidates
    from quickquip.llm.auto_dream.prompt import build_auto_dream_user_prompt
    from quickquip.profiles.config import GLOBAL_SCOPE_KEY

    recall = _MutableRecallChecker()
    store = LLMStore(tmp_path / "llm.db")
    archive = ChatArchive(tmp_path / "chat_archive.db")
    hq = HistoryQueryService(archive)
    p_store, p_svc, _seeded = _seed_profiles(tmp_path, recall_checker=recall)
    gadmin_actor = ProfileActor(
        user_id=GADMIN_QQ, tier=ProfileStickyLevel.GLOBAL_ADMIN, writer="web"
    )
    group_admin_actor = ProfileActor(
        user_id=ADMIN_QQ, tier=ProfileStickyLevel.GROUP_ADMIN, writer="command"
    )
    p_svc.create_member(
        GLOBAL_SCOPE_KEY,
        actor=gadmin_actor,
        canonical_name="全局系统账号",
        account_kind="special_account",
        qq_ids=["500001"],
    )

    # Seed a hidden global member (tombstoned in G1) -> MUST be excluded from candidates!
    HIDDEN_QQ = "300010"
    hidden_m = p_svc.create_member(
        GLOBAL_SCOPE_KEY, actor=gadmin_actor, canonical_name="已隐藏成员", qq_ids=[HIDDEN_QQ]
    )
    p_svc.delete_member(G1, hidden_m.member_id, actor=group_admin_actor)

    # Seed a second unregistered group admin (high-privilege candidate)
    UNREG_ADMIN_QQ = "800099"
    p_store.replace_group_roles(
        G1, owners=[OWNER_QQ], admins=[ADMIN_QQ, UNREG_ADMIN_QQ], now=10_000.0
    )

    NEW1_QQ = "300001"  # >= 3 valid msgs -> eligible normal candidate
    NEW2_QQ = "300002"  # >= 3 valid msgs -> eligible normal candidate (for max_per_run cap)
    LOW_QQ = "300003"   # only 2 valid msgs -> below threshold 3

    # Record chat history (all > cleared_before_archive_id=0)
    ts = 5000.0
    for i in range(4):
        ts += 10
        archive.record(
            G1, "小新人", f"大家好我是阿星，日常写 Go {i}", ts=ts, user_id=NEW1_QQ,
            message_id=f"mn1_{i}",
        )
    for i in range(3):
        ts += 10
        archive.record(
            G1, "二号新人", f"叫我阿月就行 {i}", ts=ts, user_id=NEW2_QQ,
            message_id=f"mn2_{i}",
        )
    for i in range(2):
        ts += 10
        archive.record(
            G1, "路人甲", f"路过冒泡 {i}", ts=ts, user_id=LOW_QQ,
            message_id=f"mlow_{i}",
        )
    for i in range(4):
        ts += 10
        archive.record(
            G1, "隐藏人", f"虽然发言多但我被隐藏了 {i}", ts=ts, user_id=HIDDEN_QQ,
            message_id=f"mhid_{i}",
        )
    for i in range(4):
        ts += 10
        archive.record(
            G1, "机器人", f"Bot 回复 {i}", ts=ts, user_id=BOT_ID,
            message_id=f"mbot_{i}",
        )
    for i in range(4):
        ts += 10
        archive.record(
            G1, "系统号", f"系统播报 {i}", ts=ts, user_id="500001",
            message_id=f"mspec_{i}",
        )
    for i in range(3):
        ts += 10
        archive.record(
            G1, "新群管", f"我是新任群管阿凯 {i}", ts=ts, user_id=UNREG_ADMIN_QQ,
            message_id=f"madm_{i}",
        )
    ts += 10
    archive.record(
        G1, "爱丽丝", "阿星是后端大佬，新群管阿凯管纪律", ts=ts, user_id=ALICE_QQ,
        message_id="malice_ref",
    )

    window_rows = archive.fetch_incremental_window(G1, 0, limit=100)
    candidates = select_unregistered_candidates(
        p_svc,
        archive,
        G1,
        window_rows,
        min_messages=3,
        after_row_id=0,
        bot_self_id=BOT_ID,
        force_self_authored_for_all=False,
    )
    cand_map = {c.qq_id: c for c in candidates}
    assert set(cand_map.keys()) == {NEW1_QQ, NEW2_QQ, UNREG_ADMIN_QQ}
    assert cand_map[NEW1_QQ].message_count == 4
    assert cand_map[NEW1_QQ].self_authored_required is False
    assert cand_map[UNREG_ADMIN_QQ].self_authored_required is True

    # Prompt renders <unregistered_active_speakers>
    prompt_text = build_auto_dream_user_prompt(
        group_id=G1,
        window_rows=window_rows,
        history_query=hq,
        bot_self_id=BOT_ID,
        unregistered_candidates=candidates,
        can_write_profiles=True,
    )
    assert "<unregistered_active_speakers>" in prompt_text
    unreg_section = prompt_text.split("<unregistered_active_speakers>", 1)[1].split(
        "</unregistered_active_speakers>", 1
    )[0]
    assert NEW1_QQ in unreg_section
    assert UNREG_ADMIN_QQ in unreg_section
    assert LOW_QQ not in unreg_section
    assert HIDDEN_QQ not in unreg_section

    # Resolve hr1 refs for specific rows
    ref_by_mid = {row["message_id"]: hq.encode_ref(row["row_id"]) for row in window_rows}
    ref_n1 = ref_by_mid["mn1_0"]
    ref_n2 = ref_by_mid["mn2_0"]
    ref_adm = ref_by_mid["madm_0"]
    ref_alice = ref_by_mid["malice_ref"]

    # 1) Toolset guardrails & dry-run preview (create member + follow-up fact preview)
    store.create_auto_dream_run(
        run_id="dr_dry_create", group_id=G1, trigger_kind="manual", dry_run=True
    )
    dry_ledger = AutoDreamRunLedger(run_id="dr_dry_create", group_id=G1, store=store, dry_run=True)
    resolver = EvidenceResolver(
        group_id=G1,
        chat_archive=archive,
        history_query=hq,
        initial_archive_uuid=archive.archive_uuid,
        bot_self_id=BOT_ID,
        recall_checker=recall,
    )
    dry_tools = AutoDreamProfileToolset(
        AutoDreamProfileToolsetDeps(
            profile_service=p_svc,
            group_id=G1,
            evidence_resolver=resolver,
            ledger=dry_ledger,
            dry_run=True,
            auto_create_members=True,
            auto_create_max_per_run=1,
            unregistered_candidates=candidates,
        )
    )

    # Non-candidate (below threshold / hidden) rejected
    res_low = json.loads(
        await dry_tools.handle_create_member(
            {
                "qq_id": LOW_QQ,
                "canonical_name": "路人甲",
                "evidence_refs": [ref_alice],
                "reason": "test",
            },
            _dummy_ctx(),
        )
    )
    assert res_low["ok"] is False and res_low["error"] == "candidate_not_eligible"

    # Normal candidate with only third-party evidence (no self-authored row) rejected
    res_no_self = json.loads(
        await dry_tools.handle_create_member(
            {
                "qq_id": NEW1_QQ,
                "canonical_name": "阿星",
                "evidence_refs": [ref_alice],
                "reason": "他人转述",
            },
            _dummy_ctx(),
        )
    )
    assert res_no_self["ok"] is False and res_no_self["error"] == "self_authored_evidence_required"

    # High-privilege candidate with mixed (self + third-party) evidence rejected
    res_adm_mixed = json.loads(
        await dry_tools.handle_create_member(
            {
                "qq_id": UNREG_ADMIN_QQ,
                "canonical_name": "阿凯",
                "evidence_refs": [ref_adm, ref_alice],
                "reason": "混合证据",
            },
            _dummy_ctx(),
        )
    )
    assert res_adm_mixed["ok"] is False
    assert res_adm_mixed["error"] == "self_authored_evidence_required"

    # Valid dry-run create succeeds with zero DB writes, and follow-up dry fact works!
    res_dry_ok = json.loads(
        await dry_tools.handle_create_member(
            {
                "qq_id": NEW1_QQ,
                "canonical_name": "阿星",
                "bio": "Go 开发者",
                "aliases": ["星星"],
                "evidence_refs": [ref_n1, ref_alice],
                "reason": "活跃新人自报称呼",
            },
            _dummy_ctx(),
        )
    )
    assert res_dry_ok["ok"] is True and res_dry_ok["dry_run"] is True
    dry_mid = res_dry_ok["member"]["member_id"]
    assert dry_mid.startswith("dry:member:new:")
    assert p_svc.get_member_by_qq(G1, NEW1_QQ) is None  # zero DB write!

    res_dry_fact = json.loads(
        await dry_tools.handle_upsert_fact(
            {
                "member_id": dry_mid,
                "content": "日常开发主力语言是 Go",
                "category": "interest",
                "evidence_refs": [ref_n1],
                "reason": "本人自述",
            },
            _dummy_ctx(),
        )
    )
    assert res_dry_fact["ok"] is True and res_dry_fact["dry_run"] is True

    # auto_create_max_per_run=1 cap enforced on second create
    res_cap = json.loads(
        await dry_tools.handle_create_member(
            {
                "qq_id": NEW2_QQ,
                "canonical_name": "阿月",
                "evidence_refs": [ref_n2],
                "reason": "超上限",
            },
            _dummy_ctx(),
        )
    )
    assert res_cap["ok"] is False and res_cap["error"] == "create_member_limit_reached"
    assert dry_ledger.counts_dict()["member_created"] == 1
    assert dry_ledger.counts_dict()["fact_created"] == 1
    store.update_auto_dream_run("dr_dry_create", status="completed", finished_at=10_100.0)

    # 2) Live end-to-end Run via AutoDreamService: create 2 members + add facts -> chained revert
    class _CreateAndFactClient:
        def __init__(self):
            self.step = 0
            self.created_ids: dict[str, str] = {}

        async def complete(self, request):
            self.step += 1
            if self.step == 1:
                return LLMResponse(
                    text="",
                    model="m1",
                    tool_calls=[
                        LLMToolCall(
                            id="c_m1",
                            name="archivist_create_member",
                            arguments_json=json.dumps({
                                "qq_id": NEW1_QQ,
                                "canonical_name": "阿星",
                                "bio": "后端开发",
                                "aliases": ["星星"],
                                "evidence_refs": [ref_n1],
                                "reason": "新人自报称呼",
                            }),
                        ),
                        LLMToolCall(
                            id="c_adm",
                            name="archivist_create_member",
                            arguments_json=json.dumps({
                                "qq_id": UNREG_ADMIN_QQ,
                                "canonical_name": "阿凯",
                                "evidence_refs": [ref_adm],
                                "reason": "群管本人自报称呼",
                            }),
                        ),
                    ],
                )
            if self.step == 2:
                m1 = p_svc.get_member_by_qq(G1, NEW1_QQ)
                m2 = p_svc.get_member_by_qq(G1, UNREG_ADMIN_QQ)
                assert m1 is not None and m2 is not None
                self.created_ids[NEW1_QQ] = m1.member_id
                self.created_ids[UNREG_ADMIN_QQ] = m2.member_id
                return LLMResponse(
                    text="",
                    model="m1",
                    tool_calls=[
                        LLMToolCall(
                            id="c_f1",
                            name="archivist_upsert_fact",
                            arguments_json=json.dumps({
                                "member_id": m1.member_id,
                                "content": "日常写 Go",
                                "category": "interest",
                                "evidence_refs": [ref_n1],
                                "reason": "本人发言提及",
                            }),
                        ),
                        LLMToolCall(
                            id="c_f2",
                            name="archivist_upsert_fact",
                            arguments_json=json.dumps({
                                "member_id": m2.member_id,
                                "content": "负责群内纪律维护",
                                "category": "role",
                                "evidence_refs": [ref_adm],
                                "reason": "群管本人说明",
                            }),
                        ),
                    ],
                )
            return LLMResponse(text="已为 2 位活跃新人建档并补充事实。", model="m1")

    cfg = _make_config()
    cfg.auto_dream.auto_create_members = True
    cfg.auto_dream.auto_create_min_messages = 3
    cfg.auto_dream.auto_create_max_per_run = 3
    client = _CreateAndFactClient()
    svc = AutoDreamService(
        get_config=lambda: cfg,
        get_store=lambda: store,
        chat_archive=archive,
        history_query=hq,
        subagent_runner=SubAgentRunner(),
        get_profile_service=lambda: p_svc,
        recall_checker=recall,
        build_provider_client_fn=lambda provider, **kw: client,
        now_fn=lambda: 10_500.0,
    )
    out = await svc.run_group_once(G1, trigger_kind="manual", dry_run=False)
    assert out["ok"] is True
    assert out["member_created"] == 2
    assert out["fact_created"] == 2
    run_id = out["run_id"]
    run_row = store.get_auto_dream_run(run_id)
    assert run_row is not None and run_row["member_created"] == 2

    m2_id = client.created_ids[UNREG_ADMIN_QQ]
    m2_live = p_svc.get_member(G1, m2_id)
    assert m2_live is not None and len(m2_live.facts) == 1

    # Simulate admin editing m2's fact before revert -> m2's fact conflicts & blocks m2 deletion,
    # while m1 (untouched) is cleanly soft-deleted and NEW1_QQ is released!
    p_svc.upsert_fact(
        G1,
        m2_id,
        actor=group_admin_actor,
        fact_id=m2_live.facts[0].id,
        expected_version=m2_live.facts[0].version,
        content="人工核实：群纪律管理员",
    )

    rep = revert_run(
        run_id,
        store=store,
        profile_service=p_svc,
        recall_checker=recall,
        actor_label="web_admin",
    )
    assert rep.reverted == 2          # m1's fact + m1 member creation
    assert rep.skipped_conflict == 2  # m2's edited fact + chained m2 member creation
    assert rep.failed == 0

    # m1 is soft-deleted & NEW1_QQ released
    assert p_svc.get_member_by_qq(G1, NEW1_QQ, include_hidden=True) is None
    # m2 is preserved with admin's edited fact intact
    m2_after = p_svc.get_member(G1, m2_id)
    assert m2_after is not None
    assert m2_after.facts[0].content == "人工核实：群纪律管理员"
    m2_outcome = next(
        o for o in rep.outcomes if o.target_domain == "member" and o.target_id == m2_id
    )
    assert m2_outcome.status == "skipped_conflict"
    assert m2_outcome.detail == "chained_after_conflict"
