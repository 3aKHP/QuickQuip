"""Web Admin 表情包路由、鉴权后置 multipart、安全 Blob、异步打标与群设置三态覆盖测试。"""

from __future__ import annotations

import io
import sqlite3
import types

from PIL import Image
import pytest

fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from quickquip.adapters.nonebot import web_admin_actions  # noqa: E402
from quickquip.app.web import app as web_app  # noqa: E402
from quickquip.app.web import auth as web_auth  # noqa: E402
from quickquip.app.web.action_queue import WebAdminAction, WebAdminActionQueue  # noqa: E402
from quickquip.app.web.routes import group_settings as gs_routes  # noqa: E402
from quickquip.app.web.routes import stickers as stickers_routes  # noqa: E402
from quickquip.stickers.config import StickersConfig  # noqa: E402
from quickquip.stickers.curator import StickerVlmVerdict  # noqa: E402
from quickquip.stickers.service import StickerService  # noqa: E402
from quickquip.stickers.store import StickerStore  # noqa: E402


def _png_bytes(
    color: tuple[int, int, int] = (20, 140, 220),
    size: tuple[int, int] = (64, 64),
) -> bytes:
    buf = io.BytesIO()
    img = Image.new("RGB", size, color)
    img.save(buf, format="PNG")
    return buf.getvalue()


def _animated_gif_bytes(frame_count: int = 4, size: tuple[int, int] = (48, 48)) -> bytes:
    frames = [
        Image.new("RGB", size, ((i * 53) % 255, (i * 97) % 255, (i * 29 + 40) % 255))
        for i in range(frame_count)
    ]
    buf = io.BytesIO()
    frames[0].save(
        buf,
        format="GIF",
        save_all=True,
        append_images=frames[1:],
        duration=80,
        loop=0,
    )
    return buf.getvalue()


@pytest.fixture
def sticker_env(monkeypatch, tmp_path):
    store = StickerStore(tmp_path / "stickers.db", tmp_path / "stickers")
    svc = StickerService(store, is_sensitive_blocked=lambda text, scope: "违禁词" in text)
    queue = WebAdminActionQueue(tmp_path / "actions.db")

    monkeypatch.setattr(stickers_routes, "_get_sticker_service", lambda: svc)
    monkeypatch.setattr(stickers_routes, "_get_action_queue", lambda: queue)
    monkeypatch.setattr(stickers_routes, "_get_stickers_config", lambda: StickersConfig())
    monkeypatch.setattr(stickers_routes.audit_logger, "log", lambda *a, **k: None)

    monkeypatch.setattr(
        "quickquip.llm.client_fingerprints.catalog.get_catalog", lambda: None
    )
    from quickquip.app import message_pipeline

    monkeypatch.setattr(message_pipeline.tieba_service, "load", lambda: None)
    monkeypatch.setattr(message_pipeline, "sticker_store", store)
    monkeypatch.setattr(message_pipeline, "sticker_service", svc)

    app = web_app.create_app()
    return types.SimpleNamespace(app=app, store=store, svc=svc, queue=queue, tmp_path=tmp_path)


def _bypass_auth(app):
    for dep in web_auth.protected_dependencies:
        app.dependency_overrides[dep.dependency] = lambda: None


class TestBodyLimitAndUnauthMultipart:
    def test_upload_body_limit_is_8mib(self):
        assert web_app._body_limit_for_path("/ops/api/stickers/upload") == 8 * 1024 * 1024

    def test_unauthenticated_large_multipart_rejected_before_parsing(
        self, sticker_env, monkeypatch
    ):
        form_called = False

        async def _forbid_form(self, *args, **kwargs):
            nonlocal form_called
            form_called = True
            raise AssertionError("request.form() must never run for unauthenticated requests")

        monkeypatch.setattr(fastapi.Request, "form", _forbid_form)

        # 6 MiB payload within 8 MiB middleware cap, without session cookie
        big_payload = b"x" * (6 * 1024 * 1024)
        with TestClient(sticker_env.app, base_url="http://localhost") as client:
            resp = client.post(
                "/ops/api/stickers/upload",
                headers={"Origin": "http://localhost"},
                files={"file": ("big.png", big_payload, "image/png")},
                data={"scope_key": "public"},
            )
        assert resp.status_code == 401
        assert form_called is False


