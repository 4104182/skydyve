"""Pure-stdlib Linux kernel /dev/uinput virtual HID keyboard and pointer backend."""

from __future__ import annotations

import fcntl
import os
import struct
import threading
import time
from typing import Any

from skydyve.backends.keys import parse_key_combo

UINPUT_PATH = "/dev/uinput"

# Linux asm-generic ioctl encoding
_IOC_NRBITS = 8
_IOC_TYPEBITS = 8
_IOC_SIZEBITS = 14
_IOC_NRSHIFT = 0
_IOC_TYPESHIFT = _IOC_NRSHIFT + _IOC_NRBITS
_IOC_SIZESHIFT = _IOC_TYPESHIFT + _IOC_TYPEBITS
_IOC_DIRSHIFT = _IOC_SIZESHIFT + _IOC_SIZEBITS
_IOC_NONE = 0
_IOC_WRITE = 1


def _ioc(direction: int, ioc_type: int, nr: int, size: int) -> int:
    return (
        (direction << _IOC_DIRSHIFT)
        | (ioc_type << _IOC_TYPESHIFT)
        | (nr << _IOC_NRSHIFT)
        | (size << _IOC_SIZESHIFT)
    )


def _io(ioc_type: int, nr: int) -> int:
    return _ioc(_IOC_NONE, ioc_type, nr, 0)


def _iow(ioc_type: int, nr: int, size: int) -> int:
    return _ioc(_IOC_WRITE, ioc_type, nr, size)


_UINPUT_BASE = ord("U")
UINPUT_SETUP_SIZE = 92  # struct uinput_setup: HHHH + 80s + I
UINPUT_ABS_SETUP_SIZE = 28  # struct uinput_abs_setup: H2x + iiiiii
_INT_SIZE = struct.calcsize("i")

UI_DEV_CREATE = _io(_UINPUT_BASE, 1)
UI_DEV_DESTROY = _io(_UINPUT_BASE, 2)
UI_DEV_SETUP = _iow(_UINPUT_BASE, 3, UINPUT_SETUP_SIZE)
UI_ABS_SETUP = _iow(_UINPUT_BASE, 4, UINPUT_ABS_SETUP_SIZE)
UI_SET_EVBIT = _iow(_UINPUT_BASE, 100, _INT_SIZE)
UI_SET_KEYBIT = _iow(_UINPUT_BASE, 101, _INT_SIZE)
UI_SET_RELBIT = _iow(_UINPUT_BASE, 102, _INT_SIZE)
UI_SET_ABSBIT = _iow(_UINPUT_BASE, 103, _INT_SIZE)
UI_SET_PROPBIT = _iow(_UINPUT_BASE, 110, _INT_SIZE)

BUS_VIRTUAL = 0x06
EV_SYN = 0x00
EV_KEY = 0x01
EV_REL = 0x02
EV_ABS = 0x03
SYN_REPORT = 0

REL_X = 0x00
REL_Y = 0x01
REL_HWHEEL = 0x06
REL_WHEEL = 0x08

ABS_X = 0x00
ABS_Y = 0x01
ABS_MAX = 32767
INPUT_PROP_DIRECT = 0x01

BTN_LEFT = 0x110
BTN_RIGHT = 0x111
BTN_MIDDLE = 0x112

_BUTTON_MAP: dict[str, int] = {
    "left": BTN_LEFT,
    "right": BTN_RIGHT,
    "middle": BTN_MIDDLE,
}

