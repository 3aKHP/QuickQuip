"""历史重放投影（§7.2/§7.4）：归属选择、通用投影与冻结表达。

输入是执行记录的完整已关闭 Loop（``store_parts.agent_records.LoadedLoop``），
输出是目标协议可用的 ``LLMConversationMessage`` 序列。三条合法路径：

- **native**：目标 owner 五元组精确匹配且协议结构校验通过时，原样使用
  保存的有序原生块（Claude content / Gemini parts / Responses output
  items），保留签名与位置；不追加通用副本。Responses 回放要求每个
  reasoning item 携带非空密文（store:false 回传要件），且在发送前过
  确定性守门（Loop 内/跨 Loop call_id 冲突、声明/应答配对不完整 →
  该 Loop 降 structured），见 ``provider.openai_responses.replay_guard``。
- **structured**：有序普通正文 + 工具名/稳定 wire ID/结果/终态；去掉
  不具备有效来源的原生推理。Claude 带 thinking 的工具 Turn 不能走该路径
  （签名不可伪造），自动降级档案。
- **archive**：纯文本历史档案——每 Loop 一段 user 触发 + 一段 assistant
  档案（Turn N 与工具状态）。工具内容是历史数据，不产生可执行调用。

本模块是纯函数层：不做 I/O、不读配置、不改记录。降级理由通过
``ProjectionResult.decisions`` 可观测（§7.2）。
"""
from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from quickquip.llm.agent_records import ResponseOwner
from quickquip.llm.prompting import render_history_trigger
from quickquip.llm.provider.openai_responses import (
    blocks_replay_valid,
    replay_guard_violations,
)
from quickquip.llm.provider.owner import owner_matches
from quickquip.llm.search_summary import (
    extract_readable_from_native_blocks,
    format_search_summary_line,
    has_search_summary,
    missing_search_items,
)
from quickquip.llm.store_parts.agent_records import (
    LoadedLoop,
    LoadedToolExecution,
    LoadedTurn,
)
from quickquip.llm.tools import LLMConversationMessage, LLMToolCall

PATH_NATIVE = "native"
PATH_STRUCTURED = "structured"
PATH_ARCHIVE = "archive"

# 原生路径协议白名单：claude content / gemini parts / Responses output items。
NATIVE_REPLAY_PROTOCOLS = ("claude", "gemini", "openai_responses")

# 结构化重建时允许从原生块转入 thinking_blocks 的类型（按协议派生）：
# claude 签名 thinking、openai 的 DeepSeek 式 IR reasoning、gemini part。
# openai_responses 为空集——其序列化端从不序列化 thinking_blocks，原始
# reasoning item 装入只会虚增预算计量（wire 零效果）。
_STRUCTURED_THINKING_TYPES: dict[str, frozenset[str]] = {
    "claude": frozenset({"thinking", "redacted_thinking"}),
    "openai": frozenset({"reasoning"}),
    "gemini": frozenset({"gemini_part"}),
    "openai_responses": frozenset(),
}

_ARCHIVE_TAG = "[历史档案]"
_ORPHAN_TRIGGER_NOTE = "[系统说明] 该段历史的原始触发消息未保留。"
# 剥空轮（纯 thinking、零正文零工具）的占位正文：空 text 块会被 Claude 拒 400。
_STRIPPED_TURN_PLACEHOLDER = "…[历史推理内容已按预算精简]…"
# 无正文、无工具、无思考块且无搜索摘要的通用投影占位正文（如纯生图降级轮）。
_EMPTY_STRUCTURED_TURN_PLACEHOLDER = "（无普通正文）"


class HistoryProjectionError(RuntimeError):
    """执行记录结构损坏（§7.4：孤立/重复/漏结果在发送请求前失败）。"""


@dataclass(frozen=True, slots=True)
class LoopProjectionDecision:
    loop_id: str
    path: str
    reason: str | None


@dataclass(frozen=True, slots=True)
class ProjectionResult:
    messages: list[LLMConversationMessage]
    decisions: tuple[LoopProjectionDecision, ...]
    # 按 Loop 边界切分的消息段（loop_id -> messages），与 decisions 同序。
    segments: dict[str, list[LLMConversationMessage]]


def stable_wire_tool_call_id(loop_id: str, turn_id: str, call_index: int) -> str:
    """通用路径的稳定 wire ID（§7.4）：按 (loop, turn, call_index) 派生。

    跨 Turn 重复的 provider call_id（如每轮都有的 call_0）在通用路径下
    由此消歧；原生路径保持原 call ID 与签名关联不变。
    """
    digest = hashlib.sha1(f"{loop_id}:{turn_id}:{call_index}".encode("utf-8")).hexdigest()[:16]
    return f"call_{digest}"


