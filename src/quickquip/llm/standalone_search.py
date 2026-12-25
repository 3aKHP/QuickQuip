"""Request-owned execution of the Responses standalone web tool."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass, field
import hashlib
import json
import logging
import math

import httpx
from typing import Awaitable, Callable

from quickquip.llm.loop_budget import (
    LoopBudgetExceeded,
    current_loop_budget,
    limit_loop_time,
)
from quickquip.llm.provider.base import LLMProviderError
from quickquip.llm.provider.owner import resolve_wire_model
from quickquip.llm.responses_capabilities import (
    RESPONSES_STANDALONE_SEARCH,
    RESPONSES_WEBRUN_DIRECTED_PROFILES,
)
from quickquip.llm.tools import LLMInlineImage, LLMToolOutput, LLMToolSpec, ToolExecutionContext
from quickquip.search.responses_web import (
    DEFAULT_DIRECTED_TOKEN_BUDGET,
    DESCRIPTION,
    MAX_OPERATIONS,
    MAX_RESULT_BYTES,
    TOOL_NAME,
    assess_result,
    bound_output,
    command_schema,
    extract_ref_url_map,
    operation_count,
    select_directed_output,
    validate_commands,
)

logger = logging.getLogger(__name__)

_MAX_TRACKED_REFS = 512
_RETRY_429_MAX_RETRIES = 1
_DEFAULT_RETRY_429_DELAY_S = 1.5


def _canonical_target_ref(ref: str, ref_to_url: Mapping[str, str] | None) -> str:
    if ref_to_url and ref in ref_to_url:
        return ref_to_url[ref].split("#", 1)[0].rstrip("/")
    if ref.startswith(("http://", "https://")):
        return ref.split("#", 1)[0].rstrip("/")
    return ref


def _single_read_target_key(
    commands: dict,
    *,
    ref_to_url: Mapping[str, str] | None = None,
) -> tuple[str, str, str] | None:
    """Return a canonical (target, op, arg) key for single-target find/open calls."""
    if operation_count(commands) != 1:
        return None
    finds = commands.get("find")
    if isinstance(finds, list) and len(finds) == 1 and isinstance(finds[0], dict):
        ref = str(finds[0].get("ref_id") or "").strip()
        pat = str(finds[0].get("pattern") or "").strip().casefold()
        if ref and pat:
            return (_canonical_target_ref(ref, ref_to_url), "find", pat)
    opens = commands.get("open")
    if isinstance(opens, list) and len(opens) == 1 and isinstance(opens[0], dict):
        ref = str(opens[0].get("ref_id") or "").strip()
        lineno = opens[0].get("lineno")
        if ref and lineno is not None:
            return (_canonical_target_ref(ref, ref_to_url), "open", str(lineno))
    return None


@dataclass(slots=True)
class WebRun:
    post: Callable[[dict], Awaitable[dict]]
    session_id: str
    model: str
    recent: list[dict]
    operations: int = 0
    token_budget: int = 8192
    batch_rejected: bool = False
    directed_reading: bool = False
    soft_token_budget: int | None = None
    _read_history: dict[tuple[str, str, str], set[tuple[int, int]]] = field(default_factory=dict)
    _last_read_key: tuple[str, str, str] | None = None
    _ref_to_url: dict[str, str] = field(default_factory=dict)
    _retry_429_delay_s: float = _DEFAULT_RETRY_429_DELAY_S

    def _remember_refs(self, mapping: Mapping[str, str]) -> None:
        for ref, url in mapping.items():
            if not ref or not url:
                continue
            if ref in self._ref_to_url:
                del self._ref_to_url[ref]
            self._ref_to_url[ref] = url
        while len(self._ref_to_url) > _MAX_TRACKED_REFS:
            oldest = next(iter(self._ref_to_url))
            del self._ref_to_url[oldest]

    async def _post_with_retry(self, payload: dict) -> dict:
        attempt = 0
        while True:
            try:
                return await self.post(payload)
            except LLMProviderError as exc:
                if exc.status_code != 429 or attempt >= _RETRY_429_MAX_RETRIES:
                    raise
                attempt += 1
                delay = max(0.0, float(self._retry_429_delay_s))
                budget = current_loop_budget()
                if budget is not None:
                    try:
                        budget.check_attempt_available()
                        remaining = budget.check_deadline()
                    except LoopBudgetExceeded:
                        raise exc from None
                    if remaining <= delay + 2.0:
                        raise
                logger.warning(
                    "web_run endpoint returned HTTP 429; retrying once in %.1fs",
                    delay,
                )
                if delay > 0:
                    async with limit_loop_time(budget):
                        await asyncio.sleep(delay)

    async def execute(self, commands: dict) -> LLMToolOutput:
        async with asyncio.timeout(120):
            return await self._execute(commands)

    async def _execute(self, commands: dict) -> LLMToolOutput:
        if self.batch_rejected:
            return LLMToolOutput("搜索批次超过本次回复的操作上限，未执行。", is_error=True)
        if self.token_budget < 64:
            return LLMToolOutput("本轮上下文不足以容纳搜索材料。", is_error=True)
        validate_commands(commands)
        count = operation_count(commands)
        if not count:
            return LLMToolOutput("搜索命令为空。", is_error=True)
        if self.operations + count > MAX_OPERATIONS:
            return LLMToolOutput("本次回复的搜索操作已达上限。", is_error=True)
        # Charge before awaiting: parallel calls and failed attempts share the quota.
        self.operations += count
        from copy import deepcopy

        wire_commands = deepcopy(commands)
        for sport in wire_commands.get("sports", []):
            sport.setdefault("tool", "sports")
        payload = {
            "id": self.session_id,
            "model": self.model,
            "commands": wire_commands,
            "input": self.recent,
            "max_output_tokens": min(4096, self.token_budget),
            "settings": {"external_web_access": True, "allowed_callers": ["direct"]},
        }
        body = await self._post_with_retry(payload)
        assessment = assess_result(body)
        text = assessment.text
        sources = assessment.results
        raw_status = assessment.status
        status = raw_status
        # Preserve source DTOs with the returned text; both follow tool retention,
        # filtering and frozen replay. Opaque ciphertext lives only in HTTP audit.
        safe_sources = [
            {
                k: row[k][:512]
                for k in ("type", "ref_id", "title", "url")
                if isinstance(row.get(k), str)
            }
            for row in sources[:5]
        ]
        sources_text = json.dumps(safe_sources, ensure_ascii=False)
        byte_truncated = len(text.encode("utf-8")) > MAX_RESULT_BYTES
        bounded_text = bound_output(text)
        partial_notice = (
            f"\n[提示：本批搜索部分子操作失败（成功 {assessment.succeeded_count} 项，"
            f"失败 {assessment.failed_count} 项）；已保留成功结果，"
            "未成功目标可按需更换来源或重试。]"
            if status == "partial"
            else ""
        )
        metadata = {
            "version": 1,
            "mode": "responses_standalone",
            "requires_image": "screenshot" in commands,
            "truncated": byte_truncated,
            "operations": count,
            "sources": safe_sources,
        }
        images = []
        media_notes: list[str] = []
        if status != "failed" and any(key in commands for key in ("image_query", "screenshot")):
            from quickquip.search.media import fetch_image, image_urls

            slots = min(3, max(0, (self.token_budget - 256) // 1200))
            for url in image_urls(text, sources)[:slots]:
                try:
                    data, mime = await fetch_image(url)
                    images.append(LLMInlineImage(data, mime, f"search_image_{len(images)}"))
                except (ValueError, OSError, TimeoutError, httpx.HTTPError) as exc:
                    media_notes.append(f"\n[搜索图片不可读取：{type(exc).__name__}]")
        if "screenshot" in commands and not images:
            media_notes.append("\n[搜索端点未返回可读取的截图图片，仅保留引用信息。]")
            status = "failed"
            partial_notice = ""
        media_suffix = "".join(media_notes)

        from quickquip.llm.token_estimate import estimate_tokens

        budget = max(0, self.token_budget - len(images) * 1200)
        budget_truncated = False
        unmet_operations: list[dict[str, str]] = []
        sources_suffix = (
            "\n[搜索来源元数据]\n" + sources_text
            if sources and len(sources_text.encode()) < 4096
            else ""
        )
        current_refs = extract_ref_url_map(text, sources)
        if self.directed_reading:
            client_budget = (
                min(budget, self.soft_token_budget)
                if self.soft_token_budget is not None
                else budget
            )
            reserved = estimate_tokens(partial_notice + sources_suffix + media_suffix) + 16
            reading_budget = max(32, client_budget - reserved) if client_budget > 0 else 0

            def reading_cost(excerpt: str) -> int:
                # Scale bytes to the same budget so selection respects both limits.
                byte_cost = math.ceil(len(excerpt.encode()) * reading_budget / MAX_RESULT_BYTES)
                return max(estimate_tokens(excerpt), byte_cost)

            reading = await asyncio.to_thread(
                select_directed_output,
                text,
                commands,
                sources,
                token_budget=reading_budget,
                estimate_tokens_fn=reading_cost,
                known_ref_to_url=dict(self._ref_to_url),
            )
            self._remember_refs(current_refs)
            bounded_text = reading.text
            content = bounded_text + partial_notice + sources_suffix + media_suffix
            unmet_operations = reading.unmet_operations
            if reading.truncated:
                metadata["truncated"] = True
                budget_truncated = True

            # Track consecutive repeated single-target reads without new evidence.
            target_key = _single_read_target_key(commands, ref_to_url=self._ref_to_url)
            repeat_notice = ""
            current_ranges: set[tuple[int, int]] = {
                rng for ranges in reading.retained_ranges.values() for rng in ranges
            }
            if target_key is not None:
                seen_before = target_key in self._read_history
                prev_ranges = self._read_history.get(target_key, set())
                has_new_evidence = (not seen_before) or any(
                    not any(pa <= ca and cb <= pb for pa, pb in prev_ranges)
                    for ca, cb in current_ranges
                )
                if self._last_read_key == target_key and not has_new_evidence:
                    delivered_desc = (
                        ", ".join(f"L{a}-L{b}" for a, b in sorted(prev_ranges))
                        if prev_ranges
                        else "无新增命中行"
                    )
                    repeat_notice = (
                        f"\n[提示：与上次连续重复相同检索目标且无新增证据（已读范围：{delivered_desc}），"
                        "请更换定位位置、来源，或直接说明未核实项。]"
                    )
                self._read_history[target_key] = prev_ranges | current_ranges
            self._last_read_key = target_key
            if repeat_notice:
                notice_tokens = estimate_tokens(repeat_notice)
                trimmed_budget = max(32, client_budget - reserved - notice_tokens)
                if estimate_tokens(reading.text) > trimmed_budget:
                    from quickquip.search.responses_web import _clip_tokens

                    clipped_body, repeat_clipped = _clip_tokens(
                        reading.text, trimmed_budget, estimate_tokens,
                    )
                    if repeat_clipped:
                        metadata["truncated"] = True
                        budget_truncated = True
                        bounded_text = clipped_body
                    content = (
                        clipped_body + repeat_notice + partial_notice
                        + sources_suffix + media_suffix
                    )
                else:
                    content = (
                        reading.text + repeat_notice + partial_notice
                        + sources_suffix + media_suffix
                    )
            effective_budget = client_budget
        else:
            self._remember_refs(current_refs)
            content = bounded_text + partial_notice + sources_suffix + media_suffix
            effective_budget = budget

        if estimate_tokens(content) > effective_budget:
            low, high = 0, len(content)
            suffix = "\n[搜索材料已按上下文预算截断]"
            while low < high:
                middle = (low + high + 1) // 2
                if estimate_tokens(content[:middle] + suffix) <= effective_budget:
                    low = middle
                else:
                    high = middle - 1
            content = content[:low] + suffix
            metadata["truncated"] = True
            budget_truncated = True
        is_error = status == "failed"
        metadata["status"] = status
        from quickquip.llm.search_observability import (
            bound_search_metadata,
            build_web_run_telemetry,
        )

        metadata["telemetry"] = build_web_run_telemetry(
            raw_text=text,
            raw_failed=raw_status == "failed",
            raw_status=raw_status,
            bounded_text=bounded_text,
            byte_truncated=byte_truncated,
            final_text=content,
            budget_truncated=budget_truncated,
            final_status=metadata["status"],
            commands=commands,
        )
        if unmet_operations:
            metadata["telemetry"]["unmet_reasons"] = sorted({
                item.get("reason", "unknown") for item in unmet_operations
            })
        metadata = bound_search_metadata(metadata)
        return LLMToolOutput(content, images=images, is_error=is_error, search_metadata=metadata)


def prepare_web_run(provider, request, client) -> WebRun | None:
    if (
        provider.protocol != "openai_responses"
        or provider.responses_profile not in RESPONSES_STANDALONE_SEARCH
    ):
        return None
    if not request.allow_tool_calls or not request.builtin_search or request.session is None:
        return None
    wire_model = resolve_wire_model(provider, request.model)
    identity = json.dumps(
        [
            request.session.id,
            provider.id,
            provider.base_url,
            wire_model,
            provider.responses_profile,
            request.epoch_id,
        ],
        separators=(",", ":"),
    )
    recent = []
    user_indexes = [i for i, m in enumerate(request.messages) if m.role == "user"]
    start = user_indexes[-2] if len(user_indexes) >= 2 else (user_indexes[0] if user_indexes else 0)
    from quickquip.llm.token_estimate import estimate_tokens

    assistant_remaining = 1000
    for message in request.messages[start:]:
        if message.role not in {"user", "assistant"} or not message.content:
            continue
        text = message.content
        if message.role == "assistant":
            low, high = 0, len(text)
            while low < high:
                middle = (low + high + 1) // 2
                if estimate_tokens(text[:middle]) <= assistant_remaining:
                    low = middle
                else:
                    high = middle - 1
            text = text[:low]
            assistant_remaining -= estimate_tokens(text)
        if text:
            recent.append({"role": message.role, "content": text})

    async def post(payload: dict) -> dict:
        return await client.search_web(payload, request)

    directed = provider.responses_profile in RESPONSES_WEBRUN_DIRECTED_PROFILES
    soft_budget = (
        provider.responses_web_run_token_budget or DEFAULT_DIRECTED_TOKEN_BUDGET
        if directed
        else None
    )
    return WebRun(
        post,
        hashlib.sha256(identity.encode()).hexdigest(),
        wire_model,
        recent,
        directed_reading=directed,
        soft_token_budget=soft_budget,
    )


async def execute_web(commands: dict, context: ToolExecutionContext) -> LLMToolOutput:
    run = context.web_search
    if not isinstance(run, WebRun):
        return LLMToolOutput("当前请求未启用独立搜索。", is_error=True)
    return await run.execute(commands)


def register_web_tool(registry) -> None:
    registry.register(
        LLMToolSpec(TOOL_NAME, DESCRIPTION, command_schema()),
        execute_web,
        category="search",
        keywords=["搜索", "网页", "find", "web"],
    )


def prepare_web_round(run: object, response, calls, available_tokens: int | None) -> None:
    """Reserve a whole web batch and share remaining context before any HTTP attempt."""
    if not isinstance(run, WebRun):
        return
    from quickquip.llm.token_estimate import estimate_native_blocks_tokens, estimate_tokens

    if available_tokens is not None:
        response_tokens = (
            estimate_native_blocks_tokens(
                response.native_blocks,
                effort=response.owner.extra.get("effort") if response.owner else None,
            )
            if response.native_blocks
            else estimate_tokens(response.text)
        )
        available = max(0, available_tokens - response_tokens)
        run.token_budget = max(0, available // max(1, len(calls)) - 256)
    batch_operations = 0
    for call in calls:
        if call.name == TOOL_NAME:
            try:
                arguments = json.loads(call.arguments_json)
                if isinstance(arguments, dict):
                    batch_operations += operation_count(arguments)
            except (ValueError, TypeError):
                pass  # Registry returns a malformed-argument result.
    run.batch_rejected = run.operations + batch_operations > MAX_OPERATIONS
