from __future__ import annotations

from dataclasses import dataclass
import logging
import math
import re
import string
import tomllib

from quickquip.chat.timezone_data import (
    DEFAULT_SLEEP_TARGET,
    DEFAULT_WAKE_TARGET,
    REGION_ZH as REGION_ZH,
    TZ_PART_ZH as TZ_PART_ZH,
    TimezoneConfig,
    parse_timezone_config,
)
from quickquip.common.constants import BEIJING_TIMEZONE as BEIJING_TIMEZONE  # noqa: F401 — re-export 保持兼容
from quickquip.common.paths import CHAT_RULES_TOML_PATH

logger = logging.getLogger(__name__)


class ChatRulesValidationError(ValueError):
    """chat_rules.toml 语义校验失败（保留全部错误项，供日志与 Web Admin 展示）。"""

    def __init__(self, errors: list[str]):
        self.errors = list(errors)
        super().__init__("; ".join(self.errors))


@dataclass(frozen=True)
class ParsedChatRulesState:
    """经过完整校验与预编译检查的 chat_rules 配置快照。"""

    rate_limit_rules: dict[str, dict]
    text_rules: list[dict]
    context_rules: list[dict]
    chain_games: list[dict]
    timezone: TimezoneConfig


def normalize_probability(raw: object, label: str) -> float | None:
    """校验概率字段：合法值钳制到 [0, 1]，非法值（含 NaN）告警并视为未配置。

    返回 None 表示未配置（沿用上层默认），由读取方决定回退顺序。
    NaN 与任何数比较恒为 False，若不显式拦截会绕过钳制并静默永久沉默。
    """
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        logger.warning("%s 的 probability = %r 不是数字，按未配置处理", label, raw)
        return None
    value = float(raw)
    if math.isnan(value) or math.isinf(value):
        logger.warning("%s 的 probability = %r 不是有限数，按未配置处理", label, raw)
        return None
    if value < 0.0 or value > 1.0:
        logger.warning("%s 的 probability = %r 超出 [0, 1]，已钳制", label, raw)
        value = min(1.0, max(0.0, value))
    return value


def normalize_suppress_after_hit(raw: object, label: str) -> int:
    """校验防连发字段：非负整数（整数值 float 宽容接受），非法值告警并按 0（关闭）处理。"""
    if raw is None:
        return 0
    if isinstance(raw, float) and raw.is_integer():
        raw = int(raw)
    if isinstance(raw, bool) or not isinstance(raw, int):
        logger.warning("%s 的 suppress_after_hit = %r 不是整数，按关闭处理", label, raw)
        return 0
    if raw < 0:
        logger.warning("%s 的 suppress_after_hit = %r 为负，已按 0 处理", label, raw)
        return 0
    return raw


def normalize_pity_step(raw: object, label: str) -> float:
    """校验保底步进字段：非负有限数（含 NaN 拦截），非法值告警并按 0（关闭）处理。"""
    if raw is None:
        return 0.0
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        logger.warning("%s 的 pity_step = %r 不是数字，按关闭处理", label, raw)
        return 0.0
    value = float(raw)
    if math.isnan(value) or math.isinf(value):
        logger.warning("%s 的 pity_step = %r 不是有限数，按关闭处理", label, raw)
        return 0.0
    if value < 0.0:
        logger.warning("%s 的 pity_step = %r 为负，已按 0 处理", label, raw)
        return 0.0
    return value


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _validate_format_template(template: str, label: str, errors: list[str]) -> None:
    try:
        for _, field_name, _, _ in string.Formatter().parse(template):
            if field_name is None:
                continue
            if field_name == "" or field_name.isdigit():
                errors.append(
                    f"{label} 不支持位置占位符 {{{field_name}}}，请使用命名变量或 $1"
                )
                return
    except ValueError as exc:
        errors.append(f"{label} 模板格式无效（{template!r}）：{exc}")


def _validate_blocked_groups(rule: dict, label: str, errors: list[str]) -> None:
    blocked_groups = rule.get("blocked_groups")
    if blocked_groups is not None:
        if not isinstance(blocked_groups, dict):
            errors.append(f"{label}.blocked_groups 须为表（dict）")
        else:
            for idx_key, values in blocked_groups.items():
                try:
                    parsed_idx = int(idx_key)
                except (TypeError, ValueError):
                    errors.append(f"{label}.blocked_groups 的键 {idx_key!r} 须为整数捕获组号")
                else:
                    if parsed_idx < 0:
                        errors.append(
                            f"{label}.blocked_groups 的键 {idx_key!r} 须为非负整数捕获组号"
                        )
                if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
                    errors.append(f"{label}.blocked_groups[{idx_key!r}] 须为字符串列表")

    blocked_named = rule.get("blocked_named_groups")
    if blocked_named is not None:
        if not isinstance(blocked_named, dict):
            errors.append(f"{label}.blocked_named_groups 须为表（dict）")
        else:
            for group_name, values in blocked_named.items():
                if not isinstance(group_name, str) or not group_name:
                    errors.append(f"{label}.blocked_named_groups 的键须为非空字符串")
                if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
                    errors.append(f"{label}.blocked_named_groups[{group_name!r}] 须为字符串列表")


