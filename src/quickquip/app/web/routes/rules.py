from __future__ import annotations

import re
from typing import Annotated

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from quickquip.app.web.audit import audit_logger
from quickquip.chat import config as chat_config
from quickquip.chat.chain_game import inspect_chain_triggers
from quickquip.chat.context_rules import inspect_context_rules
from quickquip.chat.good_girl_chain import GOOD_GIRL_CHAIN_DEF
from quickquip.chat.reply_probability import resolve_probability
from quickquip.chat.rule_switch import SWITCHABLE_RULES
from quickquip.chat.text_rules import inspect_text_rules
from quickquip.chat.timezone_reply import inspect_timezone_reply
from quickquip.common.paths import RULE_SWITCH_JSON_PATH as RULE_SWITCH_PATH

router = APIRouter()

_GROUP_ID_RE = re.compile(r"^\d{5,12}$")


class RuleToggle(BaseModel):
    enabled: bool


class RuleDryRunRequest(BaseModel):
    text: str = Field(min_length=1, max_length=2000)
    group_id: str | None = None
    sender_name: str = Field(default="测试用户", max_length=64)
    recent_messages: list[Annotated[str, Field(max_length=2000)]] = Field(
        default_factory=list, max_length=20
    )


def _build_rules_metadata() -> list[dict]:
    meta_by_name: dict[str, dict] = {}

    for rule in chat_config.TEXT_REPLY_RULES:
        name = str(rule["name"])
        rl_key = str(rule.get("rate_limit_key", name))
        meta_by_name[name] = {
            "name": name,
            "category": "text_rule",
            "subtype": None,
            "priority": int(rule.get("priority", 0)),
            "rate_limit_key": rl_key,
            "probability": resolve_probability(rl_key, rule),
            "patterns_count": len(rule.get("patterns", [])),
        }

    for rule in chat_config.CONTEXT_REPLY_RULES:
        name = str(rule["name"])
        rl_key = str(rule.get("rate_limit_key", name))
        meta_by_name[name] = {
            "name": name,
            "category": "context_rule",
            "subtype": str(rule.get("type", "regex_context")),
            "priority": int(rule.get("priority", 0)),
            "rate_limit_key": rl_key,
            "probability": resolve_probability(rl_key, rule),
            "patterns_count": len(rule.get("patterns", [])),
        }

    for game in chat_config.CHAIN_GAME_CONFIGS:
        base = str(game["name"])
        rl_key = str(game.get("rate_limit_key", "good_girl_chain_entry"))
        prob = resolve_probability(rl_key)
        for suffix in ("start", "progress"):
            rname = f"{base}_{suffix}"
            meta_by_name[rname] = {
                "name": rname,
                "category": "chain_game",
                "subtype": suffix,
                "priority": None,
                "rate_limit_key": rl_key,
                "probability": prob,
                "patterns_count": 1 if suffix == "start" else None,
            }

    for suffix in ("start", "progress"):
        rname = f"good_girl_chain_{suffix}"
        meta_by_name[rname] = {
            "name": rname,
            "category": "chain_game",
            "subtype": suffix,
            "priority": None,
            "rate_limit_key": GOOD_GIRL_CHAIN_DEF.rate_limit_key,
            "probability": resolve_probability(GOOD_GIRL_CHAIN_DEF.rate_limit_key),
            "patterns_count": 1 if suffix == "start" else None,
        }

    for tz_name in ("timezone_wake", "timezone_sleep"):
        meta_by_name[tz_name] = {
            "name": tz_name,
            "category": "timezone",
            "subtype": "wake" if tz_name.endswith("wake") else "sleep",
            "priority": None,
            "rate_limit_key": tz_name,
            "probability": resolve_probability(tz_name),
            "patterns_count": len(
                chat_config.TIMEZONE_CONFIG.wake_patterns
                if tz_name.endswith("wake")
                else chat_config.TIMEZONE_CONFIG.sleep_patterns
            ),
        }

    result: list[dict] = []
    for name in sorted(SWITCHABLE_RULES):
        if name in meta_by_name:
            result.append(meta_by_name[name])
        else:
            rl_key = name if name in chat_config.RATE_LIMIT_RULES else None
            result.append(
                {
                    "name": name,
                    "category": "builtin",
                    "subtype": None,
                    "priority": None,
                    "rate_limit_key": rl_key,
                    "probability": resolve_probability(rl_key) if rl_key else None,
                    "patterns_count": None,
                }
            )
    return result


