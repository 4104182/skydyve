"""X11 fallback backend using xdotool, wmctrl, xclip, and ImageMagick import."""

from __future__ import annotations

import ctypes
from typing import Any

import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Callable

from PIL import Image

from skydyve.backends.base import BackendError, DesktopBackend
from skydyve.backends.keys import to_xdotool_combo
from skydyve.config import SCREENSHOTS_DIR, ensure_dirs

_XDO_BUTTONS = {
    "left": "1",
    "middle": "2",
    "right": "3",
}


class X11Backend(DesktopBackend):
    """Lean X11 desktop backend requiring zero portal prompts (also supports isolated Xvfb displays)."""

    session_type = "x11"

    def __init__(self, display: str | None = None) -> None:
        self.display = display
        self._connected = True

    def _env(self) -> dict[str, str] | None:
        if not self.display:
            return None
        env = dict(os.environ)
        env["DISPLAY"] = self.display
        env.pop("WAYLAND_DISPLAY", None)
        return env

    def connect(self, interactive: bool = False) -> dict[str, Any]:
        self._connected = bool(shutil.which("xdotool"))
        return self.status()

    def disconnect(self) -> None:
        pass

    def _screen_size(self) -> tuple[int, int] | None:
        if not shutil.which("xdotool"):
            return None
        proc = subprocess.run(
            ["xdotool", "getdisplaygeometry"],
            env=self._env(),
            capture_output=True,
            text=True,
            timeout=5,
        )
        if proc.returncode == 0:
            parts = proc.stdout.strip().split()
            if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                return int(parts[0]), int(parts[1])
        return None

    def status(self) -> dict[str, Any]:
        has_xdo = bool(shutil.which("xdotool"))
        size = self._screen_size()
        info: dict[str, Any] = {
            "connected": has_xdo,
            "sessionType": self.session_type,
            "display": self.display or os.environ.get("DISPLAY"),
            "inputBackend": "x11",
            "hasRestoreToken": False,
            "screenSize": list(size) if size else None,
            "xdotool": has_xdo,
            "wmctrl": bool(shutil.which("wmctrl")),
            "xclip": bool(shutil.which("xclip")),
            "import": bool(shutil.which("import")),
        }
        if not has_xdo:
            info["nextStep"] = "Install xdotool: sudo apt install xdotool"
        return info

    def _run_xdo(self, args: list[str]) -> None:
        if not shutil.which("xdotool"):
            raise BackendError("xdotool is not installed. Run: sudo apt install xdotool")
        proc = subprocess.run(
            ["xdotool", *args],
            env=self._env(),
            capture_output=True,
            text=True,
            timeout=10,
        )
        if proc.returncode != 0:
            raise BackendError(f"xdotool failed: {proc.stderr.strip()}")

    def pointer_move(self, x: float, y: float) -> None:
        self._run_xdo(["mousemove", "--sync", str(int(round(x))), str(int(round(y)))])

    def pointer_move_relative(self, dx: float, dy: float) -> None:
        self._run_xdo(["mousemove_relative", "--sync", "--", str(int(round(dx))), str(int(round(dy)))])

    def pointer_move_smooth(
        self,
        x: float,
        y: float,
        steps: int = 12,
        duration_ms: int = 180,
    ) -> None:
        x0, y0 = float(x), float(y)
        if shutil.which("xdotool"):
            proc = subprocess.run(
                ["xdotool", "getmouselocation", "--shell"],
                env=self._env(),
                capture_output=True,
                text=True,
                timeout=3,
            )
            if proc.returncode == 0:
                kv = dict(line.split("=", 1) for line in proc.stdout.splitlines() if "=" in line)
                try:
                    x0, y0 = float(kv["X"]), float(kv["Y"])
                except (KeyError, ValueError):
                    pass
        n = max(2, int(steps))
        delay = max(0.0, float(duration_ms) / 1000.0 / n)
        for i in range(1, n + 1):
            t = i / n
            self.pointer_move(x0 + (x - x0) * t, y0 + (y - y0) * t)
            if delay > 0:
                time.sleep(delay)

    def pointer_button(self, button: str, pressed: bool) -> None:
        btn = _XDO_BUTTONS.get(button.lower(), "1")
        self._run_xdo(["mousedown" if pressed else "mouseup", btn])

    def pointer_scroll(
        self,
        dx: float = 0.0,
        dy: float = 0.0,
        x: float | None = None,
        y: float | None = None,
    ) -> None:
        if x is not None and y is not None:
            self.pointer_move(x, y)
        if dy:
            btn = "5" if dy > 0 else "4"
            repeat = max(1, min(20, int(round(abs(dy) / 120.0)) or 1))
            self._run_xdo(["click", "--repeat", str(repeat), btn])
        if dx:
            btn = "7" if dx > 0 else "6"
            repeat = max(1, min(20, int(round(abs(dx) / 120.0)) or 1))
            self._run_xdo(["click", "--repeat", str(repeat), btn])

    def pointer_drag(
        self,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        button: str = "left",
        steps: int = 10,
    ) -> None:
        btn = _XDO_BUTTONS.get(button.lower(), "1")
        self.pointer_move(x1, y1)
        self._run_xdo(["mousedown", btn])
        try:
            n = max(2, steps)
            for i in range(1, n + 1):
                t = i / n
                self.pointer_move(x1 + (x2 - x1) * t, y1 + (y2 - y1) * t)
                time.sleep(0.015)
        finally:
            self._run_xdo(["mouseup", btn])

    def key_combo(self, combo: str) -> None:
        self._run_xdo(["key", "--clearmodifiers", to_xdotool_combo(combo)])

    def type_text(self, text: str, *, delay_ms: float | None = None) -> None:
        delay_str = "8" if delay_ms is None else str(max(0, int(round(delay_ms))))
        self._run_xdo(["type", "--clearmodifiers", "--delay", delay_str, "--", text])

    def screenshot(
        self,
        output_path: Path | None = None,
        region: tuple[int, int, int, int] | None = None,
        max_width: int | None = None,
    ) -> dict[str, Any]:
        ensure_dirs()
        target = Path(output_path) if output_path else SCREENSHOTS_DIR / f"shot-{int(time.time() * 1000)}.png"
        target.parent.mkdir(parents=True, exist_ok=True)
        raw_path = SCREENSHOTS_DIR / f"raw-{int(time.time() * 1000)}.png"

        if shutil.which("import"):
            proc = subprocess.run(
                ["import", "-window", "root", str(raw_path)],
                env=self._env(),
                capture_output=True,
                text=True,
                timeout=15,
            )
            if proc.returncode != 0:
                raise BackendError(f"import screenshot failed: {proc.stderr.strip()}")
        elif shutil.which("gnome-screenshot"):
            proc = subprocess.run(
                ["gnome-screenshot", "-f", str(raw_path)],
                env=self._env(),
                capture_output=True,
                text=True,
                timeout=15,
            )
            if proc.returncode != 0:
                raise BackendError(f"gnome-screenshot failed: {proc.stderr.strip()}")
        else:
            raise BackendError(
                "No X11 screenshot tool found. Install imagemagick or gnome-screenshot."
            )

        try:
            img = Image.open(raw_path).convert("RGB")
            raw_w, raw_h = img.size
            offset_x, offset_y = 0, 0
            if region is not None:
                rx, ry, rw, rh = region
                x1 = max(0, min(raw_w, int(rx)))
                y1 = max(0, min(raw_h, int(ry)))
                x2 = max(x1 + 1, min(raw_w, x1 + int(rw)))
                y2 = max(y1 + 1, min(raw_h, y1 + int(rh)))
                img = img.crop((x1, y1, x2, y2))
                offset_x, offset_y = x1, y1

            scale_x = 1.0
            scale_y = 1.0
            if max_width and img.size[0] > max_width:
                ratio = max_width / img.size[0]
                new_h = max(1, int(round(img.size[1] * ratio)))
                scale_x = max_width / img.size[0]
                scale_y = new_h / img.size[1]
                img = img.resize((int(max_width), new_h), Image.Resampling.LANCZOS)

            img.save(target, format="PNG", compress_level=1)
        finally:
            try:
                raw_path.unlink()
            except OSError:
                pass

        return {
            "path": str(target),
            "width": img.size[0],
            "height": img.size[1],
            "screenWidth": raw_w,
            "screenHeight": raw_h,
            "scaleX": scale_x,
            "scaleY": scale_y,
            "offsetX": offset_x,
            "offsetY": offset_y,
        }

    def clipboard_get(self) -> str:
        if not shutil.which("xclip"):
            raise BackendError("xclip is not installed. Run: sudo apt install xclip")
        proc = subprocess.run(
            ["xclip", "-selection", "clipboard", "-o"],
            env=self._env(),
            capture_output=True,
            text=True,
            timeout=5,
        )
        if proc.returncode != 0:
            return ""
        return proc.stdout

    def clipboard_set(self, text: str) -> None:
        if not shutil.which("xclip"):
            raise BackendError("xclip is not installed. Run: sudo apt install xclip")
        proc = subprocess.run(
            ["xclip", "-selection", "clipboard"],
            env=self._env(),
            input=text,
            text=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
        )
        if proc.returncode != 0:
            raise BackendError(f"xclip failed with exit code {proc.returncode}")

    def notify_handoff(
        self,
        handoff_id: str,
        message: str,
        on_continue: Callable[[], None],
    ) -> bool:
        try:
            subprocess.Popen(
                ["notify-send", "-i", "skydyve", "-u", "critical", "Skydyve — Action Required", message],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return True
        except OSError:
            return False


# ---------------------------------------------------------------------------
# Synthetic XSendEvent helper for X11/XWayland targets (never moves real cursor)
# ---------------------------------------------------------------------------

def _load_x11() -> Any:
    import ctypes
    import ctypes.util

    name = ctypes.util.find_library("X11") or "libX11.so.6"
    lib = ctypes.CDLL(name)
    return lib


class _XButtonEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int),
        ("serial", ctypes.c_ulong),
        ("send_event", ctypes.c_int),
        ("display", ctypes.c_void_p),
        ("window", ctypes.c_ulong),
        ("root", ctypes.c_ulong),
        ("subwindow", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
        ("x", ctypes.c_int),
        ("y", ctypes.c_int),
        ("x_root", ctypes.c_int),
        ("y_root", ctypes.c_int),
        ("state", ctypes.c_uint),
        ("button", ctypes.c_uint),
        ("same_screen", ctypes.c_int),
    ]


