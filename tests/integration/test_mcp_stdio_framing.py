"""MCP stdio transport must support two framings:
- line-based JSON (bare JSON + newline)
- Content-Length headers (LSP-style)
"""
from __future__ import annotations

import json

from plugins.llm_config import MCPServerConfig
from quickquip.llm.mcp import StdioTransport

from tests.fixtures.mcp_io import DummyAsyncReader, DummyAsyncWriter, DummyProcess


async def test_send_emits_line_without_content_length_header():
    transport = StdioTransport(MCPServerConfig(id="stdio-test"))
    writer = DummyAsyncWriter()
    transport.process = DummyProcess(
        stdin=writer,
        stdout=DummyAsyncReader(),
        stderr=DummyAsyncReader(),
    )

    await transport.send(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-03-26"},
        }
    )
    sent = writer.buffer.decode("utf-8")
    assert "Content-Length" not in sent
    assert sent.endswith("\n")
    assert json.loads(sent.strip())["method"] == "initialize"


async def test_read_line_framed_message():
    transport = StdioTransport(MCPServerConfig(id="stdio-test"))
    line_message = b'{"jsonrpc":"2.0","id":1,"result":{"ok":true}}\n'
    transport.process = DummyProcess(
        stdin=DummyAsyncWriter(),
        stdout=DummyAsyncReader(line_message),
        stderr=DummyAsyncReader(),
    )
    msg = await transport._read_message()
    assert msg == {"jsonrpc": "2.0", "id": 1, "result": {"ok": True}}


async def test_read_content_length_framed_message():
    transport = StdioTransport(MCPServerConfig(id="stdio-test"))
    payload = b'{"jsonrpc":"2.0","id":2,"result":{"ok":true}}'
    header_message = (
        f"Content-Length: {len(payload)}\r\nX-Test: 1\r\n\r\n".encode("ascii") + payload
    )
    transport.process = DummyProcess(
        stdin=DummyAsyncWriter(),
        stdout=DummyAsyncReader(header_message),
        stderr=DummyAsyncReader(),
    )
    msg = await transport._read_message()
    assert msg == {"jsonrpc": "2.0", "id": 2, "result": {"ok": True}}


def test_docker_env_validation_and_arg_placement():
    import pytest
    from quickquip.llm.mcp.transport import _validate_docker_env
    from quickquip.llm.mcp.types import MCPError, MCP_FAILURE_CONFIG

    for bad_env in (
        {"": "v"},
        {"BAD=KEY": "v"},
        {"BAD KEY": "v"},
        {"BAD\nKEY": "v"},
        {"BAD\x00KEY": "v"},
        {"KEY": "secret\nINJECT=1"},
        {"KEY": "secret\rINJECT=1"},
        {"KEY": "secret\x00val"},
    ):
        with pytest.raises(MCPError) as exc_info:
            _validate_docker_env(bad_env, server_id="d1")
        assert exc_info.value.failure_kind == MCP_FAILURE_CONFIG
        assert "secret" not in str(exc_info.value)

    # Even if image string appears earlier in docker_args, --env-file goes right before image arg.
    transport = StdioTransport(
        MCPServerConfig(
            id="d1",
            transport="docker",
            image="example/mcp:latest",
            docker_args=["--label", "example/mcp:latest"],
            env={"API_TOKEN": "tok"},
        )
    )
    cmd, _, _, _ = transport._build_command(env_file="/tmp/fake.env")
    assert cmd[-3:] == ["--env-file", "/tmp/fake.env", "example/mcp:latest"]


async def test_docker_env_file_lifecycle_and_aclose_when_process_none(monkeypatch):
    import os
    import stat

    env_paths: list[str] = []

    class _FakeProc:
        stdin = DummyAsyncWriter()
        stdout = DummyAsyncReader()
        stderr = DummyAsyncReader()
        returncode = None

        def terminate(self):
            self.returncode = -15

        def kill(self):
            self.returncode = -9

        async def wait(self):
            return self.returncode

    async def fake_exec(*cmd, **kwargs):
        idx = cmd.index("--env-file")
        path = cmd[idx + 1]
        env_paths.append(path)
        assert os.path.exists(path)
        if os.name == "posix":
            assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
        return _FakeProc()

    monkeypatch.setattr("quickquip.llm.mcp.transport.asyncio.create_subprocess_exec", fake_exec)
    transport = StdioTransport(
        MCPServerConfig(
            id="d1",
            transport="docker",
            image="example/mcp:latest",
            env={"API_TOKEN": "top-secret"},
        )
    )
    await transport.start()
    assert len(env_paths) == 1
    assert os.path.exists(env_paths[0])
    # Simulate process cleared before aclose(): env file must still be deleted.
    transport.process = None
    await transport.aclose()
    assert not os.path.exists(env_paths[0])

    # start() failure must clean up env file immediately.
    failed_paths: list[str] = []

    async def failing_exec(*cmd, **kwargs):
        idx = cmd.index("--env-file")
        failed_paths.append(cmd[idx + 1])
        raise FileNotFoundError("docker missing")

    monkeypatch.setattr("quickquip.llm.mcp.transport.asyncio.create_subprocess_exec", failing_exec)
    transport2 = StdioTransport(
        MCPServerConfig(
            id="d2",
            transport="docker",
            image="example/mcp:latest",
            env={"API_TOKEN": "top-secret"},
        )
    )
    try:
        await transport2.start()
    except FileNotFoundError:
        pass
    assert len(failed_paths) == 1
    assert not os.path.exists(failed_paths[0])


async def test_stdio_stdout_buffer_cap_and_long_stderr_line(caplog):
    import logging
    import pytest
    from quickquip.llm.mcp.transport import _MAX_STDIO_BUFFER_BYTES
    from quickquip.llm.mcp.types import MCPError, MCP_FAILURE_TRANSPORT

    class _FloodStdout:
        def __init__(self):
            self.sent = 0

        async def read(self, n):
            self.sent += n
            return b"a" * n

    transport = StdioTransport(MCPServerConfig(id="buf-cap"))
    transport.process = DummyProcess(
        stdin=DummyAsyncWriter(),
        stdout=_FloodStdout(),
        stderr=DummyAsyncReader(),
    )
    with pytest.raises(MCPError) as exc_info:
        await transport._read_line()
    assert exc_info.value.failure_kind == MCP_FAILURE_TRANSPORT
    assert len(transport._stdout_buffer) == 0
    assert transport.process.stdout.sent <= _MAX_STDIO_BUFFER_BYTES + 4096

    # >64 KiB single stderr line must not raise LimitOverrunError and must log next line.
    long_line = b"E" * (70 * 1024) + b"\nafter-long-line\n"
    transport2 = StdioTransport(MCPServerConfig(id="stderr-long"))
    transport2.process = DummyProcess(
        stdin=DummyAsyncWriter(),
        stdout=DummyAsyncReader(),
        stderr=DummyAsyncReader(long_line),
    )
    with caplog.at_level(logging.INFO):
        await transport2._stderr_loop()
    assert "[truncated]" in caplog.text
    assert "after-long-line" in caplog.text
