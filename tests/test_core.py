# -*- coding: utf-8 -*-
from __future__ import annotations

import asyncio
import importlib
import io
import json
import sys
import types
import unittest
from pathlib import Path
from typing import List, Optional, Tuple
from unittest.mock import AsyncMock, MagicMock, patch

from PIL import Image, ImageDraw

# Load the plugin directory as a synthetic package so relative imports work without AstrBot installed.
PLUGIN_ROOT = Path(__file__).resolve().parent.parent
PKG_NAME = "astrbot_plugin_soutushenqi_pkg"


class _NoopLogger:
    def debug(self, *args, **kwargs) -> None:
        return None

    def info(self, *args, **kwargs) -> None:
        return None

    def warning(self, *args, **kwargs) -> None:
        return None

    def error(self, *args, **kwargs) -> None:
        return None

    def exception(self, *args, **kwargs) -> None:
        return None


def _bootstrap_package() -> None:
    if "astrbot.api" not in sys.modules:
        try:
            import astrbot.api  # noqa: F401
        except ImportError:
            stub_api = types.ModuleType("astrbot.api")
            stub_api.logger = _NoopLogger()  # type: ignore[attr-defined]
            stub_root = types.ModuleType("astrbot")
            stub_root.api = stub_api  # type: ignore[attr-defined]
            sys.modules.setdefault("astrbot", stub_root)
            sys.modules["astrbot.api"] = stub_api

    if PKG_NAME in sys.modules:
        return
    pkg = types.ModuleType(PKG_NAME)
    pkg.__path__ = [str(PLUGIN_ROOT)]  # type: ignore[attr-defined]
    sys.modules[PKG_NAME] = pkg


_bootstrap_package()

from astrbot.api import logger as astrbot_logger  # noqa: E402

from astrbot_plugin_soutushenqi_pkg.downloader import is_safe_url, resolve_referer  # noqa: E402
from astrbot_plugin_soutushenqi_pkg.image_ops import (  # noqa: E402
    build_padded_collage_sync,
    compute_dhash,
    format_for_delivery_sync,
    hamming_distance,
    inspect_image_sync,
    is_similar_hash,
    matches_preview_sync,
)
from astrbot_plugin_soutushenqi_pkg.models import (  # noqa: E402
    ImageCandidate,
    SearchConfig,
    SearchOutcome,
    SelectedImage,
    VLMSelectionResult,
)
from astrbot_plugin_soutushenqi_pkg.pipeline import SearchPipeline  # noqa: E402
from astrbot_plugin_soutushenqi_pkg.sources import SourceRouter  # noqa: E402
from astrbot_plugin_soutushenqi_pkg.sources.base import SourceRequestError, is_valid_image_url  # noqa: E402
from astrbot_plugin_soutushenqi_pkg.vlm import parse_vlm_response  # noqa: E402


