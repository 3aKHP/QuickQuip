from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import Path

import pytest

from quickquip.chat import config as chat_config
from quickquip.chat import context_rules as context_rules_module
from quickquip.chat import rule_switch as rule_switch_module
from quickquip.chat import text_rules as text_rules_module
from quickquip.chat import timezone_reply as timezone_reply_module
from quickquip.chat.text_rules import match_text_rule


@contextmanager
def _chdir(path: Path):
    prev = Path.cwd()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(prev)


@pytest.fixture
def restore_chat_rules():
    """Snapshot + restore module-level chat rule state so tests stay isolated."""
    text_snapshot = list(chat_config.TEXT_REPLY_RULES)
    ctx_snapshot = list(chat_config.CONTEXT_REPLY_RULES)
    chain_snapshot = list(chat_config.CHAIN_GAME_CONFIGS)
    rate_snapshot = dict(chat_config.RATE_LIMIT_RULES)
    switchable_snapshot = set(rule_switch_module.SWITCHABLE_RULES)
    tz_snapshot = chat_config.TIMEZONE_CONFIG
    err_snapshot = chat_config.LAST_LOAD_ERROR
    try:
        yield
    finally:
        chat_config.TEXT_REPLY_RULES[:] = text_snapshot
        chat_config.CONTEXT_REPLY_RULES[:] = ctx_snapshot
        chat_config.CHAIN_GAME_CONFIGS[:] = chain_snapshot
        chat_config.RATE_LIMIT_RULES.clear()
        chat_config.RATE_LIMIT_RULES.update(rate_snapshot)
        chat_config.TIMEZONE_CONFIG = tz_snapshot
        chat_config.LAST_LOAD_ERROR = err_snapshot
        rule_switch_module.SWITCHABLE_RULES.clear()
        rule_switch_module.SWITCHABLE_RULES.update(switchable_snapshot)
        text_rules_module.recompile_patterns()
        context_rules_module.recompile_patterns()
        timezone_reply_module.recompile_patterns()


def test_reload_missing_toml_keeps_builtins(tmp_path: Path, restore_chat_rules):
    (tmp_path / "config").mkdir()
    with _chdir(tmp_path):
        chat_config.reload_chat_rules()
    assert chat_config.TEXT_REPLY_RULES == []
    assert chat_config.CONTEXT_REPLY_RULES == []
    assert chat_config.CHAIN_GAME_CONFIGS == []
    # built-ins remain intact
    assert "llm_chat" in chat_config.RATE_LIMIT_RULES
    assert "timezone_wake" in chat_config.RATE_LIMIT_RULES


def test_reload_idempotent_does_not_double_insert(tmp_path: Path, restore_chat_rules):
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "chat_rules.toml").write_text(
        """
[rate_limit_rules]
greeting = {global_limit = 3, user_limit = 1}

[[rules]]
name = 'greeting'
patterns = ['^你好$']
reply_template = 'hi'
rate_limit_key = 'greeting'
priority = 10
""",
        encoding="utf-8",
    )
    with _chdir(tmp_path):
        chat_config.reload_chat_rules()
        chat_config.reload_chat_rules()
        chat_config.reload_chat_rules()
    assert len(chat_config.TEXT_REPLY_RULES) == 1
    assert chat_config.RATE_LIMIT_RULES["greeting"] == {"global_limit": 3, "user_limit": 1}
    # builtin not clobbered
    assert chat_config.RATE_LIMIT_RULES["llm_chat"]["scope"] == "group"
    assert chat_config.RATE_LIMIT_RULES["llm_chat"]["global_limit"] >= 24
    assert chat_config.RATE_LIMIT_RULES["llm_chat"]["user_limit"] >= 4


def test_reload_malformed_toml_preserves_state(tmp_path: Path, restore_chat_rules):
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "chat_rules.toml").write_text(
        """
[[rules]]
name = 'ok'
patterns = ['^你好$']
reply_template = 'hi'
rate_limit_key = 'greeting'
priority = 10
""",
        encoding="utf-8",
    )
    with _chdir(tmp_path):
        chat_config.reload_chat_rules()
    assert len(chat_config.TEXT_REPLY_RULES) == 1

    (config_dir / "chat_rules.toml").write_text("this is not valid toml [[", encoding="utf-8")
    with _chdir(tmp_path):
        ok = chat_config.reload_chat_rules()
    assert ok is False  # malformed TOML returns False, does not raise
    # state untouched after failure
    assert len(chat_config.TEXT_REPLY_RULES) == 1
    assert chat_config.TEXT_REPLY_RULES[0]["name"] == "ok"