class _XKeyEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int),
        ("serial", ctypes.c_ulong),
        ("send_event", ctypes.c_int),
        ("display", ctypes.c_void_p),
        ("window", ctypes.c_ulong),
        ("root", ctypes.c_ulong),
        ("subwindow", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
        ("x", ctypes.c_int),
        ("y", ctypes.c_int),
        ("x_root", ctypes.c_int),
        ("y_root", ctypes.c_int),
        ("state", ctypes.c_uint),
        ("keycode", ctypes.c_uint),
        ("same_screen", ctypes.c_int),
    ]


class _XMotionEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int),
        ("serial", ctypes.c_ulong),
        ("send_event", ctypes.c_int),
        ("display", ctypes.c_void_p),
        ("window", ctypes.c_ulong),
        ("root", ctypes.c_ulong),
        ("subwindow", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
        ("x", ctypes.c_int),
        ("y", ctypes.c_int),
        ("x_root", ctypes.c_int),
        ("y_root", ctypes.c_int),
        ("state", ctypes.c_uint),
        ("is_hint", ctypes.c_char),
        ("same_screen", ctypes.c_int),
    ]


class _XEvent(ctypes.Union):
    _fields_ = [
        ("type", ctypes.c_int),
        ("xbutton", _XButtonEvent),
        ("xkey", _XKeyEvent),
        ("xmotion", _XMotionEvent),
        ("pad", ctypes.c_long * 24),
    ]