# Standard Linux evdev KEY_* codes (from linux/input-event-codes.h)
KEY_CODES: dict[str, int] = {
    "Escape": 1,
    "1": 2, "2": 3, "3": 4, "4": 5, "5": 6, "6": 7, "7": 8, "8": 9, "9": 10, "0": 11,
    "minus": 12, "equal": 13, "BackSpace": 14, "Tab": 15,
    "q": 16, "w": 17, "e": 18, "r": 19, "t": 20, "y": 21, "u": 22, "i": 23, "o": 24, "p": 25,
    "bracketleft": 26, "bracketright": 27, "Return": 28, "Control_L": 29,
    "a": 30, "s": 31, "d": 32, "f": 33, "g": 34, "h": 35, "j": 36, "k": 37, "l": 38,
    "semicolon": 39, "apostrophe": 40, "grave": 41, "Shift_L": 42, "backslash": 43,
    "z": 44, "x": 45, "c": 46, "v": 47, "b": 48, "n": 49, "m": 50,
    "comma": 51, "period": 52, "slash": 53, "Shift_R": 54,
    "Alt_L": 56, "space": 57, "Caps_Lock": 58,
    "F1": 59, "F2": 60, "F3": 61, "F4": 62, "F5": 63, "F6": 64,
    "F7": 65, "F8": 66, "F9": 67, "F10": 68, "Num_Lock": 69,
    "F11": 87, "F12": 88,
    "Control_R": 97, "Print": 99, "Alt_R": 100,
    "Home": 102, "Up": 103, "Page_Up": 104, "Left": 105, "Right": 106,
    "End": 107, "Down": 108, "Page_Down": 109, "Insert": 110, "Delete": 111,
    "Super_L": 125, "Super_R": 126, "Menu": 139,
}

# Punctuation & shifted ASCII -> (base_key_name, needs_shift)
_CHAR_MAP: dict[str, tuple[str, bool]] = {
    "\n": ("Return", False),
    "\r": ("Return", False),
    "\t": ("Tab", False),
    " ": ("space", False),
    "-": ("minus", False),
    "_": ("minus", True),
    "=": ("equal", False),
    "+": ("equal", True),
    "[": ("bracketleft", False),
    "{": ("bracketleft", True),
    "]": ("bracketright", False),
    "}": ("bracketright", True),
    "\\": ("backslash", False),
    "|": ("backslash", True),
    ";": ("semicolon", False),
    ":": ("semicolon", True),
    "'": ("apostrophe", False),
    '"': ("apostrophe", True),
    "`": ("grave", False),
    "~": ("grave", True),
    ",": ("comma", False),
    "<": ("comma", True),
    ".": ("period", False),
    ">": ("period", True),
    "/": ("slash", False),
    "?": ("slash", True),
    "!": ("1", True),
    "@": ("2", True),
    "#": ("3", True),
    "$": ("4", True),
    "%": ("5", True),
    "^": ("6", True),
    "&": ("7", True),
    "*": ("8", True),
    "(": ("9", True),
    ")": ("0", True),
}

_ALL_KEY_CODES = sorted(set(KEY_CODES.values()))


def uinput_available(path: str = UINPUT_PATH) -> bool:
    """Return True if /dev/uinput exists and is readable/writable by the current user."""
    return os.path.exists(path) and os.access(path, os.R_OK | os.W_OK)


def encode_input_event(ev_type: int, code: int, value: int) -> bytes:
    """Encode a Linux struct input_event."""
    return struct.pack("llHHi", 0, 0, int(ev_type), int(code), int(value))


def encode_uinput_setup(name: str, vendor: int = 0x534B, product: int = 0x4C4E, version: int = 1) -> bytes:
    """Encode struct uinput_setup (92 bytes)."""
    raw_name = name.encode("utf-8")[:79].ljust(80, b"\x00")
    return struct.pack("HHHH80sI", BUS_VIRTUAL, vendor, product, version, raw_name, 0)


def encode_uinput_abs_setup(code: int, maximum: int = ABS_MAX, minimum: int = 0) -> bytes:
    """Encode struct uinput_abs_setup (28 bytes)."""
    return struct.pack("H2xiiiiii", int(code), 0, int(minimum), int(maximum), 0, 0, 0)


def resolve_evdev_key(key_name: str) -> tuple[int, bool]:
    """Resolve a normalized key name or single ASCII char to (evdev_keycode, needs_shift)."""
    if key_name == "plus":
        return KEY_CODES["equal"], True
    if key_name in KEY_CODES:
        return KEY_CODES[key_name], False
    if key_name in _CHAR_MAP:
        base, shift = _CHAR_MAP[key_name]
        return KEY_CODES[base], shift
    if len(key_name) == 1:
        low = key_name.lower()
        if low in KEY_CODES:
            return KEY_CODES[low], key_name.isupper()
    raise ValueError(f"Unsupported evdev key: {key_name!r}")


