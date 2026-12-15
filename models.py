# -*- coding: utf-8 -*-
from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, Optional, Tuple


@dataclass
class ImageCandidate:
    """Normalized image candidate returned by any image source."""

    full_url: str
    thumb_url: str = ""
    title: str = ""
    width: int = 0
    height: int = 0
    source: str = ""
    referer: str = ""
    source_hash: str = ""

    @property
    def preview_url(self) -> str:
        return self.thumb_url or self.full_url


@dataclass
class VLMSelectionResult:
    """Structured output returned by the VLM judge."""

    ranked_indices: List[int] = field(default_factory=list)  # 0-based indices
    confidence: int = 0  # 0..5
    reason: str = ""
    refined_keyword: str = ""
    errored: bool = False


@dataclass
class SelectedImage:
    """Final image payload ready to send to chat platforms."""

    url: str
    data: bytes
    title: str = ""
    source: str = ""
    width: int = 0
    height: int = 0


@dataclass
class SearchOutcome:
    """Result of a complete image search pipeline run."""

    images: List[SelectedImage] = field(default_factory=list)
    error: str = ""
    is_fallback: bool = False
    discarded_no_match: bool = False
    reason: str = ""
    used_keyword: str = ""
    fallback_candidate: Optional[SelectedImage] = None


@dataclass
class SearchConfig:
    """Normalized runtime settings derived from AstrBot plugin config."""

    batch_size: int = 9
    min_resolution: int = 500
    vlm_input_mode: str = "collage"  # "collage" | "multi_image"
    vlm_min_confidence: int = 3
    enable_vlm_retry: bool = True
    search_miss_strategy: str = "discard"  # "discard" | "fallback"
    explanation_miss_strategy: str = "discard"  # "discard" | "fallback"
    enable_soutushenqi_browser: bool = False
    notify_on_explanation: bool = False
    max_send_size_bytes: int = 4 * 1024 * 1024
    cache_ttl_seconds: int = 300

    @classmethod
    def from_dict(cls, raw: Optional[dict]) -> "SearchConfig":
        cfg = raw or {}

        def _clamp_int(key: str, default: int, low: int, high: int) -> int:
            try:
                return max(low, min(int(cfg.get(key, default)), high))
            except (TypeError, ValueError):
                return default

        vlm_mode = str(cfg.get("vlm_input_mode", "collage")).strip().lower()
        if vlm_mode not in ("collage", "multi_image"):
            vlm_mode = "collage"

        search_miss = str(cfg.get("search_miss_strategy", "discard")).strip().lower()
        if search_miss not in ("discard", "fallback"):
            search_miss = "discard"

        exp_miss = str(cfg.get("explanation_miss_strategy", "discard")).strip().lower()
        if exp_miss not in ("discard", "fallback"):
            exp_miss = "discard"

        max_mb = _clamp_int("max_send_size_mb", 4, 1, 15)

        return cls(
            batch_size=_clamp_int("batch_size", 9, 2, 16),
            min_resolution=_clamp_int("min_resolution", 500, 100, 4000),
            vlm_input_mode=vlm_mode,
            vlm_min_confidence=_clamp_int("vlm_min_confidence", 3, 1, 5),
            enable_vlm_retry=bool(cfg.get("enable_vlm_retry", True)),
            search_miss_strategy=search_miss,
            explanation_miss_strategy=exp_miss,
            enable_soutushenqi_browser=bool(cfg.get("enable_soutushenqi_browser", False)),
            notify_on_explanation=bool(cfg.get("notify_on_explanation", False)),
            max_send_size_bytes=max_mb * 1024 * 1024,
        )
