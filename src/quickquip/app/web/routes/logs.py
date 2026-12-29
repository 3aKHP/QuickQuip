from __future__ import annotations

import asyncio
from collections import deque
import hashlib
import json
from pathlib import Path
import re
import threading
import time

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response, StreamingResponse

from quickquip.app.web import auth
from quickquip.common.paths import LOGS_DIR
from quickquip.llm.provider import trace_store

router = APIRouter()

_LOGS_DIR = LOGS_DIR
_LOG_FILE_RE = re.compile(r"^quickquip_\d{4}-\d{2}-\d{2}\.log$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_STREAM_POLL_SECONDS = 1.0
_STREAM_HEARTBEAT_SECONDS = 20.0
_STREAM_SESSION_RECHECK_SECONDS = 10.0
_STREAM_MAX_DURATION_SECONDS = 3600.0
_MAX_SSE_STREAMS_PER_SESSION = 4
_MAX_SSE_STREAMS_GLOBAL = 16
_MAX_TAIL_LINES = 500

_sse_slots_lock = threading.Lock()
_sse_active_global = 0
_sse_active_by_session: dict[str, int] = {}


def _sse_slot_key(session_id: str) -> str:
    if not session_id:
        return ""
    return hashlib.sha256(session_id.encode("utf-8")).hexdigest()


def _acquire_sse_slot(slot_key: str) -> _SseSlotLease:
    """占用一个 SSE 流并发槽位；超过每会话或全局上限时返回 429。"""
    global _sse_active_global
    with _sse_slots_lock:
        if _sse_active_global >= _MAX_SSE_STREAMS_GLOBAL:
            raise HTTPException(status_code=429, detail="too many active event streams")
        if slot_key:
            current = _sse_active_by_session.get(slot_key, 0)
            if current >= _MAX_SSE_STREAMS_PER_SESSION:
                raise HTTPException(
                    status_code=429,
                    detail="too many active event streams for this session",
                )
            _sse_active_by_session[slot_key] = current + 1
        _sse_active_global += 1
    return _SseSlotLease(slot_key)


def _release_sse_slot(slot_key: str) -> None:
    """释放一个已占用的 SSE 流并发槽位。"""
    global _sse_active_global
    with _sse_slots_lock:
        if _sse_active_global > 0:
            _sse_active_global -= 1
        if slot_key:
            current = _sse_active_by_session.get(slot_key, 0)
            if current <= 1:
                _sse_active_by_session.pop(slot_key, None)
            else:
                _sse_active_by_session[slot_key] = current - 1


class _SseSlotLease:
    """幂等的 SSE 并发槽位租约，防止响应头发送前取消导致永久泄漏。"""

    def __init__(self, slot_key: str) -> None:
        self._slot_key = slot_key
        self._released = False

    def release(self) -> None:
        with _sse_slots_lock:
            if self._released:
                return
            self._released = True
            global _sse_active_global
            if _sse_active_global > 0:
                _sse_active_global -= 1
            if self._slot_key:
                current = _sse_active_by_session.get(self._slot_key, 0)
                if current <= 1:
                    _sse_active_by_session.pop(self._slot_key, None)
                else:
                    _sse_active_by_session[self._slot_key] = current - 1

    def __del__(self) -> None:
        if not getattr(self, "_released", True):
            self.release()


class _TrackedStreamingResponse(StreamingResponse):
    """在 ASGI 发送全周期内托管 SSE 槽位租约并在退出时关闭迭代器。"""

    def __init__(self, content, *, lease: _SseSlotLease, **kwargs) -> None:
        super().__init__(content, **kwargs)
        self._lease = lease

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            aclose = getattr(self.body_iterator, "aclose", None)
            if callable(aclose):
                try:
                    await aclose()
                except Exception:
                    pass
            self._lease.release()


async def _should_close_for_session(session_id: str, last_check: float) -> tuple[bool, float]:
    if not session_id:
        return False, last_check
    now = time.monotonic()
    if now - last_check < _STREAM_SESSION_RECHECK_SECONDS:
        return False, last_check
    active = await asyncio.to_thread(auth.is_session_active, session_id)
    return (not active), now


def _list_log_files() -> list[Path]:
    if not _LOGS_DIR.exists():
        return []
    files = [
        path
        for path in _LOGS_DIR.iterdir()
        if path.is_file() and _LOG_FILE_RE.match(path.name)
    ]
    return sorted(files, key=lambda path: path.name, reverse=True)


def _latest_log_file() -> Path | None:
    files = _list_log_files()
    return files[0] if files else None


def _resolve_log_path(name: str) -> Path:
    if not _LOG_FILE_RE.match(name):
        raise HTTPException(status_code=422, detail="invalid log file name")
    path = _LOGS_DIR / name
    if not path.is_file():
        raise HTTPException(status_code=404, detail="log file not found")
    return path


def _tail_lines(path: Path, limit: int) -> list[str]:
    buffer: deque[str] = deque(maxlen=max(1, min(limit, _MAX_TAIL_LINES)))
    with path.open("r", encoding="utf-8", errors="replace") as f:
        for raw_line in f:
            buffer.append(raw_line.rstrip("\r\n"))
    return list(buffer)


def _encode_sse_data(payload: str) -> str:
    return "".join(f"data: {line}\n" for line in payload.splitlines() or [""]) + "\n"


def _parse_log_cursor(raw: str) -> tuple[str, int] | None:
    if ":" not in raw:
        return None
    name, offset_text = raw.rsplit(":", 1)
    if (
        not _LOG_FILE_RE.match(name)
        or not offset_text
        or not offset_text.isascii()
        or not offset_text.isdigit()
        or len(offset_text) > 18
    ):
        return None
    return name, int(offset_text)


def _read_log_chunk(path: Path, offset: int) -> tuple[str, int]:
    try:
        size = path.stat().st_size
        if offset > size:
            offset = 0
        with path.open("r", encoding="utf-8", errors="replace") as f:
            f.seek(offset)
            chunk = f.read()
            return chunk, f.tell()
    except OSError:
        return "", offset


def _stream_log_lines(request: Request, tail: int) -> StreamingResponse:
    resume_cursor = _parse_log_cursor(request.headers.get("last-event-id", "").strip())
    session_id = str(getattr(request.state, "admin_session_id", "") or "")
    slot_key = _sse_slot_key(session_id)
    lease = _acquire_sse_slot(slot_key)

    async def event_stream():
        nonlocal resume_cursor
        current_path: Path | None = None
        offset = 0
        sent_initial = False
        started_at = time.monotonic()
        last_heartbeat = started_at
        last_session_check = started_at

        try:
            while not await request.is_disconnected():
                if time.monotonic() - started_at >= _STREAM_MAX_DURATION_SECONDS:
                    return
                expired, last_session_check = await _should_close_for_session(
                    session_id, last_session_check
                )
                if expired:
                    yield "event: session_expired\ndata: {}\n\n"
                    return

                latest = await asyncio.to_thread(_latest_log_file)
                if latest != current_path:
                    current_path = latest
                    offset = 0
                    sent_initial = False
                    if current_path is not None:
                        expired, last_session_check = await _should_close_for_session(
                            session_id, last_session_check
                        )
                        if expired:
                            yield "event: session_expired\ndata: {}\n\n"
                            return
                        yield f"event: file\ndata: {current_path.name}\n\n"
                        if resume_cursor and resume_cursor[0] == current_path.name:
                            offset = resume_cursor[1]
                            sent_initial = True
                            resume_cursor = None

                if current_path is None or not current_path.exists():
                    if time.monotonic() - last_heartbeat >= _STREAM_HEARTBEAT_SECONDS:
                        yield ": heartbeat\n\n"
                        last_heartbeat = time.monotonic()
                    await asyncio.sleep(_STREAM_POLL_SECONDS)
                    continue

                if not sent_initial:
                    lines = await asyncio.to_thread(_tail_lines, current_path, tail)
                    expired, last_session_check = await _should_close_for_session(
                        session_id, last_session_check
                    )
                    if expired:
                        yield "event: session_expired\ndata: {}\n\n"
                        return
                    try:
                        offset = current_path.stat().st_size
                    except OSError:
                        offset = 0
                    for idx, line in enumerate(lines):
                        prefix = (
                            f"id: {current_path.name}:{offset}\n" if idx == len(lines) - 1 else ""
                        )
                        yield f"{prefix}{_encode_sse_data(line)}"
                    sent_initial = True
                    last_heartbeat = time.monotonic()
                    continue

                chunk, next_offset = await asyncio.to_thread(_read_log_chunk, current_path, offset)
                offset = next_offset

                if chunk:
                    expired, last_session_check = await _should_close_for_session(
                        session_id, last_session_check
                    )
                    if expired:
                        yield "event: session_expired\ndata: {}\n\n"
                        return
                    chunk_lines = chunk.splitlines()
                    for idx, line in enumerate(chunk_lines):
                        prefix = (
                            f"id: {current_path.name}:{offset}\n"
                            if idx == len(chunk_lines) - 1
                            else ""
                        )
                        yield f"{prefix}{_encode_sse_data(line)}"
                    last_heartbeat = time.monotonic()
                    continue

                if time.monotonic() - last_heartbeat >= _STREAM_HEARTBEAT_SECONDS:
                    yield ": heartbeat\n\n"
                    last_heartbeat = time.monotonic()
                await asyncio.sleep(_STREAM_POLL_SECONDS)
        finally:
            lease.release()

    try:
        return _TrackedStreamingResponse(
            event_stream(),
            lease=lease,
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
    except Exception:
        lease.release()
        raise


def _encode_trace_sse(entry: dict[str, object]) -> str:
    event_id = int(entry["event_id"])
    payload = json.dumps(entry, ensure_ascii=False, separators=(",", ":"))
    return f"id: {event_id}\n{_encode_sse_data(payload)}"


def _stream_trace_calls(request: Request, after_event_id: int | None) -> StreamingResponse:
    session_id = str(getattr(request.state, "admin_session_id", "") or "")
    slot_key = _sse_slot_key(session_id)
    lease = _acquire_sse_slot(slot_key)

    async def event_stream():
        cursor = after_event_id
        started_at = time.monotonic()
        last_heartbeat = started_at
        last_session_check = started_at

        try:
            while not await request.is_disconnected():
                if time.monotonic() - started_at >= _STREAM_MAX_DURATION_SECONDS:
                    return
                expired, last_session_check = await _should_close_for_session(
                    session_id, last_session_check
                )
                if expired:
                    yield "event: session_expired\ndata: {}\n\n"
                    return

                events = await asyncio.to_thread(
                    trace_store.list_events,
                    after_event_id=cursor,
                    limit=200,
                )
                if events:
                    expired, last_session_check = await _should_close_for_session(
                        session_id, last_session_check
                    )
                    if expired:
                        yield "event: session_expired\ndata: {}\n\n"
                        return
                    for event in events:
                        cursor = int(event["event_id"])
                        yield _encode_trace_sse(event)
                    last_heartbeat = time.monotonic()
                    continue

                if time.monotonic() - last_heartbeat >= _STREAM_HEARTBEAT_SECONDS:
                    yield ": heartbeat\n\n"
                    last_heartbeat = time.monotonic()
                await asyncio.sleep(_STREAM_POLL_SECONDS)
        finally:
            lease.release()

    try:
        return _TrackedStreamingResponse(
            event_stream(),
            lease=lease,
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
    except Exception:
        lease.release()
        raise


@router.get("/logs")
def list_logs():
    files = _list_log_files()
    current_name = files[0].name if files else None
    return {
        "current_file": current_name,
        "files": [
            {
                "name": path.name,
                "size": path.stat().st_size,
                "mtime": int(path.stat().st_mtime),
                "is_current": path.name == current_name,
            }
            for path in files
        ],
    }


@router.get("/logs/files/{name}/tail")
def get_log_tail(name: str, lines: int = Query(default=200, ge=1, le=_MAX_TAIL_LINES)):
    path = _resolve_log_path(name)
    return {
        "name": path.name,
        "lines": _tail_lines(path, lines),
        "size": path.stat().st_size,
        "mtime": int(path.stat().st_mtime),
    }


@router.get("/logs/files/{name}/download")
def download_log_file(name: str):
    path = _resolve_log_path(name)
    return FileResponse(path, media_type="text/plain", filename=path.name)


@router.get("/logs/stream")
def stream_logs(request: Request, tail: int = Query(default=200, ge=1, le=_MAX_TAIL_LINES)):
    return _stream_log_lines(request, tail)


@router.get("/logs/trace/stream")
def stream_trace_logs(
    request: Request,
    after_event_id: int | None = Query(default=None, ge=0),
):
    """Stream lightweight Trace index events to the Web Admin client."""

    header_cursor = request.headers.get("last-event-id", "").strip()
    if header_cursor.isascii() and header_cursor.isdigit() and len(header_cursor) <= 18:
        after_event_id = max(after_event_id or 0, int(header_cursor))
    return _stream_trace_calls(request, after_event_id)


@router.get("/logs/trace/calls")
def list_trace_calls(
    limit: int = Query(default=50, ge=1, le=200),
    before_id: int | None = Query(default=None, ge=1),
):
    """List paginated Trace metadata without returning request or response bodies."""

    calls = trace_store.list_calls(limit=limit, before_id=before_id)
    return {
        "calls": calls,
        "next_before_id": int(calls[-1]["id"]) if len(calls) == limit else None,
    }


@router.get("/logs/trace/calls/{call_id}", dependencies=auth.sudo_dependencies)
def get_trace_call(call_id: str, restore: bool = False):
    """Load one Trace call, optionally splicing media blobs back in.

    默认返回含 ``[qq:blob sha256=... bytes=...]`` 占位符的文本（文本量小，
    前端不必渲染数 MB JSON）；``restore=true`` 时按 manifest 回拼并校验，
    返回字节级原始报文，重放验收场景直接可用。

    ``restore`` 刻意用普通默认值而不是 ``Query(default=False)``：后者在
    FastAPI 之外被直接调用时拿到的是 Query 对象（真值），会把默认路径走成
    restore 分支。普通 ``bool`` 默认值 FastAPI 同样按查询参数解析。
    """

    if not restore:
        entry = trace_store.get_call(call_id)
        if entry is None:
            raise HTTPException(status_code=404, detail="trace call not found")
        return entry
    try:
        entry = trace_store.restore_call(call_id)
    except ValueError as error:
        raise HTTPException(
            status_code=409, detail=f"trace restore failed: {error}"
        ) from error
    if entry is None:
        raise HTTPException(status_code=404, detail="trace call not found")
    return entry


@router.get("/logs/trace/blobs/{sha256}", dependencies=auth.sudo_dependencies)
def get_trace_blob(sha256: str):
    """Download one content-addressed media blob by its sha256 digest."""

    if not _SHA256_RE.fullmatch(sha256):
        raise HTTPException(status_code=422, detail="invalid blob digest")
    result = trace_store.download_blob(sha256)
    if result is None:
        raise HTTPException(status_code=404, detail="blob not found")
    data, _ = result
    return Response(
        content=data,
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": f'attachment; filename="{sha256}.bin"',
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox",
        },
    )
