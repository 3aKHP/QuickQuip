from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import os
from pathlib import Path
import re
import tempfile
import tomllib
from typing import Iterable, Literal
from urllib import parse
from zoneinfo import ZoneInfo

import tomlkit

from quickquip.chat.config import BEIJING_TIMEZONE
from quickquip.common.env import load_project_env_files as load_shared_project_env_files
from quickquip.common.http_client import UnsafeUrlError, validate_http_url
from quickquip.common.paths import CONFIG_TIEBA_TOML, TIEBA_DATA_DIR


TIEBA_RULE_NAME = "tieba_random_post"
TIEBA_ALLOWED_IMAGE_DOMAINS: tuple[str, ...] = (
    "baidu.com",
    "bdimg.com",
    "bdstatic.com",
    "bcebos.com",
)


def is_allowed_tieba_image_url(url: object) -> bool:
    """Validate that a Tieba image URL uses HTTP(S) on ports 80/443 and allowed domains."""
    if not isinstance(url, str):
        return False
    candidate = url.strip()
    if not candidate:
        return False
    try:
        validate_http_url(
            candidate,
            allowed_ports=(80, 443),
            allowed_domains=TIEBA_ALLOWED_IMAGE_DOMAINS,
        )
    except UnsafeUrlError:
        return False
    return True
DATA_DIR = TIEBA_DATA_DIR
STORE_PATH = DATA_DIR / "pool.db"
PROFILE_DIR = DATA_DIR / "profile"
CRAWLER_PROFILE_DIR = DATA_DIR / "crawler_profile"
STATE_PATH = DATA_DIR / "storage_state.json"
DEFAULT_SYNC_INTERVAL_SECONDS = 900
DEFAULT_MAX_POOL_SIZE = 240
DEFAULT_RECENT_SENT_LIMIT = 30
DEFAULT_DETAIL_FETCH_LIMIT = 18
DEFAULT_RANDOM_AVOID_RECENT = 30

_BOOL_SETTINGS = {"enabled": False, "prefer_image_threads": True}
_INT_SETTINGS = {
    "sync_interval_seconds": (DEFAULT_SYNC_INTERVAL_SECONDS, 60),
    "max_pool_size": (DEFAULT_MAX_POOL_SIZE, 20),
    "detail_fetch_limit": (DEFAULT_DETAIL_FETCH_LIMIT, 1),
    "recent_sent_limit": (DEFAULT_RECENT_SENT_LIMIT, 1),
    "random_avoid_recent": (DEFAULT_RANDOM_AVOID_RECENT, 0),
}


def env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name, "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def normalize_forum_keyword(value: str) -> str:
    normalized = str(value or "").strip()
    if normalized.endswith("吧") and len(normalized) > 1:
        return normalized[:-1].strip()
    return normalized


def normalize_forum_keywords(values: str | Iterable[str]) -> tuple[str, ...]:
    if isinstance(values, str):
        raw_items = re.split(r"[\r\n,;|]+", values)
    else:
        raw_items = [str(item or "") for item in values]

    normalized: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        forum_keyword = normalize_forum_keyword(item)
        if not forum_keyword or forum_keyword in seen:
            continue
        seen.add(forum_keyword)
        normalized.append(forum_keyword)
    return tuple(normalized)


def load_project_env_files() -> None:
    load_shared_project_env_files()


def clean_text(value: str, *, limit: int = 0) -> str:
    normalized = re.sub(r"\s+", " ", str(value or "")).strip()
    if limit > 0:
        return normalized[:limit]
    return normalized


def clean_thread_title(value: str) -> str:
    normalized = clean_text(value, limit=120)
    if normalized.endswith("-百度贴吧"):
        normalized = normalized[: -len("-百度贴吧")].rstrip()
    return normalized


def format_timestamp(timestamp: float) -> str:
    if timestamp <= 0:
        return "未记录"
    dt = datetime.fromtimestamp(timestamp, tz=ZoneInfo(BEIJING_TIMEZONE))
    return dt.strftime("%Y-%m-%d %H:%M")


@dataclass(slots=True)
class TiebaConfig:
    enabled: bool
    sync_interval_seconds: int
    max_pool_size: int
    recent_sent_limit: int
    detail_fetch_limit: int
    random_avoid_recent: int
    prefer_image_threads: bool
    browser_headless: bool
    browser_channel: str
    profile_dir: Path
    crawler_profile_dir: Path
    state_path: Path
    store_path: Path
    forum_keyword: str = ""
    forum_keywords: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        merged = list(normalize_forum_keywords(self.forum_keywords))
        primary = normalize_forum_keyword(self.forum_keyword)
        if primary and primary not in merged:
            merged.insert(0, primary)
        self.forum_keywords = tuple(merged)
        self.forum_keyword = self.forum_keywords[0] if self.forum_keywords else primary

    @property
    def forum_url(self) -> str:
        if not self.forum_keyword:
            return ""
        return self.get_forum_url(self.forum_keyword)

    def get_forum_url(self, forum_keyword: str) -> str:
        encoded_kw = parse.quote(normalize_forum_keyword(forum_keyword))
        return f"https://tieba.baidu.com/f?kw={encoded_kw}"

    @property
    def is_configured(self) -> bool:
        return self.enabled and bool(self.forum_keywords)

    def has_forum(self, forum_keyword: str) -> bool:
        return normalize_forum_keyword(forum_keyword) in set(self.forum_keywords)


