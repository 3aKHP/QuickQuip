"""贴吧同步路由：POST 触发同步并回传 SSE 进度流，GET 不再可用（无副作用）。"""
from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from quickquip.app.web.routes import tieba


class _FakeTiebaService:
    def __init__(self):
        self.sync_calls: list[dict] = []

    async def sync_now(self, *, force, forum_keyword, on_progress):
        self.sync_calls.append({"force": force, "forum_keyword": forum_keyword})
        if on_progress:
            on_progress("▶ 开始同步")
            on_progress("✓ 同步完成")
        return {"results": [], "count": 0, "status": "ok", "message": ""}


@pytest.fixture
def service(monkeypatch):
    fake = _FakeTiebaService()
    monkeypatch.setattr("quickquip.app.message_pipeline.tieba_service", fake)
    return fake


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(tieba.router, prefix="/ops/api")
    with TestClient(app) as result:
        yield result


def test_post_triggers_sync_and_streams_progress(client, service):
    response = client.post("/ops/api/tieba/sync", params={"forum": "测试"})

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert "data: ▶ 开始同步" in response.text
    assert "data: [done]" in response.text
    assert service.sync_calls == [{"force": True, "forum_keyword": "测试"}]


def test_get_sync_route_does_not_exist(client, service):
    response = client.get("/ops/api/tieba/sync")

    assert response.status_code == 405
    assert service.sync_calls == []


def test_sync_queue_bounded_and_preserves_done_sentinel(client, monkeypatch):
    class _FloodTiebaService:
        async def sync_now(self, *, force, forum_keyword, on_progress):
            for i in range(tieba._SYNC_QUEUE_MAXSIZE + 50):
                on_progress(f"msg-{i}")
            return {"results": [], "count": 0, "status": "ok", "message": ""}

    monkeypatch.setattr("quickquip.app.message_pipeline.tieba_service", _FloodTiebaService())
    response = client.post("/ops/api/tieba/sync", params={"forum": "测试"})
    assert response.status_code == 200
    assert "data: [done]" in response.text
    assert f"data: msg-{tieba._SYNC_QUEUE_MAXSIZE + 49}" in response.text


@pytest.mark.asyncio
async def test_concurrent_sync_returns_409(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from fastapi import HTTPException

    started = asyncio.Event()
    release = asyncio.Event()

    class _SlowTiebaService:
        async def sync_now(self, *, force, forum_keyword, on_progress):
            started.set()
            await release.wait()
            return {"results": [], "count": 0, "status": "ok", "message": ""}

    monkeypatch.setattr("quickquip.app.message_pipeline.tieba_service", _SlowTiebaService())
    req = SimpleNamespace(state=SimpleNamespace(admin_session_id=""))
    await tieba.sync_tieba(req, forum="测试")
    await asyncio.wait_for(started.wait(), timeout=2.0)
    try:
        with pytest.raises(HTTPException) as exc_info:
            await tieba.sync_tieba(req, forum="测试")
        assert exc_info.value.status_code == 409
    finally:
        release.set()
        if tieba._active_sync_task is not None:
            await tieba._active_sync_task


def test_peek_route_requires_post(client, monkeypatch):
    from quickquip.tieba.store import TiebaThread

    class _PeekService:
        async def peek_random_thread(self, forum):
            return TiebaThread(
                tid="1",
                title="hello",
                thread_url="https://tieba.baidu.com/p/1",
                forum_keyword=forum,
            )

    monkeypatch.setattr("quickquip.app.message_pipeline.tieba_service", _PeekService())
    assert client.get("/ops/api/tieba/peek", params={"forum": "测试"}).status_code == 405
    resp = client.post("/ops/api/tieba/peek", params={"forum": "测试"})
    assert resp.status_code == 200
    assert resp.json()["tid"] == "1"
