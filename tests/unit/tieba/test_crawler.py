"""贴吧内容提取、浏览器锁与登录态注入测试。"""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from filelock import FileLock

from plugins.tieba_service import TiebaConfig
from quickquip.tieba.crawler import TiebaCrawler
from quickquip.tieba.errors import TiebaServiceError


@pytest.fixture
def crawler(tmp_path: Path) -> TiebaCrawler:
    config = TiebaConfig(
        enabled=True,
        sync_interval_seconds=900,
        max_pool_size=240,
        recent_sent_limit=30,
        detail_fetch_limit=18,
        random_avoid_recent=10,
        prefer_image_threads=True,
        browser_headless=True,
        browser_channel="",
        profile_dir=tmp_path / "profile",
        crawler_profile_dir=tmp_path / "crawler_profile",
        state_path=tmp_path / "storage_state.json",
        store_path=tmp_path / "pool.db",
        forum_keyword="测试",
        forum_keywords=("测试",),
    )
    return TiebaCrawler(config)


class TestIsChallengePage:
    def test_recognizes_captcha_markers(self, crawler: TiebaCrawler):
        assert crawler.is_challenge_page("百度安全验证", "", "") is True
        assert crawler.is_challenge_page("", "请完成 seccaptcha 验证", "") is True
        assert crawler.is_challenge_page("", "", "https://.../bioc_options") is True
        assert crawler.is_challenge_page("账号安全", "", "") is True
        assert crawler.is_challenge_page("", "", "访问受限") is True

    def test_normal_page_not_flagged(self, crawler: TiebaCrawler):
        assert crawler.is_challenge_page(
            "测试吧", "正常内容", "https://tieba.baidu.com/f?kw=测试"
        ) is False


class TestExtractUrlsFromContent:
    def test_collects_text_and_images(self, crawler: TiebaCrawler):
        items = [
            {"type": 1, "text": "楼主说了几句话"},
            {"type": 3, "origin_src": "https://imgsrc.baidu.com/a.jpg"},
            {"type": 5, "src": "https://tiebapic.baidu.com/b.png"},
        ]
        text, images = crawler.extract_urls_from_content(items)
        assert "楼主说了几句话" in text
        assert images == ["https://imgsrc.baidu.com/a.jpg", "https://tiebapic.baidu.com/b.png"]

    def test_filters_portrait_emoticons_link_and_off_domain(self, crawler: TiebaCrawler):
        items = [
            {"type": 3, "origin_src": "https://tb.himg.baidu.com/sys/portrait/item/abc"},
            {"type": 3, "origin_src": "https://imgsrc.baidu.com/emoticon/1.png"},
            {"type": 3, "link": "https://imgsrc.baidu.com/should-not-use-link.jpg"},
            {"type": 3, "origin_src": "https://evil.example/real.jpg"},
            {"type": 0, "origin_src": "https://imgsrc.baidu.com/not-image-type.jpg"},
            {"type": 3, "origin_src": "https://imgsrc.baidu.com/real.jpg"},
            {"type": None, "origin_src": None},
        ]
        _, images = crawler.extract_urls_from_content(items)
        assert images == ["https://imgsrc.baidu.com/real.jpg"]

    def test_deduplicates_identical_urls(self, crawler: TiebaCrawler):
        items = [
            {"type": 3, "origin_src": "https://imgsrc.baidu.com/dup.jpg"},
            {"type": 3, "src": "https://imgsrc.baidu.com/dup.jpg"},
        ]
        _, images = crawler.extract_urls_from_content(items)
        assert images == ["https://imgsrc.baidu.com/dup.jpg"]

    def test_ignores_non_http_urls(self, crawler: TiebaCrawler):
        items = [{"type": 3, "origin_src": "data:image/png;base64,AAA"}]
        _, images = crawler.extract_urls_from_content(items)
        assert images == []

    def test_extract_thread_detail_handles_none_fields_and_filters_images(
        self, crawler: TiebaCrawler
    ):
        data = {
            "thread": {
                "id": "456",
                "title": None,
                "thread_share_link": None,
                "author": None,
                "origin_thread_info": None,
                "video_info": {"thumbnail_url": "https://evil.example/thumb.jpg"},
                "t_share_img": "https://imgsrc.baidu.com/share.jpg",
            },
            "first_floor": {"content": None},
        }
        thread = crawler.extract_thread_detail_from_data(data, "回退标题", "测试")
        assert thread is not None
        assert thread.title == "回退标题"
        assert thread.image_urls == ["https://imgsrc.baidu.com/share.jpg"]


