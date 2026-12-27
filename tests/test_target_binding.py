"""Unit tests for focus-independent target binding and window echo payloads."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from skydyve.a11y.tree import WindowInfo
from skydyve.context.engine import ContextEngine
from skydyve.memory import SessionMemory
from skydyve.tools import SkydyveEngine
from skydyve.user_guard import UserPriorityGuard
from skydyve.window_registry import StableWindowRegistry
from test_user_guard import FakeBackend, FakeClock


class _UnavailableProvider:
    name = "unavailable"

    def available(self) -> bool:
        return False

    def capabilities(self) -> dict[str, bool]:
        return {}

    def status(self) -> dict[str, Any]:
        return {"provider": self.name, "available": False, "connected": False, "stackKnown": False}


def _win(
    wid: str,
    app: str,
    title: str,
    *,
    pid: int,
    focused: bool = False,
    stack_index: int | None = 0,
    occluded: bool = False,
    wm_id: str | None = None,
) -> WindowInfo:
    return WindowInfo(
        id=wid,
        app=app,
        title=title,
        pid=pid,
        role="frame",
        active=focused,
        extents=(0, 0, 800, 600),
        stack_index=stack_index,
        occluded=occluded,
        focused=focused,
        wm_id=wm_id or f"0x{wid[-1]}",
        wm_provider="fake",
        stack_known=stack_index is not None,
    )


class TestTargetBinding(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        self.mem = SessionMemory(tmp / "history.jsonl", tmp / "session.json")
        self.registry = StableWindowRegistry(tmp / "window-registry.json")
        self.settings = {
            "zOrderPolicy": "background",
            "backgroundPlacement": "below",
            "zOrderSettleMs": 0,
            "contextMaxEvents": 100,
            "contextReconcileMs": 1000,
            "contextProcsIntervalMs": 500,
        }
        self.guard = UserPriorityGuard(
            idle_provider=lambda: 9000,
            clock=FakeClock(),
            sleeper=lambda _s: None,
            yield_wait_seconds=0.0,
        )
        self.windows: list[WindowInfo] = []
        self.engine = SkydyveEngine(
            FakeBackend(),
            user_guard=self.guard,
            memory=self.mem,
            wm_provider=_UnavailableProvider(),
            registry=self.registry,
            context=ContextEngine(wm_provider=None, start_sources=False, settings=self.settings),
            settings=self.settings,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _dispatch(self, tool: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        with patch("skydyve.tools.list_windows_and_app_count", return_value=(list(self.windows), 1)):
            return self.engine.dispatch(tool, args or {})

    def test_unbound_never_falls_back_to_active_window(self) -> None:
        self.windows = [
            _win("w1", "code", "Editor", pid=11, focused=True, stack_index=0),
            _win("w2", "gedit", "Notes", pid=22, stack_index=1),
        ]
        for action in ("focus", "close", "minimize", "maximize"):
            res = self._dispatch("windows", {"action": action})
            self.assertFalse(res["ok"])
            self.assertTrue(res.get("needsTarget"), res)
            ids = [c["id"] for c in res["candidates"]]
            self.assertEqual(ids, ["w1", "w2"])
            for cand in res["candidates"]:
                for key in ("id", "app", "title", "focusedByUser", "stackIndex", "occluded"):
                    self.assertIn(key, cand)

        # actions with no bound target also needsTarget
        res_actions = self._dispatch("actions", {"action": "list"})
        self.assertTrue(res_actions["needsTarget"])

        # bind via memory set_target then clear
        bound = self._dispatch("memory", {"action": "set_target", "window": "w2"})
        self.assertTrue(bound["ok"])
        self.assertEqual(self.mem.get_target()["id"], "w2")
        cleared = self._dispatch("memory", {"action": "clear_target"})
        self.assertTrue(cleared["ok"])
        self.assertIsNone(self.mem.get_target())
        self.assertTrue(self._dispatch("windows", {"action": "focus"})["needsTarget"])

    def test_windows_target_and_echo_shape(self) -> None:
        self.windows = [
            _win("w1", "code", "Editor", pid=11, focused=True, stack_index=0),
            _win("w2", "gedit", "Notes", pid=22, stack_index=1, occluded=True),
        ]
        res = self._dispatch("windows", {"action": "target", "window": "w2"})
        self.assertTrue(res["ok"])
        echo = res["target"]
        self.assertEqual(echo["id"], "w2")
        self.assertEqual(echo["app"], "gedit")
        self.assertEqual(echo["title"], "Notes")
        self.assertFalse(echo["focusedByUser"])
        self.assertEqual(echo["stackIndex"], 1)
        self.assertTrue(echo["occluded"])
        self.assertFalse(echo.get("gone", False))
        self.assertEqual(res["boundBy"], "windows")

        tgt = self._dispatch("memory", {"action": "target"})
        self.assertTrue(tgt["ok"])
        self.assertEqual(tgt["target"]["id"], "w2")
        self.assertEqual(tgt["boundBy"], "windows")

        # windows list still enumerates all windows with stack metadata
        listing = self._dispatch("windows", {"action": "list"})
        self.assertEqual([w["id"] for w in listing["windows"]], ["w1", "w2"])

    def test_focus_switch_keeps_hitting_bound_target(self) -> None:
        self.windows = [
            _win("w1", "code", "Editor", pid=11, focused=True, stack_index=0),
            _win("w2", "gedit", "Notes", pid=22, stack_index=1),
        ]
        # Bind w2 explicitly
        self.assertTrue(self._dispatch("windows", {"action": "target", "window": "w2"})["ok"])

        # User switches focus to w1; bound target remains w2 and is reported unfocused/occluded
        self.windows = [
            _win("w1", "code", "Editor", pid=11, focused=True, stack_index=0),
            _win("w2", "gedit", "Notes", pid=22, focused=False, stack_index=1, occluded=True),
        ]
        refused = self._dispatch("windows", {"action": "focus"})
        self.assertFalse(refused["ok"])
        self.assertEqual(refused["refused"], "zOrderPolicy=background")
        self.assertTrue(refused["needsForeground"])
        self.assertEqual(refused["window"]["id"], "w2")
        self.assertFalse(refused["window"]["focusedByUser"])
        self.assertTrue(refused["window"]["occluded"])
        # Never silently focused/raised anything
        self.assertEqual(self.mem.get_target()["id"], "w2")

        # context uses the bound target, and reports focusedByUser from live stack
        world = self.engine.context.world
        world.update_state(
            windows=[
                {
                    "id": "w1",
                    "app": "code",
                    "title": "Editor",
                    "stackIndex": 0,
                    "focused": True,
                    "occluded": False,
                    "minimized": False,
                },
                {
                    "id": "w2",
                    "app": "gedit",
                    "title": "Notes",
                    "stackIndex": 1,
                    "focused": False,
                    "occluded": True,
                    "minimized": False,
                },
            ]
        )
        ctx = self._dispatch("context", {})
        self.assertTrue(ctx["ok"])
        self.assertEqual(ctx["target"]["id"], "w2")
        self.assertFalse(ctx["target"]["focusedByUser"])
        self.assertTrue(ctx["target"]["occluded"])
        self.assertEqual(ctx["target"]["stackIndex"], 1)

    def test_gone_target_and_unknown_explicit(self) -> None:
        self.windows = [_win("w1", "gedit", "Notes", pid=22, focused=True, stack_index=0)]
        self.assertTrue(self._dispatch("windows", {"action": "target", "window": "w1"})["ok"])

        # Window closes; list now only has w2
        self.windows = [_win("w2", "code", "Editor", pid=11, focused=True, stack_index=0)]
        res = self._dispatch("windows", {"action": "focus"})
        self.assertFalse(res["ok"])
        self.assertTrue(res["gone"])
        self.assertEqual(res["id"], "w1")
        self.assertTrue(res["window"]["gone"])
        self.assertEqual(res["lastKnown"]["id"], "w1")

        res_explicit = self._dispatch("windows", {"action": "target", "window": "w1"})
        self.assertTrue(res_explicit["gone"])
        # Querying the bound target after it closed reports gone instead of a stale live echo.
        res_bound = self._dispatch("windows", {"action": "target"})
        self.assertFalse(res_bound["ok"])
        self.assertTrue(res_bound["gone"])
        self.assertTrue(res_bound["window"]["gone"])
        mem_bound = self._dispatch("memory", {"action": "target"})
        self.assertFalse(mem_bound["ok"])
        self.assertTrue(mem_bound["gone"])

        # Unknown window never binds and returns candidates
        unknown = self._dispatch("windows", {"action": "target", "window": "does-not-exist"})
        self.assertFalse(unknown["ok"])
        self.assertTrue(unknown["needsTarget"])
        self.assertEqual([c["id"] for c in unknown["candidates"]], ["w2"])

        # Explicit window binds immediately when applicable
        explicit = self._dispatch("windows", {"action": "focus", "window": "w2"})
        self.assertFalse(explicit["ok"])  # refused by z-order policy
        self.assertEqual(explicit["refused"], "zOrderPolicy=background")
        self.assertEqual(self.mem.get_target()["id"], "w2")


if __name__ == "__main__":
    unittest.main()