def _validate_reply_templates(rule: dict, label: str, errors: list[str]) -> None:
    has_single = "reply_template" in rule and rule["reply_template"] is not None
    has_multi = "reply_templates" in rule and rule["reply_templates"] is not None
    if not has_single and not has_multi:
        errors.append(f"{label} 须配置 reply_template 或 reply_templates")
        return
    if has_single:
        if not isinstance(rule["reply_template"], str):
            errors.append(f"{label}.reply_template 须为字符串")
        else:
            _validate_format_template(rule["reply_template"], f"{label}.reply_template", errors)
    if has_multi:
        templates = rule["reply_templates"]
        if not isinstance(templates, list) or not templates:
            errors.append(f"{label}.reply_templates 须为非空列表")
        else:
            for idx, entry in enumerate(templates):
                if not isinstance(entry, dict) or not isinstance(entry.get("template"), str):
                    errors.append(f"{label}.reply_templates[{idx}] 须包含字符串 template")
                    continue
                _validate_format_template(
                    entry["template"], f"{label}.reply_templates[{idx}].template", errors
                )
                weight = entry.get("weight", 1)
                if not _is_number(weight) or float(weight) <= 0 or not math.isfinite(float(weight)):
                    errors.append(f"{label}.reply_templates[{idx}].weight 须为正数")


def _validate_pattern_list(patterns: object, label: str, errors: list[str]) -> None:
    if not isinstance(patterns, list) or not patterns:
        errors.append(f"{label} 须为非空正则字符串列表")
        return
    for idx, pattern in enumerate(patterns):
        if not isinstance(pattern, str) or not pattern:
            errors.append(f"{label}[{idx}] 须为非空字符串")
            continue
        try:
            re.compile(pattern)
        except re.error as exc:
            errors.append(f"{label}[{idx}] 正则语法错误（{pattern!r}）：{exc}")


def _validate_common_rule(
    raw_rule: object,
    section: str,
    idx: int,
    seen_names: set[str],
    errors: list[str],
) -> dict | None:
    label = f"{section}[{idx}]"
    if not isinstance(raw_rule, dict):
        errors.append(f"{label} 须为表（dict）")
        return None
    rule = dict(raw_rule)
    name = rule.get("name")
    if not isinstance(name, str) or not name.strip():
        errors.append(f"{label}.name 须为非空字符串")
        name_label = label
    else:
        name = name.strip()
        rule["name"] = name
        name_label = f"{section}.{name}"
        if name in seen_names:
            errors.append(f"{name_label} 规则名重复：{name!r}")
        seen_names.add(name)

    _validate_pattern_list(rule.get("patterns"), f"{name_label}.patterns", errors)
    _validate_reply_templates(rule, name_label, errors)
    _validate_blocked_groups(rule, name_label, errors)

    priority = rule.get("priority", 0)
    if not _is_int(priority):
        errors.append(f"{name_label}.priority 须为整数")
    else:
        rule["priority"] = int(priority)

    probability = normalize_probability(rule.get("probability"), name_label)
    if probability is not None:
        rule["probability"] = probability
    else:
        rule.pop("probability", None)

    return rule


BEIJING_TIME_FORMAT = "%Y-%m-%d %H:%M"

# 短期最近消息上下文窗口（秒）：RecentMessageBuffer 的 TTL 与唤醒相关性判定
# 使用的 BotMessageCache TTL 共用同一来源，两侧不允许静默漂移。
RECENT_CONTEXT_TTL_SECONDS = 30 * 60

# 保留旧常量名以兼容外部导入；作息检测现行配置由 TIMEZONE_CONFIG 承载。
WAKE_WORDS = {"起床", "早安", "醒了", "睡醒了", "起了", "苏醒"}
SLEEP_WORDS = {"晚安", "睡觉", "睡了", "睡啦", "困了", "眠了"}
WAKE_TARGET = DEFAULT_WAKE_TARGET
SLEEP_TARGET = DEFAULT_SLEEP_TARGET

