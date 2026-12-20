"""SSE stream parsing in BaseProviderClient._post_stream_sse.

These tests feed constructed SSE text through the real _post_stream_sse by
monkeypatching httpx.AsyncClient.stream to return a fake streaming response,
verifying the SSE line-parsing semantics ([DONE] termination, multi-line data
space-join, _sse_event injection, CRLF handling) survive the urllib→httpx
migration.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
import threading
from typing import AsyncIterator
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from plugins.llm_config import ProviderConfig
from plugins.llm_provider import (
    LLMProviderError,
    LLMRequest,
    OpenAIProviderClient,
    OpenAIResponsesProviderClient,
)
from quickquip.llm.config import RuntimeConfig
from quickquip.llm.provider import trace
from quickquip.llm.provider.base import _SSETextCapture
from quickquip.llm.provider.openai_responses.sse import (
    SSEFrameErrorKind,
    _iter_sse_lines,
    decode_responses_sse,
)
from quickquip.llm.provider.retry import RetryPolicy
from quickquip.llm.tool_loop import run_tool_call_loop
from quickquip.llm.tool_registry import ToolRegistry
from quickquip.llm.tools import LLMConversationMessage, LLMToolSpec, ToolExecutionContext
from tests.fixtures.client_fingerprints import protocol_only_config


def _make_config(**overrides) -> ProviderConfig:
    defaults = dict(
        id="test",
        protocol="openai",
        base_url="http://test",
        api_key_env="TEST_KEY",
        default_model="m",
        models=["m"],
        stream_enabled=True,
    )
    defaults.update(overrides)
    return protocol_only_config(ProviderConfig(**defaults))


class _FakeStreamResponse:
    """Mimics the subset of httpx.Response used by _post_stream_sse."""

    def __init__(self, chunks: list[str], status_code: int = 200, error_body: str = ""):
        self._chunks = chunks
        self.status_code = status_code
        self.text = error_body
        self.headers = httpx.Headers({"content-type": "text/event-stream"})
        self.request = MagicMock()

    async def aread(self) -> None:
        """Simulate httpx Response.aread(): materializes the body into .text."""
        # In the real httpx, aread() reads the stream into .content/.text. The
        # fake's error_body is already set; this is a no-op marker so production
        # code's `await response.aread()` works before raise_for_status().
        return None

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise httpx.HTTPStatusError(
                "error", request=self.request, response=self  # type: ignore[arg-type]
            )

    async def aiter_text(self) -> AsyncIterator[str]:
        for chunk in self._chunks:
            yield chunk


class _FakeStreamContext:
    def __init__(self, response: _FakeStreamResponse):
        self._response = response

    async def __aenter__(self):
        return self._response

    async def __aexit__(self, *exc):
        return False


def _patch_stream(
    monkeypatch,
    lines: list[str],
    status_code: int = 200,
    error_body: str = "",
):
    """Monkeypatch httpx.AsyncClient.stream to return a fake SSE response.

    httpx 0.28's stream() is a *synchronous* method returning an async context
    manager, so the fake must also be a plain function returning the context.
    """
    response = _FakeStreamResponse(
        ["\n".join(lines)], status_code=status_code, error_body=error_body
    )

    def fake_stream(self, method, url, **kwargs):
        return _FakeStreamContext(response)

    # AsyncClient.stream is a bound method; patch on the class.
    monkeypatch.setattr(httpx.AsyncClient, "stream", fake_stream)
    return response


@pytest.fixture
def client():
    return OpenAIProviderClient(_make_config())


async def test_sse_done_marker_terminates(client, monkeypatch):
    """[DONE] on a data line stops collection immediately."""
    lines = [
        'data: {"choices":[{"delta":{"content":"hi"}}]}',
        "",
        "data: [DONE]",
        'data: {"choices":[{"delta":{"content":"should-not-appear"}}]}',
        "",
    ]
    _patch_stream(monkeypatch, lines)
    events = await client._post_stream_sse("http://x", {}, {})
    # Only the first event was collected; the [DONE] line broke the loop.
    assert len(events) == 1
    assert events[0]["choices"][0]["delta"]["content"] == "hi"


async def test_sse_done_returns_without_waiting_for_connection_close(
    client, monkeypatch
):
    never = asyncio.Event()

    class KeepAliveResponse(_FakeStreamResponse):
        async def aiter_text(self) -> AsyncIterator[str]:
            yield (
                'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'
                "data: [DONE]\n\n"
            )
            await never.wait()

    response = KeepAliveResponse([])

    def fake_stream(self, method, url, **kwargs):
        return _FakeStreamContext(response)

    monkeypatch.setattr(httpx.AsyncClient, "stream", fake_stream)
    events = await asyncio.wait_for(
        client._post_stream_sse("http://x", {}, {}),
        timeout=0.2,
    )

    assert events[0]["choices"][0]["delta"]["content"] == "hi"


async def test_sse_multi_data_space_join(client, monkeypatch):
    """Multiple consecutive data: lines before a blank line are joined with a space."""
    lines = [
        'data: {"part":',
        'data: "merged"}',
        "",
    ]
    _patch_stream(monkeypatch, lines)
    events = await client._post_stream_sse("http://x", {}, {})
    assert len(events) == 1
    assert events[0] == {"part": "merged"}


async def test_sse_event_name_injection(client, monkeypatch):
    """The event: field is carried into the parsed dict as _sse_event."""
    lines = [
        "event: content_block_delta",
        'data: {"type":"content_block_delta"}',
        "",
    ]
    _patch_stream(monkeypatch, lines)
    events = await client._post_stream_sse("http://x", {}, {})
    assert len(events) == 1
    assert events[0]["_sse_event"] == "content_block_delta"


async def test_sse_crlf_line_endings(client, monkeypatch):
    """Lines terminated with \r\n are stripped correctly (aiter_lines drops \n,
    the parser rstrips the remaining \r)."""
    # aiter_lines() strips \n; we simulate \r\n by including \r here.
    lines = [
        "event: ping\r",
        'data: {"ok":true}\r',
        "\r",
    ]
    _patch_stream(monkeypatch, lines)
    events = await client._post_stream_sse("http://x", {}, {})
    assert len(events) == 1
    assert events[0]["_sse_event"] == "ping"
    assert events[0]["ok"] is True


async def test_sse_invalid_json_silently_dropped(client, monkeypatch):
    """A data block whose joined content is not valid JSON is skipped, not raised."""
    lines = [
        "data: {not valid json}",
        "",
        'data: {"valid":true}',
        "",
    ]
    _patch_stream(monkeypatch, lines)
    events = await client._post_stream_sse("http://x", {}, {})
    assert len(events) == 1
    assert events[0] == {"valid": True}


async def test_sse_blank_line_without_data_no_event(client, monkeypatch):
    """An empty event boundary with no accumulated data produces no event."""
    lines = [
        "",
        'data: {"only":"one"}',
        "",
    ]
    _patch_stream(monkeypatch, lines)
    events = await client._post_stream_sse("http://x", {}, {})
    assert len(events) == 1


async def test_sse_accept_header_lowercased(client, monkeypatch):
    """The injected SSE accept header uses lowercase 'accept' (not 'Accept')."""
    captured: dict = {}

    def fake_stream(self, method, url, **kwargs):
        captured["headers"] = kwargs.get("headers", {})
        return _FakeStreamContext(_FakeStreamResponse([""]))

    monkeypatch.setattr(httpx.AsyncClient, "stream", fake_stream)
    await client._post_stream_sse("http://x", {"content-type": "application/json"}, {})
    assert captured["headers"]["accept"] == "text/event-stream"


async def test_sse_http_error_mapped(client, monkeypatch):
    """A 4xx/5xx response becomes LLMProviderError with 'HTTP ' prefix (fallback contract).

    Regression guard: streamed error bodies must be read (via aread) before
    raise_for_status so exc.response.text is accessible; otherwise httpx raises
    ResponseNotRead and the error message is lost.
    """
    _patch_stream(
        monkeypatch, [], status_code=429, error_body='{"error":"rate limited"}'
    )
    with pytest.raises(LLMProviderError) as exc_info:
        await client._post_stream_sse("http://x", {}, {})
    msg = str(exc_info.value)
    assert msg.startswith("HTTP 429")
    assert "rate limited" in msg  # error body was read and surfaced


async def test_stream_trace_is_one_complete_combined_json_document(
    client, monkeypatch, tmp_path
):
    store = trace.LLMTraceStore(tmp_path / "trace.db")
    monkeypatch.setattr(trace, "trace_store", store)
    captured: dict[str, object] = {}
    chunks = [
        'data: {"choices":[{"delta":{"content":"你"}}]}\n\n',
        'data: {"choices":[{"delta":{"content":"好"}}]}\n\n',
        "data: [DONE]\n\n",
    ]

    def fake_stream(self, method, url, **kwargs):
        captured["body"] = kwargs["content"]
        return _FakeStreamContext(_FakeStreamResponse(chunks))

    monkeypatch.setattr(httpx.AsyncClient, "stream", fake_stream)
    payload = {"model": "m", "messages": [{"role": "user", "content": "你好"}]}

    with trace.collect_trace_calls(force=True) as call_ids:
        await client._post_stream_sse("http://x", {}, payload)

    assert len(call_ids) == 1
    detail = store.get_call(call_ids[0])
    assert detail is not None
    assert detail["request_text"].encode("utf-8") == captured["body"]
    assert json.loads(detail["request_text"]) == payload
    combined = json.loads(detail["response_text"])
    assert combined["object"] == "chat.completion"
    assert combined["choices"][0]["message"]["content"] == "你好"
    assert not isinstance(combined, list)
    assert "data:" not in detail["response_text"]
    assert detail["response_raw_text"] == "".join(chunks)
    assert detail["response_raw_bytes"] == len(detail["response_raw_text"].encode("utf-8"))
    assert detail["state"] == "success"


async def test_stream_trace_reconstruction_failure_does_not_fail_call(
    client, monkeypatch, tmp_path
):
    store = trace.LLMTraceStore(tmp_path / "trace.db")
    monkeypatch.setattr(trace, "trace_store", store)
    chunks = [
        'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n',
        "data: [DONE]\n\n",
    ]

    def fake_stream(self, method, url, **kwargs):
        return _FakeStreamContext(_FakeStreamResponse(chunks))

    def fail_reconstruction(events, model):
        raise ValueError("synthetic reconstruction failure")

    monkeypatch.setattr(httpx.AsyncClient, "stream", fake_stream)
    monkeypatch.setattr(client, "_combine_stream_trace", fail_reconstruction)

    with trace.collect_trace_calls(force=True) as call_ids:
        events = await client._post_stream_sse("http://x", {}, {"model": "m"})

    assert events[0]["choices"][0]["delta"]["content"] == "ok"
    detail = store.get_call(call_ids[0])
    assert detail is not None
    assert detail["state"] == "success"
    assert detail["error_type"] == "ValueError"
    assert detail["response_text"] == ""
    assert "data:" in detail["response_raw_text"]


async def test_stream_cancellation_finishes_pending_trace(
    client, monkeypatch, tmp_path
):
    store = trace.LLMTraceStore(tmp_path / "trace.db")
    monkeypatch.setattr(trace, "trace_store", store)
    started = asyncio.Event()
    never = asyncio.Event()

    class BlockingResponse(_FakeStreamResponse):
        async def aiter_text(self) -> AsyncIterator[str]:
            yield 'data: {"choices":[{"delta":{"content":"partial"}}]}\n\n'
            started.set()
            await never.wait()

    def fake_stream(self, method, url, **kwargs):
        return _FakeStreamContext(BlockingResponse([]))

    monkeypatch.setattr(httpx.AsyncClient, "stream", fake_stream)
    with trace.collect_trace_calls(force=True) as call_ids:
        task = asyncio.create_task(client._post_stream_sse("http://x", {}, {}))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    detail = store.get_call(call_ids[0])
    assert detail is not None
    assert detail["state"] == "error"
    assert detail["error_type"] == "CancelledError"
    assert "partial" in detail["response_raw_text"]


def _chunked(text: str, size: int) -> list[str]:
    return [text[i : i + size] for i in range(0, len(text), size)]


def test_capture_roundtrip_across_chunk_boundaries():
    """任意切分下 text() 精确还原原文：CRLF 跨块、裸 CR、多行块。

    全部块喂完（不在 done 处提前断流），行尾悬空 \\r 在下一块到达后
    消歧。done 行后的收尾空行消费由性能测试与端到端测试另行覆盖。
    """
    raw = (
        'data: {"a":1}\r\n'
        "\r\n"
        'event: x\ndata: {"b":2}\n'
        "\n"
        "data: [DONE]\r\n"
    )
    for size in range(1, 12):
        capture = _SSETextCapture()
        done = False
        for chunk in _chunked(raw, size):
            if capture.feed(chunk):
                done = True
        assert done, f"size={size}"
        assert capture.text() == raw, f"size={size}"


def test_capture_bare_cr_line_endings():
    """行尾悬空 \\r 等下一块消歧：后随非 \\n 即按裸 CR 断行。"""
    capture = _SSETextCapture()
    assert capture.feed('data: {"a":1}\r') is False
    assert capture.feed('data: [DONE]\r\n') is True
    assert capture.text() == 'data: {"a":1}\rdata: [DONE]\r\n'


def test_capture_giant_data_line_stays_fast():
    """性能回归守卫：MB 级单 data 行分块吞噬必须远低于秒级。

    逐字符/全量重扫实现（旧版）在 4KB 块下需要数十秒纯 CPU；扫描偏移
    实现为毫秒级。10s 上限给慢 CI 留了三个数量级的裕量，仍远低于旧实现。
    """
    raw = 'data: {"payload":"' + "x" * 2_000_000 + '"}\n\n' + "data: [DONE]\n\n"
    capture = _SSETextCapture()
    started = time.perf_counter()
    done = False
    for chunk in _chunked(raw, 4096):
        if capture.feed(chunk):
            done = True
            break
    elapsed = time.perf_counter() - started
    assert done
    assert capture.text() == raw
    assert elapsed < 10.0, (
        f"capture took {elapsed:.2f}s for a 2MB line"
        "（扫描偏移实现应为毫秒级，超时说明退化为逐字符/全量重扫）"
    )


async def test_sse_stream_split_crlf_chunks_end_to_end(client, monkeypatch):
    """真实入口下 CRLF 被切断在任意块边界的流仍正确折叠。"""
    body = (
        'data: {"choices":[{"delta":{"content":"he"}}]}\r'
        "\n"
        "\r"
        "\n"
        'data: {"choices":[{"delta":{"content":"y"}}]}\r\n'
        "\r\n"
        "data: [DONE]\r\n"
        "\r\n"
    )
    response = _FakeStreamResponse(_chunked(body, 5))

    def fake_stream(self, method, url, **kwargs):
        return _FakeStreamContext(response)

    monkeypatch.setattr(httpx.AsyncClient, "stream", fake_stream)
    events = await client._post_stream_sse("http://x", {}, {})
    contents = [e["choices"][0]["delta"]["content"] for e in events]
    assert contents == ["he", "y"]


async def test_stream_cancelled_during_post_stream_trace_finishes_pending_trace(
    client, monkeypatch, tmp_path
):
    """流结束后线程池窗口内的取消也必须关闭 trace（不得永久停在 pending）。

    事件同步确认解析线程已进入等待区，再取消外层请求并释放线程。
    """
    import quickquip.llm.provider.base as provider_base

    store = trace.LLMTraceStore(tmp_path / "trace.db")
    monkeypatch.setattr(trace, "trace_store", store)

    entered = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()

    def slow_measure(raw):
        loop.call_soon_threadsafe(entered.set)
        release.wait(timeout=5)
        return [], len(raw.encode("utf-8"))

    monkeypatch.setattr(provider_base, "_parse_sse_and_measure", slow_measure)
    _patch_stream(
        monkeypatch,
        ['data: {"choices":[{"delta":{"content":"hi"}}]}', "", "data: [DONE]", ""],
    )

    with trace.collect_trace_calls(force=True) as call_ids:
        task = asyncio.create_task(client._post_stream_sse("http://x", {}, {}))
        try:
            await asyncio.wait_for(entered.wait(), timeout=2)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            release.set()

    detail = store.get_call(call_ids[0])
    assert detail is not None
    assert detail["state"] == "error"
    assert detail["error_type"] == "CancelledError"


# ── OpenAI Responses strict SSE decoding & raw byte transport ──────────────


class _ChunkedByteStream(httpx.AsyncByteStream):
    """Yields raw UTF-8 bytes in fixed chunks with optional per-chunk delay or gate."""

    def __init__(
        self,
        raw_bytes: bytes,
        chunk_size: int = 5,
        *,
        delay_seconds: float = 0.0,
        hold_after_chunk: int | None = None,
        started: asyncio.Event | None = None,
        release: asyncio.Event | None = None,
    ):
        self._raw_bytes = raw_bytes
        self._chunk_size = max(1, chunk_size)
        self._delay_seconds = delay_seconds
        self._hold_after_chunk = hold_after_chunk
        self._started = started
        self._release = release

    async def __aiter__(self) -> AsyncIterator[bytes]:
        data = self._raw_bytes
        for idx, offset in enumerate(range(0, len(data), self._chunk_size)):
            if self._delay_seconds > 0:
                await asyncio.sleep(self._delay_seconds)
            yield data[offset : offset + self._chunk_size]
            if self._hold_after_chunk is not None and idx == self._hold_after_chunk:
                if self._started is not None:
                    self._started.set()
                if self._release is not None:
                    await self._release.wait()


def _make_responses_config(
    *, responses_profile: str = "codex-relay-hosted-tools"
) -> ProviderConfig:
    return protocol_only_config(
        ProviderConfig(
            id="test-resp",
            protocol="openai_responses",
            base_url="http://responses.test/v1",
            api_key_env="OPENAI_API_KEY",
            default_model="gpt-test",
            models=["gpt-test"],
            stream_enabled=True,
            responses_profile=responses_profile,
        )
    )


def _wire_sse(events: list[dict], *, sep: str = "\n", trailing_blank: bool = True) -> str:
    frames = [f"data: {json.dumps(event, ensure_ascii=False)}" for event in events]
    body = (sep + sep).join(frames)
    if trailing_blank:
        body += sep + sep
    return body


def _text_responses_events(text: str) -> list[dict]:
    msg = {
        "type": "message",
        "id": "msg_1",
        "role": "assistant",
        "status": "completed",
        "content": [{"type": "output_text", "text": text, "annotations": []}],
    }
    return [
        {"type": "response.created", "sequence_number": 0},
        {
            "type": "response.output_item.added",
            "sequence_number": 1,
            "output_index": 0,
            "item": msg,
        },
        {
            "type": "response.output_text.delta",
            "sequence_number": 2,
            "output_index": 0,
            "content_index": 0,
            "item_id": "msg_1",
            "delta": text,
        },
        {
            "type": "response.output_text.done",
            "sequence_number": 3,
            "output_index": 0,
            "content_index": 0,
            "item_id": "msg_1",
            "text": text,
        },
        {"type": "response.output_item.done", "sequence_number": 4, "output_index": 0, "item": msg},
        {
            "type": "response.completed",
            "sequence_number": 5,
            "response": {
                "id": "resp_1",
                "model": "gpt-test",
                "status": "completed",
                "output": [msg],
            },
        },
    ]


_REAL_ASYNC_CLIENT = httpx.AsyncClient


def _make_byte_transport_client(
    monkeypatch,
    stream_factory,
    *,
    responses_profile: str = "codex-relay-hosted-tools",
    retry_policy: RetryPolicy | None = None,
) -> tuple[OpenAIResponsesProviderClient, list[int]]:
    attempts: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(1)
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=stream_factory(),
            request=request,
        )

    transport = httpx.MockTransport(handler)

    def patched_async_client(*args, **kwargs):
        kwargs["transport"] = transport
        return _REAL_ASYNC_CLIENT(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", patched_async_client)
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    client = OpenAIResponsesProviderClient(
        _make_responses_config(responses_profile=responses_profile),
        retry_policy=retry_policy or RetryPolicy.disabled(),
    )
    return client, attempts


@pytest.mark.parametrize("sep", ["\n", "\r\n", "\r"])
@pytest.mark.parametrize("chunk_size", [1, 3, 7])
async def test_responses_sse_raw_bytes_unicode_separators_bom_and_line_endings(
    monkeypatch, sep, chunk_size
):
    """U+2028 / U+0085 inside JSON strings and leading UTF-8 BOM survive raw byte chunking."""
    text = "前段\u2028中段\u0085后段"
    raw = "\ufeff: keepalive comment" + sep + sep + _wire_sse(_text_responses_events(text), sep=sep)
    raw_bytes = raw.encode("utf-8")
    client, attempts = _make_byte_transport_client(
        monkeypatch, lambda: _ChunkedByteStream(raw_bytes, chunk_size=chunk_size)
    )
    req = LLMRequest(
        model="gpt-test",
        system_prompt="",
        messages=[LLMConversationMessage("user", "hi")],
        temperature=0.2,
        max_output_tokens=64,
    )
    response = await client.complete(req)
    assert response.text == text
    assert len(attempts) == 1


async def test_responses_sse_multiline_data_and_non_object_or_invalid_json_diagnostics(
    monkeypatch, caplog
):
    """Multi-line data joins with LF; invalid JSON or non-object records frame_invalid."""
    good_raw = (
        'data: {"type":"response.created",\n'
        'data: "sequence_number":0}\n\n'
        'data: {"type":"response.completed","sequence_number":1,\n'
        'data: "response":{"id":"r1","model":"gpt-test","status":"completed",\n'
        'data: "output":[{"type":"message","id":"m1","role":"assistant","status":"completed",'
        '"content":[{"type":"output_text","text":"ok"}]}]}}\n\n'
    )
    decoded = decode_responses_sse(good_raw)
    assert decoded.issues == ()
    assert len(decoded.events) == 2

    broken_string = decode_responses_sse('data: {"a":"x\ndata: y"}\n\n')
    assert len(broken_string.issues) == 1
    assert broken_string.issues[0].kind is SSEFrameErrorKind.INVALID_JSON

    non_obj_raw = (
        'data: ["SECRET_SENTINEL_ARRAY"]\n\n'
        + _wire_sse(_text_responses_events("ok"))
    ).encode("utf-8")
    caplog.set_level(logging.WARNING, logger="quickquip.llm.provider.openai_responses.stream")
    client, attempts = _make_byte_transport_client(
        monkeypatch, lambda: _ChunkedByteStream(non_obj_raw, chunk_size=4)
    )
    req = LLMRequest(
        model="gpt-test",
        system_prompt="",
        messages=[LLMConversationMessage("user", "hi")],
        temperature=0.2,
        max_output_tokens=64,
    )
    with pytest.raises(LLMProviderError) as exc:
        await client.complete(req)
    assert not exc.value.transport
    assert len(attempts) == 1
    assert "reason=frame_invalid" in caplog.text
    assert "frame_errors=1" in caplog.text
    assert "SECRET_SENTINEL_ARRAY" not in caplog.text


async def test_responses_sse_corrupted_frame_cannot_disappear_and_authorize_tool(
    monkeypatch, caplog
):
    """Broken JSON before response.completed blocks tool execution with zero handler calls."""
    fc = {
        "type": "function_call",
        "id": "fc_1",
        "call_id": "call_1",
        "name": "alpha",
        "arguments": '{"x":1}',
        "status": "completed",
    }
    completed = json.dumps(
        {
            "type": "response.completed",
            "sequence_number": 2,
            "response": {"id": "r1", "model": "gpt-test", "status": "completed", "output": [fc]},
        }
    )
    raw = (
        'data: {"type":"response.created","sequence_number":0}\n\n'
        'data: {"type":"response.function_call_arguments.done","arguments":"SECRET_BAD_FRAME\n\n'
        f"data: {completed}\n\n"
    ).encode("utf-8")

    caplog.set_level(logging.WARNING, logger="quickquip.llm.provider.openai_responses.stream")
    client, attempts = _make_byte_transport_client(
        monkeypatch, lambda: _ChunkedByteStream(raw, chunk_size=6)
    )
    registry = ToolRegistry()
    handler = AsyncMock(return_value="ok")
    spec = LLMToolSpec(
        name="alpha",
        description="Synthetic counting tool",
        input_schema={"type": "object", "properties": {"x": {"type": "integer"}}},
    )
    registry.register(spec, handler)
    req = LLMRequest(
        model="gpt-test",
        system_prompt="",
        messages=[LLMConversationMessage("user", "run tool")],
        tools=[spec],
        allow_tool_calls=True,
        temperature=0.2,
        max_output_tokens=64,
    )

    with pytest.raises(LLMProviderError) as exc:
        await run_tool_call_loop(
            provider=client.config,
            request=req,
            context=ToolExecutionContext(
                group_id="1", user_id="2", sender_name="Member",
                provider_id=client.config.id, model="gpt-test",
            ),
            build_provider_client=lambda _p: client,
            tool_registry=registry,
            runtime_config=RuntimeConfig(tool_max_rounds=2),
            logger=logging.getLogger(__name__),
            search_tool_name="search_web",
            search_failsafe_max_rounds=3,
            search_failsafe_max_calls_per_round=3,
        )

    assert not exc.value.transport
    assert len(attempts) == 1
    assert handler.await_count == 0
    assert "reason=frame_invalid" in caplog.text
    assert "SECRET_BAD_FRAME" not in caplog.text


@pytest.mark.parametrize(
    ("profile_id", "should_pass"),
    [
        ("openai-public", False),
        ("responses-plaintext-reasoning", False),
        ("codex-http-relay", True),
        ("codex-relay-hosted-tools", True),
    ],
)
async def test_responses_sse_unclosed_complete_tail_only_allowed_on_relay(
    monkeypatch, profile_id, should_pass
):
    """Complete JSON terminal without trailing blank line is relay-only; torn tail is transport."""
    raw = _wire_sse(_text_responses_events("尾帧测试"), trailing_blank=False).encode("utf-8")
    client, _ = _make_byte_transport_client(
        monkeypatch,
        lambda: _ChunkedByteStream(raw, chunk_size=11),
        responses_profile=profile_id,
    )
    req = LLMRequest(
        model="gpt-test",
        system_prompt="",
        messages=[LLMConversationMessage("user", "hi")],
        temperature=0.2,
        max_output_tokens=64,
    )
    if should_pass:
        response = await client.complete(req)
        assert response.text == "尾帧测试"
    else:
        with pytest.raises(LLMProviderError) as exc:
            await client.complete(req)
        assert not exc.value.transport


async def test_responses_sse_torn_tail_without_terminal_remains_transport_error(monkeypatch):
    raw = (
        'data: {"type":"response.created","sequence_number":0}\n\n'
        'data: {"type":"response.output_text.delta","delta":"half'
    ).encode("utf-8")
    client, _ = _make_byte_transport_client(
        monkeypatch, lambda: _ChunkedByteStream(raw, chunk_size=5)
    )
    req = LLMRequest(
        model="gpt-test",
        system_prompt="",
        messages=[LLMConversationMessage("user", "hi")],
        temperature=0.2,
        max_output_tokens=64,
    )
    with pytest.raises(LLMProviderError) as exc:
        await client.complete(req)
    assert exc.value.transport


async def test_responses_sse_done_stops_before_close(monkeypatch):
    """[DONE] returns promptly without waiting for EOF and ignores trailing bytes."""
    never = asyncio.Event()
    done_payload = (
        _wire_sse(_text_responses_events("快速结束")) + "data: [DONE]\n\n"
    ).encode("utf-8")
    client, _ = _make_byte_transport_client(
        monkeypatch,
        lambda: _ChunkedByteStream(
            done_payload, chunk_size=len(done_payload), hold_after_chunk=0, release=never
        ),
    )
    req = LLMRequest(
        model="gpt-test",
        system_prompt="",
        messages=[LLMConversationMessage("user", "hi")],
        temperature=0.2,
        max_output_tokens=64,
    )
    response = await asyncio.wait_for(client.complete(req), timeout=1.0)
    assert response.text == "快速结束"


async def test_responses_sse_slow_stream_and_long_line(monkeypatch):
    """Slow chunked stream with a 2 MiB single data line completes accurately and fast."""
    long_text = "A" * 2_000_000
    long_raw = _wire_sse(_text_responses_events(long_text)).encode("utf-8")
    client, _ = _make_byte_transport_client(
        monkeypatch, lambda: _ChunkedByteStream(long_raw, chunk_size=65536, delay_seconds=0.001)
    )
    req = LLMRequest(
        model="gpt-test",
        system_prompt="",
        messages=[LLMConversationMessage("user", "hi")],
        temperature=0.2,
        max_output_tokens=64,
    )
    started = time.perf_counter()
    response = await client.complete(req)
    assert len(response.text) == 2_000_000
    assert time.perf_counter() - started < 10.0


async def test_responses_sse_cancellation_closes_pending_trace(monkeypatch, tmp_path):
    """Mid-stream cancellation closes the pending HTTP trace with CancelledError."""
    store = trace.LLMTraceStore(tmp_path / "resp_trace.db")
    monkeypatch.setattr(trace, "trace_store", store)
    hit = asyncio.Event()
    stuck = asyncio.Event()
    partial_raw = b'data: {"type":"response.created","sequence_number":0}\n\n'
    client, _ = _make_byte_transport_client(
        monkeypatch,
        lambda: _ChunkedByteStream(
            partial_raw, chunk_size=len(partial_raw), hold_after_chunk=0, started=hit, release=stuck
        ),
    )
    req = LLMRequest(
        model="gpt-test",
        system_prompt="",
        messages=[LLMConversationMessage("user", "hi")],
        temperature=0.2,
        max_output_tokens=64,
    )
    with trace.collect_trace_calls(force=True) as call_ids:
        task = asyncio.create_task(client.complete(req))
        await asyncio.wait_for(hit.wait(), timeout=2.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    detail = store.get_call(call_ids[0])
    assert detail is not None
    assert detail["state"] == "error"
    assert detail["error_type"] == "CancelledError"
    assert "response.created" in detail["response_raw_text"]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("", []),
        ("single", ["single"]),
        ("\n", [""]),
        ("\r\n", [""]),
        ("\r", [""]),
        ("a\nb\n", ["a", "b"]),
        ("a\r\nb\r\n", ["a", "b"]),
        ("a\rb\r", ["a", "b"]),
        ("a\r\r\nb\n\r\nc\r\n\rd", ["a", "", "b", "", "c", "", "d"]),
        ("first\rmiddle\nlast", ["first", "middle", "last"]),
        ("first\nmiddle\rlast", ["first", "middle", "last"]),
        ("u\u2028v\u0085w\x0bx\x0cy\u2029z\n", ["u\u2028v\u0085w\x0bx\x0cy\u2029z"]),
    ],
)
def test_responses_sse_iter_lines_strict_delimiter_matrix(raw, expected):
    """Line splitter handles LF, CRLF, bare CR, and mixed sequences without Unicode splitting."""
    assert list(_iter_sse_lines(raw)) == expected


@pytest.mark.parametrize("sep", ["\n", "\r", "\r\n"])
def test_responses_sse_many_short_lines_stays_linear(sep):
    """Regression guard: many short lines (LF, CR, CRLF, mixed) must scan in linear time.

    Rescanning the tail for a missing CR or LF on every line causes quadratic blowup
    on long pure-LF or pure-CR streams; cached delimiter positions keep 20k lines
    in single-digit milliseconds.
    """
    short_line = 'data: {"type":"response.output_text.delta","sequence_number":1,"delta":"x"}'
    line_count = 20_000
    raw = (short_line + sep) * line_count

    started = time.perf_counter()
    split_count = sum(1 for _ in _iter_sse_lines(raw))
    elapsed = time.perf_counter() - started
    assert split_count == line_count
    assert elapsed < 1.0, (
        f"_iter_sse_lines took {elapsed:.3f}s for {line_count} lines (sep={sep!r}); "
        "expected linear single-pass scanning"
    )

    # Also verify full decode_responses_sse on 4,000 events (8,000 lines), including
    # a stream that mixes a single trailing CR into an otherwise pure-LF payload.
    event_count = 4_000
    stream_text = (short_line + sep + sep) * event_count
    if sep == "\n":
        stream_text = stream_text[:-1] + "\r"
    started = time.perf_counter()
    decoded = decode_responses_sse(stream_text)
    decode_elapsed = time.perf_counter() - started
    assert len(decoded.events) == event_count
    assert decoded.issues == ()
    assert decode_elapsed < 2.0, (
        f"decode_responses_sse took {decode_elapsed:.3f}s for {event_count} events (sep={sep!r})"
    )
