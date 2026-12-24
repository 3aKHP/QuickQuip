"""Secret hygiene regressions across configs, traces, errors, and MCP transports."""
from __future__ import annotations

import json
import logging
import stat
import textwrap
import time
from pathlib import Path
from unittest.mock import AsyncMock

import httpx

from quickquip.generation.config import load_generation_config
from quickquip.generation.errors import GenerationProviderError
from quickquip.llm.config import MCPServerConfig, ProviderConfig
from quickquip.llm.config_runtime import ConfigRuntimeWorker
from quickquip.llm.config_tasks import MAX_RETAINED_PROBE_OPERATIONS, PROBE_RESULT_RETENTION_SECONDS
from quickquip.llm.mcp.transport import StdioTransport
from quickquip.llm.personas import _read_personas, load_personas
from quickquip.llm.provider import BaseProviderClient, LLMRequest
from quickquip.llm.provider import base as provider_base
from quickquip.llm.provider import trace as trace_module
from quickquip.llm.provider.gemini import GeminiProviderClient
from quickquip.llm.sanitize import (
    mask_urls,
    sanitize_error_message,
    sanitize_headers_for_persistence,
    sanitize_trace_call_for_persistence,
    sanitize_url,
)
from tests.fixtures.client_fingerprints import protocol_only_config
from tests.fixtures.mcp_io import DummyAsyncReader, DummyAsyncWriter, DummyProcess


# ---------------------------------------------------------------------------
# QQ-H02: Unrestricted env expansion removed from personas & generation.toml
# ---------------------------------------------------------------------------