def _make_image_bytes(
    width: int,
    height: int,
    color: Tuple[int, int, int],
    *,
    pattern: int = 0,
    fmt: str = "JPEG",
) -> bytes:
    img = Image.new("RGB", (width, height), color)
    draw = ImageDraw.Draw(img)
    # Draw distinct shapes so dHash differs meaningfully between synthetic images.
    if pattern == 1:
        draw.rectangle([0, 0, width // 2, height], fill=(255, 255, 255))
    elif pattern == 2:
        draw.rectangle([0, 0, width, height // 2], fill=(20, 20, 20))
    elif pattern == 3:
        draw.ellipse([width // 4, height // 4, width * 3 // 4, height * 3 // 4], fill=(255, 220, 40))
    elif pattern == 4:
        draw.polygon([(0, height), (width // 2, 0), (width, height)], fill=(40, 200, 255))
    buf = io.BytesIO()
    img.save(buf, format=fmt)
    return buf.getvalue()


def _make_animated_gif_bytes() -> bytes:
    f1 = Image.new("RGB", (120, 120), (255, 0, 0))
    f2 = Image.new("RGB", (120, 120), (0, 255, 0))
    buf = io.BytesIO()
    f1.save(buf, format="GIF", save_all=True, append_images=[f2], duration=100, loop=0)
    return buf.getvalue()


class FakeRouter:
    def __init__(self, mapping: dict[str, List[ImageCandidate]]):
        self.mapping = mapping
        self.calls: List[str] = []

    async def fetch_candidates(self, session, keyword: str, limit: int, **kwargs):
        self.calls.append(keyword)
        return list(self.mapping.get(keyword, []))[:limit]

    async def close(self):
        return None


class FakeDownloader:
    def __init__(self, payloads: dict[str, Optional[bytes]]):
        self.payloads = payloads
        self.requested: List[str] = []

    async def get_session(self):
        return None

    async def fetch_bytes(self, url: str, **kwargs) -> Optional[bytes]:
        self.requested.append(url)
        return self.payloads.get(url)

    async def close(self):
        return None


class CoreUnitTests(unittest.TestCase):
    def test_url_validation_avoids_substring_false_positives(self):
        # Bing thumbnails use `ts1.mm.bing.net` — must NOT be rejected by `.ts` extension check!
        self.assertTrue(is_valid_image_url("https://ts1.mm.bing.net/th?id=OIP.abc&pid=15.1"))
        self.assertTrue(is_valid_image_url("https://assets.tsinghua.edu.cn/photo/cat.jpg"))
        self.assertFalse(is_valid_image_url("https://example.com/static/chunk.ts"))
        self.assertFalse(is_valid_image_url("https://example.com/app.js"))
        self.assertFalse(is_valid_image_url("https://img0.baidu.com/it/u=123.jpg"))
        self.assertFalse(is_valid_image_url("https://example.com/favicon.ico"))

    def test_ssrf_url_guard(self):
        self.assertFalse(is_safe_url("http://127.0.0.1/secret.png"))
        self.assertFalse(is_safe_url("http://localhost:8080/a.jpg"))
        self.assertFalse(is_safe_url("http://192.168.1.1/a.jpg"))
        self.assertFalse(is_safe_url("http://10.0.0.5/a.jpg"))
        self.assertFalse(is_safe_url("file:///etc/passwd"))
        self.assertTrue(is_safe_url("https://example.com/image.jpg"))

    def test_referer_resolution(self):
        self.assertEqual(resolve_referer("https://pic2.zhimg.com/v2-abc.jpg"), "https://www.zhihu.com/")
        self.assertEqual(resolve_referer("https://ts4.mm.bing.net/th?id=1"), "")
        self.assertEqual(resolve_referer("https://p0.ssl.qhimgs1.com/t01.jpg"), "https://image.so.com/")

    def test_dhash_similarity_and_dedup(self):
        img_a = Image.open(io.BytesIO(_make_image_bytes(600, 600, (120, 80, 60), pattern=1)))
        img_a_small = img_a.resize((300, 300), Image.Resampling.LANCZOS)
        img_b = Image.open(io.BytesIO(_make_image_bytes(600, 600, (120, 80, 60), pattern=4)))

        h_a = compute_dhash(img_a)
        h_a_small = compute_dhash(img_a_small)
        h_b = compute_dhash(img_b)

        self.assertLessEqual(hamming_distance(h_a, h_a_small), 3)
        self.assertTrue(is_similar_hash(h_a_small, [h_a], max_distance=5))
        self.assertFalse(is_similar_hash(h_b, [h_a], max_distance=5))

    def test_inspect_and_format_delivery(self):
        small_bytes = _make_image_bytes(200, 200, (50, 100, 150), pattern=1)
        ok_small, _, _, _ = inspect_image_sync(small_bytes, min_resolution=500)
        self.assertFalse(ok_small)

        banner_bytes = _make_image_bytes(2000, 300, (50, 100, 150), pattern=1)
        ok_banner, _, _, _ = inspect_image_sync(banner_bytes, min_resolution=200, max_aspect_ratio=4.5)
        self.assertFalse(ok_banner)

        gif_bytes = _make_animated_gif_bytes()
        delivered_gif = format_for_delivery_sync(gif_bytes)
        with Image.open(io.BytesIO(delivered_gif)) as img:
            self.assertEqual(img.format, "GIF")
            self.assertTrue(getattr(img, "is_animated", False))

        webp_bytes = _make_image_bytes(800, 600, (40, 80, 120), pattern=3, fmt="WEBP")
        delivered_jpg = format_for_delivery_sync(webp_bytes)
        with Image.open(io.BytesIO(delivered_jpg)) as img:
            self.assertEqual(img.format, "JPEG")

    def test_padded_collage_preserves_images(self):
        imgs = [
            _make_image_bytes(800, 400, (100, 40, 40), pattern=1),
            _make_image_bytes(400, 800, (40, 100, 40), pattern=2),
            b"corrupt_bytes",
            _make_image_bytes(600, 600, (40, 40, 100), pattern=3),
        ]
        collage, kept = build_padded_collage_sync(imgs, tile_size=256)
        self.assertIsNotNone(collage)
        self.assertEqual(kept, [0, 1, 3])
        with Image.open(io.BytesIO(collage)) as im:
            self.assertGreater(im.width, 512)
            self.assertGreater(im.height, 512)

    def test_vlm_response_parsing(self):
        raw = '```json\n{"reason": "3号最清晰", "ranked_indices": [3, 1, 99], "confidence": 5, "refined_keyword": ""}\n```'
        parsed = parse_vlm_response(raw, total_count=9)
        self.assertEqual(parsed.ranked_indices, [2, 0])
        self.assertEqual(parsed.confidence, 5)
        self.assertEqual(parsed.reason, "3号最清晰")

        legacy = '输出：{"best_index": 0}'
        parsed_zero = parse_vlm_response(legacy, total_count=6)
        self.assertEqual(parsed_zero.ranked_indices, [])
        self.assertEqual(parsed_zero.confidence, 0)

        regex_fb = 'ranked_indices: [2, 4], confidence: 4'
        parsed_fb = parse_vlm_response(regex_fb, total_count=5)
        self.assertEqual(parsed_fb.ranked_indices, [1, 3])
        self.assertEqual(parsed_fb.confidence, 4)

    def test_pipeline_two_stage_failover_and_retry(self):
        thumb1 = _make_image_bytes(300, 300, (200, 50, 50), pattern=1)
        thumb2 = _make_image_bytes(300, 300, (50, 200, 50), pattern=2)
        hd2 = _make_image_bytes(1000, 800, (50, 200, 50), pattern=2)

        router = FakeRouter(
            {
                "模糊词": [
                    ImageCandidate(full_url="https://ex.com/full1.jpg", thumb_url="https://ex.com/t1.jpg", title="图1", source="bing"),
                ],
                "精确词": [
                    ImageCandidate(full_url="https://ex.com/bad_hd1.jpg", thumb_url="https://ex.com/t1.jpg", title="坏原图", source="bing"),
                    ImageCandidate(full_url="https://ex.com/good_hd2.jpg", thumb_url="https://ex.com/t2.jpg", title="好原图", source="bing"),
                ],
            }
        )
        downloader = FakeDownloader(
            {
                "https://ex.com/t1.jpg": thumb1,
                "https://ex.com/t2.jpg": thumb2,
                "https://ex.com/bad_hd1.jpg": None,  # Simulate 403 hotlink failure on rank #1
                "https://ex.com/good_hd2.jpg": hd2,  # Rank #2 succeeds seamlessly!
            }
        )
        pipeline = SearchPipeline(router=router, downloader=downloader)

        round_counter = {"n": 0}

        async def fake_vlm(images, desc, total, titles, is_multi, need):
            round_counter["n"] += 1
            self.assertIn("模糊词", desc)
            self.assertIn("测试目标", desc)
            if round_counter["n"] == 1:
                return VLMSelectionResult(
                    ranked_indices=[],
                    confidence=1,
                    reason="首轮偏题",
                    refined_keyword="精确词",
                )
            return VLMSelectionResult(
                ranked_indices=[0, 1],  # Rank 0 fails download -> must failover to rank 1!
                confidence=5,
                reason="命中",
            )

        outcome = asyncio.run(
            pipeline.search(
                keyword="模糊词",
                description="测试目标",
                count=1,
                use_vlm=True,
                miss_strategy="discard",
                config=SearchConfig(batch_size=4, min_resolution=500, enable_vlm_retry=True),
                custom_vlm_judge=fake_vlm,
            )
        )
        self.assertEqual(router.calls, ["模糊词", "精确词"])
        self.assertEqual(len(outcome.images), 1)
        self.assertEqual(outcome.images[0].url, "https://ex.com/good_hd2.jpg")
        self.assertFalse(outcome.is_fallback)

    def test_pipeline_strict_discard_stashes_fallback(self):
        thumb1 = _make_image_bytes(300, 300, (100, 100, 220), pattern=3)
        hd1 = _make_image_bytes(900, 900, (100, 100, 220), pattern=3)
        router = FakeRouter(
            {
                "稀缺图": [
                    ImageCandidate(full_url="https://ex.com/hd1.jpg", thumb_url="https://ex.com/t1.jpg", title="候选1", source="bing"),
                ]
            }
        )
        downloader = FakeDownloader({"https://ex.com/t1.jpg": thumb1, "https://ex.com/hd1.jpg": hd1})
        pipeline = SearchPipeline(router=router, downloader=downloader)

        async def reject_vlm(images, desc, total, titles, is_multi, need):
            return VLMSelectionResult(ranked_indices=[], confidence=1, reason="主体完全不符")

        outcome = asyncio.run(
            pipeline.search(
                keyword="稀缺图",
                description="特定对象",
                count=1,
                use_vlm=True,
                miss_strategy="discard",
                config=SearchConfig(batch_size=4, min_resolution=500, enable_vlm_retry=False),
                custom_vlm_judge=reject_vlm,
            )
        )
        self.assertEqual(outcome.images, [])
        self.assertTrue(outcome.discarded_no_match)
        self.assertIsNotNone(outcome.fallback_candidate)
        self.assertEqual(outcome.fallback_candidate.url, "https://ex.com/hd1.jpg")

    def test_schema_json_valid(self):
        schema_path = PLUGIN_ROOT / "_conf_schema.json"
        data = json.loads(schema_path.read_text(encoding="utf-8"))
        self.assertIn("search_miss_strategy", data)
        self.assertIn("vlm_input_mode", data)
        self.assertIn("enable_soutushenqi_browser", data)

    def test_transparent_png_matches_white_matted_preview(self):
        rgba = Image.new("RGBA", (600, 600), (0, 0, 0, 0))
        draw = ImageDraw.Draw(rgba)
        draw.ellipse([180, 180, 420, 420], fill=(220, 40, 60, 255))
        orig_buf = io.BytesIO()
        rgba.save(orig_buf, format="PNG")
        orig_png = orig_buf.getvalue()

        white_bg = Image.new("RGB", rgba.size, (255, 255, 255))
        white_bg.paste(rgba, mask=rgba.split()[-1])
        white_bg.thumbnail((200, 200), Image.Resampling.LANCZOS)
        thumb_buf = io.BytesIO()
        white_bg.save(thumb_buf, format="JPEG", quality=85)
        white_thumb = thumb_buf.getvalue()

        self.assertTrue(matches_preview_sync(orig_png, white_thumb))

        # Completely transparent 800x800 PNG must be rejected by both inspect and preview matching.
        blank_rgba = Image.new("RGBA", (800, 800), (0, 0, 0, 0))
        blank_buf = io.BytesIO()
        blank_rgba.save(blank_buf, format="PNG")
        blank_png = blank_buf.getvalue()
        self.assertFalse(inspect_image_sync(blank_png, min_resolution=500)[0])
        self.assertFalse(matches_preview_sync(blank_png, white_thumb))

        # Solid-white opaque placeholder must also fail structural match against structured preview.
        solid_white = _make_image_bytes(800, 800, (255, 255, 255), pattern=0, fmt="PNG")
        self.assertFalse(inspect_image_sync(solid_white, min_resolution=500)[0])
        self.assertFalse(matches_preview_sync(solid_white, white_thumb))

        # RGB + tRNS fully transparent PNG must be rejected by inspect_image_sync and matches_preview_sync.
        trns_buf = io.BytesIO()
        Image.new("RGB", (800, 800), "white").save(trns_buf, format="PNG", transparency=(255, 255, 255))
        trns_png = trns_buf.getvalue()
        self.assertFalse(inspect_image_sync(trns_png, min_resolution=500)[0])
        self.assertFalse(matches_preview_sync(trns_png, white_thumb))

    def test_v306_alpha_compositing_stripes_and_gif_intro(self):
        from astrbot_plugin_soutushenqi_pkg.image_ops import prepare_thumb_for_vlm_sync

        # White-on-transparent 2100x2100 PNG must preserve visibility both as PNG and when JPEG-budget forced.
        white_icon = Image.new("RGBA", (2100, 2100), (0, 0, 0, 0))
        ImageDraw.Draw(white_icon).ellipse((500, 500, 1600, 1600), fill=(255, 255, 255, 255))
        buf = io.BytesIO()
        white_icon.save(buf, format="PNG")
        for budget in (4 * 1024 * 1024, 64 * 1024):
            delivered = format_for_delivery_sync(buf.getvalue(), max_bytes=budget, min_resolution=500)
            self.assertTrue(delivered)
            self.assertTrue(inspect_image_sync(delivered, min_resolution=500)[0])

        # Black circle vs black triangle on transparent backgrounds must produce distinct dHashes and visible VLM inputs.
        c_im = Image.new("RGBA", (640, 640), (0, 0, 0, 0))
        ImageDraw.Draw(c_im).ellipse((160, 160, 480, 480), fill="black")
        t_im = Image.new("RGBA", (640, 640), (0, 0, 0, 0))
        ImageDraw.Draw(t_im).polygon([(0, 600), (320, 20), (600, 600)], fill="black")
        c_buf, t_buf = io.BytesIO(), io.BytesIO()
        c_im.save(c_buf, format="PNG")
        t_im.save(t_buf, format="PNG")
        _, _, _, h_c = inspect_image_sync(c_buf.getvalue(), min_resolution=500)
        _, _, _, h_t = inspect_image_sync(t_buf.getvalue(), min_resolution=500)
        self.assertFalse(is_similar_hash(h_c, [h_t]))
        self.assertIsNotNone(prepare_thumb_for_vlm_sync(c_buf.getvalue()))

        # 1024x1024 4px alternating stripes must not be misclassified as blank.
        stripes = Image.new("RGB", (1024, 1024), "white")
        s_draw = ImageDraw.Draw(stripes)
        for x in range(0, 1024, 8):
            s_draw.rectangle((x, 0, x + 3, 1023), fill="black")
        s_buf = io.BytesIO()
        stripes.save(s_buf, format="PNG")
        self.assertTrue(inspect_image_sync(s_buf.getvalue(), min_resolution=500)[0])

        # Animated GIF with transparent frame 0 and visible frame 1 must pass validation.
        f0 = Image.new("RGBA", (640, 640), (0, 0, 0, 0))
        f1 = f0.copy()
        ImageDraw.Draw(f1).ellipse((80, 80, 560, 560), fill="red")
        g_buf = io.BytesIO()
        f0.save(g_buf, format="GIF", save_all=True, append_images=[f1], duration=[50, 950], loop=0)
        self.assertTrue(inspect_image_sync(g_buf.getvalue(), min_resolution=500)[0])

        # 9-frame GIF where first 8 frames are solid grey and frame 9 holds visible subject must pass.
        frames = [Image.new("RGB", (520, 520), (i * 8,) * 3) for i in range(9)]
        ImageDraw.Draw(frames[-1]).ellipse((100, 100, 420, 420), fill="red")
        late_buf = io.BytesIO()
        frames[0].save(
            late_buf, format="GIF", save_all=True, append_images=frames[1:], duration=[30] * 8 + [2000], loop=0
        )
        self.assertTrue(inspect_image_sync(late_buf.getvalue(), min_resolution=500)[0])

    def test_transparent_preview_requires_matching_silhouette(self):
        def icon(left, color, size):
            im = Image.new("RGBA", (size, size))
            x = 0 if left else 3 * size // 5
            ImageDraw.Draw(im).rectangle((x, 0, x + 2 * size // 5, size - 1), fill=color)
            buf = io.BytesIO()
            im.save(buf, "PNG")
            return buf.getvalue()

        for color in ("black", "white", (28, 32, 38, 255)):
            preview = icon(True, color, 200)
            self.assertTrue(matches_preview_sync(icon(True, color, 600), preview))
            self.assertFalse(matches_preview_sync(icon(False, color, 600), preview))

    def test_exif_orientation_survives_vlm_and_delivery_encoding(self):
        from astrbot_plugin_soutushenqi_pkg.image_ops import prepare_thumb_for_vlm_sync

        im = Image.new("RGB", (600, 900), "white")
        ImageDraw.Draw(im).rectangle((0, 0, 299, 449), fill="red")
        for tag, size, point in [(3, (400, 600), (350, 550)), (6, (600, 400), (550, 50)),
                                 (8, (600, 400), (50, 350))]:
            with self.subTest(orientation=tag):
                exif = im.getexif()
                exif[274] = tag
                buf = io.BytesIO()
                im.save(buf, "JPEG", exif=exif)
                data = buf.getvalue()
                preview = prepare_thumb_for_vlm_sync(data, max_edge=600)
                self.assertTrue(matches_preview_sync(data, preview))
                for payload in (preview, format_for_delivery_sync(data, max_edge=600)):
                    with Image.open(io.BytesIO(payload)) as rendered:
                        self.assertEqual(rendered.size, size)
                        self.assertLess(rendered.getpixel(point)[1], 30)
                        self.assertEqual(rendered.getexif().get(274, 1), 1)

    def test_static_compliance_no_core_logging_or_pydantic(self):
        py_files = [
            *PLUGIN_ROOT.glob("*.py"),
            *(PLUGIN_ROOT / "sources").glob("*.py"),
        ]
        for path in py_files:
            content = path.read_text(encoding="utf-8")
            self.assertNotIn("astrbot.core", content, f"Private astrbot.core import in {path}")
            self.assertNotIn("import logging", content, f"Built-in logging import in {path}")
            self.assertNotIn("pydantic", content, f"Undeclared pydantic import in {path}")

    def test_command_arg_parser(self):
        parse_fn = _load_plugin_entry().parse_search_command_args

        self.assertEqual(parse_fn("/搜图 布偶猫"), ("布偶猫", "", 1))
        self.assertEqual(parse_fn("/搜图 布偶猫 蓝眼 俯拍特写"), ("布偶猫", "蓝眼 俯拍特写", 1))
        self.assertEqual(parse_fn("/搜图 最终幻想14 | 水晶塔夜景 高清"), ("最终幻想14", "水晶塔夜景 高清", 1))
        self.assertEqual(parse_fn("/搜图 -n 3 初音未来 壁纸"), ("初音未来", "壁纸", 3))
        self.assertEqual(parse_fn("/搜图 歼35战斗机 x2"), ("歼35战斗机", "", 2))
        self.assertEqual(parse_fn("/搜图"), ("", "", 1))
        for command in ("/搜图 -n 2", "/搜图 x2"):
            self.assertEqual(parse_fn(command)[0], "")

    def test_missing_or_invalid_confidence_cannot_pass(self):
        for score in (None, True, "4", 3.5, 0, 6):
            with self.subTest(score=score), self.assertRaises(ValueError):
                parse_vlm_response(json.dumps({"ranked_indices": [1], "confidence": score}), 2)
        for text in ('{"ranked_indices":[1]}', "ranked_indices: [1]", '{"best_index":1}'):
            with self.subTest(text=text), self.assertRaises(ValueError):
                parse_vlm_response(text, 2)

    def test_delivery_limits_and_preview_consistency(self):
        buf = io.BytesIO()
        original = Image.effect_noise((2048, 2048), 80).convert("RGB")
        original.save(buf, "JPEG", quality=95)
        budget = 1024 * 1024
        data = format_for_delivery_sync(buf.getvalue(), max_bytes=budget, min_resolution=800)
        self.assertLessEqual(len(data), budget)
        with Image.open(io.BytesIO(data)) as img:
            self.assertGreaterEqual(min(img.size), 800)
        self.assertFalse(format_for_delivery_sync(data, max_bytes=50, min_resolution=800))
        self.assertTrue(matches_preview_sync(buf.getvalue(), data))
        self.assertFalse(matches_preview_sync(data, _make_image_bytes(400, 400, (0, 0, 255))))


class PipelineRegressionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.first = ImageCandidate("hd1", "t1", title="first")
        self.second = ImageCandidate("hd2", "t2", title="second")
        self.router = FakeRouter({"cat": [self.first, self.second]})
        self.downloader = FakeDownloader({
            "t1": _make_image_bytes(360, 360, (10, 50, 200), pattern=1),
            "hd1": _make_image_bytes(900, 900, (10, 50, 200), pattern=1),
            "t2": _make_image_bytes(360, 360, (200, 50, 10), pattern=4),
            "hd2": _make_image_bytes(900, 900, (200, 50, 10), pattern=4),
        })
        self.pipeline = SearchPipeline(router=self.router, downloader=self.downloader)
        self.match = AsyncMock(return_value=VLMSelectionResult([0], 5))

    async def search(self, **kwargs):
        return await self.pipeline.search(
            keyword="cat", description="blue eyes",
            config=kwargs.pop("config", SearchConfig(batch_size=2)), **kwargs,
        )

    async def test_rejection_keeps_source_order_and_original_query_after_empty_retry(self):
        second_ready = asyncio.Event()
        download = self.downloader.fetch_bytes

        async def reversed_download(url, **kwargs):
            if url == "t1":
                await second_ready.wait()
            if url == "t2":
                second_ready.set()
            return await download(url, **kwargs)

        self.downloader.fetch_bytes = reversed_download
        reject = AsyncMock(return_value=VLMSelectionResult([1], 1, refined_keyword="new"))
        outcome = await self.search(custom_vlm_judge=reject)
        self.assertEqual(self.router.calls, ["cat", "new"])
        self.assertEqual(outcome.used_keyword, "cat")
        self.assertEqual(outcome.fallback_candidate.url, "hd1")
        self.assertTrue(outcome.discarded_no_match)

    async def test_refined_match_with_failed_original_never_revives_old_miss(self):
        self.router.mapping = {"cat": [self.first], "new": [self.second]}
        self.downloader.payloads["hd2"] = b"broken"
        for strategy in ("discard", "fallback"):
            judge = AsyncMock(side_effect=[
                VLMSelectionResult([], 1, refined_keyword="new"),
                VLMSelectionResult([0], 5),
            ])
            result = await self.search(custom_vlm_judge=judge, miss_strategy=strategy)
            self.assertIn("原图", result.error)
            self.assertEqual(result.used_keyword, "new")
            self.assertFalse(result.images or result.fallback_candidate or result.discarded_no_match)
            self.assertNotIn("hd1", self.downloader.requested)

    async def test_same_batch_deadline_preserves_completed_images(self):
        download = self.downloader.fetch_bytes

        async def slow_second(url, **kwargs):
            if url == "hd2":
                await asyncio.Event().wait()
            return await download(url, **kwargs)

        self.downloader.fetch_bytes = slow_second
        for vision in (False, True):
            with self.subTest(vision=vision):
                result = await self.search(
                    use_vlm=vision, count=2, total_timeout=0.75,
                    custom_vlm_judge=AsyncMock(return_value=VLMSelectionResult([0, 1], 5)),
                )
                self.assertEqual([im.url for im in result.images], ["hd1"])
                self.assertFalse(self.pipeline._query_cache)

    async def test_optional_fallback_respects_search_deadline(self):
        download = self.downloader.fetch_bytes
        cancelled = asyncio.Event()

        async def stall_original(url, **kwargs):
            if url == "hd1":
                try:
                    await asyncio.Event().wait()
                finally:
                    cancelled.set()
            return await download(url, **kwargs)

        self.downloader.fetch_bytes = stall_original
        result = await asyncio.wait_for(self.search(
            total_timeout=0.5, miss_strategy="fallback",
            custom_vlm_judge=AsyncMock(return_value=VLMSelectionResult([], 1)),
        ), 2)
        self.assertTrue(cancelled.is_set())
        self.assertTrue(result.discarded_no_match)
        self.assertFalse(result.images or result.fallback_candidate)

    async def test_automatic_explanation_discard_skips_originals(self):
        reject = AsyncMock(return_value=VLMSelectionResult([], 1))
        result = await self.search(custom_vlm_judge=reject, keep_fallback=False)
        self.assertTrue(result.discarded_no_match)
        self.assertIsNone(result.fallback_candidate)
        self.assertCountEqual(self.downloader.requested, ["t1", "t2"])
        direct = await self.search(custom_vlm_judge=reject, miss_strategy="fallback")
        self.assertTrue(direct.is_fallback)
        self.assertEqual(direct.images[0].url, "hd1")

    async def test_no_model_or_wrong_provider_never_reuses_an_unverified_result(self):
        missing = await self.search()
        self.assertTrue(missing.error)
        self.assertFalse(self.downloader.requested)
        reply = types.SimpleNamespace(completion_text='{"ranked_indices":[1],"confidence":4}')
        ctx = types.SimpleNamespace(llm_generate=AsyncMock(return_value=reply))
        for provider in ("a", "a", "b"):
            result = await self.search(vlm_context=ctx, vlm_provider_id=provider)
            self.assertEqual(len(result.images), 1)
        self.assertEqual(ctx.llm_generate.await_count, 2)
        strict = SearchConfig(batch_size=2, vlm_min_confidence=5)
        result = await self.search(vlm_context=ctx, vlm_provider_id="b", config=strict)
        self.assertTrue(result.discarded_no_match)
        self.assertEqual(ctx.llm_generate.await_count, 3)

    async def test_auth_or_malformed_response_is_not_a_visual_rejection(self):
        for failure in (RuntimeError("401 Unauthorized"), types.SimpleNamespace(completion_text='{"ranked_indices":[1]}')):
            ctx = types.SimpleNamespace(llm_generate=AsyncMock())
            if isinstance(failure, Exception):
                ctx.llm_generate.side_effect = failure
            else:
                ctx.llm_generate.return_value = failure
            with (
                patch("asyncio.sleep", new_callable=AsyncMock),
                patch.object(astrbot_logger, "warning") as warn_mock,
                patch.object(astrbot_logger, "error") as err_mock,
            ):
                result = await self.search(vlm_context=ctx, vlm_provider_id="a", miss_strategy="fallback")
            self.assertTrue(warn_mock.called or err_mock.called)
            self.assertTrue(result.error)
            self.assertFalse(result.images)
            self.assertFalse(result.discarded_no_match)
            self.assertNotIn("hd1", self.downloader.requested)
            self.assertEqual(ctx.llm_generate.await_count, 1 if isinstance(failure, Exception) else 3)

    async def test_original_failure_respects_minimum_and_avoids_duplicate_download(self):
        self.downloader.payloads["hd1"] = None
        result = await self.search(custom_vlm_judge=self.match)
        self.assertIn("原图", result.error)
        self.assertFalse(result.images)
        self.assertFalse(result.discarded_no_match)
        self.assertEqual(self.downloader.requested.count("hd1"), 1)

    async def test_placeholder_original_advances_to_next_rank(self):
        self.downloader.payloads["hd1"] = _make_image_bytes(900, 900, (0, 255, 0))
        judge = AsyncMock(return_value=VLMSelectionResult([0, 1], 5))
        result = await self.search(custom_vlm_judge=judge)
        self.assertEqual([image.url for image in result.images], ["hd2"])

    async def test_full_batch_of_dead_urls_advances_to_next_source(self):
        for use_vlm in (True, False):
            router = SourceRouter()
            router.bing.search = AsyncMock(return_value=[ImageCandidate(f"dead{i}") for i in range(12)])
            router.so360.search = AsyncMock(return_value=[self.first])
            self.pipeline.router = router
            result = await self.search(use_vlm=use_vlm, custom_vlm_judge=self.match)
            router.so360.search.assert_awaited_once()
            self.assertEqual([image.url for image in result.images], ["hd1"])

    async def test_another_host_can_supply_an_original_after_ranked_download_failure(self):
        router = SourceRouter()
        router.bing.search = AsyncMock(return_value=[self.first, self.second])
        router.so360.search = AsyncMock(return_value=[ImageCandidate("mirror", "t1")])
        self.pipeline.router = router
        self.downloader.payloads["mirror"] = self.downloader.payloads.pop("hd1")
        outcome = await self.search(custom_vlm_judge=self.match)
        self.assertEqual(outcome.images[0].url, "mirror")
        self.assertEqual(self.downloader.requested.count("hd1"), 1)
        self.assertEqual(self.match.await_count, 2)

    async def test_cancellation_does_not_launch_another_batch(self):
        for use_vlm in (True, False):
            started = asyncio.Event()
            calls = []

            async def blocked(url, **kwargs):
                calls.append(url)
                started.set()
                await asyncio.Event().wait()

            self.router.mapping["cat"] = [ImageCandidate(str(i)) for i in range(12)]
            self.downloader.fetch_bytes = blocked
            task = asyncio.create_task(self.search(use_vlm=use_vlm, custom_vlm_judge=self.match))
            await asyncio.wait_for(started.wait(), timeout=2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=2)
            self.assertLessEqual(len(calls), 6 if use_vlm else 4)
            self.match.assert_not_awaited()


    async def test_source_router_circuit_breaker_skips_failing_source(self):
        router = SourceRouter()
        router.wallhaven.search = AsyncMock(side_effect=asyncio.TimeoutError())
        router.bing.search = AsyncMock(return_value=[self.first])
        router.so360.search = AsyncMock(return_value=[])

        for _ in range(3):
            batches = [
                b async for b in router.iter_candidate_batches(
                    None, "wallpaper", 5, category="wallpaper"
                )
            ]
            self.assertEqual(len(batches), 1)
            self.assertEqual(batches[0][0].full_url, self.first.full_url)

        # Wallhaven fails twice -> enters cooldown and is skipped on the 3rd query.
        self.assertEqual(router.wallhaven.search.await_count, 2)
        self.assertEqual(router.bing.search.await_count, 3)

        # Simulate cooldown expiry -> Wallhaven is retried again.
        router._cooldown_until["wallhaven"] = 0.001
        _ = [b async for b in router.iter_candidate_batches(None, "wallpaper", 5, category="wallpaper")]
        self.assertEqual(router.wallhaven.search.await_count, 3)

    async def test_empty_results_never_trip_circuit_breaker(self):
        router = SourceRouter()

        async def bing_search(session, keyword, limit, min_resolution=0):
            return [self.first] if keyword == "cat" else []

        async def so360_search(session, keyword, limit, min_resolution=0):
            return [self.second] if keyword == "cat" else []

        router.bing.search = AsyncMock(side_effect=bing_search)
        router.so360.search = AsyncMock(side_effect=so360_search)

        for rare in ("rare_word_1", "rare_word_2"):
            batches = [b async for b in router.iter_candidate_batches(None, rare, 5)]
            self.assertEqual(batches, [])

        # Neither Bing nor 360 should be in cooldown after normal empty results.
        batches = [b async for b in router.iter_candidate_batches(None, "cat", 5)]
        self.assertEqual([b[0].full_url for b in batches], [self.first.full_url, self.second.full_url])

    async def test_pipeline_rejects_blank_transparent_original(self):
        rgba = Image.new("RGBA", (600, 600), (0, 0, 0, 0))
        draw = ImageDraw.Draw(rgba)
        draw.ellipse([180, 180, 420, 420], fill=(220, 40, 60, 255))
        white_bg = Image.new("RGB", rgba.size, (255, 255, 255))
        white_bg.paste(rgba, mask=rgba.split()[-1])
        white_bg.thumbnail((200, 200), Image.Resampling.LANCZOS)
        thumb_buf = io.BytesIO()
        white_bg.save(thumb_buf, format="JPEG", quality=85)

        blank_rgba = Image.new("RGBA", (800, 800), (0, 0, 0, 0))
        blank_buf = io.BytesIO()
        blank_rgba.save(blank_buf, format="PNG")

        trns_buf = io.BytesIO()
        Image.new("RGB", (800, 800), "white").save(trns_buf, format="PNG", transparency=(255, 255, 255))
        solid_white = _make_image_bytes(800, 800, (255, 255, 255), pattern=0, fmt="PNG")

        for bad_name, bad_bytes in (("rgba", blank_buf.getvalue()), ("trns", trns_buf.getvalue()), ("solid", solid_white)):
            with self.subTest(bad_name=bad_name):
                self.downloader.payloads["t1"] = thumb_buf.getvalue()
                self.downloader.payloads["hd1"] = bad_bytes
                judge = AsyncMock(return_value=VLMSelectionResult([0, 1], 5))
                result = await self.search(custom_vlm_judge=judge)
                self.assertEqual([image.url for image in result.images], ["hd2"])

        # No-VLM and same-URL paths must also reject RGB+tRNS and solid-white blanks.
        for bad_bytes in (trns_buf.getvalue(), solid_white):
            pipe = SearchPipeline(
                router=FakeRouter({"cat": [ImageCandidate("only")]}),
                downloader=FakeDownloader({"only": bad_bytes}),
            )
            no_vlm_res = await pipe.search(keyword="cat", description="", config=SearchConfig(), use_vlm=False)
            self.assertEqual(no_vlm_res.images, [])
            same_url_res = await pipe.search(
                keyword="cat",
                description="",
                config=SearchConfig(),
                use_vlm=True,
                custom_vlm_judge=AsyncMock(return_value=VLMSelectionResult([0], 5)),
            )
            self.assertEqual(same_url_res.images, [])

    async def test_circuit_breaker_half_open_limits_concurrent_probes(self):
        router = SourceRouter()

        async def outage(*args, **kwargs):
            await asyncio.sleep(0.01)
            raise TimeoutError()

        router.bing.search = AsyncMock(side_effect=outage)
        router.so360.search = AsyncMock(side_effect=outage)

        for _ in range(2):
            await router.fetch_candidates(None, "cat", 1)
        self.assertEqual(router.bing.search.await_count, 2)
        self.assertEqual(router.so360.search.await_count, 2)

        # Immediately after outage, 10 concurrent requests must not hammer either cooled-down source.
        await asyncio.gather(*(router.fetch_candidates(None, str(i), 1) for i in range(10)))
        self.assertEqual(router.bing.search.await_count, 2)
        self.assertEqual(router.so360.search.await_count, 2)

        # Once cooldown expires, 10 concurrent requests allow exactly 1 Half-Open probe per source.
        router._cooldown_until["bing"] = 0.001
        router._cooldown_until["so360"] = 0.001
        await asyncio.gather(*(router.fetch_candidates(None, str(i), 1) for i in range(10)))
        self.assertEqual(router.bing.search.await_count, 3)
        self.assertEqual(router.so360.search.await_count, 3)

    async def test_http_200_error_payloads_raise_source_request_error(self):
        router = SourceRouter()
        session = MagicMock()
        resp = session.get.return_value.__aenter__.return_value
        resp.status = 200
        resp.json = AsyncMock(return_value={"error": {"code": "maxlag"}})
        resp.text = AsyncMock(return_value='{"error":{"code":"maxlag"}}')

        for source in (router.wikimedia, router.wallhaven, router.so360, router.bing):
            with self.subTest(source=source.name), self.assertRaises(SourceRequestError):
                await source.search(session, "cat", 1)

    async def test_partial_timeout_partial_cache_and_rejected_middle_batch(self):
        # 1. Middle batch rejected with low confidence -> third source still reviewed to top up count=2.
        r1 = SourceRouter()
        r1.bing.search = AsyncMock(return_value=[ImageCandidate("a"), ImageCandidate("b")])
        r1.so360.search = AsyncMock(return_value=[ImageCandidate("c"), ImageCandidate("d")])
        r1.wikimedia.search = AsyncMock(return_value=[ImageCandidate("e")])
        p1 = SearchPipeline(
            router=r1,
            downloader=FakeDownloader({
                "a": _make_image_bytes(640, 640, (30, 50, 90), pattern=3),
                "b": _make_image_bytes(640, 640, (30, 50, 90), pattern=4),
                "c": _make_image_bytes(640, 640, (30, 50, 90), pattern=1),
                "d": _make_image_bytes(640, 640, (30, 50, 90), pattern=4),
                "e": _make_image_bytes(640, 640, (30, 50, 90), pattern=2),
            }),
        )
        res_mid = await p1.search(
            keyword="cat",
            description="",
            category="wiki",
            count=2,
            use_vlm=True,
            config=SearchConfig(batch_size=2),
            custom_vlm_judge=AsyncMock(
                side_effect=[
                    VLMSelectionResult([0], 5),
                    VLMSelectionResult([], 1),
                    VLMSelectionResult([0], 5),
                ]
            ),
        )
        self.assertEqual([im.url for im in res_mid.images], ["a", "e"])

        # 2. Provider failure during top-up must preserve first image WITHOUT caching incomplete result.
        ok_resp = types.SimpleNamespace(completion_text='{"confidence":5,"ranked_indices":[1]}')
        ctx = types.SimpleNamespace(
            llm_generate=AsyncMock(side_effect=[ok_resp, RuntimeError("quota"), ok_resp, ok_resp])
        )
        p2 = SearchPipeline(router=r1, downloader=p1.downloader)
        first = await p2.search(
            keyword="cat", description="", count=2, use_vlm=True,
            config=SearchConfig(batch_size=2), vlm_context=ctx, vlm_provider_id="vision",
        )
        self.assertEqual([im.url for im in first.images], ["a"])
        second = await p2.search(
            keyword="cat", description="", count=2, use_vlm=True,
            config=SearchConfig(batch_size=2), vlm_context=ctx, vlm_provider_id="vision",
        )
        self.assertEqual([im.url for im in second.images], ["a", "c"])

        # 3. Timeout during top-up returns already-approved image instead of discarding it.
        async def slow(*args, **kwargs):
            await asyncio.sleep(5)

        r1.so360.search = slow
        p3 = SearchPipeline(router=r1, downloader=p1.downloader)
        res_to = await p3.search(
            keyword="cat", description="", count=2, use_vlm=True,
            config=SearchConfig(batch_size=2),
            custom_vlm_judge=AsyncMock(return_value=VLMSelectionResult([0], 5)),
            total_timeout=0.3,
        )
        self.assertEqual([im.url for im in res_to.images], ["a"])


def _load_plugin_entry():
    """Load the real handlers without importing AstrBot or registering global tools."""
    class Star:
        def __init__(self, context):
            self.context = context

    def decorator(*args, **kwargs):
        return lambda func: func

    components = types.SimpleNamespace(Image=types.SimpleNamespace(fromBytes=bytes))
    api = types.SimpleNamespace(
        logger=astrbot_logger,
        message_components=components,
    )
    filters = types.SimpleNamespace(
        command=decorator,
        llm_tool=decorator,
        on_llm_request=decorator,
    )
    modules = {
        "astrbot": types.SimpleNamespace(api=api),
        "astrbot.api": api,
        "astrbot.api.message_components": components,
        "astrbot.api.event": types.SimpleNamespace(AstrMessageEvent=object, filter=filters),
        "astrbot.api.provider": types.SimpleNamespace(Provider=object, ProviderRequest=object),
        "astrbot.api.star": types.SimpleNamespace(Context=object, Star=Star, register=decorator),
    }
    with patch.dict(sys.modules, modules):
        return importlib.import_module(f"{PKG_NAME}.main")


class EntryRegressionTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.entry = _load_plugin_entry()

    def setUp(self):
        self.context = types.SimpleNamespace(add_llm_tools=lambda *tools: None)
        self.bot = self.entry.SouTuShenQiPlugin(self.context, {"enable_cmd_vlm_selection": False})

        async def reject(keyword, **kwargs):
            return SearchOutcome(
                discarded_no_match=True, used_keyword=keyword,
                fallback_candidate=SelectedImage(keyword, keyword.encode()),
            )

        self.bot.pipeline.search = AsyncMock(side_effect=reject)

    def event(self, sender, keyword="cat"):
        return types.SimpleNamespace(
            unified_msg_origin="qq:GroupMessage:group",
            get_sender_id=lambda: sender,
            message_str=f"搜图 {keyword}",
            plain_result=str,
            chain_result=list,
            send=AsyncMock(),
            make_result=types.SimpleNamespace,
        )

    async def search(self, sender, keyword):
        event = self.event(sender, keyword)
        return [msg async for msg in self.bot.cmd_search_image(event)]

    async def test_terminate_cancels_search_and_blocks_late_delivery(self):
        started = asyncio.Event()

        async def stall(**kwargs):
            started.set()
            await asyncio.Event().wait()

        self.bot.pipeline.search.side_effect = stall
        task = asyncio.create_task(self.search("A", "cat"))
        await asyncio.wait_for(started.wait(), 2)
        await asyncio.wait_for(self.bot.terminate(), 2)
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(self.bot._pending_searches or self.bot._fallback_cache)
        self.assertEqual(await self.search("B", "cat"), [])
        self.bot.pipeline.search.assert_awaited_once()

    async def test_terminate_cancels_pending_fallback_send(self):
        await self.search("A", "cat")
        event = self.event("A")
        started = asyncio.Event()

        async def stall_send(result):
            started.set()
            await asyncio.Event().wait()

        event.send.side_effect = stall_send
        task = asyncio.create_task(self.bot.tool_send_fallback(event))
        await asyncio.wait_for(started.wait(), 2)
        await asyncio.wait_for(self.bot.terminate(), 2)
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(self.bot._fallback_cache)

    async def test_disabled_explanation_stops_before_status_and_search(self):
        bot = self.entry.SouTuShenQiPlugin(self.context, {
            "enable_explanation_image": False, "notify_on_explanation": True,
        })
        bot.pipeline.search = AsyncMock()
        event = self.event("A")
        req = types.SimpleNamespace(system_prompt="")
        await bot.inject_explanation_instruction(event, req)
        self.assertIn("百科自动配图已关闭", req.system_prompt)
        msg = await bot.tool_search_image(event, keyword="cat", description="cat", is_explanation=True)
        self.assertIn("已关闭百科自动配图", msg)
        bot.pipeline.search.assert_not_awaited()
        event.send.assert_not_awaited()

    async def test_group_fallbacks_isolate_senders_and_ignore_explanations(self):
        await self.search("A", "cat")
        await self.search("B", "dog")
        self.bot.config["enable_explanation_vlm_selection"] = False
        await self.bot._execute_search_tool(
            event=self.event("A"), keyword="whale", description="whale", is_explanation=True
        )
        self.assertFalse(self.bot.pipeline.search.await_args.kwargs["keep_fallback"])
        result = [msg async for msg in self.bot.cmd_send_fallback(self.event("A"))]
        self.assertEqual(result, [[b"cat"]])
        event = self.event("B")
        await self.bot._execute_fallback_tool(event)
        self.assertEqual(event.send.await_args.args[0].chain, [b"dog"])
        self.assertIsNone(self.bot._get_fallback(self.event("C")))
        with patch.object(self.entry, "FALLBACK_CACHE_TTL", -1):
            self.assertIsNone(self.bot._get_fallback(self.event("A")))

    async def test_slow_request_cannot_overwrite_newer_search_or_restore_stale_image(self):
        started = asyncio.Event()
        release = asyncio.Event()
        reject = self.bot.pipeline.search.side_effect

        async def respond(keyword, **kwargs):
            if keyword == "old":
                started.set()
                await release.wait()
            if keyword == "success":
                return SearchOutcome(images=[SelectedImage("new", b"ok")])
            return await reject(keyword)

        self.bot.pipeline.search.side_effect = respond
        slow = asyncio.create_task(self.search("A", "old"))
        await asyncio.wait_for(started.wait(), 2)
        await self.search("A", "new")
        release.set()
        await slow
        self.assertEqual(self.bot._get_fallback(self.event("A"))[0], "new")
        await self.search("A", "success")
        self.assertIsNone(self.bot._get_fallback(self.event("A")))
        self.assertFalse(self.bot._pending_searches)


if __name__ == "__main__":
    unittest.main()
