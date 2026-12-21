from __future__ import annotations

import json

import httpx
import pytest

from quickquip.llm.config import ProviderConfig
from quickquip.llm.provider import LLMProviderError, LLMRequest, build_provider_client
from quickquip.llm.provider.base import BaseProviderClient
from quickquip.llm.provider.moderation import (
    format_provider_error_reply,
    is_moderation_rejection,
    provider_error_log_detail,
)
from quickquip.llm.session import create_session_identity
from quickquip.llm.tools import LLMConversationMessage
from tests.fixtures.client_fingerprints import protocol_only_config


@pytest.mark.parametrize(
    ("protocol", "stream", "status", "error"),
    [
        ("openai", True, 400, {"code": "REQUEST_REJECTED"}),
        ("claude", False, 403, {"type": "invalid_request", "message": "Content moderation"}),
        ("gemini", True, 400, {"message": "内容审计命中风险规则"}),
        ("openai_responses", False, 403, {"type": "content_policy_violation"}),
    ],
)
async def test_http_rejections_from_provider_adapters(monkeypatch, protocol, stream, status, error):
    monkeypatch.setenv("SYNTHETIC_MODERATION_KEY", "test-key")
    provider = protocol_only_config(ProviderConfig(
        id="test", protocol=protocol, base_url="https://provider.test/v1",
        api_key_env="SYNTHETIC_MODERATION_KEY", default_model="m", models=["m"],
        stream_enabled=stream,
    ))
    request = LLMRequest(
        model="m", system_prompt="Test", messages=[LLMConversationMessage("user", "Question")],
        temperature=None, max_output_tokens=32, session=create_session_identity(),
    )
    body = {
        "padding": "x" * 250,
        "request_id": "synthetic-request",
        "error": error,
        "url": "https://provider.test/path?key=synthetic",
    }
    transport = httpx.MockTransport(lambda _: httpx.Response(status, text=json.dumps(body)))
    monkeypatch.setattr(BaseProviderClient, "_client_kwargs", lambda *args, **kw: {
        "transport": transport,
    })

    with pytest.raises(LLMProviderError) as caught:
        await build_provider_client(provider).complete(request)

    # The HTTP body retains the marker beyond the exception's response excerpt.
    assert next(iter(error.values())) not in str(caught.value)
    assert is_moderation_rejection(caught.value)
    detail = provider_error_log_detail(caught.value)
    assert "synthetic-request" in detail
    assert "key=synthetic" not in detail
    reply = format_provider_error_reply(caught.value)
    assert "上游内容审核拦截" in reply
    assert "synthetic-request" not in reply


@pytest.mark.parametrize("message", [
    'HTTP 400 {"error": {"code": "REQUEST_FILTERED", "message": 403}}',
    "HTTP 400 source.rule.flagged",
    "HTTP 400 The request contains sensitive words",
])
def test_default_patterns_in_unwrapped_error_text(message):
    assert is_moderation_rejection(LLMProviderError(message, status_code=400, http_reject=True))


@pytest.mark.parametrize(("status", "http_reject"), [(400, False), (401, True), (500, True)])
def test_classification_requires_an_http_400_or_403_rejection(status, http_reject):
    error = LLMProviderError("request_rejected", status_code=status, http_reject=http_reject)
    assert not is_moderation_rejection(error)


def test_patterns_override_defaults_and_can_disable_matching():
    error = LLMProviderError(
        "HTTP 403 request_rejected Custom Gateway Rule", status_code=403, http_reject=True,
    )
    assert is_moderation_rejection(error, patterns=None)
    assert is_moderation_rejection(error, patterns=[" ", "  CUSTOM gateway RULE  "])
    assert not is_moderation_rejection(error, patterns=["other"])
    assert not is_moderation_rejection(error, patterns=[])
    assert not is_moderation_rejection(error, patterns=[" "])


def test_provider_error_log_bounds_gateway_body_after_masking_urls():
    error = LLMProviderError("HTTP 502", status_code=502, http_reject=True)
    request = httpx.Request("POST", "https://provider.test")
    body = f'<html>https://provider.test/{"x" * 2000} {"detail " * 400}</html>'
    response = httpx.Response(502, text=body, request=request)
    error.__cause__ = httpx.HTTPStatusError("Bad gateway", request=request, response=response)

    detail = provider_error_log_detail(error)
    assert detail.startswith("<html>[url] detail")
    assert len(detail) == 2000


def test_provider_error_replies_hide_upstream_details():
    detail = '{"error":{"message":"upstream detail","request_id":"synthetic-request"}}'
    http_error = LLMProviderError(f"HTTP 429 {detail}", status_code=429, http_reject=True)
    protocol_error = LLMProviderError(f"Responses 流失败：{detail}", status_code=400)
    invalid_body = LLMProviderError(f"响应非 JSON：gateway error {detail}")
    invalid_body.__cause__ = json.JSONDecodeError("invalid body", detail, 0)
    transport_error = LLMProviderError(f"connection timed out {detail}", transport=True)
    replies = [format_provider_error_reply(error) for error in (
        http_error, protocol_error, invalid_body, transport_error,
    )]
    assert "HTTP 429" in replies[0]
    assert "超时" in replies[-1]
    for reply in replies:
        assert "synthetic-request" not in reply
        assert "upstream detail" not in reply
    assert "invalid option at [url]" in format_provider_error_reply(
        LLMProviderError("invalid option at https://provider.test/path?key=synthetic")
    )