@router.get("/rules")
def get_rules():
    from quickquip.app.message_pipeline import rule_switch

    tz_cfg = chat_config.TIMEZONE_CONFIG
    return {
        "disabled": rule_switch.to_dict(),
        "all_rules": sorted(SWITCHABLE_RULES),
        "rules_meta": _build_rules_metadata(),
        "timezone": {
            "enabled": tz_cfg.enabled,
            "wake_target": tz_cfg.wake_target.strftime("%H:%M"),
            "sleep_target": tz_cfg.sleep_target.strftime("%H:%M"),
            "max_message_length": tz_cfg.max_message_length,
            "city_selection": tz_cfg.city_selection,
        },
    }


@router.post("/rules/dry-run")
def dry_run_rules(body: RuleDryRunRequest):
    """纯只读规则试跑：不改动掷骰状态、不扣限流配额、不发起真实 LLM 调用。"""
    from quickquip.app.message_pipeline import custom_chain_games, rule_switch

    group_id = (body.group_id or "").strip() or None
    if group_id is not None and not _GROUP_ID_RE.match(group_id):
        raise HTTPException(status_code=400, detail="group_id must be 5-12 digits")

    is_enabled = (
        (lambda name: rule_switch.is_enabled(group_id, name))
        if group_id is not None
        else None
    )

    chain_traces = inspect_chain_triggers(
        [GOOD_GIRL_CHAIN_DEF, *custom_chain_games.defs],
        body.text,
        is_enabled=is_enabled,
    )
    chain_won = any(t["status"] == "matched" for t in chain_traces)

    text_traces = inspect_text_rules(
        body.text,
        user_id="0",
        sender_name=body.sender_name,
        is_enabled=is_enabled,
    )
    if chain_won:
        for t in text_traces:
            if t["status"] == "matched":
                t["status"] = "shadowed"
                t["reason"] = "被前置接龙规则抢占"
    text_won = any(t["status"] == "matched" for t in text_traces)

    recent = [
        {"sender_name": "群友", "text": line}
        for line in body.recent_messages
        if line.strip()
    ]
    context_traces = inspect_context_rules(
        body.text,
        user_id="0",
        sender_name=body.sender_name,
        recent_messages=recent,
        is_enabled=is_enabled,
        shadowed_by_earlier_stage=(chain_won or text_won),
    )
    context_won = any(t["status"] == "matched" for t in context_traces)

    tz_trace = inspect_timezone_reply(
        body.text,
        sender_name=body.sender_name,
        is_enabled=is_enabled,
        shadowed_by_earlier_stage=(chain_won or text_won or context_won),
    )

    winner = None
    for candidate in (*chain_traces, *text_traces, *context_traces, tz_trace):
        if candidate["status"] == "matched":
            winner = candidate
            break

    return {
        "winner": winner,
        "chain_traces": chain_traces,
        "text_traces": text_traces,
        "context_traces": context_traces,
        "timezone": tz_trace,
    }


@router.post("/rules/{group_id}/{rule_name}")
def set_rule(group_id: str, rule_name: str, body: RuleToggle, request: Request):
    from quickquip.app.message_pipeline import rule_switch

    if not _GROUP_ID_RE.match(group_id):
        raise HTTPException(status_code=400, detail="group_id must be 5-12 digits")
    if rule_name not in SWITCHABLE_RULES:
        raise HTTPException(status_code=400, detail=f"Unknown rule: {rule_name}")
    old_enabled = rule_switch.is_enabled(group_id, rule_name)
    new_enabled = body.enabled
    if new_enabled:
        rule_switch.enable(group_id, rule_name)
    else:
        rule_switch.disable(group_id, rule_name)
    rule_switch.save(RULE_SWITCH_PATH)
    audit_logger.log(
        request,
        action="toggle",
        target_type="rule",
        target_id=f"group:{group_id}:rule:{rule_name}",
        summary_before={"enabled": old_enabled},
        summary_after={"enabled": new_enabled},
    )
    return {"ok": True}
