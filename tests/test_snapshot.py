"""Unit tests for AT-SPI2 snapshot building, filtering, diffing, wake-up, and OCR fallback."""

from __future__ import annotations

import unittest
from unittest.mock import patch

from skydyve.a11y.ocr import OcrItem
from skydyve.a11y.snapshot import SnapshotManager, walk_tree
from skydyve.a11y.tree import WindowInfo


class MockNode:
    def __init__(
        self,
        role: str,
        name: str = "",
        *,
        states: set[str] | None = None,
        actions: list[str] | None = None,
        text: str | None = None,
        extents: tuple[int, int, int, int] | None = None,
        editable: bool = False,
        children: list["MockNode"] | None = None,
    ) -> None:
        self.role = role
        self.name = name
        self.states = states if states is not None else {"showing", "visible"}
        self.actions = actions or []
        self.text = text
        self.extents = extents
        self.editable = editable
        self.children = children or []
        self.attr_calls = 0

    def to_node_info(self) -> dict:
        return {
            "role": self.role,
            "name": self.name,
            "description": "",
            "states": self.states,
            "actions": self.actions,
            "text": "[redacted]" if self.role == "password text" else self.text,
            "extents": self.extents,
            "editable": self.editable,
        }

    def get_child_count(self) -> int:
        return len(self.children)

    def get_child_at_index(self, idx: int) -> "MockNode":
        return self.children[idx]

    def get_attributes(self) -> dict:
        self.attr_calls += 1
        return {}

    def get_relation_set(self) -> list:
        return []


