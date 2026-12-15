# -*- coding: utf-8 -*-
from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from typing import Any, Callable, Coroutine, List, Optional, Tuple

from .downloader import SafeImageDownloader
from .image_ops import (
    build_padded_collage_sync,
    format_for_delivery_sync,
    inspect_image_sync,
    is_similar_hash,
    prepare_thumb_for_vlm_sync,
)
from .models import (
    ImageCandidate,
    SearchConfig,
    SearchOutcome,
    SelectedImage,
    VLMSelectionResult,
)
from .sources import SourceRouter
from .vlm import judge_candidates_with_vlm

try:
    from astrbot.api import logger
except ImportError:  # pragma: no cover
    import logging
    logger = logging.getLogger(__name__)

VLMJudgeFn = Callable[
    [List[bytes], str, int, List[str], bool, int],
    Coroutine[Any, Any, VLMSelectionResult],
]


class SearchPipeline:
    """Two-stage streaming image search pipeline with thumbnail VLM selection and original failover."""

    def __init__(
        self,
        *,
        router: Optional[SourceRouter] = None,
        downloader: Optional[SafeImageDownloader] = None,
        vlm_concurrency: int = 2,
    ) -> None:
        self.router = router or SourceRouter()
        self.downloader = downloader or SafeImageDownloader(concurrency=16)
        self._vlm_semaphore = asyncio.Semaphore(vlm_concurrency)
        self._query_cache: OrderedDict[Tuple[str, str, str, int, bool], Tuple[float, SearchOutcome]] = OrderedDict()
        self._max_cache_entries = 48

    async def close(self) -> None:
        await self.router.close()
        await self.downloader.close()

    def _cache_get(
        self, key: Tuple[str, str, str, int, bool], ttl: int
    ) -> Optional[SearchOutcome]:
        item = self._query_cache.get(key)
        if item is None:
            return None
        ts, outcome = item
        if time.monotonic() - ts > ttl:
            self._query_cache.pop(key, None)
            return None
        self._query_cache.move_to_end(key)
        return outcome

    def _cache_put(self, key: Tuple[str, str, str, int, bool], outcome: SearchOutcome) -> None:
        if not outcome.images:
            return
        self._query_cache[key] = (time.monotonic(), outcome)
        self._query_cache.move_to_end(key)
        while len(self._query_cache) > self._max_cache_entries:
            self._query_cache.popitem(last=False)

    async def _stream_download_valid_originals(
        self,
        candidates: List[ImageCandidate],
        *,
        needed: int,
        min_resolution: int,
        max_send_bytes: int,
    ) -> List[SelectedImage]:
        """Concurrently download & validate full-res images; cancel remaining tasks immediately once full."""
        loop = asyncio.get_running_loop()
        selected: List[SelectedImage] = []
        seen_hashes: List[int] = []

        async def _worker(cand: ImageCandidate) -> Optional[Tuple[ImageCandidate, bytes, int, int, int]]:
            raw = await self.downloader.fetch_bytes(cand.full_url, referer=cand.referer)
            if not raw:
                return None
            ok, w, h, dhash = await loop.run_in_executor(
                None, inspect_image_sync, raw, min_resolution
            )
            if not ok:
                return None
            return cand, raw, w, h, dhash

        pool = list(candidates)
        while pool and len(selected) < needed:
            rem = needed - len(selected)
            batch_len = min(len(pool), max(rem * 3, 4))
            batch = pool[:batch_len]
            pool = pool[batch_len:]

            tasks = [asyncio.create_task(_worker(c)) for c in batch]
            try:
                for coro in asyncio.as_completed(tasks):
                    if len(selected) >= needed:
                        break
                    try:
                        res = await coro
                    except asyncio.CancelledError:
                        break
                    except Exception:
                        continue
                    if res is None:
                        continue
                    cand, raw, w, h, dhash = res
                    if is_similar_hash(dhash, seen_hashes, max_distance=5):
                        continue
                    seen_hashes.append(dhash)
                    formatted = await loop.run_in_executor(
                        None,
                        lambda b=raw: format_for_delivery_sync(b, max_bytes=max_send_bytes),
                    )
                    selected.append(
                        SelectedImage(
                            url=cand.full_url,
                            data=formatted,
                            title=cand.title,
                            source=cand.source,
                            width=w,
                            height=h,
                        )
                    )
                    if len(selected) >= needed:
                        break
            finally:
                for t in tasks:
                    if not t.done():
                        t.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

        return selected

    async def _stream_download_thumbs(
        self,
        candidates: List[ImageCandidate],
        *,
        target_count: int,
    ) -> List[Tuple[ImageCandidate, bytes]]:
        """Stage 1: Download lightweight thumbnails concurrently and deduplicate via dHash."""
        loop = asyncio.get_running_loop()
        ready: List[Tuple[ImageCandidate, bytes]] = []
        seen_hashes: List[int] = []

        async def _worker(cand: ImageCandidate) -> Optional[Tuple[ImageCandidate, bytes, int]]:
            url = cand.preview_url
            raw = await self.downloader.fetch_bytes(
                url,
                referer=cand.referer,
                max_bytes=5 * 1024 * 1024,
                connect_timeout=4.0,
                read_timeout=6.0,
            )
            if not raw and cand.thumb_url and cand.thumb_url != cand.full_url:
                raw = await self.downloader.fetch_bytes(
                    cand.full_url,
                    referer=cand.referer,
                    max_bytes=8 * 1024 * 1024,
                    connect_timeout=4.0,
                    read_timeout=6.0,
                )
            if not raw:
                return None
            # For thumbnails we only validate decode + reasonable aspect ratio (full resolution checked in Stage 2).
            ok, _, _, dhash = await loop.run_in_executor(
                None, inspect_image_sync, raw, 64, 4.5
            )
            if not ok:
                return None
            return cand, raw, dhash

        pool = list(candidates)
        while pool and len(ready) < target_count:
            rem = target_count - len(ready)
            batch_len = min(len(pool), max(rem * 2, 6))
            batch = pool[:batch_len]
            pool = pool[batch_len:]

            tasks = [asyncio.create_task(_worker(c)) for c in batch]
            try:
                for coro in asyncio.as_completed(tasks):
                    if len(ready) >= target_count:
                        break
                    try:
                        res = await coro
                    except asyncio.CancelledError:
                        break
                    except Exception:
                        continue
                    if res is None:
                        continue
                    cand, raw, dhash = res
                    if is_similar_hash(dhash, seen_hashes, max_distance=5):
                        continue
                    seen_hashes.append(dhash)
                    ready.append((cand, raw))
                    if len(ready) >= target_count:
                        break
            finally:
                for t in tasks:
                    if not t.done():
                        t.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

        return ready

    async def _download_ranked_originals(
        self,
        thumb_items: List[Tuple[ImageCandidate, bytes]],
        ranked_indices: List[int],
        *,
        needed: int,
        min_resolution: int,
        max_send_bytes: int,
    ) -> List[SelectedImage]:
        """Stage 2: Download full-resolution originals for VLM-ranked candidates with automatic failover."""
        loop = asyncio.get_running_loop()
        selected: List[SelectedImage] = []
        seen_hashes: List[int] = []

        for idx in ranked_indices:
            if len(selected) >= needed:
                break
            if not (0 <= idx < len(thumb_items)):
                continue

            cand, thumb_bytes = thumb_items[idx]
            raw = await self.downloader.fetch_bytes(cand.full_url, referer=cand.referer)
            chosen_bytes: Optional[bytes] = None
            w = h = dhash = 0

            if raw:
                ok, w, h, dhash = await loop.run_in_executor(
                    None, inspect_image_sync, raw, min_resolution
                )
                if ok:
                    chosen_bytes = raw

            # If original URL failed or was blocked, gracefully fall back to the thumbnail only if reasonably sharp.
            if chosen_bytes is None and thumb_bytes:
                ok_t, tw, th, tdhash = await loop.run_in_executor(
                    None, inspect_image_sync, thumb_bytes, min(min_resolution, 320)
                )
                if ok_t and len(ranked_indices) == 1:
                    chosen_bytes, w, h, dhash = thumb_bytes, tw, th, tdhash

            if chosen_bytes is None:
                continue
            if is_similar_hash(dhash, seen_hashes, max_distance=5):
                continue

            seen_hashes.append(dhash)
            formatted = await loop.run_in_executor(
                None,
                lambda b=chosen_bytes: format_for_delivery_sync(b, max_bytes=max_send_bytes),
            )
            selected.append(
                SelectedImage(
                    url=cand.full_url,
                    data=formatted,
                    title=cand.title,
                    source=cand.source,
                    width=w,
                    height=h,
                )
            )

        return selected

    async def _run_single_vlm_round(
        self,
        *,
        keyword: str,
        description: str,
        category: str,
        count: int,
        config: SearchConfig,
        vlm_judge: VLMJudgeFn,
    ) -> Tuple[VLMSelectionResult, List[Tuple[ImageCandidate, bytes]]]:
        session = await self.downloader.get_session()
        candidates = await self.router.fetch_candidates(
            session,
            keyword,
            limit=config.batch_size * 3,
            category=category,
            min_resolution=config.min_resolution,
            enable_soutushenqi_browser=config.enable_soutushenqi_browser,
        )
        if not candidates:
            return VLMSelectionResult(errored=True, reason="图源未返回候选结果"), []

        thumb_items = await self._stream_download_thumbs(
            candidates, target_count=config.batch_size
        )
        if not thumb_items:
            return VLMSelectionResult(errored=True, reason="候选缩略图下载全部失败"), []

        loop = asyncio.get_running_loop()
        if config.vlm_input_mode == "multi_image":
            prepared: List[bytes] = []
            kept_items: List[Tuple[ImageCandidate, bytes]] = []
            for cand, raw in thumb_items:
                jpg = await loop.run_in_executor(None, prepare_thumb_for_vlm_sync, raw)
                if jpg:
                    prepared.append(jpg)
                    kept_items.append((cand, raw))
            if not prepared:
                return VLMSelectionResult(errored=True, reason="候选图像编码失败"), []
            payload_images = prepared
            is_multi = True
        else:
            raw_list = [raw for _, raw in thumb_items]
            collage_bytes, kept_indices = await loop.run_in_executor(
                None, build_padded_collage_sync, raw_list
            )
            if not collage_bytes or not kept_indices:
                return VLMSelectionResult(errored=True, reason="候选拼图生成失败"), []
            kept_items = [thumb_items[i] for i in kept_indices]
            payload_images = [collage_bytes]
            is_multi = False

        titles = [cand.title for cand, _ in kept_items]
        async with self._vlm_semaphore:
            vlm_res = await vlm_judge(
                payload_images,
                description,
                len(kept_items),
                titles,
                is_multi,
                count,
            )
        return vlm_res, kept_items

    async def search(
        self,
        *,
        keyword: str,
        description: str,
        category: str = "general",
        count: int = 1,
        use_vlm: bool = True,
        miss_strategy: str = "discard",
        config: SearchConfig,
        vlm_context: Any = None,
        vlm_provider_id: str = "",
        vlm_provider: Any = None,
        custom_vlm_judge: Optional[VLMJudgeFn] = None,
    ) -> SearchOutcome:
        """Execute end-to-end search with optional VLM selection, retry, failover, and caching."""
        clean_keyword = keyword.strip()
        eval_desc = (description or clean_keyword).strip()
        req_count = max(1, min(int(count), 4))

        cache_key = (clean_keyword.lower(), eval_desc.lower(), category.lower(), req_count, use_vlm)
        cached = self._cache_get(cache_key, config.cache_ttl_seconds)
        if cached is not None:
            logger.info(f"SouTuShenQi: 命中缓存 [{clean_keyword}]")
            return cached

        # Fast path: VLM disabled or unavailable -> stream only the exact `req_count` valid originals!
        has_vlm = custom_vlm_judge is not None or bool(vlm_provider_id or vlm_provider)
        if not use_vlm or not has_vlm:
            session = await self.downloader.get_session()
            candidates = await self.router.fetch_candidates(
                session,
                clean_keyword,
                limit=max(req_count * 6, 12),
                category=category,
                min_resolution=config.min_resolution,
                enable_soutushenqi_browser=config.enable_soutushenqi_browser,
            )
            if not candidates:
                return SearchOutcome(error="未找到可访问的图像候选资源。", used_keyword=clean_keyword)

            images = await self._stream_download_valid_originals(
                candidates,
                needed=req_count,
                min_resolution=config.min_resolution,
                max_send_bytes=config.max_send_size_bytes,
            )
            if not images:
                return SearchOutcome(
                    error="未找到符合分辨率要求且可下载的高清图片。",
                    used_keyword=clean_keyword,
                )

            outcome = SearchOutcome(
                images=images,
                is_fallback=use_vlm and not has_vlm,
                used_keyword=clean_keyword,
            )
            self._cache_put(cache_key, outcome)
            return outcome

        async def _default_judge(
            img_list: List[bytes],
            desc: str,
            total: int,
            titles: List[str],
            is_multi: bool,
            need: int,
        ) -> VLMSelectionResult:
            return await judge_candidates_with_vlm(
                context=vlm_context,
                provider_id=vlm_provider_id,
                provider=vlm_provider,
                image_bytes_list=img_list,
                description=desc,
                total_count=total,
                titles=titles,
                is_multi_image=is_multi,
                requested_count=need,
            )

        judge_fn = custom_vlm_judge or _default_judge

        current_keyword = clean_keyword
        max_rounds = 2 if config.enable_vlm_retry else 1
        last_vlm = VLMSelectionResult()
        last_thumbs: List[Tuple[ImageCandidate, bytes]] = []

        for round_idx in range(max_rounds):
            vlm_res, thumb_items = await self._run_single_vlm_round(
                keyword=current_keyword,
                description=eval_desc,
                category=category,
                count=req_count,
                config=config,
                vlm_judge=judge_fn,
            )
            last_vlm = vlm_res
            if thumb_items:
                last_thumbs = thumb_items

            if not thumb_items:
                break

            is_confident_match = (
                not vlm_res.errored
                and bool(vlm_res.ranked_indices)
                and vlm_res.confidence >= config.vlm_min_confidence
            )
            if is_confident_match:
                selected = await self._download_ranked_originals(
                    thumb_items,
                    vlm_res.ranked_indices,
                    needed=req_count,
                    min_resolution=config.min_resolution,
                    max_send_bytes=config.max_send_size_bytes,
                )
                if selected:
                    outcome = SearchOutcome(
                        images=selected,
                        reason=vlm_res.reason,
                        used_keyword=current_keyword,
                    )
                    self._cache_put(cache_key, outcome)
                    return outcome

            # Automatic second-round retry with VLM-refined keyword if available
            refined = vlm_res.refined_keyword.strip()
            if (
                round_idx == 0
                and max_rounds > 1
                and refined
                and refined.lower() != current_keyword.lower()
            ):
                logger.info(
                    f"SouTuShenQi: 首轮匹配度不足 (confidence={vlm_res.confidence})，自动改词重试: [{current_keyword}] -> [{refined}]"
                )
                current_keyword = refined
                continue
            break

        # No confident VLM match across rounds: prepare best available fallback candidate (for stash or direct send)
        fallback_img: Optional[SelectedImage] = None
        if last_thumbs:
            fallback_order = list(last_vlm.ranked_indices) + [
                i for i in range(min(len(last_thumbs), 4)) if i not in last_vlm.ranked_indices
            ]
            fallback_list = await self._download_ranked_originals(
                last_thumbs,
                fallback_order,
                needed=1,
                min_resolution=config.min_resolution,
                max_send_bytes=config.max_send_size_bytes,
            )
            if fallback_list:
                fallback_img = fallback_list[0]

        if not last_thumbs:
            return SearchOutcome(
                error=last_vlm.reason or "未找到符合分辨率要求且可访问的图像资源。",
                used_keyword=current_keyword,
            )

        if miss_strategy == "fallback" and fallback_img is not None:
            return SearchOutcome(
                images=[fallback_img],
                is_fallback=True,
                reason=last_vlm.reason,
                used_keyword=current_keyword,
            )

        return SearchOutcome(
            images=[],
            discarded_no_match=True,
            reason=last_vlm.reason or "候选图片与目标描述匹配度不足",
            used_keyword=current_keyword,
            fallback_candidate=fallback_img,
        )
