"""Pinned Codex standalone search command contract and result projection.

Derived from openai/codex 77873dd0d284aeba7ce849b995b28ee8f4498d73,
Apache-2.0. The schema is generated with schemars 0.8.22 and serialized
through codex-tools JsonSchema; metadata absent from that wire type is dropped.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from importlib.resources import files
import json
import re
from typing import Any, Callable, Literal

TOOL_NAME = "web_run"
PROFILE_ID = "codex-relay-standalone-search"
WEBRUN_PROFILE_ID = "codex-relay-hosted-tools-with-webrun"
DEFAULT_DIRECTED_TOKEN_BUDGET = 2400
_SCHEMA = json.loads(
    files("quickquip.search").joinpath("responses_web_schema.json").read_text(encoding="utf-8")
)
DESCRIPTION = (
    files("quickquip.search").joinpath("responses_web_description.txt").read_text(encoding="utf-8")
)
COMPACT_DESCRIPTION = (
    files("quickquip.search")
    .joinpath("responses_web_compact_description.txt")
    .read_text(encoding="utf-8")
)
MAX_OPERATIONS = 64
MAX_RESULT_BYTES = 24_576
_COMPACT_MODEL_MARKERS = ("gpt-6.2", "gpt-6.3", "sol", "astra")
_VALID_SECTION_HEADER_RE = re.compile(
    r"(?m)^[^\n]{0,700}\((https?://[^\n )]+)\)\n\ue200cite\ue202(turn\d\w{1,64})\ue201"
)
_SECTION_HEADER_RE = _VALID_SECTION_HEADER_RE
_ANY_SECTION_HEADER_RE = re.compile(
    r"(?m)^(?:(?P<title>[^\n]{0,700})\((?P<url>https?://[^\n )]+)\)"
    r"|(?P<err>Internal Error|Error) \(\))\n\ue200cite\ue202(?P<ref>turn\d\w{1,64})\ue201"
)
_PARSE_ERROR_RE = re.compile(r"(?:^|\n)Error parsing function call:")
_ITEM_ERROR_RE = re.compile(r"(?:^|\n)(?:Internal Error|Error) \(\)")
_NUMBERED_LINE_RE = re.compile(r"^L(\d+):(.*)$")
_ERROR_SECTION_MAX_TOKENS = 80
_ERROR_SECTIONS_BUDGET_RATIO = 5  # At most 1/5 of total budget reserved for error sections.
_MAX_DIRECTED_INPUT_CHARS = 256 * 1024
_MAX_DIRECTED_LINES_PER_SECTION = 4000
_MAX_DIRECTED_MATCHED_POSITIONS = 256
_OMITTED_LINES_MARKER = "…[省略未展示行]"

WebResultStatus = Literal["completed", "partial", "failed"]


@dataclass(frozen=True, slots=True)
class WebResultAssessment:
    """Structured outcome of one ``/alpha/search`` endpoint response."""

    text: str
    results: list[dict[str, Any]]
    status: WebResultStatus
    succeeded_count: int
    failed_count: int


def _is_error_row(row: Mapping[str, Any]) -> bool:
    title = row.get("title")
    return row.get("type") == "error" or (
        isinstance(title, str) and title in {"Internal Error", "Error"}
    )


def _normalize_url_for_match(url: str) -> str:
    cleaned = url.strip().split("#", 1)[0]
    return cleaned.rstrip("/")


def extract_ref_url_map(
    text: str,
    results: Sequence[Mapping[str, Any]],
) -> dict[str, str]:
    """Extract non-error ``ref_id -> url`` mappings from output headers and results."""
    mapping: dict[str, str] = {}
    for match in _VALID_SECTION_HEADER_RE.finditer(text):
        url = match.group(1).strip()
        ref = match.group(2).strip()
        if ref and url:
            mapping[ref] = url
    for row in results:
        if not isinstance(row, Mapping) or _is_error_row(row):
            continue
        ref = row.get("ref_id")
        url = row.get("url")
        if isinstance(ref, str) and ref.strip() and isinstance(url, str) and url.strip():
            mapping[ref.strip()] = url.strip()
    return mapping


def command_schema() -> dict[str, Any]:
    return deepcopy(_SCHEMA)


def operation_count(commands: dict[str, Any]) -> int:
    return sum(
        len(v) for k, v in commands.items() if k != "response_length" and isinstance(v, list)
    )


def select_web_description(wire_model: str = "", *, profile_id: str = PROFILE_ID) -> str:
    """Select full or compact web.run description by (wire_model, profile_id)."""
    if profile_id != WEBRUN_PROFILE_ID:
        return DESCRIPTION
    normalized = wire_model.rsplit("/", 1)[-1].strip().lower()
    if normalized and any(marker in normalized for marker in _COMPACT_MODEL_MARKERS):
        return COMPACT_DESCRIPTION
    return DESCRIPTION


def namespace_spec(*, wire_model: str = "", profile_id: str = PROFILE_ID) -> dict[str, Any]:
    return {
        "type": "namespace",
        "name": "web",
        "description": "Tools in the web namespace.",
        "tools": [
            {
                "type": "function",
                "name": "run",
                "description": select_web_description(wire_model, profile_id=profile_id),
                "parameters": command_schema(),
                "strict": False,
            }
        ],
    }


def bound_output(text: str, max_bytes: int = MAX_RESULT_BYTES) -> str:
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    suffix = "\n[搜索材料已按本地预算截断]"
    return raw[: max(0, max_bytes - len(suffix.encode()))].decode("utf-8", errors="ignore") + suffix


def assess_result(body: Any) -> WebResultAssessment:
    """Classify endpoint output into ``completed``, ``partial``, or ``failed``.

    Conservative rule: ``partial`` requires zero hard/parser errors AND concrete
    evidence of succeeded items (non-error ``results`` rows or valid URL section
    headers in ``output``). Unstructured plaintext containing ``Internal Error ()``
    without structured succeeded evidence remains ``failed``.
    """
    if not isinstance(body, dict) or not isinstance(body.get("output"), str):
        raise ValueError("搜索端点缺少明文 output")
    text = body["output"]
    rows = body.get("results") or []
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ValueError("搜索端点 results 结构无效")

    hard_error = (
        bool(body.get("error"))
        or not text.strip()
        or bool(_PARSE_ERROR_RE.search(text))
    )
    err_rows = [row for row in rows if _is_error_row(row)]
    ok_rows = [row for row in rows if not _is_error_row(row)]
    text_item_errors = len(_ITEM_ERROR_RE.findall(text))
    valid_sections = list(_VALID_SECTION_HEADER_RE.finditer(text))

    failed_count = max(len(err_rows), text_item_errors)
    succeeded_count = len(ok_rows) if ok_rows else len(valid_sections)

    if hard_error:
        return WebResultAssessment(
            text=text,
            results=rows,
            status="failed",
            succeeded_count=0,
            failed_count=max(1, failed_count),
        )
    if failed_count == 0:
        return WebResultAssessment(
            text=text,
            results=rows,
            status="completed",
            succeeded_count=succeeded_count,
            failed_count=0,
        )
    if succeeded_count > 0:
        return WebResultAssessment(
            text=text,
            results=rows,
            status="partial",
            succeeded_count=succeeded_count,
            failed_count=failed_count,
        )
    return WebResultAssessment(
        text=text,
        results=rows,
        status="failed",
        succeeded_count=0,
        failed_count=failed_count,
    )


def read_result(body: Any) -> tuple[str, list[dict[str, Any]], bool]:
    assessment = assess_result(body)
    return assessment.text, assessment.results, assessment.status != "completed"


def validate_commands(commands: Any) -> None:
    """Validate execution independently of the model-facing schema declaration."""

    def check(value: Any, schema: dict, path: str) -> None:
        kind = schema.get("type")
        valid = {
            "object": isinstance(value, dict),
            "array": isinstance(value, list),
            "string": isinstance(value, str),
            "integer": isinstance(value, int) and not isinstance(value, bool) and value >= 0,
        }.get(kind, False)
        if not valid:
            raise ValueError(f"{path}: 参数类型不正确")
        if "enum" in schema and value not in schema["enum"]:
            raise ValueError(f"{path}: 未知选项")
        if kind == "object":
            properties = schema.get("properties", {})
            if set(value) - set(properties):
                raise ValueError(f"{path}: 未知字段")
            if set(schema.get("required", [])) - set(value):
                raise ValueError(f"{path}: 缺少必填字段")
            for key, item in value.items():
                check(item, properties[key], f"{path}.{key}")
        elif kind == "array":
            for item in value:
                check(item, schema["items"], path)
        elif kind == "string" and not value.strip() and path.rsplit(".", 1)[-1] != "market":
            raise ValueError(f"{path}: 参数不能为空")

    if len(json.dumps(commands, ensure_ascii=False).encode()) > 32_768:
        raise ValueError("搜索参数超过大小上限")
    if isinstance(commands, dict) and any(
        isinstance(value, list) and not value for value in commands.values()
    ):
        raise ValueError("web.run: 操作列表不能为空")
    check(commands, _SCHEMA, "web.run")
    if not operation_count(commands):
        raise ValueError("搜索命令为空")


@dataclass(frozen=True, slots=True)
class DirectedReadingResult:
    """Result of per-source directed reading selection for web.run output."""

    text: str
    truncated: bool
    retained_ranges: dict[str, list[tuple[int, int]]]
    unmet_operations: list[dict[str, str]]


def _clip_tokens(
    text: str,
    budget: int,
    estimate_tokens_fn: Callable[[str], int],
    *,
    suffix: str = " …[省略]",
) -> tuple[str, bool]:
    if budget <= 0:
        return "", bool(text)
    if estimate_tokens_fn(text) <= budget:
        return text, False
    if estimate_tokens_fn(suffix) >= budget:
        return "", True
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if estimate_tokens_fn(text[:mid] + suffix) <= budget:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo] + suffix, True


def _merge_line_ranges(line_numbers: list[int]) -> list[tuple[int, int]]:
    if not line_numbers:
        return []
    ordered = sorted(set(line_numbers))
    ranges: list[tuple[int, int]] = []
    start = prev = ordered[0]
    for num in ordered[1:]:
        if num == prev + 1:
            prev = num
        else:
            ranges.append((start, prev))
            start = prev = num
    ranges.append((start, prev))
    return ranges


def _slice_long_find_line(
    line_num: int,
    body: str,
    patterns: list[str],
    budget: int,
    estimate_tokens_fn: Callable[[str], int],
) -> str | None:
    """Extract a centered character window around the first matched pattern."""
    lower_body = body.casefold()
    hit_pos = -1
    hit_len = 0
    for pat in patterns:
        idx = lower_body.find(pat.casefold())
        if idx != -1:
            hit_pos = idx
            hit_len = len(pat)
            break
    if hit_pos == -1:
        return None
    prefix_tag = f"L{line_num}: "
    # Expand radius symmetrically via binary search to maximize context around hit.
    lo, hi = 0, max(hit_pos, len(body) - (hit_pos + hit_len))
    best: str | None = None
    while lo <= hi:
        radius = (lo + hi) // 2
        start = max(0, hit_pos - radius)
        end = min(len(body), hit_pos + hit_len + radius)
        left_ellipsis = "…" if start > 0 else ""
        right_ellipsis = "…" if end < len(body) else ""
        candidate = f"{prefix_tag}{left_ellipsis}{body[start:end]}{right_ellipsis}"
        if estimate_tokens_fn(candidate) <= budget:
            best = candidate
            lo = radius + 1
        else:
            hi = radius - 1
    return best


def _slice_long_open_line(
    line_num: int,
    body: str,
    budget: int,
    estimate_tokens_fn: Callable[[str], int],
) -> str | None:
    prefix_tag = f"L{line_num}: "
    marker = "…[中间省略]…"
    if estimate_tokens_fn(prefix_tag + marker) > budget:
        return None
    lo, hi = 0, len(body) // 2
    while lo < hi:
        size = (lo + hi + 1) // 2
        if estimate_tokens_fn(prefix_tag + body[:size] + marker + body[-size:]) <= budget:
            lo = size
        else:
            hi = size - 1
    return prefix_tag + body[:lo] + marker + body[-lo:] if lo else None


class _PickedLedger:
    """O(1) incremental token-cost ledger for selected directed-reading lines."""

    __slots__ = (
        "picked_map",
        "lnum_counts",
        "min_lnum",
        "max_lnum",
        "gap_count",
        "line_tokens_sum",
        "sep_cost",
        "nl_cost",
        "neighbor_indices",
    )

    def __init__(self, *, sep_cost: int, nl_cost: int) -> None:
        self.picked_map: dict[int, tuple[int, str]] = {}
        self.lnum_counts: dict[int, int] = {}
        self.min_lnum: int | None = None
        self.max_lnum: int | None = None
        self.gap_count = 0
        self.line_tokens_sum = 0
        self.sep_cost = sep_cost
        self.nl_cost = nl_cost
        self.neighbor_indices: list[int] = []

    def _gap_delta(self, lnum: int) -> int:
        if not self.lnum_counts or lnum in self.lnum_counts:
            return 0
        assert self.min_lnum is not None and self.max_lnum is not None
        if lnum < self.min_lnum:
            return 1 if self.min_lnum > lnum + 1 else 0
        if lnum > self.max_lnum:
            return 1 if lnum > self.max_lnum + 1 else 0
        has_prev = (lnum - 1) in self.lnum_counts
        has_next = (lnum + 1) in self.lnum_counts
        if has_prev and has_next:
            return -1
        if not has_prev and not has_next:
            return 1
        return 0

    def current_cost(self) -> int:
        if not self.picked_map:
            return 0
        parts_count = len(self.picked_map) + self.gap_count
        return (
            self.line_tokens_sum
            + self.gap_count * self.sep_cost
            + max(0, parts_count - 1) * self.nl_cost
        )

    def projected_cost(self, line_tokens: int, lnum: int) -> int:
        new_gap = self.gap_count + self._gap_delta(lnum)
        new_parts = len(self.picked_map) + 1 + new_gap
        return (
            self.line_tokens_sum
            + line_tokens
            + new_gap * self.sep_cost
            + max(0, new_parts - 1) * self.nl_cost
        )

    def add(
        self,
        line_idx: int,
        lnum: int,
        text_line: str,
        line_tokens: int,
        *,
        is_neighbor: bool = False,
    ) -> None:
        self.gap_count += self._gap_delta(lnum)
        if self.min_lnum is None or lnum < self.min_lnum:
            self.min_lnum = lnum
        if self.max_lnum is None or lnum > self.max_lnum:
            self.max_lnum = lnum
        self.lnum_counts[lnum] = self.lnum_counts.get(lnum, 0) + 1
        self.picked_map[line_idx] = (lnum, text_line)
        self.line_tokens_sum += line_tokens
        if is_neighbor:
            self.neighbor_indices.append(line_idx)


def _render_picked(candidate_map: dict[int, tuple[int, str]]) -> str:
    ordered = sorted(candidate_map.items())
    parts: list[str] = []
    prev_lnum: int | None = None
    for _, (lnum, text_line) in ordered:
        if prev_lnum is not None and lnum > prev_lnum + 1:
            parts.append(_OMITTED_LINES_MARKER)
        parts.append(text_line)
        prev_lnum = lnum
    return "\n".join(parts)


def select_directed_output(
    text: str,
    commands: dict[str, Any],
    results: list[dict[str, Any]],
    *,
    token_budget: int,
    estimate_tokens_fn: Callable[[str], int],
    known_ref_to_url: Mapping[str, str] | None = None,
) -> DirectedReadingResult:
    """Select per-source directed excerpts prioritizing find and open(lineno).

    Treats endpoint text markers as untrusted formatting hints: never grants
    permissions or fabricates trusted sources from body text. Falls back to
    bounded plaintext with explicit omission notice when boundaries are absent.
    """
    if token_budget <= 0:
        return DirectedReadingResult("", bool(text), {}, [])

    input_capped = False
    if len(text) > _MAX_DIRECTED_INPUT_CHARS:
        text = text[:_MAX_DIRECTED_INPUT_CHARS]
        input_capped = True

    find_cmds = [c for c in commands.get("find", []) if isinstance(c, dict) and c.get("pattern")]
    open_cmds = [c for c in commands.get("open", []) if isinstance(c, dict)]
    open_line_cmds = [c for c in open_cmds if c.get("lineno") is not None]

    starts = list(_ANY_SECTION_HEADER_RE.finditer(text))
    untrusted_boundaries = not starts or starts[0].start() > 100 or len(starts) > 64

    if untrusted_boundaries:
        clipped, was_clipped = _clip_tokens(
            text,
            token_budget,
            estimate_tokens_fn,
            suffix="\n[边界未识别，已按预算截断正文]",
        )
        truncated = was_clipped or input_capped
        unmet: list[dict[str, str]] = []
        if truncated and (find_cmds or open_line_cmds):
            unmet.append({"op": "read", "reason": "local_omission"})
        return DirectedReadingResult(clipped, truncated, {}, unmet)

    # Map structured results & prior-turn ref_id <-> url for cross-turn matching.
    ref_to_url: dict[str, str] = {}
    if known_ref_to_url:
        for ref, url in known_ref_to_url.items():
            if isinstance(ref, str) and ref.strip() and isinstance(url, str) and url.strip():
                ref_to_url[ref.strip()] = url.strip()
    ref_to_url.update(extract_ref_url_map(text, results))

    sections: list[dict[str, Any]] = []
    for idx, match in enumerate(starts):
        end = starts[idx + 1].start() if idx + 1 < len(starts) else len(text)
        is_error = match.group("err") is not None
        url = match.group("url") or ""
        sections.append({
            "header": match.group(0),
            "url": url,
            "norm_url": _normalize_url_for_match(url) if url else "",
            "cite_ref": match.group("ref"),
            "is_error": is_error,
            "body": text[match.end():end],
            "find_patterns": [],
            "open_linenos": set(),
        })

    def _match_sections(ref_id: Any) -> list[dict[str, Any]]:
        if not isinstance(ref_id, str) or not ref_id.strip():
            return []
        key = ref_id.strip()
        mapped_url = ref_to_url.get(key)
        matched = [
            sec for sec in sections
            if not sec["is_error"]
            and (
                sec["cite_ref"] == key
                or sec["url"] == key
                or (mapped_url is not None and sec["url"] == mapped_url)
            )
        ]
        if matched:
            return matched
        candidate_url = mapped_url or (key if key.startswith(("http://", "https://")) else "")
        if not candidate_url:
            return []
        norm_target = _normalize_url_for_match(candidate_url)
        if not norm_target:
            return []
        return [
            sec for sec in sections
            if not sec["is_error"] and sec["norm_url"] == norm_target
        ]

    unmet_ops: list[dict[str, str]] = []
    seen_local_omissions: set[str] = set()

    def _record_local_omission(op: str) -> None:
        if op not in seen_local_omissions:
            seen_local_omissions.add(op)
            unmet_ops.append({"op": op, "reason": "local_omission"})

    for cmd in find_cmds:
        matched_secs = _match_sections(cmd.get("ref_id"))
        if not matched_secs:
            unmet_ops.append({"op": "find", "reason": "endpoint_missing"})
            continue
        for sec in matched_secs:
            sec["find_patterns"].append(str(cmd["pattern"]))

    for cmd in open_line_cmds:
        matched_secs = _match_sections(cmd.get("ref_id"))
        if not matched_secs:
            unmet_ops.append({"op": "open", "reason": "endpoint_missing"})
            continue
        for sec in matched_secs:
            sec["open_linenos"].add(int(cmd["lineno"]))

    # Fast path: entire output fits within budget.
    if not input_capped and estimate_tokens_fn(text) <= token_budget:
        retained: dict[str, list[tuple[int, int]]] = {}
        for sec in sections:
            if sec["is_error"]:
                continue
            nums = [
                int(m.group(1))
                for line in sec["body"].splitlines()
                if (m := _NUMBERED_LINE_RE.match(line))
            ]
            if nums:
                retained[sec["cite_ref"]] = _merge_line_ranges(nums)
        return DirectedReadingResult(text, False, retained, unmet_ops)

    rendered_sections: list[str] = []
    retained_ranges: dict[str, list[tuple[int, int]]] = {}
    any_truncated = input_capped

    total_error_secs = sum(1 for sec in sections if sec["is_error"])
    total_valid_secs = len(sections) - total_error_secs
    error_budget_pool = (
        token_budget
        if total_valid_secs == 0
        else token_budget // _ERROR_SECTIONS_BUDGET_RATIO
    )
    per_error_cap = (
        min(_ERROR_SECTION_MAX_TOKENS, max(16, error_budget_pool // total_error_secs))
        if total_error_secs
        else 0
    )

    nl_cost = estimate_tokens_fn("\n")
    sep_cost = estimate_tokens_fn(_OMITTED_LINES_MARKER)
    used_tokens = 0
    remaining_valid = total_valid_secs
    remaining_error = total_error_secs
    error_used = 0
    omitted_error_secs = 0

    def _append_section(rendered_sec: str) -> None:
        nonlocal used_tokens
        if rendered_sections:
            used_tokens += nl_cost
        used_tokens += estimate_tokens_fn(rendered_sec)
        rendered_sections.append(rendered_sec)

    for sec in sections:
        if sec["is_error"]:
            remaining_error -= 1
            if total_valid_secs == 0:
                sec_budget = max(
                    16, (token_budget - used_tokens - 16) // max(1, remaining_error + 1)
                )
            else:
                error_remaining = error_budget_pool - error_used
                if error_remaining < 16:
                    omitted_error_secs += 1
                    any_truncated = True
                    continue
                sec_budget = min(per_error_cap, error_remaining, max(0, token_budget - used_tokens))
                if sec_budget < 16:
                    omitted_error_secs += 1
                    any_truncated = True
                    continue
            clipped_err, was_clipped = _clip_tokens(
                (sec["header"] + sec["body"]).rstrip("\n"),
                sec_budget,
                estimate_tokens_fn,
                suffix=" …[省略]",
            )
            any_truncated = any_truncated or was_clipped
            error_used += estimate_tokens_fn(clipped_err)
            _append_section(clipped_err)
            continue

        reserved_for_errors = (
            max(0, error_budget_pool - error_used) if remaining_error > 0 else 0
        )
        sec_budget = max(
            32,
            (token_budget - used_tokens - reserved_for_errors - 16) // max(1, remaining_valid),
        )
        remaining_valid -= 1
        header = sec["header"]
        body = sec["body"]
        patterns: list[str] = sec["find_patterns"]
        folded_patterns = [p.casefold() for p in patterns]
        target_linenos: set[int] = sec["open_linenos"]

        if not patterns and not target_linenos:
            clipped_sec, was_clipped = _clip_tokens(
                header + body,
                sec_budget,
                estimate_tokens_fn,
                suffix="\n[节选，可按引用继续阅读]",
            )
            any_truncated = any_truncated or was_clipped
            _append_section(clipped_sec)
            continue

        all_lines = body.splitlines()
        section_lines_capped = len(all_lines) > _MAX_DIRECTED_LINES_PER_SECTION
        if section_lines_capped:
            lines = all_lines[:_MAX_DIRECTED_LINES_PER_SECTION]
            any_truncated = True
        else:
            lines = all_lines

        parsed_lines: list[tuple[int, int, str]] = []  # (idx_in_lines, line_num, line_body)
        present_linenos: set[int] = set()
        for line_idx, raw_line in enumerate(lines):
            m = _NUMBERED_LINE_RE.match(raw_line)
            if m:
                lnum = int(m.group(1))
                present_linenos.add(lnum)
                parsed_lines.append((line_idx, lnum, m.group(2)))

        max_present_lineno = max(present_linenos) if present_linenos else None
        for missing_lineno in sorted(target_linenos - present_linenos):
            if (section_lines_capped or input_capped) and (
                max_present_lineno is None or missing_lineno > max_present_lineno
            ):
                _record_local_omission("open")
                continue
            unmet_ops.append({
                "op": "open",
                "reason": "endpoint_missing",
                "lineno": str(missing_lineno),
            })

        matched_positions: list[tuple[int, int, str, str]] = []  # (idx, lnum, lbody, kind)
        for line_idx, lnum, lbody in parsed_lines:
            if folded_patterns:
                folded_body = lbody.casefold()
                is_find = any(pat in folded_body for pat in folded_patterns)
            else:
                is_find = False
            is_open = lnum in target_linenos
            if is_find:
                matched_positions.append((line_idx, lnum, lbody, "find"))
            elif is_open:
                matched_positions.append((line_idx, lnum, lbody, "open"))
            if len(matched_positions) >= _MAX_DIRECTED_MATCHED_POSITIONS:
                any_truncated = True
                break

        if not matched_positions:
            if patterns:
                unmet_ops.append({"op": "find", "reason": "no_match"})
            notice = "\n[本页未找到指定命中行，以下为节选]\n"
            clipped_sec, was_clipped = _clip_tokens(
                header + notice + body.lstrip("\n"),
                sec_budget,
                estimate_tokens_fn,
                suffix="\n[节选，可按引用继续阅读]",
            )
            any_truncated = any_truncated or was_clipped
            _append_section(clipped_sec)
            continue

        any_truncated = True
        banner = "[命中节选，未展示全文]"
        header_tokens = estimate_tokens_fn(header + "\n" + banner + "\n")
        content_budget = max(0, sec_budget - header_tokens)

        ledger = _PickedLedger(sep_cost=sep_cost, nl_cost=nl_cost)

        # Pass 1: Guarantee matched target lines (slicing ultra-long lines around hit).
        per_match_budget = max(24, content_budget // max(1, len(matched_positions)))
        for pos_idx, (line_idx, lnum, lbody, kind) in enumerate(matched_positions):
            remaining = content_budget - ledger.current_cost()
            if remaining <= 0:
                for _, _, _, rem_kind in matched_positions[pos_idx:]:
                    _record_local_omission(rem_kind)
                break
            full_line = lines[line_idx]
            full_cost = estimate_tokens_fn(full_line)
            if ledger.projected_cost(full_cost, lnum) <= content_budget:
                ledger.add(line_idx, lnum, full_line, full_cost)
                continue
            # Line too long: slice around find match or prefix for open(lineno).
            avail = min(per_match_budget, remaining - nl_cost - 4)
            if avail <= 0:
                for _, _, _, rem_kind in matched_positions[pos_idx:]:
                    _record_local_omission(rem_kind)
                break
            sliced: str | None
            if kind == "find":
                sliced = _slice_long_find_line(lnum, lbody, patterns, avail, estimate_tokens_fn)
            else:
                sliced = _slice_long_open_line(lnum, lbody, avail, estimate_tokens_fn)
            if sliced is not None:
                sliced_cost = estimate_tokens_fn(sliced)
                if ledger.projected_cost(sliced_cost, lnum) <= content_budget:
                    ledger.add(line_idx, lnum, sliced, sliced_cost)
                    if kind == "open":
                        _record_local_omission("open")
                else:
                    _record_local_omission(kind)
            else:
                _record_local_omission(kind)

        # Pass 2: Expand symmetrically to neighboring numbered lines within remaining budget.
        if content_budget - ledger.current_cost() > nl_cost:
            by_idx = {line_idx: (lnum, lines[line_idx]) for line_idx, lnum, _ in parsed_lines}
            neighbor_cost_cache: dict[int, int] = {}
            out_of_budget = False
            for delta in (-1, 1, -2, 2, -3, 3):
                if out_of_budget:
                    break
                for line_idx, _, _, _ in matched_positions:
                    remaining = content_budget - ledger.current_cost()
                    if remaining <= nl_cost:
                        out_of_budget = True
                        break
                    neighbor = line_idx + delta
                    if neighbor in by_idx and neighbor not in ledger.picked_map:
                        n_lnum, n_line = by_idx[neighbor]
                        n_cost = neighbor_cost_cache.get(neighbor)
                        if n_cost is None:
                            n_cost = estimate_tokens_fn(n_line)
                            neighbor_cost_cache[neighbor] = n_cost
                        if ledger.projected_cost(n_cost, n_lnum) <= content_budget:
                            ledger.add(neighbor, n_lnum, n_line, n_cost, is_neighbor=True)

        if ledger.picked_map:
            body_out = _render_picked(ledger.picked_map)
            # Single final verification against real estimate_tokens_fn.
            if estimate_tokens_fn(body_out) > content_budget:
                while ledger.neighbor_indices and estimate_tokens_fn(body_out) > content_budget:
                    drop_idx = ledger.neighbor_indices.pop()
                    ledger.picked_map.pop(drop_idx, None)
                    body_out = _render_picked(ledger.picked_map) if ledger.picked_map else ""
                if body_out and estimate_tokens_fn(body_out) > content_budget:
                    body_out, _ = _clip_tokens(body_out, content_budget, estimate_tokens_fn)
            if body_out:
                surviving_nums = [
                    int(lm.group(1))
                    for ln in body_out.splitlines()
                    if (lm := _NUMBERED_LINE_RE.match(ln))
                ]
                if surviving_nums:
                    retained_ranges[sec["cite_ref"]] = _merge_line_ranges(surviving_nums)
                _append_section(f"{header}\n{banner}\n{body_out}")
            else:
                _record_local_omission("read")
                _append_section(f"{header}\n[匹配行超出当前预算，请扩大阅读窗口]")
        else:
            _record_local_omission("read")
            _append_section(f"{header}\n[匹配行超出当前预算，请扩大阅读窗口]")

    if omitted_error_secs:
        rendered_sections.append(f"[另有 {omitted_error_secs} 条上游错误节已按预算省略]")
    joined = "\n".join(rendered_sections)
    final_text, final_clipped = _clip_tokens(
        joined,
        token_budget,
        estimate_tokens_fn,
        suffix="\n[搜索材料已按上下文预算截断]",
    )
    if final_clipped:
        reconciled: dict[str, list[tuple[int, int]]] = {}
        final_starts = list(_ANY_SECTION_HEADER_RE.finditer(final_text))
        for s_idx, s_match in enumerate(final_starts):
            if s_match.group("err") is not None:
                continue
            s_end = (
                final_starts[s_idx + 1].start()
                if s_idx + 1 < len(final_starts)
                else len(final_text)
            )
            s_body = final_text[s_match.end():s_end]
            s_nums = [
                int(lm.group(1))
                for ln in s_body.splitlines()
                if (lm := _NUMBERED_LINE_RE.match(ln))
            ]
            if s_nums:
                reconciled[s_match.group("ref")] = _merge_line_ranges(s_nums)
        retained_ranges = reconciled
    return DirectedReadingResult(
        text=final_text,
        truncated=bool(any_truncated or final_clipped),
        retained_ranges=retained_ranges,
        unmet_operations=unmet_ops,
    )
