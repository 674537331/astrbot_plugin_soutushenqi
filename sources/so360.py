# -*- coding: utf-8 -*-
from __future__ import annotations

import json
import urllib.parse
from typing import List, Set

import aiohttp

from ..models import ImageCandidate
from .base import BaseImageSource, DEFAULT_UA, SourceRequestError, is_valid_image_url, normalize_url

from astrbot.api import logger


def _safe_int(val: object) -> int:
    try:
        return int(str(val).strip())
    except (TypeError, ValueError):
        return 0


class So360ImageSource(BaseImageSource):
    """Fast Chinese image search fallback via image.so.com JSON API."""

    name = "so360"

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
        headers = {
            "User-Agent": DEFAULT_UA,
            "Referer": "https://image.so.com/",
            "Accept": "application/json, text/javascript, */*; q=0.01",
        }
        timeout = aiohttp.ClientTimeout(total=10)

        sn = 0
        for page_idx in range(2):
            if len(results) >= limit:
                break
            url = f"https://image.so.com/j?q={encoded_q}&sn={sn}&pn=60"
            try:
                async with session.get(url, headers=headers, timeout=timeout) as resp:
                    if resp.status != 200:
                        if page_idx == 0:
                            raise SourceRequestError(f"So360 HTTP {resp.status}")
                        break
                    text = await resp.text(errors="ignore")
                    payload = json.loads(text)
            except SourceRequestError:
                raise
            except Exception as exc:
                logger.debug(f"So360 request failed: {exc}")
                if page_idx == 0:
                    raise SourceRequestError(f"So360 request failed: {exc}") from exc
                break

            if not isinstance(payload, dict) or "error" in payload:
                err_detail = payload.get("error") if isinstance(payload, dict) else "invalid payload"
                if page_idx == 0:
                    raise SourceRequestError(f"So360 API error: {err_detail}")
                break
            errno = payload.get("errno")
            if errno not in (None, 0, "0"):
                if page_idx == 0:
                    raise SourceRequestError(f"So360 API errno={errno}: {payload.get('errmsg', '')}")
                break

            items = payload.get("list")
            if not isinstance(items, list):
                if page_idx == 0:
                    raise SourceRequestError("So360 API response missing 'list'")
                break
            if not items:
                break

            for item in items:
                if len(results) >= limit:
                    break
                if not isinstance(item, dict):
                    continue

                width = _safe_int(item.get("width"))
                height = _safe_int(item.get("height"))
                if min_resolution > 0 and width > 0 and height > 0:
                    if width < min_resolution or height < min_resolution:
                        continue

                full_url = normalize_url(str(item.get("img") or ""))
                thumb_url = normalize_url(str(item.get("thumb") or ""))
                if not is_valid_image_url(full_url) or full_url in seen:
                    continue

                seen.add(full_url)
                title = str(item.get("title") or item.get("litetitle") or "").strip()
                results.append(
                    ImageCandidate(
                        full_url=full_url,
                        thumb_url=thumb_url if is_valid_image_url(thumb_url) else "",
                        title=title[:120],
                        width=width,
                        height=height,
                        source="so360",
                        referer="https://image.so.com/",
                        source_hash=str(item.get("grpmd5") or ""),
                    )
                )

            sn += len(items)

        return results[:limit]