class TestStickersUploadAndAutoTag:
    def test_upload_manual_and_auto_tag_enqueue(self, sticker_env):
        _bypass_auth(sticker_env.app)
        with TestClient(sticker_env.app, base_url="http://localhost") as client:
            # 1) Manual upload -> active immediately, no auto_tag queued
            resp1 = client.post(
                "/ops/api/stickers/upload",
                files={"file": ("cat.png", _png_bytes((20, 80, 200)), "image/png")},
                data={
                    "scope_key": "public",
                    "auto_tag": "false",
                    "label": "蓝猫",
                    "desc": "蓝色方块猫",
                    "tags": "猫, 蓝",
                    "emotion": "开心",
                    "pinned": "true",
                },
            )
            assert resp1.status_code == 201, resp1.text
            body1 = resp1.json()
            assert body1["ok"] is True
            assert body1["auto_tag_queued"] is False
            assert body1["sticker"]["status"] == "active"
            assert body1["sticker"]["label"] == "蓝猫"
            assert body1["sticker"]["display_label"] == "pub:蓝猫"
            assert body1["sticker"]["pinned"] is True

            # Duplicate upload -> 409 already_exists
            dup = client.post(
                "/ops/api/stickers/upload",
                files={"file": ("cat.png", _png_bytes((20, 80, 200)), "image/png")},
                data={"scope_key": "public", "auto_tag": "false"},
            )
            assert dup.status_code == 409
            assert dup.json()["status"] == "already_exists"

            # 2) Auto-tag upload -> uncertain + action_queue sticker_auto_tag
            resp2 = client.post(
                "/ops/api/stickers/upload",
                files={"file": ("anim.gif", _animated_gif_bytes(4), "image/gif")},
                data={"scope_key": "10001", "auto_tag": "true"},
            )
            assert resp2.status_code == 201, resp2.text
            body2 = resp2.json()
            assert body2["auto_tag_queued"] is True
            assert body2["preview_truncated"] is False
            assert body2["sticker"]["status"] == "uncertain"
            assert body2["sticker"]["label"].startswith("待打标_")

            claimed = sticker_env.queue.claim(limit=5, boot_id="boot-1")
            assert len(claimed) == 1
            assert claimed[0].action_type == "sticker_auto_tag"
            assert claimed[0].payload == {
                "sticker_id": body2["sticker"]["id"],
                "expected_version": 1,
            }

            # 3) > 5 MiB file rejected with 413
            oversized = b"\x89PNG" + b"0" * (5 * 1024 * 1024 + 1024)
            resp3 = client.post(
                "/ops/api/stickers/upload",
                files={"file": ("huge.png", oversized, "image/png")},
                data={"scope_key": "public"},
            )
            assert resp3.status_code == 413

    def test_upload_oversized_animated_skips_auto_tag(self, sticker_env):
        _bypass_auth(sticker_env.app)
        # 610-frame GIF exceeds STICKER_BUDGET.max_frames (600) -> preview_truncated=True
        long_gif = _animated_gif_bytes(frame_count=610, size=(8, 8))
        with TestClient(sticker_env.app, base_url="http://localhost") as client:
            resp = client.post(
                "/ops/api/stickers/upload",
                files={"file": ("long.gif", long_gif, "image/gif")},
                data={"scope_key": "10001", "auto_tag": "true"},
            )
        assert resp.status_code == 201, resp.text
        data = resp.json()
        assert data["preview_truncated"] is True
        assert data["auto_tag_queued"] is False
        assert sticker_env.queue.claim(limit=5, boot_id="boot-1") == []

    async def test_bot_worker_consumes_sticker_auto_tag_with_optimistic_lock(
        self, sticker_env, monkeypatch
    ):
        outcome = sticker_env.svc.collect_from_bytes(
            scope_key="10001",
            raw_bytes=_png_bytes((220, 60, 60)),
            label="待打标_12345678",
            desc="",
            tags=[],
            emotion="",
            use_when="",
            source_kind="admin_upload",
            status="uncertain",
        )
        assert outcome.sticker is not None
        sid = outcome.sticker.id

        class _FakeJudge:
            def __init__(self, get_cfg):
                pass

            async def judge_sticker(self, **kwargs):
                assert kwargs["usage_feature"] == "sticker_admin_tag"
                return StickerVlmVerdict(
                    status="accept",
                    label="红脸无语",
                    desc="红色方块表情",
                    tags=("无语", "摊手"),
                    emotion="无奈",
                    use_when="吐槽时",
                    avoid="",
                )

        monkeypatch.setattr("quickquip.llm.sticker_vlm.LLMStickerVlmJudge", _FakeJudge)
        monkeypatch.setattr(web_admin_actions, "_ensure_llm_bindings", lambda: None)
        fake_svc = types.SimpleNamespace(config=types.SimpleNamespace())
        monkeypatch.setattr(web_admin_actions, "get_llm_service", lambda: fake_svc)

        # Case 1: matching expected_version -> tags & activates
        action = WebAdminAction(
            id="act-1",
            action_type="sticker_auto_tag",
            payload={"sticker_id": sid, "expected_version": 1},
            status="running",
            created_at="",
            updated_at="",
        )
        res = await web_admin_actions._execute_runtime_action(action)
        assert res["ok"] is True
        assert res["status"] == "tagged"
        updated = sticker_env.store.get_by_id(sid)
        assert updated is not None
        assert updated.status == "active"
        assert updated.label == "红脸无语"
        assert updated.version == 2

        # Case 2: stale expected_version -> silently skips without overwriting
        stale_action = WebAdminAction(
            id="act-2",
            action_type="sticker_auto_tag",
            payload={"sticker_id": sid, "expected_version": 1},
            status="running",
            created_at="",
            updated_at="",
        )
        res2 = await web_admin_actions._execute_runtime_action(stale_action)
        assert res2["ok"] is True
        assert res2["status"] == "skipped_stale_version"
        assert sticker_env.store.get_by_id(sid).version == 2


