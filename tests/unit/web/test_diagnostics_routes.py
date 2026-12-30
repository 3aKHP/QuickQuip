"""Model diagnostics are immutable bot operations and never run in Web."""

from __future__ import annotations

import pytest

from starlette.requests import Request

from quickquip.app.web.routes import diagnostics
from quickquip.app.web.routes.llm_configuration import ProbeBody
from quickquip.llm.config_document import ConfigError


def test_browser_diagnostics_payloads_queue_and_recover_same_operation(config_service):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from quickquip.app.web.routes import llm_configuration

    draft = config_service.read()
    draft["document"]["providers"] = [{
        "id": "p", "protocol": "openai", "base_url": "https://example.test/v1",
        "api_key_env": "SYNTHETIC_KEY", "default_model": "owner/default",
        "models": [{"model": "first"}, {"model": "owner/default"}],
    }]
    config_service.replace(draft["document"], draft["revision"])
    config_service.apply(2, "publish-targets")
    publication = config_service.tasks.claim("bot")
    config_service.publish(publication["id"], publication["claim_token"])
    config_service.tasks.finish(publication["id"], publication["claim_token"])

    app = FastAPI()
    app.include_router(diagnostics.router, prefix="/ops/api")
    app.include_router(llm_configuration.router, prefix="/ops/api")
    with TestClient(app) as client:
        snapshot = client.get("/ops/api/diagnostics/providers").json()
        assert snapshot["revision"] == 2
        assert snapshot["providers"][0]["default_model"] == "owner/default"
        body = {
            "source": snapshot["revision"], "provider_id": "p", "model": "owner/default",
            "request_id": "browser-probe",
        }
        for endpoint in ("providers/probe", "sample-request"):
            if endpoint == "sample-request":
                body = {**body, "request_id": "browser-sample", "user_prompt": "synthetic input",
                        "system_prompt": "test", "stream": False, "max_output_tokens": 256}
            url = "/ops/api/diagnostics/" + endpoint
            queued = client.post(url, json=body)
            assert queued.status_code == 202
            queued = queued.json()
            assert queued["status"] == "queued"
            assert queued["result"] is None
            assert queued["may_charge"] and not queued["automatic_retry"]
            assert client.post(url, json=body).json()["id"] == queued["id"]
            claim = config_service.tasks.claim("bot")
            assert claim["id"] == queued["id"]
            operation_url = "/ops/api/llm-configuration/operations/" + queued["id"]
            assert client.get(operation_url).json()["status"] == "running"
            config_service.tasks.finish(claim["id"], claim["claim_token"], result={"text": "done"})
            completed = client.get(operation_url).json()
            assert completed["status"] == "succeeded"
            assert completed["result"] == {"text": "done"}
            # A lost submission response can be recovered after execution without creating work.
            assert client.post(url, json=body).json()["id"] == queued["id"]
            assert config_service.tasks.claim("bot") is None


def test_probe_queues_explicit_snapshot(config_service):
    draft = config_service.read()
    draft["document"]["providers"] = [
        {
            "id": "p",
            "protocol": "openai",
            "base_url": "https://example.com/v1",
            "api_key_env": "API_KEY",
            "default_model": "m",
            "models": [{"model": "m"}],
        }
    ]
    config_service.replace(draft["document"], 1)
    result = diagnostics.probe_providers(
        ProbeBody(source="draft", provider_id="p", model="m", request_id="probe"),
        Request({"type": "http", "headers": []}),
    )
    assert result["status"] == "queued"
    assert result["kind"] == "probe"
    assert result["target_revision"] == 2
    assert result["may_charge"] and not result["automatic_retry"]
    assert config_service.status()["published_revision"] == 1


def test_probe_unknown_target_rejected(config_service):
    with pytest.raises(ConfigError) as exc:
        diagnostics.probe_providers(
            ProbeBody(provider_id="missing", model="m", request_id="probe"),
            Request({"type": "http", "headers": []}),
        )
    assert exc.value.code in ("invalid_reference", "dependency_conflict")
    assert config_service.tasks.claim("bot") is None


def test_chat_archive_diagnostics_merges_cross_process_runtime_status(tmp_path, monkeypatch):
    import json
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from quickquip.app import message_pipeline
    from quickquip.chat.archive import ChatArchive
    from quickquip.common import paths as common_paths

    archive = ChatArchive(tmp_path / "chat_archive.db")
    archive.record("10001", "张三", "测试消息", message_id="m1")
    status_file = tmp_path / "chat_archive_status.json"

    monkeypatch.setattr(message_pipeline, "chat_archive", archive)
    monkeypatch.setattr(common_paths, "CHAT_ARCHIVE_STATUS_JSON_PATH", status_file)

    app = FastAPI()
    app.include_router(diagnostics.router, prefix="/ops/api")
    with TestClient(app) as client:
        # Without runtime status file: falls back cleanly to local DB stats.
        r1 = client.get("/ops/api/diagnostics/chat-archive")
        assert r1.status_code == 200
        d1 = r1.json()
        assert d1["available"] is True
        assert d1["messages"] == 1
        assert d1["write_degraded"] is False
        assert d1["runtime_status_available"] is False

        # With bot process reporting degraded writes while DB remains readable:
        status_file.write_text(
            json.dumps(
                {
                    "schema": "quickquip.chat-archive-status/1",
                    "updated_at": "2026-12-28T06:00:00+00:00",
                    "pid": 42,
                    "write_degraded": True,
                    "write_failures": 12,
                    "consecutive_write_failures": 5,
                    "recall_write_failures": 1,
                    "last_write_error": "attempt to write a readonly database",
                    "last_write_error_at": "2026-12-28T06:00:00+00:00",
                    "last_write_ok_at": "2026-12-28T05:00:00+00:00",
                }
            ),
            encoding="utf-8",
        )
        r2 = client.get("/ops/api/diagnostics/chat-archive")
        assert r2.status_code == 200
        d2 = r2.json()
        assert d2["available"] is True
        assert d2["messages"] == 1
        assert d2["runtime_status_available"] is True
        assert d2["write_degraded"] is True
        assert d2["write_failures"] == 12
        assert d2["consecutive_write_failures"] == 5
        assert d2["recall_write_failures"] == 1
        assert d2["last_write_error"] == "attempt to write a readonly database"
        assert d2["runtime_pid"] == 42

        # Post-initialization SQLite connect failure must still return HTTP 200 with degraded status
        import sqlite3

        def _failing_connect():
            raise sqlite3.OperationalError("unable to open database file")

        monkeypatch.setattr(archive, "_connect", _failing_connect)
        r3 = client.get("/ops/api/diagnostics/chat-archive")
        assert r3.status_code == 200
        d3 = r3.json()
        assert d3["available"] is False
        assert d3["write_degraded"] is True
        assert d3["runtime_status_available"] is True
        assert d3["write_failures"] == 12
        assert d3["last_write_error"] == "attempt to write a readonly database"

        # Malformed status JSON (null counter) & corrupt UTF-8 must fall back cleanly to HTTP 200
        status_file.write_text(
            json.dumps({"write_degraded": True, "write_failures": None}),
            encoding="utf-8",
        )
        r4 = client.get("/ops/api/diagnostics/chat-archive")
        assert r4.status_code == 200
        assert r4.json()["runtime_status_available"] is False

        status_file.write_bytes(b"\xff\xfe\x00invalid-utf8")
        r5 = client.get("/ops/api/diagnostics/chat-archive")
        assert r5.status_code == 200
        assert r5.json()["runtime_status_available"] is False
