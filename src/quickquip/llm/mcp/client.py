"""MCP client and multi-server manager.

``MCPClient`` is a thin protocol surface (initialize / tools/list / tools/call)
over a single ``JsonRpcSession``. ``MCPClientManager`` owns the collection of
clients, builds tool bindings, writes the shared status file for web-admin,
and dispatches tool execution by alias.
"""
from __future__ import annotations

import asyncio
from itertools import count
import json
import logging
from typing import Any

from quickquip.llm.config import MCPConfig, MCPServerConfig
from quickquip.common.sanitize import MAX_SAFE_ERROR_LENGTH, sanitize_error_message
from quickquip.llm.tools import LLMToolOutput, ToolExecutionContext
from quickquip.llm.mcp.jsonrpc import JsonRpcSession
from quickquip.llm.mcp.modern_session import ModernHttpSession
from quickquip.llm.mcp.transport import (
    SseTransport,
    StdioTransport,
    StreamableHttpTransport,
    Transport,
    build_docker_host_env,
)
from quickquip.llm.mcp.types import (
    MCPError,
    MCPLegacyFallbackSignal,
    MCPStaleSessionError,
    MCPToolBinding,
    MCPServerStatus,
    MCPToolCallResult,
    MCPConnectionInfo,
    MCP_FAILURE_AUTH,
    MCP_FAILURE_CONFIG,
    MCP_FAILURE_MODERN_NEGOTIATION,
    MCP_FAILURE_TIMEOUT,
    MCP_FAILURE_TRANSPORT,
    _build_tool_alias,
    _detect_alias_conflicts,
    _legacy_tool_alias,
    _sanitize_error_message,
    _sanitize_server_text,
    _sanitize_url,
    deliver_mcp_tool_result,
    _format_tool_result,
    _normalize_tool_filter,
    _schema_from_tool,
    server_allows_tool,
    tool_selectors,
)

logger = logging.getLogger(__name__)

_BINDING_GENERATIONS = count(1)

_MODERN_SERVER_INFO_KEY = "io.modelcontextprotocol/serverInfo"

DEFAULT_DOCKER_PULL_TIMEOUT_SECONDS = 120.0
_DOCKER_PULL_TERMINATE_GRACE_SECONDS = 5.0
_MAX_DOCKER_PULL_OUTPUT_BYTES = 64 * 1024
_MAX_TOOLS_LIST_PAGES = 64
_MAX_DISCOVERED_TOOLS = 2000


def _normalize_tool_name(raw: object) -> str:
    return raw.strip() if isinstance(raw, str) else ""


async def _drain_stream_bounded(stream: asyncio.StreamReader | None, max_bytes: int) -> bytes:
    """Drain an asyncio stream completely while retaining at most ``max_bytes``."""
    if stream is None:
        return b""
    buf = bytearray()
    while True:
        chunk = await stream.read(4096)
        if not chunk:
            break
        remaining = max_bytes - len(buf)
        if remaining > 0:
            buf.extend(chunk[:remaining])
    return bytes(buf)


async def _terminate_subprocess(
    proc: asyncio.subprocess.Process,
    *,
    grace_seconds: float = _DOCKER_PULL_TERMINATE_GRACE_SECONDS,
) -> None:
    """Terminate a subprocess gracefully, escalating to kill after ``grace_seconds``."""
    if proc.returncode is not None:
        return
    try:
        proc.terminate()
    except (ProcessLookupError, OSError):
        return
    try:
        await asyncio.wait_for(proc.wait(), timeout=grace_seconds)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except (ProcessLookupError, OSError):
            return
        try:
            await proc.wait()
        except (ProcessLookupError, OSError):
            pass
    except asyncio.CancelledError:
        try:
            proc.kill()
        except (ProcessLookupError, OSError):
            pass
        else:
            try:
                await proc.wait()
            except (ProcessLookupError, OSError):
                pass
        raise