class TestBlobSecurityHeadersAndTraversal:
    def test_blob_headers_mime_symlink_and_refcount(self, sticker_env):
        _bypass_auth(sticker_env.app)
        outcome = sticker_env.svc.collect_from_bytes(
            scope_key="public",
            raw_bytes=_png_bytes((30, 180, 90)),
            label="绿图",
            desc="绿色",
            tags=["绿"],
            emotion="开心",
            use_when="日常",
            source_kind="admin_upload",
        )
        rec = outcome.sticker
        assert rec is not None

        with TestClient(sticker_env.app, base_url="http://localhost") as client:
            # Invalid sha256 -> 422
            assert client.get("/ops/api/stickers/blobs/not-a-sha").status_code == 422
            assert client.get("/ops/api/stickers/blobs/../../etc/passwd").status_code in (404, 422)

            # Valid thumb -> 200 + strict sandbox CSP + immutable Cache-Control
            r_thumb = client.get(f"/ops/api/stickers/blobs/{rec.sha256}?variant=thumb&v=1")
            assert r_thumb.status_code == 200
            assert r_thumb.headers["content-type"] in ("image/webp", "image/jpeg")
            assert r_thumb.headers["content-disposition"] == "inline"
            assert r_thumb.headers["x-content-type-options"] == "nosniff"
            assert r_thumb.headers["content-security-policy"] == "default-src 'none'; sandbox"
            assert r_thumb.headers["cache-control"] == "private, max-age=31536000, immutable"

            # Valid original & vlm_preview
            r_orig = client.get(f"/ops/api/stickers/blobs/{rec.sha256}?variant=original")
            assert r_orig.status_code == 200
            assert r_orig.headers["content-type"] == "image/png"

            r_prev = client.get(f"/ops/api/stickers/blobs/{rec.sha256}?variant=vlm_preview&v=1")
            assert r_prev.status_code == 200
            assert r_prev.headers["content-type"] == "image/jpeg"

            # Symlink replacement -> 404
            orig_path = sticker_env.store.original_path(rec.sha256, rec.file_ext)
            secret = sticker_env.tmp_path / "secret.txt"
            secret.write_text("top-secret", encoding="utf-8")
            orig_path.unlink()
            orig_path.symlink_to(secret)
            r_sym = client.get(f"/ops/api/stickers/blobs/{rec.sha256}?variant=original")
            assert r_sym.status_code == 404

            # Disallowed extension (e.g. svg in DB) -> 415
            with sqlite3.connect(sticker_env.store.db_path) as conn:
                conn.execute(
                    "UPDATE sticker_blobs SET file_ext = 'svg' WHERE sha256 = ?",
                    (rec.sha256,),
                )
                conn.commit()
            r_svg = client.get(f"/ops/api/stickers/blobs/{rec.sha256}?variant=original")
            assert r_svg.status_code == 415

            # ref_count == 0 -> 404
            with sqlite3.connect(sticker_env.store.db_path) as conn:
                conn.execute(
                    "UPDATE sticker_blobs SET file_ext = 'png', ref_count = 0 WHERE sha256 = ?",
                    (rec.sha256,),
                )
                conn.commit()
            r_zero = client.get(f"/ops/api/stickers/blobs/{rec.sha256}?variant=thumb")
            assert r_zero.status_code == 404


