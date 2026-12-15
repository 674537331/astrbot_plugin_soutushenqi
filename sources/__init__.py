# -*- coding: utf-8 -*-
from __future__ import annotations

import asyncio
import time
from typing import AsyncIterator, Dict, List, Set, Tuple

import aiohttp

from ..models import ImageCandidate
from .base import BaseImageSource
from .bing import BingAsyncSource
from .so360 import So360ImageSource
from .soutushenqi import SoutushenqiBrowserSource
from .wallhaven import WallhavenSource
from .wikimedia import WikimediaCommonsSource

from astrbot.api import logger


class SourceRouter:
    """Routes image queries across pluggable HTTP/optional-browser sources by category."""

    FAILURE_THRESHOLD = 2
    COOLDOWN_SECONDS = 600.0
    PROBE_INTERVAL_SECONDS = 30.0

    def __init__(self) -> None:
        self.bing = BingAsyncSource()
        self.so360 = So360ImageSource()
        self.wallhaven = WallhavenSource()
        self.wikimedia = WikimediaCommonsSource()
        self.soutushenqi = SoutushenqiBrowserSource()
        self._failure_counts: Dict[str, int] = {}
        self._cooldown_until: Dict[str, float] = {}
        self._next_probe_at: Dict[str, float] = {}
        self._probing_sources: Set[str] = set()

    def _is_in_cooldown(self, source_name: str, now: float | None = None) -> bool:
        until = self._cooldown_until.get(source_name, 0.0)
        if until <= 0.0:
            return False
        cur = time.monotonic() if now is None else now
        if cur >= until:
            return False
        return True

    def _try_acquire_source(self, source_name: str, *, allow_emergency_probe: bool = False) -> Tuple[bool, bool]:
        """Return (can_call, acquired_half_open_probe)."""
        now = time.monotonic()
        until = self._cooldown_until.get(source_name, 0.0)
        if until <= 0.0:
            return True, False

        # Cooldown elapsed -> Half-Open single-flight probe
        if now >= until:
            if source_name in self._probing_sources:
                return False, False
            self._probing_sources.add(source_name)
            return True, True

        # Still inside cooldown; only allow one emergency probe after PROBE_INTERVAL_SECONDS
        if (
            allow_emergency_probe
            and source_name not in self._probing_sources
            and now >= self._next_probe_at.get(source_name, 0.0)
        ):
            self._probing_sources.add(source_name)
            self._next_probe_at[source_name] = now + self.PROBE_INTERVAL_SECONDS
            return True, True

        return False, False

    def _record_success(self, source_name: str) -> None:
        self._failure_counts.pop(source_name, None)
        self._cooldown_until.pop(source_name, None)
        self._next_probe_at.pop(source_name, None)

    def _record_failure(self, source_name: str) -> None:
        now = time.monotonic()
        if source_name in self._cooldown_until:
            # Failed while half-open probing -> extend cooldown and enforce probe backoff
            self._cooldown_until[source_name] = now + self.COOLDOWN_SECONDS
            self._next_probe_at[source_name] = now + self.PROBE_INTERVAL_SECONDS
            return
        count = self._failure_counts.get(source_name, 0) + 1
        self._failure_counts[source_name] = count
        if count >= self.FAILURE_THRESHOLD:
            self._cooldown_until[source_name] = now + self.COOLDOWN_SECONDS
            self._next_probe_at[source_name] = now + self.PROBE_INTERVAL_SECONDS
            logger.info(
                f"SouTuShenQi: 图源 [{source_name}] 连续失败 {count} 次，进入 {int(self.COOLDOWN_SECONDS)}s 熔断冷却。"
            )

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
        """Collect up to limit candidates for callers that only need URLs."""
        merged = []
        async for batch in self.iter_candidate_batches(
            session, keyword, limit, category=category, min_resolution=min_resolution,
            enable_soutushenqi_browser=enable_soutushenqi_browser,
        ):
            merged.extend(batch[:limit - len(merged)])
            if len(merged) >= limit:
                break
        return merged

    async def iter_candidate_batches(
        self,
        session: aiohttp.ClientSession,
        keyword: str,
        limit: int,
        *,
        category: str = "general",
        min_resolution: int = 0,
        enable_soutushenqi_browser: bool = False,
    ) -> AsyncIterator[List[ImageCandidate]]:
        """Query the next source only when earlier downloads left a gap."""
        if limit <= 0:
            return
        chain = self._select_chain(
            category=category,
            enable_soutushenqi_browser=enable_soutushenqi_browser,
        )
        seen_urls: Set[str] = set()

        now = time.monotonic()
        all_in_cooldown = bool(chain) and all(self._is_in_cooldown(s.name, now) for s in chain)
        emergency_target = (
            min(chain, key=lambda s: self._next_probe_at.get(s.name, 0.0)).name
            if all_in_cooldown
            else None
        )

        for source in chain:
            allow_emergency = source.name == emergency_target
            can_call, acquired_probe = self._try_acquire_source(
                source.name, allow_emergency_probe=allow_emergency
            )
            if not can_call:
                logger.debug(f"SouTuShenQi: 图源 [{source.name}] 处于冷却或探测中，跳过。")
                continue

            try:
                batch = await asyncio.wait_for(
                    source.search(session, keyword, limit=limit, min_resolution=min_resolution),
                    timeout=35 if source is self.soutushenqi else 12,
                )
            except Exception as exc:
                logger.debug(f"Image source [{source.name}] error: {exc}")
                self._record_failure(source.name)
                continue
            finally:
                if acquired_probe:
                    self._probing_sources.discard(source.name)

            # A completed response (even an empty list for a rare query) means the service is healthy.
            self._record_success(source.name)
            if not batch:
                continue

            fresh: List[ImageCandidate] = []
            seen_hashes: Set[str] = set()
            for item in batch:
                if item.full_url in seen_urls:
                    continue
                if item.source_hash and item.source_hash in seen_hashes:
                    continue
                seen_urls.add(item.full_url)
                if item.source_hash:
                    seen_hashes.add(item.source_hash)
                fresh.append(item)
                if len(fresh) >= limit:
                    break

            logger.info(f"SouTuShenQi: 图源 [{source.name}] 返回 {len(fresh)} 条新候选")
            if fresh:
                yield fresh

    async def close(self) -> None:
        await self.soutushenqi.close()
