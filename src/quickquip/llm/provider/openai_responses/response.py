"""Responses 终态 output items 的解析/校验与 usage 映射。

校验语义对齐移植源（prism-vesicle items.ts/response.ts）：

- Hosted web_search_call 条目校验后保留供原生回放；未知类型拒绝。
- image_generation_call 提取为图片附件，不进入原生回放。
- ``message`` 只接受 assistant 角色 + ``output_text``/``refusal`` content。
- ``reasoning`` 的 ``summary`` 仅供展示（thinking_blocks），密文
  ``encrypted_content`` 作为不透明字段保留在原 item 内供回放。
- ``function_call`` 必须带 call_id/name/arguments，重复 call_id 抛错。
"""
from __future__ import annotations

from functools import partial
import logging
from typing import Any

from quickquip.llm.provider.base import (
    LLMGeneratedImage,
    LLMProviderError,
    LLMResponse,
)
from quickquip.llm.tools import LLMToolCall
from quickquip.llm.provider.openai_responses.profiles import ResponsesProfile
from quickquip.llm.provider.openai_responses.tool_integrity import validate_tool_terminal
from quickquip.llm.provider.openai_responses.web_search import (
    KNOWN_SEARCH_ACTION_TYPES,
    cited_text_and_spans,
    search_item_replay_valid,
    search_report,
    validate_search_item,
)

logger = logging.getLogger(__name__)
_MAX_LOGGED_UNKNOWN_SEARCH_ACTIONS = 8
_MAX_LOGGED_ACTION_TYPE_LENGTH = 128

# image_generation_call.output_format → media_type（未知格式按 image/<fmt> 透传）
_IMAGE_OUTPUT_FORMATS = {
    "png": "image/png",
    "jpeg": "image/jpeg",
    "jpg": "image/jpeg",
    "webp": "image/webp",
    "gif": "image/gif",
}


def _extract_generated_images(
    items: list[Any],
) -> tuple[list[LLMGeneratedImage], list[Any]]:
    """剥除内置 image_generation 工具条目并提取为归一图片附件。

    codex 类后端在服务端注入该工具（请求未声明也会出现）。条目无论
    提取成败都从 items 剥除：base64 不进 native_blocks（回放是纯成本
    无收益），解码失败按无图跳过（``LLMGeneratedImage.from_base64``
    共享策略）——图片丢失不应连累正文交付。
    """
    images: list[LLMGeneratedImage] = []
    remaining: list[Any] = []
    for item in items:
        if isinstance(item, dict) and item.get("type") == "image_generation_call":
            fmt = str(item.get("output_format") or "png").strip().lower() or "png"
            image = LLMGeneratedImage.from_base64(
                str(item.get("result") or ""),
                media_type=_IMAGE_OUTPUT_FORMATS.get(fmt, f"image/{fmt}"),
                source="responses.image_generation",
            )
            if image is not None:
                images.append(image)
            continue
        remaining.append(item)
    return images, remaining


def validate_output_items(
    items: Any, *, provider_id: str, allow_plaintext_reasoning: bool = False
) -> list[dict[str, Any]]:
    """终态/回放 output items 的逐类型结构校验；返回原列表（不拷贝）。"""
    if not isinstance(items, list):
        raise _malformed("Provider 响应缺少有序 output items。", provider_id)
    call_ids: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            raise _malformed("Provider 响应包含畸形 output item。", provider_id)
        item_type = item.get("type")
        if item_type == "message":
            _validate_message_item(item, provider_id)
        elif item_type == "web_search_call":
            validate_search_item(item, provider_id)
        elif item_type == "reasoning":
            _validate_reasoning_item(
                item, provider_id, allow_plaintext_reasoning=allow_plaintext_reasoning
            )
        elif item_type == "function_call":
            namespace = item.get("namespace")
            if namespace not in (None, "functions") and not (
                namespace == "web" and item.get("name") == "run"
            ):
                raise _malformed("Provider 返回未支持的 namespace。", provider_id)
            call_id = item.get("call_id")
            name = item.get("name")
            if (
                not isinstance(call_id, str)
                or not call_id.strip()
                or not isinstance(name, str)
                or not name.strip()
            ):
                raise _malformed(
                    "Provider 响应包含畸形 function_call item。", provider_id
                )
            if not isinstance(item.get("arguments"), str):
                raise _malformed(
                    "Provider 响应包含畸形 function_call item。", provider_id
                )
            if call_id in call_ids:
                raise _malformed(
                    f"Provider 响应重复了 function call_id {call_id}。", provider_id
                )
            call_ids.add(call_id)
        else:
            raise _malformed(
                f"Provider 响应包含不支持的 output item "
                f"{item_type if isinstance(item_type, str) else 'unknown'}。",
                provider_id,
            )
    return items