def _extract_modern_server_info(result: dict[str, Any]) -> dict[str, Any]:
    """Read the final 2026-07-28 identity stamp, with draft compatibility."""
    meta = result.get("_meta")
    if isinstance(meta, dict):
        server_info = meta.get(_MODERN_SERVER_INFO_KEY)
        if isinstance(server_info, dict):
            return server_info
    draft_server_info = result.get("serverInfo")
    return draft_server_info if isinstance(draft_server_info, dict) else {}


def _build_transport(config: MCPServerConfig) -> Transport:
    transport = config.transport
    if transport in ("stdio", "docker"):
        return StdioTransport(config)
    if transport == "http":
        return StreamableHttpTransport(config)
    if transport == "sse":
        return SseTransport(config)
    raise MCPError(f"MCP server {config.id} 使用了未知 transport：{transport}")


class MCPClient:
    """MCP protocol surface (initialize / tools). Transport-agnostic."""

    _MAX_STALE_RECONNECTS = 2

    def __init__(self, config: MCPServerConfig):
        self.config = config
        self._transport = _build_transport(config)
        self._session = JsonRpcSession(
            self._transport,
            server_id=config.id,
            timeout_seconds=config.timeout_seconds,
        )
        self._modern_session: ModernHttpSession | None = None
        self.server_info: dict[str, Any] = {}
        self._connection_info = MCPConnectionInfo(
            server_id=config.id,
            negotiation=config.negotiation,
            era="unknown",
            configured_protocol_version=config.protocol_version,
        )

    @property
    def _is_modern(self) -> bool:
        return self._modern_session is not None

    @property
    def era(self) -> str:
        """Resolved protocol era: 'legacy', 'modern', or 'unknown'."""
        return self._connection_info.era

    @property
    def negotiated_protocol_version(self) -> str:
        """The protocol version actually agreed upon (empty before negotiation)."""
        return self._connection_info.negotiated_protocol_version

    def _pick_modern_version(self) -> str:
        versions = self.config.supported_protocol_versions
        return versions[0] if versions else "2026-07-28"

    async def start(self) -> None:
        negotiation = self.config.negotiation
        if negotiation == "legacy":
            await self._session.start()
            await self._initialize()
            self._connection_info.era = "legacy"
        elif negotiation == "modern":
            await self._start_modern()
        elif negotiation == "auto":
            await self._start_auto()
        else:
            raise MCPError(
                f"MCP server {self.config.id} 未知 negotiation 模式：{negotiation!r}",
                failure_kind=MCP_FAILURE_CONFIG,
            )

    async def _start_modern(self) -> None:
        self._modern_session = ModernHttpSession(self.config)
        await self._modern_session.start()
        try:
            result = await self._modern_session.discover(
                protocol_version=self._pick_modern_version(),
                supported_versions=self.config.supported_protocol_versions,
            )
        except MCPLegacyFallbackSignal:
            await self._modern_session.aclose()
            self._modern_session = None
            raise MCPError(
                f"MCP server {self.config.id} modern 协商失败：探测判定为 legacy"
                f"（modern 模式不回退）",
                failure_kind=MCP_FAILURE_CONFIG,
            )
        self._on_modern_connected(result)

    async def _start_auto(self) -> None:
        """Auto negotiation: probe modern, fall back to legacy on legacy signal."""
        self._modern_session = ModernHttpSession(self.config)
        await self._modern_session.start()
        try:
            result = await self._modern_session.discover(
                protocol_version=self._pick_modern_version(),
                supported_versions=self.config.supported_protocol_versions,
            )
        except MCPLegacyFallbackSignal:
            await self._modern_session.aclose()
            self._modern_session = None
        except Exception:
            await self._modern_session.aclose()
            self._modern_session = None
            raise
        else:
            self._on_modern_connected(result)
            return
        # Legacy fallback
        await self._session.start()
        await self._initialize()
        self._connection_info.era = "legacy"

    def _on_modern_connected(self, discover_result: dict[str, Any]) -> None:
        self._connection_info.era = "modern"
        self.server_info = _extract_modern_server_info(discover_result)
        self._connection_info.server_info = self.server_info or None
        caps = discover_result.get("capabilities", {})
        if isinstance(caps, dict):
            self._connection_info.capabilities = caps
        assert self._modern_session is not None
        self._connection_info.negotiated_protocol_version = self._modern_session.protocol_version

    async def _initialize(self) -> None:
        result = await self._session.request(
            "initialize",
            {
                "protocolVersion": self.config.protocol_version,
                "capabilities": {},
                "clientInfo": {"name": "QuickQuip", "version": "1.0"},
            },
        )
        self.server_info = result.get("serverInfo", {}) if isinstance(result, dict) else {}
        if isinstance(result, dict):
            self._connection_info.capabilities = result.get("capabilities", {})
            self._connection_info.server_info = self.server_info or None
            negotiated = str(result.get("protocolVersion", "")).strip()
            if negotiated:
                self._connection_info.negotiated_protocol_version = negotiated
        self._connection_info.session_id = getattr(self._transport, "_session_id", None)
        await self._session.notify("notifications/initialized", {})

    async def _reconnect(self) -> None:
        """Re-establish a stale legacy connection: re-initialize for a new session."""
        self._connection_info.generation += 1
        await self._initialize()

    async def list_tools(self) -> list[dict[str, Any]]:
        if self._is_modern:
            assert self._modern_session is not None
            return await self._list_tools_paginated(self._modern_session.request)
        for attempt in range(self._MAX_STALE_RECONNECTS + 1):
            try:
                return await self._list_tools_paginated(self._session.request)
            except MCPStaleSessionError:
                if attempt >= self._MAX_STALE_RECONNECTS:
                    raise
                logger.info("MCP server %s session expired, reconnecting", self.config.id)
                await self._reconnect()
        # unreachable, but satisfies type checker
        return []

    @staticmethod
    async def _list_tools_paginated(
        requester,
    ) -> list[dict[str, Any]]:
        """Paginated tools/list using a session-agnostic request callable."""
        tools: list[dict[str, Any]] = []
        cursor: str | None = None
        seen_cursors: set[str] = set()
        pages = 0
        while True:
            pages += 1
            if pages > _MAX_TOOLS_LIST_PAGES:
                raise MCPError(
                    f"MCP tools/list 分页超过上限（{_MAX_TOOLS_LIST_PAGES} 页）",
                    failure_kind=MCP_FAILURE_TRANSPORT,
                )
            params: dict[str, Any] = {}
            if cursor:
                params["cursor"] = cursor
            result = await requester("tools/list", params)
            current_tools = result.get("tools", []) if isinstance(result, dict) else []
            if not isinstance(current_tools, list):
                current_tools = []
            page_tools = [item for item in current_tools if isinstance(item, dict)]
            if len(tools) + len(page_tools) > _MAX_DISCOVERED_TOOLS:
                raise MCPError(
                    f"MCP tools/list 工具数量超过上限（{_MAX_DISCOVERED_TOOLS}）",
                    failure_kind=MCP_FAILURE_TRANSPORT,
                )
            tools.extend(page_tools)
            raw_cursor = result.get("nextCursor") if isinstance(result, dict) else None
            next_cursor = raw_cursor.strip() if isinstance(raw_cursor, str) else ""
            if not next_cursor:
                break
            if next_cursor in seen_cursors:
                raise MCPError(
                    "MCP tools/list 返回了循环游标",
                    failure_kind=MCP_FAILURE_TRANSPORT,
                )
            seen_cursors.add(next_cursor)
            cursor = next_cursor
        return tools

    async def call_tool(self, tool_name: str, arguments: dict[str, Any]) -> MCPToolCallResult:
        if self._is_modern:
            return await self._call_tool_modern(tool_name, arguments)
        try:
            result = await self._session.request(
                "tools/call",
                {"name": tool_name, "arguments": arguments},
            )
        except MCPStaleSessionError:
            # Do NOT replay tools/call to avoid duplicate side effects.
            raise MCPError(
                f"MCP server {self.config.id} tools/call 中途 session 过期，未自动重放"
            )
        if not isinstance(result, dict):
            raise MCPError(f"MCP 工具 {tool_name} 返回了不可识别的响应")
        return _format_tool_result(result)

    async def _call_tool_modern(
        self, tool_name: str, arguments: dict[str, Any]
    ) -> MCPToolCallResult:
        assert self._modern_session is not None
        result = await self._modern_session.request(
            "tools/call",
            {"name": tool_name, "arguments": arguments},
        )
        if not isinstance(result, dict):
            raise MCPError(f"MCP 工具 {tool_name} 返回了不可识别的响应")
        return _format_tool_result(result)

    async def aclose(self) -> None:
        try:
            if self._modern_session is not None:
                await self._modern_session.aclose()
        finally:
            self._modern_session = None
            await self._session.aclose()


