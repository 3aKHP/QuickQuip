"""Unit tests for /ops/api/auto-dream/* routes, in-lock TOTP Sudo, and readonly isolation."""

from __future__ import annotations

import json
import time
from types import SimpleNamespace

import pytest

fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from quickquip.app.web import auth  # noqa: E402
from quickquip.app.web.action_queue import WebAdminActionQueue  # noqa: E402
from quickquip.app.web.routes import auto_dream as routes  # noqa: E402
from quickquip.chat.archive import ChatArchive  # noqa: E402
from quickquip.llm.config import (  # noqa: E402
    AutoDreamConfig,
    LLMConfig,
    MemberProfilesConfig,
    ProviderConfig,
    SubAgentsConfig,
)
from quickquip.llm.store import LLMStore  # noqa: E402
from quickquip.profiles.service import ProfileService  # noqa: E402
from quickquip.profiles.store import ProfileStore  # noqa: E402


def _build_client(tmp_path, monkeypatch, *, create_dbs: bool = True):
    llm_db = tmp_path / "llm.db"
    archive_db = tmp_path / "chat_archive.db"
    profiles_db = tmp_path / "member_profiles.db"
    actions_db = tmp_path / "web_admin_actions.db"

    routes._LLM_STORE_CACHE.clear()
    monkeypatch.setattr(routes, "_DB", llm_db)
    monkeypatch.setattr(routes, "_CHAT_ARCHIVE_DB_PATH", archive_db)
    monkeypatch.setattr(routes, "_MEMBER_PROFILES_DB_PATH", profiles_db)

    queue = WebAdminActionQueue(actions_db)
    monkeypatch.setattr(routes, "action_queue", queue)
    audit_calls: list[dict] = []
    monkeypatch.setattr(
        routes.audit_logger,
        "log",
        lambda _req, **kw: audit_calls.append(kw),
    )

    provider = ProviderConfig(
        id="p1",
        protocol="openai",
        base_url="https://api.example.com/v1",
        api_key_env="K",
        default_model="m1",
        models=["m1"],
    )
    cfg = LLMConfig(
        providers={"p1": provider},
        member_profiles=MemberProfilesConfig(enabled=True, archivist_write_enabled=True),
        subagents=SubAgentsConfig(enabled=True),
        auto_dream=AutoDreamConfig(
            enabled=False,
            min_new_messages=25,
            max_scan_messages=300,
            max_group_runs_per_day=2,
            max_global_runs_per_day=10,
        ),
    )
    cfg.runtime.enabled = True
    cfg.runtime.memory_enabled = True

    monkeypatch.setattr(routes, "_get_published_config", lambda: cfg)
    monkeypatch.setattr(
        routes,
        "_get_scope_settings_store",
        lambda: SimpleNamespace(list=lambda: []),
    )
    monkeypatch.setattr(
        routes,
        "_get_stats_tracker",
        lambda: SimpleNamespace(to_dict=lambda: {}),
    )

    profile_svc = None
    if create_dbs:
        p_store = ProfileStore(profiles_db)
        profile_svc = ProfileService(p_store)
    monkeypatch.setattr(
        routes,
        "_get_profile_service",
        lambda create_if_missing=False: profile_svc,
    )

    app = fastapi.FastAPI()

    @app.exception_handler(auth.WebAdminAuthError)
    async def _auth_err(_req, exc):
        return auth.auth_error_response(exc)

    app.include_router(routes.router, prefix="/ops/api")
    client = TestClient(app)
    return client, cfg, queue, audit_calls, llm_db, archive_db, profiles_db, profile_svc


def test_readonly_get_endpoints_never_create_empty_databases(tmp_path, monkeypatch):
    client, _cfg, _q, _audit, llm_db, archive_db, profiles_db, _psvc = _build_client(
        tmp_path, monkeypatch, create_dbs=False
    )

    resp_groups = client.get("/ops/api/auto-dream/groups")
    assert resp_groups.status_code == 200
    assert resp_groups.json()["groups"] == []

    resp_runs = client.get("/ops/api/auto-dream/runs")
    assert resp_runs.status_code == 200
    assert resp_runs.json() == {"total": 0, "limit": 20, "offset": 0, "items": []}

    resp_tomb = client.get("/ops/api/auto-dream/10001/tombstones")
    assert resp_tomb.status_code == 200
    assert resp_tomb.json()["items"] == []

    assert not llm_db.exists()
    assert not archive_db.exists()
    assert not profiles_db.exists()


