"""Tests for restricted YAML SafeLoader, v2/v1 import/export, and 4-step migration."""

from __future__ import annotations

from pathlib import Path

import pytest

from quickquip.profiles.config import GLOBAL_SCOPE_KEY
from quickquip.profiles.migration import main as migration_main, migrate_legacy_llm_about
from quickquip.profiles.models import ProfileValidationError
from quickquip.profiles.permissions import ProfileActor, ProfileStickyLevel
from quickquip.profiles.service import ProfileService
from quickquip.profiles.store import ProfileStore
from quickquip.profiles.yaml_codec import decode_profiles_yaml, load_restricted_yaml

_GLOBAL_ADMIN = ProfileActor(
    user_id="900001",
    tier=ProfileStickyLevel.GLOBAL_ADMIN,
    writer="yaml_import",
    source_kind="yaml_import",
)


def test_restricted_yaml_blocks_billion_laughs_anchors_aliases_and_deep_nesting():
    bomb = """
a: &a ["lol", "lol", "lol", "lol"]
b: &b [*a, *a, *a, *a]
c: &c [*b, *b, *b, *b]
"""
    with pytest.raises(ProfileValidationError, match="anchor|alias"):
        load_restricted_yaml(bomb)

    alias_only = "x: *missing\n"
    with pytest.raises(ProfileValidationError, match="alias"):
        load_restricted_yaml(alias_only)

    # Nesting depth > 8 rejected
    deep = "a:\n" + "".join("  " * i + f"k{i}:\n" for i in range(1, 10)) + "  " * 10 + "v: 1\n"
    with pytest.raises(ProfileValidationError, match="嵌套深度"):
        load_restricted_yaml(deep)

    # Forces mapping keys and QQ fields to pure strings (no octal/int corruption)
    parsed = load_restricted_yaml(
        "123: value\npeople:\n  - canonical_name: 张三\n    qq_ids: [10001, 0987654321]\n"
    )
    assert "123" in parsed
    assert parsed["people"][0]["qq_ids"] == ["10001", "0987654321"]
    assert all(isinstance(q, str) for q in parsed["people"][0]["qq_ids"])

    # Rejects bool in QQ fields
    with pytest.raises(ProfileValidationError, match="布尔"):
        load_restricted_yaml("people:\n  - canonical_name: 张三\n    qq_ids: [true]\n")

    # Standard PyYAML 0-indent list format (broken in old hand-written parser) decodes cleanly!
    standard_pyyaml_v1 = (
        "people:\n"
        "- canonical_name: 张三\n"
        "  qq_ids:\n"
        "  - '10001'\n"
        "  aliases:\n"
        "  - 三哥\n"
    )
    doc = decode_profiles_yaml(standard_pyyaml_v1)
    assert len(doc.members) == 1
    assert doc.members[0].canonical_name == "张三"
    assert doc.members[0].qq_ids == ["10001"]


def test_yaml_quotas_and_atomic_import_export_roundtrip(tmp_path: Path):
    # Quota: members > 1000 rejected
    too_many = "schema_version: 2\nscope: global\nmembers:\n" + "".join(
        f"  - canonical_name: 成员{i}\n" for i in range(1001)
    )
    with pytest.raises(ProfileValidationError, match="上限"):
        decode_profiles_yaml(too_many)

    store = ProfileStore(tmp_path / "member_profiles.db")
    svc = ProfileService(store)

    v2_yaml = """
schema_version: 2
scope: global
members:
  - canonical_name: 张三
    account_kind: person
    bio: 深圳后端
    qq_ids:
      - "10001"
      - "10002"
    aliases:
      - 三哥
    facts:
      - category: interest
        fact_key: hobby
        content: 喜欢折腾本地 LLM
        confidence: 0.9
  - canonical_name: Bot
    account_kind: special_account
    bio: 群聊机器人
    qq_ids:
      - "99999"
"""
    # Dry-run previews without modifying DB
    preview = svc.import_yaml(
        v2_yaml, scope_key=GLOBAL_SCOPE_KEY, dry_run=True, actor=_GLOBAL_ADMIN
    )
    assert preview.created == 2
    assert svc.list_members(GLOBAL_SCOPE_KEY) == []

    # Real import commits atomically
    res = svc.import_yaml(v2_yaml, scope_key=GLOBAL_SCOPE_KEY, dry_run=False, actor=_GLOBAL_ADMIN)
    assert res.created == 2
    assert len(svc.list_members(GLOBAL_SCOPE_KEY)) == 2

    # Export v2 and v1_compat round-trip
    exported_v2 = svc.export_yaml(GLOBAL_SCOPE_KEY, format_version="v2")
    assert "schema_version: 2" in exported_v2
    assert "10001" in exported_v2
    exported_v1 = svc.export_yaml(GLOBAL_SCOPE_KEY, format_version="v1_compat")
    assert "people:" in exported_v1
    assert "special_accounts:" in exported_v1

    # Atomicity: if entry #2 fails validation, entry #1 must NOT be written!
    bad_yaml = """
schema_version: 2
scope: global
members:
  - canonical_name: 新人A
    qq_ids: ["55555"]
  - canonical_name: 非法别名人
    aliases: ["含*通配"]
"""
    with pytest.raises(ProfileValidationError):
        svc.import_yaml(bad_yaml, scope_key=GLOBAL_SCOPE_KEY, dry_run=False, actor=_GLOBAL_ADMIN)
    assert svc.get_member_by_qq(GLOBAL_SCOPE_KEY, "55555") is None


