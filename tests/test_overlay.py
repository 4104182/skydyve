"""Unit tests for Pillow coordinate grid, ref label badges, and screenshot diffs."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw

from skydyve.backends.overlay import (
    compute_screenshot_diff,
    draw_coordinate_grid,
    draw_ref_labels,
)


class TestOverlay(unittest.TestCase):
    def test_draw_coordinate_grid_preserves_size_and_modifies_pixels(self) -> None:
        img = Image.new("RGB", (400, 300), (20, 20, 20))
        out = draw_coordinate_grid(img, step=100, scale_x=1.0, scale_y=1.0, offset=(0, 0))
        self.assertEqual(out.size, (400, 300))
        diff = ImageChops.difference(img, out)
        self.assertIsNotNone(diff.getbbox())

    def test_draw_ref_labels_handles_atspi_and_ocr_refs(self) -> None:
        img = Image.new("RGB", (400, 300), (10, 10, 10))
        items = [
            {"ref": "e1", "x": 50, "y": 50, "w": 80, "h": 30},
            {"ref": "o1", "x": 200, "y": 120, "w": 100, "h": 40},
        ]
        out = draw_ref_labels(img, items)
        self.assertEqual(out.size, (400, 300))
        self.assertIsNotNone(ImageChops.difference(img, out).getbbox())

    def test_compute_screenshot_diff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p1 = Path(tmp) / "a.png"
            p2 = Path(tmp) / "b.png"
            img1 = Image.new("RGB", (100, 100), (0, 0, 0))
            img2 = img1.copy()
            ImageDraw.Draw(img2).rectangle([10, 10, 19, 19], fill=(255, 255, 255))
            img1.save(p1)
            img2.save(p2)

            same = compute_screenshot_diff(p1, p1)
            self.assertTrue(same["sameSize"])
            self.assertEqual(same["diffPercent"], 0.0)
            self.assertIsNone(same["changedBbox"])

            changed = compute_screenshot_diff(p1, p2)
            self.assertTrue(changed["sameSize"])
            self.assertEqual(changed["changedPixels"], 100)
            self.assertAlmostEqual(changed["diffPercent"], 1.0, places=2)
            self.assertEqual(changed["changedBbox"], [10, 10, 20, 20])


if __name__ == "__main__":
    unittest.main()
