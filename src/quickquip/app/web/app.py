from contextlib import asynccontextmanager
import json

from fastapi import FastAPI
from fastapi.responses import RedirectResponse, JSONResponse
from quickquip.common.config_writes import ConfigurationBusy
from fastapi.staticfiles import StaticFiles
from quickquip.app.web import auth
from quickquip.app.web.routes import (
    stats,
    rules,
    groups,
    config,
    logs,
    diagnostics,
    memory,
    summaries,
    period_reports,
    personas,
    conversations,
    group_settings,
    rate_limit,
    tieba,
    wordcloud,
    llm_about,
    mcp_dashboard,
    cron_dashboard,
    audit,
    game_economy,
    niuniu,
    quotes,
    sensitive_filter,
    awakening,
    llm_runtime,
    llm_usage,
    llm_effort,
    epochs,
    scheduled_messages,
    skills,
    stickers,
    member_profiles,
    auto_dream,
    llm_configuration,
    environment,
)
from quickquip.app.web.settings import (
    get_web_admin_allowed_hosts,
    load_web_env,
    normalize_allowed_host_entry,
    parse_host_header,
)
from quickquip.common.env import PROJECT_ROOT

_DIST = PROJECT_ROOT / "frontend" / "dist"
_OPS_PREFIX = "/ops"


def _register_root_redirect(app: FastAPI) -> None:
    # 管理台挂在 _OPS_PREFIX 下，直接访问根路径此前得到 404（v1.12.2 验收发现）；
    # 同时显式注册无斜杠 _OPS_PREFIX 相对重定向，避免 Starlette Mount 在 UDS/HTTPS
    # 反代下发出带 http:// scheme 的绝对跳转 Location。
    @app.get("/", include_in_schema=False)
    async def _root() -> RedirectResponse:
        return RedirectResponse(f"{_OPS_PREFIX}/")

    @app.get(_OPS_PREFIX, include_in_schema=False)
    async def _ops_root() -> RedirectResponse:
        return RedirectResponse(f"{_OPS_PREFIX}/")


# 全站安全响应头：CSP 允许同源 + data:/blob:/https: 图片（词云 base64、本地上传预览
# ObjectURL、贴吧 imgproxy、总结外链图）与内联样式（组件 style 绑定）；SSE 走同源 connect-src。
_SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; img-src 'self' data: blob: https:; "
        "style-src 'self' 'unsafe-inline'; script-src 'self'; connect-src 'self'; "
        "object-src 'none'; base-uri 'self'; frame-ancestors 'none'; form-action 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
}


_BODY_LIMIT_LOGIN_BYTES = 64 * 1024
_BODY_LIMIT_MEMBER_PROFILES_IMPORT_BYTES = 512 * 1024
_BODY_LIMIT_SKILL_INSPECT_BYTES = 48 * 1024 * 1024
_BODY_LIMIT_STICKERS_UPLOAD_BYTES = 8 * 1024 * 1024
_BODY_LIMIT_DEFAULT_API_BYTES = 4 * 1024 * 1024
_BODYLESS_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


class _BodyTooLargeError(BaseException):
    """Internal control-flow signal raised before Starlette's Exception handlers run."""


def _body_limit_for_path(path: str) -> int | None:
    normalized = path.rstrip("/") or "/"
    if (
        normalized == "/ops/api/auth/login"
        or normalized == "/ops/api/auth/sudo"
        or normalized.startswith("/ops/api/auth/sudo/")
    ):
        return _BODY_LIMIT_LOGIN_BYTES
    if (
        normalized == "/ops/api/member-profiles/import"
        or normalized.startswith("/ops/api/member-profiles/import/")
    ):
        return _BODY_LIMIT_MEMBER_PROFILES_IMPORT_BYTES
    if normalized == "/ops/api/skills/import/inspect":
        return _BODY_LIMIT_SKILL_INSPECT_BYTES
    if normalized == "/ops/api/stickers/upload":
        return _BODY_LIMIT_STICKERS_UPLOAD_BYTES
    if normalized == "/ops/api" or normalized.startswith("/ops/api/"):
        return _BODY_LIMIT_DEFAULT_API_BYTES
    return None


