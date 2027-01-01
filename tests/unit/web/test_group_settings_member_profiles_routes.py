"""group-settings 成员档案三态开关：member_profiles.db 分流、私聊拒绝与 config.db 优先落盘。"""

from __future__ import annotations

import types

import pytest

fastapi = pytest.importorskip("fastapi")

from quickquip.app.web.routes import group_settings as routes  # noqa: E402
from quickquip.llm.config import AutoDreamConfig  # noqa: E402
from quickquip.llm.store import LLMStore  # noqa: E402
from quickquip.profiles.config import MemberProfilesConfig  # noqa: E402
from quickquip.profiles.store import ProfileStore  # noqa: E402
from quickquip.stickers.store import StickerStore  # noqa: E402


def _patch_audit_noop(monkeypatch):
    monkeypatch.setattr(routes.audit_logger, "log", lambda *a, **k: None)


def test_options_defaults_carry_member_profiles(monkeypatch):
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
        triggers=types.SimpleNamespace(default_prefix="/", allow_prefix=True, allow_at=True),
        group_history=types.SimpleNamespace(enabled=False, recalled_visible_to_llm=True),
        member_profiles=MemberProfilesConfig(enabled=False, archivist_write_enabled=True),
        auto_dream=AutoDreamConfig(enabled=True),
        load_error=None,
    )
    monkeypatch.setattr(
        routes, "compile_published_document", lambda document, **kwargs: fake_cfg
    )
    opts = routes.get_options()
    assert opts["defaults"]["member_profiles_enabled"] is False
    assert opts["defaults"]["member_profiles_archivist_write_enabled"] is True
    assert opts["defaults"]["auto_dream_enabled"] is True


def test_put_list_get_and_delete_member_profile_flags(monkeypatch, tmp_path):
    p_store = ProfileStore(tmp_path / "member_profiles.db")
    s_store = StickerStore(tmp_path / "stickers.db", tmp_path / "stickers")
    monkeypatch.setattr(routes, "_profile_store", lambda: p_store)
    monkeypatch.setattr(routes, "_sticker_store", lambda: s_store)
    monkeypatch.setattr(routes, "_DB", tmp_path / "llm.db")
    _patch_audit_noop(monkeypatch)

    cfg_svc = routes.get_config_service()
    monkeypatch.setattr(cfg_svc, "update_group_override", lambda *a, **k: None)
    monkeypatch.setattr(cfg_svc, "delete_group_override", lambda *a, **k: 0)

    # Set both tri-state fields on a group
    res = routes.put_group_settings(
        "10001",
        routes.GroupSettingsBody(
            member_profiles_enabled=True,
            member_profiles_archivist_write_enabled=False,
            auto_dream_enabled=True,
        ),
        object(),
    )
    assert res == {"ok": True}
    detail = routes.get_group_settings("10001")
    assert detail["member_profiles_enabled"] is True
    assert detail["member_profiles_archivist_write_enabled"] is False
    assert detail["auto_dream_enabled"] is True

    # Clear only archivist write flag -> enabled & auto_dream_enabled stay untouched
    routes.put_group_settings(
        "10001",
        routes.GroupSettingsBody(member_profiles_archivist_write_enabled=None),
        object(),
    )
    detail2 = routes.get_group_settings("10001")
    assert detail2["member_profiles_enabled"] is True
    assert detail2["member_profiles_archivist_write_enabled"] is None
    assert detail2["auto_dream_enabled"] is True

    # List merges profile & auto_dream flags and discovers groups
    import quickquip.app.message_pipeline as message_pipeline

    monkeypatch.setattr(
        message_pipeline,
        "stats_tracker",
        type("T", (), {"to_dict": staticmethod(lambda: {})})(),
    )
    monkeypatch.setattr(routes._store(), "list", lambda: [])
    listed = routes.list_group_settings()["groups"]
    by_id = {entry["group_id"]: entry for entry in listed}
    assert "10001" in by_id
    assert by_id["10001"]["member_profiles_enabled"] is True
    assert by_id["10001"]["member_profiles_archivist_write_enabled"] is None
    assert by_id["10001"]["auto_dream_enabled"] is True

    # DELETE clears member_profile_group_flags & auto_dream_group_flags too
    routes.delete_group_settings("10001", object())
    cleared = routes.get_group_settings("10001")
    assert cleared["member_profiles_enabled"] is None
    assert cleared["member_profiles_archivist_write_enabled"] is None
    assert cleared["auto_dream_enabled"] is None


@pytest.mark.parametrize(
    "kwargs",
    [
        {"member_profiles_enabled": True},
        {"member_profiles_enabled": None},
        {"member_profiles_archivist_write_enabled": False},
        {"member_profiles_archivist_write_enabled": None},
        {"auto_dream_enabled": True},
        {"auto_dream_enabled": False},
        {"auto_dream_enabled": None},
    ],
)
def test_private_scope_rejects_member_profile_flags_with_422(monkeypatch, tmp_path, kwargs):
    p_store = ProfileStore(tmp_path / "member_profiles.db")
    monkeypatch.setattr(routes, "_profile_store", lambda: p_store)
    monkeypatch.setattr(routes, "_DB", tmp_path / "llm.db")
    _patch_audit_noop(monkeypatch)

    with pytest.raises(fastapi.HTTPException) as exc:
        routes.put_group_settings("private:20001", routes.GroupSettingsBody(**kwargs), object())
    assert exc.value.status_code == 422


def test_put_writes_config_db_before_auxiliary_dbs_on_failure(monkeypatch, tmp_path):
    """If config.db validation/write fails, llm.db / stickers.db / member_profiles.db stay clean."""
    p_store = ProfileStore(tmp_path / "member_profiles.db")
    s_store = StickerStore(tmp_path / "stickers.db", tmp_path / "stickers")
    llm_db_path = tmp_path / "llm.db"
    LLMStore(llm_db_path)

    monkeypatch.setattr(routes, "_profile_store", lambda: p_store)
    monkeypatch.setattr(routes, "_sticker_store", lambda: s_store)
    monkeypatch.setattr(routes, "_DB", llm_db_path)
    _patch_audit_noop(monkeypatch)

    cfg_svc = routes.get_config_service()

    def _fail_config_write(group_id, **payload):
        raise ValueError("invalid provider_id")

    monkeypatch.setattr(cfg_svc, "update_group_override", _fail_config_write)

    body = routes.GroupSettingsBody(
        provider_id="nonexistent",
        history_enabled=True,
        recalled_visible_to_llm=False,
        stickers_enabled=True,
        member_profiles_enabled=False,
        member_profiles_archivist_write_enabled=False,
        auto_dream_enabled=True,
    )
    with pytest.raises(ValueError, match="invalid provider_id"):
        routes.put_group_settings("10099", body, object())

    # None of the auxiliary DBs should have partial state!
    llm_store = LLMStore(llm_db_path)
    assert llm_store.get_group_history_flag("10099") is None
    assert llm_store.get_group_recalled_visibility_flag("10099") is None
    assert llm_store.get_auto_dream_group_flag("10099") is None
    assert s_store.get_group_flags("10099").enabled is None
    assert p_store.get_group_flags("10099").enabled is None
    assert p_store.get_group_flags("10099").archivist_write_enabled is None