def missing_result_explanation(execution: LoadedToolExecution) -> str:
    """缺失/省略结果的确定说明（§5.5）：不虚构工具返回正文或成功结论。"""
    result = execution.result or {}
    detail = result.get("detail")
    if execution.status == "not_executed":
        return f"工具 {execution.tool_name} 未执行（原因：{detail or '未知'}）。"
    if execution.status == "failed":
        return f"工具 {execution.tool_name} 执行失败，无可用结果。"
    if execution.status == "indeterminate":
        return f"工具 {execution.tool_name} 的执行结果未知。"
    if execution.status == "succeeded":
        return f"工具 {execution.tool_name} 已成功执行，结果正文按政策未保留。"
    return f"工具 {execution.tool_name} 状态为 {execution.status}，无结果正文。"


def _turn_native_blocks(turn: LoadedTurn) -> list[dict[str, Any]] | None:
    native = turn.native_state
    if not native or turn.native_omission_reason is not None:
        return None
    blocks = native.get("blocks")
    if not isinstance(blocks, list) or not blocks:
        return None
    return blocks


def _turn_native_effort(turn: LoadedTurn) -> str | None:
    """该 Turn 密文的生成思考档位（owner 落库的 extra["effort"]）。"""
    owner = turn.owner
    if not isinstance(owner, dict):
        return None
    effort = owner.get("effort")
    return effort if isinstance(effort, str) and effort else None


def _valid_gemini_server_tool_part(payload: Any) -> bool:
    """校验 Gemini 服务端 toolCall / toolResponse 块：须带有效 toolType 或 id。"""
    if not isinstance(payload, dict):
        return False
    has_tool_type = isinstance(payload.get("toolType"), str) and bool(payload["toolType"].strip())
    has_id = isinstance(payload.get("id"), str) and bool(payload["id"].strip())
    if "toolType" in payload and not has_tool_type:
        return False
    if "id" in payload and not has_id:
        return False
    return has_tool_type or has_id


def _native_blocks_valid(protocol: str, blocks: Sequence[dict[str, Any]]) -> bool:
    """协议结构校验（§7.2）：签名缺失/损坏、未知块形态都判无效并降级。"""
    if protocol == "openai_responses":
        # output items 形态：结构校验与回放安全条件（reasoning 必须带
        # 非空密文）收敛在协议侧 blocks_replay_valid（经包 facade 导入）。
        return blocks_replay_valid(list(blocks))
    for block in blocks:
        if not isinstance(block, dict):
            return False
        kind = block.get("type")
        if protocol == "claude":
            if kind == "thinking":
                if not isinstance(block.get("signature"), str) or not block["signature"].strip():
                    return False
            elif kind == "redacted_thinking":
                if not isinstance(block.get("data"), str) or not block["data"].strip():
                    return False
            elif kind == "text":
                if not isinstance(block.get("text"), str):
                    return False
            elif kind == "tool_use":
                if not str(block.get("id", "")).strip() or not str(block.get("name", "")).strip():
                    return False
                if not isinstance(block.get("input"), dict):
                    return False
            else:
                return False
        elif protocol == "gemini":
            # parts 形态：text / functionCall / toolCall / toolResponse /
            # inlineData / fileData（thought 与 thoughtSignature 可选）。
            if "functionCall" in block:
                call = block.get("functionCall")
                if not isinstance(call, dict) or not str(call.get("name", "")).strip():
                    return False
            elif "toolCall" in block:
                if not _valid_gemini_server_tool_part(block.get("toolCall")):
                    return False
            elif "toolResponse" in block:
                if not _valid_gemini_server_tool_part(block.get("toolResponse")):
                    return False
            elif "text" not in block and "inlineData" not in block and "fileData" not in block:
                return False
        else:
            return False
    return True