async def _send_json_error(send, status_code: int, detail: str) -> None:
    body = json.dumps({"detail": detail}, ensure_ascii=False).encode("utf-8")
    headers = [
        (b"content-type", b"application/json; charset=utf-8"),
        (b"content-length", str(len(body)).encode("ascii")),
        (b"connection", b"close"),
        (b"cache-control", b"no-store"),
        *(
            (name.lower().encode("ascii"), value.encode("ascii"))
            for name, value in _SECURITY_HEADERS.items()
        ),
    ]
    await send({"type": "http.response.start", "status": status_code, "headers": headers})
    await send({"type": "http.response.body", "body": body})


def _parse_host_header(raw_host: str) -> str | None:
    """Validate and extract a lowercased hostname (without port) from HTTP Host."""
    return parse_host_header(raw_host)


def _is_host_allowed(hostname: str, allowed_hosts: tuple[str, ...]) -> bool:
    is_bracketed = hostname.startswith("[") and hostname.endswith("]")
    unbracketed = hostname[1:-1] if is_bracketed else hostname
    for raw_pattern in allowed_hosts:
        pattern = normalize_allowed_host_entry(raw_pattern)
        if pattern is None:
            continue
        if pattern == "*":
            return True
        if pattern.startswith("*."):
            suffix = pattern[1:]
            if hostname.endswith(suffix) and len(hostname) > len(suffix):
                return True
            continue
        pattern_bracketed = pattern.startswith("[") and pattern.endswith("]")
        pattern_unbracketed = pattern[1:-1] if pattern_bracketed else pattern
        if hostname == pattern or unbracketed == pattern_unbracketed:
            return True
    return False


class AllowedHostMiddleware:
    """Pure ASGI middleware rejecting invalid or untrusted Host headers (DNS rebinding defense)."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        scope_type = scope.get("type")
        if scope_type not in {"http", "websocket"}:
            await self.app(scope, receive, send)
            return

        host_headers = [
            value for key, value in (scope.get("headers") or ()) if key.lower() == b"host"
        ]
        if len(host_headers) != 1:
            await self._reject(scope_type, send)
            return

        try:
            raw_host = host_headers[0].decode("latin-1")
        except UnicodeDecodeError:
            await self._reject(scope_type, send)
            return

        hostname = _parse_host_header(raw_host)
        if hostname is None or not _is_host_allowed(hostname, get_web_admin_allowed_hosts()):
            await self._reject(scope_type, send)
            return

        await self.app(scope, receive, send)

    @staticmethod
    async def _reject(scope_type: str, send) -> None:
        if scope_type == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        await _send_json_error(send, 400, "Invalid Host header")


def _register_allowed_hosts(app: FastAPI) -> None:
    app.add_middleware(AllowedHostMiddleware)


class RequestBodyLimitMiddleware:
    """Pure ASGI middleware enforcing per-route request body caps before parsing."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        limit = _body_limit_for_path(scope.get("path", ""))
        if limit is None:
            await self.app(scope, receive, send)
            return

        raw_headers = scope.get("headers") or ()
        content_length_values: list[bytes] = []
        has_transfer_encoding = False
        for key, value in raw_headers:
            lower = key.lower()
            if lower == b"content-length":
                content_length_values.append(value)
            elif lower == b"transfer-encoding":
                has_transfer_encoding = True

        method = scope.get("method", "GET").upper()
        if method in _BODYLESS_METHODS and not content_length_values and not has_transfer_encoding:
            await self.app(scope, receive, send)
            return

        if content_length_values and has_transfer_encoding:
            await _send_json_error(
                send, 400, "Conflicting Content-Length and Transfer-Encoding headers"
            )
            return

        if content_length_values:
            if len(content_length_values) > 1:
                await _send_json_error(send, 400, "Invalid Content-Length header")
                return
            raw_length = content_length_values[0].decode("latin-1").strip()
            if not raw_length or not raw_length.isascii() or not raw_length.isdigit():
                await _send_json_error(send, 400, "Invalid Content-Length header")
                return
            if int(raw_length) > limit:
                await _send_json_error(send, 413, "Request body too large")
                return

        method = str(scope.get("method") or "GET").upper()
        if limit == _BODY_LIMIT_LOGIN_BYTES and method not in ("GET", "HEAD", "OPTIONS"):
            # Eagerly enforce bounded reads for strict 64 KiB auth endpoints so
            # streamed oversized payloads cannot bypass bodyless handlers (e.g. revoke).
            buffered_chunks: list[bytes] = []
            buffered_size = 0
            while True:
                message = await receive()
                msg_type = message.get("type")
                if msg_type == "http.disconnect":
                    return
                if msg_type != "http.request":
                    continue
                chunk = message.get("body", b"")
                if chunk:
                    buffered_size += len(chunk)
                    if buffered_size > limit:
                        await _send_json_error(send, 413, "Request body too large")
                        return
                    buffered_chunks.append(chunk)
                if not message.get("more_body", False):
                    break
            full_body = b"".join(buffered_chunks)
            replayed = False

            async def replay_receive():
                nonlocal replayed
                if not replayed:
                    replayed = True
                    return {"type": "http.request", "body": full_body, "more_body": False}
                return await receive()

            await self.app(scope, replay_receive, send)
            return

        received = 0
        response_started = False

        async def receive_wrapper():
            nonlocal received
            message = await receive()
            if message.get("type") == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    raise _BodyTooLargeError()
            return message

        async def send_wrapper(message):
            nonlocal response_started
            if message.get("type") == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, receive_wrapper, send_wrapper)
        except BaseException as exc:
            if not _contains_body_too_large(exc):
                raise
            if not response_started:
                await _send_json_error(send, 413, "Request body too large")


