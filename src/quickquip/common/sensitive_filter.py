"""Sensitive content filter for LLM-bound traffic.

Two-tier word matching backed by two Aho-Corasick automatons:

- **block**: any hit short-circuits the LLM call (input side) or substitutes a
  canned fallback (output side). Use for content where letting the message
  through is itself a compliance/safety risk.
- **soft**: hits are logged for monitoring but the message is allowed to
  proceed. Use for noisy or context-sensitive terms where false positives
  would hurt UX more than the rare miss costs us.

The actual word list lives in ``config/sensitive_words.toml`` (gitignored).
The ``.example`` template ships only generic anti-fraud / anti-spam words so
the project remains shareable; deployers fill in their own jurisdiction-
specific terms following ``docs/admin/sensitive-filter.md``.

Hits are reported with a SHA-256 hash of the matched word, never the plain
text — log files themselves can otherwise become a compliance liability.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from hashlib import sha256
import logging
from pathlib import Path
import tomllib
from typing import Iterable

from quickquip.common.config_utils import as_dict
from quickquip.common.paths import CONFIG_SENSITIVE_WORDS_TOML


logger = logging.getLogger(__name__)


SENSITIVE_WORDS_TOML = CONFIG_SENSITIVE_WORDS_TOML

DEFAULT_BLOCK_REPLY = "这条消息我不太能接，换个话题吧。"
DEFAULT_OUTPUT_FALLBACK = "（这条回复被安全过滤拦下了，换个话题吧）"
SCRUB_PLACEHOLDER = "[内容已屏蔽]"


@dataclass(slots=True, frozen=True)
class ScanHit:
    category: str
    severity: str  # "block" | "soft"
    word_hash: str  # short SHA-256 prefix of the matched word
    start: int  # inclusive character offset in the original text
    end: int  # exclusive character offset in the original text


@dataclass(slots=True)
class ScanResult:
    hits: list[ScanHit] = field(default_factory=list)

    @property
    def blocked(self) -> bool:
        return any(h.severity == "block" for h in self.hits)

    @property
    def has_soft(self) -> bool:
        return any(h.severity == "soft" for h in self.hits)

    def block_categories(self) -> list[str]:
        seen: set[str] = set()
        ordered: list[str] = []
        for h in self.hits:
            if h.severity == "block" and h.category not in seen:
                seen.add(h.category)
                ordered.append(h.category)
        return ordered


class _AhoCorasick:
    """Minimal Aho-Corasick automaton.

    Pure Python because the expected word list size (a few thousand entries)
    runs well under a millisecond per group message. Avoids adding a C
    extension dependency. If the word list ever grows past ~50k entries,
    swap to ``pyahocorasick`` here.
    """

    __slots__ = ("_goto", "_fail", "_output", "_built")

    def __init__(self) -> None:
        self._goto: list[dict[str, int]] = [{}]
        self._fail: list[int] = [0]
        # node_id -> list of (word, payload)
        self._output: list[list[tuple[str, object]]] = [[]]
        self._built = False

    def add(self, word: str, payload: object) -> None:
        if not word:
            return
        if self._built:
            raise RuntimeError("automaton frozen; rebuild instead of adding")
        node = 0
        for ch in word:
            nxt = self._goto[node].get(ch)
            if nxt is None:
                nxt = len(self._goto)
                self._goto.append({})
                self._fail.append(0)
                self._output.append([])
                self._goto[node][ch] = nxt
            node = nxt
        self._output[node].append((word, payload))

    def build(self) -> None:
        queue: deque[int] = deque()
        for ch, child in self._goto[0].items():
            self._fail[child] = 0
            queue.append(child)
        while queue:
            r = queue.popleft()
            for ch, child in self._goto[r].items():
                queue.append(child)
                state = self._fail[r]
                while state and ch not in self._goto[state]:
                    state = self._fail[state]
                self._fail[child] = self._goto[state].get(ch, 0)
                if self._fail[child] == child:
                    self._fail[child] = 0
                self._output[child].extend(self._output[self._fail[child]])
        self._built = True

    def search(self, text: str) -> Iterable[tuple[int, int, str, object]]:
        if not self._built:
            return
        node = 0
        for i, ch in enumerate(text):
            while node and ch not in self._goto[node]:
                node = self._fail[node]
            node = self._goto[node].get(ch, 0)
            for word, payload in self._output[node]:
                yield (i - len(word) + 1, i + 1, word, payload)


_FORMAT_CHARS = frozenset("\u200b\u200c\u200d\ufeff\u00ad")


def _normalize(text: str, *, ascii_track: bool) -> tuple[str, list[int]]:
    """Casefold while retaining the original index of each normalized character."""
    cleaned: list[str] = []
    origin: list[int] = []
    for index, char in enumerate(text):
        if char in _FORMAT_CHARS:
            continue
        if char in (" ", "\t"):
            if not ascii_track or (cleaned and cleaned[-1] == " "):
                continue
            char = " "
        folded = char.casefold()
        cleaned.extend(folded)
        origin.extend([index] * len(folded))
    return "".join(cleaned), origin


def _ascii_alnum(char: str) -> bool:
    return char.isascii() and char.isalnum()


def _word_hash(word: str) -> str:
    return sha256(word.encode("utf-8")).hexdigest()[:12]


@dataclass(slots=True, frozen=True)
class _Payload:
    category: str
    severity: str
    word_hash: str


@dataclass(slots=True, frozen=True)
class _FilterState:
    tracks: tuple[tuple[bool, _AhoCorasick], ...] = ()
    block_count: int = 0
    soft_count: int = 0


class SensitiveFilter:
    """Two-tier sensitive-word matcher backed by Aho-Corasick.

    Construct via :meth:`from_toml` (loads ``config/sensitive_words.toml``)
    or :meth:`empty` for tests / disabled deployments. Reload by calling
    :meth:`load_toml` — both matching tracks are replaced atomically so
    in-flight scans always see a consistent state.
    """

    __slots__ = ("_state",)

    def __init__(self) -> None:
        self._state = _FilterState()

    @classmethod
    def empty(cls) -> "SensitiveFilter":
        return cls()

    @classmethod
    def from_toml(cls, path: str | Path = SENSITIVE_WORDS_TOML) -> "SensitiveFilter":
        instance = cls()
        instance.load_toml(path)
        return instance

    def load_toml(self, path: str | Path) -> bool:
        """Replace the in-memory matching tracks with words from ``path``.

        Returns ``True`` when the file is applied (including missing file,
        treated as empty word list), and ``False`` on IO/TOML errors while
        preserving the previous in-memory state.
        """
        config_path = Path(path)
        if not config_path.exists():
            logger.warning(
                "sensitive_filter: %s not found; running without word list",
                config_path,
            )
            self._state = _FilterState()
            return True

        try:
            with config_path.open("rb") as fh:
                data = tomllib.load(fh)
        except (OSError, tomllib.TOMLDecodeError) as exc:
            logger.error("sensitive_filter: failed to load %s: %s", config_path, exc)
            return False

        tracks: dict[bool, _AhoCorasick] = {}
        counts = {"block": 0, "soft": 0}
        seen: set[tuple[bool, str]] = set()

        def _extract_words(raw: object) -> list[str]:
            # Each category section in the TOML is `[block.fraud] words = [...]`
            # which tomllib parses as ``{"words": [...]}``. We accept either
            # the wrapped form or a bare list (older drafts may have used the
            # bare form).
            if isinstance(raw, list):
                return [str(item) for item in raw]
            if isinstance(raw, dict):
                inner = raw.get("words", [])
                if isinstance(inner, list):
                    return [str(item) for item in inner]
            return []

        for severity in counts:
            for category, raw in as_dict(data.get(severity)).items():
                for word_str in _extract_words(raw):
                    ascii_track = word_str.isascii()
                    word, _ = _normalize(word_str, ascii_track=ascii_track)
                    key = (ascii_track, word)
                    if not word.strip(" ") or key in seen:
                        continue
                    seen.add(key)
                    if ascii_track not in tracks:
                        tracks[ascii_track] = _AhoCorasick()
                    payload = _Payload(str(category), severity, _word_hash(word))
                    tracks[ascii_track].add(word, payload)
                    counts[severity] += 1

        for automaton in tracks.values():
            automaton.build()
        self._state = _FilterState(tuple(tracks.items()), counts["block"], counts["soft"])
        logger.info(
            "sensitive_filter: loaded %d block, %d soft from %s",
            counts["block"], counts["soft"], config_path,
        )
        return True

    @property
    def is_loaded(self) -> bool:
        return bool(self._state.tracks)

    @property
    def stats(self) -> dict[str, int]:
        state = self._state
        return {
            "total": state.block_count + state.soft_count,
            "block": state.block_count,
            "soft": state.soft_count,
        }

    def scan(self, text: str) -> ScanResult:
        if not text:
            return ScanResult()
        hits: dict[tuple[int, int, str], ScanHit] = {}
        for ascii_track, automaton in self._state.tracks:
            normalized, origin = _normalize(text, ascii_track=ascii_track)
            for start, end, word, payload in automaton.search(normalized):
                if ascii_track and (
                    (start > 0 and _ascii_alnum(normalized[start - 1]))
                    or (end < len(normalized) and _ascii_alnum(normalized[end]))
                ):
                    continue
                assert isinstance(payload, _Payload)
                orig_start, orig_end = origin[start], origin[end - 1] + 1
                key = (orig_start, orig_end, word)
                previous = hits.get(key)
                if previous is None or (
                    previous.severity == "soft" and payload.severity == "block"
                ):
                    hits[key] = ScanHit(
                        payload.category, payload.severity, payload.word_hash, orig_start, orig_end,
                    )
        return ScanResult(sorted(hits.values(), key=lambda hit: (hit.end, hit.start)))

    def scrub(
        self, text: str, placeholder: str = SCRUB_PLACEHOLDER, *, severity: str = "block",
    ) -> str:
        """Replace matches at the selected severity, preserving surrounding text."""
        if not self.is_loaded:
            return text
        result = self.scan(text)
        block_spans = sorted(
            ((h.start, h.end) for h in result.hits if h.severity == severity),
            key=lambda s: s[0],
        )
        if not block_spans:
            return text
        merged: list[tuple[int, int]] = []
        cur_start, cur_end = block_spans[0]
        for s, e in block_spans[1:]:
            if s <= cur_end:
                cur_end = max(cur_end, e)
            else:
                merged.append((cur_start, cur_end))
                cur_start, cur_end = s, e
        merged.append((cur_start, cur_end))

        out: list[str] = []
        cursor = 0
        for s, e in merged:
            out.append(text[cursor:s])
            out.append(placeholder)
            cursor = e
        out.append(text[cursor:])
        return "".join(out)


# Module-level singleton, lazy-loaded on first import by the app layer.
_INSTANCE: SensitiveFilter | None = None


def get_filter() -> SensitiveFilter:
    """Return the process-wide filter, building it on first call."""
    global _INSTANCE
    if _INSTANCE is None:
        _INSTANCE = SensitiveFilter.from_toml(SENSITIVE_WORDS_TOML)
    return _INSTANCE


def reload_filter() -> SensitiveFilter:
    """Force reload from disk; preserve previous instance on IO/TOML error."""
    global _INSTANCE
    candidate = SensitiveFilter()
    if candidate.load_toml(SENSITIVE_WORDS_TOML):
        _INSTANCE = candidate
        return candidate
    if _INSTANCE is None:
        _INSTANCE = candidate
    logger.warning(
        "sensitive_filter: reload failed for %s; retaining previous filter instance",
        SENSITIVE_WORDS_TOML,
    )
    return _INSTANCE


def log_hits(channel: str, scope: str, result: ScanResult) -> None:
    """Emit a hit summary at WARNING/INFO level without leaking matched text.

    ``channel`` identifies the pipeline boundary, such as ``input``,
    ``tool_result:search_web`` or ``generation_input:draw``. ``scope`` is
    the chat scope key (group id or ``private:USER_ID``). We log category
    and word hash so on-call can correlate spikes without the log file itself
    becoming a sensitive artifact.
    """
    if not result.hits:
        return
    block_summary = [
        f"{h.category}:{h.word_hash}" for h in result.hits if h.severity == "block"
    ]
    soft_summary = [
        f"{h.category}:{h.word_hash}" for h in result.hits if h.severity == "soft"
    ]
    if block_summary:
        logger.warning(
            "sensitive_filter[%s] blocked scope=%s hits=%s",
            channel, scope, ",".join(block_summary),
        )
    elif soft_summary:
        logger.info(
            "sensitive_filter[%s] soft-flagged scope=%s hits=%s",
            channel, scope, ",".join(soft_summary),
        )


def scan_and_log(
    text: str,
    *,
    channel: str,
    scope: str,
    sensitive_filter: SensitiveFilter | None = None,
) -> ScanResult:
    """Scan one text boundary and emit the standard privacy-safe hit log."""
    active_filter = sensitive_filter or get_filter()
    result = active_filter.scan(text)
    if result.hits:
        log_hits(channel, scope, result)
    return result
