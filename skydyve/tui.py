"""Zero-dependency full-screen, mouse-interactive terminal TUI for Skydyve.

Features:
- Takes over the entire terminal using the alternate screen buffer (`\\x1b[?1049h`)
- Full SGR-1006 mouse & pointer support (`\\x1b[?1000h\\x1b[?1002h\\x1b[?1003h\\x1b[?1006h`):
  live hover highlighting, left-click checkboxes/agents/steps/buttons, scroll-wheel log pane
- Opens `/dev/tty` directly when available (works even when piped via `curl | bash`)
- Atomic synchronized-output frame writes (`\\x1b[?2026h ... \\x1b[?2026l`) for zero flicker
- Live `SIGWINCH` reflow from 80x24 up to ultrawide terminals
- Clean `suspend()` / `resume()` for interactive `sudo` passwords or GUI portal pairing
- Guaranteed terminal restoration in `finally:` and on `SIGINT` / `SIGTERM`
"""

from __future__ import annotations

import os
import re
import select
import shutil
import signal
import sys
import termios
import threading
import time
import tty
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
    ("voice", "Voice module (audio + neural TTS)"),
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


def _visible_len(text: str) -> int:
    return len(_ANSI_RE.sub("", text))


def _pad_clip(text: str, width: int) -> str:
    """Pad or clip a possibly ANSI-styled string to an exact visible column width."""
    if width <= 0:
        return ""
    out: list[str] = []
    vis = 0
    i = 0
    n = len(text)
    while i < n and vis < width:
        if text[i] == "\x1b":
            m = _ANSI_RE.match(text, i)
            if m:
                out.append(m.group(0))
                i = m.end()
                continue
        out.append(text[i])
        vis += 1
        i += 1
    if vis < width:
        out.append(" " * (width - vis))
    return "".join(out)


def _sgr(code: str, text: str, color: bool) -> str:
    if not color:
        return text
    return f"\x1b[{code}m{text}{RESET}"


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
                # Incomplete SGR sequence? Keep tail if short.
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
            # CSI arrow/nav keys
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
                # Could be split CSI sequence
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
    """Alternate-screen raw terminal manager with SGR-1006 mouse & SIGWINCH handling."""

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
        self._active = False
        self._suspended = False
        self._resized = True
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

    def suspend(self) -> None:
        """Temporarily leave alternate screen & restore tty for sudo/GUI prompts."""
        if not self._active or self._suspended:
            return
        self._write_raw(MOUSE_OFF + CURSOR_SHOW + ALT_EXIT)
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
        self._write_raw(ALT_ENTER + CURSOR_HIDE + MOUSE_ON + "\x1b[2J\x1b[H")
        self._suspended = False
        self._resized = True

    def exit(self) -> None:
        if self._active:
            try:
                self._write_raw(MOUSE_OFF + CURSOR_SHOW + ALT_EXIT + RESET)
            except Exception:
                pass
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
        self._resized = False
        return r

    def render(self, lines: list[str]) -> None:
        if not self._active or self._suspended:
            return
        cols, rows = self.size()
        parts: list[str] = [SYNC_START]
        for row_idx in range(rows):
            content = lines[row_idx] if row_idx < len(lines) else ""
            parts.append(f"\x1b[{row_idx + 1};1H")
            parts.append(_pad_clip(content, cols))
            parts.append(RESET)
        parts.append(SYNC_END)
        self._write_raw("".join(parts))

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