def test_groups_list_merges_numeric_groups_and_detects_drift(tmp_path, monkeypatch):
    client, _cfg, _q, _audit, llm_db, archive_db, _profiles_db, profile_svc = _build_client(
        tmp_path, monkeypatch, create_dbs=True
    )
    store = LLMStore(llm_db)
    store.set_auto_dream_group_flag("10001", True)
    store.set_auto_dream_group_flag("private:20001", True)
    store.update_auto_dream_state(
        "10001",
        archive_uuid="old-uuid-000",
        last_archive_id=50,
        cleared_before_archive_id=10,
        last_status="completed",
    )

    archive = ChatArchive(archive_db)
    archive.record("10001", "小明", "测试消息", ts=1000.0, user_id="20001", message_id="m1")
    archive.record("10002", "小红", "另一群消息", ts=1001.0, user_id="20002", message_id="m2")
    profile_svc.store.replace_group_roles("10001", owners={"30001"}, admins=set(), now=123456.0)

    resp = client.get("/ops/api/auto-dream/groups")
    assert resp.status_code == 200
    data = resp.json()
    by_gid = {g["group_id"]: g for g in data["groups"]}
    assert "private:20001" not in by_gid
    assert set(by_gid.keys()) == {"10001", "10002"}

    g1 = by_gid["10001"]
    assert g1["effective_enabled"] is True
    assert g1["explicit_flag"] is True
    assert g1["archive_uuid_drifted"] is True
    assert g1["archive_max_row_id"] >= 1
    assert g1["cleared_before_archive_id"] == 10
    assert g1["role_synced_at"] == 123456.0


def test_runs_list_and_detail_with_indeterminate_mutations(tmp_path, monkeypatch):
    client, _cfg, _q, _audit, llm_db, _archive_db, _profiles_db, _psvc = _build_client(
        tmp_path, monkeypatch, create_dbs=True
    )
    store = LLMStore(llm_db)
    store.create_auto_dream_run(
        run_id="dr_run00000000000000000001",
        group_id="10001",
        trigger_kind="manual",
        dry_run=False,
        started_at=1000.0,
    )
    store.update_auto_dream_run(
        "dr_run00000000000000000001",
        status="failed",
        member_created=1,
        summary_text="整理了 1 条",
        error_code="interrupted_by_restart",
        finished_at=1010.0,
    )
    mut1 = store.create_auto_dream_mutation(
        run_id="dr_run00000000000000000001",
        seq=1,
        group_id="10001",
        target_domain="memory",
        action="create",
        target_id="1",
        after_json=json.dumps({"id": 1, "content": "群约"}, ensure_ascii=False),
        evidence_refs=["hr1.abcd1234.10"],
        reason="群约补录",
        applied=True,
    )
    mut2 = store.create_auto_dream_mutation(
        run_id="dr_run00000000000000000001",
        seq=2,
        group_id="10001",
        target_domain="member_fact",
        action="create",
        target_id="pending",
        member_id="mem_1",
        applied=False,
    )
    store.update_auto_dream_mutation_revert(
        mut2,
        revert_status="failed",
        revert_detail="indeterminate_before_commit_ack",
    )
    assert mut1 > 0

    # Private scope filter rejected with 422
    assert client.get("/ops/api/auto-dream/runs?group_id=private:20001").status_code == 422

    # List filter works
    res_list = client.get("/ops/api/auto-dream/runs?group_id=10001&status=failed&dry_run=false")
    assert res_list.status_code == 200
    assert res_list.json()["total"] == 1

    # Detail returns indeterminate_mutations count & parsed snapshots
    res_detail = client.get("/ops/api/auto-dream/runs/dr_run00000000000000000001")
    assert res_detail.status_code == 200
    payload = res_detail.json()
    assert payload["run"]["member_created"] == 1
    assert payload["indeterminate_mutations"] == 1
    assert len(payload["mutations"]) == 2
    assert payload["mutations"][0]["after"]["content"] == "群约"
    assert payload["mutations"][0]["evidence_refs"] == ["hr1.abcd1234.10"]
    assert payload["mutations"][1]["indeterminate"] is True

    # Unknown run -> 404
    assert client.get("/ops/api/auto-dream/runs/dr_missing").status_code == 404