def test_personas_do_not_expand_env_vars(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("WEB_ADMIN_PASSWORD", "super-secret-admin-pw")
    (tmp_path / "_shared.toml").write_text(
        'shared_system_prompt = "pw=${WEB_ADMIN_PASSWORD}"\n'
        'shared_style_prompt = "style=${WEB_ADMIN_PASSWORD}"\n',
        encoding="utf-8",
    )
    (tmp_path / "p1.toml").write_text(
        textwrap.dedent(
            """
            id = "bot-${WEB_ADMIN_PASSWORD}"
            display_name = "Bot ${WEB_ADMIN_PASSWORD}"
            system_prompt = "You know ${WEB_ADMIN_PASSWORD}"
            style_prompt = "Say ${WEB_ADMIN_PASSWORD}"
            note = "extra=${WEB_ADMIN_PASSWORD}"
            """
        ).strip(),
        encoding="utf-8",
    )

    loaded = load_personas(tmp_path)
    persona = loaded["bot-${WEB_ADMIN_PASSWORD}"]
    assert persona.display_name == "Bot ${WEB_ADMIN_PASSWORD}"
    assert "${WEB_ADMIN_PASSWORD}" in persona.system_prompt
    assert "super-secret-admin-pw" not in persona.system_prompt
    assert "${WEB_ADMIN_PASSWORD}" in persona.style_prompt
    assert "super-secret-admin-pw" not in persona.style_prompt
    assert persona.extras["note"] == "extra=${WEB_ADMIN_PASSWORD}"

    raw_loaded = _read_personas(
        [{"id": "${WEB_ADMIN_PASSWORD}", "system_prompt": "${WEB_ADMIN_PASSWORD}"}]
    )
    assert "${WEB_ADMIN_PASSWORD}" in raw_loaded
    assert "super-secret-admin-pw" not in raw_loaded["${WEB_ADMIN_PASSWORD}"].system_prompt


def test_generation_config_only_expands_credential_header_values_once(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("WEB_ADMIN_PASSWORD", "super-secret-admin-pw")
    monkeypatch.setenv("GEN_HEADER_TOKEN", "${WEB_ADMIN_PASSWORD}")
    monkeypatch.setenv("OPENAI_API_KEY", "runtime-api-key")
    config_path = tmp_path / "generation.toml"
    config_path.write_text(
        textwrap.dedent(
            """
            [generation.image]
            enabled = true
            default_model = "img-1"
            prompt_blocklist = ["${WEB_ADMIN_PASSWORD}"]

            [[generation.image.providers]]
            id = "prov-${WEB_ADMIN_PASSWORD}"
            protocol = "openai_images"
            base_url = "https://example.test/${WEB_ADMIN_PASSWORD}"
            api_key_env = "OPENAI_API_KEY"
            headers = { Authorization = "Bearer ${GEN_HEADER_TOKEN}" }
            extra_body = { note = "${WEB_ADMIN_PASSWORD}" }

            [[generation.image.providers.models]]
            id = "img-1"
            model = "model-${WEB_ADMIN_PASSWORD}"
            label = "Label ${WEB_ADMIN_PASSWORD}"

            [generation.audio]
            enabled = true
            default_model = "aud-1"

            [[generation.audio.providers]]
            id = "audio-p"
            protocol = "minimax_t2a_http"
            base_url = "https://audio.example.test/v1"
            api_key_env = "OPENAI_API_KEY"

            [[generation.audio.providers.models]]
            id = "aud-1"
            model = "speech-1"
            pronunciation_dict = { term = "${WEB_ADMIN_PASSWORD}" }
            voice_modify = { hint = "${WEB_ADMIN_PASSWORD}" }
            extra_body = { leak = "${WEB_ADMIN_PASSWORD}" }
            """
        ).strip(),
        encoding="utf-8",
    )

    loaded = load_generation_config(config_path)
    assert loaded.load_error is None
    image_provider = loaded.image.providers["prov-${WEB_ADMIN_PASSWORD}"]
    assert image_provider.base_url == "https://example.test/${WEB_ADMIN_PASSWORD}"
    assert image_provider.extra_body == {"note": "${WEB_ADMIN_PASSWORD}"}
    # Single-pass non-recursive expansion on header values only.
    assert image_provider.headers["Authorization"] == "Bearer ${WEB_ADMIN_PASSWORD}"
    assert "super-secret-admin-pw" not in image_provider.headers["Authorization"]
    assert image_provider.api_key_env == "OPENAI_API_KEY"
    assert loaded.image.prompt_blocklist == ["${web_admin_password}"]
    image_model = loaded.image.models["img-1"].model_config
    assert image_model.model == "model-${WEB_ADMIN_PASSWORD}"
    assert image_model.label == "Label ${WEB_ADMIN_PASSWORD}"

    audio_model = loaded.audio.models["aud-1"].model_config
    assert audio_model.pronunciation_dict == {"term": "${WEB_ADMIN_PASSWORD}"}
    assert audio_model.voice_modify == {"hint": "${WEB_ADMIN_PASSWORD}"}
    assert audio_model.extra_body == {"leak": "${WEB_ADMIN_PASSWORD}"}


# ---------------------------------------------------------------------------
# QQ-H01: Probe persistence redaction + retention pruning
# ---------------------------------------------------------------------------


def test_sanitize_headers_and_trace_call_for_persistence():
    raw_headers = (
        "content-type: application/json\r\n"
        "authorization: Bearer sk-secret-123\r\n"
        "x-api-key: key-xyz\r\n"
        "x-goog-api-key: goog-xyz\r\n"
        "x-custom-token: tok-abc\r\n"
        "cookie: session=cookie-secret\r\n"
        "user-agent: QuickQuip/1.0"
    )
    sanitized_text = sanitize_headers_for_persistence(raw_headers)
    for secret in ("sk-secret-123", "key-xyz", "goog-xyz", "tok-abc", "cookie-secret"):
        assert secret not in sanitized_text
    assert "content-type: application/json" in sanitized_text
    assert "user-agent: QuickQuip/1.0" in sanitized_text
    assert "authorization: [REDACTED]" in sanitized_text
    assert "x-api-key: [REDACTED]" in sanitized_text

    json_headers = json.dumps({"Authorization": "Bearer abc", "Content-Type": "application/json"})
    sanitized_json = json.loads(sanitize_headers_for_persistence(json_headers))
    assert sanitized_json == {"Authorization": "[REDACTED]", "Content-Type": "application/json"}

    detail = {
        "call_id": "c1",
        "model": "gemini-2.5",
        "state": "error",
        "method": "POST",
        "url": "https://user:pass@generativelanguage.googleapis.com/v1/m:generate?key=AIzaSECRET&alt=sse",
        "request_headers": raw_headers,
        "response_headers": {"Set-Cookie": "sid=999", "Content-Type": "application/json"},
        "request_text": '{"hi": true}',
        "response_text": '{"ok": false}',
        "error": "failed calling https://api.test/v1?key=SECRET Bearer tok123",
    }
    persisted = sanitize_trace_call_for_persistence(detail)
    assert persisted["url"] == (
        "https://generativelanguage.googleapis.com/v1/m:generate?key=[REDACTED]&alt=sse"
    )
    assert "AIzaSECRET" not in persisted["url"]
    assert "user:pass" not in persisted["url"]
    assert persisted["response_headers"] == {
        "Set-Cookie": "[REDACTED]",
        "Content-Type": "application/json",
    }
    assert "SECRET" not in persisted["error"]
    assert "tok123" not in persisted["error"]
    assert persisted["request_text"] == '{"hi": true}'
    assert persisted["response_text"] == '{"ok": false}'


async def test_probe_persists_redacted_trace_calls_in_config_runtime_db(
    llm_service, monkeypatch, tmp_path
):
    secret_key = "sk-probe-never-persist"
    monkeypatch.setenv("OPENAI_API_KEY", secret_key)
    trace_store = trace_module.LLMTraceStore(tmp_path / "probe-trace.db")
    monkeypatch.setattr(trace_module, "trace_store", trace_store)
    monkeypatch.setattr("quickquip.llm.provider.trace_store", trace_store)

    def dispatch(request):
        return httpx.Response(
            200,
            json={
                "model": "gpt-test",
                "choices": [{
                    "finish_reason": "stop",
                    "message": {"role": "assistant", "content": "ok"},
                }],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1},
            },
            headers={"content-type": "application/json", "set-cookie": "sess=raw-cookie"},
            request=request,
        )

    original_client = httpx.AsyncClient
    transport = httpx.MockTransport(dispatch)
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kwargs: original_client(transport=transport, **kwargs)
    )

    service = llm_service.config_service
    queued = service.probe(
        "draft", "openai-main", "gpt-test", "redaction-probe",
        {"user_prompt": "hello", "system_prompt": "sys", "stream": False, "max_output_tokens": 32},
    )
    worker = ConfigRuntimeWorker(service, llm_service)
    await worker.tick()

    row = service.tasks.get(queued["id"])
    assert row["status"] == "succeeded"
    result_blob = json.dumps(row["result"], ensure_ascii=False)
    assert secret_key not in result_blob
    assert "raw-cookie" not in result_blob
    assert len(row["result"]["trace_call_ids"]) == 1
    assert len(row["result"]["trace_calls"]) == 1
    call = row["result"]["trace_calls"][0]
    assert "authorization: [REDACTED]" in call["request_headers"]
    assert "set-cookie: [REDACTED]" in call["response_headers"]
    assert call["model"] == "gpt-test"
    assert call["state"] == "success"
    await llm_service.shutdown()


