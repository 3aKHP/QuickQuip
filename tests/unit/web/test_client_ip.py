"""client_ip 信任链测试（QQ-H08 / QQ-V01）：fail-closed 代理头策略、UDS 与严格右向左 IP 解析。"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from starlette.datastructures import Headers

from quickquip.app.web import settings
from quickquip.app.web.client_ip import get_client_ip, is_trusted_proxy_request


@pytest.fixture(autouse=True)
def _no_env_load(monkeypatch):
    monkeypatch.setattr(settings, "load_web_env", lambda: None)
    monkeypatch.delenv("WEB_ADMIN_TRUSTED_PROXIES", raising=False)
    monkeypatch.delenv("WEB_ADMIN_TRUST_PROXY_HEADERS", raising=False)


def _request(
    host: str | None,
    *,
    headers: list[tuple[str, str]] | None = None,
    xff: str | None = None,
):
    raw_headers: list[tuple[str, str]] = []
    if xff is not None:
        raw_headers.append(("x-forwarded-for", xff))
    if headers:
        raw_headers.extend(headers)
    client = SimpleNamespace(host=host) if host is not None else None
    encoded = [(k.encode("latin-1"), v.encode("latin-1")) for k, v in raw_headers]
    return SimpleNamespace(client=client, headers=Headers(raw=encoded))


class TestDefaultUntrustedTcp:
    def test_tcp_loopback_and_private_ignore_xff_by_default(self):
        # 默认 WEB_ADMIN_TRUSTED_PROXIES 为空：直连 TCP 不得盲信伪造 XFF
        assert get_client_ip(_request("127.0.0.1", xff="8.8.8.8")) == "127.0.0.1"
        assert get_client_ip(_request("10.0.0.1", xff="8.8.8.8")) == "10.0.0.1"
        assert get_client_ip(_request("172.18.0.1", xff="8.8.8.8")) == "172.18.0.1"
        assert get_client_ip(_request("::1", xff="8.8.8.8")) == "::1"
        assert is_trusted_proxy_request(_request("127.0.0.1")) is False

    def test_ipv4_mapped_ipv6_direct_peer_is_normalized(self):
        assert get_client_ip(_request("::ffff:127.0.0.1", xff="8.8.8.8")) == "127.0.0.1"
        assert get_client_ip(_request("::ffff:203.0.113.5", xff="1.1.1.1")) == "203.0.113.5"


class TestTrustedProxyTcp:
    @pytest.fixture(autouse=True)
    def _configure_proxies(self, monkeypatch):
        monkeypatch.setenv(
            "WEB_ADMIN_TRUSTED_PROXIES",
            "10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,127.0.0.0/8,::1/128",
        )

    def test_public_direct_peer_ignores_xff(self):
        request = _request("9.9.9.9", xff="1.1.1.1")
        assert get_client_ip(request) == "9.9.9.9"

    def test_private_direct_peer_without_xff_returns_peer(self):
        assert get_client_ip(_request("10.0.0.1")) == "10.0.0.1"
        assert get_client_ip(_request("127.0.0.1")) == "127.0.0.1"

    def test_public_172_outside_rfc1918_is_not_trusted(self):
        request = _request("172.15.0.1", xff="1.1.1.1")
        assert get_client_ip(request) == "172.15.0.1"

    def test_172_16_boundary(self):
        assert get_client_ip(_request("172.16.0.1", xff="8.8.8.8")) == "8.8.8.8"
        assert get_client_ip(_request("172.31.255.254", xff="8.8.8.8")) == "8.8.8.8"
        assert get_client_ip(_request("172.32.0.1", xff="8.8.8.8")) == "172.32.0.1"

    def test_loopback_v6_and_mapped_v4_trusted(self):
        assert get_client_ip(_request("::1", xff="8.8.8.8")) == "8.8.8.8"
        assert get_client_ip(_request("::ffff:127.0.0.1", xff="8.8.8.8")) == "8.8.8.8"

    def test_overwrite_semantics_single_hop(self):
        assert get_client_ip(_request("10.0.0.1", xff="8.8.8.8")) == "8.8.8.8"

    def test_append_semantics_takes_real_client_not_spoofed_left(self):
        request = _request("10.0.0.1", xff="1.2.3.4, 8.8.8.8")
        assert get_client_ip(request) == "8.8.8.8"

    def test_skips_trusted_hops_from_right(self):
        request = _request("10.0.0.1", xff="8.8.8.8, 172.18.0.2")
        assert get_client_ip(request) == "8.8.8.8"

    def test_all_hops_trusted_falls_back_to_direct_peer(self):
        request = _request("10.0.0.1", xff="192.168.1.2, 172.18.0.2")
        assert get_client_ip(request) == "10.0.0.1"

    def test_multiple_xff_headers_collected_in_order(self):
        request = _request(
            "10.0.0.1",
            headers=[
                ("x-forwarded-for", "1.1.1.1"),
                ("x-forwarded-for", "8.8.8.8, 172.18.0.2"),
            ],
        )
        assert get_client_ip(request) == "8.8.8.8"

    def test_invalid_hop_never_returned_verbatim(self):
        assert get_client_ip(_request("10.0.0.1", xff=" ")) == "10.0.0.1"
        assert get_client_ip(_request("10.0.0.1", xff="garbled, 8.8.8.8")) == "8.8.8.8"
        # 非法跳绝不原样返回给限流器或审计日志，且不越过它信任更左侧的伪造跳
        assert get_client_ip(_request("10.0.0.1", xff="garbled")) == "10.0.0.1"
        assert get_client_ip(_request("10.0.0.1", xff="1.2.3.4, garbled")) == "10.0.0.1"


class TestUdsMode:
    def test_uds_none_client_reads_multi_header_xff_right_to_left(self):
        request = _request(
            None,
            headers=[
                ("x-forwarded-for", "1.2.3.4"),
                ("x-forwarded-for", "203.0.113.42"),
            ],
        )
        assert is_trusted_proxy_request(request) is True
        assert get_client_ip(request) == "203.0.113.42"

    def test_uds_skips_configured_trusted_proxy_hops(self, monkeypatch):
        monkeypatch.setenv("WEB_ADMIN_TRUSTED_PROXIES", "127.0.0.1")
        request = _request(None, xff="203.0.113.42, 127.0.0.1")
        assert get_client_ip(request) == "203.0.113.42"

    def test_uds_ssh_tunnel_without_xff_falls_back_to_loopback(self):
        assert get_client_ip(_request(None)) == "127.0.0.1"
        assert get_client_ip(_request("")) == "127.0.0.1"
        assert get_client_ip(_request("/run/quickquip/web.sock")) == "127.0.0.1"

    def test_uds_uses_valid_x_real_ip_when_xff_absent(self):
        req_valid = _request(None, headers=[("x-real-ip", "198.51.100.7")])
        assert get_client_ip(req_valid) == "198.51.100.7"
        req_bad = _request(None, headers=[("x-real-ip", "not-an-ip")])
        assert get_client_ip(req_bad) == "127.0.0.1"

    def test_uds_invalid_xff_does_not_fall_through_to_x_real_ip(self):
        request = _request(
            None,
            headers=[
                ("x-forwarded-for", "1.2.3.4, bad-hop"),
                ("x-real-ip", "198.51.100.7"),
            ],
        )
        assert get_client_ip(request) == "127.0.0.1"

    def test_uds_proxy_headers_disabled_ignores_xff(self, monkeypatch):
        monkeypatch.setenv("WEB_ADMIN_TRUST_PROXY_HEADERS", "false")
        request = _request(None, xff="203.0.113.42")
        assert is_trusted_proxy_request(request) is False
        assert get_client_ip(request) == "127.0.0.1"

    def test_uds_strips_ipv6_brackets_and_maps_v4(self):
        assert get_client_ip(_request(None, xff="[2001:db8::1]")) == "2001:db8::1"
        assert get_client_ip(_request(None, xff="::ffff:203.0.113.9")) == "203.0.113.9"

    def test_uds_rejects_ipv6_scope_id_in_forwarded_headers(self):
        assert get_client_ip(_request(None, xff="2001:db8::1%evil")) == "127.0.0.1"
        assert get_client_ip(_request(None, xff="fe80::1%eth0")) == "127.0.0.1"
        assert (
            get_client_ip(_request(None, headers=[("x-real-ip", "2001:db8::1%evil")]))
            == "127.0.0.1"
        )

    def test_direct_tcp_link_local_strips_scope_id(self):
        assert get_client_ip(_request("fe80::1%eth0")) == "fe80::1"