def load_tieba_config_from_toml(path: Path) -> TiebaConfig:
    with path.open("rb") as stream:
        raw = tomllib.load(stream)

    known = _BOOL_SETTINGS.keys() | _INT_SETTINGS.keys() | {"forum_keywords", "browser"}
    unknown = raw.keys() - known
    if unknown:
        raise ValueError(f"Unknown Tieba settings: {', '.join(sorted(unknown))}")

    flags = {key: raw.get(key, default) for key, default in _BOOL_SETTINGS.items()}
    for key, value in flags.items():
        if type(value) is not bool:
            raise ValueError(f"{key} must be a boolean")

    limits = {key: raw.get(key, default) for key, (default, _) in _INT_SETTINGS.items()}
    for key, (_, minimum) in _INT_SETTINGS.items():
        value = limits[key]
        if type(value) is not int or value < minimum:
            raise ValueError(f"{key} must be an integer >= {minimum}")

    keywords = raw.get("forum_keywords", [])
    if not isinstance(keywords, list) or any(not isinstance(word, str) for word in keywords):
        raise ValueError("forum_keywords must be a list of strings")

    browser = raw.get("browser", {})
    if not isinstance(browser, dict):
        raise ValueError("browser must be a table")
    unknown = browser.keys() - {"headless", "channel"}
    if unknown:
        raise ValueError(f"Unknown browser settings: {', '.join(sorted(unknown))}")
    headless = browser.get("headless", True)
    channel = browser.get("channel", "")
    if type(headless) is not bool:
        raise ValueError("browser.headless must be a boolean")
    if not isinstance(channel, str):
        raise ValueError("browser.channel must be a string")

    return TiebaConfig(
        **flags,
        **limits,
        forum_keywords=tuple(keywords),
        browser_headless=headless,
        browser_channel=channel,
        profile_dir=PROFILE_DIR,
        crawler_profile_dir=CRAWLER_PROFILE_DIR,
        state_path=STATE_PATH,
        store_path=STORE_PATH,
    )


def tieba_config_source(config_path: Path | None = None) -> Literal["toml", "env_fallback"]:
    return "toml" if (config_path or CONFIG_TIEBA_TOML).exists() else "env_fallback"


def load_tieba_config(config_path: Path | None = None) -> TiebaConfig:
    path = config_path or CONFIG_TIEBA_TOML
    try:
        config = load_tieba_config_from_toml(path)
    except FileNotFoundError:
        config = _load_tieba_config_from_env()
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    CRAWLER_PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    return config


def serialize_tieba_config_toml(config: TiebaConfig) -> str:
    # 保留名称自身的“吧”字，加载时会剥去一个后缀。
    keywords = [
        word + "吧" if len(word) > 1 and word.endswith("吧") else word
        for word in config.forum_keywords
    ]
    return tomlkit.dumps({
        "enabled": config.enabled,
        "forum_keywords": keywords,
        **{key: getattr(config, key) for key in _INT_SETTINGS},
        "prefer_image_threads": config.prefer_image_threads,
        "browser": {"headless": config.browser_headless, "channel": config.browser_channel},
    })


def save_tieba_config_toml(config: TiebaConfig, path: Path | None = None) -> Path:
    target = path or CONFIG_TIEBA_TOML
    content = serialize_tieba_config_toml(config)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="\n", dir=target.parent,
            prefix=f".{target.name}.", suffix=".tmp", delete=False,
        ) as stream:
            temporary = Path(stream.name)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return target


def _load_tieba_config_from_env() -> TiebaConfig:
    load_project_env_files()
    forum_keywords = normalize_forum_keywords(
        os.getenv("TIEBA_FORUM_KEYWORDS", "")
        or os.getenv("TIEBA_FORUM_KEYWORD", "")
    )
    flags = {
        key: env_bool(f"TIEBA_{key.upper()}", default)
        for key, default in _BOOL_SETTINGS.items()
    }
    limits = {
        key: max(minimum, int(os.getenv(f"TIEBA_{key.upper()}", "") or default))
        for key, (default, minimum) in _INT_SETTINGS.items()
    }
    return TiebaConfig(
        **flags,
        **limits,
        forum_keyword=forum_keywords[0] if forum_keywords else "",
        forum_keywords=forum_keywords,
        browser_headless=env_bool("TIEBA_BROWSER_HEADLESS", True),
        browser_channel=os.getenv("TIEBA_BROWSER_CHANNEL", "").strip(),
        profile_dir=PROFILE_DIR,
        crawler_profile_dir=CRAWLER_PROFILE_DIR,
        state_path=STATE_PATH,
        store_path=STORE_PATH,
    )