def build_button_event(
    window_id: int,
    *,
    x: int,
    y: int,
    button: int = 1,
    press: bool = True,
    state: int = 0,
    root_x: int | None = None,
    root_y: int | None = None,
) -> bytes:
    """Build raw XButtonEvent bytes for a synthetic target-window click."""
    ev = _XButtonEvent()
    ev.type = 4 if press else 5  # ButtonPress / ButtonRelease
    ev.display = None
    ev.window = int(window_id)
    ev.root = 0
    ev.subwindow = 0
    ev.time = 0
    ev.x = int(x)
    ev.y = int(y)
    ev.x_root = int(root_x if root_x is not None else x)
    ev.y_root = int(root_y if root_y is not None else y)
    ev.state = int(state)
    ev.button = int(button)
    ev.same_screen = 1
    return bytes(ev)


def xsend_button_click(
    window_id: int,
    x: int,
    y: int,
    *,
    button: int = 1,
    display_name: str | None = None,
) -> dict[str, Any]:
    """Send synthetic ButtonPress/Release directly to an X11 window via XSendEvent.

    Never moves the real pointer and never focuses/raises the target. Requires libX11.
    """
    g = _xopen_lib(display_name)
    if g is None:
        return {"ok": False, "method": "xsend-event", "error": "libX11/XOpenDisplay unavailable"}
    lib, dpy = g
    try:
        win = int(window_id, 0) if isinstance(window_id, str) else int(window_id)
        state = 1 << (7 + int(button))
        ok = _send_button(lib, dpy, win, int(x), int(y), int(button), True, 0)
        ok = _send_button(lib, dpy, win, int(x), int(y), int(button), False, state) and ok
        lib.XFlush(dpy)
        return {"ok": bool(ok), "method": "xsend-event", "window": win, "x": int(x), "y": int(y), "button": int(button)}
    except Exception as exc:
        return {"ok": False, "method": "xsend-event", "error": str(exc)}
    finally:
        try:
            lib.XCloseDisplay(dpy)
        except Exception:
            pass


