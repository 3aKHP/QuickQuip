"""PR 1 tests for Decision 3 profile permissions, group_role_cache, retire & revert primitives."""

from __future__ import annotations

from pathlib import Path

import pytest

from quickquip.profiles.config import GLOBAL_SCOPE_KEY
from quickquip.profiles.models import (
    ProfileConflictError,
    ProfilePermissionError,
    ProfileValidationError,
)
from quickquip.profiles.permissions import (
    ProfileActor,
    ProfileStickyLevel,
    can_edit_fact,
    compute_target_privilege_floor,
    is_protected_non_human,
)
from quickquip.profiles.service import ProfileService
from quickquip.profiles.store import ProfileStore

GID = "10001"
BOT_QQ = "999001"
GLOBAL_ADMIN_QQ = "888001"
OWNER_QQ = "777001"
ADMIN_QQ = "666001"
MEMBER_QQ = "100001"


def _auto_dream_actor() -> ProfileActor:
    return ProfileActor(
        user_id="",
        tier=ProfileStickyLevel.AUTO_DREAM,
        writer="auto_dream",
        source_kind="history_evidence",
    )


def test_role_cache_bot_self_id_and_provider_fallback(tmp_path: Path):
    store = ProfileStore(tmp_path / "member_profiles.db")

    assert store.get_bot_self_id() == ""
    store.set_bot_self_id(BOT_QQ)
    assert store.get_bot_self_id() == BOT_QQ

    assert store.get_group_roles(GID) == (set(), set())
    assert store.get_group_role_sync_time(GID) is None

    # Passive event upserts & demotion
    store.upsert_group_member_role(GID, OWNER_QQ, "owner", now=100.0)
    store.upsert_group_member_role(GID, ADMIN_QQ, "admin", now=101.0)
    assert store.get_group_roles(GID) == ({OWNER_QQ}, {ADMIN_QQ})
    assert store.get_group_role_sync_time(GID) is None  # event upsert doesn't set full sync time

    # Demoting admin to member removes row
    store.upsert_group_member_role(GID, ADMIN_QQ, "member", now=102.0)
    assert store.get_group_roles(GID) == ({OWNER_QQ}, set())

    # Full API replacement atomically replaces roles and updates synced_at
    store.replace_group_roles(GID, [OWNER_QQ], [ADMIN_QQ, OWNER_QQ], now=200.0)
    assert store.get_group_roles(GID) == ({OWNER_QQ}, {ADMIN_QQ})  # owner takes precedence
    assert store.get_group_role_sync_time(GID) == 200.0

    # ProfileService falls back to store cache when external providers are omitted
    svc = ProfileService(store, global_admins_provider=lambda: {GLOBAL_ADMIN_QQ})
    assert svc.is_target_protected_non_human(account_kind="person", qq_ids=[BOT_QQ]) is True
    assert (
        svc.is_target_protected_non_human(account_kind="special_account", qq_ids=["12345"]) is True
    )
    assert svc.is_target_protected_non_human(account_kind="person", qq_ids=[MEMBER_QQ]) is False

    assert (
        svc.target_privilege_floor(account_kind="person", qq_ids=[ADMIN_QQ], scope_key=GID)
        == ProfileStickyLevel.GROUP_ADMIN
    )
    assert (
        svc.target_privilege_floor(account_kind="person", qq_ids=[OWNER_QQ], scope_key=GID)
        == ProfileStickyLevel.GROUP_OWNER
    )
    assert (
        svc.target_privilege_floor(account_kind="person", qq_ids=[GLOBAL_ADMIN_QQ], scope_key=GID)
        == ProfileStickyLevel.GLOBAL_ADMIN
    )
    assert (
        svc.target_privilege_floor(account_kind="person", qq_ids=[MEMBER_QQ], scope_key=GID)
        == ProfileStickyLevel.AUTO_DREAM
    )


