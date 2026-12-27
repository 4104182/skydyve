"""Unit tests for window-manager providers, EWMH fixtures, composition, and detection."""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from skydyve.wm import (
    CompositeProvider,
    GnomeBridgeProvider,
    KdeProvider,
    SwayProvider,
    X11EwmhProvider,
    detect_provider,
)
from skydyve.wm.base import ProviderUnavailable, WmWindow, WindowManagerProvider
from skydyve.wm.gnome_bridge import parse_shell_version
from skydyve.wm.x11_ewmh import (
    parse_hex_ids,
    parse_xdotool_geometry,
    parse_xprop_root,
    parse_xprop_window,
    parse_xwininfo,
)


def _cp(stdout: str = "", returncode: int = 0, stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


class _FakeProvider(WindowManagerProvider):
    def __init__(
        self,
        name: str,
        *,
        available: bool = True,
        caps: dict[str, bool] | None = None,
        wins: list[WmWindow] | None = None,
    ) -> None:
        self.name = name
        self._available = available
        self._caps = caps or {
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
        self._wins = list(wins or [])
        self.calls: list[tuple[str, Any]] = []

    def available(self) -> bool:
        return self._available

    def capabilities(self) -> dict[str, bool]:
        return dict(self._caps)

    def list_windows(self) -> list[WmWindow]:
        self.calls.append(("list", None))
        return list(self._wins)

    def lower(self, wm_id: str) -> bool:
        self.calls.append(("lower", wm_id))
        return True

    def focus(self, wm_id: str) -> bool:
        self.calls.append(("focus", wm_id))
        return True

    def focus_no_raise(self, wm_id: str, ttl_ms: int = 0) -> tuple[bool, str]:
        self.calls.append(("focus_no_raise", (wm_id, ttl_ms)))
        return True, "fake"

    def restore_focus(self, wm_id: str) -> bool:
        self.calls.append(("restore_focus", wm_id))
        return True

    def arm_background_launch(self, pid: int, ttl_ms: int = 3000, restore_focus_id: str | None = None) -> str | None:
        self.calls.append(("arm", pid))
        return f"{self.name}-arm-{pid}"

    def watch_below(self, wm_ids: list[str], ttl_ms: int = 0) -> str | None:
        self.calls.append(("watch", list(wm_ids)))
        return f"{self.name}-watch"

    def release_below(self, token: str) -> bool:
        self.calls.append(("release", token))
        return True

    def drain_events(self) -> list[dict[str, Any]]:
        return [{"type": f"wm.fake.{self.name}"}]


class TestWmParsers(unittest.TestCase):
    def test_parse_xprop_root_and_ids(self) -> None:
        text = "\n".join(
            [
                "_NET_SUPPORTED(ATOM) = _NET_SUPPORTED, _NET_CLIENT_LIST_STACKING, _NET_ACTIVE_WINDOW",
                "_NET_CLIENT_LIST_STACKING(WINDOW): window id # 0x3A00001, 0x3a00002",
                "_NET_ACTIVE_WINDOW(WINDOW): window id # 0x3A00002",
            ]
        )
        parsed = parse_xprop_root(text)
        self.assertIn("_NET_CLIENT_LIST_STACKING", parsed["supported"])
        self.assertEqual(parsed["stacking"], ["0x3a00001", "0x3a00002"])
        self.assertEqual(parsed["active"], "0x3a00002")
        self.assertEqual(parse_hex_ids("window id # 0xFF, 0xaa"), ["0xff", "0xaa"])
        self.assertEqual(parse_xprop_root(""), {"supported": [], "stacking": [], "active": None})

    def test_parse_xprop_window_fields(self) -> None:
        text = "\n".join(
            [
                '_NET_WM_PID(CARDINAL) = 4321',
                '_NET_WM_NAME(UTF8_STRING) = "Notes — gedit"',
                'WM_NAME(STRING) = "fallback"',
                '_NET_WM_STATE(ATOM) = _NET_WM_STATE_HIDDEN, _NET_WM_STATE_FULLSCREEN',
                "_NET_WM_DESKTOP(CARDINAL) = 2",
                '_NET_WM_WINDOW_TYPE(ATOM) = _NET_WM_WINDOW_TYPE_NORMAL',
                'WM_CLASS(STRING) = "gedit", "Gedit"',
            ]
        )
        parsed = parse_xprop_window(text)
        self.assertEqual(parsed["pid"], 4321)
        self.assertEqual(parsed["name"], "Notes — gedit")
        self.assertEqual(parsed["wm_name"], "fallback")
        self.assertEqual(parsed["states"], ["_NET_WM_STATE_HIDDEN", "_NET_WM_STATE_FULLSCREEN"])
        self.assertEqual(parsed["workspace"], 2)
        self.assertIn("_NET_WM_WINDOW_TYPE_NORMAL", parsed["window_type"])
        self.assertEqual(parsed["wm_class"], ["gedit", "Gedit"])

    def test_parse_geometry(self) -> None:
        xwininfo = "\n".join(
            [
                "Absolute upper-left X:  120",
                "Absolute upper-left Y:  80",
                "Width: 1024",
                "Height: 768",
            ]
        )
        self.assertEqual(parse_xwininfo(xwininfo), (120, 80, 1024, 768))
        self.assertIsNone(parse_xwininfo("incomplete"))
        dotool = "WINDOW=123\nX=10\nY=20\nWIDTH=300\nHEIGHT=200\n"
        self.assertEqual(parse_xdotool_geometry(dotool), (10, 20, 300, 200))
        self.assertIsNone(parse_xdotool_geometry("X=1"))


class TestX11EwmhProvider(unittest.TestCase):
    def _make(self, *, tools: set[str] | None = None, display: str | None = ":0") -> tuple[X11EwmhProvider, list[list[str]]]:
        tools = tools if tools is not None else {"xprop", "xdotool", "wmctrl", "xwininfo"}
        calls: list[list[str]] = []

        def runner(cmd: list[str], timeout: float = 3.0, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
            calls.append(list(cmd))
            if cmd[0] == "xprop" and cmd[1] == "-root":
                if len(cmd) == 3:
                    return _cp("_NET_SUPPORTED(ATOM) = _NET_SUPPORTED, _NET_CLIENT_LIST_STACKING\n")
                return _cp(
                    "\n".join(
                        [
                            "_NET_SUPPORTED(ATOM) = _NET_SUPPORTED, _NET_CLIENT_LIST_STACKING, _NET_ACTIVE_WINDOW",
                            "_NET_CLIENT_LIST_STACKING(WINDOW): window id # 0x10, 0x20",
                            "_NET_ACTIVE_WINDOW(WINDOW): window id # 0x20",
                        ]
                    )
                )
            if cmd[0] == "xprop" and cmd[1] == "-id":
                wid = cmd[2]
                if wid == "0x10":
                    return _cp(
                        "\n".join(
                            [
                                "_NET_WM_PID(CARDINAL) = 111",
                                '_NET_WM_NAME(UTF8_STRING) = "Editor"',
                                '_NET_WM_WINDOW_TYPE(ATOM) = _NET_WM_WINDOW_TYPE_NORMAL',
                                'WM_CLASS(STRING) = "code", "Code"',
                            ]
                        )
                    )
                return _cp(
                    "\n".join(
                        [
                            "_NET_WM_PID(CARDINAL) = 222",
                            '_NET_WM_NAME(UTF8_STRING) = "Notes"',
                            '_NET_WM_STATE(ATOM) = _NET_WM_STATE_HIDDEN',
                            "_NET_WM_DESKTOP(CARDINAL) = 1",
                            'WM_CLASS(STRING) = "gedit", "Gedit"',
                        ]
                    )
                )
            if cmd[0] == "xwininfo":
                return _cp(
                    "\n".join(
                        [
                            "Absolute upper-left X:  10",
                            "Absolute upper-left Y:  20",
                            "Width: 640",
                            "Height: 480",
                        ]
                    )
                )
            return _cp("")

        def which(name: str) -> str | None:
            return f"/usr/bin/{name}" if name in tools else None

        return X11EwmhProvider(display=display, runner=runner, which=which), calls

    def test_capabilities_and_list_windows_stack_order(self) -> None:
        prov, calls = self._make()
        self.assertTrue(prov.available())
        caps = prov.capabilities()
        self.assertTrue(caps["list"])
        self.assertTrue(caps["stacking"])
        self.assertTrue(caps["lower"])
        self.assertTrue(caps["focus_no_raise"])

        wins = prov.list_windows()
        self.assertEqual([w.wm_id for w in wins], ["0x20", "0x10"])  # reversed EWMH stacking: 0 topmost
        top, bottom = wins
        self.assertEqual(top.stack_index, 0)
        self.assertEqual(top.app, "Gedit")
        self.assertEqual(top.title, "Notes")
        self.assertEqual(top.pid, 222)
        self.assertTrue(top.focused)
        self.assertTrue(top.minimized)
        self.assertEqual(top.workspace, 1)
        self.assertEqual(top.rect, (10, 20, 640, 480))
        self.assertEqual(bottom.stack_index, 1)
        self.assertEqual(bottom.app, "Code")
        self.assertFalse(bottom.focused)
        st = prov.status()
        self.assertEqual(st["provider"], "x11_ewmh")
        self.assertTrue(st["stackKnown"])

    def test_actions_and_capability_degradation(self) -> None:
        prov, calls = self._make()
        self.assertTrue(prov.lower("0x10"))
        self.assertIn(["xdotool", "windowlower", "0x10"], calls)
        self.assertTrue(prov.focus("0x10"))
        self.assertIn(["wmctrl", "-i", "-r", "0x10", "-b", "remove,below"], calls)
        self.assertIn(["xdotool", "windowraise", "0x10"], calls)
        self.assertIn(["xdotool", "windowactivate", "--sync", "0x10"], calls)
        self.assertEqual(prov.focus_no_raise("0x10", ttl_ms=1000), (True, "x11-windowfocus"))
        self.assertIn(["xdotool", "windowfocus", "--sync", "0x10"], calls)
        self.assertTrue(prov.restore_focus("0x20"))
        token = prov.watch_below(["0x10"], ttl_ms=100)
        self.assertIsNotNone(token)
        self.assertTrue(prov.release_below(token))
        self.assertFalse(prov.release_below(token))

        # Without xdotool, focus_no_raise / lower degrade (wmctrl can still lower)
        prov2, calls2 = self._make(tools={"xprop", "wmctrl"})
        caps2 = prov2.capabilities()
        self.assertFalse(caps2["focus_no_raise"])
        self.assertTrue(caps2["lower"])
        self.assertEqual(prov2.focus_no_raise("0x10"), (False, "unsupported"))
        self.assertTrue(prov2.lower("0x10"))
        self.assertIn(["wmctrl", "-i", "-r", "0x10", "-b", "add,below"], calls2)

    def test_unavailable_without_display_or_xprop(self) -> None:
        with patch.dict(os.environ, {"DISPLAY": ""}, clear=False):
            prov, _ = self._make(display=None)
            self.assertFalse(prov.available())
            caps = prov.capabilities()
            self.assertFalse(caps["list"])
            self.assertFalse(caps["stacking"])
            self.assertFalse(prov.status()["stackKnown"])

        prov_no_prop, _ = self._make(tools={"xdotool"})
        self.assertFalse(prov_no_prop.available())
        self.assertFalse(prov_no_prop.capabilities()["list"])


class _StubGnome(GnomeBridgeProvider):
    available_now = False

    def __init__(self) -> None:
        super().__init__(extension_dir=Path("/nonexistent-ext-dir"))

    def available(self) -> bool:
        return bool(type(self).available_now)

    def capabilities(self) -> dict[str, bool]:
        if not type(self).available_now:
            return {k: False for k in ("list", "stacking", "lower", "focus", "focus_no_raise", "restore_focus", "events", "arm_launch", "keep_below")}
        return {k: True for k in ("list", "stacking", "lower", "focus", "focus_no_raise", "restore_focus", "events", "arm_launch", "keep_below")}

    def bridge_status(self) -> dict[str, Any]:
        return {
            "installed": True,
            "enabled": True,
            "connected": bool(type(self).available_now),
            "needsRelogin": not type(self).available_now,
            "uuid": "skydyve-bridge@mo3-labs",
            "shellVersion": "50",
        }


class _UnavailableGnome(_StubGnome):
    available_now = False


class TestCompositeAndDetection(unittest.TestCase):
    def test_composite_prefers_native_and_routes_actions(self) -> None:
        native_win = WmWindow(wm_id="101", provider="gnome_bridge", pid=1, title="Native", stack_index=0, focused=True)
        x11_win = WmWindow(wm_id="0x20", provider="x11_ewmh", pid=2, title="XWayland", stack_index=1)
        native = _FakeProvider("gnome_bridge", wins=[native_win])
        x11 = _FakeProvider("x11_ewmh", wins=[x11_win])
        comp = CompositeProvider(native, x11)
        self.assertEqual(comp.name, "gnome_bridge")
        self.assertTrue(comp.available())
        wins = comp.list_windows()
        self.assertEqual([w.wm_id for w in wins], ["101", "0x20"])
        self.assertTrue(comp.lower("101"))
        self.assertIn(("lower", "101"), native.calls)
        self.assertTrue(comp.lower("0x20"))
        self.assertIn(("lower", "0x20"), x11.calls)
        self.assertTrue(comp.focus("0x20"))
        self.assertIn(("focus", "0x20"), x11.calls)
        token = comp.watch_below(["101"])
        self.assertIsNotNone(token)
        self.assertTrue(comp.release_below(token))
        self.assertTrue(any(c[0] == "release" for c in native.calls))
        self.assertTrue(any(c[0] == "release" for c in x11.calls))
        events = comp.drain_events()
        self.assertEqual({e["type"] for e in events}, {"wm.fake.gnome_bridge", "wm.fake.x11_ewmh"})

        # Native unavailable -> fall back to x11
        native._available = False
        self.assertEqual(comp.name, "x11_ewmh")
        self.assertEqual([w.wm_id for w in comp.list_windows()], ["0x20"])

    def test_composite_all_unavailable_is_degraded(self) -> None:
        native = _FakeProvider("gnome_bridge", available=False, caps={})
        x11 = _FakeProvider("x11_ewmh", available=False, caps={})
        comp = CompositeProvider(native, x11)
        self.assertFalse(comp.available())
        self.assertEqual(comp.name, "gnome_bridge")
        self.assertEqual(comp.status()["provider"], "unavailable")
        self.assertFalse(any(comp.capabilities().values()))
        self.assertFalse(comp.status()["stackKnown"])
        self.assertIsNone(comp.arm_background_launch(123))

    def test_base_provider_unavailable_raises(self) -> None:
        prov = WindowManagerProvider()
        with self.assertRaises(ProviderUnavailable):
            prov.list_windows()
        with self.assertRaises(ProviderUnavailable):
            prov.lower("1")
        self.assertEqual(prov.focus_no_raise("1"), (False, "unsupported"))
        self.assertIsNone(prov.watch_below(["1"]))
        self.assertEqual(prov.drain_events(), [])

    def test_detect_provider_gnome_degraded_and_x11(self) -> None:
        fake_x11 = _FakeProvider("x11_ewmh", available=False, caps={})
        _StubGnome.available_now = False
        with patch.dict(os.environ, {"XDG_SESSION_TYPE": "wayland", "XDG_CURRENT_DESKTOP": "GNOME"}, clear=False), patch(
            "skydyve.wm.GnomeBridgeProvider", _StubGnome
        ), patch("skydyve.wm.X11EwmhProvider", return_value=fake_x11), patch("skydyve.wm.HyprlandProvider", return_value=_FakeProvider("hyprland", available=False, caps={})), patch(
            "skydyve.wm.KdeProvider", return_value=_FakeProvider("kde", available=False, caps={})
        ):
            prov = detect_provider()
            self.assertIsInstance(prov, CompositeProvider)
            self.assertIsInstance(prov.native, _StubGnome)
            self.assertFalse(prov.available())
            self.assertEqual(prov.status()["provider"], "unavailable")
            self.assertFalse(prov.status()["bridge"]["connected"])

        _StubGnome.available_now = True
        fake_x11_ok = _FakeProvider("x11_ewmh")
        with patch.dict(os.environ, {"XDG_SESSION_TYPE": "wayland", "XDG_CURRENT_DESKTOP": "GNOME"}, clear=False), patch(
            "skydyve.wm.GnomeBridgeProvider", _StubGnome
        ), patch("skydyve.wm.X11EwmhProvider", return_value=fake_x11_ok):
            prov = detect_provider()
            self.assertEqual(prov.name, "gnome_bridge")
            self.assertTrue(prov.status()["bridge"]["connected"])

        # Pure X11 session picks EWMH
        with patch.dict(os.environ, {"XDG_SESSION_TYPE": "x11", "XDG_CURRENT_DESKTOP": "X-Cinnamon", "SWAYSOCK": ""}, clear=False), patch(
            "skydyve.wm.GnomeBridgeProvider", _UnavailableGnome
        ), patch("skydyve.wm.X11EwmhProvider", return_value=_FakeProvider("x11_ewmh")), patch(
            "skydyve.wm.HyprlandProvider", return_value=_FakeProvider("hyprland", available=False, caps={})
        ), patch("skydyve.wm.KdeProvider", return_value=_FakeProvider("kde", available=False, caps={})):
            prov = detect_provider()
            self.assertEqual(prov.name, "x11_ewmh")

    def test_gnome_bridge_client_degrades_without_bus(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            prov = GnomeBridgeProvider(extension_dir=Path(tmp) / "missing")
            with patch.object(prov, "hermes_connected", return_value=False), patch.object(prov, "enabled", return_value=False):
                self.assertFalse(prov.available())
                caps = prov.capabilities()
                self.assertFalse(any(caps.values()))
                st = prov.status()
                self.assertFalse(st["connected"])
                self.assertFalse(st["stackKnown"])
                bridge = prov.bridge_status()
                self.assertFalse(bridge["installed"])
                self.assertFalse(bridge["installed"] and bridge["enabled"] and bridge["needsRelogin"])
        self.assertEqual(parse_shell_version("GNOME Shell 50.1"), "50.1")
        self.assertIsNone(parse_shell_version("unknown"))


if __name__ == "__main__":
    unittest.main()
