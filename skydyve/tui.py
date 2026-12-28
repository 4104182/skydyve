"""Zero-dependency sci-fi TUI for Skydyve install and uninstall confirmation."""

from __future__ import annotations

import os
import shutil
import sys
import threading
import time
from typing import Any, TextIO

from skydyve import __version__

INSTALL_STEPS: list[tuple[str, str]] = [
    ("deps", "System dependencies"),
    ("launcher", "CLI launcher (~/.local/bin/skydyve)"),
    ("logo", "Logo icons & desktop entry"),
    ("autostart", "Login autostart daemon"),
    ("a11y", "Silent accessibility bus"),
    ("uinput", "/dev/uinput uaccess rule"),
    ("extension", "GNOME Shell bridge & sculpted HUD"),
    ("mcp", "MCP server & global SKILL.md"),
    ("pairing", "Wayland RemoteDesktop pairing"),
]

UNINSTALL_STEPS: list[tuple[str, str]] = [
    ("agents", "Remove MCP entries from AI clients"),
    ("skills", "Remove global SKILL.md files"),
    ("a11y", "Revert silent accessibility settings"),
    ("extension", "Remove GNOME bridge & sculpted HUD"),
    ("autostart", "Remove login autostart entry"),
    ("logo", "Remove logo icons & desktop entry"),
    ("cleanup", "Stop daemon & remove local state"),
]

_SPINNER = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")


def should_use_tui(
    *,
    json_out: bool = False,
    plain: bool = False,
    stream: TextIO | None = None,
) -> bool:
    """Return True when the sci-fi TUI should be rendered."""
    if json_out or plain:
        return False
    if os.environ.get("SKYDYVE_TUI") == "1":
        return True
    target = stream if stream is not None else sys.stdout
    try:
        return bool(target.isatty())
    except Exception:
        return False


def _color_enabled(stream: TextIO) -> bool:
    if os.environ.get("NO_COLOR"):
        return False
    if os.environ.get("SKYDYVE_TUI") == "1":
        return True
    try:
        return bool(stream.isatty())
    except Exception:
        return False


class _Theme:
    def __init__(self, enabled: bool) -> None:
        self.enabled = enabled

    def wrap(self, code: str, text: str) -> str:
        if not self.enabled:
            return text
        return f"\033[{code}m{text}\033[0m"

    def cyan(self, t: str) -> str:
        return self.wrap("36", t)

    def bcyan(self, t: str) -> str:
        return self.wrap("1;96", t)

    def green(self, t: str) -> str:
        return self.wrap("1;92", t)

    def amber(self, t: str) -> str:
        return self.wrap("1;93", t)

    def red(self, t: str) -> str:
        return self.wrap("1;91", t)

    def dim(self, t: str) -> str:
        return self.wrap("2;37", t)

    def bold(self, t: str) -> str:
        return self.wrap("1;97", t)


def _strip_ansi(text: str) -> str:
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        if text[i] == "\033" and i + 1 < n and text[i + 1] == "[":
            i += 2
            while i < n and text[i] not in "mKJH":
                i += 1
            i += 1
            continue
        out.append(text[i])
        i += 1
    return "".join(out)


def _box_line(inner: str, width: int, color_fn: Any) -> str:
    vis_len = len(_strip_ansi(inner))
    pad = max(0, width - 4 - vis_len)
    return f"{color_fn('│')} {inner}{' ' * pad} {color_fn('│')}"


