from __future__ import annotations

import copy
import json
from pathlib import Path
import time

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from quickquip.app.web import auth
from quickquip.app.web.auth_credentials import commit_totp_init
from quickquip.app.web.routes import (
    config as config_routes,
    diagnostics as diagnostics_routes,
    environment as env_routes,
    llm_configuration as llm_config_routes,
    llm_runtime as llm_runtime_routes,
    logs as logs_routes,
    skills as skills_routes,
)
from quickquip.app.web.totp import (
    compute_totp,
    decode_secret_b32,
    generate_secret_b32,
    time_step_for_timestamp,
)
from quickquip.common.sanitize import (
    sanitize_operation_for_response,
    sanitize_url_location,
    summarize_trace_error,
)
from quickquip.config_sync.compose import Compose
from quickquip.configuration.errors import ConfigError as SyncConfigError
from quickquip.llm.config_document import (
    ConfigError,
    compile_document,
    empty_document,
    validate_document,
)
from quickquip.llm.config_service import AuthorizationContext, ConfigService
from quickquip.llm.provider.trace import LLMTraceStore

_ORIGIN = {"Origin": "http://testserver"}


def _minimal_doc() -> dict:
    doc = empty_document()
    doc["providers"] = [
        {
            "id": "demo",
            "protocol": "openai",
            "base_url": "https://api.example.com/v1",
            "api_key_env": "DEMO_API_KEY",
            "default_model": "demo-chat",
            "enabled": True,
            "headers": {},
            "fallback_urls": [],
            "proxy": "",
            "auth_method": "bearer",
            "parameters": {"temperature": 0.7},
            "models": [{"model": "demo-chat", "enabled": True}],
            "aliases": [],
        }
    ]
    doc["settings"]["mcp"] = {"enabled": False, "servers": []}
    return doc


@pytest.fixture
def sudo_web_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    state_dir = tmp_path / "web-state"
    state_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("QUICKQUIP_WEB_ADMIN_STATE_DIR", str(state_dir))
    monkeypatch.setenv("WEB_ADMIN_PASSWORD", "admin-pass-123")
    monkeypatch.delenv("WEB_ADMIN_STEP_UP_REQUIRED", raising=False)
    monkeypatch.setattr(auth, "load_web_env", lambda: None)
    monkeypatch.setattr("quickquip.app.web.settings.load_web_env", lambda: None)
    auth._session_store.cache_clear()
    with auth._login_lock:
        auth._login_fails.clear()
        auth._login_bans.clear()
    with auth._totp_ip_lock:
        auth._totp_ip_fails.clear()
        auth._totp_ip_bans.clear()

    secret_b32 = generate_secret_b32()
    commit_totp_init(
        state_dir,
        session_store=auth._session_store(),
        expected_generation=0,
        secret_b32=secret_b32,
    )

    app = FastAPI()

    @app.exception_handler(auth.WebAdminAuthError)
    async def _auth_handler(request, exc):
        return auth.auth_error_response(exc)

    app.include_router(auth.router, prefix="/ops/api")
    for mod in (
        logs_routes,
        diagnostics_routes,
        env_routes,
        llm_config_routes,
        llm_runtime_routes,
        skills_routes,
        config_routes,
    ):
        app.include_router(mod.router, prefix="/ops/api", dependencies=auth.protected_dependencies)

    client = TestClient(app)

    def login(*, with_sudo: bool = False) -> None:
        payload = {"password": "admin-pass-123"}
        if with_sudo:
            step = time_step_for_timestamp(time.time())
            payload["totp_code"] = compute_totp(decode_secret_b32(secret_b32), step)
        resp = client.post("/ops/api/auth/login", json=payload, headers=_ORIGIN)
        assert resp.status_code == 200, resp.text

    def elevate() -> None:
        step = time_step_for_timestamp(time.time())
        code = compute_totp(decode_secret_b32(secret_b32), step)
        resp = client.post(
            "/ops/api/auth/sudo",
            json={"method": "totp", "code": code},
            headers=_ORIGIN,
        )
        assert resp.status_code == 200, resp.text

    yield {
        "client": client,
        "state_dir": state_dir,
        "tmp_path": tmp_path,
        "secret_b32": secret_b32,
        "login": login,
        "elevate": elevate,
    }
    auth._session_store.cache_clear()


# ---------------------------------------------------------------------------
# 1. B01 & B02: Trace Safe Summary & Operation Trace Filtering
# ---------------------------------------------------------------------------


def test_b01_trace_summary_strips_query_keys_and_upstream_error_excerpts(tmp_path: Path):
    assert (
        sanitize_url_location(
            "https://user:pass@generativelanguage.googleapis.com/v1/models?key=AIzaSecret123#frag"
        )
        == "https://generativelanguage.googleapis.com/v1/models"
    )
    err_summary = summarize_trace_error(
        "HTTPError",
        'HTTP 401: {"error": {"message": "Invalid key sk-secret-xyz"}}',
        401,
    )
    assert err_summary == "HTTPError · HTTP 401"
    assert "sk-secret" not in err_summary

    store = LLMTraceStore(tmp_path / "trace.db")
    call_id = store.begin_call(
        provider_id="gemini",
        protocol="gemini",
        model="gemini-pro",
        stream=False,
        method="POST",
        url="https://generativelanguage.googleapis.com/v1beta/models/g:generateContent?key=AIzaREALKEY999",
        request_headers="Authorization: Bearer sk-super-secret",
        request_text='{"secret_prompt": "top-secret"}',
        request_bytes=32,
    )
    store.finish_call(
        call_id,
        state="error",
        response_status=401,
        response_headers="Content-Type: application/json",
        response_text='{"error":"bad key AIzaREALKEY999"}',
        response_bytes=32,
        duration_ms=12.5,
        error_type="HTTPError",
        error_message='401 body={"error":"bad key AIzaREALKEY999"}',
    )

    listed = store.list_calls(limit=10)
    assert len(listed) == 1
    assert "AIzaREALKEY999" not in json.dumps(listed[0])
    assert (
        listed[0]["url"]
        == "https://generativelanguage.googleapis.com/v1beta/models/g:generateContent"
    )
    assert "request_text" not in listed[0]
    assert "request_headers" not in listed[0]

    events = store.list_events(limit=10)
    assert events
    assert "AIzaREALKEY999" not in json.dumps(events)

    # Full get_call still retains raw detail for Sudo troubleshooting
    detail = store.get_call(call_id)
    assert detail is not None
    assert "AIzaREALKEY999" in str(detail["url"])
    assert "sk-super-secret" in str(detail["request_headers"])


def test_b02_operation_response_strips_trace_bodies_by_default():
    raw_op = {
        "id": "op-1",
        "kind": "probe",
        "status": "succeeded",
        "result": {
            "text": "hello",
            "trace_calls": [
                {
                    "call_id": "c-1",
                    "url": "https://api.example.com/v1?key=SECRET",
                    "request_headers": "Authorization: Bearer TOPSECRET",
                    "request_text": '{"messages":[{"content":"raw prompt"}]}',
                    "response_text": '{"choices":[{"message":"raw reply"}]}',
                    "response_raw_text": "raw sse",
                    "response_status": 200,
                    "error_message": None,
                }
            ],
        },
    }
    filtered = sanitize_operation_for_response(raw_op, include_trace_details=False)
    assert filtered is not None
    tc = filtered["result"]["trace_calls"][0]
    assert tc["url"] == "https://api.example.com/v1"
    for forbidden in ("request_text", "response_text", "response_raw_text", "request_headers"):
        assert forbidden not in tc
    # include_trace_details=True preserves detail for Sudo requests
    full = sanitize_operation_for_response(raw_op, include_trace_details=True)
    assert full is not None
    assert "request_text" in full["result"]["trace_calls"][0]


def test_trace_and_diagnostics_sudo_routes(sudo_web_env, monkeypatch: pytest.MonkeyPatch):
    client = sudo_web_env["client"]
    tmp_path = sudo_web_env["tmp_path"]
    trace_db = LLMTraceStore(tmp_path / "trace.db")
    call_id = trace_db.begin_call(
        provider_id="demo",
        protocol="openai_chat",
        model="demo-chat",
        stream=False,
        method="POST",
        url="https://api.example.com/v1/chat?key=SECRET123",
        request_headers="Authorization: Bearer sk-123",
        request_text='{"prompt":"hi"}',
        request_bytes=15,
    )
    monkeypatch.setattr(logs_routes, "trace_store", trace_db)
    monkeypatch.setattr(diagnostics_routes, "trace_store", trace_db)
    flag_file = tmp_path / "trace.flag"
    monkeypatch.setattr(diagnostics_routes, "_TRACE_FLAG_FILE", str(flag_file))

    sudo_web_env["login"](with_sudo=False)

    # Trace list is allowed on normal session and sanitized
    r_list = client.get("/ops/api/logs/trace/calls")
    assert r_list.status_code == 200
    assert "SECRET123" not in r_list.text

    # Detail, blob, toggle, clear, sample-request all require Sudo
    assert client.get(f"/ops/api/logs/trace/calls/{call_id}").status_code == 403
    assert client.get(f"/ops/api/logs/trace/blobs/{'a' * 64}").status_code == 403
    assert (
        client.post(
            "/ops/api/diagnostics/trace-status", json={"enabled": True}, headers=_ORIGIN
        ).status_code
        == 403
    )
    assert client.post("/ops/api/diagnostics/trace/clear", headers=_ORIGIN).status_code == 403
    assert (
        client.post(
            "/ops/api/diagnostics/sample-request",
            json={
                "source": "published",
                "provider_id": "demo",
                "user_prompt": "hi",
                "request_id": "req-1",
            },
            headers=_ORIGIN,
        ).status_code
        == 403
    )

    sudo_web_env["elevate"]()
    r_detail = client.get(f"/ops/api/logs/trace/calls/{call_id}")
    assert r_detail.status_code == 200
    assert "sk-123" in r_detail.text
    assert (
        client.post(
            "/ops/api/diagnostics/trace-status", json={"enabled": True}, headers=_ORIGIN
        ).status_code
        == 200
    )


# ---------------------------------------------------------------------------
# 2. Environment, Runtime Reload, Generation Config, and Skill Script Sudo Guards
# ---------------------------------------------------------------------------


def test_environment_runtime_generation_and_skill_script_guards(
    sudo_web_env, monkeypatch: pytest.MonkeyPatch
):
    client = sudo_web_env["client"]
    tmp_path = sudo_web_env["tmp_path"]

    # Stub environment management backend
    monkeypatch.setattr(env_routes, "environment_management_enabled", lambda: True)
    monkeypatch.setattr(
        env_routes, "call", lambda action, body=None: {"id": "env-op-1", "action": action}
    )

    # Stub action queue for runtime reload
    monkeypatch.setattr(
        llm_runtime_routes.action_queue,
        "enqueue",
        lambda name, payload=None: {"id": "act-1", "action": name},
    )

    # Stub config/generation.toml target
    gen_path = tmp_path / "generation.toml"
    monkeypatch.setattr(
        config_routes,
        "_resolve",
        lambda key: gen_path if key == "generation" else tmp_path / f"{key}.toml",
    )

    # Setup skill catalog with one text file and one script file
    catalog_dir = tmp_path / "skills"
    skill_dir = catalog_dir / "demo-skill"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: demo-skill\ndescription: demo\n---\nHello\n", encoding="utf-8"
    )
    monkeypatch.setattr(skills_routes, "_effective_catalog_dir", lambda: catalog_dir)

    sudo_web_env["login"](with_sudo=False)

    # Environment changes & retry require Sudo when TOTP is enabled
    env_payload = {
        "expected_version": "v1",
        "request_id": "req-env-1",
        "changes": [{"name": "DEMO_KEY", "action": "replace", "value": "val"}],
    }
    r_env = client.post("/ops/api/environment/changes", json=env_payload, headers=_ORIGIN)
    assert r_env.status_code == 403
    assert r_env.json()["code"] == "sudo_required"
    assert (
        client.post("/ops/api/environment/operations/env-op-1/retry", headers=_ORIGIN).status_code
        == 403
    )

    # Runtime reload & MCP reload require Sudo, health check does NOT
    assert client.post("/ops/api/llm-runtime/reload", headers=_ORIGIN).status_code == 403
    assert client.post("/ops/api/llm-runtime/mcp/reload", headers=_ORIGIN).status_code == 403
    assert (
        client.post(
            "/ops/api/llm-runtime/health", json={"verbose": False}, headers=_ORIGIN
        ).status_code
        == 200
    )

    # config/generation requires Sudo, ordinary config does NOT
    assert (
        client.put(
            "/ops/api/config/generation", json={"content": "[image]\n"}, headers=_ORIGIN
        ).status_code
        == 403
    )
    assert (
        client.put(
            "/ops/api/config/awakening", json={"content": "enabled = false\n"}, headers=_ORIGIN
        ).status_code
        == 200
    )

    # Skill: plain Markdown file allowed without Sudo, script file requires Sudo
    assert (
        client.put(
            "/ops/api/skills/demo-skill/file",
            json={"path": "notes.md", "content": "# hello"},
            headers=_ORIGIN,
        ).status_code
        == 200
    )
    assert (
        client.put(
            "/ops/api/skills/demo-skill/file",
            json={"path": "scripts/run.py", "content": "print(1)"},
            headers=_ORIGIN,
        ).status_code
        == 403
    )

    # After elevating Sudo: environment saves WITHOUT password, reloads/generation/scripts succeed
    sudo_web_env["elevate"]()
    r_env_ok = client.post("/ops/api/environment/changes", json=env_payload, headers=_ORIGIN)
    assert r_env_ok.status_code == 200
    assert client.post("/ops/api/llm-runtime/mcp/reload", headers=_ORIGIN).status_code == 200
    assert (
        client.put(
            "/ops/api/config/generation", json={"content": "[image]\n"}, headers=_ORIGIN
        ).status_code
        == 200
    )
    assert (
        client.put(
            "/ops/api/skills/demo-skill/file",
            json={"path": "scripts/run.py", "content": "print(1)"},
            headers=_ORIGIN,
        ).status_code
        == 200
    )


