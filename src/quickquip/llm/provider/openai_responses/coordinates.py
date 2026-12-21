"""Unified per-item and per-segment coordinate validation for Responses streams."""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

from quickquip.llm.provider.base import LLMProviderError
from quickquip.llm.provider.openai_responses.profiles import ResponsesProfile

_COORDINATE_KEYS = ("output_index", "content_index", "summary_index")

COORD_EVENT_TYPES = frozenset(
    {
        "response.output_item.added",
        "response.output_item.done",
        "response.content_part.added",
        "response.content_part.done",
        "response.output_text.delta",
        "response.output_text.done",
        "response.refusal.delta",
        "response.refusal.done",
        "response.reasoning_summary_part.added",
        "response.reasoning_summary_part.done",
        "response.reasoning_summary_text.delta",
        "response.reasoning_summary_text.done",
        "response.reasoning_text.delta",
        "response.reasoning_text.done",
        "response.reasoning.delta",
        "response.reasoning.done",
    }
)


def _is_nonempty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def validate_event_coordinates(
    event: dict[str, Any], fail: Callable[[str], LLMProviderError]
) -> None:
    """Reject negative or boolean coordinates wherever supplied on any event."""
    for key in _COORDINATE_KEYS:
        if key in event:
            value = event[key]
            if type(value) is not int or value < 0:
                raise fail(f"事件坐标 {key} 无效。")


def strip_relay_keepalive_prelude(
    events: list[dict[str, Any]], *, profile: ResponsesProfile
) -> tuple[list[dict[str, Any]], bool]:
    """Strip the single verified relay SSE-Keep-Alive prelude before sequence tracking."""
    if not profile.reconcile_relay_items or len(events) < 2:
        return events, False
    first, second = events[0], events[1]
    if (
        isinstance(first, dict)
        and isinstance(second, dict)
        and first.get("SSE-Keep-Alive") is True
        and first.get("type") == "response.output_text.delta"
        and first.get("delta") == ""
        and "sequence_number" not in first
        and type(first.get("output_index")) is int
        and first["output_index"] == 0
        and type(first.get("content_index")) is int
        and first["content_index"] == 0
        and second.get("type") == "response.created"
        and type(second.get("sequence_number")) is int
        and second["sequence_number"] == 0
    ):
        return events[1:], True
    return events, False


_SUMMARY_EVENT_TYPES = frozenset(
    {
        "response.reasoning_summary_part.added",
        "response.reasoning_summary_part.done",
        "response.reasoning_summary_text.delta",
        "response.reasoning_summary_text.done",
    }
)


