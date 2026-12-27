"""Unit tests for z-order placement policy, meter, effects, refusals, and launch env."""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from skydyve.a11y.tree import WindowInfo
from skydyve.context.engine import ContextEngine
from skydyve.context.effects import EffectRecorder
from skydyve.context.world import WorldModel
from skydyve.memory import SessionMemory
from skydyve.placement import (
    PlacementPolicy,
    ZOrderMeter,
    compute_occluded,
    strip_activation_env,
)
from skydyve.tools import SkydyveEngine
from skydyve.user_guard import UserPriorityGuard
from skydyve.window_registry import StableWindowRegistry
from skydyve.wm.base import WmWindow
from test_user_guard import FakeBackend, FakeClock


class _DynamicProvider:
    name = "fake"

    def __init__(self) -> None:
        self.windows: list[WmWindow] = []
        self.focus_calls: list[str] = []
        self.lower_calls: list[str] = []
        self.released: list[str] = []
        self.tokens: list[str] = []

    def available(self) -> bool:
        return True

    def capabilities(self) -> dict[str, bool]:
        return {
            "list": True,
            "stacking": True,
            "lower": True,
            "focus": True,
            "focus_no_raise": True,
            "restore_focus": True,
            "events": True,
            "arm_launch": True,
            "keep_below": True,
        }

    def list_windows(self) -> list[WmWindow]:
        return list(self.windows)

    def status(self) -> dict[str, Any]:
        return {"provider": self.name, "available": True, "connected": True, "stackKnown": True}

    def focus(self, wm_id: str) -> bool:
        self.focus_calls.append(str(wm_id))
        for w in self.windows:
            w.focused = w.wm_id == wm_id
        return True

    def lower(self, wm_id: str) -> bool:
        self.lower_calls.append(str(wm_id))
        # Move target to the bottom (highest stack index), preserving relative order.
        target = [w for w in self.windows if w.wm_id == wm_id]
        rest = [w for w in self.windows if w.wm_id != wm_id]
        self.windows = rest + target
        for idx, w in enumerate(self.windows):
            w.stack_index = idx
        return True

    def arm_background_launch(self, pid: int, ttl_ms: int = 3000, restore_focus_id: str | None = None) -> str:
        tok = f"arm-{pid}"
        self.tokens.append(tok)
        return tok

    def watch_below(self, wm_ids: list[str], ttl_ms: int = 0) -> str:
        tok = f"watch-{len(self.tokens)}"
        self.tokens.append(tok)
        return tok

    def release_below(self, token: str) -> bool:
        self.released.append(token)
        return True


def _win(wid: str, wm_id: str, *, focused: bool, stack: int, rect=(0, 0, 800, 600), minimized=False) -> WindowInfo:
    return WindowInfo(
        id=wid,
        app="app",
        title=wid,
        pid=100,
        role="frame",
        active=focused,
        extents=rect,
        stack_index=stack,
        occluded=False,
        focused=focused,
        minimized=minimized,
        wm_id=wm_id,
        wm_provider="fake",
        stack_known=True,
    )


class _FakeProc:
    def __init__(self, pid: int = 4242) -> None:
        self.pid = pid
        self.returncode = 0

    def wait(self) -> int:
        return 0


