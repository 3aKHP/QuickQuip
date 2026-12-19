from __future__ import annotations

import asyncio

from quickquip.llm.config import LLMConfig, ProviderConfig
from quickquip.llm.provider_health import (
    ProviderHealth,
    format_probe_results,
    probe_all_providers,
    probe_provider,
)


def _make_provider(
    *,
    id: str = "p1",
    api_key_env: str = "TEST_PROBE_KEY",
    default_model: str = "gpt-test",
) -> ProviderConfig:
    return ProviderConfig(
        id=id,
        protocol="openai",
        base_url="https://example.test",
        api_key_env=api_key_env,
        default_model=default_model,
        models=[default_model],
    )


class _FakeClient:
    """假 provider client：根据 side_effect 决定 complete 的行为。

    probe_provider 只关心 complete 是否抛异常，返回值不读取。
    """

    def __init__(self, *, complete_side_effect: BaseException | None = None) -> None:
        self._side_effect = complete_side_effect

    async def complete(self, request):
        if self._side_effect is not None:
            raise self._side_effect
        return object()  # probe 不读返回值


def _patch_client(monkeypatch, factory):
    # probe_provider 会传 retry_policy=（探活关闭自动重试），桩吸收关键字参数
    monkeypatch.setattr(
        "quickquip.llm.provider.build_provider_client",
        lambda provider, **_kwargs: factory(provider),
    )


async def test_probe_provider_ok(monkeypatch):
    monkeypatch.setenv("TEST_PROBE_KEY", "fake-key")
    _patch_client(monkeypatch, lambda provider: _FakeClient())

    result = await probe_provider(_make_provider())

    assert result.status == "ok"
    assert result.provider_id == "p1"
    assert result.model == "gpt-test"
    assert result.latency_ms is not None and result.latency_ms >= 0
    assert result.error == ""


async def test_probe_provider_timeout(monkeypatch):
    monkeypatch.setenv("TEST_PROBE_KEY", "fake-key")
    _patch_client(
        monkeypatch,
        lambda provider: _FakeClient(complete_side_effect=asyncio.TimeoutError()),
    )

    result = await probe_provider(_make_provider())

    assert result.status == "error"
    assert result.error == "timeout"
    assert result.latency_ms is not None


async def test_probe_provider_error_captures_type_name(monkeypatch):
    monkeypatch.setenv("TEST_PROBE_KEY", "fake-key")

    class _ConnError(Exception):
        pass

    _patch_client(
        monkeypatch,
        lambda provider: _FakeClient(complete_side_effect=_ConnError("boom")),
    )

    result = await probe_provider(_make_provider())

    assert result.status == "error"
    assert result.error == "_ConnError"


async def test_probe_provider_skipped_when_api_key_unset(monkeypatch):
    """api_key_env 已配置但环境变量未设：应跳过且不构造 client（不计费）。"""
    monkeypatch.delenv("TEST_PROBE_KEY", raising=False)

    built = {"count": 0}

    def _factory(provider):
        built["count"] += 1
        return _FakeClient()

    _patch_client(monkeypatch, _factory)

    result = await probe_provider(_make_provider())

    assert result.status == "skipped"
    assert result.error == "api_key_missing"
    assert built["count"] == 0  # 没发请求 = 没扣费


async def test_probe_provider_skipped_when_no_env_name(monkeypatch):
    result = await probe_provider(_make_provider(api_key_env=""))

    assert result.status == "skipped"
    assert result.error == "api_key_missing"


async def test_probe_provider_explicit_model_used(monkeypatch):
    monkeypatch.setenv("TEST_PROBE_KEY", "fake-key")
    captured = {}

    class _CaptureClient:
        async def complete(self, request):
            captured["model"] = request.model
            return object()

    _patch_client(monkeypatch, lambda provider: _CaptureClient())

    result = await probe_provider(_make_provider(), model="custom-model")

    assert result.model == "custom-model"
    assert captured["model"] == "custom-model"


