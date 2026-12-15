# -*- coding: utf-8 -*-
from __future__ import annotations

import io
import math
from typing import List, Optional, Tuple

from PIL import Image, ImageChops, ImageDraw, ImageFont, ImageOps, ImageStat

TILE_SIZE = 448
GRID_GAP = 8
HEADER_HEIGHT = 36
MAX_SEND_EDGE = 2048
COLLAGE_QUALITY = 88
OUTPUT_JPEG_QUALITY = 88

_FONT_CACHE: dict[int, ImageFont.ImageFont] = {}


def _get_font(size: int = 24) -> ImageFont.ImageFont:
    cached = _FONT_CACHE.get(size)
    if cached is not None:
        return cached

    font_candidates = (
        "msyh.ttc",
        "simhei.ttf",
        "arial.ttf",
        "DejaVuSans-Bold.ttf",
        "DejaVuSans.ttf",
        "NotoSansCJK-Regular.ttc",
    )
    for name in font_candidates:
        try:
            font = ImageFont.truetype(name, size)
            _FONT_CACHE[size] = font
            return font
        except OSError:
            continue

    try:
        font = ImageFont.load_default(size=size)
    except TypeError:
        font = ImageFont.load_default()
    _FONT_CACHE[size] = font
    return font


def compute_dhash(img: Image.Image) -> int:
    """Compute a 64-bit difference hash (dHash) resistant to minor scaling/brightness shifts."""
    gray = img.convert("L").resize((9, 8), Image.Resampling.BILINEAR)
    getter = getattr(gray, "get_flattened_data", gray.getdata)
    pixels = list(getter())
    bits = 0
    for row in range(8):
        offset = row * 9
        for col in range(8):
            bits = (bits << 1) | (1 if pixels[offset + col] > pixels[offset + col + 1] else 0)
    return bits


def hamming_distance(h1: int, h2: int) -> int:
    return (h1 ^ h2).bit_count()


def is_similar_hash(new_hash: int, seen_hashes: List[int], max_distance: int = 5) -> bool:
    return any(hamming_distance(new_hash, existing) <= max_distance for existing in seen_hashes)


def _has_alpha_channel(img: Image.Image) -> bool:
    return "A" in img.getbands() or "transparency" in img.info


def _has_visible_content(img: Image.Image, min_opaque_ratio: float = 0.02) -> bool:
    """Reject fully transparent (RGBA/LA/P/RGB+tRNS) or uniform blank images."""
    if _has_alpha_channel(img):
        alpha = img.convert("RGBA").split()[-1].resize((64, 64), Image.Resampling.BILINEAR)
        getter = getattr(alpha, "get_flattened_data", alpha.getdata)
        pixels = list(getter())
        if not pixels:
            return False
        opaque = sum(1 for a in pixels if a >= 16)
        if (opaque / len(pixels)) < min_opaque_ratio:
            return False

    # Multi-frame animated GIFs may start on a blank fade-in frame.
    if getattr(img, "is_animated", False) and getattr(img, "n_frames", 1) > 1:
        return True

    # Sample with NEAREST so high-frequency textures/noise are not averaged out into false blanks.
    variants = _flatten_rgb_variants(img)
    return any(
        max(ImageStat.Stat(v.resize((128, 128), Image.Resampling.NEAREST)).stddev) >= 2.0
        for v in variants
    )


def inspect_image_sync(
    img_bytes: bytes,
    min_resolution: int = 0,
    max_aspect_ratio: float = 4.5,
) -> Tuple[bool, int, int, int]:
    """Validate image bytes and return (is_valid, width, height, dhash)."""
    try:
        with Image.open(io.BytesIO(img_bytes)) as img:
            width, height = img.size
            if width <= 0 or height <= 0:
                return False, 0, 0, 0
            if min_resolution > 0 and (width < min_resolution or height < min_resolution):
                return False, width, height, 0
            ratio = max(width / height, height / width)
            if max_aspect_ratio > 0 and ratio > max_aspect_ratio:
                return False, width, height, 0
            if not _has_visible_content(img):
                return False, width, height, 0
            dhash = compute_dhash(img)
            return True, width, height, dhash
    except Exception:
        return False, 0, 0, 0


def build_padded_collage_sync(
    images: List[bytes],
    *,
    tile_size: int = TILE_SIZE,
) -> Tuple[Optional[bytes], List[int]]:
    """Build an aspect-ratio-preserving padded collage with clear grid dividers and index headers.

    Returns (collage_jpeg_bytes, kept_original_indices).
    """
    tiles: List[Image.Image] = []
    kept_indices: List[int] = []

    for idx, raw in enumerate(images):
        try:
            with Image.open(io.BytesIO(raw)) as img:
                rgb = img.convert("RGB")
                # ImageOps.pad preserves full composition instead of cropping heads/edges off.
                padded = ImageOps.pad(
                    rgb,
                    (tile_size, tile_size),
                    method=Image.Resampling.LANCZOS,
                    color=(24, 24, 28),
                )
                tiles.append(padded)
                kept_indices.append(idx)
        except Exception:
            continue

    if not tiles:
        return None, []

    cols = math.ceil(math.sqrt(len(tiles)))
    rows = math.ceil(len(tiles) / cols)

    cell_w = tile_size
    cell_h = tile_size + HEADER_HEIGHT
    canvas_w = cols * cell_w + (cols + 1) * GRID_GAP
    canvas_h = rows * cell_h + (rows + 1) * GRID_GAP

    # High-contrast neutral frame between cells prevents VLM from confusing adjacent borders.
    collage = Image.new("RGB", (canvas_w, canvas_h), (235, 238, 242))
    draw = ImageDraw.Draw(collage)
    font = _get_font(24)

    for pos, tile in enumerate(tiles):
        r, c = divmod(pos, cols)
        x = GRID_GAP + c * (cell_w + GRID_GAP)
        y = GRID_GAP + r * (cell_h + GRID_GAP)

        # Dedicated header bar above each tile so the label never obscures image content.
        draw.rectangle([x, y, x + cell_w - 1, y + HEADER_HEIGHT - 1], fill=(20, 22, 28))
        label = f"#{pos + 1}"
        draw.text((x + 12, y + 5), label, fill=(255, 255, 255), font=font)

        collage.paste(tile, (x, y + HEADER_HEIGHT))
        draw.rectangle([x, y, x + cell_w - 1, y + cell_h - 1], outline=(40, 44, 52), width=2)

    buf = io.BytesIO()
    collage.save(buf, format="JPEG", quality=COLLAGE_QUALITY, optimize=True)
    return buf.getvalue(), kept_indices


