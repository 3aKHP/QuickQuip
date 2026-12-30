"""Tool result post-processing pipeline for the tool-call loop.

Owns every enforcement/degradation concern applied around a tool execution:
sensitive-word scans (arguments before execution, result content and image
descriptions after), the per-request tool image budget, and non-vision model
image preprocessing fallback. The loop itself only sequences calls; all
mutable state here (remaining image budget) has this single owner.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from dataclasses import replace
from typing import Any

from quickquip.common.sensitive_filter import (
    ScanResult,
    SensitiveFilter,
    get_filter as _get_sensitive_filter,
    log_hits as _log_sensitive_hits,
)
from quickquip.llm.provider import LLMRequest
from quickquip.llm.tools import LLMToolResult

# Threshold above which a scrubbed tool result is judged too noisy to keep
# even with placeholders, and gets replaced wholesale. Picked empirically:
# >5 distinct block hits in one tool result almost always means a search
# returned a hot-topic page rather than scattered incidental matches, and
# scrubbing those gives a Swiss-cheese result the model can't reason over.
_TOOL_RESULT_SCRUB_HIT_LIMIT = 5
# Below this content length, even a single block hit makes the remaining
# fragment too thin to be useful — replace wholesale instead.
_TOOL_RESULT_MIN_USABLE_LEN = 200
_TOOL_RESULT_BLOCK_REPLACEMENT = (
    "工具返回内容包含违规内容，已整体丢弃。请尝试其他查询、来源或换个表述。"
)
_TOOL_ARGS_BLOCK_REPLACEMENT = (
    "工具调用参数包含违规内容，已拒绝执行。请用其他表述重新尝试。"
)
_TOOL_IMAGE_PREPROCESSING_UNAVAILABLE = (
    "工具返回了图片，但当前模型无法直接读取图片，且前置图片识别服务不可用；已省略图片。"
)
_TOOL_IMAGE_PREPROCESSING_FAILED = "工具图片转述失败，已省略图片。"


def _result_strings(value: object) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from _result_strings(key)
            yield from _result_strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _result_strings(item)


def _scrub_result_strings(value: Any, sensitive: SensitiveFilter) -> Any:
    if isinstance(value, str):
        return sensitive.scrub(value)
    if isinstance(value, list):
        return [_scrub_result_strings(item, sensitive) for item in value]
    if isinstance(value, tuple):
        return tuple(_scrub_result_strings(item, sensitive) for item in value)
    if isinstance(value, dict):
        scrubbed = {}
        for key, item in value.items():
            clean_key = _scrub_result_strings(key, sensitive)
            if clean_key != key:
                # Keep both values if redaction makes two distinct keys identical.
                suffix = 2
                candidate = clean_key
                while candidate in value or candidate in scrubbed:
                    candidate = f"{clean_key} ({suffix})"
                    suffix += 1
                clean_key = candidate
            scrubbed[clean_key] = _scrub_result_strings(item, sensitive)
        return scrubbed
    return value


def _decode_result_content(content: str) -> tuple[str | dict | list, list[Any]]:
    if not content.lstrip().startswith(("{", "[", '"')):
        return content, []

    overwritten: list[Any] = []

    def collect_object(pairs: list[tuple[str, Any]]) -> dict:
        result = {}
        for key, value in pairs:
            if key in result:
                # The model could still read overwritten values in the original JSON text.
                overwritten.append(result[key])
            result[key] = value
        return result

    try:
        return json.loads(content, object_pairs_hook=collect_object), overwritten
    except (ValueError, RecursionError):
        return content, []


def _append_tool_notice(result: LLMToolResult, notice: str) -> LLMToolResult:
    content = "\n".join(part for part in (result.content, notice) if part)
    return LLMToolResult(
        call_id=result.call_id,
        name=result.name,
        content=content,
        search_metadata=result.search_metadata,
        images=list(result.images),
        is_error=result.is_error,
    )


def _request_image_budget(request: LLMRequest) -> int:
    existing_images = sum(
        len(message.image_urls) + len(message.inline_images)
        for message in request.messages
        if message.role == "user"
    )
    return max(0, 5 - existing_images)


class ToolResultPipeline:
    """Per-run post-processing pipeline for tool results.

    The sensitive filter is re-fetched at each round boundary
    (`begin_round`) so a filter reload between rounds takes effect at the
    same point as before this extraction.
    """

    def __init__(
        self, *, provider, request: LLMRequest, context, image_preprocessor=None,
        on_filtered_result: Callable[[LLMToolResult], None] | None = None,
    ):
        self._image_preprocessor = image_preprocessor
        self._on_filtered_result = on_filtered_result
        self._session = request.session
        self._epoch_id = request.epoch_id
        self._non_vision_model = context.model in provider.non_vision_models
        self._scope_key = getattr(context, "chat_scope", None) or str(
            getattr(context, "group_id", "?")
        )
        self._remaining_image_budget = _request_image_budget(request)
        # 内置 inspect_sticker 独立保底槽位：用户消息已满 5 图时仍允许视觉模型检视表情预览
        self._sticker_inspect_reserve = 3
        self._sensitive = None

    def begin_round(self) -> None:
        self._sensitive = _get_sensitive_filter()

    def check_call_arguments(self, call) -> LLMToolResult | None:
        """Pre-execution: scan the LLM-constructed arguments. The model
        can fold a user's borderline phrasing into a search query and
        turn an innocuous question into a payload that would trip the
        next provider request — block before we even call the tool."""
        sensitive = self._sensitive
        if sensitive is None or not sensitive.is_loaded:
            return None
        raw_args = call.arguments_json or ""
        decoded, overwritten = _decode_result_content(raw_args)
        hits = list(sensitive.scan(raw_args).hits)
        if isinstance(decoded, (dict, list)) or (isinstance(decoded, str) and decoded != raw_args):
            seen = {(h.word_hash, h.severity, h.category) for h in hits}
            for value in _result_strings((decoded, overwritten)):
                for hit in sensitive.scan(value).hits:
                    key = (hit.word_hash, hit.severity, hit.category)
                    if key not in seen:
                        hits.append(hit)
                        seen.add(key)
        args_scan = ScanResult(hits)
        if args_scan.hits:
            _log_sensitive_hits(
                f"tool_args:{call.name}", self._scope_key, args_scan,
            )
        if args_scan.blocked:
            return LLMToolResult(
                call_id=call.id,
                name=call.name,
                content=_TOOL_ARGS_BLOCK_REPLACEMENT,
                is_error=True,
            )
        return None

    async def process_result(self, call, result: LLMToolResult) -> LLMToolResult:
        result = self._enforce_sensitive_result(call, result)
        if self._on_filtered_result is not None:
            # Evidence can be sent to a different model with its own image budget and vision gate.
            self._on_filtered_result(result)
        result = self._apply_image_budget(result)
        if result.images and self._non_vision_model:
            result = await self._preprocess_images(call, result)
        metadata = result.search_metadata
        if (metadata and metadata.get("requires_image") and not result.images
                and metadata.get("media_state") != "described"):
            result = replace(result, is_error=True,
                             search_metadata={**metadata, "status": "failed"})
        if result.search_metadata is not None:
            from quickquip.llm.search_observability import finalize_filtered_telemetry

            result = replace(
                result,
                search_metadata=finalize_filtered_telemetry(
                    result.search_metadata,
                    content=result.content,
                    is_error=result.is_error,
                ),
            )
        return result

    def _enforce_sensitive_result(self, call, result: LLMToolResult) -> LLMToolResult:
        """Post-execution: scan the tool result. This is the highest-risk
        entry point — search/fetch tools pull external content that
        the user can steer (via query) but we cannot pre-vet. A single
        tool_result rich in flagged terms then rides into the next
        provider request as part of `messages` and trips the gateway."""
        sensitive = self._sensitive
        if sensitive is None or not sensitive.is_loaded:
            return result

        content, overwritten = _decode_result_content(result.content)
        metadata = result.search_metadata
        content_hits = [
            hit for value in _result_strings((content, overwritten))
            for hit in sensitive.scan(value).hits
        ]
        metadata_scan = ScanResult([
            hit for value in _result_strings(metadata) for hit in sensitive.scan(value).hits
        ])
        combined_scan = ScanResult([*content_hits, *metadata_scan.hits])
        if combined_scan.hits:
            _log_sensitive_hits(f"tool_result:{call.name}", self._scope_key, combined_scan)

        if metadata_scan.blocked:
            result = replace(result, search_metadata=_scrub_result_strings(metadata, sensitive))

        block_count = sum(hit.severity == "block" for hit in content_hits)
        if not block_count:
            return result
        if (
            block_count > _TOOL_RESULT_SCRUB_HIT_LIMIT
            or len(result.content) < _TOOL_RESULT_MIN_USABLE_LEN
        ):
            scrubbed = _TOOL_RESULT_BLOCK_REPLACEMENT
        else:
            scrubbed = _scrub_result_strings(content, sensitive)
            if isinstance(content, (dict, list)):
                scrubbed = json.dumps(scrubbed, ensure_ascii=False)
        return replace(result, content=scrubbed, images=[], is_error=True)

    def _apply_image_budget(self, result: LLMToolResult) -> LLMToolResult:
        if result.is_error and result.images:
            result = LLMToolResult(
                call_id=result.call_id,
                name=result.name,
                content=result.content,
                is_error=True,
            )

        if result.images:
            if result.name == "inspect_sticker" and self._remaining_image_budget <= 0:
                slot = min(len(result.images), self._sticker_inspect_reserve)
                accepted_images = result.images[:slot]
                self._sticker_inspect_reserve -= len(accepted_images)
            else:
                accepted_images = result.images[:self._remaining_image_budget]
                self._remaining_image_budget -= len(accepted_images)
            omitted_images = len(result.images) - len(accepted_images)
            result = LLMToolResult(
                call_id=result.call_id,
                name=result.name,
                content=result.content,
                search_metadata=result.search_metadata,
                images=accepted_images,
                is_error=result.is_error,
            )
            if omitted_images:
                if result.search_metadata:
                    result = replace(result, search_metadata={
                        **result.search_metadata, "status": "partial",
                        "media_omitted": omitted_images,
                    })
                result = _append_tool_notice(
                    result,
                    f"工具省略了 {omitted_images} 个超出当前请求图片预算的图片项。",
                )
        return result

    async def _preprocess_images(self, call, result: LLMToolResult) -> LLMToolResult:
        if self._image_preprocessor is None:
            return LLMToolResult(
                call_id=result.call_id,
                name=result.name,
                content="\n".join(
                    part for part in (result.content, _TOOL_IMAGE_PREPROCESSING_UNAVAILABLE) if part
                ),
                search_metadata=result.search_metadata,
                is_error=result.is_error,
            )
        descriptions = await self._image_preprocessor.describe_inline_images(
            result.images, session=self._session, epoch_id=self._epoch_id,
        )
        descriptions_by_label = {
            description.source_url: description
            for description in descriptions
        }
        description_parts: list[str] = []
        failed_count = 0
        for image in result.images:
            description = descriptions_by_label.get(image.source_label)
            if (
                description is None
                or not description.success
                or not description.text_description.strip()
            ):
                failed_count += 1
                continue
            description_parts.append(
                f"[{image.source_label}]\n{description.text_description.strip()}"
            )
        description_blob = "\n".join(description_parts)
        sensitive = self._sensitive
        if description_blob and sensitive is not None and sensitive.is_loaded:
            description_scan = sensitive.scan(description_blob)
            if description_scan.hits:
                _log_sensitive_hits(
                    f"tool_image_description:{call.name}", self._scope_key, description_scan,
                )
            if description_scan.blocked:
                result = LLMToolResult(
                    call_id=result.call_id,
                    name=result.name,
                    content=_TOOL_RESULT_BLOCK_REPLACEMENT,
                    is_error=True,
                )
                description_parts = []
                failed_count = 0
        if description_parts or failed_count:
            if description_parts and result.search_metadata:
                result = replace(result, search_metadata={
                    **result.search_metadata, "media_state": "described",
                    "status": ("partial" if failed_count or
                               result.search_metadata.get("media_omitted") else "completed"),
                })
            notices = list(description_parts)
            if failed_count:
                notices.append(f"{_TOOL_IMAGE_PREPROCESSING_FAILED}（{failed_count} 张）")
            result = LLMToolResult(
                call_id=result.call_id,
                name=result.name,
                content="\n".join(part for part in [result.content, *notices] if part),
                search_metadata=result.search_metadata,
                is_error=result.is_error,
            )
        return result