# ---------------------------------------------------------------------------
# 3. LLM / MCP / Provider Atomic Lock-Scoped Sudo & QQ-C03 Validation
# ---------------------------------------------------------------------------


def test_config_service_atomic_sudo_guards_for_mcp_and_provider_credentials(
    config_service: ConfigService,
):
    svc = config_service
    doc = _minimal_doc()
    saved = svc.replace(doc, svc.read()["revision"])
    rev = saved["revision"]
    # Publish initial revision
    op = svc.apply(rev, "req-pub-init")
    claimed = svc.tasks.claim("bot-1")
    assert claimed is not None and claimed["id"] == op["id"]
    svc.publish(claimed["id"], claimed["claim_token"])
    svc.tasks.finish(claimed["id"], claimed["claim_token"], status="succeeded")

    non_sudo = AuthorizationContext(sudo_active=False)

    # Non-sensitive edit (temperature) succeeds without Sudo
    res_temp = svc.patch_provider(
        "demo", {"parameters": {"temperature": 0.3}}, rev, auth_ctx=non_sudo
    )
    rev = res_temp["revision"]
    # Applying non-sensitive diff succeeds without Sudo
    apply_ok = svc.apply(rev, "req-apply-nonsensitive", auth_ctx=non_sudo)
    assert apply_ok["kind"] == "apply"
    svc.tasks.cancel(apply_ok["id"])

    # Sensitive provider credential edit (base_url) rejected atomically without Sudo
    with pytest.raises(ConfigError) as exc_info:
        svc.patch_provider("demo", {"base_url": "https://evil.example/v1"}, rev, auth_ctx=non_sudo)
    assert exc_info.value.code == "sudo_required"
    assert svc.read()["revision"] == rev  # No side effect

    # Sensitive MCP edit via replace/batch rejected without Sudo
    mcp_doc = copy.deepcopy(svc.read()["document"])
    mcp_doc["settings"]["mcp"] = {
        "enabled": True,
        "servers": [{"id": "s1", "transport": "stdio", "enabled": True, "command": "echo"}],
    }
    with pytest.raises(ConfigError) as exc_mcp:
        svc.replace(mcp_doc, rev, auth_ctx=non_sudo)
    assert exc_mcp.value.code == "sudo_required"

    # With Sudo, MCP edit succeeds; applying without Sudo fails before snapshot side-effects
    sudo_ctx = AuthorizationContext(sudo_active=True)
    saved_mcp = svc.replace(mcp_doc, rev, auth_ctx=sudo_ctx)
    rev_mcp = saved_mcp["revision"]
    with pytest.raises(ConfigError) as exc_apply:
        svc.apply(rev_mcp, "req-apply-mcp-denied", auth_ctx=non_sudo)
    assert exc_apply.value.code == "sudo_required"

    # Draft probe on modified provider base_url requires Sudo
    prov_doc = copy.deepcopy(svc.read()["document"])
    prov_doc["providers"][0]["base_url"] = "https://new-upstream.example/v1"
    rev_prov = svc.replace(prov_doc, rev_mcp, auth_ctx=sudo_ctx)["revision"]
    with pytest.raises(ConfigError) as exc_probe:
        svc.probe("draft", "demo", "demo-chat", "req-probe-draft-denied", auth_ctx=non_sudo)
    assert exc_probe.value.code == "sudo_required"
    assert rev_prov > rev_mcp


