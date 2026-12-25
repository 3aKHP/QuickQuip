from __future__ import annotations

import json

import pytest

from quickquip.common.http_client import HttpResponse
from quickquip.generation.asr import transcribe_audio
from quickquip.generation.config import AsrModelConfig, AsrProviderConfig


@pytest.mark.asyncio
async def test_openai_transcriptions_builds_multipart_request(monkeypatch):
    captured = {}

    async def fake_request(method, url, *, headers, content, trust_env, timeout, verify, **kwargs):
        captured["method"] = method
        captured["url"] = url
        captured["headers"] = dict(headers)
        captured["body"] = content
        captured["trust_env"] = trust_env
        captured["timeout"] = timeout
        captured["verify"] = verify
        return HttpResponse(
            url=url,
            status_code=200,
            headers={"content-type": "application/json"},
            media_type="application/json",
            body=json.dumps({"text": "你好，世界", "language": "zh"}).encode("utf-8"),
        )

    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setattr("quickquip.generation.asr.arequest_upstream_bytes", fake_request)

    result = await transcribe_audio(
        AsrModelConfig(
            id="whisper",
            model="whisper-1",
            language="zh",
            prompt="群聊语音",
        ),
        AsrProviderConfig(
            id="openai-asr",
            protocol="openai_transcriptions",
            base_url="https://example.test/v1",
            api_key_env="OPENAI_API_KEY",
            timeout_seconds=12,
        ),
        b"abc",
        filename="voice.wav",
        mime_type="audio/wav",
    )

    assert result.text == "你好，世界"
    assert result.language == "zh"
    assert captured["method"] == "POST"
    assert captured["url"] == "https://example.test/v1/audio/transcriptions"
    assert captured["timeout"] == 12
    assert captured["trust_env"] is True
    assert captured["verify"] is not None
    assert captured["headers"]["Authorization"] == "Bearer test-key"
    assert "multipart/form-data" in captured["headers"]["Content-Type"]
    assert b'name="model"' in captured["body"]
    assert b"whisper-1" in captured["body"]
    assert b'name="file"; filename="voice.wav"' in captured["body"]
