from __future__ import annotations

from dataclasses import replace
from typing import Callable

from quickquip.llm.agent_records import NativeOmissionReason, ToolSkipReason
from quickquip.llm.generated_images import collect_generated_images
from quickquip.llm.loop_budget import LoopBudgetExceeded, current_loop_budget, limit_loop_time
from quickquip.llm.provider import LLMRequest
from quickquip.llm.provider.metrics import measure_provider_request
from quickquip.llm.provider.trace import trace_agent_loop
from quickquip.llm.tool_result_pipeline import ToolResultPipeline
from quickquip.llm.tools import LLMConversationMessage, LLMToolResult


def _positional_execution_ids(
    turn_recorder,
    execution_ids,
    declared_calls: list,
) -> list[str | None]:
    """Resolve execution IDs aligned 1:1 with declared_calls.

    Prefers ``turn_recorder.last_execution_ids`` (immune to duplicate
    ``provider_call_id`` overwrites in the returned dict) and falls back to
    dict lookup for unit-test mocks that only return a mapping.
    """
    raw = getattr(turn_recorder, "last_execution_ids", None)
    if isinstance(raw, (list, tuple)) and len(raw) == len(declared_calls):
        return list(raw)
    if isinstance(execution_ids, dict):
        return [execution_ids.get(call.id) for call in declared_calls]
    return [None] * len(declared_calls)


