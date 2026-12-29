"""Zero-dependency full-screen, mouse-interactive terminal TUI for Skydyve.

Features:
- Alternate screen buffer (`\\x1b[?1049h`) with rounded Unicode chrome
- Full SGR-1006 & X10 mouse support: live hover highlighting, click-to-toggle,
  click-to-inspect steps, scroll-wheel log pane
- Row-level differential rendering with synchronized output (`\\x1b[?2026h`)
  and 100 ms time-based spinner animation (zero flicker, low CPU)
- Proper cell-width handling via `unicodedata` so borders stay aligned everywhere
- Safe `suspend()` / `resume()` toggling `O_NONBLOCK` cleanly for `sudo` prompts
- Opens `/dev/tty` directly when available (works under piped `curl | bash`)
- Guaranteed terminal restoration in `finally:` and on `SIGINT` / `SIGTERM`
"""

from __future__ import annotations

import fcntl
import os
import re
import select
import shutil
import signal
import sys
import termios
import textwrap
import threading
import time
import tty
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Callable, TextIO

from skydyve import __version__

INSTALL_STEPS: list[tuple[str, str]] = [
    ("deps", "System dependencies"),
    ("launcher", "CLI launcher (~/.local/bin/skydyve)"),
    ("logo", "Plain B&W logo & desktop entry"),
    ("autostart", "Login autostart daemon"),
    ("a11y", "Silent accessibility bus"),
    ("uinput", "/dev/uinput uaccess rule"),
    ("extension", "GNOME Bridge & Honeycomb HUD"),
    ("mcp", "MCP server & global SKILL.md"),
    ("voice", "Voice module (TTS + local STT)"),
    ("pairing", "Wayland RemoteDesktop pairing"),
]

UNINSTALL_STEPS: list[tuple[str, str]] = [
    ("agents", "Remove MCP entries from AI clients"),
    ("skills", "Remove global SKILL.md files"),
    ("a11y", "Revert silent accessibility settings"),
    ("extension", "Remove GNOME bridge & Honeycomb HUD"),
    ("autostart", "Remove login autostart entry"),
    ("logo", "Remove logo icons & desktop entry"),
    ("cleanup", "Stop daemon & remove local state"),
]

DEFAULT_AGENTS: list[str] = ["gemini", "claude", "cursor", "opencode", "codex"]

_OPTION_DESCRIPTIONS: dict[str, str] = {
    "opt:deps": "Checks apt/dnf/pacman and installs ONLY missing Linux desktop prerequisites.",
    "opt:ocr": "Installs tesseract-ocr as an optional fallback when AT-SPI2 trees are sparse.",
    "opt:workspace": "Installs Xvfb + Openbox for isolated hidden background desktops.",
    "opt:voice": "Installs missing audio packages, local Piper TTS + voice model, neural edge-tts, and isolated faster-whisper STT.",
    "opt:a11y": "Enables silent session accessibility bus (never launches an audio screen reader).",
    "opt:uinput": "Writes /etc/udev/rules.d/80-skydyve-uinput.rules for fast kernel input.",
    "opt:extension": "Installs GNOME Shell bridge & flush top-right 50% B&W honeycomb HUD.",
    "opt:skills": "Installs SKILL.md globally into ~/.agents/skills and detected AI clients.",
    "opt:pair": "Pairs Wayland RemoteDesktop portal once and saves a restore token.",
    "btn:install": "Starts installation with the selected options and agents.",
    "btn:cancel": "Exits without making any changes to your system.",
}

_SPINNER = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_SGR_MOUSE_RE = re.compile(r"\x1b\[<(\d+);(\d+);(\d+)([Mm])")

# Terminal control sequences
ALT_ENTER = "\x1b[?1049h"
ALT_EXIT = "\x1b[?1049l"
CURSOR_HIDE = "\x1b[?25l"
CURSOR_SHOW = "\x1b[?25h"
MOUSE_ON = "\x1b[?1000h\x1b[?1002h\x1b[?1003h\x1b[?1006h"
MOUSE_OFF = "\x1b[?1006l\x1b[?1003l\x1b[?1002l\x1b[?1000l"
SYNC_START = "\x1b[?2026h"
SYNC_END = "\x1b[?2026l"
RESET = "\x1b[0m"


def should_use_tui(
    *,
    json_out: bool = False,
    plain: bool = False,
    non_interactive: bool = False,
    stream: TextIO | None = None,
) -> bool:
    """Return True when the full-screen mouse-interactive TUI should run."""
    if json_out or plain or non_interactive:
        return False
    if os.environ.get("SKYDYVE_TUI") == "1":
        return True
    if os.environ.get("SKYDYVE_TUI") == "0":
        return False
    target = stream if stream is not None else sys.stdout
    try:
        if target.isatty():
            return True
    except Exception:
        pass
    try:
        if os.path.exists("/dev/tty"):
            fd = os.open("/dev/tty", os.O_RDONLY)
            os.close(fd)
            return True
    except OSError:
        pass
    return False


def _color_enabled(out_fd: int | None = None, stream: TextIO | None = None) -> bool:
    if os.environ.get("NO_COLOR"):
        return False
    if os.environ.get("SKYDYVE_TUI") == "1":
        return True
    if out_fd is not None:
        try:
            return os.isatty(out_fd)
        except OSError:
            return False
    if stream is not None:
        try:
            return bool(stream.isatty())
        except Exception:
            return False
    return False


def _char_width(ch: str) -> int:
    if not ch:
        return 0
    if unicodedata.combining(ch):
        return 0
    eaw = unicodedata.east_asian_width(ch)
    return 2 if eaw in ("W", "F") else 1


def _visible_len(text: str) -> int:
    plain = _ANSI_RE.sub("", text)
    return sum(_char_width(ch) for ch in plain)


def _pad_clip(text: str, width: int) -> str:
    """Pad or clip a possibly ANSI-styled string to an exact terminal cell width."""
    if width <= 0:
        return ""
    out: list[str] = []
    vis = 0
    i = 0
    n = len(text)
    while i < n:
        if text[i] == "\x1b":
            m = _ANSI_RE.match(text, i)
            if m:
                out.append(m.group(0))
                i = m.end()
                continue
        cw = _char_width(text[i])
        if vis + cw > width:
            break
        out.append(text[i])
        vis += cw
        i += 1
    if vis < width:
        out.append(" " * (width - vis))
    return "".join(out)


def _sgr(code: str, text: str, color: bool) -> str:
    if not color:
        return text
    return f"\x1b[{code}m{text}{RESET}"


def _wrap_lines(lines: list[str], width: int) -> list[str]:
    w = max(12, width)
    out: list[str] = []
    for ln in lines:
        if not ln:
            out.append("")
            continue
        wrapped = textwrap.wrap(ln, width=w, replace_whitespace=False, drop_whitespace=False, subsequent_indent="  ")
        out.extend(wrapped if wrapped else [""])
    return out