def test_trigger_validates_scope_range_domains_and_enqueues_non_coalesced(tmp_path, monkeypatch):
    client, cfg, queue, audit_calls, _llm_db, _archive_db, _profiles_db, _psvc = _build_client(
        tmp_path, monkeypatch, create_dbs=True
    )

    # private:* rejected with 422
    assert (
        client.post("/ops/api/auto-dream/private:20001/trigger", json={"dry_run": True}).status_code
        == 422
    )
    # max_scan_messages out of 20..1000 rejected with 422
    assert (
        client.post("/ops/api/auto-dream/10001/trigger", json={"max_scan_messages": 10}).status_code
        == 422
    )
    resp_high = client.post("/ops/api/auto-dream/10001/trigger", json={"max_scan_messages": 2000})
    assert resp_high.status_code == 422

    # Valid trigger returns 202 & enqueues non-coalesced auto_dream_now
    r1 = client.post(
        "/ops/api/auto-dream/10001/trigger",
        json={"dry_run": True, "rescan_tail": True, "max_scan_messages": 150},
    )
    r2 = client.post(
        "/ops/api/auto-dream/10002/trigger",
        json={"dry_run": False},
    )
    assert r1.status_code == 202
    assert r2.status_code == 202
    id1 = r1.json()["action_id"]
    id2 = r2.json()["action_id"]
    assert id1 != id2
    assert queue.get(id1)["payload"] == {
        "group_id": "10001",
        "dry_run": True,
        "rescan_tail": True,
        "max_scan_messages": 150,
    }
    assert queue.get(id2)["payload"] == {
        "group_id": "10002",
        "dry_run": False,
        "rescan_tail": False,
    }
    assert len(audit_calls) == 2

    # Both write domains disabled -> 409 disabled
    cfg.runtime.memory_enabled = False
    cfg.member_profiles.enabled = False
    r_disabled = client.post("/ops/api/auto-dream/10001/trigger", json={"dry_run": True})
    assert r_disabled.status_code == 409
    assert r_disabled.json()["status"] == "disabled"


def test_revert_enforces_entry_and_in_lock_sudo_and_maps_errors(tmp_path, monkeypatch):
    client, _cfg, _q, audit_calls, llm_db, _archive_db, _profiles_db, _psvc = _build_client(
        tmp_path, monkeypatch, create_dbs=True
    )
    store = LLMStore(llm_db)
    mem_id = store.add_memory("10001", "自动整理的群约定", writer="auto_dream", source="dream")
    after_row = store.read_memory("10001", mem_id)
    store.create_auto_dream_run(
        run_id="dr_revert00000000000000001",
        group_id="10001",
        trigger_kind="manual",
        dry_run=False,
        started_at=1000.0,
    )
    store.update_auto_dream_run(
        "dr_revert00000000000000001", status="completed", finished_at=1005.0
    )
    store.create_auto_dream_mutation(
        run_id="dr_revert00000000000000001",
        seq=1,
        group_id="10001",
        target_domain="memory",
        action="create",
        target_id=str(mem_id),
        after_json=json.dumps(after_row, ensure_ascii=False),
        applied=True,
    )

    # 1. Entry Sudo fails -> 403 and memory untouched
    monkeypatch.setattr(
        auth,
        "ensure_sudo_or_raise",
        lambda _req, fresh=False: (_ for _ in ()).throw(
            auth.WebAdminAuthError(403, "sudo_required", "Sudo elevation required")
        ),
    )
    r_denied = client.post("/ops/api/auto-dream/runs/dr_revert00000000000000001/revert")
    assert r_denied.status_code == 403
    assert store.read_memory("10001", mem_id) is not None

    # 2. Entry Sudo passes, but in-lock Sudo check fails -> 403 and memory still untouched!
    call_count = 0

    def _sudo_expire_before_commit(_req, fresh=False):
        nonlocal call_count
        assert fresh is True
        call_count += 1
        # call 1: route entry; call 2: upfront check; call 3: inside SQLite BEGIN IMMEDIATE
        if call_count >= 3:
            raise auth.WebAdminAuthError(403, "sudo_required", "Sudo expired in lock")

    monkeypatch.setattr(auth, "ensure_sudo_or_raise", _sudo_expire_before_commit)
    r_in_lock = client.post("/ops/api/auto-dream/runs/dr_revert00000000000000001/revert")
    assert r_in_lock.status_code == 403
    assert store.read_memory("10001", mem_id) is not None

    # 3. Full Sudo valid -> reverts cleanly and records audit
    sudo_calls = 0

    def _sudo_ok(_req, fresh=False):
        nonlocal sudo_calls
        assert fresh is True
        sudo_calls += 1

    monkeypatch.setattr(auth, "ensure_sudo_or_raise", _sudo_ok)
    r_ok = client.post("/ops/api/auto-dream/runs/dr_revert00000000000000001/revert")
    assert r_ok.status_code == 200
    body = r_ok.json()
    assert body["ok"] is True
    assert body["reverted"] == 1
    assert sudo_calls >= 3  # entry + upfront + in-lock
    with pytest.raises(ValueError, match="记忆不存在"):
        store.read_memory("10001", mem_id)
    assert audit_calls[-1]["action"] == "revert"

    # 4. Duplicate revert -> 409 already_reverted
    r_dup = client.post("/ops/api/auto-dream/runs/dr_revert00000000000000001/revert")
    assert r_dup.status_code == 409
    assert r_dup.json()["code"] == "already_reverted"

    # 5. Dry-run revert -> 400; missing run -> 404
    store.create_auto_dream_run(
        run_id="dr_dry00000000000000000001",
        group_id="10001",
        trigger_kind="manual",
        dry_run=True,
        started_at=1010.0,
    )
    store.update_auto_dream_run(
        "dr_dry00000000000000000001", status="completed", finished_at=1011.0
    )
    r_dry = client.post("/ops/api/auto-dream/runs/dr_dry00000000000000000001/revert")
    assert r_dry.status_code == 400
    assert client.post("/ops/api/auto-dream/runs/dr_missing/revert").status_code == 404


