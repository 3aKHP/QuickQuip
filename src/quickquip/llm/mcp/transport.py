"""MCP transport layer: subprocess (stdio/docker), Streamable HTTP, and SSE.

Provides the abstract ``Transport`` base plus three concrete transports.
Each transport is a bidirectional JSON-RPC message pipe that pushes
incoming envelopes into an ``asyncio.Queue`` inbox.

httpx is imported lazily via :func:`_require_httpx` at ``start()`` time
(not module import time) so that environments with deferred package
installation (e.g. Windows embedded Python) can make httpx available
between module import and first use.
"""
from __future__ import annotations

import asyncio
from asyncio.subprocess import Process
import json
import logging
import os
import tempfile
from abc import ABC, abstractmethod
from typing import Any, AsyncIterator
from urllib.parse import urljoin

try:
    import httpx
except ModuleNotFoundError:
    httpx = None  # type: ignore[assignment]

from quickquip.common.http_client import (
    DEFAULT_ACCEPT_ENCODING,
    ResponseTooLargeError,
    SafeHttpError,
    UnsafeUrlError,
    async_resolve_non_metadata_ips,
    get_egress_proxy_url,
    host_matches_no_proxy,
    is_cloud_metadata_hostname,
    is_cloud_metadata_ip,
    is_same_origin,
    read_bounded_httpx_response_async,
    validate_http_url,
)
from quickquip.llm.config import MCPServerConfig
from quickquip.llm.mcp.types import (
    MCPError,
    MCPStaleSessionError,
    MCP_FAILURE_AUTH,
    MCP_FAILURE_CONFIG,
    MCP_FAILURE_TIMEOUT,
    MCP_FAILURE_TRANSPORT,
    _sanitize_error_message,
)
from quickquip.llm.sanitize import sanitize_error_message

logger = logging.getLogger(__name__)

_MAX_INBOX_SIZE = 256
_MAX_STDIO_CONTENT_LENGTH = 10 * 1024 * 1024
_MAX_STDIO_BUFFER_BYTES = 16 * 1024 * 1024
_MAX_STDIO_STDERR_LINE_BYTES = 16 * 1024
_MAX_SSE_EVENT_BYTES = 10 * 1024 * 1024
_MAX_HTTP_RESPONSE_BYTES = 16 * 1024 * 1024

_BASE_ENV_ALLOWLIST = frozenset({
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TZ",
    "TMPDIR",
    "TEMP",
    "TMP",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "NODE_EXTRA_CA_CERTS",
    "XDG_CACHE_HOME",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "SYSTEMROOT",
    "COMSPEC",
    "PATHEXT",
    "WINDIR",
    "USERPROFILE",
    "APPDATA",
    "LOCALAPPDATA",
    "HOMEDRIVE",
    "HOMEPATH",
    "PROGRAMDATA",
    "PYTHONUTF8",
})

_DOCKER_ENV_ALLOWLIST = _BASE_ENV_ALLOWLIST | frozenset({
    "DOCKER_HOST",
    "DOCKER_TLS_VERIFY",
    "DOCKER_CERT_PATH",
    "DOCKER_CONFIG",
    "DOCKER_CONTEXT",
    "DOCKER_API_VERSION",
})


def _filtered_host_env(allowlist: frozenset[str]) -> dict[str, str]:
    return {key: os.environ[key] for key in allowlist if key in os.environ}


def build_docker_host_env() -> dict[str, str]:
    """Return the minimal host environment allowlist for Docker CLI subprocesses."""
    return _filtered_host_env(_DOCKER_ENV_ALLOWLIST)


def _require_httpx():
    """Import httpx at call time (``start()``), not module import time.

    Environments with deferred package installation (e.g. Windows embedded
    Python) may make httpx available between module import and first use.
    Once imported, the module-level ``httpx`` is set for subsequent calls.
    """
    global httpx
    if httpx is None:
        try:
            import httpx as _httpx
        except ModuleNotFoundError:
            raise MCPError(
                "HTTP/SSE MCP transport 需要 httpx，请执行 pip install httpx"
            ) from None
        httpx = _httpx
    return httpx