class MCPClientManager:
    def __init__(self):
        self._clients: dict[str, MCPClient] = {}
        self._bindings: dict[str, MCPToolBinding] = {}
        self._statuses: dict[str, MCPServerStatus] = {}
        self._binding_generations: dict[str, int] = {}
        self._invalidated_servers: set[str] = set()
        self._listed_tools: dict[str, list[dict[str, Any]]] = {}
        self._config: MCPConfig | None = None
        self.surface_status: dict = {}
        self.is_status_owner = lambda: True

    @property
    def needs_refresh(self) -> bool:
        return bool(self._invalidated_servers)

    def invalidate_server_tools(self, server_id: str) -> None:
        self._invalidate_servers((server_id,))

    def invalidate_all_tools(self) -> None:
        self._invalidate_servers(tuple(self._clients))

    def _invalidate_servers(self, server_ids) -> None:
        for server_id in server_ids:
            self._binding_generations[server_id] = next(_BINDING_GENERATIONS)
            self._invalidated_servers.add(server_id)
            if status := self._statuses.get(server_id):
                status.registered_count = status.tool_count = 0
        self.surface_status = {}
        self.write_status_file()

    @property
    def bindings(self) -> dict[str, MCPToolBinding]:
        return {
            alias: binding for alias, binding in self._bindings.items()
            if binding.server_id not in self._invalidated_servers
        }

    def get_binding(self, alias: str) -> MCPToolBinding | None:
        binding = self._bindings.get(alias)
        if binding is None or binding.server_id in self._invalidated_servers:
            return None
        return binding

    def get_statuses(self) -> list[MCPServerStatus]:
        statuses = dict(self._statuses)
        return [statuses[key] for key in sorted(statuses)]

    async def _pull_image(
        self,
        server: MCPServerConfig,
        *,
        timeout: float = DEFAULT_DOCKER_PULL_TIMEOUT_SECONDS,
    ) -> None:
        logger.info("Pulling Docker image for MCP server %s: %s", server.id, server.image)
        proc = await asyncio.create_subprocess_exec(
            server.docker_command, "pull", server.image,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=build_docker_host_env(),
        )
        stdout_task: asyncio.Task[bytes] | None = None
        try:
            stdout_task = asyncio.create_task(
                _drain_stream_bounded(proc.stdout, _MAX_DOCKER_PULL_OUTPUT_BYTES)
            )
            async with asyncio.timeout(timeout):
                stdout_bytes, _ = await asyncio.gather(stdout_task, proc.wait())
        except TimeoutError:
            if stdout_task is not None:
                stdout_task.cancel()
                await asyncio.gather(stdout_task, return_exceptions=True)
            await _terminate_subprocess(proc)
            raise MCPError(
                f"docker pull {server.image} 超时（>{timeout:.0f}s）",
                failure_kind=MCP_FAILURE_TIMEOUT,
            ) from None
        except BaseException:
            if stdout_task is not None:
                stdout_task.cancel()
                await asyncio.gather(stdout_task, return_exceptions=True)
            await _terminate_subprocess(proc)
            raise
        if proc.returncode != 0:
            output = stdout_bytes.decode("utf-8", errors="replace").strip() if stdout_bytes else ""
            raise MCPError(
                f"docker pull {server.image} 失败（exit {proc.returncode}）："
                f"{sanitize_error_message(output)}"
            )
        logger.info("Pulled image %s for MCP server %s", server.image, server.id)

    async def pull_docker_images(
        self,
        config: MCPConfig,
        *,
        timeout: float = DEFAULT_DOCKER_PULL_TIMEOUT_SECONDS,
    ) -> dict[str, Exception]:
        """Pull images for enabled docker MCP servers outside ``_mcp_lock``.

        Returns a mapping of ``server_id -> exception`` for servers whose pull
        failed so ``sync()`` can record per-server errors without blocking other
        servers or holding the MCP lock during network I/O.
        """
        if not config.enabled:
            return {}
        pull_errors: dict[str, Exception] = {}
        attempted: dict[tuple[str, str], Exception | None] = {}
        for server in config.servers:
            if not server.enabled or server.transport != "docker":
                continue
            image_key = (server.docker_command, server.image)
            if image_key in attempted:
                cached_error = attempted[image_key]
                if cached_error is not None:
                    pull_errors[server.id] = cached_error
                continue
            try:
                await self._pull_image(server, timeout=timeout)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                attempted[image_key] = exc
                pull_errors[server.id] = exc
            else:
                attempted[image_key] = None
        return pull_errors

    @staticmethod
    def _is_retryable(exc: Exception) -> bool:
        """Classify whether a startup failure is worth retrying.

        Auth (401/403), config errors, modern negotiation failures, legacy
        fallback signals, and 4xx client errors are not retryable.
        Timeout, transport, and 5xx are retryable (compose cold-boot race).
        """
        if isinstance(exc, (MCPLegacyFallbackSignal,)):
            return False
        if isinstance(exc, MCPError):
            if exc.failure_kind in (
                MCP_FAILURE_AUTH,
                MCP_FAILURE_CONFIG,
                MCP_FAILURE_MODERN_NEGOTIATION,
            ):
                return False
            if exc.http_status and 400 <= exc.http_status < 500:
                return False
        return True

    async def _connect_with_retry(
        self,
        server: MCPServerConfig,
        *,
        attempts: int = 3,
        backoff_seconds: float = 2.0,
    ) -> tuple[MCPClient, list[dict[str, Any]]]:
        """Start MCPClient + list tools, retrying on transient startup failures.

        Covers the common compose cold-boot race where sidecar MCP servers
        take a few seconds longer than bot init to become ready.  Auth,
        config, and 4xx errors are not retried.
        """
        last_exc: Exception | None = None
        for attempt in range(1, attempts + 1):
            client = MCPClient(server)
            client._session.on_tools_changed = self.invalidate_server_tools
            try:
                await client.start()
                tools = await client.list_tools()
                return client, tools
            except asyncio.CancelledError:
                await client.aclose()
                raise
            except Exception as exc:
                last_exc = exc
                await client.aclose()
                if attempt < attempts and self._is_retryable(exc):
                    logger.info(
                        "MCP server %s attempt %d/%d failed (%s); retrying in %.1fs",
                        server.id, attempt, attempts, exc, backoff_seconds,
                    )
                    await asyncio.sleep(backoff_seconds)
                else:
                    break
        assert last_exc is not None
        raise last_exc

    async def sync(
        self,
        config: MCPConfig,
        *,
        force_pull: bool = False,
        force: bool = False,
        pre_pulled: bool = False,
        pull_errors: dict[str, Exception] | None = None,
    ) -> list[MCPToolBinding]:
        if force or force_pull or self._config != config or not self.needs_refresh:
            await self.aclose()
            self._statuses = {}
            self._config = config

        if not config.enabled:
            self.write_status_file()
            return []

        bindings: list[MCPToolBinding] = []
        for server in config.servers:
            if not server.enabled:
                self._statuses[server.id] = MCPServerStatus(
                    id=server.id,
                    transport=server.transport,
                    enabled=False,
                    detail="disabled",
                )
                continue

            status = MCPServerStatus(
                id=server.id,
                transport=server.transport,
                enabled=True,
                negotiation=server.negotiation,
            )
            client: MCPClient | None = None
            try:
                client = self._clients.get(server.id)
                generation = self._binding_generations.get(server.id)
                if client is None:
                    generation = next(_BINDING_GENERATIONS)
                    self._binding_generations[server.id] = generation
                    if force_pull and server.transport == "docker":
                        if pull_errors and server.id in pull_errors:
                            raise pull_errors[server.id]
                        if not pre_pulled:
                            await self._pull_image(server)
                    client, tools = await self._connect_with_retry(server)
                    self._clients[server.id] = client
                elif server.id in self._invalidated_servers:
                    tools = await client.list_tools()
                else:
                    tools = self._listed_tools[server.id]
                if generation == self._binding_generations[server.id]:
                    self._listed_tools[server.id] = tools
                    self._invalidated_servers.discard(server.id)
                    bindings.extend(self._build_bindings(server, tools))
                tool_names = [
                    name for tool in tools if (name := _normalize_tool_name(tool.get("name")))
                ]
                status.discovered_count = len(tool_names)
                present = set().union(*(tool_selectors(server, name) for name in tool_names))
                status.unmatched_exclude_tools = tuple(sorted(
                    _normalize_tool_filter(server.exclude_tools) - present
                ))
                if status.unmatched_exclude_tools:
                    logger.warning("MCP %s unmatched_exclude_tools: %s", server.id,
                                   ", ".join(status.unmatched_exclude_tools))
                status.connected = True
                status.detail = self._describe_server(server, client)
                status.server_identity = self._server_identity(client)
                status.era = client.era
                status.negotiated_protocol_version = _sanitize_server_text(
                    client.negotiated_protocol_version, limit=32
                )
            except Exception as exc:
                status.error = _sanitize_error_message(exc)
                if isinstance(exc, MCPError):
                    status.failure_kind = exc.failure_kind
                logger.warning("Failed to initialize MCP server %s: %s", server.id, status.error)
            self._statuses[server.id] = status

        # Detect alias conflicts (fail-closed: conflicting bindings are excluded)
        conflicts = _detect_alias_conflicts(bindings)
        if conflicts:
            logger.warning(
                "MCP alias 冲突（fail-closed），跳过 %d 个：%s",
                len(conflicts), ", ".join(sorted(conflicts)),
            )
            conflict_server_ids = {
                b.server_id for b in bindings if b.alias in conflicts
            }
            bindings = [b for b in bindings if b.alias not in conflicts]
            for sid in conflict_server_ids:
                if sid in self._statuses:
                    self._statuses[sid].failure_kind = MCP_FAILURE_CONFIG
                    self._statuses[sid].error = (
                        f"alias 冲突：{', '.join(sorted(conflicts))}"
                    )

        self._bindings = {binding.alias: binding for binding in bindings}
        for binding in self.bindings.values():
            self._statuses[binding.server_id].registered_count += 1
        for status in self._statuses.values():
            status.tool_count = status.registered_count
        self.write_status_file()
        return list(self.bindings.values())

    def write_status_file(self) -> None:
        """Write the active manager's status to the Web Admin snapshot."""
        if not self.is_status_owner():
            return
        try:
            from quickquip.common.paths import MCP_STATUS_JSON_PATH

            path = MCP_STATUS_JSON_PATH
            path.parent.mkdir(parents=True, exist_ok=True)
            statuses = []
            for s in self.get_statuses():
                statuses.append({
                    "id": s.id,
                    "transport": s.transport,
                    "enabled": s.enabled,
                    "connected": s.connected,
                    "tool_count": (0 if s.id in self._invalidated_servers else s.tool_count),
                    "discovered_count": s.discovered_count,
                    "registered_count": (0 if s.id in self._invalidated_servers
                                         else s.registered_count),
                    "unmatched_exclude_tools": s.unmatched_exclude_tools,
                    "bindings_pending": s.id in self._invalidated_servers,
                    "error": s.error,
                    "detail": s.detail,
                    "server_identity": s.server_identity,
                    "negotiation": s.negotiation,
                    "era": s.era,
                    "failure_kind": s.failure_kind,
                    "negotiated_protocol_version": s.negotiated_protocol_version,
                })
            bindings_list = []
            for alias, b in self.bindings.items():
                bindings_list.append({
                    "alias": alias,
                    "server_id": b.server_id,
                    "tool_name": b.tool_name,
                    "description": b.description,
                    "legacy_alias": b.legacy_alias,
                })
            import os

            tmp = path.with_suffix(f".{os.getpid()}.tmp")
            tmp.write_text(
                json.dumps({"statuses": statuses, "bindings": bindings_list,
                            "surface": self.surface_status},
                           ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            tmp.replace(path)
        except Exception:
            logger.warning("Failed to write MCP status file", exc_info=True)

    async def execute(
        self,
        alias: str,
        arguments: dict[str, Any],
        context: ToolExecutionContext,
    ) -> LLMToolOutput:
        _ = context
        binding = self.get_binding(alias)
        if binding is None:
            raise MCPError(f"MCP 工具绑定不可用：{alias}")
        client = self._clients.get(binding.server_id)
        if client is None:
            raise MCPError(f"MCP server 未连接：{binding.server_id}")

        try:
            result = await client.call_tool(binding.tool_name, arguments)
        except Exception as exc:
            # Boundary for the LLM-context path: tool errors are fed back to
            # the model and may be quoted into chat, so server-controlled
            # text (including MCPError text built from JSON-RPC error
            # bodies) gets the same treatment as chat-visible output.
            raise MCPError(
                f"MCP 工具 {alias} 调用失败："
                f"{_sanitize_server_text(str(exc), limit=MAX_SAFE_ERROR_LENGTH)}"
            ) from exc
        return deliver_mcp_tool_result(
            result,
            server_id=binding.server_id,
            tool_name=binding.tool_name,
        )

    async def aclose(self) -> None:
        current = asyncio.current_task()
        cancelling_before = current.cancelling() if current is not None else 0
        clients = list(self._clients.values())
        self._clients = {}
        self._bindings = {}
        self._invalidated_servers.clear()
        self._listed_tools.clear()
        self.surface_status = {}
        if clients:
            await asyncio.gather(*(client.aclose() for client in clients), return_exceptions=True)
        if current is not None and current.cancelling() > cancelling_before:
            raise asyncio.CancelledError

    def _build_bindings(
        self,
        server: MCPServerConfig,
        tools: list[dict[str, Any]],
    ) -> list[MCPToolBinding]:
        bindings: list[MCPToolBinding] = []
        for raw_tool in tools:
            tool_name = _normalize_tool_name(raw_tool.get("name"))
            if not tool_name:
                continue
            alias = _build_tool_alias(server.id, tool_name, prefix=server.tool_prefix)
            if not server_allows_tool(server, tool_name):
                continue
            bindings.append(
                MCPToolBinding(
                    alias=alias,
                    server_id=server.id,
                    tool_name=tool_name,
                    description=str(raw_tool.get("description", "")).strip()
                    or f"MCP tool {tool_name} from {server.id}",
                    input_schema=_schema_from_tool(raw_tool),
                    generation=self._binding_generations.get(server.id, 0),
                    legacy_alias=_legacy_tool_alias(server.id, tool_name, server.tool_prefix),
                )
            )
        return bindings

    def _server_identity(self, client: MCPClient) -> str:
        """Chat-safe server identity: serverInfo name/version only, no fallback.

        Unlike _describe_server (admin/log-facing), this never falls back to
        the configured URL, docker image, or stdio command, so it is safe to
        render into chat-visible output.
        """
        server_name = _sanitize_server_text(client.server_info.get("name", ""))
        server_version = _sanitize_server_text(client.server_info.get("version", ""), limit=32)
        if server_name and server_version:
            return f"{server_name} {server_version}"
        return server_name

    def _describe_server(self, server: MCPServerConfig, client: MCPClient) -> str:
        """Admin/log-facing detail: chat-safe identity when available, else
        sanitized endpoint info (URL/image/command). Never chat-visible."""
        identity = self._server_identity(client)
        if identity:
            return identity
        if server.transport in ("http", "sse"):
            return _sanitize_url(server.url)
        if server.transport == "docker":
            return server.image
        return server.command
