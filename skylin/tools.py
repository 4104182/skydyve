"""Core SkyLin tools, schemas, launch preparation, and progressive fallback execution engine."""

from __future__ import annotations

import configparser
import os
import shlex
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from PIL import Image

from skylin.a11y import ocr as ocr_mod
from skylin.a11y.snapshot import RefEntry, SnapshotManager
from skylin.a11y.tree import (
    focus_window,
    get_dbus_a11y_status,
    grab_node_focus,
    is_atspi_available,
    is_chromium_or_electron,
    list_apps,
    list_windows,
    perform_node_action,
    resolve_window,
    set_node_text,
    window_action,
)
from skylin.backends.base import BackendError, DesktopBackend
from skylin.backends.overlay import (
    compute_screenshot_diff,
    draw_coordinate_grid,
    draw_ref_labels,
)
from skylin.config import (
    DEFAULT_A11Y_ENV,
    SCREENSHOTS_DIR,
    detect_session_type,
    ensure_dirs,
    load_settings,
)
from skylin.user_guard import UserActiveError, UserPriorityGuard


DESKTOP_SEARCH_DIRS: tuple[Path, ...] = (
    Path.home() / ".local" / "share" / "applications",
    Path("/usr/local/share/applications"),
    Path("/usr/share/applications"),
    Path("/var/lib/flatpak/exports/share/applications"),
    Path.home() / ".local" / "share" / "flatpak" / "exports" / "share" / "applications",
    Path("/var/lib/snapd/desktop/applications"),
)

_FIELD_CODES = {"%f", "%F", "%u", "%U", "%d", "%D", "%n", "%N", "%i", "%c", "%k", "%v", "%m"}


def parse_desktop_exec(exec_line: str) -> list[str]:
    """Parse a freedesktop .desktop Exec= line and strip field codes (%u, %F, ...)."""
    tokens = shlex.split(exec_line)
    return [tok for tok in tokens if tok not in _FIELD_CODES]


def find_desktop_file(app_id: str) -> Path | None:
    """Locate a .desktop entry matching `app_id` (with or without .desktop suffix)."""
    candidates = [app_id] if app_id.endswith(".desktop") else [f"{app_id}.desktop", app_id]
    for directory in DESKTOP_SEARCH_DIRS:
        if not directory.is_dir():
            continue
        for name in candidates:
            path = directory / name
            if path.is_file():
                return path
    return None


def read_desktop_exec(path: Path) -> str | None:
    """Read the Exec= value from a [Desktop Entry] section."""
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read(path, encoding="utf-8")
        if parser.has_section("Desktop Entry") and parser.has_option("Desktop Entry", "Exec"):
            return parser.get("Desktop Entry", "Exec")
    except (configparser.Error, OSError):
        pass
    return None


def prepare_launch_spec(
    target: str,
    args: list[str] | None = None,
    *,
    no_a11y_flags: bool = False,
    base_env: dict[str, str] | None = None,
    desktop_lookup: Any = find_desktop_file,
    exec_reader: Any = read_desktop_exec,
) -> dict[str, Any]:
    """Build command + environment with accessibility flags auto-enabled for launched apps."""
    env = dict(os.environ if base_env is None else base_env)
    for k, v in DEFAULT_A11Y_ENV.items():
        if k == "GTK_MODULES":
            existing = env.get(k, "")
            parts = [p for p in existing.split(":") if p]
            for mod in v.split(":"):
                if mod not in parts:
                    parts.append(mod)
            env[k] = ":".join(parts)
        else:
            env[k] = v

    extra_args = list(args or [])
    is_uri = "://" in target or (
        Path(target).exists()
        and not os.access(target, os.X_OK)
        and not target.endswith(".desktop")
    )
    if is_uri:
        return {
            "cmd": ["xdg-open", target],
            "env": env,
            "a11yFlagAdded": False,
            "kind": "uri",
        }

    desktop_path = desktop_lookup(target)
    if desktop_path is not None:
        exec_line = exec_reader(desktop_path)
        if exec_line:
            cmd = parse_desktop_exec(exec_line) + extra_args
            exe_name = cmd[0] if cmd else ""
            a11y_added = False
            if (
                not no_a11y_flags
                and is_chromium_or_electron(target, exe_name, exec_line)
                and not any(a.startswith("--force-renderer-accessibility") for a in cmd)
            ):
                cmd.append("--force-renderer-accessibility")
                a11y_added = True
            return {
                "cmd": cmd,
                "env": env,
                "a11yFlagAdded": a11y_added,
                "kind": "desktop",
                "desktopFile": str(desktop_path),
            }
        return {
            "cmd": ["gtk-launch", desktop_path.name],
            "env": env,
            "a11yFlagAdded": False,
            "kind": "gtk-launch",
            "desktopFile": str(desktop_path),
        }

    # Direct command string or executable name
    cmd_parts = shlex.split(target) + extra_args
    exe_name = cmd_parts[0] if cmd_parts else ""
    a11y_added = False
    if (
        not no_a11y_flags
        and is_chromium_or_electron(exe_name, exe_name, " ".join(cmd_parts))
        and not any(a.startswith("--force-renderer-accessibility") for a in cmd_parts)
    ):
        cmd_parts.append("--force-renderer-accessibility")
        a11y_added = True
    return {
        "cmd": cmd_parts,
        "env": env,
        "a11yFlagAdded": a11y_added,
        "kind": "command",
    }


TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "name": "status",
        "description": (
            "Report SkyLin health: session type (wayland/x11), daemon state, AT-SPI2 & "
            "org.a11y.Status state, optional Tesseract OCR availability, portal/PipeWire "
            "pairing status, active window (with /proc info), and nextStep."
        ),
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "windows",
        "description": (
            "List open desktop windows (w1, w2, ...) enriched with /proc/<pid> metadata, "
            "or focus/close/minimize/maximize a window."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["list", "focus", "close", "minimize", "maximize"],
                    "default": "list",
                },
                "window": {"type": "string", "description": "Window id (e.g. w1), app name, or title substring."},
                "force": {"type": "boolean", "default": False, "description": "Proceed even if user input was recently detected (only when explicitly permitted)."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "launch",
        "description": (
            "Launch an application (.desktop id, command, or file/URL) with accessibility "
            "env vars and automatic --force-renderer-accessibility for Chromium/Electron apps."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": ".desktop id, executable/command, file path, or URL."},
                "args": {"type": "array", "items": {"type": "string"}},
                "waitSeconds": {"type": "number", "default": 5.0},
                "noA11yFlags": {"type": "boolean", "default": False},
            },
            "required": ["target"],
            "additionalProperties": False,
        },
    },
    {
        "name": "snapshot",
        "description": (
            "Return a compact semantic UI outline of a window with clickable refs (e1, e2...). "
            "Automatically wakes shallow Chromium/Electron trees and falls back to local OCR "
            "(o1, o2...) when AT-SPI2 is sparse and tesseract is installed."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "window": {"type": "string", "description": "Window id (w1), app name, or title substring."},
                "interactive": {"type": "boolean", "default": False},
                "find": {"type": "string", "description": "Substring or /regex/flags filter."},
                "context": {"type": "integer", "default": 2},
                "diff": {"type": "boolean", "default": False},
                "delta": {"type": "boolean", "default": False},
                "within": {"type": "string", "description": "Limit snapshot to subtree of an e* ref."},
                "depth": {"type": "integer", "default": 10},
                "maxItems": {"type": "integer", "default": 100},
                "ocr": {"type": "string", "enum": ["auto", "always", "never"], "default": "auto"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "click",
        "description": (
            "Click a snapshot ref (e* uses AT-SPI2 action -> pointer -> focus+Enter; "
            "o* clicks OCR box center) or explicit screen coordinates (x, y)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "ref": {"type": "string"},
                "x": {"type": "number"},
                "y": {"type": "number"},
                "window": {"type": "string"},
                "button": {"type": "string", "enum": ["left", "right", "middle"], "default": "left"},
                "double": {"type": "boolean", "default": False},
                "pointer": {"type": "boolean", "default": False},
                "force": {"type": "boolean", "default": False, "description": "Proceed even if user input was recently detected (only when explicitly permitted)."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "fill",
        "description": (
            "Set text inside an input ref (AT-SPI2 EditableText -> focus + Ctrl+A + type "
            "or clipboard Ctrl+V paste when paste=true or text is long/multiline)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "ref": {"type": "string"},
                "text": {"type": "string"},
                "window": {"type": "string"},
                "paste": {"type": "boolean", "default": False},
                "clear": {"type": "boolean", "default": True},
                "force": {"type": "boolean", "default": False, "description": "Proceed even if user input was recently detected (only when explicitly permitted)."},
            },
            "required": ["ref", "text"],
            "additionalProperties": False,
        },
    },
    {
        "name": "type",
        "description": "Type literal text into the focused control (or optional ref) using keyboard events or paste.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string"},
                "ref": {"type": "string"},
                "window": {"type": "string"},
                "paste": {"type": "boolean", "default": False},
                "force": {"type": "boolean", "default": False, "description": "Proceed even if user input was recently detected (only when explicitly permitted)."},
            },
            "required": ["text"],
            "additionalProperties": False,
        },
    },
    {
        "name": "press",
        "description": "Press a key or shortcut combo such as 'Return', 'Escape', 'Control+C', 'Alt+Tab', or 'Super'.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "combo": {"type": "string"},
                "ref": {"type": "string"},
                "window": {"type": "string"},
                "force": {"type": "boolean", "default": False, "description": "Proceed even if user input was recently detected (only when explicitly permitted)."},
            },
            "required": ["combo"],
            "additionalProperties": False,
        },
    },
    {
        "name": "hover",
        "description": "Move the pointer to a ref (with known coordinates) or explicit screen coordinates.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "ref": {"type": "string"},
                "x": {"type": "number"},
                "y": {"type": "number"},
                "window": {"type": "string"},
                "force": {"type": "boolean", "default": False, "description": "Proceed even if user input was recently detected (only when explicitly permitted)."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "drag",
        "description": "Drag with the mouse from (x1, y1) or fromRef to (x2, y2) or toRef.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "x1": {"type": "number"},
                "y1": {"type": "number"},
                "x2": {"type": "number"},
                "y2": {"type": "number"},
                "fromRef": {"type": "string"},
                "toRef": {"type": "string"},
                "window": {"type": "string"},
                "button": {"type": "string", "enum": ["left", "right", "middle"], "default": "left"},
                "force": {"type": "boolean", "default": False, "description": "Proceed even if user input was recently detected (only when explicitly permitted)."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "scroll",
        "description": "Scroll horizontally (dx) or vertically (dy) at optional ref or screen coordinates.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "dx": {"type": "number", "default": 0},
                "dy": {"type": "number", "default": 0},
                "x": {"type": "number"},
                "y": {"type": "number"},
                "ref": {"type": "string"},
                "window": {"type": "string"},
                "force": {"type": "boolean", "default": False, "description": "Proceed even if user input was recently detected (only when explicitly permitted)."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "screenshot",
        "description": (
            "Capture the desktop (or region) as PNG. Supports --grid for a labeled screen-coordinate "
            "grid overlay and --labels for bounding-box badges on known e*/o* refs."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "output": {"type": "string"},
                "region": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "minItems": 4,
                    "maxItems": 4,
                    "description": "[x, y, width, height] in screen pixels.",
                },
                "maxWidth": {"type": "integer"},
                "grid": {"type": "boolean", "default": False},
                "gridStep": {"type": "integer", "default": 100},
                "labels": {"type": "boolean", "default": False},
                "window": {"type": "string"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "screenshot_diff",
        "description": "Capture a fresh screenshot and compare it against a baseline PNG path.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "baseline": {"type": "string"},
                "region": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "minItems": 4,
                    "maxItems": 4,
                },
                "maxWidth": {"type": "integer"},
                "threshold": {"type": "integer", "default": 12},
            },
            "required": ["baseline"],
            "additionalProperties": False,
        },
    },
    {
        "name": "wait_for",
        "description": "Poll desktop state until text, textGone, window, app, or ref condition is met.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string"},
                "textGone": {"type": "string"},
                "window": {"type": "string"},
                "app": {"type": "string"},
                "ref": {"type": "string"},
                "timeout": {"type": "number", "default": 10.0},
                "ocr": {"type": "boolean", "default": False},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "clipboard",
        "description": "Read, write, or copy the focused selection (copy_focused sends Ctrl+C and reads clipboard).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["get", "set", "copy_focused"], "default": "get"},
                "text": {"type": "string"},
                "force": {"type": "boolean", "default": False, "description": "Proceed even if user input was recently detected (only when explicitly permitted)."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "handoff",
        "description": (
            "Pause and notify the user (desktop notification with Continue button or `skylin resume`) "
            "for human-only steps like sudo passwords, 2FA, passkeys, or visual challenges."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "message": {"type": "string"},
                "timeout": {"type": "number", "default": 300.0},
            },
            "required": ["message"],
            "additionalProperties": False,
        },
    },
    {
        "name": "run_steps",
        "description": "Run an ordered list of {tool, args} steps sequentially in one call.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "steps": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "tool": {"type": "string"},
                            "args": {"type": "object"},
                        },
                        "required": ["tool"],
                    },
                },
            },
            "required": ["steps"],
            "additionalProperties": False,
        },
    },
]