def _thread_data(share_link: str) -> dict:
    return {
        "thread": {
            "id": "123",
            "title": "标题",
            "thread_share_link": share_link,
            "author": {"name_show": "作者"},
        },
        "first_floor": {"content": [{"type": 0, "text": "正文"}]},
    }


class TestThreadUrlNormalization:
    def test_http_and_https_links_kept(self, crawler: TiebaCrawler):
        for link in ("https://tieba.baidu.com/p/123", "http://tieba.baidu.com/p/123"):
            thread = crawler.extract_thread_detail_from_data(_thread_data(link), "回退", "测试")
            assert thread is not None
            assert thread.thread_url == link

    def test_non_http_scheme_dropped_to_canonical_url(self, crawler: TiebaCrawler):
        thread = crawler.extract_thread_detail_from_data(
            _thread_data("javascript:alert(1)"), "回退", "测试"
        )
        assert thread is not None
        assert thread.thread_url == "https://tieba.baidu.com/p/123"

    def test_empty_link_falls_back_to_canonical_url(self, crawler: TiebaCrawler):
        thread = crawler.extract_thread_detail_from_data(_thread_data("  "), "回退", "测试")
        assert thread is not None
        assert thread.thread_url == "https://tieba.baidu.com/p/123"


async def test_collect_threads_fails_when_profile_locked(
    crawler: TiebaCrawler, monkeypatch
) -> None:
    """While the browser lock is held by another instance, collect_threads fails
    fast instead of opening a second Chromium against the same persistent profile.

    Guards the shared-user_data_dir regression: bot and web-admin (or a concurrent
    in-process caller) must not launch Chromium simultaneously against the same
    profile dir (issue #80, PR #92 review).
    """
    monkeypatch.setattr(crawler, "playwright_ready", lambda: True)
    held = FileLock(crawler._browser_lock_path)
    held.acquire(timeout=0)
    try:
        with pytest.raises(TiebaServiceError, match="采集进行中"):
            await crawler.collect_threads("测试")
    finally:
        held.release()


async def test_collect_threads_launch_kwargs_omit_storage_state_and_inject_cookies(
    crawler: TiebaCrawler, monkeypatch
) -> None:
    """launch_persistent_context must NOT receive storage_state (it raises
    TypeError — the v1.10.1 bug); cookies from storage_state.json must be
    injected via add_cookies instead."""
    cookies = [{"name": "BDUSS", "value": "x", "domain": "tieba.baidu.com", "path": "/"}]
    crawler.config.state_path.parent.mkdir(parents=True, exist_ok=True)
    crawler.config.state_path.write_text(
        json.dumps({"cookies": cookies, "origins": []}), encoding="utf-8"
    )

    captured: dict = {}
    mock_context = AsyncMock()
    mock_context.pages = []
    mock_context.new_page = AsyncMock(return_value=AsyncMock())

    def _capture(**kwargs):
        captured.update(kwargs)
        return mock_context

    mock_playwright = MagicMock()
    mock_playwright.chromium.launch_persistent_context = AsyncMock(side_effect=_capture)
    mock_playwright.stop = AsyncMock()

    class _FakeAsyncPlaywright:
        async def start(self):
            return mock_playwright

    monkeypatch.setattr("quickquip.tieba.crawler.async_playwright", _FakeAsyncPlaywright)
    # empty feed -> extract_forum_links returns [] -> raises before any crawling,
    # but only after cookies are injected
    monkeypatch.setattr(
        crawler, "load_forum_feed_data", AsyncMock(return_value={"page_data": {"feed_list": []}})
    )

    with pytest.raises(TiebaServiceError, match="未在贴吧首页提取到帖子链接"):
        await crawler.collect_threads("测试")

    assert "storage_state" not in captured
    assert captured["user_data_dir"] == str(crawler.config.crawler_profile_dir)
    assert any("disk-cache-size" in a for a in captured["args"])
    assert "--disable-dev-shm-usage" in captured["args"]
    mock_context.add_cookies.assert_awaited_once_with(cookies)
    mock_playwright.stop.assert_awaited_once()


