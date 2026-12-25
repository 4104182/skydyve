"""Core Skydyve tools, schemas, launch preparation, and progressive fallback execution engine."""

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

from skydyve.a11y import ocr as ocr_mod
from skydyve.a11y.snapshot import RefEntry, SnapshotManager
from skydyve.a11y.tree import (
    focus_window,
    get_dbus_a11y_status,
    grab_node_focus,
    invalidate_dbus_pid_cache,
    invoke_dbus_app_action,
    is_atspi_available,
    is_chromium_or_electron,
    list_apps,
    list_dbus_app_actions,
    list_windows,
    list_windows_and_app_count,
    mpris_control,
    perform_node_action,
    resolve_window,
    scroll_node_into_view,
    select_node,
    set_node_text,
    set_node_value,
    window_action,
)
from skydyve.backends.base import BackendError, DesktopBackend
from skydyve.backends.overlay import (
    compute_screenshot_diff,
    draw_coordinate_grid,
    draw_ref_labels,
)
from skydyve.backends.uinput import can_type_ascii
from skydyve.browser_cdp import BrowserManager
from skydyve.config import (
    DEFAULT_A11Y_ENV,
    SCREENSHOTS_DIR,
    detect_session_type,
    ensure_dirs,
    load_settings,
)
from skydyve.installer import check_mcp_setup
from skydyve.memory import SessionMemory
from skydyve.user_guard import UserActiveError, UserPriorityGuard
from skydyve.voice import VoiceManager
from skydyve.workspace import WorkspaceManager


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
            "Report Skydyve health: session type (wayland/x11), daemon state, AT-SPI2 & "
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
                "workspace": {"type": "boolean", "default": False, "description": "Target the isolated background workspace."},
                "force": {"type": "boolean", "default": False, "description": "Proceed even if user input was recently detected (only when explicitly permitted)."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "launch",
        "description": (
            "Launch an application (.desktop id, command, or file/URL) with accessibility "
            "env vars and automatic --force-renderer-accessibility for Chromium/Electron apps. "
            "Set background=true to launch inside the isolated background workspace."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": ".desktop id, executable/command, file path, or URL."},
                "args": {"type": "array", "items": {"type": "string"}},
                "waitSeconds": {"type": "number", "default": 5.0},
                "noA11yFlags": {"type": "boolean", "default": False},
                "background": {"type": "boolean", "default": False, "description": "Launch in the isolated background Xvfb workspace (never steals user focus/mouse)."},
                "workspace": {"type": "boolean", "default": False, "description": "Alias for background=true."},
            },
            "required": ["target"],
            "additionalProperties": False,
        },
    },
    {
        "name": "actions",
        "description": (
            "List or invoke zero-cursor background OS actions via D-Bus (org.gtk.Actions "
            "and org.mpris.MediaPlayer2). Runs safely while the user moves the mouse or types."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "invoke", "mpris"], "default": "list"},
                "window": {"type": "string", "description": "Window id (w1), app name, or title substring."},
                "name": {"type": "string", "description": "D-Bus action name to invoke (for action='invoke')."},
                "scope": {"type": "string", "enum": ["auto", "app", "window"], "default": "auto"},
                "windowIndex": {"type": "integer", "default": 1},
                "param": {"description": "Optional action parameter (string, number, or boolean)."},
                "mprisAction": {"type": "string", "default": "status", "description": "status|play_pause|play|pause|next|previous|stop"},
                "target": {"type": "string", "description": "Optional MPRIS player name filter."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "select",
        "description": "Select a list row, tab, combo item, or child index via AT-SPI2 Selection (zero cursor, background-safe).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "ref": {"type": "string"},
                "index": {"type": "integer", "description": "Optional child index to select inside a container ref."},
                "window": {"type": "string"},
            },
            "required": ["ref"],
            "additionalProperties": False,
        },
    },
    {
        "name": "set_value",
        "description": "Set a slider, spin button, or numeric control via AT-SPI2 Value (zero cursor, background-safe).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "ref": {"type": "string"},
                "value": {"type": "number"},
                "window": {"type": "string"},
            },
            "required": ["ref", "value"],
            "additionalProperties": False,
        },
    },
    {
        "name": "workspace",
        "description": "Manage Skydyve's isolated background virtual desktop (Xvfb + optional Openbox) with independent mouse, keyboard, and clipboard.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["status", "start", "stop"], "default": "status"},
                "width": {"type": "integer", "default": 1920},
                "height": {"type": "integer", "default": 1080},
            },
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
                "workspace": {"type": "boolean", "default": False},
                "force": {"type": "boolean", "default": False, "description": "Proceed even if user input was recently detected (only when explicitly permitted)."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "move",
        "description": "Move the pointer to absolute (x, y), a ref, or relative (dx, dy), with optional smooth glide.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "x": {"type": "number"},
                "y": {"type": "number"},
                "dx": {"type": "number"},
                "dy": {"type": "number"},
                "ref": {"type": "string"},
                "window": {"type": "string"},
                "smooth": {"type": "boolean", "default": False},
                "steps": {"type": "integer", "default": 12},
                "durationMs": {"type": "integer", "default": 180},
                "workspace": {"type": "boolean", "default": False},
                "force": {"type": "boolean", "default": False},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "mouse_button",
        "description": "Press and hold ('down') or release ('up') a mouse button.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["down", "up"]},
                "button": {"type": "string", "enum": ["left", "right", "middle"], "default": "left"},
                "x": {"type": "number"},
                "y": {"type": "number"},
                "workspace": {"type": "boolean", "default": False},
                "force": {"type": "boolean", "default": False},
            },
            "required": ["action"],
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
                "workspace": {"type": "boolean", "default": False},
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
                "workspace": {"type": "boolean", "default": False},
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
                "workspace": {"type": "boolean", "default": False},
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
                "workspace": {"type": "boolean", "default": False},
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
                "workspace": {"type": "boolean", "default": False},
                "force": {"type": "boolean", "default": False, "description": "Proceed even if user input was recently detected (only when explicitly permitted)."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "scroll",
        "description": "Scroll horizontally (dx) or vertically (dy) at optional ref or screen coordinates. With ref and dx=dy=0, uses background-safe AT-SPI2 scroll_to.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "dx": {"type": "number", "default": 0},
                "dy": {"type": "number", "default": 0},
                "x": {"type": "number"},
                "y": {"type": "number"},
                "ref": {"type": "string"},
                "window": {"type": "string"},
                "workspace": {"type": "boolean", "default": False},
                "force": {"type": "boolean", "default": False, "description": "Proceed even if user input was recently detected (only when explicitly permitted)."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "screenshot",
        "description": (
            "Capture the desktop (or region) as PNG. Use as a last resort after semantic "
            "snapshots and D-Bus actions. Supports --grid and --labels overlays."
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
                "workspace": {"type": "boolean", "default": False},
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
                "workspace": {"type": "boolean", "default": False},
                "force": {"type": "boolean", "default": False, "description": "Proceed even if user input was recently detected (only when explicitly permitted)."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "handoff",
        "description": (
            "Pause and notify the user (desktop notification with Continue button or `skydyve resume`) "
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
        "name": "memory",
        "description": (
            "Read or update Skydyve's persistent session memory and rolling redacted action "
            "history (current task, launched windows, last tab, recent tool actions)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["summary", "list", "set_task", "clear"],
                    "default": "summary",
                },
                "limit": {"type": "integer", "default": 15},
                "tool": {"type": "string", "description": "Optional tool name filter for action='list'."},
                "window": {"type": "string", "description": "Optional window filter or active window reference."},
                "task": {"type": "string", "description": "Task description for action='set_task'."},
                "note": {"type": "string", "description": "Short progress note to append for action='set_task'."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "browser",
        "description": (
            "Control a Chromium-based browser (Chrome, Brave, Chromium) directly via background "
            "CDP (defaults to headless=new on port 9225). Always backgroundSafe=true: never moves "
            "the user's mouse, steals focus, or yields when the user interacts with the desktop."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "status",
                        "start",
                        "connect",
                        "stop",
                        "tabs",
                        "open_tab",
                        "navigate",
                        "close_tab",
                        "snapshot",
                        "click",
                        "fill",
                        "press",
                        "scroll",
                        "text",
                        "eval",
                        "screenshot",
                    ],
                    "default": "status",
                },
                "url": {"type": "string"},
                "port": {"type": "integer"},
                "headless": {"type": "boolean", "default": True},
                "headed": {"type": "boolean", "default": False},
                "binary": {"type": "string"},
                "tabId": {"type": "string"},
                "ref": {"type": "string"},
                "selector": {"type": "string"},
                "x": {"type": "number"},
                "y": {"type": "number"},
                "text": {"type": "string"},
                "key": {"type": "string"},
                "dx": {"type": "number", "default": 0},
                "dy": {"type": "number", "default": 600},
                "expression": {"type": "string"},
                "output": {"type": "string"},
                "interactive": {"type": "boolean", "default": True},
                "find": {"type": "string"},
                "maxItems": {"type": "integer", "default": 100},
                "maxChars": {"type": "integer", "default": 8000},
                "clear": {"type": "boolean", "default": True},
                "button": {"type": "string", "enum": ["left", "right", "middle"], "default": "left"},
                "double": {"type": "boolean", "default": False},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "voice",
        "description": (
            "Opt-in agent-powered hands-free voice input and optimization (default mode='agent'). "
            "Skydyve captures 16 kHz mono audio with RMS VAD and acoustic telemetry; the AI agent "
            "transcribes via MCP audio/wav blocks or audioPath, interprets intent with memory and "
            "desktop context, logs via 'resolve', and tunes VAD via 'calibrate'/'configure'. "
            "Always backgroundSafe=true so the user can keep using their mouse and keyboard."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "status",
                        "listen",
                        "start",
                        "stop",
                        "poll",
                        "command",
                        "calibrate",
                        "configure",
                        "resolve",
                    ],
                    "default": "status",
                },
                "text": {"type": "string", "description": "Spoken phrase for action='command'."},
                "mode": {"type": "string", "enum": ["agent", "hybrid", "local"]},
                "duration": {"type": "number", "default": 2.0},
                "apply": {"type": "boolean", "default": True},
                "persist": {"type": "boolean", "default": False},
                "sttCommand": {"type": ["string", "null"]},
                "sttUrl": {"type": ["string", "null"]},
                "includeAudio": {"type": "string", "enum": ["auto", "always", "never"]},
                "reminderEnabled": {"type": "boolean"},
                "id": {"type": "string", "description": "Utterance id for action='resolve'."},
                "transcript": {"type": "string", "description": "Agent transcript for action='resolve'."},
                "intent": {"type": "string", "description": "Agent-inferred intent for action='resolve'."},
                "tool": {"type": "string", "description": "Optional Skydyve tool to execute in action='resolve'."},
                "args": {"type": "object", "description": "Optional tool arguments for action='resolve'."},
                "timeout": {"type": "number", "default": 8.0},
                "maxDuration": {"type": "number"},
                "silenceSeconds": {"type": "number"},
                "energyThreshold": {"type": "number"},
                "wakeWord": {"type": ["string", "null"]},
                "autoDispatch": {"type": "boolean"},
                "execute": {"type": "boolean", "default": True},
                "keepAudio": {"type": "boolean", "default": True},
                "limit": {"type": "integer", "default": 20},
                "clear": {"type": "boolean", "default": True},
            },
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


class SkydyveEngine:
    """Stateful execution engine hosted inside the Skydyve daemon."""

    def __init__(
        self,
        backend: DesktopBackend,
        user_guard: UserPriorityGuard | None = None,
        workspace: WorkspaceManager | None = None,
        memory: SessionMemory | None = None,
        browser: BrowserManager | None = None,
        voice: VoiceManager | None = None,
    ) -> None:
        self.backend = backend
        self.snapshots = SnapshotManager()
        self.workspace = workspace if workspace is not None else WorkspaceManager()
        self.memory = memory if memory is not None else SessionMemory()
        self.browser = browser if browser is not None else BrowserManager()
        self.voice = (
            voice
            if voice is not None
            else VoiceManager(dispatcher=self.dispatch, memory=self.memory)
        )
        if user_guard is None:
            settings = load_settings()
            self.user_guard = UserPriorityGuard(
                enabled=bool(settings.get("userPriority", True)),
                idle_threshold_ms=int(settings.get("userIdleThresholdMs", 2000)),
                yield_wait_seconds=float(settings.get("yieldWaitSeconds", 0.8)),
            )
        else:
            self.user_guard = user_guard
        self._handoffs: dict[str, threading.Event] = {}
        self._handoff_lock = threading.Lock()
        self._window_pids: dict[str, int] = {}

    def shutdown(self) -> None:
        """Stop owned voice listener, background browser, and workspace resources cleanly."""
        self.voice.stop()
        self.browser.stop()
        self.workspace.stop()

    def _use_workspace(
        self,
        args: dict[str, Any],
        *,
        window_id: str | None = None,
        pid: int | None = None,
    ) -> bool:
        if args.get("workspace") or args.get("background"):
            return True
        if pid is not None and self.workspace.owns_pid(pid):
            return True
        if window_id is not None:
            wpid = self._window_pids.get(window_id)
            if wpid and self.workspace.owns_pid(wpid):
                return True
        return False

    def _select_backend(self, use_ws: bool) -> DesktopBackend:
        if use_ws:
            return self.workspace.ensure_backend()
        return self.backend

    def _guard_if_foreground(self, use_ws: bool, force: bool) -> None:
        if not use_ws:
            self.user_guard.ensure_user_idle(force=force)

    def _mark_if_foreground(self, use_ws: bool) -> None:
        if not use_ws:
            self.user_guard.mark_skydyve_input()

    def _should_record(self, name: str, params: dict[str, Any]) -> bool:
        if name in ("status", "memory", "run_steps"):
            return False
        if name == "windows" and str(params.get("action") or "list").lower() == "list":
            return False
        if name == "voice" and str(params.get("action") or "status").lower() in ("status", "poll"):
            return False
        if name == "browser" and str(params.get("action") or "status").lower() in ("status", "tabs"):
            return False
        return True

    def _ref_hint_for(self, params: dict[str, Any]) -> str | None:
        ref_id = params.get("ref")
        if not ref_id:
            return None
        entry = self.snapshots.lookup_ref(str(ref_id), params.get("window"))
        if entry is None:
            return None
        return f"{entry.role} {entry.name}"

    def dispatch(self, tool_name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        params = args or {}
        name = tool_name.replace("-", "_")
        handlers = {
            "status": self._tool_status,
            "windows": self._tool_windows,
            "launch": self._tool_launch,
            "actions": self._tool_actions,
            "select": self._tool_select,
            "set_value": self._tool_set_value,
            "workspace": self._tool_workspace,
            "snapshot": self._tool_snapshot,
            "click": self._tool_click,
            "move": self._tool_move,
            "mouse_button": self._tool_mouse_button,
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
            "memory": self._tool_memory,
            "browser": self._tool_browser,
            "voice": self._tool_voice,
            "run_steps": self._tool_run_steps,
        }
        handler = handlers.get(name)
        if handler is None:
            raise ValueError(f"Unknown tool: {tool_name!r}")
        should_rec = self._should_record(name, params)
        ref_hint = self._ref_hint_for(params) if should_rec else None
        t0 = time.monotonic() if should_rec else 0.0
        try:
            res = handler(params)
            if should_rec:
                self.memory.record(
                    name,
                    params,
                    res if isinstance(res, dict) else None,
                    duration_ms=(time.monotonic() - t0) * 1000.0,
                    ref_hint=ref_hint,
                )
            return res
        except UserActiveError as exc:
            out = {
                "ok": False,
                "yieldedToUser": True,
                "userIdleMs": exc.idle_ms,
                "message": str(exc),
            }
            if should_rec:
                self.memory.record(
                    name,
                    params,
                    out,
                    duration_ms=(time.monotonic() - t0) * 1000.0,
                    ref_hint=ref_hint,
                )
            return out
        except Exception as exc:
            if should_rec:
                self.memory.record(
                    name,
                    params,
                    None,
                    duration_ms=(time.monotonic() - t0) * 1000.0,
                    error=str(exc),
                    ref_hint=ref_hint,
                )
            raise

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
        wins, apps_count = list_windows_and_app_count()
        self._window_pids = {w.id: w.pid for w in wins}
        active = resolve_window(None, wins)
        ocr_ok = ocr_mod.is_available()
        dbus_a11y = get_dbus_a11y_status()
        mcp_status = check_mcp_setup()
        next_step = bstatus.get("nextStep")
        if not next_step and mcp_status.get("missing"):
            missing_list = ", ".join(mcp_status["missing"])
            next_step = (
                f"Run `skydyve mcp-setup` to register Skydyve MCP for ({missing_list}), "
                "then reload/restart your AI client so MCP tools load."
            )
        if not next_step and not ocr_ok:
            next_step = "Optional: install tesseract-ocr (`sudo apt install tesseract-ocr`) to enable Tier 2 OCR fallback."
        return {
            "daemon": "running",
            "sessionType": detect_session_type(),
            "backend": bstatus,
            "workspace": self.workspace.status(),
            "memory": self.memory.compact_status(),
            "browser": self.browser.status(),
            "voice": self.voice.status(),
            "mcp": mcp_status,
            "atspi": {
                "available": is_atspi_available(),
                "appsCount": apps_count,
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
        self._window_pids = {w.id: w.pid for w in wins}
        if action == "list":
            ws_running = self.workspace.is_running()
            out = []
            for w in wins:
                d = w.to_dict()
                if ws_running:
                    d["inWorkspace"] = self.workspace.owns_pid(w.pid)
                out.append(d)
            return {"windows": out}

        query = args.get("window")
        win = resolve_window(query, wins)
        if win is None:
            raise ValueError(f"Window not found: {query!r}")
        use_ws = self._use_workspace(args, window_id=win.id, pid=win.pid)
        self._guard_if_foreground(use_ws, force=bool(args.get("force", False)))
        target_display = self.workspace.display if use_ws and self.workspace.is_running() else None
        ok = window_action(
            win,
            action,
            session_type="x11" if use_ws else self.backend.session_type,
            display=target_display,
        )
        self._mark_if_foreground(use_ws)
        return {
            "ok": ok,
            "action": action,
            "window": win.to_dict(),
            "workspace": use_ws,
            "backgroundSafe": use_ws,
        }

    def _tool_launch(self, args: dict[str, Any]) -> dict[str, Any]:
        target = str(args["target"])
        extra = [str(a) for a in (args.get("args") or [])]
        wait_seconds = float(args.get("waitSeconds", 5.0))
        no_a11y_flags = bool(args.get("noA11yFlags", False))
        use_ws = bool(args.get("background") or args.get("workspace"))

        before_ids = {(w.pid, w.title) for w in list_windows()}
        base_env = self.workspace.isolated_env() if use_ws else None
        spec = prepare_launch_spec(target, extra, no_a11y_flags=no_a11y_flags, base_env=base_env)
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
        if use_ws:
            self.workspace.track_pid(proc.pid)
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

        if new_win is not None:
            self._window_pids[new_win.id] = new_win.pid
            if use_ws:
                self.workspace.track_pid(new_win.pid)
        invalidate_dbus_pid_cache()
        win_dict = new_win.to_dict() if new_win else None
        self.memory.track_launch(
            target,
            proc.pid,
            window=win_dict,
            workspace=use_ws,
            display=self.workspace.display if use_ws else None,
        )

        res: dict[str, Any] = {
            "launched": True,
            "pid": proc.pid,
            "command": cmd,
            "kind": spec["kind"],
            "a11yFlagAdded": spec["a11yFlagAdded"],
            "workspace": use_ws,
            "backgroundSafe": use_ws,
            "window": win_dict,
        }
        if use_ws:
            res["display"] = self.workspace.display
        return res

    def _tool_actions(self, args: dict[str, Any]) -> dict[str, Any]:
        mode = str(args.get("action") or "list").lower()
        if mode == "mpris":
            return mpris_control(
                action=str(args.get("mprisAction") or "status"),
                target=args.get("target"),
            )

        wins = list_windows()
        self._window_pids = {w.id: w.pid for w in wins}
        win = resolve_window(args.get("window"), wins)
        if win is None:
            raise ValueError(f"Window not found: {args.get('window')!r}")

        if mode == "list":
            listing = list_dbus_app_actions(win.pid)
            return {
                "ok": True,
                "backgroundSafe": True,
                "window": win.to_dict(),
                **listing,
            }
        if mode == "invoke":
            action_name = args.get("name")
            if not action_name:
                raise ValueError("Provide `name` for actions invoke.")
            return invoke_dbus_app_action(
                win.pid,
                str(action_name),
                scope=str(args.get("scope") or "auto"),
                window_index=int(args.get("windowIndex", 1)),
                param=args.get("param"),
            )
        raise ValueError(f"Unknown actions mode: {mode!r}")

    def _tool_select(self, args: dict[str, Any]) -> dict[str, Any]:
        ref_id = str(args["ref"])
        child_index = args.get("index")
        entry = self.snapshots.lookup_ref(ref_id, args.get("window"))
        if entry is None or entry.accessible is None:
            raise ValueError(f"Unknown or non-AT-SPI2 ref: {ref_id!r}. Run snapshot first.")
        ok = select_node(entry.accessible, int(child_index) if child_index is not None else None)
        return {
            "ok": ok,
            "method": "atspi-selection",
            "backgroundSafe": True,
            "ref": ref_id,
            "index": child_index,
        }

    def _tool_set_value(self, args: dict[str, Any]) -> dict[str, Any]:
        ref_id = str(args["ref"])
        value = float(args["value"])
        entry = self.snapshots.lookup_ref(ref_id, args.get("window"))
        if entry is None or entry.accessible is None:
            raise ValueError(f"Unknown or non-AT-SPI2 ref: {ref_id!r}. Run snapshot first.")
        ok = set_node_value(entry.accessible, value)
        return {
            "ok": ok,
            "method": "atspi-value",
            "backgroundSafe": True,
            "ref": ref_id,
            "value": value,
        }

    def _tool_workspace(self, args: dict[str, Any]) -> dict[str, Any]:
        action = str(args.get("action") or "status").lower()
        if action == "status":
            return self.workspace.status()
        if action == "start":
            return self.workspace.start(
                width=int(args.get("width", 1920)),
                height=int(args.get("height", 1080)),
            )
        if action == "stop":
            return self.workspace.stop()
        raise ValueError(f"Unknown workspace action: {action!r}")

    def _run_ocr_capture(self) -> list[ocr_mod.OcrItem]:
        if not ocr_mod.is_available():
            return []
        try:
            if hasattr(self.backend, "capture_image"):
                img, _raw_w, _raw_h = self.backend.capture_image()
                return ocr_mod.run_ocr_image(img)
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
        self._window_pids[win.id] = win.pid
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

    def _entry_has_valid_global_coords(self, entry: RefEntry, *, backend: DesktopBackend | None = None) -> bool:
        entry.ensure_extents()
        if entry.cx is None or entry.cy is None:
            return False
        if entry.kind == "ocr":
            return True
        active_backend = backend or self.backend
        if active_backend.session_type == "x11":
            return True
        # On Wayland, native GTK/Qt windows report (0,0) frame origin and window-relative child coords.
        w_ext = entry.window_extents
        if w_ext is not None:
            wx, wy, ww, wh = w_ext
            if wx == 0 and wy == 0:
                screen = active_backend.status().get("screenSize")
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
            use_ws = self._use_workspace(args, window_id=entry.window_id)
            target_backend = self._select_backend(use_ws)

            if entry.kind == "ocr":
                if entry.cx is None or entry.cy is None:
                    raise ValueError(f"OCR ref {ref_id!r} has no coordinates.")
                self._guard_if_foreground(use_ws, force=force)
                target_backend.pointer_click(entry.cx, entry.cy, button=button, count=count)
                self._mark_if_foreground(use_ws)
                return {
                    "ok": True,
                    "method": "ocr-pointer",
                    "backgroundSafe": use_ws,
                    "workspace": use_ws,
                    "ref": ref_id,
                    "x": entry.cx,
                    "y": entry.cy,
                }

            # Tier 1: AT-SPI2 direct action (non-invasive, background-safe, never moves user pointer)
            if not force_pointer and button == "left" and count == 1 and entry.accessible is not None:
                ok, action_name = perform_node_action(entry.accessible)
                if ok:
                    return {
                        "ok": True,
                        "method": "atspi-action",
                        "backgroundSafe": True,
                        "action": action_name,
                        "ref": ref_id,
                    }

            # Occluded visible-desktop guard: avoid clicking through onto the foreground window.
            if not use_ws and not entry.window_active and not force_pointer:
                raise ValueError(
                    f"Window {entry.window_id!r} is not active (occluded) and ref {ref_id!r} "
                    "has no direct AT-SPI2 action. Focus the window first with `windows focus`, "
                    "use `actions` for background D-Bus actions, or launch the app with "
                    "`launch --background`."
                )

            # Tier 2: Pointer click if valid coordinates exist
            if self._entry_has_valid_global_coords(entry, backend=target_backend):
                self._guard_if_foreground(use_ws, force=force)
                target_backend.pointer_click(entry.cx, entry.cy, button=button, count=count)
                self._mark_if_foreground(use_ws)
                return {
                    "ok": True,
                    "method": "pointer",
                    "backgroundSafe": use_ws,
                    "workspace": use_ws,
                    "ref": ref_id,
                    "x": entry.cx,
                    "y": entry.cy,
                }

            # Tier 3: Focus + Return/Space fallback
            self._guard_if_foreground(use_ws, force=force)
            if entry.accessible is not None and grab_node_focus(entry.accessible):
                target_backend.key_combo("Return")
                self._mark_if_foreground(use_ws)
                return {
                    "ok": True,
                    "method": "focus+return",
                    "backgroundSafe": use_ws,
                    "workspace": use_ws,
                    "ref": ref_id,
                }

            raise ValueError(
                f"Could not click ref {ref_id!r} without global coordinates. "
                "Try `screenshot --grid` and click by --x/--y."
            )

        x = args.get("x")
        y = args.get("y")
        if x is None or y is None:
            raise ValueError("Provide either `ref` or both `x` and `y`.")
        use_ws = self._use_workspace(args)
        target_backend = self._select_backend(use_ws)
        self._guard_if_foreground(use_ws, force=force)
        target_backend.pointer_click(float(x), float(y), button=button, count=count)
        self._mark_if_foreground(use_ws)
        return {
            "ok": True,
            "method": "pointer",
            "backgroundSafe": use_ws,
            "workspace": use_ws,
            "x": float(x),
            "y": float(y),
        }

    def _tool_move(self, args: dict[str, Any]) -> dict[str, Any]:
        force = bool(args.get("force", False))
        smooth = bool(args.get("smooth", False))
        steps = int(args.get("steps", 12))
        duration_ms = int(args.get("durationMs", 180))
        ref_id = args.get("ref")
        dx = args.get("dx")
        dy = args.get("dy")

        if dx is not None or dy is not None:
            use_ws = self._use_workspace(args)
            target_backend = self._select_backend(use_ws)
            self._guard_if_foreground(use_ws, force=force)
            target_backend.pointer_move_relative(float(dx or 0.0), float(dy or 0.0))
            self._mark_if_foreground(use_ws)
            return {
                "ok": True,
                "method": "move-relative",
                "backgroundSafe": use_ws,
                "workspace": use_ws,
                "dx": float(dx or 0.0),
                "dy": float(dy or 0.0),
            }

        if ref_id:
            entry = self.snapshots.lookup_ref(str(ref_id), args.get("window"))
            if entry is None:
                raise ValueError(f"Unknown ref: {ref_id!r}. Run snapshot first.")
            use_ws = self._use_workspace(args, window_id=entry.window_id)
            target_backend = self._select_backend(use_ws)
            if not self._entry_has_valid_global_coords(entry, backend=target_backend):
                raise ValueError(f"Ref {ref_id!r} has no reliable global screen coordinates.")
            tx, ty = float(entry.cx), float(entry.cy)
        else:
            x, y = args.get("x"), args.get("y")
            if x is None or y is None:
                raise ValueError("Provide `ref`, (`x`, `y`), or (`dx`, `dy`).")
            use_ws = self._use_workspace(args)
            target_backend = self._select_backend(use_ws)
            tx, ty = float(x), float(y)

        self._guard_if_foreground(use_ws, force=force)
        if smooth:
            target_backend.pointer_move_smooth(tx, ty, steps=steps, duration_ms=duration_ms)
        else:
            target_backend.pointer_move(tx, ty)
        self._mark_if_foreground(use_ws)
        return {
            "ok": True,
            "method": "move-smooth" if smooth else "move",
            "backgroundSafe": use_ws,
            "workspace": use_ws,
            "x": tx,
            "y": ty,
        }

    def _tool_mouse_button(self, args: dict[str, Any]) -> dict[str, Any]:
        action = str(args.get("action") or "").lower()
        if action not in ("down", "up"):
            raise ValueError("`action` must be 'down' or 'up'.")
        button = str(args.get("button") or "left")
        use_ws = self._use_workspace(args)
        target_backend = self._select_backend(use_ws)
        self._guard_if_foreground(use_ws, force=bool(args.get("force", False)))
        x, y = args.get("x"), args.get("y")
        if x is not None and y is not None:
            target_backend.pointer_move(float(x), float(y))
        target_backend.pointer_button(button, action == "down")
        self._mark_if_foreground(use_ws)
        return {
            "ok": True,
            "action": action,
            "button": button,
            "backgroundSafe": use_ws,
            "workspace": use_ws,
        }

    def _enter_text(
        self,
        text: str,
        paste: bool = False,
        *,
        backend: DesktopBackend | None = None,
        use_ws: bool = False,
    ) -> str:
        target_backend = backend or self.backend
        non_ascii_uinput = False
        if not use_ws and target_backend.session_type == "wayland":
            if target_backend.status().get("inputBackend") == "uinput" and not can_type_ascii(text):
                non_ascii_uinput = True
        use_paste = paste or ("\n" in text) or (len(text) > 120) or non_ascii_uinput
        if use_paste:
            prev_clip: str | None = None
            try:
                prev_clip = target_backend.clipboard_get()
            except Exception:
                prev_clip = None
            target_backend.clipboard_set(text)
            time.sleep(0.02)
            try:
                target_backend.key_combo("Control+v")
                self._mark_if_foreground(use_ws)
                time.sleep(0.05)
            finally:
                if prev_clip is not None:
                    try:
                        target_backend.clipboard_set(prev_clip)
                    except Exception:
                        pass
            return "paste"
        target_backend.type_text(text)
        self._mark_if_foreground(use_ws)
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
                return {"ok": True, "method": "atspi-editable-text", "backgroundSafe": True, "ref": ref_id}

        use_ws = self._use_workspace(args, window_id=entry.window_id)
        target_backend = self._select_backend(use_ws)
        self._guard_if_foreground(use_ws, force=force)
        if entry.kind == "ocr" and entry.cx is not None and entry.cy is not None:
            target_backend.pointer_click(entry.cx, entry.cy, button="left", count=1)
        elif entry.accessible is not None:
            if not grab_node_focus(entry.accessible):
                if self._entry_has_valid_global_coords(entry, backend=target_backend):
                    target_backend.pointer_click(entry.cx, entry.cy, button="left", count=1)
                else:
                    perform_node_action(entry.accessible)

        time.sleep(0.05)
        if clear:
            target_backend.key_combo("Control+a")
            time.sleep(0.03)
        mode = self._enter_text(text, paste=paste, backend=target_backend, use_ws=use_ws)
        return {
            "ok": True,
            "method": f"focus+{mode}",
            "backgroundSafe": use_ws,
            "workspace": use_ws,
            "ref": ref_id,
        }

    def _tool_type(self, args: dict[str, Any]) -> dict[str, Any]:
        text = str(args["text"])
        ref_id = args.get("ref")
        paste = bool(args.get("paste", False))
        force = bool(args.get("force", False))
        entry = self.snapshots.lookup_ref(str(ref_id), args.get("window")) if ref_id else None
        if ref_id and entry is None:
            raise ValueError(f"Unknown ref: {ref_id!r}")
        use_ws = self._use_workspace(args, window_id=entry.window_id if entry else None)
        target_backend = self._select_backend(use_ws)
        self._guard_if_foreground(use_ws, force=force)
        if entry is not None:
            if entry.kind == "ocr" and entry.cx is not None and entry.cy is not None:
                target_backend.pointer_click(entry.cx, entry.cy)
            elif entry.accessible is not None:
                grab_node_focus(entry.accessible)
            time.sleep(0.05)
        mode = self._enter_text(text, paste=paste, backend=target_backend, use_ws=use_ws)
        return {
            "ok": True,
            "method": mode,
            "backgroundSafe": use_ws,
            "workspace": use_ws,
            "length": len(text),
        }

    def _tool_press(self, args: dict[str, Any]) -> dict[str, Any]:
        combo = str(args["combo"])
        ref_id = args.get("ref")
        entry = self.snapshots.lookup_ref(str(ref_id), args.get("window")) if ref_id else None
        use_ws = self._use_workspace(args, window_id=entry.window_id if entry else None)
        target_backend = self._select_backend(use_ws)
        self._guard_if_foreground(use_ws, force=bool(args.get("force", False)))
        if entry is not None and entry.accessible is not None:
            grab_node_focus(entry.accessible)
            time.sleep(0.04)
        target_backend.key_combo(combo)
        self._mark_if_foreground(use_ws)
        return {"ok": True, "combo": combo, "backgroundSafe": use_ws, "workspace": use_ws}

    def _tool_hover(self, args: dict[str, Any]) -> dict[str, Any]:
        force = bool(args.get("force", False))
        ref_id = args.get("ref")
        if ref_id:
            entry = self.snapshots.lookup_ref(str(ref_id), args.get("window"))
            if entry is None:
                raise ValueError(f"Unknown ref: {ref_id!r}. Run snapshot first.")
            use_ws = self._use_workspace(args, window_id=entry.window_id)
            target_backend = self._select_backend(use_ws)
            if not self._entry_has_valid_global_coords(entry, backend=target_backend):
                raise ValueError(
                    f"Ref {ref_id!r} has no reliable global screen coordinates on Wayland. "
                    "Use OCR refs or `screenshot --grid` with --x/--y."
                )
            self._guard_if_foreground(use_ws, force=force)
            target_backend.pointer_move(entry.cx, entry.cy)
            self._mark_if_foreground(use_ws)
            return {
                "ok": True,
                "x": entry.cx,
                "y": entry.cy,
                "backgroundSafe": use_ws,
                "workspace": use_ws,
            }
        x, y = args.get("x"), args.get("y")
        if x is None or y is None:
            raise ValueError("Provide either `ref` or `x` and `y`.")
        use_ws = self._use_workspace(args)
        target_backend = self._select_backend(use_ws)
        self._guard_if_foreground(use_ws, force=force)
        target_backend.pointer_move(float(x), float(y))
        self._mark_if_foreground(use_ws)
        return {
            "ok": True,
            "x": float(x),
            "y": float(y),
            "backgroundSafe": use_ws,
            "workspace": use_ws,
        }

    def _resolve_point(
        self,
        ref_id: Any,
        x: Any,
        y: Any,
        window: str | None,
        *,
        backend: DesktopBackend | None = None,
    ) -> tuple[float, float]:
        if ref_id:
            entry = self.snapshots.lookup_ref(str(ref_id), window)
            if entry is None or not self._entry_has_valid_global_coords(entry, backend=backend):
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
        use_ws = self._use_workspace(args)
        target_backend = self._select_backend(use_ws)
        x1, y1 = self._resolve_point(args.get("fromRef"), args.get("x1"), args.get("y1"), win, backend=target_backend)
        x2, y2 = self._resolve_point(args.get("toRef"), args.get("x2"), args.get("y2"), win, backend=target_backend)
        button = str(args.get("button") or "left")
        self._guard_if_foreground(use_ws, force=bool(args.get("force", False)))
        target_backend.pointer_drag(x1, y1, x2, y2, button=button)
        self._mark_if_foreground(use_ws)
        return {
            "ok": True,
            "from": [x1, y1],
            "to": [x2, y2],
            "button": button,
            "backgroundSafe": use_ws,
            "workspace": use_ws,
        }

    def _tool_scroll(self, args: dict[str, Any]) -> dict[str, Any]:
        dx = float(args.get("dx", 0))
        dy = float(args.get("dy", 0))
        x = args.get("x")
        y = args.get("y")
        ref_id = args.get("ref")
        entry = self.snapshots.lookup_ref(str(ref_id), args.get("window")) if ref_id else None
        if entry is not None and dx == 0.0 and dy == 0.0 and entry.accessible is not None:
            if scroll_node_into_view(entry.accessible):
                return {"ok": True, "method": "atspi-scroll-to", "backgroundSafe": True, "ref": ref_id}

        use_ws = self._use_workspace(args, window_id=entry.window_id if entry else None)
        target_backend = self._select_backend(use_ws)
        if entry is not None and self._entry_has_valid_global_coords(entry, backend=target_backend):
            x, y = entry.cx, entry.cy
        self._guard_if_foreground(use_ws, force=bool(args.get("force", False)))
        target_backend.pointer_scroll(
            dx=dx,
            dy=dy,
            x=float(x) if x is not None else None,
            y=float(y) if y is not None else None,
        )
        self._mark_if_foreground(use_ws)
        return {"ok": True, "dx": dx, "dy": dy, "backgroundSafe": use_ws, "workspace": use_ws}

    def _tool_screenshot(self, args: dict[str, Any]) -> dict[str, Any]:
        output = Path(args["output"]) if args.get("output") else None
        region_raw = args.get("region")
        region = tuple(int(v) for v in region_raw) if region_raw and len(region_raw) == 4 else None
        max_width = int(args["maxWidth"]) if args.get("maxWidth") else None
        use_ws = self._use_workspace(args)
        target_backend = self._select_backend(use_ws)

        meta = target_backend.screenshot(output_path=output, region=region, max_width=max_width)
        meta["workspace"] = use_ws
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
        lease = self.backend.session_lease() if use_ocr else None
        if lease is not None:
            lease.__enter__()
        try:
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
                time.sleep(0.12)
        finally:
            if lease is not None:
                lease.__exit__(None, None, None)

        return {"ok": False, "matched": False, "error": f"Timed out after {timeout}s"}

    def _tool_clipboard(self, args: dict[str, Any]) -> dict[str, Any]:
        action = str(args.get("action") or "get").lower()
        force = bool(args.get("force", False))
        use_ws = self._use_workspace(args)
        target_backend = self._select_backend(use_ws)
        if action == "get":
            return {
                "ok": True,
                "action": "get",
                "workspace": use_ws,
                "text": target_backend.clipboard_get(),
            }
        if action == "set":
            self._guard_if_foreground(use_ws, force=force)
            text = str(args.get("text", ""))
            target_backend.clipboard_set(text)
            return {
                "ok": True,
                "action": "set",
                "backgroundSafe": use_ws,
                "workspace": use_ws,
                "length": len(text),
            }
        if action == "copy_focused":
            self._guard_if_foreground(use_ws, force=force)
            target_backend.key_combo("Control+c")
            self._mark_if_foreground(use_ws)
            time.sleep(0.12)
            return {
                "ok": True,
                "action": "copy_focused",
                "backgroundSafe": use_ws,
                "workspace": use_ws,
                "text": target_backend.clipboard_get(),
            }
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

    def _tool_memory(self, args: dict[str, Any]) -> dict[str, Any]:
        action = str(args.get("action") or "summary").lower().replace("-", "_")
        limit = int(args.get("limit", 15))
        if action == "summary":
            return self.memory.summary(limit=limit)
        if action == "list":
            events = self.memory.list_events(
                limit=int(args.get("limit", 25)),
                tool=args.get("tool"),
                window=args.get("window"),
            )
            return {"ok": True, "count": len(events), "events": events}
        if action == "set_task":
            return self.memory.set_task(
                args.get("task"),
                window=args.get("window"),
                note=args.get("note"),
            )
        if action == "clear":
            return self.memory.clear()
        raise ValueError(f"Unknown memory action: {action!r}")

    def _tool_browser(self, args: dict[str, Any]) -> dict[str, Any]:
        action = str(args.get("action") or "status").lower().replace("-", "_")
        tab_id = args.get("tabId") or args.get("tab")
        if action == "status":
            return self.browser.status()
        if action == "start":
            headless = False if args.get("headed") else bool(args.get("headless", True))
            return self.browser.start(
                port=int(args["port"]) if args.get("port") else None,
                headless=headless,
                binary=args.get("binary"),
                url=args.get("url"),
            )
        if action == "connect":
            return self.browser.connect(port=int(args["port"]) if args.get("port") else None)
        if action == "stop":
            return self.browser.stop()
        if action == "tabs":
            return self.browser.tabs()
        if action in ("open_tab", "open"):
            return self.browser.open_tab(str(args.get("url") or "about:blank"))
        if action == "navigate":
            return self.browser.navigate(str(args.get("url") or ""), tab_id=tab_id)
        if action in ("close_tab", "close"):
            return self.browser.close_tab(tab_id=tab_id)
        if action == "snapshot":
            return self.browser.snapshot(
                tab_id=tab_id,
                interactive=bool(args.get("interactive", True)),
                find=args.get("find"),
                max_items=int(args.get("maxItems", 100)),
            )
        if action == "click":
            return self.browser.click(
                ref=args.get("ref"),
                selector=args.get("selector"),
                x=float(args["x"]) if args.get("x") is not None else None,
                y=float(args["y"]) if args.get("y") is not None else None,
                tab_id=tab_id,
                button=str(args.get("button") or "left"),
                double=bool(args.get("double", False)),
            )
        if action == "fill":
            return self.browser.fill(
                ref=args.get("ref"),
                selector=args.get("selector"),
                text=str(args.get("text", "")),
                clear=bool(args.get("clear", True)),
                tab_id=tab_id,
            )
        if action == "press":
            return self.browser.press(str(args.get("key") or args.get("combo") or ""), tab_id=tab_id)
        if action == "scroll":
            return self.browser.scroll(
                dx=float(args.get("dx", 0.0)),
                dy=float(args.get("dy", 600.0)),
                tab_id=tab_id,
            )
        if action == "text":
            return self.browser.text(tab_id=tab_id, max_chars=int(args.get("maxChars", 8000)))
        if action == "eval":
            return self.browser.eval(str(args.get("expression") or ""), tab_id=tab_id)
        if action == "screenshot":
            out_path = Path(args["output"]) if args.get("output") else None
            return self.browser.screenshot(tab_id=tab_id, output_path=out_path)
        raise ValueError(f"Unknown browser action: {action!r}")

    def _tool_voice(self, args: dict[str, Any]) -> dict[str, Any]:
        action = str(args.get("action") or "status").lower().replace("-", "_")
        if action == "status":
            return self.voice.status()
        if action == "listen":
            return self.voice.listen(
                timeout=float(args.get("timeout", 8.0)),
                max_duration=float(args["maxDuration"]) if args.get("maxDuration") is not None else None,
                silence_seconds=float(args["silenceSeconds"]) if args.get("silenceSeconds") is not None else None,
                energy_threshold=float(args["energyThreshold"]) if args.get("energyThreshold") is not None else None,
                auto_dispatch=args.get("autoDispatch"),
                wake_word=args.get("wakeWord"),
                keep_audio=bool(args.get("keepAudio", True)),
                include_audio=args.get("includeAudio"),
            )
        if action == "start":
            return self.voice.start(
                wake_word=args.get("wakeWord"),
                auto_dispatch=args.get("autoDispatch"),
                energy_threshold=float(args["energyThreshold"]) if args.get("energyThreshold") is not None else None,
                silence_seconds=float(args["silenceSeconds"]) if args.get("silenceSeconds") is not None else None,
            )
        if action == "stop":
            return self.voice.stop()
        if action == "poll":
            return self.voice.poll(
                limit=int(args.get("limit", 20)),
                clear=bool(args.get("clear", True)),
                include_audio=args.get("includeAudio"),
            )
        if action == "command":
            return self.voice.command(
                str(args.get("text") or ""),
                execute=bool(args.get("execute", True)),
                wake_word=args.get("wakeWord"),
            )
        if action == "calibrate":
            return self.voice.calibrate(
                duration=float(args.get("duration", 2.0)),
                apply=bool(args.get("apply", True)),
                persist=bool(args.get("persist", False)),
            )
        if action == "configure":
            cfg_kwargs: dict[str, Any] = {
                "mode": args.get("mode"),
                "energy_threshold": float(args["energyThreshold"]) if args.get("energyThreshold") is not None else None,
                "silence_seconds": float(args["silenceSeconds"]) if args.get("silenceSeconds") is not None else None,
                "max_duration": float(args["maxDuration"]) if args.get("maxDuration") is not None else None,
                "auto_dispatch": args.get("autoDispatch"),
                "include_audio": args.get("includeAudio"),
                "reminder_enabled": args.get("reminderEnabled"),
                "persist": bool(args.get("persist", False)),
            }
            if "wakeWord" in args:
                cfg_kwargs["wake_word"] = args["wakeWord"]
            if "sttCommand" in args:
                cfg_kwargs["stt_command"] = args["sttCommand"]
            if "sttUrl" in args:
                cfg_kwargs["stt_url"] = args["sttUrl"]
            return self.voice.configure(**cfg_kwargs)
        if action == "resolve":
            return self.voice.resolve(
                utterance_id=args.get("id"),
                transcript=args.get("transcript"),
                intent=args.get("intent"),
                tool=args.get("tool"),
                args=args.get("args"),
                execute=bool(args.get("execute", False)),
                keep_audio=bool(args.get("keepAudio", True)),
            )
        raise ValueError(f"Unknown voice action: {action!r}")

    def _tool_run_steps(self, args: dict[str, Any]) -> dict[str, Any]:
        steps = args.get("steps") or []
        if not isinstance(steps, list):
            raise ValueError("`steps` must be a list of {tool, args} objects.")
        results: list[dict[str, Any]] = []
        with self.backend.session_lease():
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