@dataclass(frozen=True)
class InputEvent:
    kind: str  # "key" | "mouse_move" | "mouse_down" | "mouse_up" | "wheel_up" | "wheel_down"
    value: str = ""
    x: int = 0  # 1-based terminal column
    y: int = 0  # 1-based terminal row
    button: int = 0


@dataclass(frozen=True)
class HitRegion:
    region_id: str
    x1: int  # 1-based inclusive
    y1: int
    x2: int  # 1-based inclusive
    y2: int
    kind: str = "button"  # "button" | "checkbox" | "agent" | "step" | "pane"

    def contains(self, x: int, y: int) -> bool:
        return self.x1 <= x <= self.x2 and self.y1 <= y <= self.y2


def parse_input_events(data: bytes) -> tuple[list[InputEvent], bytes]:
    """Decode raw terminal bytes into keyboard and SGR-1006 / X10 mouse events.

    Returns (events, leftover_incomplete_bytes).
    """
    text = data.decode("utf-8", errors="ignore")
    events: list[InputEvent] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\x1b":
            # SGR-1006 mouse: ESC [ < btn ; col ; row (M|m)
            if text.startswith("\x1b[<", i):
                m = _SGR_MOUSE_RE.match(text, i)
                if m:
                    btn = int(m.group(1))
                    col = int(m.group(2))
                    row = int(m.group(3))
                    term = m.group(4)
                    if btn == 64:
                        events.append(InputEvent("wheel_up", x=col, y=row, button=btn))
                    elif btn == 65:
                        events.append(InputEvent("wheel_down", x=col, y=row, button=btn))
                    elif btn in (32, 33, 34, 35) or (btn & 32):
                        events.append(InputEvent("mouse_move", x=col, y=row, button=btn))
                    elif term == "M":
                        events.append(InputEvent("mouse_down", x=col, y=row, button=btn & 3))
                    else:
                        events.append(InputEvent("mouse_up", x=col, y=row, button=btn & 3))
                    i = m.end()
                    continue
                if n - i < 24:
                    return events, text[i:].encode("utf-8")
            # Legacy X10 mouse: ESC [ M cb cx cy
            if text.startswith("\x1b[M", i):
                if i + 6 > n:
                    return events, text[i:].encode("utf-8")
                cb = ord(text[i + 3]) - 32
                cx = ord(text[i + 4]) - 32
                cy = ord(text[i + 5]) - 32
                if cb == 64:
                    events.append(InputEvent("wheel_up", x=cx, y=cy, button=cb))
                elif cb == 65:
                    events.append(InputEvent("wheel_down", x=cx, y=cy, button=cb))
                elif cb & 32:
                    events.append(InputEvent("mouse_move", x=cx, y=cy, button=cb))
                elif (cb & 3) == 3:
                    events.append(InputEvent("mouse_up", x=cx, y=cy, button=0))
                else:
                    events.append(InputEvent("mouse_down", x=cx, y=cy, button=cb & 3))
                i += 6
                continue
            seq_map = {
                "\x1b[A": "up",
                "\x1b[B": "down",
                "\x1b[C": "right",
                "\x1b[D": "left",
                "\x1b[Z": "shift_tab",
                "\x1b[5~": "page_up",
                "\x1b[6~": "page_down",
                "\x1b[H": "home",
                "\x1b[F": "end",
                "\x1b[1~": "home",
                "\x1b[4~": "end",
                "\x1bOA": "up",
                "\x1bOB": "down",
                "\x1bOC": "right",
                "\x1bOD": "left",
            }
            matched = False
            for seq, name in seq_map.items():
                if text.startswith(seq, i):
                    events.append(InputEvent("key", value=name))
                    i += len(seq)
                    matched = True
                    break
            if matched:
                continue
            if i == n - 1:
                events.append(InputEvent("key", value="esc"))
                i += 1
                continue
            if text.startswith("\x1b[", i) and n - i < 8:
                tail = text[i:]
                if not any(c.isalpha() or c == "~" for c in tail[2:]):
                    return events, tail.encode("utf-8")
            events.append(InputEvent("key", value="esc"))
            i += 1
            continue

        if ch in ("\r", "\n"):
            events.append(InputEvent("key", value="enter"))
        elif ch == "\t":
            events.append(InputEvent("key", value="tab"))
        elif ch == " ":
            events.append(InputEvent("key", value="space"))
        elif ch == "\x03":
            events.append(InputEvent("key", value="ctrl_c"))
        elif ch == "\x04":
            events.append(InputEvent("key", value="ctrl_d"))
        elif ch in ("\x7f", "\b"):
            events.append(InputEvent("key", value="backspace"))
        else:
            events.append(InputEvent("key", value=ch.lower()))
        i += 1
    return events, b""


