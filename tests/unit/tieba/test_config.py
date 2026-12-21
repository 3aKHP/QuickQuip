from __future__ import annotations

import os
from pathlib import Path

import pytest

from quickquip.common import env
from quickquip.configuration.errors import ConfigError
from quickquip.configuration.inventory import in_scope
from quickquip.configuration.validation import validate_asset_tree
from quickquip.tieba import config


@pytest.fixture
def config_path(tmp_path, monkeypatch):
    for key in os.environ.copy():
        if key.startswith("TIEBA_"):
            monkeypatch.delenv(key)
    monkeypatch.setattr(env, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(env, "_ROOT_ENV_LOADED", False)
    data_dir = tmp_path / "data" / "tieba"
    monkeypatch.setattr(config, "DATA_DIR", data_dir)
    monkeypatch.setattr(config, "PROFILE_DIR", data_dir / "profile")
    monkeypatch.setattr(config, "CRAWLER_PROFILE_DIR", data_dir / "crawler_profile")
    monkeypatch.setattr(config, "STATE_PATH", data_dir / "storage_state.json")
    monkeypatch.setattr(config, "STORE_PATH", data_dir / "pool.db")
    path = tmp_path / "config" / "tieba.toml"
    path.parent.mkdir()
    monkeypatch.setattr(config, "CONFIG_TIEBA_TOML", path)
    return path


def test_toml_is_authoritative_when_present(config_path, tmp_path, monkeypatch):
    (tmp_path / ".env").write_text("TIEBA_ENABLED=true\n", encoding="utf-8")
    monkeypatch.setenv("TIEBA_MAX_POOL_SIZE", "invalid")
    monkeypatch.setenv("TIEBA_BROWSER_HEADLESS", "false")
    config_path.write_text('forum_keywords = [" 测试吧 ", "测试", "第二吧"]\n', encoding="utf-8")

    loaded = config.load_tieba_config()

    assert config.tieba_config_source() == "toml"
    assert loaded.enabled is False
    assert loaded.max_pool_size == 240
    assert loaded.browser_headless is True
    assert loaded.forum_keywords == ("测试", "第二")
    assert loaded.profile_dir.is_dir()
    assert loaded.crawler_profile_dir.is_dir()
    assert env._ROOT_ENV_LOADED is False


@pytest.mark.parametrize("keywords, expected", [
    ("TIEBA_FORUM_KEYWORDS='甲吧,乙吧|甲'\nTIEBA_FORUM_KEYWORD=丙\n", ("甲", "乙")),
    ("TIEBA_FORUM_KEYWORD=丙吧\n", ("丙",)),
])
def test_load_reads_root_env_when_toml_missing(
    config_path, tmp_path, monkeypatch, keywords, expected,
):
    # Track dotenv's writes so monkeypatch can restore the process environment.
    for key in (
        "TIEBA_ENABLED", "TIEBA_MAX_POOL_SIZE", "TIEBA_FORUM_KEYWORDS", "TIEBA_FORUM_KEYWORD",
    ):
        monkeypatch.setenv(key, "")
        monkeypatch.delenv(key)
    (tmp_path / ".env").write_text(
        "TIEBA_ENABLED=true\nTIEBA_MAX_POOL_SIZE=80\n" + keywords, encoding="utf-8",
    )

    loaded = config.load_tieba_config(config_path)

    assert config.tieba_config_source(config_path) == "env_fallback"
    assert loaded.enabled is True
    assert loaded.max_pool_size == 80
    assert loaded.forum_keywords == expected


@pytest.mark.parametrize(("content", "field"), [
    ('enabled = "true"', "enabled"),
    ("prefer_image_threads = 1", "prefer_image_threads"),
    ('forum_keywords = "测试"', "forum_keywords"),
    ('forum_keywords = ["测试", 1]', "forum_keywords"),
    ("sync_interval_seconds = 59", "sync_interval_seconds"),
    ("max_pool_size = 19", "max_pool_size"),
    ("max_pool_size = true", "max_pool_size"),
    ("max_pool_size = 240.0", "max_pool_size"),
    ("detail_fetch_limit = 0", "detail_fetch_limit"),
    ("recent_sent_limit = 0", "recent_sent_limit"),
    ("random_avoid_recent = -1", "random_avoid_recent"),
    ("unexpected = true", "unexpected"),
    ("browser = []", "browser"),
    ("[browser]\nheadless = 1", "browser.headless"),
    ("[browser]\nchannel = true", "browser.channel"),
    ("[browser]\nother = true", "other"),
])
def test_invalid_toml_is_rejected(config_path, content, field):
    config_path.write_text(content, encoding="utf-8")

    with pytest.raises(ValueError, match=field):
        config.load_tieba_config_from_toml(config_path)

    assert not config.DATA_DIR.exists()


def test_existing_invalid_toml_does_not_fall_back(config_path, monkeypatch):
    monkeypatch.setenv("TIEBA_ENABLED", "true")
    config_path.write_text("enabled = [", encoding="utf-8")

    with pytest.raises(ValueError):
        config.load_tieba_config()


def test_serialization_round_trip(config_path, tmp_path):
    config_path.write_text(
        'enabled = true\n'
        'forum_keywords = ["测试吧", "尾吧吧", "引号\\"名"]\n'
        'sync_interval_seconds = 120\nmax_pool_size = 21\n'
        'detail_fetch_limit = 1\nrecent_sent_limit = 1\nrandom_avoid_recent = 0\n'
        'prefer_image_threads = false\n'
        '[browser]\nheadless = false\nchannel = "a\\\\b\\t中文"\n',
        encoding="utf-8",
    )
    loaded = config.load_tieba_config_from_toml(config_path)
    target = tmp_path / "nested" / "other.toml"

    assert config.save_tieba_config_toml(loaded, target) == target
    assert target.read_bytes() == config.serialize_tieba_config_toml(loaded).encode("utf-8")
    assert b"\r" not in target.read_bytes()
    assert config.load_tieba_config_from_toml(target) == loaded


def test_validate_asset_tree_accepts_tieba_example(config_path, tmp_path):
    config_path.write_bytes(Path("config/tieba.toml.example").read_bytes())

    assert in_scope("config/tieba.toml")
    validate_asset_tree(tmp_path)
    assert not config.DATA_DIR.exists()


def test_validate_asset_tree_rejects_invalid_tieba_config(config_path, tmp_path):
    config_path.write_text("max_pool_size = true", encoding="utf-8")

    with pytest.raises(ConfigError) as exc:
        validate_asset_tree(tmp_path)

    assert exc.value.code == "invalid_asset"
    assert exc.value.field_path == "config/tieba.toml"
    assert not config.DATA_DIR.exists()
