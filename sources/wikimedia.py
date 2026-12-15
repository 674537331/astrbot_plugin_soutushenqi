# -*- coding: utf-8 -*-
from __future__ import annotations

import urllib.parse
from typing import List, Set

import aiohttp

from ..models import ImageCandidate
from .base import BaseImageSource, SourceRequestError, is_valid_image_url

from astrbot.api import logger

WIKI_UA = "AstrBotImageSearch/3.0 (https://github.com/674537331/astrbot_plugin_soutushenqi)"


class WikimediaCommonsSource(BaseImageSource):
    """Wikimedia Commons MediaWiki API for encyclopedia/reference images."""

    name = "wikimedia"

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
        req_limit = min(max(limit * 2, 10), 25)
        url = (
            "https://commons.wikimedia.org/w/api.php"
            f"?action=query&generator=search&gsrsearch={encoded_q}&gsrnamespace=6"
            f"&gsrlimit={req_limit}&prop=imageinfo&iiprop=url|size|mime&iiurlwidth=512&format=json"
        )
        headers = {"User-Agent": WIKI_UA}
        timeout = aiohttp.ClientTimeout(total=8, connect=4)

        try:
            async with session.get(url, headers=headers, timeout=timeout) as resp:
                if resp.status != 200:
                    raise SourceRequestError(f"Wikimedia HTTP {resp.status}")
                payload = await resp.json(content_type=None)
        except SourceRequestError:
            raise
        except Exception as exc:
            logger.debug(f"Wikimedia request failed: {exc}")
            raise SourceRequestError(f"Wikimedia request failed: {exc}") from exc

        if not isinstance(payload, dict) or "error" in payload:
            err_detail = payload.get("error") if isinstance(payload, dict) else "invalid payload"
            raise SourceRequestError(f"Wikimedia API error: {err_detail}")

        query_obj = payload.get("query")
        if query_obj is None:
            return []
        if not isinstance(query_obj, dict):
            raise SourceRequestError("Wikimedia API returned malformed 'query' field")
        pages = query_obj.get("pages", {})
        if not isinstance(pages, dict):
            return []

        for page in pages.values():
            if len(results) >= limit:
                break
            info_list = page.get("imageinfo")
            if not info_list:
                continue
            info = info_list[0]
            mime = str(info.get("mime") or "").lower()
            if mime not in ("image/jpeg", "image/png", "image/webp"):
                continue

            width = int(info.get("width") or 0)
            height = int(info.get("height") or 0)
            if min_resolution > 0 and width > 0 and height > 0:
                if width < min_resolution or height < min_resolution:
                    continue

            full_url = str(info.get("url") or "")
            thumb_url = str(info.get("thumburl") or "")
            if not is_valid_image_url(full_url) or full_url in seen:
                continue

            seen.add(full_url)
            raw_title = str(page.get("title") or "").removeprefix("File:").strip()
            results.append(
                ImageCandidate(
                    full_url=full_url,
                    thumb_url=thumb_url if is_valid_image_url(thumb_url) else "",
                    title=raw_title[:120],
                    width=width,
                    height=height,
                    source="wikimedia",
                    referer="",
                )
            )

        return results[:limit]