class TestPlacementPolicy(unittest.TestCase):
    def test_env_stripping(self) -> None:
        env = {"PATH": "/usr/bin", "XDG_ACTIVATION_TOKEN": "tok", "DESKTOP_STARTUP_ID": "start", "HOME": "/home/u"}
        out = strip_activation_env(env)
        self.assertNotIn("XDG_ACTIVATION_TOKEN", out)
        self.assertNotIn("DESKTOP_STARTUP_ID", out)
        self.assertEqual(out["PATH"], "/usr/bin")
        self.assertIn("XDG_ACTIVATION_TOKEN", env)  # input dict not mutated

    def test_defaults_and_gate(self) -> None:
        policy = PlacementPolicy({})
        self.assertTrue(policy.background)
        self.assertEqual(policy.background_placement, "below")
        self.assertEqual(policy.z_order_settle_ms, 200)
        refusal = policy.gate_raise("focus", {})
        self.assertIsNotNone(refusal)
        self.assertEqual(refusal["refused"], "zOrderPolicy=background")
        self.assertTrue(refusal["needsForeground"])
        self.assertIsNone(policy.gate_raise("focus", {"raise": True}))
        self.assertIsNone(policy.gate_raise("focus", {"foreground": True}))

        fg = PlacementPolicy({"zOrderPolicy": "foreground"})
        self.assertFalse(fg.background)
        self.assertIsNone(fg.gate_raise("focus", {}))
        self.assertEqual(fg.resolve_launch_placement({}), "foreground")

    def test_launch_placement_resolution(self) -> None:
        policy = PlacementPolicy({"zOrderPolicy": "background", "backgroundPlacement": "hidden"})
        self.assertEqual(policy.resolve_launch_placement({}), "hidden")
        self.assertEqual(policy.resolve_launch_placement({"background": True}), "hidden")
        self.assertEqual(policy.resolve_launch_placement({"workspace": True}), "hidden")
        self.assertEqual(policy.resolve_launch_placement({"placement": "below"}), "below")
        self.assertEqual(policy.resolve_launch_placement({"placement": "foreground"}), "foreground")
        self.assertEqual(policy.resolve_launch_placement({"placement": "bogus"}), "hidden")
        default = PlacementPolicy({})
        self.assertEqual(default.resolve_launch_placement({"background": True}), "below")
        self.assertEqual(default.resolve_launch_placement({}), "below")
        self.assertEqual(default.resolve_launch_placement({"workspace": True}), "hidden")

    def test_settle_clamped(self) -> None:
        self.assertEqual(PlacementPolicy({"zOrderSettleMs": 9999}).z_order_settle_ms, 250)
        self.assertEqual(PlacementPolicy({"zOrderSettleMs": -5}).z_order_settle_ms, 0)


class TestZOrderMeterAndOcclusion(unittest.TestCase):
    def test_snapshot_and_diff_detects_raise(self) -> None:
        prov = _DynamicProvider()
        prov.windows = [
            WmWindow(wm_id="a", pid=1, title="A", stack_index=0, focused=True, rect=(0, 0, 800, 600)),
            WmWindow(wm_id="b", title="B", stack_index=1, rect=(0, 0, 800, 600)),
            WmWindow(wm_id="t", pid=3, title="T", stack_index=2, rect=(0, 0, 800, 600)),
        ]
        meter = ZOrderMeter()
        before = meter.snapshot(prov, "t")
        self.assertTrue(before["stackKnown"])
        self.assertEqual(before["stack"], ["a", "b", "t"])
        self.assertEqual(before["targetIndex"], 2)
        self.assertEqual(before["focused"], "a")

        prov.windows[0].stack_index = 1
        prov.windows[1].stack_index = 2
        prov.windows[2].stack_index = 0
        after = meter.snapshot(prov, "t")
        diff = meter.diff(before, after, "t")
        self.assertTrue(diff["raised"])
        self.assertFalse(diff["focusChanged"])
        self.assertEqual(diff["targetStackIndex"], 0)
        self.assertFalse(diff["focusedByUser"])
        self.assertEqual(diff["focusWindow"], "a")

        # Focus change is reported
        prov.windows[0].focused = True
        prov.windows[2].focused = False
        mid = meter.snapshot(prov, "t")
        prov.windows[0].focused = False
        prov.windows[2].focused = True
        focused_after = meter.snapshot(prov, "t")
        diff2 = meter.diff(mid, focused_after, "t")
        self.assertTrue(diff2["focusChanged"])
        self.assertTrue(diff2["focusedByUser"])

        # Explicit override
        diff_override = meter.diff(before, after, "t", raised_override=True)
        self.assertTrue(diff_override["raised"])

    def test_diff_flags_window_above_target_moving_below(self) -> None:
        meter = ZOrderMeter()
        before = {"stackKnown": True, "stack": ["a", "b", "t"], "targetIndex": 2, "focused": "a"}
        # target stays index 2, but "a" now below target -> target effectively raised
        after = {"stackKnown": True, "stack": ["b", "t", "a"], "targetIndex": 1, "focused": "a"}
        diff = meter.diff(before, after, "t")
        self.assertTrue(diff["raised"])

    def test_compute_occluded(self) -> None:
        low = WmWindow(wm_id="low", stack_index=1, rect=(0, 0, 800, 600))
        top_over = WmWindow(wm_id="top", stack_index=0, rect=(0, 0, 800, 600))
        top_side = WmWindow(wm_id="side", stack_index=0, rect=(900, 0, 200, 200))
        self.assertTrue(compute_occluded([top_over, low], "low"))
        self.assertFalse(compute_occluded([top_side, low], "low"))
        low.minimized = True
        self.assertFalse(compute_occluded([top_over, low], "low"))
        low.minimized = False
        top_over.minimized = True
        self.assertFalse(compute_occluded([top_over, low], "low"))
        self.assertFalse(compute_occluded([top_over], "missing"))
        self.assertFalse(compute_occluded([top_over], None))