def reconcile_duplicated_reasoning_summary(
    terminal: dict[str, Any],
    relay_done_items: list[dict[str, Any]],
    coord_events: list[dict[str, Any]],
    *,
    profile: ResponsesProfile,
    terminal_event: str | None,
    implicit_index: bool,
    has_tool_events: bool,
) -> tuple[dict[str, Any], bool]:
    """Minimal proof for relay-duplicated single-segment reasoning summary.

    Only applies to relay profiles on a completed 3-item response
    (reasoning, reasoning, message) with no tools/media, explicit contiguous
    done items, identical ciphertexts/fields across done and terminal, an
    explicitly empty done summary on item 0, and all summary events strictly
    attributed to item 1 matching its single summary_text segment.

    Returns a non-mutating copy of ``terminal`` whose ``output`` uses the
    verified ``relay_done_items`` list so original trace payloads stay intact.
    """
    if (
        not profile.reconcile_relay_items
        or terminal_event != "response.completed"
        or terminal.get("status") != "completed"
        or implicit_index
        or has_tool_events
    ):
        return terminal, False

    term_output = terminal.get("output")
    if (
        not isinstance(term_output, list)
        or len(term_output) != 3
        or len(relay_done_items) != 3
    ):
        return terminal, False

    done0, done1, done2 = relay_done_items
    term0, term1, term2 = term_output
    if not all(isinstance(item, dict) for item in (done0, done1, done2, term0, term1, term2)):
        return terminal, False

    if (
        done0.get("type") != "reasoning"
        or term0.get("type") != "reasoning"
        or done1.get("type") != "reasoning"
        or term1.get("type") != "reasoning"
        or done2.get("type") != "message"
        or term2.get("type") != "message"
    ):
        return terminal, False

    ids = (done0.get("id"), done1.get("id"), done2.get("id"))
    if not all(_is_nonempty_str(i) for i in ids) or len(set(ids)) != 3:
        return terminal, False
    if (term0.get("id"), term1.get("id"), term2.get("id")) != ids:
        return terminal, False

    if done1 != term1 or done2 != term2:
        return terminal, False
    if "summary" not in done0 or done0["summary"] != []:
        return terminal, False
    if {k: v for k, v in done0.items() if k != "summary"} != {
        k: v for k, v in term0.items() if k != "summary"
    }:
        return terminal, False

    summary1 = done1.get("summary")
    if not isinstance(summary1, list) or len(summary1) != 1:
        return terminal, False
    part1 = summary1[0]
    if (
        not isinstance(part1, dict)
        or part1.get("type") != "summary_text"
        or not isinstance(part1.get("text"), str)
        or not part1["text"]
    ):
        return terminal, False
    if term0.get("summary") != summary1:
        return terminal, False

    r1_id = ids[1]
    expected_text = part1["text"]
    summary_deltas: list[str] = []
    saw_delta = False
    for event in coord_events:
        etype = event.get("type")
        if etype not in _SUMMARY_EVENT_TYPES:
            continue
        if (
            type(event.get("output_index")) is not int
            or event["output_index"] != 1
            or event.get("item_id") != r1_id
            or type(event.get("summary_index")) is not int
            or event["summary_index"] != 0
        ):
            return terminal, False
        if etype == "response.reasoning_summary_text.delta":
            delta = event.get("delta")
            if not isinstance(delta, str):
                return terminal, False
            summary_deltas.append(delta)
            saw_delta = True
        elif etype == "response.reasoning_summary_text.done":
            if "text" in event and event["text"] != expected_text:
                return terminal, False
        elif etype == "response.reasoning_summary_part.done":
            if "part" in event:
                part = event["part"]
                if (
                    not isinstance(part, dict)
                    or part.get("type") != "summary_text"
                    or part.get("text") != expected_text
                ):
                    return terminal, False

    if not saw_delta or "".join(summary_deltas) != expected_text:
        return terminal, False

    return {**terminal, "output": list(relay_done_items)}, True


def _content_parts_conflict(done_parts: list[Any], terminal_parts: list[Any]) -> bool:
    if len(done_parts) != len(terminal_parts):
        return True
    for done_part, term_part in zip(done_parts, terminal_parts):
        if not isinstance(done_part, dict) or not isinstance(term_part, dict):
            return True
        part_type = done_part.get("type")
        if part_type != term_part.get("type"):
            return True
        if part_type == "output_text" and done_part.get("text") != term_part.get("text"):
            return True
        if part_type == "refusal" and done_part.get("refusal") != term_part.get("refusal"):
            return True
    return False