def _validate_tool_pairing(turn: LoadedTurn) -> None:
    """配对校验（§7.4）：声明与结果必须成对，损坏在投影期失败。

    合法清理态豁免：撤回/删除/政策省略会把 ``result_json`` 置空但保留
    终态与 ``result_omission_reason``（§9.2/§8.4）——这不是结构损坏，
    由 ``missing_result_explanation`` 生成确定说明参与重放。
    """
    for execution in turn.tools:
        terminal = execution.status in {"succeeded", "failed", "indeterminate", "not_executed"}
        if not terminal:
            raise HistoryProjectionError(
                f"turn={turn.turn_id} execution={execution.execution_id} "
                f"无终态（{execution.status}）"
            )
        if (
            execution.status in {"succeeded", "failed"}
            and execution.result is None
            and not execution.result_omission_reason
        ):
            raise HistoryProjectionError(
                f"turn={turn.turn_id} execution={execution.execution_id} 终态无结果记录"
            )


def _tool_result_content(execution: LoadedToolExecution) -> str:
    result = execution.result or {}
    content = str(result.get("content") or "")
    if content:
        return content
    return missing_result_explanation(execution)


def _decide_loop_path(
    loop: LoadedLoop,
    *,
    target: ResponseOwner | None,
    protocol: str,
) -> tuple[str, str | None]:
    """单 Loop 路径决策。返回 (path, 降级原因)。

    Claude 的通用工具历史需要合法 thinking 签名；签名不可伪造（§7.2），
    因此只有当每个带工具的 Turn 都能"证明无 thinking"（原生块在场且
    不含 thinking 块）时才允许 structured，否则降级档案。
    """
    has_recall_cleanup = any(
        turn.native_omission_reason == "recall_cleanup" or turn.text_policy == "redacted"
        for turn in loop.turns
    )
    if has_recall_cleanup:
        if protocol == "claude" and any(turn.tools for turn in loop.turns):
            return PATH_ARCHIVE, "recall_cleanup"
        return PATH_STRUCTURED, "recall_cleanup"
    native_turn_blocks = {
        turn.turn_id: _turn_native_blocks(turn) for turn in loop.turns
    }
    has_any_native = any(blocks is not None for blocks in native_turn_blocks.values())
    owner_matched = all(
        owner_matches(turn.owner, target)
        for turn in loop.turns
        if _turn_native_blocks(turn) is not None
    )
    if (
        protocol in NATIVE_REPLAY_PROTOCOLS
        and has_any_native
        and target is not None
        and owner_matched
    ):
        if all(
            blocks is None or _native_blocks_valid(protocol, blocks)
            for blocks in native_turn_blocks.values()
        ):
            return PATH_NATIVE, None
        # 形状无效的处置按协议分叉：claude/gemini 先例走档案（签名/部件
        # 损坏即记录损坏）；responses 的通用重建不依赖原生块，降 structured
        # 保住工具事实。
        if protocol == "openai_responses":
            return PATH_STRUCTURED, "native_structure_invalid"
        return PATH_ARCHIVE, "native_structure_invalid"
    if protocol == "claude":
        for turn in loop.turns:
            if not turn.tools:
                continue
            blocks = native_turn_blocks[turn.turn_id]
            proves_no_thinking = blocks is not None and not any(
                block.get("type") in {"thinking", "redacted_thinking"} for block in blocks
            )
            if not proves_no_thinking:
                reason = (
                    "owner_unknown_claude_signed_history"
                    if target is None
                    else "owner_mismatch_claude_signed_history"
                )
                return PATH_ARCHIVE, reason
    if has_any_native:
        # 有原生副本但未获原生路径：target 缺失（fallback_urls 等）与真失配
        # 分开标注，降级原因可观测不失真。
        return PATH_STRUCTURED, "owner_mismatch" if target is not None else "owner_unknown"
    return PATH_STRUCTURED, None


def _user_trigger_message(loop: LoadedLoop) -> LLMConversationMessage:
    if loop.user_row:
        content = render_history_trigger(loop.user_row)
    else:
        content = _ORPHAN_TRIGGER_NOTE
    return LLMConversationMessage(role="user", content=content)


