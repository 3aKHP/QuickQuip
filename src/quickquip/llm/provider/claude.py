"""Anthropic Claude Messages API provider client.

Protocol content stays application-owned; selected client Profiles project
their Header and Body features on copies at the HTTP boundary.
"""
from __future__ import annotations

import json
import logging
from copy import deepcopy
from typing import Any
from quickquip.llm.client_fingerprints.assembly import (
    detect_stainless_os as _detect_stainless_os,  # noqa: F401 - compatibility export
)
from quickquip.llm.client_fingerprints.claude_policy import is_claude_cacheable_block

from quickquip.llm.tools import LLMConversationMessage, LLMToolCall
from quickquip.llm.provider.owner import build_response_owner
from quickquip.llm.thinking import log_once, resolve_thinking
from quickquip.llm.provider.base import (
    BaseProviderClient,
    LLMImageInput,
    LLMRequest,
    LLMResponse,
    _json_string,
)
from quickquip.llm.provider.claude_web_search import (
    CLAUDE_WEB_SEARCH_TOOL_NAME,
    build_claude_web_search_tool,
    extract_claude_web_search_report,
)

def _cache_creation_tokens(usage: dict[str, Any]) -> int | None:
    """缓存写 token：顶层 cache_creation_input_tokens 优先，否则 5m/1h 细分求和。"""
    total = usage.get("cache_creation_input_tokens")
    if total is not None:
        return int(total)
    detail = usage.get("cache_creation")
    if isinstance(detail, dict):
        return int(detail.get("ephemeral_5m_input_tokens") or 0) + int(
            detail.get("ephemeral_1h_input_tokens") or 0
        )
    return None


def _is_exact_id(value: Any) -> bool:
    return isinstance(value, str) and bool(value) and value == value.strip()


def _valid_claude_web_search_result_content(content: Any) -> bool:
    if isinstance(content, list):
        for entry in content:
            if not isinstance(entry, dict) or entry.get("type") != "web_search_result":
                return False
            url = entry.get("url")
            title = entry.get("title")
            encrypted = entry.get("encrypted_content")
            if (
                not isinstance(url, str)
                or not url.strip()
                or not isinstance(title, str)
                or not isinstance(encrypted, str)
                or not encrypted
            ):
                return False
        return True
    if isinstance(content, dict):
        error_code = content.get("error_code")
        return (
            content.get("type") == "web_search_tool_result_error"
            and isinstance(error_code, str)
            and bool(error_code.strip())
        )
    return False


def _valid_claude_citations(citations: Any) -> bool:
    if not isinstance(citations, list):
        return False
    for citation in citations:
        if not isinstance(citation, dict):
            return False
        if citation.get("type") == "web_search_result_location":
            url = citation.get("url")
            title = citation.get("title")
            cited_text = citation.get("cited_text")
            encrypted_index = citation.get("encrypted_index")
            if (
                not isinstance(url, str)
                or not url.strip()
                or not isinstance(title, str)
                or not isinstance(cited_text, str)
                or not isinstance(encrypted_index, str)
                or not encrypted_index
            ):
                return False
    return True


def claude_cache_control(config):
    return {"type": "ephemeral", **({"ttl": config.cache_ttl} if config.cache_ttl else {})}


def serialize_claude_tools(specs, config, builtin_search):
    tools = [
        {"name": spec.name, "description": spec.description, "input_schema": spec.input_schema}
        for spec in specs
    ]
    if builtin_search:
        tools.append(build_claude_web_search_tool())
    if tools and config.prompt_caching:
        tools[-1]["cache_control"] = claude_cache_control(config)
    return tools