def test_decision_3_full_permission_matrix_for_auto_dream(tmp_path: Path):
    store = ProfileStore(tmp_path / "member_profiles.db")
    store.set_bot_self_id(BOT_QQ)
    store.replace_group_roles(GID, [OWNER_QQ], [ADMIN_QQ], now=500.0)

    svc = ProfileService(store, global_admins_provider=lambda: {GLOBAL_ADMIN_QQ})
    gadmin = ProfileActor(user_id=GLOBAL_ADMIN_QQ, tier=ProfileStickyLevel.GLOBAL_ADMIN)
    group_admin_actor = ProfileActor(user_id=ADMIN_QQ, tier=ProfileStickyLevel.GROUP_ADMIN)
    dream = _auto_dream_actor()

    # Pure helper assertions
    assert is_protected_non_human("special_account", [MEMBER_QQ], BOT_QQ) is True
    assert is_protected_non_human("person", [BOT_QQ], BOT_QQ) is True
    assert is_protected_non_human("person", [ADMIN_QQ], BOT_QQ) is False
    assert (
        compute_target_privilege_floor(
            account_kind="person",
            target_qq_ids=[ADMIN_QQ],
            group_admin_qqs={ADMIN_QQ},
        )
        == ProfileStickyLevel.GROUP_ADMIN
    )

    # Create members across all privilege classes
    normal_m = svc.create_member(
        GID, actor=group_admin_actor, canonical_name="普通群友", qq_ids=[MEMBER_QQ]
    )
    admin_m = svc.create_member(GID, actor=gadmin, canonical_name="群管甲", qq_ids=[ADMIN_QQ])
    owner_m = svc.create_member(GID, actor=gadmin, canonical_name="群主甲", qq_ids=[OWNER_QQ])
    gadmin_m = svc.create_member(
        GLOBAL_SCOPE_KEY, actor=gadmin, canonical_name="超管甲", qq_ids=[GLOBAL_ADMIN_QQ]
    )
    special_m = svc.create_member(
        GLOBAL_SCOPE_KEY,
        actor=gadmin,
        canonical_name="系统账号",
        account_kind="special_account",
        qq_ids=["555001"],
    )
    bot_m = svc.create_member(
        GLOBAL_SCOPE_KEY,
        actor=gadmin,
        canonical_name="机器人本体",
        account_kind="person",
        qq_ids=[BOT_QQ],
    )
    locked_m = svc.create_member(
        GID, actor=group_admin_actor, canonical_name="已锁成员", qq_ids=["100002"], locked_level=3
    )

    # 1. Editable fields & self_authored_required capability hints
    assert svc.get_editable_fields(GID, normal_m.member_id, dream)[0] == ["fact_add"]
    assert svc.is_self_authored_required(GID, normal_m.member_id, dream) is False

    for hi_member in (admin_m, owner_m, gadmin_m):
        assert svc.get_editable_fields(GID, hi_member.member_id, dream)[0] == ["fact_add"]
        assert svc.is_self_authored_required(GID, hi_member.member_id, dream) is True

    for blocked_member in (special_m, bot_m, locked_m):
        assert svc.get_editable_fields(GID, blocked_member.member_id, dream)[0] == []
        assert svc.is_self_authored_required(GID, blocked_member.member_id, dream) is False

    assert svc.get_editable_fields(GLOBAL_SCOPE_KEY, gadmin_m.member_id, dream)[0] == []

    # 2. Hard-blocked targets even when self_authored_evidence_verified=True
    for blocked_member in (special_m, bot_m, locked_m):
        with pytest.raises(ProfilePermissionError):
            svc.upsert_fact(
                GID,
                blocked_member.member_id,
                actor=dream,
                content="禁写事实",
                self_authored_evidence_verified=True,
            )

    # 3. Global scope hard-blocked
    with pytest.raises(ProfilePermissionError):
        svc.upsert_fact(
            GLOBAL_SCOPE_KEY,
            gadmin_m.member_id,
            actor=dream,
            content="禁写全局",
            self_authored_evidence_verified=True,
        )

    # 4. Identity skeleton fields hard-blocked for AUTO_DREAM
    with pytest.raises(ProfilePermissionError):
        svc.update_member_scalars(GID, normal_m.member_id, actor=dream, bio="改简介")
    with pytest.raises(ProfilePermissionError):
        svc.update_member_scalars(GID, normal_m.member_id, actor=dream, canonical_name="改名")
    with pytest.raises(ProfilePermissionError):
        svc.add_alias(GID, normal_m.member_id, "新别名", actor=dream)
    with pytest.raises(ProfilePermissionError):
        svc.add_qq_binding(GID, normal_m.member_id, "100099", actor=dream)
    # create_member by AUTO_DREAM: 0-QQ / multi-QQ / global / special / bot / existing / high-priv
    with pytest.raises(ProfileValidationError):
        svc.create_member(GID, actor=dream, canonical_name="无QQ建档")
    with pytest.raises(ProfileValidationError):
        svc.create_member(GID, actor=dream, canonical_name="多QQ建档", qq_ids=["100081", "100082"])
    with pytest.raises(ProfilePermissionError):
        svc.create_member(
            GLOBAL_SCOPE_KEY, actor=dream, canonical_name="全局建档", qq_ids=["100083"]
        )
    with pytest.raises(ProfilePermissionError):
        svc.create_member(
            GID,
            actor=dream,
            canonical_name="特殊建档",
            account_kind="special_account",
            qq_ids=["100084"],
        )
    with pytest.raises(ProfilePermissionError):
        svc.create_member(GID, actor=dream, canonical_name="Bot建档", qq_ids=[BOT_QQ])
    with pytest.raises(ProfileConflictError):
        svc.create_member(GID, actor=dream, canonical_name="重复普通建档", qq_ids=[MEMBER_QQ])
    with pytest.raises(ProfilePermissionError):
        svc.create_member(
            GID, actor=dream, canonical_name="重复特殊建档", qq_ids=["555001"]
        )

    # 5. Human target_floor >= 3 (GROUP_ADMIN / GROUP_OWNER / GLOBAL_ADMIN):
    #    requires self_authored_evidence_verified=True for add/edit, allows retire without it
    for hi_member in (admin_m, owner_m, gadmin_m):
        with pytest.raises(ProfilePermissionError, match="本人亲口发言"):
            svc.upsert_fact(
                GID,
                hi_member.member_id,
                actor=dream,
                content="他人转述的高权事实",
                self_authored_evidence_verified=False,
            )
        added = svc.upsert_fact(
            GID,
            hi_member.member_id,
            actor=dream,
            content="高权成员亲口说的事实",
            source_message_id="m_self_1",
            evidence_refs=["m_self_1"],
            self_authored_evidence_verified=True,
        )
        assert added.sticky_level == 0
        assert added.writer == "auto_dream"
        assert added.scope_key == GID

        # Edit without self-authored fails; with self-authored succeeds
        with pytest.raises(ProfilePermissionError, match="本人亲口发言"):
            svc.upsert_fact(
                GID,
                hi_member.member_id,
                actor=dream,
                fact_id=added.id,
                expected_version=added.version,
                content="他人转述修改",
                self_authored_evidence_verified=False,
            )
        edited = svc.upsert_fact(
            GID,
            hi_member.member_id,
            actor=dream,
            fact_id=added.id,
            expected_version=added.version,
            content="本人再次确认修改",
            self_authored_evidence_verified=True,
        )
        assert edited.version == 2
        assert edited.sticky_level == 0

        # Retire own group auto_dream fact succeeds (returns before, after)
        before_rec, after_rec = svc.retire_auto_dream_fact(
            GID,
            hi_member.member_id,
            edited.id,
            actor=dream,
            expected_version=edited.version,
            status="superseded",
        )
        assert before_rec.status == "active"
        assert after_rec.status == "superseded"
        assert after_rec.version == 3

    # 6. fact_writer & fact_scope_key enforcement for sticky=0 facts
    # Insert a sticky=0 migration fact in group scope directly via store
    with store.write_tx() as conn:
        legacy_fact = ProfileStore.upsert_fact_tx(
            conn,
            member_id=normal_m.member_id,
            scope_key=GID,
            content="历史导入事实",
            sticky_level=0,
            writer="migration",
            source_kind="migration",
        )
        global_dream_fact = ProfileStore.upsert_fact_tx(
            conn,
            member_id=gadmin_m.member_id,
            scope_key=GLOBAL_SCOPE_KEY,
            content="全局作用域事实",
            sticky_level=0,
            writer="auto_dream",
            source_kind="history_evidence",
        )

    assert (
        can_edit_fact(
            dream,
            legacy_fact,
            scope_key=GID,
            target_floor=ProfileStickyLevel.AUTO_DREAM,
            locked_level=0,
            is_target_self=False,
        )
        is False
    )
    with pytest.raises(ProfilePermissionError, match="本群自写"):
        svc.upsert_fact(
            GID,
            normal_m.member_id,
            actor=dream,
            fact_id=legacy_fact.id,
            content="篡改迁移事实",
        )
    with pytest.raises(ProfilePermissionError, match="本群自写"):
        svc.retire_auto_dream_fact(
            GID,
            normal_m.member_id,
            legacy_fact.id,
            actor=dream,
            expected_version=legacy_fact.version,
        )
    with pytest.raises(ProfilePermissionError, match="本群自写"):
        svc.upsert_fact(
            GID,
            gadmin_m.member_id,
            actor=dream,
            fact_id=global_dream_fact.id,
            content="篡改全局事实",
            self_authored_evidence_verified=True,
        )
    with pytest.raises(ProfilePermissionError, match="本群自写"):
        svc.retire_auto_dream_fact(
            GID,
            gadmin_m.member_id,
            global_dream_fact.id,
            actor=dream,
            expected_version=global_dream_fact.version,
        )

    # Non-auto_dream actors cannot bypass cross-scope isolation via retire_auto_dream_fact
    with store.write_tx() as conn:
        other_group_fact = ProfileStore.upsert_fact_tx(
            conn,
            member_id=gadmin_m.member_id,
            scope_key="200002",
            content="邻群事实",
            sticky_level=0,
            writer="auto_dream",
            source_kind="history_evidence",
        )
    with pytest.raises(ProfilePermissionError, match="仅允许 auto_dream"):
        svc.retire_auto_dream_fact(
            GID,
            gadmin_m.member_id,
            other_group_fact.id,
            actor=group_admin_actor,
            expected_version=other_group_fact.version,
        )
    with pytest.raises(ProfilePermissionError, match="本群自写"):
        svc.retire_auto_dream_fact(
            GID,
            gadmin_m.member_id,
            other_group_fact.id,
            actor=dream,
            expected_version=other_group_fact.version,
        )
    assert store.get_fact_record(other_group_fact.id).status == "active"

    # Normal GROUP_ADMIN actor can still edit GROUP_ADMIN target (tier 3 >= floor 3)
    svc.update_member_scalars(GID, admin_m.member_id, actor=group_admin_actor, bio="群管互改允许")
    assert svc.get_member(GID, admin_m.member_id).bio == "群管互改允许"