async def test_collect_threads_skips_add_cookies_when_no_state_file(
    crawler: TiebaCrawler, monkeypatch
) -> None:
    """When storage_state.json is absent, add_cookies is not called."""
    assert not crawler.config.state_path.exists()

    mock_context = AsyncMock()
    mock_context.pages = []
    mock_context.new_page = AsyncMock(return_value=AsyncMock())
    mock_playwright = MagicMock()
    mock_playwright.chromium.launch_persistent_context = AsyncMock(return_value=mock_context)
    mock_playwright.stop = AsyncMock()

    class _FakeAsyncPlaywright:
        async def start(self):
            return mock_playwright

    monkeypatch.setattr("quickquip.tieba.crawler.async_playwright", _FakeAsyncPlaywright)
    monkeypatch.setattr(
        crawler, "load_forum_feed_data", AsyncMock(return_value={"page_data": {"feed_list": []}})
    )

    with pytest.raises(TiebaServiceError, match="未在贴吧首页提取到帖子链接"):
        await crawler.collect_threads("测试")

    mock_context.add_cookies.assert_not_awaited()


async def test_collect_threads_route_filter_and_page_recycle_and_lock_release(
    crawler: TiebaCrawler, monkeypatch
) -> None:
    """Route filter blocks images/media/font and off-Baidu hosts; pages recycle
    every 20 threads; browser lock is always released even on close/stop failure."""
    registered_handler = None
    pages_created = []

    def make_page():
        page = AsyncMock()

        async def _route(_pattern, handler):
            nonlocal registered_handler
            registered_handler = handler

        page.route = AsyncMock(side_effect=_route)
        pages_created.append(page)
        return page

    mock_context = AsyncMock()
    mock_context.pages = []
    mock_context.new_page = AsyncMock(side_effect=lambda: make_page())
    mock_context.close = AsyncMock(side_effect=RuntimeError("close hung"))
    mock_playwright = MagicMock()
    mock_playwright.chromium.launch_persistent_context = AsyncMock(return_value=mock_context)
    mock_playwright.stop = AsyncMock(side_effect=RuntimeError("stop hung"))

    class _FakeAsyncPlaywright:
        async def start(self):
            return mock_playwright

    monkeypatch.setattr("quickquip.tieba.crawler.async_playwright", _FakeAsyncPlaywright)
    feed = {
        "page_data": {
            "feed_list": [
                {
                    "feed": {
                        "business_info_map": {
                            "thread_id": str(i),
                            "title": f"T{i}",
                        }
                    }
                }
                for i in range(25)
            ]
        }
    }
    monkeypatch.setattr(crawler, "load_forum_feed_data", AsyncMock(return_value=feed))
    monkeypatch.setattr(
        crawler,
        "load_thread_data",
        AsyncMock(
            return_value={
                "thread": {"id": "1", "title": "ok", "author": {"name_show": "u"}},
                "first_floor": {"content": [{"type": 0, "text": "body"}]},
            }
        ),
    )

    threads = await crawler.collect_threads("测试", limit=25)
    assert len(threads) == 25
    assert len(pages_created) == 2  # initial page + recycle at index 20
    pages_created[0].close.assert_awaited_once()

    # Verify lock released even though context.close() and playwright.stop() raised.
    probe_lock = FileLock(crawler._browser_lock_path)
    probe_lock.acquire(timeout=0)
    probe_lock.release()

    # Verify route filter behavior.
    assert registered_handler is not None
    for resource_type, url, should_allow in (
        ("document", "https://tieba.baidu.com/f?kw=test", True),
        ("xhr", "https://tieba.baidu.com/c/f/frs/page_pc", True),
        ("script", "https://tb1.bdstatic.com/app.js", True),
        ("image", "https://imgsrc.baidu.com/a.jpg", False),
        ("media", "https://tieba.baidu.com/v.mp4", False),
        ("font", "https://tb1.bdstatic.com/f.woff2", False),
        ("script", "https://evil.example/tracker.js", False),
        ("document", "file:///etc/passwd", False),
    ):
        route = AsyncMock()
        route.request = MagicMock(resource_type=resource_type, url=url)
        await registered_handler(route)
        if should_allow:
            route.continue_.assert_awaited_once()
            route.abort.assert_not_awaited()
        else:
            route.abort.assert_awaited_once()
            route.continue_.assert_not_awaited()


