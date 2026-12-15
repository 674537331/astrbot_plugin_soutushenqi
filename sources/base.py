# -*- coding: utf-8 -*-
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import List
from urllib.parse import urlparse

import aiohttp

from ..models import ImageCandidate

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

INVALID_PATH_EXTS = (
    ".js",
    ".css",
    ".html",
    ".htm",
    ".php",
    ".json",
    ".xml",
    ".ts",
    ".woff",
    ".woff2",
    ".ttf",
    ".svg",
    ".ico",
    ".mp4",
    ".webm",
)

BLACKLISTED_HOSTS = (
    "baidu.com",
    "bdimg.com",
    "bdstatic.com",
    "cnzz.com",
    "google-analytics.com",
    "doubleclick.net",
)

NOISE_PATH_TOKENS = (
    "/favicon",
    "/avatar",
    "/qrcode",
    "/logo.",
    "favicon.ico",
)


def is_valid_image_url(url: str) -> bool:
    """Validate an image candidate URL using parsed host and path (no naive substring false positives)."""
    if not url or not isinstance(url, str):
        return False
    try:
        parsed = urlparse(url.strip())
    except Exception:
        return False

    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False

    host = parsed.hostname.lower()
    if any(host == bad or host.endswith("." + bad) for bad in BLACKLISTED_HOSTS):
        return False

    path = (parsed.path or "").lower()
    if any(path.endswith(ext) for ext in INVALID_PATH_EXTS):
        return False

    if any(tok in path for tok in NOISE_PATH_TOKENS):
        return False

    return True


def normalize_url(url: str) -> str:
    if not url:
        return ""
    url = url.strip()
    if url.startswith("//"):
        return "https:" + url
    return url


class SourceRequestError(Exception):
    """Raised by an image source when a transport, HTTP, or parsing failure occurs."""


class BaseImageSource(ABC):
    """Abstract interface for all image search backends."""

    name: str = "base"

    @abstractmethod
    async def search(
        self,
        session: aiohttp.ClientSession,
        keyword: str,
        limit: int,
        min_resolution: int = 0,
    ) -> List[ImageCandidate]:
        """Return up to `limit` normalized ImageCandidate objects."""

    async def close(self) -> None:
        """Optional cleanup hook for stateful sources."""
        return None