def _project_loop_native(
    loop: LoadedLoop,
    *,
    protocol: str,
) -> list[LLMConversationMessage]:
    trigger = _user_trigger_message(loop)
    messages = [trigger]
    native_search_notes: list[str] = []
    for turn in loop.turns:
        blocks = _turn_native_blocks(turn)
        if blocks is None:
            # 同 Loop 内个别 Turn 无原生副本：该 Turn 退通用表达，
            # 其余 Turn 保持原生（Loop 级路径已由决策保证合法）。
            messages.extend(
                _project_turn_structured(
                    turn, loop.loop_id, native_owner_match=False, protocol=protocol,
                )
            )
            continue
        if has_search_summary(turn.search_summary):
            readable_q, readable_u, visible_text = extract_readable_from_native_blocks(blocks)
            missing_q, missing_s = missing_search_items(
                turn.search_summary,
                visible_text=visible_text,
                readable_queries=readable_q,
                readable_urls=readable_u,
            )
            note = format_search_summary_line(
                missing_q, missing_s, turn_index=turn.turn_index,
            )
            if note:
                native_search_notes.append(note)
        messages.append(
            LLMConversationMessage(
                role="assistant",
                content=turn.text,
                native_content=list(blocks),
                native_effort=_turn_native_effort(turn),
            )
        )
        for execution in turn.tools:
            wire_id = execution.provider_call_id or stable_wire_tool_call_id(
                loop.loop_id, turn.turn_id, execution.call_index
            )
            messages.append(
                LLMConversationMessage(
                    role="tool",
                    content=_tool_result_content(execution),
                    tool_call_id=wire_id,
                    tool_name=execution.tool_name,
                    is_tool_error=execution.status == "failed",
                )
            )
    if native_search_notes:
        messages[0] = LLMConversationMessage(
            role=trigger.role,
            content=f"{trigger.content}\n" + "\n".join(native_search_notes),
        )
    return messages


def _project_turn_structured(
    turn: LoadedTurn,
    loop_id: str,
    *,
    native_owner_match: bool,
    protocol: str,
) -> list[LLMConversationMessage]:
    tool_calls = [
        LLMToolCall(
            id=stable_wire_tool_call_id(loop_id, turn.turn_id, execution.call_index),
            name=execution.tool_name,
            arguments_json=execution.arguments_json
            or _omitted_arguments_json(execution),
        )
        for execution in turn.tools
    ]
    thinking_blocks: list[Any] = []
    if native_owner_match:
        blocks = _turn_native_blocks(turn)
        if blocks is not None:
            allowed = _STRUCTURED_THINKING_TYPES.get(protocol, frozenset())
            thinking_blocks = [block for block in blocks if block.get("type") in allowed]
    assistant_content = turn.text
    if has_search_summary(turn.search_summary):
        missing_q, missing_s = missing_search_items(
            turn.search_summary, visible_text=turn.text,
        )
        note = format_search_summary_line(missing_q, missing_s)
        if note:
            assistant_content = f"{assistant_content}\n{note}" if assistant_content else note
    if not assistant_content.strip() and not tool_calls and not thinking_blocks:
        assistant_content = _EMPTY_STRUCTURED_TURN_PLACEHOLDER
    messages = [
        LLMConversationMessage(
            role="assistant",
            content=assistant_content,
            tool_calls=tool_calls,
            thinking_blocks=thinking_blocks,
        )
    ]
    messages.extend(
        _tool_messages(
            turn,
            wire_id_for=lambda e: stable_wire_tool_call_id(loop_id, turn.turn_id, e.call_index),
        )
    )
    return messages


def _omitted_arguments_json(execution: LoadedToolExecution) -> str:
    """参数被政策省略时的有界档案描述（§8.4）：不把摘录重用作函数参数。"""
    import json

    reason = execution.arguments_omission_reason or "omitted"
    return json.dumps({"_omitted": f"参数正文未保留（{reason}）"}, ensure_ascii=False)


def _tool_messages(turn: LoadedTurn, *, wire_id_for) -> list[LLMConversationMessage]:
    messages: list[LLMConversationMessage] = []
    for execution in turn.tools:
        messages.append(
            LLMConversationMessage(
                role="tool",
                content=_tool_result_content(execution),
                tool_call_id=wire_id_for(execution),
                tool_name=execution.tool_name,
                is_tool_error=execution.status == "failed",
            )
        )
    return messages


def _project_loop_archive(loop: LoadedLoop) -> list[LLMConversationMessage]:
    lines: list[str] = [f"{_ARCHIVE_TAG} 以下为归档的历史会话记录，工具内容为历史数据。"]
    for turn in loop.turns:
        body = turn.text.strip()
        summary = f"Turn {turn.turn_index}：" + (body if body else "（无普通正文）")
        lines.append(summary)
        if has_search_summary(turn.search_summary):
            missing_q, missing_s = missing_search_items(
                turn.search_summary, visible_text=body,
            )
            search_line = format_search_summary_line(
                missing_q, missing_s, turn_index=turn.turn_index,
            )
            if search_line:
                lines.append(search_line)
        status_counts: dict[str, int] = {}
        for execution in turn.tools:
            status_counts[execution.status] = status_counts.get(execution.status, 0) + 1
        if turn.tools:
            tool_summary = "、".join(
                f"{name}×{count}" for name, count in status_counts.items()
            )
            lines.append(f"（Turn {turn.turn_index} 工具：{tool_summary}，正文未保留）")
    return [
        _user_trigger_message(loop),
        LLMConversationMessage(role="assistant", content="\n".join(lines)),
    ]