class _ChecklistTUI:
    def __init__(
        self,
        title: str,
        subtitle: str,
        steps: list[tuple[str, str]],
        *,
        accent: str = "cyan",
        stream: TextIO | None = None,
    ) -> None:
        self._title = title
        self._subtitle = subtitle
        self._steps = list(steps)
        self._stream = stream if stream is not None else sys.stdout
        self._theme = _Theme(_color_enabled(self._stream))
        self._accent_fn = self._theme.red if accent == "red" else self._theme.cyan
        self._title_fn = self._theme.red if accent == "red" else self._theme.bcyan
        try:
            cols = shutil.get_terminal_size((76, 24)).columns
        except Exception:
            cols = 76
        self._width = max(58, min(78, cols - 2))
        self._states: dict[str, tuple[str, str]] = {k: ("pending", "") for k, _ in self._steps}
        self._is_tty = False
        try:
            self._is_tty = bool(self._stream.isatty())
        except Exception:
            self._is_tty = False
        self._rendered_lines = 0
        self._spin_idx = 0
        self._paused = False
        self._header_printed = False
        self._lock = threading.Lock()

    def _bar(self, done: int, total: int, bar_w: int = 22) -> str:
        total = max(1, total)
        filled = int(round((done / total) * bar_w))
        pct = int(round((done / total) * 100))
        bar = "█" * filled + "░" * (bar_w - filled)
        colored = self._theme.green(bar[:filled]) + self._theme.dim(bar[filled:]) if self._theme.enabled else bar
        return f"[{colored}] {pct:3d}%"

    def _icon(self, state: str) -> str:
        if state == "running":
            return self._theme.bcyan(_SPINNER[self._spin_idx % len(_SPINNER)])
        if state == "done":
            return self._theme.green("✔")
        if state == "warn":
            return self._theme.amber("▲")
        if state == "skip":
            return self._theme.dim("–")
        if state == "error":
            return self._theme.red("✖")
        return self._theme.dim("○")

    def _top_border(self) -> str:
        return self._accent_fn("╭" + "─" * (self._width - 2) + "╮")

    def _mid_border(self) -> str:
        return self._accent_fn("├" + "─" * (self._width - 2) + "┤")

    def _bot_border(self) -> str:
        return self._accent_fn("╰" + "─" * (self._width - 2) + "╯")

    def _build_lines(self) -> list[str]:
        done_count = sum(1 for st, _ in self._states.values() if st in ("done", "warn", "skip", "error"))
        lines = [
            self._top_border(),
            _box_line(f"{self._title_fn(self._title)}  {self._theme.dim('v' + __version__)}", self._width, self._accent_fn),
            _box_line(f"{self._theme.dim(self._subtitle)}", self._width, self._accent_fn),
            _box_line(self._bar(done_count, len(self._steps)), self._width, self._accent_fn),
            self._mid_border(),
        ]
        for key, label in self._steps:
            st, detail = self._states.get(key, ("pending", ""))
            icon = self._icon(st)
            max_detail = max(10, self._width - 10 - len(label))
            short_detail = detail if len(detail) <= max_detail else detail[: max_detail - 1] + "…"
            body = f"{icon} {label:<34} {self._theme.dim(short_detail)}"
            if len(_strip_ansi(body)) > self._width - 4:
                body = f"{icon} {label} {self._theme.dim(short_detail)}"
                if len(_strip_ansi(body)) > self._width - 4:
                    body = f"{icon} {label}"
            lines.append(_box_line(body, self._width, self._accent_fn))
        lines.append(self._bot_border())
        return lines

    def start(self) -> None:
        with self._lock:
            self._header_printed = True
            if self._is_tty:
                self._redraw_locked()
            else:
                self._stream.write(self._top_border() + "\n")
                self._stream.write(_box_line(f"{self._title_fn(self._title)}  {self._theme.dim('v' + __version__)}", self._width, self._accent_fn) + "\n")
                self._stream.write(_box_line(self._theme.dim(self._subtitle), self._width, self._accent_fn) + "\n")
                self._stream.write(self._bot_border() + "\n")
                self._stream.flush()

    def update(self, step: str, state: str, detail: str = "") -> None:
        with self._lock:
            self._spin_idx += 1
            self._states[step] = (state, detail)
            if self._paused:
                return
            if self._is_tty:
                self._redraw_locked()
            else:
                if state != "running":
                    label = dict(self._steps).get(step, step)
                    line = f"  {self._icon(state)} {label}"
                    if detail:
                        line += f"  {self._theme.dim('— ' + detail)}"
                    self._stream.write(line + "\n")
                    self._stream.flush()

    def pause(self) -> None:
        with self._lock:
            self._paused = True

    def resume(self) -> None:
        with self._lock:
            self._paused = False
            if self._is_tty and self._header_printed:
                self._rendered_lines = 0

    def _redraw_locked(self) -> None:
        lines = self._build_lines()
        if self._rendered_lines > 0:
            self._stream.write(f"\033[{self._rendered_lines}A")
        for line in lines:
            self._stream.write(f"\r\033[2K{line}\n")
        self._stream.flush()
        self._rendered_lines = len(lines)

    def render_card(self, heading: str, rows: list[str], *, accent: str | None = None) -> None:
        afn = self._theme.amber if accent == "amber" else (self._theme.red if accent == "red" else self._theme.green)
        lines = [
            afn("╭" + "─" * (self._width - 2) + "╮"),
            _box_line(afn(heading), self._width, afn),
            afn("├" + "─" * (self._width - 2) + "┤"),
        ]
        for row in rows:
            lines.append(_box_line(row, self._width, afn))
        lines.append(afn("╰" + "─" * (self._width - 2) + "╯"))
        with self._lock:
            self._stream.write("\n".join(lines) + "\n")
            self._stream.flush()