class TestEffectRecorder(unittest.TestCase):
    def test_policy_violation_and_allowed_raises(self) -> None:
        world = WorldModel()
        prov = _DynamicProvider()
        prov.windows = [
            WmWindow(wm_id="user", title="User", stack_index=0, focused=True),
            WmWindow(wm_id="target", title="Target", stack_index=1),
        ]
        rec = EffectRecorder(world, settle_ms=0)

        begin = rec.begin(prov, "target")
        world.publish("browser", "browser.dialog", {"summary": "js dialog alert"})
        # Unexpected raise: target jumps above the user's focused window
        prov.windows[0].stack_index = 1
        prov.windows[1].stack_index = 0
        eff = rec.finish(begin, prov, "target", {"ok": True, "method": "pointer"})
        self.assertTrue(eff["zOrder"]["raised"])
        self.assertTrue(eff.get("policyViolation"))
        self.assertIn("window raised", eff["summary"])
        self.assertTrue(any(e["type"] == "browser.dialog" for e in eff["events"]))
        self.assertEqual(eff["zOrder"]["targetId"], "target")

        # Allowed explicit raise methods are not policy violations
        for res in (
            {"ok": True, "method": "raise"},
            {"ok": True, "method": "focus"},
            {"ok": True, "method": "window-action"},
            {"ok": True, "method": "pointer", "explicitRaise": True},
            {"ok": True, "allowedRaise": True},
        ):
            prov.windows[0].stack_index = 1
            prov.windows[1].stack_index = 0
            begin2 = rec.begin(prov, "target")
            prov.windows[0].stack_index = 1
            prov.windows[1].stack_index = 0
            begin2["before"]["stack"] = ["user", "target"]
            begin2["before"]["targetIndex"] = 1
            eff2 = rec.finish(begin2, prov, "target", res)
            self.assertTrue(eff2["zOrder"]["raised"], res)
            self.assertNotIn("policyViolation", eff2, res)

    def test_settle_sleep_called(self) -> None:
        sleeps: list[float] = []
        world = WorldModel()
        prov = _DynamicProvider()
        prov.windows = [WmWindow(wm_id="target", stack_index=0, focused=True)]
        rec = EffectRecorder(world, settle_ms=120, sleep=lambda s: sleeps.append(s))
        begin = rec.begin(prov, "target")
        eff = rec.finish(begin, prov, "target", {"ok": True})
        self.assertEqual(sleeps, [0.12])
        self.assertFalse(eff["zOrder"]["raised"])