def validate_stream_item_coordinates(
    output_items: Any,
    coord_events: list[dict[str, Any]],
    *,
    allow_plaintext_reasoning: bool = False,
    fail_item: Callable[[str], LLMProviderError],
    fail_text: Callable[[str], LLMProviderError],
    fail_reasoning: Callable[[str], LLMProviderError],
) -> None:
    """Single-pass per-item and per-segment validation across normal, gapped, and shared streams."""
    if not isinstance(output_items, list):
        return

    id_to_index: dict[str, int] = {}
    for index, item in enumerate(output_items):
        if not isinstance(item, dict):
            continue
        item_id = item.get("id")
        if "id" in item:
            if not _is_nonempty_str(item_id):
                raise fail_item("终态输出条目的 ID 无效。")
            if item_id in id_to_index:
                raise fail_item(f"终态输出条目重复了 ID {item_id}。")
            id_to_index[item_id] = index

    seen_added: set[int] = set()
    closed_items: set[int] = set()
    seen_item_ids: dict[int, str] = {}

    text_deltas: dict[tuple[int, int], list[str]] = {}
    refusal_deltas: dict[tuple[int, int], list[str]] = {}
    closed_text: set[tuple[int, int]] = set()
    closed_content_part: set[tuple[int, int]] = set()

    summary_deltas: dict[tuple[int, int], list[str]] = {}
    closed_summary_text: set[tuple[int, int]] = set()
    closed_summary_part: set[tuple[int, int]] = set()
    plaintext_deltas: dict[tuple[int, int], list[str]] = {}
    closed_plaintext_reasoning: set[tuple[int, int]] = set()

    def resolve_item(
        event: dict[str, Any],
        item_id: Any,
        *,
        has_item_id: bool,
        fail: Callable[[str], LLMProviderError],
    ) -> tuple[int, dict[str, Any]] | None:
        if has_item_id and not _is_nonempty_str(item_id):
            raise fail("流式事件的条目 ID 无效。")
        if "output_index" in event:
            idx = event["output_index"]
            if idx >= len(output_items):
                raise fail("流式事件的 output_index 超出终态范围。")
        elif has_item_id and item_id in id_to_index:
            idx = id_to_index[item_id]
        else:
            if has_item_id and id_to_index:
                raise fail("流式事件的 item_id 与终态条目不匹配。")
            return None

        terminal_item = output_items[idx]
        if not isinstance(terminal_item, dict):
            raise fail("终态输出条目结构无效。")
        if has_item_id:
            if "id" in terminal_item:
                if item_id != terminal_item["id"]:
                    raise fail("流式事件的条目 ID 与终态条目不一致。")
            else:
                if item_id in id_to_index:
                    raise fail("流式事件的条目 ID 指向其他终态条目。")
                prev_id = seen_item_ids.get(idx)
                if prev_id is not None and prev_id != item_id:
                    raise fail("同一输出位置的条目 ID 发生变更。")
                seen_item_ids[idx] = item_id
        return idx, terminal_item

    for event in coord_events:
        etype = event["type"]

        if etype in ("response.output_item.added", "response.output_item.done"):
            has_item = "item" in event
            item = event.get("item")
            if has_item and not isinstance(item, dict):
                raise fail_item("输出条目事件的 item 不是对象。")
            has_id = isinstance(item, dict) and "id" in item
            item_id = item.get("id") if isinstance(item, dict) else None
            resolved = resolve_item(event, item_id, has_item_id=has_id, fail=fail_item)
            if resolved is None:
                continue
            idx, terminal_item = resolved
            if etype == "response.output_item.added":
                if idx in seen_added or idx in closed_items:
                    raise fail_item("输出条目重复添加或已关闭。")
                if isinstance(item, dict) and item.get("type") != terminal_item.get("type"):
                    raise fail_item("输出条目的初始类型与终态不一致。")
                seen_added.add(idx)
            else:
                if idx in closed_items:
                    raise fail_item("输出条目重复结束。")
                if isinstance(item, dict):
                    if item.get("type") != terminal_item.get("type"):
                        raise fail_item("输出条目的完成类型与终态不一致。")
                    if terminal_item.get("type") == "reasoning":
                        if (
                            "encrypted_content" in item
                            and "encrypted_content" in terminal_item
                            and item["encrypted_content"] != terminal_item["encrypted_content"]
                        ):
                            raise fail_reasoning("流式 reasoning 密文与终态不一致。")
                        if (
                            "summary" in item
                            and "summary" in terminal_item
                            and item["summary"] != terminal_item["summary"]
                        ):
                            raise fail_reasoning("流式 reasoning 摘要与终态不一致。")
                        if (
                            "content" in item
                            and "content" in terminal_item
                            and item["content"] != terminal_item["content"]
                        ):
                            raise fail_reasoning("流式明文 reasoning 内容与终态不一致。")
                    elif terminal_item.get("type") == "message":
                        done_content = item.get("content")
                        term_content = terminal_item.get("content")
                        if (
                            isinstance(done_content, list)
                            and isinstance(term_content, list)
                            and _content_parts_conflict(done_content, term_content)
                        ):
                            raise fail_text("流式 message 完成项与终态内容不一致。")
                closed_items.add(idx)
            continue

        if etype in ("response.content_part.added", "response.content_part.done"):
            resolved = resolve_item(
                event, event.get("item_id"), has_item_id="item_id" in event, fail=fail_text
            )
            if resolved is None:
                continue
            idx, terminal_item = resolved
            if idx in closed_items or terminal_item.get("type") != "message":
                raise fail_text("正文分段事件的位置或生命周期无效。")
            if "content_index" not in event:
                continue
            c_idx = event["content_index"]
            parts = terminal_item.get("content")
            if not isinstance(parts, list) or c_idx >= len(parts) or not isinstance(
                parts[c_idx], dict
            ):
                raise fail_text("正文分段索引超出终态范围。")
            pos = (idx, c_idx)
            if etype == "response.content_part.added":
                if pos in closed_content_part or pos in closed_text:
                    raise fail_text("正文分段在结束后重新打开。")
            else:
                if pos in closed_content_part:
                    raise fail_text("正文分段重复结束。")
                if "part" in event:
                    part = event["part"]
                    term_part = parts[c_idx]
                    if not isinstance(part, dict) or part.get("type") != term_part.get("type"):
                        raise fail_text("正文分段完成项类型与终态不一致。")
                    if part.get("type") == "output_text" and part.get("text") != term_part.get(
                        "text"
                    ):
                        raise fail_text("正文分段完成项内容与终态不一致。")
                    if part.get("type") == "refusal" and part.get("refusal") != term_part.get(
                        "refusal"
                    ):
                        raise fail_text("拒答分段完成项内容与终态不一致。")
                closed_content_part.add(pos)
            continue

        if etype in (
            "response.output_text.delta",
            "response.output_text.done",
            "response.refusal.delta",
            "response.refusal.done",
        ):
            is_refusal = etype.startswith("response.refusal.")
            is_done = etype.endswith(".done")
            want_type = "refusal" if is_refusal else "output_text"
            value_key = "refusal" if is_refusal else "text"
            resolved = resolve_item(
                event, event.get("item_id"), has_item_id="item_id" in event, fail=fail_text
            )
            if resolved is None:
                if is_done and value_key in event:
                    done_val = event[value_key]
                    if not isinstance(done_val, str):
                        raise fail_text("正文完成事件内容类型无效。")
                    matching = [
                        part.get(value_key)
                        for item in output_items
                        if isinstance(item, dict)
                        and item.get("type") == "message"
                        and isinstance(item.get("content"), list)
                        for part in item["content"]
                        if isinstance(part, dict) and part.get("type") == want_type
                    ]
                    if len(matching) == 1 and done_val != matching[0]:
                        raise fail_text("流式正文完成值与终态不一致。")
                continue
            idx, terminal_item = resolved
            if idx in closed_items or terminal_item.get("type") != "message":
                raise fail_text("正文事件的位置或生命周期无效。")
            if "content_index" not in event:
                if is_done and value_key in event:
                    done_val = event[value_key]
                    if not isinstance(done_val, str):
                        raise fail_text("正文完成事件内容类型无效。")
                    parts = terminal_item.get("content")
                    if isinstance(parts, list):
                        matching = [
                            part.get(value_key)
                            for part in parts
                            if isinstance(part, dict) and part.get("type") == want_type
                        ]
                        if len(matching) == 1 and done_val != matching[0]:
                            raise fail_text("分段完成文本与终态不一致。")
                continue
            c_idx = event["content_index"]
            parts = terminal_item.get("content")
            if (
                not isinstance(parts, list)
                or c_idx >= len(parts)
                or not isinstance(parts[c_idx], dict)
                or parts[c_idx].get("type") != want_type
            ):
                raise fail_text("正文分段索引或类型与终态不符。")
            pos = (idx, c_idx)
            if pos in closed_text or pos in closed_content_part:
                raise fail_text("正文分段在结束后继续写入。")
            if not is_done:
                bucket = refusal_deltas if is_refusal else text_deltas
                bucket.setdefault(pos, []).append(event["delta"])
            else:
                if value_key in event:
                    done_val = event[value_key]
                    if not isinstance(done_val, str) or done_val != parts[c_idx].get(value_key):
                        raise fail_text("分段完成文本与终态不一致。")
                closed_text.add(pos)
            continue

        if etype in (
            "response.reasoning_summary_part.added",
            "response.reasoning_summary_part.done",
            "response.reasoning_summary_text.delta",
            "response.reasoning_summary_text.done",
        ):
            resolved = resolve_item(
                event, event.get("item_id"), has_item_id="item_id" in event, fail=fail_reasoning
            )
            if resolved is None:
                continue
            idx, terminal_item = resolved
            if idx in closed_items or terminal_item.get("type") != "reasoning":
                raise fail_reasoning("reasoning 摘要事件的位置或生命周期无效。")
            if "summary_index" not in event:
                continue
            s_idx = event["summary_index"]
            summaries = terminal_item.get("summary")
            if (
                not isinstance(summaries, list)
                or s_idx >= len(summaries)
                or not isinstance(summaries[s_idx], dict)
                or summaries[s_idx].get("type") != "summary_text"
            ):
                raise fail_reasoning("reasoning 摘要索引超出终态范围。")
            pos = (idx, s_idx)
            if etype == "response.reasoning_summary_part.added":
                if pos in closed_summary_part or pos in closed_summary_text:
                    raise fail_reasoning("reasoning 摘要分段在结束后重新打开。")
            elif etype == "response.reasoning_summary_text.delta":
                if pos in closed_summary_text or pos in closed_summary_part:
                    raise fail_reasoning("reasoning 摘要在结束后继续写入。")
                summary_deltas.setdefault(pos, []).append(event["delta"])
            elif etype == "response.reasoning_summary_text.done":
                if pos in closed_summary_text or pos in closed_summary_part:
                    raise fail_reasoning("reasoning 摘要重复结束。")
                if "text" in event:
                    done_val = event["text"]
                    if not isinstance(done_val, str) or done_val != summaries[s_idx].get("text"):
                        raise fail_reasoning("reasoning 摘要完成文本与终态不一致。")
                closed_summary_text.add(pos)
            else:
                if pos in closed_summary_part:
                    raise fail_reasoning("reasoning 摘要分段重复结束。")
                if "part" in event:
                    part = event["part"]
                    if (
                        not isinstance(part, dict)
                        or part.get("type") != "summary_text"
                        or part.get("text") != summaries[s_idx].get("text")
                    ):
                        raise fail_reasoning("reasoning 摘要分段完成项与终态不一致。")
                closed_summary_part.add(pos)
            continue

        if etype in ("response.reasoning_text.delta", "response.reasoning_text.done") or (
            allow_plaintext_reasoning
            and etype in ("response.reasoning.delta", "response.reasoning.done")
        ):
            is_done = etype.endswith(".done")
            resolved = resolve_item(
                event, event.get("item_id"), has_item_id="item_id" in event, fail=fail_reasoning
            )
            if resolved is None:
                if is_done and "text" in event:
                    done_val = event["text"]
                    if not isinstance(done_val, str):
                        raise fail_reasoning("明文 reasoning 完成事件内容类型无效。")
                    matching = [
                        part.get("text")
                        for item in output_items
                        if isinstance(item, dict)
                        and item.get("type") == "reasoning"
                        and isinstance(item.get("content"), list)
                        for part in item["content"]
                        if isinstance(part, dict) and part.get("type") == "reasoning_text"
                    ]
                    if len(matching) == 1 and done_val != matching[0]:
                        raise fail_reasoning("流式明文 reasoning 完成值与终态不一致。")
                continue
            idx, terminal_item = resolved
            if idx in closed_items or terminal_item.get("type") != "reasoning":
                raise fail_reasoning("明文 reasoning 事件的位置或生命周期无效。")
            if "content_index" not in event:
                if is_done and "text" in event:
                    done_val = event["text"]
                    if not isinstance(done_val, str):
                        raise fail_reasoning("明文 reasoning 完成事件内容类型无效。")
                    parts = terminal_item.get("content")
                    if isinstance(parts, list):
                        matching = [
                            part.get("text")
                            for part in parts
                            if isinstance(part, dict) and part.get("type") == "reasoning_text"
                        ]
                        if len(matching) == 1 and done_val != matching[0]:
                            raise fail_reasoning("明文 reasoning 分段完成文本与终态不一致。")
                continue
            c_idx = event["content_index"]
            parts = terminal_item.get("content")
            if (
                not isinstance(parts, list)
                or c_idx >= len(parts)
                or not isinstance(parts[c_idx], dict)
                or parts[c_idx].get("type") != "reasoning_text"
            ):
                raise fail_reasoning("明文 reasoning 分段索引或类型与终态不符。")
            pos = (idx, c_idx)
            if pos in closed_plaintext_reasoning:
                raise fail_reasoning("明文 reasoning 分段在结束后继续写入。")
            if not is_done:
                plaintext_deltas.setdefault(pos, []).append(event["delta"])
            else:
                if "text" in event:
                    done_val = event["text"]
                    if not isinstance(done_val, str) or done_val != parts[c_idx].get("text"):
                        raise fail_reasoning("明文 reasoning 分段完成文本与终态不一致。")
                closed_plaintext_reasoning.add(pos)

    for (idx, c_idx), frags in text_deltas.items():
        if "".join(frags) != output_items[idx]["content"][c_idx].get("text"):
            raise fail_text("流式正文分段增量与终态不一致。")
    for (idx, c_idx), frags in refusal_deltas.items():
        if "".join(frags) != output_items[idx]["content"][c_idx].get("refusal"):
            raise fail_text("流式拒答分段增量与终态不一致。")
    for (idx, s_idx), frags in summary_deltas.items():
        if "".join(frags) != output_items[idx]["summary"][s_idx].get("text"):
            raise fail_reasoning("流式 reasoning 摘要分段增量与终态不一致。")
    for (idx, c_idx), frags in plaintext_deltas.items():
        if "".join(frags) != output_items[idx]["content"][c_idx].get("text"):
            raise fail_reasoning("流式明文 reasoning 分段增量与终态不一致。")
