from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import datetime
from typing import Any, Callable, Optional

from quickquip.chat.config import CONTEXT_REPLY_RULES
from quickquip.chat.reply_probability import (
    PROBABILITY_CHECKED,
    resolve_probability,
    roll_reply,
)
from quickquip.chat.text_rules import (
    build_rule_context,
    is_rule_match_allowed,
    preview_reply_template,
    render_rule_reply,
    select_reply_template,
)
from quickquip.common.json_utils import extract_json_object
from quickquip.llm.provider.scheduler import CallPriority, provider_call_priority
from quickquip.llm.usage import usage_scope

logger = logging.getLogger(__name__)

# (rule_name, group_id, text) → (trigger_bool, expires_at_ts)
_LLM_JUDGE_CACHE: dict[tuple[str, str, str], tuple[bool, float]] = {}
_LLM_JUDGE_CACHE_TTL_SECONDS = 60.0
_LLM_JUDGE_CACHE_MAX = 512


def _llm_cache_get(key: tuple[str, str, str]) -> Optional[bool]:
    entry = _LLM_JUDGE_CACHE.get(key)
    if entry is None:
        return None
    value, expires_at = entry
    if time.time() >= expires_at:
        _LLM_JUDGE_CACHE.pop(key, None)
        return None
    return value


def _llm_cache_set(key: tuple[str, str, str], value: bool, ttl: float) -> None:
    if len(_LLM_JUDGE_CACHE) >= _LLM_JUDGE_CACHE_MAX:
        now_ts = time.time()
        for k, (_, exp) in list(_LLM_JUDGE_CACHE.items()):
            if exp <= now_ts:
                _LLM_JUDGE_CACHE.pop(k, None)
        if len(_LLM_JUDGE_CACHE) >= _LLM_JUDGE_CACHE_MAX:
            _LLM_JUDGE_CACHE.pop(next(iter(_LLM_JUDGE_CACHE)), None)
    _LLM_JUDGE_CACHE[key] = (value, time.time() + ttl)


# ═══════════════════════════════════════════════════════════════════
# 预编译正则与优先级顺序（recompile_patterns() 支持热重载后就地重建）
# ═══════════════════════════════════════════════════════════════════
_COMPILED_CONTEXT_PATTERNS: list[list[re.Pattern[str]]] = []
_COMPILED_CONTEXT_CONDITIONS: list[list[re.Pattern[str]]] = []
_PRIORITY_ORDER: list[int] = []


def recompile_patterns() -> None:
    compiled_patterns = [
        [re.compile(p) for p in rule.get("patterns", [])]
        for rule in CONTEXT_REPLY_RULES
    ]
    compiled_conditions = [
        [re.compile(c) for c in rule.get("context_conditions", [])]
        for rule in CONTEXT_REPLY_RULES
    ]
    order = sorted(
        range(len(CONTEXT_REPLY_RULES)),
        key=lambda idx: (-int(CONTEXT_REPLY_RULES[idx].get("priority", 0)), idx),
    )
    _COMPILED_CONTEXT_PATTERNS[:] = compiled_patterns
    _COMPILED_CONTEXT_CONDITIONS[:] = compiled_conditions
    _PRIORITY_ORDER[:] = order
    for idx, rule in enumerate(CONTEXT_REPLY_RULES):
        if (
            rule.get("type", "regex_context") == "regex_context"
            and not _COMPILED_CONTEXT_CONDITIONS[idx]
        ):
            logger.warning(
                "context rule %s 是 regex_context 但未配置 context_conditions，该规则将不会触发",
                rule.get("name", f"#{idx}"),
            )


recompile_patterns()


def _iter_priority_indices() -> list[int]:
    if len(_PRIORITY_ORDER) == len(CONTEXT_REPLY_RULES):
        return _PRIORITY_ORDER
    return sorted(
        range(len(CONTEXT_REPLY_RULES)),
        key=lambda idx: (-int(CONTEXT_REPLY_RULES[idx].get("priority", 0)), idx),
    )


def _match_any(patterns: list[re.Pattern[str]], text: str) -> re.Match | None:
    for p in patterns:
        m = p.search(text)
        if m:
            return m
    return None


def _check_regex_context(
    conditions: list[re.Pattern[str]],
    recent_messages: list[dict[str, str]],
    context_window: int,
) -> bool:
    """本地历史判定：在最近 N 条消息中搜索 context_conditions。空条件视为不放行。"""
    if not conditions:
        return False
    window = (
        recent_messages[-context_window:]
        if len(recent_messages) > context_window
        else recent_messages
    )
    for msg in window:
        if _match_any(conditions, msg.get("text", "")):
            return True
    return False