def prepare_thumb_for_vlm_sync(raw: bytes, max_edge: int = 768) -> Optional[bytes]:
    """Normalize a single candidate image to compact JPEG bytes for multi_image VLM mode."""
    try:
        with Image.open(io.BytesIO(raw)) as img:
            rgb = img.convert("RGB")
            if max(rgb.size) > max_edge:
                rgb.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            rgb.save(buf, format="JPEG", quality=85, optimize=True)
            return buf.getvalue()
    except Exception:
        return None


def _flatten_rgb_variants(img: Image.Image) -> List[Image.Image]:
    """Return RGB representations; for transparent images test white and black mattes."""
    if not _has_alpha_channel(img):
        return [img.convert("RGB")]
    rgba = img.convert("RGBA")
    alpha = rgba.split()[-1]
    variants: List[Image.Image] = []
    for bg_color in ((255, 255, 255), (0, 0, 0)):
        bg = Image.new("RGB", rgba.size, bg_color)
        bg.paste(rgba, mask=alpha)
        variants.append(bg)
    return variants


def matches_preview_sync(original: bytes, preview: bytes) -> bool:
    """Reject blank transparent or placeholder originals while allowing resized/cropped/transparent matches."""
    if original is preview:
        return True
    try:
        with Image.open(io.BytesIO(original)) as full, Image.open(io.BytesIO(preview)) as thumb:
            if not _has_visible_content(full):
                return False
            full.thumbnail((256, 256))
            thumb.thumbnail((256, 256))
            ref_variants = _flatten_rgb_variants(thumb)
            ref_data = [
                (
                    v.resize((24, 24)),
                    sum(ImageStat.Stat(v.resize((24, 24))).stddev) / 3,
                    compute_dhash(v),
                )
                for v in ref_variants
            ]
            # Compare RGB, contrast variance, and dHash structure so blank/solid placeholders
            # cannot slip through against a mostly-white preview containing a small subject.
            for rgb in _flatten_rgb_variants(full):
                for view in (rgb, ImageOps.fit(rgb, thumb.size)):
                    sample = view.resize((24, 24))
                    sample_std = sum(ImageStat.Stat(sample).stddev) / 3
                    sample_hash = compute_dhash(view)
                    for reference, ref_std, ref_hash in ref_data:
                        diff = ImageChops.difference(sample, reference)
                        if sum(ImageStat.Stat(diff).mean) / 3 > 40:
                            continue
                        if ref_std >= 12.0:
                            if sample_std < max(5.0, ref_std * 0.25):
                                continue
                            if hamming_distance(sample_hash, ref_hash) > 20:
                                continue
                        return True
    except (ValueError, OSError, Image.DecompressionBombError):
        return False
    return False


def format_for_delivery_sync(
    img_bytes: bytes,
    *,
    max_bytes: int = 4 * 1024 * 1024,
    max_edge: int = MAX_SEND_EDGE,
    min_resolution: int = 1,
) -> bytes:
    """Return an empty payload when size and resolution cannot both be satisfied."""
    min_resolution = max(1, min_resolution)
    try:
        with Image.open(io.BytesIO(img_bytes)) as img:
            if min(img.size) < min_resolution or max_bytes <= 0:
                return b""
            fmt = (img.format or "").upper()
            is_animated = bool(getattr(img, "is_animated", False))

            # Preserve animated GIFs directly if within size budget.
            if fmt == "GIF" and is_animated and len(img_bytes) <= max_bytes:
                return img_bytes

            # Keep original JPEG/PNG untouched when already within size and dimension limits.
            if fmt in ("JPEG", "PNG") and len(img_bytes) <= max_bytes and max(img.size) <= max_edge:
                return img_bytes

            if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
                rgba = img.convert("RGBA")
                bg = Image.new("RGB", rgba.size, (255, 255, 255))
                bg.paste(rgba, mask=rgba.split()[-1])
                work = bg
            else:
                work = img.convert("RGB")

            # Preserve the configured minimum even for very wide or tall images.
            scale = max(max_edge / max(work.size), min_resolution / min(work.size))
            if scale < 1:
                size = tuple(round(edge * scale) for edge in work.size)
                work = work.resize(size, Image.Resampling.LANCZOS)

            while True:
                for quality in (OUTPUT_JPEG_QUALITY, 80, 70):
                    buf = io.BytesIO()
                    work.save(buf, format="JPEG", quality=quality, optimize=True)
                    if buf.tell() <= max_bytes:
                        return buf.getvalue()
                if min(work.size) <= min_resolution:
                    return b""
                factor = min(0.9, math.sqrt(max_bytes / buf.tell()))
                factor = max(factor, min_resolution / min(work.size))
                size = tuple(max(min_resolution, int(edge * factor)) for edge in work.size)
                work = work.resize(size, Image.Resampling.LANCZOS)
    except Exception:
        return b""