RATE_LIMIT_WINDOW_SECONDS = 60
# scope="global" 的规则把所有群 + 私聊合并到同一个桶里按用户限流，用来保护
# 外部 API（LLM、搜索、爬虫）和其他跨会话共享资源；不写 scope 时默认为 "group"，
# 表示按群独立分桶，群 A 的触发不占用群 B 的预算。
_BUILTIN_RATE_LIMIT_RULES: dict[str, dict] = {
    "timezone_wake": {"global_limit": 3, "user_limit": 1},
    "timezone_sleep": {"global_limit": 3, "user_limit": 1},
    # 显式 LLM 对话按群独立分桶（私聊按 private:{uid} 分桶），并发削峰由 ScopeGate
    # 与 Provider 并发调度器承担，此处保留群级防洪与单人防刷上限。
    "llm_chat": {"global_limit": 24, "user_limit": 4, "scope": "group"},
    "sts_turmfluch": {"global_limit": 6, "user_limit": 3, "scope": "global"},
    "sts_defectify": {"global_limit": 6, "user_limit": 3, "scope": "global"},
    # 被动「xxx了」：按群分桶、强限频，保持"偶发荒诞乱入"而非刷屏
    "sts_card_le": {"global_limit": 3, "user_limit": 1},
    "audio_gen": {"global_limit": 10, "user_limit": 2, "scope": "global"},
    "music_gen": {"global_limit": 4, "user_limit": 1, "scope": "global"},
    "asr_voice": {"global_limit": 10, "user_limit": 3, "window": 60},
    "tieba_random_post": {"global_limit": 6, "user_limit": 3, "scope": "global"},
    "web_search": {"global_limit": 6, "user_limit": 3, "scope": "global"},
    "repeat_follow_read": {"global_limit": 8, "user_limit": 3},
    "repeat_trim_last": {"global_limit": 8, "user_limit": 3},
    "repeat_same_user_warning": {"global_limit": 4, "user_limit": 2},
    "good_girl_chain_entry": {"global_limit": 20, "user_limit": 10},
    "game_interaction": {"global_limit": 30, "user_limit": 15},
    "emoji_pin": {"global_limit": 30, "user_limit": 15, "scope": "group"},
    "awakening_extend": {"global_limit": 6, "user_limit": 3, "scope": "global"},
    "awakening_interest": {"global_limit": 6, "user_limit": 3, "scope": "global"},
    "awakening_fallback": {"global_limit": 3, "user_limit": 1, "scope": "global"},
    "awakening_boredom": {"global_limit": 3, "user_limit": 1, "scope": "global"},
    "awakening_relevance": {"global_limit": 6, "user_limit": 3, "scope": "global"},
    "awakening_qa": {"global_limit": 6, "user_limit": 3, "scope": "global"},
    "scheduled_llm": {"global_limit": 6, "user_limit": 6, "window": 60},
    "profile": {"global_limit": 4, "user_limit": 1, "window": 120},
    "find": {"global_limit": 12, "user_limit": 4, "window": 60},
    "sticker_collect": {"global_limit": 12, "user_limit": 4, "scope": "group", "window": 60},
    "member_profile_write": {"global_limit": 8, "user_limit": 2, "scope": "group", "window": 60},
    "member_self_edit": {"global_limit": 10, "user_limit": 2, "scope": "group", "window": 60},
}

RATE_LIMIT_RULES: dict[str, dict] = dict(_BUILTIN_RATE_LIMIT_RULES)

TEXT_REPLY_RULES: list[dict] = []
CONTEXT_REPLY_RULES: list[dict] = []
CHAIN_GAME_CONFIGS: list[dict] = []
TIMEZONE_CONFIG: TimezoneConfig = TimezoneConfig()
LAST_LOAD_ERROR: str | None = None