def test_tombstones_list_single_delete_and_sudo_clear_preserves_watermark(tmp_path, monkeypatch):
    client, _cfg, _q, audit_calls, llm_db, _archive_db, _profiles_db, _psvc = _build_client(
        tmp_path, monkeypatch, create_dbs=True
    )
    store = LLMStore(llm_db)
    store.update_auto_dream_state("10001", cleared_before_archive_id=77)
    m1 = store.add_memory("10001", "需要遗忘的旧记忆一", writer="model")
    m2 = store.add_memory("10001", "需要遗忘的旧记忆二", writer="model")
    store.delete_memory("10001", m1, version=1, deleted_by="command")
    store.delete_memory("10001", m2, version=1, deleted_by="web")

    # private:* rejected with 422
    assert client.get("/ops/api/auto-dream/private:20001/tombstones").status_code == 422

    res = client.get("/ops/api/auto-dream/10001/tombstones")
    assert res.status_code == 200
    data = res.json()
    assert data["cleared_before_archive_id"] == 77
    assert data["total"] == 2
    first_id = data["items"][0]["id"]

    # Delete single tombstone (no sudo required)
    r_del = client.delete(f"/ops/api/auto-dream/10001/tombstones/{first_id}")
    assert r_del.status_code == 200
    assert client.delete(f"/ops/api/auto-dream/10001/tombstones/{first_id}").status_code == 404

    # Clear all tombstones: fail in-lock Sudo -> tombstones rolled back!
    calls = 0

    def _fail_second_check(_req, fresh=False):
        nonlocal calls
        assert fresh is True
        calls += 1
        if calls >= 2:
            raise auth.WebAdminAuthError(403, "sudo_required", "Sudo expired in lock")

    monkeypatch.setattr(auth, "ensure_sudo_or_raise", _fail_second_check)
    r_fail = client.delete("/ops/api/auto-dream/10001/tombstones")
    assert r_fail.status_code == 403
    assert store.count_active_tombstones("10001", now=time.time()) == 1

    # Clear all tombstones with valid Sudo -> deletes remaining tombstone, keeps watermark 77
    sudo_hits = 0

    def _ok_sudo(_req, fresh=False):
        nonlocal sudo_hits
        assert fresh is True
        sudo_hits += 1

    monkeypatch.setattr(auth, "ensure_sudo_or_raise", _ok_sudo)
    r_clear = client.delete("/ops/api/auto-dream/10001/tombstones")
    assert r_clear.status_code == 200
    assert r_clear.json() == {"ok": True, "group_id": "10001", "deleted": 1}
    assert sudo_hits == 2  # entry + inside BEGIN IMMEDIATE
    assert store.count_active_tombstones("10001", now=time.time()) == 0
    assert store.get_auto_dream_state("10001")["cleared_before_archive_id"] == 77
    assert audit_calls[-1]["action"] == "clear"


def test_profile_service_none_fails_closed_for_groups_and_trigger(tmp_path, monkeypatch):
    """Regression: when member_profiles.db is absent (profile_service=None), fail closed."""
    client, cfg, _q, _audit, llm_db, _archive_db, _profiles_db, _psvc = _build_client(
        tmp_path, monkeypatch, create_dbs=False
    )
    cfg.runtime.memory_enabled = False
    cfg.member_profiles.enabled = True
    cfg.member_profiles.archivist_write_enabled = True

    store = LLMStore(llm_db)
    store.set_auto_dream_group_flag("10001", True)

    resp_groups = client.get("/ops/api/auto-dream/groups")
    assert resp_groups.status_code == 200
    g1 = next(g for g in resp_groups.json()["groups"] if g["group_id"] == "10001")
    assert g1["can_write_memory"] is False
    assert g1["can_write_profiles"] is False

    resp_trigger = client.post("/ops/api/auto-dream/10001/trigger", json={"dry_run": True})
    assert resp_trigger.status_code == 409
    assert resp_trigger.json()["status"] == "disabled"

