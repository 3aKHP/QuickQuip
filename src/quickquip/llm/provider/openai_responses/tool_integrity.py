"""Validate Responses tool evidence before projecting any executable calls."""

from collections.abc import Callable
from typing import Any

from quickquip.llm.provider.base import LLMProviderError

_TOOL_ITEM_TYPES = ("function_call", "web_search_call", "image_generation_call")
_ARG_EVENT_TYPES = (
    "response.function_call_arguments.delta",
    "response.function_call_arguments.done",
)


def _is_tool_item(item: Any) -> bool:
    return isinstance(item, dict) and item.get("type") in _TOOL_ITEM_TYPES


def _nonempty_string(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def validate_tool_terminal(
    output: list[Any], status: Any, fail: Callable[[str], LLMProviderError]
) -> None:
    """Check completion and executable identities for streaming and non-streaming output."""
    item_ids: set[str] = set()
    repeated_ids: set[str] = set()
    function_ids: set[str] = set()
    for item in output:
        if not isinstance(item, dict):
            continue
        if status != "completed" and _is_tool_item(item):
            raise fail("含工具条目的 Responses 响应必须完整结束。")
        item_id = item.get("id")
        if isinstance(item_id, str):
            if item_id in item_ids:
                repeated_ids.add(item_id)
            item_ids.add(item_id)
        if item.get("type") != "function_call":
            continue
        if not _nonempty_string(item.get("name")) or not _nonempty_string(item.get("call_id")):
            raise fail("Responses 终态工具条目的身份无效。")
        if "status" in item and item["status"] != "completed":
            raise fail("Responses 终态工具条目未完成。")
        if not isinstance(item.get("arguments"), str):
            raise fail("Responses 终态工具条目缺少 arguments。")
        if "id" in item:
            if not _nonempty_string(item_id):
                raise fail("Responses 终态工具条目的 ID 无效。")
            function_ids.add(item_id)
    if function_ids & repeated_ids:
        raise fail("Responses 终态工具条目的 ID 重复。")


def _event_position(
    event: dict[str, Any],
    identity: Any,
    indexes: dict[str, int],
    fail: Callable[[str], LLMProviderError],
) -> int:
    if "output_index" in event:
        output = event["output_index"]
        if type(output) is int and output >= 0:
            return output
    elif isinstance(identity, str) and identity in indexes:
        return indexes[identity]
    raise fail("Responses 工具事件的位置无效。")


def validate_stream_tool_evidence(
    output: Any,
    status: str,
    tool_events: list[dict[str, Any]],
    fail: Callable[[str], LLMProviderError],
) -> None:
    """Compare the original terminal items with ordered streaming tool evidence."""
    if isinstance(output, list):
        validate_tool_terminal(output, status, fail)
    tools = {
        index: item for index, item in enumerate(output if isinstance(output, list) else [])
        if isinstance(item, dict) and item.get("type") == "function_call"
    }
    indexes = {
        item["id"]: index for index, item in tools.items() if isinstance(item.get("id"), str)
    }
    call_ids = {item["call_id"] for item in tools.values()}
    if status != "completed" and any(
        event.get("type") in _ARG_EVENT_TYPES or _is_tool_item(event.get("item"))
        for event in tool_events
    ):
        raise fail("含工具事件的 Responses 流必须完整结束。")

    seen_added: set[int] = set()
    closed_args: set[int] = set()
    closed_items: set[int] = set()
    fragments: dict[int, list[str]] = {}

    for event in tool_events:
        source = event["type"]
        if source in _ARG_EVENT_TYPES:
            item_id = event.get("item_id")
            position = _event_position(event, item_id, indexes, fail)
            terminal = tools.get(position)
            if terminal is None or (
                "item_id" in event
                and (not _nonempty_string(item_id) or item_id != terminal.get("id"))
            ):
                raise fail("Responses 流式 arguments 没有匹配的终态工具条目。")
            if any(key in event and event[key] != terminal.get(key)
                   for key in ("name", "namespace", "call_id")):
                raise fail("Responses 流式 arguments 与终态工具条目的身份不一致。")
            if position in closed_items or position in closed_args:
                raise fail("Responses 工具条目的流式 arguments 在结束后继续写入。")
            if source == "response.function_call_arguments.delta":
                delta = event.get("delta")
                if not isinstance(delta, str):
                    raise fail("Responses 流式 arguments 增量无效。")
                fragments.setdefault(position, []).append(delta)
            else:
                if (
                    "arguments" not in event
                    or not isinstance(event["arguments"], str)
                    or event["arguments"] != terminal.get("arguments")
                ):
                    raise fail("Responses 工具的 arguments 完成值与终态不一致。")
                closed_args.add(position)
            continue

        item = event.get("item")
        item_id = item.get("id") if isinstance(item, dict) else None
        position = event.get("output_index")
        at_tool_position = type(position) in (int, bool) and position in tools
        matches_tool_id = isinstance(item_id, str) and item_id in indexes
        call_id = item.get("call_id") if isinstance(item, dict) else None
        matches_call_id = isinstance(call_id, str) and call_id in call_ids
        is_function = isinstance(item, dict) and item.get("type") == "function_call"
        if not (is_function or at_tool_position or matches_tool_id or matches_call_id):
            continue
        position = _event_position(event, item_id, indexes, fail)
        terminal = tools.get(position)
        if not is_function or terminal is None:
            raise fail("Responses 工具完成项与终态的类型或位置不一致。")
        if any(item.get(key) != terminal.get(key) for key in ("name", "namespace", "call_id")):
            raise fail("Responses 工具条目与终态的身份不一致。")
        if source == "response.output_item.added":
            if (
                position in seen_added
                or position in closed_items
                or position in closed_args
                or position in fragments
            ):
                raise fail("Responses 工具条目的流式记录顺序无效或重复。")
            if (
                not _nonempty_string(item_id)
                or item_id != terminal.get("id")
                or item.get("status", "in_progress") not in ("in_progress", "completed")
            ):
                raise fail("Responses 工具初始条目的身份或状态无效。")
            seen_added.add(position)
        else:
            if position in closed_items:
                raise fail("Responses 工具条目的流式记录重复。")
            if (
                ("id" in item and not _nonempty_string(item_id))
                or item_id != terminal.get("id")
                or ("status" in item and item["status"] != "completed")
            ):
                raise fail("Responses 工具完成条目的身份或状态与终态不一致。")
            closed_items.add(position)

        arguments = item.get("arguments")
        is_initial_empty = source == "response.output_item.added" and (
            "arguments" not in item or arguments == ""
        )
        if not is_initial_empty:
            if not isinstance(arguments, str) or arguments != terminal.get("arguments"):
                raise fail("Responses 工具条目的 arguments 与终态不一致。")

    for position, parts in fragments.items():
        if "".join(parts) != tools[position].get("arguments"):
            raise fail("Responses 流式 arguments 增量与终态不一致。")