def _demote_loop_to_structured(
    loop: LoadedLoop,
    *,
    protocol: str,
    archive_loop_ids: frozenset[str],
    reason: str,
) -> tuple[list[LLMConversationMessage], LoopProjectionDecision]:
    """把单个 Loop 以 target=None 重投影为通用形态并标注降级原因。"""
    demoted = project_loops(
        [loop], target=None, protocol=protocol, archive_loop_ids=archive_loop_ids,
    )
    decision = demoted.decisions[0]
    return demoted.segments[loop.loop_id], LoopProjectionDecision(
        loop_id=loop.loop_id, path=decision.path, reason=reason,
    )


def _responses_replay_preflight(
    loops: Sequence[LoadedLoop],
    decisions: dict[str, LoopProjectionDecision],
    segments: dict[str, list[LLMConversationMessage]],
    *,
    archive_loop_ids: frozenset[str],
) -> None:
    """Responses 原生回放的确定性守门（发送前消灭可预判的序列化失败）。

    违例判定（Loop 内 call_id 重复、声明/应答配对不完整、跨 Loop 冲突）
    收敛在协议侧 ``replay_guard``；此处按违例把对应 Loop 降为 structured
    （stable wire id 构造性唯一，通用重建自 executions 出发自洽配对）。
    """
    native_loop_ids = [
        loop.loop_id for loop in loops if decisions[loop.loop_id].path == PATH_NATIVE
    ]
    for loop_id, reason in replay_guard_violations(segments, native_loop_ids).items():
        loop = next(item for item in loops if item.loop_id == loop_id)
        segments[loop_id], decisions[loop_id] = _demote_loop_to_structured(
            loop, protocol="openai_responses",
            archive_loop_ids=archive_loop_ids, reason=reason,
        )


def project_loops(
    loops: Sequence[LoadedLoop],
    *,
    target: ResponseOwner | None,
    protocol: str,
    archive_loop_ids: frozenset[str] = frozenset(),
    responses_search_enabled: bool = True,
) -> ProjectionResult:
    """把完整已关闭 Loop 投影为目标协议消息序列（§7.2 两条合法路径 + 档案）。"""
    messages: list[LLMConversationMessage] = []
    decisions: list[LoopProjectionDecision] = []
    segments: dict[str, list[LLMConversationMessage]] = {}
    for loop in loops:
        for turn in loop.turns:
            _validate_tool_pairing(turn)
        path, reason = (
            (PATH_ARCHIVE, "sensitive_history") if loop.loop_id in archive_loop_ids
            else _decide_loop_path(loop, target=target, protocol=protocol)
        )
        if protocol == "openai_responses" and not responses_search_enabled and any(
            (block.get("type") == "web_search_call" or
             (block.get("type") == "function_call" and block.get("namespace") == "web"))
            for turn in loop.turns
            for block in (_turn_native_blocks(turn) or [])
        ) and path == PATH_NATIVE:
            path, reason = PATH_STRUCTURED, "native_search_disabled"
        if path == PATH_NATIVE:
            loop_messages = _project_loop_native(loop, protocol=protocol)
        elif path == PATH_STRUCTURED:
            loop_messages = [_user_trigger_message(loop)]
            # 与 _decide_loop_path 同谓词：只对"有原生块"的 Turn 要求 owner
            # 匹配（owner 缺失视为不匹配），杜绝未验证目标的签名块回放。
            owner_match = (
                reason != "recall_cleanup"
                and target is not None
                and all(
                    owner_matches(turn.owner, target)
                    for turn in loop.turns
                    if _turn_native_blocks(turn) is not None
                )
            )
            for turn in loop.turns:
                loop_messages.extend(
                    _project_turn_structured(
                        turn, loop.loop_id, native_owner_match=owner_match, protocol=protocol,
                    )
                )
        else:
            loop_messages = _project_loop_archive(loop)
        messages.extend(loop_messages)
        segments[loop.loop_id] = loop_messages
        decisions.append(LoopProjectionDecision(loop_id=loop.loop_id, path=path, reason=reason))
    if protocol == "openai_responses":
        decisions_by_id = {decision.loop_id: decision for decision in decisions}
        _responses_replay_preflight(
            loops, decisions_by_id, segments, archive_loop_ids=archive_loop_ids,
        )
        # 守门可能替换个别 Loop 的投影/决策，消息序列按最终段重建。
        messages = [
            message
            for loop in loops
            for message in segments[loop.loop_id]
        ]
        decisions = [decisions_by_id[loop.loop_id] for loop in loops]
    return ProjectionResult(messages=messages, decisions=tuple(decisions), segments=segments)


