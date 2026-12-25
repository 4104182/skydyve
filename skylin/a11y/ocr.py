"""Optional local OCR fallback powered by Tesseract TSV output."""

from __future__ import annotations

import io
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PIL import Image


@dataclass
class OcrItem:
    ref: str
    text: str
    x: int
    y: int
    w: int
    h: int
    cx: int
    cy: int
    conf: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "ref": self.ref,
            "text": self.text,
            "x": self.x,
            "y": self.y,
            "w": self.w,
            "h": self.h,
            "cx": self.cx,
            "cy": self.cy,
            "conf": round(self.conf, 1),
        }

    def format_line(self) -> str:
        return f'text "{self.text}" [ref={self.ref} x={self.cx} y={self.cy}]'


def is_available() -> bool:
    """Return True if the `tesseract` binary is installed on PATH."""
    return shutil.which("tesseract") is not None


def _finalize_group(
    words: list[dict[str, Any]],
    ref_index: int,
    offset: tuple[int, int],
    scale_x: float,
    scale_y: float,
) -> OcrItem:
    off_x, off_y = offset
    sx = scale_x if scale_x > 0 else 1.0
    sy = scale_y if scale_y > 0 else 1.0

    left = min(w["left"] for w in words)
    top = min(w["top"] for w in words)
    right = max(w["left"] + w["width"] for w in words)
    bottom = max(w["top"] + w["height"] for w in words)

    x = int(round(off_x + left / sx))
    y = int(round(off_y + top / sy))
    width = max(1, int(round((right - left) / sx)))
    height = max(1, int(round((bottom - top) / sy)))
    avg_conf = sum(w["conf"] for w in words) / len(words)
    text = " ".join(w["text"] for w in words)

    return OcrItem(
        ref=f"o{ref_index}",
        text=text,
        x=x,
        y=y,
        w=width,
        h=height,
        cx=x + width // 2,
        cy=y + height // 2,
        conf=avg_conf,
    )


def parse_tsv(
    tsv_text: str,
    min_conf: float = 45.0,
    offset: tuple[int, int] = (0, 0),
    scale_x: float = 1.0,
    scale_y: float = 1.0,
) -> list[OcrItem]:
    """Parse Tesseract TSV output into grouped, clickable screen-coordinate OcrItems."""
    lines = tsv_text.splitlines()
    if len(lines) < 2:
        return []

    header = lines[0].split("\t")
    idx_map = {name: i for i, name in enumerate(header)}
    required = ("level", "page_num", "block_num", "par_num", "line_num", "left", "top", "width", "height", "conf", "text")
    if not all(col in idx_map for col in required):
        return []

    by_line: dict[tuple[int, int, int, int], list[dict[str, Any]]] = {}
    for raw in lines[1:]:
        cols = raw.split("\t")
        if len(cols) < len(header):
            continue
        try:
            level = int(cols[idx_map["level"]])
            if level != 5:  # word level only
                continue
            conf = float(cols[idx_map["conf"]])
            text = cols[idx_map["text"]].strip()
            if not text or conf < min_conf:
                continue
            key = (
                int(cols[idx_map["page_num"]]),
                int(cols[idx_map["block_num"]]),
                int(cols[idx_map["par_num"]]),
                int(cols[idx_map["line_num"]]),
            )
            word = {
                "left": int(cols[idx_map["left"]]),
                "top": int(cols[idx_map["top"]]),
                "width": int(cols[idx_map["width"]]),
                "height": int(cols[idx_map["height"]]),
                "conf": conf,
                "text": text,
            }
            if word["width"] <= 0 or word["height"] <= 0:
                continue
            by_line.setdefault(key, []).append(word)
        except (ValueError, IndexError):
            continue

    items: list[OcrItem] = []
    ref_idx = 1
    for _line_key in sorted(by_line.keys()):
        words = sorted(by_line[_line_key], key=lambda w: w["left"])
        group: list[dict[str, Any]] = []
        for word in words:
            if not group:
                group.append(word)
                continue
            prev = group[-1]
            gap = word["left"] - (prev["left"] + prev["width"])
            avg_h = max(8.0, (prev["height"] + word["height"]) / 2.0)
            split_threshold = max(24.0, 1.8 * avg_h)
            if gap > split_threshold:
                items.append(_finalize_group(group, ref_idx, offset, scale_x, scale_y))
                ref_idx += 1
                group = [word]
            else:
                group.append(word)
        if group:
            items.append(_finalize_group(group, ref_idx, offset, scale_x, scale_y))
            ref_idx += 1

    items.sort(key=lambda it: (it.y // 12, it.x))
    # Re-index in reading order after sorting
    for i, item in enumerate(items, start=1):
        item.ref = f"o{i}"
    return items


def run_ocr_image(
    img: Image.Image,
    min_conf: float = 45.0,
    offset: tuple[int, int] = (0, 0),
    scale_x: float = 1.0,
    scale_y: float = 1.0,
    max_width: int = 1280,
    timeout: float = 15.0,
) -> list[OcrItem]:
    """Run Tesseract OCR on an in-memory PIL image via grayscale BMP stdin."""
    if not is_available():
        return []
    gray = img.convert("L")
    eff_sx = scale_x if scale_x > 0 else 1.0
    eff_sy = scale_y if scale_y > 0 else 1.0
    if max_width and gray.size[0] > max_width:
        ratio = max_width / gray.size[0]
        new_h = max(1, int(round(gray.size[1] * ratio)))
        eff_sx *= max_width / gray.size[0]
        eff_sy *= new_h / gray.size[1]
        gray = gray.resize((int(max_width), new_h), Image.Resampling.BILINEAR)
    buf = io.BytesIO()
    gray.save(buf, format="BMP")
    proc = subprocess.run(
        ["tesseract", "stdin", "stdout", "--psm", "11", "tsv"],
        input=buf.getvalue(),
        capture_output=True,
        timeout=timeout,
    )
    if proc.returncode != 0:
        return []
    return parse_tsv(
        proc.stdout.decode("utf-8", errors="replace"),
        min_conf=min_conf,
        offset=offset,
        scale_x=eff_sx,
        scale_y=eff_sy,
    )


def run_ocr(
    image_path: str | Path,
    min_conf: float = 45.0,
    offset: tuple[int, int] = (0, 0),
    scale_x: float = 1.0,
    scale_y: float = 1.0,
    timeout: float = 15.0,
) -> list[OcrItem]:
    """Run Tesseract OCR on `image_path` (fast grayscale BMP stdin) and return OcrItems."""
    if not is_available():
        return []
    path = Path(image_path)
    try:
        with Image.open(path) as img:
            return run_ocr_image(
                img,
                min_conf=min_conf,
                offset=offset,
                scale_x=scale_x,
                scale_y=scale_y,
                timeout=timeout,
            )
    except Exception:
        pass
    proc = subprocess.run(
        ["tesseract", str(path), "stdout", "--psm", "11", "tsv"],
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if proc.returncode != 0:
        return []
    return parse_tsv(
        proc.stdout,
        min_conf=min_conf,
        offset=offset,
        scale_x=scale_x,
        scale_y=scale_y,
    )
