"""Google Gemini generateContent API provider client."""
from __future__ import annotations

from copy import deepcopy
import asyncio
import json
import logging
import time
from typing import Any
from urllib import parse

from quickquip.llm.loop_budget import LoopBudgetExceeded
from quickquip.llm.tools import LLMConversationMessage, LLMToolCall
from quickquip.llm.provider.owner import build_response_owner
from quickquip.llm.thinking import resolve_thinking
from quickquip.llm.provider.base import (
    BaseProviderClient,
    LLMGeneratedImage,
    LLMImageInput,
    LLMProviderError,
    LLMRequest,
    LLMResponse,
    LLMWebSearchReport,
    LLMWebSearchSource,
    _json_string,
    sanitize_gemini_schema,
)
from quickquip.llm.provider.gemini_compat import (
    downgrade_thought_signatures,
    is_empty_text_part,
    is_thought_signature_rejection,
    sanitize_model_parts,
)
from quickquip.llm.provider.gemini_recovery import (
    empty_response_recovery_payload,
    merge_recovery_response,
    sum_recovery_usage,
)
from quickquip.llm.sanitize import sanitize_error_message
from quickquip.llm.usage import _schedule_usage_record
from quickquip.llm.client_fingerprints.assembly import selected_profile
from quickquip.llm.client_fingerprints.gemini_policy import (
    GeminiBodyPolicy, validate_gemini_overrides,
)

logger = logging.getLogger(__name__)


def _inline_image_payload(part: dict[str, Any]) -> tuple[str, str] | None:
    """响应 part 的内联图片载荷（REST 驼峰 / 宽容蛇形两种键）。

    仅提取 ``image/*`` 媒体类型：其余 inlineData（如音频）保留在原生
    parts 中，不被误剥除误外发。
    """
    for key in ("inlineData", "inline_data"):
        payload = part.get(key)
        if isinstance(payload, dict):
            data = payload.get("data")
            if isinstance(data, str) and data.strip():
                media_type = str(
                    payload.get("mimeType") or payload.get("mime_type") or ""
                )
                if not media_type.startswith("image/"):
                    return None
                return data, media_type or "image/png"
    return None


def _extract_inline_images(
    parts: list[Any],
) -> tuple[list[LLMGeneratedImage], list[dict[str, Any]]]:
    """图片输出 parts（image 系模型的 inlineData）提取为归一附件并从
    parts 剥除：不进 native_blocks/thinking_blocks 的原生回放（base64
    回放是纯成本无收益），解码失败按无图跳过（from_base64 共享策略）。
    非图片 parts 原样保留（含非图片 inlineData）。"""
    images: list[LLMGeneratedImage] = []
    remaining: list[dict[str, Any]] = []
    for item in parts:
        if isinstance(item, dict):
            inline = _inline_image_payload(item)
            if inline is not None:
                data_b64, media_type = inline
                image = LLMGeneratedImage.from_base64(
                    data_b64, media_type=media_type, source="gemini.inline_data"
                )
                if image is not None:
                    images.append(image)
                continue
        remaining.append(item)
    return images, remaining


def _merge_extra_body(payload: dict[str, Any], extra_body: dict[str, Any]) -> None:
    """Merge extra_body overrides into payload without mutating extra_body.

    When the request auto-injected ``toolConfig`` (for mixed client tools and
    ``google_search``), a dict-valued ``toolConfig`` / ``tool_config`` override
    merges into ``payload["toolConfig"]`` instead of shallow-replacing it.
    """
    for key, value in extra_body.items():
        if (
            key in ("toolConfig", "tool_config")
            and isinstance(value, dict)
            and isinstance(payload.get("toolConfig"), dict)
        ):
            merged = deepcopy(payload["toolConfig"])
            user_tool_config = deepcopy(value)
            if (
                "include_server_side_tool_invocations" in user_tool_config
                and "includeServerSideToolInvocations" not in user_tool_config
            ):
                merged.pop("includeServerSideToolInvocations", None)
            merged.update(user_tool_config)
            payload["toolConfig"] = merged
            continue
        payload[key] = deepcopy(value)