def _validate_docker_env(env: dict[str, str], *, server_id: str = "") -> None:
    """Validate env entries written into a docker ``--env-file``."""
    prefix = f"MCP server {server_id} " if server_id else "MCP "
    for key, value in env.items():
        if not isinstance(key, str) or not isinstance(value, str):
            raise MCPError(
                f"{prefix}docker env 键值必须是字符串",
                failure_kind=MCP_FAILURE_CONFIG,
            )
        if not key:
            raise MCPError(
                f"{prefix}docker env 存在空键名",
                failure_kind=MCP_FAILURE_CONFIG,
            )
        if (
            "=" in key
            or "\r" in key
            or "\n" in key
            or "\x00" in key
            or any(ch.isspace() for ch in key)
        ):
            raise MCPError(
                f"{prefix}docker env 键名包含非法字符",
                failure_kind=MCP_FAILURE_CONFIG,
            )
        if "\r" in value or "\n" in value or "\x00" in value:
            raise MCPError(
                f"{prefix}docker env 变量 {key} 的值包含非法控制字符",
                failure_kind=MCP_FAILURE_CONFIG,
            )


class Transport(ABC):
    """Abstract bidirectional JSON-RPC message pipe.

    Subclasses push incoming envelopes to `self._inbox`. Pushing `None` signals
    end-of-stream (connection closed). The session layer iterates via
    `receive()` and stays agnostic to how bytes move on the wire.
    """

    def __init__(self) -> None:
        self._inbox: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(
            maxsize=_MAX_INBOX_SIZE
        )
        self._closed = False

    @abstractmethod
    async def start(self) -> None: ...

    @abstractmethod
    async def send(self, payload: dict[str, Any]) -> None: ...

    @abstractmethod
    async def aclose(self) -> None: ...

    async def receive(self) -> AsyncIterator[dict[str, Any]]:
        while True:
            message = await self._inbox.get()
            if message is None:
                return
            yield message

    def _push(self, message: dict[str, Any]) -> None:
        if self._closed:
            return
        try:
            self._inbox.put_nowait(message)
        except asyncio.QueueFull:
            raise MCPError(
                f"MCP inbox queue exceeded {_MAX_INBOX_SIZE} pending messages",
                failure_kind=MCP_FAILURE_TRANSPORT,
            ) from None

    async def _push_from_stream(self, message: dict[str, Any]) -> None:
        """Push an envelope from an inline SSE stream without dropping responses."""
        if self._closed:
            return
        try:
            self._inbox.put_nowait(message)
            return
        except asyncio.QueueFull:
            pass
        is_priority = (
            "id" in message or message.get("method") == "notifications/tools/list_changed"
        )
        if not is_priority:
            logger.debug("MCP inbox full; dropping non-essential notification")
            return
        await asyncio.sleep(0)
        if self._closed:
            return
        try:
            self._inbox.put_nowait(message)
            return
        except asyncio.QueueFull:
            pass
        # Evict one non-essential notification to preserve the response.
        buffered: list[dict[str, Any] | None] = []
        evicted = False
        while not self._inbox.empty():
            try:
                item = self._inbox.get_nowait()
            except asyncio.QueueEmpty:
                break
            if (
                not evicted
                and isinstance(item, dict)
                and "id" not in item
                and item.get("method") != "notifications/tools/list_changed"
            ):
                evicted = True
                logger.debug("MCP inbox full; evicted non-essential notification for response")
                continue
            buffered.append(item)
        for item in buffered:
            try:
                self._inbox.put_nowait(item)
            except asyncio.QueueFull:
                break
        try:
            self._inbox.put_nowait(message)
        except asyncio.QueueFull:
            raise MCPError(
                f"MCP inbox queue exceeded {_MAX_INBOX_SIZE} pending messages",
                failure_kind=MCP_FAILURE_TRANSPORT,
            ) from None

    def _close_inbox(self) -> None:
        if not self._closed:
            self._closed = True
            try:
                self._inbox.put_nowait(None)
            except asyncio.QueueFull:
                try:
                    self._inbox.get_nowait()
                except asyncio.QueueEmpty:
                    pass
                try:
                    self._inbox.put_nowait(None)
                except asyncio.QueueFull:
                    pass


