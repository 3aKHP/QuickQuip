from __future__ import annotations

import json

from plugins.web_search import (
    SearchResponse,
    SearchResult,
    SearXNGSearchClient,
    SearXNGSearchError,
    format_search_response,
)
from quickquip.common.http_client import HttpResponse
import pytest


def test_format_search_response():
    reply = format_search_response(
        SearchResponse(
            query="QuickQuip",
            answer="这是一个 QQ 群聊机器人项目。",
            results=[
                SearchResult(
                    title="QuickQuip README",
                    url="https://example.test/quickquip",
                    content="QuickQuip 是一个基于 NoneBot2 的 QQ 群聊机器人。",
                )
            ],
        )
    )
    assert "联网搜索：QuickQuip" in reply
    assert "摘要：这是一个 QQ 群聊机器人项目。" in reply
    assert "https://example.test/quickquip" in reply


async def test_searxng_request_and_parse(monkeypatch):
    captured: list[tuple[str, str, dict]] = []

    async def fake_request(method, url, **kwargs):
        captured.append((method, url, kwargs))
        body = json.dumps(
            {
                "query": "QuickQuip",
                "results": [
                    {
                        "title": "QuickQuip README",
                        "url": "https://example.test/quickquip",
                        "content": "QuickQuip 是一个基于 NoneBot2 的 QQ 群聊机器人。",
                        "score": 0.9,
                    }
                ],
            }
        ).encode("utf-8")
        return HttpResponse(
            url=url,
            status_code=200,
            headers={"content-type": "application/json"},
            media_type="application/json",
            body=body,
        )

    monkeypatch.setattr("quickquip.search.web_search.arequest_upstream_bytes", fake_request)

    response = await SearXNGSearchClient(instance_url="http://127.0.0.1:8888").search(
        "QuickQuip", topic="news", max_results=2
    )

    assert captured
    method, url, kwargs = captured[0]
    assert method == "GET"
    assert kwargs["trust_env"] is False
    assert kwargs["max_bytes"] == 4 * 1024 * 1024
    assert "format=json" in url
    assert "categories=news" in url
    assert "q=QuickQuip" in url

    assert response == SearchResponse(
        query="QuickQuip",
        answer=None,
        results=[
            SearchResult(
                title="QuickQuip README",
                url="https://example.test/quickquip",
                content="QuickQuip 是一个基于 NoneBot2 的 QQ 群聊机器人。",
                score=0.9,
            )
        ],
        response_time=None,
        request_id=None,
    )


async def test_searxng_rejects_non_http_scheme():
    client = SearXNGSearchClient(instance_url="file:///etc/passwd")
    with pytest.raises(SearXNGSearchError):
        await client.search("test")