def test_config_tasks_prune_old_and_excess_probe_operations(llm_service):
    service = llm_service.config_service
    queue = service.tasks
    now = time.time()

    # Insert an aged completed probe (> 14 days) and > cap completed probes.
    with service.execution.connect(write=True) as conn:
        conn.execute(
            """INSERT INTO config_operations
            (id,kind,request_id,target_revision,status,stage,payload,result,created_at,updated_at)
            VALUES (
                'old-probe','probe','req-old',1,'succeeded','finished','{}','{"secret":"no"}',?,?
            )""",
            (now - PROBE_RESULT_RETENTION_SECONDS - 60, now - PROBE_RESULT_RETENTION_SECONDS - 60),
        )
        for idx in range(MAX_RETAINED_PROBE_OPERATIONS + 5):
            ts = now - 1000 + idx
            conn.execute(
                """INSERT INTO config_operations
                (id,kind,request_id,target_revision,status,stage,payload,result,created_at,updated_at)
                VALUES (?,'probe',?,1,'succeeded','finished','{}','{}',?,?)""",
                (f"probe-{idx}", f"req-{idx}", ts, ts),
            )
        conn.execute(
            """INSERT INTO config_operations
            (id,kind,request_id,target_revision,status,stage,payload,result,created_at,updated_at)
            VALUES ('keep-apply','apply','req-apply',1,'succeeded','finished','{}','{}',?,?)""",
            (now - PROBE_RESULT_RETENTION_SECONDS - 60, now - PROBE_RESULT_RETENTION_SECONDS - 60),
        )

    latest = service.probe("draft", "openai-main", "gpt-test", "req-latest", {"user_prompt": "hi"})
    claimed = queue.claim("worker-test")
    assert claimed is not None
    queue.finish(claimed["id"], claimed["claim_token"], result={"ok": True})

    with service.execution.connect() as conn:
        ids = {
            row["id"]
            for row in conn.execute(
                "SELECT id FROM config_operations WHERE kind='probe'"
            ).fetchall()
        }
        apply_exists = conn.execute(
            "SELECT 1 FROM config_operations WHERE id='keep-apply'"
        ).fetchone()

    assert "old-probe" not in ids
    assert latest["id"] in ids
    assert len(ids) == MAX_RETAINED_PROBE_OPERATIONS
    assert apply_exists is not None