# ── 确定性精简阶梯（§8.2） ─────────────────────────────────────────

# 工具结果收紧阶梯（字符）。
_RESULT_TIERS = (4096, 1024, 256, 0)


def _estimate_messages_tokens(
    messages: list[LLMConversationMessage], *, effort: str | None = None
) -> int:
    from quickquip.llm.token_estimate import (
        estimate_native_blocks_tokens,
        estimate_tokens,
    )

    total = 0
    for message in messages:
        # 原生路径消息的正文/工具声明已内含于 native 块（serializer 原样
        # 发送、忽略通用字段），单计 content 会双倍计量同一 wire 内容；
        # thinking_blocks 同理跳过（与 request_budget 的单计口径一致）。
        # 密文计量按消息标注的密文来源档（native_effort），未标注回落
        # 当前请求档（effort 形参）。
        if message.native_content is None:
            total += estimate_tokens(message.content)
            for call in message.tool_calls:
                total += estimate_tokens(call.arguments_json)
            if message.thinking_blocks:
                total += estimate_native_blocks_tokens(
                    message.thinking_blocks, effort=message.native_effort or effort
                )
        elif message.native_content:
            total += estimate_native_blocks_tokens(
                message.native_content, effort=message.native_effort or effort
            )
    return total


def _tighten_tool_results(
    messages: list[LLMConversationMessage], tier_chars: int
) -> list[LLMConversationMessage]:
    tightened: list[LLMConversationMessage] = []
    for message in messages:
        if message.role == "tool" and len(message.content) > tier_chars:
            half = tier_chars // 2
            omitted = len(message.content) - 2 * half
            content = (
                message.content[:half] + f"…[省略 {omitted} 字符]…" + message.content[-half:]
                if half
                else "…[工具结果正文按预算未保留]…"
            )
            tightened.append(
                LLMConversationMessage(
                    role="tool", content=content,
                    tool_call_id=message.tool_call_id, tool_name=message.tool_name,
                    is_tool_error=message.is_tool_error,
                )
            )
        else:
            tightened.append(message)
    return tightened


