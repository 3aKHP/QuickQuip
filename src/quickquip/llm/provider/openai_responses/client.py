"""OpenAI Responses 协议 client：传输钩子与编排。

复用基座 ``BaseProviderClient`` 的 HTTP 传输、fallback 链、退避重试、
trace 与 usage 计量（``_post_json`` / ``_post_stream_sse`` / complete()
模板方法）。序列化、终态解析与流折叠分别委托 request/response/stream
模块；响应折叠与交叉验证完成后才向工具循环返回结果。

历史降级重试（移植 vesicle portable checkpoint 思想）：请求以 400 失败
且携带历史原生 reasoning（密文）时，剥去历史批次 reasoning item 重试
一次——旧轮 reasoning 非协议必需，message/function_call 保留即工具事实
不丢；当前循环批次（最后一条 user 消息之后）一律不动。二次失败如实
上抛。鉴权/限流/5xx 不触发（基座已有对应处置）。

WS 路径与 attempt-commit barrier 不随本协议后端引入（1.16.1 候选专项）。
"""
from __future__ import annotations

import logging
from dataclasses import replace
from typing import Any

from quickquip.llm.config import RESPONSES_PROMPT_PLACEMENTS
from quickquip.llm.responses_capabilities import (
    normalize_responses_instructions_placeholder,
    prompt_override_conflict,
)
from quickquip.llm.provider.base import (
    BaseProviderClient,
    LLMProviderError,
    LLMRequest,
    LLMResponse,
)
from quickquip.llm.provider.owner import build_response_owner
from quickquip.llm.provider.metrics import measure_provider_request
from quickquip.llm.provider.openai_responses.profiles import (
    DEFAULT_PROFILE_ID,
    resolve_profile,
)
from quickquip.llm.provider.openai_responses.request import build_responses_payload
from quickquip.llm.provider.openai_responses.response import parse_responses_body
from quickquip.llm.provider.openai_responses.sse import (
    DecodedResponsesStream,
    decode_responses_sse,
)
from quickquip.llm.provider.openai_responses.stream import fold_stream_events

logger = logging.getLogger(__name__)

# 降级重试中纯 reasoning 历史批次剥空后的占位正文（空 content item 部分
# 端点会拒；与投影侧 _strip_native_thinking 的占位先例同意图）。
_DEGRADED_PLACEHOLDER = "…[历史推理内容已按降级重试省略]…"


def _payload_wire_effort(payload: dict[str, Any]) -> str | None:
    """从最终 payload 取实际 wire 思考档位（密文来源档；含 extra_body 覆盖后形态）。"""
    reasoning = payload.get("reasoning")
    if isinstance(reasoning, dict):
        effort = reasoning.get("effort")
        if isinstance(effort, str) and effort.strip():
            return effort.strip()
    return None


