"""Unit tests for UserPriorityGuard and clipboard preservation in SkydyveEngine."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any, Callable

from skydyve.a11y.snapshot import RefEntry
from skydyve.backends.base import DesktopBackend
from skydyve.memory import SessionMemory
from skydyve.tools import SkydyveEngine
from skydyve.user_guard import UserActiveError, UserPriorityGuard


class FakeBackend(DesktopBackend):
    session_type = "wayland"

    def __init__(self) -> None:
        self.clipboard = "user-original"
        self.calls: list[tuple[str, Any]] = []

    def connect(self, interactive: bool = False) -> dict[str, Any]:
        return {"connected": True}

    def disconnect(self) -> None:
        pass

    def status(self) -> dict[str, Any]:
        return {"connected": True, "sessionType": "wayland"}

    def pointer_move(self, x: float, y: float) -> None:
        self.calls.append(("move", (x, y)))

    def pointer_button(self, button: str, pressed: bool) -> None:
        self.calls.append(("button", (button, pressed)))

    def pointer_scroll(self, dx: float = 0.0, dy: float = 0.0, x: float | None = None, y: float | None = None) -> None:
        self.calls.append(("scroll", (dx, dy, x, y)))

    def pointer_drag(self, x1: float, y1: float, x2: float, y2: float, button: str = "left", steps: int = 10) -> None:
        self.calls.append(("drag", (x1, y1, x2, y2, button)))

    def key_combo(self, combo: str) -> None:
        self.calls.append(("key", combo))

    def type_text(self, text: str) -> None:
        self.calls.append(("type", text))

    def screenshot(self, output_path: Path | None = None, region=None, max_width=None) -> dict[str, Any]:
        return {"path": "/tmp/fake.png", "width": 100, "height": 100}

    def clipboard_get(self) -> str:
        return self.clipboard

    def clipboard_set(self, text: str) -> None:
        self.clipboard = text
        self.calls.append(("clip_set", text))

    def notify_handoff(self, handoff_id: str, message: str, on_continue: Callable[[], None]) -> bool:
        return True


class FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def sleep(self, dt: float) -> None:
        self.now += dt


class FakeAccessible:
    def perform_action(self, preferred):
        return True, "click"

    def grab_focus(self) -> bool:
        return True


class TestUserPriorityGuard(unittest.TestCase):
    def test_idle_user_proceeds_immediately(self) -> None:
        clock = FakeClock()
        guard = UserPriorityGuard(idle_provider=lambda: 5000, clock=clock, sleeper=clock.sleep, yield_wait_seconds=1.0)
        guard.ensure_user_idle()
        self.assertEqual(clock.now, 100.0)

    def test_active_user_yields_with_error(self) -> None:
        clock = FakeClock()
        guard = UserPriorityGuard(idle_provider=lambda: 200, clock=clock, sleeper=clock.sleep, yield_wait_seconds=0.5)
        with self.assertRaises(UserActiveError) as ctx:
            guard.ensure_user_idle()
        self.assertEqual(ctx.exception.idle_ms, 200)

    def test_skydyve_own_input_does_not_self_block(self) -> None:
        clock = FakeClock(100.0)
        # Idle is 500ms ago (99.5s), but Skydyve just injected input at 99.8s
        guard = UserPriorityGuard(idle_provider=lambda: 500, clock=clock, sleeper=clock.sleep, yield_wait_seconds=0.0)
        clock.now = 99.8
        guard.mark_skydyve_input()
        clock.now = 100.0
        guard.ensure_user_idle()  # must NOT raise

    def test_user_pausing_allows_action_to_proceed(self) -> None:
        clock = FakeClock()
        readings = iter([100, 150, 2500])
        guard = UserPriorityGuard(
            idle_provider=lambda: next(readings, 2500),
            clock=clock,
            sleeper=clock.sleep,
            yield_wait_seconds=2.0,
        )
        guard.ensure_user_idle()
        self.assertGreater(clock.now, 100.0)

    def test_force_bypasses_guard(self) -> None:
        clock = FakeClock()
        guard = UserPriorityGuard(idle_provider=lambda: 50, clock=clock, sleeper=clock.sleep, yield_wait_seconds=0.0)
        guard.ensure_user_idle(force=True)

    def test_dispatch_returns_yielded_to_user(self) -> None:
        clock = FakeClock()
        guard = UserPriorityGuard(idle_provider=lambda: 100, clock=clock, sleeper=clock.sleep, yield_wait_seconds=0.0)
        backend = FakeBackend()
        with tempfile.TemporaryDirectory() as tmp:
            mem = SessionMemory(Path(tmp) / "h.jsonl", Path(tmp) / "s.json")
            engine = SkydyveEngine(backend, user_guard=guard, memory=mem)

            res = engine.dispatch("click", {"x": 100, "y": 200})
            self.assertFalse(res["ok"])
            self.assertTrue(res["yieldedToUser"])
            self.assertEqual(res["userIdleMs"], 100)
            self.assertEqual(backend.calls, [])

            # Force overrides when explicitly permitted
            res_forced = engine.dispatch("click", {"x": 100, "y": 200, "force": True})
            self.assertTrue(res_forced["ok"])

    def test_atspi_direct_click_is_non_invasive(self) -> None:
        clock = FakeClock()
        guard = UserPriorityGuard(idle_provider=lambda: 50, clock=clock, sleeper=clock.sleep, yield_wait_seconds=0.0)
        backend = FakeBackend()
        with tempfile.TemporaryDirectory() as tmp:
            mem = SessionMemory(Path(tmp) / "h.jsonl", Path(tmp) / "s.json")
            engine = SkydyveEngine(backend, user_guard=guard, memory=mem)
            engine.snapshots.refs["w1"] = {
                "e1": RefEntry(
                    ref="e1",
                    kind="atspi",
                    window_id="w1",
                    role="push button",
                    name="Save",
                    accessible=FakeAccessible(),
                )
            }
            engine.snapshots.last_window_id = "w1"
            res = engine.dispatch("click", {"ref": "e1"})
            self.assertTrue(res["ok"])
            self.assertEqual(res["method"], "atspi-action")
            self.assertEqual(backend.calls, [])

    def test_paste_preserves_user_clipboard(self) -> None:
        clock = FakeClock()
        guard = UserPriorityGuard(idle_provider=lambda: 9000, clock=clock, sleeper=clock.sleep, yield_wait_seconds=0.0)
        backend = FakeBackend()
        backend.clipboard = "my-secret-copy"
        with tempfile.TemporaryDirectory() as tmp:
            mem = SessionMemory(Path(tmp) / "h.jsonl", Path(tmp) / "s.json")
            engine = SkydyveEngine(backend, user_guard=guard, memory=mem)
            res = engine.dispatch("type", {"text": "hello pasted", "paste": True})
            self.assertTrue(res["ok"])
            self.assertEqual(res["method"], "paste")
            self.assertEqual(backend.clipboard, "my-secret-copy")
            self.assertIn(("key", "Control+v"), backend.calls)


if __name__ == "__main__":
    unittest.main()
