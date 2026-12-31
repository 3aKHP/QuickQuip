"""Process-local identity snapshots, independent of the model runtime."""
from __future__ import annotations

import json
import logging
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from quickquip.common.identity import (
    IDENTITY_SECTIONS,
    IdentityEntry,
    IdentityIndex,
    declared_entry_fields,
)
from quickquip.common.paths import LLM_IDENTITIES_YAML_PATH, STATS_JSON_PATH

logger = logging.getLogger(__name__)


class IdentityBackend(Protocol):
    """只读身份存储后端契约（由组合根注入，避免 common/ 反向依赖 profiles/）。"""

    def load_scope_index(self, scope: str) -> IdentityIndex | None: ...

    def close(self) -> None: ...


@dataclass(frozen=True, slots=True)
class IdentityQueryResolution:
    """按名字/别名/QQ 查人时的实体级消歧结果（统一计数 0-QQ 条目、有 QQ 条目与未建档名片）。"""

    entries: tuple[IdentityEntry, ...] = ()
    qqs: frozenset[str] = frozenset()
    unregistered_qqs: frozenset[str] = frozenset()
    entity_count: int = 0

    @property
    def is_ambiguous(self) -> bool:
        return self.entity_count >= 2


@dataclass
class IdentitySnapshot:
    index: IdentityIndex = field(default_factory=IdentityIndex)
    names: dict[str, str] = field(default_factory=dict)

    def name(self, qq, fallback="") -> str:
        qq = str(qq or "")
        registered = self.index.resolve_user(qq).canonical_name
        for value in (registered, self.names.get(qq), fallback):
            name = str(value or "").strip()
            if name and name != "未知" and name != qq and name != f"QQ{qq}":
                return name
        return f"QQ{qq}"

    def candidates(self, query: str) -> set[str]:
        query = query.strip().removeprefix("@")
        if query.startswith("QQ") and query[2:].isascii() and query[2:].isdigit():
            query = query[2:]
        if query.isascii() and query.isdigit():
            return {query}
        result = set()
        for entry in self.index.entries:
            if query in [entry.canonical_name, *entry.aliases, *entry.qq_ids]:
                result.update(q for q in entry.qq_ids if self.index.by_qq.get(q) is entry)
        result.update(q for q, name in self.names.items() if name == query)
        return result


    def primary_qq(self, candidates: set[str]) -> str | None:
        """优先按命中 IdentityEntry.qq_ids[0] 取主号；未登记候选回退 sorted(candidates)[0]。"""
        if not candidates:
            return None
        for entry in self.index.entries:
            if any(
                qq in candidates and self.index.by_qq.get(qq) is entry
                for qq in entry.qq_ids
            ):
                for qq in entry.qq_ids:
                    if self.index.by_qq.get(qq) is entry:
                        return qq
        return sorted(candidates)[0]

    def resolve_query(self, query: str) -> IdentityQueryResolution:
        """按独立实体计数解析查询：0-QQ 活跃条目、有 QQ 活跃条目与未建档名片各算独立实体。"""
        normalized = query.strip().removeprefix("@")
        if normalized.startswith("QQ") and normalized[2:].isascii() and normalized[2:].isdigit():
            normalized = normalized[2:]
        if not normalized:
            return IdentityQueryResolution()

        if normalized.isascii() and normalized.isdigit():
            entry = self.index.by_qq.get(normalized)
            if entry is not None:
                return IdentityQueryResolution(
                    entries=(entry,),
                    qqs=frozenset({normalized}),
                    unregistered_qqs=frozenset(),
                    entity_count=1,
                )
            return IdentityQueryResolution(
                entries=(),
                qqs=frozenset({normalized}),
                unregistered_qqs=frozenset({normalized}),
                entity_count=1,
            )

        matched_entries: list[IdentityEntry] = []
        seen_entry_ids: set[int] = set()
        qqs: set[str] = set()
        unregistered_qqs: set[str] = set()

        for entry in self.index.entries:
            if normalized in [entry.canonical_name, *entry.aliases, *entry.qq_ids]:
                entry_id = id(entry)
                if entry_id not in seen_entry_ids:
                    seen_entry_ids.add(entry_id)
                    matched_entries.append(entry)
                for qq in entry.qq_ids:
                    if self.index.by_qq.get(qq) is entry:
                        qqs.add(qq)

        for qq, card_name in self.names.items():
            if card_name != normalized:
                continue
            qqs.add(qq)
            entry = self.index.by_qq.get(qq)
            if entry is not None:
                entry_id = id(entry)
                if entry_id not in seen_entry_ids:
                    seen_entry_ids.add(entry_id)
                    matched_entries.append(entry)
            else:
                unregistered_qqs.add(qq)

        entity_count = len(seen_entry_ids) + len(unregistered_qqs)
        return IdentityQueryResolution(
            entries=tuple(matched_entries),
            qqs=frozenset(qqs),
            unregistered_qqs=frozenset(unregistered_qqs),
            entity_count=entity_count,
        )

    def ambiguous_query(self, query: str) -> bool:
        """统一判断查询是否命中 2 个及以上独立实体（含 0-QQ 成员）。"""
        return self.resolve_query(query).is_ambiguous

    def ambiguous(self, candidates: set[str]) -> bool:
        """Distinct entries are distinct people; one entry may own multiple QQs."""
        people = set()
        for qq in candidates:
            entry = self.index.by_qq.get(qq)
            people.add(("entry", id(entry)) if entry is not None else ("qq", qq))
        return len(people) > 1

    def mentionable_names(self) -> set[str]:
        """出站「@名字」解析的候选名集合：标准身份、别名与观察名片。

        必须保留 0-QQ 活跃条目，配合出站最长匹配防止排除长名后滑落误艾特更短名字。
        """
        names: set[str] = set()
        for entry in self.index.entries:
            names.add(entry.canonical_name)
            names.update(entry.aliases)
        names.update(self.names.values())
        return {name.strip() for name in names if name and name.strip()}


