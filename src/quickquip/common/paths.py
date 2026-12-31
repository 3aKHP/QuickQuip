from __future__ import annotations

import os
from pathlib import Path

from quickquip.common.env import PROJECT_ROOT


CONFIG_DIR = PROJECT_ROOT / "config"
DATA_DIR = PROJECT_ROOT / "data"
LLM_ABOUT_DIR = PROJECT_ROOT / "llm_about"
SKILLS_DIR = PROJECT_ROOT / "skills"
SKILLS_EXAMPLE_DIR = PROJECT_ROOT / "skills.example"
CONFIG_PERSONAS_DIR = CONFIG_DIR / "personas"
CHAT_RULES_TOML_PATH = Path("config/chat_rules.toml")
TIEBA_DATA_DIR = Path("data/tieba")
GAME_SCORES_JSON_PATH = Path("data/game_scores.json")
WORDCLOUD_MESSAGES_DIR = DATA_DIR / "wordcloud_msgs"
LOGS_DIR = DATA_DIR / "logs"

CONFIG_LLM_TOML = CONFIG_DIR / "llm.toml"
CONFIG_GENERATION_TOML = CONFIG_DIR / "generation.toml"
CONFIG_GAMES_TOML = CONFIG_DIR / "games.toml"
CONFIG_SENSITIVE_WORDS_TOML = CONFIG_DIR / "sensitive_words.toml"
CONFIG_AWAKENING_TOML = CONFIG_DIR / "awakening.toml"
CONFIG_TIEBA_TOML = CONFIG_DIR / "tieba.toml"
CONFIG_ADMINS_TOML = CONFIG_DIR / "admins.toml"

LLM_CONFIG_DB_PATH = CONFIG_DIR / "managed" / "config.db"
CONFIG_RUNTIME_DB_PATH = DATA_DIR / "config_runtime.db"
LLM_DB_PATH = DATA_DIR / "llm.db"
CHAT_ARCHIVE_DB_PATH = DATA_DIR / "chat_archive.db"
CHAT_ARCHIVE_STATUS_JSON_PATH = DATA_DIR / "chat_archive_status.json"
DAILY_SUMMARIES_DB_PATH = DATA_DIR / "daily_summaries.db"
PERIOD_REPORTS_DB_PATH = DATA_DIR / "period_reports.db"
WEEKLY_REPORT_GROUPS_PATH = DATA_DIR / "weekly_report_groups.json"
MONTHLY_REPORT_GROUPS_PATH = DATA_DIR / "monthly_report_groups.json"
AWAKENING_BOREDOM_GROUPS_PATH = Path("data/awakening_boredom_groups.json")
DAILY_MESSAGES_DIR = DATA_DIR / "daily_msgs"
GAME_ECONOMY_DB_PATH = DATA_DIR / "game_economy.db"
STATS_JSON_PATH = DATA_DIR / "stats.json"
RULE_SWITCH_JSON_PATH = DATA_DIR / "rule_switch.json"
SCHEDULED_MESSAGES_JSON_PATH = CONFIG_DIR / "managed" / "scheduled_messages.json"
PENDING_SCHEDULED_MESSAGES_PATH = DATA_DIR / "pending_scheduled_messages.json"
OFFLINE_MESSAGES_DB_PATH = DATA_DIR / "offline_messages.db"
QUOTES_DB_PATH = DATA_DIR / "quotes.db"
STICKERS_DB_PATH = DATA_DIR / "stickers.db"
STICKERS_DIR = DATA_DIR / "stickers"
MEMBER_PROFILES_DB_PATH = DATA_DIR / "member_profiles.db"
MCP_STATUS_JSON_PATH = DATA_DIR / "mcp_status.json"
CRON_JOBS_JSON_PATH = DATA_DIR / "cron_jobs.json"
WEB_ADMIN_SESSIONS_DB_PATH = DATA_DIR / "web_admin_sessions.db"
WEB_ADMIN_ACTIONS_DB_PATH = DATA_DIR / "web_admin_actions.db"
LLM_TRACE_DB_PATH = DATA_DIR / "llm_trace.db"
LLM_USAGE_DB_PATH = DATA_DIR / "llm_usage.db"

LLM_VOCAB_YAML_PATH = LLM_ABOUT_DIR / "vocab.yaml"
LLM_IDENTITIES_YAML_PATH = LLM_ABOUT_DIR / "identities.yaml"


def get_web_admin_state_dir() -> Path:
    """Return the private state directory for web-admin-exclusive files.

    When ``QUICKQUIP_WEB_ADMIN_STATE_DIR`` is set and non-empty, web-admin
    stores its private state (sessions DB, HMAC key, audit DB, skill import
    staging) in that directory so it can be isolated from the bot container.
    Otherwise falls back to ``DATA_DIR`` for full backward compatibility.
    """
    raw = os.environ.get("QUICKQUIP_WEB_ADMIN_STATE_DIR", "").strip()
    if raw:
        return Path(raw)
    return DATA_DIR
