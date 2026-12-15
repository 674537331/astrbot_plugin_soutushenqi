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


def _has_alpha_channel(img: Image.Image) -> bool:
    return "A" in img.getbands() or "transparency" in img.info


def _flatten_rgb_variants(img: Image.Image) -> List[Image.Image]:
    """Return RGB representations; for transparent images test white and dark mattes."""
    if not _has_alpha_channel(img):
        return [img.convert("RGB")]
    rgba = img.convert("RGBA")
    alpha = rgba.split()[-1]
    variants: List[Image.Image] = []
    for bg_color in ((255, 255, 255), (28, 32, 38)):
        bg = Image.new("RGB", rgba.size, bg_color)
        bg.paste(rgba, mask=alpha)
        variants.append(bg)
    return variants


def _frame_has_visible_content(frame: Image.Image, min_opaque_ratio: float = 0.02) -> bool:
    """Check whether a single image frame contains visible non-blank content."""
    if _has_alpha_channel(frame):
        alpha = frame.convert("RGBA").split()[-1].resize((64, 64), Image.Resampling.BILINEAR)
        getter = getattr(alpha, "get_flattened_data", alpha.getdata)
        pixels = list(getter())
        if not pixels:
            return False
        opaque = sum(1 for a in pixels if a >= 16)
        if (opaque / len(pixels)) < min_opaque_ratio:
            return False

    # Sample at two coprime NEAREST dimensions so regular stripe/grid patterns never alias to 0 variance.
    variants = _flatten_rgb_variants(frame)
    for v in variants:
        for dim in (128, 97):
            if max(ImageStat.Stat(v.resize((dim, dim), Image.Resampling.NEAREST)).stddev) >= 2.0:
                return True
    return False


def _select_representative_frame(img: Image.Image) -> Image.Image:
    """Return a visible frame copy for animated images, spanning start-to-end and preferring longer-held frames."""
    n_frames = int(getattr(img, "n_frames", 1) or 1)
    if not getattr(img, "is_animated", False) or n_frames <= 1:
        return img

    sample_limit = min(n_frames, 8)
    if sample_limit == n_frames:
        indices = list(range(n_frames))
    else:
        indices = []
        for i in range(sample_limit):
            idx = round(i * (n_frames - 1) / (sample_limit - 1))
            if idx not in indices:
                indices.append(idx)

    fallback_copy: Optional[Image.Image] = None
    best_visible: Optional[Image.Image] = None
    best_duration = -1
    try:
        for idx in indices:
            img.seek(idx)
            duration = int(img.info.get("duration") or 0)
            frame = img.copy()
            if fallback_copy is None:
                fallback_copy = frame
            if _frame_has_visible_content(frame):
                if best_visible is None or duration > best_duration:
                    best_visible = frame
                    best_duration = duration
    except Exception:
        pass
    finally:
        try:
            img.seek(0)
        except Exception:
            pass
    return best_visible or fallback_copy or img


def _has_visible_content(img: Image.Image, min_opaque_ratio: float = 0.02) -> bool:
    """Reject fully transparent (RGBA/LA/P/RGB+tRNS) or uniform blank images, supporting animated GIFs."""
    n_frames = int(getattr(img, "n_frames", 1) or 1)
    if getattr(img, "is_animated", False) and n_frames > 1:
        rep = _select_representative_frame(img)
        return _frame_has_visible_content(rep, min_opaque_ratio=min_opaque_ratio)
    return _frame_has_visible_content(img, min_opaque_ratio=min_opaque_ratio)


def _display_frame(img: Image.Image) -> Image.Image:
    """Use the orientation seen by viewers before comparing or re-encoding pixels."""
    frame = _select_representative_frame(img)
    if frame.getexif().get(274, 1) in range(2, 9):
        return ImageOps.exif_transpose(frame)
    return frame


def _composite_for_display(img: Image.Image) -> Image.Image:
    """Composite a transparent image onto whichever matte (white or dark slate) preserves highest contrast."""
    rep = _display_frame(img)
    if not _has_alpha_channel(rep):
        return rep.convert("RGB")

    rgba = rep.convert("RGBA")
    thumb = rgba.copy()
    thumb.thumbnail((128, 128), Image.Resampling.BILINEAR)
    thumb_alpha = thumb.split()[-1]

    best_bg = (255, 255, 255)
    best_std = -1.0
    for bg_color in ((255, 255, 255), (28, 32, 38)):
        probe = Image.new("RGB", thumb.size, bg_color)
        probe.paste(thumb, mask=thumb_alpha)
        std = sum(ImageStat.Stat(probe).stddev) / 3
        if std > best_std:
            best_std = std
            best_bg = bg_color

    canvas = Image.new("RGB", rgba.size, best_bg)
    canvas.paste(rgba, mask=rgba.split()[-1])
    return canvas


def compute_dhash(img: Image.Image) -> int:
    """Compute a 64-bit difference hash (dHash) after contrast-preserving alpha compositing."""
    display_img = _composite_for_display(img)
    gray = display_img.convert("L").resize((9, 8), Image.Resampling.BILINEAR)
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
                rgb = _composite_for_display(img)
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
            rgb = _composite_for_display(img)
            if max(rgb.size) > max_edge:
                rgb.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            rgb.save(buf, format="JPEG", quality=85, optimize=True)
            return buf.getvalue()
    except Exception:
        return None


def matches_preview_sync(original: bytes, preview: bytes) -> bool:
    """Reject blank transparent or placeholder originals while allowing resized/cropped/transparent matches."""
    if original is preview:
        return True
    try:
        with Image.open(io.BytesIO(original)) as full, Image.open(io.BytesIO(preview)) as thumb:
            if not _has_visible_content(full):
                return False
            full_rep = _display_frame(full)
            thumb_rep = _display_frame(thumb)
            full_rep.thumbnail((256, 256))
            thumb_rep.thumbnail((256, 256))
            if _has_alpha_channel(full_rep) and _has_alpha_channel(thumb_rep):
                # Pick a visible matte for each image. A white silhouette on
                # white would otherwise match any other white silhouette.
                full_variants = [_composite_for_display(full_rep)]
                ref_variants = [_composite_for_display(thumb_rep)]
            else:
                # A JPEG preview may already be flattened on either background.
                full_variants = _flatten_rgb_variants(full_rep)
                ref_variants = _flatten_rgb_variants(thumb_rep)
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
            for rgb in full_variants:
                for view in (rgb, ImageOps.fit(rgb, thumb_rep.size)):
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

            # For transparent images, try preserving RGBA PNG first (resized if needed) before JPEG fallback.
            if _has_alpha_channel(img):
                rgba = _display_frame(img).convert("RGBA")
                scale = max(max_edge / max(rgba.size), min_resolution / min(rgba.size))
                if scale < 1:
                    size = tuple(round(edge * scale) for edge in rgba.size)
                    rgba = rgba.resize(size, Image.Resampling.LANCZOS)
                png_buf = io.BytesIO()
                rgba.save(png_buf, format="PNG", optimize=True)
                if png_buf.tell() <= max_bytes:
                    return png_buf.getvalue()
                work = _composite_for_display(rgba)
            else:
                work = _display_frame(img).convert("RGB")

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