class InstallTUI(_ChecklistTUI):
    """Sci-fi terminal UI for `skydyve install`."""

    def __init__(self, *, stream: TextIO | None = None) -> None:
        super().__init__(
            "◈ SKYDYVE // INSTALLER",
            "OS-level background desktop control · model-powered Voice Mode",
            INSTALL_STEPS,
            accent="cyan",
            stream=stream,
        )

    def render_summary(self, result: dict[str, Any]) -> None:
        dep_res = result.get("dependencyInstall") or {}
        req_ok = bool(dep_res.get("requiredOk", dep_res.get("ok", True)))
        ext = result.get("extension") or {}
        agents = result.get("configuredAgents") or []
        skills = result.get("installedSkills") or []
        logo = result.get("logo") or {}
        rows = [
            f"{self._theme.bold('Launcher:')}  {result.get('launcher', '~/.local/bin/skydyve')}",
            f"{self._theme.bold('Logo:')}      {logo.get('svgPath') or 'skipped'}",
            f"{self._theme.bold('MCP:')}       {len(agents)} agent(s) ({', '.join(agents[:5]) or 'none'})",
            f"{self._theme.bold('Skills:')}    {len(skills)} global SKILL.md dir(s)",
            f"{self._theme.bold('Log:')}       ~/.local/share/skydyve/daemon.log",
        ]
        if ext.get("needsRelogin"):
            rows.append(self._theme.amber("▲ Log out and back in once to load the GNOME bridge & HUD."))
        pair = result.get("pairing") or {}
        if pair.get("skippedNonInteractive") or pair.get("needsPairing"):
            rows.append(self._theme.amber("▲ Run `skydyve pair` once for Wayland ScreenCast pairing."))
        rows.append(self._theme.dim("Verify: skydyve status   ·   Voice: skydyve voice status"))
        self.render_card(
            "✔ SKYDYVE INSTALLATION COMPLETE" if req_ok else "▲ INSTALL FINISHED WITH WARNINGS",
            rows,
            accent="green" if req_ok else "amber",
        )


class UninstallTUI(_ChecklistTUI):
    """Sci-fi confirmation dialogue and progress TUI for `skydyve uninstall`."""

    def __init__(self, *, stream: TextIO | None = None) -> None:
        super().__init__(
            "◈ SKYDYVE // UNINSTALL",
            "Remove Skydyve daemon, MCP links, skills, icons, and local data",
            UNINSTALL_STEPS,
            accent="red",
            stream=stream,
        )

    def confirm(self, in_stream: TextIO | None = None) -> bool:
        """Display a framed sci-fi confirmation dialogue and wait for explicit y/N."""
        items = [
            "• Stop the Skydyve daemon & remove ~/.local/bin/skydyve",
            "• Remove Skydyve MCP entries from detected AI clients",
            "• Remove global SKILL.md files & Skydyve icons/.desktop/autostart",
            "• Remove GNOME Shell bridge extension & top-right HUD",
            "• Revert silent accessibility settings (no audio reader touched)",
            "• Delete ~/.config/skydyve, ~/.local/share/skydyve & restore-token",
        ]
        self.render_card("▲ CONFIRM SKYDYVE UNINSTALL", items, accent="red")
        prompt = f"{self._theme.amber('?')} Proceed with Skydyve uninstall? {self._theme.dim('[y/N]')} "
        reader = in_stream if in_stream is not None else sys.stdin
        with self._lock:
            self._stream.write(prompt)
            self._stream.flush()
        try:
            reply = reader.readline()
        except (OSError, EOFError, KeyboardInterrupt):
            reply = ""
        answer = (reply or "").strip().lower()
        if answer in ("y", "yes"):
            return True
        self.render_card(
            "– UNINSTALL CANCELLED",
            [self._theme.dim("No files, configs, or running services were changed.")],
            accent="amber",
        )
        return False

    def render_summary(self, result: dict[str, Any]) -> None:
        rows = [
            f"{self._theme.bold('MCP removed:')}    {len(result.get('removedAgents') or [])} config(s)",
            f"{self._theme.bold('Skills removed:')} {len(result.get('removedSkills') or [])} dir(s)",
            f"{self._theme.bold('Launcher:')}       {'removed' if result.get('launcherRemoved') else 'not found'}",
            f"{self._theme.bold('Icons/desktop:')}  {len((result.get('logo') or {}).get('removed') or [])} file(s) removed",
        ]
        if result.get("uinputNote"):
            rows.append(self._theme.amber(f"▲ {result['uinputNote']}"))
        self.render_card("✔ SKYDYVE UNINSTALLED", rows, accent="green")