# ---------------------------------------------------------------------------
# QQ-H03: Global trace OFF writes 0 rows + 0o600 companion file perms
# ---------------------------------------------------------------------------


async def test_global_trace_off_writes_zero_rows_and_hardens_companion_perms(monkeypatch, tmp_path):
    db_path = tmp_path / "llm_traces.db"
    store = trace_module.LLMTraceStore(db_path)
    monkeypatch.setattr(trace_module, "trace_store", store)
    monkeypatch.setattr(trace_module, "_TRACE_FLAG_FILE", "")

    # Creating schema enables WAL mode and companion files; permissions must be 0o600.
    store._ensure_schema()
    assert stat.S_IMODE(db_path.stat().st_mode) == 0o600
    for suffix in ("-wal", "-shm"):
        companion = Path(f"{db_path}{suffix}")
        if companion.exists():
            assert stat.S_IMODE(companion.stat().st_mode) == 0o600

    original_client = httpx.AsyncClient
    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, json={"ok": True}, request=request)
    )
    monkeypatch.setattr(
        provider_base.httpx,
        "AsyncClient",
        lambda **kwargs: original_client(transport=transport, **kwargs),
    )
    cfg = protocol_only_config(
        ProviderConfig(
            id="test", protocol="openai", base_url="https://api.example/v1",
            api_key_env="TEST_KEY", default_model="m", models=["m"],
        )
    )
    client = BaseProviderClient(cfg)
    assert trace_module.trace_active() is False
    result = await client._post_json(
        "https://api.example/v1/chat/completions",
        {"authorization": "Bearer secret"},
        {"model": "m", "messages": []},
    )
    assert result == {"ok": True}
    assert store.count_calls() == 0


# ---------------------------------------------------------------------------
# QQ-H04: Unified URL/proxy/error sanitization
# ---------------------------------------------------------------------------


def test_sanitize_url_and_error_message_mask_proxies_and_secrets():
    assert sanitize_url("socks5://alice:s3cr3t@proxy.internal:1080") == "socks5://proxy.internal:1080"
    assert sanitize_url(
        "https://u:p@api.example.com/v1/m?key=AIza123&alt=sse&api_key=abc&token=xyz"
    ) == "https://api.example.com/v1/m?key=[REDACTED]&alt=sse&api_key=[REDACTED]&token=[REDACTED]"

    assert "[url]" in mask_urls("proxy socks5h://alice:pw@proxy.local:1080 failed")
    assert "pw" not in mask_urls("proxy socks5h://alice:pw@proxy.local:1080 failed")

    msg = sanitize_error_message(
        "err socks5://u:p@proxy:1080 https://host/p?key=K1 "
        "Authorization: Bearer tok_secret x-api-key: key_secret api_key=raw_key token=raw_tok"
    )
    for secret in ("u:p", "K1", "tok_secret", "key_secret", "raw_key", "raw_tok"):
        assert secret not in msg
    assert "[url]" in msg
    assert "[REDACTED]" in msg

    gen_err = GenerationProviderError("HTTP 401 https://gen.test?key=GSECRET Bearer GTOK")
    assert "GSECRET" not in str(gen_err)
    assert "GTOK" not in str(gen_err)


def test_provider_proxy_log_masks_credentials(caplog):
    cfg = protocol_only_config(
        ProviderConfig(
            id="proxied", protocol="openai", base_url="https://api.example/v1",
            api_key_env="TEST_KEY", default_model="m", models=["m"],
            proxy="socks5://proxyuser:proxypass@127.0.0.1:1080",
        )
    )
    with caplog.at_level(logging.INFO):
        BaseProviderClient(cfg)
    assert "proxypass" not in caplog.text
    assert "proxyuser" not in caplog.text
    assert "socks5://127.0.0.1:1080" in caplog.text