class StdioTransport(Transport):
    """stdio / `docker run -i` transport.

    Spawns a subprocess, exchanges newline- or LSP-framed JSON-RPC over
    stdin/stdout, and mirrors stderr into the logger.
    """

    def __init__(self, config: MCPServerConfig):
        super().__init__()
        self.config = config
        self.process: Process | None = None
        self._stdout_buffer = bytearray()
        self._reader_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._env_file_path: str | None = None

    def _write_docker_env_file(self, env: dict[str, str]) -> str:
        _validate_docker_env(env, server_id=self.config.id)
        fd, path = tempfile.mkstemp(prefix="mcp-env-", suffix=".env")
        try:
            if hasattr(os, "fchmod"):
                os.fchmod(fd, 0o600)
            else:
                os.chmod(path, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                for key, value in env.items():
                    f.write(f"{key}={value}\n")
        except BaseException:
            try:
                os.unlink(path)
            except OSError:
                pass
            raise
        return path

    def _cleanup_env_file(self) -> None:
        path = getattr(self, "_env_file_path", None)
        self._env_file_path = None
        if path is not None:
            try:
                os.unlink(path)
            except OSError:
                pass

    def _build_command(
        self, *, env_file: str | None = None
    ) -> tuple[list[str], dict[str, str], str | None, dict[str, str]]:
        """Return (command, process_env, cwd, docker_env).

        docker_env is non-empty only for docker transport — these vars are
        passed via --env-file to keep secrets out of ps output.
        """
        if self.config.transport == "stdio":
            if not self.config.command:
                raise MCPError(f"MCP server {self.config.id} 缺少 command")
            command = [self.config.command, *self.config.args]
            env = {**_filtered_host_env(_BASE_ENV_ALLOWLIST), **self.config.env}
            return command, env, self.config.cwd, {}

        if self.config.transport == "docker":
            if not self.config.image:
                raise MCPError(f"MCP server {self.config.id} 缺少 image")

            command = [
                self.config.docker_command, "run", "-i", "--rm", "--pull", self.config.pull_policy
            ]
            if self.config.network:
                command.extend(["--network", self.config.network])
            if self.config.container_workdir:
                command.extend(["-w", self.config.container_workdir])
            for mount in self.config.mounts:
                command.extend(["-v", mount])
            # env vars are injected via --env-file to avoid leaking secrets into
            # process arguments (visible in ps/proc/cmdline)
            command.extend(self.config.docker_args)
            if env_file is not None:
                command.extend(["--env-file", env_file])
            command.append(self.config.image)
            command.extend(self.config.args)
            env = build_docker_host_env()
            return command, env, self.config.cwd, dict(self.config.env)

        raise MCPError(
            f"MCP server {self.config.id} 使用了未知 stdio transport：{self.config.transport}"
        )

    async def start(self) -> None:
        command, env, cwd, docker_env = self._build_command()
        self._stdout_buffer.clear()
        logger.info(
            "Starting MCP server %s with transport=%s",
            self.config.id,
            self.config.transport,
        )
        self._cleanup_env_file()
        try:
            if docker_env:
                env_file = self._write_docker_env_file(docker_env)
                self._env_file_path = env_file
                command, env, cwd, _ = self._build_command(env_file=env_file)
            self.process = await asyncio.create_subprocess_exec(
                *command,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=cwd,
                env=env,
            )
            self._reader_task = asyncio.create_task(
                self._reader_loop(), name=f"mcp-reader-{self.config.id}"
            )
            self._stderr_task = asyncio.create_task(
                self._stderr_loop(), name=f"mcp-stderr-{self.config.id}"
            )
        except BaseException:
            self._cleanup_env_file()
            raise

    async def send(self, payload: dict[str, Any]) -> None:
        if self.process is None or self.process.stdin is None:
            raise MCPError(f"MCP server {self.config.id} 尚未启动")
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.process.stdin.write(body + b"\n")
        await self.process.stdin.drain()

    async def _reader_loop(self) -> None:
        failed = False
        try:
            while True:
                message = await self._read_message()
                if message is None:
                    break
                self._push(message)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            failed = True
            logger.warning(
                "MCP reader for %s stopped: %s",
                self.config.id,
                _sanitize_error_message(exc),
            )
        finally:
            self._close_inbox()
            if failed and self.process is not None and self.process.returncode is None:
                try:
                    self.process.terminate()
                except OSError:
                    pass

    async def _read_message(self) -> dict[str, Any] | None:
        while True:
            line = await self._read_line()
            if not line:
                return None
            if not line.strip():
                continue
            if self._is_content_length_header(line):
                return await self._read_header_message(line)
            return self._decode_message(line)

    def _is_content_length_header(self, line: bytes) -> bool:
        return line.decode("ascii", errors="replace").lower().startswith("content-length:")

    async def _read_header_message(self, first_header_line: bytes) -> dict[str, Any]:
        content_length = self._parse_content_length(first_header_line)
        while True:
            line = await self._read_line()
            if not line:
                raise MCPError("MCP 消息头被提前截断")
            if line in {b"\r\n", b"\n"}:
                break
            if self._is_content_length_header(line):
                content_length = self._parse_content_length(line)

        body = await self._read_exactly(content_length)
        return self._decode_message(body)

    def _parse_content_length(self, line: bytes) -> int:
        header = line.decode("ascii", errors="replace").strip()
        try:
            content_length = int(header.split(":", 1)[1].strip())
        except (IndexError, ValueError) as exc:
            raise MCPError("读取到无效的 Content-Length") from exc
        if content_length <= 0 or content_length > _MAX_STDIO_CONTENT_LENGTH:
            raise MCPError("读取到无效或超限的 Content-Length")
        return content_length

    def _decode_message(self, body: bytes) -> dict[str, Any]:
        payload = json.loads(body.decode("utf-8").strip())
        if not isinstance(payload, dict):
            raise MCPError("MCP 响应不是对象")
        return payload

    async def _read_line(self) -> bytes:
        assert self.process is not None and self.process.stdout is not None
        while True:
            newline_index = self._stdout_buffer.find(b"\n")
            if newline_index >= 0:
                end = newline_index + 1
                data = bytes(self._stdout_buffer[:end])
                del self._stdout_buffer[:end]
                return data

            chunk = await self.process.stdout.read(4096)
            if not chunk:
                if not self._stdout_buffer:
                    return b""
                data = bytes(self._stdout_buffer)
                self._stdout_buffer.clear()
                return data
            if len(self._stdout_buffer) + len(chunk) > _MAX_STDIO_BUFFER_BYTES:
                self._stdout_buffer.clear()
                raise MCPError(
                    f"MCP stdout 缓冲区超过 {_MAX_STDIO_BUFFER_BYTES} 字节上限",
                    failure_kind=MCP_FAILURE_TRANSPORT,
                )
            self._stdout_buffer.extend(chunk)

    async def _read_exactly(self, count: int) -> bytes:
        assert self.process is not None and self.process.stdout is not None
        if count > _MAX_STDIO_BUFFER_BYTES:
            self._stdout_buffer.clear()
            raise MCPError(
                f"MCP stdout 读取长度超过 {_MAX_STDIO_BUFFER_BYTES} 字节上限",
                failure_kind=MCP_FAILURE_TRANSPORT,
            )
        while len(self._stdout_buffer) < count:
            chunk = await self.process.stdout.read(count - len(self._stdout_buffer))
            if not chunk:
                partial = bytes(self._stdout_buffer)
                self._stdout_buffer.clear()
                raise asyncio.IncompleteReadError(partial=partial, expected=count)
            self._stdout_buffer.extend(chunk)

        data = bytes(self._stdout_buffer[:count])
        del self._stdout_buffer[:count]
        return data

    def _emit_stderr_line(self, raw_line: bytes, *, truncated: bool = False) -> None:
        text = raw_line.decode("utf-8", errors="replace").strip()
        if not text:
            return
        suffix = " [truncated]" if truncated else ""
        logger.info(
            "MCP stderr [%s] %s%s",
            self.config.id,
            sanitize_error_message(text, limit=500),
            suffix,
        )

    async def _stderr_loop(self) -> None:
        assert self.process is not None and self.process.stderr is not None
        pending = bytearray()
        discarding_long_line = False
        try:
            while True:
                chunk = await self.process.stderr.read(4096)
                if not chunk:
                    if pending:
                        self._emit_stderr_line(bytes(pending))
                        pending.clear()
                    break
                start = 0
                while start < len(chunk):
                    if discarding_long_line:
                        nl = chunk.find(b"\n", start)
                        if nl < 0:
                            break
                        discarding_long_line = False
                        start = nl + 1
                        continue
                    nl = chunk.find(b"\n", start)
                    if nl >= 0:
                        segment = chunk[start:nl]
                        if pending:
                            cap = max(0, _MAX_STDIO_STDERR_LINE_BYTES - len(pending))
                            pending.extend(segment[:cap])
                            self._emit_stderr_line(bytes(pending))
                            pending.clear()
                        else:
                            self._emit_stderr_line(segment)
                        start = nl + 1
                        continue
                    tail = chunk[start:]
                    remaining = _MAX_STDIO_STDERR_LINE_BYTES - len(pending)
                    if len(tail) > remaining:
                        if remaining > 0:
                            pending.extend(tail[:remaining])
                        self._emit_stderr_line(bytes(pending), truncated=True)
                        pending.clear()
                        discarding_long_line = True
                    else:
                        pending.extend(tail)
                    break
        except asyncio.CancelledError:
            raise

    async def aclose(self) -> None:
        try:
            tasks = [task for task in (self._reader_task, self._stderr_task) if task is not None]
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            self._close_inbox()
            process = self.process
            try:
                if process is not None:
                    if process.stdin is not None:
                        process.stdin.close()
                    if process.returncode is None:
                        try:
                            process.terminate()
                        except (ProcessLookupError, OSError):
                            pass
                        else:
                            try:
                                await asyncio.wait_for(process.wait(), timeout=1.5)
                            except asyncio.TimeoutError:
                                try:
                                    process.kill()
                                except (ProcessLookupError, OSError):
                                    pass
                                else:
                                    try:
                                        await asyncio.wait_for(process.wait(), timeout=1.0)
                                    except asyncio.TimeoutError:
                                        pass
                                    except asyncio.CancelledError:
                                        if process.returncode is None:
                                            try:
                                                process.kill()
                                            except (ProcessLookupError, OSError):
                                                pass
                                        raise
                            except asyncio.CancelledError:
                                if process.returncode is None:
                                    try:
                                        process.kill()
                                    except (ProcessLookupError, OSError):
                                        pass
                                raise
            finally:
                self._cleanup_env_file()
                self.process = None
                self._stdout_buffer.clear()
                self._reader_task = None
                self._stderr_task = None


async def _validate_mcp_http_url(server_id: str, url: str) -> str:
    try:
        normalized = validate_http_url(url)
        if is_cloud_metadata_hostname(normalized.host):
            raise UnsafeUrlError("target host is a cloud metadata hostname")
        if is_cloud_metadata_ip(normalized.host):
            raise UnsafeUrlError("target host targets cloud metadata IP address")
        egress_proxy = get_egress_proxy_url()
        use_egress_proxy = (
            egress_proxy is not None
            and not host_matches_no_proxy(normalized.host, normalized.effective_port)
        )
        if not use_egress_proxy:
            await async_resolve_non_metadata_ips(normalized.host, normalized.effective_port)
    except UnsafeUrlError as exc:
        raise MCPError(
            f"MCP server {server_id} URL 不受支持：{_sanitize_error_message(exc)}",
            failure_kind=MCP_FAILURE_CONFIG,
        ) from exc
    return normalized.url


def build_mcp_http_client_kwargs(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    timeout: Any = None,
    follow_redirects: bool = False,
) -> dict[str, Any]:
    """Build ``httpx.AsyncClient`` kwargs aligned with explicit egress proxy & ``NO_PROXY``."""
    client_kwargs: dict[str, Any] = {
        "headers": headers,
        "timeout": timeout,
        "follow_redirects": follow_redirects,
    }
    egress_proxy = get_egress_proxy_url()
    if egress_proxy is not None:
        normalized = validate_http_url(url)
        client_kwargs["trust_env"] = False
        if not host_matches_no_proxy(normalized.host, normalized.effective_port):
            client_kwargs["proxy"] = egress_proxy
    return client_kwargs


async def _read_bounded_httpx_response(
    response: Any,
    *,
    server_id: str,
    max_bytes: int = _MAX_HTTP_RESPONSE_BYTES,
) -> bytes:
    try:
        return await read_bounded_httpx_response_async(response, max_bytes=max_bytes)
    except ResponseTooLargeError as exc:
        raise MCPError(
            f"MCP server {server_id} 响应超过 {max_bytes} 字节上限",
            failure_kind=MCP_FAILURE_TRANSPORT,
        ) from exc
    except SafeHttpError as exc:
        raise MCPError(
            f"MCP server {server_id} 响应解码失败：{_sanitize_error_message(exc)}",
            failure_kind=MCP_FAILURE_TRANSPORT,
        ) from exc


class StreamableHttpTransport(Transport):
    """MCP Streamable HTTP: single POST endpoint; responses are JSON or inline SSE."""

    def __init__(self, config: MCPServerConfig):
        super().__init__()
        self.config = config
        self._client: "httpx.AsyncClient | None" = None
        self._session_id: str | None = None

    async def start(self) -> None:
        _require_httpx()
        if not self.config.url:
            raise MCPError(f"MCP server {self.config.id} 缺少 url")
        await _validate_mcp_http_url(self.config.id, self.config.url)
        self._client = httpx.AsyncClient(
            **build_mcp_http_client_kwargs(
                self.config.url,
                headers=self.config.headers,
                timeout=self.config.timeout_seconds,
                follow_redirects=False,
            )
        )

    async def send(self, payload: dict[str, Any]) -> None:
        if self._client is None or self._closed:
            raise MCPError(f"MCP server {self.config.id} 尚未启动或已关闭")

        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "Accept-Encoding": DEFAULT_ACCEPT_ENCODING,
        }
        if self._session_id:
            headers["mcp-session-id"] = self._session_id

        try:
            async with self._client.stream(
                "POST",
                self.config.url,
                content=json.dumps(payload, ensure_ascii=False).encode(),
                headers=headers,
            ) as response:
                status = response.status_code
                if 300 <= status < 400:
                    raise MCPError(
                        f"MCP server {self.config.id} 不允许 HTTP 重定向（{status}）",
                        failure_kind=MCP_FAILURE_TRANSPORT,
                        http_status=status,
                    )
                if status >= 400:
                    if status == 404 and self._session_id:
                        self._session_id = None
                        raise MCPStaleSessionError(
                            f"MCP server {self.config.id} session expired"
                        )
                    raise MCPError(
                        f"MCP server {self.config.id} HTTP {status}",
                        failure_kind=(
                            MCP_FAILURE_AUTH if status in (401, 403) else MCP_FAILURE_TRANSPORT
                        ),
                        http_status=status,
                    )

                returned_session = response.headers.get("mcp-session-id")
                if returned_session:
                    self._session_id = returned_session

                is_notification = "id" not in payload
                if is_notification or status == 204:
                    return

                content_type = response.headers.get("content-type", "")
                raw_body = await _read_bounded_httpx_response(
                    response, server_id=self.config.id
                )
        except httpx.RequestError as exc:
            kind = (
                MCP_FAILURE_TIMEOUT
                if isinstance(exc, httpx.TimeoutException)
                else MCP_FAILURE_TRANSPORT
            )
            raise MCPError(
                f"MCP server {self.config.id} 请求失败：{_sanitize_error_message(exc)}",
                failure_kind=kind,
            ) from exc

        if not raw_body:
            return
        if "text/event-stream" in content_type:
            for envelope in _parse_sse_block(raw_body.decode("utf-8", errors="replace")):
                await self._push_from_stream(envelope)
        else:
            try:
                envelope = json.loads(raw_body.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                raise MCPError(f"MCP server {self.config.id} 返回了非 JSON 响应") from exc
            if isinstance(envelope, dict):
                self._push(envelope)

    async def aclose(self) -> None:
        self._close_inbox()
        if self._client is not None:
            await self._client.aclose()
            self._client = None


class SseTransport(Transport):
    """Classic MCP HTTP+SSE: GET `url` opens the inbound SSE stream; the server
    emits an `endpoint` event whose data is the POST URL used for outbound
    requests. Response envelopes arrive as `message` events on the SSE stream.
    """

    def __init__(self, config: MCPServerConfig):
        super().__init__()
        self.config = config
        self._client: "httpx.AsyncClient | None" = None
        self._sse_task: asyncio.Task[None] | None = None
        self._post_url: str | None = None
        self._endpoint_locked = False
        self._endpoint_ready = asyncio.Event()
        self._endpoint_error: Exception | None = None

    async def start(self) -> None:
        _require_httpx()
        if not self.config.url:
            raise MCPError(f"MCP server {self.config.id} 缺少 url")
        await _validate_mcp_http_url(self.config.id, self.config.url)

        self._client = httpx.AsyncClient(
            **build_mcp_http_client_kwargs(
                self.config.url,
                headers=self.config.headers,
                timeout=httpx.Timeout(self.config.timeout_seconds, read=None),
                follow_redirects=False,
            )
        )
        self._sse_task = asyncio.create_task(self._sse_loop(), name=f"mcp-sse-{self.config.id}")
        ready_task = asyncio.create_task(self._endpoint_ready.wait())

        try:
            done, pending = await asyncio.wait(
                {ready_task, self._sse_task},
                timeout=self.config.timeout_seconds,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                if task is ready_task:
                    task.cancel()
            if not done:
                raise MCPError(
                    f"MCP server {self.config.id} 等待 endpoint 事件超时",
                    failure_kind=MCP_FAILURE_TIMEOUT,
                )
            if self._endpoint_error is not None:
                err = self._endpoint_error
                if isinstance(err, MCPError):
                    raise err
                raise MCPError(
                    f"MCP server {self.config.id} SSE 连接失败："
                    f"{_sanitize_error_message(err)}",
                    failure_kind=MCP_FAILURE_TRANSPORT,
                ) from err
            if not self._endpoint_ready.is_set() or self._post_url is None:
                raise MCPError(
                    f"MCP server {self.config.id} SSE 流在返回 endpoint 前已结束",
                    failure_kind=MCP_FAILURE_TRANSPORT,
                )
        except BaseException:
            try:
                if not ready_task.done():
                    ready_task.cancel()
                await asyncio.gather(ready_task, return_exceptions=True)
            finally:
                await self.aclose()
            raise
        else:
            await asyncio.gather(ready_task, return_exceptions=True)

    async def send(self, payload: dict[str, Any]) -> None:
        if self._client is None or self._post_url is None or self._closed:
            raise MCPError(f"MCP server {self.config.id} 尚未启动或已关闭")

        headers = {
            "Content-Type": "application/json",
            "Accept-Encoding": DEFAULT_ACCEPT_ENCODING,
        }
        try:
            response = await self._client.post(
                self._post_url,
                content=json.dumps(payload, ensure_ascii=False).encode(),
                headers=headers,
            )
            if 300 <= response.status_code < 400:
                raise MCPError(
                    f"MCP server {self.config.id} 不允许 HTTP 重定向（{response.status_code}）",
                    failure_kind=MCP_FAILURE_TRANSPORT,
                    http_status=response.status_code,
                )
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            raise MCPError(
                f"MCP server {self.config.id} HTTP {status}",
                failure_kind=MCP_FAILURE_AUTH if status in (401, 403) else MCP_FAILURE_TRANSPORT,
                http_status=status,
            ) from exc
        except httpx.RequestError as exc:
            kind = (
                MCP_FAILURE_TIMEOUT
                if isinstance(exc, httpx.TimeoutException)
                else MCP_FAILURE_TRANSPORT
            )
            raise MCPError(
                f"MCP server {self.config.id} 请求失败：{_sanitize_error_message(exc)}",
                failure_kind=kind,
            ) from exc
        # Classic SSE transport: POST typically returns 202 Accepted with no body;
        # the JSON-RPC response arrives on the SSE stream. Nothing to push here.

    async def _sse_loop(self) -> None:
        assert self._client is not None
        headers = {
            "Accept": "text/event-stream",
            "Accept-Encoding": DEFAULT_ACCEPT_ENCODING,
        }
        try:
            async with self._client.stream("GET", self.config.url, headers=headers) as response:
                status = response.status_code
                if 300 <= status < 400:
                    self._endpoint_error = MCPError(
                        f"MCP server {self.config.id} SSE 不允许 HTTP 重定向（{status}）",
                        failure_kind=MCP_FAILURE_TRANSPORT,
                        http_status=status,
                    )
                    self._endpoint_ready.set()
                    return
                if status >= 400:
                    self._endpoint_error = MCPError(
                        f"MCP server {self.config.id} HTTP {status}",
                        failure_kind=(
                            MCP_FAILURE_AUTH if status in (401, 403) else MCP_FAILURE_TRANSPORT
                        ),
                        http_status=status,
                    )
                    self._endpoint_ready.set()
                    return

                async for event_name, data in _iter_sse_events(response.aiter_lines()):
                    if event_name == "endpoint":
                        self._set_endpoint(data)
                    elif event_name in ("message", ""):
                        # "" = data-only events (event field absent defaults to "message")
                        self._dispatch_message(data)
                    # ignore other events (ping, keepalive, ...)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "MCP SSE stream for %s stopped: %s",
                self.config.id,
                _sanitize_error_message(exc),
            )
            if not self._endpoint_ready.is_set():
                self._endpoint_error = exc
                self._endpoint_ready.set()
        finally:
            self._close_inbox()

    def _set_endpoint(self, data: str) -> None:
        if self._endpoint_locked:
            logger.warning("MCP SSE [%s] 忽略重复的 endpoint 事件", self.config.id)
            return
        endpoint = data.strip()
        if not endpoint:
            return
        candidate = endpoint if endpoint.startswith(("http://", "https://")) else urljoin(
            self.config.url, endpoint
        )
        if not is_same_origin(self.config.url, candidate):
            self._endpoint_error = MCPError(
                f"MCP server {self.config.id} SSE endpoint 非同源，已拒绝",
                failure_kind=MCP_FAILURE_TRANSPORT,
            )
            self._endpoint_ready.set()
            return
        self._post_url = candidate
        self._endpoint_locked = True
        self._endpoint_ready.set()

    def _dispatch_message(self, data: str) -> None:
        text = data.strip()
        if not text:
            return
        try:
            envelope = json.loads(text)
        except json.JSONDecodeError:
            logger.warning("MCP SSE [%s] 丢弃无法解析的 data 行", self.config.id)
            return
        if isinstance(envelope, dict):
            self._push(envelope)

    async def _cancel_sse_task(self) -> None:
        current = asyncio.current_task()
        cancelling_before = current.cancelling() if current is not None else 0
        if self._sse_task is not None:
            self._sse_task.cancel()
            try:
                await self._sse_task
            except asyncio.CancelledError:
                if current is not None and current.cancelling() > cancelling_before:
                    raise
            except Exception:
                pass
            finally:
                self._sse_task = None

    async def _close_client(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def aclose(self) -> None:
        try:
            await self._cancel_sse_task()
        finally:
            self._close_inbox()
            await self._close_client()


def _parse_sse_block(body: str) -> list[dict[str, Any]]:
    """Parse a single SSE response body (as delivered inline via POST) and
    return every JSON-decodable `data:` payload."""
    envelopes: list[dict[str, Any]] = []
    for raw_event in body.replace("\r\n", "\n").split("\n\n"):
        data_lines = [
            line[len("data:"):].lstrip()
            for line in raw_event.splitlines()
            if line.startswith("data:")
        ]
        if not data_lines:
            continue
        data = "\n".join(data_lines)
        try:
            envelope = json.loads(data)
        except json.JSONDecodeError:
            continue
        if isinstance(envelope, dict):
            envelopes.append(envelope)
    return envelopes


async def _iter_sse_events(
    lines: AsyncIterator[str],
    *,
    max_event_bytes: int = _MAX_SSE_EVENT_BYTES,
) -> AsyncIterator[tuple[str, str]]:
    """Parse a server-sent events stream into (event_name, data) tuples."""
    event_name = ""
    data_lines: list[str] = []
    event_bytes = 0
    async for raw in lines:
        raw_bytes = len(raw.encode("utf-8", errors="replace"))
        if raw_bytes > max_event_bytes:
            raise MCPError(
                f"SSE line exceeded {max_event_bytes} bytes limit",
                failure_kind=MCP_FAILURE_TRANSPORT,
            )
        line = raw.rstrip("\r")
        if line == "":
            if data_lines:
                yield event_name, "\n".join(data_lines)
            event_name = ""
            data_lines = []
            event_bytes = 0
            continue
        if line.startswith(":"):
            continue  # comment / keepalive
        if ":" in line:
            field, _, value = line.partition(":")
            if value.startswith(" "):
                value = value[1:]
        else:
            field, value = line, ""
        if field == "event":
            event_name = value
        elif field == "data":
            event_bytes += len(value.encode("utf-8", errors="replace"))
            if event_bytes > max_event_bytes:
                raise MCPError(
                    f"SSE event exceeded {max_event_bytes} bytes limit",
                    failure_kind=MCP_FAILURE_TRANSPORT,
                )
            data_lines.append(value)