def _xopen_lib(display_name: str | None = None) -> tuple[Any, Any] | None:
    """Open the configured X display and configure Xlib function signatures."""
    try:
        lib = _load_x11()
    except Exception:
        return None
    lib.XOpenDisplay.argtypes = [ctypes.c_char_p]
    lib.XOpenDisplay.restype = ctypes.c_void_p
    lib.XSendEvent.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_long, ctypes.c_void_p]
    lib.XSendEvent.restype = ctypes.c_int
    lib.XFlush.argtypes = [ctypes.c_void_p]
    lib.XCloseDisplay.argtypes = [ctypes.c_void_p]
    lib.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lib.XSync.restype = ctypes.c_int
    dpy = lib.XOpenDisplay(display_name.encode() if display_name else None)
    if not dpy:
        return None
    return lib, dpy


def _xsend_event(lib: Any, dpy: Any, win: int, event_u: _XEvent, mask: int = 0) -> bool:
    try:
        rc = lib.XSendEvent(dpy, int(win), 1, int(mask), ctypes.byref(event_u))
        return bool(rc)
    except Exception:
        return False


def _keycode_for_keysym(lib: Any, dpy: Any, keysym: int) -> int:
    try:
        lib.XKeysymToKeycode.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        lib.XKeysymToKeycode.restype = ctypes.c_uint
        return int(lib.XKeysymToKeycode(dpy, int(keysym)) or 0)
    except Exception:
        return 0


