"""Strict WHATWG-aligned SSE decoding for OpenAI Responses streams.

Unlike the shared legacy ``_parse_sse_text`` helper (which uses ``str.splitlines()``,
space-joins multi-line ``data:`` fields, and silently discards malformed frames),
this decoder:

- splits lines strictly on CR, LF, and CRLF so U+2028 / U+0085 inside JSON strings
  cannot split a frame;
- strips at most one leading UTF-8 BOM (U+FEFF) at the start of the stream;
- joins consecutive ``data:`` lines with ``\\n`` per WHATWG SSE;
- stops immediately at a ``data: [DONE]`` marker;
- records frame-level errors (invalid JSON, non-object JSON, unclosed tail frame)
  by frame index without retaining or logging untrusted payload bytes.
"""
from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from enum import StrEnum
import json
from typing import Any


class SSEFrameErrorKind(StrEnum):
    INVALID_JSON = "invalid_json"
    NON_OBJECT = "non_object"
    UNCLOSED_TAIL = "unclosed_tail"


@dataclass(frozen=True, slots=True)
class SSEFrameIssue:
    frame_index: int
    kind: SSEFrameErrorKind


@dataclass(frozen=True, slots=True)
class DecodedResponsesStream:
    events: list[dict[str, Any]]
    issues: tuple[SSEFrameIssue, ...] = ()
    saw_done: bool = False
    total_frames: int = 0


def _iter_sse_lines(raw: str) -> Iterator[str]:
    """Yield lines split strictly on CRLF, LF, or CR without touching Unicode separators.

    Caches the next ``\\r`` and ``\\n`` positions so pure-LF, pure-CR, CRLF, and
    mixed streams are all scanned in linear time without rescanning the tail.
    """
    pos = 0
    length = len(raw)
    cr = raw.find("\r")
    if cr == -1:
        while pos < length:
            nl = raw.find("\n", pos)
            if nl == -1:
                yield raw[pos:]
                break
            yield raw[pos:nl]
            pos = nl + 1
        return

    nl = raw.find("\n")
    while pos < length:
        if cr != -1 and cr < pos:
            cr = raw.find("\r", pos)
        if nl != -1 and nl < pos:
            nl = raw.find("\n", pos)
        if cr != -1 and (nl == -1 or cr < nl):
            yield raw[pos:cr]
            pos = cr + 2 if (cr + 1 < length and raw[cr + 1] == "\n") else cr + 1
        elif nl != -1:
            yield raw[pos:nl]
            pos = nl + 1
        else:
            yield raw[pos:]
            break


def decode_responses_sse(raw: str) -> DecodedResponsesStream:
    """Decode raw Responses SSE text while preserving structured frame-level issues."""
    if raw.startswith("\ufeff"):
        raw = raw[1:]

    events: list[dict[str, Any]] = []
    issues: list[SSEFrameIssue] = []
    current_event = ""
    current_data_lines: list[str] = []
    saw_done = False
    total_frames = 0

    def dispatch(*, closed: bool) -> None:
        nonlocal current_event, current_data_lines, total_frames
        if not current_data_lines:
            current_event = ""
            return
        frame_index = total_frames
        total_frames += 1
        joined = (
            current_data_lines[0]
            if len(current_data_lines) == 1
            else "\n".join(current_data_lines)
        )
        event_name = current_event
        current_event = ""
        current_data_lines = []
        try:
            data = json.loads(joined)
        except json.JSONDecodeError:
            issues.append(
                SSEFrameIssue(frame_index=frame_index, kind=SSEFrameErrorKind.INVALID_JSON)
            )
            return
        if not isinstance(data, dict):
            issues.append(SSEFrameIssue(frame_index=frame_index, kind=SSEFrameErrorKind.NON_OBJECT))
            return
        if event_name:
            data["_sse_event"] = event_name
        if not closed:
            issues.append(
                SSEFrameIssue(frame_index=frame_index, kind=SSEFrameErrorKind.UNCLOSED_TAIL)
            )
        events.append(data)

    for line in _iter_sse_lines(raw):
        if line == "":
            dispatch(closed=True)
            continue
        if line.startswith(":"):
            continue
        field, sep, value = line.partition(":")
        if sep and value.startswith(" "):
            value = value[1:]
        if field == "event":
            current_event = value
        elif field == "data":
            if value.strip() == "[DONE]":
                if current_data_lines:
                    dispatch(closed=False)
                saw_done = True
                break
            current_data_lines.append(value)

    if not saw_done and current_data_lines:
        dispatch(closed=False)

    return DecodedResponsesStream(
        events=events,
        issues=tuple(issues),
        saw_done=saw_done,
        total_frames=total_frames,
    )