async def _check_llm_context(
    rule: dict,
    current_text: str,
    recent_messages: list[dict[str, str]],
    llm_service: Any,
    timeout: float = 2.0,
    group_id: int | str | None = None,
) -> bool:
    """
    微型 LLM 判定：用超短 prompt 做 yes/no。
    全程带 asyncio.wait_for 超时保护，防止阻塞。
    结果按 (rule_name, group_id, text) 短期缓存，降低常见触发词的重复调用。
    """
    if llm_service is None:
        return False

    rule_name = str(rule.get("name", ""))
    cache_ttl = float(rule.get("llm_cache_ttl", _LLM_JUDGE_CACHE_TTL_SECONDS))
    cache_key = (rule_name, str(group_id) if group_id is not None else "", current_text)
    cached = _llm_cache_get(cache_key)
    if cached is not None:
        return cached

    judge_prompt = str(rule.get("llm_judge_prompt", "")).strip()
    if not judge_prompt:
        judge_prompt = (
            "请根据最近群聊记录判断：当前消息的语境是否适合触发该回复规则？"
            '只输出 JSON：{"trigger": true/false}'
        )

    history_lines = [
        f"{msg.get('sender_name', '某人')}: {msg.get('text', '')}"
        for msg in recent_messages[-10:]
    ]
    history_text = "\n".join(history_lines)

    full_prompt = (
        f"{judge_prompt}\n\n"
        f"最近群聊记录：\n{history_text}\n\n"
        f"当前消息：{current_text}\n\n"
        '请只回复一个 JSON 对象：{"trigger": true} 或 {"trigger": false}'
    )

    try:
        with (
            provider_call_priority(CallPriority.PASSIVE),
            usage_scope(
                "context_rule_judge", group_id=str(group_id) if group_id is not None else None,
            ),
        ):
            # max_tokens 缺省沿用 [triggers.quick_judge] 配置：
            # reasoning 模型需要足够预算容纳思考链后才有可见正文。
            result = await asyncio.wait_for(
                llm_service.quick_judge_detailed(full_prompt),
                timeout=timeout,
            )
    except asyncio.TimeoutError:
        logger.warning("LLM context judge timeout for rule %s", rule.get("name"))
        return False
    except Exception:
        logger.exception("LLM context judge failed for rule %s", rule.get("name"))
        return False

    if result.outcome != "ok":
        # length/empty 是 reasoning 耗尽输出预算的预期形态，按不触发处理；
        # provider_error 等技术失败同样 fail-closed，均不缓存、留待下条消息重判。
        if result.outcome == "provider_error":
            logger.warning(
                "LLM context judge provider error for rule %s: %s",
                rule.get("name"),
                result.to_diagnostic(),
            )
        else:
            logger.info(
                "LLM context judge indeterminate for rule %s: %s",
                rule.get("name"),
                result.to_diagnostic(),
            )
        return False

    try:
        data = extract_json_object(result.text)
        result_bool = bool(data.get("trigger", False))
    except Exception:
        logger.warning(
            "LLM context judge unparsable for rule %s: %s",
            rule.get("name"),
            result.to_diagnostic(),
        )
        return False

    _llm_cache_set(cache_key, result_bool, cache_ttl)
    return result_bool


async def match_context_rule(
    text: str,
    user_id: int | str,
    sender_name: str,
    recent_messages: list[dict[str, str]],
    now: Optional[datetime] = None,
    llm_service: Any = None,
    group_id: int | str | None = None,
    is_enabled: Callable[[str], bool] | None = None,
) -> Optional[dict]:
    """
    语境感知规则匹配入口。
    按优先级降序执行：开关过滤 → 快筛(patterns + 黑名单) → 概率掷骰 →
    语境判定(regex/llm) → 命中即停。
    """
    if not CONTEXT_REPLY_RULES:
        return None

    base_context = build_rule_context(user_id, sender_name, now=now)

    for rule_index in _iter_priority_indices():
        rule = CONTEXT_REPLY_RULES[rule_index]
        rule_name = str(rule["name"])
        if is_enabled is not None and not is_enabled(rule_name):
            continue

        compiled_patterns = _COMPILED_CONTEXT_PATTERNS[rule_index]
        current_match = None
        for compiled in compiled_patterns:
            candidate = compiled.search(text)
            if candidate and is_rule_match_allowed(rule, candidate):
                current_match = candidate
                break
        if current_match is None:
            continue

        rate_limit_key = rule.get("rate_limit_key", rule_name)
        if not roll_reply(
            rate_limit_key, rule, identity=rule_name, group_id=group_id
        ):
            # 概率未掷中：跳过这条规则，也不再花费 regex/LLM 语境判定成本
            continue

        context_window = int(rule.get("context_window", 5))
        rule_type = rule.get("type", "regex_context")
        context_ok = False

        if rule_type == "llm_context":
            timeout = float(rule.get("llm_timeout", 2.0))
            context_ok = await _check_llm_context(
                rule, text, recent_messages, llm_service, timeout=timeout, group_id=group_id
            )
        else:
            conditions = _COMPILED_CONTEXT_CONDITIONS[rule_index]
            context_ok = _check_regex_context(conditions, recent_messages, context_window)

        if not context_ok:
            continue

        context = {**base_context, **current_match.groupdict()}
        template = select_reply_template(rule)
        return {
            "rule_name": rule_name,
            "rate_limit_key": rate_limit_key,
            "reply": render_rule_reply(template, context, current_match),
            "trigger_kind": "rule",
            "trigger_reason": f"语境规则匹配：{rule_name}",
            "context": context,
            "priority": int(rule.get("priority", 0)),
            PROBABILITY_CHECKED: True,
        }

    return None


