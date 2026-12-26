"""app.web.settings 的 WEB_ADMIN_HOST/PORT getter 测试（PR #145）。"""

from __future__ import annotations

import pytest

from quickquip.app.web import settings


@pytest.fixture(autouse=True)
def _no_env_load(monkeypatch):
    """getter 内的 load_web_env 会读真实根目录 .env，测试环境改为 no-op 保持 hermetic。"""
    monkeypatch.setattr(settings, "load_web_env", lambda: None)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, 5104),       # 未设置
        ("", 5104),         # 空串
        ("  ", 5104),       # 空白
        ("abc", 5104),      # 非数字回退默认
        ("-5", 1),          # 收敛到下界
        ("0", 1),
        ("99999", 65535),   # 收敛到上界
        ("5104", 5104),
        ("55104", 55104),
    ],
)
def test_get_web_admin_port(monkeypatch, raw, expected):
    if raw is None:
        monkeypatch.delenv("WEB_ADMIN_PORT", raising=False)
    else:
        monkeypatch.setenv("WEB_ADMIN_PORT", raw)
    assert settings.get_web_admin_port() == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, "127.0.0.1"),
        ("", "127.0.0.1"),
        ("  ", "127.0.0.1"),
        ("0.0.0.0", "0.0.0.0"),  # 通配绑定地址原样返回；连接侧回退由 webview_launcher 负责
        ("192.168.1.2", "192.168.1.2"),
    ],
)
def test_get_web_admin_host(monkeypatch, raw, expected):
    if raw is None:
        monkeypatch.delenv("WEB_ADMIN_HOST", raising=False)
    else:
        monkeypatch.setenv("WEB_ADMIN_HOST", raw)
    assert settings.get_web_admin_host() == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, 0o660),
        ("", 0o660),
        ("0600", 0o600),
        ("0640", 0o640),
        ("0660", 0o660),
        ("0666", 0o666),
    ],
)
def test_get_web_admin_uds_mode_valid(monkeypatch, raw, expected):
    if raw is None:
        monkeypatch.delenv("WEB_ADMIN_UDS_MODE", raising=False)
    else:
        monkeypatch.setenv("WEB_ADMIN_UDS_MODE", raw)
    assert settings.get_web_admin_uds_mode() == expected


@pytest.mark.parametrize("bad", ["0777", "0755", "0400", "4660", "0668", "not-octal"])
def test_get_web_admin_uds_mode_rejects_invalid(monkeypatch, bad):
    monkeypatch.setenv("WEB_ADMIN_UDS_MODE", bad)
    with pytest.raises(ValueError):
        settings.get_web_admin_uds_mode()


def test_get_web_admin_allowed_hosts_and_trusted_proxies(monkeypatch):
    monkeypatch.delenv("WEB_ADMIN_ALLOWED_HOSTS", raising=False)
    assert settings.get_web_admin_allowed_hosts() == ("localhost", "127.0.0.1", "[::1]", "::1")

    monkeypatch.setenv("WEB_ADMIN_ALLOWED_HOSTS", " Admin.Example.com , *.ops.local ")
    assert settings.get_web_admin_allowed_hosts() == ("admin.example.com", "*.ops.local")

    monkeypatch.delenv("WEB_ADMIN_TRUSTED_PROXIES", raising=False)
    assert settings.get_web_admin_trusted_proxies() == ()

    monkeypatch.setenv("WEB_ADMIN_TRUSTED_PROXIES", "127.0.0.1, invalid-cidr, 172.18.0.0/16")
    nets = settings.get_web_admin_trusted_proxies()
    assert [str(n) for n in nets] == ["127.0.0.1/32", "172.18.0.0/16"]

    monkeypatch.delenv("WEB_ADMIN_TRUST_PROXY_HEADERS", raising=False)
    assert settings.should_trust_proxy_headers_on_uds() is True
    monkeypatch.setenv("WEB_ADMIN_TRUST_PROXY_HEADERS", "false")
    assert settings.should_trust_proxy_headers_on_uds() is False
    monkeypatch.setenv("WEB_ADMIN_TRUST_PROXY_HEADERS", "typo-val")
    assert settings.should_trust_proxy_headers_on_uds() is False
