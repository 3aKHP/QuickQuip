from __future__ import annotations

from pathlib import Path

import pytest

from quickquip.common.identity import IdentityEntry, IdentityIndex
from quickquip.common.identity_sources import IdentitySnapshot, _load_index

# 与部署分发的全局模板同形态：people 段只有一个未填写的占位条目，
# special_accounts 整段处于注释状态。
_PLACEHOLDER_TEMPLATE = (
    "# ── QuickQuip 标准身份词表 ──────────────────────────────────────────────\n"
    "# 复制为 identities.yaml 后按你的群编辑。\n"
    "\n"
    "people:\n"
    "  - canonical_name:\n"
    "    qq_ids:\n"
    '      - ""\n'
    "    aliases:\n"
    "    note:\n"
    "\n"
    "# special_accounts:\n"
    '#   - qq_id: "1000000000"\n'
    "#     canonical_name: Bot\n"
    ""
)


def test_load_index_accepts_placeholder_only_template(tmp_path: Path):
    """只含占位条目的模板按空白文档处理，返回空索引。"""
    path = tmp_path / "identities.yaml"
    path.write_text(_PLACEHOLDER_TEMPLATE, encoding="utf-8")

    index = _load_index(path)

    assert index.entries == []


def test_load_index_accepts_absent_sections(tmp_path: Path):
    """无 people/special_accounts 段的文档同样按空白处理。"""
    path = tmp_path / "identities.yaml"
    path.write_text("# 仅注释\n", encoding="utf-8")

    index = _load_index(path)

    assert index.entries == []


def test_load_index_raises_on_declared_but_unresolvable_entry(tmp_path: Path):
    """声明了实质条目却解析不出任何身份时保持报错（防坏数据顶替有效索引）。"""
    path = tmp_path / "identities.yaml"
    path.write_text(
        'people:\n'
        '  - canonical_name: 张三\n'
        '    qq_ids:\n'
        '      - ""\n',
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="no valid entries"):
        _load_index(path)


def test_load_index_parses_entries_alongside_placeholder(tmp_path: Path):
    """占位条目与真实条目并存时照常解析真实条目。"""
    path = tmp_path / "identities.yaml"
    path.write_text(
        _PLACEHOLDER_TEMPLATE
        + '  - canonical_name: 张三\n'
        + '    qq_ids:\n'
        + '      - "10001"\n',
        encoding="utf-8",
    )

    index = _load_index(path)

    assert [entry.canonical_name for entry in index.entries] == ["张三"]


def test_load_index_accepts_special_accounts_placeholder(tmp_path: Path):
    """special_accounts 段的占位条目（qq_id 与标准名均空）同样按空白处理。"""
    path = tmp_path / "identities.yaml"
    path.write_text(
        'special_accounts:\n'
        '  - qq_id: ""\n'
        '    canonical_name:\n',
        encoding="utf-8",
    )

    index = _load_index(path)

    assert index.entries == []


def test_load_index_parses_special_accounts_entry(tmp_path: Path):
    """special_accounts 的实质条目走 qq_id 单数字段正常解析。"""
    path = tmp_path / "identities.yaml"
    path.write_text(
        'special_accounts:\n'
        '  - qq_id: "1000000000"\n'
        '    canonical_name: Bot\n',
        encoding="utf-8",
    )

    index = _load_index(path)

    assert [entry.canonical_name for entry in index.entries] == ["Bot"]


def test_load_index_accepts_scalar_qq_ids(tmp_path: Path):
    """qq_ids 写成未加引号的标量时按单元素列表归一化，正常解析。"""
    path = tmp_path / "identities.yaml"
    path.write_text(
        'people:\n'
        '  - canonical_name: 张三\n'
        '    qq_ids: 10001\n',
        encoding="utf-8",
    )

    index = _load_index(path)

    assert [entry.qq_ids for entry in index.entries] == [["10001"]]


def test_load_index_raises_on_scalar_qq_ids_without_name(tmp_path: Path):
    """标量 qq_ids 配空标准名属于实质声明的半成品，保持报错。"""
    path = tmp_path / "identities.yaml"
    path.write_text(
        'people:\n'
        '  - canonical_name:\n'
        '    qq_ids: 10001\n',
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="no valid entries"):
        _load_index(path)


def test_identity_snapshot_name_uses_fallback_keyword():
    index = IdentityIndex(entries=[IdentityEntry("标准名", ["12345"])])
    index._build_indexes()
    snap = IdentitySnapshot(index=index, names={"23456": "名片名"})

    assert snap.name("12345", fallback="兜底名") == "标准名"
    assert snap.name("23456", fallback="兜底名") == "名片名"
    assert snap.name("34567", fallback="兜底名") == "兜底名"
    assert snap.name("34567", fallback="未知") == "QQ34567"


def test_identity_snapshot_primary_qq_and_zero_qq_ambiguity():
    e_multi = IdentityEntry("多号侠", ["90009", "10001"], ["大号"])
    e_zero = IdentityEntry("重名", [], [])
    index = IdentityIndex(entries=[e_multi, e_zero])
    index._build_indexes()
    snap = IdentitySnapshot(index=index, names={"55555": "重名", "66666": "路人"})

    assert snap.primary_qq({"90009", "10001"}) == "90009"
    assert snap.primary_qq({"10001"}) == "90009"
    assert snap.primary_qq({"66666", "55555"}) == "55555"
    assert snap.primary_qq(set()) is None

    # 0-QQ registered entry + unregistered card name -> 2 distinct entities -> ambiguous!
    res = snap.resolve_query("重名")
    assert res.entity_count == 2
    assert res.is_ambiguous is True
    assert snap.ambiguous_query("重名") is True
    # Single multi-QQ entry -> 1 entity -> NOT ambiguous!
    assert snap.ambiguous_query("多号侠") is False
    # 0-QQ active entry remains in mentionable_names()
    assert "重名" in snap.mentionable_names()