def inspect_context_rules(
    text: str,
    user_id: int | str = "0",
    sender_name: str = "测试用户",
    recent_messages: list[dict[str, str]] | None = None,
    *,
    now: Optional[datetime] = None,
    is_enabled: Callable[[str], bool] | None = None,
    shadowed_by_earlier_stage: bool = False,
) -> list[dict]:
    """只读诊断：返回所有首筛命中的语境规则判定轨迹（不调用 LLM、不修改掷骰状态）。"""
    if not CONTEXT_REPLY_RULES:
        return []

    messages = recent_messages or []
    base_context = build_rule_context(user_id, sender_name, now=now)
    traces: list[dict] = []
    winner_found = shadowed_by_earlier_stage

    for rule_index in _iter_priority_indices():
        rule = CONTEXT_REPLY_RULES[rule_index]
        rule_name = str(rule["name"])
        rule_type = str(rule.get("type", "regex_context"))
        rate_limit_key = str(rule.get("rate_limit_key", rule_name))
        priority = int(rule.get("priority", 0))
        probability = resolve_probability(rate_limit_key, rule)

        raw_match: re.Match | None = None
        allowed_match: re.Match | None = None
        matched_pattern = ""
        for compiled in _COMPILED_CONTEXT_PATTERNS[rule_index]:
            candidate = compiled.search(text)
            if not candidate:
                continue
            if raw_match is None:
                raw_match = candidate
                matched_pattern = compiled.pattern
            if is_rule_match_allowed(rule, candidate):
                allowed_match = candidate
                matched_pattern = compiled.pattern
                break

        if raw_match is None:
            continue

        enabled = True if is_enabled is None else bool(is_enabled(rule_name))
        captures = {
            "positional": list(raw_match.groups()),
            "named": dict(raw_match.groupdict()),
        }
        reply_preview: str | None = None

        if not enabled:
            status = "disabled"
            reason = "该规则在当前群已禁用"
        elif allowed_match is None:
            status = "blocked_group"
            reason = "命中捕获组黑名单"
        elif probability <= 0.0:
            status = "zero_probability"
            reason = "有效触发概率为 0"
        elif rule_type == "llm_context":
            context = {**base_context, **allowed_match.groupdict()}
            reply_preview = render_rule_reply(
                preview_reply_template(rule), context, allowed_match
            )
            if winner_found:
                status = "shadowed"
                reason = "被更高优先级的规则抢占（不会触发 LLM 判定）"
            else:
                status = "llm_judge_required"
                reason = "首筛命中，实际运行将由 LLM 语境判定决定是否触发（试跑不消耗 LLM）"
        else:
            context_window = int(rule.get("context_window", 5))
            conditions = _COMPILED_CONTEXT_CONDITIONS[rule_index]
            if not _check_regex_context(conditions, messages, context_window):
                status = "context_unmet"
                reason = f"最近 {context_window} 条历史消息未命中 context_conditions"
            else:
                context = {**base_context, **allowed_match.groupdict()}
                reply_preview = render_rule_reply(
                    preview_reply_template(rule), context, allowed_match
                )
                if not winner_found:
                    status = "matched"
                    reason = (
                        "语境条件命中（按优先级胜出）"
                        if probability >= 1.0
                        else f"语境条件命中（按优先级胜出，实际触发受概率 {probability:.2f} 控制）"
                    )
                    winner_found = True
                else:
                    status = "shadowed"
                    reason = "被更高优先级的规则抢占"

        traces.append(
            {
                "category": "context_rule",
                "rule_type": rule_type,
                "rule_name": rule_name,
                "priority": priority,
                "rate_limit_key": rate_limit_key,
                "probability": probability,
                "matched_pattern": matched_pattern,
                "captures": captures,
                "status": status,
                "reason": reason,
                "reply_preview": reply_preview,
            }
        )

    return traces
