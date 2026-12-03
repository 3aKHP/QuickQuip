from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from quickquip.app import message_pipeline
from quickquip.app.web.routes import config as config_routes
from quickquip.app.web.routes import rules as rules_routes
from quickquip.chat import config as chat_config
from quickquip.chat import context_rules as context_rules_module
from quickquip.chat import rule_switch as rule_switch_module
from quickquip.chat import text_rules as text_rules_module
from quickquip.chat import timezone_reply as timezone_reply_module
from quickquip.chat.timezone_data import TimezoneConfig


@pytest.fixture
def rules_client(monkeypatch):
    saved_text = list(chat_config.TEXT_REPLY_RULES)
    saved_ctx = list(chat_config.CONTEXT_REPLY_RULES)
    saved_tz = chat_config.TIMEZONE_CONFIG
    saved_disabled = {k: set(v) for k, v in message_pipeline.rule_switch.disabled.items()}

    chat_config.TEXT_REPLY_RULES[:] = [
        {
            "name": "wtest_hi",
            "patterns": [r"^打招呼(?P<target>.+)$"],
            "reply_template": "你好{target}",
            "rate_limit_key": "group_meme",
            "priority": 90,
            "blocked_named_groups": {"target": ["禁词"]},
        },
        {
            "name": "wtest_hi_low",
            "patterns": [r"^打招呼"],
            "reply_template": "兜底打招呼",
            "rate_limit_key": "group_meme",
            "priority": 10,
        },
    ]
    chat_config.CONTEXT_REPLY_RULES[:] = [
        {
            "name": "wtest_ctx_regex",
            "type": "regex_context",
            "patterns": ["竟然"],
            "context_conditions": ["请假"],
            "context_window": 5,
            "reply_template": "竟然不许！",
            "rate_limit_key": "group_meme",
            "priority": 80,
        },
        {
            "name": "wtest_ctx_llm",
            "type": "llm_context",
            "patterns": ["好啊"],
            "llm_judge_prompt": "判断是否触发",
            "reply_template": "好啊一起",
            "rate_limit_key": "group_meme",
            "priority": 70,
        },
    ]
    chat_config.TIMEZONE_CONFIG = TimezoneConfig(enabled=True, city_selection="deterministic")
    message_pipeline.rule_switch.disabled.clear()
    text_rules_module.recompile_patterns()
    context_rules_module.recompile_patterns()
    timezone_reply_module.recompile_patterns()
    rule_switch_module.rebuild_switchable_rules()

    app = FastAPI()
    app.include_router(rules_routes.router, prefix="/api")
    app.include_router(config_routes.router, prefix="/api")
    client = TestClient(app)
    try:
        yield client
    finally:
        chat_config.TEXT_REPLY_RULES[:] = saved_text
        chat_config.CONTEXT_REPLY_RULES[:] = saved_ctx
        chat_config.TIMEZONE_CONFIG = saved_tz
        message_pipeline.rule_switch.disabled.clear()
        message_pipeline.rule_switch.disabled.update(saved_disabled)
        text_rules_module.recompile_patterns()
        context_rules_module.recompile_patterns()
        timezone_reply_module.recompile_patterns()
        rule_switch_module.rebuild_switchable_rules()


def test_get_rules_returns_grouped_metadata_and_timezone(rules_client):
    resp = rules_client.get("/api/rules")
    assert resp.status_code == 200
    data = resp.json()
    assert data["timezone"]["enabled"] is True
    by_name = {item["name"]: item for item in data["rules_meta"]}
    assert by_name["wtest_hi"]["category"] == "text_rule"
    assert by_name["wtest_hi"]["priority"] == 90
    assert by_name["wtest_ctx_llm"]["category"] == "context_rule"
    assert by_name["wtest_ctx_llm"]["subtype"] == "llm_context"
    assert by_name["timezone_wake"]["category"] == "timezone"


def test_dry_run_reports_winner_blocked_disabled_context_and_timezone(rules_client):
    # 1. 正常命中高优先级规则，低优先级标为 shadowed
    r1 = rules_client.post("/api/rules/dry-run", json={"text": "打招呼世界", "sender_name": "小明"})
    assert r1.status_code == 200
    d1 = r1.json()
    assert d1["winner"]["rule_name"] == "wtest_hi"
    assert d1["winner"]["reply_preview"] == "你好世界"
    assert [t["status"] for t in d1["text_traces"]] == ["matched", "shadowed"]

    # 2. 命中黑名单时，高优先级标 blocked_group，低优先级胜出
    r2 = rules_client.post("/api/rules/dry-run", json={"text": "打招呼禁词"})
    d2 = r2.json()
    assert d2["winner"]["rule_name"] == "wtest_hi_low"
    assert d2["text_traces"][0]["status"] == "blocked_group"

    # 3. 禁用高优先级规则后，低优先级胜出
    message_pipeline.rule_switch.disable("123456", "wtest_hi")
    r3 = rules_client.post(
        "/api/rules/dry-run", json={"text": "打招呼世界", "group_id": "123456"}
    )
    d3 = r3.json()
    assert d3["winner"]["rule_name"] == "wtest_hi_low"
    assert d3["text_traces"][0]["status"] == "disabled"

    # 4. regex_context 带历史命中，llm_context 提示需 LLM 判定且不调用 LLM
    r4 = rules_client.post(
        "/api/rules/dry-run",
        json={"text": "竟然这样", "recent_messages": ["我要请假"]},
    )
    assert r4.json()["winner"]["rule_name"] == "wtest_ctx_regex"

    r5 = rules_client.post("/api/rules/dry-run", json={"text": "好啊"})
    d5 = r5.json()
    assert d5["winner"] is None
    assert d5["context_traces"][0]["status"] == "llm_judge_required"

    # 5. 作息检测正常命中与排除诊断
    r6 = rules_client.post("/api/rules/dry-run", json={"text": "早安", "sender_name": "小红"})
    assert r6.json()["winner"]["rule_name"] == "timezone_wake"
    r7 = rules_client.post("/api/rules/dry-run", json={"text": "不想睡觉"})
    assert r7.json()["timezone"]["status"] == "excluded"


def test_put_chat_rules_rejects_invalid_regex(rules_client, tmp_path, monkeypatch):
    monkeypatch.setattr(config_routes, "_CONFIG_DIR", tmp_path)
    resp = rules_client.put(
        "/api/config/chat_rules",
        json={
            "content": """
[[rules]]
name = 'bad'
patterns = ['[unclosed']
reply_template = 'x'
priority = 1
"""
        },
    )
    assert resp.status_code == 400
    assert "正则语法错误" in resp.json()["detail"]
    assert not (tmp_path / "chat_rules.toml").exists()
