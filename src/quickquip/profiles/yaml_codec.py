"""Restricted YAML SafeLoader (no anchors/aliases, depth<=8) and v2/v1 profile codec."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import re
from typing import Any, Literal

import yaml

from quickquip.profiles.config import (
    GLOBAL_SCOPE_KEY,
    MAX_IMPORT_BYTES,
    MAX_IMPORT_FACTS,
    MAX_IMPORT_MEMBERS,
    MAX_YAML_DEPTH,
)
from quickquip.profiles.models import (
    EffectiveMember,
    ProfileValidationError,
    VALID_ACCOUNT_KINDS,
    VALID_FACT_CATEGORIES,
    VALID_LOCK_LEVELS,
)

_QQ_FIELD_KEYS = frozenset({"qq_id", "qq_ids", "add_qq_ids", "remove_qq_ids", "match_qq"})
_VOCAB_MEMBER_SECTIONS = frozenset({"核心成员", "次核心成员", "次核心成员追加"})
_VOCAB_MEMBER_LINE_RE = re.compile(r"^\s{2,}([^:]+):\s*\[(.*?)\]\s*(?:#\s*(.*))?$")


class RestrictedYamlLoader(yaml.SafeLoader):
    """Hardened SafeLoader rejecting ``&`` anchors, ``*`` aliases, deep nesting, and non-str keys.

    Prevents Billion-Laughs / YAML bomb DoS while forcing mapping keys and QQ fields
    to pure strings without octal/integer corruption.
    """

    def __init__(self, stream: Any) -> None:
        super().__init__(stream)
        self._node_depth = 0

    def compose_node(self, parent: yaml.Node | None, index: Any) -> yaml.Node:
        if self.check_event(yaml.AliasEvent):
            raise ProfileValidationError("YAML 禁止使用 alias 引用（*）")
        event = self.peek_event()
        if getattr(event, "anchor", None) is not None:
            raise ProfileValidationError("YAML 禁止使用 anchor 锚点（&）")
        self._node_depth += 1
        if self._node_depth > MAX_YAML_DEPTH:
            raise ProfileValidationError(f"YAML 嵌套深度超过上限（{MAX_YAML_DEPTH}）")
        try:
            return super().compose_node(parent, index)
        finally:
            self._node_depth -= 1

    def _construct_qq_scalar(self, node: yaml.Node) -> str:
        if not isinstance(node, yaml.ScalarNode):
            raise ProfileValidationError("QQ 字段必须为标量字符串")
        if node.tag in ("tag:yaml.org,2002:bool", "tag:yaml.org,2002:null"):
            raise ProfileValidationError("QQ 字段禁止使用布尔值或空值")
        if node.tag == "tag:yaml.org,2002:str":
            return str(node.value)
        # Preserve raw scalar text (avoiding octal/float coercion) while rejecting bool/null words.
        raw = str(node.value).strip()
        if raw.lower() in {"true", "false", "null", "~", "yes", "no", "on", "off"}:
            raise ProfileValidationError(f"QQ 字段禁止使用布尔或空值字面量：{raw!r}")
        return raw

    def _construct_qq_value(self, key: str, node: yaml.Node) -> Any:
        if isinstance(node, yaml.ScalarNode):
            if node.tag == "tag:yaml.org,2002:null" or (
                node.style is None and node.value.strip() in {"", "null", "~"}
            ):
                return "" if key in {"qq_id", "match_qq"} else []
            scalar = self._construct_qq_scalar(node)
            return scalar if key in {"qq_id", "match_qq"} else [scalar]
        if isinstance(node, yaml.SequenceNode):
            if key in {"qq_id", "match_qq"}:
                raise ProfileValidationError(f"{key} 必须为单个字符串")
            items: list[str] = []
            for child in node.value:
                if isinstance(child, yaml.ScalarNode) and (
                    child.tag == "tag:yaml.org,2002:null"
                    or (child.style is None and child.value.strip() in {"", "null", "~"})
                ):
                    continue
                items.append(self._construct_qq_scalar(child))
            return items
        raise ProfileValidationError(f"{key} 仅允许字符串或字符串列表")

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[str, Any]:
        if not isinstance(node, yaml.MappingNode):
            raise ProfileValidationError("YAML 节点必须为映射对象")
        mapping: dict[str, Any] = {}
        for key_node, value_node in node.value:
            if not isinstance(key_node, yaml.ScalarNode):
                raise ProfileValidationError("YAML 映射键必须为纯字符串")
            if key_node.tag in ("tag:yaml.org,2002:bool", "tag:yaml.org,2002:null"):
                raise ProfileValidationError("YAML 映射键禁止使用布尔或空值")
            key = str(key_node.value)
            if key in _QQ_FIELD_KEYS:
                value = self._construct_qq_value(key, value_node)
            else:
                value = self.construct_object(value_node, deep=deep)
            mapping[key] = value
        return mapping


RestrictedYamlLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    RestrictedYamlLoader.construct_mapping,
)


def load_restricted_yaml(raw_text: str, *, max_bytes: int = MAX_IMPORT_BYTES) -> Any:
    """Parse YAML using :class:`RestrictedYamlLoader` with strict size/DoS guards."""
    raw_bytes = raw_text.encode("utf-8")
    if len(raw_bytes) > max_bytes:
        raise ProfileValidationError(
            f"YAML 体积超过上限（{len(raw_bytes)} > {max_bytes} 字节）"
        )
    try:
        return yaml.load(raw_text, Loader=RestrictedYamlLoader)  # noqa: S506 — custom SafeLoader
    except ProfileValidationError:
        raise
    except yaml.YAMLError as exc:
        raise ProfileValidationError(f"YAML 语法错误：{exc}") from exc


@dataclass(slots=True)
class ParsedFactInput:
    content: str
    category: str = "general"
    fact_key: str = ""
    confidence: float = 1.0


@dataclass(slots=True)
class ParsedMemberInput:
    canonical_name: str
    member_id: str = ""
    account_kind: str = "person"
    bio: str = ""
    locked_level: int = 0
    qq_ids: list[str] = field(default_factory=list)
    aliases: list[str] = field(default_factory=list)
    facts: list[ParsedFactInput] = field(default_factory=list)


@dataclass(slots=True)
class ParsedOverrideInput:
    member_id: str = ""
    match_qq: str = ""
    match_name: str = ""
    deleted: bool = False
    has_canonical_name: bool = False
    canonical_name: str | None = None
    has_bio: bool = False
    bio: str | None = None
    has_locked_level: bool = False
    locked_level: int | None = None
    add_qq_ids: list[str] = field(default_factory=list)
    remove_qq_ids: list[str] = field(default_factory=list)
    add_aliases: list[str] = field(default_factory=list)
    remove_aliases: list[str] = field(default_factory=list)
    add_facts: list[ParsedFactInput] = field(default_factory=list)
    remove_fact_keys: list[str] = field(default_factory=list)


@dataclass(slots=True)
class ParsedProfileDocument:
    format_version: Literal["v2", "v1"]
    scope: str
    members: list[ParsedMemberInput] = field(default_factory=list)
    overrides: list[ParsedOverrideInput] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class LegacyVocabMember:
    name: str
    aliases: tuple[str, ...]
    note: str = ""


def _as_str_list(value: Any, *, field_name: str) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        stripped = value.strip()
        return [stripped] if stripped else []
    if isinstance(value, list):
        out: list[str] = []
        for item in value:
            if item is None:
                continue
            if isinstance(item, bool) or isinstance(item, (dict, list)):
                raise ProfileValidationError(f"{field_name} 元素必须为字符串")
            text = str(item).strip()
            if text:
                out.append(text)
        return out
    raise ProfileValidationError(f"{field_name} 必须为字符串列表")


def _parse_facts_list(raw_facts: Any) -> list[ParsedFactInput]:
    if raw_facts is None:
        return []
    if not isinstance(raw_facts, list):
        raise ProfileValidationError("facts 必须为列表")
    parsed: list[ParsedFactInput] = []
    for item in raw_facts:
        if isinstance(item, str):
            text = item.strip()
            if text:
                parsed.append(ParsedFactInput(content=text))
            continue
        if not isinstance(item, dict):
            raise ProfileValidationError("facts 条目必须为映射或字符串")
        content = str(item.get("content") or "").strip()
        if not content:
            continue
        category = str(item.get("category") or "general").strip() or "general"
        if category not in VALID_FACT_CATEGORIES:
            raise ProfileValidationError(f"非法的 fact category：{category!r}")
        fact_key = str(item.get("fact_key") or "").strip()
        raw_conf = item.get("confidence", 1.0)
        try:
            confidence = float(raw_conf)
        except (TypeError, ValueError) as exc:
            raise ProfileValidationError(f"非法的 confidence 值：{raw_conf!r}") from exc
        if not (0.0 <= confidence <= 1.0):
            raise ProfileValidationError("confidence 必须在 [0.0, 1.0] 范围内")
        parsed.append(
            ParsedFactInput(
                content=content,
                category=category,
                fact_key=fact_key,
                confidence=confidence,
            )
        )
    return parsed


def _parse_v1_document(data: dict[str, Any], *, default_scope: str) -> ParsedProfileDocument:
    members: list[ParsedMemberInput] = []
    for section, kind in (("people", "person"), ("special_accounts", "special_account")):
        raw_entries = data.get(section)
        if raw_entries is None:
            continue
        if not isinstance(raw_entries, list):
            raise ProfileValidationError(f"{section} 必须为列表")
        for entry in raw_entries:
            if entry is None:
                continue
            if not isinstance(entry, dict):
                raise ProfileValidationError(f"{section} 条目必须为映射")
            name = str(entry.get("canonical_name") or "").strip()
            if kind == "special_account":
                qq_single = str(entry.get("qq_id") or "").strip()
                qq_ids = [qq_single] if qq_single else _as_str_list(
                    entry.get("qq_ids"), field_name="qq_ids"
                )
            else:
                qq_ids = _as_str_list(entry.get("qq_ids"), field_name="qq_ids")
                if not qq_ids and entry.get("qq_id"):
                    qq_ids = _as_str_list(entry.get("qq_id"), field_name="qq_id")
            if not name and not qq_ids:
                # Placeholder template entry — skip cleanly.
                continue
            if not name:
                raise ProfileValidationError(f"{section} 存在缺少 canonical_name 的条目")
            aliases = _as_str_list(entry.get("aliases"), field_name="aliases")
            note = str(entry.get("note") or "").strip()
            members.append(
                ParsedMemberInput(
                    canonical_name=name,
                    account_kind=kind,
                    bio=note,
                    qq_ids=qq_ids,
                    aliases=aliases,
                )
            )
    if len(members) > MAX_IMPORT_MEMBERS:
        raise ProfileValidationError(f"导入成员数超过上限（{MAX_IMPORT_MEMBERS}）")
    return ParsedProfileDocument(format_version="v1", scope=default_scope, members=members)


def _parse_v2_document(data: dict[str, Any], *, default_scope: str) -> ParsedProfileDocument:
    scope = str(data.get("scope") or default_scope).strip() or default_scope
    raw_members = data.get("members") or []
    raw_overrides = data.get("overrides") or []
    if not isinstance(raw_members, list):
        raise ProfileValidationError("members 必须为列表")
    if not isinstance(raw_overrides, list):
        raise ProfileValidationError("overrides 必须为列表")

    members: list[ParsedMemberInput] = []
    total_facts = 0
    for item in raw_members:
        if not isinstance(item, dict):
            raise ProfileValidationError("members 条目必须为映射")
        canonical_name = str(item.get("canonical_name") or "").strip()
        if not canonical_name:
            raise ProfileValidationError("members 条目缺少 canonical_name")
        account_kind = str(item.get("account_kind") or "person").strip() or "person"
        if account_kind not in VALID_ACCOUNT_KINDS:
            raise ProfileValidationError(f"非法的 account_kind：{account_kind!r}")
        raw_lock = item.get("locked_level", 0)
        if isinstance(raw_lock, bool):
            raise ProfileValidationError("locked_level 必须为整数")
        try:
            locked_level = int(raw_lock or 0)
        except (TypeError, ValueError) as exc:
            raise ProfileValidationError(f"非法的 locked_level：{raw_lock!r}") from exc
        if locked_level not in VALID_LOCK_LEVELS:
            raise ProfileValidationError(f"非法的 locked_level：{locked_level}")
        facts = _parse_facts_list(item.get("facts"))
        total_facts += len(facts)
        members.append(
            ParsedMemberInput(
                member_id=str(item.get("member_id") or "").strip(),
                canonical_name=canonical_name,
                account_kind=account_kind,
                bio=str(item.get("bio") or ""),
                locked_level=locked_level,
                qq_ids=_as_str_list(item.get("qq_ids"), field_name="qq_ids"),
                aliases=_as_str_list(item.get("aliases"), field_name="aliases"),
                facts=facts,
            )
        )

    overrides: list[ParsedOverrideInput] = []
    for item in raw_overrides:
        if not isinstance(item, dict):
            raise ProfileValidationError("overrides 条目必须为映射")
        add_facts = _parse_facts_list(item.get("add_facts"))
        total_facts += len(add_facts)
        has_lock = "locked_level" in item
        lock_val: int | None = None
        if has_lock and item["locked_level"] is not None:
            if isinstance(item["locked_level"], bool):
                raise ProfileValidationError("locked_level 必须为整数")
            lock_val = int(item["locked_level"])
            if lock_val not in VALID_LOCK_LEVELS:
                raise ProfileValidationError(f"非法的 locked_level：{lock_val}")
        overrides.append(
            ParsedOverrideInput(
                member_id=str(item.get("member_id") or "").strip(),
                match_qq=str(item.get("match_qq") or "").strip(),
                match_name=str(item.get("match_name") or "").strip(),
                deleted=bool(item.get("deleted", False)),
                has_canonical_name="canonical_name" in item,
                canonical_name=(
                    None
                    if item.get("canonical_name") is None
                    else str(item.get("canonical_name"))
                ),
                has_bio="bio" in item,
                bio=None if item.get("bio") is None else str(item.get("bio")),
                has_locked_level=has_lock,
                locked_level=lock_val,
                add_qq_ids=_as_str_list(item.get("add_qq_ids"), field_name="add_qq_ids"),
                remove_qq_ids=_as_str_list(item.get("remove_qq_ids"), field_name="remove_qq_ids"),
                add_aliases=_as_str_list(item.get("add_aliases"), field_name="add_aliases"),
                remove_aliases=_as_str_list(
                    item.get("remove_aliases"), field_name="remove_aliases"
                ),
                add_facts=add_facts,
                remove_fact_keys=_as_str_list(
                    item.get("remove_fact_keys"), field_name="remove_fact_keys"
                ),
            )
        )

    if len(members) + len(overrides) > MAX_IMPORT_MEMBERS:
        raise ProfileValidationError(f"导入成员与覆写总数超过上限（{MAX_IMPORT_MEMBERS}）")
    if total_facts > MAX_IMPORT_FACTS:
        raise ProfileValidationError(f"导入事实总数超过上限（{MAX_IMPORT_FACTS}）")

    return ParsedProfileDocument(
        format_version="v2",
        scope=scope,
        members=members,
        overrides=overrides,
    )


def decode_profiles_yaml(
    raw_text: str,
    *,
    default_scope: str = GLOBAL_SCOPE_KEY,
    max_bytes: int = MAX_IMPORT_BYTES,
) -> ParsedProfileDocument:
    """Decode canonical v2 or legacy v1 member profiles YAML with DoS & quota checks."""
    data = load_restricted_yaml(raw_text, max_bytes=max_bytes)
    if data is None:
        return ParsedProfileDocument(format_version="v2", scope=default_scope)
    if not isinstance(data, dict):
        raise ProfileValidationError("YAML 顶层必须为映射对象")

    schema_version = data.get("schema_version")
    if schema_version is not None:
        if schema_version != 2:
            raise ProfileValidationError(f"不支持的 schema_version：{schema_version!r}（仅支持 2）")
        return _parse_v2_document(data, default_scope=default_scope)

    if "people" in data or "special_accounts" in data:
        return _parse_v1_document(data, default_scope=default_scope)

    if "members" in data or "overrides" in data:
        return _parse_v2_document(data, default_scope=default_scope)

    if not data:
        return ParsedProfileDocument(format_version="v2", scope=default_scope)

    raise ProfileValidationError(
        "无法识别的档案 YAML 结构：需包含 schema_version: 2 或 legacy people/special_accounts"
    )


def encode_profiles_yaml(
    members: list[EffectiveMember],
    *,
    scope_key: str,
    format_version: Literal["v2", "v1_compat"] = "v2",
    overrides_payload: list[dict[str, Any]] | None = None,
) -> str:
    """Serialize scope members (and optional group overrides) to YAML v2 or v1_compat."""
    if format_version == "v1_compat":
        people: list[dict[str, Any]] = []
        special_accounts: list[dict[str, Any]] = []
        for m in members:
            if m.is_override_deleted or m.hidden_by_zero_qq:
                continue
            if m.account_kind == "special_account":
                entry: dict[str, Any] = {
                    "qq_id": m.qq_ids[0] if m.qq_ids else "",
                    "canonical_name": m.canonical_name,
                }
                if m.aliases:
                    entry["aliases"] = list(m.aliases)
                if m.bio:
                    entry["note"] = m.bio
                special_accounts.append(entry)
            else:
                entry = {
                    "canonical_name": m.canonical_name,
                    "qq_ids": [str(q) for q in m.qq_ids],
                }
                if m.aliases:
                    entry["aliases"] = list(m.aliases)
                if m.bio:
                    entry["note"] = m.bio
                people.append(entry)
        doc: dict[str, Any] = {"people": people}
        if special_accounts:
            doc["special_accounts"] = special_accounts
        return yaml.safe_dump(doc, allow_unicode=True, sort_keys=False)

    serialized_members: list[dict[str, Any]] = []
    for m in members:
        if scope_key != GLOBAL_SCOPE_KEY and m.owner_scope == GLOBAL_SCOPE_KEY:
            # Global members in group v2 export are represented via overrides_payload.
            continue
        item: dict[str, Any] = {
            "member_id": m.member_id,
            "canonical_name": m.canonical_name,
            "account_kind": m.account_kind,
            "bio": m.bio,
            "locked_level": m.locked_level,
            "qq_ids": [str(q) for q in m.qq_ids],
            "aliases": list(m.aliases),
            "facts": [
                {
                    "category": f.category,
                    "fact_key": f.fact_key,
                    "content": f.content,
                    "confidence": f.confidence,
                }
                for f in m.facts
                if f.status == "active"
            ],
        }
        serialized_members.append(item)

    doc_v2: dict[str, Any] = {
        "schema_version": 2,
        "scope": scope_key,
        "members": serialized_members,
    }
    if scope_key != GLOBAL_SCOPE_KEY:
        doc_v2["overrides"] = list(overrides_payload or [])
    return yaml.safe_dump(doc_v2, allow_unicode=True, sort_keys=False)


def parse_legacy_vocab_text(raw_text: str) -> list[LegacyVocabMember]:
    """Parse the three legacy member sections from ``vocab.yaml`` without importing ``llm``."""
    section = ""
    entries: list[LegacyVocabMember] = []
    for raw_line in raw_text.splitlines():
        if not raw_line.strip():
            continue
        if not raw_line.startswith(" "):
            if ":" in raw_line:
                section = raw_line.split(":", 1)[0].strip()
            continue
        if section not in _VOCAB_MEMBER_SECTIONS:
            continue
        match = _VOCAB_MEMBER_LINE_RE.match(raw_line)
        if not match:
            continue
        name = match.group(1).strip()
        aliases_raw = match.group(2).strip()
        note = (match.group(3) or "").strip()
        aliases = tuple(alias.strip() for alias in aliases_raw.split(",") if alias.strip())
        if name:
            entries.append(LegacyVocabMember(name=name, aliases=aliases, note=note))
    return entries


def parse_legacy_vocab_file(path: str | Path) -> list[LegacyVocabMember]:
    """Read and parse legacy member sections from a ``vocab.yaml`` file."""
    vocab_path = Path(path)
    if not vocab_path.exists():
        return []
    return parse_legacy_vocab_text(vocab_path.read_text(encoding="utf-8"))


__all__ = [
    "LegacyVocabMember",
    "ParsedFactInput",
    "ParsedMemberInput",
    "ParsedOverrideInput",
    "ParsedProfileDocument",
    "RestrictedYamlLoader",
    "decode_profiles_yaml",
    "encode_profiles_yaml",
    "load_restricted_yaml",
    "parse_legacy_vocab_file",
    "parse_legacy_vocab_text",
]