def test_retire_and_revert_fact_mutation_primitives(tmp_path: Path):
    store = ProfileStore(tmp_path / "member_profiles.db")
    svc = ProfileService(store)
    gadmin = ProfileActor(user_id=GLOBAL_ADMIN_QQ, tier=ProfileStickyLevel.GLOBAL_ADMIN)
    dream = _auto_dream_actor()

    member = svc.create_member(GID, actor=gadmin, canonical_name="小蓝", qq_ids=[MEMBER_QQ])

    # Create fact via auto_dream
    created = svc.upsert_fact(
        GID,
        member.member_id,
        actor=dream,
        content="喜欢吃拉面",
        source_message_id="m10",
        evidence_refs=["m10", "m11"],
    )
    rev_before = store.get_scope_revision(GID)

    # Update fact
    updated = svc.upsert_fact(
        GID,
        member.member_id,
        actor=dream,
        fact_id=created.id,
        expected_version=created.version,
        content="喜欢吃豚骨拉面",
        source_message_id="m12",
        evidence_refs=["m10", "m11", "m12"],
    )
    assert updated.version == 2

    # Invalid retire status rejected
    with pytest.raises(ProfileValidationError):
        svc.retire_auto_dream_fact(
            GID,
            member.member_id,
            updated.id,
            actor=dream,
            expected_version=updated.version,
            status="stale",  # type: ignore[arg-type]
        )

    # Retire with wrong expected_version fails
    with pytest.raises(ProfileConflictError):
        svc.retire_auto_dream_fact(
            GID,
            member.member_id,
            updated.id,
            actor=dream,
            expected_version=1,
            status="deleted",
        )

    # Retire succeeds
    before_retire, after_retire = svc.retire_auto_dream_fact(
        GID,
        member.member_id,
        updated.id,
        actor=dream,
        expected_version=updated.version,
        status="deleted",
    )
    assert after_retire.status == "deleted"
    assert after_retire.version == 3

    # Revert retire -> restores active status and increments version to 4
    reverted_retire = svc.revert_fact_mutation(
        GID,
        updated.id,
        action="retire",
        expected_version=after_retire.version,
        before_snapshot={
            "content": before_retire.content,
            "category": before_retire.category,
            "fact_key": before_retire.fact_key,
            "confidence": before_retire.confidence,
            "status": before_retire.status,
            "sticky_level": before_retire.sticky_level,
            "source_message_id": before_retire.source_message_id,
            "evidence_refs": list(before_retire.evidence_refs),
            "writer": before_retire.writer,
            "source_kind": before_retire.source_kind,
            "owner_user_id": before_retire.owner_user_id,
            "last_verified_at": before_retire.last_verified_at,
        },
        restored_evidence_refs=["m11"],  # simulate m10/m12 recalled
    )
    assert reverted_retire.status == "active"
    assert reverted_retire.version == 4
    assert reverted_retire.source_message_id == "m11"
    assert reverted_retire.evidence_refs == ("m11",)

    # Revert update -> restores v1 content and bumps version to 5
    reverted_update = svc.revert_fact_mutation(
        GID,
        created.id,
        action="update",
        expected_version=reverted_retire.version,
        before_snapshot={
            "content": created.content,
            "category": created.category,
            "status": "active",
            "sticky_level": 0,
            "source_message_id": "m10",
            "evidence_refs": ["m10", "m11"],
            "writer": "auto_dream",
            "source_kind": "history_evidence",
            "owner_user_id": "",
        },
    )
    assert reverted_update.content == "喜欢吃拉面"
    assert reverted_update.version == 5

    # Revert create -> soft-deletes and bumps version to 6 & scope_revisions
    reverted_create = svc.revert_fact_mutation(
        GID,
        created.id,
        action="create",
        expected_version=reverted_update.version,
    )
    assert reverted_create.status == "deleted"
    assert reverted_create.version == 6
    assert store.get_scope_revision(GID) > rev_before

    # Reverting create again conflicts (no longer active)
    with pytest.raises(ProfileConflictError):
        svc.revert_fact_mutation(
            GID,
            created.id,
            action="create",
            expected_version=reverted_create.version,
        )