class OpenAIResponsesProviderClient(BaseProviderClient):
    @measure_provider_request
    async def search_web(
        self, payload: dict[str, Any], request: LLMRequest,
    ) -> dict[str, Any]:
        """One bounded auxiliary HTTP attempt, with normal trace and credentials."""
        import asyncio
        from quickquip.llm.responses_capabilities import RESPONSES_STANDALONE_SEARCH

        if (self.config.responses_profile not in RESPONSES_STANDALONE_SEARCH
                or not request.allow_tool_calls
                or not request.builtin_search
                or not any(t.name == "web_run" for t in request.tools)):
            raise LLMProviderError("当前 Profile 未提供独立搜索。")
        headers = {k: v for k, v in self.config.headers.items()
                   if k.lower() not in {"authorization", "content-type"}}
        headers = self._assemble_headers(request, headers)
        headers = {k: v for k, v in headers.items()
                   if k.lower() not in {"authorization", "content-type"}}
        headers.update({"authorization": f"Bearer {self._get_api_key()}",
                        "content-type": "application/json"})
        from quickquip.llm.provider.trace import trace_request_session
        from quickquip.llm.client_fingerprints.trace_context import request_context
        from quickquip.llm.client_fingerprints.assembly import uses_attempt_bindings

        with (trace_request_session(request.session),
              request_context(request, tracing=uses_attempt_bindings(self.config))):
            async with asyncio.timeout(120):
                return await self._post_json(
                    self.config.base_url.rstrip("/") + "/alpha/search", headers, payload,
                )

    def _profile(self):
        return resolve_profile(self.config.responses_profile or DEFAULT_PROFILE_ID)

    async def _build_request_parts(
        self, request: LLMRequest
    ) -> tuple[str, dict[str, str], dict[str, Any]]:
        placement = self.config.responses_system_prompt_placement
        if placement not in RESPONSES_PROMPT_PLACEMENTS:
            raise LLMProviderError("非法 responses_system_prompt_placement")
        if key := prompt_override_conflict(placement, self.config.extra_body):
            raise LLMProviderError(f"developer_input 模式禁止覆盖 extra_body.{key}")
        try:
            instructions_placeholder = normalize_responses_instructions_placeholder(
                self.config.responses_instructions_placeholder,
                protocol=self.config.protocol,
            )
        except ValueError as exc:
            raise LLMProviderError(str(exc)) from exc
        url = self.config.base_url.rstrip("/") + "/responses"
        headers = {
            **self.config.headers,
            "authorization": f"Bearer {self._get_api_key()}",
            "content-type": "application/json",
        }
        prepared_images = await self._prepare_request_images(
            request.messages,
            animated_collage_enabled=request.animated_media_collage_enabled,
        )
        payload = build_responses_payload(
            request,
            self.config,
            stream=False,
            prepared_images=prepared_images,
            instructions_placeholder=instructions_placeholder,
        )
        if self.config.extra_body:
            payload.update(self.config.extra_body)
        headers = self._assemble_headers(request, headers)
        # These protocols retain adapter-owned authentication precedence.
        for key in tuple(headers):
            if key.lower() in ("authorization", "content-type") and key not in (
                "authorization", "content-type",
            ):
                del headers[key]
        headers["authorization"] = f"Bearer {self._get_api_key()}"
        headers["content-type"] = "application/json"
        payload = self._project_body(request, payload)
        tools = payload.get("tools", [])
        items = payload.get("input", [])
        if (not isinstance(tools, list) or not all(
                isinstance(t, dict) and isinstance(t.get("type"), str) for t in tools
            )
                or not isinstance(items, list) or not all(isinstance(i, dict) for i in items)):
            raise LLMProviderError("请求覆盖参数包含畸形 tools 或 input。")
        if not self.config.responses_image_generation and any(
            tool["type"] == "image_generation" for tool in tools
        ):
            raise LLMProviderError("托管生图已关闭，覆盖参数不能声明 image_generation。")
        search_declarations = [t.get("type") for t in tools if t.get("type") in {
            "web_search", "web_search_preview", "web_search_preview_2025_03_11",
        }]
        search_allowed = (request.allow_tool_calls and request.builtin_search
                          and "web_search" in self._profile().hosted_tools)
        if not search_allowed and any(i.get("type") == "web_search_call" for i in items):
            raise LLMProviderError("搜索未启用，覆盖参数不能回放搜索状态。")
        include = payload.get("include", [])
        if not isinstance(include, list) or (
            ("web_search_call.action.sources" in include) != bool(search_allowed)
        ):
            raise LLMProviderError("请求覆盖参数与搜索来源 include 许可不一致。")
        if search_declarations != (["web_search"] if search_allowed else []):
            raise LLMProviderError("请求覆盖参数与原生搜索许可不一致。")
        if not request.allow_tool_calls and payload.get("tools"):
            raise LLMProviderError("本次工具已禁用，请求覆盖参数不能声明工具。")
        from quickquip.llm.responses_capabilities import RESPONSES_STANDALONE_SEARCH
        from quickquip.search.responses_web import TOOL_NAME, namespace_spec

        namespaces = [t for t in tools if t.get("type") == "namespace"]
        expects_web = (
            self.config.responses_profile in RESPONSES_STANDALONE_SEARCH
            and request.allow_tool_calls
            and request.builtin_search
            and any(t.name == TOOL_NAME for t in request.tools)
        )
        if not expects_web and any(i.get("namespace") == "web" for i in items):
            raise LLMProviderError("独立搜索未启用，不能回放原生 namespace 状态。")
        expected_ns = [
            namespace_spec(
                wire_model=str(payload.get("model") or request.model),
                profile_id=self.config.responses_profile,
            )
        ] if expects_web else []
        if namespaces != expected_ns:
            raise LLMProviderError("请求覆盖参数与 namespace 工具许可不一致。")
        return url, headers, payload

    def _parse_response(
        self,
        data: dict[str, Any],
        fallback_model: str,
        *,
        allow_empty_text: bool = False,
    ) -> LLMResponse:
        return parse_responses_body(
            data,
            provider_id=self.config.id,
            fallback_model=fallback_model,
            profile=self._profile(),
            allow_empty_text=allow_empty_text,
        )

    def _decode_sse_text(self, raw: str) -> DecodedResponsesStream:
        return decode_responses_sse(raw)

    def _assemble_stream_response(
        self,
        chunks: list[dict[str, Any]] | DecodedResponsesStream,
        fallback_model: str,
        *,
        allow_empty_text: bool = False,
    ) -> LLMResponse:
        return fold_stream_events(
            chunks,
            provider_id=self.config.id,
            fallback_model=fallback_model,
            profile=self._profile(),
            allow_empty_text=allow_empty_text,
        )

    @staticmethod
    def _combine_stream_trace(
        chunks: list[dict[str, Any]] | DecodedResponsesStream,
        fallback_model: str,
    ) -> dict[str, Any]:
        """流式 trace 的可读重建：有终态直接采用，失败流如实标注失败形态。

        仅服务 trace 展示；真正的语义错误由 ``_assemble_stream_response``
        抛出（此处抛错只会被基座捕获并把 trace 记为重建失败，掩盖真实
        的失败原因）。
        """
        event_list = chunks.events if isinstance(chunks, DecodedResponsesStream) else chunks
        for chunk in reversed(event_list):
            if not isinstance(chunk, dict):
                continue
            chunk_type = chunk.get("type")
            if (
                chunk_type == "response.completed"
                and isinstance(chunk.get("response"), dict)
            ):
                return chunk["response"]
            if chunk_type == "response.failed":
                return {
                    "object": "response",
                    "model": fallback_model,
                    "status": "failed",
                    "error": (chunk.get("response") or {}).get("error")
                    if isinstance(chunk.get("response"), dict)
                    else None,
                }
            if chunk_type in ("response.incomplete", "error"):
                return {
                    "object": "response",
                    "model": fallback_model,
                    "status": str(chunk_type),
                }
        return {
            "object": "response",
            "model": fallback_model,
            "status": "stream_ended_without_terminal",
            "output": [],
        }

    def _validate_search_response(self, response: LLMResponse, request: LLMRequest) -> None:
        has_search = any(item.get("type") == "web_search_call"
                         for item in (response.native_blocks or []))
        if has_search and not (
            request.allow_tool_calls and request.builtin_search
            and "web_search" in self._profile().hosted_tools
        ):
            raise LLMProviderError("Provider 返回了本次未启用的原生搜索调用。")

    async def _complete_non_stream(self, request: LLMRequest) -> LLMResponse:
        url, headers, payload = await self._build_request_parts(request)
        data, final_url = await self._post_json_candidate(url, headers, payload)
        response = self._parse_response(
            data, request.model, allow_empty_text=request.allow_empty_text
        )
        self._validate_search_response(response, request)
        response.owner = build_response_owner(
            self.config, final_url, request.model, effort=_payload_wire_effort(payload)
        )
        return response

    async def _complete_stream(self, request: LLMRequest) -> LLMResponse:
        url, headers, payload = await self._build_request_parts(request)
        payload["stream"] = True
        chunks, final_url = await self._post_stream_sse_candidate(url, headers, payload)
        response = self._assemble_stream_response(
            chunks, request.model, allow_empty_text=request.allow_empty_text
        )
        self._validate_search_response(response, request)
        response.owner = build_response_owner(
            self.config, final_url, request.model, effort=_payload_wire_effort(payload)
        )
        return response

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """降级重试门（历史密文可剥时才有资格）。

        计量口径（有意为之，测试钉住）：首次失败的 complete() 与降级重试
        各落一行 usage（error + ok）——两者对应两次真实 HTTP 交互与两条
        trace，与"每次 complete() 计一次"的基座契约一致；基座退避吸收的
        失败不产生额外行，本覆写不属于该轨道。
        """
        try:
            return await super().complete(request)
        except LLMProviderError as exc:
            # 只响应上游 HTTP 层的 400 拒绝：协议层归一出的同码错误
            # （failed/cancelled 终态、流致命码）重试必然徒劳，只会加倍
            # 成本与延迟；transport/429/5xx 由基座处置，鉴权类不属此门。
            if exc.transport or exc.status_code != 400 or not exc.http_reject:
                raise
            degraded = self._portable_history_request(request)
            if degraded is None:
                raise
            logger.warning(
                "%s responses request rejected with 400; retrying once without "
                "history reasoning items",
                self.config.id,
            )
            return await super().complete(degraded)

    def _portable_history_request(self, request: LLMRequest) -> LLMRequest | None:
        """剥历史原生 reasoning 的可重试请求；无历史密文可剥时返回 None。

        边界：最后一条 user 消息之后的 assistant/tool 消息属当前工具循环
        （协议要求原样回传，不动）；之前的 native 批次是已关闭 Loop 的
        历史，reasoning item 非必需，剥除后 message/function_call 照旧。
        """
        last_user = max(
            (index for index, m in enumerate(request.messages) if m.role == "user"),
            default=-1,
        )
        stripped_messages = []
        stripped_items = 0
        for index, message in enumerate(request.messages):
            blocks = message.native_content
            if index >= last_user or blocks is None:
                stripped_messages.append(message)
                continue
            kept = [
                block for block in blocks
                if not (isinstance(block, dict) and block.get("type") == "reasoning")
            ]
            stripped_items += len(blocks) - len(kept)
            # 纯 reasoning 批次剥空后退通用表达：空正文 item 部分端点会拒，
            # 补占位与投影侧剥 thinking 的先例一致。
            if not kept and not message.content:
                stripped_messages.append(
                    replace(message, native_content=None, content=_DEGRADED_PLACEHOLDER)
                )
            else:
                stripped_messages.append(replace(message, native_content=kept or None))
        if not stripped_items:
            return None
        return replace(request, messages=stripped_messages)