def test_four_step_idempotent_migration_lossless_rules_and_empty_template(tmp_path: Path):
    about = tmp_path / "llm_about"
    about.mkdir()
    db_path = tmp_path / "member_profiles.db"
    store = ProfileStore(db_path)

    # 1. Start with blank placeholder template -> must NOT lock out future populated edits!
    blank_template = (
        "people:\n"
        "  - canonical_name:\n"
        "    qq_ids:\n"
        '      - ""\n'
        "    aliases:\n"
        "    note:\n"
    )
    (about / "identities.yaml").write_text(blank_template, encoding="utf-8")
    r0 = migrate_legacy_llm_about(store, about, dry_run=False)
    assert r0.total_imported_entries == 0
    assert ProfileService(store).list_members(GLOBAL_SCOPE_KEY) == []

    # 2. Now populate real global + group identities & vocab files!
    long_note = "这是一段超过八十字的详细全局备注内容" + "甲" * 70 + "尾巴溢出部分"
    global_identities_text = (
        "people:\n"
        "  - canonical_name: 张三\n"
        "    qq_ids:\n"
        '      - "10001"\n'
        '      - "10002"\n'
        "    aliases:\n"
        "      - 三哥\n"
        "      - 三*\n"
        f"    note: {long_note}\n"
    )
    global_vocab_text = (
        "核心成员:\n"
        "  张三: [哈基三, *区]  # 词表里另一段不同的备注\n"
        "次核心成员:\n"
        "  路人王: [老王, 王*]  # 无QQ成员备注\n"
        "部分黑话解析: |\n"
        "  区：群内戏称\n"
    )
    (about / "identities.yaml").write_text(global_identities_text, encoding="utf-8")
    (about / "vocab.yaml").write_text(global_vocab_text, encoding="utf-8")

    # Group 888 overrides 张三 with subset of QQs (10001 ⊂ {10001, 10002}) and empty aliases
    gdir = about / "888"
    gdir.mkdir()
    group_identities_text = (
        "people:\n"
        "  - canonical_name: 群三哥\n"
        "    qq_ids:\n"
        '      - "10001"\n'
        "    aliases: []\n"
        "    note: 本群专属简介\n"
    )
    (gdir / "identities.yaml").write_text(group_identities_text, encoding="utf-8")

    # Dry-run MUST report subset warning and NOT write to DB!
    dry = migrate_legacy_llm_about(store, about, dry_run=True)
    assert dry.dry_run is True
    assert any("真子集" in w for w in dry.warnings)
    assert ProfileService(store).list_members(GLOBAL_SCOPE_KEY) == []

    # Real migration commits all 4 steps and NEVER alters llm_about source files
    r1 = migrate_legacy_llm_about(store, about, dry_run=False)
    assert r1.total_imported_entries >= 4
    assert any("真子集" in w for w in r1.warnings)
    assert (about / "identities.yaml").read_text(encoding="utf-8") == global_identities_text
    assert (about / "vocab.yaml").read_text(encoding="utf-8") == global_vocab_text
    assert (gdir / "identities.yaml").read_text(encoding="utf-8") == group_identities_text

    svc = ProfileService(store)
    zhang = svc.get_member_by_qq(GLOBAL_SCOPE_KEY, "10001")
    assert zhang is not None
    assert zhang.qq_ids == ("10001", "10002")
    assert len(zhang.bio) <= 80
    # Valid aliases kept; '*' wildcards stripped and preserved losslessly as naming_hint!
    assert "三哥" in zhang.aliases
    assert "哈基三" in zhang.aliases
    assert all("*" not in a for a in zhang.aliases)

    facts_by_key = {f.fact_key: f for f in zhang.facts}
    assert "legacy_note_overflow" in facts_by_key
    assert "尾巴溢出部分" in facts_by_key["legacy_note_overflow"].content
    assert "legacy_vocab_note" in facts_by_key
    assert "词表里另一段不同的备注" in facts_by_key["legacy_vocab_note"].content
    assert "legacy_wildcard_aliases" in facts_by_key
    assert "*区" in facts_by_key["legacy_wildcard_aliases"].content

    # Unmatched vocab member preserved as 0-QQ member!
    global_members = svc.list_members(GLOBAL_SCOPE_KEY)
    wang = next((m for m in global_members if m.canonical_name == "路人王"), None)
    assert wang is not None
    assert wang.qq_ids == ()
    assert "老王" in wang.aliases
    assert wang.bio == "无QQ成员备注"
    assert any(f.fact_key == "legacy_wildcard_aliases" and "王*" in f.content for f in wang.facts)

    # Group 888 override: name/bio overridden, global aliases preserved, both QQs kept
    zhang_888 = svc.get_member("888", zhang.member_id)
    assert zhang_888 is not None
    assert zhang_888.canonical_name == "群三哥"
    assert zhang_888.bio == "本群专属简介"
    assert zhang_888.qq_ids == ("10001", "10002")
    assert "三哥" in zhang_888.aliases

    # Second run is strictly idempotent via legacy_import_ledger
    r2 = migrate_legacy_llm_about(store, about, dry_run=False)
    assert all(f.skipped_by_ledger for f in r2.files)

    # Thin CLI entrypoint smoke check (--dry-run)
    rc = migration_main(["--llm-about-dir", str(about), "--db-path", str(db_path), "--dry-run"])
    assert rc == 0