def can_type_ascii(text: str) -> bool:
    """Return True if every character in `text` maps cleanly to a US-layout evdev key."""
    for ch in text:
        try:
            resolve_evdev_key(ch)
        except ValueError:
            return False
    return True


def _abs_coord(coord: float, screen_dim: int) -> int:
    dim = max(1, int(screen_dim))
    clamped = max(0.0, min(float(dim - 1), float(coord)))
    return int(round((clamped / max(1.0, float(dim - 1))) * ABS_MAX))


class UInputDevice:
    """Virtual HID keyboard + relative mouse + direct absolute pointer via /dev/uinput."""

    def __init__(self, path: str = UINPUT_PATH, setup_delay: float = 0.08) -> None:
        self._path = path
        self._setup_delay = setup_delay
        self._lock = threading.Lock()
        self._kbd_rel_fd: int | None = None
        self._abs_fd: int | None = None
        self._last_abs_pos: tuple[float, float] = (0.0, 0.0)

    def _ensure_open_locked(self) -> tuple[int, int]:
        if self._kbd_rel_fd is not None and self._abs_fd is not None:
            return self._kbd_rel_fd, self._abs_fd

        kbd_fd = os.open(self._path, os.O_WRONLY | os.O_NONBLOCK)
        abs_fd: int | None = None
        try:
            # Device 1: keyboard + relative mouse + scroll wheel
            fcntl.ioctl(kbd_fd, UI_SET_EVBIT, EV_KEY)
            for code in _ALL_KEY_CODES:
                fcntl.ioctl(kbd_fd, UI_SET_KEYBIT, code)
            for btn in _BUTTON_MAP.values():
                fcntl.ioctl(kbd_fd, UI_SET_KEYBIT, btn)
            fcntl.ioctl(kbd_fd, UI_SET_EVBIT, EV_REL)
            for rel in (REL_X, REL_Y, REL_WHEEL, REL_HWHEEL):
                fcntl.ioctl(kbd_fd, UI_SET_RELBIT, rel)
            fcntl.ioctl(kbd_fd, UI_DEV_SETUP, encode_uinput_setup("Skydyve Virtual Keyboard & Mouse"))
            fcntl.ioctl(kbd_fd, UI_DEV_CREATE)

            # Device 2: direct absolute pointer for pixel-accurate moves across Wayland & X11
            abs_fd = os.open(self._path, os.O_WRONLY | os.O_NONBLOCK)
            fcntl.ioctl(abs_fd, UI_SET_EVBIT, EV_KEY)
            for btn in _BUTTON_MAP.values():
                fcntl.ioctl(abs_fd, UI_SET_KEYBIT, btn)
            fcntl.ioctl(abs_fd, UI_SET_EVBIT, EV_ABS)
            fcntl.ioctl(abs_fd, UI_SET_PROPBIT, INPUT_PROP_DIRECT)
            fcntl.ioctl(abs_fd, UI_SET_ABSBIT, ABS_X)
            fcntl.ioctl(abs_fd, UI_SET_ABSBIT, ABS_Y)
            fcntl.ioctl(abs_fd, UI_ABS_SETUP, encode_uinput_abs_setup(ABS_X, ABS_MAX))
            fcntl.ioctl(abs_fd, UI_ABS_SETUP, encode_uinput_abs_setup(ABS_Y, ABS_MAX))
            fcntl.ioctl(abs_fd, UI_DEV_SETUP, encode_uinput_setup("Skydyve Virtual Pointer", product=0x4C4F))
            fcntl.ioctl(abs_fd, UI_DEV_CREATE)

            self._kbd_rel_fd = kbd_fd
            self._abs_fd = abs_fd
            if self._setup_delay > 0:
                time.sleep(self._setup_delay)
            return kbd_fd, abs_fd
        except BaseException:
            for fd in (abs_fd, kbd_fd):
                if fd is not None:
                    try:
                        fcntl.ioctl(fd, UI_DEV_DESTROY)
                    except OSError:
                        pass
                    try:
                        os.close(fd)
                    except OSError:
                        pass
            raise

    @staticmethod
    def _emit(fd: int, events: list[tuple[int, int, int]]) -> None:
        buf = b"".join(encode_input_event(t, c, v) for t, c, v in events)
        buf += encode_input_event(EV_SYN, SYN_REPORT, 0)
        os.write(fd, buf)

    def move_abs(self, x: float, y: float, screen_w: int, screen_h: int) -> None:
        with self._lock:
            _, abs_fd = self._ensure_open_locked()
            self._move_abs_locked(abs_fd, x, y, screen_w, screen_h)

    def _move_abs_locked(self, abs_fd: int, x: float, y: float, screen_w: int, screen_h: int) -> None:
        ax = _abs_coord(x, screen_w)
        ay = _abs_coord(y, screen_h)
        self._emit(abs_fd, [(EV_ABS, ABS_X, ax), (EV_ABS, ABS_Y, ay)])
        self._last_abs_pos = (float(x), float(y))

    def move_rel(self, dx: float, dy: float) -> None:
        with self._lock:
            kbd_fd, _ = self._ensure_open_locked()
            ix, iy = int(round(dx)), int(round(dy))
            events: list[tuple[int, int, int]] = []
            if ix:
                events.append((EV_REL, REL_X, ix))
            if iy:
                events.append((EV_REL, REL_Y, iy))
            if events:
                self._emit(kbd_fd, events)
                self._last_abs_pos = (self._last_abs_pos[0] + ix, self._last_abs_pos[1] + iy)

    def move_smooth(
        self,
        x: float,
        y: float,
        screen_w: int,
        screen_h: int,
        steps: int = 12,
        duration_ms: int = 180,
    ) -> None:
        with self._lock:
            _, abs_fd = self._ensure_open_locked()
            x0, y0 = self._last_abs_pos
            n = max(2, int(steps))
            delay = max(0.0, float(duration_ms) / 1000.0 / n)
            for i in range(1, n + 1):
                t = i / n
                self._move_abs_locked(abs_fd, x0 + (x - x0) * t, y0 + (y - y0) * t, screen_w, screen_h)
                if delay > 0:
                    time.sleep(delay)

    def button(self, button: str, pressed: bool) -> None:
        with self._lock:
            _, abs_fd = self._ensure_open_locked()
            code = _BUTTON_MAP.get(button.lower(), BTN_LEFT)
            self._emit(abs_fd, [(EV_KEY, code, 1 if pressed else 0)])

    def click(
        self,
        x: float | None,
        y: float | None,
        screen_w: int,
        screen_h: int,
        button: str = "left",
        count: int = 1,
    ) -> None:
        with self._lock:
            _, abs_fd = self._ensure_open_locked()
            if x is not None and y is not None:
                self._move_abs_locked(abs_fd, x, y, screen_w, screen_h)
                time.sleep(0.005)
            code = _BUTTON_MAP.get(button.lower(), BTN_LEFT)
            for _ in range(max(1, int(count))):
                self._emit(abs_fd, [(EV_KEY, code, 1)])
                time.sleep(0.005)
                self._emit(abs_fd, [(EV_KEY, code, 0)])
                time.sleep(0.005)

    def scroll(
        self,
        dx: float = 0.0,
        dy: float = 0.0,
        x: float | None = None,
        y: float | None = None,
        screen_w: int = 1920,
        screen_h: int = 1080,
    ) -> None:
        with self._lock:
            kbd_fd, abs_fd = self._ensure_open_locked()
            if x is not None and y is not None:
                self._move_abs_locked(abs_fd, x, y, screen_w, screen_h)
                time.sleep(0.005)
            events: list[tuple[int, int, int]] = []
            if dy:
                # Linux REL_WHEEL: positive scrolls up, negative scrolls down
                steps = int(round(dy / 120.0)) if abs(dy) >= 120 else (1 if dy > 0 else -1)
                events.append((EV_REL, REL_WHEEL, -steps))
            if dx:
                steps = int(round(dx / 120.0)) if abs(dx) >= 120 else (1 if dx > 0 else -1)
                events.append((EV_REL, REL_HWHEEL, steps))
            if events:
                self._emit(kbd_fd, events)

    def drag(
        self,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        screen_w: int,
        screen_h: int,
        button: str = "left",
        steps: int = 10,
    ) -> None:
        with self._lock:
            _, abs_fd = self._ensure_open_locked()
            code = _BUTTON_MAP.get(button.lower(), BTN_LEFT)
            self._move_abs_locked(abs_fd, x1, y1, screen_w, screen_h)
            time.sleep(0.01)
            self._emit(abs_fd, [(EV_KEY, code, 1)])
            try:
                n = max(2, int(steps))
                for i in range(1, n + 1):
                    t = i / n
                    self._move_abs_locked(
                        abs_fd,
                        x1 + (x2 - x1) * t,
                        y1 + (y2 - y1) * t,
                        screen_w,
                        screen_h,
                    )
                    time.sleep(0.012)
            finally:
                self._emit(abs_fd, [(EV_KEY, code, 0)])

    def key_combo(self, combo: str) -> None:
        modifiers, main_key = parse_key_combo(combo)
        mod_codes = [resolve_evdev_key(m)[0] for m in modifiers]
        key_code, needs_shift = resolve_evdev_key(main_key)
        shift_code = KEY_CODES["Shift_L"]
        if needs_shift and shift_code not in mod_codes and KEY_CODES["Shift_R"] not in mod_codes:
            mod_codes.append(shift_code)

        with self._lock:
            kbd_fd, _ = self._ensure_open_locked()
            for code in mod_codes:
                self._emit(kbd_fd, [(EV_KEY, code, 1)])
            try:
                self._emit(kbd_fd, [(EV_KEY, key_code, 1)])
                time.sleep(0.004)
                self._emit(kbd_fd, [(EV_KEY, key_code, 0)])
            finally:
                for code in reversed(mod_codes):
                    self._emit(kbd_fd, [(EV_KEY, code, 0)])

    def type_char(self, ch: str) -> None:
        """Emit a single ASCII character press/release sequentially over uinput."""
        with self._lock:
            kbd_fd, _ = self._ensure_open_locked()
            shift_code = KEY_CODES["Shift_L"]
            code, needs_shift = resolve_evdev_key(ch)
            if needs_shift:
                self._emit(kbd_fd, [(EV_KEY, shift_code, 1)])
            try:
                self._emit(kbd_fd, [(EV_KEY, code, 1)])
                self._emit(kbd_fd, [(EV_KEY, code, 0)])
            finally:
                if needs_shift:
                    self._emit(kbd_fd, [(EV_KEY, shift_code, 0)])

    def type_text(self, text: str, *, delay_ms: float | None = None) -> None:
        d_ms = 20.0 if delay_ms is None else max(0.0, float(delay_ms))
        sleep_s = d_ms / 1000.0
        payload = str(text)
        total = len(payload)
        with self._lock:
            kbd_fd, _ = self._ensure_open_locked()
            shift_code = KEY_CODES["Shift_L"]
            for idx, ch in enumerate(payload):
                code, needs_shift = resolve_evdev_key(ch)
                if needs_shift:
                    self._emit(kbd_fd, [(EV_KEY, shift_code, 1)])
                try:
                    self._emit(kbd_fd, [(EV_KEY, code, 1)])
                    self._emit(kbd_fd, [(EV_KEY, code, 0)])
                finally:
                    if needs_shift:
                        self._emit(kbd_fd, [(EV_KEY, shift_code, 0)])
                if sleep_s > 0 and idx + 1 < total:
                    time.sleep(sleep_s)

    def close(self) -> None:
        with self._lock:
            for attr in ("_abs_fd", "_kbd_rel_fd"):
                fd = getattr(self, attr)
                if fd is not None:
                    try:
                        fcntl.ioctl(fd, UI_DEV_DESTROY)
                    except OSError:
                        pass
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                    setattr(self, attr, None)
