"""时区猜测回复决策：结构化正则识别、排除语境过滤、目标时刻选择与文案模板。

该模块拥有规则链兜底环节「时区作息」的全部领域决策（配置读取、触发词分类、
rate_limit_key、trigger_reason、回复文案模板）。返回 dict 的键集合与文案
措辞是规则链契约，改动需同步检查消费方（message_pipeline.resolve_reply、
rate_limit 规则配置）。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import logging
import random
import re
from typing import Callable
from zoneinfo import ZoneInfo

from quickquip.chat import config as chat_config
from quickquip.chat.config import BEIJING_TIMEZONE, BEIJING_TIME_FORMAT
from quickquip.chat.reply_probability import resolve_probability
from quickquip.chat.timezone_data import TimezoneConfig
from quickquip.chat.timezones import find_best_timezones

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _CompiledTimezonePatterns:
    source: TimezoneConfig
    wake: tuple[re.Pattern[str], ...]
    sleep: tuple[re.Pattern[str], ...]
    exclude: tuple[re.Pattern[str], ...]


_COMPILED_CACHE: _CompiledTimezonePatterns | None = None


def _compile_for(cfg: TimezoneConfig) -> _CompiledTimezonePatterns:
    return _CompiledTimezonePatterns(
        source=cfg,
        wake=tuple(re.compile(p) for p in cfg.wake_patterns),
        sleep=tuple(re.compile(p) for p in cfg.sleep_patterns),
        exclude=tuple(re.compile(p) for p in cfg.exclude_patterns),
    )


def recompile_patterns() -> None:
    global _COMPILED_CACHE
    _COMPILED_CACHE = _compile_for(chat_config.TIMEZONE_CONFIG)


def _get_compiled(cfg: TimezoneConfig) -> _CompiledTimezonePatterns:
    global _COMPILED_CACHE
    if _COMPILED_CACHE is not None and _COMPILED_CACHE.source == cfg:
        return _COMPILED_CACHE
    compiled = _compile_for(cfg)
    if cfg == chat_config.TIMEZONE_CONFIG:
        _COMPILED_CACHE = compiled
    return compiled


recompile_patterns()


def _first_match(patterns: tuple[re.Pattern[str], ...], text: str) -> re.Pattern[str] | None:
    for pattern in patterns:
        if pattern.search(text):
            return pattern
    return None


def detect_kind(text: str, *, config: TimezoneConfig | None = None) -> str | None:
    cfg = config or chat_config.TIMEZONE_CONFIG
    normalized = text.strip()
    if not normalized or len(normalized) > cfg.max_message_length:
        return None

    compiled = _get_compiled(cfg)
    if _first_match(compiled.exclude, normalized) is not None:
        return None

    wake_hit = _first_match(compiled.wake, normalized) is not None
    sleep_hit = _first_match(compiled.sleep, normalized) is not None
    if wake_hit and sleep_hit:
        # 同句同时出现起睡关键词（如“早安晚安”）视为歧义，不误猜。
        return None
    if wake_hit:
        return "wake"
    if sleep_hit:
        return "sleep"
    return None


def _render_template(
    templates: tuple[str, ...],
    *,
    now_cst: datetime,
    sender_name: str,
    primary: str,
    second: str,
    third: str,
    action: str,
    deterministic: bool = False,
) -> str:
    template = templates[0] if deterministic or len(templates) == 1 else random.choice(templates)
    context = {
        "current_time": now_cst.strftime(BEIJING_TIME_FORMAT),
        "sender_name": sender_name,
        "primary": primary,
        "second": second,
        "third": third,
        "action": action,
    }
    try:
        return template.format(**context)
    except (KeyError, ValueError, IndexError, AttributeError) as exc:
        logger.warning("timezone template format failed (%s): %r", exc, template)
        return (
            f"现在是北京时间{context['current_time']}，"
            f"位于{primary}的@{sender_name} 要{action}了。"
            f"TA也有可能在{second}或{third}。"
        )


def build_timezone_reply(
    text: str,
    sender_name: str = "这位朋友",
    now: datetime | None = None,
    *,
    config: TimezoneConfig | None = None,
    ignore_enabled: bool = False,
):
    cfg = config or chat_config.TIMEZONE_CONFIG
    if not ignore_enabled and not cfg.enabled:
        return None

    kind = detect_kind(text, config=cfg)
    if not kind:
        return None

    now_cst = now or datetime.now(ZoneInfo(BEIJING_TIMEZONE))

    if kind == "wake":
        target = cfg.wake_target
        action = "起床"
        rate_limit_key = "timezone_wake"
        templates = cfg.wake_templates
    else:
        target = cfg.sleep_target
        action = "睡觉"
        rate_limit_key = "timezone_sleep"
        templates = cfg.sleep_templates

    candidates = find_best_timezones(
        now_cst, target, limit=3, selection=cfg.city_selection
    )
    if len(candidates) < 3:
        return None

    reply = _render_template(
        templates,
        now_cst=now_cst,
        sender_name=sender_name,
        primary=candidates[0]["city_zh"],
        second=candidates[1]["city_zh"],
        third=candidates[2]["city_zh"],
        action=action,
    )

    return {
        "reply": reply,
        "rate_limit_key": rate_limit_key,
        "kind": kind,
        "rule_name": rate_limit_key,
        "trigger_kind": "rule",
        "trigger_reason": f"时区作息关键词触发：{action}",
    }


def inspect_timezone_reply(
    text: str,
    sender_name: str = "测试用户",
    *,
    now: datetime | None = None,
    config: TimezoneConfig | None = None,
    is_enabled: Callable[[str], bool] | None = None,
    shadowed_by_earlier_stage: bool = False,
) -> dict:
    """只读诊断：解释作息检测对当前消息的完整判定结果（不修改任何状态）。"""
    cfg = config or chat_config.TIMEZONE_CONFIG
    normalized = text.strip()
    if not cfg.enabled:
        return {
            "category": "timezone",
            "enabled": False,
            "status": "global_disabled",
            "reason": (
                "作息检测全局未启用（可在 chat_rules.toml 的 [timezone] "
                "设置 enabled = true 开启）"
            ),
            "rule_name": None,
            "kind": None,
            "reply_preview": None,
        }
    if not normalized:
        return {
            "category": "timezone",
            "enabled": True,
            "status": "no_match",
            "reason": "空消息",
            "rule_name": None,
            "kind": None,
            "reply_preview": None,
        }
    if len(normalized) > cfg.max_message_length:
        return {
            "category": "timezone",
            "enabled": True,
            "status": "too_long",
            "reason": f"消息长度 {len(normalized)} 超过阈值 {cfg.max_message_length}",
            "rule_name": None,
            "kind": None,
            "reply_preview": None,
        }

    compiled = _get_compiled(cfg)
    excluded_pat = _first_match(compiled.exclude, normalized)
    if excluded_pat is not None:
        return {
            "category": "timezone",
            "enabled": True,
            "status": "excluded",
            "reason": f"命中排除语境规则：{excluded_pat.pattern}",
            "rule_name": None,
            "kind": None,
            "reply_preview": None,
        }

    wake_pat = _first_match(compiled.wake, normalized)
    sleep_pat = _first_match(compiled.sleep, normalized)
    if wake_pat and sleep_pat:
        return {
            "category": "timezone",
            "enabled": True,
            "status": "ambiguous",
            "reason": "同时命中起床与睡觉模式，按歧义跳过",
            "rule_name": None,
            "kind": None,
            "reply_preview": None,
        }
    if not wake_pat and not sleep_pat:
        return {
            "category": "timezone",
            "enabled": True,
            "status": "no_match",
            "reason": "未命中任何起床/睡觉触发模式",
            "rule_name": None,
            "kind": None,
            "reply_preview": None,
        }

    kind = "wake" if wake_pat else "sleep"
    rule_name = "timezone_wake" if kind == "wake" else "timezone_sleep"
    matched_pattern = (wake_pat or sleep_pat).pattern
    action = "起床" if kind == "wake" else "睡觉"
    target = cfg.wake_target if kind == "wake" else cfg.sleep_target
    templates = cfg.wake_templates if kind == "wake" else cfg.sleep_templates
    probability = resolve_probability(rule_name)

    now_cst = now or datetime.now(ZoneInfo(BEIJING_TIMEZONE))
    candidates = find_best_timezones(now_cst, target, limit=3, selection="deterministic")
    reply_preview = (
        _render_template(
            templates,
            now_cst=now_cst,
            sender_name=sender_name,
            primary=candidates[0]["city_zh"],
            second=candidates[1]["city_zh"],
            third=candidates[2]["city_zh"],
            action=action,
            deterministic=True,
        )
        if len(candidates) >= 3
        else None
    )

    if is_enabled is not None and not is_enabled(rule_name):
        status = "disabled"
        reason = f"该群已禁用 {rule_name}"
    elif probability <= 0.0:
        status = "zero_probability"
        reason = "有效触发概率为 0"
    elif shadowed_by_earlier_stage:
        status = "shadowed"
        reason = "被前置规则（文本/语境/接龙）抢占"
    else:
        status = "matched"
        reason = (
            f"命中作息检测（{action}）"
            if probability >= 1.0
            else f"命中作息检测（{action}，实际触发受概率 {probability:.2f} 控制）"
        )

    return {
        "category": "timezone",
        "enabled": True,
        "status": status,
        "reason": reason,
        "rule_name": rule_name,
        "kind": kind,
        "rate_limit_key": rule_name,
        "probability": probability,
        "matched_pattern": matched_pattern,
        "reply_preview": reply_preview,
    }
