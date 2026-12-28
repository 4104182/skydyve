"""Unit tests for true sequential character-by-character typing across all Skydyve input paths."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

from skydyve.a11y.tree import set_node_text_verified
from skydyve.backends.base import DesktopBackend
from skydyve.backends.uinput import EV_KEY, KEY_CODES, UInputDevice
from skydyve.backends.wayland_portal import WaylandPortalBackend
from skydyve.backends.x11 import X11Backend, xsend_type_text
from skydyve.browser_cdp import BrowserManager
from skydyve.config import DEFAULT_SETTINGS
from skydyve.protocol import compute_tool_timeout
from skydyve.tools import SkydyveEngine


class _RecordingBackend(DesktopBackend):
    session_type = "x11"

    def __init__(self) -> None:
        self.typed: list[tuple[str, float | None]] = []
        self.combos: list[str] = []
        self.clips: list[str] = []

    def connect(self, interactive: bool = False) -> dict[str, Any]:
        return {"connected": True}

    def disconnect(self) -> None:
        pass

    def status(self) -> dict[str, Any]:
        return {"connected": True, "sessionType": self.session_type}

    def pointer_move(self, x: float, y: float) -> None:
        pass

    def pointer_move_relative(self, dx: float, dy: float) -> None:
        pass

    def pointer_button(self, button: str, pressed: bool) -> None:
        pass

    def pointer_scroll(self, dx: float = 0.0, dy: float = 0.0, x: float | None = None, y: float | None = None) -> None:
        pass

    def pointer_drag(self, x1: float, y1: float, x2: float, y2: float, button: str = "left", steps: int = 10) -> None:
        pass

    def key_combo(self, combo: str) -> None:
        self.combos.append(combo)

    def type_text(self, text: str, *, delay_ms: float | None = None) -> None:
        self.typed.append((text, delay_ms))

    def screenshot(self, output_path: Path | None = None, region: tuple[int, int, int, int] | None = None, max_width: int | None = None) -> dict[str, Any]:
        return {}

    def clipboard_get(self) -> str:
        return self.clips[-1] if self.clips else ""

    def clipboard_set(self, text: str) -> None:
        self.clips.append(text)

    def notify_handoff(self, handoff_id: str, message: str, on_continue: Any) -> bool:
        return False


class _FakeEditableNode:
    def __init__(self, initial: str = "", *, supports_insert: bool = True) -> None:
        self.value = initial
        self.supports_insert = supports_insert
        self.ops: list[tuple[str, Any]] = []

    def to_node_info(self) -> dict[str, Any]:
        return {"role": "text", "editable": True, "text": self.value}

    def get_editable_text_iface(self) -> Any:
        node = self
        if not node.supports_insert:
            class _SetOnly:
                def set_text_contents(self, text: str) -> bool:
                    node.ops.append(("set", text))
                    node.value = text
                    return True
            return _SetOnly()

        class _Editable:
            def set_text_contents(self, text: str) -> bool:
                node.ops.append(("set", text))
                node.value = text
                return True

            def insert_text(self, pos: int, text: str, length: int) -> bool:
                node.ops.append(("insert", pos, text))
                node.value = node.value[:pos] + text + node.value[pos:]
                return True
        return _Editable()

    def get_text_iface(self) -> Any:
        node = self
        class _Text:
            def get_character_count(self) -> int:
                return len(node.value)

            def get_text(self, start: int, end: int) -> str:
                return node.value[start:end]
        return _Text()


class _FakeWS:
    def __init__(self) -> None:
        self.commands: list[tuple[str, dict[str, Any]]] = []

    def send_command(self, method: str, params: dict[str, Any] | None = None, timeout: float = 10.0) -> dict[str, Any]:
        p = dict(params or {})
        self.commands.append((method, p))
        if method == "Runtime.evaluate":
            expr = str(p.get("expression") or "")
            if "document.activeElement" in expr:
                return {"result": {"value": {"found": True, "tag": "input", "value": "hi\nthere\t!"}}}
            return {"result": {"value": {"ok": True, "tag": "input", "existing": "", "verified": True, "length": 5}}}
        return {}

    def close(self) -> None:
        pass


class TestSequentialTyping(unittest.TestCase):
    def test_default_setting_is_20ms(self) -> None:
        self.assertEqual(DEFAULT_SETTINGS["typeCharDelayMs"], 20)

    def test_enter_text_never_auto_pastes_multiline_or_long_text(self) -> None:
        backend = _RecordingBackend()
        eng = SkydyveEngine.__new__(SkydyveEngine)
        eng.backend = backend
        eng.settings = dict(DEFAULT_SETTINGS)
        eng._mark_if_foreground = lambda _use_ws: None  # type: ignore[method-assign]

        multiline = "line 1\nline 2\nline 3"
        mode1 = eng._enter_text(multiline, paste=False, backend=backend, use_ws=True, delay_ms=15)
        self.assertEqual(mode1, "type")
        self.assertEqual(backend.clips, [])
        self.assertEqual(backend.combos, [])
        self.assertEqual(backend.typed[-1], (multiline, 15.0))

        long_text = "a" * 240
        mode2 = eng._enter_text(long_text, paste=False, backend=backend, use_ws=True, delay_ms=10)
        self.assertEqual(mode2, "type")
        self.assertEqual(backend.clips, [])
        self.assertEqual(backend.typed[-1], (long_text, 10.0))

        # Only explicit paste=True touches the clipboard.
        mode3 = eng._enter_text("bulk", paste=True, backend=backend, use_ws=True)
        self.assertEqual(mode3, "paste")
        self.assertIn("Control+v", backend.combos)
        self.assertIn("bulk", backend.clips)

    def test_uinput_type_text_emits_sequential_events_with_delay(self) -> None:
        ui = UInputDevice()
        emitted: list[tuple[int, int, int]] = []
        sleeps: list[float] = []
        ui._ensure_open_locked = lambda: (99, 100)  # type: ignore[method-assign]
        ui._emit = lambda _fd, evs: emitted.extend(evs)  # type: ignore[method-assign]
        with patch("skydyve.backends.uinput.time.sleep", side_effect=lambda s: sleeps.append(s)):
            ui.type_text("A\nb", delay_ms=25)
        self.assertEqual(
            emitted,
            [
                (EV_KEY, KEY_CODES["Shift_L"], 1),
                (EV_KEY, KEY_CODES["a"], 1),
                (EV_KEY, KEY_CODES["a"], 0),
                (EV_KEY, KEY_CODES["Shift_L"], 0),
                (EV_KEY, KEY_CODES["Return"], 1),
                (EV_KEY, KEY_CODES["Return"], 0),
                (EV_KEY, KEY_CODES["b"], 1),
                (EV_KEY, KEY_CODES["b"], 0),
            ],
        )
        self.assertEqual(sleeps, [0.025, 0.025])

    def test_wayland_portal_mixed_ascii_and_unicode_types_sequentially(self) -> None:
        wp = WaylandPortalBackend()
        seq: list[tuple[str, Any]] = []
        fake_ui = MagicMock()
        fake_ui.type_char.side_effect = lambda ch: seq.append(("uinput", ch))
        wp._get_uinput = lambda: fake_ui  # type: ignore[method-assign]
        wp._notify_keysym = lambda sym, pressed: seq.append(("portal", sym, pressed)) if pressed else None  # type: ignore[method-assign]
        from contextlib import nullcontext

        wp.session_lease = lambda: nullcontext()  # type: ignore[method-assign]
        with patch("skydyve.backends.wayland_portal.time.sleep") as sleep_mock:
            wp.type_text("aé\n", delay_ms=12)
        self.assertEqual(seq[0], ("uinput", "a"))
        self.assertEqual(seq[1][0], "portal")
        self.assertEqual(seq[2], ("uinput", "\n"))
        fake_ui.type_text.assert_not_called()
        self.assertEqual(sleep_mock.call_count, 2)

    def test_x11_type_text_custom_delay_and_default(self) -> None:
        backend = X11Backend()
        captured: list[list[str]] = []
        with patch.object(backend, "_run_xdo", side_effect=lambda args: captured.append(args)):
            backend.type_text("-flag hello")
            backend.type_text("abc", delay_ms=20)
        self.assertEqual(
            captured,
            [
                ["type", "--clearmodifiers", "--delay", "8", "--", "-flag hello"],
                ["type", "--clearmodifiers", "--delay", "20", "--", "abc"],
            ],
        )

    def test_xsend_type_text_flushes_each_character_sequentially(self) -> None:
        fake_lib = MagicMock()
        fake_lib.XFlush.return_value = 1
        sleeps: list[float] = []
        with patch("skydyve.backends.x11._xopen_lib", return_value=(fake_lib, 123)), patch(
            "skydyve.backends.x11._keycode_for_keysym", return_value=38
        ), patch("skydyve.backends.x11._send_key_event", return_value=True), patch(
            "time.sleep", side_effect=lambda s: sleeps.append(s)
        ):
            res = xsend_type_text(0x100, "abc", delay_ms=15)
        self.assertTrue(res["ok"])
        self.assertTrue(res["sequential"])
        self.assertEqual(res["length"], 3)
        # 3 per-char flushes + 1 final flush
        self.assertEqual(fake_lib.XFlush.call_count, 4)
        self.assertEqual(sleeps, [0.015, 0.015])

    def test_atspi_set_node_text_verified_sequential_insert_and_fallback(self) -> None:
        node = _FakeEditableNode("")
        with patch("skydyve.a11y.tree.time.sleep") as sleep_mock:
            res = set_node_text_verified(node, "hey", clear=True, sequential=True, delay_ms=10)
        self.assertTrue(res["ok"])
        self.assertTrue(res["verified"])
        self.assertTrue(res["sequential"])
        self.assertEqual(node.ops, [("set", ""), ("insert", 0, "h"), ("insert", 1, "e"), ("insert", 2, "y")])
        self.assertEqual(sleep_mock.call_count, 2)

        # Append mode (clear=False)
        node2 = _FakeEditableNode("hi ")
        res2 = set_node_text_verified(node2, "ok", clear=False, sequential=True, delay_ms=0)
        self.assertTrue(res2["ok"])
        self.assertTrue(res2["verified"])
        self.assertEqual(node2.ops, [("insert", 3, "o"), ("insert", 4, "k")])
        self.assertEqual(node2.value, "hi ok")

        # Fallback when node exposes set_text_contents only (no insert_text)
        node3 = _FakeEditableNode("", supports_insert=False)
        res3 = set_node_text_verified(node3, "cat", clear=True, sequential=True, delay_ms=0)
        self.assertTrue(res3["ok"])
        self.assertTrue(res3["verified"])
        self.assertEqual(node3.ops, [("set", ""), ("set", "c"), ("set", "ca"), ("set", "cat")])

    def test_cdp_insert_text_and_fill_stream_sequentially(self) -> None:
        ws_list: list[_FakeWS] = []
        page = {
            "id": "t1",
            "type": "page",
            "title": "Test",
            "url": "https://example.test",
            "webSocketDebuggerUrl": "ws://127.0.0.1:9225/devtools/page/t1",
        }
        with tempfile.TemporaryDirectory() as tmp:
            mgr = BrowserManager(
                default_port=9225,
                profile_dir=Path(tmp),
                http_json=lambda url, **_k: [page] if "/json/list" in url else {"Browser": "Chrome/130"},
                ws_factory=lambda _u: (ws_list.append(_FakeWS()) or ws_list[-1]),
            )
            res = mgr.insert_text("hi\nthere\t!", tab_id="t1", delay_ms=0)
            self.assertTrue(res["ok"])
            self.assertTrue(res["sequential"])
            self.assertEqual(res["method"], "cdp-input-text")
            input_cmds = [c for c in ws_list[0].commands if c[0].startswith("Input.")]
            # h, i, Enter(down+up), t, h, e, r, e, Tab(down+up), !
            self.assertEqual(
                [(m, p.get("text") or p.get("key") or p.get("type")) for m, p in input_cmds],
                [
                    ("Input.insertText", "h"),
                    ("Input.insertText", "i"),
                    ("Input.dispatchKeyEvent", "\r"),
                    ("Input.dispatchKeyEvent", "Enter"),
                    ("Input.insertText", "t"),
                    ("Input.insertText", "h"),
                    ("Input.insertText", "e"),
                    ("Input.insertText", "r"),
                    ("Input.insertText", "e"),
                    ("Input.dispatchKeyEvent", "Tab"),
                    ("Input.dispatchKeyEvent", "Tab"),
                    ("Input.insertText", "!"),
                ],
            )

            before_fill = len(ws_list[-1].commands)
            res_fill = mgr.fill(selector="#box", text="ab", clear=True, tab_id="t1", sequential=True, delay_ms=0)
            self.assertTrue(res_fill["ok"])
            self.assertTrue(res_fill["sequential"])
            self.assertEqual(res_fill["method"], "cdp-fill")
            fill_inserts = [p["text"] for m, p in ws_list[-1].commands[before_fill:] if m == "Input.insertText"]
            self.assertEqual(fill_inserts, ["a", "b"])

    def test_compute_tool_timeout_scales_for_sequential_typing(self) -> None:
        long_txt = "x" * 2000
        self.assertGreater(compute_tool_timeout("type", {"text": long_txt, "delayMs": 30}), 85.0)
        self.assertEqual(compute_tool_timeout("type", {"text": long_txt, "paste": True, "delayMs": 30}), 60.0)


if __name__ == "__main__":
    unittest.main()
