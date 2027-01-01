"""Web Admin 成员档案管理路由、体上限、YAML DoS、撤回过滤与锁内 TOTP Sudo 测试。"""

from __future__ import annotations

import json
from pathlib import Path
import time
import types

import pytest

fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from quickquip.app.web import app as web_app  # noqa: E402
from quickquip.app.web import auth as web_auth  # noqa: E402
from quickquip.app.web.auth_credentials import commit_totp_init  # noqa: E402
from quickquip.app.web.routes import member_profiles as mp_routes  # noqa: E402
from quickquip.app.web.totp import (  # noqa: E402
    compute_totp,
    decode_secret_b32,
    generate_secret_b32,
    time_step_for_timestamp,
)
from quickquip.chat.archive import ChatArchive  # noqa: E402
from quickquip.chat.message_stats import GroupStatsTracker  # noqa: E402
from quickquip.profiles.permissions import ProfileActor, ProfileStickyLevel  # noqa: E402
from quickquip.profiles.service import ProfileService  # noqa: E402
from quickquip.profiles.store import ProfileStore  # noqa: E402

_ORIGIN = {"Origin": "http://localhost"}


def _admin_actor() -> ProfileActor:
    return ProfileActor(
        user_id="web_admin",
        tier=ProfileStickyLevel.GLOBAL_ADMIN,
        writer="web",
        source_kind="manual",
    )


def _bypass_auth(app):
    for dep in web_auth.protected_dependencies:
        app.dependency_overrides[dep.dependency] = lambda: None


@pytest.fixture
def mp_env(monkeypatch, tmp_path: Path):
    store = ProfileStore(tmp_path / "member_profiles.db")
    admin_qqs: set[str] = {"99999"}
    bot_id_holder = {"id": "88888"}
    svc = ProfileService(
        store,
        bot_self_id_provider=lambda: bot_id_holder["id"],
        global_admins_provider=lambda: set(admin_qqs),
    )
    tracker = GroupStatsTracker()
    audit_events: list[dict] = []

    archive_holder: dict[str, ChatArchive | None] = {"archive": None}

    def _fake_get_chat_archive():
        if archive_holder["archive"] is not None:
            return archive_holder["archive"]
        # Lightweight proxy pointing at non-existent DB without creating it
        inst = object.__new__(ChatArchive)
        inst.db_path = tmp_path / "chat_archive.db"
        inst._unavailable = False
        return inst

    monkeypatch.setattr(mp_routes, "_get_profile_service", lambda: svc)
    monkeypatch.setattr(mp_routes, "_get_stats_tracker", lambda: tracker)
    monkeypatch.setattr(
        mp_routes,
        "_get_scope_settings_store",
        lambda: types.SimpleNamespace(list=lambda: [{"group_id": "20002"}]),
    )
    monkeypatch.setattr(mp_routes, "_get_chat_archive", _fake_get_chat_archive)
    monkeypatch.setattr(
        mp_routes.audit_logger,
        "log",
        lambda *args, **kwargs: audit_events.append(kwargs),
    )
    monkeypatch.setattr(
        "quickquip.llm.client_fingerprints.catalog.get_catalog", lambda: None
    )
    from quickquip.app import message_pipeline

    monkeypatch.setattr(message_pipeline.tieba_service, "load", lambda: None)

    app = web_app.create_app()
    return types.SimpleNamespace(
        app=app,
        store=store,
        svc=svc,
        tracker=tracker,
        admin_qqs=admin_qqs,
        bot_id_holder=bot_id_holder,
        audit_events=audit_events,
        archive_holder=archive_holder,
        tmp_path=tmp_path,
    )


