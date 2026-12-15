# -*- coding: utf-8 -*-
from __future__ import annotations

from typing import List, Set

import aiohttp

from ..models import ImageCandidate
from .base import BaseImageSource
from .bing import BingAsyncSource
from .so360 import So360ImageSource
from .soutushenqi import SoutushenqiBrowserSource
from .wallhaven import WallhavenSource
from .wikimedia import WikimediaCommonsSource

try:
    from astrbot.api import logger
except ImportError:  # pragma: no cover
    import logging
    logger = logging.getLogger(__name__)


class SourceRouter:
    """Routes image queries across pluggable HTTP/optional-browser sources by category."""

    def __init__(self) -> None:
        self.bing = BingAsyncSource()
        self.so360 = So360ImageSource()
        self.wallhaven = WallhavenSource()
        self.wikimedia = WikimediaCommonsSource()
        self.soutushenqi = SoutushenqiBrowserSource()

    def _select_chain(
        self,
        category: str,
        enable_soutushenqi_browser: bool = False,
    ) -> List[BaseImageSource]:
        cat = (category or "general").strip().lower()
        if cat == "wallpaper":
            chain: List[BaseImageSource] = [self.wallhaven, self.bing, self.so360]
        elif cat == "anime":
            chain = [self.bing, self.wallhaven, self.so360]
        elif cat == "wiki":
            chain = [self.bing, self.so360, self.wikimedia]
        else:
            chain = [self.bing, self.so360]

        if enable_soutushenqi_browser:
            chain.append(self.soutushenqi)
        return chain

    async def fetch_candidates(
        self,
        session: aiohttp.ClientSession,
        keyword: str,
        limit: int,
        *,
        category: str = "general",
        min_resolution: int = 0,
        enable_soutushenqi_browser: bool = False,
    ) -> List[ImageCandidate]:
        chain = self._select_chain(
            category=category,
            enable_soutushenqi_browser=enable_soutushenqi_browser,
        )
        merged: List[ImageCandidate] = []
        seen_urls: Set[str] = set()
        seen_hashes: Set[str] = set()

        for source in chain:
            remaining = limit - len(merged)
            if remaining <= 0:
                break
            try:
                batch = await source.search(
                    session,
                    keyword,
                    limit=remaining,
                    min_resolution=min_resolution,
                )
            except Exception as exc:
                logger.debug(f"Image source [{source.name}] error: {exc}")
                continue

            added = 0
            for item in batch:
                if item.full_url in seen_urls:
                    continue
                if item.source_hash and item.source_hash in seen_hashes:
                    continue
                seen_urls.add(item.full_url)
                if item.source_hash:
                    seen_hashes.add(item.source_hash)
                merged.append(item)
                added += 1
                if len(merged) >= limit:
                    break

            logger.info(
                f"SouTuShenQi: 图源 [{source.name}] 返回 {added} 条候选 (累计 {len(merged)}/{limit})"
            )

        return merged[:limit]

    async def close(self) -> None:
        await self.soutushenqi.close()
