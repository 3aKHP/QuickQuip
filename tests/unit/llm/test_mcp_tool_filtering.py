from __future__ import annotations

import asyncio
from dataclasses import replace

import pytest

from plugins.llm_config import MCPServerConfig
from quickquip.llm.config import MCPConfig
from quickquip.llm.mcp.transport import Transport
from quickquip.llm.mcp.types import _build_tool_alias, _legacy_tool_alias
from quickquip.llm.tools import LLMToolCall, ToolExecutionContext
from quickquip.llm.mcp import MCPClientManager


TOOLS = [
    {
        "name": "search_code",
        "description": "Search code across repositories.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "delete_file",
        "description": "Delete a repository file.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "get_file_contents",
        "description": "Read repository file contents.",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def test_mcp_include_tools_filters_by_raw_tool_name():
    manager = MCPClientManager()
    server = MCPServerConfig(
        id="github",
        tool_prefix="github",
        include_tools=["search_code", "get_file_contents"],
    )

    bindings = manager._build_bindings(server, TOOLS)

    assert [binding.tool_name for binding in bindings] == ["search_code", "get_file_contents"]
    assert [binding.alias for binding in bindings] == [
        "mcp_github_search_code",
        "mcp_github_get_file_contents",
    ]


def test_mcp_exclude_tools_filters_by_alias_after_include():
    manager = MCPClientManager()
    server = MCPServerConfig(
        id="github",
        tool_prefix="github",
        include_tools=["search_code", "delete_file", "get_file_contents"],
        exclude_tools=["mcp_github_delete_file"],
    )

    bindings = manager._build_bindings(server, TOOLS)

    assert [binding.tool_name for binding in bindings] == ["search_code", "get_file_contents"]


def test_mcp_allowed_tools_remains_compatible_alias_for_include_tools():
    manager = MCPClientManager()
    server = MCPServerConfig(
        id="github",
        tool_prefix="github",
        allowed_tools=["mcp_github_search_code"],
    )

    bindings = manager._build_bindings(server, TOOLS)

    assert [binding.tool_name for binding in bindings] == ["search_code"]


@pytest.mark.parametrize(("server", "remote", "alias"), [
    ("fetch", "fetch", "mcp_fetch"),
    ("tavily", "tavily_search", "mcp_tavily_search"),
    ("tavily", "search", "mcp_tavily_search"),
    ("math", "math_eval", "mcp_math_eval"),
    ("math", "Math-eval", "mcp_Math-eval"),
])
def test_alias_deduplicates_server_prefix(server, remote, alias):
    assert _build_tool_alias(server, remote) == alias


class ToolTransport(Transport):
    def __init__(self, names, calls):
        super().__init__()
        self.names = names
        self.calls = calls
        self.schema = {"type": "object", "properties": {}}
        self.list_started = asyncio.Event()
        self.list_ready = asyncio.Event()
        self.list_ready.set()

    async def start(self):
        pass

    async def send(self, payload):
        if "id" not in payload:
            return
        result = {}
        if payload["method"] == "tools/list":
            self.list_started.set()
            await self.list_ready.wait()
            result = {"tools": [{"name": name, "inputSchema": self.schema} for name in self.names]}
        elif payload["method"] == "tools/call":
            self.calls.append(payload["params"]["name"])
            result = {"content": [{"type": "text", "text": "MCP result"}]}
        self._push({"jsonrpc": "2.0", "id": payload["id"], "result": result})

    async def aclose(self):
        self._close_inbox()


@pytest.mark.parametrize("server_names", [
    {"tavily": ["search", "tavily_search"]},
    {"tavily": ["tavily_search"], "second": ["search"]},
])
async def test_sync_excludes_every_binding_with_a_conflicting_alias(monkeypatch, server_names):
    manager = MCPClientManager()
    monkeypatch.setattr("quickquip.llm.mcp.client._build_transport",
                        lambda server: ToolTransport(server_names[server.id], []))
    servers = [MCPServerConfig(server, tool_prefix="tavily") for server in server_names]
    try:
        assert not await manager.sync(MCPConfig(enabled=True, servers=servers))
        assert sum(s.discovered_count for s in manager.get_statuses()) == 2
        assert all(s.registered_count == 0 for s in manager.get_statuses())
    finally:
        await manager.aclose()


@pytest.mark.parametrize("exclude_key", ["mcp_tavily_tavily_search", "mcp_tavily_search", "search"])
async def test_exclusions_after_upstream_rename_use_current_remote_name(
    monkeypatch, caplog, exclude_key,
):
    manager = MCPClientManager()
    remote = ["tavily_search"]
    monkeypatch.setattr("quickquip.llm.mcp.client._build_transport",
                        lambda server: ToolTransport(remote, []))
    server = MCPServerConfig("tavily", exclude_tools=[exclude_key])
    config = MCPConfig(enabled=True, servers=[server])
    try:
        await manager.sync(config)
        legacy = _legacy_tool_alias("tavily", "tavily_search")
        assert bool(manager.bindings) == (exclude_key == "search")
        remote[:] = ["search"]
        await manager.sync(config)
        status = manager.get_statuses()[0]
        assert status.unmatched_exclude_tools == ((legacy,) if exclude_key == legacy else ())
        assert bool(manager.bindings) == (exclude_key == legacy)
        if exclude_key == legacy:
            assert f"unmatched_exclude_tools: {legacy}" in caplog.text
    finally:
        await manager.aclose()


async def test_list_changed_and_reload_expire_frozen_dispatch_bindings(llm_service, monkeypatch):
    transports, calls = [], []

    def transport_for(server):
        transport = ToolTransport(["read"], calls)
        transports.append(transport)
        return transport

    monkeypatch.setattr("quickquip.llm.mcp.client._build_transport", transport_for)
    service = llm_service
    service.config = replace(service.config, mcp=MCPConfig(
        enabled=True, servers=[MCPServerConfig("library")],
    ))
    provider = service.config.providers["openai-main"]
    alias = "mcp_library_read"
    call = LLMToolCall("read", alias, "{}")

    def context():
        plan = service.compile_surface_plan(provider, model="gpt-test", record=False)
        return ToolExecutionContext("scope", "user", "", provider.id, "gpt-test", surface_plan=plan)

    try:
        await service.startup()
        old = context()
        assert not (await service.tool_registry.execute(call, old)).is_error
        manager = service.mcp_manager
        session = manager._clients["library"]._session
        transport = transports[0]
        transport.schema = {"type": "object", "properties": {"x": {"type": "integer"}}}
        transport.list_ready.clear()
        transport.list_started.clear()
        await session._handle_message({
            "jsonrpc": "2.0", "method": "notifications/tools/list_changed",
        })
        assert service.is_mcp_dirty()
        denied = await service.tool_registry.execute(call, old)
        assert denied.is_error and "binding_revoked" in denied.content
        refresh = asyncio.create_task(service.ensure_mcp_ready())
        try:
            await asyncio.wait_for(transport.list_started.wait(), 2)
            denied = await service.tool_registry.execute(call, old)
            assert denied.is_error and "binding_revoked" in denied.content
        finally:
            transport.list_ready.set()
            await refresh
        refreshed = context()
        assert refreshed.surface_plan.fingerprint != old.surface_plan.fingerprint
        assert not (await service.tool_registry.execute(call, refreshed)).is_error
        old_binding = refreshed.surface_plan.mcp_bindings[alias]

        await service.reload_mcp()
        current = context()
        assert current.surface_plan.mcp_bindings[alias].generation > old_binding.generation
        denied = await service.tool_registry.execute(call, refreshed)
        assert denied.is_error and "binding_revoked" in denied.content
        assert not (await service.tool_registry.execute(call, current)).is_error
        assert calls == ["read", "read", "read"]
    finally:
        await service.shutdown()


async def test_mcp_pull_image_timeout_cancel_and_bounded_drain(monkeypatch):
    from quickquip.llm.mcp.client import _MAX_DOCKER_PULL_OUTPUT_BYTES
    from quickquip.llm.mcp.types import MCPError, MCP_FAILURE_TIMEOUT

    class _HangingProc:
        def __init__(self):
            self.returncode = None
            self.terminated = False
            self.killed = False
            self._done = asyncio.Event()
            self.stdout = self

        async def read(self, _n):
            await self._done.wait()
            return b""

        async def wait(self):
            await self._done.wait()
            return self.returncode

        def terminate(self):
            self.terminated = True
            self.returncode = -15
            self._done.set()

        def kill(self):
            self.killed = True
            self.returncode = -9
            self._done.set()

    hanging = _HangingProc()

    async def fake_exec_hang(*cmd, **kwargs):
        return hanging

    monkeypatch.setattr("quickquip.llm.mcp.client.asyncio.create_subprocess_exec", fake_exec_hang)
    manager = MCPClientManager()
    server = MCPServerConfig(id="img", transport="docker", image="example/mcp:latest")
    with pytest.raises(MCPError) as exc_info:
        await manager._pull_image(server, timeout=0.05)
    assert exc_info.value.failure_kind == MCP_FAILURE_TIMEOUT
    assert hanging.terminated is True

    hanging2 = _HangingProc()
    monkeypatch.setattr(
        "quickquip.llm.mcp.client.asyncio.create_subprocess_exec",
        lambda *cmd, **kw: asyncio.sleep(0, result=hanging2),
    )
    task = asyncio.create_task(manager._pull_image(server, timeout=10.0))
    await asyncio.sleep(0.02)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert hanging2.terminated is True

    class _FloodProc:
        def __init__(self):
            self.returncode = 1
            self.remaining = _MAX_DOCKER_PULL_OUTPUT_BYTES * 3
            self.stdout = self

        async def read(self, n):
            if self.remaining <= 0:
                return b""
            take = min(n, self.remaining)
            self.remaining -= take
            return b"x" * take

        async def wait(self):
            return self.returncode

        def terminate(self):
            pass

        def kill(self):
            pass

    flood = _FloodProc()

    async def fake_exec_flood(*cmd, **kwargs):
        return flood

    monkeypatch.setattr("quickquip.llm.mcp.client.asyncio.create_subprocess_exec", fake_exec_flood)
    with pytest.raises(MCPError) as flood_exc:
        await manager._pull_image(server, timeout=5.0)
    assert flood.remaining == 0
    assert len(str(flood_exc.value)) < _MAX_DOCKER_PULL_OUTPUT_BYTES


async def test_ensure_mcp_ready_pulls_docker_images_outside_lock(llm_service, monkeypatch):
    service = llm_service
    service.config = replace(service.config, mcp=MCPConfig(
        enabled=True,
        servers=[MCPServerConfig("d1", transport="docker", image="example/mcp:1")],
    ))
    pull_started = asyncio.Event()
    allow_pull_finish = asyncio.Event()
    sync_calls: list[dict] = []

    async def fake_pull_docker_images(config, *, timeout=120.0):
        assert not service._mcp_lock.locked()
        pull_started.set()
        await allow_pull_finish.wait()
        return {}

    async def fake_sync(config, **kwargs):
        sync_calls.append(kwargs)
        return []

    monkeypatch.setattr(service.mcp_manager, "pull_docker_images", fake_pull_docker_images)
    monkeypatch.setattr(service.mcp_manager, "sync", fake_sync)

    task = asyncio.create_task(service.ensure_mcp_ready(force=True, force_pull=True))
    await asyncio.wait_for(pull_started.wait(), timeout=2.0)
    assert not service._mcp_lock.locked()
    allow_pull_finish.set()
    await task
    assert len(sync_calls) == 1
    assert sync_calls[0]["pre_pulled"] is True


async def test_list_tools_paginated_safety_and_null_names(monkeypatch):
    from quickquip.llm.mcp.client import (
        MCPClient,
        _MAX_DISCOVERED_TOOLS,
        _MAX_TOOLS_LIST_PAGES,
        _normalize_tool_name,
    )
    from quickquip.llm.mcp.types import MCPError

    assert _normalize_tool_name(None) == ""
    assert _normalize_tool_name(123) == ""
    assert _normalize_tool_name("  ping  ") == "ping"

    # Null nextCursor stops pagination instead of looping with "None".
    calls = 0

    async def null_cursor_req(method, params):
        nonlocal calls
        calls += 1
        return {"tools": [{"name": "ok"}, {"name": None}], "nextCursor": None}

    tools = await MCPClient._list_tools_paginated(null_cursor_req)
    assert calls == 1
    assert len(tools) == 2

    manager = MCPClientManager()
    server = MCPServerConfig(id="srv")
    assert [b.tool_name for b in manager._build_bindings(server, tools)] == ["ok"]

    # Cyclic cursor fails closed.
    async def cycle_req(method, params):
        return {"tools": [{"name": "a"}], "nextCursor": "same"}

    with pytest.raises(MCPError, match="循环游标"):
        await MCPClient._list_tools_paginated(cycle_req)

    # Exceeding page limit fails closed.
    page_no = 0

    async def many_pages_req(method, params):
        nonlocal page_no
        page_no += 1
        return {"tools": [], "nextCursor": f"c{page_no}"}

    with pytest.raises(MCPError, match="分页超过上限"):
        await MCPClient._list_tools_paginated(many_pages_req)
    assert page_no == _MAX_TOOLS_LIST_PAGES

    # Exceeding tool count fails closed.
    async def many_tools_req(method, params):
        return {"tools": [{"name": f"t{i}"} for i in range(_MAX_DISCOVERED_TOOLS + 1)]}

    with pytest.raises(MCPError, match="工具数量超过上限"):
        await MCPClient._list_tools_paginated(many_tools_req)