@pytest.fixture
def sudo_mp_env(monkeypatch, tmp_path: Path):
    state_dir = tmp_path / "web-state"
    state_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("QUICKQUIP_WEB_ADMIN_STATE_DIR", str(state_dir))
    monkeypatch.setenv("WEB_ADMIN_PASSWORD", "admin-pass-123")
    monkeypatch.delenv("WEB_ADMIN_STEP_UP_REQUIRED", raising=False)
    monkeypatch.setattr(web_auth, "load_web_env", lambda: None)
    monkeypatch.setattr("quickquip.app.web.settings.load_web_env", lambda: None)
    web_auth._session_store.cache_clear()
    with web_auth._login_lock:
        web_auth._login_fails.clear()
        web_auth._login_bans.clear()
    with web_auth._totp_ip_lock:
        web_auth._totp_ip_fails.clear()
        web_auth._totp_ip_bans.clear()

    secret_b32 = generate_secret_b32()
    commit_totp_init(
        state_dir,
        session_store=web_auth._session_store(),
        expected_generation=0,
        secret_b32=secret_b32,
    )

    store = ProfileStore(tmp_path / "member_profiles.db")
    admin_qqs: set[str] = {"99999"}
    svc = ProfileService(
        store,
        bot_self_id_provider=lambda: "88888",
        global_admins_provider=lambda: set(admin_qqs),
    )
    tracker = GroupStatsTracker()
    audit_events: list[dict] = []

    monkeypatch.setattr(mp_routes, "_get_profile_service", lambda: svc)
    monkeypatch.setattr(mp_routes, "_get_stats_tracker", lambda: tracker)
    monkeypatch.setattr(
        mp_routes,
        "_get_scope_settings_store",
        lambda: types.SimpleNamespace(list=lambda: []),
    )
    def _fake_sudo_chat_archive():
        inst = object.__new__(ChatArchive)
        inst.db_path = tmp_path / "chat_archive.db"
        inst._unavailable = False
        return inst

    monkeypatch.setattr(mp_routes, "_get_chat_archive", _fake_sudo_chat_archive)
    monkeypatch.setattr(
        mp_routes.audit_logger,
        "log",
        lambda *args, **kwargs: audit_events.append(kwargs),
    )
    monkeypatch.setattr(
        "quickquip.llm.client_fingerprints.catalog.get_catalog", lambda: None
    )
    from quickquip.app import message_pipeline

    monkeypatch.setattr(message_pipeline.tieba_service, "load", lambda: None)

    app = web_app.create_app()
    client = TestClient(app, base_url="http://localhost")

    def login(*, with_sudo: bool = False) -> None:
        payload: dict[str, str] = {"password": "admin-pass-123"}
        if with_sudo:
            step = time_step_for_timestamp(time.time())
            payload["totp_code"] = compute_totp(decode_secret_b32(secret_b32), step)
        resp = client.post("/ops/api/auth/login", json=payload, headers=_ORIGIN)
        assert resp.status_code == 200, resp.text

    def elevate_sudo() -> None:
        step = time_step_for_timestamp(time.time())
        code = compute_totp(decode_secret_b32(secret_b32), step)
        resp = client.post(
            "/ops/api/auth/sudo",
            json={"method": "totp", "code": code},
            headers=_ORIGIN,
        )
        assert resp.status_code == 200, resp.text

    def revoke_sudo() -> None:
        resp = client.post("/ops/api/auth/sudo/revoke", headers=_ORIGIN)
        assert resp.status_code == 200, resp.text

    try:
        yield types.SimpleNamespace(
            app=app,
            client=client,
            store=store,
            svc=svc,
            admin_qqs=admin_qqs,
            audit_events=audit_events,
            login=login,
            elevate_sudo=elevate_sudo,
            revoke_sudo=revoke_sudo,
        )
    finally:
        client.close()
        web_auth._session_store.cache_clear()


class TestBodyLimitsAndYamlSecurity:
    def test_import_body_limit_is_512kib(self):
        assert web_app._body_limit_for_path("/ops/api/member-profiles/import") == 512 * 1024
        assert web_app._body_limit_for_path("/ops/api/member-profiles/import/") == 512 * 1024
        assert (
            web_app._body_limit_for_path("/ops/api/member-profiles/import/preview") == 512 * 1024
        )

    def test_content_length_over_512kib_returns_413(self, mp_env):
        _bypass_auth(mp_env.app)
        oversized = json.dumps(
            {"scope": "global", "mode": "merge", "yaml": "a" * (512 * 1024 + 128)}
        ).encode("utf-8")
        with TestClient(mp_env.app, base_url="http://localhost") as client:
            r_prev = client.post(
                "/ops/api/member-profiles/import/preview",
                content=oversized,
                headers={"Content-Type": "application/json"},
            )
            r_imp = client.post(
                "/ops/api/member-profiles/import",
                content=oversized,
                headers={"Content-Type": "application/json"},
            )
        assert r_prev.status_code == 413
        assert r_imp.status_code == 413

    async def test_streamed_body_over_512kib_returns_413(self, mp_env):
        _bypass_auth(mp_env.app)
        chunks = [b'{"scope":"global","mode":"merge","yaml":"'] + [
            b"x" * (64 * 1024) for _ in range(9)
        ] + [b'"}']
        idx = 0

        async def receive():
            nonlocal idx
            if idx < len(chunks):
                chunk = chunks[idx]
                idx += 1
                return {"type": "http.request", "body": chunk, "more_body": idx < len(chunks)}
            return {"type": "http.request", "body": b"", "more_body": False}

        messages: list[dict] = []

        async def send(msg):
            messages.append(msg)

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/ops/api/member-profiles/import/preview",
            "raw_path": b"/ops/api/member-profiles/import/preview",
            "query_string": b"",
            "headers": [
                (b"host", b"localhost"),
                (b"content-type", b"application/json"),
                (b"transfer-encoding", b"chunked"),
            ],
            "client": ("127.0.0.1", 12345),
            "server": ("localhost", 80),
        }
        await mp_env.app(scope, receive, send)
        start = next(m for m in messages if m["type"] == "http.response.start")
        assert start["status"] == 413

    def test_yaml_anchor_billion_laughs_rejected_with_400(self, mp_env):
        _bypass_auth(mp_env.app)
        bomb = (
            "schema_version: 2\n"
            "scope: global\n"
            "members:\n"
            "  - &base\n"
            "    canonical_name: 炸弹\n"
            "  - *base\n"
        )
        with TestClient(mp_env.app, base_url="http://localhost") as client:
            resp = client.post(
                "/ops/api/member-profiles/import/preview",
                json={"scope": "global", "mode": "merge", "yaml": bomb},
            )
        assert resp.status_code == 400


