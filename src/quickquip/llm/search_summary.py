"""Bounded built-in web search summary persistence and cross-turn replay formatting.

Stores only low-token provenance metadata (queries + source title/url) per
provider Turn, strictly excluding webpage body snippets, cited_text,
encrypted_content, and raw provider metadata (aligned with #357 / #388).
"""
from __future__ import annotations

import json
import re
from collections.abc import Sequence
from typing import Any
from urllib.parse import urlsplit

from quickquip.llm.provider.base import LLMWebSearchReport

SEARCH_SUMMARY_VERSION = 1
MAX_SEARCH_SUMMARY_QUERIES = 8
MAX_SEARCH_SUMMARY_SOURCES = 10
MAX_SEARCH_SUMMARY_QUERY_CHARS = 200
MAX_SEARCH_SUMMARY_TITLE_CHARS = 160
MAX_SEARCH_SUMMARY_URL_CHARS = 512
MAX_SEARCH_SUMMARY_BYTES = 4096

_REMINDER_TAIL = "核对网页细节需重新检索。"
_URL_TOKEN_RE = re.compile(r"https?://[^\s<>()\[\]\"'`]+")
_TRAILING_URL_PUNCT = ".,;:!?。，；：！？）》】」』'\""
_ALLOWED_TOP_KEYS = frozenset({"version", "queries", "sources"})
_ALLOWED_SOURCE_KEYS = frozenset({"title", "url"})


def _compact_json_bytes(payload: dict[str, Any]) -> int:
    return len(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    )


def _clean_text(value: Any, max_chars: int) -> str:
    if not isinstance(value, str):
        return ""
    collapsed = " ".join(value.split())
    if not collapsed:
        return ""
    return collapsed[:max_chars].rstrip()