@trace_agent_loop
@measure_provider_request
async def run_tool_call_loop(
    *,
    provider,
    request: LLMRequest,
    context,
    build_provider_client,
    tool_registry,
    runtime_config,
    logger,
    search_tool_name: str,
    search_failsafe_max_rounds: int,
    search_failsafe_max_calls_per_round: int,
    search_max_calls_per_round: int = 3,
    image_preprocessor=None,
    turn_recorder=None,
    request_guard=None,
    on_provider_activity=None,
    on_round_complete: Callable[[int], None] | None = None,
    result_space_probe: Callable[[LLMRequest], int] | None = None,
    tool_round_ceiling: int = 16,
    on_filtered_tool_result: Callable[[LLMToolResult], None] | None = None,
):

    budget = current_loop_budget()
    if budget is not None:
        budget.check_model_available()
    client = build_provider_client(provider)
    max_rounds = max(0, min(runtime_config.tool_max_rounds, tool_round_ceiling))
    max_calls = max(1, min(runtime_config.tool_max_calls_per_round, 32))
    effective_search_max_calls = max(
        1, min(search_max_calls_per_round, search_failsafe_max_calls_per_round)
    )
    from quickquip.llm.standalone_search import prepare_web_run

    context.web_search = prepare_web_run(provider, request, client)
    current_request = request
    counted_rounds = 0
    # Claude 同循环延后执行的 server_tool_use ID 集合（跨步配对 web_search_tool_result）。
    pending_claude_server_tool_ids: set[str] = set()
    # ephemeral 工具触达标记（§8.2）：单调置位，此后本 Loop 的 Turn 原生
    # 副本不再入业务持久层（工具参数与引用其内容的 reasoning 都可能携带
    # 临时载荷）；内存协议状态不受影响。
    history_state = getattr(context, "history", None)
    result_pipeline = ToolResultPipeline(
        provider=provider,
        request=request,
        context=context,
        image_preprocessor=image_preprocessor,
        on_filtered_result=on_filtered_tool_result,
    )

    hosted_search_count = 0
    pending_search_continuation_call_ids: list[str] = []
    for round_index in range(search_failsafe_max_rounds + 1):
        if budget is not None:
            budget.check_model_available()
        if request_guard is not None:
            # §8.3：每次 provider HTTP 尝试前对最终 payload 复检预算；
            # 超限按契约终止 Loop（request_budget_exceeded），不放行 HTTP。
            request_guard(current_request)
        # 上游 429/5xx 的退避重试由 provider client 的 complete() 内建
        if on_provider_activity is not None:
            on_provider_activity()
        try:
            if budget is not None:
                budget.start_model_call()
            async with limit_loop_time(budget):
                response = await client.complete(current_request)
        finally:
            if on_provider_activity is not None:
                on_provider_activity()
        if budget is not None:
            budget.check_deadline()
        if request_guard is not None:
            request_guard(current_request)
        if on_round_complete is not None:
            on_round_complete(round_index)
        # 模型产出图片（Responses 内置生图 / Gemini inlineData）收进外发
        # 通道：与工具路径同上限同语义，后续调用失败不丢弃已产出图片。
        await collect_generated_images(response, context)
        from quickquip.llm.search_observability import (
            ACTION_DETAIL_UNKNOWN,
            build_continuation_stage,
            summarize_round_search_activity,
        )

        loop_id = getattr(getattr(turn_recorder, "handle", None), "loop_id", None)
        if pending_search_continuation_call_ids:
            cont = build_continuation_stage(
                call_ids=pending_search_continuation_call_ids,
                response=response,
            )
            logger.info(
                "LLM search continuation: loop=%s round=%s call_ids=%s input_tokens=%s "
                "cached_tokens=%s uncached_tokens=%s output_tokens=%s finish_reason=%s",
                loop_id,
                round_index,
                cont["call_ids"],
                cont["input_tokens"],
                cont["cached_tokens"],
                cont["uncached_tokens"],
                cont["output_tokens"],
                cont["finish_reason"],
            )
            pending_search_continuation_call_ids = []
        search_items = [item for item in (response.native_blocks or [])
                        if item.get("type") == "web_search_call"]
        hosted_search_count += len(search_items)
        for item in search_items:
            raw_action = item.get("action")
            action = raw_action if isinstance(raw_action, dict) else {}
            action_type = (
                action.get("type")
                if isinstance(action.get("type"), str) and action.get("type").strip()
                else ACTION_DETAIL_UNKNOWN
            )
            sources = action.get("sources")
            sources_count = len(sources) if isinstance(sources, list) else 0
            logger.info(
                "LLM hosted search: loop=%s round=%s call=%s action=%s status=%s "
                "sources=%s encrypted=%s",
                loop_id,
                round_index, item.get("id"),
                action_type, item.get("status"), sources_count,
                bool(item.get("encrypted_content")),
            )
        activity = summarize_round_search_activity(
            request=current_request,
            response=response,
            protocol=provider.protocol,
            responses_profile=getattr(provider, "responses_profile", ""),
            responses_image_generation=getattr(provider, "responses_image_generation", True),
            search_tool_name=search_tool_name,
        )
        if (
            activity["declared"]["hosted_web_search"]
            or activity["declared"]["standalone_web_run"]
            or activity["declared"]["local_search_web"]
            or any(activity["history"].values())
            or activity["actual"]["hosted_web_search_calls"]
            or activity["actual"]["standalone_web_run_calls"]
            or activity["actual"]["local_search_web_calls"]
        ):
            logger.info(
                "LLM search accounting: loop=%s round=%s declared=%s history=%s actual=%s",
                loop_id,
                round_index,
                activity["declared"],
                activity["history"],
                activity["actual"],
            )
        # R03：触达检测先于任何记录分支——首个响应声明 ephemeral 工具但
        # 被整批拒绝/提前结束时，原生副本同样必须省略
        if not context.ephemeral_touched and response.tool_calls:
            context.ephemeral_touched = any(
                tool_registry.retention_of(call.name) == "ephemeral"
                for call in response.tool_calls
            )
        logger.info(
            "LLM completion: provider=%s model=%s finish_reason=%s tool_calls=%s round=%s "
            "hosted_search_calls=%s",
            provider.id,
            response.model,
            response.finish_reason,
            len(response.tool_calls),
            round_index,
            hosted_search_count,
        )
        if not response.tool_calls or not current_request.allow_tool_calls:
            if turn_recorder is not None:
                turn_recorder.on_turn(
                    response,
                    declared_calls=[],
                    executable_calls=[],
                    has_more_rounds=False,
                    # 最终轮恰是引用临时内容最密集的一轮（模型据检索结果
                    # 合成答案），ephemeral 触达后原生副本同样必须省略
                    native_state_omission=(
                        NativeOmissionReason.EPHEMERAL_POLICY if context.ephemeral_touched else None
                    ),
                )
                await turn_recorder.deliver_turn()
            return response

        search_calls = [call for call in response.tool_calls if call.name == search_tool_name]
        other_calls = [call for call in response.tool_calls if call.name != search_tool_name]
        has_counted_calls = bool(other_calls)

        if budget is not None:
            # A tool batch needs a subsequent model completion even if it only
            # contains search calls.
            budget.check_model_available()
        if has_counted_calls and counted_rounds >= max_rounds:
            if budget is not None:
                raise LoopBudgetExceeded("tool_round_limit")
            response.text = response.text or "工具调用轮次已达上限，未能完成最终回答。"
            if turn_recorder is not None:
                execution_ids = turn_recorder.on_turn(
                    response,
                    declared_calls=[
                        tool_registry.redacted_declaration(call)
                        for call in response.tool_calls
                    ],
                    executable_calls=[],
                    has_more_rounds=False,
                    native_state_omission=(
                        NativeOmissionReason.EPHEMERAL_POLICY if context.ephemeral_touched else None
                    ),
                )
                turn_recorder.mark_interrupted("tool_round_limit")
                for execution_id in _positional_execution_ids(
                    turn_recorder, execution_ids, response.tool_calls,
                ):
                    if execution_id is not None:
                        turn_recorder.on_tool_skipped(execution_id, ToolSkipReason.ROUND_LIMIT)
                await turn_recorder.deliver_turn()
            return response

        limited_calls = [
            *search_calls[:effective_search_max_calls],
            *other_calls[:max_calls],
        ]

        if (
            provider.protocol == "claude"
            and len({call.id for call in response.tool_calls}) != len(response.tool_calls)
        ):
            logger.warning(
                "Claude tool batch rejected (duplicate call id): "
                "provider=%s model=%s requested=%d",
                provider.id,
                response.model,
                len(response.tool_calls),
            )
            notice = "模型返回了重复的工具调用 ID，已拒绝执行该 Claude 工具批次。"
            response.text = "\n".join(part for part in (response.text, notice) if part)
            if turn_recorder is not None:
                execution_ids = turn_recorder.on_turn(
                    response,
                    declared_calls=[
                        tool_registry.redacted_declaration(call)
                        for call in response.tool_calls
                    ],
                    executable_calls=[],
                    has_more_rounds=False,
                    native_state_omission=(
                        NativeOmissionReason.EPHEMERAL_POLICY
                        if context.ephemeral_touched else None
                    ),
                )
                await turn_recorder.deliver_turn()
                for execution_id in _positional_execution_ids(
                    turn_recorder, execution_ids, response.tool_calls,
                ):
                    if execution_id is not None:
                        turn_recorder.on_tool_skipped(execution_id, ToolSkipReason.BLOCKED)
            response.tool_calls = []
            return response

        claude_native_continuation = False
        claude_local_stu_ids: set[str] = set()
        claude_local_res_ids: set[str] = set()
        if provider.protocol == "claude" and response.continuation_blocks:
            claude_local_stu_ids = {
                block["id"]
                for block in response.continuation_blocks
                if block.get("type") == "server_tool_use"
            }
            claude_local_res_ids = {
                block["tool_use_id"]
                for block in response.continuation_blocks
                if block.get("type") == "web_search_tool_result"
            }
            # 本步所有 web_search_tool_result 必须配对本步或前步延后待执行的 server_tool_use，
            # 且新声明的 server_tool_use ID 不得与尚未闭环的前步 ID 冲突。
            if (
                claude_local_stu_ids.isdisjoint(pending_claude_server_tool_ids)
                and claude_local_res_ids <= (claude_local_stu_ids | pending_claude_server_tool_ids)
            ):
                claude_native_continuation = True

        if provider.protocol in ("gemini", "openai_responses") or claude_native_continuation:
            protocol_label = (
                "Gemini"
                if provider.protocol == "gemini"
                else "Claude"
                if provider.protocol == "claude"
                else "OpenAI Responses"
            )
            if len(limited_calls) != len(response.tool_calls):
                logger.warning(
                    "%s tool batch rejected (fail-closed): "
                    "provider=%s model=%s requested=%d kept=0",
                    protocol_label,
                    provider.id,
                    response.model,
                    len(response.tool_calls),
                )
                # 整批拒绝的提示必须追加而非兜底：模型附带的叙述文本不应顶替拒绝说明。
                # 部分执行对两协议都不可续接：Gemini 的 functionResponse 批次绑定
                # 前序有序 functionCall parts；Responses 的 call_id 记账要求
                # 声明与应答全有或全无（request.py fail-closed）。
                notice = f"模型一次请求了过多工具，已拒绝执行不完整的 {protocol_label} 工具批次。"
                response.text = "\n".join(part for part in (response.text, notice) if part)
                if turn_recorder is not None:
                    # 整批拒绝仍保留声明事实（§3.2）：全部声明记
                    # not_executed(batch_limit)，notice 文本照常交付。
                    execution_ids = turn_recorder.on_turn(
                        response,
                        declared_calls=[
                            tool_registry.redacted_declaration(call)
                            for call in response.tool_calls
                        ],
                        executable_calls=[],
                        has_more_rounds=False,
                        native_state_omission=(
                            NativeOmissionReason.EPHEMERAL_POLICY
                            if context.ephemeral_touched else None
                        ),
                    )
                    await turn_recorder.deliver_turn()
                    for execution_id in _positional_execution_ids(
                        turn_recorder, execution_ids, response.tool_calls,
                    ):
                        if execution_id is not None:
                            turn_recorder.on_tool_skipped(execution_id, ToolSkipReason.BATCH_LIMIT)
                response.tool_calls = []
                return response
            # 两协议都保持 provider 声明顺序回放完整批次：Gemini 的
            # functionResponse 批次绑定前序有序 functionCall parts；Responses
            # 的原生 output items 整批回传要求 items 与结果一一配对。
            selected_calls = list(response.tool_calls)
        else:
            selected_calls = limited_calls

        if not selected_calls:
            response.text = response.text or "工具调用请求为空，未能完成最终回答。"
            if turn_recorder is not None:
                turn_recorder.on_turn(
                    response,
                    declared_calls=[],
                    executable_calls=[],
                    has_more_rounds=False,
                    native_state_omission=(
                        NativeOmissionReason.EPHEMERAL_POLICY if context.ephemeral_touched else None
                    ),
                )
                await turn_recorder.deliver_turn()
            return response

        if has_counted_calls:
            if budget is not None:
                budget.start_tool_round()
            counted_rounds += 1

        if round_index >= search_failsafe_max_rounds:
            response.text = response.text or "联网检索轮次过多，已触发安全上限，未能完成最终回答。"
            if turn_recorder is not None:
                execution_ids = turn_recorder.on_turn(
                    response,
                    declared_calls=[
                        tool_registry.redacted_declaration(call)
                        for call in response.tool_calls
                    ],
                    executable_calls=[],
                    has_more_rounds=False,
                    native_state_omission=(
                        NativeOmissionReason.EPHEMERAL_POLICY if context.ephemeral_touched else None
                    ),
                )
                turn_recorder.mark_interrupted("search_failsafe_limit")
                for execution_id in _positional_execution_ids(
                    turn_recorder, execution_ids, response.tool_calls,
                ):
                    if execution_id is not None:
                        turn_recorder.on_tool_skipped(execution_id, ToolSkipReason.ROUND_LIMIT)
                await turn_recorder.deliver_turn()
            return response

        # ── Turn 原子提交 + 文字交付（§5.3.5-6）：先于工具执行 ──────
        execution_ids_by_call_obj: dict[int, str | None] = {}
        if turn_recorder is not None:
            execution_ids = turn_recorder.on_turn(
                response,
                declared_calls=[
                    tool_registry.redacted_declaration(call)
                    for call in response.tool_calls
                ],
                executable_calls=selected_calls,
                has_more_rounds=True,
                native_state_omission=(
                    NativeOmissionReason.EPHEMERAL_POLICY if context.ephemeral_touched else None
                ),
            )
            exec_id_list = _positional_execution_ids(
                turn_recorder, execution_ids, response.tool_calls,
            )
            execution_ids_by_call_obj = {
                id(call): execution_id
                for call, execution_id in zip(response.tool_calls, exec_id_list, strict=True)
            }
            await turn_recorder.deliver_turn()
            # 超出每轮执行预算的声明逐项 not_executed(limit)（§5.3）。
            executable_ids = {id(call) for call in selected_calls}
            for call, execution_id in zip(response.tool_calls, exec_id_list, strict=True):
                if id(call) not in executable_ids and execution_id is not None:
                    turn_recorder.on_tool_skipped(execution_id, ToolSkipReason.ROUND_LIMIT)

        assistant_message = LLMConversationMessage(
            role="assistant",
            content=response.text,
            tool_calls=selected_calls,
            thinking_blocks=response.thinking_blocks,
        )
        if provider.protocol == "openai_responses" and response.native_blocks:
            # Responses 循环内原生回传契约（PR-A）：已校验的有序 output items
            # （reasoning 密文 + function_call + message）整批交给下一轮原样
            # 序列化，通用字段不再二次投影。
            # recorder 对 native_blocks 的持久化随执行记录落库（含密文，
            # 字节超限自动省略）；跨轮原生回放由 history_projection 经 owner
            # 校验后写入 native_content（PR-B）。
            assistant_message.native_content = response.native_blocks
            source_effort = response.owner.extra.get("effort") if response.owner else None
            if isinstance(source_effort, str):
                assistant_message.native_effort = source_effort
        elif claude_native_continuation:
            # Claude 同循环内置搜索续接：按原序回传含 server_tool_use /
            # web_search_tool_result 的完整块；仅限本次工具循环内生效，
            # 持久层仍只存不含搜索块的 native_blocks。
            assistant_message.native_content = list(response.continuation_blocks or [])
            pending_claude_server_tool_ids = (
                pending_claude_server_tool_ids | claude_local_stu_ids
            ) - claude_local_res_ids

        logger.info(
            "LLM tool calls requested: provider=%s model=%s names=%s",
            provider.id,
            response.model,
            [call.name for call in selected_calls],
        )
        tool_results: list[LLMToolResult] = []
        result_pipeline.begin_round()
        if history_state is not None and result_space_probe is not None:
            # 每轮刷新"当前请求剩余空间"（§8.1）：结果预算由当前 request
            # 实况推导，工具不自行从初始请求猜测。
            history_state.begin_round(result_space_probe(current_request))
        from quickquip.llm.standalone_search import prepare_web_round

        prepare_web_round(
            context.web_search, response, selected_calls,
            result_space_probe(current_request) if result_space_probe is not None else None,
        )
        declared_names = {spec.name for spec in current_request.tools}
        for call in selected_calls:
            if budget is not None:
                budget.check_model_available()
            if request_guard is not None:
                request_guard(current_request)
            execution_id = execution_ids_by_call_obj.get(id(call))
            permitted = call.name in declared_names
            if not permitted:
                result = LLMToolResult(
                    call_id=call.id,
                    name=call.name,
                    content=f"工具 {call.name} 未在当前请求声明，已拒绝执行。",
                    is_error=True,
                )
                if turn_recorder is not None and execution_id is not None:
                    turn_recorder.on_tool_skipped(execution_id, ToolSkipReason.BLOCKED)
            else:
                if turn_recorder is not None and execution_id is not None:
                    turn_recorder.on_tool_started(execution_id)
                blocked_result = result_pipeline.check_call_arguments(call)
                if blocked_result is not None:
                    result = blocked_result
                else:
                    async with limit_loop_time(budget):
                        result = await tool_registry.execute(call, context)
                        if request_guard is not None:
                            request_guard(current_request)
                        result = await result_pipeline.process_result(call, result)
            if request_guard is not None:
                request_guard(current_request)
            tool_results.append(result)
            if permitted and turn_recorder is not None and execution_id is not None:
                turn_recorder.on_tool_finished(
                    execution_id, result,
                    retention=tool_registry.retention_of(call.name),
                )
        pending_search_continuation_call_ids = [
            item.call_id
            for item in tool_results
            if item.search_metadata is not None or item.name in {search_tool_name, "search_web"}
        ]
        tool_messages = [
            LLMConversationMessage(
                role="tool",
                content=item.content,
                tool_call_id=item.call_id,
                tool_name=item.name,
                is_tool_error=item.is_error,
                inline_images=list(item.images),
            )
            for item in tool_results
        ]

        has_queued_outbound = bool(
            getattr(context, "outbound_stickers", None)
            or getattr(context, "outbound_images", None)
        )
        current_request = replace(
            current_request,
            messages=[*current_request.messages, assistant_message, *tool_messages],
            allow_empty_text=current_request.allow_empty_text or has_queued_outbound,
        )

    raise RuntimeError("工具调用循环未按预期结束")