_MODIFIER_MASKS = {
    "Control_L": 1 << 2,
    "Control_R": 1 << 2,
    "Shift_L": 1 << 0,
    "Shift_R": 1 << 0,
    "Alt_L": 1 << 3,
    "Alt_R": 1 << 3,
    "Super_L": 1 << 6,
    "Super_R": 1 << 6,
    "Meta_L": 1 << 6,
    "Meta_R": 1 << 6,
}


def _send_key_event(lib: Any, dpy: Any, win: int, keycode: int, press: bool, state: int) -> bool:
    ev = _XKeyEvent()
    ev.type = 2 if press else 3  # KeyPress / KeyRelease
    ev.serial = 0
    ev.send_event = 1
    ev.display = dpy
    ev.window = int(win)
    ev.root = 0
    ev.subwindow = 0
    ev.time = 0
    ev.x = 0
    ev.y = 0
    ev.x_root = 0
    ev.y_root = 0
    ev.state = int(state)
    ev.keycode = int(keycode)
    ev.same_screen = 1
    u = _XEvent()
    u.xkey = ev
    return _xsend_event(lib, dpy, win, u, (1 << 0) if press else (1 << 1))


def xsend_key_combo(
    window_id: int,
    combo: str,
    *,
    display_name: str | None = None,
) -> dict[str, Any]:
    """Send a key combo to an X11/XWayland window via XSendEvent (no real focus/pointer)."""
    try:
        from skydyve.backends.keys import parse_key_combo, resolve_keysym, char_to_keysym
    except Exception as exc:
        return {"ok": False, "method": "xsend-event", "error": str(exc)}
    try:
        modifiers, key = parse_key_combo(combo)
        if len(key) == 1 and key not in ("+",):
            keysym = char_to_keysym(key)
        else:
            keysym = resolve_keysym(key)
        mod_keysyms = [(m, resolve_keysym(m)) for m in modifiers]
    except Exception as exc:
        return {"ok": False, "method": "xsend-event", "error": f"key parse failed: {exc}"}
    g = _xopen_lib(display_name)
    if g is None:
        return {"ok": False, "method": "xsend-event", "error": "libX11/XOpenDisplay unavailable"}
    lib, dpy = g
    try:
        win = int(window_id, 0) if isinstance(window_id, str) else int(window_id)
        mod_codes: list[tuple[int, int]] = []
        for mod, sym in mod_keysyms:
            code = _keycode_for_keysym(lib, dpy, sym)
            if not code:
                return {"ok": False, "method": "xsend-event", "error": f"no keycode for modifier {mod}"}
            mod_codes.append((code, _MODIFIER_MASKS.get(mod, 0)))
        code = _keycode_for_keysym(lib, dpy, keysym)
        if not code:
            return {"ok": False, "method": "xsend-event", "error": f"no keycode for key {key!r}"}
        state = 0
        ok = True
        for mcode, mask in mod_codes:
            ok = _send_key_event(lib, dpy, win, mcode, True, state) and ok
            state |= mask
        ok = _send_key_event(lib, dpy, win, code, True, state) and ok
        ok = _send_key_event(lib, dpy, win, code, False, state) and ok
        for mcode, mask in reversed(mod_codes):
            state &= ~mask
            ok = _send_key_event(lib, dpy, win, mcode, False, state) and ok
        lib.XFlush(dpy)
        return {"ok": bool(ok), "method": "xsend-event", "window": win, "combo": combo}
    except Exception as exc:
        return {"ok": False, "method": "xsend-event", "error": str(exc)}
    finally:
        try:
            lib.XCloseDisplay(dpy)
        except Exception:
            pass