class FullScreenTerm:
    """Alternate-screen raw terminal manager with differential rendering & SGR-1006 mouse."""

    def __init__(
        self,
        *,
        in_fd: int | None = None,
        out_fd: int | None = None,
        cols: int | None = None,
        rows: int | None = None,
    ) -> None:
        self._owns_in = False
        self._owns_out = False
        self._in_fd = in_fd
        self._out_fd = out_fd
        self._forced_cols = cols
        self._forced_rows = rows
        self._saved_termios: list[Any] | None = None
        self._saved_flags: int | None = None
        self._active = False
        self._suspended = False
        self._resized = True
        self._prev_lines: list[str] = []
        self._prev_winch: Any = None
        self._prev_int: Any = None
        self._prev_term: Any = None
        self._interrupted = False
        self._in_buf = b""
        self.color = False

    def _open_fds(self) -> None:
        if self._in_fd is None:
            try:
                self._in_fd = os.open("/dev/tty", os.O_RDONLY | os.O_NONBLOCK)
                self._owns_in = True
            except OSError:
                self._in_fd = sys.stdin.fileno()
        if self._out_fd is None:
            try:
                self._out_fd = os.open("/dev/tty", os.O_WRONLY)
                self._owns_out = True
            except OSError:
                self._out_fd = sys.stdout.fileno()
        self.color = _color_enabled(out_fd=self._out_fd)

    def _set_nonblock(self, nonblock: bool) -> None:
        if self._in_fd is None:
            return
        try:
            flags = fcntl.fcntl(self._in_fd, fcntl.F_GETFL)
            if self._saved_flags is None:
                self._saved_flags = flags
            new_flags = (flags | os.O_NONBLOCK) if nonblock else (flags & ~os.O_NONBLOCK)
            if new_flags != flags:
                fcntl.fcntl(self._in_fd, fcntl.F_SETFL, new_flags)
        except OSError:
            pass

    def size(self) -> tuple[int, int]:
        if self._forced_cols and self._forced_rows:
            return self._forced_cols, self._forced_rows
        if self._out_fd is not None:
            try:
                ts = os.get_terminal_size(self._out_fd)
                return max(60, ts.columns), max(18, ts.lines)
            except OSError:
                pass
        ts = shutil.get_terminal_size((100, 30))
        return max(60, ts.columns), max(18, ts.lines)

    def _write_raw(self, text: str) -> None:
        if self._out_fd is None:
            return
        data = text.encode("utf-8", errors="replace")
        mv = memoryview(data)
        sent = 0
        while sent < len(data):
            try:
                written = os.write(self._out_fd, mv[sent:])
                if written <= 0:
                    break
                sent += written
            except BlockingIOError:
                time.sleep(0.005)
            except OSError:
                break

    def enter(self) -> None:
        if self._active:
            return
        self._open_fds()
        assert self._in_fd is not None
        if os.isatty(self._in_fd):
            try:
                self._saved_termios = termios.tcgetattr(self._in_fd)
                tty.setraw(self._in_fd)
            except termios.error:
                self._saved_termios = None
        self._set_nonblock(True)
        if threading.current_thread() is threading.main_thread():
            try:
                self._prev_winch = signal.signal(signal.SIGWINCH, self._on_winch)
            except Exception:
                self._prev_winch = None
            try:
                self._prev_int = signal.signal(signal.SIGINT, self._on_term_sig)
                self._prev_term = signal.signal(signal.SIGTERM, self._on_term_sig)
            except Exception:
                pass
        self._write_raw(ALT_ENTER + CURSOR_HIDE + MOUSE_ON + "\x1b[2J\x1b[H")
        self._active = True
        self._suspended = False
        self._resized = True
        self._prev_lines = []

    def suspend(self) -> None:
        """Temporarily leave alternate screen & restore blocking tty for sudo/GUI prompts."""
        if not self._active or self._suspended:
            return
        self._write_raw(MOUSE_OFF + CURSOR_SHOW + ALT_EXIT + RESET)
        self._set_nonblock(False)
        if self._in_fd is not None and self._saved_termios is not None:
            try:
                termios.tcsetattr(self._in_fd, termios.TCSADRAIN, self._saved_termios)
            except termios.error:
                pass
        self._suspended = True

    def resume(self) -> None:
        """Re-enter alternate screen & mouse tracking after suspend()."""
        if not self._active or not self._suspended:
            return
        if self._in_fd is not None and os.isatty(self._in_fd):
            try:
                tty.setraw(self._in_fd)
            except termios.error:
                pass
        self._set_nonblock(True)
        self._write_raw(ALT_ENTER + CURSOR_HIDE + MOUSE_ON + "\x1b[2J\x1b[H")
        self._suspended = False
        self._resized = True
        self._prev_lines = []

    def exit(self) -> None:
        if self._active:
            try:
                self._write_raw(MOUSE_OFF + CURSOR_SHOW + ALT_EXIT + RESET)
            except Exception:
                pass
            if self._in_fd is not None and self._saved_flags is not None:
                try:
                    fcntl.fcntl(self._in_fd, fcntl.F_SETFL, self._saved_flags & ~os.O_NONBLOCK)
                except OSError:
                    pass
                self._saved_flags = None
            if self._in_fd is not None and self._saved_termios is not None:
                try:
                    termios.tcsetattr(self._in_fd, termios.TCSADRAIN, self._saved_termios)
                except termios.error:
                    pass
                self._saved_termios = None
            if threading.current_thread() is threading.main_thread():
                try:
                    if self._prev_winch is not None:
                        signal.signal(signal.SIGWINCH, self._prev_winch)
                    if self._prev_int is not None:
                        signal.signal(signal.SIGINT, self._prev_int)
                    if self._prev_term is not None:
                        signal.signal(signal.SIGTERM, self._prev_term)
                except Exception:
                    pass
            self._active = False
            self._suspended = False
            self._prev_lines = []
        if self._owns_in and self._in_fd is not None:
            try:
                os.close(self._in_fd)
            except OSError:
                pass
            self._in_fd = None
        if self._owns_out and self._out_fd is not None:
            try:
                os.close(self._out_fd)
            except OSError:
                pass
            self._out_fd = None

    def _on_winch(self, _signum: int, _frame: Any) -> None:
        self._resized = True

    def _on_term_sig(self, _signum: int, _frame: Any) -> None:
        self._interrupted = True

    @property
    def interrupted(self) -> bool:
        return self._interrupted

    def consume_resized(self) -> bool:
        r = self._resized
        if r:
            self._prev_lines = []
        self._resized = False
        return r

    def render(self, lines: list[str]) -> None:
        """Render only changed rows inside a synchronized output frame."""
        if not self._active or self._suspended:
            return
        cols, rows = self.size()
        new_frame = [_pad_clip(lines[i] if i < len(lines) else "", cols) for i in range(rows)]
        parts: list[str] = []
        for row_idx, content in enumerate(new_frame):
            if row_idx < len(self._prev_lines) and self._prev_lines[row_idx] == content:
                continue
            parts.append(f"\x1b[{row_idx + 1};1H{content}{RESET}")
        self._prev_lines = new_frame
        if parts:
            self._write_raw(SYNC_START + "".join(parts) + SYNC_END)

    def poll_events(self, timeout: float = 0.05) -> list[InputEvent]:
        if self._in_fd is None or self._suspended:
            time.sleep(min(0.05, max(0.0, timeout)))
            return []
        try:
            rlist, _, _ = select.select([self._in_fd], [], [], max(0.0, timeout))
        except (OSError, ValueError, InterruptedError):
            return []
        if not rlist:
            return []
        try:
            chunk = os.read(self._in_fd, 4096)
        except BlockingIOError:
            return []
        except OSError:
            return []
        if not chunk:
            return []
        events, leftover = parse_input_events(self._in_buf + chunk)
        self._in_buf = leftover
        return events


def _format_button(
    label: str,
    *,
    focused: bool,
    hovered: bool,
    primary: bool,
    danger: bool,
    color: bool,
) -> str:
    txt = f" {label} "
    if danger:
        if hovered or focused:
            return _sgr("1;30;101", txt, color)
        return _sgr("1;91", f"[{label}]", color)
    if primary:
        if hovered or focused:
            return _sgr("1;30;107", txt, color)
        return _sgr("1;97", f"[{label}]", color)
    if hovered or focused:
        return _sgr("1;30;47", txt, color)
    return _sgr("37", f"[{label}]", color)


def _progress_bar(done: int, total: int, width: int, color: bool) -> str:
    w = max(8, width)
    frac = max(0.0, min(1.0, (done / total) if total > 0 else 0.0))
    filled = int(round(frac * w))
    bar = ("█" * filled) + ("░" * (w - filled))
    pct = f"{int(round(frac * 100)):3d}%"
    return f"{_sgr('97', bar, color)} {_sgr('1;97', pct, color)}"


def _split_box_line(left: str, right: str, left_w: int, right_w: int, border_fn: Callable[[str], str]) -> str:
    return border_fn("│") + _pad_clip(left, left_w) + border_fn("│") + _pad_clip(right, right_w) + border_fn("│")