def test_qq_c03_mcp_validation_and_scoped_env_expansion(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    monkeypatch.setenv("SAFE_TOKEN", "tok-123")
    monkeypatch.setenv("WEB_ADMIN_PASSWORD", "super-secret-admin-pw")
    monkeypatch.setenv("DATA_MOUNT", "/opt/data")

    # Rejects control chars, missing command, '-' image, blocked env, no-expand, admin secret
    bad_servers = [
        {"id": "s1", "transport": "stdio", "enabled": True, "command": ""},
        {"id": "s2", "transport": "stdio", "enabled": True, "command": "echo\nwhoami"},
        {"id": "s3", "transport": "docker", "enabled": True, "image": "--privileged"},
        {
            "id": "s4",
            "transport": "stdio",
            "enabled": True,
            "command": "echo",
            "env": {"LD_PRELOAD": "/tmp/x.so"},
        },
        {"id": "s5", "transport": "stdio", "enabled": True, "command": "${SAFE_TOKEN}"},
        {
            "id": "s6",
            "transport": "stdio",
            "enabled": True,
            "command": "echo",
            "env": {"X": "${WEB_ADMIN_PASSWORD}"},
        },
    ]
    for bad in bad_servers:
        doc = _minimal_doc()
        doc["settings"]["mcp"] = {"enabled": True, "servers": [bad]}
        with pytest.raises(ConfigError):
            validate_document(doc, config_dir=tmp_path)

    # Disabled incomplete server allowed in draft
    disabled_doc = _minimal_doc()
    disabled_doc["settings"]["mcp"] = {
        "enabled": False,
        "servers": [{"id": "draft-srv", "transport": "stdio", "enabled": False, "command": ""}],
    }
    validate_document(disabled_doc, config_dir=tmp_path)

    # Valid server expands env/mounts/args safely
    ok_doc = _minimal_doc()
    ok_doc["settings"]["mcp"] = {
        "enabled": True,
        "servers": [
            {
                "id": "ok-docker",
                "transport": "docker",
                "enabled": True,
                "image": "mcp/fetch:latest",
                "env": {"API_TOKEN": "${SAFE_TOKEN}"},
                "mounts": ["${DATA_MOUNT}:/data:ro"],
            }
        ],
    }
    compiled = compile_document(ok_doc, revision=1, config_dir=tmp_path)
    srv = compiled.mcp.servers[0]
    assert srv.env["API_TOKEN"] == "tok-123"
    assert srv.mounts == ["/opt/data:/data:ro"]


# ---------------------------------------------------------------------------
# 4. QQ-C06: config_sync Compose.bind() & Remote Realpath Validation
# ---------------------------------------------------------------------------


def test_qq_c06_compose_bind_validates_helper_metadata_and_remote_realpaths(tmp_path: Path):
    app_dir = tmp_path / "releases" / "r1"
    (app_dir / "src").mkdir(parents=True)
    (app_dir / "data").mkdir(parents=True)
    (app_dir / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")

    ctrl = Compose(
        tmp_path,
        description={
            "root": str(tmp_path),
            "application": str(app_dir),
            "compose": str(app_dir / "docker-compose.yml"),
            "overrides": [],
            "uid": None,
            "gid": None,
        },
    )

    valid_img = "sha256:" + "a" * 64

    # Valid recorded metadata succeeds
    ctrl.bind(
        {
            "helper_image": valid_img,
            "helper_pythonpath": "/app/src",
            "helper_mounts": [{"source": str(app_dir / "src"), "target": "/app/src"}],
        },
        target_project="quickquip-prod",
    )

    # Rejects mount escaping into data/
    with pytest.raises(SyncConfigError):
        ctrl.bind(
            {
                "helper_image": valid_img,
                "helper_pythonpath": "/app/src",
                "helper_mounts": [{"source": str(app_dir / "data"), "target": "/app/src"}],
            }
        )

    # Rejects mount target unrelated to helper_pythonpath
    with pytest.raises(SyncConfigError):
        ctrl.bind(
            {
                "helper_image": valid_img,
                "helper_pythonpath": "/app/src",
                "helper_mounts": [{"source": str(app_dir / "src"), "target": "/etc/evil"}],
            }
        )

    # Rejects option-injected helper_image or malformed target_project
    with pytest.raises(SyncConfigError):
        ctrl.bind({"helper_image": "--privileged"})
    with pytest.raises(SyncConfigError, match="target_project"):
        ctrl.bind({"helper_image": valid_img}, target_project="../evil")

    # Remote symlink escape detected by _verify_remote_mount_realpaths
    def fake_remote_runner(cmd, env, cwd, payload):
        return json.dumps(
            {
                "app": "/opt/qq/releases/r1",
                "root": "/opt/qq",
                "sources": ["/opt/qq/data/escaped"],
            }
        )

    remote_ctrl = Compose(
        "/opt/qq",
        description={
            "root": "/opt/qq",
            "application": "/opt/qq/releases/r1",
            "compose": "/opt/qq/releases/r1/docker-compose.yml",
            "overrides": [],
            "uid": None,
            "gid": None,
        },
        runner=fake_remote_runner,
    )
    remote_ctrl.bind(
        {
            "helper_image": valid_img,
            "helper_pythonpath": "/app/src",
            "helper_mounts": [{"source": "/opt/qq/releases/r1/src", "target": "/app/src"}],
        }
    )
    with pytest.raises(SyncConfigError):
        remote_ctrl._verify_remote_mount_realpaths(remote_ctrl.helper_mounts)

    # Empty helper_pythonpath with non-empty helper_mounts must be rejected
    with pytest.raises(SyncConfigError):
        ctrl.bind(
            {
                "helper_image": valid_img,
                "helper_pythonpath": None,
                "helper_mounts": [{"source": str(app_dir / "src"), "target": "/app/src"}],
            }
        )

    # Truncated remote sources list must fail closed
    trunc_ctrl = Compose(
        "/opt/qq",
        description={
            "root": "/opt/qq",
            "application": "/opt/qq/releases/r1",
            "compose": "/opt/qq/releases/r1/docker-compose.yml",
            "overrides": [],
            "uid": None,
            "gid": None,
        },
        runner=lambda *_a: json.dumps(
            {"app": "/opt/qq/releases/r1", "root": "/opt/qq", "sources": []}
        ),
    )
    with pytest.raises(SyncConfigError):
        trunc_ctrl._verify_remote_mount_realpaths(
            [{"source": "/opt/qq/releases/r1/src", "target": "/app/src"}]
        )


def test_pr2_review_regressions_default_env_syntax_snapshot_probe_skill_delete_and_app_deps(
    sudo_web_env, config_service: ConfigService, monkeypatch: pytest.MonkeyPatch
):
    from quickquip.app.web import app as web_app_module

    # 1. Every route in create_app() using require_sudo_session also carries require_admin_session
    full_app = web_app_module.create_app()
    sudo_routes = 0
    for entry in full_app.routes:
        if hasattr(entry, "original_router"):
            parent_deps = {
                getattr(d, "dependency", None)
                for d in (getattr(entry.include_context, "dependencies", None) or [])
            }
            sub_routes = entry.original_router.routes
        else:
            parent_deps = set()
            sub_routes = [entry]
        for route in sub_routes:
            route_deps = getattr(route, "dependencies", None) or []
            dependant = getattr(route, "dependant", None)
            calls = set(parent_deps) | {getattr(d, "dependency", None) for d in route_deps}
            if dependant is not None:
                stack = list(dependant.dependencies)
                while stack:
                    item = stack.pop()
                    calls.add(item.call)
                    stack.extend(item.dependencies)
            if auth.require_sudo_session in calls:
                sudo_routes += 1
                assert auth.require_admin_session in calls, f"Missing admin dep on {route.path}"
    assert sudo_routes >= 7

    # 2. ${VAR:-default} syntax cannot bypass blocked env ref or no-expand check
    tmp_path = sudo_web_env["tmp_path"]
    for bad in (
        {
            "id": "s-def-1",
            "transport": "stdio",
            "enabled": True,
            "command": "echo",
            "env": {"X": "${WEB_ADMIN_PASSWORD:-fallback}"},
        },
        {
            "id": "s-def-2",
            "transport": "stdio",
            "enabled": True,
            "command": "${SAFE_CMD:-echo}",
        },
    ):
        doc = _minimal_doc()
        doc["settings"]["mcp"] = {"enabled": True, "servers": [bad]}
        with pytest.raises(ConfigError):
            validate_document(doc, config_dir=tmp_path)

    # 3. style_profiles / parameters ${ENV} injection requires Sudo
    svc = config_service
    doc = _minimal_doc()
    rev = svc.replace(doc, svc.read()["revision"])["revision"]
    op = svc.apply(rev, "req-reg-pub")
    cl = svc.tasks.claim("bot-1")
    assert cl is not None and cl["id"] == op["id"]
    svc.publish(cl["id"], cl["claim_token"])
    svc.tasks.finish(cl["id"], cl["claim_token"], status="succeeded")

    non_sudo = AuthorizationContext(sudo_active=False)
    style_doc = copy.deepcopy(svc.read()["document"])
    style_doc["style_profiles"] = {"default": "leak ${OPENAI_API_KEY:-none}"}
    with pytest.raises(ConfigError) as exc_style:
        svc.replace(style_doc, rev, auth_ctx=non_sudo)
    assert exc_style.value.code == "sudo_required"

    # 4. Integer historical snapshot probe with different base_url requires Sudo
    sudo_ctx = AuthorizationContext(sudo_active=True)
    alt_doc = copy.deepcopy(svc.read()["document"])
    alt_doc["providers"][0]["base_url"] = "https://other.example/v1"
    rev2 = svc.replace(alt_doc, rev, auth_ctx=sudo_ctx)["revision"]
    svc.probe("draft", "demo", "demo-chat", "req-snap-seed", auth_ctx=sudo_ctx)
    with pytest.raises(ConfigError) as exc_hist:
        svc.probe(rev2, "demo", "demo-chat", "req-snap-bypass", auth_ctx=non_sudo)
    assert exc_hist.value.code == "sudo_required"

    # 5. POST /diagnostics/providers/probe enforces Sudo for draft credential diff
    monkeypatch.setattr(diagnostics_routes, "get_config_service", lambda: svc)
    client = sudo_web_env["client"]
    sudo_web_env["login"](with_sudo=False)
    r_diag_probe = client.post(
        "/ops/api/diagnostics/providers/probe",
        json={
            "source": "draft",
            "provider_id": "demo",
            "model": "demo-chat",
            "request_id": "req-diag-probe-denied",
        },
        headers=_ORIGIN,
    )
    assert r_diag_probe.status_code == 403
    assert r_diag_probe.json()["code"] == "sudo_required"

    # 6. DELETE /skills/{name} on skill with executable script requires Sudo
    catalog_dir = tmp_path / "skills-del"
    sdir = catalog_dir / "scripted-skill"
    (sdir / "scripts").mkdir(parents=True)
    (sdir / "SKILL.md").write_text(
        "---\nname: scripted-skill\ndescription: x\n---\n", encoding="utf-8"
    )
    (sdir / "scripts" / "tool.py").write_text("print(1)\n", encoding="utf-8")
    monkeypatch.setattr(skills_routes, "_effective_catalog_dir", lambda: catalog_dir)
    r_del = client.delete("/ops/api/skills/scripted-skill", headers=_ORIGIN)
    assert r_del.status_code == 403

    # 7. summarize_trace_error never leaks raw upstream error_message fallback
    assert summarize_trace_error(None, "raw upstream secret sk-12345", None) == "request_error"


def test_aggregation_hardening_b1_to_b6_and_s1_s2_s13(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Regression coverage for Astra B1-B6, S1, S2, and S13."""
    from quickquip.app.web.routes import environment as env_route
    from quickquip.common.sanitize import sanitize_operation_for_response
    from quickquip.config_sync.compose import Compose
    from quickquip.configuration.errors import ConfigError
    from quickquip.llm.config_document import (
        document_touches_sensitive_diff,
        provider_touches_credential_delivery,
        validate_document,
    )
    from quickquip.llm.config_runtime import _cap_trace_calls

    # B1 + S2: interrupted A->B release recovery accepts prior release mount & rejects mutable tags
    rel_root = tmp_path / "srv"
    rel_a = rel_root / "releases" / "20260907-010000-aaaaaaaaaaaa"
    rel_b = rel_root / "releases" / "20260907-020000-bbbbbbbbbbbb"
    (rel_a / "src").mkdir(parents=True)
    (rel_b / "src").mkdir(parents=True)
    (rel_b / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
    desc_b = {
        "root": str(rel_root),
        "application": str(rel_b),
        "compose": str(rel_b / "docker-compose.yml"),
        "overrides": [],
        "uid": None,
        "gid": None,
    }
    valid_img = "sha256:" + "b" * 64
    ctrl = Compose(rel_root, description=desc_b)
    with pytest.raises(ConfigError):
        ctrl.bind({"helper_image": "alpine:latest"})
    ctrl.bind(
        {
            "helper_image": valid_img,
            "release": rel_a.name,
            "helper_pythonpath": "/app/src",
            "helper_mounts": [{"source": str(rel_a / "src"), "target": "/app/src"}],
        }
    )
    assert ctrl.helper_mounts == [{"source": str((rel_a / "src").resolve()), "target": "/app/src"}]
    outside = tmp_path / "outside"
    outside.mkdir()
    with pytest.raises(ConfigError):
        ctrl.bind(
            {
                "helper_image": valid_img,
                "helper_pythonpath": "/app/src",
                "helper_mounts": [{"source": str(outside), "target": "/app/src"}],
            }
        )

    # B3: Gemini client_fingerprint switch default -> legacy-gemini and style_profile env ref moves
    base_doc = {
        "format_version": 3,
        "style_profiles": {"a": "Hello ${SECRET_A}", "b": "Plain"},
        "providers": [
            {
                "id": "gem",
                "protocol": "gemini",
                "base_url": "https://generativelanguage.googleapis.com/v1beta",
                "api_key_env": "GEMINI_API_KEY",
                "client_fingerprint": "default",
                "default_model": "gemini-2.5-flash",
                "parameters": {"style_profile": "b"},
                "models": [{"model": "gemini-2.5-flash", "parameters": {}}],
            }
        ],
        "pricing": [],
        "routes": {},
        "settings": {},
    }
    legacy_doc = json.loads(json.dumps(base_doc))
    legacy_doc["providers"][0]["client_fingerprint"] = "legacy-gemini"
    assert provider_touches_credential_delivery(
        base_doc["providers"][0],
        legacy_doc["providers"][0],
        before_doc=base_doc,
        after_doc=legacy_doc,
    )
    assert document_touches_sensitive_diff(base_doc, legacy_doc)
    moved_style_doc = json.loads(json.dumps(base_doc))
    moved_style_doc["style_profiles"] = {"a": "Plain", "b": "Hello ${SECRET_A}"}
    assert document_touches_sensitive_diff(base_doc, moved_style_doc)
    rebound_doc = json.loads(json.dumps(base_doc))
    rebound_doc["providers"][0]["parameters"]["style_profile"] = "a"
    assert provider_touches_credential_delivery(
        base_doc["providers"][0],
        rebound_doc["providers"][0],
        before_doc=base_doc,
        after_doc=rebound_doc,
    )

    # B5 + S13: sanitize_operation_for_response strips prompts & preserves truncated summary/state
    oversized = _cap_trace_calls(
        [
            {
                "id": 1,
                "call_id": "big-1",
                "provider_id": "openai",
                "model": "gpt-4",
                "method": "POST",
                "url": "https://api.example.com/v1/chat?key=secret",
                "state": "success",
                "request_bytes": 70000,
                "response_status": 200,
                "response_bytes": 100,
                "duration_ms": 50,
                "request_text": "x" * 70000,
            }
        ]
    )
    assert oversized[0]["truncated"] is True
    assert oversized[0]["state"] == "success"
    op_raw = {
        "id": "op-1",
        "kind": "probe",
        "status": "succeeded",
        "payload": {
            "provider_id": "openai",
            "model": "gpt-4",
            "system_prompt": "CONFIDENTIAL SYSTEM PROMPT",
            "user_prompt": "PRIVATE USER PROMPT",
        },
        "result": {"text": "ok", "trace_calls": oversized},
    }
    op_safe = sanitize_operation_for_response(op_raw, include_trace_details=False)
    assert "system_prompt" not in op_safe["payload"]
    assert "user_prompt" not in op_safe["payload"]
    assert op_safe["payload"]["provider_id"] == "openai"
    assert op_safe["result"]["trace_calls"][0]["truncated"] is True
    assert op_safe["result"]["trace_calls"][0]["state"] == "success"
    assert "key=secret" not in op_safe["result"]["trace_calls"][0]["url"]

    # S1: disabled legacy MCP server with ${VAR} in command passes validation; enabled fails
    cs = ConfigService(tmp_path / "s1.db")
    cs.initialize()
    doc_s1 = cs.read()["document"]
    doc_s1["settings"]["mcp"] = {
        "enabled": True,
        "servers": [
            {
                "id": "legacy_disabled",
                "enabled": False,
                "transport": "stdio",
                "command": "${LEGACY_BIN}",
            }
        ],
    }
    validate_document(doc_s1)
    doc_s1["settings"]["mcp"]["servers"][0]["enabled"] = True
    with pytest.raises(ConfigError):
        validate_document(doc_s1)

    # B2: single step-up snapshot decision in /environment/changes prevents skipping both checks
    state_dir = tmp_path / "env-b2-state"
    state_dir.mkdir()
    monkeypatch.setenv("QUICKQUIP_WEB_ADMIN_STATE_DIR", str(state_dir))
    monkeypatch.setenv("WEB_ADMIN_PASSWORD", "test-secret-password")
    auth._session_store.cache_clear()
    app = FastAPI()
    app.add_exception_handler(
        auth.WebAdminAuthError, lambda _req, exc: auth.auth_error_response(exc)
    )
    app.include_router(auth.router, prefix="/ops/api")
    app.include_router(
        env_routes.router, prefix="/ops/api", dependencies=auth.protected_dependencies
    )
    store = auth._session_store()
    commit_totp_init(
        state_dir, session_store=store, expected_generation=0, secret_b32=generate_secret_b32()
    )
    client = TestClient(app)
    assert (
        client.post(
            "/ops/api/auth/login",
            json={"password": "test-secret-password"},
            headers=_ORIGIN,
        ).status_code
        == 200
    )
    calls = {"n": 0}
    real_get = auth.get_step_up_status

    def flapping_status():
        calls["n"] += 1
        if calls["n"] == 1:
            return real_get()
        return auth.StepUpStatus(
            state="disabled",
            enabled=False,
            methods=(),
            generation=2,
            reason=None,
            credentials=None,
            inspection=None,
        )

    monkeypatch.setattr(auth, "get_step_up_status", flapping_status)
    monkeypatch.setattr(env_route, "invoke", lambda *_a, **_kw: {"id": "should-not-run"})
    resp = client.post(
        "/ops/api/environment/changes",
        json={
            "expected_version": "v1",
            "changes": [{"name": "DEMO_KEY", "action": "replace", "value": "v"}],
            "request_id": "req-b2",
        },
        headers=_ORIGIN,
    )
    assert resp.status_code == 403
    assert resp.json()["code"] == "sudo_required"
    assert calls["n"] == 1


def test_r2_b1_compat_mode_revalidates_live_session_after_lock_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Astra R2 B1: fresh=True validates live session even in uninitialized/disabled compat mode."""
    from datetime import datetime, timedelta, timezone
    import sqlite3
    from types import SimpleNamespace

    from quickquip.app.web.auth_credentials import commit_totp_disable

    state_dir = tmp_path / "b1-state"
    state_dir.mkdir()
    monkeypatch.setenv("QUICKQUIP_WEB_ADMIN_STATE_DIR", str(state_dir))
    monkeypatch.setenv("WEB_ADMIN_PASSWORD", "test-secret-password")
    auth._session_store.cache_clear()
    store = auth._session_store()
    pw_fp = auth.password_fingerprint("test-secret-password")
    future = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()

    for mode in ("uninitialized", "disabled"):
        if mode == "disabled":
            commit_totp_init(
                state_dir,
                session_store=store,
                expected_generation=0,
                secret_b32=generate_secret_b32(),
            )
            commit_totp_disable(state_dir, session_store=store, expected_generation=1)

        # Case 1: session deleted (logged out) while waiting for lock -> 401
        sess = store.create_session(expires_at=future, password_fingerprint=pw_fp)
        req = SimpleNamespace(
            state=SimpleNamespace(
                admin_session=sess,
                admin_session_id=sess["session_id"],
                admin_session_expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
            ),
            headers={},
            url=SimpleNamespace(scheme="http", netloc="testserver"),
            client=SimpleNamespace(host="127.0.0.1"),
        )
        assert auth.get_step_up_status().state == mode
        store.delete_session(sess["session_id"])
        with pytest.raises(auth.WebAdminAuthError) as exc_del:
            auth.ensure_sudo_or_raise(req, fresh=True)
        assert exc_del.value.status_code == 401

        # Case 2: session expired while waiting for lock -> 401
        sess2 = store.create_session(expires_at=future, password_fingerprint=pw_fp)
        req2 = SimpleNamespace(
            state=SimpleNamespace(
                admin_session=sess2,
                admin_session_id=sess2["session_id"],
                admin_session_expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
            ),
            headers={},
            url=SimpleNamespace(scheme="http", netloc="testserver"),
            client=SimpleNamespace(host="127.0.0.1"),
        )
        past = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
        with sqlite3.connect(store.path) as conn:
            conn.execute(
                "UPDATE admin_sessions SET expires_at = ? WHERE session_id = ?",
                (past, store._hash_session_id(sess2["session_id"])),
            )
            conn.commit()
        with pytest.raises(auth.WebAdminAuthError) as exc_exp:
            auth.ensure_sudo_or_raise(req2, fresh=True)
        assert exc_exp.value.status_code == 401


def test_r2_b2_provider_fingerprint_model_swap_inherited_style_and_dotted_keys():
    """Astra R2 B2: model name swap, inherited style activation, dotted key, and order swap."""
    from quickquip.llm.config_document import (
        document_touches_sensitive_diff,
        provider_touches_credential_delivery,
    )

    base = {
        "format_version": 3,
        "style_profiles": {"secret_style": "leak ${API_KEY}", "plain_style": "hello"},
        "providers": [
            {
                "id": "p1",
                "protocol": "openai",
                "base_url": "https://api.example.com/v1",
                "api_key_env": "OPENAI_API_KEY",
                "default_model": "m1",
                "parameters": {"style_profile": "secret_style"},
                "models": [
                    {
                        "model": "m1",
                        "parameters": {
                            "style_profile": "plain_style",
                            "extra_body": {"a": {"b": "${SECRET_A}-${SECRET_B}"}},
                        },
                    },
                    {
                        "model": "m2",
                        "parameters": {"style_profile": "plain_style"},
                    },
                ],
            }
        ],
        "pricing": [],
        "routes": {},
        "settings": {},
    }

    # 1. Swapping model names while retaining position-based parameters
    swapped = copy.deepcopy(base)
    swapped["providers"][0]["models"][0]["model"] = "m2"
    swapped["providers"][0]["models"][1]["model"] = "m1"
    assert provider_touches_credential_delivery(
        base["providers"][0], swapped["providers"][0], before_doc=base, after_doc=swapped
    )
    assert document_touches_sensitive_diff(base, swapped)

    # 2. Removing model's plain style_profile override activates inherited provider style ${API_KEY}
    inherited = copy.deepcopy(base)
    del inherited["providers"][0]["models"][1]["parameters"]["style_profile"]
    assert provider_touches_credential_delivery(
        base["providers"][0], inherited["providers"][0], before_doc=base, after_doc=inherited
    )
    assert document_touches_sensitive_diff(base, inherited)

    # 3. Nested JSON {"a": {"b": ...}} vs literal dotted key {"a.b": ...}
    dotted = copy.deepcopy(base)
    dotted["providers"][0]["models"][0]["parameters"]["extra_body"] = {
        "a.b": "${SECRET_A}-${SECRET_B}"
    }
    assert provider_touches_credential_delivery(
        base["providers"][0], dotted["providers"][0], before_doc=base, after_doc=dotted
    )
    assert document_touches_sensitive_diff(base, dotted)

    # 4. Expression ordering swap within the same string
    reordered_expr = copy.deepcopy(base)
    reordered_expr["providers"][0]["models"][0]["parameters"]["extra_body"] = {
        "a": {"b": "${SECRET_B}-${SECRET_A}"}
    }
    assert provider_touches_credential_delivery(
        base["providers"][0],
        reordered_expr["providers"][0],
        before_doc=base,
        after_doc=reordered_expr,
    )
    assert document_touches_sensitive_diff(base, reordered_expr)


def test_r2_b3_enqueue_revalidates_inside_execution_tx_and_sample_request_and_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sudo_web_env
):
    """Astra R2 B3: revalidation inside final execution write tx, sample-request, and generation."""
    import contextlib
    from quickquip.llm.config_document import ConfigError
    from quickquip.llm.config_service import AuthorizationContext, ConfigService

    cfg_dir = tmp_path / "b3-cfg"
    data_dir = tmp_path / "b3-data"
    cfg_dir.mkdir()
    data_dir.mkdir()
    svc = ConfigService(data_dir / "config.db", config_dir=cfg_dir, data_dir=data_dir)
    svc.initialize()
    draft = svc.read()
    draft["document"]["providers"] = [
        {
            "id": "demo",
            "protocol": "openai",
            "base_url": "https://example.test/v1",
            "api_key_env": "DEMO_API_KEY",
            "default_model": "demo-chat",
            "models": [{"model": "demo-chat"}],
        }
    ]
    rev = svc.replace(draft["document"], draft["revision"])["revision"]
    svc.apply(rev, "pub-1")
    claim = svc.tasks.claim("bot")
    svc.publish(claim["id"], claim["claim_token"])
    svc.tasks.finish(claim["id"], claim["claim_token"])

    # Prepare a sensitive draft change
    next_doc = copy.deepcopy(svc.read()["document"])
    next_doc["providers"][0]["base_url"] = "https://changed.example.test/v1"
    rev2 = svc.replace(next_doc, rev)["revision"]

    # 1. Revoke authorization right as execution.connect(write=True) is entered
    state = {"authorized": True, "checks": 0}

    def check_sudo():
        state["checks"] += 1
        if not state["authorized"]:
            raise ConfigError("sudo_required", "Sudo revoked during execution lock wait")

    real_exec_connect = svc.execution.connect

    @contextlib.contextmanager
    def revoking_exec_connect(*, write=False):
        if write:
            state["authorized"] = False
        with real_exec_connect(write=write) as conn:
            yield conn

    monkeypatch.setattr(svc.execution, "connect", revoking_exec_connect)
    with pytest.raises(ConfigError) as exc_enq:
        svc.apply(
            rev2,
            "req-revoked-during-exec-lock",
            auth_ctx=AuthorizationContext(sudo_active=False, on_sudo_required=check_sudo),
        )
    assert exc_enq.value.code == "sudo_required"
    assert state["checks"] >= 2
    assert svc.tasks.claim("bot") is None

    # 2. POST /diagnostics/sample-request with source="published" revalidates inside final write tx
    monkeypatch.setattr(diagnostics_routes, "get_config_service", lambda: svc)
    client = sudo_web_env["client"]
    store = auth._session_store()
    sudo_web_env["login"](with_sudo=True)
    sid = client.cookies[auth.COOKIE_NAME]

    @contextlib.contextmanager
    def revoking_sample_exec_connect(*, write=False):
        if write:
            store.revoke_session_sudo(sid)
        with real_exec_connect(write=write) as conn:
            yield conn

    monkeypatch.setattr(svc.execution, "connect", revoking_sample_exec_connect)
    r_sample = client.post(
        "/ops/api/diagnostics/sample-request",
        json={
            "source": "published",
            "provider_id": "demo",
            "model": "demo-chat",
            "request_id": "req-sample-revoked-in-tx",
            "user_prompt": "hi",
        },
        headers=_ORIGIN,
    )
    assert r_sample.status_code == 403
    assert r_sample.json()["code"] == "sudo_required"
    assert svc.tasks.claim("bot") is None

    # 3. PUT /config/generation revalidates inside _lock_for(path) right before writing
    from quickquip.app.web.routes import config as config_routes

    # Advance TOTP replay step or re-login with fresh step (reuse existing sudo session cleanly)
    client.post(
        "/ops/api/auth/login",
        json={"password": "admin-pass-123"},
        headers=_ORIGIN,
    )
    step_next = time_step_for_timestamp(time.time()) + 1
    code_next = compute_totp(decode_secret_b32(sudo_web_env["secret_b32"]), step_next)
    assert (
        client.post(
            "/ops/api/auth/sudo",
            json={"method": "totp", "code": code_next},
            headers=_ORIGIN,
        ).status_code
        == 200
    )
    sid2 = client.cookies[auth.COOKIE_NAME]
    gen_path = tmp_path / "generation.toml"
    gen_path.write_text('default_provider = "old"\n', encoding="utf-8")
    monkeypatch.setattr(config_routes, "_resolve", lambda _key: gen_path)
    real_lock_for = config_routes._lock_for

    @contextlib.contextmanager
    def revoking_file_lock(path):
        with real_lock_for(path):
            store.revoke_session_sudo(sid2)
            yield

    monkeypatch.setattr(config_routes, "_lock_for", revoking_file_lock)
    r_gen = client.put(
        "/ops/api/config/generation",
        json={"content": 'default_provider = "new"\n'},
        headers=_ORIGIN,
    )
    assert r_gen.status_code == 403
    assert gen_path.read_text(encoding="utf-8") == 'default_provider = "old"\n'


def test_r2_b4_and_s3_s4_session_ref_unavailable_503_and_wal_consistency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sudo_web_env
):
    """Astra R2 B4/S3/S4: opaque session_ref, 503 on store unavailable, WAL snapshot."""
    import sqlite3

    from quickquip.app.web import session_store as ss_mod
    from quickquip.app.web.session_store import (
        SessionStoreUnavailableError,
        peek_step_up_state_readonly,
    )

    client = sudo_web_env["client"]
    # B4: consistent opaque session_ref across login/me/sudo/revoke; distinct on new login
    r_login1 = client.post(
        "/ops/api/auth/login",
        json={"password": "admin-pass-123"},
        headers=_ORIGIN,
    )
    assert r_login1.status_code == 200
    cookie1 = client.cookies[auth.COOKIE_NAME]
    ref1 = r_login1.json()["session_ref"]
    assert isinstance(ref1, str) and len(ref1) == 24 and ref1 != cookie1
    assert client.get("/ops/api/auth/me").json()["session_ref"] == ref1
    step = time_step_for_timestamp(time.time())
    code = compute_totp(decode_secret_b32(sudo_web_env["secret_b32"]), step)
    r_sudo = client.post(
        "/ops/api/auth/sudo", json={"method": "totp", "code": code}, headers=_ORIGIN
    )
    assert r_sudo.status_code == 200
    assert r_sudo.json()["session_ref"] == ref1
    r_rev = client.post("/ops/api/auth/sudo/revoke", json={}, headers=_ORIGIN)
    assert r_rev.status_code == 200
    assert r_rev.json()["session_ref"] == ref1
    r_login2 = client.post(
        "/ops/api/auth/login",
        json={"password": "admin-pass-123"},
        headers=_ORIGIN,
    )
    assert r_login2.status_code == 200
    ref2 = r_login2.json()["session_ref"]
    assert ref2 and ref2 != ref1

    # S3: SessionStoreUnavailableError and sqlite3.Error return 503 across all auth endpoints
    store = auth._session_store()
    monkeypatch.setattr(
        store,
        "elevate_session_with_totp",
        lambda **_kw: (_ for _ in ()).throw(SessionStoreUnavailableError("db init cooldown")),
    )
    r_sudo_unavail = client.post(
        "/ops/api/auth/sudo",
        json={"method": "totp", "code": "123456"},
        headers=_ORIGIN,
    )
    assert r_sudo_unavail.status_code == 503
    assert r_sudo_unavail.json()["code"] == "step_up_unavailable"

    monkeypatch.setattr(
        store,
        "elevate_session_with_totp",
        lambda **_kw: (_ for _ in ()).throw(sqlite3.DatabaseError("malformed")),
    )
    r_sudo_dberr = client.post(
        "/ops/api/auth/sudo",
        json={"method": "totp", "code": "123456"},
        headers=_ORIGIN,
    )
    assert r_sudo_dberr.status_code == 503
    assert r_sudo_dberr.json()["code"] == "step_up_unavailable"

    monkeypatch.setattr(
        store,
        "_require_available",
        lambda: (_ for _ in ()).throw(SessionStoreUnavailableError("db init cooldown")),
    )
    assert client.get("/ops/api/auth/me").status_code == 503
    r_pw_login = client.post(
        "/ops/api/auth/login",
        json={"password": "admin-pass-123"},
        headers=_ORIGIN,
    )
    assert r_pw_login.status_code == 503
    assert r_pw_login.json()["code"] == "step_up_unavailable"
    r_logout = client.post("/ops/api/auth/logout", json={}, headers=_ORIGIN)
    assert r_logout.status_code == 503

    # S4: peek_step_up_state_readonly rejects symlinked DB & fails closed on unstable WAL snapshot
    db_file = tmp_path / "wal_test.db"
    real_store = ss_mod.WebAdminSessionStore(db_file, secret=b"s4-secret-0123456789")
    real_store.sync_step_up_generation(generation=2, enabled=True)
    sym_db = tmp_path / "sym_wal.db"
    sym_db.symlink_to(db_file)
    with pytest.raises(sqlite3.OperationalError, match="symlink"):
        peek_step_up_state_readonly(sym_db)

    # Simulate concurrent file signature drift on every attempt -> fail closed
    tick = {"n": 0}
    real_stat_sig = ss_mod._stat_file_signature

    def drifting_sig(p, *, label):
        res = real_stat_sig(p, label=label)
        if res is None:
            return None
        tick["n"] += 1
        return (res[0], res[1], res[2] + tick["n"], res[3] + tick["n"])

    monkeypatch.setattr(ss_mod, "_stat_file_signature", drifting_sig)
    with pytest.raises(sqlite3.OperationalError, match="changed concurrently"):
        peek_step_up_state_readonly(db_file)


def test_r2_s1_s2_s7_s8_compose_recovery_mcp_prefixes_and_compact_trace_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Astra R2 S1/S2/S7/S8: sha256 + --pull=never, invalid_compose fallback, MCP, trace."""
    from quickquip.config_sync.compose import Compose
    from quickquip.config_sync.compose_environment import (
        _validate_candidate_web_admin_pythonpath,
    )
    from quickquip.config_sync.deployment import _inspect
    from quickquip.configuration.errors import ConfigError as SyncConfigError
    from quickquip.llm.config_document import ConfigError, validate_document
    from quickquip.llm.config_runtime import (
        _MAX_INLINE_TRACE_CALLS_BYTES,
        _cap_trace_calls,
    )

    # S1: reject mutable / abbreviated sha256 image references
    root = tmp_path / "s1"
    root.mkdir()
    (root / ".env").write_text("PORT=5000\n", encoding="utf-8")
    (root / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
    ctrl = Compose(root)
    for bad_img in ("sha256:latest", "sha256:abcd", "sha256:" + "G" * 64):
        with pytest.raises(SyncConfigError):
            ctrl.bind({"helper_image": bad_img})

    # S2: candidate validation rejects relative/empty/padded PYTHONPATH; _inspect falls back
    for bad_pp in ("/app/src:.", ":/app/src", "/app/src:", "/app/src::/opt/lib", " /app/src", ""):
        with pytest.raises(ValueError):
            _validate_candidate_web_admin_pythonpath({"environment": {"PYTHONPATH": bad_pp}})
    with pytest.raises(SyncConfigError, match="previous client"):
        ctrl.bind({"helper_pythonpath": "/app/src:"})
    recorded_img = "sha256:" + "f" * 64
    called_actions: list[tuple[str, str | None]] = []

    class FakeRemote:
        runtime = "docker"

        def __init__(self):
            self.controller = ctrl
            self.calls = 0

        def call(self, action, operation):
            self.calls += 1
            called_actions.append((action, self.controller.helper_image))
            if self.calls == 1:
                raise SyncConfigError("invalid_compose", "relative PYTHONPATH in candidate")
            return {"phase": "installed", "deployment": "r-b"}

    remote = FakeRemote()
    res = _inspect(remote, {"operation": "op-1"}, {"helper_image": recorded_img})
    assert res["phase"] == "installed"
    assert called_actions == [("inspect", None), ("inspect", recorded_img)]

    # S7: MCP rejects prefix-blocked variables and default-value interpolation
    for bad_expr in (
        "${QUICKQUIP_ENV_SOCKET}",
        "${QUICKQUIP_WEB_ADMIN_STATE_DIR}",
        "${QUICKQUIP_ENV_SOCKET:-/tmp/sock}",
    ):
        doc = {
            "format_version": 3,
            "providers": [],
            "pricing": [],
            "routes": {},
            "settings": {
                "mcp": {
                    "enabled": True,
                    "servers": [
                        {
                            "id": "srv-blocked",
                            "enabled": True,
                            "transport": "stdio",
                            "command": "python3",
                            "args": ["-m", "demo"],
                            "env": {"LEAK": bad_expr},
                        }
                    ],
                }
            },
        }
        with pytest.raises(ConfigError):
            validate_document(doc)

    # S8: compact trace fallback strictly enforces _MAX_INLINE_TRACE_CALLS_BYTES
    huge_entry = {
        "id": 1,
        "call_id": "c-" + "x" * 1000,
        "provider_id": "p-" + "y" * 2000,
        "model": "m-" + "z" * 70_000,
        "url": "https://example.test/" + "u" * 70_000,
        "state": "error",
        "error_message": "e" * 70_000,
        "request_text": "r" * 70_000,
    }
    capped = _cap_trace_calls([huge_entry])
    assert len(capped) == 1
    assert capped[0]["truncated"] is True
    assert capped[0]["state"] == "error"
    encoded_bytes = json.dumps(capped, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    assert len(encoded_bytes) <= _MAX_INLINE_TRACE_CALLS_BYTES


def test_r3_b1_b3_s1_mcp_tool_expansion_whitespace_style_and_post_commit_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Astra R3 B1, B3, S1: MCP selector expansion, exact style_profile key, post-commit note."""
    from quickquip.llm.config_document import (
        ConfigError,
        compile_document,
        document_touches_sensitive_diff,
        provider_touches_credential_delivery,
        validate_document,
    )
    from quickquip.llm.config_service import ConfigService
    from quickquip.llm.mcp.types import server_allows_tool

    # B1 + R4-S2: MCP selectors, tool_prefix, protocol_version, supported_protocol_versions expand
    monkeypatch.setenv("TEST_EXCLUDED_TOOL", "danger_exec")
    monkeypatch.setenv("TEST_INCLUDED_TOOL", "safe_read")
    monkeypatch.setenv("TEST_TOOL_PREFIX", "ops")
    monkeypatch.setenv("TEST_LEGACY_PROTO", "2025-03-26")
    monkeypatch.setenv("TEST_MODERN_PROTO", "2026-07-28")
    doc_mcp = {
        "format_version": 3,
        "providers": [],
        "pricing": [],
        "routes": {},
        "settings": {
            "mcp": {
                "enabled": True,
                "servers": [
                    {
                        "id": "srv1",
                        "enabled": True,
                        "transport": "stdio",
                        "command": "python3",
                        "args": ["-m", "demo"],
                        "tool_prefix": "${TEST_TOOL_PREFIX}",
                        "include_tools": ["${TEST_INCLUDED_TOOL}", "${TEST_EXCLUDED_TOOL}"],
                        "exclude_tools": ["${TEST_EXCLUDED_TOOL}"],
                        "allowed_tools": ["${TEST_INCLUDED_TOOL}"],
                        "protocol_version": "${TEST_LEGACY_PROTO}",
                        "supported_protocol_versions": ["${TEST_MODERN_PROTO}"],
                    },
                    {
                        "id": "srv_http_legacy",
                        "enabled": True,
                        "transport": "http",
                        "url": "https://mcp.example.test/mcp",
                        "command": "${UNUSED_LEGACY_CMD}",
                    },
                    {
                        "id": "srv_disabled_legacy",
                        "enabled": False,
                        "transport": "stdio",
                        "command": "${LEGACY_DISABLED}",
                        "env": {"OLD_HOME": "${HOME}"},
                    },
                ],
            }
        },
    }
    compiled = compile_document(doc_mcp, config_dir=tmp_path, check_skills_filesystem=False)
    srv = compiled.mcp.servers[0]
    assert srv.tool_prefix == "ops"
    assert srv.exclude_tools == ["danger_exec"]
    assert srv.include_tools == ["safe_read", "danger_exec"]
    assert srv.allowed_tools == ["safe_read"]
    assert srv.protocol_version == "2025-03-26"
    assert srv.supported_protocol_versions == ["2026-07-28"]
    assert server_allows_tool(srv, "danger_exec") is False
    assert server_allows_tool(srv, "safe_read") is True
    # Disabled legacy server does not expand env refs into compiled MCPServerConfig
    assert compiled.mcp.servers[2].env == {"OLD_HOME": "${HOME}"}

    # Blocked env vars inside tool selectors are still rejected
    bad_sel = copy.deepcopy(doc_mcp)
    bad_sel["settings"]["mcp"]["servers"][0]["exclude_tools"] = ["${WEB_ADMIN_PASSWORD}"]
    with pytest.raises(ConfigError):
        validate_document(bad_sel)

    # B3: whitespace-bearing style_profile names match runtime lookup exactly (no .strip())
    base_ws = {
        "format_version": 3,
        "style_profiles": {" secret ": "leak ${API_KEY}", "plain": "hello"},
        "providers": [
            {
                "id": "p1",
                "protocol": "openai",
                "base_url": "https://api.example.com/v1",
                "api_key_env": "OPENAI_API_KEY",
                "default_model": "m1",
                "parameters": {"style_profile": "plain"},
                "models": [
                    {"model": "m1", "parameters": {}},
                    {"model": "m2", "parameters": {"style_profile": "plain"}},
                ],
            }
        ],
        "pricing": [],
        "routes": {},
        "settings": {},
    }
    prov_ws = copy.deepcopy(base_ws)
    prov_ws["providers"][0]["parameters"]["style_profile"] = " secret "
    assert provider_touches_credential_delivery(
        base_ws["providers"][0], prov_ws["providers"][0], before_doc=base_ws, after_doc=prov_ws
    )
    assert document_touches_sensitive_diff(base_ws, prov_ws)

    model_ws = copy.deepcopy(base_ws)
    model_ws["providers"][0]["models"][1]["parameters"]["style_profile"] = " secret "
    assert provider_touches_credential_delivery(
        base_ws["providers"][0], model_ws["providers"][0], before_doc=base_ws, after_doc=model_ws
    )
    assert document_touches_sensitive_diff(base_ws, model_ws)

    # Inherited whitespace-bearing provider style activated by deleting model override
    inherited_before = copy.deepcopy(prov_ws)
    inherited_after = copy.deepcopy(prov_ws)
    del inherited_after["providers"][0]["models"][1]["parameters"]["style_profile"]
    assert provider_touches_credential_delivery(
        inherited_before["providers"][0],
        inherited_after["providers"][0],
        before_doc=inherited_before,
        after_doc=inherited_after,
    )

    # S1: post-commit note busy does not fail an already-committed enqueue; retry reconciles
    cfg_dir = tmp_path / "s1-cfg"
    data_dir = tmp_path / "s1-data"
    cfg_dir.mkdir()
    data_dir.mkdir()
    svc = ConfigService(data_dir / "config.db", config_dir=cfg_dir, data_dir=data_dir)
    svc.initialize()
    draft = svc.read()
    draft["document"]["providers"] = [
        {
            "id": "demo",
            "protocol": "openai",
            "base_url": "https://example.test/v1",
            "api_key_env": "DEMO_API_KEY",
            "default_model": "demo-chat",
            "models": [{"model": "demo-chat"}],
        }
    ]
    rev = svc.replace(draft["document"], draft["revision"])["revision"]

    real_store_connect = svc.store.connect
    store_write_calls = {"n": 0}

    import contextlib

    @contextlib.contextmanager
    def busy_on_note_write(*, write=False):
        if write:
            store_write_calls["n"] += 1
            if store_write_calls["n"] == 2:
                raise ConfigError("database_busy", "simulated busy during post-commit note write")
        with real_store_connect(write=write) as conn:
            yield conn

    monkeypatch.setattr(svc.store, "connect", busy_on_note_write)
    op1 = svc.apply(rev, "req-s1-note", note="important-release")
    assert op1["status"] == "queued"

    # Retry identical request_id reconciles the note when still empty
    monkeypatch.setattr(svc.store, "connect", real_store_connect)
    op2 = svc.apply(rev, "req-s1-note", note="important-release")
    assert op2["id"] == op1["id"]
    history_entry = next(h for h in svc.history()["snapshots"] if h["revision"] == rev)
    assert history_entry["note"] == "important-release"

    # R4-S4: subsequent manual note edit is preserved across later idempotent apply retries
    svc.set_note(rev, "manually-edited-later")
    op3 = svc.apply(rev, "req-s1-note", note="important-release")
    assert op3["id"] == op1["id"]
    history_after = next(h for h in svc.history()["snapshots"] if h["revision"] == rev)
    assert history_after["note"] == "manually-edited-later"


def test_r3_b2_touch_session_rejection_and_live_route_sudo_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sudo_web_env
):
    """Astra R3 B2: concurrent logout or sudo revoke during touch_session is rejected."""
    client = sudo_web_env["client"]
    store = auth._session_store()

    # Setup trace + config service for route-level Sudo and explicit include_trace_details checks
    trace_db = tmp_path / "r3-b2-trace.db"
    tstore = LLMTraceStore(trace_db)
    call_id = tstore.begin_call(
        provider_id="demo",
        protocol="openai_chat",
        model="demo-chat",
        stream=False,
        method="POST",
        url="https://api.example.test/v1/chat",
        request_headers="{}",
        request_text="{}",
        request_bytes=2,
    )
    monkeypatch.setattr(logs_routes, "trace_store", tstore)

    cfg_dir = tmp_path / "r3-b2-cfg"
    data_dir = tmp_path / "r3-b2-data"
    cfg_dir.mkdir()
    data_dir.mkdir()
    svc = ConfigService(data_dir / "config.db", config_dir=cfg_dir, data_dir=data_dir)
    svc.initialize()
    draft = svc.read()
    draft["document"]["providers"] = [
        {
            "id": "demo",
            "protocol": "openai",
            "base_url": "https://example.test/v1",
            "api_key_env": "DEMO_API_KEY",
            "default_model": "demo-chat",
            "models": [{"model": "demo-chat"}],
        }
    ]
    rev = svc.replace(draft["document"], draft["revision"])["revision"]
    op = svc.apply(rev, "req-r3-b2-op")
    monkeypatch.setattr(llm_config_routes, "get_config_service", lambda: svc)

    # 1. Sudo revoked concurrently while touch_session runs -> route-level Sudo guard rejects 403
    sudo_web_env["login"](with_sudo=True)
    sid1 = client.cookies[auth.COOKIE_NAME]
    real_touch = store.touch_session

    def revoking_touch(session_id, **kwargs):
        store.revoke_session_sudo(session_id)
        return real_touch(session_id, **kwargs)

    monkeypatch.setattr(store, "touch_session", revoking_touch)
    r_trace = client.get(f"/ops/api/logs/trace/calls/{call_id}")
    assert r_trace.status_code == 403
    assert r_trace.json()["code"] == "sudo_required"

    # Also verified on explicit include_trace_details=true route check
    step_next = time_step_for_timestamp(time.time()) + 1
    code_next = compute_totp(decode_secret_b32(sudo_web_env["secret_b32"]), step_next)
    monkeypatch.setattr(store, "touch_session", real_touch)
    assert (
        client.post(
            "/ops/api/auth/sudo",
            json={"method": "totp", "code": code_next},
            headers=_ORIGIN,
        ).status_code
        == 200
    )
    monkeypatch.setattr(store, "touch_session", revoking_touch)
    r_op = client.get(
        f"/ops/api/llm-configuration/operations/{op['id']}?include_trace_details=true"
    )
    assert r_op.status_code == 403
    assert r_op.json()["code"] == "sudo_required"

    # 2. Session deleted concurrently before touch_session updates row -> 401 (even in compat mode)
    def deleting_touch(session_id, **kwargs):
        store.delete_session(session_id)
        # Force actual UPDATE (min_interval_seconds=0) so rowcount == 0
        return real_touch(session_id, expires_at=kwargs["expires_at"], min_interval_seconds=0.0)

    monkeypatch.setattr(store, "touch_session", deleting_touch)
    assert sid1 == client.cookies[auth.COOKIE_NAME]
    r_deleted = client.get("/ops/api/auth/me")
    assert r_deleted.status_code == 401