def test_recompile_patterns_reflects_new_rules(tmp_path: Path, restore_chat_rules):
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "chat_rules.toml").write_text(
        """
[rate_limit_rules]
pre = {global_limit = 6, user_limit = 3}

[[rules]]
name = 'pre_only'
patterns = ['^ping$']
reply_template = 'pong'
rate_limit_key = 'pre'
priority = 10
""",
        encoding="utf-8",
    )
    with _chdir(tmp_path):
        chat_config.reload_chat_rules()
        text_rules_module.recompile_patterns()
    assert match_text_rule("ping", user_id=1, sender_name="u")["rule_name"] == "pre_only"

    (config_dir / "chat_rules.toml").write_text(
        """
[rate_limit_rules]
post = {global_limit = 6, user_limit = 3}

[[rules]]
name = 'post_only'
patterns = ['^hello$']
reply_template = 'world'
rate_limit_key = 'post'
priority = 10
""",
        encoding="utf-8",
    )
    with _chdir(tmp_path):
        chat_config.reload_chat_rules()
        text_rules_module.recompile_patterns()

    # old pattern gone, new pattern wins
    assert match_text_rule("ping", user_id=1, sender_name="u") is None
    assert match_text_rule("hello", user_id=1, sender_name="u")["rule_name"] == "post_only"


def test_rebuild_switchable_rules_includes_toml_names(tmp_path: Path, restore_chat_rules):
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "chat_rules.toml").write_text(
        """
[rate_limit_rules]
swap = {global_limit = 6, user_limit = 3}

[[rules]]
name = 'new_rule_xyz'
patterns = ['^swap$']
reply_template = 'ok'
rate_limit_key = 'swap'
priority = 10
""",
        encoding="utf-8",
    )
    with _chdir(tmp_path):
        chat_config.reload_chat_rules()
        rule_switch_module.rebuild_switchable_rules()
    assert "new_rule_xyz" in rule_switch_module.SWITCHABLE_RULES
    # builtins preserved
    assert "llm_chat" in rule_switch_module.SWITCHABLE_RULES


def test_reload_invalid_regex_preserves_previous_state(tmp_path: Path, restore_chat_rules):
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "chat_rules.toml").write_text(
        """
[rate_limit_rules]
safe = {global_limit = 6, user_limit = 3}

[[rules]]
name = 'good_rule'
patterns = ['^ok$']
reply_template = 'yes'
rate_limit_key = 'safe'
priority = 10
""",
        encoding="utf-8",
    )
    with _chdir(tmp_path):
        assert chat_config.reload_chat_rules() is True
        text_rules_module.recompile_patterns()
    assert len(chat_config.TEXT_REPLY_RULES) == 1

    # 坏正则：校验失败并返回 False，旧规则保持原封不动
    (config_dir / "chat_rules.toml").write_text(
        """
[[rules]]
name = 'broken_regex'
patterns = ['[unclosed']
reply_template = 'boom'
rate_limit_key = 'safe'
priority = 10
""",
        encoding="utf-8",
    )
    with _chdir(tmp_path):
        assert chat_config.reload_chat_rules() is False
        with pytest.raises(chat_config.ChatRulesValidationError):
            chat_config.reload_chat_rules(strict=True)
    assert len(chat_config.TEXT_REPLY_RULES) == 1
    assert chat_config.TEXT_REPLY_RULES[0]["name"] == "good_rule"


def test_validation_rejects_duplicate_names_and_bad_llm_context():
    with pytest.raises(chat_config.ChatRulesValidationError) as exc_info:
        chat_config.validate_chat_rules_toml(
            """
[[rules]]
name = 'dup'
patterns = ['a']
reply_template = '1'
priority = 1

[[context_rules]]
name = 'dup'
type = 'llm_context'
patterns = ['b']
reply_template = '2'
priority = 1
"""
        )
    msg = str(exc_info.value)
    assert "规则名重复" in msg
    assert "llm_judge_prompt" in msg


def test_clean_example_template_has_zero_active_rules_and_timezone_disabled():
    root = Path(__file__).resolve().parents[3]
    example_text = (root / "config" / "chat_rules.toml.example").read_text(encoding="utf-8")
    state = chat_config.validate_chat_rules_toml(example_text)
    assert state.text_rules == []
    assert state.context_rules == []
    assert state.chain_games == []
    assert state.timezone.enabled is False


def test_three_kingdoms_preset_validates_cleanly():
    root = Path(__file__).resolve().parents[3]
    preset_text = (root / "config" / "presets" / "three_kingdoms.toml").read_text(encoding="utf-8")
    state = chat_config.validate_chat_rules_toml(preset_text)
    assert len(state.text_rules) == 18
    assert len(state.context_rules) == 7
    assert "new_three_kingdoms" in state.rate_limit_rules


def test_validation_rejects_malformed_template_and_negative_blocked_group():
    with pytest.raises(chat_config.ChatRulesValidationError) as exc_info:
        chat_config.validate_chat_rules_toml(
            """
[timezone]
enabled = true
wake_templates = ['早安 {broken']

[[rules]]
name = 'bad_tmpl'
patterns = ['(a)']
reply_template = 'hi {0}'
priority = 1

[rules.blocked_groups]
'-1' = ['x']
"""
        )
    msg = str(exc_info.value)
    assert "模板格式无效" in msg
    assert "位置占位符" in msg
    assert "非负整数" in msg