def validate_and_compile_chat_rules(raw_data: dict) -> ParsedChatRulesState:
    """完整校验并规范化 chat_rules.toml 数据，不修改任何全局状态。"""
    if not isinstance(raw_data, dict):
        raise ChatRulesValidationError(["chat_rules 根节点须为 TOML 表"])

    errors: list[str] = []

    # 1. [rate_limit_rules]
    new_rate_limits = dict(_BUILTIN_RATE_LIMIT_RULES)
    raw_limits = raw_data.get("rate_limit_rules", {})
    if not isinstance(raw_limits, dict):
        errors.append("rate_limit_rules 须为表（dict）")
        raw_limits = {}
    for key, entry in raw_limits.items():
        if not isinstance(entry, dict):
            errors.append(f"rate_limit_rules.{key} 须为表（dict）")
            continue
        merged = dict(entry)
        for limit_field in ("global_limit", "user_limit"):
            if limit_field not in merged:
                errors.append(
                    f"rate_limit_rules.{key} 缺少 {limit_field}（覆写/新建桶需把配额字段写全）"
                )
            elif not _is_int(merged[limit_field]) or merged[limit_field] < 0:
                errors.append(f"rate_limit_rules.{key}.{limit_field} 须为非负整数")
        if "window" in merged:
            window = merged["window"]
            if not _is_number(window) or float(window) <= 0 or not math.isfinite(float(window)):
                errors.append(f"rate_limit_rules.{key}.window 须为正数")
        if "scope" in merged and merged["scope"] not in ("group", "global"):
            errors.append(f"rate_limit_rules.{key}.scope 须为 'group' 或 'global'")

        probability = normalize_probability(merged.get("probability"), f"rate_limit_rules.{key}")
        if probability is not None:
            merged["probability"] = probability
        else:
            merged.pop("probability", None)
        suppress_after_hit = normalize_suppress_after_hit(
            merged.get("suppress_after_hit"), f"rate_limit_rules.{key}"
        )
        if suppress_after_hit > 0:
            merged["suppress_after_hit"] = suppress_after_hit
        else:
            merged.pop("suppress_after_hit", None)
        pity_step = normalize_pity_step(merged.get("pity_step"), f"rate_limit_rules.{key}")
        if pity_step > 0.0:
            merged["pity_step"] = pity_step
        else:
            merged.pop("pity_step", None)
        new_rate_limits[key] = merged

    seen_rule_names: set[str] = set()

    # 2. [[rules]]
    new_text_rules: list[dict] = []
    raw_rules = raw_data.get("rules", [])
    if not isinstance(raw_rules, list):
        errors.append("rules 须为列表")
        raw_rules = []
    for idx, raw_rule in enumerate(raw_rules):
        rule = _validate_common_rule(raw_rule, "rules", idx, seen_rule_names, errors)
        if rule is not None:
            new_text_rules.append(rule)

    # 3. [[context_rules]]
    new_context_rules: list[dict] = []
    raw_ctx = raw_data.get("context_rules", [])
    if not isinstance(raw_ctx, list):
        errors.append("context_rules 须为列表")
        raw_ctx = []
    for idx, raw_rule in enumerate(raw_ctx):
        rule = _validate_common_rule(raw_rule, "context_rules", idx, seen_rule_names, errors)
        if rule is None:
            continue
        name_label = f"context_rules.{rule.get('name', f'#{idx}')}"
        rule_type = rule.get("type", "regex_context")
        if rule_type not in ("regex_context", "llm_context"):
            errors.append(f"{name_label}.type 须为 'regex_context' 或 'llm_context'")
        if "context_window" in rule:
            cw = rule["context_window"]
            if not _is_int(cw) or cw <= 0:
                errors.append(f"{name_label}.context_window 须为正整数")
        if rule_type == "regex_context":
            conditions = rule.get("context_conditions", [])
            if not isinstance(conditions, list):
                errors.append(f"{name_label}.context_conditions 须为正则字符串列表")
            else:
                for c_idx, cond in enumerate(conditions):
                    if not isinstance(cond, str) or not cond:
                        errors.append(f"{name_label}.context_conditions[{c_idx}] 须为非空字符串")
                        continue
                    try:
                        re.compile(cond)
                    except re.error as exc:
                        errors.append(
                            f"{name_label}.context_conditions[{c_idx}] "
                            f"正则语法错误（{cond!r}）：{exc}"
                        )
        elif rule_type == "llm_context":
            prompt = rule.get("llm_judge_prompt")
            if not isinstance(prompt, str) or not prompt.strip():
                errors.append(
                    f"{name_label}.llm_judge_prompt 不能为空（llm_context 须提供判定提示词）"
                )
            if "llm_timeout" in rule:
                lt = rule["llm_timeout"]
                if not _is_number(lt) or float(lt) <= 0 or not math.isfinite(float(lt)):
                    errors.append(f"{name_label}.llm_timeout 须为正数")
            if "llm_cache_ttl" in rule:
                ttl = rule["llm_cache_ttl"]
                if not _is_number(ttl) or float(ttl) < 0 or not math.isfinite(float(ttl)):
                    errors.append(f"{name_label}.llm_cache_ttl 须为非负数")
        new_context_rules.append(rule)

    # 4. [[chain_games]]
    new_chain_games: list[dict] = []
    seen_chain_names: set[str] = set()
    raw_chains = raw_data.get("chain_games", [])
    if not isinstance(raw_chains, list):
        errors.append("chain_games 须为列表")
        raw_chains = []
    for idx, raw_chain in enumerate(raw_chains):
        label = f"chain_games[{idx}]"
        if not isinstance(raw_chain, dict):
            errors.append(f"{label} 须为表（dict）")
            continue
        chain_def = dict(raw_chain)
        name = chain_def.get("name")
        if not isinstance(name, str) or not name.strip():
            errors.append(f"{label}.name 须为非空字符串")
            name_label = label
        else:
            name = name.strip()
            chain_def["name"] = name
            name_label = f"chain_games.{name}"
            if name in seen_chain_names:
                errors.append(f"{name_label} 接龙名重复：{name!r}")
            seen_chain_names.add(name)
        trig = chain_def.get("trigger_pattern")
        if not isinstance(trig, str) or not trig:
            errors.append(f"{name_label}.trigger_pattern 须为非空正则字符串")
        else:
            try:
                re.compile(trig)
            except re.error as exc:
                errors.append(f"{name_label}.trigger_pattern 正则语法错误（{trig!r}）：{exc}")
        seq = chain_def.get("chain")
        if (
            not isinstance(seq, list)
            or len(seq) < 2
            or not all(isinstance(s, str) and s for s in seq)
        ):
            errors.append(f"{name_label}.chain 须为至少包含 2 个非空字符串的列表")
        if "timeout_seconds" in chain_def:
            ts = chain_def["timeout_seconds"]
            if not _is_int(ts) or ts <= 0:
                errors.append(f"{name_label}.timeout_seconds 须为正整数")
        new_chain_games.append(chain_def)

    # 5. [timezone]
    try:
        tz_config = parse_timezone_config(raw_data.get("timezone"))
    except ValueError as exc:
        errors.append(str(exc))
        tz_config = TimezoneConfig()

    if errors:
        raise ChatRulesValidationError(errors)

    return ParsedChatRulesState(
        rate_limit_rules=new_rate_limits,
        text_rules=new_text_rules,
        context_rules=new_context_rules,
        chain_games=new_chain_games,
        timezone=tz_config,
    )