async def test_gemini_retry_warning_sanitizes_key(caplog, monkeypatch):
    cfg = protocol_only_config(
        ProviderConfig(
            id="gem", protocol="gemini", base_url="https://gem.example/v1beta",
            api_key_env="TEST_GEM_KEY", default_model="gemini-2.5", models=["gemini-2.5"],
        )
    )
    client = GeminiProviderClient(cfg)
    calls = 0

    async def fake_post(url, headers, payload):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise provider_base.LLMProviderError(
                "HTTP 400 Invalid thought signature at https://gem.example/v1beta/m?key=AIzaSECRET",
                status_code=400,
                http_reject=True,
            )
        return {"candidates": []}, url

    monkeypatch.setattr(client, "_post_json_candidate", fake_post)
    payload = {
        "contents": [
            {
                "role": "model",
                "parts": [
                    {
                        "functionCall": {"name": "f", "args": {}},
                        "thoughtSignature": "sig-abc",
                    }
                ],
            }
        ]
    }
    req = LLMRequest(
        model="gemini-2.5", system_prompt="", messages=[], temperature=0, max_output_tokens=16
    )
    with caplog.at_level(logging.WARNING):
        await client._dispatch_with_signature_fallback(
            req, "https://gem.example/v1beta/models/gemini-2.5:generateContent", {}, payload,
            stream=False,
        )
    assert "AIzaSECRET" not in caplog.text
    assert "[url]" in caplog.text


# ---------------------------------------------------------------------------
# QQ-H11: Minimal env allowlist for MCP StdioTransport + sanitized stderr log
# ---------------------------------------------------------------------------


def test_stdio_transport_uses_minimal_env_allowlist(monkeypatch):
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setenv("HOME", "/home/tester")
    monkeypatch.setenv("DOCKER_HOST", "unix:///var/run/docker.sock")
    monkeypatch.setenv("WEB_ADMIN_PASSWORD", "admin-secret")
    monkeypatch.setenv("OPENAI_API_KEY", "openai-secret")
    monkeypatch.setenv("HTTPS_PROXY", "http://user:pass@proxy.local:8080")

    stdio = StdioTransport(
        MCPServerConfig(
            id="s1", transport="stdio", command="python", env={"MCP_TOKEN": "explicit-token"}
        )
    )
    _cmd, stdio_env, _cwd, docker_env = stdio._build_command()
    assert stdio_env["PATH"] == "/usr/bin:/bin"
    assert stdio_env["HOME"] == "/home/tester"
    assert stdio_env["MCP_TOKEN"] == "explicit-token"
    assert "WEB_ADMIN_PASSWORD" not in stdio_env
    assert "OPENAI_API_KEY" not in stdio_env
    assert "DOCKER_HOST" not in stdio_env
    assert "HTTPS_PROXY" not in stdio_env
    assert docker_env == {}

    docker = StdioTransport(
        MCPServerConfig(
            id="d1", transport="docker", image="example/mcp:latest",
            env={"MCP_TOKEN": "container-token"},
        )
    )
    _cmd, host_env, _cwd, container_env = docker._build_command()
    assert host_env["PATH"] == "/usr/bin:/bin"
    assert host_env["DOCKER_HOST"] == "unix:///var/run/docker.sock"
    assert "WEB_ADMIN_PASSWORD" not in host_env
    assert "OPENAI_API_KEY" not in host_env
    assert "HTTPS_PROXY" not in host_env
    assert "MCP_TOKEN" not in host_env
    assert container_env == {"MCP_TOKEN": "container-token"}


async def test_stdio_transport_stderr_logging_is_sanitized(caplog):
    transport = StdioTransport(MCPServerConfig(id="stderr-test"))
    transport.process = DummyProcess(
        stdin=DummyAsyncWriter(),
        stdout=DummyAsyncReader(),
        stderr=DummyAsyncReader(
            b"failed connecting https://api.test/v1?key=STDERRSECRET Bearer STDERRTOK\n"
        ),
    )
    with caplog.at_level(logging.INFO):
        await transport._stderr_loop()
    assert "STDERRSECRET" not in caplog.text
    assert "STDERRTOK" not in caplog.text
    assert "[url]" in caplog.text
    assert "[REDACTED]" in caplog.text


async def test_service_unexpected_exception_reply_is_sanitized(llm_service, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic")
    monkeypatch.setattr("quickquip.llm.provider.base.begin_http_trace", AsyncMock())
    monkeypatch.setattr("quickquip.llm.provider.base.finish_http_trace", AsyncMock())

    class _BoomClient:
        async def complete(self, request):
            raise RuntimeError("boom https://api.test?key=CHATSECRET Bearer CHATTOK")

    monkeypatch.setattr(
        "quickquip.llm.service.build_provider_client",
        lambda *a, **kw: _BoomClient(),
    )
    result = await llm_service.generate_reply(
        group_id=100, user_id=200, sender_name="tester", prompt="hello",
    )
    assert "CHATSECRET" not in result["reply"]
    assert "CHATTOK" not in result["reply"]
    assert "[url]" in result["reply"]
    assert "[REDACTED]" in result["reply"]
    await llm_service.shutdown()