def _full_box_line(inner: str, cols: int, border_fn: Callable[[str], str]) -> str:
    return border_fn("│") + _pad_clip(inner, cols - 2) + border_fn("│")


@dataclass
class InstallOptions:
    auto_install_deps: bool = True
    include_ocr: bool = True
    include_workspace: bool = True
    include_voice: bool = True
    no_a11y: bool = False
    no_pair: bool = False
    no_skills: bool = False
    no_uinput: bool = False
    no_extension: bool = False
    agents: list[str] = field(default_factory=lambda: list(DEFAULT_AGENTS))


class InstallApp:
    """Full-screen, mouse-interactive 3-phase installer TUI (config -> running -> done)."""

    def __init__(
        self,
        *,
        options: InstallOptions | None = None,
        yes: bool = False,
        session_type: str = "wayland",
        term: FullScreenTerm | None = None,
    ) -> None:
        self.options = options or InstallOptions()
        self.yes = bool(yes)
        self.session_type = session_type.upper()
        self.term = term or FullScreenTerm()
        self._lock = threading.RLock()
        self._phase = "running" if self.yes else "config"
        self._step_states: dict[str, tuple[str, str]] = {k: ("pending", "") for k, _ in INSTALL_STEPS}
        self._step_started: dict[str, float] = {}
        self._step_elapsed: dict[str, float] = {}
        self._selected_step: str = INSTALL_STEPS[0][0]
        self._logs: list[str] = [
            f"Session: {self.session_type} desktop detected",
            "Voice module bundled (local Piper TTS + isolated faster-whisper STT + ACP live)",
            "Click or hover any option on the left for details; wheel scrolls logs",
        ]
        self._log_scroll = 0  # 0 = pinned to bottom
        self._hover_id: str | None = None
        self._focus_idx = 0
        self._hits: list[HitRegion] = []
        self._result: dict[str, Any] | None = None
        self._worker_done = threading.Event()
        self._worker_err: str | None = None
        self._cancelled = False
        self._spin_idx = 0
        self._last_spin_at = 0.0
        self._started_at = time.monotonic()
        self._dirty = True

    def _log(self, msg: str) -> None:
        ts = time.strftime("%H:%M:%S")
        with self._lock:
            self._logs.append(f"[{ts}] {msg}")
            if len(self._logs) > 400:
                self._logs = self._logs[-400:]
            self._dirty = True

    def update(self, step: str, state: str, detail: str = "") -> None:
        now = time.monotonic()
        with self._lock:
            if step in self._step_states:
                if state == "running":
                    self._step_started[step] = now
                elif step in self._step_started and step not in self._step_elapsed:
                    self._step_elapsed[step] = now - self._step_started[step]
                self._step_states[step] = (state, detail)
                self._selected_step = step
        icon = {"running": "▸", "done": "✔", "warn": "▲", "error": "✖", "skip": "–"}.get(state, "·")
        label = dict(INSTALL_STEPS).get(step, step)
        self._log(f"{icon} {label}: {detail or state}")

    def pause(self) -> None:
        self.term.suspend()

    def resume(self) -> None:
        self.term.resume()
        self._dirty = True

    def _toggle_items(self) -> list[tuple[str, str, bool]]:
        o = self.options
        return [
            ("opt:deps", "System deps (missing only)", o.auto_install_deps),
            ("opt:ocr", "OCR fallback (tesseract)", o.include_ocr),
            ("opt:workspace", "Hidden workspace (Xvfb)", o.include_workspace),
            ("opt:voice", "Voice (TTS + local STT)", o.include_voice),
            ("opt:a11y", "Silent accessibility bus", not o.no_a11y),
            ("opt:uinput", "/dev/uinput uaccess rule", not o.no_uinput),
            ("opt:extension", "GNOME Bridge & HUD", not o.no_extension),
            ("opt:skills", "Global SKILL.md files", not o.no_skills),
            ("opt:pair", "Wayland portal pairing", not o.no_pair),
        ]

    def _apply_toggle(self, item_id: str) -> None:
        o = self.options
        if item_id == "opt:deps":
            o.auto_install_deps = not o.auto_install_deps
        elif item_id == "opt:ocr":
            o.include_ocr = not o.include_ocr
        elif item_id == "opt:workspace":
            o.include_workspace = not o.include_workspace
        elif item_id == "opt:voice":
            o.include_voice = not o.include_voice
        elif item_id == "opt:a11y":
            o.no_a11y = not o.no_a11y
        elif item_id == "opt:uinput":
            o.no_uinput = not o.no_uinput
        elif item_id == "opt:extension":
            o.no_extension = not o.no_extension
        elif item_id == "opt:skills":
            o.no_skills = not o.no_skills
        elif item_id == "opt:pair":
            o.no_pair = not o.no_pair
        elif item_id.startswith("agent:"):
            name = item_id.split(":", 1)[1]
            if name in o.agents:
                o.agents.remove(name)
            else:
                o.agents.append(name)
        self._dirty = True

    def _focus_order(self) -> list[str]:
        if self._phase == "config":
            return [k for k, _, _ in self._toggle_items()] + [f"agent:{a}" for a in DEFAULT_AGENTS] + ["btn:install", "btn:cancel"]
        if self._phase == "done":
            return ["btn:exit"]
        return [k for k, _ in INSTALL_STEPS]

    def _inspector_text(self, active_id: str | None) -> str:
        if not active_id:
            return "Select an option to see what Skydyve configures."
        if active_id in _OPTION_DESCRIPTIONS:
            return _OPTION_DESCRIPTIONS[active_id]
        if active_id.startswith("agent:"):
            name = active_id.split(":", 1)[1]
            on = name in self.options.agents
            return f"Registers `skydyve mcp` in {name} ({'enabled' if on else 'skipped'}). Press 'a' for all, 'n' for none."
        return "Click to inspect step details."

    def _build_frame(self, cols: int, rows: int) -> tuple[list[str], list[HitRegion]]:
        c = self.term.color
        b = lambda s: _sgr("37", s, c)
        b_hi = lambda s: _sgr("1;97", s, c)
        dim = lambda s: _sgr("2;37", s, c)
        bold = lambda s: _sgr("1;97", s, c)
        ok_c = lambda s: _sgr("1;92", s, c)
        warn_c = lambda s: _sgr("1;93", s, c)
        err_c = lambda s: _sgr("1;91", s, c)
        hits: list[HitRegion] = []
        lines: list[str] = []

        left_w = max(36, min(46, cols // 2 - 1))
        right_w = max(20, cols - left_w - 3)
        body_h = max(10, rows - 4)

        # Header bar (rounded corners)
        lines.append(b("╭" + "─" * (cols - 2) + "╮"))
        phase_lbl = {"config": "SETUP", "running": "INSTALLING", "done": "COMPLETE"}.get(self._phase, "")
        title = f"  SKYDYVE INSTALLER v{__version__}  ·  {phase_lbl}"
        badge = f"{self.session_type}  ·  MOUSE + KEYS  "
        gap = max(1, (cols - 2) - _visible_len(title) - _visible_len(badge))
        lines.append(_full_box_line(bold(title) + " " * gap + dim(badge), cols, b))
        lines.append(b("├" + "─" * left_w + "┬" + "─" * right_w + "┤"))

        left_rows: list[str] = []
        focus_list = self._focus_order()
        focused_id = focus_list[self._focus_idx % len(focus_list)] if focus_list else None
        active_id = self._hover_id or focused_id

        if self._phase == "config":
            left_rows.append(bold("  COMPONENTS"))
            left_rows.append(dim("  " + "─" * max(10, left_w - 4)))
            for opt_id, label, checked in self._toggle_items():
                y = 4 + len(left_rows)
                mark = "[x]" if checked else "[ ]"
                is_hi = self._hover_id == opt_id or focused_id == opt_id
                if is_hi:
                    row_txt = _sgr("1;30;47", f"  {mark} {label}", c)
                else:
                    row_txt = f"  {bold(mark) if checked else dim(mark)} {label if checked else dim(label)}"
                hits.append(HitRegion(opt_id, 2, y, 1 + left_w, y, "checkbox"))
                left_rows.append(row_txt)
            left_rows.append("")
            left_rows.append(bold(f"  AI AGENTS ({len(self.options.agents)}/{len(DEFAULT_AGENTS)})"))
            pair_rows = [DEFAULT_AGENTS[i : i + 2] for i in range(0, len(DEFAULT_AGENTS), 2)]
            for prow in pair_rows:
                y = 4 + len(left_rows)
                parts: list[str] = []
                cursor_x = 4
                for agent in prow:
                    aid = f"agent:{agent}"
                    on = agent in self.options.agents
                    pill = f"{'[x]' if on else '[ ]'} {agent}".ljust(15)
                    if self._hover_id == aid or focused_id == aid:
                        styled = _sgr("1;30;47", pill, c)
                    else:
                        styled = bold(pill) if on else dim(pill)
                    hits.append(HitRegion(aid, cursor_x, y, cursor_x + len(pill) - 1, y, "agent"))
                    parts.append(styled)
                    cursor_x += len(pill) + 2
                left_rows.append("  " + "  ".join(parts))
        else:
            with self._lock:
                states = dict(self._step_states)
                elapsed_map = dict(self._step_elapsed)
                sel_step = self._selected_step
            done_cnt = sum(1 for st, _ in states.values() if st in ("done", "skip", "warn", "error"))
            elapsed = time.monotonic() - self._started_at
            left_rows.append(bold(f"  PIPELINE  ({done_cnt}/{len(INSTALL_STEPS)})  {elapsed:4.1f}s"))
            left_rows.append("  " + _progress_bar(done_cnt, len(INSTALL_STEPS), max(10, left_w - 10), c))
            left_rows.append(dim("  " + "─" * max(10, left_w - 4)))
            spin = _SPINNER[self._spin_idx % len(_SPINNER)]
            for key, label in INSTALL_STEPS:
                st, _detail = states.get(key, ("pending", ""))
                y = 4 + len(left_rows)
                icon = {
                    "pending": dim("○"),
                    "running": bold(spin),
                    "done": ok_c("✔"),
                    "warn": warn_c("▲"),
                    "error": err_c("✖"),
                    "skip": dim("–"),
                }.get(st, dim("·"))
                dt_str = f"{elapsed_map[key]:.1f}s" if key in elapsed_map else ""
                max_lbl = max(8, left_w - 8 - len(dt_str))
                short = label[:max_lbl].ljust(max_lbl)
                is_sel = self._hover_id == key or sel_step == key
                if is_sel:
                    row_txt = _sgr("7", f"  {'>' if sel_step == key else '.'} {short} {dt_str}", c)
                else:
                    row_txt = f"  {icon} {short} {dim(dt_str)}"
                hits.append(HitRegion(key, 2, y, 1 + left_w, y, "step"))
                left_rows.append(row_txt)

            if self._phase == "done" and isinstance(self._result, dict):
                ext = self._result.get("extension") or {}
                left_rows.append("")
                if ext.get("needsRelogin"):
                    left_rows.append(warn_c("  ! Log out/in once for HUD v5"))
                elif self._worker_err:
                    left_rows.append(err_c(f"  x Error: {self._worker_err[:left_w - 10]}"))
                else:
                    left_rows.append(ok_c("  + Ready to use"))

        # Right pane: Inspector + wrapped scrollable log
        with self._lock:
            logs_copy = list(self._logs)
            sel_state, sel_detail = self._step_states.get(self._selected_step, ("pending", ""))

        right_rows: list[str] = []
        if self._phase == "config":
            right_rows.append(b_hi("  DETAILS"))
            right_rows.append(dim("  " + "─" * max(8, right_w - 4)))
            for wln in _wrap_lines([self._inspector_text(active_id)], right_w - 4)[:2]:
                right_rows.append("  " + wln)
            right_rows.append("")
        elif self._phase == "done" and isinstance(self._result, dict):
            right_rows.append(b_hi("  INSTALL SUMMARY"))
            right_rows.append(dim("  " + "─" * max(8, right_w - 4)))
            v_info = ((self._result.get("dependencies") or {}).get("voice") or {})
            ag_cnt = len(self._result.get("configuredAgents") or [])
            sk_cnt = len(self._result.get("installedSkills") or [])
            right_rows.append(f"  Launcher : {self._result.get('launcher', '~/.local/bin/skydyve')}")
            right_rows.append(f"  Agents   : {ag_cnt} MCP config(s)  |  Skills: {sk_cnt}")
            right_rows.append(
                f"  Voice IO : {'ready' if v_info.get('ready') else 'partial'}"
                f" (TTS={v_info.get('neuralTts')}, STT={v_info.get('localStt')})"
            )
            right_rows.append("")
        else:
            sel_lbl = dict(INSTALL_STEPS).get(self._selected_step, self._selected_step)
            right_rows.append(b_hi(f"  STEP: {sel_lbl}"))
            right_rows.append(dim(f"  Status: {sel_state}  {sel_detail}"[: right_w - 2]))
            right_rows.append("")

        header_used = len(right_rows) + 2  # +2 for log heading & rule
        max_log_lines = max(2, body_h - header_used)
        wrapped_logs = _wrap_lines(logs_copy, right_w - 4)
        max_scroll = max(0, len(wrapped_logs) - max_log_lines)
        self._log_scroll = max(0, min(max_scroll, self._log_scroll))
        end_idx = len(wrapped_logs) - self._log_scroll
        start_idx = max(0, end_idx - max_log_lines)
        pct = 100 if max_scroll == 0 else int(round(((max_scroll - self._log_scroll) / max_scroll) * 100))
        hdr_label = "  EVENT LOG"
        scroll_tag = dim(f"[{pct:3d}%]")
        r_gap = max(1, right_w - _visible_len(hdr_label) - _visible_len(scroll_tag) - 2)
        right_rows.append(bold(hdr_label) + " " * r_gap + scroll_tag)
        right_rows.append(dim("  " + "─" * max(8, right_w - 4)))
        for ln in wrapped_logs[start_idx:end_idx]:
            right_rows.append("  " + ln)
        hits.append(HitRegion("pane:log", left_w + 3, 4, cols - 1, 3 + body_h, "pane"))

        for r_i in range(body_h):
            l_txt = left_rows[r_i] if r_i < len(left_rows) else ""
            r_txt = right_rows[r_i] if r_i < len(right_rows) else ""
            lines.append(_split_box_line(l_txt, r_txt, left_w, right_w, b))

        # Footer dock
        lines.append(b("├" + "─" * left_w + "┴" + "─" * right_w + "┤"))
        foot_y = 4 + body_h + 1
        if self._phase == "config":
            b1 = _format_button(
                "INSTALL SKYDYVE",
                focused=(focused_id == "btn:install"),
                hovered=(self._hover_id == "btn:install"),
                primary=True,
                danger=False,
                color=c,
            )
            b2 = _format_button(
                "CANCEL",
                focused=(focused_id == "btn:cancel"),
                hovered=(self._hover_id == "btn:cancel"),
                primary=False,
                danger=True,
                color=c,
            )
            b1_w = _visible_len(b1)
            b2_w = _visible_len(b2)
            hits.append(HitRegion("btn:install", 4, foot_y, 3 + b1_w, foot_y, "button"))
            hits.append(HitRegion("btn:cancel", 4 + b1_w + 3, foot_y, 3 + b1_w + 3 + b2_w, foot_y, "button"))
            hint = dim("  Click/Space: toggle  ·  a/n: agents  ·  Enter: install  ·  q: quit")
            lines.append(_full_box_line(f"  {b1}   {b2}{hint}", cols, b))
        elif self._phase == "running":
            spin = _SPINNER[self._spin_idx % len(_SPINNER)]
            hint = dim("  Mouse wheel / PgUp / PgDn scrolls log")
            lines.append(_full_box_line(f"  {bold(spin)} Installing Skydyve...{hint}", cols, b))
        else:
            bx = _format_button(
                "DONE / EXIT",
                focused=True,
                hovered=(self._hover_id == "btn:exit"),
                primary=True,
                danger=False,
                color=c,
            )
            hits.append(HitRegion("btn:exit", 4, foot_y, 3 + _visible_len(bx), foot_y, "button"))
            hint = dim("  Click DONE or press Enter / q to finish")
            lines.append(_full_box_line(f"  {bx}{hint}", cols, b))

        lines.append(b("╰" + "─" * (cols - 2) + "╯"))
        return lines, hits

    def _hit_at(self, x: int, y: int) -> HitRegion | None:
        for h in reversed(self._hits):
            if h.contains(x, y):
                return h
        return None

    def _start_worker(self, runner_fn: Callable[[InstallOptions, InstallApp], dict[str, Any]]) -> None:
        self._phase = "running"
        self._started_at = time.monotonic()
        self._last_spin_at = self._started_at
        self._dirty = True

        def _work() -> None:
            try:
                res = runner_fn(self.options, self)
                with self._lock:
                    self._result = res
            except Exception as exc:
                with self._lock:
                    self._worker_err = str(exc)
                self._log(f"x Error: {exc}")
            finally:
                self._phase = "done"
                self._dirty = True
                self._worker_done.set()

        threading.Thread(target=_work, name="skydyve-tui-install", daemon=True).start()

    def run(
        self,
        runner_fn: Callable[[InstallOptions, InstallApp], dict[str, Any]],
        *,
        auto_exit_on_yes: bool = True,
    ) -> dict[str, Any]:
        """Run the full-screen mouse-interactive installer and return its result dict."""
        self.term.enter()
        try:
            if self.yes:
                self._start_worker(runner_fn)
            while not self.term.interrupted:
                now = time.monotonic()
                if self._phase == "running" and (now - self._last_spin_at) >= 0.10:
                    self._spin_idx += 1
                    self._last_spin_at = now
                    self._dirty = True

                resized = self.term.consume_resized()
                if self._dirty or resized:
                    cols, rows = self.term.size()
                    lines, self._hits = self._build_frame(cols, rows)
                    self.term.render(lines)
                    self._dirty = False

                if self._phase == "done" and self.yes and auto_exit_on_yes:
                    time.sleep(0.05)
                    break

                events = self.term.poll_events(0.05)
                for ev in events:
                    if ev.kind == "mouse_move":
                        hit = self._hit_at(ev.x, ev.y)
                        new_hover = hit.region_id if hit and hit.kind != "pane" else None
                        if new_hover != self._hover_id:
                            self._hover_id = new_hover
                            self._dirty = True
                    elif ev.kind == "wheel_up":
                        self._log_scroll += 3
                        self._dirty = True
                    elif ev.kind == "wheel_down":
                        new_s = max(0, self._log_scroll - 3)
                        if new_s != self._log_scroll:
                            self._log_scroll = new_s
                            self._dirty = True
                    elif ev.kind == "mouse_down":
                        hit = self._hit_at(ev.x, ev.y)
                        if hit is None:
                            continue
                        if hit.kind in ("checkbox", "agent") and self._phase == "config":
                            self._apply_toggle(hit.region_id)
                        elif hit.kind == "step":
                            with self._lock:
                                self._selected_step = hit.region_id
                            self._dirty = True
                        elif hit.region_id == "btn:install" and self._phase == "config":
                            self._start_worker(runner_fn)
                        elif hit.region_id == "btn:cancel" and self._phase == "config":
                            self._cancelled = True
                            return {"cancelled": True}
                        elif hit.region_id == "btn:exit" and self._phase == "done":
                            return self._result or {"ok": False, "error": self._worker_err}
                    elif ev.kind == "key":
                        if ev.value in ("ctrl_c", "ctrl_d"):
                            if self._phase == "running":
                                continue
                            self._cancelled = True
                            return self._result or {"cancelled": True}
                        if ev.value in ("esc", "q"):
                            if self._phase == "config":
                                self._cancelled = True
                                return {"cancelled": True}
                            if self._phase == "done":
                                return self._result or {"ok": False, "error": self._worker_err}
                        if self._phase == "config" and ev.value == "a":
                            self.options.agents = list(DEFAULT_AGENTS)
                            self._dirty = True
                            continue
                        if self._phase == "config" and ev.value == "n":
                            self.options.agents = []
                            self._dirty = True
                            continue
                        focus_list = self._focus_order()
                        if ev.value in ("tab", "down", "right") and focus_list:
                            self._focus_idx = (self._focus_idx + 1) % len(focus_list)
                            self._dirty = True
                        elif ev.value in ("shift_tab", "up", "left") and focus_list:
                            self._focus_idx = (self._focus_idx - 1) % len(focus_list)
                            self._dirty = True
                        elif ev.value == "page_up":
                            self._log_scroll += 6
                            self._dirty = True
                        elif ev.value == "page_down":
                            self._log_scroll = max(0, self._log_scroll - 6)
                            self._dirty = True
                        elif ev.value in ("space", "enter") and focus_list:
                            fid = focus_list[self._focus_idx % len(focus_list)]
                            if self._phase == "config":
                                if fid.startswith(("opt:", "agent:")):
                                    self._apply_toggle(fid)
                                elif fid == "btn:install":
                                    self._start_worker(runner_fn)
                                elif fid == "btn:cancel":
                                    self._cancelled = True
                                    return {"cancelled": True}
                            elif self._phase == "done":
                                return self._result or {"ok": False, "error": self._worker_err}
            if self._cancelled or self.term.interrupted:
                return {"cancelled": True}
            return self._result or {"ok": False, "error": self._worker_err}
        finally:
            self.term.exit()


class UninstallApp:
    """Full-screen, mouse-interactive uninstall confirmation + removal progress TUI."""

    def __init__(self, *, yes: bool = False, term: FullScreenTerm | None = None) -> None:
        self.yes = bool(yes)
        self.term = term or FullScreenTerm()
        self._lock = threading.RLock()
        self._phase = "running" if self.yes else "confirm"
        self._step_states: dict[str, tuple[str, str]] = {k: ("pending", "") for k, _ in UNINSTALL_STEPS}
        self._logs: list[str] = [
            "Review everything Skydyve will remove on the left.",
            "Click [KEEP SKYDYVE] or press Esc / q to abort safely.",
        ]
        self._log_scroll = 0
        self._hover_id: str | None = None
        self._focus_idx = 0  # 0 = KEEP (safe default)
        self._hits: list[HitRegion] = []
        self._result: dict[str, Any] | None = None
        self._worker_err: str | None = None
        self._spin_idx = 0
        self._last_spin_at = 0.0
        self._dirty = True

    def update(self, step: str, state: str, detail: str = "") -> None:
        with self._lock:
            if step in self._step_states:
                self._step_states[step] = (state, detail)
            ts = time.strftime("%H:%M:%S")
            icon = {"running": "▸", "done": "✔", "warn": "▲", "error": "✖", "skip": "–"}.get(state, "·")
            self._logs.append(f"[{ts}] {icon} {dict(UNINSTALL_STEPS).get(step, step)}: {detail or state}")
            self._dirty = True

    def _build_frame(self, cols: int, rows: int) -> tuple[list[str], list[HitRegion]]:
        c = self.term.color
        red_b = lambda s: _sgr("1;91", s, c)
        bold = lambda s: _sgr("1;97", s, c)
        dim = lambda s: _sgr("2;37", s, c)
        ok_c = lambda s: _sgr("1;92", s, c)
        hits: list[HitRegion] = []
        lines: list[str] = []
        left_w = max(36, min(48, cols // 2 - 1))
        right_w = max(18, cols - left_w - 3)
        body_h = max(8, rows - 4)

        lines.append(red_b("╭" + "─" * (cols - 2) + "╮"))
        title = f"  SKYDYVE UNINSTALL v{__version__}"
        badge = "DESTRUCTIVE ACTION  ·  MOUSE + KEYS  "
        gap = max(1, (cols - 2) - _visible_len(title) - _visible_len(badge))
        lines.append(_full_box_line(red_b(title) + " " * gap + dim(badge), cols, red_b))
        lines.append(red_b("├" + "─" * left_w + "┬" + "─" * right_w + "┤"))

        left_rows: list[str] = []
        if self._phase == "confirm":
            left_rows.append(red_b("  ITEMS TO BE REMOVED"))
            left_rows.append(dim("  " + "─" * max(10, left_w - 4)))
            left_rows.append("  * Stop daemon & delete ~/.local/bin/skydyve")
            left_rows.append("  * Remove MCP entries from AI clients")
            left_rows.append("  * Remove global SKILL.md files")
            left_rows.append("  * Remove plain B&W logo & .desktop entries")
            left_rows.append("  * Remove GNOME Bridge & Honeycomb HUD")
            left_rows.append("  * Revert silent accessibility settings")
            left_rows.append("  * Delete ~/.config & ~/.local/share/skydyve")
        else:
            with self._lock:
                states = dict(self._step_states)
            done_cnt = sum(1 for st, _ in states.values() if st in ("done", "skip", "warn", "error"))
            left_rows.append(bold(f"  REMOVAL PROGRESS ({done_cnt}/{len(UNINSTALL_STEPS)})"))
            left_rows.append("  " + _progress_bar(done_cnt, len(UNINSTALL_STEPS), max(10, left_w - 10), c))
            left_rows.append(dim("  " + "─" * max(10, left_w - 4)))
            spin = _SPINNER[self._spin_idx % len(_SPINNER)]
            for key, label in UNINSTALL_STEPS:
                st, _ = states.get(key, ("pending", ""))
                icon = {"pending": dim("○"), "running": bold(spin), "done": ok_c("✔"), "error": red_b("✖")}.get(st, dim("–"))
                left_rows.append(f"  {icon} {label[: max(8, left_w - 7)]}")

        with self._lock:
            logs_copy = list(self._logs)
        wrapped_logs = _wrap_lines(logs_copy, right_w - 4)
        max_log = max(2, body_h - 3)
        max_scroll = max(0, len(wrapped_logs) - max_log)
        self._log_scroll = max(0, min(max_scroll, self._log_scroll))
        end = len(wrapped_logs) - self._log_scroll
        start = max(0, end - max_log)
        right_rows = [bold("  UNINSTALL LOG"), dim("  " + "─" * max(8, right_w - 4))]
        for ln in wrapped_logs[start:end]:
            right_rows.append("  " + ln)
        hits.append(HitRegion("pane:log", left_w + 3, 4, cols - 1, 3 + body_h, "pane"))

        for r_i in range(body_h):
            lines.append(
                _split_box_line(
                    left_rows[r_i] if r_i < len(left_rows) else "",
                    right_rows[r_i] if r_i < len(right_rows) else "",
                    left_w,
                    right_w,
                    red_b,
                )
            )

        lines.append(red_b("├" + "─" * left_w + "┴" + "─" * right_w + "┤"))
        foot_y = 4 + body_h + 1
        if self._phase == "confirm":
            b_keep = _format_button(
                "KEEP SKYDYVE",
                focused=(self._focus_idx == 0),
                hovered=(self._hover_id == "btn:keep"),
                primary=True,
                danger=False,
                color=c,
            )
            b_go = _format_button(
                "CONFIRM UNINSTALL",
                focused=(self._focus_idx == 1),
                hovered=(self._hover_id == "btn:confirm"),
                primary=False,
                danger=True,
                color=c,
            )
            w1 = _visible_len(b_keep)
            w2 = _visible_len(b_go)
            hits.append(HitRegion("btn:keep", 4, foot_y, 3 + w1, foot_y, "button"))
            hits.append(HitRegion("btn:confirm", 4 + w1 + 3, foot_y, 3 + w1 + 3 + w2, foot_y, "button"))
            hint = dim("  Tab: switch  ·  Enter: confirm  ·  Esc/q: abort")
            lines.append(_full_box_line(f"  {b_keep}   {b_go}{hint}", cols, red_b))
        elif self._phase == "running":
            lines.append(_full_box_line(f"  {bold(_SPINNER[self._spin_idx % len(_SPINNER)])} Removing Skydyve...", cols, red_b))
        else:
            bx = _format_button("EXIT", focused=True, hovered=(self._hover_id == "btn:exit"), primary=True, danger=False, color=c)
            hits.append(HitRegion("btn:exit", 4, foot_y, 3 + _visible_len(bx), foot_y, "button"))
            lines.append(_full_box_line(f"  {bx}  {dim('Click EXIT or press Enter / q')}", cols, red_b))
        lines.append(red_b("╰" + "─" * (cols - 2) + "╯"))
        return lines, hits

    def _start_worker(self, runner_fn: Callable[[UninstallApp], dict[str, Any]]) -> None:
        self._phase = "running"
        self._last_spin_at = time.monotonic()
        self._dirty = True

        def _work() -> None:
            try:
                self._result = runner_fn(self)
            except Exception as exc:
                self._worker_err = str(exc)
                with self._lock:
                    self._logs.append(f"x Error: {exc}")
            finally:
                self._phase = "done"
                self._dirty = True

        threading.Thread(target=_work, name="skydyve-tui-uninstall", daemon=True).start()

    def run(
        self,
        runner_fn: Callable[[UninstallApp], dict[str, Any]],
        *,
        auto_exit_on_yes: bool = True,
    ) -> dict[str, Any]:
        self.term.enter()
        try:
            if self.yes:
                self._start_worker(runner_fn)
            while not self.term.interrupted:
                now = time.monotonic()
                if self._phase == "running" and (now - self._last_spin_at) >= 0.10:
                    self._spin_idx += 1
                    self._last_spin_at = now
                    self._dirty = True
                resized = self.term.consume_resized()
                if self._dirty or resized:
                    cols, rows = self.term.size()
                    lines, self._hits = self._build_frame(cols, rows)
                    self.term.render(lines)
                    self._dirty = False
                if self._phase == "done" and self.yes and auto_exit_on_yes:
                    time.sleep(0.05)
                    break
                events = self.term.poll_events(0.05)
                for ev in events:
                    if ev.kind == "mouse_move":
                        hit = next((h for h in reversed(self._hits) if h.contains(ev.x, ev.y)), None)
                        new_hover = hit.region_id if hit and hit.kind != "pane" else None
                        if new_hover != self._hover_id:
                            self._hover_id = new_hover
                            self._dirty = True
                    elif ev.kind == "wheel_up":
                        self._log_scroll += 3
                        self._dirty = True
                    elif ev.kind == "wheel_down":
                        new_s = max(0, self._log_scroll - 3)
                        if new_s != self._log_scroll:
                            self._log_scroll = new_s
                            self._dirty = True
                    elif ev.kind == "mouse_down":
                        hit = next((h for h in reversed(self._hits) if h.contains(ev.x, ev.y)), None)
                        if hit is None:
                            continue
                        if hit.region_id == "btn:keep" and self._phase == "confirm":
                            return {"cancelled": True}
                        if hit.region_id == "btn:confirm" and self._phase == "confirm":
                            self._start_worker(runner_fn)
                        if hit.region_id == "btn:exit" and self._phase == "done":
                            return self._result or {"ok": False, "error": self._worker_err}
                    elif ev.kind == "key":
                        if ev.value in ("esc", "q", "ctrl_c", "ctrl_d"):
                            if self._phase == "confirm":
                                return {"cancelled": True}
                            if self._phase == "done":
                                return self._result or {"ok": False, "error": self._worker_err}
                        elif ev.value in ("tab", "shift_tab", "left", "right", "up", "down") and self._phase == "confirm":
                            self._focus_idx = 1 - self._focus_idx
                            self._dirty = True
                        elif ev.value in ("enter", "space"):
                            if self._phase == "confirm":
                                if self._focus_idx == 1:
                                    self._start_worker(runner_fn)
                                else:
                                    return {"cancelled": True}
                            elif self._phase == "done":
                                return self._result or {"ok": False, "error": self._worker_err}
            return self._result or {"cancelled": True}
        finally:
            self.term.exit()


# ------------------------------------------------------------------ backward-compatible wrappers
class InstallTUI:
    """Lightweight non-PTY fallback wrapper preserved for tests and legacy callers."""

    def __init__(self, *, stream: TextIO | None = None) -> None:
        self._stream = stream if stream is not None else sys.stdout
        self._steps: dict[str, tuple[str, str]] = {k: ("pending", "") for k, _ in INSTALL_STEPS}

    def start(self) -> None:
        pass

    def pause(self) -> None:
        pass

    def resume(self) -> None:
        pass

    def update(self, step: str, state: str, detail: str = "") -> None:
        self._steps[step] = (state, detail)
        self._stream.write(f"[{state.upper()}] {step}: {detail}\n")
        self._stream.flush()

    def render_summary(self, result: dict[str, Any]) -> None:
        self._stream.write(
            f"SKYDYVE INSTALLED: {result.get('launcher', '~/.local/bin/skydyve')} "
            f"(agents={len(result.get('configuredAgents') or [])})\n"
        )
        self._stream.flush()


class UninstallTUI:
    """Lightweight non-PTY fallback confirmation wrapper preserved for tests."""

    def __init__(self, *, stream: TextIO | None = None) -> None:
        self._stream = stream if stream is not None else sys.stdout

    def start(self) -> None:
        pass

    def update(self, step: str, state: str, detail: str = "") -> None:
        self._stream.write(f"[{state.upper()}] {step}: {detail}\n")
        self._stream.flush()

    def confirm(self, in_stream: TextIO | None = None) -> bool:
        self._stream.write("CONFIRM SKYDYVE UNINSTALL [y/N]: ")
        self._stream.flush()
        reader = in_stream if in_stream is not None else sys.stdin
        reply = (reader.readline() or "").strip().lower()
        if reply in ("y", "yes"):
            return True
        self._stream.write("UNINSTALL CANCELLED\n")
        self._stream.flush()
        return False

    def render_summary(self, result: dict[str, Any]) -> None:
        self._stream.write(
            f"SKYDYVE UNINSTALLED (removed={len(result.get('removedAgents') or [])})\n"
        )
        self._stream.flush()