class TestScopesListDetailAndFieldReset:
    def test_scopes_merge_and_effective_dto_contract(self, mp_env):
        _bypass_auth(mp_env.app)
        mp_env.tracker.record_message("10001", "11111", "张三")
        mp_env.store.set_group_flags("30003", enabled=True)

        g_member = mp_env.svc.create_member(
            "global",
            actor=_admin_actor(),
            canonical_name="张三",
            bio="全局简介",
            qq_ids=["11111", "11112"],
            aliases=["老张"],
            locked_level=3,
        )
        mp_env.svc.upsert_fact(
            "global",
            g_member.member_id,
            actor=_admin_actor(),
            content="擅长 Python",
            category="trait",
        )
        mp_env.svc.create_member(
            "10001",
            actor=_admin_actor(),
            canonical_name="群内独有",
            qq_ids=["22222"],
        )

        with TestClient(mp_env.app, base_url="http://localhost") as client:
            scopes_resp = client.get("/ops/api/member-profiles/scopes")
            assert scopes_resp.status_code == 200
            scopes = scopes_resp.json()["scopes"]
            scope_keys = [s["scope"] for s in scopes]
            assert scope_keys[0] == "global"
            assert scopes[0]["global"] is True
            assert scopes[0]["label"] == "全局档案"
            assert scopes[0]["member_count"] == 1
            assert set(scope_keys[1:]) == {"10001", "20002", "30003"}
            by_scope = {s["scope"]: s for s in scopes}
            assert by_scope["10001"]["member_count"] == 2

            # Global view: inherited must be None
            g_list = client.get("/ops/api/member-profiles?scope=global")
            assert g_list.status_code == 200
            g_body = g_list.json()
            assert g_body["scope"] == "global"
            assert g_body["total"] == 1
            item = g_body["items"][0]
            expected_keys = {
                "id",
                "owner_scope",
                "view_scope",
                "account_kind",
                "canonical_name",
                "bio",
                "status",
                "version",
                "override_version",
                "has_override",
                "is_override_deleted",
                "is_hidden_in_scope",
                "inherited",
                "locked_level",
                "name_sticky_level",
                "bio_sticky_level",
                "qq_ids",
                "primary_qq",
                "qq_bindings",
                "aliases",
                "facts",
                "active_fact_count",
                "writer",
                "source_kind",
                "created_at",
                "updated_at",
            }
            assert expected_keys.issubset(item.keys())
            assert item["inherited"] is None
            assert item["primary_qq"] == "11111"
            assert item["active_fact_count"] == 1
            assert item["writer"] == "web"
            assert item["source_kind"] == "manual"

            # Group view of global member: inherited populated
            detail = client.get(
                f"/ops/api/member-profiles/{g_member.member_id}?scope=10001"
            )
            assert detail.status_code == 200
            m = detail.json()["member"]
            assert m["owner_scope"] == "global"
            assert m["view_scope"] == "10001"
            assert m["inherited"] == {
                "canonical_name": "张三",
                "bio": "全局简介",
                "locked_level": 3,
                "canonical_name_overridden": False,
                "bio_overridden": False,
                "locked_level_overridden": False,
            }

            # PATCH overrides canonical_name, bio, locked_level atomically
            patched = client.patch(
                f"/ops/api/member-profiles/{g_member.member_id}",
                json={
                    "scope": "10001",
                    "expected_version": m["version"],
                    "canonical_name": "张老板",
                    "bio": "群内简介",
                    "locked_level": 4,
                },
            )
            assert patched.status_code == 200, patched.text
            pm = patched.json()["member"]
            assert pm["canonical_name"] == "张老板"
            assert pm["bio"] == "群内简介"
            assert pm["locked_level"] == 4
            assert pm["override_version"] == 1
            assert pm["has_override"] is True
            assert pm["inherited"]["canonical_name_overridden"] is True
            assert pm["inherited"]["bio_overridden"] is True
            assert pm["inherited"]["locked_level_overridden"] is True

            # Stale version -> 409 version_conflict
            stale = client.patch(
                f"/ops/api/member-profiles/{g_member.member_id}",
                json={"scope": "10001", "expected_version": 99, "bio": "stale"},
            )
            assert stale.status_code == 409
            assert stale.json()["code"] == "version_conflict"

            # Explicit null resets ONLY bio & locked_level; canonical_name stays overridden
            reset_partial = client.patch(
                f"/ops/api/member-profiles/{g_member.member_id}",
                json={
                    "scope": "10001",
                    "expected_version": pm["version"],
                    "bio": None,
                    "locked_level": None,
                },
            )
            assert reset_partial.status_code == 200, reset_partial.text
            rm = reset_partial.json()["member"]
            assert rm["canonical_name"] == "张老板"
            assert rm["bio"] == "全局简介"
            assert rm["locked_level"] == 3
            assert rm["inherited"]["canonical_name_overridden"] is True
            assert rm["inherited"]["bio_overridden"] is False
            assert rm["inherited"]["locked_level_overridden"] is False

            # reset-override restores everything
            full_reset = client.post(
                f"/ops/api/member-profiles/{g_member.member_id}/reset-override",
                json={"scope": "10001"},
            )
            assert full_reset.status_code == 200
            fr = full_reset.json()["member"]
            assert fr["canonical_name"] == "张三"
            assert fr["has_override"] is False
            assert fr["override_version"] is None

    def test_status_filters_active_hidden_and_all(self, mp_env):
        _bypass_auth(mp_env.app)
        m1 = mp_env.svc.create_member(
            "global", actor=_admin_actor(), canonical_name="正常人", qq_ids=["10001"]
        )
        m2 = mp_env.svc.create_member(
            "global", actor=_admin_actor(), canonical_name="墓碑隐藏", qq_ids=["10002"]
        )
        m3 = mp_env.svc.create_member(
            "global", actor=_admin_actor(), canonical_name="零QQ隐藏", qq_ids=["10003"]
        )
        mp_env.svc.delete_member("50001", m2.member_id, actor=_admin_actor())
        mp_env.svc.remove_qq_binding("50001", m3.member_id, "10003", actor=_admin_actor())

        with TestClient(mp_env.app, base_url="http://localhost") as client:
            active = client.get("/ops/api/member-profiles?scope=50001&status=active").json()
            assert [i["id"] for i in active["items"]] == [m1.member_id]

            hidden = client.get("/ops/api/member-profiles?scope=50001&status=hidden").json()
            hidden_by_id = {i["id"]: i for i in hidden["items"]}
            assert set(hidden_by_id.keys()) == {m2.member_id, m3.member_id}
            assert hidden_by_id[m2.member_id]["is_override_deleted"] is True
            assert hidden_by_id[m2.member_id]["is_hidden_in_scope"] is True
            assert hidden_by_id[m3.member_id]["is_override_deleted"] is False
            assert hidden_by_id[m3.member_id]["is_hidden_in_scope"] is True

            all_items = client.get("/ops/api/member-profiles?scope=50001&status=all").json()
            assert all_items["total"] == 3