def _format_button(label: str, *, focused: bool, hovered: bool, primary: bool, danger: bool, color: bool) -> str:
    txt = f"[ {label} ]"
    if danger:
        if hovered or focused:
            return _sgr("1;30;101", txt, color)
        return _sgr("1;91", txt, color)
    if primary:
        if hovered or focused:
            return _sgr("1;30;107", txt, color)
        return _sgr("1;97", txt, color)
    if hovered or focused:
        return _sgr("1;30;47", txt, color)
    return _sgr("37", txt, color)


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
    """Full-screen, mouse-interactive 3-phase installer TUI (setup -> run -> summary)."""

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
        self._selected_step: str = INSTALL_STEPS[0][0]
        self._logs: list[str] = [
            f"▸ Detected {self.session_type} desktop session",
            "▸ Plain B&W 6-triangle logo & 50%-glass honeycomb HUD queued",
            "▸ Primary AI/agent native voice pipeline enabled",
            "▸ Mouse ready: click options, hover controls, scroll this log",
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
        with self._lock:
            if step in self._step_states:
                self._step_states[step] = (state, detail)
                self._selected_step = step
        icon = {"running": "▸", "done": "✔", "warn": "▲", "error": "✖", "skip": "–"}.get(state, "·")
        label = dict(INSTALL_STEPS).get(step, step)
        self._log(f"{icon} {label}: {detail or state}")

    def pause(self) -> None:
        self.term.suspend()

    def resume(self) -> None:
        self.term.resume()

    def _toggle_items(self) -> list[tuple[str, str, bool]]:
        o = self.options
        return [
            ("opt:deps", "System dependencies (missing only)", o.auto_install_deps),
            ("opt:ocr", "OCR fallback (tesseract)", o.include_ocr),
            ("opt:workspace", "Hidden workspace (Xvfb/Openbox)", o.include_workspace),
            ("opt:voice", "Voice module deps (audio + neural TTS)", o.include_voice),
            ("opt:a11y", "Silent accessibility bus (no reader)", not o.no_a11y),
            ("opt:uinput", "/dev/uinput uaccess rule", not o.no_uinput),
            ("opt:extension", "GNOME Bridge & 50% Honeycomb HUD", not o.no_extension),
            ("opt:skills", "Global SKILL.md files", not o.no_skills),
            ("opt:pair", "Wayland RemoteDesktop pairing", not o.no_pair),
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
        self._log(f"▸ Toggled {item_id}")

    def _focus_order(self) -> list[str]:
        if self._phase == "config":
            return [k for k, _, _ in self._toggle_items()] + [f"agent:{a}" for a in DEFAULT_AGENTS] + ["btn:install", "btn:cancel"]
        if self._phase == "done":
            return ["btn:exit"]
        return [k for k, _ in INSTALL_STEPS]

    def _build_frame(self, cols: int, rows: int) -> tuple[list[str], list[HitRegion]]:
        c = self.term.color
        b = lambda s: _sgr("97", s, c)  # crisp monochrome B&W border
        dim = lambda s: _sgr("2;37", s, c)
        bold = lambda s: _sgr("1;97", s, c)
        hits: list[HitRegion] = []
        lines: list[str] = []

        left_w = max(34, min(46, cols // 2 - 1))
        right_w = max(20, cols - left_w - 3)
        body_h = max(8, rows - 4)  # header(1+1) + footer(1+1)

        # Top border & header bar
        lines.append(b("┌" + "─" * (cols - 2) + "┐"))
        title = f"  ⬡ SKYDYVE // INSTALLER v{__version__}"
        badge = f"SESSION: {self.session_type}  ·  MOUSE + KEYBOARD  "
        gap = max(1, (cols - 2) - _visible_len(title) - _visible_len(badge))
        lines.append(_full_box_line(bold(title) + " " * gap + dim(badge), cols, b))
        lines.append(b("├" + "─" * left_w + "┬" + "─" * right_w + "┤"))

        # Left pane rows & hit regions (row index 1-based starts at 4)
        left_rows: list[str] = []
        focus_list = self._focus_order()
        focused_id = focus_list[self._focus_idx % len(focus_list)] if focus_list else None

        if self._phase == "config":
            left_rows.append(bold("  INSTALL CONFIGURATION"))
            left_rows.append(dim("  " + "─" * max(10, left_w - 4)))
            for opt_id, label, checked in self._toggle_items():
                y = 4 + len(left_rows)
                mark = bold("[x]") if checked else dim("[ ]")
                raw = f"  {mark} {label}"
                if self._hover_id == opt_id or focused_id == opt_id:
                    raw = _sgr("1;30;47", f"  {'[x]' if checked else '[ ]'} {label}", c)
                hits.append(HitRegion(opt_id, 2, y, 1 + left_w, y, "checkbox"))
                left_rows.append(raw)
            left_rows.append("")
            left_rows.append(bold("  AI AGENTS (click to toggle)"))
            # 2 pills per row
            pair_rows = [DEFAULT_AGENTS[i : i + 2] for i in range(0, len(DEFAULT_AGENTS), 2)]
            for prow in pair_rows:
                y = 4 + len(left_rows)
                parts: list[str] = []
                cursor_x = 4  # 1-based after "│  "
                for agent in prow:
                    aid = f"agent:{agent}"
                    on = agent in self.options.agents
                    pill = f"{'[x]' if on else '[ ]'} {agent}"
                    pill_padded = pill.ljust(16)
                    styled = _sgr("1;30;47", pill_padded, c) if (self._hover_id == aid or focused_id == aid) else (bold(pill_padded) if on else dim(pill_padded))
                    hits.append(HitRegion(aid, cursor_x, y, cursor_x + len(pill_padded) - 1, y, "agent"))
                    parts.append(styled)
                    cursor_x += len(pill_padded) + 2
                left_rows.append("  " + "  ".join(parts))
        else:
            with self._lock:
                states = dict(self._step_states)
                sel_step = self._selected_step
            done_cnt = sum(1 for st, _ in states.values() if st in ("done", "skip", "warn", "error"))
            elapsed = time.monotonic() - self._started_at
            left_rows.append(bold(f"  PIPELINE  ({done_cnt}/{len(INSTALL_STEPS)})  {elapsed:4.1f}s"))
            left_rows.append("  " + _progress_bar(done_cnt, len(INSTALL_STEPS), max(10, left_w - 10), c))
            left_rows.append(dim("  " + "─" * max(10, left_w - 4)))
            spin = _SPINNER[self._spin_idx % len(_SPINNER)]
            for key, label in INSTALL_STEPS:
                st, detail = states.get(key, ("pending", ""))
                y = 4 + len(left_rows)
                icon = {
                    "pending": dim("○"),
                    "running": bold(spin),
                    "done": _sgr("1;92", "✔", c),
                    "warn": _sgr("1;93", "▲", c),
                    "error": _sgr("1;91", "✖", c),
                    "skip": dim("–"),
                }.get(st, dim("·"))
                short = label[: max(8, left_w - 7)]
                row_txt = f"  {icon} {short}"
                if self._hover_id == key or sel_step == key:
                    row_txt = _sgr("7", f"  {'●' if sel_step == key else '▸'} {short}", c)
                hits.append(HitRegion(key, 2, y, 1 + left_w, y, "step"))
                left_rows.append(row_txt)
            if self._phase == "done" and isinstance(self._result, dict):
                ext = self._result.get("extension") or {}
                left_rows.append("")
                if ext.get("needsRelogin"):
                    left_rows.append(_sgr("1;93", "  ▲ Log out/in once for HUD v3", c))
                else:
                    left_rows.append(_sgr("1;92", "  ✔ Installation complete", c))

        # Right pane: scrollable live event log + inspector
        with self._lock:
            logs_copy = list(self._logs)
            sel_state, sel_detail = self._step_states.get(self._selected_step, ("pending", ""))
        right_rows: list[str] = []
        hdr_label = "  LIVE EVENT LOG" if self._phase != "done" else "  SUMMARY & EVENT LOG"
        max_log_lines = max(2, body_h - 4)
        max_scroll = max(0, len(logs_copy) - max_log_lines)
        self._log_scroll = max(0, min(max_scroll, self._log_scroll))
        end_idx = len(logs_copy) - self._log_scroll
        start_idx = max(0, end_idx - max_log_lines)
        pct = 100 if max_scroll == 0 else int(round(((max_scroll - self._log_scroll) / max_scroll) * 100))
        scroll_tag = dim(f"[{pct:3d}% ▲▼]")
        r_gap = max(1, right_w - _visible_len(hdr_label) - _visible_len(scroll_tag) - 2)
        right_rows.append(bold(hdr_label) + " " * r_gap + scroll_tag)
        right_rows.append(dim("  " + "─" * max(8, right_w - 4)))
        if self._phase == "done" and isinstance(self._result, dict):
            summary_line = f"  BIN: {self._result.get('launcher', '~/.local/bin/skydyve')}"
            right_rows.append(bold(summary_line))
        elif self._phase == "running":
            sel_lbl = dict(INSTALL_STEPS).get(self._selected_step, self._selected_step)
            right_rows.append(dim(f"  STEP: {sel_lbl} [{sel_state}] {sel_detail}"))
        else:
            right_rows.append(dim("  Hover/click left items · wheel scrolls log"))
        visible_logs = logs_copy[start_idx:end_idx]
        for ln in visible_logs:
            right_rows.append("  " + ln)
        # Register entire right pane as a wheel-scrollable hit region
        hits.append(HitRegion("pane:log", left_w + 3, 4, cols - 1, 3 + body_h, "pane"))

        for r_i in range(body_h):
            l_txt = left_rows[r_i] if r_i < len(left_rows) else ""
            r_txt = right_rows[r_i] if r_i < len(right_rows) else ""
            lines.append(_split_box_line(l_txt, r_txt, left_w, right_w, b))

        # Footer dock with clickable buttons
        lines.append(b("├" + "─" * left_w + "┴" + "─" * right_w + "┤"))
        foot_y = 4 + body_h + 1
        if self._phase == "config":
            b1 = _format_button(
                "▶ INSTALL SKYDYVE",
                focused=(focused_id == "btn:install"),
                hovered=(self._hover_id == "btn:install"),
                primary=True,
                danger=False,
                color=c,
            )
            b2 = _format_button(
                "✕ CANCEL",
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
            hint = dim("  Mouse: Click/Hover/Scroll · Tab · Space · Q")
            lines.append(_full_box_line(f"  {b1}   {b2}{hint}", cols, b))
        elif self._phase == "running":
            hint = dim("  Installing... scroll log with wheel · resize anytime")
            lines.append(_full_box_line(f"  {bold(_SPINNER[self._spin_idx % len(_SPINNER)])} Running Skydyve setup...{hint}", cols, b))
        else:
            bx = _format_button(
                "✓ DONE / EXIT",
                focused=True,
                hovered=(self._hover_id == "btn:exit"),
                primary=True,
                danger=False,
                color=c,
            )
            bx_w = _visible_len(bx)
            hits.append(HitRegion("btn:exit", 4, foot_y, 3 + bx_w, foot_y, "button"))
            hint = dim("  Click DONE or press Enter / Q to exit")
            lines.append(_full_box_line(f"  {bx}{hint}", cols, b))

        lines.append(b("└" + "─" * (cols - 2) + "┘"))
        return lines, hits

    def _hit_at(self, x: int, y: int) -> HitRegion | None:
        for h in reversed(self._hits):
            if h.contains(x, y):
                return h
        return None

    def _start_worker(self, runner_fn: Callable[[InstallOptions, InstallApp], dict[str, Any]]) -> None:
        self._phase = "running"
        self._started_at = time.monotonic()

        def _work() -> None:
            try:
                res = runner_fn(self.options, self)
                with self._lock:
                    self._result = res
            except Exception as exc:
                with self._lock:
                    self._worker_err = str(exc)
                self._log(f"✖ Error: {exc}")
            finally:
                self._phase = "done"
                self._worker_done.set()

        t = threading.Thread(target=_work, name="skydyve-tui-install", daemon=True)
        t.start()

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
                resized = self.term.consume_resized()
                if self._dirty or resized or self._phase == "running":
                    cols, rows = self.term.size()
                    lines, self._hits = self._build_frame(cols, rows)
                    self.term.render(lines)
                    self._dirty = False

                if self._phase == "done" and self.yes and auto_exit_on_yes:
                    time.sleep(0.05)
                    break

                events = self.term.poll_events(0.05)
                if self._phase == "running":
                    self._spin_idx += 1
                if events:
                    self._dirty = True
                for ev in events:
                    if ev.kind == "mouse_move":
                        hit = self._hit_at(ev.x, ev.y)
                        self._hover_id = hit.region_id if hit and hit.kind != "pane" else None
                    elif ev.kind == "wheel_up":
                        self._log_scroll += 3
                    elif ev.kind == "wheel_down":
                        self._log_scroll = max(0, self._log_scroll - 3)
                    elif ev.kind == "mouse_down":
                        hit = self._hit_at(ev.x, ev.y)
                        if hit is None:
                            continue
                        if hit.kind in ("checkbox", "agent") and self._phase == "config":
                            self._apply_toggle(hit.region_id)
                        elif hit.kind == "step":
                            with self._lock:
                                self._selected_step = hit.region_id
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
                        focus_list = self._focus_order()
                        if ev.value in ("tab", "down", "right") and focus_list:
                            self._focus_idx = (self._focus_idx + 1) % len(focus_list)
                        elif ev.value in ("shift_tab", "up", "left") and focus_list:
                            self._focus_idx = (self._focus_idx - 1) % len(focus_list)
                        elif ev.value == "page_up":
                            self._log_scroll += 6
                        elif ev.value == "page_down":
                            self._log_scroll = max(0, self._log_scroll - 6)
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
            "▸ Review everything Skydyve will remove on the left.",
            "▸ Click [ ✕ KEEP SKYDYVE ] or press Esc/Q to abort safely.",
        ]
        self._log_scroll = 0
        self._hover_id: str | None = None
        self._focus_idx = 0  # 0 = KEEP (safe default)
        self._hits: list[HitRegion] = []
        self._result: dict[str, Any] | None = None
        self._worker_err: str | None = None
        self._spin_idx = 0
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
        hits: list[HitRegion] = []
        lines: list[str] = []
        left_w = max(36, min(48, cols // 2 - 1))
        right_w = max(18, cols - left_w - 3)
        body_h = max(8, rows - 4)

        lines.append(red_b("┌" + "─" * (cols - 2) + "┐"))
        title = f"  ⬡ SKYDYVE // UNINSTALL v{__version__}"
        badge = "DESTRUCTIVE ACTION  ·  MOUSE + KEYBOARD  "
        gap = max(1, (cols - 2) - _visible_len(title) - _visible_len(badge))
        lines.append(_full_box_line(red_b(title) + " " * gap + dim(badge), cols, red_b))
        lines.append(red_b("├" + "─" * left_w + "┬" + "─" * right_w + "┤"))

        left_rows: list[str] = []
        if self._phase == "confirm":
            left_rows.append(red_b("  ▲ ITEMS TO BE REMOVED"))
            left_rows.append(dim("  " + "─" * max(10, left_w - 4)))
            left_rows.append("  • Stop daemon & delete ~/.local/bin/skydyve")
            left_rows.append("  • Remove MCP entries from AI clients")
            left_rows.append("  • Remove global SKILL.md files")
            left_rows.append("  • Remove plain B&W logo & .desktop entries")
            left_rows.append("  • Remove GNOME Bridge & Honeycomb HUD")
            left_rows.append("  • Revert silent accessibility settings")
            left_rows.append("  • Delete ~/.config & ~/.local/share/skydyve")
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
                icon = {"pending": dim("○"), "running": bold(spin), "done": _sgr("1;92", "✔", c), "error": red_b("✖")}.get(st, dim("·"))
                left_rows.append(f"  {icon} {label[: max(8, left_w - 7)]}")

        with self._lock:
            logs_copy = list(self._logs)
        max_log = max(2, body_h - 3)
        max_scroll = max(0, len(logs_copy) - max_log)
        self._log_scroll = max(0, min(max_scroll, self._log_scroll))
        end = len(logs_copy) - self._log_scroll
        start = max(0, end - max_log)
        right_rows = [bold("  UNINSTALL LOG"), dim("  " + "─" * max(8, right_w - 4))]
        for ln in logs_copy[start:end]:
            right_rows.append("  " + ln)
        hits.append(HitRegion("pane:log", left_w + 3, 4, cols - 1, 3 + body_h, "pane"))

        for r_i in range(body_h):
            lines.append(_split_box_line(left_rows[r_i] if r_i < len(left_rows) else "", right_rows[r_i] if r_i < len(right_rows) else "", left_w, right_w, red_b))

        lines.append(red_b("├" + "─" * left_w + "┴" + "─" * right_w + "┤"))
        foot_y = 4 + body_h + 1
        if self._phase == "confirm":
            b_keep = _format_button(
                "✕ KEEP SKYDYVE (DEFAULT)",
                focused=(self._focus_idx == 0),
                hovered=(self._hover_id == "btn:keep"),
                primary=True,
                danger=False,
                color=c,
            )
            b_go = _format_button(
                "⚠ CONFIRM UNINSTALL",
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
            lines.append(_full_box_line(f"  {b_keep}   {b_go}", cols, red_b))
        elif self._phase == "running":
            lines.append(_full_box_line(f"  {bold(_SPINNER[self._spin_idx % len(_SPINNER)])} Removing Skydyve...", cols, red_b))
        else:
            bx = _format_button("✓ EXIT", focused=True, hovered=(self._hover_id == "btn:exit"), primary=True, danger=False, color=c)
            hits.append(HitRegion("btn:exit", 4, foot_y, 3 + _visible_len(bx), foot_y, "button"))
            lines.append(_full_box_line(f"  {bx}  {dim('Click EXIT or press Enter / Q')}", cols, red_b))
        lines.append(red_b("└" + "─" * (cols - 2) + "┘"))
        return lines, hits

    def _start_worker(self, runner_fn: Callable[[UninstallApp], dict[str, Any]]) -> None:
        self._phase = "running"

        def _work() -> None:
            try:
                self._result = runner_fn(self)
            except Exception as exc:
                self._worker_err = str(exc)
                with self._lock:
                    self._logs.append(f"✖ Error: {exc}")
            finally:
                self._phase = "done"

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
                resized = self.term.consume_resized()
                if self._dirty or resized or self._phase == "running":
                    cols, rows = self.term.size()
                    lines, self._hits = self._build_frame(cols, rows)
                    self.term.render(lines)
                    self._dirty = False
                if self._phase == "done" and self.yes and auto_exit_on_yes:
                    time.sleep(0.05)
                    break
                events = self.term.poll_events(0.05)
                if self._phase == "running":
                    self._spin_idx += 1
                if events:
                    self._dirty = True
                for ev in events:
                    if ev.kind == "mouse_move":
                        hit = next((h for h in reversed(self._hits) if h.contains(ev.x, ev.y)), None)
                        self._hover_id = hit.region_id if hit and hit.kind != "pane" else None
                    elif ev.kind == "wheel_up":
                        self._log_scroll += 3
                    elif ev.kind == "wheel_down":
                        self._log_scroll = max(0, self._log_scroll - 3)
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