async def test_load_forum_feed_data_detects_challenge_on_timeout_and_avoids_none_strings(
    crawler: TiebaCrawler,
) -> None:
    from quickquip.tieba.errors import TiebaLoginRequiredError

    class _ExpectCtx:
        async def __aenter__(self):
            raise TimeoutError("waiting for response timed out")

        async def __aexit__(self, *exc):
            return False

    page = AsyncMock()
    page.expect_response = MagicMock(return_value=_ExpectCtx())
    page.title = AsyncMock(return_value="百度安全验证")
    page.content = AsyncMock(return_value="seccaptcha")
    page.url = "https://wappass.baidu.com/static/captcha/tuxing.html"

    with pytest.raises(TiebaLoginRequiredError):
        await crawler.load_forum_feed_data(page, "测试")

    # R188: JSON null thread_id / title must not turn into "None".
    links = crawler.extract_forum_links(
        {
            "page_data": {
                "feed_list": [
                    {"feed": {"business_info_map": {"thread_id": None, "title": "t"}}},
                    {"feed": {"business_info_map": {"thread_id": "123", "title": None}}},
                    {"feed": {"business_info_map": {"thread_id": "456", "title": "正常"}}},
                ]
            }
        }
    )
    assert [item["tid"] for item in links] == ["456"]

    # R188: error_msg: None must not appear as "None" in error message.
    class _ErrResp:
        async def text(self):
            return json.dumps({"error_code": 9, "error_msg": None})

    class _OkExpectCtx:
        def __init__(self):
            self.value = self._get_value()

        async def _get_value(self):
            return _ErrResp()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    page_err = AsyncMock()
    page_err.expect_response = MagicMock(return_value=_OkExpectCtx())
    page_err.title = AsyncMock(return_value="测试吧")
    page_err.content = AsyncMock(return_value="ok")
    page_err.url = "https://tieba.baidu.com/f?kw=测试"
    with pytest.raises(TiebaServiceError) as err_exc:
        await crawler.load_forum_feed_data(page_err, "测试")
    assert "None" not in str(err_exc.value)

    # Nit 5: load_thread_data checks challenge page on expect_response failure.
    with pytest.raises(TiebaLoginRequiredError):
        await crawler.load_thread_data(page, "https://tieba.baidu.com/p/123")


async def test_collect_threads_stops_playwright_and_releases_lock_on_close_cancel(
    crawler: TiebaCrawler, monkeypatch
) -> None:
    import asyncio

    mock_context = AsyncMock()
    mock_context.pages = []
    mock_context.new_page = AsyncMock(return_value=AsyncMock())
    mock_context.close = AsyncMock(side_effect=asyncio.CancelledError)
    mock_playwright = MagicMock()
    mock_playwright.chromium.launch_persistent_context = AsyncMock(return_value=mock_context)
    mock_playwright.stop = AsyncMock()

    class _FakeAsyncPlaywright:
        async def start(self):
            return mock_playwright

    monkeypatch.setattr("quickquip.tieba.crawler.async_playwright", _FakeAsyncPlaywright)
    monkeypatch.setattr(
        crawler, "load_forum_feed_data", AsyncMock(return_value={"page_data": {"feed_list": []}})
    )

    with pytest.raises(asyncio.CancelledError):
        await crawler.collect_threads("测试")

    mock_playwright.stop.assert_awaited_once()
    probe_lock = FileLock(crawler._browser_lock_path)
    probe_lock.acquire(timeout=0)
    probe_lock.release()