class TestSubResourcesCrud:
    def test_qqs_aliases_facts_crud_and_errors(self, mp_env):
        _bypass_auth(mp_env.app)
        with TestClient(mp_env.app, base_url="http://localhost") as client:
            created = client.post(
                "/ops/api/member-profiles",
                json={
                    "scope": "10001",
                    "canonical_name": "小明",
                    "bio": "群友",
                    "qq_ids": ["30001"],
                    "aliases": ["明明"],
                },
            )
            assert created.status_code == 201
            mid = created.json()["member"]["id"]

            # Add secondary QQ & promote to primary
            r_add = client.post(
                f"/ops/api/member-profiles/{mid}/qqs",
                json={"scope": "10001", "qq_id": "30002", "is_primary": False},
            )
            assert r_add.status_code == 200
            assert r_add.json()["member"]["primary_qq"] == "30001"

            r_prim = client.put(
                f"/ops/api/member-profiles/{mid}/qqs/30002/primary",
                json={"scope": "10001"},
            )
            assert r_prim.status_code == 200
            assert r_prim.json()["member"]["primary_qq"] == "30002"

            # Remove QQ
            r_del_qq = client.delete(
                f"/ops/api/member-profiles/{mid}/qqs/30001?scope=10001"
            )
            assert r_del_qq.status_code == 200
            assert r_del_qq.json()["member"]["qq_ids"] == ["30002"]

            # Aliases add/reject wildcard/remove (verify structured MemberAliasRecord objects)
            r_add_a = client.post(
                f"/ops/api/member-profiles/{mid}/aliases",
                json={"scope": "10001", "alias": "阿明"},
            )
            assert r_add_a.status_code == 200
            added_aliases = r_add_a.json()["member"]["aliases"]
            assert any(
                a["alias"] == "阿明"
                and a["status"] == "active"
                and a["scope_key"] == "10001"
                and isinstance(a["id"], int)
                for a in added_aliases
            )
            assert (
                client.post(
                    f"/ops/api/member-profiles/{mid}/aliases",
                    json={"scope": "10001", "alias": "明*星"},
                ).status_code
                == 400
            )
            r_del_a = client.delete(
                f"/ops/api/member-profiles/{mid}/aliases/阿明?scope=10001"
            )
            assert r_del_a.status_code == 200
            assert "阿明" not in [a["alias"] for a in r_del_a.json()["member"]["aliases"]]

            # Facts create / patch (preserving category when omitted) / conflict / delete
            r_f = client.post(
                f"/ops/api/member-profiles/{mid}/facts",
                json={
                    "scope": "10001",
                    "content": "喜欢喝咖啡",
                    "category": "preference",
                    "fact_key": "drink",
                },
            )
            assert r_f.status_code == 200
            fid = r_f.json()["fact"]["id"]
            assert r_f.json()["fact"]["category"] == "preference"

            r_fp = client.patch(
                f"/ops/api/member-profiles/{mid}/facts/{fid}",
                json={
                    "scope": "10001",
                    "expected_version": 1,
                    "content": "只喝冰美式",
                },
            )
            assert r_fp.status_code == 200
            assert r_fp.json()["fact"]["category"] == "preference"
            assert r_fp.json()["fact"]["version"] == 2

            r_fc = client.patch(
                f"/ops/api/member-profiles/{mid}/facts/{fid}",
                json={"scope": "10001", "expected_version": 1, "content": "冲突"},
            )
            assert r_fc.status_code == 409

            r_fd = client.delete(
                f"/ops/api/member-profiles/{mid}/facts/{fid}?scope=10001&expected_version=2"
            )
            assert r_fd.status_code == 200
            assert r_fd.json()["member"]["active_fact_count"] == 0

        assert len(mp_env.audit_events) >= 7