class TestCrudPromoteAndNegatives:
    def test_patch_optimistic_lock_promote_conflict_and_delete_gc(self, sticker_env):
        _bypass_auth(sticker_env.app)
        rec = sticker_env.svc.collect_from_bytes(
            scope_key="10001",
            raw_bytes=_png_bytes((200, 120, 40)),
            label="橙图",
            desc="原描述",
            tags=["橙"],
            emotion="平静",
            use_when="日常",
            source_kind="tool",
            owner_user_id="20001",
            owner_role="member",
        ).sticker
        assert rec is not None

        with TestClient(sticker_env.app, base_url="http://localhost") as client:
            # List & scopes
            lst = client.get("/ops/api/stickers?scope_key=10001&page=1&page_size=48")
            assert lst.status_code == 200
            assert lst.json()["total"] == 1
            scopes = client.get("/ops/api/stickers/scopes").json()["scopes"]
            assert scopes[0]["scope_key"] == "10001"

            # PATCH with pub: prefix -> 422
            bad_label = client.patch(
                f"/ops/api/stickers/{rec.id}",
                json={"version": 1, "label": "pub:非法"},
            )
            assert bad_label.status_code == 422

            # PATCH sensitive -> 422
            bad_sens = client.patch(
                f"/ops/api/stickers/{rec.id}",
                json={"version": 1, "desc": "包含违禁词"},
            )
            assert bad_sens.status_code == 422

            # PATCH valid -> v2
            ok_patch = client.patch(
                f"/ops/api/stickers/{rec.id}",
                json={"version": 1, "desc": "新描述", "pinned": True},
            )
            assert ok_patch.status_code == 200
            assert ok_patch.json()["sticker"]["version"] == 2
            assert ok_patch.json()["sticker"]["pinned"] is True

            # PATCH stale version -> 409
            stale = client.patch(
                f"/ops/api/stickers/{rec.id}",
                json={"version": 1, "desc": "覆盖失败"},
            )
            assert stale.status_code == 409
            assert stale.json()["code"] == "version_conflict"

            # Promote -> public active
            promo = client.post(
                f"/ops/api/stickers/{rec.id}/promote",
                json={"public_label": "公共橙图"},
            )
            assert promo.status_code == 200
            pub_id = promo.json()["sticker"]["id"]
            assert promo.json()["sticker"]["display_label"] == "pub:公共橙图"

            # Promote again -> 409 duplicate_sha256 with existing_id/existing_label
            promo_dup = client.post(f"/ops/api/stickers/{rec.id}/promote", json={})
            assert promo_dup.status_code == 409
            assert promo_dup.json()["code"] == "duplicate_sha256"
            assert promo_dup.json()["existing_id"] == pub_id
            assert promo_dup.json()["existing_label"] == "公共橙图"

            # Disable elevates owner_role to global_admin and forbids promote
            dis = client.patch(
                f"/ops/api/stickers/{rec.id}",
                json={"version": 2, "status": "disabled"},
            )
            assert dis.status_code == 200
            assert dis.json()["sticker"]["owner_role"] == "global_admin"
            promo_dis = client.post(f"/ops/api/stickers/{rec.id}/promote", json={})
            assert promo_dis.status_code == 409
            assert promo_dis.json()["code"] == "disabled_forbidden"

            # Negatives list & delete
            neg = sticker_env.store.add_negative(
                scope_key="10001", sha256="b" * 64, reason="non_sticker"
            )
            neg_list = client.get("/ops/api/stickers/negatives?scope_key=10001")
            assert neg_list.status_code == 200
            assert neg_list.json()["total"] == 1
            del_neg = client.delete(f"/ops/api/stickers/negatives/{neg.id}")
            assert del_neg.status_code == 200
            assert client.get("/ops/api/stickers/negatives").json()["total"] == 0

            # Delete both stickers -> atomic ref_count == 0
            assert client.delete(f"/ops/api/stickers/{rec.id}").status_code == 200
            assert client.delete(f"/ops/api/stickers/{pub_id}").status_code == 200
            assert client.get(f"/ops/api/stickers/{rec.id}").status_code == 404