class ClaudeProviderClient(BaseProviderClient):
    def _serialize_user_message(
        self, message: LLMConversationMessage, image_inputs: list[LLMImageInput]
    ) -> dict[str, Any]:
        if image_inputs:
            content: list[dict[str, Any]] = [
                *[
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": item.media_type,
                            "data": item.data_base64,
                        },
                    }
                    for item in image_inputs
                ]
            ]
            if message.content:
                content.append({"type": "text", "text": message.content})
            return {"role": "user", "content": content}
        return {"role": "user", "content": message.content}

    async def _serialize_messages(
        self,
        messages: list[LLMConversationMessage],
        *,
        animated_collage_enabled: bool = True,
    ) -> list[dict[str, Any]]:
        serialized: list[dict[str, Any]] = []
        prepared_images = await self._prepare_request_images(
            messages, animated_collage_enabled=animated_collage_enabled
        )
        pending_tool_results: list[tuple[LLMConversationMessage, list[LLMImageInput]]] = []

        async def _flush_tool_results() -> None:
            nonlocal pending_tool_results
            if not pending_tool_results:
                return
            serialized.append(
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": item.tool_call_id,
                            "content": self._serialize_tool_result_content(item, image_inputs),
                            "is_error": item.is_tool_error,
                        }
                        for item, image_inputs in pending_tool_results
                    ],
                }
            )
            pending_tool_results = []

        for message, image_inputs in zip(messages, prepared_images, strict=True):
            if message.role == "tool":
                pending_tool_results.append((message, image_inputs))
                continue

            await _flush_tool_results()
            if message.role == "assistant":
                if message.native_content is not None:
                    # 原生路径（§7.2）：历史记录的原样 content 块深拷贝回放，
                    # 不再从 text/tool_calls/thinking_blocks 重建（避免双写）。
                    serialized.append(
                        {
                            "role": "assistant",
                            "content": [
                                deepcopy(block) for block in message.native_content
                            ],
                        }
                    )
                    continue
                content: list[dict[str, Any]] = [*message.thinking_blocks]
                if message.content:
                    content.append({"type": "text", "text": message.content})
                for call in message.tool_calls:
                    try:
                        tool_input = json.loads(call.arguments_json or "{}")
                    except json.JSONDecodeError:
                        tool_input = {}
                    content.append(
                        {
                            "type": "tool_use",
                            "id": call.id,
                            "name": call.name,
                            "input": tool_input,
                        }
                    )
                serialized.append(
                    {
                        "role": "assistant",
                        "content": content or [{"type": "text", "text": ""}],
                    }
                )
                continue

            serialized.append(self._serialize_user_message(message, image_inputs))

        await _flush_tool_results()
        return serialized

    def _serialize_tool_result_content(
        self,
        message: LLMConversationMessage,
        image_inputs: list[LLMImageInput],
    ) -> str | list[dict[str, Any]]:
        if not image_inputs:
            return message.content
        return [
            {"type": "text", "text": message.content},
            *[
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": item.media_type,
                        "data": item.data_base64,
                    },
                }
                for item in image_inputs
            ],
        ]

    async def _build_request_parts(
        self, request: LLMRequest
    ) -> tuple[str, dict[str, str], dict[str, Any]]:
        url = self.config.base_url.rstrip("/") + "/messages?beta=true"
        api_key = self._get_api_key()
        auth_key = "authorization" if self.config.auth_method == "bearer" else "x-api-key"
        auth_value = f"Bearer {api_key}" if self.config.auth_method == "bearer" else api_key

        headers = self._assemble_headers(request, {
            auth_key: auth_value,
            "content-type": "application/json",
        })
        use_cache = self.config.prompt_caching
        # cache_control 块：默认 ephemeral=5min；cache_ttl="1h" 启用 1h 扩展缓存。
        # 1h write 2× input（vs 5min 1.25×），仅当请求间隔 >5min 才更划算（如群聊）。
        # 注意第三方中转对 1h TTL 的支持因上游而异，套餐制 provider 无意义——默认空（5min）。
        cache_control = claude_cache_control(self.config)

        # System prompt: match Claude Code wire format — array of text blocks
        # with cache_control on the final block.
        system: list[dict[str, Any]] = [{"type": "text", "text": request.system_prompt}]
        if use_cache:
            system[-1]["cache_control"] = dict(cache_control)

        # Messages: match Claude Code — cache_control on the last content block
        # of the last message. Skips thinking/redacted_thinking blocks.
        # String content is promoted to [{type: "text", ...}] when caching is on.
        messages = await self._serialize_messages(
            request.messages,
            animated_collage_enabled=request.animated_media_collage_enabled,
        )
        if use_cache and messages:
            last_msg = messages[-1]
            content = last_msg.get("content")
            if isinstance(content, list) and content:
                for block in reversed(content):
                    if is_claude_cacheable_block(block):
                        block["cache_control"] = dict(cache_control)
                        break
            elif isinstance(content, str) and content:
                last_msg["content"] = [
                    {
                        "type": "text",
                        "text": content,
                        "cache_control": dict(cache_control),
                    }
                ]

        payload: dict[str, Any] = {
            "model": request.model,
            "system": system,
            "messages": messages,
            "max_tokens": request.max_output_tokens,
        }
        if request.temperature is not None:
            payload["temperature"] = request.temperature
        # 思考档位：4.7+ adaptive + output_config.effort；4.6 钳 xhigh→high；
        # 4.5 及更早旧式 budget_tokens 固定值表；非 Claude 家族与不可解析代际
        # 同走 adaptive（映射见 thinking 模块）。
        # 思考开启时上游只接受默认温度——非默认温度整体下掉（rikkahub 先例）。
        thinking_directive = resolve_thinking(
            request.reasoning_effort or self.config.reasoning_effort,
            self.config,
            request.model,
            max_output_tokens=request.max_output_tokens,
        )
        if thinking_directive is not None:
            thinking_enabled = True
            if thinking_directive.kind == "claude_adaptive":
                payload["thinking"] = {"type": "adaptive"}
                payload["output_config"] = {"effort": thinking_directive.effort}
            elif thinking_directive.kind == "claude_budget":
                payload["thinking"] = {
                    "type": "enabled",
                    "budget_tokens": thinking_directive.budget_tokens,
                }
            else:
                # 未知 kind：未注入任何思考参数，温度不下掉
                thinking_enabled = False
            if thinking_enabled and request.temperature is not None and request.temperature != 1.0:
                payload.pop("temperature", None)
                log_once(
                    logging.INFO,
                    ("claude-temp-drop", self.config.id, request.model),
                    "provider %s 模型 %s 思考开启：temperature=%s 不下发（上游只接受默认温度）",
                    self.config.id, request.model, request.temperature,
                )
        if self.config.extra_body:
            payload.update(self.config.extra_body)
        tools = serialize_claude_tools(
            request.tools if request.allow_tool_calls else (), self.config, request.builtin_search,
        )
        if tools:
            payload["tools"] = tools
        return url, headers, self._project_body(request, payload)

    @staticmethod
    def _parse_response(
        data: dict[str, Any],
        fallback_model: str,
        *,
        raw_tool_inputs: dict[int, str] | None = None,
    ) -> LLMResponse:
        content = data.get("content", [])
        text_parts: list[str] = []
        tool_calls: list[LLMToolCall] = []
        thinking_blocks: list[dict[str, Any]] = []
        native_blocks: list[dict[str, Any]] = []
        continuation_candidates: list[dict[str, Any]] = []
        seen_server_search = False
        continuation_valid = True
        server_tool_use_ids: set[str] = set()
        seen_server_result_ids: set[str] = set()
        client_tool_use_ids: set[str] = set()

        used_tool_ids: set[str] = set()
        if isinstance(content, list):
            for raw_item in content:
                if not isinstance(raw_item, dict):
                    continue
                raw_type = raw_item.get("type")
                if raw_type in ("tool_use", "server_tool_use"):
                    cand = raw_item.get("id")
                    text_id = cand if _is_exact_id(cand) else str(cand or "").strip()
                    if text_id:
                        used_tool_ids.add(text_id)
                elif raw_type == "web_search_tool_result":
                    cand = raw_item.get("tool_use_id")
                    if _is_exact_id(cand):
                        used_tool_ids.add(cand)

        for index, item in enumerate(content if isinstance(content, list) else [], 1):
            if not isinstance(item, dict):
                continuation_valid = False
                continue
            t = item.get("type")
            if t == "thinking":
                block = {
                    "type": "thinking",
                    "thinking": str(item.get("thinking") or ""),
                    "signature": str(item.get("signature") or ""),
                }
                thinking_blocks.append(block)
                native_blocks.append(dict(block))
                continuation_candidates.append(dict(block))
            elif t == "redacted_thinking":
                block = {"type": "redacted_thinking", "data": str(item.get("data") or "")}
                thinking_blocks.append(block)
                native_blocks.append(dict(block))
                continuation_candidates.append(dict(block))
            elif t == "text":
                text_value = str(item.get("text") or "")
                text_parts.append(text_value)
                native_blocks.append({"type": "text", "text": text_value})
                cont_text: dict[str, Any] = {"type": "text", "text": text_value}
                if "citations" in item and item["citations"] is not None:
                    if _valid_claude_citations(item["citations"]):
                        if item["citations"]:
                            cont_text["citations"] = deepcopy(item["citations"])
                    else:
                        continuation_valid = False
                continuation_candidates.append(cont_text)
            elif t == "tool_use":
                raw_id = item.get("id")
                if _is_exact_id(raw_id):
                    call_id = raw_id
                else:
                    call_id = str(raw_id or "").strip()
                    if not call_id:
                        counter = index
                        call_id = f"tool_{counter}"
                        while call_id in used_tool_ids:
                            counter += 1
                            call_id = f"tool_{counter}"
                        used_tool_ids.add(call_id)
                call_name = str(item.get("name") or "").strip()
                raw_input = item.get("input", {})
                raw_args = raw_tool_inputs.get(index - 1) if raw_tool_inputs else None
                tool_calls.append(
                    LLMToolCall(
                        id=call_id,
                        name=call_name,
                        arguments_json=_json_string(raw_args if raw_args else raw_input),
                    )
                )
                tool_input = deepcopy(raw_input) if isinstance(raw_input, dict) else {}
                tool_block = {
                    "type": "tool_use",
                    "id": call_id,
                    "name": call_name,
                    "input": tool_input,
                }
                native_blocks.append(tool_block)
                if (
                    not _is_exact_id(raw_id)
                    or not call_name
                    or not isinstance(raw_input, dict)
                    or call_id in client_tool_use_ids
                    or call_id in server_tool_use_ids
                    or call_id in seen_server_result_ids
                ):
                    continuation_valid = False
                else:
                    client_tool_use_ids.add(call_id)
                    continuation_candidates.append(deepcopy(tool_block))
            elif t == "server_tool_use":
                stu_id = item.get("id")
                stu_name = item.get("name")
                raw_input = item.get("input")
                if (
                    stu_name == CLAUDE_WEB_SEARCH_TOOL_NAME
                    and _is_exact_id(stu_id)
                    and stu_id not in server_tool_use_ids
                    and stu_id not in seen_server_result_ids
                    and stu_id not in client_tool_use_ids
                    and isinstance(raw_input, dict)
                ):
                    seen_server_search = True
                    server_tool_use_ids.add(stu_id)
                    cont_block = deepcopy(item)
                    cont_block.pop("cache_control", None)
                    continuation_candidates.append(cont_block)
                else:
                    continuation_valid = False
            elif t == "web_search_tool_result":
                seen_server_search = True
                result_id = item.get("tool_use_id")
                result_content = item.get("content")
                if (
                    _is_exact_id(result_id)
                    and result_id not in seen_server_result_ids
                    and result_id not in client_tool_use_ids
                    and _valid_claude_web_search_result_content(result_content)
                ):
                    seen_server_result_ids.add(result_id)
                    cont_block = deepcopy(item)
                    cont_block.pop("cache_control", None)
                    continuation_candidates.append(cont_block)
                else:
                    continuation_valid = False
            else:
                continuation_valid = False

        continuation_blocks: list[dict[str, Any]] | None = None
        if seen_server_search and continuation_valid and continuation_candidates:
            continuation_blocks = continuation_candidates

        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        return LLMResponse(
            text="".join(text_parts).strip(),
            model=str(data.get("model") or fallback_model),
            tool_calls=tool_calls,
            finish_reason=str(data.get("stop_reason") or "").strip() or None,
            input_tokens=usage.get("input_tokens"),
            output_tokens=usage.get("output_tokens"),
            cache_creation_tokens=_cache_creation_tokens(usage),
            cache_read_tokens=usage.get("cache_read_input_tokens"),
            thinking_blocks=thinking_blocks,
            native_blocks=native_blocks or None,
            continuation_blocks=continuation_blocks,
            web_search=extract_claude_web_search_report(content, usage),
        )

    @staticmethod
    def _assemble_stream_response(chunks: list[dict[str, Any]], fallback_model: str) -> LLMResponse:
        combined, raw_tool_inputs = ClaudeProviderClient._combine_stream_with_raw_inputs(
            chunks, fallback_model
        )
        return ClaudeProviderClient._parse_response(
            combined, fallback_model, raw_tool_inputs=raw_tool_inputs
        )

    @staticmethod
    def _combine_stream_trace(
        chunks: list[dict[str, Any]],
        fallback_model: str,
    ) -> dict[str, Any]:
        combined, _ = ClaudeProviderClient._combine_stream_with_raw_inputs(
            chunks, fallback_model
        )
        return combined

    @staticmethod
    def _combine_stream_with_raw_inputs(
        chunks: list[dict[str, Any]],
        fallback_model: str,
    ) -> tuple[dict[str, Any], dict[int, str]]:
        message: dict[str, Any] = {
            "type": "message",
            "role": "assistant",
            "model": fallback_model,
            "content": [],
            "stop_reason": None,
            "stop_sequence": None,
            "usage": {},
        }
        blocks: dict[int, dict[str, Any]] = {}
        tool_json: dict[int, str] = {}
        current_index = -1

        for chunk in chunks:
            event = chunk.get("_sse_event", "")
            if event == "message_start":
                started = chunk.get("message") or {}
                if isinstance(started, dict):
                    for key, value in started.items():
                        if key not in {"content", "usage"} and value is not None:
                            message[key] = value
                    if isinstance(started.get("usage"), dict):
                        for uk, uv in started["usage"].items():
                            if uv is not None or uk not in message["usage"]:
                                message["usage"][uk] = uv
            elif event == "content_block_start":
                raw_idx = chunk.get("index")
                index = int(raw_idx) if raw_idx is not None else (current_index + 1)
                current_index = index
                block = chunk.get("content_block") or {}
                if isinstance(block, dict):
                    blocks[index] = deepcopy(block)
                    if block.get("type") in {"tool_use", "server_tool_use"}:
                        tool_json[index] = ""
            elif event == "content_block_delta":
                raw_idx = chunk.get("index")
                index = int(raw_idx) if raw_idx is not None else max(current_index, 0)
                delta = chunk.get("delta") or {}
                block = blocks.setdefault(index, {})
                if not isinstance(delta, dict):
                    continue
                delta_type = delta.get("type")
                if delta_type == "text_delta":
                    block["type"] = "text"
                    block["text"] = str(block.get("text", "")) + str(delta.get("text", ""))
                elif delta_type == "thinking_delta":
                    block["type"] = "thinking"
                    block["thinking"] = (
                        str(block.get("thinking", "")) + str(delta.get("thinking", ""))
                    )
                elif delta_type == "signature_delta":
                    block["signature"] = (
                        str(block.get("signature", ""))
                        + str(delta.get("signature", ""))
                    )
                elif delta_type == "input_json_delta":
                    tool_json[index] = tool_json.get(index, "") + str(delta.get("partial_json", ""))
                elif delta_type == "citations_delta":
                    citation = delta.get("citation")
                    if isinstance(citation, dict):
                        citations = block.setdefault("citations", [])
                        if isinstance(citations, list):
                            citations.append(deepcopy(citation))
            elif event == "message_delta":
                delta = chunk.get("delta") or {}
                if isinstance(delta, dict):
                    for dk, dv in delta.items():
                        if dv is not None or dk not in message:
                            message[dk] = dv
                if isinstance(chunk.get("usage"), dict):
                    for uk, uv in chunk["usage"].items():
                        if uv is not None or uk not in message["usage"]:
                            message["usage"][uk] = uv

        for index, raw_json in tool_json.items():
            if not raw_json:
                if "input" not in blocks[index]:
                    blocks[index]["input"] = {}
                continue
            try:
                blocks[index]["input"] = json.loads(raw_json)
            except json.JSONDecodeError:
                blocks[index]["input"] = raw_json
        ordered_indices = sorted(blocks.items())
        raw_tool_inputs: dict[int, str] = {}
        for pos, (index, _) in enumerate(ordered_indices):
            raw_json = tool_json.get(index, "")
            if raw_json:
                raw_tool_inputs[pos] = raw_json
        message["content"] = [block for _, block in ordered_indices]
        return message, raw_tool_inputs

    async def _complete_non_stream(self, request: LLMRequest) -> LLMResponse:
        url, headers, payload = await self._build_request_parts(request)
        data, final_url = await self._post_json_candidate(url, headers, payload)
        response = self._parse_response(data, request.model)
        response.owner = build_response_owner(self.config, final_url, request.model)
        return response

    async def _complete_stream(self, request: LLMRequest) -> LLMResponse:
        url, headers, payload = await self._build_request_parts(request)
        payload["stream"] = True
        chunks, final_url = await self._post_stream_sse_candidate(url, headers, payload)
        response = self._assemble_stream_response(chunks, request.model)
        response.owner = build_response_owner(self.config, final_url, request.model)
        return response
