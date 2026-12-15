# -*- coding: utf-8 -*-
from __future__ import annotations

import asyncio
import io
import time
from collections import OrderedDict
from dataclasses import astuple, replace
from typing import Any, AsyncIterator, Callable, Coroutine, List, Optional, Tuple

from PIL import Image

from .downloader import SafeImageDownloader
from .image_ops import (
    build_padded_collage_sync,
    format_for_delivery_sync,
    inspect_image_sync,
    is_similar_hash,
    matches_preview_sync,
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

from astrbot.api import logger

VLMJudgeFn = Callable[
    [List[bytes], str, int, List[str], bool, int],
    Coroutine[Any, Any, VLMSelectionResult],
]
CacheKey = Tuple[str, str, str, int, bool, str, tuple]


def _prepare_delivery(
    candidate: ImageCandidate, raw: bytes, min_resolution: int, max_send_bytes: int
) -> Optional[SelectedImage]:
    data = format_for_delivery_sync(raw, max_bytes=max_send_bytes, min_resolution=min_resolution)
    if not data or len(data) > max_send_bytes:
        return None
    with Image.open(io.BytesIO(data)) as image:
        width, height = image.size
    return SelectedImage(
        url=candidate.full_url, data=data, title=candidate.title, source=candidate.source,
        width=width, height=height,
    )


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
        self._query_cache: OrderedDict[CacheKey, Tuple[float, SearchOutcome]] = OrderedDict()
        self._max_cache_entries = 48

    async def close(self) -> None:
        self._query_cache.clear()
        await self.router.close()
        await self.downloader.close()

    def _cache_get(
        self, key: CacheKey, ttl: int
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

    def _cache_put(self, key: CacheKey, outcome: SearchOutcome) -> None:
        if not outcome.images:
            return
        self._query_cache[key] = (time.monotonic(), outcome)
        self._query_cache.move_to_end(key)
        while len(self._query_cache) > self._max_cache_entries:
            self._query_cache.popitem(last=False)

    async def _candidate_batches(
        self, keyword: str, category: str, limit: int, config: SearchConfig,
    ) -> AsyncIterator[List[ImageCandidate]]:
        get_source_session = getattr(
            self.downloader, "get_source_session", self.downloader.get_session
        )
        session = await get_source_session()
        options = dict(
            limit=limit,
            category=category,
            min_resolution=config.min_resolution,
            enable_soutushenqi_browser=config.enable_soutushenqi_browser,
        )
        if not hasattr(self.router, "iter_candidate_batches"):
            # Support v3.0.0 routers with a single pooled result.
            yield await self.router.fetch_candidates(session, keyword, **options)
            return
        async for batch in self.router.iter_candidate_batches(session, keyword, **options):
            yield batch

    async def _stream_download_valid_originals(
        self,
        candidates: List[ImageCandidate],
        *,
        needed: int,
        min_resolution: int,
        max_send_bytes: int,
        seen_hashes: Optional[List[int]] = None,
        collected: Optional[List[SelectedImage]] = None,
    ) -> List[SelectedImage]:
        """Concurrently download & validate full-res images; cancel remaining tasks immediately once full."""
        loop = asyncio.get_running_loop()
        # Publish each completed image immediately so a deadline cannot discard
        # the earlier successes of a still-running batch.
        selected = collected if collected is not None else []
        target = len(selected) + needed
        if seen_hashes is None:
            seen_hashes = []

        async def _worker(cand: ImageCandidate) -> Optional[Tuple[ImageCandidate, bytes, int]]:
            raw = await self.downloader.fetch_bytes(cand.full_url, referer=cand.referer)
            if not raw:
                return None
            ok, _, _, dhash = await loop.run_in_executor(
                None, inspect_image_sync, raw, min_resolution
            )
            if not ok:
                return None
            return cand, raw, dhash

        pool = list(candidates)
        while pool and len(selected) < target:
            rem = target - len(selected)
            batch_len = min(len(pool), max(rem * 3, 4))
            batch = pool[:batch_len]
            pool = pool[batch_len:]

            tasks = [asyncio.create_task(_worker(c)) for c in batch]
            try:
                for coro in asyncio.as_completed(tasks):
                    if len(selected) >= target:
                        break
                    try:
                        res = await coro
                    except Exception:
                        continue
                    if res is None:
                        continue
                    cand, raw, dhash = res
                    if is_similar_hash(dhash, seen_hashes, max_distance=5):
                        continue
                    image = await asyncio.to_thread(
                        _prepare_delivery, cand, raw, min_resolution, max_send_bytes
                    )
                    if image is None:
                        continue
                    seen_hashes.append(dhash)
                    selected.append(image)
                    if len(selected) >= target:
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
        seen_hashes: Optional[List[int]] = None,
    ) -> List[Tuple[ImageCandidate, bytes]]:
        """Stage 1: Download lightweight thumbnails concurrently and deduplicate via dHash."""
        loop = asyncio.get_running_loop()
        ready: List[Tuple[ImageCandidate, bytes]] = []
        if seen_hashes is None:
            seen_hashes = []

        async def _worker(cand: ImageCandidate) -> Optional[Tuple[ImageCandidate, bytes, int]]:
            url = cand.preview_url
            raw = await self.downloader.fetch_bytes(
                url,
                referer=cand.referer,
                max_bytes=5 * 1024 * 1024,
                connect_timeout=4.0,
                read_timeout=6.0,
            )
            ok = False
            dhash = 0
            if raw:
                # For thumbnails we only validate decode + visible content + aspect ratio.
                ok, _, _, dhash = await loop.run_in_executor(
                    None, inspect_image_sync, raw, 64, 4.5
                )

            if not ok and cand.thumb_url and cand.thumb_url != cand.full_url:
                raw_full = await self.downloader.fetch_bytes(
                    cand.full_url,
                    referer=cand.referer,
                    max_bytes=8 * 1024 * 1024,
                    connect_timeout=4.0,
                    read_timeout=6.0,
                )
                if raw_full:
                    ok_full, _, _, dhash_full = await loop.run_in_executor(
                        None, inspect_image_sync, raw_full, 64, 4.5
                    )
                    if ok_full:
                        cand = replace(cand, thumb_url="")
                        raw, ok, dhash = raw_full, True, dhash_full

            if not ok or not raw:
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
                # Tasks run concurrently, but only source rank determines the first valid preview.
                for task in tasks:
                    try:
                        res = await task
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
        seen_hashes: Optional[List[int]] = None,
        collected: Optional[List[SelectedImage]] = None,
    ) -> List[SelectedImage]:
        """Stage 2: Download full-resolution originals for VLM-ranked candidates with automatic failover."""
        loop = asyncio.get_running_loop()
        selected = collected if collected is not None else []
        target = len(selected) + needed
        if seen_hashes is None:
            seen_hashes = []

        for idx in ranked_indices:
            if len(selected) >= target:
                break
            if not (0 <= idx < len(thumb_items)):
                continue

            cand, thumb_bytes = thumb_items[idx]
            raw = thumb_bytes
            if cand.preview_url != cand.full_url:
                raw = await self.downloader.fetch_bytes(cand.full_url, referer=cand.referer)
            if not raw and len(ranked_indices) == 1:
                raw = thumb_bytes
            if not raw:
                continue

            ok, _, _, dhash = await loop.run_in_executor(
                None, inspect_image_sync, raw, min_resolution
            )
            if not ok or is_similar_hash(dhash, seen_hashes, max_distance=5):
                continue
            if not await asyncio.to_thread(matches_preview_sync, raw, thumb_bytes):
                continue

            image = await asyncio.to_thread(
                _prepare_delivery, cand, raw, min_resolution, max_send_bytes
            )
            if image is None:
                continue
            seen_hashes.append(dhash)
            selected.append(image)

        return selected

    async def _preview_batches(
        self, keyword: str, category: str, config: SearchConfig,
    ) -> AsyncIterator[List[Tuple[ImageCandidate, bytes]]]:
        thumbs = []
        seen_hashes = []
        async for candidates in self._candidate_batches(
            keyword, category, config.batch_size * 3, config
        ):
            thumbs.extend(await self._stream_download_thumbs(
                candidates, target_count=config.batch_size - len(thumbs), seen_hashes=seen_hashes,
            ))
            if len(thumbs) >= config.batch_size:
                yield thumbs
                # If ranked originals failed, another host may serve the same preview successfully.
                thumbs = []
                seen_hashes.clear()
        if thumbs:
            yield thumbs

    async def _judge_thumbs(
        self,
        thumb_items: List[Tuple[ImageCandidate, bytes]],
        description: str,
        count: int,
        config: SearchConfig,
        vlm_judge: VLMJudgeFn,
    ) -> Tuple[VLMSelectionResult, List[Tuple[ImageCandidate, bytes]]]:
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
        keep_fallback: bool = True,
        total_timeout: Optional[float] = None,
    ) -> SearchOutcome:
        """Execute end-to-end search with optional VLM selection, retry, failover, and caching."""
        deadline = (time.monotonic() + total_timeout) if total_timeout is not None else None

        def _remaining() -> Optional[float]:
            if deadline is None:
                return None
            return max(0.0, deadline - time.monotonic())

        clean_keyword = keyword.strip()
        details = description.strip() if description else ""
        eval_desc = clean_keyword
        if details and details != clean_keyword:
            eval_desc = f"主体：{clean_keyword}；补充要求：{details}"
        req_count = max(1, min(int(count), 4))

        if use_vlm and custom_vlm_judge is None and not (vlm_provider_id or vlm_provider):
            return SearchOutcome(error="没有可用的视觉模型，请检查模型配置。", used_keyword=clean_keyword)

        # A callback or an anonymous provider has no stable model identity for cache reuse.
        cacheable = not use_vlm or (bool(vlm_provider_id) and custom_vlm_judge is None)
        cache_key = (
            clean_keyword.lower(), eval_desc.lower(), category.lower(), req_count,
            use_vlm, vlm_provider_id, astuple(config),
        )
        if cacheable:
            cached = self._cache_get(cache_key, config.cache_ttl_seconds)
            if cached is not None:
                logger.info(f"SouTuShenQi: 命中缓存 [{clean_keyword}]")
                return cached

        if not use_vlm:
            images: List[SelectedImage] = []
            seen_hashes: List[int] = []
            fast_timed_out = False
            cand_iter = self._candidate_batches(
                clean_keyword, category, max(req_count * 6, 12), config
            ).__aiter__()
            try:
                while len(images) < req_count:
                    rem = _remaining()
                    if rem is not None and rem <= 0:
                        raise asyncio.TimeoutError
                    try:
                        next_cands = cand_iter.__anext__()
                        candidates = await (
                            asyncio.wait_for(next_cands, timeout=rem) if rem is not None else next_cands
                        )
                    except StopAsyncIteration:
                        break
                    rem = _remaining()
                    if rem is not None and rem <= 0:
                        raise asyncio.TimeoutError
                    dl_coro = self._stream_download_valid_originals(
                        candidates,
                        needed=req_count - len(images),
                        min_resolution=config.min_resolution,
                        max_send_bytes=config.max_send_size_bytes,
                        seen_hashes=seen_hashes,
                        collected=images,
                    )
                    await asyncio.wait_for(dl_coro, timeout=rem)
            except asyncio.TimeoutError:
                fast_timed_out = True
            finally:
                aclose = getattr(cand_iter, "aclose", None)
                if callable(aclose):
                    try:
                        await aclose()
                    except Exception:
                        pass

            if not images:
                return SearchOutcome(
                    error="检索超时，请稍后重试。" if fast_timed_out else "未找到符合分辨率和体积要求且可下载的图片。",
                    used_keyword=clean_keyword,
                )

            outcome = SearchOutcome(images=images, used_keyword=clean_keyword)
            if not fast_timed_out and len(images) >= req_count:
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
        last_miss = None
        for round_idx in range(max_rounds):
            originals_failed = False
            collected: List[SelectedImage] = []
            collected_hashes: List[int] = []
            last_reason = ""
            timed_out = False

            batch_iter = self._preview_batches(current_keyword, category, config).__aiter__()
            try:
                while True:
                    rem = _remaining()
                    if rem is not None and rem <= 0:
                        raise asyncio.TimeoutError
                    try:
                        next_batch = batch_iter.__anext__()
                        previews = await (
                            asyncio.wait_for(next_batch, timeout=rem) if rem is not None else next_batch
                        )
                    except StopAsyncIteration:
                        break

                    if collected_hashes:
                        # Skip previews visually identical to images already accepted in an earlier batch.
                        filtered_previews: List[Tuple[ImageCandidate, bytes]] = []
                        for cand, raw in previews:
                            ok_p, _, _, p_hash = await asyncio.wait_for(
                                asyncio.to_thread(inspect_image_sync, raw, 1, 0), timeout=_remaining()
                            )
                            if ok_p and is_similar_hash(p_hash, collected_hashes, max_distance=5):
                                continue
                            filtered_previews.append((cand, raw))
                        if not filtered_previews:
                            continue
                        previews = filtered_previews

                    remaining_needed = req_count - len(collected)
                    rem = _remaining()
                    if rem is not None and rem <= 0:
                        raise asyncio.TimeoutError
                    judge_coro = self._judge_thumbs(
                        previews, eval_desc, remaining_needed, config, judge_fn
                    )
                    result, reviewed = await (
                        asyncio.wait_for(judge_coro, timeout=rem) if rem is not None else judge_coro
                    )
                    if result.errored:
                        if collected:
                            # Return already-approved images without caching a degraded partial result.
                            return SearchOutcome(
                                images=collected, reason=last_reason, used_keyword=current_keyword,
                            )
                        return SearchOutcome(
                            error=result.reason or "视觉模型评审失败，请稍后重试。",
                            used_keyword=current_keyword,
                        )
                    if not result.ranked_indices or result.confidence < config.vlm_min_confidence:
                        if collected:
                            # Keep searching remaining sources to top up; never accept low-confidence candidates.
                            continue
                        last_miss = current_keyword, result, reviewed
                        break

                    # A positive decision supersedes a previous query's rejection.
                    # Only an empty retry may reuse that earlier fallback.
                    last_miss = None
                    rem = _remaining()
                    if rem is not None and rem <= 0:
                        raise asyncio.TimeoutError
                    dl_coro = self._download_ranked_originals(
                        reviewed,
                        result.ranked_indices,
                        needed=remaining_needed,
                        min_resolution=config.min_resolution,
                        max_send_bytes=config.max_send_size_bytes,
                        seen_hashes=collected_hashes,
                        collected=collected,
                    )
                    before = len(collected)
                    await asyncio.wait_for(dl_coro, timeout=rem)
                    if len(collected) > before:
                        if result.reason:
                            last_reason = result.reason
                        if len(collected) >= req_count:
                            outcome = SearchOutcome(
                                images=collected, reason=last_reason, used_keyword=current_keyword,
                            )
                            if cacheable:
                                self._cache_put(cache_key, outcome)
                            return outcome
                        continue
                    # Try any remaining sources, never retry the rejected originals as fallbacks.
                    originals_failed = True
            except asyncio.TimeoutError:
                timed_out = True
            finally:
                aclose = getattr(batch_iter, "aclose", None)
                if callable(aclose):
                    try:
                        await aclose()
                    except Exception:
                        pass

            if timed_out:
                if collected:
                    return SearchOutcome(
                        images=collected, reason=last_reason, used_keyword=current_keyword,
                    )
                return SearchOutcome(error="检索超时，请稍后重试。", used_keyword=current_keyword)

            if collected:
                return SearchOutcome(
                    images=collected, reason=last_reason, used_keyword=current_keyword,
                )

            if last_miss is None:
                if originals_failed:
                    return SearchOutcome(
                        error="已找到匹配图片，但原图下载失败或未通过画面、分辨率及体积校验。",
                        used_keyword=current_keyword,
                    )
                return SearchOutcome(
                    error="未找到可用的候选缩略图。", used_keyword=current_keyword,
                )

            refined = last_miss[1].refined_keyword.strip()
            if round_idx + 1 >= max_rounds or not refined or refined.lower() == current_keyword.lower():
                break
            logger.info(f"SouTuShenQi: 自动改词重试: [{current_keyword}] -> [{refined}]")
            current_keyword = refined

        # Only a completed, low-confidence judgement may produce a user-visible fallback.
        if last_miss is None:
            return SearchOutcome(
                error="未找到可用的候选图片。",
                used_keyword=current_keyword,
            )
        used_keyword, result, reviewed = last_miss
        fallback_img = None
        if keep_fallback or miss_strategy == "fallback":
            try:
                fallback_list = await asyncio.wait_for(
                    self._download_ranked_originals(
                        reviewed,
                        list(range(len(reviewed))),
                        needed=1,
                        min_resolution=config.min_resolution,
                        max_send_bytes=config.max_send_size_bytes,
                    ),
                    timeout=_remaining(),
                )
            except asyncio.TimeoutError:
                # Optional fallback work must not replace a completed judgement.
                fallback_list = []
            if fallback_list:
                fallback_img = fallback_list[0]

        if miss_strategy == "fallback" and fallback_img is not None:
            return SearchOutcome(
                images=[fallback_img], is_fallback=True, reason=result.reason,
                used_keyword=used_keyword,
            )
        return SearchOutcome(
            discarded_no_match=True,
            reason=result.reason or "候选图片与目标描述匹配度不足",
            used_keyword=used_keyword,
            fallback_candidate=fallback_img,
        )
