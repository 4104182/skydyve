"""Unit tests for focus-free background input, idle-resume, capabilities, and refocus."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from skydyve.__main__ import _CLI_META, _build_parser
from skydyve.a11y.snapshot import RefEntry
from skydyve.a11y.tree import WindowInfo
from skydyve.browser_cdp import BrowserManager
from skydyve.config import DEFAULT_SETTINGS
from skydyve.context.engine import ContextEngine
from skydyve.memory import SessionMemory
from skydyve.placement import PlacementPolicy
from skydyve.tools import SkydyveEngine, TOOL_SCHEMAS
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


class _ActionNode:
    def __init__(self, name: str = "Save", role: str = "push button") -> None:
        self.name = name
        self.role = role
        self.actions = ["click"]
        self.performed: list[str] = []
        self.focus_grabbed = False

    def to_node_info(self) -> dict[str, Any]:
        return {"role": self.role, "name": self.name, "actions": list(self.actions), "states": {"showing", "visible"}}

    def perform_action(self, preferred):
        self.performed.append(preferred[0] if preferred else "click")
        return True, "click"

    def grab_focus(self) -> bool:
        self.focus_grabbed = True
        return True


class _EditableNode:
    def __init__(self, text: str = "", *, ignore_writes: bool = False) -> None:
        self.text = text
        self.role = "entry"
        self.ignore_writes = ignore_writes
        self.focus_grabbed = False

    def to_node_info(self) -> dict[str, Any]:
        return {"role": self.role, "text": self.text, "editable": True, "states": {"showing", "visible"}}

    def set_text(self, text: str) -> bool:
        if not self.ignore_writes:
            self.text = text
        return True

    def grab_focus(self) -> bool:
        self.focus_grabbed = True
        return True



class _GIActionIface:
    """Mimics GI Atspi.Action on Atspi.Accessible: get_name() takes no index."""

    def get_name(self) -> str:
        return "not-an-action"

    def get_action_name(self, index: int) -> str:
        return "click" if index == 0 else ""

    def get_n_actions(self) -> int:
        return 1

    def do_action(self, index: int) -> bool:
        return index == 0


class _GIActionNode:
    def __init__(self) -> None:
        self.performed: list[int] = []

    def get_role_name(self) -> str:
        return "push button"

    def get_action_iface(self) -> _GIActionIface:
        return _GIActionIface()

    def get_child_count(self) -> int:
        return 0


class _ContainerNode:
    def __init__(self, children: list[Any]) -> None:
        self.children = children
        self.role = "frame"

    def to_node_info(self) -> dict[str, Any]:
        return {"role": self.role, "name": "App", "states": {"showing", "visible"}}

    def get_child_count(self) -> int:
        return len(self.children)

    def get_child_at_index(self, i: int) -> Any:
        return self.children[i]


def _win(
    wid: str,
    app: str,
    title: str,
    *,
    pid: int = 10,
    focused: bool = False,
    stack_index: int | None = 0,
    occluded: bool = False,
    wm_id: str | None = None,
    wm_provider: str = "fake",
    extents: tuple[int, int, int, int] = (100, 200, 800, 600),
    accessible: Any = None,
    hidden_workspace: bool = False,
    minimized: bool = False,
) -> WindowInfo:
    return WindowInfo(
        id=wid,
        app=app,
        title=title,
        pid=pid,
        role="frame",
        active=focused,
        extents=extents,
        stack_index=stack_index,
        occluded=occluded,
        focused=focused,
        minimized=minimized,
        wm_id=wm_id or f"0x{abs(hash(wid)) % 0xFFFF:x}",
        wm_provider=wm_provider,
        stack_known=stack_index is not None,
        accessible=accessible,
        hidden_workspace=hidden_workspace,
    )


class _FakeWS:
    def __init__(self, url: str, responses: dict[str, Any] | None = None) -> None:
        self.url = url
        self.commands: list[tuple[str, dict[str, Any]]] = []
        self.responses = responses or {}

    def send_command(self, method: str, params: dict[str, Any] | None = None, timeout: float | None = None) -> dict[str, Any]:
        self.commands.append((method, dict(params or {})))
        handler = self.responses.get(method)
        if callable(handler):
            return handler(params or {})
        if method in self.responses:
            return self.responses[method]
        return {}


class TestBackgroundInput(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        self.mem = SessionMemory(tmp / "history.jsonl", tmp / "session.json")
        self.settings = {
            "zOrderPolicy": "background",
            "backgroundPlacement": "below",
            "zOrderSettleMs": 0,
            "contextMaxEvents": 100,
            "contextReconcileMs": 1000,
            "contextProcsIntervalMs": 500,
        }
        self.clock = FakeClock()
        self.guard = UserPriorityGuard(
            idle_provider=lambda: 90000,
            clock=self.clock,
            sleeper=self.clock.sleep,
            yield_wait_seconds=0.0,
        )
        self.backend = FakeBackend()
        self.windows: list[WindowInfo] = []
        self.engine = self._engine()

    def _engine(self, *, browser: Any = None, settings: dict[str, Any] | None = None) -> SkydyveEngine:
        tmp = Path(self._tmp.name)
        return SkydyveEngine(
            self.backend,
            user_guard=self.guard,
            memory=self.mem,
            browser=browser,
            wm_provider=_UnavailableProvider(),
            registry=StableWindowRegistry(tmp / "reg.json"),
            context=ContextEngine(wm_provider=None, start_sources=False, settings=settings or self.settings),
            settings=settings or self.settings,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _dispatch(self, tool: str, args: dict[str, Any] | None = None, **kw: Any) -> dict[str, Any]:
        with patch("skydyve.tools.list_windows_and_app_count", return_value=(list(self.windows), 1)):
            return self.engine.dispatch(tool, args or {}, **kw)

    def _bind_ref(self, ref: str, *, wid: str, node: Any, role: str = "push button") -> None:
        self.engine.snapshots.refs[wid] = {
            ref: RefEntry(
                ref=ref,
                kind="atspi",
                window_id=wid,
                role=role,
                name="Target",
                accessible=node,
                window_active=False,
            )
        }
        self.engine.snapshots.last_window_id = wid

    # ------------------------------------------------------------ AT-SPI route
    def test_atspi_click_and_invoke_are_background_safe(self) -> None:
        self.windows = [_win("w1", "gedit", "Editor"), _win("w2", "code", "IDE", focused=True, stack_index=1)]
        node = _ActionNode()
        self._bind_ref("e1", wid="w1", node=node)
        res = self._dispatch("window_input", {"action": "click", "ref": "e1", "window": "w1"})
        self.assertTrue(res["ok"], res)
        for key in ("method", "backgroundSafe", "focusPreserved", "targetFocusedByUser", "verified", "window"):
            self.assertIn(key, res)
        self.assertEqual(res["method"], "atspi-action")
        self.assertTrue(res["backgroundSafe"])
        self.assertTrue(res["focusPreserved"])
        self.assertFalse(res["targetFocusedByUser"])
        self.assertTrue(res["verified"])
        self.assertEqual(res["window"]["id"], "w1")
        self.assertFalse(node.focus_grabbed)
        self.assertEqual(node.performed, ["click"])
        self.assertEqual(self.backend.calls, [])
        # Snapshot-time window_active=True must never override live focus state.
        self.mem.record("snapshot", {"window": "w1"}, {"ok": True})
        self.assertFalse(res["targetFocusedByUser"])

        inv = self._dispatch("window_input", {"action": "invoke", "ref": "e1", "window": "w1"})
        self.assertTrue(inv["ok"], inv)
        self.assertEqual(inv["method"], "atspi-action")

    def test_atspi_fill_type_readback(self) -> None:
        self.windows = [_win("w1", "gedit", "Editor")]
        node = _EditableNode("old")
        self._bind_ref("e1", wid="w1", node=node, role="entry")
        res = self._dispatch("window_input", {"action": "fill", "ref": "e1", "window": "w1", "text": "hello"})
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["method"], "atspi-editable-text")
        self.assertTrue(res["verified"])
        self.assertEqual(node.text, "hello")
        self.assertFalse(node.focus_grabbed)
        self.assertEqual(self.backend.calls, [])

        res2 = self._dispatch("window_input", {"action": "type", "ref": "e1", "window": "w1", "text": " world"})
        self.assertTrue(res2["ok"], res2)
        self.assertEqual(node.text, "hello world")
        self.assertTrue(res2["verified"])

    def test_atspi_readback_mismatch_reports_unverified(self) -> None:
        self.windows = [_win("w1", "gedit", "Editor")]
        node = _EditableNode("old", ignore_writes=True)
        self._bind_ref("e1", wid="w1", node=node, role="entry")
        res = self._dispatch("window_input", {"action": "fill", "ref": "e1", "window": "w1", "text": "hello"})
        self.assertTrue(res["ok"], res)
        self.assertFalse(res["verified"])
        self.assertEqual(res["note"], "readback-mismatch")
        self.assertFalse(node.focus_grabbed)
        self.assertEqual(self.backend.calls, [])

    def test_atspi_scroll_into_view(self) -> None:
        self.windows = [_win("w1", "gedit", "Editor")]

        class _ScrollNode(_ActionNode):
            def __init__(self) -> None:
                super().__init__(role="list item")
                self.scrolled = False

            def scroll_into_view(self) -> bool:
                self.scrolled = True
                return True

        node = _ScrollNode()
        self._bind_ref("e1", wid="w1", node=node, role="list item")
        res = self._dispatch("window_input", {"action": "scroll", "ref": "e1", "window": "w1", "dx": 0, "dy": 0})
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["method"], "atspi-scroll-to")
        self.assertTrue(node.scrolled)
        self.assertFalse(node.focus_grabbed)

    def test_atspi_action_names_support_gi_action_interface(self) -> None:
        from skydyve.a11y.tree import node_action_names, node_supports_actions, perform_node_action, probe_atspi_capabilities

        node = _GIActionNode()
        self.assertEqual(node_action_names(node), ["click"])
        self.assertTrue(node_supports_actions(node))
        self.assertEqual(probe_atspi_capabilities(node), {"actions": True, "editable": False})
        ok, name = perform_node_action(node)
        self.assertTrue(ok)
        self.assertEqual(name, "click")

        # window_input routes the live-style action interface through AT-SPI without focus.
        self.windows = [_win("w1", "gedit", "Editor")]
        class _BoundGINode(_GIActionNode):
            def to_node_info(self) -> dict[str, Any]:
                return {"role": "push button", "name": "Save", "actions": ["click"], "states": {"showing"}}

            def __init__(self) -> None:
                super().__init__()
                self.focus_grabbed = False

            def grab_focus(self) -> bool:
                self.focus_grabbed = True
                return True

        bound = _BoundGINode()
        self._bind_ref("e1", wid="w1", node=bound)
        res = self._dispatch("window_input", {"action": "click", "ref": "e1", "window": "w1"})
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["method"], "atspi-action")
        self.assertFalse(bound.focus_grabbed)
        self.assertEqual(self.backend.calls, [])

    # ------------------------------------------------------------ needsForeground
    def test_needs_foreground_contract_and_no_focus_steal(self) -> None:
        self.windows = [_win("w1", "gedit", "Editor"), _win("w2", "code", "IDE", focused=True, stack_index=1)]
        self.assertTrue(self._dispatch("windows", {"action": "target", "window": "w1"})["ok"])
        res = self._dispatch("window_input", {"action": "click", "x": 20, "y": 30})
        self.assertFalse(res["ok"])
        self.assertTrue(res["needsForeground"])
        self.assertIn("reason", res)
        caps = res["capabilities"]
        for key in ("atspiActions", "editableText", "cdp", "xsend"):
            self.assertIn(key, caps)
        idle = res["idleResume"]
        self.assertTrue(idle["allowed"])
        self.assertEqual(idle["idleRequiredMs"], 10000)
        self.assertEqual(idle["maxWaitMs"], 15000)
        self.assertIn("hint", res)
        self.assertNotIn("yieldedToUser", res)
        self.assertEqual(self.backend.calls, [])

        req = self._dispatch("window_input", {"action": "click", "x": 20, "y": 30, "requireBackground": True})
        self.assertTrue(req["needsForeground"])
        self.assertTrue(req.get("requireBackground"))
        # Explicit raise still refuses when the user is active.
        self.guard._idle_provider = lambda: 200
        with patch("skydyve.tools.window_action", return_value=True) as wa:
            raised = self._dispatch("window_input", {"action": "click", "x": 20, "y": 30, "raise": True})
        self.assertFalse(raised["ok"])
        self.assertTrue(raised.get("yieldedToUser"))
        self.assertEqual(wa.call_count, 0)
        self.assertEqual(self.backend.calls, [])

    def test_visible_unfocused_and_hidden_workspace_echo_flags(self) -> None:
        self.windows = [
            _win("w1", "gedit", "Hidden", hidden_workspace=True),
            _win("w2", "code", "IDE", focused=True, stack_index=1),
        ]
        listing = self._dispatch("windows", {"action": "list"})
        by_id = {w["id"]: w for w in listing["windows"]}
        self.assertFalse(by_id["w1"]["focusedByUser"])
        self.assertTrue(by_id["w1"]["hiddenWorkspace"])
        self.assertTrue(by_id["w2"]["focusedByUser"])
        self.assertFalse(by_id["w2"]["hiddenWorkspace"])
        # Hidden workspace windows route to the isolated workspace backend, never target focus.
        res = self._dispatch("window_input", {"action": "click", "window": "w1", "x": 5, "y": 5})
        self.assertTrue(res["ok"], res)
        self.assertTrue(res.get("workspace"))

    def test_window_input_window_relative_default(self) -> None:
        self.windows = [_win("w1", "gedit", "Editor", focused=True, extents=(100, 200, 800, 600))]
        res = self._dispatch("window_input", {"action": "click", "window": "w1", "x": 10, "y": 20})
        self.assertTrue(res["ok"], res)
        self.assertIn(("move", (110.0, 220.0)), self.backend.calls)
        self.backend.calls.clear()
        res2 = self._dispatch(
            "window_input",
            {"action": "click", "window": "w1", "x": 10, "y": 20, "windowRelative": False},
        )
        self.assertTrue(res2["ok"], res2)
        self.assertIn(("move", (10.0, 20.0)), self.backend.calls)

    def test_explicit_raise_path_and_already_focused_input(self) -> None:
        self.windows = [_win("w1", "gedit", "Editor")]
        with patch("skydyve.tools.window_action", return_value=True) as wa:
            res = self._dispatch("window_input", {"action": "click", "window": "w1", "x": 10, "y": 20, "raise": True})
        self.assertTrue(res["ok"], res)
        self.assertTrue(res.get("explicitRaise"))
        self.assertEqual(wa.call_count, 1)
        self.assertEqual(self.backend.calls[0], ("move", (110.0, 220.0)))

    def test_explicit_raise_failure_reports_capabilities(self) -> None:
        self.windows = [_win("w1", "gedit", "Editor")]
        with patch("skydyve.tools.window_action", return_value=False):
            res = self._dispatch("window_input", {"action": "click", "window": "w1", "x": 1, "y": 2, "raise": True})
        self.assertFalse(res["ok"])
        self.assertTrue(res["needsForeground"])
        self.assertTrue(res.get("focusFailed"))
        self.assertIn("capabilities", res)
        self.assertEqual(self.backend.calls, [])

    # ------------------------------------------------------------ idle resume
    def test_policy_defaults_and_opt_in(self) -> None:
        self.assertTrue(DEFAULT_SETTINGS["resumeForegroundAfterIdle"])
        self.assertEqual(DEFAULT_SETTINGS["resumeForegroundIdleMs"], 10000)
        self.assertEqual(DEFAULT_SETTINGS["resumeForegroundMaxWaitMs"], 15000)
        policy = PlacementPolicy(self.settings)
        self.assertFalse(policy.allows_idle_resume({}))
        self.assertTrue(policy.allows_idle_resume({"resumeWhenIdle": True}))
        info = policy.idle_resume_info(3000, user_active=False)
        self.assertEqual(info["idleRequiredMs"], 10000)
        self.assertEqual(info["waitMs"], 7000)
        disabled = PlacementPolicy({**self.settings, "resumeForegroundAfterIdle": False})
        self.assertFalse(disabled.allows_idle_resume({"resumeWhenIdle": True}))

    def test_idle_resume_success_after_idle_and_focus(self) -> None:
        self.windows = [_win("w1", "gedit", "Editor")]
        self.guard._idle_provider = lambda: int((self.clock.now - 100.0) * 1000)
        with patch("skydyve.tools.window_action", return_value=True) as wa:
            res = self._dispatch(
                "window_input",
                {"action": "click", "window": "w1", "x": 10, "y": 20, "resumeWhenIdle": True},
            )
        self.assertTrue(res["ok"], res)
        self.assertTrue(res.get("idleResume"))
        self.assertEqual(wa.call_count, 1)
        self.assertIn(("move", (110.0, 220.0)), self.backend.calls)
        self.assertGreaterEqual(self.clock.now - 100.0, 10.0)

    def test_idle_resume_aborts_when_user_returns(self) -> None:
        self.windows = [_win("w1", "gedit", "Editor")]
        readings = iter([100, 200, 300, 400, 10, 10, 10, 10])
        self.guard._idle_provider = lambda: next(readings, 10)
        with patch("skydyve.tools.window_action", return_value=True) as wa:
            res = self._dispatch(
                "window_input",
                {"action": "click", "window": "w1", "x": 10, "y": 20, "resumeWhenIdle": True},
            )
        self.assertFalse(res["ok"])
        self.assertTrue(res["needsForeground"])
        self.assertTrue(res.get("yieldedToUser"))
        self.assertTrue(res["idleResume"]["aborted"])
        self.assertEqual(wa.call_count, 0)
        self.assertEqual(self.backend.calls, [])

    def test_idle_resume_disabled_by_policy(self) -> None:
        self.windows = [_win("w1", "gedit", "Editor")]
        self.engine = self._engine(settings={**self.settings, "resumeForegroundAfterIdle": False})
        res = self._dispatch(
            "window_input",
            {"action": "click", "window": "w1", "x": 10, "y": 20, "resumeWhenIdle": True},
        )
        self.assertTrue(res["needsForeground"])
        self.assertFalse(res["idleResume"]["allowed"])
        self.assertEqual(self.clock.now, 100.0)

    def test_wait_until_idle_aborts_on_idle_reset(self) -> None:
        clock = FakeClock()
        seq = iter([100, 200, 300, 50, 50])
        guard = UserPriorityGuard(idle_provider=lambda: next(seq, 50), clock=clock, sleeper=clock.sleep)
        ready, idle, active = guard.wait_until_idle(10000, timeout_seconds=15, poll_seconds=0.1)
        self.assertFalse(ready)
        self.assertEqual(idle, 50)
        self.assertTrue(active)
        self.assertLess(clock.now, 110.0)

    def test_wait_until_idle_times_out(self) -> None:
        clock = FakeClock()
        guard = UserPriorityGuard(idle_provider=lambda: 3000, clock=clock, sleeper=clock.sleep)
        ready, idle, active = guard.wait_until_idle(10000, timeout_seconds=0.5, poll_seconds=0.1)
        self.assertFalse(ready)
        self.assertEqual(idle, 3000)
        self.assertFalse(active)
        self.assertGreaterEqual(clock.now, 100.5)

    # ------------------------------------------------------------ XSendEvent route
    def test_xsend_route_observes_no_focus_invariant(self) -> None:
        self.windows = [
            _win("w1", "xapp", "XApp", wm_provider="x11_ewmh", wm_id="0x1234", extents=(100, 200, 800, 600)),
            _win("w2", "code", "IDE", focused=True, stack_index=1),
        ]
        with patch("skydyve.tools.xsend_button_click", return_value={"ok": True}) as click_fn, patch(
            "skydyve.tools.xsend_key_combo", return_value={"ok": True}
        ) as key_fn, patch("skydyve.tools.xsend_type_text", return_value={"ok": True}) as type_fn, patch(
            "skydyve.tools.xsend_scroll", return_value={"ok": True}
        ) as scroll_fn, patch("skydyve.tools.xsend_motion", return_value={"ok": True}) as motion_fn, patch(
            "skydyve.tools.xsend_drag", return_value={"ok": True}
        ) as drag_fn:
            r_click = self._dispatch("window_input", {"action": "click", "window": "w1", "x": 10, "y": 20})
            self.assertTrue(r_click["ok"], r_click)
            self.assertEqual(r_click["method"], "xsend-event")
            self.assertTrue(r_click["backgroundSafe"])
            self.assertTrue(r_click["focusPreserved"])
            self.assertFalse(r_click["targetFocusedByUser"])
            self.assertEqual((r_click["x"], r_click["y"]), (10, 20))
            click_fn.assert_called_once_with(0x1234, 10, 20, button=1, display_name=None)

            r_type = self._dispatch("window_input", {"action": "type", "window": "w1", "text": "hi"})
            self.assertTrue(r_type["ok"], r_type)
            self.assertTrue(r_type["compatibility"])
            type_fn.assert_called()

            r_press = self._dispatch("window_input", {"action": "press", "window": "w1", "combo": "Control+s"})
            self.assertTrue(r_press["ok"], r_press)
            key_fn.assert_called_with(0x1234, "Control+s", display_name=None)

            r_scroll = self._dispatch("window_input", {"action": "scroll", "window": "w1", "x": 5, "y": 6, "dy": 300})
            self.assertTrue(r_scroll["ok"], r_scroll)
            scroll_fn.assert_called()

            r_hover = self._dispatch("window_input", {"action": "hover", "window": "w1", "x": 7, "y": 8})
            self.assertTrue(r_hover["ok"], r_hover)
            motion_fn.assert_called_with(0x1234, x=7, y=8, display_name=None)

            r_drag = self._dispatch(
                "window_input",
                {"action": "drag", "window": "w1", "x1": 1, "y1": 2, "x2": 30, "y2": 40},
            )
            self.assertTrue(r_drag["ok"], r_drag)
            drag_fn.assert_called()

        self.assertEqual(self.backend.calls, [])
        self.assertFalse(any("focus" in str(c) for c in self.backend.calls))

    # ------------------------------------------------------------ CDP route
    def _make_browser(self, responses: dict[str, Any] | None = None, pages: list[dict[str, Any]] | None = None):
        created: list[_FakeWS] = []
        page = {
            "id": "tab-1",
            "type": "page",
            "title": "Example App",
            "url": "https://example.test/app",
            "webSocketDebuggerUrl": "ws://127.0.0.1:9225/devtools/page/tab-1",
        }
        listed = pages if pages is not None else [page]

        def fake_http(url: str, method: str = "GET", timeout: float = 5.0):
            if "/json/version" in url:
                return {"Browser": "Chrome/130", "webSocketDebuggerUrl": "ws://127.0.0.1:9225/devtools/browser/1"}
            if "/json/list" in url:
                return list(listed)
            return {}

        def fake_ws(url: str) -> _FakeWS:
            ws = _FakeWS(url, responses=responses)
            created.append(ws)
            return ws

        mgr = BrowserManager(
            default_port=9225,
            profile_dir=Path(self._tmp.name) / f"profile-{len(os.listdir(self._tmp.name))}",
            http_json=fake_http,
            ws_factory=fake_ws,
        )
        return mgr, created

    def test_cdp_route_uses_per_tab_input_without_activation(self) -> None:
        responses = {
            "Runtime.evaluate": lambda p: (
                {"result": {"value": {"x": 10, "y": 20}}}
                if "getBoundingClientRect" in str(p.get("expression") or "")
                else {"result": {"value": {"ok": True, "verified": True, "length": 5}}}
            )
        }
        mgr, created = self._make_browser(responses)
        self.engine = self._engine(browser=mgr)
        self.windows = [
            _win("w1", "google-chrome", "Example App", wm_provider="wayland"),
            _win("w2", "code", "IDE", focused=True, stack_index=1),
        ]
        res = self._dispatch("window_input", {"action": "click", "window": "w1", "selector": "#go"})
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["backgroundSafe"])
        self.assertTrue(res["focusPreserved"])
        self.assertEqual(res["method"], "cdp-mouse")
        self.assertEqual(res["tab"]["id"], "tab-1")
        cmds = [m for ws in created for m, _ in ws.commands]
        self.assertIn("Emulation.setFocusEmulationEnabled", cmds)
        self.assertIn("Input.dispatchMouseEvent", cmds)
        self.assertNotIn("Page.bringToFront", cmds)
        self.assertNotIn("Target.activateTarget", cmds)
        self.assertEqual(self.backend.calls, [])

        res_fill = self._dispatch(
            "window_input",
            {"action": "fill", "window": "w1", "selector": "#name", "text": "hello"},
        )
        self.assertTrue(res_fill["ok"], res_fill)
        self.assertTrue(res_fill["verified"])
        self.assertEqual(res_fill["method"], "cdp-fill")

    def test_selector_only_cdp_window_input(self) -> None:
        responses = {
            "Runtime.evaluate": lambda p: (
                {"result": {"value": {"x": 3, "y": 4}}}
                if "getBoundingClientRect" in str(p.get("expression") or "")
                else {"result": {"value": {"ok": True, "verified": True}}}
            )
        }
        mgr, created = self._make_browser(responses)
        self.engine = self._engine(browser=mgr)
        self.windows = [_win("w1", "code", "IDE", focused=True)]
        res = self._dispatch("window_input", {"action": "click", "selector": "#go"})
        self.assertTrue(res["ok"], res)
        self.assertIn("window", res)
        self.assertEqual(res["method"], "cdp-mouse")
        self.assertIn("Emulation.setFocusEmulationEnabled", [m for ws in created for m, _ in ws.commands])
        self.assertEqual(self.backend.calls, [])

    # ------------------------------------------------------------ capability reporting
    def test_capability_reporting_in_windows_context_status(self) -> None:
        root = _ContainerNode([_ActionNode(), _EditableNode("x")])
        self.windows = [
            _win("w1", "gedit", "Editor", focused=True, accessible=root, stack_index=0),
            _win("w2", "xapp", "XApp", wm_provider="x11_ewmh", wm_id="0x99", stack_index=1),
        ]
        listing = self._dispatch("windows", {"action": "list"})
        by_id = {w["id"]: w for w in listing["windows"]}
        self.assertTrue(by_id["w1"]["capabilities"]["atspiActions"])
        self.assertTrue(by_id["w1"]["capabilities"]["editableText"])
        self.assertFalse(by_id["w1"]["capabilities"]["xsend"])
        self.assertTrue(by_id["w2"]["capabilities"]["xsend"])
        self.assertFalse(by_id["w2"]["capabilities"]["atspiActions"])

        # Probe cache avoids re-walking the tree within TTL.
        self.assertIn("w1", self.engine._atspi_cap_cache)
        st = self._dispatch("status", {})
        self.assertIn("backgroundInput", st)
        self.assertEqual(st["backgroundInput"]["routes"], ["atspi", "cdp", "xsend"])
        self.assertIn("nativeWaylandLimit", st["backgroundInput"])
        self.assertIn("idleResume", st["backgroundInput"])
        self.assertEqual(st["activeWindow"]["capabilities"]["atspiActions"], True)

        self._dispatch("windows", {"action": "target", "window": "w2"})
        ctx = self._dispatch("context", {})
        self.assertTrue(ctx["ok"])
        self.assertFalse(ctx["target"]["focusedByUser"])
        self.assertTrue(ctx["target"]["capabilities"]["xsend"])

    # ------------------------------------------------------------ refocus / memory
    def test_refocus_requires_explicit_or_idle_opt_in(self) -> None:
        self.windows = [
            _win("w1", "code", "Agent IDE", focused=True, stack_index=0),
            _win("w2", "gedit", "Target", focused=False, occluded=True, stack_index=1),
        ]
        self.assertTrue(self._dispatch("windows", {"action": "target", "window": "w2"})["ok"])
        self.mem.set_origin(self.windows[0].to_dict(), auto=False)
        self.windows = [
            _win("w1", "code", "Agent IDE", focused=False, occluded=True, stack_index=1),
            _win("w2", "gedit", "Target", focused=True, stack_index=0),
        ]
        res = self._dispatch("memory", {"action": "refocus"})
        self.assertFalse(res["ok"])
        self.assertTrue(res["needsForeground"])
        self.assertIn("idleResume", res)
        self.assertEqual(self.backend.calls, [])

        with patch("skydyve.tools.window_action", return_value=True):
            forced = self._dispatch("memory", {"action": "refocus", "raise": True})
        self.assertTrue(forced["ok"], forced)
        self.assertEqual(forced["method"], "explicit-raise")
        self.assertEqual(forced["window"]["id"], "w1")
        self.assertTrue(forced["done"])

    def test_complete_task_refocus_only_on_opt_in(self) -> None:
        self.windows = [
            _win("w1", "code", "Agent IDE", focused=True, stack_index=0),
            _win("w2", "gedit", "Target", stack_index=1),
        ]
        self.mem.set_origin(self.windows[0].to_dict(), auto=False)
        self.mem.set_task("edit file", window=self.windows[1].to_dict())
        self.windows = [
            _win("w1", "code", "Agent IDE", focused=False, occluded=True, stack_index=1),
            _win("w2", "gedit", "Target", focused=True, stack_index=0),
        ]
        res = self._dispatch("memory", {"action": "complete_task", "note": "done"})
        self.assertTrue(res["ok"])
        self.assertFalse(res["refocus"]["ok"])
        self.assertTrue(res["refocus"]["needsForeground"])
        self.assertNotIn("yieldedToUser", res)
        self.windows[0] = _win("w1", "code", "Agent IDE", focused=True, stack_index=0)
        res2 = self._dispatch("memory", {"action": "complete_task", "refocus": False})
        self.assertFalse(res2["refocus"]["attempted"])
        self.assertTrue(res2["ok"])

    # ------------------------------------------------------------ per-session/meta
    def test_multi_context_isolation_and_meta_propagation(self) -> None:
        self.windows = [
            _win("w1", "gedit", "One", focused=True, stack_index=0),
            _win("w2", "gedit", "Two", stack_index=1),
        ]
        self.assertTrue(
            self._dispatch("memory", {"action": "set_target", "window": "w1"}, meta={"agent": "a", "session": "s1", "run": "r1"})["ok"]
        )
        self.assertTrue(
            self._dispatch("memory", {"action": "set_target", "window": "w2"}, meta={"agent": "a", "session": "s2", "run": "r1"})["ok"]
        )
        with patch("skydyve.tools.list_windows_and_app_count", return_value=(list(self.windows), 1)):
            c1 = self.engine.dispatch("memory", {"action": "target"}, meta={"agent": "a", "session": "s1", "run": "r1"})
            c2 = self.engine.dispatch("memory", {"action": "target"}, meta={"agent": "a", "session": "s2", "run": "r1"})
        self.assertEqual(c1["target"]["id"], "w1")
        self.assertEqual(c2["target"]["id"], "w2")
        ctxs = self._dispatch("memory", {"action": "contexts"})
        keys = [c["key"] for c in ctxs["contexts"]]
        self.assertIn("a:s1:r1", keys)
        self.assertIn("a:s2:r1", keys)
        self.assertEqual(ctxs["current"]["key"], "default")

        # Env-based meta resolution
        with patch.dict(os.environ, {"SKYDYVE_AGENT": "envagent", "SKYDYVE_SESSION": "es", "SKYDYVE_RUN": "er"}):
            resolved = self.engine._context_meta(None, None)
        self.assertEqual(resolved, {"agent": "envagent", "session": "es", "run": "er"})

    # ------------------------------------------------------------ schema / CLI
    def test_window_input_schema_and_cli(self) -> None:
        schema = next(s for s in TOOL_SCHEMAS if s["name"] == "window_input")
        props = schema["inputSchema"]["properties"]
        self.assertEqual(
            props["action"]["enum"],
            ["click", "fill", "type", "press", "scroll", "drag", "hover", "invoke"],
        )
        self.assertEqual(props["windowRelative"]["default"], True)
        for key in ("requireBackground", "resumeWhenIdle", "raise", "x", "y", "x1", "y1", "x2", "y2", "selector", "ref"):
            self.assertIn(key, props)

        parser = _build_parser()
        ns = parser.parse_args(
            [
                "window-input",
                "click",
                "--window",
                "w1",
                "--x",
                "10",
                "--y",
                "20",
                "--resume-when-idle",
                "--require-background",
                "--no-window-relative",
                "--agent",
                "cli-agent",
            ]
        )
        self.assertEqual(ns.command, "window-input")
        self.assertEqual(ns.action, "click")
        self.assertTrue(ns.resume_when_idle)
        self.assertTrue(ns.require_background)
        self.assertFalse(ns.window_relative)
        self.assertEqual(ns.meta_agent, "cli-agent")

        p_mem = parser.parse_args(["memory", "complete-task", "--resume-when-idle", "--no-refocus"])
        self.assertEqual(p_mem.command, "memory")
        self.assertEqual(p_mem.action, "complete-task")
        self.assertTrue(p_mem.resume_when_idle)
        self.assertFalse(p_mem.refocus)


if __name__ == "__main__":
    unittest.main()