class TestSnapshot(unittest.TestCase):
    def _sample_tree(self) -> MockNode:
        return MockNode(
            "frame",
            "Settings",
            children=[
                MockNode(
                    "filler",
                    "",
                    children=[
                        MockNode(
                            "panel",
                            "",
                            children=[
                                MockNode("heading", "Account"),
                                MockNode("entry", "Username", text="alice", editable=True),
                                MockNode("password text", "Password", text="s3cr3t!", editable=True),
                                MockNode("push button", "Save", actions=["click"], extents=(100, 200, 80, 32)),
                                MockNode("push button", "HiddenBtn", states=set(), actions=["click"]),
                                MockNode("push button", "Cancel", actions=["click"]),
                            ],
                        )
                    ],
                )
            ],
        )

    def test_wrapper_collapse_invisible_filter_and_password_redaction(self) -> None:
        walk = walk_tree(self._sample_tree(), window_id="w1")
        out = "\n".join(walk.lines)
        self.assertNotIn("filler", out)
        self.assertNotIn("panel", out)
        self.assertNotIn("HiddenBtn", out)
        self.assertNotIn("s3cr3t!", out)
        self.assertIn("[redacted]", out)
        self.assertIn('heading "Account"', out)
        self.assertIn('[ref=e1]', out)
        self.assertIn('[ref=e2]', out)
        self.assertIn('[ref=e3]', out)
        self.assertIn('[ref=e4]', out)
        self.assertEqual(walk.interactive_count, 4)

    def test_interactive_find_within_diff_delta(self) -> None:
        root = self._sample_tree()
        win = WindowInfo(id="w1", app="settings", title="Settings", pid=123, role="frame", active=True, accessible=root)
        mgr = SnapshotManager()

        snap = mgr.snapshot_window(win, interactive=True)
        self.assertNotIn('heading "Account"', snap["text"])
        self.assertIn('push button "Save"', snap["text"])

        # Find with context
        found = mgr.snapshot_window(win, find="/save/i", context=1)
        self.assertIn("Save", found["text"])

        # Within subtree
        sub = mgr.snapshot_window(win, within="e3")
        self.assertEqual(sub["interactiveCount"], 0)

        # Delta first time on fresh manager = full snapshot; second time = no changes
        delta_mgr = SnapshotManager()
        d1 = delta_mgr.snapshot_window(win, delta=True)
        self.assertFalse(d1["isDiff"])
        d2 = delta_mgr.snapshot_window(win, delta=True)
        self.assertTrue(d2["isDiff"])
        self.assertIn("no changes", d2["text"])

        # Mutate tree and check diff
        root.children[0].children[0].children.append(MockNode("push button", "Apply", actions=["click"]))
        d3 = delta_mgr.snapshot_window(win, diff=True)
        self.assertTrue(d3["isDiff"])
        self.assertIn('+  push button "Apply"', d3["text"])

    def test_sparse_atspi_auto_ocr_fallback(self) -> None:
        sparse_root = MockNode("frame", "CustomGame", children=[MockNode("canvas", "")])
        win = WindowInfo(
            id="w2",
            app="customgame",
            title="CustomGame",
            pid=456,
            role="frame",
            active=True,
            accessible=sparse_root,
        )
        mgr = SnapshotManager()
        fake_ocr = [
            OcrItem(ref="o1", text="Play Game", x=900, y=520, w=120, h=40, cx=960, cy=540, conf=95.0),
            OcrItem(ref="o2", text="Quit", x=920, y=600, w=80, h=30, cx=960, cy=615, conf=92.0),
        ]
        snap = mgr.snapshot_window(
            win,
            ocr="auto",
            ocr_available=True,
            ocr_runner=lambda: fake_ocr,
        )
        self.assertEqual(snap["source"], "ocr")
        self.assertEqual(snap["ocrCount"], 2)
        self.assertIn("[ocr fallback: sparse accessibility tree]", snap["text"])
        self.assertIn('[ref=o1 x=960 y=540]', snap["text"])
        entry = mgr.lookup_ref("o1", "w2")
        self.assertIsNotNone(entry)
        self.assertEqual(entry.kind, "ocr")
        self.assertEqual((entry.cx, entry.cy), (960, 540))

    def test_chromium_electron_wakeup_probe(self) -> None:
        empty_frame = MockNode("frame", "Discord", children=[])
        app_node = MockNode("application", "discord", children=[empty_frame])
        win = WindowInfo(
            id="w3",
            app="discord",
            title="Discord",
            pid=789,
            role="frame",
            active=True,
            exe="/opt/discord/Discord",
            accessible=empty_frame,
            app_accessible=app_node,
        )
        mgr = SnapshotManager()
        with patch("skydyve.a11y.snapshot.time.sleep"):
            snap = mgr.snapshot_window(win, ocr="never", wakeup_wait=0.0)
        self.assertTrue(snap["wokeUp"])
        self.assertGreaterEqual(app_node.attr_calls, 1)
        self.assertGreaterEqual(empty_frame.attr_calls, 1)

    def test_deep_gtk4_container_nesting_not_truncated(self) -> None:
        inner = MockNode("push button", "Home Folder", actions=["click"])
        cur = inner
        for _ in range(16):
            cur = MockNode("panel", "", children=[cur])
        root = MockNode("frame", "Devices & Locations", children=[cur])
        walk = walk_tree(root, window_id="w9", max_depth=10)
        self.assertEqual(walk.interactive_count, 1)
        self.assertIn('push button "Home Folder"', "\n".join(walk.lines))

    def test_visible_without_showing_is_excluded(self) -> None:
        root = MockNode(
            "frame",
            "LibreOffice",
            children=[
                MockNode("menu", "File", states={"showing", "visible"}, actions=["click"]),
                MockNode("menu item", "Text Document", states={"visible"}, actions=["click"]),
            ],
        )
        walk = walk_tree(root, window_id="w14")
        out = "\n".join(walk.lines)
        self.assertIn('menu "File"', out)
        self.assertNotIn("Text Document", out)

    def test_occluded_window_ocr_emits_warning(self) -> None:
        sparse_root = MockNode("frame", "HiddenApp", children=[MockNode("canvas", "")])
        win = WindowInfo(
            id="w13",
            app="baobab",
            title="Devices & Locations",
            pid=111,
            role="frame",
            active=False,
            accessible=sparse_root,
        )
        mgr = SnapshotManager()
        fake_ocr = [
            OcrItem(ref="o1", text="OtherWindow", x=10, y=10, w=80, h=20, cx=50, cy=20, conf=90.0),
        ]
        # ocr="auto" skips OCR on occluded windows to avoid multi-second background stalls
        auto_snap = mgr.snapshot_window(
            win,
            ocr="auto",
            ocr_available=True,
            ocr_runner=lambda: fake_ocr,
        )
        self.assertEqual(auto_snap["ocrCount"], 0)
        self.assertEqual(auto_snap["source"], "atspi")

        # ocr="always" on an occluded target is refused (never captures the hidden window)
        snap = mgr.snapshot_window(
            win,
            ocr="always",
            ocr_available=True,
            ocr_runner=lambda: fake_ocr,
        )
        self.assertEqual(snap["ocrCount"], 0)
        self.assertEqual(snap["source"], "atspi")
        self.assertEqual(snap["ocrSkipped"], "occluded")
        self.assertFalse(snap["ocrTargetOccluded"])
        self.assertNotIn("OtherWindow", snap["text"])
        self.assertIsNone(mgr.lookup_ref("o1", "w13"))
        # Workspace targets are still allowed to OCR
        ws_id = "w14"
        ws_win = WindowInfo(
            id=ws_id,
            app="baobab",
            title="Devices & Locations",
            pid=111,
            role="frame",
            active=False,
            accessible=sparse_root,
        )
        ws_snap = mgr.snapshot_window(
            ws_win,
            ocr="always",
            ocr_available=True,
            ocr_runner=lambda: fake_ocr,
            workspace=True,
        )
        self.assertEqual(ws_snap["ocrCount"], 1)
        self.assertIsNone(ws_snap["ocrSkipped"])


if __name__ == "__main__":
    unittest.main()