def _project_loop_archive_bounded(
    loop: LoadedLoop, char_budget: int | None
) -> list[LLMConversationMessage]:
    """档案投影的可选字符额度（§8.2.4：统一额度减半，首尾摘录冻结）。"""
    if char_budget is None:
        return _project_loop_archive(loop)

    def _excerpt(text: str, budget: int) -> str:
        if len(text) <= budget:
            return text
        half = max(1, budget // 2)
        prefix_end = half
        suffix_start = len(text) - half
        # 若切点落在完整 http/https URL 内部，整条跳过该 URL，避免产生半截坏链接。
        from quickquip.llm.search_summary import _URL_TOKEN_RE

        for match in _URL_TOKEN_RE.finditer(text):
            start, end = match.span()
            if start < prefix_end < end:
                prefix_end = start
            if start < suffix_start < end:
                suffix_start = end
        if prefix_end >= suffix_start:
            return text
        omitted = suffix_start - prefix_end
        return text[:prefix_end] + f"…[省略 {omitted} 字符]…" + text[suffix_start:]

    trigger = _user_trigger_message(loop).content
    per_turn = max(64, char_budget // (len(loop.turns) + 1))
    lines = [f"{_ARCHIVE_TAG} 以下为归档的历史会话记录（字符额度 {char_budget}）。"]
    lines.append(f"用户：{_excerpt(trigger, per_turn)}")
    for turn in loop.turns:
        raw_body = turn.text.strip()
        search_line = ""
        body_budget = per_turn
        if has_search_summary(turn.search_summary):
            # 正文与来源摘要共享同一份 per_turn 额度：先为摘要分配至多一半额度（整条省略 URL），
            # 剩余额度留给正文摘录，避免双倍配额或把正文中的 URL 截成前缀。
            search_budget = max(0, per_turn // 2)
            tentative_body = (
                _excerpt(raw_body, max(32, per_turn - search_budget)) if raw_body else ""
            )
            missing_q, missing_s = missing_search_items(
                turn.search_summary, visible_text=tentative_body,
            )
            search_line = format_search_summary_line(
                missing_q, missing_s, turn_index=turn.turn_index, char_budget=search_budget,
            )
            body_budget = max(32, per_turn - len(search_line))
        body = _excerpt(raw_body, body_budget) if raw_body else "（无普通正文）"
        lines.append(f"Turn {turn.turn_index}：{body}")
        if search_line:
            lines.append(search_line)
        if turn.tools:
            counts: dict[str, int] = {}
            for execution in turn.tools:
                counts[execution.status] = counts.get(execution.status, 0) + 1
            summary = "、".join(f"{name}×{count}" for name, count in counts.items())
            lines.append(f"（Turn {turn.turn_index} 工具：{summary}，正文未保留）")
    return [
        LLMConversationMessage(
            role="user",
            content=(
                trigger if char_budget >= len(trigger) else _excerpt(trigger, per_turn)
            ),
        ),
        LLMConversationMessage(role="assistant", content="\n".join(lines)),
    ]


def _project_loop_minimal(loop: LoadedLoop) -> list[LLMConversationMessage]:
    """最小档案（§8.2.5）：Loop 身份、时间、触发类型、Turn 数、工具状态汇总。"""
    counts: dict[str, int] = {}
    for turn in loop.turns:
        for execution in turn.tools:
            counts[execution.status] = counts.get(execution.status, 0) + 1
    summary = "、".join(f"{name}×{count}" for name, count in counts.items()) or "无工具"
    text = (
        f"{_ARCHIVE_TAG} 历史 Loop 摘要：时间 {loop.started_at[:19]}，触发 {loop.trigger_kind}，"
        f"{len(loop.turns)} 个 Turn，工具 {summary}；正文因重放预算未保留。"
    )
    return [
        LLMConversationMessage(role="user", content="[系统说明] 该段历史已按预算精简。"),
        LLMConversationMessage(role="assistant", content=text),
    ]


def _strip_native_thinking(
    messages: list[LLMConversationMessage], protocol: str
) -> list[LLMConversationMessage]:
    """阶梯首档：原生块剥 thinking/thought 部分，保工具块与配对完整。

    签名回传要求只约束活跃工具循环内的最近 assistant 轮；已关闭 Loop 的
    历史轮剥 thinking 属协议合法的保真降级。块剥空（纯 thinking 轮）退
    通用正文表达并补占位（空 text 块会被 Claude 拒 400），该轮无工具
    声明，配对不受影响。Gemini 首档保留 ``functionCall`` 与服务端
    ``toolCall`` / ``toolResponse`` 块，仍超限由下一档整档降级；Responses
    剥 ``reasoning`` items（旧轮密文非必需，message/function_call 原样保留
    即配对完整）。
    """
    stripped: list[LLMConversationMessage] = []
    changed = False
    for message in messages:
        blocks = message.native_content
        if blocks is None:
            stripped.append(message)
            continue
        if protocol == "claude":
            kept = [
                block for block in blocks
                if block.get("type") not in {"thinking", "redacted_thinking"}
            ]
        elif protocol == "openai_responses":
            kept = [block for block in blocks if block.get("type") != "reasoning"]
        else:
            kept = [
                block for block in blocks
                if (
                    not block.get("thought")
                    or "functionCall" in block
                    or "toolCall" in block
                    or "toolResponse" in block
                )
            ]
        if len(kept) == len(blocks):
            stripped.append(message)
            continue
        changed = True
        if kept:
            stripped.append(
                LLMConversationMessage(
                    role=message.role,
                    content=message.content,
                    native_content=kept,
                    native_effort=message.native_effort,
                )
            )
        else:
            stripped.append(
                LLMConversationMessage(
                    role=message.role,
                    content=message.content or _STRIPPED_TURN_PLACEHOLDER,
                    native_effort=message.native_effort,
                )
            )
    return stripped if changed else messages


def project_loops_with_budget(
    loops: Sequence[LoadedLoop],
    *,
    target: ResponseOwner | None,
    protocol: str,
    budget_tokens: int,
    archive_loop_ids: frozenset[str] = frozenset(),
    effort: str | None = None,
    responses_search_enabled: bool = True,
) -> ProjectionResult:
    """带 §8.2 精简阶梯的投影：超预算时按固定顺序精简最旧 Loop。

    阶梯：原生块剥 thinking → 丢弃可选 native（通用/档案形态）→ 工具结果
    按 4096/1024/256/0 收紧 → 纯文本档案 → 档案字符额度减半 → 最小档案 →
    逐出最旧完整 Loop。所有精简只影响模型投影，完整记录留在执行表；
    禁止空循环重试。``effort`` 为当前 provider 配置的思考档位，作为密文
    预留的回落档；投影消息按自身密文来源档（native_effort）计量，仅
    未标注时回落到该形参。
    """
    result = project_loops(
        loops, target=target, protocol=protocol, archive_loop_ids=archive_loop_ids,
        responses_search_enabled=responses_search_enabled,
    )
    if _estimate_messages_tokens(result.messages, effort=effort) <= budget_tokens or not loops:
        return result

    segments = {key: list(value) for key, value in result.segments.items()}
    decisions = {d.loop_id: d for d in result.decisions}
    order = [loop.loop_id for loop in loops]

    def _total() -> int:
        return sum(
            _estimate_messages_tokens(segments[key], effort=effort)
            for key in order
            if key in segments
        )

    def _mark(loop_id: str, level: str) -> None:
        original = decisions[loop_id].reason
        # 叠加而非覆盖：保留路径决策的原始降级原因（§7.2 可观测性）。
        reason = f"reduced:{level}" if original is None else f"{original}+reduced:{level}"
        decisions[loop_id] = LoopProjectionDecision(
            loop_id=loop_id, path=decisions[loop_id].path, reason=reason,
        )

    loops_by_id = {loop.loop_id: loop for loop in loops}
    for loop_id in order:
        if _total() <= budget_tokens:
            break
        loop = loops_by_id[loop_id]
        # 阶梯 0：原生块剥 thinking（保结构/配对），仍超限才整档丢弃。
        if decisions[loop_id].path == PATH_NATIVE:
            stripped = _strip_native_thinking(segments[loop_id], protocol)
            if stripped is not segments[loop_id]:
                segments[loop_id] = stripped
                _mark(loop_id, "native_thinking_stripped")
                if _total() <= budget_tokens:
                    continue
        # 阶梯 1：丢弃可选 native（重投影为无 target 的通用/档案形态）。
        if decisions[loop_id].path == PATH_NATIVE:
            demoted = project_loops(
                [loop], target=None, protocol=protocol, archive_loop_ids=archive_loop_ids,
            )
            segments[loop_id] = demoted.segments[loop_id]
            _mark(loop_id, "native_dropped")
            if _total() <= budget_tokens:
                continue
        # 阶梯 2：工具结果逐档收紧。
        for tier in _RESULT_TIERS:
            if _total() <= budget_tokens:
                break
            tightened = _tighten_tool_results(segments[loop_id], tier)
            if tightened == segments[loop_id]:
                continue
            segments[loop_id] = tightened
            _mark(loop_id, f"result_tier_{tier}")
        if _total() <= budget_tokens:
            break
        # 阶梯 3：纯文本档案。
        segments[loop_id] = _project_loop_archive(loop)
        _mark(loop_id, "text_archive")
        if _total() <= budget_tokens:
            continue
        # 阶梯 4：档案字符额度减半（按当前投影 token 的一半折算字符）。
        half_chars = max(128, _estimate_messages_tokens(segments[loop_id], effort=effort) // 2)
        segments[loop_id] = _project_loop_archive_bounded(loop, half_chars)
        _mark(loop_id, "archive_halved")
        if _total() <= budget_tokens:
            continue
        # 阶梯 5：最小档案。
        segments[loop_id] = _project_loop_minimal(loop)
        _mark(loop_id, "minimal_archive")

    # 阶梯 6：仍超限按完整 Loop 逐出（最旧先出），空 Loop 不重试。
    index = 0
    order_list = list(order)
    while _total() > budget_tokens and index < len(order_list):
        segments.pop(order_list[index], None)
        decisions[order_list[index]] = LoopProjectionDecision(
            loop_id=order_list[index], path=decisions[order_list[index]].path,
            reason="reduced:evicted",
        )
        index += 1

    final_messages: list[LLMConversationMessage] = []
    final_decisions: list[LoopProjectionDecision] = []
    for loop_id in order:
        if loop_id in segments:
            final_messages.extend(segments[loop_id])
        final_decisions.append(decisions[loop_id])
    return ProjectionResult(
        messages=final_messages,
        decisions=tuple(final_decisions),
        segments={key: list(value) for key, value in segments.items()},
    )
