"""Regression tests for audit fixes across timeouts, X11, Wayland coords, stateless polling, and CLI."""

from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from skydyve.__main__ import _build_parser
from skydyve.a11y.snapshot import RefEntry, SnapshotManager
from skydyve.a11y.tree import WindowInfo, grab_node_focus
from skydyve.backends.x11 import X11Backend
from skydyve.installer import _patch_codex_toml
from skydyve.memory import SessionMemory
from skydyve.protocol import compute_tool_timeout
from skydyve.tools import SkydyveEngine
from skydyve.user_guard import UserPriorityGuard
from test_snapshot import MockNode
from test_user_guard import FakeBackend, FakeClock


class TestAuditFixes(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._mem = SessionMemory(Path(self._tmp.name) / "h.jsonl", Path(self._tmp.name) / "s.json")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _engine(self, backend: FakeBackend, user_guard: UserPriorityGuard) -> SkydyveEngine:
        return SkydyveEngine(backend, user_guard=user_guard, memory=self._mem)
    def test_compute_tool_timeout(self) -> None:
        self.assertEqual(compute_tool_timeout("status", {}), 60.0)
        self.assertGreaterEqual(compute_tool_timeout("handoff", {}), 315.0)
        self.assertGreaterEqual(compute_tool_timeout("handoff", {"timeout": 600}), 615.0)
        self.assertGreaterEqual(compute_tool_timeout("wait_for", {"timeout": 90}), 105.0)
        self.assertGreaterEqual(
            compute_tool_timeout(
                "run_steps",
                {"steps": [{"tool": "wait_for", "args": {"timeout": 40}}, {"tool": "click", "args": {}}]},
            ),
            120.0,
        )

    def test_x11_type_text_uses_double_dash(self) -> None:
        backend = X11Backend()
        captured: list[list[str]] = []
        with patch.object(backend, "_run_xdo", side_effect=lambda args: captured.append(args)):
            backend.type_text("-flag hello")
        self.assertEqual(captured, [["type", "--clearmodifiers", "--delay", "8", "--", "-flag hello"]])

    def test_wayland_window_relative_coords_rejected(self) -> None:
        backend = FakeBackend()
        backend.session_type = "wayland"
        guard = UserPriorityGuard(idle_provider=lambda: 9000, clock=FakeClock())
        engine = self._engine(backend, user_guard=guard)

        floating_entry = RefEntry(
            ref="e1",
            kind="atspi",
            window_id="w1",
            role="push button",
            name="Close",
            extents=(525, 42, 16, 16),
            window_extents=(0, 0, 652, 584),
            cx=533,
            cy=50,
        )
        self.assertFalse(engine._entry_has_valid_global_coords(floating_entry))

        ocr_entry = RefEntry(
            ref="o1",
            kind="ocr",
            window_id="w1",
            role="text",
            name="Play",
            extents=(100, 100, 50, 20),
            window_extents=(0, 0, 652, 584),
            cx=125,
            cy=110,
        )
        self.assertTrue(engine._entry_has_valid_global_coords(ocr_entry))

        x11_backend = FakeBackend()
        x11_backend.session_type = "x11"
        x11_engine = self._engine(x11_backend, user_guard=guard)
        self.assertTrue(x11_engine._entry_has_valid_global_coords(floating_entry))

        # Hover on window-relative Wayland ref raises a clear error
        engine.snapshots.refs["w1"] = {"e1": floating_entry}
        engine.snapshots.last_window_id = "w1"
        with self.assertRaises(ValueError):
            engine.dispatch("hover", {"ref": "e1"})

    def test_stateless_snapshot_preserves_refs_and_diff_state(self) -> None:
        root1 = MockNode("frame", "App", children=[MockNode("push button", "First", actions=["click"])])
        root2 = MockNode("frame", "App", children=[MockNode("push button", "Second", actions=["click"])])
        win1 = WindowInfo(id="w1", app="app", title="App", pid=1, role="frame", active=True, accessible=root1)
        win2 = WindowInfo(id="w1", app="app", title="App", pid=1, role="frame", active=True, accessible=root2)

        mgr = SnapshotManager()
        mgr.snapshot_window(win1, ocr="never")
        stateless = mgr.snapshot_window(win2, ocr="never", stateless=True)
        self.assertIn("Second", stateless["text"])
        self.assertEqual(mgr.lookup_ref("e1", "w1").name, "First")

        diff = mgr.snapshot_window(win1, ocr="never", diff=True)
        self.assertIn("no changes", diff["text"])

    def test_run_steps_stops_on_error_and_propagates_yield(self) -> None:
        backend = FakeBackend()
        idle_guard = UserPriorityGuard(idle_provider=lambda: 9000, clock=FakeClock())
        engine = self._engine(backend, user_guard=idle_guard)

        ok_res = engine.dispatch(
            "run_steps",
            {
                "steps": [
                    {"tool": "click", "args": {"x": 10, "y": 20}},
                    {"tool": "type", "args": {"text": "abc"}},
                ]
            },
        )
        self.assertTrue(ok_res["ok"])
        self.assertEqual(ok_res["completed"], 2)

        err_res = engine.dispatch(
            "run_steps",
            {
                "steps": [
                    {"tool": "click", "args": {"x": 10, "y": 20}},
                    {"tool": "click", "args": {"ref": "missing"}},
                    {"tool": "type", "args": {"text": "should-not-run"}},
                ]
            },
        )
        self.assertFalse(err_res["ok"])
        self.assertEqual(err_res["completed"], 1)

        busy_guard = UserPriorityGuard(idle_provider=lambda: 100, clock=FakeClock(), yield_wait_seconds=0.0)
        busy_engine = self._engine(backend, user_guard=busy_guard)
        yield_res = busy_engine.dispatch(
            "run_steps",
            {"steps": [{"tool": "click", "args": {"x": 10, "y": 20}}]},
        )
        self.assertFalse(yield_res["ok"])
        self.assertTrue(yield_res["yieldedToUser"])

    def test_handoff_and_resume(self) -> None:
        backend = FakeBackend()
        engine = self._engine(backend, user_guard=UserPriorityGuard(idle_provider=lambda: 9000, clock=FakeClock()))
        out: dict = {}

        def _waiter() -> None:
            out.update(engine.dispatch("handoff", {"message": "Approve", "timeout": 5.0}))

        t = threading.Thread(target=_waiter, daemon=True)
        t.start()
        time.sleep(0.05)
        res = engine.resume_handoff()
        t.join(timeout=2.0)

        self.assertTrue(res["resumed"])
        self.assertTrue(out["ok"])
        self.assertTrue(out["resumed"])

    def test_cli_force_flag_accepted_on_input_commands(self) -> None:
        parser = _build_parser()
        for argv in (
            ["click", "e1", "--force"],
            ["fill", "e1", "hi", "--force"],
            ["type", "hi", "--force"],
            ["press", "Return", "--force"],
            ["windows", "focus", "w1", "--force"],
            ["clipboard", "copy_focused", "--force"],
            ["hover", "--x", "1", "--y", "2", "--force"],
            ["drag", "--x1", "1", "--y1", "2", "--x2", "3", "--y2", "4", "--force"],
            ["scroll", "--dy", "10", "--force"],
        ):
            ns = parser.parse_args(argv)
            self.assertTrue(ns.force, f"--force not parsed for {argv}")

    def test_patch_codex_toml_escapes_special_chars(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "config.toml"
            cmd = '/home/u/my "quoted"\\bin/skydyve'
            self.assertTrue(_patch_codex_toml(cfg, cmd))
            content = cfg.read_text(encoding="utf-8")
            self.assertIn(r'command = "/home/u/my \"quoted\"\\bin/skydyve"', content)

    def test_grab_node_focus_catches_direct_gerror(self) -> None:
        class BrokenAtspiNode:
            def grab_focus(self) -> bool:
                raise RuntimeError("atspi_error:  (1)")

        self.assertFalse(grab_node_focus(BrokenAtspiNode()))

    def test_occluded_visible_window_click_ref_guarded(self) -> None:
        from skydyve.wm.base import WindowManagerProvider

        class _NoopWm(WindowManagerProvider):
            name = "noop"

            def available(self) -> bool:
                return False

            def list_windows(self):
                return []

        backend = FakeBackend()
        backend.session_type = "x11"
        guard = UserPriorityGuard(idle_provider=lambda: 9000, clock=FakeClock())
        engine = SkydyveEngine(
            backend,
            user_guard=guard,
            memory=self._mem,
            wm_provider=_NoopWm(),
        )

        occluded_entry = RefEntry(
            ref="e1",
            kind="atspi",
            window_id="w16",
            role="button",
            name="Profile",
            accessible=MockNode("button", "Profile", actions=[]),
            extents=(100, 100, 120, 40),
            window_extents=(26, 60, 700, 700),
            window_active=False,
            cx=160,
            cy=120,
        )
        engine.snapshots.refs["w16"] = {"e1": occluded_entry}
        engine.snapshots.last_window_id = "w16"

        res = engine.dispatch("click", {"ref": "e1"})
        self.assertFalse(res["ok"])
        self.assertTrue(res["needsForeground"])
        self.assertIn("occluded", res["reason"])
        self.assertEqual(res["window"]["id"], "w16")


if __name__ == "__main__":
    unittest.main()