async def test_probe_all_providers_runs_concurrently(monkeypatch):
    """所有请求均能在任一请求完成前进入 provider。"""
    monkeypatch.setenv("TEST_PROBE_KEY", "fake-key")
    config = LLMConfig()
    config.providers = {f"p{i}": _make_provider(id=f"p{i}") for i in range(3)}
    all_started = asyncio.Event()
    started = 0

    class _RendezvousClient:
        async def complete(self, request):
            nonlocal started
            started += 1
            if started == len(config.providers):
                all_started.set()
            await all_started.wait()
            return object()

    _patch_client(monkeypatch, lambda provider: _RendezvousClient())
    results = await asyncio.wait_for(probe_all_providers(config), timeout=2)

    assert {r.provider_id for r in results} == set(config.providers)
    assert all(r.status == "ok" for r in results)


async def test_probe_all_providers_empty_config():
    assert await probe_all_providers(LLMConfig()) == []


async def test_probe_all_providers_skips_disabled(monkeypatch):
    """enabled = false 的 provider 不参与探活（不出结果、不建 client）。"""
    monkeypatch.setenv("TEST_PROBE_KEY", "fake-key")

    built_for: list[str] = []

    def factory(provider):
        built_for.append(provider.id)
        return _FakeClient()

    _patch_client(monkeypatch, factory)

    config = LLMConfig()
    config.providers = {
        "p-on": _make_provider(id="p-on"),
        "p-off": _make_provider(id="p-off", api_key_env="OFF_KEY"),
    }
    config.providers["p-off"].enabled = False

    results = await probe_all_providers(config)

    assert [r.provider_id for r in results] == ["p-on"]
    assert built_for == ["p-on"]


def test_format_probe_results_mixed_statuses():
    results = [
        ProviderHealth("p1", "m1", "ok", latency_ms=120.5),
        ProviderHealth("p2", "m2", "skipped", error="api_key_missing"),
        ProviderHealth("p3", "m3", "error", latency_ms=5000.0, error="timeout"),
        ProviderHealth("p4", "m4", "error", latency_ms=88.0, error="ConnectionError"),
    ]
    text = format_probe_results(results)

    assert "p1" in text and "正常" in text
    assert "p2" in text and "api_key 未设置" in text
    assert "p3" in text and "超时" in text
    assert "p4" in text and "ConnectionError" in text


def test_provider_health_as_dict():
    h = ProviderHealth("p1", "m1", "ok", latency_ms=50.0)
    assert h.as_dict() == {
        "provider_id": "p1",
        "model": "m1",
        "status": "ok",
        "latency_ms": 50.0,
        "error": "",
    }


async def test_probe_provider_forwards_provider_temperature_and_relaxed_budget(monkeypatch):
    from dataclasses import replace
    from quickquip.llm.provider_health import PROBE_TIMEOUT_SECONDS, _PROBE_MAX_TOKENS

    assert PROBE_TIMEOUT_SECONDS == 15.0
    assert _PROBE_MAX_TOKENS == 16
    monkeypatch.setenv("TEST_PROBE_KEY", "fake-key")
    captured = []

    class _CaptureClient:
        async def complete(self, request):
            captured.append(request)
            return object()

    _patch_client(monkeypatch, lambda provider: _CaptureClient())
    await probe_provider(_make_provider())
    await probe_provider(replace(_make_provider(), temperature=0.7))

    assert captured[0].temperature is None
    assert captured[0].max_output_tokens == 16
    assert captured[1].temperature == 0.7


async def test_probe_provider_uses_short_system_prompt_when_placeholder_active(monkeypatch):
    from dataclasses import replace

    monkeypatch.setenv("TEST_PROBE_KEY", "fake-key")
    captured = []

    class _CaptureClient:
        async def complete(self, request):
            captured.append(request)
            return object()

    _patch_client(monkeypatch, lambda provider: _CaptureClient())
    base = replace(_make_provider(), protocol="openai_responses")
    # Default instructions mode / empty placeholder keep empty system_prompt
    await probe_provider(base)
    await probe_provider(replace(base, responses_system_prompt_placement="developer_input"))
    await probe_provider(
        replace(base, responses_instructions_placeholder="Follow the developer instructions.")
    )
    # Active developer_input + non-empty placeholder exercises the developer + placeholder path
    await probe_provider(
        replace(
            base,
            responses_system_prompt_placement="developer_input",
            responses_instructions_placeholder="Follow the developer instructions.",
        )
    )

    assert [req.system_prompt for req in captured] == ["", "", "", "Reply briefly."]