class TestDiscoveryAndRecalledFilter:
    def test_discovery_filters_bound_secondary_special_and_bot(self, mp_env):
        _bypass_auth(mp_env.app)
        # Bound primary (10001) + secondary (10002)
        mp_env.svc.create_member(
            "60001", actor=_admin_actor(), canonical_name="已建档", qq_ids=["10001", "10002"]
        )
        # Global special account (10003)
        mp_env.svc.create_member(
            "global",
            actor=_admin_actor(),
            canonical_name="官方号",
            account_kind="special_account",
            qq_ids=["10003"],
        )
        for uid, name, count in (
            ("10001", "主号", 20),
            ("10002", "小号", 18),
            ("10003", "官方号", 15),
            ("88888", "Bot自己", 50),
            ("20001", "高频未建档", 30),
            ("20002", "中频未建档", 8),
            ("20003", "低频路人", 2),
        ):
            for _ in range(count):
                mp_env.tracker.record_message("60001", uid, name)

        with TestClient(mp_env.app, base_url="http://localhost") as client:
            assert (
                client.get("/ops/api/member-profiles/discovery?scope=global").status_code
                == 422
            )
            resp = client.get("/ops/api/member-profiles/discovery?scope=60001&min_messages=5")
            assert resp.status_code == 200
            items = resp.json()["items"]
            assert [i["qq_id"] for i in items] == ["20001", "20002"]
            assert items[0]["msg_count"] == 30
            assert items[0]["display_name"] == "高频未建档"

            filtered = client.get(
                "/ops/api/member-profiles/discovery?scope=60001&min_messages=5&q=中频"
            ).json()
            assert [i["qq_id"] for i in filtered["items"]] == ["20002"]

    def test_recent_messages_never_leaks_recalled_and_handles_missing_db(self, mp_env):
        _bypass_auth(mp_env.app)
        db_path = mp_env.tmp_path / "chat_archive.db"
        assert not db_path.exists()

        with TestClient(mp_env.app, base_url="http://localhost") as client:
            # Reject invalid inputs with 422
            assert (
                client.get(
                    "/ops/api/member-profiles/discovery/global/20001/recent-messages"
                ).status_code
                == 422
            )
            assert (
                client.get(
                    "/ops/api/member-profiles/discovery/60001/notqq/recent-messages"
                ).status_code
                == 422
            )
            assert (
                client.get(
                    "/ops/api/member-profiles/discovery/60001/20001/recent-messages?limit=11"
                ).status_code
                == 422
            )
            assert (
                client.get(
                    "/ops/api/member-profiles/discovery/60001/20001/recent-messages?limit=0"
                ).status_code
                == 422
            )

            # Missing DB -> empty list, DB NOT created
            empty = client.get(
                "/ops/api/member-profiles/discovery/60001/20001/recent-messages?limit=5"
            )
            assert empty.status_code == 200
            assert empty.json() == {"scope": "60001", "qq_id": "20001", "items": []}
            assert not db_path.exists()

            # Real ChatArchive with recalled message via recalled_messages table
            archive = ChatArchive(db_path)
            mp_env.archive_holder["archive"] = archive
            archive.record(
                "60001", "小王", "第一条普通消息", ts=100.0, user_id="20001", message_id="m1"
            )
            archive.record(
                "60001", "小王", "敏感已撤回秘密", ts=200.0, user_id="20001", message_id="m2"
            )
            archive.record(
                "60001", "小王", "最新普通消息", ts=300.0, user_id="20001", message_id="m3"
            )
            archive.record(
                "60001", "别人", "他人消息", ts=400.0, user_id="20002", message_id="m4"
            )
            archive.record_recall("60001", "m2")

            res = client.get(
                "/ops/api/member-profiles/discovery/60001/20001/recent-messages?limit=10"
            )
            assert res.status_code == 200
            items = res.json()["items"]
            assert [i["message_id"] for i in items] == ["m3", "m1"]
            assert all("敏感已撤回秘密" not in i["content"] for i in items)

            # Recall another message and verify immediate exclusion
            archive.record_recall("60001", "m1")
            res2 = client.get(
                "/ops/api/member-profiles/discovery/60001/20001/recent-messages?limit=10"
            )
            assert res2.status_code == 200
            assert [i["message_id"] for i in res2.json()["items"]] == ["m3"]