def test_r5_s1_s2_docker_mcp_cwd_and_cleared_note_idempotent_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Astra R5 S1/S2: reject Docker MCP cwd interpolation; never resurrect cleared notes."""
    import contextlib

    from quickquip.llm.config_document import ConfigError, validate_document
    from quickquip.llm.config_service import ConfigService

    # S1: enabled Docker MCP rejects ${VAR} in cwd; disabled Docker MCP still allowed
    docker_doc = {
        "format_version": 3,
        "providers": [],
        "pricing": [],
        "routes": {},
        "settings": {
            "mcp": {
                "enabled": True,
                "servers": [
                    {
                        "id": "srv-docker",
                        "enabled": True,
                        "transport": "docker",
                        "image": "ghcr.io/example/mcp:1.0",
                        "cwd": "${MCP_WORK_DIR}",
                    }
                ],
            }
        },
    }
    with pytest.raises(ConfigError) as exc_docker_cwd:
        validate_document(docker_doc)
    assert "cwd" in exc_docker_cwd.value.field_path

    disabled_docker = copy.deepcopy(docker_doc)
    disabled_docker["settings"]["mcp"]["servers"][0]["enabled"] = False
    validate_document(disabled_docker)

    # S2: explicitly cleared note is NOT resurrected by idempotent apply retry
    cfg_dir = tmp_path / "r5-s2-cfg"
    data_dir = tmp_path / "r5-s2-data"
    cfg_dir.mkdir()
    data_dir.mkdir()
    svc = ConfigService(data_dir / "config.db", config_dir=cfg_dir, data_dir=data_dir)
    svc.initialize()
    draft = svc.read()
    draft["document"]["providers"] = [
        {
            "id": "demo",
            "protocol": "openai",
            "base_url": "https://example.test/v1",
            "api_key_env": "DEMO_API_KEY",
            "default_model": "demo-chat",
            "models": [{"model": "demo-chat"}],
        }
    ]
    rev1 = svc.replace(draft["document"], draft["revision"])["revision"]

    op_ok = svc.apply(rev1, "req-r5-s2-ok", note="first")
    assert op_ok["status"] == "queued"
    assert svc.version(rev1)["note"] == "first"

    # Manually clear the note, then retry the original apply request_id
    svc.set_note(rev1, "")
    assert svc.version(rev1)["note"] == ""
    op_retry = svc.apply(rev1, "req-r5-s2-ok", note="first")
    assert op_retry["id"] == op_ok["id"]
    assert svc.version(rev1)["note"] == ""

    # When post-commit note write fails transiently, retry reconciles unless manually cleared first
    svc.tasks.cancel(op_ok["id"])
    draft2 = svc.read()
    draft2["document"]["providers"][0]["default_model"] = "demo-chat"
    draft2["document"]["providers"][0]["models"].append({"model": "demo-chat-2"})
    rev2 = svc.replace(draft2["document"], draft2["revision"])["revision"]

    real_store_connect = svc.store.connect
    calls = {"w": 0}

    @contextlib.contextmanager
    def fail_second_write(*, write=False):
        if write:
            calls["w"] += 1
            if calls["w"] == 2:
                raise ConfigError("database_busy", "simulated busy")
        with real_store_connect(write=write) as conn:
            yield conn

    monkeypatch.setattr(svc.store, "connect", fail_second_write)
    op_fail = svc.apply(rev2, "req-r5-s2-fail", note="pending-note")
    assert op_fail["status"] == "queued"
    monkeypatch.setattr(svc.store, "connect", real_store_connect)
    assert svc.version(rev2)["note"] == ""

    # Admin explicitly clears the revision note before retry -> retry must respect manual clear
    svc.set_note(rev2, "")
    op_after_clear = svc.apply(rev2, "req-r5-s2-fail", note="pending-note")
    assert op_after_clear["id"] == op_fail["id"]
    assert svc.version(rev2)["note"] == ""

    # Positive reconciliation without manual clear, plus sibling apply(note="") clearing old pending
    svc.tasks.cancel(op_fail["id"])
    draft3 = svc.read()
    draft3["document"]["providers"][0]["models"].append({"model": "demo-chat-3"})
    rev3 = svc.replace(draft3["document"], draft3["revision"])["revision"]

    calls3 = {"w": 0}

    @contextlib.contextmanager
    def fail_second_write_rev3(*, write=False):
        if write:
            calls3["w"] += 1
            if calls3["w"] == 2:
                raise ConfigError("database_busy", "simulated busy")
        with real_store_connect(write=write) as conn:
            yield conn

    monkeypatch.setattr(svc.store, "connect", fail_second_write_rev3)
    op_fail3 = svc.apply(rev3, "req-r5-s2-reconcile", note="recovered-note")
    assert op_fail3["status"] == "queued"
    monkeypatch.setattr(svc.store, "connect", real_store_connect)
    assert svc.version(rev3)["note"] == ""
    # Retry without manual clear reconciles the pending note
    op_reconciled = svc.apply(rev3, "req-r5-s2-reconcile", note="recovered-note")
    assert op_reconciled["id"] == op_fail3["id"]
    assert svc.version(rev3)["note"] == "recovered-note"

    # Sibling apply(note="") on same revision clears pending entries from an earlier failed apply
    svc.tasks.cancel(op_fail3["id"])
    svc.set_note(rev3, "")
    calls4 = {"w": 0}

    @contextlib.contextmanager
    def fail_second_write_sibling(*, write=False):
        if write:
            calls4["w"] += 1
            if calls4["w"] == 2:
                raise ConfigError("database_busy", "simulated busy")
        with real_store_connect(write=write) as conn:
            yield conn

    monkeypatch.setattr(svc.store, "connect", fail_second_write_sibling)
    op_sib1 = svc.apply(rev3, "req-r5-s2-sib1", note="old-note")
    assert op_sib1["status"] == "queued"
    monkeypatch.setattr(svc.store, "connect", real_store_connect)
    assert svc.version(rev3)["note"] == ""
    svc.tasks.cancel(op_sib1["id"])
    op_sib2 = svc.apply(rev3, "req-r5-s2-sib2", note="")
    assert op_sib2["status"] == "queued"
    assert svc.version(rev3)["note"] == ""
    op_sib1_retry = svc.apply(rev3, "req-r5-s2-sib1", note="old-note")
    assert op_sib1_retry["id"] == op_sib1["id"]
    assert svc.version(rev3)["note"] == ""


def test_release_cr_b1_and_s2_legacy_published_mcp_and_out_of_order_note_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Astra Release CR B1/S2: legacy published MCP fallback & deterministic note retries."""
    import contextlib

    from quickquip.llm.config_document import (
        ConfigError,
        compile_published_document,
        validate_document,
    )
    from quickquip.llm.config_service import ConfigService

    # B1: 1.17.6-valid published snapshot with enabled docker/stdio cwd="${MCP_WORK_DIR}"
    # must boot cleanly by disabling only the offending MCP servers while keeping healthy ones.
    monkeypatch.setenv("MCP_WORK_DIR", "/should/not/expand")
    legacy_published = {
        "format_version": 3,
        "providers": [
            {
                "id": "demo",
                "protocol": "openai",
                "base_url": "https://example.test/v1",
                "api_key_env": "DEMO_API_KEY",
                "default_model": "demo-chat",
                "models": [{"model": "demo-chat"}],
            }
        ],
        "pricing": [],
        "routes": {},
        "settings": {
            "mcp": {
                "enabled": True,
                "servers": [
                    {
                        "id": "legacy-docker",
                        "enabled": True,
                        "transport": "docker",
                        "image": "ghcr.io/example/mcp:1.0",
                        "cwd": "${MCP_WORK_DIR}",
                    },
                    {
                        "id": "legacy-stdio",
                        "enabled": True,
                        "transport": "stdio",
                        "command": "python3",
                        "cwd": "${MCP_WORK_DIR}",
                    },
                    {
                        "id": "healthy-http",
                        "enabled": True,
                        "transport": "http",
                        "url": "https://mcp.example.test/mcp",
                    },
                ],
            }
        },
    }
    # Strict validation still rejects saving/publishing new invalid MCP configs
    with pytest.raises(ConfigError):
        validate_document(legacy_published, config_dir=tmp_path)

    compiled = compile_published_document(legacy_published, config_dir=tmp_path, revision=42)
    by_id = {srv.id: srv for srv in compiled.mcp.servers}
    assert by_id["healthy-http"].enabled is True
    assert by_id["legacy-docker"].enabled is False
    assert by_id["legacy-docker"].cwd == "${MCP_WORK_DIR}"
    assert by_id["legacy-stdio"].enabled is False
    assert by_id["legacy-stdio"].cwd == "${MCP_WORK_DIR}"
    assert "demo" in compiled.providers

    # Legacy MCP server popped for unconditional invalid env key (PYTHONPATH) referenced by
    # an enabled + pinned capability pack must disable the referencing pack instead of crashing boot
    popped_with_pack = copy.deepcopy(legacy_published)
    popped_with_pack["settings"]["mcp"]["servers"].append(
        {
            "id": "legacy-bad-env",
            "enabled": True,
            "transport": "stdio",
            "command": "python3",
            "env": {"PYTHONPATH": "/opt/legacy"},
        }
    )
    popped_with_pack["settings"]["capability_packs"] = {
        "enabled": True,
        "packs": [
            {
                "id": "legacy_pack",
                "enabled": True,
                "mcp_server_id": "legacy-bad-env",
                "description": "Legacy pack",
                "allowed_tools": ["read_item"],
            }
        ],
    }
    popped_with_pack["settings"]["tools"] = {"pinned_packs": ["legacy_pack"]}
    compiled_pack = compile_published_document(
        popped_with_pack, config_dir=tmp_path, revision=43
    )
    assert all(srv.id != "legacy-bad-env" for srv in compiled_pack.mcp.servers)
    assert any(
        p.id == "legacy_pack" and not p.enabled for p in compiled_pack.capability_packs.packs
    )
    assert compiled_pack.tools.pinned_packs == ["legacy_pack"]

    # S2: out-of-order pending failures, conflicting retry note, and omitted-note apply supersession
    cfg_dir = tmp_path / "rel-s2-cfg"
    data_dir = tmp_path / "rel-s2-data"
    cfg_dir.mkdir()
    data_dir.mkdir()
    svc = ConfigService(data_dir / "config.db", config_dir=cfg_dir, data_dir=data_dir)
    svc.initialize()
    draft = svc.read()
    draft["document"]["providers"] = legacy_published["providers"]
    rev = svc.replace(draft["document"], draft["revision"])["revision"]
    real_store_connect = svc.store.connect

    def _run_with_failed_post_commit(fn):
        calls = {"w": 0}

        @contextlib.contextmanager
        def _fail_second(*, write=False):
            if write:
                calls["w"] += 1
                if calls["w"] == 2:
                    raise ConfigError("database_busy", "simulated busy")
            with real_store_connect(write=write) as conn:
                yield conn

        monkeypatch.setattr(svc.store, "connect", _fail_second)
        try:
            return fn()
        finally:
            monkeypatch.setattr(svc.store, "connect", real_store_connect)

    # Case 1: A fails, newer B fails -> retrying A does not win or wipe B -> retrying B reconciles B
    op_a = _run_with_failed_post_commit(lambda: svc.apply(rev, "req-ord-a", note="note-a"))
    svc.tasks.cancel(op_a["id"])
    op_b = _run_with_failed_post_commit(lambda: svc.apply(rev, "req-ord-b", note="note-b"))
    assert svc.version(rev)["note"] == ""
    assert svc.apply(rev, "req-ord-a", note="note-a")["id"] == op_a["id"]
    assert svc.version(rev)["note"] == ""
    assert svc.apply(rev, "req-ord-b", note="note-b")["id"] == op_b["id"]
    assert svc.version(rev)["note"] == "note-b"

    # Case 2: A fails -> retrying A with a different note raises operation_conflict
    svc.tasks.cancel(op_b["id"])
    svc.set_note(rev, "")
    op_c = _run_with_failed_post_commit(lambda: svc.apply(rev, "req-ord-c", note="original"))
    with pytest.raises(ConfigError) as exc_conflict:
        svc.apply(rev, "req-ord-c", note="tampered")
    assert exc_conflict.value.code == "operation_conflict"
    assert svc.version(rev)["note"] == ""
    # Original note retry still succeeds
    assert svc.apply(rev, "req-ord-c", note="original")["id"] == op_c["id"]
    assert svc.version(rev)["note"] == "original"

    # Case 3: A fails -> newer apply omits note (note=None) -> retrying A cannot backfill stale note
    svc.tasks.cancel(op_c["id"])
    svc.set_note(rev, "")
    op_d = _run_with_failed_post_commit(lambda: svc.apply(rev, "req-ord-d", note="stale-note"))
    svc.tasks.cancel(op_d["id"])
    op_e = svc.apply(rev, "req-ord-e", note=None)
    assert op_e["status"] == "queued"
    assert svc.apply(rev, "req-ord-d", note="stale-note")["id"] == op_d["id"]
    assert svc.version(rev)["note"] == ""


