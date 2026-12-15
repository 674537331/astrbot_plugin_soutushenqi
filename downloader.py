# -*- coding: utf-8 -*-
from __future__ import annotations

import asyncio
import ipaddress
import socket
from typing import Dict, List, Optional
from urllib.parse import urljoin, urlparse

import aiohttp

from astrbot.api import logger

MAX_IMAGE_SIZE = 15 * 1024 * 1024
MAX_REDIRECTS = 3

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)


class SSRFInterceptError(Exception):
    """Raised when a URL resolves to a private/local/reserved IP address."""


def is_restricted_ip(ip_str: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    return bool(
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_unspecified
        or getattr(ip, "is_reserved", False)
    )


def is_safe_url(url: str) -> bool:
    """Validate scheme and direct IP host against SSRF targets."""
    try:
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https"):
            return False
        host = parsed.hostname
        if not host:
            return False
        if host.lower() in ("localhost", "localhost.localdomain"):
            return False
        if is_restricted_ip(host):
            return False
        return True
    except Exception:
        return False


class SafeResolver(aiohttp.DefaultResolver):
    """DNS resolver that rejects private/loopback/link-local/reserved IPs."""

    async def resolve(self, host, port=0, family=socket.AF_UNSPEC):
        resolved = await super().resolve(host, port, family)
        for info in resolved:
            if is_restricted_ip(info["host"]):
                raise SSRFInterceptError(f"Blocked restricted IP for host {host}")
        return resolved


def resolve_referer(url: str, explicit_referer: str = "") -> str:
    """Choose an anti-hotlink Referer header for common image CDNs."""
    low = url.lower()
    if any(x in low for x in ("huaban.com", "hb.aicdn.com", "hbimg")):
        return "https://huaban.com/"
    if "duitang.com" in low:
        return "https://www.duitang.com/"
    if any(x in low for x in ("hdslb.com", "bilibili.com")):
        return "https://www.bilibili.com/"
    if "zhimg.com" in low:
        return "https://www.zhihu.com/"
    if "douyinpic.com" in low:
        return "https://www.douyin.com/"
    if "baidu.com" in low or "bdimg.com" in low:
        return "https://image.baidu.com/"
    if any(x in low for x in ("sinaimg.cn", "gamersky.com", "bing.net", "wikimedia.org", "wallhaven.cc")):
        return ""
    if "qhimgs" in low or "so.com" in low:
        return "https://image.so.com/"
    return explicit_referer


class SafeImageDownloader:
    """Async HTTP downloader with SSRF protection, safe redirects, and streaming caps."""

    def __init__(self, concurrency: int = 16):
        self._concurrency = concurrency
        self._session: Optional[aiohttp.ClientSession] = None
        self._source_session: Optional[aiohttp.ClientSession] = None
        self._semaphore: Optional[asyncio.Semaphore] = None
        self._lock: Optional[asyncio.Lock] = None

    def _ensure_primitives(self) -> None:
        if self._lock is None:
            self._lock = asyncio.Lock()
        if self._semaphore is None:
            self._semaphore = asyncio.Semaphore(self._concurrency)

    async def get_session(self) -> aiohttp.ClientSession:
        """SSRF-guarded session for fetching untrusted third-party image URLs."""
        self._ensure_primitives()
        assert self._lock is not None
        async with self._lock:
            if self._session is None or self._session.closed:
                connector = aiohttp.TCPConnector(
                    resolver=SafeResolver(),
                    limit=64,
                    ttl_dns_cache=300,
                )
                self._session = aiohttp.ClientSession(
                    connector=connector,
                    cookie_jar=aiohttp.DummyCookieJar(),
                )
        return self._session

    async def get_source_session(self) -> aiohttp.ClientSession:
        """Cookie-free, proxy-aware session for querying trusted image search APIs."""
        self._ensure_primitives()
        assert self._lock is not None
        async with self._lock:
            if self._source_session is None or self._source_session.closed:
                connector = aiohttp.TCPConnector(
                    limit=32,
                    ttl_dns_cache=300,
                )
                self._source_session = aiohttp.ClientSession(
                    connector=connector,
                    cookie_jar=aiohttp.DummyCookieJar(),
                    trust_env=True,
                )
        return self._source_session

    async def close(self) -> None:
        self._ensure_primitives()
        assert self._lock is not None
        async with self._lock:
            if self._session and not self._session.closed:
                await self._session.close()
                self._session = None
            if self._source_session and not self._source_session.closed:
                await self._source_session.close()
                self._source_session = None
            self._semaphore = None

    async def fetch_bytes(
        self,
        url: str,
        *,
        referer: str = "",
        max_bytes: int = MAX_IMAGE_SIZE,
        connect_timeout: float = 5.0,
        read_timeout: float = 8.0,
    ) -> Optional[bytes]:
        """Download image bytes with manual SSRF-checked redirect following."""
        if not url or not is_safe_url(url):
            return None

        self._ensure_primitives()
        assert self._semaphore is not None
        session = await self.get_session()

        async with self._semaphore:
            current_url = url
            timeout = aiohttp.ClientTimeout(
                total=connect_timeout + read_timeout, connect=connect_timeout, sock_read=read_timeout
            )

            for _ in range(MAX_REDIRECTS + 1):
                if not is_safe_url(current_url):
                    return None

                headers: Dict[str, str] = {
                    "User-Agent": DEFAULT_UA,
                    "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
                }
                chosen_referer = resolve_referer(current_url, referer)
                if chosen_referer:
                    headers["Referer"] = chosen_referer

                try:
                    async with session.get(
                        current_url,
                        headers=headers,
                        timeout=timeout,
                        allow_redirects=False,
                    ) as resp:
                        if resp.status in (301, 302, 303, 307, 308):
                            location = resp.headers.get("Location", "")
                            if not location:
                                return None
                            current_url = urljoin(current_url, location)
                            continue

                        if resp.status != 200:
                            return None

                        content_type = resp.headers.get("Content-Type", "").lower()
                        # Some CDNs serve images as application/octet-stream; Pillow will still validate magic bytes.
                        if content_type and not (
                            content_type.startswith("image/")
                            or "octet-stream" in content_type
                        ):
                            return None

                        content_length = resp.headers.get("Content-Length")
                        if content_length:
                            try:
                                if int(content_length) > max_bytes:
                                    return None
                            except ValueError:
                                pass

                        chunks: List[bytes] = []
                        downloaded = 0
                        async for chunk in resp.content.iter_chunked(256 * 1024):
                            downloaded += len(chunk)
                            if downloaded > max_bytes:
                                return None
                            chunks.append(chunk)
                        data = b"".join(chunks)
                        return data if data else None
                except asyncio.CancelledError:
                    raise
                except SSRFInterceptError:
                    logger.warning(f"SSRF intercepted while downloading: {current_url}")
                    return None
                except Exception:
                    return None

        return None
