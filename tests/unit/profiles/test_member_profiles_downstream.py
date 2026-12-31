"""Tests for the 4 downstream fixes: vocab, _llm_reply, memories_about_member, _resolve_speaker."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from quickquip.adapters.nonebot._llm_reply import (
    make_mention_resolver,
    reset_mention_cooldowns,
    split_outbound_mentions,
)
from quickquip.common.identity import IdentityEntry, IdentityIndex
from quickquip.common.identity_sources import IdentityRepository, IdentitySnapshot
from quickquip.common.record_content import legacy
from quickquip.llm.service_parts.tools import ToolMixin
from quickquip.llm.store import LLMStore
from quickquip.llm.vocab import VocabIndex


class _Seg:
    @staticmethod
    def text(v: str):
        return ("text", v)

    @staticmethod
    def at(qq):
        return ("at", qq)


class _Msg(list):
    pass


def test_vocab_runtime_disables_member_matching_and_removes_duplicate_member_parser(
    tmp_path: Path,
):
    from quickquip.profiles.yaml_codec import parse_legacy_vocab_text

    path = tmp_path / "vocab.yaml"
    raw = (
        "核心成员:\n"
        "  张三: [三哥, 哈基三]  # 测试备注\n"
        "部分黑话解析: |\n"
        "  区：群内常用戏称\n"
    )
    path.write_text(raw, encoding="utf-8")

    runtime_vocab = VocabIndex.from_file(path)
    assert runtime_vocab.entries == []
    assert runtime_vocab.find_matches("三哥是个区") == []
    assert runtime_vocab.find_glossary("三哥是个区") == [("区", "群内常用戏称")]
    assert not hasattr(VocabIndex, "from_file_with_members")

    # Legacy member parsing lives solely in profiles.yaml_codec.parse_legacy_vocab_text.
    parsed_members = parse_legacy_vocab_text(raw)
    assert len(parsed_members) == 1
    assert parsed_members[0].name == "张三"
    assert parsed_members[0].aliases == ("三哥", "哈基三")
    assert parsed_members[0].note == "测试备注"


def test_outbound_mention_prefers_primary_qq_and_blocks_zero_qq_slide_down():
    reset_mention_cooldowns()
    # Multi-QQ member whose primary QQ (90009) is lexicographically GREATER than secondary (10001).
    # Plus a 0-QQ active member "王大哥" and a shorter-named member "王大" (QQ 20002).
    index = IdentityIndex(
        entries=[
            IdentityEntry(canonical_name="张三", qq_ids=["90009", "10001"], aliases=["三哥"]),
            IdentityEntry(canonical_name="王大哥", qq_ids=[], aliases=[]),
            IdentityEntry(canonical_name="王大", qq_ids=["20002"], aliases=[]),
            IdentityEntry(canonical_name="同名哥", qq_ids=["30003"], aliases=[]),
            IdentityEntry(canonical_name="同名哥", qq_ids=[], aliases=[]),
        ]
    )
    index._build_indexes()
    snap = IdentitySnapshot(index=index, names={})
    resolver = make_mention_resolver(snap, scope_key="100", bot_qq="999", cooldown_seconds=0.0)

    # Primary QQ 90009 wins over lexicographically smaller secondary QQ 10001!
    assert split_outbound_mentions("@张三 你好", _Msg, _Seg, resolve_mention=resolver) == [
        ("at", 90009),
        ("text", " 你好"),
    ]

    # 0-QQ "王大哥" stays in mentionable_names -> longest match hits "王大哥" (no QQs)
    # and returns None WITHOUT sliding down to mis-mention "@王大" (20002)!
    assert split_outbound_mentions("@王大哥 你好", _Msg, _Seg, resolve_mention=resolver) == [
        ("text", "@王大哥 你好")
    ]
    assert split_outbound_mentions("@王大 你好", _Msg, _Seg, resolve_mention=resolver) == [
        ("at", 20002),
        ("text", " 你好"),
    ]

    # 0-QQ entry + QQ entry sharing the same name "同名哥" -> ambiguous_query == True -> stays text!
    assert snap.ambiguous_query("同名哥") is True
    assert split_outbound_mentions("@同名哥 你好", _Msg, _Seg, resolve_mention=resolver) == [
        ("text", "@同名哥 你好")
    ]


def test_memories_about_member_aggregates_multi_qq_and_forget_handles_zero_qq_ambiguity(
    tmp_path: Path,
):
    index = IdentityIndex(
        entries=[
            IdentityEntry(
                canonical_name="张三",
                qq_ids=["90009", "10001"],
                aliases=["三哥"],
                member_id="m_zhang",
            ),
            IdentityEntry(canonical_name="重名者", qq_ids=["20002"], aliases=[]),
            IdentityEntry(canonical_name="重名者", qq_ids=[], aliases=[]),
        ]
    )
    index._build_indexes()
    repo = IdentityRepository(path=tmp_path / "missing.yaml", stats_path=tmp_path / "stats.json")
    repo.set_base_index(index)
    store = LLMStore(tmp_path / "llm.db", identity_repository=repo)

    m1 = store.add_memory("100", "主号自己写的记忆", user_id="90009")
    m2 = store.add_memory("100", "副号自己写的记忆", user_id="10001")
    m3 = store.add_memory("100", "", content_parts=legacy("提到 [CQ:at,qq=10001] 副号"))
    store.add_memory("100", "无关路人记忆", user_id="55555")

    # Querying by primary QQ aggregates primary + secondary QQ memories (both owner & references)
    hits_by_primary = store.memories_about_member("100", "90009", limit=10)
    assert {item["id"] for item in hits_by_primary} == {m1, m2, m3}

    # Querying by member_id also aggregates all active QQs!
    hits_by_mid = store.memories_about_member("100", "m_zhang", limit=10)
    assert {item["id"] for item in hits_by_mid} == {m1, m2, m3}

    # /forget ambiguity check catches QQ + 0-QQ homonym!
    with pytest.raises(ValueError, match="未绑定 QQ"):
        store.delete_memories("100", "重名者")


def test_resolve_speaker_uses_match_speakers_without_scanning_bio_or_reverse_containment():
    index = IdentityIndex(
        entries=[
            IdentityEntry(
                canonical_name="张三",
                qq_ids=["10001"],
                aliases=["三哥"],
                note="天天吐槽李四写bug",
            ),
            IdentityEntry(
                canonical_name="李四",
                qq_ids=["20002"],
                aliases=["四爷"],
                note="后端开发",
            ),
            IdentityEntry(
                canonical_name="王",
                qq_ids=["30003"],
                aliases=[],
                note="",
            ),
        ]
    )
    index._build_indexes()

    class _Host(ToolMixin):
        def __init__(self) -> None:
            self.group_history_service = SimpleNamespace()
            self._idx = index

        def _effective_history_enabled(self, group_id, chat_type="group"):
            return True

        def _resolve_identities(self, group_id: str) -> IdentityIndex:
            return self._idx

        def is_recalled_visible(self, group_id, chat_type="group"):
            return False

    deps = _Host()._history_deps()
    assert deps is not None

    # Searching for "李四" MUST NOT match 张三 even though 张三's bio mentions "李四"!
    assert deps.resolve_speaker("100", "李四") == ["20002"]
    # Searching for "吐槽" (only in bio) MUST return empty!
    assert deps.resolve_speaker("100", "吐槽") == []
    # Reverse containment: searching for "老王头" MUST NOT match shorter name "王"!
    assert deps.resolve_speaker("100", "老王头") == []
    # Alias exact & forward substring still work cleanly.
    assert deps.resolve_speaker("100", "三哥") == ["10001"]
    assert deps.resolve_speaker("100", "四") == ["20002"]


@pytest.mark.asyncio
async def test_app_composition_root_binds_and_closes_profile_backends(tmp_path: Path):
    from quickquip.app import identities as app_identities
    from quickquip.app import message_pipeline

    about = tmp_path / "llm_about"
    about.mkdir()
    (about / "identities.yaml").write_text(
        'people:\n  - canonical_name: 启动迁移成员\n    qq_ids:\n      - "77777"\n',
        encoding="utf-8",
    )
    db_path = tmp_path / "member_profiles.db"

    prev_bot_backend = app_identities.identities._backend
    prev_web_backend = app_identities.web_identities._backend
    try:
        message_pipeline.ensure_profiles_initialized(db_path=db_path, llm_about_dir=about)
        assert db_path.exists()
        assert app_identities.identities.snapshot("100").name("77777") == "启动迁移成员"
        assert app_identities.web_identities.snapshot("100").name("77777") == "启动迁移成员"
        app_identities.close_identity_backends()
        assert app_identities.identities._backend._conn is None
        assert app_identities.web_identities._backend._conn is None
    finally:
        app_identities.identities.bind_backend(prev_bot_backend)
        app_identities.web_identities.bind_backend(prev_web_backend)


def test_web_create_app_and_non_llm_bot_read_member_profiles_db_without_llm_bindings(
    tmp_path: Path, monkeypatch
):
    from fastapi.testclient import TestClient

    from quickquip.app import identities as app_identities
    from quickquip.app import message_pipeline
    from quickquip.app.web.app import create_app
    from quickquip.profiles.migration import migrate_legacy_llm_about
    from quickquip.profiles.store import ProfileStore

    about = tmp_path / "llm_about"
    about.mkdir()
    (about / "identities.yaml").write_text(
        'people:\n  - canonical_name: 独立进程成员\n    qq_ids:\n      - "88888"\n',
        encoding="utf-8",
    )
    db_path = tmp_path / "member_profiles.db"
    store = ProfileStore(db_path)
    try:
        migrate_legacy_llm_about(store, about, dry_run=False)
    finally:
        store.close()

    prev_bot_backend = app_identities.identities._backend
    prev_web_backend = app_identities.web_identities._backend
    prev_default_bot = app_identities._default_bot_backend
    prev_default_web = app_identities._default_web_backend
    prev_llm_done = message_pipeline._llm_bindings_done
    try:
        # Simulate fresh standalone process state (no _ensure_llm_bindings called yet).
        monkeypatch.setattr(app_identities, "MEMBER_PROFILES_DB_PATH", db_path)
        monkeypatch.setattr(message_pipeline, "_llm_bindings_done", False)
        app_identities.identities.bind_backend(None)
        app_identities.web_identities.bind_backend(None)
        app_identities._default_bot_backend = None
        app_identities._default_web_backend = None

        # 1. Standalone Web Admin process: create_app() binds web_identities without LLM bindings.
        app = create_app()
        assert message_pipeline._llm_bindings_done is False
        assert app_identities.web_identities.snapshot("100").name("88888") == "独立进程成员"
        with TestClient(app):
            assert app_identities.web_identities.snapshot("100").name("88888") == "独立进程成员"
        # Lifespan shutdown closes observer connections cleanly.
        assert app_identities.web_identities._backend._conn is None

        # 2. Non-LLM Bot path: get_sender_identity_sources() reads member_profiles.db directly.
        app_identities.identities.bind_backend(None)
        app_identities._default_bot_backend = None
        _, idx = message_pipeline.get_sender_identity_sources("100")
        assert message_pipeline._llm_bindings_done is False
        assert idx is not None
        assert idx.resolve_user("88888").canonical_name == "独立进程成员"
    finally:
        app_identities.close_identity_backends()
        app_identities._default_bot_backend = prev_default_bot
        app_identities._default_web_backend = prev_default_web
        app_identities.identities.bind_backend(prev_bot_backend)
        app_identities.web_identities.bind_backend(prev_web_backend)
        message_pipeline._llm_bindings_done = prev_llm_done


def test_chat_archive_has_observed_user_and_public_global_admin_qqs(tmp_path: Path):
    from quickquip.chat.archive import ChatArchive
    from quickquip.common import admins
    from quickquip.profiles.service import ProfileService
    from quickquip.profiles.store import ProfileStore

    archive = ChatArchive(tmp_path / "chat_archive.db")
    assert archive.has_observed_user("100", "12345") is False
    assert archive.has_observed_user("private:12345", "12345") is False
    archive.record("100", "Alice", "hello", user_id="12345", message_id="m1")
    assert archive.has_observed_user("100", "12345") is True
    assert archive.has_observed_user("100", "99999") is False
    assert archive.has_observed_user("200", "12345") is False

    admins_toml = tmp_path / "admins.toml"
    admins_toml.write_text('global_admins = ["55555"]\n', encoding="utf-8")
    try:
        admins.configure(admins_toml)
        assert admins.get_global_admin_qqs() == frozenset({"55555"})
        store = ProfileStore(tmp_path / "profiles.db")
        try:
            svc = ProfileService(store)
            assert "55555" in svc._global_admin_qqs()
        finally:
            store.close()
    finally:
        admins.reset()
