# -*- coding: utf-8 -*-
from __future__ import annotations

import html
import json
import re
import urllib.parse
from typing import List, Set

import aiohttp

from ..models import ImageCandidate
from .base import BaseImageSource, DEFAULT_UA, is_valid_image_url, normalize_url

try:
    from astrbot.api import logger
except ImportError:  # pragma: no cover
    import logging
    logger = logging.getLogger(__name__)

_M_ATTR_RE = re.compile(r'\bm="(\{&quot;.*?\})"')
_RAW_MURL_RE = re.compile(r'"murl"\s*:\s*"([^"]+)"')


def _parse_bing_async_html(body: str, limit: int, seen: Set[str]) -> List[ImageCandidate]:
    results: List[ImageCandidate] = []

    for raw_json in _M_ATTR_RE.findall(body):
        if len(results) >= limit:
            break
        try:
            item = json.loads(html.unescape(raw_json))
        except Exception:
            continue

        full_url = normalize_url(item.get("murl", ""))
        thumb_url = normalize_url(item.get("turl", ""))
        if not is_valid_image_url(full_url) or full_url in seen:
            continue

        seen.add(full_url)
        title = str(item.get("t") or item.get("desc") or "").strip()
        results.append(
            ImageCandidate(
                full_url=full_url,
                thumb_url=thumb_url if is_valid_image_url(thumb_url) else "",
                title=title[:120],
                source="bing",
                referer=str(item.get("purl") or "https://www.bing.com/"),
                source_hash=str(item.get("md5") or ""),
            )
        )

    # Fallback regex in case Bing changes the attribute wrapper.
    if not results:
        unescaped = body.replace("&quot;", '"')
        for full_url in _RAW_MURL_RE.findall(unescaped):
            if len(results) >= limit:
                break
            full_url = normalize_url(full_url)
            if is_valid_image_url(full_url) and full_url not in seen:
                seen.add(full_url)
                results.append(
                    ImageCandidate(
                        full_url=full_url,
                        source="bing",
                        referer="https://www.bing.com/",
                    )
                )

    return results


class BingAsyncSource(BaseImageSource):
    """Fast, browserless Bing Image Search via /images/async."""

    name = "bing"
    HOSTS = ("cn.bing.com", "www.bing.com")

    async def search(
        self,
        session: aiohttp.ClientSession,
        keyword: str,
        limit: int,
        min_resolution: int = 0,
    ) -> List[ImageCandidate]:
        results: List[ImageCandidate] = []
        seen: Set[str] = set()
        encoded_q = urllib.parse.quote(keyword)
        qft = urllib.parse.quote("+filterui:imagesize-large") if min_resolution >= 500 else ""
        headers = {
            "User-Agent": DEFAULT_UA,
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        }
        timeout = aiohttp.ClientTimeout(total=10)

        for host in self.HOSTS:
            first = 0
            max_pages = 3
            for _ in range(max_pages):
                if len(results) >= limit:
                    return results[:limit]

                url = (
                    f"https://{host}/images/async?q={encoded_q}"
                    f"&first={first}&count=35&mmasync=1"
                )
                if qft:
                    url += f"&qft={qft}"

                try:
                    async with session.get(url, headers=headers, timeout=timeout) as resp:
                        if resp.status != 200:
                            break
                        body = await resp.text(errors="ignore")
                except Exception as exc:
                    logger.debug(f"BingAsync ({host}) request failed: {exc}")
                    break

                batch = _parse_bing_async_html(body, limit - len(results), seen)
                if not batch:
                    # Retry once without large-image filter if query is niche and page 0 is empty.
                    if qft and first == 0:
                        qft = ""
                        continue
                    break

                results.extend(batch)
                first += 35

            if results:
                break

        return results[:limit]
