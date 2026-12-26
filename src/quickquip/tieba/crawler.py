from __future__ import annotations

import asyncio
from datetime import datetime
import json
import logging
import os
from collections.abc import Callable
from typing import Any
from urllib.parse import unquote, urlsplit
from zoneinfo import ZoneInfo

from filelock import FileLock, Timeout

from quickquip.chat.config import BEIJING_TIMEZONE
from quickquip.common.http_client import UnsafeUrlError, get_egress_proxy_url, validate_proxy_url
from quickquip.tieba.store import TiebaThread
from quickquip.tieba.config import (
    TiebaConfig,
    clean_text,
    clean_thread_title,
    is_allowed_tieba_image_url,
)
from quickquip.tieba.errors import TiebaLoginRequiredError, TiebaServiceError

try:
    from playwright.async_api import Error as PlaywrightError
    from playwright.async_api import Page, TimeoutError as PlaywrightTimeoutError, async_playwright
except ModuleNotFoundError:
    PlaywrightError = RuntimeError
    PlaywrightTimeoutError = RuntimeError
    Page = Any
    async_playwright = None


PLAYWRIGHT_ERROR_TYPES = (PlaywrightError, PlaywrightTimeoutError)

logger = logging.getLogger(__name__)

# Cap the persistent profile's disk cache so it cannot grow unbounded across
# sync runs (10 MiB; Chromium LRU-evicts within this budget).
CRAWLER_DISK_CACHE_BYTES = 10 * 1024 * 1024
_PAGE_RECYCLE_INTERVAL = 20
_CONTEXT_CLOSE_TIMEOUT_SECONDS = 15.0
_PLAYWRIGHT_STOP_TIMEOUT_SECONDS = 10.0
_MAX_CRAWL_TIMEOUT_SECONDS = 300.0
_CRAWL_BASE_TIMEOUT_SECONDS = 30.0
_CRAWL_PER_THREAD_TIMEOUT_SECONDS = 15.0
_BLOCKED_RESOURCE_TYPES = frozenset({"image", "media", "font"})
_ALLOWED_BAIDU_HOST_SUFFIXES = ("baidu.com", "bdimg.com", "bdstatic.com", "bcebos.com")


def _is_allowed_baidu_host(host: str) -> bool:
    normalized = host.strip().lower().rstrip(".")
    return any(
        normalized == suffix or normalized.endswith("." + suffix)
        for suffix in _ALLOWED_BAIDU_HOST_SUFFIXES
    )


def _build_playwright_proxy() -> dict[str, str] | None:
    """Build Playwright ``proxy`` dict from explicit egress or standard proxy env vars."""
    explicit = os.environ.get("QUICKQUIP_EGRESS_PROXY", "").strip()
    if explicit:
        try:
            proxy_url = get_egress_proxy_url()
        except UnsafeUrlError as exc:
            raise TiebaServiceError(f"贴吧代理配置不受支持：{exc}") from exc
    else:
        raw = (
            os.environ.get("HTTPS_PROXY", "").strip()
            or os.environ.get("https_proxy", "").strip()
            or os.environ.get("HTTP_PROXY", "").strip()
            or os.environ.get("http_proxy", "").strip()
        )
        if not raw:
            return None
        try:
            proxy_url = validate_proxy_url(raw).url
        except UnsafeUrlError as exc:
            raise TiebaServiceError(f"贴吧代理配置不受支持：{exc}") from exc
    if not proxy_url:
        return None
    parsed = urlsplit(proxy_url)
    scheme = parsed.scheme.lower()
    if scheme == "socks5h":
        scheme = "socks5"
    host = parsed.hostname or ""
    formatted_host = f"[{host}]" if ":" in host else host
    server_netloc = f"{formatted_host}:{parsed.port}" if parsed.port is not None else formatted_host
    proxy_cfg: dict[str, str] = {"server": f"{scheme}://{server_netloc}"}
    if parsed.username is not None or parsed.password is not None:
        if scheme == "socks5":
            raise TiebaServiceError("贴吧代理配置不受支持：Chromium 不支持带认证的 SOCKS5 代理")
        if parsed.username is not None:
            proxy_cfg["username"] = unquote(parsed.username)
        if parsed.password is not None:
            proxy_cfg["password"] = unquote(parsed.password)
    bypass = os.environ.get("NO_PROXY", "").strip() or os.environ.get("no_proxy", "").strip()
    if bypass:
        proxy_cfg["bypass"] = bypass
    return proxy_cfg