class TestEnginePlacement(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        self.mem = SessionMemory(tmp / "history.jsonl", tmp / "session.json")
        self.registry = StableWindowRegistry(tmp / "registry.json")
        self.settings = {
            "zOrderPolicy": "background",
            "backgroundPlacement": "below",
            "zOrderSettleMs": 0,
            "contextMaxEvents": 100,
            "contextReconcileMs": 1000,
            "contextProcsIntervalMs": 500,
        }
        self.provider = _DynamicProvider()
        self.engine = SkydyveEngine(
            FakeBackend(),
            user_guard=UserPriorityGuard(
                idle_provider=lambda: 9000,
                clock=FakeClock(),
                sleeper=lambda _s: None,
                yield_wait_seconds=0.0,
            ),
            memory=self.mem,
            wm_provider=self.provider,
            registry=self.registry,
            context=ContextEngine(wm_provider=self.provider, start_sources=False, settings=self.settings),
            settings=self.settings,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_launch_below_strips_activation_env_and_verifies_placement(self) -> None:
        user_win = WmWindow(wm_id="0x1", pid=10, app="code", title="Editor", stack_index=0, focused=True, rect=(0, 0, 1000, 700))
        self.provider.windows = [user_win]
        launched_env: dict[str, str] = {}

        def fake_popen(cmd, env=None, **kwargs):
            launched_env.update(env or {})
            # New window appears on top (but does not steal focus)
            self.provider.windows.insert(
                0,
                WmWindow(wm_id="0x2", pid=4242, app="gedit", title="Notes", stack_index=0, focused=False, rect=(100, 100, 700, 500)),
            )
            return _FakeProc(4242)

        new_win = _win("w1", "0x2", focused=False, stack=0)
        with patch.dict(
            "os.environ",
            {"XDG_ACTIVATION_TOKEN": "secret-token", "DESKTOP_STARTUP_ID": "startup-id"},
            clear=False,
        ), patch("skydyve.tools.subprocess.Popen", side_effect=fake_popen), patch.object(
            self.engine, "_detect_new_window", return_value=new_win
        ), patch("skydyve.tools.list_windows_and_app_count", return_value=([], 0)), patch(
            "skydyve.tools.prepare_launch_spec",
            return_value={
                "cmd": ["/usr/bin/gedit"],
                "env": {
                    "PATH": "/usr/bin",
                    "XDG_ACTIVATION_TOKEN": "secret-token",
                    "DESKTOP_STARTUP_ID": "startup-id",
                    "GTK_MODULES": "gail",
                },
                "kind": "command",
                "a11yFlagAdded": False,
            },
        ), patch("skydyve.tools.shutil.which", return_value="/usr/bin/gedit"):
            res = self.engine.dispatch("launch", {"target": "gedit", "waitSeconds": 1.0})

        self.assertTrue(res["launched"])
        self.assertEqual(res["placementMode"], "below")
        self.assertTrue(res["backgroundSafe"])
        self.assertEqual(res["method"], "launch-background")
        self.assertNotIn("XDG_ACTIVATION_TOKEN", launched_env)
        self.assertNotIn("DESKTOP_STARTUP_ID", launched_env)
        self.assertEqual(launched_env["GTK_MODULES"], "gail")
        self.assertIn("arm-4242", self.provider.tokens)
        self.assertTrue(self.provider.lower_calls)  # had to lower the new window below user
        placement = res["placement"]
        self.assertTrue(placement["verified"])
        self.assertFalse(placement["degraded"])
        self.assertTrue(placement["focusPreserved"])
        self.assertEqual(placement["mode"], "below")
        self.assertEqual(placement["stackIndex"], 1)
        # Target auto-bound on launch and focus stayed with the user's window
        self.assertEqual(self.mem.get_target()["id"], "w1")
        self.assertEqual(self.mem.get_target()["wmId"], "0x2")
        focused_wins = [w for w in self.provider.windows if w.focused]
        self.assertEqual([w.wm_id for w in focused_wins], ["0x1"])
        self.assertNotIn("policyViolation", res)
        # Background launch did not focus/raise via provider
        self.assertEqual(self.provider.focus_calls, [])

    def test_launch_reports_degraded_when_focus_unobservable_but_below_state_known(self) -> None:
        # GNOME Wayland without the native bridge: EWMH sees _NET_WM_STATE_BELOW but no focused window.
        self.provider.windows = [WmWindow(wm_id="0x1", pid=10, app="code", title="Editor", stack_index=0, focused=False)]
        new_win = _win("w1", "0x2", focused=False, stack=0)
        new_win.wm_provider = "fake"

        def fake_popen(cmd, env=None, **kwargs):
            self.provider.windows = [
                WmWindow(wm_id="0x2", pid=4242, app="gedit", title="Notes", stack_index=0, focused=False, below=True),
                WmWindow(wm_id="0x1", pid=10, app="code", title="Editor", stack_index=1, focused=False),
            ]
            return _FakeProc(4242)

        with patch("skydyve.tools.subprocess.Popen", side_effect=fake_popen), patch.object(
            self.engine, "_detect_new_window", return_value=new_win
        ), patch("skydyve.tools.list_windows_and_app_count", return_value=([], 0)), patch(
            "skydyve.tools.prepare_launch_spec",
            return_value={"cmd": ["/usr/bin/gedit"], "env": {"PATH": "/usr/bin"}, "kind": "command", "a11yFlagAdded": False},
        ), patch("skydyve.tools.shutil.which", return_value="/usr/bin/gedit"):
            res = self.engine.dispatch("launch", {"target": "gedit", "waitSeconds": 0.2})
        placement = res["placement"]
        self.assertFalse(placement["verified"])
        self.assertTrue(placement["degraded"])
        self.assertTrue(placement["focusPreserved"])
        self.assertEqual(placement.get("evidence"), {"belowState": True})
        self.assertIn("_NET_WM_STATE_BELOW", placement.get("warning", ""))
        self.assertFalse(res["zOrder"]["raised"])

    def test_launch_degraded_when_stack_unknown(self) -> None:
        class _NoStackProvider(_DynamicProvider):
            def capabilities(self) -> dict[str, bool]:
                caps = super().capabilities()
                caps["stacking"] = False
                caps["lower"] = False
                return caps

        self.provider = _NoStackProvider()
        self.provider.windows = [WmWindow(wm_id="0x1", pid=10, title="Editor", stack_index=None, focused=True)]
        self.engine.wm = self.provider
        self.engine.focus_lease.provider = self.provider
        new_win = _win("w1", "0x2", focused=False, stack=0)
        new_win.stack_known = False
        with patch("skydyve.tools.subprocess.Popen", return_value=_FakeProc(4242)), patch.object(
            self.engine, "_detect_new_window", return_value=new_win
        ), patch("skydyve.tools.list_windows_and_app_count", return_value=([], 0)), patch(
            "skydyve.tools.prepare_launch_spec",
            return_value={"cmd": ["/usr/bin/gedit"], "env": {"PATH": "/usr/bin"}, "kind": "command", "a11yFlagAdded": False},
        ), patch("skydyve.tools.shutil.which", return_value="/usr/bin/gedit"):
            res = self.engine.dispatch("launch", {"target": "gedit", "waitSeconds": 0.2})
        self.assertTrue(res["launched"])
        self.assertFalse(res["placement"]["verified"])
        self.assertTrue(res["placement"]["degraded"])
        self.assertIn("warning", res["placement"])
        self.assertEqual(self.provider.focus_calls, [])

    def test_windows_focus_refused_without_raise_and_allowed_with_flag(self) -> None:
        self.provider.windows = [
            WmWindow(wm_id="0x1", pid=10, app="code", title="Editor", stack_index=0, focused=True),
            WmWindow(wm_id="0x2", pid=20, app="gedit", title="Notes", stack_index=1, focused=False),
        ]
        wins = [
            _win("w1", "0x1", focused=True, stack=0),
            _win("w2", "0x2", focused=False, stack=1),
        ]
        with patch("skydyve.tools.list_windows_and_app_count", return_value=(wins, 1)):
            refused = self.engine.dispatch("windows", {"action": "focus", "window": "w2"})
            self.assertFalse(refused["ok"])
            self.assertEqual(refused["refused"], "zOrderPolicy=background")
            self.assertTrue(refused["needsForeground"])
            self.assertEqual(refused["window"]["id"], "w2")
            self.assertEqual(self.provider.focus_calls, [])

            allowed = self.engine.dispatch("windows", {"action": "focus", "window": "w2", "raise": True})
            self.assertTrue(allowed["ok"])
            self.assertTrue(allowed["explicitRaise"])
            self.assertEqual(self.provider.focus_calls, ["0x2"])
            self.assertNotIn("policyViolation", allowed)
            self.assertTrue(allowed["zOrder"]["raised"])

    def test_explicit_raise_releases_keep_below_watch(self) -> None:
        self.provider.windows = [
            WmWindow(wm_id="0x1", pid=10, app="code", title="Editor", stack_index=0, focused=True),
            WmWindow(wm_id="0x2", pid=20, app="gedit", title="Notes", stack_index=1, focused=False),
        ]
        token = self.provider.watch_below(["0x2"], ttl_ms=60000)
        self.assertIsNotNone(token)
        self.engine._watch_tokens.append(token)
        self.engine._watch_targets[token] = "0x2"
        wins = [
            _win("w1", "0x1", focused=True, stack=0),
            _win("w2", "0x2", focused=False, stack=1),
        ]
        with patch("skydyve.tools.list_windows_and_app_count", return_value=(wins, 2)):
            refused = self.engine.dispatch("windows", {"action": "focus", "window": "w2"})
            self.assertFalse(refused["ok"])
            self.assertIn(token, self.engine._watch_tokens)
            allowed = self.engine.dispatch("windows", {"action": "focus", "window": "w2", "raise": True})
            self.assertTrue(allowed["ok"])
            self.assertEqual(self.provider.released, [token])
            self.assertNotIn(token, self.engine._watch_tokens)
            self.assertNotIn(token, self.engine._watch_targets)

    def test_dispatch_effect_recorder_flags_unexpected_raise(self) -> None:
        self.provider.windows = [
            WmWindow(wm_id="0x1", pid=10, title="Editor", stack_index=0, focused=True),
            WmWindow(wm_id="0x2", pid=20, title="Notes", stack_index=1),
        ]
        self.mem.set_target({"id": "w1", "wmId": "0x2", "app": "gedit", "title": "Notes"})

        def raising_handler(args: dict[str, Any]) -> dict[str, Any]:
            self.provider.windows[0].stack_index = 1
            self.provider.windows[1].stack_index = 0
            return {"ok": True, "method": "background-click"}

        self.engine._tool_windows = raising_handler  # type: ignore[method-assign]
        res = self.engine.dispatch("windows", {"action": "focus"})
        self.assertTrue(res["ok"])
        self.assertTrue(res.get("policyViolation"))
        self.assertTrue(res["effect"]["zOrder"]["raised"])
        self.assertIn("zOrder", res)

        # Reset and verify allowed explicit method does not mark violation
        self.provider.windows[0].stack_index = 0
        self.provider.windows[1].stack_index = 1

        def explicit_handler(args: dict[str, Any]) -> dict[str, Any]:
            self.provider.windows[0].stack_index = 1
            self.provider.windows[1].stack_index = 0
            return {"ok": True, "method": "focus", "explicitRaise": True}

        self.engine._tool_windows = explicit_handler  # type: ignore[method-assign]
        res2 = self.engine.dispatch("windows", {"action": "focus"})
        self.assertNotIn("policyViolation", res2)
        self.assertTrue(res2["effect"]["zOrder"]["raised"])


if __name__ == "__main__":
    unittest.main()
