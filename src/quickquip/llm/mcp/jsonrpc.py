"""JSON-RPC 2.0 session layer for MCP.

``JsonRpcSession`` drives any ``Transport``: owns request-id generation,
pending-future bookkeeping, background message dispatch, and timeout
enforcement. Fully transport-agnostic.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from quickquip.llm.mcp.transport import Transport
from quickquip.llm.mcp.types import MCPError, _sanitize_error_message

logger = logging.getLogger(__name__)


class JsonRpcSession:
    """JSON-RPC 2.0 session driving any `Transport`.

    Owns request-id generation, pending-future bookkeeping, background message
    dispatch, and timeout enforcement. Fully transport-agnostic.
    """

    def __init__(self, transport: Transport, *, server_id: str, timeout_seconds: float):
        self.on_tools_changed = None
        self._transport = transport
        self._server_id = server_id
        self._timeout = timeout_seconds
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._next_id = 1
        self._reader_task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        await self._transport.start()
        self._reader_task = asyncio.create_task(
            self._reader_loop(), name=f"mcp-session-{self._server_id}"
        )

    def _ensure_connected(self) -> None:
        if (
            self._transport._closed
            or self._reader_task is None
            or self._reader_task.done()
        ):
            raise MCPError(f"MCP server {self._server_id} 连接已断开")

    async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self._ensure_connected()
        request_id = self._next_id
        self._next_id += 1
        loop = asyncio.get_running_loop()
        future: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending[request_id] = future

        try:
            try:
                await self._transport.send(
                    {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
                )
            except Exception:
                raise

            try:
                return await asyncio.wait_for(future, timeout=self._timeout)
            except asyncio.TimeoutError as exc:
                raise MCPError(f"MCP server {self._server_id} 调用 {method} 超时") from exc
        finally:
            # Single cleanup point spanning both send() and wait_for().
            # Covers normal return, timeout, send() failure, and cancellation
            # during either phase (CancelledError extends BaseException,
            # skipping except clauses but still running finally).
            self._pending.pop(request_id, None)

    async def notify(self, method: str, params: dict[str, Any]) -> None:
        self._ensure_connected()
        await self._transport.send({"jsonrpc": "2.0", "method": method, "params": params})

    async def _reader_loop(self) -> None:
        disconnect_reason = "已断开"
        cancelled = False
        try:
            async for message in self._transport.receive():
                await self._handle_message(message)
        except asyncio.CancelledError:
            cancelled = True
            raise
        except Exception as exc:
            safe_error = _sanitize_error_message(exc)
            logger.warning("MCP session %s reader stopped: %s", self._server_id, safe_error)
            disconnect_reason = f"连接中断：{safe_error}"
        finally:
            self._fail_pending(f"MCP server {self._server_id} {disconnect_reason}")
            if not cancelled:
                try:
                    await self._transport.aclose()
                except Exception:
                    pass

    async def _handle_message(self, message: dict[str, Any]) -> None:
        if "id" in message and ("result" in message or "error" in message):
            try:
                request_id = int(message["id"])
            except (TypeError, ValueError):
                return
            future = self._pending.pop(request_id, None)
            if future is None or future.done():
                return
            if "error" in message:
                error = message.get("error", {})
                detail = error.get("message", "未知错误") if isinstance(error, dict) else str(error)
                future.set_exception(MCPError(str(detail)))
                return
            result = message.get("result", {})
            future.set_result(result if isinstance(result, dict) else {})
            return

        if "id" in message and "method" in message:
            await self._transport.send(
                {
                    "jsonrpc": "2.0",
                    "id": message["id"],
                    "error": {"code": -32601, "message": "Method not found"},
                }
            )
            return

        if message.get("method") == "notifications/tools/list_changed":
            logger.info("MCP server %s reported tools/list change", self._server_id)
            if self.on_tools_changed is not None:
                self.on_tools_changed(self._server_id)

    def _fail_pending(self, message: str) -> None:
        for future in self._pending.values():
            if not future.done():
                future.set_exception(MCPError(message))
        self._pending.clear()

    async def aclose(self) -> None:
        current = asyncio.current_task()
        cancelling_before = current.cancelling() if current is not None else 0
        try:
            if self._reader_task is not None:
                self._reader_task.cancel()
                try:
                    await self._reader_task
                except asyncio.CancelledError:
                    if current is not None and current.cancelling() > cancelling_before:
                        raise
                except Exception:
                    pass
        finally:
            self._reader_task = None
            self._fail_pending(f"MCP server {self._server_id} 已关闭")
            await self._transport.aclose()