class TestGroupSettingsStickerFlags:
    def test_put_list_get_and_delete_sticker_flags(self, monkeypatch, tmp_path):
        store = StickerStore(tmp_path / "stickers.db", tmp_path / "stickers")
        monkeypatch.setattr(gs_routes, "_sticker_store", lambda: store)
        monkeypatch.setattr(gs_routes, "_DB", tmp_path / "llm.db")
        monkeypatch.setattr(gs_routes.audit_logger, "log", lambda *a, **k: None)

        cfg_svc = gs_routes.get_config_service()
        monkeypatch.setattr(cfg_svc, "update_group_override", lambda *a, **k: None)
        monkeypatch.setattr(cfg_svc, "delete_group_override", lambda *a, **k: 0)

        # Group: set all 3 sticker flags
        res = gs_routes.put_group_settings(
            "10001",
            gs_routes.GroupSettingsBody(
                stickers_enabled=True,
                stickers_auto_collect_enabled=True,
                stickers_use_public_pool=False,
            ),
            object(),
        )
        assert res == {"ok": True}
        detail = gs_routes.get_group_settings("10001")
        assert detail["stickers_enabled"] is True
        assert detail["stickers_auto_collect_enabled"] is True
        assert detail["stickers_use_public_pool"] is False

        # Clear ONLY stickers_auto_collect_enabled back to None -> others untouched!
        gs_routes.put_group_settings(
            "10001",
            gs_routes.GroupSettingsBody(stickers_auto_collect_enabled=None),
            object(),
        )
        detail2 = gs_routes.get_group_settings("10001")
        assert detail2["stickers_enabled"] is True
        assert detail2["stickers_auto_collect_enabled"] is None
        assert detail2["stickers_use_public_pool"] is False

        # Private scope rejects stickers_auto_collect_enabled with 422
        with pytest.raises(fastapi.HTTPException) as exc:
            gs_routes.put_group_settings(
                "private:20001",
                gs_routes.GroupSettingsBody(stickers_auto_collect_enabled=True),
                object(),
            )
        assert exc.value.status_code == 422

        # Private scope accepts stickers_enabled and stickers_use_public_pool
        gs_routes.put_group_settings(
            "private:20001",
            gs_routes.GroupSettingsBody(stickers_enabled=True, stickers_use_public_pool=False),
            object(),
        )
        priv_detail = gs_routes.get_group_settings("private:20001")
        assert priv_detail["stickers_enabled"] is True
        assert priv_detail["stickers_auto_collect_enabled"] is None
        assert priv_detail["stickers_use_public_pool"] is False

        # DELETE clears sticker_group_flags
        gs_routes.delete_group_settings("10001", object())
        cleared = gs_routes.get_group_settings("10001")
        assert cleared["stickers_enabled"] is None
        assert cleared["stickers_use_public_pool"] is None

    def test_options_and_list_group_settings_sticker_flags(self, monkeypatch, tmp_path):
        store = StickerStore(tmp_path / "stickers.db", tmp_path / "stickers")
        store.set_group_flags(
            "10088",
            enabled=True,
            auto_collect_enabled=True,
            use_public_pool=False,
            replace=True,
        )
        # Seed a private scope with a stray auto_collect flag in DB to confirm list suppresses it
        store.set_group_flags(
            "private:20088",
            enabled=True,
            auto_collect_enabled=True,
            use_public_pool=True,
            replace=True,
        )
        monkeypatch.setattr(gs_routes, "_sticker_store", lambda: store)
        monkeypatch.setattr(gs_routes, "_DB", tmp_path / "llm.db")

        import quickquip.app.message_pipeline as message_pipeline

        monkeypatch.setattr(
            message_pipeline,
            "stats_tracker",
            type("T", (), {"to_dict": staticmethod(lambda: {})})(),
        )
        monkeypatch.setattr(gs_routes._store(), "list", lambda: [])

        listed = gs_routes.list_group_settings()["groups"]
        by_id = {entry["group_id"]: entry for entry in listed}
        assert "10088" in by_id
        assert by_id["10088"]["stickers_enabled"] is True
        assert by_id["10088"]["stickers_auto_collect_enabled"] is True
        assert by_id["10088"]["stickers_use_public_pool"] is False

        assert "private:20088" in by_id
        assert by_id["private:20088"]["stickers_enabled"] is True
        assert by_id["private:20088"]["stickers_auto_collect_enabled"] is None
        assert by_id["private:20088"]["stickers_use_public_pool"] is True

        fake_cfg = types.SimpleNamespace(
            runtime=types.SimpleNamespace(
                enabled=True,
                memory_enabled=True,
                auto_memory_enabled=False,
                agent_delivery_intermediate_enabled=False,
                agent_delivery_final_enabled=False,
                default_provider="p1",
                default_persona=None,
                history_limit=10,
            ),
            providers={},
            personas={},
            triggers=types.SimpleNamespace(default_prefix="/ai", allow_prefix=True, allow_at=True),
            group_history=types.SimpleNamespace(enabled=False, recalled_visible_to_llm=True),
            stickers=StickersConfig(
                enabled=True, auto_collect_enabled=True, use_public_pool_default=False
            ),
            load_error=None,
        )
        monkeypatch.setattr(
            gs_routes, "compile_published_document", lambda document, **kwargs: fake_cfg
        )
        opts = gs_routes.get_options()
        assert opts["defaults"]["stickers_enabled"] is True
        assert opts["defaults"]["stickers_auto_collect_enabled"] is True
        assert opts["defaults"]["stickers_use_public_pool"] is False