def serialize_gemini_tools(specs, policy, builtin_search):
    tools = []
    if specs:
        schema_field = (policy.tool_schema_field if isinstance(policy, GeminiBodyPolicy)
                        else "parameters")
        schema = deepcopy if schema_field == "parametersJsonSchema" else sanitize_gemini_schema
        tools.append({"functionDeclarations": [
            {"name": spec.name, "description": spec.description,
             schema_field: schema(spec.input_schema)}
            for spec in specs
        ]})
    if builtin_search:
        tools.append({"google_search": {}})
    return tools


class GeminiProviderClient(BaseProviderClient):
    def _serialize_user_parts(
        self, message: LLMConversationMessage, image_inputs: list[LLMImageInput]
    ) -> list[dict[str, Any]]:
        parts: list[dict[str, Any]] = [
            *[
                {
                    "inline_data": {
                        "mime_type": item.media_type,
                        "data": item.data_base64,
                    }
                }
                for item in image_inputs
            ]
        ]
        if message.content:
            parts.append({"text": message.content})
        return parts or [{"text": " "}]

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
                    "parts": self._serialize_function_response_parts(
                        [item for item, _ in pending_tool_results]
                    ),
                }
            )
            # Gemini requires the complete functionResponse batch to stay in one
            # Content. Ordinary multimodal parts follow as separate user turns.
            for _, image_inputs in pending_tool_results:
                image_parts = self._serialize_tool_result_image_parts(image_inputs)
                if image_parts:
                    serialized.append({"role": "user", "parts": image_parts})
            pending_tool_results = []

        for message, image_inputs in zip(messages, prepared_images, strict=True):
            if message.role == "tool":
                pending_tool_results.append((message, image_inputs))
                continue

            await _flush_tool_results()
            if message.role == "assistant":
                if message.native_content is not None:
                    # 原生路径（§7.2）：历史记录的原样 parts 深拷贝回放，
                    # 保留 functionCall 与 thoughtSignature 的原始位置，
                    # 同时过滤空文本 part 并为缺签名的 functionCall 补齐哨兵签名。
                    parts = sanitize_model_parts(list(message.native_content))
                    serialized.append({"role": "model", "parts": parts or [{"text": " "}]})
                    continue
                parts = self._replay_parts(message.thinking_blocks)
                if not parts:
                    if message.content:
                        parts.append({"text": message.content})
                    for call in message.tool_calls:
                        try:
                            args = json.loads(call.arguments_json or "{}")
                        except json.JSONDecodeError:
                            args = {}
                        parts.append({
                            "functionCall": {
                                "id": call.id,
                                "name": call.name,
                                "args": args,
                            }
                        })
                sanitized = sanitize_model_parts(parts)
                serialized.append({"role": "model", "parts": sanitized or [{"text": " "}]})
                continue

            serialized.append(
                {
                    "role": "user",
                    "parts": self._serialize_user_parts(message, image_inputs),
                }
            )

        await _flush_tool_results()
        return serialized

    @staticmethod
    def _replay_parts(thinking_blocks: list[Any]) -> list[dict[str, Any]]:
        parts: list[dict[str, Any]] = []
        for block in thinking_blocks:
            if not isinstance(block, dict) or block.get("type") != "gemini_part":
                continue
            part = block.get("part")
            if isinstance(part, dict):
                parts.append(deepcopy(part))
        return parts

    @staticmethod
    def _serialize_function_response_parts(
        tool_results: list[LLMConversationMessage],
    ) -> list[dict[str, Any]]:
        parts: list[dict[str, Any]] = []
        for item in tool_results:
            function_response: dict[str, Any] = {
                "name": item.tool_name,
                "response": {
                    "content": item.content,
                    "is_error": item.is_tool_error,
                },
            }
            if item.tool_call_id:
                function_response["id"] = item.tool_call_id
            parts.append({"functionResponse": function_response})
        return parts

    def _serialize_tool_result_image_parts(
        self,
        image_inputs: list[LLMImageInput],
    ) -> list[dict[str, Any]]:
        parts: list[dict[str, Any]] = []
        for image in image_inputs:
            if image.source_url and image.source_url.startswith("sticker:"):
                parts.append({"text": f"[工具图片：{image.source_url}]"})
            parts.append(
                {
                    "inline_data": {
                        "mime_type": image.media_type,
                        "data": image.data_base64,
                    }
                }
            )
        return parts

    async def _build_request_parts(
        self, request: LLMRequest, *, stream: bool = False
    ) -> tuple[str, dict[str, str], dict[str, Any]]:
        api_key = self._get_api_key()
        fingerprint = selected_profile(self.config).for_protocol("gemini")
        policy = fingerprint.body
        if isinstance(policy, GeminiBodyPolicy):
            validate_gemini_overrides(self.config.extra_body)
        action = "streamGenerateContent" if stream else "generateContent"
        url = self.config.base_url.rstrip("/") + f"/models/{request.model}:{action}"
        headers = {"content-type": "application/json"}
        if self.config.auth_method == "bearer":
            headers["authorization"] = f"Bearer {api_key}"
        elif fingerprint.api_key_transport == "header":
            headers["x-goog-api-key"] = api_key
        else:
            # Preserve the existing Gemini-compatible relay contract. Gateway
            # deployments should select bearer auth so credentials stay out of
            # URLs and Nginx access logs.
            url += f"?key={parse.quote(api_key)}"
        if stream:
            url += "&alt=sse" if "?" in url else "?alt=sse"
        payload: dict[str, Any] = {
            "systemInstruction": {"parts": [{"text": request.system_prompt}]},
            "contents": await self._serialize_messages(
                request.messages,
                animated_collage_enabled=request.animated_media_collage_enabled,
            ),
            "generationConfig": {
                "maxOutputTokens": request.max_output_tokens,
            },
        }
        if request.temperature is not None:
            payload["generationConfig"]["temperature"] = request.temperature
        if request.thinking_budget is not None:
            # 已废弃的旧式连续预算（主链路从不赋值）：显式设置优先于档位映射。
            payload["generationConfig"]["thinkingConfig"] = {
                "thinkingBudget": request.thinking_budget,
            }
        else:
            # 思考档位：3.x thinkingLevel / 2.x thinkingBudget 固定值表
            # （thinking 模块；两者不可同传）。
            directive = resolve_thinking(
                request.reasoning_effort or self.config.reasoning_effort,
                self.config,
                request.model,
            )
            if directive is not None and directive.kind == "gemini_level":
                payload["generationConfig"]["thinkingConfig"] = {
                    "thinkingLevel": directive.effort,
                }
            elif directive is not None and directive.kind == "gemini_budget":
                payload["generationConfig"]["thinkingConfig"] = {
                    "thinkingBudget": directive.budget_tokens,
                }
        has_client_tools = bool(request.allow_tool_calls and request.tools)
        tools = serialize_gemini_tools(
            request.tools if request.allow_tool_calls else (), policy, request.builtin_search,
        )
        if tools:
            payload["tools"] = tools
        if has_client_tools and request.builtin_search:
            # Google 原生校验要求 functionDeclarations 与 google_search 混用时
            # 显式开启 toolConfig.includeServerSideToolInvocations。
            payload["toolConfig"] = {
                "includeServerSideToolInvocations": True,
            }
        headers = self._assemble_headers(request, headers)
        if self.config.extra_body:
            _merge_extra_body(payload, self.config.extra_body)
        return url, headers, self._project_body(request, payload)

    @staticmethod
    def _parse_candidate(candidate: dict[str, Any], fallback_model: str) -> LLMResponse:
        content = candidate.get("content", {}) if isinstance(candidate, dict) else {}
        parts = content.get("parts", []) if isinstance(content, dict) else []
        # 图片输出 parts 提取见 _extract_inline_images；剥除后 functionCall
        # 缺省 id 按剩余 parts 连续重编号。
        generated_images, kept_parts = _extract_inline_images(
            parts if isinstance(parts, list) else []
        )
        used_ids: set[str] = set()
        for item in kept_parts:
            if isinstance(item, dict):
                fc = item.get("functionCall")
                if isinstance(fc, dict):
                    explicit_id = str(fc.get("id", "")).strip()
                    if explicit_id:
                        used_ids.add(explicit_id)
        normalized_parts: list[dict[str, Any]] = []
        for index, item in enumerate(kept_parts, 1):
            if not isinstance(item, dict):
                continue
            normalized = GeminiProviderClient._normalize_part(item, index, used_ids=used_ids)
            fc = normalized.get("functionCall")
            if isinstance(fc, dict):
                fc_id = str(fc.get("id", "")).strip()
                if fc_id:
                    used_ids.add(fc_id)
            normalized_parts.append(normalized)
        text_parts: list[str] = []
        tool_calls: list[LLMToolCall] = []
        replay_required = any(
            item.get("thought") is True
            or isinstance(item.get("thoughtSignature"), str)
            or isinstance(item.get("toolCall"), dict)
            or isinstance(item.get("toolResponse"), dict)
            for item in normalized_parts
        )
        thinking_blocks: list[dict[str, Any]] = []
        for item in normalized_parts:
            if item.get("thought") is True:
                pass
            elif "text" in item:
                text_parts.append(str(item.get("text", "")))
            if "functionCall" in item:
                function_call = item.get("functionCall", {})
                call_id = str(function_call.get("id", "")).strip()
                tool_calls.append(
                    LLMToolCall(
                        id=call_id,
                        name=str(function_call.get("name", "")).strip(),
                        arguments_json=_json_string(function_call.get("args", {})),
                    )
                )
                if replay_required:
                    thinking_blocks.append({
                        "type": "gemini_part",
                        "part": deepcopy(item),
                    })
                continue
            if replay_required:
                thinking_blocks.append({"type": "gemini_part", "part": deepcopy(item)})
        grounding = candidate.get("groundingMetadata")
        web_search = (
            GeminiProviderClient._parse_grounding_metadata(grounding)
            if isinstance(grounding, dict)
            else None
        )
        return LLMResponse(
            text="".join(text_parts).strip(),
            model=fallback_model,
            tool_calls=tool_calls,
            finish_reason=str(candidate.get("finishReason", "")).strip() or None,
            thinking_blocks=thinking_blocks,
            native_blocks=[deepcopy(part) for part in normalized_parts] or None,
            web_search=web_search,
            generated_images=generated_images,
        )

    @staticmethod
    def _parse_grounding_metadata(grounding: dict[str, Any]) -> LLMWebSearchReport | None:
        queries = [
            str(item).strip()
            for item in grounding.get("webSearchQueries") or []
            if str(item).strip()
        ]
        sources: list[LLMWebSearchSource] = []
        seen_urls: set[str] = set()
        for chunk in grounding.get("groundingChunks") or []:
            if not isinstance(chunk, dict):
                continue
            web = chunk.get("web")
            if not isinstance(web, dict):
                continue
            url = str(web.get("uri") or "").strip()
            if not url or url in seen_urls:
                continue
            seen_urls.add(url)
            # title 缺失时保持空串：grounding 链接是 provider 侧重定向长链，
            # 回填为 title 会在展示层变成「长链 — 域名」，由渲染层回退为仅域名。
            sources.append(
                LLMWebSearchSource(
                    title=str(web.get("title") or "").strip(),
                    url=url,
                )
            )
        if not queries and not sources:
            return None
        return LLMWebSearchReport(queries=queries, sources=sources,
                                  raw_metadata=deepcopy(grounding))

    @staticmethod
    def _normalize_part(
        part: dict[str, Any],
        index: int,
        *,
        used_ids: set[str] | None = None,
    ) -> dict[str, Any]:
        normalized = deepcopy(part)
        function_call = normalized.get("functionCall")
        if isinstance(function_call, dict) and not str(function_call.get("id", "")).strip():
            counter = index
            candidate_id = f"gemini_tool_{counter}"
            while used_ids is not None and candidate_id in used_ids:
                counter += 1
                candidate_id = f"gemini_tool_{counter}"
            function_call["id"] = candidate_id
        return normalized

    @staticmethod
    def _assemble_stream_response(chunks: list[dict[str, Any]], fallback_model: str) -> LLMResponse:
        combined = GeminiProviderClient._combine_stream_trace(chunks, fallback_model)
        return GeminiProviderClient._parse_response(combined, fallback_model)

    @staticmethod
    def _parse_response(combined: dict[str, Any], fallback_model: str) -> LLMResponse:
        candidates = combined.get("candidates", [])
        candidate = candidates[0] if isinstance(candidates, list) and candidates else {}
        response = GeminiProviderClient._parse_candidate(candidate, fallback_model)
        GeminiProviderClient._apply_usage(response, combined.get("usageMetadata"))
        return response

    @staticmethod
    def _apply_usage(response: LLMResponse, usage: Any) -> None:
        if isinstance(usage, dict):
            response.input_tokens = usage.get("promptTokenCount")
            response.output_tokens = usage.get("candidatesTokenCount")
            response.cache_read_tokens = usage.get("cachedContentTokenCount")
            response.thinking_tokens = usage.get("thoughtsTokenCount")

    @staticmethod
    def _combine_stream_trace(
        chunks: list[dict[str, Any]],
        fallback_model: str,
    ) -> dict[str, Any]:
        combined: dict[str, Any] = {"candidates": []}
        candidates: dict[int, dict[str, Any]] = {}

        for chunk in chunks:
            for key, value in chunk.items():
                if key not in {"candidates", "usageMetadata", "_sse_event"}:
                    combined[key] = value
            if isinstance(chunk.get("usageMetadata"), dict):
                combined["usageMetadata"] = chunk["usageMetadata"]
            for raw_candidate in chunk.get("candidates") or []:
                if not isinstance(raw_candidate, dict):
                    continue
                index = int(raw_candidate.get("index", 0) or 0)
                candidate = candidates.setdefault(
                    index,
                    {"index": index, "content": {"role": "model", "parts": []}},
                )
                for key, value in raw_candidate.items():
                    if key not in {"content", "index"}:
                        candidate[key] = value
                content = raw_candidate.get("content") or {}
                if not isinstance(content, dict):
                    continue
                if content.get("role"):
                    candidate["content"]["role"] = content["role"]
                for part_index, raw_part in enumerate(content.get("parts") or []):
                    if not isinstance(raw_part, dict) or is_empty_text_part(raw_part):
                        continue
                    parts = candidate["content"]["parts"]
                    if "text" in raw_part:
                        thought = bool(raw_part.get("thought"))
                        if (
                            part_index == 0
                            and parts
                            and "text" in parts[-1]
                            and not parts[-1].get("thoughtSignature")
                            and not raw_part.get("thoughtSignature")
                            and bool(parts[-1].get("thought")) == thought
                        ):
                            parts[-1]["text"] = (
                                str(parts[-1]["text"]) + str(raw_part.get("text", ""))
                            )
                            for key, value in raw_part.items():
                                if key != "text":
                                    parts[-1][key] = deepcopy(value)
                        else:
                            parts.append(dict(raw_part))
                    else:
                        parts.append(dict(raw_part))

        combined["candidates"] = [candidate for _, candidate in sorted(candidates.items())]
        if "modelVersion" not in combined:
            combined["modelVersion"] = fallback_model
        return combined

    async def _dispatch_with_signature_fallback(
        self,
        request: LLMRequest,
        url: str,
        headers: dict[str, str],
        payload: dict[str, Any],
        *,
        stream: bool,
    ) -> tuple[Any, str, dict[str, Any]]:
        """Dispatch GenerateContent and downgrade model signatures once on 400 rejection."""
        post = self._post_stream_sse_candidate if stream else self._post_json_candidate
        try:
            result, final_url = await post(url, headers, payload)
            return result, final_url, payload
        except LLMProviderError as exc:
            if self.single_dispatch or not is_thought_signature_rejection(exc):
                raise
            downgraded, changed = downgrade_thought_signatures(payload)
            if not changed:
                raise
            retry_payload = self._project_body(request, downgraded)
            logger.warning(
                "Gemini rejected thought signature (%s); downgraded %d part(s) and retrying once",
                sanitize_error_message(str(exc)),
                changed,
            )
            result, final_url = await post(url, headers, retry_payload)
            return result, final_url, retry_payload

    async def _complete_non_stream(self, request: LLMRequest) -> LLMResponse:
        started = time.monotonic()
        url, headers, payload = await self._build_request_parts(request)
        data, final_url, effective_payload = await self._dispatch_with_signature_fallback(
            request, url, headers, payload, stream=False,
        )
        response = self._parse_response(data, request.model)
        response.owner = build_response_owner(self.config, final_url, request.model)
        return await self._recover_empty_response(
            request, headers, effective_payload, data, response, final_url, started, stream=False,
        )

    async def _complete_stream(self, request: LLMRequest) -> LLMResponse:
        started = time.monotonic()
        url, headers, payload = await self._build_request_parts(request, stream=True)
        chunks, final_url, effective_payload = await self._dispatch_with_signature_fallback(
            request, url, headers, payload, stream=True,
        )
        data = self._combine_stream_trace(chunks, request.model)
        response = self._parse_response(data, request.model)
        response.owner = build_response_owner(self.config, final_url, request.model)
        return await self._recover_empty_response(
            request, headers, effective_payload, data, response, final_url, started, stream=True,
        )

    async def _recover_empty_response(
        self,
        request: LLMRequest,
        headers: dict[str, str],
        payload: dict[str, Any],
        data: dict[str, Any],
        initial: LLMResponse,
        final_url: str,
        started: float,
        *,
        stream: bool,
    ) -> LLMResponse:
        # Probes and diagnostics that request one dispatch must stay single-call.
        if self.single_dispatch or (
            request.allow_empty_text and initial.finish_reason != "MAX_TOKENS"
        ):
            return initial
        recovery_payload = empty_response_recovery_payload(self.config, payload, data, initial)
        if recovery_payload is None:
            return initial
        known_usage = initial
        try:
            # The continuation belongs to the successful endpoint. Bypass URL
            # fallback and outer retries so a failed correction cannot restart
            # the original generation or send its token to another endpoint.
            async with asyncio.timeout(self.config.timeout_seconds):
                if stream:
                    chunks = await self._post_stream_sse(final_url, headers, recovery_payload)
                    usage = next((
                        chunk["usageMetadata"] for chunk in reversed(chunks)
                        if isinstance(chunk.get("usageMetadata"), dict)
                    ), None)
                else:
                    recovered_data = await self._post_json(final_url, headers, recovery_payload)
                    usage = recovered_data.get("usageMetadata")
            # Capture reported usage before candidate/content validation, which
            # can fail even for a completed, billed response (e.g. promptFeedback).
            known_usage = LLMResponse(
                text="", model=initial.model, finish_reason=initial.finish_reason,
                owner=initial.owner,
            )
            self._apply_usage(known_usage, usage)
            sum_recovery_usage(initial, known_usage)
            if stream:
                recovered_data = self._combine_stream_trace(chunks, request.model)
            candidates = recovered_data.get("candidates")
            if (
                not isinstance(candidates, list) or len(candidates) != 1
                or not isinstance(candidates[0], dict)
            ):
                raise LLMProviderError("Gemini 空回复补正响应缺少候选结果。")
            combined = merge_recovery_response(data, recovered_data)
            recovered = self._parse_response(combined, request.model)
            sum_recovery_usage(initial, recovered)
            recovered.owner = initial.owner
            return recovered
        except (asyncio.CancelledError, LoopBudgetExceeded):
            _schedule_usage_record(self, request, known_usage, started, stream, "ok")
            raise
        except Exception as exc:
            # Completed HTTP legs have already incurred their reported usage.
            # A non-retryable protocol error also prevents streaming fallback.
            _schedule_usage_record(self, request, known_usage, started, stream, "ok")
            raise LLMProviderError("Gemini 空回复补正请求失败。") from exc
