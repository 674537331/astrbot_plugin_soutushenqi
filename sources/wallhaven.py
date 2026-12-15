# -*- coding: utf-8 -*-
from __future__ import annotations

import urllib.parse
from typing import List, Set

import aiohttp

from ..models import ImageCandidate
from .base import BaseImageSource, DEFAULT_UA, SourceRequestError, is_valid_image_url

from astrbot.api import logger


class WallhavenSource(BaseImageSource):
    """Official Wallhaven JSON API v1 (SFW purity=100) for HD wallpapers and anime art."""

    name = "wallhaven"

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
        url = (
            f"https://wallhaven.cc/api/v1/search?q={encoded_q}"
            f"&purity=100&sorting=relevance&page=1"
        )
        headers = {"User-Agent": DEFAULT_UA}
        timeout = aiohttp.ClientTimeout(total=8, connect=4)

        try:
            async with session.get(url, headers=headers, timeout=timeout) as resp:
                if resp.status != 200:
                    raise SourceRequestError(f"Wallhaven HTTP {resp.status}")
                payload = await resp.json(content_type=None)
        except SourceRequestError:
            raise
        except Exception as exc:
            logger.debug(f"Wallhaven request failed: {exc}")
            raise SourceRequestError(f"Wallhaven request failed: {exc}") from exc

        if not isinstance(payload, dict) or "error" in payload:
            err_detail = payload.get("error") if isinstance(payload, dict) else "invalid payload"
            raise SourceRequestError(f"Wallhaven API error: {err_detail}")

        items = payload.get("data")
        if not isinstance(items, list):
            raise SourceRequestError("Wallhaven API response missing 'data' list")

        for item in items:
            if len(results) >= limit:
                break
            if not isinstance(item, dict):
                continue

            width = int(item.get("dimension_x") or 0)
            height = int(item.get("dimension_y") or 0)
            if min_resolution > 0 and width > 0 and height > 0:
                if width < min_resolution or height < min_resolution:
                    continue

            full_url = str(item.get("path") or "")
            thumbs = item.get("thumbs") or {}
            thumb_url = str(thumbs.get("large") or thumbs.get("small") or "")
            if not is_valid_image_url(full_url) or full_url in seen:
                continue

            seen.add(full_url)
            category = str(item.get("category") or "")
            resolution = str(item.get("resolution") or "")
            results.append(
                ImageCandidate(
                    full_url=full_url,
                    thumb_url=thumb_url if is_valid_image_url(thumb_url) else "",
                    title=f"Wallhaven {category} {resolution}".strip(),
                    width=width,
                    height=height,
                    source="wallhaven",
                    referer="",
                )
            )

        return results[:limit]
