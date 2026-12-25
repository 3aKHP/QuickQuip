from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from plugins.tieba_service import TiebaConfig, TiebaService
from plugins.tieba_store import TiebaStore, TiebaThread
from quickquip.tieba.formatting import build_thread_preview, format_sources, format_status


@pytest.fixture
def seeded_store(tmp_path: Path) -> TiebaStore:
    store = TiebaStore(tmp_path / "pool.db", max_threads=3, recent_sent_limit=3)
    store.record_sync_success(
        "测试",
        [
            TiebaThread(
                tid=str(100 + i),
                title=f"第{i + 1}条",
                thread_url=f"https://tieba.baidu.com/p/{100 + i}",
                main_post_text=f"主楼内容 {i}",
                fetched_at=i + 1,
            )
            for i in range(3)
        ],
        completed_at=10,
    )
    store.record_sync_success(
        "第二",
        [
            TiebaThread(
                tid="200",
                title="第二池第一条",
                thread_url="https://tieba.baidu.com/p/200",
                forum_keyword="第二",
                main_post_text="第二池内容",
                fetched_at=4,
            )
        ],
        completed_at=12,
    )
    store.record_sync_failure("第二", "需要登录", login_required=True, failed_at=20)
    return store


@pytest.fixture
def tieba_config(tmp_path: Path, seeded_store: TiebaStore) -> TiebaConfig:
    return TiebaConfig(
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
        forum_keywords=("测试", "第二"),
    )


def _forum_states(store: TiebaStore, forums: tuple[str, ...]):
    return [(forum, store.get_forum_state(forum)) for forum in forums]


def test_service_reads_existing_pool_before_explicit_load(tieba_config: TiebaConfig):
    service = TiebaService(config=tieba_config)
    assert service.store.forums == {}
    assert service.count_threads(("测试",)) == 3
    assert service.count_threads(("第二",)) == 1


async def test_interactive_login_preserves_other_store_updates(
    tieba_config: TiebaConfig, seeded_store: TiebaStore, monkeypatch: pytest.MonkeyPatch
):
    service = TiebaService(config=tieba_config)
    service.load()

    async def finish_login(forum: str) -> None:
        seeded_store.mark_sent("100", forum)
        seeded_store.record_sync_success("第三", [TiebaThread("300", "新帖", "https://example.com")])

    monkeypatch.setattr(service.crawler, "interactive_login", AsyncMock(side_effect=finish_login))
    await service.interactive_login()

    state = seeded_store.get_forum_state("第二")
    assert state is not None
    assert state.login_required is False
    assert state.last_error == ""
    assert state.last_sync_status == "login_required"
    assert list(seeded_store.get_forum_state("测试").recent_sent_ids) == ["100"]
    assert seeded_store.count(("第三",)) == 1


def test_build_thread_preview_contains_expected_fields():
    preview = build_thread_preview(
        TiebaThread(
            tid="104",
            title="测试标题",
            thread_url="https://tieba.baidu.com/p/104",
            forum_keyword="第二",
            author_name="楼主",
            main_post_text="这是一段测试摘要" * 20,
            cover_image_url="https://example.com/104.jpg",
            image_urls=["https://example.com/104.jpg"],
        )
    )
    assert "【测试标题】" in preview
    assert "来源：第二吧" in preview
    assert "作者：楼主" in preview
    assert preview.endswith("https://tieba.baidu.com/p/104")


def test_format_status_includes_source_count(tieba_config: TiebaConfig, seeded_store: TiebaStore):
    status = format_status(
        tieba_config,
        _forum_states(seeded_store, tieba_config.forum_keywords),
        total_cached=seeded_store.count(tieba_config.forum_keywords),
        playwright_ready=False,
    )
    assert "已配置来源：2 个" in status
    assert "来源：测试吧" in status
    assert "来源：第二吧" in status
    assert "缓存帖子：" in status


def test_format_sources_lists_every_source(tieba_config: TiebaConfig, seeded_store: TiebaStore):
    sources = format_sources(
        tieba_config,
        _forum_states(seeded_store, tieba_config.forum_keywords),
        show_usage_hint=True,
    )
    assert "贴吧来源" in sources
    assert "- 测试吧 | 缓存 3 条 | 状态 ok | 登录态 正常或未判定" in sources
    assert "- 第二吧 | 缓存 1 条 | 状态 login_required | 登录态 需要续签" in sources


def test_format_sources_filter(tieba_config: TiebaConfig, seeded_store: TiebaStore):
    sources = format_sources(
        tieba_config,
        _forum_states(seeded_store, ("第二",)),
        show_usage_hint=False,
    )
    assert "已配置来源：2 个" in sources
    assert "- 第二吧 | 缓存 1 条 | 状态 login_required | 登录态 需要续签" in sources


async def test_sync_now_resets_status_on_cancelled_error(
    tieba_config: TiebaConfig, seeded_store: TiebaStore, monkeypatch: pytest.MonkeyPatch
):
    import asyncio

    service = TiebaService(config=tieba_config)
    service.load()

    async def cancelled_collect(forum: str, on_progress=None):
        raise asyncio.CancelledError

    monkeypatch.setattr(service.crawler, "collect_threads", cancelled_collect)
    with pytest.raises(asyncio.CancelledError):
        await service.sync_now(force=True, forum_keyword="测试")

    state = seeded_store.get_forum_state("测试")
    assert state is not None
    assert state.last_sync_status == "error"
    assert "取消" in state.last_error


async def test_peek_random_thread_validates_locks_and_wraps_playwright_error(
    tieba_config: TiebaConfig, monkeypatch: pytest.MonkeyPatch
):
    from quickquip.tieba.crawler import PLAYWRIGHT_ERROR_TYPES
    from quickquip.tieba.errors import TiebaServiceError

    service = TiebaService(config=tieba_config)
    service.load()
    monkeypatch.setattr(service, "reload_config", lambda config_path=None: service.config)

    # Rejects unconfigured forum.
    with pytest.raises(TiebaServiceError, match="未配置贴吧来源"):
        await service.peek_random_thread("不存在")

    # Fails fast when sync lock is held.
    async with service._sync_lock:
        with pytest.raises(TiebaServiceError, match="采集进行中"):
            await service.peek_random_thread("测试")

    # Wraps PLAYWRIGHT_ERROR_TYPES into TiebaServiceError.
    pw_err = PLAYWRIGHT_ERROR_TYPES[0]("browser crashed")
    monkeypatch.setattr(service.crawler, "collect_threads", AsyncMock(side_effect=pw_err))
    with pytest.raises(TiebaServiceError, match="Playwright 访问失败"):
        await service.peek_random_thread("测试")

    # Does NOT wrap TiebaLoginRequiredError even when PLAYWRIGHT_ERROR_TYPES is RuntimeError.
    from quickquip.tieba.errors import TiebaLoginRequiredError

    monkeypatch.setattr("quickquip.tieba.service.PLAYWRIGHT_ERROR_TYPES", (RuntimeError,))
    monkeypatch.setattr(
        service.crawler,
        "collect_threads",
        AsyncMock(side_effect=TiebaLoginRequiredError("需要重新登录")),
    )
    with pytest.raises(TiebaLoginRequiredError, match="需要重新登录"):
        await service.peek_random_thread("测试")