def blocks_replay_valid(blocks: list) -> bool:
    """持久化原生批次的跨轮回放资格（历史投影调用，bool 语义）。

    结构校验复用终态校验；附加回放安全条件：
    - ``reasoning`` item 必须携带非空 ``encrypted_content``（store:false 手动
      上下文下缺密文的 reasoning 不具备原生回放资格）；
    - ``web_search_call`` item 必须携带已知类型的 ``action``（缺省、null 或
      未知动作仅放行当轮交付与循环内续接，跨轮降级走通用重建）。
    """
    for block in blocks:
        if not isinstance(block, dict):
            return False
        if block.get("type") == "reasoning" and not str(
            block.get("encrypted_content") or ""
        ).strip():
            return False
        if block.get("type") == "web_search_call" and not search_item_replay_valid(block):
            return False
    try:
        validate_output_items(
            list(blocks), provider_id="history", allow_plaintext_reasoning=True
        )
    except LLMProviderError:
        return False
    return True


def _validate_message_item(item: dict[str, Any], provider_id: str) -> None:
    if item.get("role") != "assistant" or not isinstance(item.get("content"), list):
        raise _malformed("Provider 响应包含畸形 message item。", provider_id)
    for part in item["content"]:
        if not isinstance(part, dict):
            raise _malformed("Provider 响应包含畸形 message content。", provider_id)
        if part.get("type") == "output_text" and isinstance(part.get("text"), str):
            continue
        if part.get("type") == "refusal" and isinstance(part.get("refusal"), str):
            continue
        part_type = part.get("type")
        raise _malformed(
            f"Provider 响应包含不支持的 message content "
            f"{part_type if isinstance(part_type, str) else 'unknown'}。",
            provider_id,
        )


def _validate_reasoning_item(
    item: dict[str, Any], provider_id: str, *, allow_plaintext_reasoning: bool = False
) -> None:
    summary = item.get("summary")
    if summary is not None:
        if not isinstance(summary, list) or not all(
            isinstance(part, dict)
            and part.get("type") == "summary_text"
            and isinstance(part.get("text"), str)
            for part in summary
        ):
            raise _malformed(
                "Provider 响应包含畸形 reasoning summary。", provider_id
            )
    if item.get("encrypted_content") is not None and not isinstance(
        item.get("encrypted_content"), str
    ):
        raise _malformed(
            "Provider 响应包含畸形 encrypted reasoning。", provider_id
        )
    content = item.get("content")
    if content is not None:
        if not isinstance(content, list):
            raise _malformed(
                "Provider 响应包含不支持的 reasoning content。", provider_id
            )
        if content:
            if not allow_plaintext_reasoning or not all(
                isinstance(part, dict)
                and part.get("type") == "reasoning_text"
                and isinstance(part.get("text"), str)
                for part in content
            ):
                raise _malformed(
                    "Provider 响应包含不支持的 reasoning content。", provider_id
                )


def failure_detail(body: dict[str, Any]) -> str:
    """终态失败/incomplete 的可读原因（error/incomplete_details 形状守卫）。"""
    error = body.get("error")
    if isinstance(error, dict) and error.get("message"):
        return str(error["message"])
    incomplete = body.get("incomplete_details")
    if isinstance(incomplete, dict) and incomplete.get("reason"):
        return str(incomplete["reason"])
    return str(body.get("status") or "unknown")


def parse_responses_body(
    body: Any,
    *,
    provider_id: str,
    fallback_model: str,
    profile: ResponsesProfile | None = None,
    allow_empty_text: bool = False,
) -> LLMResponse:
    """终态 response body → ``LLMResponse``。

    ``native_blocks`` 承载当前工具循环的有序原生结果（reasoning 密文 +
    function_call + message 原样保序），供下一轮原样回传（PR-A 循环内
    契约）与执行记录持久化；跨轮回放由 PR-B 启用。

    ``incomplete`` 是正常截断（reasoning token 计入 max_output_tokens，
    思考模型下常见）：max_output_tokens 归一为兄弟协议的 ``length`` 终值
    照常返回（可空正文——截断可能发生在可见输出之前），其余 reason 原样
    作为终值；仅 ``failed``/``cancelled`` 等形态抛错。
    """
    if not isinstance(body, dict) or not isinstance(body.get("output"), list):
        raise _malformed("Provider 响应缺少有序 output items。", provider_id)
    status = body.get("status")
    if status not in ("completed", "incomplete"):
        raise LLMProviderError(
            f"[{provider_id}] Provider 响应未完成：{failure_detail(body)}",
            status_code=400,
        )

    validate_tool_terminal(body["output"], status, partial(_malformed, provider_id=provider_id))
    generated_images, stripped_items = _extract_generated_images(body["output"])
    allow_plaintext = bool(profile and profile.allow_plaintext_reasoning)
    items = validate_output_items(
        stripped_items,
        provider_id=provider_id,
        allow_plaintext_reasoning=allow_plaintext,
    )
    _log_unknown_search_actions(items, provider_id=provider_id)
    citation_spans: list[tuple[int, int]] = []
    opaque_spans: list[tuple[int, int]] = []
    text = _message_text(items, citation_spans=citation_spans, opaque_spans=opaque_spans)
    web_search = search_report(items)
    tool_calls = [
        LLMToolCall(
            id=str(item["call_id"]),
            name=("web_run" if item.get("namespace") == "web"
                  and item["name"] == "run" else str(item["name"])),
            # A blank argument stays invalid when the registry applies its empty-string default.
            arguments_json=item["arguments"].strip() or " ",
        )
        for item in items
        if item.get("type") == "function_call"
    ]
    finish_reason = str(status)
    if status == "incomplete":
        incomplete = body.get("incomplete_details")
        reason = (
            str(incomplete.get("reason"))
            if isinstance(incomplete, dict) and incomplete.get("reason")
            else "incomplete"
        )
        finish_reason = "length" if reason == "max_output_tokens" else reason
    elif not text and not tool_calls and not generated_images and not allow_empty_text:
        raise _malformed(
            "Provider 响应不包含正文或 function calls。", provider_id
        )

    summary_text = _summary_text(items)
    plaintext_text = _plaintext_reasoning_text(items)
    thinking_blocks: list[dict[str, Any]] = []
    if summary_text:
        thinking_blocks.append(
            {"type": "reasoning", "reasoning_content": summary_text}
        )
    if plaintext_text:
        if not summary_text:
            thinking_blocks.append(
                {"type": "reasoning", "reasoning_content": plaintext_text}
            )
        elif plaintext_text != summary_text:
            thinking_blocks.append(
                {"type": "reasoning_text", "reasoning_content": plaintext_text}
            )
    usage = parse_usage(body.get("usage"))
    return LLMResponse(
        text=text,
        model=str(body.get("model") or fallback_model),
        tool_calls=tool_calls,
        finish_reason=finish_reason,
        native_blocks=list(items),
        thinking_blocks=thinking_blocks,
        generated_images=generated_images,
        web_search=web_search,
        citation_spans=citation_spans,
        opaque_citation_spans=opaque_spans,
        **usage,
    )