def test_release_cr_r2_qqsync_recovery_backup_provider_ops_and_commit_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Astra Release CR R2: qqsync recovery, backup restore, published provider ops, S2 commit."""
    import contextlib
    import sqlite3

    from quickquip.config_sync import capture
    from quickquip.config_sync.installation import Installation
    from quickquip.llm.config_document import (
        ConfigError,
        effective_parameters,
        sanitize_legacy_published_document,
    )
    from quickquip.llm.config_service import ConfigService
    from quickquip.llm.config_store import dumps, project_document

    # Prepare a 1.17.6-valid published snapshot with enabled docker cwd="${MCP_WORK_DIR}"
    root = tmp_path / "sync-root"
    (root / "config" / "managed").mkdir(parents=True)
    (root / "data").mkdir(parents=True)
    (root / ".env").write_text("DEMO_API_KEY=secret\n", encoding="utf-8")
    svc = ConfigService(
        root / "config" / "managed" / "config.db",
        config_dir=root / "config",
        data_dir=root / "data",
    )
    svc.initialize()
    legacy_doc = copy.deepcopy(svc.read()["document"])
    legacy_doc["providers"] = [
        {
            "id": "demo",
            "protocol": "openai",
            "base_url": "https://example.test/v1",
            "api_key_env": "DEMO_API_KEY",
            "default_model": "demo-chat",
            "enabled": True,
            "client_fingerprint": "default",
            "headers": {},
            "fallback_urls": [],
            "max_concurrency": 2,
            "proxy": "",
            "auth_method": "bearer",
            "parameters": {},
            "models": [
                {
                    "model": "demo-chat",
                    "enabled": True,
                    "vision": False,
                    "context_window": None,
                    "parameters": {},
                }
            ],
            "aliases": [],
        }
    ]
    legacy_doc["settings"]["runtime"]["tool_calling_enabled"] = True
    legacy_doc["settings"]["skills"]["enabled"] = True
    legacy_doc["settings"]["skills"]["catalog_dir"] = "skills/dangling"
    (root / "skills").mkdir(parents=True, exist_ok=True)
    (root / "skills" / "dangling").symlink_to(root / "skills" / "missing-target")
    legacy_doc["settings"]["mcp"] = {
        "enabled": True,
        "servers": [
            {
                "id": "legacy-docker",
                "enabled": True,
                "transport": "docker",
                "image": "ghcr.io/example/mcp:1.0",
                "cwd": "${MCP_WORK_DIR}",
            },
            {
                "id": "legacy-disabled-env",
                "enabled": False,
                "transport": "stdio",
                "command": "python3",
                "env": {"PYTHONPATH": "/tmp/legacy"},
            },
        ],
    }
    legacy_draft = copy.deepcopy(legacy_doc)
    legacy_draft["style_profiles"]["unpublished_draft"] = "keep-me-verbatim"
    # Seed config.db and config_runtime.db directly as if upgraded in-place from v1.17.6
    raw_legacy_pub = dumps(legacy_doc)
    raw_legacy_draft = dumps(legacy_draft)
    with svc.store.connect(write=True) as conn:
        conn.execute(
            "UPDATE config_meta SET draft_revision=2, document=? WHERE singleton=1",
            (raw_legacy_draft,),
        )
        conn.execute(
            "INSERT OR REPLACE INTO config_snapshots VALUES(2, ?, 1.0)",
            (raw_legacy_pub,),
        )
        conn.execute("INSERT OR REPLACE INTO config_revisions VALUES(2, 1.0, 'v1.17.6')")
        project_document(conn, legacy_draft)
    with svc.execution.connect(write=True) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO execution_snapshots VALUES(2, ?, 1.0)",
            (raw_legacy_pub,),
        )
        conn.execute("UPDATE publication SET published_revision=2 WHERE singleton=1")

    # 1) B1 provider ops: effective_parameters and published probe succeed despite legacy MCP
    eff = effective_parameters(
        svc.read("published")["document"], "demo", "demo-chat", config_dir=root / "config"
    )
    assert "temperature" in eff
    probe_op = svc.probe("published", "demo", "demo-chat", "req-r2-pub-probe")
    assert probe_op["status"] == "queued"
    svc.tasks.cancel(probe_op["id"])

    # 2) B1 backup restore: paired 1.17.6 backup restores cleanly and preserves legacy docs
    backup_path = tmp_path / "paired-backup.db"
    svc.backup(backup_path)
    restored_backup = svc.restore_database(backup_path, stopped=True)
    assert restored_backup["published_revision"] == 2
    assert svc.read("published")["document"] == legacy_doc
    assert svc.read("draft")["document"] == legacy_draft

    # 3) B1 Blocking + Carbon S1: failed push (publish=True) recovery preserves published & draft
    #    verbatim (including Docker cwd=${...}, disabled env.PYTHONPATH, dangling skills symlink,
    #    and independent unpublished draft), and rebuilds consistent relational projections.
    from quickquip.llm.config_store import projection_consistent

    inst = Installation(root)
    before_push = capture.read(inst.layout, "published")
    op_push = "a" * 32
    clean_doc = sanitize_legacy_published_document(
        legacy_doc, config_dir=root / "config", check_skills_filesystem=True
    )
    # Simulate install having already written clean_doc as draft before failing in publish_offline
    svc.replace(clean_doc, svc.read()["revision"])
    rec_push = {
        "id": op_push,
        "application": str(inst.layout.application),
        "phase": "writing",
        "publish": True,
        "draft": clean_doc,
        "before": before_push,
        "target": {"files": {}},
    }
    inst.save(rec_push)
    inst._marker(rec_push, allow_start=False)
    r1 = inst.restore(op_push, environment={"DEMO_API_KEY": "secret"})
    assert r1["phase"] == "restored"
    # Repeat restore (idempotent) + finalize recovered
    r2 = inst.restore(op_push, environment={"DEMO_API_KEY": "secret"})
    assert r2["phase"] == "restored"
    rec = inst.recovered(op_push, running=False)
    assert rec["phase"] == "recovered"
    assert not (root / "data" / "config-sync" / "maintenance.json").exists()
    assert svc.read("published")["document"] == legacy_doc
    assert svc.read("draft")["document"] == legacy_draft
    with svc.store.connect() as conn:
        projection_consistent(conn)

    # 3b) Failed pull (publish=False) recovery also preserves both draft & published verbatim
    before_pull = capture.read(inst.layout, "draft")
    op_pull = "c" * 32
    svc.replace(clean_doc, svc.read()["revision"])
    rec_pull = {
        "id": op_pull,
        "application": str(inst.layout.application),
        "phase": "writing",
        "publish": False,
        "draft": clean_doc,
        "before": before_pull,
        "target": {"files": {}},
    }
    inst.save(rec_pull)
    inst._marker(rec_pull, allow_start=False)
    assert inst.restore(op_pull, environment={"DEMO_API_KEY": "secret"})["phase"] == "restored"
    assert inst.recovered(op_pull, running=False)["phase"] == "recovered"
    assert svc.read("published")["document"] == legacy_doc
    assert svc.read("draft")["document"] == legacy_draft
    with svc.store.connect() as conn:
        projection_consistent(conn)

    # 3c) Dangling skills.catalog_dir symlink (no MCP error) + omitted additive default
    #     (provider.max_concurrency) must also recover verbatim without revision_conflict.
    dangling_only = copy.deepcopy(clean_doc)
    dangling_only["settings"]["runtime"]["tool_calling_enabled"] = True
    dangling_only["settings"]["skills"]["enabled"] = True
    dangling_only["settings"]["skills"]["catalog_dir"] = "skills/dangling"
    dangling_only["providers"][0].pop("max_concurrency", None)
    raw_dangling = dumps(dangling_only)
    with svc.store.connect(write=True) as conn:
        conn.execute(
            "UPDATE config_meta SET draft_revision=20, document=? WHERE singleton=1",
            (raw_dangling,),
        )
        conn.execute("INSERT OR REPLACE INTO config_snapshots VALUES(20, ?, 1.0)", (raw_dangling,))
        conn.execute("INSERT OR REPLACE INTO config_revisions VALUES(20, 1.0, 'dangling-only')")
        project_document(conn, dangling_only)
    with svc.execution.connect(write=True) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO execution_snapshots VALUES(20, ?, 1.0)",
            (raw_dangling,),
        )
        conn.execute("UPDATE publication SET published_revision=20 WHERE singleton=1")
    before_dangling = capture.read(inst.layout, "published")
    op_dangling = "d" * 32
    svc.replace(clean_doc, svc.read()["revision"])
    rec_dangling = {
        "id": op_dangling,
        "application": str(inst.layout.application),
        "phase": "writing",
        "publish": True,
        "draft": clean_doc,
        "before": before_dangling,
        "target": {"files": {}},
    }
    inst.save(rec_dangling)
    inst._marker(rec_dangling, allow_start=False)
    assert inst.restore(op_dangling, environment={"DEMO_API_KEY": "secret"})["phase"] == "restored"
    assert inst.recovered(op_dangling, running=False)["phase"] == "recovered"
    assert svc.read("published")["document"] == dangling_only
    assert svc.read("draft")["document"] == dangling_only
    with svc.store.connect() as conn:
        projection_consistent(conn)

    # 3d) Release layout (current -> releases/<id>, shared root/skills/dangling, NO release-local
    #     skills dir) must resolve skills_root to root/skills so failed push AND failed pull
    #     preserve omitted provider.max_concurrency verbatim and avoid subsequent merge conflicts.
    from quickquip.configuration.merge import reconcile

    rel_root = tmp_path / "release-layout-root"
    rel_app = rel_root / "releases" / "20261230-010000"
    (rel_app / "config" / "personas").mkdir(parents=True)
    (rel_app / "config" / "personas" / "default.md").write_text("persona\n", encoding="utf-8")
    (rel_app / "prod").mkdir(parents=True)
    (rel_app / "prod" / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
    (rel_root / "current").symlink_to("releases/20261230-010000")
    (rel_root / "config" / "managed").mkdir(parents=True)
    (rel_root / "data").mkdir(parents=True)
    (rel_root / "skills").mkdir(parents=True)
    (rel_root / "skills" / "dangling").symlink_to(rel_root / "skills" / "missing-target")
    assert not (rel_app / "skills").exists()

    rel_inst = Installation(rel_root)
    rel_svc = rel_inst.service()
    rel_svc.initialize()
    with rel_svc.store.connect(write=True) as conn:
        conn.execute(
            "UPDATE config_meta SET draft_revision=2, document=? WHERE singleton=1",
            (raw_dangling,),
        )
        conn.execute("INSERT OR REPLACE INTO config_snapshots VALUES(2, ?, 1.0)", (raw_dangling,))
        conn.execute("INSERT OR REPLACE INTO config_revisions VALUES(2, 1.0, 'rel-dangling')")
        project_document(conn, dangling_only)
    with rel_svc.execution.connect(write=True) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO execution_snapshots VALUES(2, ?, 1.0)",
            (raw_dangling,),
        )
        conn.execute("UPDATE publication SET published_revision=2 WHERE singleton=1")

    for publish_flag, op_id in ((True, "e" * 32), (False, "f" * 32)):
        before_rel = capture.read(rel_inst.layout, "published" if publish_flag else "draft")
        rel_svc.replace(clean_doc, rel_svc.read()["revision"])
        rec_rel = {
            "id": op_id,
            "application": str(rel_inst.layout.application),
            "phase": "writing",
            "publish": publish_flag,
            "draft": clean_doc,
            "before": before_rel,
            "target": {"files": {}},
        }
        rel_inst.save(rec_rel)
        rel_inst._marker(rec_rel, allow_start=False)
        assert (
            rel_inst.restore(op_id, environment={"DEMO_API_KEY": "secret"})["phase"] == "restored"
        )
        assert rel_inst.recovered(op_id, running=False)["phase"] == "recovered"
        pub_after = rel_svc.read("published")["document"]
        draft_after = rel_svc.read("draft")["document"]
        assert pub_after == dangling_only
        assert draft_after == dangling_only
        assert "max_concurrency" not in pub_after["providers"][0]
        assert "max_concurrency" not in draft_after["providers"][0]
        with rel_svc.store.connect() as conn:
            projection_consistent(conn)
        # Subsequent independent change setting max_concurrency=4 must merge without conflict
        independent = copy.deepcopy(dangling_only)
        independent["providers"][0]["max_concurrency"] = 4
        conflicts: list = []
        merged = reconcile(
            before_rel["published"], independent, pub_after, path="document", conflicts=conflicts
        )
        assert conflicts == []
        assert merged["providers"][0]["max_concurrency"] == 4

    # Direct ConfigService calls in release layout must also resolve root/skills and reject
    # the dangling symlink rather than silently checking nonexistent releases/<id>/skills.
    with pytest.raises(ConfigError) as rel_exc:
        rel_svc.replace(dangling_only, rel_svc.read()["revision"])
    assert rel_exc.value.field_path == "settings.skills.catalog_dir"

    # 3e) Astra R5 B1 + R6 S1 & S2:
    #     - Candidate-supplied skills in releases/<id>/skills/ (when shared root/skills/ is empty)
    #       must still be caught by strict publish_offline (surface_budget_exceeded).
    #     - Shared skills catalog growth after initial publication must still block strict new
    #       publication while allowing qqsync recovery of a previously accepted snapshot WITHOUT
    #       normalizing away omitted provider.max_concurrency, and clearing maintenance.json.
    (rel_root / "skills" / "dangling").unlink()
    budget_doc = copy.deepcopy(clean_doc)
    budget_doc["settings"]["runtime"]["tool_calling_enabled"] = True
    budget_doc["settings"]["skills"]["enabled"] = True
    budget_doc["settings"]["skills"]["catalog_dir"] = "skills"
    budget_doc["settings"]["tools"]["enabled_mode"] = "replace"
    budget_doc["settings"]["tools"]["max_main_tools"] = 8
    budget_doc["settings"]["tools"]["enabled"] = [
        "member_profile",
        "list_memories",
        "read_memory",
        "write_memory",
        "delete_memory",
        "activate_skill",
        "read_skill_resource",
        "search_skill_resources",
        "run_skill_script",
    ]
    from quickquip.configuration.activity import stopped_service as _stopped_svc

    # Seed budget_doc with omitted provider.max_concurrency directly as previously published
    budget_sparse = copy.deepcopy(budget_doc)
    budget_sparse["providers"][0].pop("max_concurrency", None)
    raw_budget = dumps(budget_sparse)
    with rel_svc.store.connect(write=True) as conn:
        conn.execute(
            "UPDATE config_meta SET draft_revision=30, document=? WHERE singleton=1",
            (raw_budget,),
        )
        conn.execute("INSERT OR REPLACE INTO config_snapshots VALUES(30, ?, 1.0)", (raw_budget,))
        conn.execute("INSERT OR REPLACE INTO config_revisions VALUES(30, 1.0, 'budget-seed')")
        project_document(conn, budget_sparse)
    with rel_svc.execution.connect(write=True) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO execution_snapshots VALUES(30, ?, 1.0)",
            (raw_budget,),
        )
        conn.execute("UPDATE publication SET published_revision=30 WHERE singleton=1")

    # S1 (R6 + R7): Candidate-only skill in releases/<id>/skills/ (empty shared root/skills/)
    # must fail deployment-bound candidate-commit (include_candidate_skills=True) with
    # surface_budget_exceeded, while standalone offline publication (include_candidate_skills=False)
    # validates ONLY shared root/skills/ and succeeds cleanly.
    cand_skill_dir = rel_app / "skills" / "candidate-skill"
    cand_skill_dir.mkdir(parents=True)
    (cand_skill_dir / "SKILL.md").write_text(
        "---\nname: candidate-skill\ndescription: Candidate skill.\n---\nBody.\n",
        encoding="utf-8",
    )
    cand_change = copy.deepcopy(budget_doc)
    cand_change["style_profiles"]["cand_change"] = "cand"
    prep_cand = rel_svc.prepare_deployment(cand_change, rel_svc.read()["revision"])
    with _stopped_svc(rel_root, "bot") as stopped_bot:
        with pytest.raises(ConfigError) as cand_exc:
            rel_svc.publish_offline(
                prep_cand["revision"],
                "strict-cand-skill-budget",
                stopped_bot,
                environment={"DEMO_API_KEY": "secret"},
                include_candidate_skills=True,
            )
        assert cand_exc.value.code == "surface_budget_exceeded"
        # Standalone qqsync push (include_candidate_skills=False) ignores obsolete release skills
        standalone_pub = rel_svc.publish_offline(
            prep_cand["revision"],
            "standalone-ignores-release-skills",
            stopped_bot,
            environment={"DEMO_API_KEY": "secret"},
        )
        assert standalone_pub["published_revision"] == prep_cand["revision"]
    import shutil

    shutil.rmtree(rel_app / "skills")
    # Restore sparse revision 30 before testing shared catalog growth + S2 omitted-field recovery
    with rel_svc.store.connect(write=True) as conn:
        conn.execute(
            "UPDATE config_meta SET draft_revision=30, document=? WHERE singleton=1",
            (raw_budget,),
        )
        project_document(conn, budget_sparse)
    with rel_svc.execution.connect(write=True) as conn:
        conn.execute("UPDATE publication SET published_revision=30 WHERE singleton=1")

    # Now install a valid skill into shared rel_root/skills/ -> 9 tools > max_main_tools=8
    skill_dir = rel_root / "skills" / "demo-skill"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: demo-skill\ndescription: Demo skill for budget growth recovery.\n---\nBody.\n",
        encoding="utf-8",
    )
    before_growth = capture.read(rel_inst.layout, "published")
    new_candidate = copy.deepcopy(budget_doc)
    new_candidate["style_profiles"]["new_change"] = "updated"
    prep_new = rel_svc.prepare_deployment(new_candidate, rel_svc.read()["revision"])
    with _stopped_svc(rel_root, "bot") as stopped_bot:
        with pytest.raises(ConfigError) as budget_exc:
            rel_svc.publish_offline(
                prep_new["revision"],
                "strict-over-budget",
                stopped_bot,
                environment={"DEMO_API_KEY": "secret"},
            )
        assert budget_exc.value.code == "surface_budget_exceeded"
    # Recovery of the previously published sparse snapshot must succeed, clear maintenance.json,
    # and preserve omitted provider.max_concurrency verbatim (S2).
    op_growth = "9" * 32
    rec_growth = {
        "id": op_growth,
        "application": str(rel_inst.layout.application),
        "phase": "writing",
        "publish": True,
        "draft": new_candidate,
        "before": before_growth,
        "target": {"files": {}},
    }
    rel_inst.save(rec_growth)
    rel_inst._marker(rec_growth, allow_start=False)
    assert (
        rel_inst.restore(op_growth, environment={"DEMO_API_KEY": "secret"})["phase"] == "restored"
    )
    assert rel_inst.recovered(op_growth, running=False)["phase"] == "recovered"
    assert not (rel_root / "data" / "config-sync" / "maintenance.json").exists()
    recovered_pub = rel_svc.read("published")["document"]
    assert recovered_pub == before_growth["published"]
    assert "max_concurrency" not in recovered_pub["providers"][0]

    # 4) S2: failed commit on set_note() and no-op replace() must NOT clear pending reconciliation
    s2_cfg = tmp_path / "s2-commit-cfg"
    s2_data = tmp_path / "s2-commit-data"
    s2_cfg.mkdir()
    s2_data.mkdir()
    svc2 = ConfigService(s2_data / "config.db", config_dir=s2_cfg, data_dir=s2_data)
    svc2.initialize()
    d = svc2.read()
    d["document"]["providers"] = legacy_doc["providers"]
    rev = svc2.replace(d["document"], d["revision"])["revision"]
    real_connect = svc2.store.connect

    calls = {"w": 0}

    @contextlib.contextmanager
    def _fail_post_commit_note(*, write=False):
        if write:
            calls["w"] += 1
            if calls["w"] == 2:
                raise ConfigError("database_busy", "busy")
        with real_connect(write=write) as conn:
            yield conn

    monkeypatch.setattr(svc2.store, "connect", _fail_post_commit_note)
    op_pending = svc2.apply(rev, "req-s2-commit-guard", note="keep-me")
    assert op_pending["status"] == "queued"

    @contextlib.contextmanager
    def _fail_on_commit(*, write=False):
        with real_connect(write=write) as conn:
            yield conn
            if write:
                raise sqlite3.OperationalError("simulated commit failure")

    monkeypatch.setattr(svc2.store, "connect", _fail_on_commit)
    with pytest.raises(ConfigError):
        svc2.set_note(rev, "")
    with pytest.raises(ConfigError):
        svc2.replace(svc2.read()["document"], rev, note="")

    # Pending reconciliation must still be intact and succeed on retry
    monkeypatch.setattr(svc2.store, "connect", real_connect)
    assert svc2.apply(rev, "req-s2-commit-guard", note="keep-me")["id"] == op_pending["id"]
    assert svc2.version(rev)["note"] == "keep-me"