def validate_chat_rules_toml(content: str) -> ParsedChatRulesState:
    """校验 chat_rules.toml 文本内容（供 Web Admin 保存与部署前资产验证复用）。"""
    try:
        raw_data = tomllib.loads(content)
    except tomllib.TOMLDecodeError as exc:
        raise ChatRulesValidationError([f"TOML 语法错误：{exc}"]) from exc
    return validate_and_compile_chat_rules(raw_data)


def parse_chat_rule_state(raw_data: dict):
    """Parse rule containers without mutating the active rules."""
    state = validate_and_compile_chat_rules(raw_data)
    return state.rate_limit_rules, state.text_rules, state.context_rules, state.chain_games


def reload_chat_rules(*, strict: bool = False) -> bool:
    """Reload chat_rules.toml, replacing module-level containers atomically.

    Returns True on success, False if the file is unparseable / fails validation
    (previous state is preserved in that case). When ``strict=True``, raises
    ``ChatRulesValidationError`` instead of returning False.
    """
    global TIMEZONE_CONFIG, LAST_LOAD_ERROR
    path = CHAT_RULES_TOML_PATH
    raw_data: dict = {}
    if path.exists():
        try:
            with open(path, "rb") as f:
                raw_data = tomllib.load(f)
        except tomllib.TOMLDecodeError as exc:
            err = f"chat_rules.toml 语法错误：{exc}"
            LAST_LOAD_ERROR = err
            logger.warning("%s，保留旧规则", err)
            if strict:
                raise ChatRulesValidationError([err]) from exc
            return False

    try:
        state = validate_and_compile_chat_rules(raw_data)
    except ChatRulesValidationError as exc:
        LAST_LOAD_ERROR = str(exc)
        logger.warning("chat_rules.toml 校验失败，保留旧规则：%s", exc)
        if strict:
            raise
        return False

    # Atomic replacement after all parsing & regex compilation checks succeeded.
    RATE_LIMIT_RULES.clear()
    RATE_LIMIT_RULES.update(state.rate_limit_rules)
    TEXT_REPLY_RULES.clear()
    TEXT_REPLY_RULES.extend(state.text_rules)
    CONTEXT_REPLY_RULES.clear()
    CONTEXT_REPLY_RULES.extend(state.context_rules)
    CHAIN_GAME_CONFIGS.clear()
    CHAIN_GAME_CONFIGS.extend(state.chain_games)
    TIMEZONE_CONFIG = state.timezone
    LAST_LOAD_ERROR = None
    return True


try:
    reload_chat_rules()
except Exception:
    logger.exception("chat_rules 初始加载失败，使用内置默认值")
