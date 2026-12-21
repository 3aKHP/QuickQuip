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