def xsend_type_text(
    window_id: int,
    text: str,
    *,
    display_name: str | None = None,
    delay_ms: float = 20.0,
) -> dict[str, Any]:
    """Send literal text sequentially as key press/release pairs via XSendEvent."""
    import time

    try:
        from skydyve.backends.keys import char_to_keysym
    except Exception as exc:
        return {"ok": False, "method": "xsend-event", "error": str(exc)}
    g = _xopen_lib(display_name)
    if g is None:
        return {"ok": False, "method": "xsend-event", "error": "libX11/XOpenDisplay unavailable"}
    lib, dpy = g
    try:
        win = int(window_id, 0) if isinstance(window_id, str) else int(window_id)
        payload = str(text)
        total = len(payload)
        sleep_s = max(0.0, float(delay_ms)) / 1000.0
        ok = True
        sent = 0
        shift_code = _keycode_for_keysym(lib, dpy, 0xFFE1)  # Shift_L
        need_shift_chars = set('~!@#$%^&*()_+{}|:"<>?')
        for idx, ch in enumerate(payload):
            sym = char_to_keysym(ch)
            code = _keycode_for_keysym(lib, dpy, sym)
            if not code:
                return {"ok": False, "method": "xsend-event", "error": f"no keycode for {ch!r}"}
            shift = ch.isupper() or ch in need_shift_chars
            state = (1 << 0) if shift else 0
            if shift and shift_code:
                ok = _send_key_event(lib, dpy, win, shift_code, True, 0) and ok
            ok = _send_key_event(lib, dpy, win, code, True, state) and ok
            ok = _send_key_event(lib, dpy, win, code, False, state) and ok
            if shift and shift_code:
                ok = _send_key_event(lib, dpy, win, shift_code, False, 0) and ok
            lib.XFlush(dpy)
            sent += 1
            if not ok:
                break
            if sleep_s > 0 and idx + 1 < total:
                time.sleep(sleep_s)
        lib.XFlush(dpy)
        return {"ok": bool(ok), "method": "xsend-event", "window": win, "length": sent, "sequential": True}
    except Exception as exc:
        return {"ok": False, "method": "xsend-event", "error": str(exc)}
    finally:
        try:
            lib.XCloseDisplay(dpy)
        except Exception:
            pass


def _send_button(lib: Any, dpy: Any, win: int, x: int, y: int, button: int, press: bool, state: int = 0) -> bool:
    ev = _XButtonEvent()
    ev.type = 4 if press else 5
    ev.serial = 0
    ev.send_event = 1
    ev.display = dpy
    ev.window = int(win)
    ev.root = 0
    ev.subwindow = 0
    ev.time = 0
    ev.x = int(x)
    ev.y = int(y)
    ev.x_root = int(x)
    ev.y_root = int(y)
    ev.state = int(state)
    ev.button = int(button)
    ev.same_screen = 1
    u = _XEvent()
    u.xbutton = ev
    # XSendEvent event_mask selects the event class, not the held button state.
    return _xsend_event(lib, dpy, win, u, (1 << 2) if press else (1 << 3))


def xsend_scroll(
    window_id: int,
    *,
    x: int,
    y: int,
    dx: float = 0.0,
    dy: float = 0.0,
    display_name: str | None = None,
) -> dict[str, Any]:
    """Send synthetic wheel scroll events directly to a window via XSendEvent."""
    g = _xopen_lib(display_name)
    if g is None:
        return {"ok": False, "method": "xsend-event", "error": "libX11/XOpenDisplay unavailable"}
    lib, dpy = g
    try:
        win = int(window_id, 0) if isinstance(window_id, str) else int(window_id)
        clicks_y = int(round(abs(float(dy)) / 120.0)) if dy else 0
        clicks_x = int(round(abs(float(dx)) / 120.0)) if dx else 0
        if dy and clicks_y == 0:
            clicks_y = 1
        if dx and clicks_x == 0:
            clicks_x = 1
        vbutton = 4 if dy < 0 else 5
        hbutton = 6 if dx < 0 else 7
        ok = True
        for _ in range(clicks_y):
            ok = _send_button(lib, dpy, win, int(x), int(y), vbutton, True) and ok
            ok = _send_button(lib, dpy, win, int(x), int(y), vbutton, False) and ok
        for _ in range(clicks_x):
            ok = _send_button(lib, dpy, win, int(x), int(y), hbutton, True) and ok
            ok = _send_button(lib, dpy, win, int(x), int(y), hbutton, False) and ok
        lib.XFlush(dpy)
        return {"ok": bool(ok), "method": "xsend-event", "window": win, "x": int(x), "y": int(y), "dx": float(dx), "dy": float(dy)}
    except Exception as exc:
        return {"ok": False, "method": "xsend-event", "error": str(exc)}
    finally:
        try:
            lib.XCloseDisplay(dpy)
        except Exception:
            pass