def _valid_http_url(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    url = value.strip()
    if not url or len(url) > MAX_SEARCH_SUMMARY_URL_CHARS:
        return ""
    try:
        parsed = urlsplit(url)
    except ValueError:
        return ""
    return url if parsed.scheme in {"http", "https"} and parsed.hostname else ""


def build_search_summary(report: LLMWebSearchReport | None) -> dict[str, Any] | None:
    """Build a bounded, deduplicated search summary payload from an LLMWebSearchReport."""
    if report is None:
        return None

    queries: list[str] = []
    seen_queries: set[str] = set()
    for raw_query in report.queries:
        query = _clean_text(raw_query, MAX_SEARCH_SUMMARY_QUERY_CHARS)
        if not query or query in seen_queries:
            continue
        seen_queries.add(query)
        queries.append(query)
        if len(queries) >= MAX_SEARCH_SUMMARY_QUERIES:
            break

    sources: list[dict[str, str]] = []
    url_to_index: dict[str, int] = {}
    for source in report.sources:
        url = _valid_http_url(getattr(source, "url", None))
        if not url:
            continue
        title = _clean_text(getattr(source, "title", ""), MAX_SEARCH_SUMMARY_TITLE_CHARS)
        existing_idx = url_to_index.get(url)
        if existing_idx is not None:
            if not sources[existing_idx]["title"] and title:
                sources[existing_idx]["title"] = title
            continue
        if len(sources) >= MAX_SEARCH_SUMMARY_SOURCES:
            continue
        url_to_index[url] = len(sources)
        sources.append({"title": title, "url": url})

    if not queries and not sources:
        return None

    payload: dict[str, Any] = {
        "version": SEARCH_SUMMARY_VERSION,
        "queries": queries,
        "sources": sources,
    }
    # Drop trailing sources wholesale (never slice URLs), then queries, to fit byte budget.
    while _compact_json_bytes(payload) > MAX_SEARCH_SUMMARY_BYTES:
        if payload["sources"]:
            payload["sources"].pop()
        elif payload["queries"]:
            payload["queries"].pop()
        else:
            return None

    if not payload["queries"] and not payload["sources"]:
        return None
    return payload


def validate_search_summary(payload: Any) -> dict[str, Any]:
    """Validate a persisted search_summary payload strictly against the schema whitelist."""
    if not isinstance(payload, dict):
        raise ValueError("search_summary 必须是 dict")
    extra_top = set(payload.keys()) - _ALLOWED_TOP_KEYS
    if extra_top or set(payload.keys()) != _ALLOWED_TOP_KEYS:
        raise ValueError(f"search_summary 包含非法字段：{sorted(extra_top) or '缺少必需字段'}")
    if payload.get("version") != SEARCH_SUMMARY_VERSION:
        raise ValueError(f"search_summary version 必须为 {SEARCH_SUMMARY_VERSION}")
    queries = payload.get("queries")
    sources = payload.get("sources")
    if not isinstance(queries, list) or len(queries) > MAX_SEARCH_SUMMARY_QUERIES:
        raise ValueError("search_summary.queries 形态非法或超出条数上限")
    clean_queries: list[str] = []
    seen_queries: set[str] = set()
    for q in queries:
        if not isinstance(q, str) or not q or len(q) > MAX_SEARCH_SUMMARY_QUERY_CHARS:
            raise ValueError("search_summary.queries 条目非法或超长")
        if q in seen_queries:
            raise ValueError("search_summary.queries 存在重复项")
        seen_queries.add(q)
        clean_queries.append(q)
    if not isinstance(sources, list) or len(sources) > MAX_SEARCH_SUMMARY_SOURCES:
        raise ValueError("search_summary.sources 形态非法或超出条数上限")
    clean_sources: list[dict[str, str]] = []
    seen_urls: set[str] = set()
    for entry in sources:
        if not isinstance(entry, dict) or set(entry.keys()) != _ALLOWED_SOURCE_KEYS:
            raise ValueError("search_summary.sources 条目字段必须严格为 title/url")
        title = entry.get("title")
        if not isinstance(title, str) or len(title) > MAX_SEARCH_SUMMARY_TITLE_CHARS:
            raise ValueError("search_summary.sources.title 非法或超长")
        url = _valid_http_url(entry.get("url"))
        if not url or url != entry.get("url"):
            raise ValueError("search_summary.sources.url 必须为合法 http/https URL")
        if url in seen_urls:
            raise ValueError("search_summary.sources 存在重复 URL")
        seen_urls.add(url)
        clean_sources.append({"title": title, "url": url})
    if not clean_queries and not clean_sources:
        raise ValueError("search_summary 至少包含一项 query 或 source")
    normalized = {
        "version": SEARCH_SUMMARY_VERSION,
        "queries": clean_queries,
        "sources": clean_sources,
    }
    if _compact_json_bytes(normalized) > MAX_SEARCH_SUMMARY_BYTES:
        raise ValueError(f"search_summary 超过 {MAX_SEARCH_SUMMARY_BYTES} 字节上限")
    return normalized


def has_search_summary(summary: Any) -> bool:
    if not isinstance(summary, dict):
        return False
    queries = summary.get("queries")
    sources = summary.get("sources")
    return bool(
        (isinstance(queries, list) and any(isinstance(q, str) and q for q in queries))
        or (
            isinstance(sources, list)
            and any(isinstance(s, dict) and s.get("url") for s in sources)
        )
    )


def extract_urls_from_text(text: str) -> set[str]:
    """Extract exact complete http/https URLs from prose or markdown links."""
    urls: set[str] = set()
    for match in _URL_TOKEN_RE.findall(text):
        cleaned = match.rstrip(_TRAILING_URL_PUNCT)
        if cleaned:
            urls.add(cleaned)
    return urls


def extract_readable_from_native_blocks(
    blocks: Sequence[dict[str, Any]],
) -> tuple[set[str], set[str], str]:
    """Extract queries, URLs, and stable non-thought text readable in native_content blocks.

    Excludes ``thought`` blocks (stripped in budget tier 0) and Gemini
    ``toolCall``/``toolResponse`` blocks (stripped on HTTP 400 signature retry)
    so downgraded requests never lose deduplicated queries or sources.
    """
    readable_queries: set[str] = set()
    readable_urls: set[str] = set()
    text_parts: list[str] = []

    def _add_query(val: Any) -> None:
        cleaned = _clean_text(val, MAX_SEARCH_SUMMARY_QUERY_CHARS)
        if cleaned:
            readable_queries.add(cleaned)

    def _add_url(val: Any) -> None:
        url = _valid_http_url(val)
        if url:
            readable_urls.add(url)

    for block in blocks:
        if not isinstance(block, dict):
            continue
        if block.get("thought") is True:
            continue
        btype = block.get("type")
        if btype == "text" and isinstance(block.get("text"), str):
            text_parts.append(block["text"])
        if isinstance(block.get("text"), str) and btype is None:
            # Gemini non-thought text part
            text_parts.append(block["text"])
        if btype == "web_search_call":
            action = block.get("action")
            if isinstance(action, dict):
                _add_query(action.get("query"))
                if isinstance(action.get("queries"), list):
                    for q in action["queries"]:
                        _add_query(q)
                _add_url(action.get("url"))
                if isinstance(action.get("sources"), list):
                    for src in action["sources"]:
                        if isinstance(src, dict):
                            _add_url(src.get("url"))
        if btype == "message" and isinstance(block.get("content"), list):
            for part in block["content"]:
                if not isinstance(part, dict):
                    continue
                if isinstance(part.get("text"), str):
                    text_parts.append(part["text"])
                if isinstance(part.get("annotations"), list):
                    for ann in part["annotations"]:
                        if isinstance(ann, dict):
                            _add_url(ann.get("url"))

    return readable_queries, readable_urls, "\n".join(text_parts)


def missing_search_items(
    summary: dict[str, Any] | None,
    *,
    visible_text: str = "",
    readable_queries: set[str] = frozenset(),
    readable_urls: set[str] = frozenset(),
) -> tuple[list[str], list[dict[str, str]]]:
    """Return (missing_queries, missing_sources) not already readable in model history."""
    if not has_search_summary(summary):
        return [], []
    assert isinstance(summary, dict)
    normalized_text = " ".join(visible_text.split())
    text_urls = extract_urls_from_text(visible_text)
    all_readable_urls = set(readable_urls) | text_urls
    queries = [
        q for q in (summary.get("queries") or [])
        if (
            isinstance(q, str)
            and q
            and q not in readable_queries
            and " ".join(q.split()) not in normalized_text
        )
    ]
    sources = [
        {"title": str(s.get("title") or ""), "url": str(s["url"])}
        for s in (summary.get("sources") or [])
        if (
            isinstance(s, dict)
            and isinstance(s.get("url"), str)
            and s["url"]
            and s["url"] not in all_readable_urls
        )
    ]
    return queries, sources


def _format_source_entry(source: dict[str, str]) -> str:
    title = source.get("title", "").strip()
    url = source["url"]
    return f"{title} ({url})" if title else url


def format_search_summary_line(
    queries: Sequence[str],
    sources: Sequence[dict[str, str]],
    *,
    turn_index: int | None = None,
    char_budget: int | None = None,
) -> str:
    """Format a compact cross-turn built-in search provenance line.

    Aligned with #357: states queries and returned source URLs without
    claiming webpage body text remains in context. When ``char_budget`` is set,
    drops whole trailing sources (never slicing URLs) then queries as needed.
    """
    q_list = list(queries)
    s_list = list(sources)
    if not q_list and not s_list:
        return ""

    header = (
        f"Turn {turn_index} 历史内置搜索记录"
        if turn_index is not None
        else "历史内置搜索记录"
    )

    def _render(qs: list[str], ss: list[dict[str, str]]) -> str:
        parts = [header]
        if qs:
            parts.append("查询：" + "；".join(qs))
        if ss:
            parts.append("返回来源：" + "；".join(_format_source_entry(s) for s in ss))
        parts.append(_REMINDER_TAIL)
        return "｜".join(parts)

    line = _render(q_list, s_list)
    if char_budget is None or len(line) <= char_budget:
        return line

    while len(line) > char_budget:
        if s_list:
            s_list.pop()
        elif q_list:
            q_list.pop()
        else:
            return ""
        if not q_list and not s_list:
            return ""
        line = _render(q_list, s_list)
    return line
