from __future__ import annotations

import os

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from quickquip.app.web.audit import AuditLogger
from quickquip.app.web.routes import tieba
from quickquip.tieba import config
from quickquip.tieba.service import TiebaService


_CONFIG_URL = "/ops/api/tieba/config"
_DEFAULTS = {
    "enabled": False,
    "forum_keywords": [],
    "sync_interval_seconds": 900,
    "max_pool_size": 240,
    "detail_fetch_limit": 18,
    "recent_sent_limit": 30,
    "random_avoid_recent": 30,
    "prefer_image_threads": True,
    "browser_headless": True,
    "browser_channel": "",
}


@pytest.fixture
def config_path(tmp_path, monkeypatch):
    for key in os.environ.copy():
        if key.startswith("TIEBA_"):
            monkeypatch.delenv(key)
    monkeypatch.setattr(config, "load_project_env_files", lambda: None)
    data_dir = tmp_path / "data" / "tieba"
    monkeypatch.setattr(config, "DATA_DIR", data_dir)
    monkeypatch.setattr(config, "PROFILE_DIR", data_dir / "profile")
    monkeypatch.setattr(config, "CRAWLER_PROFILE_DIR", data_dir / "crawler_profile")
    monkeypatch.setattr(config, "STATE_PATH", data_dir / "storage_state.json")
    monkeypatch.setattr(config, "STORE_PATH", data_dir / "pool.db")
    path = tmp_path / "config" / "tieba.toml"
    path.parent.mkdir()
    monkeypatch.setattr(tieba, "_CONFIG_PATH", path)
    return path


@pytest.fixture
def service(config_path, monkeypatch):
    from quickquip.app import message_pipeline

    service = TiebaService(config.load_tieba_config(config_path))
    monkeypatch.setattr(message_pipeline, "tieba_service", service)
    return service


@pytest.fixture
def audit(config_path, monkeypatch):
    audit = AuditLogger(config_path.parent.parent / "data" / "audit.db")
    monkeypatch.setattr(tieba, "audit_logger", audit)
    return audit


@pytest.fixture
def client(service, audit):
    app = FastAPI()
    app.include_router(tieba.router, prefix="/ops/api")
    with TestClient(app) as client:
        yield client


def test_get_env_fallback(client, service, monkeypatch):
    monkeypatch.setenv("TIEBA_FORUM_KEYWORD", "测试吧")
    monkeypatch.setenv("TIEBA_ENABLED", "true")

    response = client.get(_CONFIG_URL)

    assert response.status_code == 200
    assert response.json() == {
        **_DEFAULTS,
        "source": "env_fallback",
        "config_path": "config/tieba.toml",
        "enabled": True,
        "forum_keywords": ["测试"],
    }
    assert service.config.forum_keywords == ("测试",)


def test_get_uses_toml_even_when_env_is_set(client, service, config_path, monkeypatch):
    config_path.write_text(
        'forum_keywords = ["文件吧"]\nsync_interval_seconds = 360\n'
        '[browser]\nheadless = false\nchannel = "chrome"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("TIEBA_ENABLED", "true")
    monkeypatch.setenv("TIEBA_FORUM_KEYWORD", "环境吧")

    response = client.get(_CONFIG_URL)

    assert response.status_code == 200
    assert response.json() == {
        **_DEFAULTS,
        "source": "toml",
        "config_path": "config/tieba.toml",
        "forum_keywords": ["文件"],
        "sync_interval_seconds": 360,
        "browser_headless": False,
        "browser_channel": "chrome",
    }
    assert service.crawler.config.browser_channel == "chrome"


def test_put_persists_reloads_and_audits(client, service, config_path, audit, monkeypatch):
    monkeypatch.setenv("TIEBA_FORUM_KEYWORDS", "回退吧")
    payload = {
        **_DEFAULTS,
        "enabled": True,
        "forum_keywords": [" 测试吧 ", "测试", " ", "尾吧吧"],
        "max_pool_size": 123,
        "random_avoid_recent": 0,
        "recent_sent_limit": 7,
        "browser_headless": False,
        "browser_channel": "  chrome  ",
    }
    assert not config_path.exists()

    response = client.put(_CONFIG_URL, json=payload)

    assert response.status_code == 200
    expected = {
        **payload,
        "source": "toml",
        "config_path": "config/tieba.toml",
        "forum_keywords": ["测试", "尾吧"],
        "browser_channel": "chrome",
    }
    assert response.json() == expected
    assert config.load_tieba_config_from_toml(config_path) == service.config
    assert service.crawler.config is service.config
    assert service.store.max_threads == 123
    assert service.store.recent_sent_limit == 7

    entries, total = audit.query(target_type="tieba_config")
    assert total == 1
    entry = entries[0]
    assert entry["action"] == "update"
    assert entry["target_id"] == "config/tieba.toml"
    assert entry["summary_before"]["source"] == "env_fallback"
    assert entry["summary_before"]["forum_keywords"] == ["回退"]
    assert entry["summary_after"] == expected


@pytest.mark.parametrize(("field", "value"), [
    ("enabled", "true"),
    ("prefer_image_threads", 1),
    ("browser_headless", 0),
    ("sync_interval_seconds", 59),
    ("sync_interval_seconds", 86401),
    ("max_pool_size", 19),
    ("max_pool_size", 5001),
    ("max_pool_size", 240.0),
    ("detail_fetch_limit", 0),
    ("detail_fetch_limit", 201),
    ("recent_sent_limit", 0),
    ("recent_sent_limit", 1001),
    ("random_avoid_recent", True),
    ("random_avoid_recent", -1),
    ("random_avoid_recent", 1001),
    ("forum_keywords", "测试"),
    ("forum_keywords", [1]),
    ("forum_keywords", ["分/隔"]),
    ("forum_keywords", ["a" * 33]),
    ("browser_channel", 1),
    ("browser_channel", "x" * 65),
    ("browser_channel", "chrome\x00"),
    ("browser_channel", "\tchrome"),
    ("unexpected", True),
])
def test_put_rejects_invalid_payload(client, config_path, field, value):
    response = client.put(_CONFIG_URL, json={**_DEFAULTS, field: value})

    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"][:2] == ["body", field]
    assert not config_path.exists()


def test_put_rejects_active_configuration_maintenance(client, config_path, audit):
    marker = config_path.parent.parent / "data" / "config-sync" / "maintenance.json"
    marker.parent.mkdir(parents=True)
    marker.write_text('{"token": "other-operation"}', encoding="utf-8")
    original = "enabled = false\n"
    config_path.write_text(original, encoding="utf-8")

    response = client.put(_CONFIG_URL, json={**_DEFAULTS, "enabled": True})

    assert response.status_code == 409
    assert "maintenance is active" in response.json()["detail"]
    assert config_path.read_text(encoding="utf-8") == original
    assert audit.query(target_type="tieba_config")[1] == 0
