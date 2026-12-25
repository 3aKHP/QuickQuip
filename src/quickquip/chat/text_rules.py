from __future__ import annotations

import logging
import random
import re
from datetime import datetime
from typing import Callable, Optional
from zoneinfo import ZoneInfo

from quickquip.chat.config import BEIJING_TIMEZONE, BEIJING_TIME_FORMAT, TEXT_REPLY_RULES
from quickquip.chat.reply_probability import (
    PROBABILITY_CHECKED,
    resolve_probability,
    roll_reply,
)

logger = logging.getLogger(__name__)

# Pre-compiled regex patterns & priority order; rebuilt in-place by recompile_patterns()
# so holders of these module-level lists see updates after config/chat_rules.toml is reloaded.
_COMPILED_PATTERNS: list[list[re.Pattern[str]]] = []
_PRIORITY_ORDER: list[int] = []


def recompile_patterns() -> None:
    compiled = [
        [re.compile(p) for p in rule["patterns"]]
        for rule in TEXT_REPLY_RULES
    ]
    order = sorted(
        range(len(TEXT_REPLY_RULES)),
        key=lambda idx: (-int(TEXT_REPLY_RULES[idx].get("priority", 0)), idx),
    )
    _COMPILED_PATTERNS[:] = compiled
    _PRIORITY_ORDER[:] = order


recompile_patterns()


def build_rule_context(
    user_id: int | str, sender_name: str, now: Optional[datetime] = None
) -> dict:
    current_dt = now or datetime.now(ZoneInfo(BEIJING_TIMEZONE))
    return {
        "current_time": current_dt.strftime(BEIJING_TIME_FORMAT),
        "user_id": str(user_id),
        "sender_name": sender_name,
    }


def replace_regex_groups(template: str, match: re.Match) -> str:
    def repl(group_match: re.Match) -> str:
        group_index = int(group_match.group(1))
        try:
            return match.group(group_index) or ""
        except IndexError:
            return ""

    return re.sub(r"\$(\d+)", repl, template)


def select_reply_template(rule: dict) -> str:
    templates = rule.get("reply_templates")
    if not templates:
        return rule["reply_template"]
    weights = [t.get("weight", 1) for t in templates]
    chosen = random.choices(templates, weights=weights, k=1)[0]
    return chosen["template"]


def preview_reply_template(rule: dict) -> str:
    templates = rule.get("reply_templates")
    if not templates:
        return rule["reply_template"]
    return templates[0]["template"]


_TEMPLATE_TOKEN_RE = re.compile(r"\{\{|\}\}|\{([a-zA-Z_][a-zA-Z0-9_]*)\}|\$(\d+)")


def render_rule_reply(template: str, context: dict, match: re.Match) -> str:
    """单遍占位符替换：捕获组与上下文变量互不二次解析，防止格式化注入。"""

    def repl(token: re.Match) -> str:
        raw = token.group(0)
        if raw == "{{":
            return "{"
        if raw == "}}":
            return "}"
        var_name = token.group(1)
        if var_name is not None:
            if var_name in context:
                return str(context[var_name])
            return raw
        group_index = int(token.group(2))
        try:
            return match.group(group_index) or ""
        except IndexError:
            return ""

    return _TEMPLATE_TOKEN_RE.sub(repl, template)


def is_rule_match_allowed(rule: dict, match: re.Match) -> bool:
    blocked_groups = rule.get("blocked_groups", {})
    for group_index, blocked_values in blocked_groups.items():
        try:
            group_value = match.group(int(group_index))
        except IndexError:
            continue
        if group_value in blocked_values:
            return False

    blocked_named_groups = rule.get("blocked_named_groups", {})
    for group_name, blocked_values in blocked_named_groups.items():
        group_value = match.groupdict().get(group_name)
        if group_value in blocked_values:
            return False

    return True