def _contains_body_too_large(exc: BaseException) -> bool:
    if isinstance(exc, _BodyTooLargeError):
        return True
    if isinstance(exc, BaseExceptionGroup):
        return any(_contains_body_too_large(sub) for sub in exc.exceptions)
    return False


class SecurityHeadersMiddleware:
    """Pure ASGI middleware adding security headers without BaseHTTPMiddleware buffering."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        is_api = path == "/ops/api" or path.startswith("/ops/api/")

        async def send_wrapper(message):
            if message.get("type") == "http.response.start":
                headers = list(message.get("headers") or ())
                existing = {name.lower() for name, _ in headers}
                for name, value in _SECURITY_HEADERS.items():
                    key = name.lower().encode("ascii")
                    if key not in existing:
                        headers.append((key, value.encode("ascii")))
                if is_api and b"cache-control" not in existing:
                    headers.append((b"cache-control", b"no-store"))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_wrapper)


def _register_security_headers(app: FastAPI) -> None:
    app.add_middleware(SecurityHeadersMiddleware)


def create_app() -> FastAPI:
    load_web_env()
    from quickquip.llm.client_fingerprints.catalog import get_catalog

    get_catalog()
    # web 进程独立运行，不经过 bot 的 startup；显式绑定只读身份观察后端并加载贴吧帖子池快照
    from quickquip.app.identities import bind_profile_backends, close_identity_backends
    from quickquip.app.message_pipeline import tieba_service

    bind_profile_backends()
    tieba_service.load()

    @asynccontextmanager
    async def _lifespan(_app: FastAPI):
        bind_profile_backends()
        try:
            yield
        finally:
            close_identity_backends()

    # 管理 API 的 OpenAPI/文档端点不对网络暴露；llm-configuration 的公开机器契约
    # 由 scripts/ci/export_llm_configuration_openapi.py 在进程内导出维护。
    app = FastAPI(
        title="QuickQuip Admin",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=_lifespan,
    )

    @app.exception_handler(auth.WebAdminAuthError)
    async def web_admin_auth_error_handler(request, error):
        return auth.auth_error_response(error)

    @app.exception_handler(ConfigurationBusy)
    async def configuration_busy_handler(request, error):
        return JSONResponse(status_code=409, content={
            "code": "configuration_busy", "message": str(error),
        })

    from quickquip.app.web.action_queue import ActionQueueFullError

    @app.exception_handler(ActionQueueFullError)
    async def action_queue_full_handler(request, error):
        return JSONResponse(status_code=429, content={
            "code": "action_queue_full", "message": str(error),
        })

    _register_security_headers(app)
    app.add_middleware(RequestBodyLimitMiddleware)
    _register_allowed_hosts(app)

    app.include_router(auth.router, prefix="/ops/api")
    app.include_router(
        environment.router, prefix="/ops/api", dependencies=auth.protected_dependencies
    )
    app.include_router(stats.router, prefix="/ops/api", dependencies=auth.protected_dependencies)
    app.include_router(rules.router, prefix="/ops/api", dependencies=auth.protected_dependencies)
    app.include_router(groups.router, prefix="/ops/api", dependencies=auth.protected_dependencies)
    app.include_router(config.router, prefix="/ops/api", dependencies=auth.protected_dependencies)
    app.include_router(logs.router, prefix="/ops/api", dependencies=auth.protected_dependencies)
    app.include_router(
        diagnostics.router, prefix="/ops/api", dependencies=auth.protected_dependencies
    )
    app.include_router(memory.router, prefix="/ops/api", dependencies=auth.protected_dependencies)
    app.include_router(
        summaries.router, prefix="/ops/api", dependencies=auth.protected_dependencies
    )
    app.include_router(
        period_reports.router, prefix="/ops/api", dependencies=auth.protected_dependencies
    )
    app.include_router(personas.router, prefix="/ops/api", dependencies=auth.protected_dependencies)
    app.include_router(
        conversations.router, prefix="/ops/api", dependencies=auth.protected_dependencies
    )
    app.include_router(
        group_settings.router, prefix="/ops/api", dependencies=auth.protected_dependencies
    )
    app.include_router(
        rate_limit.router, prefix="/ops/api", dependencies=auth.protected_dependencies
    )
    app.include_router(tieba.router, prefix="/ops/api", dependencies=auth.protected_dependencies)
    app.include_router(
        wordcloud.router, prefix="/ops/api", dependencies=auth.protected_dependencies
    )
    app.include_router(
        llm_about.router, prefix="/ops/api", dependencies=auth.protected_dependencies
    )
    app.include_router(
        mcp_dashboard.router, prefix="/ops/api", dependencies=auth.protected_dependencies
    )
    app.include_router(
        cron_dashboard.router, prefix="/ops/api", dependencies=auth.protected_dependencies
    )
    app.include_router(audit.router, prefix="/ops/api", dependencies=auth.protected_dependencies)
    app.include_router(
        game_economy.router, prefix="/ops/api", dependencies=auth.protected_dependencies
    )
    app.include_router(niuniu.router, prefix="/ops/api", dependencies=auth.protected_dependencies)
    app.include_router(quotes.router, prefix="/ops/api", dependencies=auth.protected_dependencies)
    app.include_router(
        sensitive_filter.router, prefix="/ops/api", dependencies=auth.protected_dependencies
    )
    app.include_router(
        awakening.router, prefix="/ops/api", dependencies=auth.protected_dependencies
    )
    app.include_router(
        llm_runtime.router, prefix="/ops/api", dependencies=auth.protected_dependencies
    )
    app.include_router(
        llm_usage.router, prefix="/ops/api", dependencies=auth.protected_dependencies
    )
    app.include_router(
        llm_effort.router, prefix="/ops/api", dependencies=auth.protected_dependencies
    )
    app.include_router(
        epochs.router, prefix="/ops/api", dependencies=auth.protected_dependencies
    )
    app.include_router(
        scheduled_messages.router, prefix="/ops/api", dependencies=auth.protected_dependencies
    )
    app.include_router(skills.router, prefix="/ops/api", dependencies=auth.protected_dependencies)
    app.include_router(
        stickers.router, prefix="/ops/api", dependencies=auth.protected_dependencies
    )
    app.include_router(
        member_profiles.router, prefix="/ops/api", dependencies=auth.protected_dependencies
    )
    app.include_router(
        auto_dream.router, prefix="/ops/api", dependencies=auth.protected_dependencies
    )

    app.include_router(
        llm_configuration.router, prefix="/ops/api", dependencies=auth.protected_dependencies
    )

    _register_root_redirect(app)

    if _DIST.exists():
        app.mount(_OPS_PREFIX, StaticFiles(directory=_DIST, html=True), name="static")

    return app
