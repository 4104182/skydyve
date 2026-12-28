"""Unit tests for universal OS-level access: uinput, hardened portal, workspace, and background IPC."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from skydyve.__main__ import _build_parser
from skydyve.memory import SessionMemory
from skydyve.a11y.snapshot import RefEntry
from skydyve.backends.base import BackendError
from skydyve.backends.uinput import (
    EV_ABS,
    EV_KEY,
    EV_REL,
    UINPUT_ABS_SETUP_SIZE,
    UINPUT_SETUP_SIZE,
    UInputDevice,
    can_type_ascii,
    encode_input_event,
    encode_uinput_abs_setup,
    encode_uinput_setup,
    resolve_evdev_key,
)
from skydyve.backends.wayland_portal import (
    PortalCancelledError,
    WaylandPortalBackend,
    _is_session_invalid_error,
)
from skydyve.backends.x11 import X11Backend
from skydyve.tools import SkydyveEngine
from skydyve.user_guard import UserPriorityGuard
from skydyve.workspace import WorkspaceManager
from test_user_guard import FakeBackend, FakeClock


class _BgMockNode:
    def __init__(self) -> None:
        self.selected: int | None = None
        self.value: float | None = None
        self.scrolled = False

    def select(self, child_index: int | None = None) -> bool:
        self.selected = -1 if child_index is None else child_index
        return True

    def set_value(self, value: float) -> bool:
        self.value = value
        return True

    def scroll_into_view(self) -> bool:
        self.scrolled = True
        return True


class TestOsAccess(unittest.TestCase):
    def test_uinput_structs_and_key_mapping(self) -> None:
        setup = encode_uinput_setup("Skydyve Test")
        abs_setup = encode_uinput_abs_setup(0, 32767)
        ev = encode_input_event(EV_KEY, 28, 1)
        self.assertEqual(len(setup), UINPUT_SETUP_SIZE)
        self.assertEqual(len(abs_setup), UINPUT_ABS_SETUP_SIZE)
        self.assertEqual(len(ev), 24)

        self.assertEqual(resolve_evdev_key("Return"), (28, False))
        self.assertEqual(resolve_evdev_key("A"), (30, True))
        self.assertEqual(resolve_evdev_key("plus"), (13, True))
        self.assertTrue(can_type_ascii("Hello, Skydyve 123!"))
        self.assertFalse(can_type_ascii("hello — world"))

    def test_uinput_mocked_fd_writes_events(self) -> None:
        writes: list[tuple[int, bytes]] = []
        dev = UInputDevice(path="/dev/null", setup_delay=0.0)
        dev._kbd_rel_fd = 10
        dev._abs_fd = 11
        with patch("skydyve.backends.uinput.os.write", side_effect=lambda fd, b: (writes.append((fd, b)), len(b))[1]):
            dev.move_abs(960, 540, 1920, 1080)
            dev.move_rel(10, -5)
            dev.button("left", True)
            dev.key_combo("Control+s")
        self.assertGreaterEqual(len(writes), 4)
        self.assertEqual(writes[0][0], 11)
        self.assertEqual(writes[1][0], 10)
        # Ensure EV_ABS, EV_REL, EV_KEY constants exist cleanly
        self.assertEqual((EV_KEY, EV_REL, EV_ABS), (1, 2, 3))

    def test_wayland_portal_session_invalid_auto_reconnect(self) -> None:
        self.assertTrue(_is_session_invalid_error(Exception("GDBus.Error:org.freedesktop.DBus.Error.AccessDenied: Invalid session (9)")))
        self.assertFalse(_is_session_invalid_error(Exception("Timed out")))

        backend = WaylandPortalBackend()
        backend._connected = True
        backend._granted_devices = 7
        backend._stream_id = 42
        backend._session_handle = "/org/freedesktop/portal/desktop/session/s1"

        rd_calls: list[str] = []

        class FakeBus:
            def call_sync(self, _bus, _path, _iface, method, *_args):
                rd_calls.append(method)
                if method == "NotifyKeyboardKeysym" and rd_calls.count("NotifyKeyboardKeysym") == 1:
                    raise RuntimeError("GDBus.Error:org.freedesktop.DBus.Error.AccessDenied: Invalid session (9)")
                return None

            def signal_unsubscribe(self, _sub):
                pass

        backend._bus = FakeBus()

        def fake_connect(interactive: bool = False):
            backend._connected = True
            backend._granted_devices = 7
            backend._stream_id = 99
            backend._session_handle = "/org/freedesktop/portal/desktop/session/s2"
            backend._bus = FakeBus()
            return backend.status()

        with patch.object(backend, "connect", side_effect=fake_connect):
            backend._call_remote_desktop("NotifyKeyboardKeysym", lambda s, _sid: (s,))
        self.assertEqual(rd_calls.count("NotifyKeyboardKeysym"), 2)
        self.assertIn("Close", rd_calls)
        self.assertEqual(backend._stream_id, 99)

    def test_wayland_portal_screenshot_refuses_stale_sample_on_eos(self) -> None:
        backend = WaylandPortalBackend()
        backend._connected = True
        backend._stream_ended = True
        backend._stream_id = 10
        backend._session_handle = "/s/1"
        backend._bus = MagicMock()
        backend._appsink = MagicMock()

        with patch("skydyve.backends.wayland_portal.shutil.which", return_value=None):
            with patch.object(backend, "connect", return_value={"connected": False}):
                with self.assertRaises(BackendError):
                    backend.screenshot()
        backend._appsink.get_property.assert_not_called()

    def test_workspace_isolated_env_and_x11_display_env(self) -> None:
        ws = WorkspaceManager()
        ws._xvfb_proc = MagicMock()
        ws._xvfb_proc.poll.return_value = None
        ws.display = ":107"
        ws.size = (1920, 1080)
        ws.backend = X11Backend(display=":107")

        env = ws.isolated_env({"WAYLAND_DISPLAY": "wayland-0", "HOME": "/home/u"})
        self.assertEqual(env["DISPLAY"], ":107")
        self.assertNotIn("WAYLAND_DISPLAY", env)
        self.assertEqual(env["GDK_BACKEND"], "x11")
        self.assertEqual(env["QT_QPA_PLATFORM"], "xcb")
        self.assertEqual(env["QT_ACCESSIBILITY"], "1")

        x11_env = ws.backend._env()
        self.assertIsNotNone(x11_env)
        assert x11_env is not None
        self.assertEqual(x11_env["DISPLAY"], ":107")
        self.assertNotIn("WAYLAND_DISPLAY", x11_env)

    def test_background_safe_tools_bypass_user_guard(self) -> None:
        fg_backend = FakeBackend()
        ws_backend = FakeBackend()
        ws_backend.session_type = "x11"
        ws = WorkspaceManager()
        ws._xvfb_proc = MagicMock()
        ws._xvfb_proc.poll.return_value = None
        ws.display = ":109"
        ws.backend = ws_backend

        # User is actively moving mouse (idle=50ms)
        busy_guard = UserPriorityGuard(idle_provider=lambda: 50, clock=FakeClock(), yield_wait_seconds=0.0)
        with tempfile.TemporaryDirectory() as tmp:
            mem = SessionMemory(Path(tmp) / "h.jsonl", Path(tmp) / "s.json")
            engine = SkydyveEngine(fg_backend, user_guard=busy_guard, workspace=ws, memory=mem)

            node = _BgMockNode()
            engine.snapshots.refs["w1"] = {
                "e1": RefEntry(
                    ref="e1",
                    kind="atspi",
                    window_id="w1",
                    role="list item",
                    name="Row",
                    accessible=node,
                )
            }
            engine.snapshots.last_window_id = "w1"

            sel = engine.dispatch("select", {"ref": "e1", "index": 2})
            self.assertTrue(sel["ok"])
            self.assertTrue(sel["backgroundSafe"])
            self.assertEqual(node.selected, 2)

            val = engine.dispatch("set_value", {"ref": "e1", "value": 42.5})
            self.assertTrue(val["ok"])
            self.assertTrue(val["backgroundSafe"])
            self.assertEqual(node.value, 42.5)

            scr = engine.dispatch("scroll", {"ref": "e1"})
            self.assertTrue(scr["ok"])
            self.assertTrue(scr["backgroundSafe"])
            self.assertTrue(node.scrolled)

            # Workspace pointer click also bypasses user_guard and leaves fg_backend untouched
            ws_click = engine.dispatch("click", {"x": 250, "y": 300, "workspace": True})
            self.assertTrue(ws_click["ok"])
            self.assertTrue(ws_click["workspace"])
            self.assertTrue(ws_click["backgroundSafe"])
            self.assertEqual(len(fg_backend.calls), 0)
        self.assertGreaterEqual(len(ws_backend.calls), 1)

    def test_cli_parses_new_commands_and_flags(self) -> None:
        parser = _build_parser()
        ns_act = parser.parse_args(["actions", "invoke", "reload", "--window", "baobab", "--scope", "window"])
        self.assertEqual((ns_act.command, ns_act.action, ns_act.name), ("actions", "invoke", "reload"))

        ns_sel = parser.parse_args(["select", "e2", "--index", "1"])
        self.assertEqual((ns_sel.ref, ns_sel.index), ("e2", 1))

        ns_val = parser.parse_args(["set-value", "e3", "75.5"])
        self.assertEqual((ns_val.ref, ns_val.value), ("e3", 75.5))

        ns_ws = parser.parse_args(["workspace", "start", "--width", "1280", "--height", "720"])
        self.assertEqual((ns_ws.action, ns_ws.width, ns_ws.height), ("start", 1280, 720))

        ns_mv = parser.parse_args(["move", "--dx", "15", "--dy", "-10", "--smooth", "--workspace"])
        self.assertEqual((ns_mv.dx, ns_mv.dy, ns_mv.smooth, ns_mv.workspace), (15.0, -10.0, True, True))

        ns_btn = parser.parse_args(["mouse-button", "down", "--button", "right", "--workspace"])
        self.assertEqual((ns_btn.action, ns_btn.button, ns_btn.workspace), ("down", "right", True))

        ns_ln = parser.parse_args(["launch", "--background", "firefox"])
        self.assertTrue(ns_ln.background)
        self.assertEqual(ns_ln.target, "firefox")

    def test_wayland_session_closed_auto_restarts_and_respects_disconnect(self) -> None:
        backend = WaylandPortalBackend(
            auto_restart=True,
            on_demand=True,
            idle_timeout=0.0,
            restart_delay=0.0,
            restart_cooldown=0.0,
        )
        backend._connected = True
        backend._session_handle = "/org/freedesktop/portal/desktop/session/s1"
        backend._bus = MagicMock()

        reconnect_calls: list[bool] = []

        def fake_connect(interactive: bool = False):
            reconnect_calls.append(interactive)
            backend._connected = True
            backend._session_handle = "/org/freedesktop/portal/desktop/session/s2"
            return backend.status()

        # When idle in on-demand mode, a closed session tears down cleanly and does NOT restart.
        with patch.object(backend, "connect", side_effect=fake_connect):
            self.assertFalse(backend._handle_session_closed("/org/freedesktop/portal/desktop/session/s1"))
        self.assertEqual(reconnect_calls, [])
        self.assertFalse(backend._connected)

        # When actively in use (inside session_lease), auto-restart recovers the session.
        backend._connected = True
        backend._session_handle = "/org/freedesktop/portal/desktop/session/s1"
        backend._bus = MagicMock()
        with backend.session_lease():
            with patch.object(backend, "connect", side_effect=fake_connect):
                self.assertTrue(backend._handle_session_closed("/org/freedesktop/portal/desktop/session/s1"))
        self.assertEqual(reconnect_calls, [True])
        self.assertEqual(backend._restart_count, 1)

        # Explicit disconnect suppresses auto-restart even while in use.
        reconnect_calls.clear()
        backend._session_handle = "/org/freedesktop/portal/desktop/session/s2"
        backend.disconnect()
        with patch.object(backend, "connect", side_effect=fake_connect):
            self.assertFalse(backend._handle_session_closed("/org/freedesktop/portal/desktop/session/s2"))
        self.assertEqual(reconnect_calls, [])

    def test_wayland_on_demand_releases_immediately_and_resumes_on_demand(self) -> None:
        backend = WaylandPortalBackend(
            auto_restart=True,
            on_demand=True,
            idle_timeout=0.0,
            restart_delay=0.0,
            restart_cooldown=0.0,
        )
        fake_uinput = MagicMock()
        backend._uinput = fake_uinput
        backend._uinput_failed = False

        connect_calls: list[bool] = []

        def fake_connect(interactive: bool = False):
            connect_calls.append(interactive)
            backend._connected = True
            backend._session_handle = "/org/freedesktop/portal/desktop/session/od1"
            backend._stream_id = 42
            backend._granted_devices = 7
            backend._bus = MagicMock()
            return backend.status()

        with patch("skydyve.backends.wayland_portal.load_restore_token", return_value="tok-123"), patch(
            "skydyve.backends.wayland_portal.uinput_available", return_value=False
        ), patch.object(backend, "connect", side_effect=fake_connect), patch.object(
            backend, "_get_uinput", return_value=None
        ):
            # Nested lease reuses a single session across multiple ops and releases only when outer exits.
            with backend.session_lease():
                backend.pointer_move(10, 20)
                self.assertTrue(backend._connected)
                backend.pointer_move(30, 40)
                self.assertEqual(connect_calls, [False])
                self.assertTrue(backend._connected)

            # Outer lease exited -> released immediately while preserving pairing token and uinput.
            self.assertFalse(backend._connected)
            self.assertIsNone(backend._session_handle)
            fake_uinput.close.assert_not_called()

            st = backend.status()
            self.assertTrue(st["onDemand"])
            self.assertTrue(st["standby"])
            self.assertFalse(st["inUse"])
            self.assertFalse(st["needsPairing"])
            self.assertNotIn("nextStep", st)

            # Next operation resumes silently on demand and releases immediately again.
            backend.pointer_move(50, 60)
            self.assertEqual(connect_calls, [False, False])
            self.assertFalse(backend._connected)

    def test_daemon_on_demand_skips_startup_connect_and_releases_after_pair(self) -> None:
        from skydyve.daemon import SkydyveDaemon

        fake_backend = MagicMock()
        fake_backend.connect.return_value = {"connected": True, "sessionType": "wayland"}
        fake_backend.release_session.return_value = True

        with patch("skydyve.daemon.create_backend", return_value=fake_backend), patch(
            "skydyve.daemon.load_settings", return_value={"remoteAccessOnDemand": True}
        ), patch("skydyve.daemon.configure_logging", return_value=MagicMock()), patch("skydyve.daemon.SkydyveEngine"):
            daemon = SkydyveDaemon()
            self.assertFalse(daemon._start_background_reconnect())
            fake_backend.connect.assert_not_called()

            pair_res = daemon._handle_rpc("pair", {})
            fake_backend.connect.assert_called_once_with(interactive=True)
            fake_backend.release_session.assert_called_once()
            self.assertTrue(pair_res["paired"])
            self.assertFalse(pair_res["connected"])
            self.assertTrue(pair_res["standby"])
            self.assertTrue(pair_res["onDemand"])

    def test_wayland_user_cancel_suppresses_auto_restart_loop(self) -> None:
        backend = WaylandPortalBackend(auto_restart=True, restart_delay=0.0, restart_cooldown=0.0)
        with patch.object(backend, "_connect_locked", side_effect=PortalCancelledError("cancelled")):
            res = backend.connect(interactive=True)
        self.assertFalse(res["connected"])
        self.assertTrue(res["userCancelled"])
        self.assertTrue(backend.status()["userCancelled"])

        backend._session_handle = "/org/freedesktop/portal/desktop/session/s9"
        backend._bus = MagicMock()
        with patch.object(backend, "connect") as mock_conn:
            self.assertFalse(backend._handle_session_closed("/org/freedesktop/portal/desktop/session/s9"))
            mock_conn.assert_not_called()

    def test_workspace_auto_restarts_on_crash_and_stops_on_stop(self) -> None:
        ws = WorkspaceManager(auto_restart=True, restart_delay=0.0)
        fake_proc = MagicMock()
        ws._xvfb_proc = fake_proc
        ws._want_running = True
        ws.display = ":101"

        restarted: list[tuple[int, int]] = []

        def fake_start(width: int = 1920, height: int = 1080):
            restarted.append((width, height))
            ws._xvfb_proc = MagicMock()
            ws._xvfb_proc.poll.return_value = None
            ws.display = ":102"
            return ws.status()

        with patch.object(ws, "start", side_effect=fake_start):
            self.assertTrue(ws._on_xvfb_exit(fake_proc))
        self.assertEqual(restarted, [(1920, 1080)])
        self.assertEqual(ws._restart_count, 1)

        # Intentional stop prevents auto-restart
        restarted.clear()
        old_proc = ws._xvfb_proc
        ws.stop()
        with patch.object(ws, "start", side_effect=fake_start):
            self.assertFalse(ws._on_xvfb_exit(old_proc))
        self.assertEqual(restarted, [])

    def test_set_process_name_sets_comm_cmdline_and_glib(self) -> None:
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        code = (
            f"import json, sys; sys.path.insert(0, {repo_root!r}); "
            "from skydyve.config import set_process_name; "
            "ok = set_process_name('Skydyve'); "
            "comm = open('/proc/self/comm').read().strip(); "
            "cmdline = open('/proc/self/cmdline', 'rb').read().split(b'\\0')[0].decode(); "
            "prg = None; "
            "\ntry:\n"
            " import gi; gi.require_version('GLib', '2.0'); from gi.repository import GLib; prg = GLib.get_prgname()\n"
            "except Exception:\n pass\n"
            "print(json.dumps({'ok': ok, 'comm': comm, 'argv0': cmdline, 'prg': prg}))"
        )
        proc = subprocess.Popen(
            ["Skydyve", "-c", code],
            executable=sys.executable,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        out, err = proc.communicate(timeout=5)
        self.assertEqual(proc.returncode, 0, err)
        import json

        info = json.loads(out.strip())
        self.assertTrue(info["ok"])
        self.assertEqual(info["comm"], "Skydyve")
        self.assertEqual(info["argv0"], "Skydyve")
        if info["prg"] is not None:
            self.assertEqual(info["prg"], "Skydyve")


if __name__ == "__main__":
    unittest.main()