class SkyLinEngine:
    """Stateful execution engine hosted inside the SkyLin daemon."""

    def __init__(
        self,
        backend: DesktopBackend,
        user_guard: UserPriorityGuard | None = None,
    ) -> None:
        self.backend = backend
        self.snapshots = SnapshotManager()
        if user_guard is None:
            settings = load_settings()
            self.user_guard = UserPriorityGuard(
                enabled=bool(settings.get("userPriority", True)),
                idle_threshold_ms=int(settings.get("userIdleThresholdMs", 2000)),
                yield_wait_seconds=float(settings.get("yieldWaitSeconds", 3.0)),
            )
        else:
            self.user_guard = user_guard
        self._handoffs: dict[str, threading.Event] = {}
        self._handoff_lock = threading.Lock()

    def dispatch(self, tool_name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        params = args or {}
        name = tool_name.replace("-", "_")
        handlers = {
            "status": self._tool_status,
            "windows": self._tool_windows,
            "launch": self._tool_launch,
            "snapshot": self._tool_snapshot,
            "click": self._tool_click,
            "fill": self._tool_fill,
            "type": self._tool_type,
            "press": self._tool_press,
            "hover": self._tool_hover,
            "drag": self._tool_drag,
            "scroll": self._tool_scroll,
            "screenshot": self._tool_screenshot,
            "screenshot_diff": self._tool_screenshot_diff,
            "wait_for": self._tool_wait_for,
            "clipboard": self._tool_clipboard,
            "handoff": self._tool_handoff,
            "run_steps": self._tool_run_steps,
        }
        handler = handlers.get(name)
        if handler is None:
            raise ValueError(f"Unknown tool: {tool_name!r}")
        try:
            return handler(params)
        except UserActiveError as exc:
            return {
                "ok": False,
                "yieldedToUser": True,
                "userIdleMs": exc.idle_ms,
                "message": str(exc),
            }

    def resume_handoff(self, handoff_id: str | None = None) -> dict[str, Any]:
        with self._handoff_lock:
            if handoff_id:
                ev = self._handoffs.get(handoff_id)
                if ev is None:
                    return {"resumed": False, "error": f"Unknown handoff id: {handoff_id}"}
                ev.set()
                self.backend.remove_handoff_notification(handoff_id)
                return {"resumed": True, "id": handoff_id}
            resumed: list[str] = []
            for hid, ev in list(self._handoffs.items()):
                ev.set()
                self.backend.remove_handoff_notification(hid)
                resumed.append(hid)
            return {"resumed": bool(resumed), "ids": resumed}

    def _tool_status(self, _args: dict[str, Any]) -> dict[str, Any]:
        bstatus = self.backend.status()
        wins = list_windows()
        active = resolve_window(None, wins)
        apps = list_apps()
        ocr_ok = ocr_mod.is_available()
        dbus_a11y = get_dbus_a11y_status()
        next_step = bstatus.get("nextStep")
        if not next_step and not ocr_ok:
            next_step = "Optional: install tesseract-ocr (`sudo apt install tesseract-ocr`) to enable Tier 2 OCR fallback."
        return {
            "daemon": "running",
            "sessionType": detect_session_type(),
            "backend": bstatus,
            "atspi": {
                "available": is_atspi_available(),
                "appsCount": len(apps),
                "windowsCount": len(wins),
                "dbusStatus": dbus_a11y,
            },
            "ocr": {
                "available": ocr_ok,
                "engine": "tesseract" if ocr_ok else None,
            },
            "userPriority": self.user_guard.status(),
            "activeWindow": active.to_dict() if active else None,
            "nextStep": next_step,
        }

    def _tool_windows(self, args: dict[str, Any]) -> dict[str, Any]:
        action = str(args.get("action") or "list").lower()
        wins = list_windows()
        if action == "list":
            return {"windows": [w.to_dict() for w in wins]}

        self.user_guard.ensure_user_idle(force=bool(args.get("force", False)))
        query = args.get("window")
        win = resolve_window(query, wins)
        if win is None:
            raise ValueError(f"Window not found: {query!r}")
        ok = window_action(win, action, session_type=self.backend.session_type)
        self.user_guard.mark_skylin_input()
        return {"ok": ok, "action": action, "window": win.to_dict()}

    def _tool_launch(self, args: dict[str, Any]) -> dict[str, Any]:
        target = str(args["target"])
        extra = [str(a) for a in (args.get("args") or [])]
        wait_seconds = float(args.get("waitSeconds", 5.0))
        no_a11y_flags = bool(args.get("noA11yFlags", False))

        before_ids = {(w.pid, w.title) for w in list_windows()}
        spec = prepare_launch_spec(target, extra, no_a11y_flags=no_a11y_flags)
        cmd = spec["cmd"]
        if not cmd:
            raise ValueError(f"Could not resolve launch command for {target!r}")
        if not shutil.which(cmd[0]) and not Path(cmd[0]).exists():
            raise FileNotFoundError(f"Executable not found: {cmd[0]!r}")

        proc = subprocess.Popen(
            cmd,
            env=spec["env"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        # Reap child exit status in background so launched apps do not become zombies.
        threading.Thread(target=proc.wait, daemon=True).start()

        new_win = None
        if wait_seconds > 0:
            deadline = time.monotonic() + wait_seconds
            needle = Path(target).stem.lower()
            while time.monotonic() < deadline:
                wins = list_windows()
                for w in wins:
                    if (w.pid, w.title) not in before_ids:
                        if w.pid == proc.pid or needle in w.app.lower() or needle in w.title.lower():
                            new_win = w
                            break
                if new_win is not None:
                    break
                time.sleep(0.25)

        return {
            "launched": True,
            "pid": proc.pid,
            "command": cmd,
            "kind": spec["kind"],
            "a11yFlagAdded": spec["a11yFlagAdded"],
            "window": new_win.to_dict() if new_win else None,
        }

    def _run_ocr_capture(self) -> list[ocr_mod.OcrItem]:
        if not ocr_mod.is_available():
            return []
        try:
            ensure_dirs()
            tmp = SCREENSHOTS_DIR / f"ocr-{int(time.time() * 1000)}-{uuid.uuid4().hex[:6]}.png"
            meta = self.backend.screenshot(output_path=tmp)
            try:
                return ocr_mod.run_ocr(
                    meta["path"],
                    offset=(meta.get("offsetX", 0), meta.get("offsetY", 0)),
                    scale_x=meta.get("scaleX", 1.0),
                    scale_y=meta.get("scaleY", 1.0),
                )
            finally:
                try:
                    tmp.unlink()
                except OSError:
                    pass
        except BackendError:
            return []

    def _tool_snapshot(self, args: dict[str, Any]) -> dict[str, Any]:
        win = resolve_window(args.get("window"))
        if win is None:
            raise ValueError("No desktop windows found via AT-SPI2.")
        return self.snapshots.snapshot_window(
            win,
            depth=int(args.get("depth", 10)),
            interactive=bool(args.get("interactive", False)),
            find=args.get("find"),
            context=int(args.get("context", 2)),
            diff=bool(args.get("diff", False)),
            delta=bool(args.get("delta", False)),
            within=args.get("within"),
            max_items=int(args.get("maxItems", 100)),
            ocr=str(args.get("ocr") or "auto"),
            ocr_runner=self._run_ocr_capture,
        )

    def _entry_has_valid_global_coords(self, entry: RefEntry) -> bool:
        if entry.cx is None or entry.cy is None:
            return False
        if entry.kind == "ocr":
            return True
        if self.backend.session_type == "x11":
            return True
        # On Wayland, native GTK/Qt windows report (0,0) frame origin and window-relative child coords.
        w_ext = entry.window_extents
        if w_ext is not None:
            wx, wy, ww, wh = w_ext
            if wx == 0 and wy == 0:
                screen = self.backend.status().get("screenSize")
                if screen and len(screen) == 2:
                    sw, sh = int(screen[0]), int(screen[1])
                    if ww >= sw - 4 and wh >= sh - 80:
                        return True
                return False
            if wx > 0 or wy > 0:
                return True
        return False

    def _tool_click(self, args: dict[str, Any]) -> dict[str, Any]:
        button = str(args.get("button") or "left")
        count = 2 if args.get("double") else 1
        force_pointer = bool(args.get("pointer", False))
        force = bool(args.get("force", False))
        ref_id = args.get("ref")

        if ref_id:
            entry = self.snapshots.lookup_ref(str(ref_id), args.get("window"))
            if entry is None:
                raise ValueError(f"Unknown ref: {ref_id!r}. Run snapshot first.")

            if entry.kind == "ocr":
                if entry.cx is None or entry.cy is None:
                    raise ValueError(f"OCR ref {ref_id!r} has no coordinates.")
                self.user_guard.ensure_user_idle(force=force)
                self.backend.pointer_click(entry.cx, entry.cy, button=button, count=count)
                self.user_guard.mark_skylin_input()
                return {"ok": True, "method": "ocr-pointer", "ref": ref_id, "x": entry.cx, "y": entry.cy}

            # Tier 1: AT-SPI2 direct action (non-invasive, does not fight user pointer)
            if not force_pointer and button == "left" and count == 1 and entry.accessible is not None:
                ok, action_name = perform_node_action(entry.accessible)
                if ok:
                    return {"ok": True, "method": "atspi-action", "action": action_name, "ref": ref_id}

            # Tier 2: Pointer click if valid coordinates exist
            if self._entry_has_valid_global_coords(entry):
                self.user_guard.ensure_user_idle(force=force)
                self.backend.pointer_click(entry.cx, entry.cy, button=button, count=count)
                self.user_guard.mark_skylin_input()
                return {"ok": True, "method": "pointer", "ref": ref_id, "x": entry.cx, "y": entry.cy}

            # Tier 3: Focus + Return/Space fallback
            self.user_guard.ensure_user_idle(force=force)
            if entry.accessible is not None and grab_node_focus(entry.accessible):
                self.backend.key_combo("Return")
                self.user_guard.mark_skylin_input()
                return {"ok": True, "method": "focus+return", "ref": ref_id}

            raise ValueError(
                f"Could not click ref {ref_id!r} without global coordinates. "
                "Try `screenshot --grid` and click by --x/--y."
            )

        x = args.get("x")
        y = args.get("y")
        if x is None or y is None:
            raise ValueError("Provide either `ref` or both `x` and `y`.")
        self.user_guard.ensure_user_idle(force=force)
        self.backend.pointer_click(float(x), float(y), button=button, count=count)
        self.user_guard.mark_skylin_input()
        return {"ok": True, "method": "pointer", "x": float(x), "y": float(y)}

    def _enter_text(self, text: str, paste: bool = False) -> str:
        use_paste = paste or ("\n" in text) or (len(text) > 120)
        if use_paste:
            prev_clip: str | None = None
            try:
                prev_clip = self.backend.clipboard_get()
            except Exception:
                prev_clip = None
            self.backend.clipboard_set(text)
            time.sleep(0.05)
            try:
                self.backend.key_combo("Control+v")
                self.user_guard.mark_skylin_input()
                time.sleep(0.12)
            finally:
                if prev_clip is not None:
                    try:
                        self.backend.clipboard_set(prev_clip)
                    except Exception:
                        pass
            return "paste"
        self.backend.type_text(text)
        self.user_guard.mark_skylin_input()
        return "type"

    def _tool_fill(self, args: dict[str, Any]) -> dict[str, Any]:
        ref_id = str(args["ref"])
        text = str(args["text"])
        paste = bool(args.get("paste", False))
        clear = bool(args.get("clear", True))
        force = bool(args.get("force", False))

        entry = self.snapshots.lookup_ref(ref_id, args.get("window"))
        if entry is None:
            raise ValueError(f"Unknown ref: {ref_id!r}. Run snapshot first.")

        # Non-invasive direct AT-SPI2 EditableText does not hijack keyboard/mouse
        if entry.kind == "atspi" and entry.accessible is not None and not paste:
            if set_node_text(entry.accessible, text):
                return {"ok": True, "method": "atspi-editable-text", "ref": ref_id}

        self.user_guard.ensure_user_idle(force=force)
        if entry.kind == "ocr" and entry.cx is not None and entry.cy is not None:
            self.backend.pointer_click(entry.cx, entry.cy, button="left", count=1)
        elif entry.accessible is not None:
            if not grab_node_focus(entry.accessible):
                if self._entry_has_valid_global_coords(entry):
                    self.backend.pointer_click(entry.cx, entry.cy, button="left", count=1)
                else:
                    perform_node_action(entry.accessible)

        time.sleep(0.05)
        if clear:
            self.backend.key_combo("Control+a")
            time.sleep(0.03)
        mode = self._enter_text(text, paste=paste)
        return {"ok": True, "method": f"focus+{mode}", "ref": ref_id}

    def _tool_type(self, args: dict[str, Any]) -> dict[str, Any]:
        text = str(args["text"])
        ref_id = args.get("ref")
        paste = bool(args.get("paste", False))
        force = bool(args.get("force", False))
        self.user_guard.ensure_user_idle(force=force)
        if ref_id:
            entry = self.snapshots.lookup_ref(str(ref_id), args.get("window"))
            if entry is None:
                raise ValueError(f"Unknown ref: {ref_id!r}")
            if entry.kind == "ocr" and entry.cx is not None and entry.cy is not None:
                self.backend.pointer_click(entry.cx, entry.cy)
            elif entry.accessible is not None:
                grab_node_focus(entry.accessible)
            time.sleep(0.05)
        mode = self._enter_text(text, paste=paste)
        return {"ok": True, "method": mode, "length": len(text)}

    def _tool_press(self, args: dict[str, Any]) -> dict[str, Any]:
        combo = str(args["combo"])
        ref_id = args.get("ref")
        self.user_guard.ensure_user_idle(force=bool(args.get("force", False)))
        if ref_id:
            entry = self.snapshots.lookup_ref(str(ref_id), args.get("window"))
            if entry is not None and entry.accessible is not None:
                grab_node_focus(entry.accessible)
                time.sleep(0.04)
        self.backend.key_combo(combo)
        self.user_guard.mark_skylin_input()
        return {"ok": True, "combo": combo}

    def _tool_hover(self, args: dict[str, Any]) -> dict[str, Any]:
        force = bool(args.get("force", False))
        ref_id = args.get("ref")
        if ref_id:
            entry = self.snapshots.lookup_ref(str(ref_id), args.get("window"))
            if entry is None or not self._entry_has_valid_global_coords(entry):
                raise ValueError(
                    f"Ref {ref_id!r} has no reliable global screen coordinates on Wayland. "
                    "Use OCR refs or `screenshot --grid` with --x/--y."
                )
            self.user_guard.ensure_user_idle(force=force)
            self.backend.pointer_move(entry.cx, entry.cy)
            self.user_guard.mark_skylin_input()
            return {"ok": True, "x": entry.cx, "y": entry.cy}
        x, y = args.get("x"), args.get("y")
        if x is None or y is None:
            raise ValueError("Provide either `ref` or `x` and `y`.")
        self.user_guard.ensure_user_idle(force=force)
        self.backend.pointer_move(float(x), float(y))
        self.user_guard.mark_skylin_input()
        return {"ok": True, "x": float(x), "y": float(y)}

    def _resolve_point(self, ref_id: Any, x: Any, y: Any, window: str | None) -> tuple[float, float]:
        if ref_id:
            entry = self.snapshots.lookup_ref(str(ref_id), window)
            if entry is None or not self._entry_has_valid_global_coords(entry):
                raise ValueError(
                    f"Ref {ref_id!r} has no reliable global screen coordinates. "
                    "Use OCR refs or explicit x/y coordinates."
                )
            return float(entry.cx), float(entry.cy)
        if x is None or y is None:
            raise ValueError("Provide ref or both x and y coordinates.")
        return float(x), float(y)

    def _tool_drag(self, args: dict[str, Any]) -> dict[str, Any]:
        win = args.get("window")
        x1, y1 = self._resolve_point(args.get("fromRef"), args.get("x1"), args.get("y1"), win)
        x2, y2 = self._resolve_point(args.get("toRef"), args.get("x2"), args.get("y2"), win)
        button = str(args.get("button") or "left")
        self.user_guard.ensure_user_idle(force=bool(args.get("force", False)))
        self.backend.pointer_drag(x1, y1, x2, y2, button=button)
        self.user_guard.mark_skylin_input()
        return {"ok": True, "from": [x1, y1], "to": [x2, y2], "button": button}

    def _tool_scroll(self, args: dict[str, Any]) -> dict[str, Any]:
        dx = float(args.get("dx", 0))
        dy = float(args.get("dy", 0))
        x = args.get("x")
        y = args.get("y")
        ref_id = args.get("ref")
        if ref_id:
            entry = self.snapshots.lookup_ref(str(ref_id), args.get("window"))
            if entry is not None and self._entry_has_valid_global_coords(entry):
                x, y = entry.cx, entry.cy
        self.user_guard.ensure_user_idle(force=bool(args.get("force", False)))
        self.backend.pointer_scroll(
            dx=dx,
            dy=dy,
            x=float(x) if x is not None else None,
            y=float(y) if y is not None else None,
        )
        self.user_guard.mark_skylin_input()
        return {"ok": True, "dx": dx, "dy": dy}

    def _tool_screenshot(self, args: dict[str, Any]) -> dict[str, Any]:
        output = Path(args["output"]) if args.get("output") else None
        region_raw = args.get("region")
        region = tuple(int(v) for v in region_raw) if region_raw and len(region_raw) == 4 else None
        max_width = int(args["maxWidth"]) if args.get("maxWidth") else None

        meta = self.backend.screenshot(output_path=output, region=region, max_width=max_width)
        use_grid = bool(args.get("grid", False))
        use_labels = bool(args.get("labels", False))

        if use_grid or use_labels:
            with Image.open(meta["path"]) as raw_img:
                img = raw_img.copy()
            offset = (meta.get("offsetX", 0), meta.get("offsetY", 0))
            sx = float(meta.get("scaleX", 1.0))
            sy = float(meta.get("scaleY", 1.0))
            if use_grid:
                img = draw_coordinate_grid(
                    img,
                    step=int(args.get("gridStep", 100)),
                    scale_x=sx,
                    scale_y=sy,
                    offset=offset,
                )
            if use_labels:
                items = self.snapshots.get_overlay_items(args.get("window"))
                img = draw_ref_labels(img, items, scale_x=sx, scale_y=sy, offset=offset)
            img.save(meta["path"], format="PNG")
            meta["grid"] = use_grid
            meta["labels"] = use_labels
        return meta

    def _tool_screenshot_diff(self, args: dict[str, Any]) -> dict[str, Any]:
        baseline = Path(str(args["baseline"]))
        if not baseline.exists():
            raise FileNotFoundError(f"Baseline screenshot not found: {baseline}")
        meta = self._tool_screenshot(
            {
                "region": args.get("region"),
                "maxWidth": args.get("maxWidth"),
            }
        )
        diff = compute_screenshot_diff(
            baseline,
            meta["path"],
            threshold=int(args.get("threshold", 12)),
        )
        return {**diff, "currentPath": meta["path"], "baselinePath": str(baseline)}

    def _tool_wait_for(self, args: dict[str, Any]) -> dict[str, Any]:
        timeout = float(args.get("timeout", 10.0))
        want_text = str(args["text"]).lower() if args.get("text") else None
        gone_text = str(args["textGone"]).lower() if args.get("textGone") else None
        want_win = str(args["window"]).lower() if args.get("window") else None
        want_app = str(args["app"]).lower() if args.get("app") else None
        want_ref = str(args["ref"]) if args.get("ref") else None
        use_ocr = bool(args.get("ocr", False))

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            wins = list_windows()
            win_ok = True
            if want_win:
                win_ok = any(want_win in w.title.lower() or want_win == w.id.lower() for w in wins)
            app_ok = True
            if want_app:
                app_ok = any(want_app in w.app.lower() for w in wins)
            ref_ok = True
            if want_ref:
                ref_ok = self.snapshots.lookup_ref(want_ref) is not None

            text_ok = True
            gone_ok = True
            if want_text or gone_text or (want_ref and not ref_ok):
                target = resolve_window(args.get("window"), wins)
                if target is None:
                    text_ok = False
                else:
                    snap = self.snapshots.snapshot_window(
                        target,
                        ocr="always" if use_ocr else "auto",
                        ocr_runner=self._run_ocr_capture,
                        stateless=True,
                    )
                    hay = snap["text"].lower()
                    if want_text:
                        text_ok = want_text in hay
                    if gone_text:
                        gone_ok = gone_text not in hay
                    if want_ref and not ref_ok:
                        ref_ok = want_ref in snap.get("refs", [])

            if win_ok and app_ok and ref_ok and text_ok and gone_ok:
                return {"ok": True, "matched": True}
            time.sleep(0.3)

        return {"ok": False, "matched": False, "error": f"Timed out after {timeout}s"}

    def _tool_clipboard(self, args: dict[str, Any]) -> dict[str, Any]:
        action = str(args.get("action") or "get").lower()
        force = bool(args.get("force", False))
        if action == "get":
            return {"ok": True, "action": "get", "text": self.backend.clipboard_get()}
        if action == "set":
            self.user_guard.ensure_user_idle(force=force)
            text = str(args.get("text", ""))
            self.backend.clipboard_set(text)
            return {"ok": True, "action": "set", "length": len(text)}
        if action == "copy_focused":
            self.user_guard.ensure_user_idle(force=force)
            self.backend.key_combo("Control+c")
            self.user_guard.mark_skylin_input()
            time.sleep(0.12)
            return {"ok": True, "action": "copy_focused", "text": self.backend.clipboard_get()}
        raise ValueError(f"Unknown clipboard action: {action!r}")

    def _tool_handoff(self, args: dict[str, Any]) -> dict[str, Any]:
        message = str(args["message"])
        timeout = float(args.get("timeout", 300.0))
        hid = f"handoff-{uuid.uuid4().hex[:8]}"
        ev = threading.Event()
        with self._handoff_lock:
            self._handoffs[hid] = ev

        notified = self.backend.notify_handoff(hid, message, ev.set)
        try:
            resumed = ev.wait(timeout=timeout)
        finally:
            with self._handoff_lock:
                self._handoffs.pop(hid, None)
            self.backend.remove_handoff_notification(hid)

        return {
            "ok": resumed,
            "resumed": resumed,
            "id": hid,
            "notified": notified,
            "message": message,
        }

    def _tool_run_steps(self, args: dict[str, Any]) -> dict[str, Any]:
        steps = args.get("steps") or []
        if not isinstance(steps, list):
            raise ValueError("`steps` must be a list of {tool, args} objects.")
        results: list[dict[str, Any]] = []
        for idx, step in enumerate(steps):
            if not isinstance(step, dict) or "tool" not in step:
                raise ValueError(f"Step {idx} must be an object with a 'tool' field.")
            tool_name = str(step["tool"])
            if tool_name == "run_steps":
                raise ValueError("Nested run_steps calls are not allowed.")
            step_args = step.get("args") or {}
            try:
                res = self.dispatch(tool_name, step_args)
                if isinstance(res, dict) and res.get("yieldedToUser"):
                    results.append({"step": idx, "tool": tool_name, "ok": False, "result": res})
                    return {"ok": False, "yieldedToUser": True, "completed": idx, "results": results}
                results.append({"step": idx, "tool": tool_name, "ok": True, "result": res})
            except Exception as exc:
                results.append({"step": idx, "tool": tool_name, "ok": False, "error": str(exc)})
                return {"ok": False, "completed": idx, "results": results}
        return {"ok": True, "completed": len(results), "results": results}
