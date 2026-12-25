"""Unit tests for Tesseract TSV parsing, grouping, gap splitting, and coordinate scaling."""

from __future__ import annotations

import unittest

from skydyve.a11y.ocr import parse_tsv


SAMPLE_TSV = "\n".join(
    [
        "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext",
        "1\t1\t0\t0\t0\t0\t0\t0\t800\t600\t-1\t",
        # Same phrase "Play Game" (small gap of 8px)
        "5\t1\t1\t1\t1\t1\t100\t50\t40\t20\t95.0\tPlay",
        "5\t1\t1\t1\t1\t2\t148\t50\t52\t20\t94.0\tGame",
        # Separate button on same row (large gap of 100px)
        "5\t1\t1\t1\t1\t3\t300\t50\t80\t20\t92.0\tSettings",
        # Low-confidence noise (should be dropped)
        "5\t1\t1\t1\t2\t1\t100\t120\t30\t20\t15.0\t###",
        # Good word on line 2
        "5\t1\t2\t1\t1\t1\t100\t200\t60\t24\t88.0\tQuit",
    ]
)


class TestOCR(unittest.TestCase):
    def test_parse_tsv_grouping_and_splitting(self) -> None:
        items = parse_tsv(SAMPLE_TSV, min_conf=45.0)
        self.assertEqual(len(items), 3)
        self.assertEqual(items[0].ref, "o1")
        self.assertEqual(items[0].text, "Play Game")
        self.assertEqual((items[0].x, items[0].y, items[0].w, items[0].h), (100, 50, 100, 20))
        self.assertEqual((items[0].cx, items[0].cy), (150, 60))

        self.assertEqual(items[1].ref, "o2")
        self.assertEqual(items[1].text, "Settings")
        self.assertEqual(items[1].cx, 340)

        self.assertEqual(items[2].ref, "o3")
        self.assertEqual(items[2].text, "Quit")

    def test_parse_tsv_with_offset_and_scale(self) -> None:
        items = parse_tsv(SAMPLE_TSV, min_conf=45.0, offset=(50, 25), scale_x=0.5, scale_y=0.5)
        # left=100 at 0.5 scale -> 200 + offset 50 = 250
        self.assertEqual(items[0].x, 250)
        self.assertEqual(items[0].y, 125)
        self.assertEqual(items[0].w, 200)
        self.assertEqual(items[0].h, 40)
        self.assertEqual((items[0].cx, items[0].cy), (350, 145))

    def test_format_line(self) -> None:
        items = parse_tsv(SAMPLE_TSV, min_conf=45.0)
        self.assertEqual(items[0].format_line(), 'text "Play Game" [ref=o1 x=150 y=60]')


if __name__ == "__main__":
    unittest.main()