class TestExportImportAndClearScope:
    def test_export_preview_import_and_clear_scope(self, mp_env):
        _bypass_auth(mp_env.app)
        yaml_payload = (
            "schema_version: 2\n"
            "scope: global\n"
            "members:\n"
            "  - canonical_name: 导出测试员\n"
            "    bio: 测试简介\n"
            "    qq_ids: ['40001']\n"
            "    aliases: ['测试员']\n"
        )
        with TestClient(mp_env.app, base_url="http://localhost") as client:
            prev = client.post(
                "/ops/api/member-profiles/import/preview",
                json={"scope": "global", "mode": "merge", "yaml": yaml_payload},
            )
            assert prev.status_code == 200
            assert prev.json()["dry_run"] is True
            assert prev.json()["created"] == 1
            # Dry run must not persist
            assert client.get("/ops/api/member-profiles?scope=global").json()["total"] == 0

            committed = client.post(
                "/ops/api/member-profiles/import",
                json={"scope": "global", "mode": "merge", "yaml": yaml_payload},
            )
            assert committed.status_code == 200
            assert committed.json()["dry_run"] is False
            assert committed.json()["created"] == 1

            exp_v2 = client.get("/ops/api/member-profiles/export?scope=global&format=v2")
            assert exp_v2.status_code == 200
            assert "导出测试员" in exp_v2.json()["yaml"]
            assert exp_v2.json()["filename"].endswith(".yaml")

            exp_v1 = client.get("/ops/api/member-profiles/export?scope=global&format=v1_compat")
            assert exp_v1.status_code == 200
            assert "people:" in exp_v1.json()["yaml"]

            # Add group override & group-owned member, then clear ONLY group scope
            gid_m = client.post(
                "/ops/api/member-profiles",
                json={"scope": "70001", "canonical_name": "群独有", "qq_ids": ["40002"]},
            ).json()["member"]
            global_id = client.get("/ops/api/member-profiles?scope=global").json()["items"][0]["id"]
            client.patch(
                f"/ops/api/member-profiles/{global_id}",
                json={"scope": "70001", "expected_version": 1, "bio": "群覆盖"},
            )
            cleared = client.delete("/ops/api/member-profiles/scopes/70001")
            assert cleared.status_code == 200
            assert cleared.json() == {"ok": True, "scope": "70001", "deleted_count": 2}
            # Group-owned deleted, global member still intact with override cleared
            assert (
                client.get(f"/ops/api/member-profiles/{gid_m['id']}?scope=70001").status_code
                == 404
            )
            g_after = client.get(
                f"/ops/api/member-profiles/{global_id}?scope=70001"
            ).json()["member"]
            assert g_after["bio"] == "测试简介"
            assert g_after["has_override"] is False