class TiebaCrawler:
    def __init__(self, config: TiebaConfig):
        self.config = config
        # Path of the cross-process file lock guarding the persistent user_data_dir.
        # Bot and web-admin run as separate containers sharing the data volume; a
        # fresh FileLock per collect_threads call (own fd) serializes both
        # cross-process and concurrent in-process callers. A held instance is
        # reentrant, so we must NOT reuse one across calls.
        self._browser_lock_path = str(config.crawler_profile_dir) + ".lock"

    def playwright_ready(self) -> bool:
        return async_playwright is not None

    def get_storage_state_arg(self) -> str | None:
        if self.config.state_path.exists():
            return str(self.config.state_path)
        return None

    def is_challenge_page(self, title: str, content: str, url: str) -> bool:
        haystack = "\n".join([title, content, url]).lower()
        return any(
            marker in haystack
            for marker in [
                "百度安全验证",
                "seccaptcha",
                "bioc_options",
                "账号安全",
                "访问受限",
            ]
        )

    async def goto(self, page: Page, url: str) -> None:
        await page.goto(url, wait_until="domcontentloaded", timeout=60_000)
        await page.wait_for_timeout(1500)

    async def ensure_accessible_page(self, page: Page, *, url: str, label: str) -> None:
        await self.goto(page, url)
        title = clean_text(await page.title())
        content = clean_text(await page.content(), limit=10_000)
        current_url = clean_text(page.url)
        if self.is_challenge_page(title, content, current_url):
            raise TiebaLoginRequiredError(f"{label} 命中百度安全验证，需要人工续签登录态")

    async def _install_route_filter(self, page: Page) -> None:
        async def _handle_route(route: Any) -> None:
            req = route.request
            resource_type = str(getattr(req, "resource_type", "") or "").lower()
            if resource_type in _BLOCKED_RESOURCE_TYPES:
                await route.abort()
                return
            url = str(getattr(req, "url", "") or "")
            parsed = urlsplit(url)
            scheme = (parsed.scheme or "").lower()
            host = (parsed.hostname or "").lower()
            if scheme not in ("http", "https") or not _is_allowed_baidu_host(host):
                await route.abort()
                return
            await route.continue_()

        await page.route("**/*", _handle_route)

    async def _check_challenge_page(
        self,
        page: Page,
        *,
        label: str,
        cause: Exception | None = None,
    ) -> None:
        try:
            title = clean_text(await page.title())
            content = clean_text(await page.content(), limit=10_000)
            current_url = clean_text(page.url)
        except Exception:
            if cause is not None:
                return
            raise
        if self.is_challenge_page(title, content, current_url):
            message = f"{label} 命中百度安全验证，需要人工续签登录态"
            if cause is not None:
                raise TiebaLoginRequiredError(message) from cause
            raise TiebaLoginRequiredError(message)

    async def load_forum_feed_data(self, page: Page, forum_keyword: str) -> dict[str, object]:
        try:
            async with page.expect_response(
                lambda response: "tieba.baidu.com/c/f/frs/page_pc" in response.url,
                timeout=20_000,
            ) as response_info:
                await self.goto(page, self.config.get_forum_url(forum_keyword))
            response = await response_info.value
            raw = await response.text()
            data = json.loads(raw)
        except Exception as exc:
            await self._check_challenge_page(page, label=f"{forum_keyword} 吧主页", cause=exc)
            raise TiebaServiceError(f"贴吧首页接口解析失败：{exc}") from exc

        await self._check_challenge_page(page, label=f"{forum_keyword} 吧主页")

        if not isinstance(data, dict):
            raise TiebaServiceError(f"贴吧首页接口响应格式异常：{forum_keyword}")

        error_code = int(data.get("error_code", 0) or 0)
        error_msg = str(data.get("error_msg") or "")
        if error_code != 0:
            raise TiebaServiceError(
                f"贴吧首页接口返回异常：error_code={error_code} {error_msg}"
            )
        return data

    def extract_forum_links(self, data: dict[str, object]) -> list[dict[str, str]]:
        page_data = data.get("page_data", {})
        feed_list = page_data.get("feed_list", []) if isinstance(page_data, dict) else []
        if not isinstance(feed_list, list):
            return []

        normalized: list[dict[str, str]] = []
        seen: set[str] = set()
        for item in feed_list:
            if not isinstance(item, dict):
                continue
            feed = item.get("feed", {})
            if not isinstance(feed, dict):
                continue
            info = feed.get("business_info_map", {})
            if not isinstance(info, dict):
                continue

            tid = str(info.get("thread_id") or "").strip()
            title = clean_thread_title(str(info.get("title") or ""))
            if not tid or not title or tid in seen:
                continue

            seen.add(tid)
            raw_cover = str(
                info.get("media_pic_url") or info.get("media_thumbnail_url") or ""
            ).strip()
            cover_image_url = raw_cover if is_allowed_tieba_image_url(raw_cover) else ""
            normalized.append(
                {
                    "tid": tid,
                    "title": title,
                    "url": f"https://tieba.baidu.com/p/{tid}",
                    "cover_image_url": cover_image_url,
                }
            )
        return normalized

    async def load_thread_data(self, page: Page, url: str) -> dict[str, object]:
        try:
            async with page.expect_response(
                lambda r: "tieba.baidu.com/c/f/pb/page_pc" in r.url,
                timeout=20_000,
            ) as response_info:
                await self.goto(page, url)
            response = await response_info.value
            data = await response.json()
        except Exception as exc:
            await self._check_challenge_page(page, label="帖子详情页", cause=exc)
            raise TiebaServiceError(f"帖子页面加载失败或未触发详情接口：{exc}") from exc

        if not isinstance(data, dict):
            raise TiebaServiceError(f"帖子详情接口响应格式异常：{url}")

        error_code = int(data.get("error_code", 0) or 0)
        error_msg = str(data.get("error_msg") or "")
        if error_code != 0:
            if error_code in {2, 4} or "登录" in error_msg or "登陆" in error_msg:
                raise TiebaLoginRequiredError(
                    f"帖子详情接口需要登录态（error_code={error_code}）：{error_msg}"
                )
            raise TiebaServiceError(
                f"帖子详情接口返回异常：error_code={error_code} {error_msg}"
            )
        return data

    def extract_urls_from_content(
        self, content_items: list[dict[str, object]]
    ) -> tuple[str, list[str]]:
        text_parts: list[str] = []
        image_urls: list[str] = []
        seen_images: set[str] = set()

        for item in content_items:
            if not isinstance(item, dict):
                continue
            try:
                item_type = int(item.get("type", -1) if item.get("type") is not None else -1)
            except (TypeError, ValueError):
                item_type = -1
            text_value = str(item.get("text") or "").strip()
            if item_type in {0, 1, 4} and text_value:
                text_parts.append(text_value)

            if item_type not in {3, 5}:
                continue
            candidates = [
                str(item.get("origin_src") or "").strip(),
                str(item.get("src") or "").strip(),
            ]
            for candidate in candidates:
                if not candidate or not is_allowed_tieba_image_url(candidate):
                    continue
                lowered = candidate.lower()
                if any(
                    marker in lowered
                    for marker in ["portrait", "icon", "avatar", "emoticon", "ares.cdn.bcebos.com"]
                ):
                    continue
                if candidate in seen_images:
                    continue
                seen_images.add(candidate)
                image_urls.append(candidate)

        return clean_text(" ".join(text_parts), limit=1200), image_urls

    def extract_thread_detail_from_data(
        self,
        data: dict[str, object],
        fallback_title: str,
        forum_keyword: str,
    ) -> TiebaThread | None:
        thread = data.get("thread")
        first_floor = data.get("first_floor")
        if not isinstance(thread, dict) or not isinstance(first_floor, dict):
            return None

        origin_thread_info = thread.get("origin_thread_info")
        if not isinstance(origin_thread_info, dict):
            origin_thread_info = {}
        author = thread.get("author")
        if not isinstance(author, dict):
            author = {}
        origin_author = origin_thread_info.get("author")
        if not isinstance(origin_author, dict):
            origin_author = {}

        tid = str(thread.get("id") or "").strip() or str(
            origin_thread_info.get("tid") or ""
        ).strip()
        if not tid:
            return None

        title = (
            clean_thread_title(str(thread.get("title") or "") or fallback_title)
            or fallback_title
        )
        # 上游 thread_share_link 只接受 http(s) scheme，其余（含 javascript: 形态）丢弃
        raw_url = str(thread.get("thread_share_link") or "").strip()
        thread_url = (
            raw_url
            if raw_url.lower().startswith(("http://", "https://"))
            else f"https://tieba.baidu.com/p/{tid}"
        )

        author_name = clean_text(
            str(author.get("name_show") or "")
            or str(author.get("name") or "")
            or str(origin_author.get("name_show") or "")
            or str(origin_author.get("name") or ""),
            limit=80,
        )

        content_items = first_floor.get("content")
        if not isinstance(content_items, list):
            content_items = []
        main_post_text, image_urls = self.extract_urls_from_content(content_items)

        if not main_post_text:
            origin_content = origin_thread_info.get("content")
            if isinstance(origin_content, list):
                main_post_text, fallback_images = self.extract_urls_from_content(origin_content)
                if fallback_images:
                    image_urls = fallback_images + image_urls

        video_info = thread.get("video_info")
        if isinstance(video_info, dict):
            for key in ["thumbnail_url", "small_thumbnail_url", "first_frame_thumbnail"]:
                candidate = str(video_info.get(key) or "").strip()
                if (
                    candidate
                    and is_allowed_tieba_image_url(candidate)
                    and candidate not in image_urls
                ):
                    image_urls.insert(0, candidate)
                    break

        share_image = str(thread.get("t_share_img") or "").strip()
        if (
            share_image
            and is_allowed_tieba_image_url(share_image)
            and share_image not in image_urls
        ):
            image_urls.append(share_image)

        deduped_images: list[str] = []
        seen_images: set[str] = set()
        for url in image_urls:
            normalized = url.strip()
            if (
                not normalized
                or not is_allowed_tieba_image_url(normalized)
                or normalized in seen_images
            ):
                continue
            seen_images.add(normalized)
            deduped_images.append(normalized)

        cover_image_url = deduped_images[0] if deduped_images else ""
        return TiebaThread(
            tid=tid,
            title=title,
            thread_url=thread_url,
            forum_keyword=forum_keyword,
            author_name=author_name,
            main_post_text=main_post_text,
            cover_image_url=cover_image_url,
            image_urls=deduped_images[:10],
        )

    async def collect_threads(
        self,
        forum_keyword: str,
        on_progress: Callable[[str], None] | None = None,
        limit: int | None = None,
    ) -> list[TiebaThread]:
        if not self.playwright_ready():
            raise TiebaServiceError("未安装 Playwright，无法启动贴吧采集")

        browser_lock = FileLock(self._browser_lock_path)
        try:
            browser_lock.acquire(timeout=0)
        except Timeout:
            raise TiebaServiceError("贴吧采集进行中，请稍后再试")
        requested_limit = limit if limit is not None else self.config.detail_fetch_limit
        crawl_timeout = min(
            _MAX_CRAWL_TIMEOUT_SECONDS,
            _CRAWL_BASE_TIMEOUT_SECONDS
            + max(0, requested_limit) * _CRAWL_PER_THREAD_TIMEOUT_SECONDS,
        )
        playwright = None
        context = None
        try:
            try:
                async with asyncio.timeout(crawl_timeout):
                    playwright = await async_playwright().start()
                    # Reuse a persistent user_data_dir instead of letting Chromium mint a
                    # fresh temp profile on every launch (write-then-delete churn that
                    # dominated container I/O — see issue #80).
                    launch_kwargs: dict[str, object] = {
                        "user_data_dir": str(self.config.crawler_profile_dir),
                        "headless": self.config.browser_headless,
                        "args": [
                            f"--disk-cache-size={CRAWLER_DISK_CACHE_BYTES}",
                            "--disable-dev-shm-usage",
                        ],
                    }
                    if self.config.browser_channel:
                        launch_kwargs["channel"] = self.config.browser_channel
                    proxy_cfg = _build_playwright_proxy()
                    if proxy_cfg is not None:
                        launch_kwargs["proxy"] = proxy_cfg
                    context = await playwright.chromium.launch_persistent_context(**launch_kwargs)
                    # launch_persistent_context does not accept storage_state; inject
                    # the login cookies from storage_state.json into the context instead.
                    storage_state = self.get_storage_state_arg()
                    if storage_state:
                        with open(storage_state, encoding="utf-8") as f:
                            state = json.load(f)
                        if state.get("cookies"):
                            await context.add_cookies(state["cookies"])
                    page = context.pages[0] if context.pages else await context.new_page()
                    await self._install_route_filter(page)
                    forum_feed_data = await self.load_forum_feed_data(page, forum_keyword)
                    links = self.extract_forum_links(forum_feed_data)
                    if not links:
                        raise TiebaServiceError(
                            "未在贴吧首页提取到帖子链接，"
                            "请先完成登录并确认页面可正常打开"
                        )

                    selected_links = links[:requested_limit]
                    threads: list[TiebaThread] = []
                    for processed_count, item in enumerate(selected_links):
                        if processed_count > 0 and processed_count % _PAGE_RECYCLE_INTERVAL == 0:
                            old_page = page
                            page = await context.new_page()
                            await self._install_route_filter(page)
                            try:
                                await old_page.close()
                            except Exception:
                                pass
                        try:
                            detail_data = await self.load_thread_data(page, item["url"])
                            detail = self.extract_thread_detail_from_data(
                                detail_data,
                                fallback_title=item["title"],
                                forum_keyword=forum_keyword,
                            )
                            if detail is None:
                                continue
                            if not detail.cover_image_url:
                                detail.cover_image_url = item.get("cover_image_url", "")
                            if (
                                detail.cover_image_url
                                and detail.cover_image_url not in detail.image_urls
                            ):
                                detail.image_urls.insert(0, detail.cover_image_url)
                            detail.fetched_at = datetime.now(
                                tz=ZoneInfo(BEIJING_TIMEZONE)
                            ).timestamp()
                            threads.append(detail)
                            if on_progress:
                                img_hint = (
                                    f" [{len(detail.image_urls)}图]"
                                    if detail.image_urls
                                    else ""
                                )
                                on_progress(f"✓ {detail.title[:30]}{img_hint}")
                        except TiebaLoginRequiredError:
                            raise  # login expiry aborts the entire forum
                        except TiebaServiceError as exc:
                            if on_progress:
                                on_progress(f"✗ 跳过 {item.get('title', item['url'])[:30]}: {exc}")
                            continue  # single-thread failure: skip and try next
                    return threads
            except TimeoutError as exc:
                raise TiebaServiceError(
                    f"贴吧采集超时（>{crawl_timeout:.0f}s）：{forum_keyword}"
                ) from exc
            finally:
                try:
                    if context is not None:
                        try:
                            await asyncio.wait_for(
                                context.close(), timeout=_CONTEXT_CLOSE_TIMEOUT_SECONDS
                            )
                        except Exception:
                            logger.warning(
                                "Tieba browser context close timed out or failed",
                                exc_info=True,
                            )
                finally:
                    if playwright is not None:
                        try:
                            await asyncio.wait_for(
                                playwright.stop(), timeout=_PLAYWRIGHT_STOP_TIMEOUT_SECONDS
                            )
                        except Exception:
                            logger.warning(
                                "Tieba playwright stop timed out or failed",
                                exc_info=True,
                            )
        finally:
            browser_lock.release()

    async def interactive_login(self, forum_keyword: str) -> None:
        if not forum_keyword:
            raise TiebaServiceError(
                "请先在 config/tieba.toml 中设置 forum_keywords"
            )
        if not self.playwright_ready():
            raise TiebaServiceError("未安装 Playwright，请先执行 pip install -r requirements.txt")

        forum_url = self.config.get_forum_url(forum_keyword)

        async with async_playwright() as playwright:
            launch_kwargs: dict[str, object] = {
                "user_data_dir": str(self.config.profile_dir),
                "headless": False,
            }
            if self.config.browser_channel:
                launch_kwargs["channel"] = self.config.browser_channel
            proxy_cfg = _build_playwright_proxy()
            if proxy_cfg is not None:
                launch_kwargs["proxy"] = proxy_cfg
            context = await playwright.chromium.launch_persistent_context(**launch_kwargs)
            try:
                page = context.pages[0] if context.pages else await context.new_page()
                await self.goto(page, forum_url)
                print("浏览器已打开。请手动完成贴吧登录和任何安全验证，然后回到终端按回车继续。")
                await asyncio.to_thread(input, "完成后按回车继续...")
                await self.ensure_accessible_page(
                    page,
                    url=forum_url,
                    label=f"{forum_keyword} 吧主页",
                )
                await context.storage_state(path=str(self.config.state_path))
            finally:
                await context.close()
