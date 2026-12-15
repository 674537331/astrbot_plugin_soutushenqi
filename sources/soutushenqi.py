# -*- coding: utf-8 -*-
from __future__ import annotations

import asyncio
import urllib.parse
from typing import Any, List, Optional, Set
from urllib.parse import urlparse

import aiohttp

from ..models import ImageCandidate
from .base import BaseImageSource, DEFAULT_UA, SourceRequestError, is_valid_image_url, normalize_url

from astrbot.api import logger

BLOCKED_RESOURCE_TYPES = {"image", "media", "font", "stylesheet"}
PAGE_TIMEOUT_MS = 12000
MAX_WAIT_SECONDS = 8.0
MAX_SCROLLS = 2


class SoutushenqiBrowserSource(BaseImageSource):
    """Optional legacy soutushenqi.com Playwright source.

    Lazily imports `playwright` so default installations stay zero-browser.
    Optimized with resource blocking, concurrency semaphore, and asyncio.Event early stop.
    """

    name = "soutushenqi"

    def __init__(self, max_concurrency: int = 2):
        self._playwright_mgr: Any = None
        self._browser: Any = None
        self._lock: Optional[asyncio.Lock] = None
        self._sem: Optional[asyncio.Semaphore] = None
        self._max_concurrency = max_concurrency
        self._playwright_missing_logged = False

    def _ensure_primitives(self) -> None:
        if self._lock is None:
            self._lock = asyncio.Lock()
        if self._sem is None:
            self._sem = asyncio.Semaphore(self._max_concurrency)

    async def _get_browser(self) -> Any:
        try:
            from playwright.async_api import async_playwright
        except ImportError:
            if not self._playwright_missing_logged:
                logger.warning(
                    "已开启 soutushenqi 浏览器图源，但当前环境未安装 playwright；将自动跳过该图源。"
                )
                self._playwright_missing_logged = True
            return None

        self._ensure_primitives()
        assert self._lock is not None
        async with self._lock:
            if self._browser is None or not self._browser.is_connected():
                if self._playwright_mgr is not None:
                    try:
                        await self._playwright_mgr.stop()
                    except Exception:
                        pass
                try:
                    self._playwright_mgr = await asyncio.wait_for(
                        async_playwright().start(), timeout=10.0
                    )
                    self._browser = await asyncio.wait_for(
                        self._playwright_mgr.chromium.launch(
                            headless=True,
                            args=[
                                "--disable-blink-features=AutomationControlled",
                                "--no-sandbox",
                                "--disable-dev-shm-usage",
                            ],
                        ),
                        timeout=20.0,
                    )
                except Exception as exc:
                    logger.error(f"Playwright 启动失败: {exc}")
                    if self._playwright_mgr is not None:
                        try:
                            await self._playwright_mgr.stop()
                        except Exception:
                            pass
                    self._playwright_mgr = None
                    self._browser = None
                    return None
        return self._browser

    async def close(self) -> None:
        if self._lock is None:
            return
        async with self._lock:
            if self._browser is not None:
                try:
                    await asyncio.wait_for(self._browser.close(), timeout=5.0)
                except Exception:
                    pass
                self._browser = None
            if self._playwright_mgr is not None:
                try:
                    await asyncio.wait_for(self._playwright_mgr.stop(), timeout=5.0)
                except Exception:
                    pass
                self._playwright_mgr = None

    async def search(
        self,
        session: aiohttp.ClientSession,
        keyword: str,
        limit: int,
        min_resolution: int = 0,
    ) -> List[ImageCandidate]:
        browser = await self._get_browser()
        if browser is None:
            raise SourceRequestError("Soutushenqi browser unavailable")

        self._ensure_primitives()
        assert self._sem is not None

        results: List[ImageCandidate] = []
        seen: Set[str] = set()
        enough_event = asyncio.Event()
        goto_error: Optional[Exception] = None
        api_error: Optional[Exception] = None

        async with self._sem:
            context = None
            page = None
            response_listener = None
            try:
                context = await browser.new_context(
                    user_agent=DEFAULT_UA,
                    viewport={"width": 1440, "height": 900},
                    ignore_https_errors=True,
                )
                page = await context.new_page()
                await page.add_init_script(
                    "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
                )

                async def _route_filter(route):
                    if route.request.resource_type in BLOCKED_RESOURCE_TYPES:
                        await route.abort()
                    else:
                        await route.continue_()

                await page.route("**/*", _route_filter)

                async def _handle_response(response):
                    nonlocal api_error
                    if len(results) >= limit:
                        return
                    if response.request.resource_type not in ("fetch", "xhr"):
                        return
                    parsed_url = urlparse(response.url)
                    host = (parsed_url.hostname or "").lower()
                    path = (parsed_url.path or "").lower()
                    is_soutu_api = (
                        (host == "soutushenqi.com" or host.endswith(".soutushenqi.com"))
                        and not host.startswith("web-assets.")
                        and any(tok in path for tok in ("search", "image", "api"))
                    )
                    if response.status != 200:
                        if is_soutu_api and (response.status in (401, 403, 429) or response.status >= 500):
                            api_error = SourceRequestError(f"Soutushenqi XHR HTTP {response.status}")
                        return
                    if "image" in response.headers.get("content-type", "").lower():
                        return
                    try:
                        payload = await response.json()
                    except Exception as exc:
                        if is_soutu_api:
                            api_error = SourceRequestError(f"Soutushenqi XHR JSON invalid: {exc}")
                        return
                    if not isinstance(payload, dict):
                        return
                    if "error" in payload or (
                        payload.get("code") not in (None, 0, 200, "0", "200")
                        and not isinstance(payload.get("data"), list)
                    ):
                        if is_soutu_api:
                            api_error = SourceRequestError(f"Soutushenqi API error: {payload}")
                        return
                    data_list = payload.get("data")
                    if not isinstance(data_list, list):
                        return

                    for item in data_list:
                        if len(results) >= limit:
                            break
                        if not isinstance(item, dict):
                            continue
                        width = int(item.get("width") or 0)
                        height = int(item.get("height") or 0)
                        if min_resolution > 0 and width > 0 and height > 0:
                            if width < min_resolution or height < min_resolution:
                                continue

                        full_url = normalize_url(str(item.get("largeUrl") or ""))
                        thumb_url = normalize_url(str(item.get("thumbUrl") or ""))
                        if not is_valid_image_url(full_url) or full_url in seen:
                            continue

                        seen.add(full_url)
                        title = str(
                            item.get("desc") or item.get("detailInfo") or item.get("content") or ""
                        ).strip()
                        results.append(
                            ImageCandidate(
                                full_url=full_url,
                                thumb_url=thumb_url if is_valid_image_url(thumb_url) else "",
                                title=title[:120],
                                width=width,
                                height=height,
                                source="soutushenqi",
                                referer="https://www.soutushenqi.com/",
                            )
                        )

                    if len(results) >= limit:
                        enough_event.set()

                response_listener = _handle_response
                page.on("response", response_listener)

                search_url = (
                    f"https://www.soutushenqi.com/image/search?searchWord={urllib.parse.quote(keyword)}"
                )
                try:
                    nav_resp = await page.goto(
                        search_url,
                        wait_until="domcontentloaded",
                        timeout=PAGE_TIMEOUT_MS,
                    )
                    if nav_resp is not None and nav_resp.status >= 400:
                        goto_error = SourceRequestError(f"Soutushenqi HTTP {nav_resp.status}")
                except Exception as exc:
                    goto_error = exc

                # Wait briefly for initial XHR; stop immediately once enough URLs arrive.
                try:
                    await asyncio.wait_for(enough_event.wait(), timeout=3.5)
                except asyncio.TimeoutError:
                    pass

                for _ in range(MAX_SCROLLS):
                    if enough_event.is_set() or len(results) >= limit:
                        break
                    try:
                        await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                        await asyncio.wait_for(enough_event.wait(), timeout=2.0)
                    except asyncio.TimeoutError:
                        continue
                    except Exception:
                        break
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(f"Soutushenqi 浏览器图源抓取异常: {exc}")
                if not results:
                    raise SourceRequestError(f"Soutushenqi browser scrape failed: {exc}") from exc
            finally:
                if page is not None:
                    if response_listener is not None:
                        try:
                            page.remove_listener("response", response_listener)
                        except Exception:
                            pass
                    try:
                        await asyncio.wait_for(page.close(), timeout=2.0)
                    except Exception:
                        pass
                if context is not None:
                    try:
                        await asyncio.wait_for(context.close(), timeout=2.0)
                    except Exception:
                        pass

        if not results and (goto_error is not None or api_error is not None):
            err = goto_error or api_error
            raise SourceRequestError(f"Soutushenqi scrape failed: {err}") from err

        return results[:limit]