class TestInLockTotpSudoEnforcement:
    def test_sudo_matrix_blocks_high_risk_and_allows_routine_group_ops(self, sudo_mp_env):
        env = sudo_mp_env
        client = env.client
        env.login(with_sudo=False)

        # Pre-seed a special_account, a global_admin-QQ member, and a normal global member
        special = env.svc.create_member(
            "global",
            actor=_admin_actor(),
            canonical_name="特殊机器人",
            account_kind="special_account",
            qq_ids=["55555"],
        )
        admin_member = env.svc.create_member(
            "global",
            actor=_admin_actor(),
            canonical_name="全局管理员",
            qq_ids=["99999"],
        )
        normal_global = env.svc.create_member(
            "global",
            actor=_admin_actor(),
            canonical_name="普通全局人",
            qq_ids=["50001"],
        )

        # 1) Routine group CRUD & dry_run preview work WITHOUT Sudo
        r_grp_create = client.post(
            "/ops/api/member-profiles",
            json={"scope": "10001", "canonical_name": "日常群友", "qq_ids": ["50002"]},
            headers=_ORIGIN,
        )
        assert r_grp_create.status_code == 201
        grp_id = r_grp_create.json()["member"]["id"]

        assert (
            client.patch(
                f"/ops/api/member-profiles/{grp_id}",
                json={"scope": "10001", "expected_version": 1, "bio": "日常更新"},
                headers=_ORIGIN,
            ).status_code
            == 200
        )
        assert (
            client.post(
                f"/ops/api/member-profiles/{grp_id}/aliases",
                json={"scope": "10001", "alias": "阿常"},
                headers=_ORIGIN,
            ).status_code
            == 200
        )
        assert (
            client.post(
                "/ops/api/member-profiles/import/preview",
                json={
                    "scope": "10001",
                    "mode": "merge",
                    "yaml": (
                        "schema_version: 2\nscope: '10001'\n"
                        "members:\n  - canonical_name: 预览\n"
                    ),
                },
                headers=_ORIGIN,
            ).status_code
            == 200
        )

        # 2) Every Sudo-gated operation MUST fail with 403 sudo_required without Sudo
        sudo_blocked_calls = [
            # Import commit
            client.post(
                "/ops/api/member-profiles/import",
                json={
                    "scope": "10001",
                    "mode": "merge",
                    "yaml": (
                        "schema_version: 2\nscope: '10001'\n"
                        "members:\n  - canonical_name: 实导\n"
                    ),
                },
                headers=_ORIGIN,
            ),
            # Clear scope
            client.delete("/ops/api/member-profiles/scopes/10001", headers=_ORIGIN),
            # Create special_account
            client.post(
                "/ops/api/member-profiles",
                json={
                    "scope": "global",
                    "canonical_name": "新特殊号",
                    "account_kind": "special_account",
                },
                headers=_ORIGIN,
            ),
            # Create global multi-QQ
            client.post(
                "/ops/api/member-profiles",
                json={
                    "scope": "global",
                    "canonical_name": "双号全局",
                    "qq_ids": ["51001", "51002"],
                },
                headers=_ORIGIN,
            ),
            # Create global with global_admin QQ
            client.post(
                "/ops/api/member-profiles",
                json={
                    "scope": "global",
                    "canonical_name": "冒充管",
                    "qq_ids": ["99999"],
                },
                headers=_ORIGIN,
            ),
            # PATCH special_account
            client.patch(
                f"/ops/api/member-profiles/{special.member_id}",
                json={"scope": "global", "expected_version": 1, "bio": "改特殊"},
                headers=_ORIGIN,
            ),
            # PATCH promoting person -> special_account
            client.patch(
                f"/ops/api/member-profiles/{normal_global.member_id}",
                json={
                    "scope": "global",
                    "expected_version": 1,
                    "account_kind": "special_account",
                },
                headers=_ORIGIN,
            ),
            # PATCH global_admin member in global scope
            client.patch(
                f"/ops/api/member-profiles/{admin_member.member_id}",
                json={"scope": "global", "expected_version": 1, "bio": "改管"},
                headers=_ORIGIN,
            ),
            # DELETE in global scope
            client.delete(
                f"/ops/api/member-profiles/{normal_global.member_id}?scope=global",
                headers=_ORIGIN,
            ),
            # DELETE special_account in group scope
            client.delete(
                f"/ops/api/member-profiles/{special.member_id}?scope=10001",
                headers=_ORIGIN,
            ),
            # DELETE global_admin member in group scope
            client.delete(
                f"/ops/api/member-profiles/{admin_member.member_id}?scope=10001",
                headers=_ORIGIN,
            ),
            # Add 2nd QQ to normal_global in global scope
            client.post(
                f"/ops/api/member-profiles/{normal_global.member_id}/qqs",
                json={"scope": "global", "qq_id": "50099"},
                headers=_ORIGIN,
            ),
            # Add alias/fact to special_account
            client.post(
                f"/ops/api/member-profiles/{special.member_id}/aliases",
                json={"scope": "global", "alias": "特号"},
                headers=_ORIGIN,
            ),
            client.post(
                f"/ops/api/member-profiles/{special.member_id}/facts",
                json={"scope": "global", "content": "特殊事实"},
                headers=_ORIGIN,
            ),
        ]
        for idx, resp in enumerate(sudo_blocked_calls):
            assert resp.status_code == 403, (
                f"case #{idx} expected 403, got {resp.status_code}: {resp.text}"
            )
            assert resp.json()["code"] == "sudo_required", f"case #{idx}: {resp.text}"

        # 3) After TOTP Sudo elevation, high-risk operations succeed
        env.elevate_sudo()
        assert (
            client.post(
                f"/ops/api/member-profiles/{normal_global.member_id}/qqs",
                json={"scope": "global", "qq_id": "50099"},
                headers=_ORIGIN,
            ).status_code
            == 200
        )
        assert (
            client.put(
                f"/ops/api/member-profiles/{normal_global.member_id}/qqs/50099/primary",
                json={"scope": "global"},
                headers=_ORIGIN,
            ).status_code
            == 200
        )
        assert (
            client.patch(
                f"/ops/api/member-profiles/{special.member_id}",
                json={"scope": "global", "expected_version": 1, "bio": "已授权修改"},
                headers=_ORIGIN,
            ).status_code
            == 200
        )
        assert (
            client.delete("/ops/api/member-profiles/scopes/10001", headers=_ORIGIN).status_code
            == 200
        )

    def test_in_lock_sudo_recheck_aborts_if_sudo_revoked_before_commit(
        self, sudo_mp_env, monkeypatch
    ):
        env = sudo_mp_env
        env.login(with_sudo=True)

        call_count = 0
        real_ensure = web_auth.ensure_sudo_or_raise

        def _revoke_on_second_call(request, *args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 2:
                # Simulate Sudo revocation/expiry between pre-check and BEGIN IMMEDIATE write lock!
                env.revoke_sudo()
            return real_ensure(request, *args, **kwargs)

        monkeypatch.setattr(web_auth, "ensure_sudo_or_raise", _revoke_on_second_call)
        resp = env.client.post(
            "/ops/api/member-profiles/import",
            json={
                "scope": "global",
                "mode": "merge",
                "yaml": "schema_version: 2\nscope: global\nmembers:\n  - canonical_name: 应回滚\n",
            },
            headers=_ORIGIN,
        )
        assert resp.status_code == 403
        assert resp.json()["code"] == "sudo_required"
        assert call_count >= 2
        assert env.svc.list_members("global") == []

    def test_concurrent_promotion_to_special_account_caught_inside_lock(
        self, sudo_mp_env, monkeypatch
    ):
        env = sudo_mp_env
        env.login(with_sudo=False)
        m = env.svc.create_member(
            "global", actor=_admin_actor(), canonical_name="原本普通人", qq_ids=["61001"]
        )
        assert m.version == 1

        # Inject a real race: when the non-Sudo PATCH enters write_tx, a concurrent
        # writer promotes the target to special_account right before the PATCH acquires
        # BEGIN IMMEDIATE, proving assert_target_allowed evaluates live state inside the lock.
        real_write_tx = env.store.write_tx
        injected = False

        def _racing_write_tx(*args, **kwargs):
            nonlocal injected
            if not injected:
                injected = True
                with real_write_tx() as race_conn:
                    race_conn.execute(
                        "UPDATE members SET account_kind = 'special_account' WHERE id = ?",
                        (m.member_id,),
                    )
            return real_write_tx(*args, **kwargs)

        monkeypatch.setattr(env.store, "write_tx", _racing_write_tx)
        resp = env.client.patch(
            f"/ops/api/member-profiles/{m.member_id}",
            json={"scope": "global", "expected_version": 1, "bio": "试图绕过"},
            headers=_ORIGIN,
        )
        assert injected is True
        assert resp.status_code == 403
        assert resp.json()["code"] == "sudo_required"
        assert env.svc.get_member("global", m.member_id).bio == ""