class IdentityRepository:
    def __init__(self, path=LLM_IDENTITIES_YAML_PATH, stats_path=STATS_JSON_PATH):
        self.path, self.stats_path = Path(path), Path(stats_path)
        self._files = OrderedDict()
        self._merged = OrderedDict()
        self._base_override: IdentityIndex | None = None
        self._backend: IdentityBackend | None = None
        self._lock = threading.RLock()
        self.names_provider = None

    def bind_backend(self, backend: IdentityBackend | None) -> None:
        """绑定只读身份存储后端（如 ProfileSnapshotBackend）；传 None 解绑回落 YAML。"""
        with self._lock:
            self._backend = backend
            self._merged.clear()

    def close(self) -> None:
        """关闭已绑定的只读观察后端连接。"""
        with self._lock:
            backend = self._backend
        if backend is not None:
            backend.close()

    def set_base_index(self, index: IdentityIndex):
        """Compatibility replacement, owned by the repository until explicit reload."""
        with self._lock:
            self._base_override = index
            self._merged.clear()

    def invalidate(self):
        with self._lock:
            self._base_override = None
            self._merged.clear()
            for key, (_, stamp, value) in list(self._files.items()):
                self._files[key] = (float("-inf"), object(), value)

    def _read(self, path, loader, empty):
        now = time.monotonic()
        last, stamp, value = self._files.get(path, (float("-inf"), None, empty))
        if now - last < 5:
            return value
        try:
            new_stamp = (path.stat().st_mtime_ns, path.stat().st_size) if path.exists() else None
            if new_stamp != stamp:
                value = loader(path) if new_stamp else empty
                stamp = new_stamp
        except Exception:
            logger.exception("身份快照加载失败，保留上次有效数据：%s", path)
        self._files[path] = (now, stamp, value)
        self._files.move_to_end(path)
        if len(self._files) > 1024:
            self._files.popitem(last=False)
        return value

    def snapshot(self, scope) -> IdentitySnapshot:
        scope = str(scope)
        with self._lock:
            index: IdentityIndex | None = None
            if self._base_override is None and self._backend is not None:
                try:
                    index = self._backend.load_scope_index(scope)
                except Exception:
                    logger.exception("身份存储后端加载失败，回退至 YAML：%s", scope)
                    index = None
            if index is None:
                index = (
                    self._base_override
                    if self._base_override is not None
                    else self._read(self.path, _load_index, IdentityIndex())
                )
                if scope.isascii() and scope.isdigit():
                    group = self._read(
                        self.path.parent / scope / "identities.yaml",
                        _load_index,
                        IdentityIndex(),
                    )
                    cached = self._merged.get(scope)
                    if cached is None or cached[0] is not index or cached[1] is not group:
                        cached = (index, group, index.merge(group))
                        self._merged[scope] = cached
                    self._merged.move_to_end(scope)
                    if len(self._merged) > 512:
                        self._merged.popitem(last=False)
                    index = cached[2]
            stats = self._read(self.stats_path, _load_stats, {})
            names = dict(stats.get(scope, {}).get("user_names", {}))
            if self.names_provider and not scope.startswith("private:"):
                names.update(self.names_provider(scope) or {})
            return IdentitySnapshot(index, names)


def _declares_substantive_entries(data) -> bool:
    """文档是否声明了实质条目（标准名或 QQ 号至少一项已填写）。

    字段选择与标量归一化复用解析层的 declared_entry_fields，
    「占位条目按不存在处理」的口径与条目解析保持单点一致。
    """
    for section in IDENTITY_SECTIONS:
        for entry in (data or {}).get(section, []) or []:
            canonical_name, qq_ids = declared_entry_fields(section, entry)
            if canonical_name or qq_ids:
                return True
    return False


def _load_index(path):
    # Validate the document before the compatibility parser; incomplete writes
    # must not replace a valid index.
    import yaml
    raw = path.read_text(encoding="utf-8")
    data = yaml.safe_load(raw)
    if data is not None and not isinstance(data, dict):
        raise ValueError("identity document must be a mapping")
    for section in IDENTITY_SECTIONS:
        entries = (data or {}).get(section, []) or []
        if not isinstance(entries, list) or any(not isinstance(entry, dict) for entry in entries):
            raise ValueError("identity entries must be mappings in a list")
    index = IdentityIndex.from_text(raw, path)
    if _declares_substantive_entries(data) and not index.entries:
        raise ValueError("identity document contains no valid entries")
    return index


def _load_stats(path):
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("stats must be a mapping")
    for group in data.values():
        if not isinstance(group, dict) or not isinstance(group.get("user_names", {}), dict):
            raise ValueError("group stats must contain a user_names mapping")
        if any(not isinstance(name, str) for name in group.get("user_names", {}).values()):
            raise ValueError("member names must be strings")
    return data


identities = IdentityRepository()
