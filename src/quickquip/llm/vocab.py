from __future__ import annotations

from dataclasses import dataclass, field
import logging
from pathlib import Path
import re

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class VocabEntry:
    name: str
    aliases: list[str]
    note: str = ""


@dataclass(slots=True)
class VocabMatch:
    name: str
    alias: str
    note: str = ""


@dataclass(slots=True)
class VocabIndex:
    entries: list[VocabEntry] = field(default_factory=list)
    glossary: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_file(
        cls,
        path: str | Path,
        *,
        include_members: bool = False,
    ) -> "VocabIndex":
        vocab_path = Path(path)
        if not vocab_path.exists():
            return cls()

        section = ""
        entries: list[VocabEntry] = []
        glossary: dict[str, str] = {}

        try:
            raw_text = vocab_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            logger.warning("无法读取词表文件 %s：%s", vocab_path, exc)
            return cls()

        for raw_line in raw_text.splitlines():
            if not raw_line.strip():
                continue

            if not raw_line.startswith(" "):
                if ":" in raw_line:
                    section = raw_line.split(":", 1)[0].strip()
                continue

            if include_members and section in {"核心成员", "次核心成员", "次核心成员追加"}:
                match = re.match(r"^\s{2,}([^:]+):\s*\[(.*?)\]\s*(?:#\s*(.*))?$", raw_line)
                if not match:
                    continue
                name = match.group(1).strip()
                aliases_raw = match.group(2).strip()
                note = (match.group(3) or "").strip()
                aliases = [alias.strip() for alias in aliases_raw.split(",") if alias.strip()]
                entries.append(VocabEntry(name=name, aliases=aliases, note=note))
                continue

            if section == "部分黑话解析":
                match = re.match(r"^\s{2,}([^：:]+)[：:]\s*(.+)$", raw_line)
                if not match:
                    continue
                glossary[match.group(1).strip()] = match.group(2).strip()

        return cls(entries=entries, glossary=glossary)

    @classmethod
    def from_file_with_members(cls, path: str | Path) -> "VocabIndex":
        """静态解析旧版 vocab.yaml 的成员三段与黑话段，供迁移与离线检查复用。"""
        return cls.from_file(path, include_members=True)

    def find_matches(self, text: str, limit: int = 4) -> list[VocabMatch]:
        """运行期不再由词表匹配成员（成员身份与别名已统一收口至 member_profiles.db）。"""
        _ = (text, limit)
        return []

    def merge(self, other: "VocabIndex") -> "VocabIndex":
        """Return a new VocabIndex with *other* overriding/adding to *self*."""
        merged_entries: dict[str, VocabEntry] = {e.name: e for e in self.entries}
        for entry in other.entries:
            merged_entries[entry.name] = entry
        merged_glossary = {**self.glossary, **other.glossary}
        return VocabIndex(entries=list(merged_entries.values()), glossary=merged_glossary)

    def find_glossary(self, text: str, limit: int = 3) -> list[tuple[str, str]]:
        normalized = text.strip()
        if not normalized:
            return []

        matches: list[tuple[str, str]] = []
        for term, meaning in sorted(
            self.glossary.items(), key=lambda item: len(item[0]), reverse=True
        ):
            if term not in normalized:
                continue
            matches.append((term, meaning))
            if len(matches) >= limit:
                break
        return matches
