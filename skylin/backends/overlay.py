"""Pillow helpers for screenshot coordinate grids, ref labels, and pixel diffs."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from PIL import Image, ImageChops, ImageDraw, ImageFont


def _load_font(size: int = 12) -> ImageFont.ImageFont:
    for candidate in (
        "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationMono-Bold.ttf",
    ):
        try:
            return ImageFont.truetype(candidate, size=size)
        except OSError:
            continue
    return ImageFont.load_default()


def draw_coordinate_grid(
    img: Image.Image,
    step: int = 100,
    scale_x: float = 1.0,
    scale_y: float = 1.0,
    offset: tuple[int, int] = (0, 0),
) -> Image.Image:
    """Return a copy of `img` with a labeled coordinate grid in original screen pixels."""
    if step <= 0:
        step = 100
    base = img.convert("RGBA")
    overlay = Image.new("RGBA", base.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    font = _load_font(12)

    width, height = base.size
    off_x, off_y = offset
    sx = scale_x if scale_x > 0 else 1.0
    sy = scale_y if scale_y > 0 else 1.0

    # Original screen bounds represented by this image
    screen_x0 = off_x
    screen_y0 = off_y
    screen_x1 = off_x + width / sx
    screen_y1 = off_y + height / sy

    first_x = int(screen_x0 // step) * step
    if first_x < screen_x0:
        first_x += step
    first_y = int(screen_y0 // step) * step
    if first_y < screen_y0:
        first_y += step

    line_color = (0, 180, 255, 110)
    bg_color = (0, 0, 0, 185)
    fg_color = (255, 255, 255, 245)

    x_screen = first_x
    while x_screen <= screen_x1:
        px = int(round((x_screen - off_x) * sx))
        if 0 <= px < width:
            draw.line([(px, 0), (px, height)], fill=line_color, width=1)
            label = str(int(x_screen))
            bbox = draw.textbbox((0, 0), label, font=font)
            tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
            lx = min(max(px + 2, 0), max(0, width - tw - 4))
            draw.rectangle([lx, 2, lx + tw + 4, th + 6], fill=bg_color)
            draw.text((lx + 2, 3), label, fill=fg_color, font=font)
        x_screen += step

    y_screen = first_y
    while y_screen <= screen_y1:
        py = int(round((y_screen - off_y) * sy))
        if 0 <= py < height:
            draw.line([(0, py), (width, py)], fill=line_color, width=1)
            label = str(int(y_screen))
            bbox = draw.textbbox((0, 0), label, font=font)
            tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
            ly = min(max(py + 2, 0), max(0, height - th - 4))
            draw.rectangle([2, ly, tw + 6, ly + th + 4], fill=bg_color)
            draw.text((4, ly + 1), label, fill=fg_color, font=font)
        y_screen += step

    composited = Image.alpha_composite(base, overlay)
    return composited.convert(img.mode if img.mode in ("RGB", "RGBA") else "RGB")


def draw_ref_labels(
    img: Image.Image,
    items: list[dict[str, Any]],
    scale_x: float = 1.0,
    scale_y: float = 1.0,
    offset: tuple[int, int] = (0, 0),
) -> Image.Image:
    """Return a copy of `img` with bounding boxes and compact ref badges ([e1], [o1])."""
    base = img.convert("RGBA")
    overlay = Image.new("RGBA", base.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    font = _load_font(11)

    width, height = base.size
    off_x, off_y = offset
    sx = scale_x if scale_x > 0 else 1.0
    sy = scale_y if scale_y > 0 else 1.0

    for item in items:
        ref = str(item.get("ref", ""))
        x = item.get("x")
        y = item.get("y")
        w = item.get("w")
        h = item.get("h")
        if not ref or x is None or y is None or w is None or h is None:
            continue
        if w <= 0 or h <= 0:
            continue

        x1 = int(round((x - off_x) * sx))
        y1 = int(round((y - off_y) * sy))
        x2 = int(round((x + w - off_x) * sx))
        y2 = int(round((y + h - off_y) * sy))
        if x2 < 0 or y2 < 0 or x1 >= width or y1 >= height:
            continue

        x1 = max(0, min(width - 1, x1))
        y1 = max(0, min(height - 1, y1))
        x2 = max(x1 + 1, min(width - 1, x2))
        y2 = max(y1 + 1, min(height - 1, y2))

        is_ocr = ref.startswith("o")
        border = (255, 165, 0, 220) if is_ocr else (0, 200, 120, 220)
        badge_bg = (200, 110, 0, 235) if is_ocr else (0, 140, 80, 235)

        draw.rectangle([x1, y1, x2, y2], outline=border, width=2)
        bbox = draw.textbbox((0, 0), ref, font=font)
        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        by1 = max(0, y1 - th - 4)
        bx2 = min(width, x1 + tw + 6)
        draw.rectangle([x1, by1, bx2, by1 + th + 4], fill=badge_bg)
        draw.text((x1 + 3, by1 + 1), ref, fill=(255, 255, 255, 255), font=font)

    composited = Image.alpha_composite(base, overlay)
    return composited.convert(img.mode if img.mode in ("RGB", "RGBA") else "RGB")


def compute_screenshot_diff(
    baseline_path: str | Path,
    current_path: str | Path,
    threshold: int = 12,
) -> dict[str, Any]:
    """Compare two screenshots and report changed pixel percentage and bounding box."""
    base_img = Image.open(baseline_path).convert("RGB")
    curr_img = Image.open(current_path).convert("RGB")

    same_size = base_img.size == curr_img.size
    if not same_size:
        return {
            "sameSize": False,
            "baselineSize": list(base_img.size),
            "currentSize": list(curr_img.size),
            "diffPercent": 100.0,
            "changedPixels": curr_img.size[0] * curr_img.size[1],
            "totalPixels": curr_img.size[0] * curr_img.size[1],
            "changedBbox": [0, 0, curr_img.size[0], curr_img.size[1]],
        }

    diff = ImageChops.difference(base_img, curr_img).convert("L")
    mask = diff.point(lambda p: 255 if p > threshold else 0)
    hist = mask.histogram()
    changed_pixels = hist[255] if len(hist) > 255 else 0
    total_pixels = base_img.size[0] * base_img.size[1]
    pct = round((changed_pixels / total_pixels) * 100.0, 4) if total_pixels else 0.0
    bbox = mask.getbbox()

    return {
        "sameSize": True,
        "baselineSize": list(base_img.size),
        "currentSize": list(curr_img.size),
        "diffPercent": pct,
        "changedPixels": changed_pixels,
        "totalPixels": total_pixels,
        "changedBbox": list(bbox) if bbox else None,
    }