def test_auto_dream_create_member_guards_and_revert_member_create(tmp_path: Path):
    store = ProfileStore(tmp_path / "member_profiles.db")
    store.set_bot_self_id(BOT_QQ)
    store.replace_group_roles(GID, [OWNER_QQ], [ADMIN_QQ], now=500.0)
    svc = ProfileService(store, global_admins_provider=lambda: {GLOBAL_ADMIN_QQ})
    gadmin = ProfileActor(user_id=GLOBAL_ADMIN_QQ, tier=ProfileStickyLevel.GLOBAL_ADMIN)
    group_admin = ProfileActor(user_id=ADMIN_QQ, tier=ProfileStickyLevel.GROUP_ADMIN)
    dream = _auto_dream_actor()

    # Global member tombstoned/hidden in GID must STILL block auto-dream creation for its QQ
    hidden_global = svc.create_member(
        GLOBAL_SCOPE_KEY, actor=gadmin, canonical_name="隐藏全局成员", qq_ids=["200010"]
    )
    svc.delete_member(GID, hidden_global.member_id, actor=group_admin)
    assert svc.get_member_by_qq(GID, "200010", include_hidden=False) is None
    with pytest.raises(ProfileConflictError):
        svc.create_member(
            GID, actor=dream, canonical_name="试图覆盖隐藏成员", qq_ids=["200010"]
        )

    # High-privilege unregistered target requires self_authored_evidence_verified=True
    with pytest.raises(ProfilePermissionError, match="本人亲口发言"):
        svc.create_member(
            GID,
            actor=dream,
            canonical_name="未建档群管",
            qq_ids=[ADMIN_QQ],
            self_authored_evidence_verified=False,
        )
    created_admin = svc.create_member(
        GID,
        actor=dream,
        canonical_name="未建档群管",
        qq_ids=[ADMIN_QQ],
        aliases=["管哥"],
        self_authored_evidence_verified=True,
    )
    assert created_admin.version == 1
    assert created_admin.name_sticky_level == 0
    assert created_admin.qq_ids == (ADMIN_QQ,)
    assert created_admin.aliases == ("管哥",)

    # Revert fails when an active fact still exists on the member
    fact = svc.upsert_fact(
        GID,
        created_admin.member_id,
        actor=dream,
        content="本人说过喜欢喝美式",
        self_authored_evidence_verified=True,
    )
    with pytest.raises(ProfileConflictError):
        svc.revert_member_create(GID, created_admin.member_id, expected_version=1)

    # Soft-delete the fact, then add an external alias -> still conflicts
    svc.revert_fact_mutation(GID, fact.id, action="create", expected_version=fact.version)
    svc.add_alias(GID, created_admin.member_id, "人工加别名", actor=group_admin)
    with pytest.raises(ProfileConflictError):
        svc.revert_member_create(GID, created_admin.member_id, expected_version=1)

    # Clean create -> clean revert soft-deletes member, releases QQ & aliases, bumps revision
    new_m = svc.create_member(
        GID,
        actor=dream,
        canonical_name="活跃新人小周",
        bio="周末打羽毛球",
        qq_ids=["200099"],
        aliases=["小周"],
        evidence_refs=["m_self_99"],
    )
    rev_before = store.get_scope_revision(GID)
    reverted = svc.revert_member_create(GID, new_m.member_id, expected_version=new_m.version)
    assert reverted.status == "deleted"
    assert reverted.version == 2
    assert store.get_scope_revision(GID) > rev_before
    assert svc.get_member_by_qq(GID, "200099", include_hidden=True) is None

    # Released QQ can now be cleanly re-created
    recreated = svc.create_member(
        GID, actor=dream, canonical_name="活跃新人小周二号", qq_ids=["200099"]
    )
    assert recreated.qq_ids == ("200099",)