def xsend_motion(
    window_id: int,
    *,
    x: int,
    y: int,
    state: int = 0,
    display_name: str | None = None,
) -> dict[str, Any]:
    """Send a synthetic MotionNotify event directly to a window via XSendEvent."""
    g = _xopen_lib(display_name)
    if g is None:
        return {"ok": False, "method": "xsend-event", "error": "libX11/XOpenDisplay unavailable"}
    lib, dpy = g
    try:
        win = int(window_id, 0) if isinstance(window_id, str) else int(window_id)
        ev = _XMotionEvent()
        ev.type = 6  # MotionNotify
        ev.serial = 0
        ev.send_event = 1
        ev.display = dpy
        ev.window = win
        ev.root = 0
        ev.subwindow = 0
        ev.time = 0
        ev.x = int(x)
        ev.y = int(y)
        ev.x_root = int(x)
        ev.y_root = int(y)
        ev.state = int(state)
        ev.is_hint = b"\x00"
        ev.same_screen = 1
        u = _XEvent()
        u.xmotion = ev
        ok = _xsend_event(lib, dpy, win, u, (1 << 6) | ((1 << 8) if (int(state) & (1 << 8)) else 0))
        lib.XFlush(dpy)
        return {"ok": bool(ok), "method": "xsend-event", "window": win, "x": int(x), "y": int(y)}
    except Exception as exc:
        return {"ok": False, "method": "xsend-event", "error": str(exc)}
    finally:
        try:
            lib.XCloseDisplay(dpy)
        except Exception:
            pass


def xsend_drag(
    window_id: int,
    *,
    x1: int,
    y1: int,
    x2: int,
    y2: int,
    button: int = 1,
    steps: int = 8,
    display_name: str | None = None,
) -> dict[str, Any]:
    """Send a synthetic press-motion-release drag directly to a window."""
    g = _xopen_lib(display_name)
    if g is None:
        return {"ok": False, "method": "xsend-event", "error": "libX11/XOpenDisplay unavailable"}
    lib, dpy = g
    try:
        win = int(window_id, 0) if isinstance(window_id, str) else int(window_id)
        state = 1 << (7 + int(button))  # Button1Mask..Button5Mask
        ok = _send_button(lib, dpy, win, int(x1), int(y1), int(button), True, 0)
        n = max(1, int(steps))
        for i in range(1, n + 1):
            t = i / n
            mx = int(round(x1 + (x2 - x1) * t))
            my = int(round(y1 + (y2 - y1) * t))
            ev = _XMotionEvent()
            ev.type = 6
            ev.send_event = 1
            ev.display = dpy
            ev.window = win
            ev.x = mx
            ev.y = my
            ev.x_root = mx
            ev.y_root = my
            ev.state = state
            ev.same_screen = 1
            u = _XEvent()
            u.xmotion = ev
            ok = _xsend_event(lib, dpy, win, u, 0) and ok
            time.sleep(0.005)
        ok = _send_button(lib, dpy, win, int(x2), int(y2), int(button), False, state) and ok
        lib.XFlush(dpy)
        return {"ok": bool(ok), "method": "xsend-event", "window": win, "from": [int(x1), int(y1)], "to": [int(x2), int(y2)], "button": int(button)}
    except Exception as exc:
        return {"ok": False, "method": "xsend-event", "error": str(exc)}
    finally:
        try:
            lib.XCloseDisplay(dpy)
        except Exception:
            pass
