# -*- coding: utf-8 -*-
from __future__ import annotations

import asyncio
import importlib.util
import io
import json
import sys
import types
import unittest
from pathlib import Path
from typing import List, Optional, Tuple

from PIL import Image, ImageDraw

# Load the plugin directory as a synthetic package so relative imports work without AstrBot installed.
PLUGIN_ROOT = Path(__file__).resolve().parent.parent
PKG_NAME = "astrbot_plugin_soutushenqi_pkg"


def _bootstrap_package() -> None:
    if PKG_NAME in sys.modules:
        return
    pkg = types.ModuleType(PKG_NAME)
    pkg.__path__ = [str(PLUGIN_ROOT)]  # type: ignore[attr-defined]
    sys.modules[PKG_NAME] = pkg


_bootstrap_package()

from astrbot_plugin_soutushenqi_pkg.downloader import is_safe_url, resolve_referer  # noqa: E402
from astrbot_plugin_soutushenqi_pkg.image_ops import (  # noqa: E402
    build_padded_collage_sync,
    compute_dhash,
    format_for_delivery_sync,
    hamming_distance,
    inspect_image_sync,
    is_similar_hash,
)
from astrbot_plugin_soutushenqi_pkg.models import (  # noqa: E402
    ImageCandidate,
    SearchConfig,
    VLMSelectionResult,
)
from astrbot_plugin_soutushenqi_pkg.pipeline import SearchPipeline  # noqa: E402
from astrbot_plugin_soutushenqi_pkg.sources.base import is_valid_image_url  # noqa: E402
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

    def test_command_arg_parser(self):
        # Extract parse_search_command_args without needing astrbot installed
        import ast

        src = (PLUGIN_ROOT / "main.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        func_node = next(
            n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "parse_search_command_args"
        )
        ns = {"re": __import__("re"), "Tuple": Tuple}
        exec(compile(ast.Module(body=[func_node], type_ignores=[]), "main.py", "exec"), ns)
        parse_fn = ns["parse_search_command_args"]

        self.assertEqual(parse_fn("/搜图 布偶猫"), ("布偶猫", "", 1))
        self.assertEqual(parse_fn("/搜图 布偶猫 蓝眼 俯拍特写"), ("布偶猫", "蓝眼 俯拍特写", 1))
        self.assertEqual(parse_fn("/搜图 最终幻想14 | 水晶塔夜景 高清"), ("最终幻想14", "水晶塔夜景 高清", 1))
        self.assertEqual(parse_fn("/搜图 -n 3 初音未来 壁纸"), ("初音未来", "壁纸", 3))
        self.assertEqual(parse_fn("/搜图 歼35战斗机 x2"), ("歼35战斗机", "", 2))
        self.assertEqual(parse_fn("/搜图"), ("", "", 1))


if __name__ == "__main__":
    unittest.main()
