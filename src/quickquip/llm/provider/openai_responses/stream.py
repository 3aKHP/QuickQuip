"""Responses SSE 事件折叠状态机。

Responses 流采用前向兼容的事件接收与严格的输出校验：

- 语义事件（delta/output_item.done/completed/failed/incomplete/error）
  显式处理；已知附加事件忽略；未知事件限量记录后跳过，继续等待终态。
- 中转档位在序号追踪前仅移除已验证的前导空保活帧；其余无序号事件不关闭
  后续前向缺口检查。
- 中转正文末尾 delta 与 done 同号时，核对条目、内容位置和完整正文。
- 中转流前向跳号时仅接受索引连续且与终态完全相符的完成条目。
- 终态（response.completed）之后再收到任何事件即畸形。
- 普通、跳号与同号流共用逐条目、逐分段坐标与内容核验；不一致判畸形——
  重试不得泄漏半截输出。
- ``codex-http-relay``：output_item.done 按到达顺序索引校验并与终态
  逐项子集核对（终态缺省可选字段时以流式完整 item 为准），并容忍
  ``codex.*`` 中转私有结构事件。

QuickQuip 传输层已把 Responses SSE 文本解码为事件列表与帧诊断（容忍无
``[DONE]`` 终止，Responses 以 response.completed 收尾），本模块只做事件
语义折叠。
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from functools import partial
import logging
from typing import Any

from quickquip.llm.provider.base import LLMProviderError, LLMResponse
from quickquip.llm.provider.openai_responses.profiles import PROFILES, ResponsesProfile
from quickquip.llm.provider.openai_responses.response import (
    _message_text,
    _plaintext_reasoning_text,
    _summary_text,
    parse_responses_body,
)

from quickquip.llm.provider.openai_responses.coordinates import (
    COORD_EVENT_TYPES,
    reconcile_duplicated_reasoning_summary,
    strip_relay_keepalive_prelude,
    validate_event_coordinates,
    validate_stream_item_coordinates,
)
from quickquip.llm.provider.openai_responses.sse import (
    DecodedResponsesStream,
    SSEFrameErrorKind,
    SSEFrameIssue,
)
from quickquip.llm.provider.openai_responses.tool_integrity import validate_stream_tool_evidence

logger = logging.getLogger(__name__)

# 每条流最多记录八种未知事件，每种一次；载荷由现有 HTTP Trace 保存。
_MAX_LOGGED_UNKNOWN_EVENT_TYPES = 8
_MAX_LOGGED_EVENT_TYPE_LENGTH = 128

# 结构型事件：协议演进新增的转发形态，显式容忍忽略。
_TOLERATED_EVENTS = frozenset(
    {
        "response.created",
        "response.in_progress",
        "response.output_item.added",
        "response.content_part.added",
        "response.content_part.done",
        "response.output_text.done",
        "response.refusal.done",
        "response.reasoning_summary_part.added",
        "response.reasoning_summary_part.done",
        "response.reasoning_summary_text.done",
        "response.reasoning_text.done",
        "response.function_call_arguments.done",
        # 内置 image_generation 工具的进度事件族（官方语义事件）：codex 类
        # 后端会在服务端注入该工具（请求未声明也会出现）；产出条目由
        # response.py 提取为 generated_images 并从 native_blocks 剥除。
        "response.web_search_call.in_progress",
        "response.web_search_call.searching",
        "response.web_search_call.completed",
        "response.web_search_call.failed",
        "response.image_generation_call.in_progress",
        "response.image_generation_call.generating",
        "response.image_generation_call.completed",
        "response.image_generation_call.failed",
        "response.image_generation_call.partial_image",
    }
)

# codex-http-relay 的预期附加事件；该 Profile 静默忽略这些事件。
# keepalive 是中转在长生成（如内置生图）期间的连接保活噪声，携带
# 全局序号（占用序号位），放行后严格 +1 校验无缝续接。
_RELAY_EVENTS = frozenset(
    {
        "codex.rate_limits",
        "codex.response.metadata",
        # Codex 上游的审核、验证与安全等待元数据，当前作为附加信息处理。
        "response.metadata",
        "responsesapi.websocket_timing",
        "keepalive",
    }
)

# responses-plaintext-reasoning 兼容第三方端点的明文推理别名事件。
_PLAINTEXT_REASONING_TOLERATED_EVENTS = frozenset({"response.reasoning.done"})

# response.failed 的致命错误码白名单：重试必然徒劳；表外的服务端错误
# 视为瞬态（经 status_code=500 走基座可重试分类）。
_FATAL_FAILURE_CODES = frozenset(
    {
        "context_length_exceeded",
        "insufficient_quota",
        "usage_not_included",
        "cyber_policy",
        "invalid_prompt",
        "bio_policy",
    }
)


class _StreamReason(StrEnum):
    VERIFIED = "verified"
    FRAME_INVALID = "frame_invalid"
    INVALID_EVENT = "invalid_event"
    INVALID_SEQUENCE = "invalid_sequence"
    SEQUENCE_GAP = "sequence_gap"
    SHARED_TEXT_CONFLICT = "shared_text_conflict"
    IDENTITY_CONFLICT = "identity_conflict"
    MISSING_TERMINAL = "missing_terminal"
    UPSTREAM_FAILURE = "upstream_failure"
    TERMINAL_CONFLICT = "terminal_conflict"
    INVALID_TERMINAL = "invalid_terminal"
    TEXT_CONFLICT = "text_conflict"
    REASONING_CONFLICT = "reasoning_conflict"
    TOOL_EVIDENCE_CONFLICT = "tool_evidence_conflict"
    UNEXPECTED_ERROR = "unexpected_error"


@dataclass
class _StreamDiagnostics:
    reason: _StreamReason = _StreamReason.UNEXPECTED_ERROR
    shared_text_done: bool = False
    first_expected: int = 0
    first_received: int = 0
    gap_count: int = 0
    missing_sequences: int = 0
    unnumbered_events: int = 0
    keepalive_prelude: bool = False
    reconciled_duplicate_summary: bool = False
    frame_errors: int = 0
    unclosed_tail: bool = False

    def malformed(
        self, provider_id: str, detail: str, *, reason: _StreamReason = _StreamReason.INVALID_EVENT
    ) -> LLMProviderError:
        self.reason = reason
        return LLMProviderError(f"[{provider_id}] Responses 流畸形：{detail}")


@dataclass(slots=True)
class _StreamEvidence:
    text_deltas: list[str] = field(default_factory=list)
    summary_deltas: list[str] = field(default_factory=list)
    plaintext_reasoning_deltas: list[str] = field(default_factory=list)
    tool_events: list[dict[str, Any]] = field(default_factory=list)
    coord_events: list[dict[str, Any]] = field(default_factory=list)
    relay_done_items: list[dict[str, Any]] = field(default_factory=list)
    # The ordinal is the number of completed items when the text event arrived.
    # Keep event references so that validation can use identity and segment coordinates.
    relay_text_events: list[tuple[int, dict[str, Any]]] = field(default_factory=list)
    terminal: dict[str, Any] | None = None
    terminal_event: str | None = None
    implicit_index: bool = False


def fold_stream_events(
    events: list[dict[str, Any]] | DecodedResponsesStream,
    *,
    provider_id: str,
    fallback_model: str,
    profile: ResponsesProfile,
    allow_empty_text: bool = False,
) -> LLMResponse:
    """把一次 SSE 流的事件列表折叠为终态 ``LLMResponse``（含交叉验证）。"""
    if isinstance(events, DecodedResponsesStream):
        event_list = events.events
        frame_issues = events.issues
        total_frames = events.total_frames
    else:
        event_list = events
        frame_issues = ()
        total_frames = len(events)
    diagnostics = _StreamDiagnostics(
        frame_errors=sum(
            1 for issue in frame_issues if issue.kind is not SSEFrameErrorKind.UNCLOSED_TAIL
        ),
        unclosed_tail=any(
            issue.kind is SSEFrameErrorKind.UNCLOSED_TAIL for issue in frame_issues
        ),
    )
    try:
        response = _fold_events(
            event_list,
            provider_id,
            fallback_model,
            profile,
            diagnostics,
            frame_issues=frame_issues,
            total_frames=total_frames,
            allow_empty_text=allow_empty_text,
        )
        diagnostics.reason = _StreamReason.VERIFIED
        return response
    finally:
        verified = diagnostics.reason is _StreamReason.VERIFIED
        level = (
            logging.WARNING
            if (
                diagnostics.gap_count
                or diagnostics.frame_errors
                or diagnostics.unclosed_tail
                or diagnostics.reconciled_duplicate_summary
                or not verified
            )
            else logging.DEBUG
        )
        try:
            logger.log(
                level,
                "Responses stream fold profile=%s outcome=%s reason=%s events=%d "
                "gaps=%d first_expected=%s first_received=%s missing_sequences=%d "
                "unnumbered=%d keepalive_prelude=%s shared_text_done=%s "
                "reconciled_duplicate_summary=%s frame_errors=%d unclosed_tail=%s",
                profile.profile_id if profile.profile_id in PROFILES else "unknown",
                "verified" if verified else "rejected",
                diagnostics.reason,
                len(event_list),
                diagnostics.gap_count,
                diagnostics.first_expected if diagnostics.gap_count else None,
                diagnostics.first_received if diagnostics.gap_count else None,
                diagnostics.missing_sequences,
                diagnostics.unnumbered_events,
                diagnostics.keepalive_prelude,
                diagnostics.shared_text_done,
                diagnostics.reconciled_duplicate_summary,
                diagnostics.frame_errors,
                diagnostics.unclosed_tail,
            )
        except Exception:
            # A failed log sink must preserve the response or original provider error.
            pass


def _text_part(event: dict[str, Any]) -> tuple[int, int, str] | None:
    output, content, item_id = (
        event.get("output_index"), event.get("content_index"), event.get("item_id")
    )
    if (type(output) is int and output >= 0 and type(content) is int and content >= 0
            and isinstance(item_id, str) and item_id.strip()):
        return output, content, item_id
    return None


def _verify_shared_text_sequences(
    text_events: list[tuple[int, dict[str, Any]]], items: list[dict[str, Any]],
    fail: Callable[[str], LLMProviderError],
) -> None:
    """仅在同号流上逐段复核，避免跨条目拼接的正文掩盖错位。"""
    deltas: dict[tuple[int, int], list[str]] = {}
    closed: set[tuple[int, int]] = set()
    for current_output, event in text_events:
        key = _text_part(event)
        if key is None:
            raise fail("同号流正文位置无效。")
        output, content, item_id = key
        position = (output, content)
        if position in closed or output != current_output or output >= len(items):
            raise fail("同号流正文位置无效或已结束。")
        item = items[output]
        parts = item.get("content")
        if (item.get("type") != "message" or item.get("id") != item_id
                or not isinstance(parts, list) or content >= len(parts)):
            raise fail("同号正文与完成条目位置不符。")
        part = parts[content]
        if not isinstance(part, dict) or part.get("type") != "output_text":
            raise fail("同号流正文类型与完成条目不符。")
        if event["type"] == "response.output_text.delta":
            deltas.setdefault(position, []).append(event["delta"])
        else:
            if position not in deltas or not event.get("text") or event["text"] != part.get("text"):
                raise fail("同号正文与完成条目不一致。")
            closed.add(position)
    for (output, content), fragments in deltas.items():
        if "".join(fragments) != items[output]["content"][content].get("text"):
            raise fail("同号流正文增量与完成条目不一致。")


def _collect_evidence(
    events: list[dict[str, Any]], provider_id: str,
    profile: ResponsesProfile, diagnostics: _StreamDiagnostics,
) -> _StreamEvidence:
    events, stripped_keepalive = strip_relay_keepalive_prelude(events, profile=profile)
    diagnostics.keepalive_prelude = stripped_keepalive
    evidence = _StreamEvidence()
    expected_sequence = 0
    logged_unknown_event_types: set[str] = set()
    _malformed = partial(diagnostics.malformed, provider_id)

    for position, event in enumerate(events):
        if not isinstance(event, dict):
            raise _malformed("事件不是 JSON 对象。")
        event_type = event.get("type")
        if not isinstance(event_type, str) or not event_type:
            raise _malformed("事件缺少 type。")
        if evidence.terminal is not None:
            raise _malformed(f"终态事件后又收到 {event_type}。")
        validate_event_coordinates(event, _malformed)
        sequence = event.get("sequence_number")
        if sequence is None:
            diagnostics.unnumbered_events += 1
        elif not isinstance(sequence, int) or isinstance(sequence, bool):
            raise _malformed(
                f"事件序号从 {expected_sequence} 跳变到 {sequence}。",
                reason=_StreamReason.INVALID_SEQUENCE,
            )
        elif sequence < expected_sequence:
            previous = events[position - 1] if position else {}
            if not (
                profile.reconcile_relay_items
                and event_type == "response.output_text.done"
                and previous.get("type") == "response.output_text.delta"
                and previous.get("sequence_number") == sequence
                and (key := _text_part(event)) is not None
                and _text_part(previous) == key
                and key[0] == len(evidence.relay_done_items)
            ):
                raise _malformed(
                    f"事件序号从 {expected_sequence} 回跳到 {sequence}。",
                    reason=_StreamReason.INVALID_SEQUENCE,
                )
            diagnostics.shared_text_done = True
        else:
            # 延后裁决前向缺口，让后续 failed/error 保留真实错误和重试分类；
            # 普通无序号事件不关闭后续缺口检查。
            if sequence > expected_sequence:
                if not diagnostics.gap_count:
                    diagnostics.first_expected = expected_sequence
                    diagnostics.first_received = sequence
                diagnostics.gap_count += 1
                diagnostics.missing_sequences += sequence - expected_sequence
            expected_sequence = sequence + 1

        if event_type in COORD_EVENT_TYPES:
            evidence.coord_events.append(event)

        if profile.reconcile_relay_items and event_type in (
            "response.output_text.delta", "response.output_text.done"
        ):
            evidence.relay_text_events.append((len(evidence.relay_done_items), event))

        if event_type in ("response.output_text.delta", "response.refusal.delta"):
            delta = event.get("delta")
            if not isinstance(delta, str):
                raise _malformed("正文 delta 畸形。")
            evidence.text_deltas.append(delta)
        elif event_type == "response.reasoning_summary_text.delta":
            delta = event.get("delta")
            if not isinstance(delta, str):
                raise _malformed("reasoning delta 畸形。")
            evidence.summary_deltas.append(delta)
        elif event_type == "response.reasoning_text.delta" or (
            profile.allow_plaintext_reasoning and event_type == "response.reasoning.delta"
        ):
            delta = event.get("delta")
            if not isinstance(delta, str):
                raise _malformed("reasoning text delta 畸形。")
            evidence.plaintext_reasoning_deltas.append(delta)
        elif event_type == "response.function_call_arguments.delta":
            index = event.get("output_index")
            if type(index) is not int or index < 0 or not isinstance(event.get("delta"), str):
                raise _malformed(
                    "function arguments delta 畸形。", reason=_StreamReason.TOOL_EVIDENCE_CONFLICT
                )
            evidence.tool_events.append(event)
        elif event_type == "response.function_call_arguments.done":
            evidence.tool_events.append(event)
        elif event_type == "response.output_item.added":
            evidence.tool_events.append(event)
        elif event_type == "response.output_item.done":
            evidence.tool_events.append(event)
            item = event.get("item")
            if profile.reconcile_relay_items:
                if not isinstance(item, dict):
                    raise _malformed("中转完成的 output item 缺失。")
                evidence.implicit_index |= "output_index" not in event
                output_index = event.get(
                    "output_index", len(evidence.relay_done_items)
                )
                if (
                    not isinstance(output_index, int)
                    or isinstance(output_index, bool)
                    or output_index != len(evidence.relay_done_items)
                ):
                    raise _malformed(
                        f"中转完成的 output item 索引 {output_index} 与预期 "
                        f"{len(evidence.relay_done_items)} 不符。"
                    )
                evidence.relay_done_items.append(item)
        elif event_type == "response.completed":
            response_body = event.get("response")
            if not isinstance(response_body, dict):
                raise _malformed(
                    "completed 事件缺少终态 response。", reason=_StreamReason.INVALID_TERMINAL
                )
            evidence.terminal = response_body
            evidence.terminal_event = event_type
        elif event_type == "response.incomplete":
            # incomplete 是正常截断终态（reasoning 计入输出上限时常见）：
            # 折叠进终态由 parse_responses_body 归一为 length/原因终值。
            response_body = event.get("response")
            if not isinstance(response_body, dict):
                raise _malformed(
                    "incomplete 事件缺少终态 response。", reason=_StreamReason.INVALID_TERMINAL
                )
            evidence.terminal = response_body
            evidence.terminal_event = event_type
        elif event_type == "response.failed":
            # 载荷形状先守卫再取字段：畸形载荷以 malformed 终止，不允许
            # AttributeError 逃逸成 complete() 的非流式 fallback。
            response_body = event.get("response")
            error = response_body.get("error") if isinstance(response_body, dict) else None
            if not isinstance(error, dict):
                error = {}
                message = "unknown"
            else:
                message = error.get("message") or "unknown"
            code = error.get("code")
            if code is not None and not isinstance(code, str):
                raise _malformed("错误事件的 code 类型无效。")
            # 有 error 对象且码不在致命表内才视为瞬态（对齐移植源
            # stream.ts：error != null && !fatal）；无 error 对象的 failed
            # 是终态失败，不做满额重发。
            fatal = not error or code in _FATAL_FAILURE_CODES
            diagnostics.reason = _StreamReason.UPSTREAM_FAILURE
            raise LLMProviderError(
                f"[{provider_id}] Responses 流失败（{code or 'unknown'}）：{message}",
                status_code=400 if fatal else 500,
            )
        elif event_type == "error":
            error = event.get("error")
            if not isinstance(error, dict):
                raise _malformed("error 事件载荷畸形。")
            code = error.get("code")
            if code is not None and not isinstance(code, str):
                raise _malformed("错误事件的 code 类型无效。")
            diagnostics.reason = _StreamReason.UPSTREAM_FAILURE
            if code in _FATAL_FAILURE_CODES:
                # 与 response.failed 共用致命码判据：重试必然徒劳的码
                # 直接终态拒绝。
                raise LLMProviderError(
                    f"[{provider_id}] Responses 流错误"
                    f"（{code}）：{error.get('message') or 'unknown error'}",
                    status_code=400,
                )
            raise LLMProviderError(
                f"[{provider_id}] Responses 流错误"
                f"（{code or 'unknown'}）："
                f"{error.get('message') or 'unknown error'}",
                # 中转瞬断（连接重置、上游网关错误）按传输层失败归类，
                # 交给基座退避重试（对齐移植源 stream_error 的可重试分类）。
                transport=True,
            )
        elif event_type in _TOLERATED_EVENTS:
            continue
        elif (
            profile.allow_plaintext_reasoning
            and event_type in _PLAINTEXT_REASONING_TOLERATED_EVENTS
        ):
            continue
        elif profile.recognize_relay_events and event_type in _RELAY_EVENTS:
            continue
        else:
            # 新事件类型属于上游的兼容扩展。成功仍取决于终态 output
            # 的完整解析、工具结构校验及已消费 delta 的交叉核对。
            if (
                event_type not in logged_unknown_event_types
                and len(logged_unknown_event_types) < _MAX_LOGGED_UNKNOWN_EVENT_TYPES
            ):
                logged_unknown_event_types.add(event_type)
                logger.warning(
                    "[%s] Skipping unknown Responses event type %r; "
                    "terminal output will be validated",
                    provider_id,
                    event_type[:_MAX_LOGGED_EVENT_TYPE_LENGTH],
                )

    return evidence


def _validate_decoded_frames(
    frame_issues: tuple[SSEFrameIssue, ...],
    *,
    total_frames: int,
    profile: ResponsesProfile,
    fail: Callable[[str], LLMProviderError],
) -> None:
    if not frame_issues:
        return
    for issue in frame_issues:
        if issue.kind is SSEFrameErrorKind.INVALID_JSON:
            raise fail(f"第 {issue.frame_index} 帧包含无法解析的 JSON。")
        if issue.kind is SSEFrameErrorKind.NON_OBJECT:
            raise fail(f"第 {issue.frame_index} 帧不是 JSON 对象。")
    # Only unclosed complete-JSON tail frames remain.
    if (
        not profile.reconcile_relay_items
        or len(frame_issues) != 1
        or frame_issues[0].frame_index != total_frames - 1
    ):
        raise fail("SSE 尾帧未以空行结束。")


def _fold_events(
    events: list[dict[str, Any]],
    provider_id: str,
    fallback_model: str,
    profile: ResponsesProfile,
    diagnostics: _StreamDiagnostics,
    *,
    frame_issues: tuple[SSEFrameIssue, ...] = (),
    total_frames: int = 0,
    allow_empty_text: bool = False,
) -> LLMResponse:
    evidence = _collect_evidence(events, provider_id, profile, diagnostics)
    _malformed = partial(diagnostics.malformed, provider_id)
    terminal = evidence.terminal
    relay_done_items = evidence.relay_done_items
    if terminal is None:
        diagnostics.reason = _StreamReason.MISSING_TERMINAL
        raise LLMProviderError(
            f"[{provider_id}] Responses 流在 response.completed 前结束。",
            # 连接干净关闭导致的截断按传输层失败归类，交基座退避重试；
            # 撕裂的 TCP/帧错误已在 base._post_stream_sse 捕获为 transport。
            transport=True,
        )

    _validate_decoded_frames(
        frame_issues,
        total_frames=total_frames,
        profile=profile,
        fail=partial(_malformed, reason=_StreamReason.FRAME_INVALID),
    )

    terminal_status = terminal.get("status")
    expected_status = (
        "completed" if evidence.terminal_event == "response.completed" else "incomplete"
    )
    if terminal_status != expected_status:
        raise _malformed(
            "Responses 流的结束事件与响应状态不一致。", reason=_StreamReason.INVALID_TERMINAL
        )

    has_tool_events = any(
        event.get("type") in (
            "response.function_call_arguments.delta",
            "response.function_call_arguments.done",
        )
        or (
            isinstance(event.get("item"), dict)
            and event["item"].get("type") in (
                "function_call", "web_search_call", "image_generation_call"
            )
        )
        for event in evidence.tool_events
    )
    reconciled_terminal, reconciled_summary = reconcile_duplicated_reasoning_summary(
        terminal,
        relay_done_items,
        evidence.coord_events,
        profile=profile,
        terminal_event=evidence.terminal_event,
        implicit_index=evidence.implicit_index,
        has_tool_events=has_tool_events,
    )
    diagnostics.reconciled_duplicate_summary = reconciled_summary

    # 截断可以只有部分正文或空输出。禁止从缺口流补出未核实的工具调用。
    truncated_text = (
        evidence.terminal_event == "response.incomplete"
        and reconciled_terminal.get("status") == "incomplete"
        and not relay_done_items
        and isinstance(reconciled_terminal.get("output"), list)
        and all(isinstance(item, dict) and item.get("type") in ("message", "reasoning")
                for item in reconciled_terminal["output"])
    )
    if diagnostics.shared_text_done:
        if (evidence.terminal_event != "response.completed"
                or reconciled_terminal.get("status") != "completed"
                or evidence.implicit_index
                or reconciled_terminal.get("output") != relay_done_items):
            raise _malformed(
                "同号正文缺少可核验的完整终态。", reason=_StreamReason.SHARED_TEXT_CONFLICT
            )
        _verify_shared_text_sequences(
            evidence.relay_text_events, relay_done_items,
            partial(_malformed, reason=_StreamReason.SHARED_TEXT_CONFLICT),
        )
    if diagnostics.gap_count and not truncated_text and (
        not profile.reconcile_relay_items
        or evidence.implicit_index
        or not relay_done_items
        or reconciled_terminal.get("output") != relay_done_items
    ):
        raise _malformed(
            f"事件序号缺口（预期 {diagnostics.first_expected}，"
            f"收到 {diagnostics.first_received}），无法确认流式输出完整。",
            reason=_StreamReason.SEQUENCE_GAP,
        )

    validate_stream_tool_evidence(
        reconciled_terminal.get("output"),
        expected_status,
        evidence.tool_events,
        partial(_malformed, reason=_StreamReason.TOOL_EVIDENCE_CONFLICT),
    )
    effective_terminal = _reconcile_relay_terminal(
        reconciled_terminal, relay_done_items, profile=profile,
        fail=partial(_malformed, reason=_StreamReason.TERMINAL_CONFLICT),
    )
    validate_stream_item_coordinates(
        effective_terminal.get("output"),
        evidence.coord_events,
        allow_plaintext_reasoning=profile.allow_plaintext_reasoning,
        fail_item=partial(_malformed, reason=_StreamReason.IDENTITY_CONFLICT),
        fail_text=partial(_malformed, reason=_StreamReason.TEXT_CONFLICT),
        fail_reasoning=partial(_malformed, reason=_StreamReason.REASONING_CONFLICT),
    )
    try:
        response = parse_responses_body(
            effective_terminal,
            provider_id=provider_id,
            fallback_model=fallback_model,
            profile=profile,
            allow_empty_text=allow_empty_text,
        )
    except LLMProviderError:
        diagnostics.reason = _StreamReason.INVALID_TERMINAL
        raise

    content = "".join(evidence.text_deltas)
    raw_text = _message_text(response.native_blocks, render_citations=False)
    if content and content != raw_text:
        raise _malformed("流式正文与终态 items 不一致。", reason=_StreamReason.TEXT_CONFLICT)
    reasoning = "".join(evidence.summary_deltas)
    if reasoning and reasoning != _summary_text(response.native_blocks or []):
        raise _malformed(
            "流式 reasoning 与终态 items 不一致。", reason=_StreamReason.REASONING_CONFLICT
        )
    plaintext_reasoning = "".join(evidence.plaintext_reasoning_deltas)
    if plaintext_reasoning and plaintext_reasoning != _plaintext_reasoning_text(
        response.native_blocks or []
    ):
        raise _malformed(
            "流式明文 reasoning 与终态 items 不一致。", reason=_StreamReason.REASONING_CONFLICT
        )
    return response


def _reconcile_relay_terminal(
    terminal: dict[str, Any],
    done_items: list[dict[str, Any]],
    *,
    profile: ResponsesProfile,
    fail: Callable[[str], LLMProviderError],
) -> dict[str, Any]:
    """codex-http-relay 终态核对：output 缺省/子集时以流式完整 items 为准。"""
    if not profile.reconcile_relay_items or not done_items:
        return terminal
    output = terminal.get("output")
    if not isinstance(output, list) or not output:
        return {**terminal, "output": done_items}
    if len(output) == len(done_items) and all(
        _is_relay_subset(partial, full) for partial, full in zip(output, done_items)
    ):
        return {**terminal, "output": done_items}
    raise fail("中转终态 output 与流式 output_item.done items 不一致。")


def _is_relay_subset(partial: Any, full: Any) -> bool:
    """partial 是否为 full 的递归子集（同语义载荷、更少可选字段）。"""
    if partial == full:
        return True
    if isinstance(partial, dict) and isinstance(full, dict):
        return all(
            key in full and _is_relay_subset(value, full[key])
            for key, value in partial.items()
        )
    if isinstance(partial, list) and isinstance(full, list):
        return len(partial) == len(full) and all(
            _is_relay_subset(p, f) for p, f in zip(partial, full)
        )
    return partial == full