def _iter_priority_indices() -> list[int]:
    if len(_PRIORITY_ORDER) == len(TEXT_REPLY_RULES):
        return _PRIORITY_ORDER
    return sorted(
        range(len(TEXT_REPLY_RULES)),
        key=lambda idx: (-int(TEXT_REPLY_RULES[idx].get("priority", 0)), idx),
    )


def match_text_rule(
    text: str,
    user_id: int | str,
    sender_name: str,
    now: Optional[datetime] = None,
    group_id: int | str | None = None,
    is_enabled: Callable[[str], bool] | None = None,
) -> Optional[dict]:
    base_context = build_rule_context(user_id, sender_name, now=now)

    for rule_index in _iter_priority_indices():
        rule = TEXT_REPLY_RULES[rule_index]
        rule_name = str(rule["name"])
        if is_enabled is not None and not is_enabled(rule_name):
            continue

        # 先收敛到该规则的单次命中（含黑名单过滤），再按优先级降序掷骰并早停：
        # 高优先级规则命中且掷中后立刻返回，避免低优先级规则空耗掷骰状态。
        match = None
        for compiled in _COMPILED_PATTERNS[rule_index]:
            candidate = compiled.search(text)
            if candidate and is_rule_match_allowed(rule, candidate):
                match = candidate
                break
        if match is None:
            continue

        rate_limit_key = rule.get("rate_limit_key", rule_name)
        if not roll_reply(
            rate_limit_key, rule, identity=rule_name, group_id=group_id
        ):
            # 概率未掷中：这条规则本次沉默，跳过它让低优先级规则继续竞争
            continue

        context = {**base_context, **match.groupdict()}
        template = select_reply_template(rule)
        return {
            "rule_name": rule_name,
            "rate_limit_key": rate_limit_key,
            "reply": render_rule_reply(template, context, match),
            "trigger_kind": "rule",
            "trigger_reason": f"文本规则匹配：{rule_name}",
            "context": context,
            "priority": int(rule.get("priority", 0)),
            PROBABILITY_CHECKED: True,
        }

    return None


def inspect_text_rules(
    text: str,
    user_id: int | str = "0",
    sender_name: str = "测试用户",
    *,
    now: Optional[datetime] = None,
    is_enabled: Callable[[str], bool] | None = None,
) -> list[dict]:
    """只读诊断：返回所有正则命中的文本规则及其判定状态（不修改掷骰/限流状态）。"""
    base_context = build_rule_context(user_id, sender_name, now=now)
    traces: list[dict] = []
    winner_found = False

    for rule_index in _iter_priority_indices():
        rule = TEXT_REPLY_RULES[rule_index]
        rule_name = str(rule["name"])
        rate_limit_key = str(rule.get("rate_limit_key", rule_name))
        priority = int(rule.get("priority", 0))
        probability = resolve_probability(rate_limit_key, rule)

        raw_match: re.Match | None = None
        allowed_match: re.Match | None = None
        matched_pattern = ""
        for compiled in _COMPILED_PATTERNS[rule_index]:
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

        if not enabled:
            status = "disabled"
            reason = "该规则在当前群已禁用"
            reply_preview = None
        elif allowed_match is None:
            status = "blocked_group"
            reason = "命中捕获组黑名单"
            reply_preview = None
        elif probability <= 0.0:
            status = "zero_probability"
            reason = "有效触发概率为 0"
            reply_preview = None
        else:
            context = {**base_context, **allowed_match.groupdict()}
            reply_preview = render_rule_reply(
                preview_reply_template(rule), context, allowed_match
            )
            if not winner_found:
                status = "matched"
                reason = (
                    "命中（按优先级胜出）"
                    if probability >= 1.0
                    else f"命中（按优先级胜出，实际触发受概率 {probability:.2f} 控制）"
                )
                winner_found = True
            else:
                status = "shadowed"
                reason = "被更高优先级的规则抢占"

        traces.append(
            {
                "category": "text_rule",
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
