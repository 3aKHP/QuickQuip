"""Prepare saved reply text and a separate citation-free delivery projection."""
from __future__ import annotations

from bisect import bisect_left
from collections.abc import Callable, Sequence
from copy import deepcopy
from dataclasses import dataclass, replace
import hashlib
import re
from typing import Any

from quickquip.common.sensitive_filter import DEFAULT_OUTPUT_FALLBACK, ScanResult, log_hits
from quickquip.llm.agent_records import TextPolicy
from quickquip.llm.citation_display import (
    DisplayProjection,
    project_citations,
    removed_source_ranges,
)
from quickquip.llm.provider.base import (
    LLMResponse,
    LLMWebSearchReport,
    strip_leading_reasoning_content,
)
from quickquip.llm.rendering import append_web_search_source_block


@dataclass(frozen=True, slots=True)
class PreparedReply:
    text: str
    display: DisplayProjection
    presentation: dict[str, Any] | None = None
    text_policy: TextPolicy = TextPolicy.ALLOWED
    web_search: LLMWebSearchReport | None = None
    search_filtered: bool = False
    search_query_blocked: bool = False


def plain_reply(text: str) -> PreparedReply:
    return PreparedReply(text, DisplayProjection(text, tuple(range(len(text))), len(text)))


def _valid_spans(spans: Sequence[tuple[int, int]], text: str) -> list[tuple[int, int]]:
    return [
        (start, end) for start, end in spans
        if type(start) is int and type(end) is int and 0 <= start < end <= len(text)
    ]


def prepare_reply(
    response: LLMResponse,
    *,
    empty_placeholder: str = "",
    sensitive_scan: Callable[[str], ScanResult] | None = None,
    scope_key: str = "",
) -> PreparedReply:
    """Prepare the same safe canonical text and display for recording and delivery."""
    raw = response.text or ""
    report = getattr(response, "web_search", None)
    spans = _valid_spans(getattr(response, "citation_spans", ()), raw)
    markers = _valid_spans(getattr(response, "opaque_citation_spans", ()), raw)
    removed_ranges: list[tuple[int, int]] = []
    search_filtered = False
    query_blocked = False
    if report is not None and sensitive_scan is not None:
        citation_hits = ScanResult()
        removed = {}
        for source in report.sources:
            title_scan = sensitive_scan(source.title)
            url_scan = sensitive_scan(source.url)
            citation_hits.hits.extend(title_scan.hits)
            citation_hits.hits.extend(url_scan.hits)
            if title_scan.blocked or url_scan.blocked:
                removed[source.url] = source.title.strip()
        for query in report.queries:
            query_scan = sensitive_scan(query)
            citation_hits.hits.extend(query_scan.hits)
            query_blocked = query_blocked or query_scan.blocked
        if citation_hits.hits:
            log_hits("output_citation", scope_key, citation_hits)
        if removed:
            removed_ranges = removed_source_ranges(raw, spans, markers, removed)
        search_filtered = bool(removed) or query_blocked
        if search_filtered:
            report = replace(
                report,
                queries=[] if query_blocked else report.queries,
                sources=[source for source in report.sources if source.url not in removed],
                raw_metadata=None,
            )

    cleaned = strip_leading_reasoning_content(raw)
    offset = len(raw.rstrip()) - len(cleaned)
    positions = list(range(offset, offset + len(cleaned)))
    # Keep raw offsets through both citation removal and canonical newline cleanup.
    if removed_ranges:
        discarded = {index for start, end in removed_ranges for index in range(start, end)}
        positions = [index for index in positions if index not in discarded]
        while positions and raw[positions[-1]].isspace():
            positions.pop()
        first = 0
        while first < len(positions) and raw[positions[first]].isspace():
            first += 1
        positions = positions[first:]
        cleaned = "".join(raw[index] for index in positions)
    discard: set[int] = set()
    for match in re.finditer(r"\n{3,}", cleaned):
        discard.update(range(match.start() + 2, match.end()))
    positions = [p for i, p in enumerate(positions) if i not in discard]
    text = "".join(raw[p] for p in positions)
    if sensitive_scan is not None and text:
        body_scan = sensitive_scan(text)
        if body_scan.hits:
            log_hits("output", scope_key, body_scan)
        if body_scan.blocked:
            return replace(plain_reply(DEFAULT_OUTPUT_FALLBACK),
                           text_policy=TextPolicy.REPLACED_BY_FILTER)
    if not text:
        text = empty_placeholder
    spans = [(bisect_left(positions, start), bisect_left(positions, end)) for start, end in spans]
    markers = [(bisect_left(positions, start), bisect_left(positions, end))
               for start, end in markers]
    spans = [(start, end) for start, end in spans if start < end]
    markers = [(start, end) for start, end in markers if start < end]
    tail_start = None
    if report is not None and text:
        appended = append_web_search_source_block(text, report)
        if appended != text:
            tail_start = len(text)
            text = appended
    display = project_citations(text, spans, generated_tail_start=tail_start, opaque_spans=markers)
    metadata = None
    if report is not None or spans or display.hidden_ranges:
        metadata = {
            "version": 1,
            "text_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            "citation_spans": [list(span) for span in spans],
            "opaque_spans": [list(span) for span in markers],
            "hidden_ranges": [list(span) for span in display.hidden_ranges],
            "display_text": display.text,
            "generated_tail_start": tail_start,
            "search": None if report is None else {
                "queries": list(report.queries),
                "sources": [{"title": s.title, "url": s.url} for s in report.sources],
                "raw_metadata": deepcopy(report.raw_metadata),
            },
        }
    return PreparedReply(
        text, display, metadata, web_search=report, search_filtered=search_filtered,
        search_query_blocked=query_blocked,
    )


def validate_presentation(value: dict[str, Any], text: str) -> None:
    """Validate new persisted presentation records against their canonical text."""
    if (not isinstance(value, dict) or type(value.get("version")) is not int
            or value["version"] != 1
            or value.get("text_sha256") != hashlib.sha256(text.encode("utf-8")).hexdigest()):
        raise ValueError("invalid reply presentation version or text fingerprint")
    for key in ("citation_spans", "hidden_ranges", "opaque_spans"):
        ranges = value.get(key, [] if key == "opaque_spans" else None)
        if not isinstance(ranges, list):
            raise ValueError("invalid reply presentation ranges")
        for pair in ranges:
            if (not isinstance(pair, list) or len(pair) != 2
                    or any(type(i) is not int for i in pair)
                    or not 0 <= pair[0] <= pair[1] <= len(text)):
                raise ValueError("reply presentation range outside canonical text")
    tail = value.get("generated_tail_start")
    if tail is not None and (type(tail) is not int or not 0 <= tail <= len(text)):
        raise ValueError("invalid generated source tail range")
    if not isinstance(value.get("display_text"), str):
        raise ValueError("missing frozen reply display text")