def parse_usage(usage: Any) -> dict[str, int | None]:
    """Responses usage → ``LLMResponse`` token 桶。

    ``input_tokens`` 为 inclusive 口径（含 ``cached_tokens``），与
    usage/pricing/usage_store 的默认分支一致；``reasoning_tokens`` 归
    thinking_tokens（观测口径，不参与计费加成）。
    """
    if not isinstance(usage, dict):
        return {}
    input_details = usage.get("input_tokens_details")
    output_details = usage.get("output_tokens_details")
    return {
        "input_tokens": _optional_int(usage.get("input_tokens")),
        "output_tokens": _optional_int(usage.get("output_tokens")),
        "cache_read_tokens": (
            _optional_int(input_details.get("cached_tokens"))
            if isinstance(input_details, dict)
            else None
        ),
        "thinking_tokens": (
            _optional_int(output_details.get("reasoning_tokens"))
            if isinstance(output_details, dict)
            else None
        ),
    }


def _message_text(
    items: list[dict[str, Any]], *, render_citations: bool = True,
    citation_spans: list[tuple[int, int]] | None = None,
    opaque_spans: list[tuple[int, int]] | None = None,
) -> str:
    parts: list[str] = []
    length = 0
    for item in items:
        if item.get("type") != "message":
            continue
        for part in item.get("content") or []:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "output_text":
                markers: list[tuple[int, int]] = []
                text, spans = (cited_text_and_spans(part, opaque_spans=markers) if render_citations
                               else (part["text"], []))
                if citation_spans is not None:
                    citation_spans.extend((length + a, length + b) for a, b in spans)
                if opaque_spans is not None:
                    opaque_spans.extend((length + a, length + b) for a, b in markers)
                parts.append(text)
                length += len(text)
            elif part.get("type") == "refusal":
                parts.append(str(part.get("refusal") or ""))
                length += len(parts[-1])
    return "".join(parts)


def _summary_text(items: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for item in items:
        if item.get("type") != "reasoning":
            continue
        for part in item.get("summary") or []:
            if isinstance(part, dict) and part.get("type") == "summary_text":
                parts.append(str(part.get("text", "")))
    return "".join(parts)


def _plaintext_reasoning_text(items: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for item in items:
        if item.get("type") != "reasoning":
            continue
        for part in item.get("content") or []:
            if isinstance(part, dict) and part.get("type") == "reasoning_text":
                parts.append(str(part.get("text", "")))
    return "".join(parts)


def _optional_int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _log_unknown_search_actions(items: list[dict[str, Any]], *, provider_id: str) -> None:
    logged: set[str] = set()
    for item in items:
        if item.get("type") != "web_search_call":
            continue
        action = item.get("action")
        if not isinstance(action, dict):
            continue
        action_type = action.get("type")
        if (
            isinstance(action_type, str)
            and action_type not in KNOWN_SEARCH_ACTION_TYPES
            and action_type not in logged
            and len(logged) < _MAX_LOGGED_UNKNOWN_SEARCH_ACTIONS
        ):
            logged.add(action_type)
            logger.warning(
                "[%s] Accepting opaque web_search_call action type %r; "
                "cross-turn native replay will demote to structured",
                provider_id,
                action_type[:_MAX_LOGGED_ACTION_TYPE_LENGTH],
            )


def _malformed(message: str, provider_id: str) -> LLMProviderError:
    return LLMProviderError(f"[{provider_id}] {message}")
