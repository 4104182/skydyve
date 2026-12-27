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

from skydyve.a11y import ocr as ocr_mod
from skydyve.a11y.snapshot import RefEntry, SnapshotManager
from skydyve.a11y.tree import (
    WindowInfo,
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
from skydyve.backends.uinput import can_type_ascii
from skydyve.backends.x11 import xsend_button_click
from skydyve.browser_cdp import BrowserManager
from skydyve.config import (
    DEFAULT_A11Y_ENV,
    SCREENSHOTS_DIR,
    detect_session_type,
    ensure_dirs,
    load_settings,
)
from skydyve.context.effects import EffectRecorder
from skydyve.context.engine import ContextEngine
from skydyve.focus_lease import FocusLeaseManager, LeaseDenied
from skydyve.installer import check_mcp_setup
from skydyve.memory import SessionMemory
from skydyve.placement import PlacementPolicy, ZOrderMeter, strip_activation_env
from skydyve.system import SystemInspector
from skydyve.user_guard import UserActiveError, UserPriorityGuard
from skydyve.voice import VoiceManager
from skydyve.window_registry import StableWindowRegistry
from skydyve.wm import get_default_provider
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
                    "enum": ["list", "target", "focus", "close", "minimize", "maximize"],
                    "default": "list",
                },
                "window": {"type": "string", "description": "Window id (e.g. w1), app name, or title substring."},
                "workspace": {"type": "boolean", "default": False, "description": "Target the isolated background workspace."},
                "raise": {"type": "boolean", "default": False, "description": "Explicitly allow raising/focusing (requires user permission under background policy)."},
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
            "Default placement is below (visible desktop, underneath user windows) without stealing "
            "focus. Use placement='hidden' (or workspace=true) for an isolated Xvfb workspace, or "
            "placement='foreground' only with explicit user permission."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": ".desktop id, executable/command, file path, or URL."},
                "args": {"type": "array", "items": {"type": "string"}},
                "waitSeconds": {"type": "number", "default": 5.0},
                "noA11yFlags": {"type": "boolean", "default": False},
                "placement": {"type": "string", "enum": ["below", "hidden", "foreground"], "description": "below = on real desktop under user windows (default); hidden = isolated Xvfb workspace; foreground = explicit raise with user permission."},
                "background": {"type": "boolean", "default": False, "description": "Alias for placement='below' (visible under user windows, focus preserved)."},
                "workspace": {"type": "boolean", "default": False, "description": "Launch in the isolated hidden Xvfb workspace (placement='hidden')."},
                "raise": {"type": "boolean", "default": False, "description": "Explicitly allow foreground raise (requires user permission)."},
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
            "Targets the session-bound window when `window` is omitted. Automatically wakes shallow "
            "Chromium/Electron trees and falls back to local OCR only for visible/workspace targets "
            "when AT-SPI2 is sparse and tesseract is installed. Never captures occluded windows."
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
                "raise": {"type": "boolean", "default": False, "description": "Explicitly allow raising/focusing the target (requires user permission under background policy)."},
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
                "raise": {"type": "boolean", "default": False, "description": "Explicitly allow raising/focusing the target (requires user permission under background policy)."},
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
                "raise": {"type": "boolean", "default": False, "description": "Explicitly allow raising/focusing the target (requires user permission under background policy)."},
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
                "raise": {"type": "boolean", "default": False, "description": "Explicitly allow raising/focusing the target (requires user permission under background policy)."},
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
        "name": "context",
        "description": (
            "Read the live desktop world model: focused window, stack with occlusion, bound target, "
            "dialogs, busy processes, browser state, recent sequenced events, and source health. "
            "Use the returned cursor with since to get only deltas. No screenshots needed."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "since": {"type": "integer", "description": "Return events with seq > since."},
                "include": {"type": "array", "items": {"type": "string", "enum": ["stack", "events", "dialogs", "busy", "system", "browser", "focus"]}},
                "maxEvents": {"type": "integer", "default": 50, "description": "Max events to return (cap 200)."},
                "window": {"type": "string", "description": "Optional explicit target for this query only (does not rebind)."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "system",
        "description": (
            "Read-only OS state inspection: processes, sessions, power, network, notifications, "
            "logs, mounts (or all). No shell, no root, bounded output <= 50KB."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["processes", "sessions", "power", "network", "notifications", "logs", "mounts", "all"], "default": "all"},
                "pid": {"type": "integer"},
                "filter": {"type": "string"},
                "limit": {"type": "integer", "default": 50},
                "unit": {"type": "string"},
                "lines": {"type": "integer", "default": 40},
                "priority": {"type": "string"},
            },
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
                "since": {"type": "integer", "description": "Optional context cursor for event-driven waits."},
                "event": {"type": "string", "description": "Optional event type prefix to match (e.g. browser.dialog, wm.created)."},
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
                    "enum": ["summary", "list", "set_task", "clear", "target", "set_target", "clear_target"],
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
                        "dom",
                        "ax",
                        "events",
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
                "xpath": {"type": "string"},
                "pierce": {"type": "boolean", "default": True},
                "attrs": {"type": "array", "items": {"type": "string"}},
                "styles": {"type": "array", "items": {"type": "string"}},
                "maxNodes": {"type": "integer", "default": 100},
                "visibleOnly": {"type": "boolean", "default": True},
                "since": {"type": "number"},
                "clear": {"type": "boolean", "default": True},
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

    _EFFECT_TOOLS = frozenset(
        {
            "click",
            "move",
            "mouse_button",
            "fill",
            "type",
            "press",
            "hover",
            "drag",
            "scroll",
            "select",
            "set_value",
            "clipboard",
            "launch",
            "actions",
            "windows",
            "browser",
        }
    )

    def __init__(
        self,
        backend: DesktopBackend,
        user_guard: UserPriorityGuard | None = None,
        workspace: WorkspaceManager | None = None,
        memory: SessionMemory | None = None,
        browser: BrowserManager | None = None,
        voice: VoiceManager | None = None,
        *,
        wm_provider: Any = None,
        registry: Any = None,
        context: Any = None,
        placement: PlacementPolicy | None = None,
        effect_recorder: EffectRecorder | None = None,
        focus_lease: FocusLeaseManager | None = None,
        system: SystemInspector | None = None,
        settings: dict[str, Any] | None = None,
    ) -> None:
        self.settings = dict(settings) if settings is not None else load_settings()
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
            self.user_guard = UserPriorityGuard(
                enabled=bool(self.settings.get("userPriority", True)),
                idle_threshold_ms=int(self.settings.get("userIdleThresholdMs", 2000)),
                yield_wait_seconds=float(self.settings.get("yieldWaitSeconds", 0.8)),
            )
        else:
            self.user_guard = user_guard
        self.policy = placement if placement is not None else PlacementPolicy(self.settings)
        self.wm = wm_provider if wm_provider is not None else get_default_provider()
        self.registry = registry if registry is not None else StableWindowRegistry()
        self.meter = ZOrderMeter()
        self.context = (
            context
            if context is not None
            else ContextEngine(
                wm_provider=self.wm,
                registration=self.registry,
                browser=self.browser,
                workspace=self.workspace,
                settings=self.settings,
            )
        )
        world = getattr(self.context, "world", None)
        self.effect_recorder = (
            effect_recorder
            if effect_recorder is not None
            else (EffectRecorder(world, meter=self.meter, settle_ms=self.policy.z_order_settle_ms) if world is not None else None)
        )
        self.focus_lease = (
            focus_lease
            if focus_lease is not None
            else FocusLeaseManager(
                self.wm,
                self.user_guard,
                idle_ms=self.policy.focus_lease_idle_ms,
                max_ms=self.policy.focus_lease_max_ms,
            )
        )
        self.system = system if system is not None else SystemInspector()
        self._handoffs: dict[str, threading.Event] = {}
        self._handoff_lock = threading.Lock()
        self._window_pids: dict[str, int] = {}
        self._window_cache: dict[str, Any] = {}
        self._known_window_ids: set[str] = set()
        self._watch_tokens: list[str] = []
        self._watch_targets: dict[str, str] = {}
        self._effect_target_wm_id: str | None = None
        # Keep the context engine's target mirror in sync with persisted session state.
        try:
            bound = self.memory.get_target()
            setter = getattr(self.context, "set_target", None)
            if bound and callable(setter):
                setter(bound)
        except Exception:
            pass

    def start_background(self) -> None:
        """Start long-running context sources (called by the daemon)."""
        starter = getattr(self.context, "start", None)
        if callable(starter):
            try:
                starter()
            except Exception:
                pass

    def shutdown(self) -> None:
        """Stop owned voice listener, background browser, context, and workspace resources cleanly."""
        for token in list(self._watch_tokens):
            try:
                self.wm.release_below(token)
            except Exception:
                pass
        self._watch_tokens.clear()
        self._watch_targets.clear()
        for obj in (self.context, self.voice, self.browser, self.workspace):
            stopper = getattr(obj, "stop", None)
            if callable(stopper):
                try:
                    stopper()
                except Exception:
                    pass

    # ------------------------------------------------------------------ workspace / guards
    def _use_workspace(
        self,
        args: dict[str, Any],
        *,
        window_id: str | None = None,
        pid: int | None = None,
    ) -> bool:
        placement = str(args.get("placement") or "").strip().lower()
        if args.get("workspace") or placement == "hidden":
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

    # ------------------------------------------------------------------ recording / effects
    def _should_record(self, name: str, params: dict[str, Any]) -> bool:
        if name in ("status", "memory", "run_steps", "context", "system"):
            return False
        if name == "windows" and str(params.get("action") or "list").lower() in ("list", "target"):
            return False
        if name == "voice" and str(params.get("action") or "status").lower() in ("status", "poll"):
            return False
        if name == "browser" and str(params.get("action") or "status").lower() in (
            "status",
            "tabs",
            "dom",
            "ax",
            "events",
            "snapshot",
            "text",
            "eval",
        ):
            return False
        return True

    def _should_effect(self, name: str, params: dict[str, Any]) -> bool:
        if name not in self._EFFECT_TOOLS:
            return False
        if name == "windows":
            return str(params.get("action") or "list").lower() in ("focus", "close", "minimize", "maximize")
        if name == "actions":
            return str(params.get("action") or "list").lower() in ("invoke", "mpris")
        if name == "browser":
            return str(params.get("action") or "status").lower() not in (
                "status",
                "tabs",
                "dom",
                "ax",
                "events",
                "snapshot",
                "text",
                "eval",
            )
        if name == "clipboard":
            return str(params.get("action") or "get").lower() in ("set", "copy_focused")
        return True

    def _ref_hint_for(self, params: dict[str, Any]) -> str | None:
        ref_id = params.get("ref")
        if not ref_id:
            return None
        entry = self.snapshots.lookup_ref(str(ref_id), params.get("window"))
        if entry is None:
            return None
        return f"{entry.name} {entry.role}"

    # ------------------------------------------------------------------ dispatch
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
            "context": self._tool_context,
            "system": self._tool_system,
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
        do_effect = self._should_effect(name, params) and self.policy.background and self.effect_recorder is not None
        before_eff: dict[str, Any] | None = None
        self._effect_target_wm_id = None
        if do_effect:
            try:
                before_eff = self.effect_recorder.begin(self.wm, self._bound_wm_id())
            except Exception:
                before_eff = None
        try:
            res = handler(params)
            if do_effect and before_eff is not None and isinstance(res, dict):
                if res.get("ok") is not False and not res.get("needsTarget") and not res.get("gone") and not res.get("refused") and not res.get("needsForeground"):
                    final_target = self._effect_target_wm_id
                    win_dict = res.get("window")
                    if isinstance(win_dict, dict) and win_dict.get("wmId"):
                        final_target = str(win_dict.get("wmId")) or final_target
                    if final_target is None:
                        final_target = self._bound_wm_id()
                    try:
                        raised_override = True if res.get("explicitRaise") and res.get("ok") is not False else None
                        eff = self.effect_recorder.finish(
                            before_eff,
                            self.wm,
                            final_target,
                            res,
                            raised_override=raised_override,
                        )
                        res["effect"] = eff
                        res.setdefault("zOrder", eff.get("zOrder"))
                        if eff.get("policyViolation"):
                            res["policyViolation"] = True
                    except Exception:
                        pass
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

    # ------------------------------------------------------------------ window helpers
    def _enumerate_windows(self) -> tuple[list[Any], int]:
        try:
            raw = list_windows_and_app_count(self.wm, self.registry)
        except TypeError:
            raw = list_windows_and_app_count()
        if isinstance(raw, tuple) and len(raw) == 2:
            wins, apps_count = raw
        else:
            wins, apps_count = list(raw or []), 0
        wins = list(wins or [])
        if self.workspace.is_running():
            try:
                wins.extend(self._workspace_window_infos())
            except Exception:
                pass
        current: set[str] = set()
        for w in wins:
            wid = getattr(w, "id", None)
            if wid:
                current.add(str(wid))
                self._window_cache[str(wid)] = w
                pid = getattr(w, "pid", None)
                if pid:
                    self._window_pids[str(wid)] = int(pid)
        # Tombstone windows we have seen before that disappeared from enumeration.
        if self.registry is not None:
            for old_id in list(self._known_window_ids - current):
                try:
                    self.registry.mark_gone(old_id)
                except Exception:
                    pass
        self._known_window_ids = current
        return wins, int(apps_count or 0)

    def _list_windows(self) -> list[Any]:
        wins, _ = self._enumerate_windows()
        return wins

    def _wm_window_to_info(self, wm_w: Any, *, provider: str | None = None) -> WindowInfo | None:
        wid = str(getattr(wm_w, "wm_id", "") or "")
        if not wid:
            return None
        prov = provider or str(getattr(wm_w, "provider", "") or "") or None
        rec = None
        if self.registry is not None:
            try:
                rec = self.registry.resolve_or_create(
                    provider=prov,
                    wm_id=wid,
                    stable_seq=getattr(wm_w, "stable_seq", None),
                    pid=int(getattr(wm_w, "pid", 0) or 0),
                    app=str(getattr(wm_w, "app", "") or ""),
                    title=str(getattr(wm_w, "title", "") or ""),
                )
            except Exception:
                rec = None
        return WindowInfo(
            id=rec.id if rec is not None else "",
            app=str(getattr(wm_w, "app", "") or ""),
            title=str(getattr(wm_w, "title", "") or ""),
            pid=int(getattr(wm_w, "pid", 0) or 0),
            role="window",
            active=bool(getattr(wm_w, "focused", False)),
            extents=getattr(wm_w, "rect", None),
            stack_index=getattr(wm_w, "stack_index", None),
            occluded=False,
            focused=bool(getattr(wm_w, "focused", False)),
            minimized=bool(getattr(wm_w, "minimized", False)),
            workspace=getattr(wm_w, "workspace", None),
            wm_id=wid,
            wm_provider=prov,
            stack_known=getattr(wm_w, "stack_index", None) is not None,
            stable_seq=getattr(wm_w, "stable_seq", None),
        )

    def _workspace_window_infos(self) -> list[WindowInfo]:
        prov = self.workspace.provider()
        if prov is None:
            return []
        try:
            if not prov.available():
                return []
            raw = list(prov.list_windows())
        except Exception:
            return []
        out: list[WindowInfo] = []
        for wm_w in raw:
            # Namespace provider so workspace wm_ids never collide with host ids in the registry.
            win = self._wm_window_to_info(wm_w, provider="workspace:x11_ewmh")
            if win is not None:
                # Workspace input is isolated and never user focus on the host desktop.
                win.active = False
                win.focused = False
                out.append(win)
        return out

    @staticmethod
    def _win_threshold(window: Any) -> dict[str, Any]:
        d = window.to_dict() if hasattr(window, "to_dict") else dict(window or {})
        focused = d.get("focusedByUser")
        if focused is None:
            focused = d.get("focused", d.get("active", False))
        return {
            "id": d.get("id"),
            "app": d.get("app"),
            "title": d.get("title"),
            "focusedByUser": bool(focused),
            "stackIndex": d.get("stackIndex", d.get("stack_index")),
            "occluded": bool(d.get("occluded", False)),
            "wmId": d.get("wmId", d.get("wm_id")),
            "pid": d.get("pid"),
            "gone": bool(d.get("gone", False)),
        }

    def _window_echo(self, window: Any, *, gone: bool = False) -> dict[str, Any]:
        if window is None:
            return {"id": None, "app": None, "title": None, "focusedByUser": False, "stackIndex": None, "occluded": False, "gone": gone}
        out = self._win_threshold(window)
        if gone:
            out["gone"] = True
        return out

    def _entry_echo(self, entry: RefEntry) -> dict[str, Any]:
        win = self._window_cache.get(str(entry.window_id))
        if win is not None:
            return self._window_echo(win)
        return {
            "id": entry.window_id,
            "app": "",
            "title": "",
            "focusedByUser": bool(entry.window_active),
            "stackIndex": None,
            "occluded": not bool(entry.window_active),
            "wmId": None,
            "pid": None,
            "gone": False,
        }

    def _cached_window_for_entry(self, entry: RefEntry) -> Any:
        return self._window_cache.get(str(entry.window_id))

    def _candidates(self, wins: list[Any], limit: int = 20) -> list[dict[str, Any]]:
        out = []
        for w in wins[:limit]:
            out.append(self._window_echo(w))
        return out

    def _needs_target(self, wins: list[Any], hint: str | None = None) -> dict[str, Any]:
        return {
            "ok": False,
            "needsTarget": True,
            "error": "No target window is bound.",
            "candidates": self._candidates(wins),
            "hint": hint
            or "Bind a target via launch, snapshot with window, windows {action:'target', window}, or memory {action:'set_target', window}.",
        }

    def _gone_result(self, target: dict[str, Any]) -> dict[str, Any]:
        tid = target.get("id")
        echo = {
            "id": tid,
            "app": target.get("app"),
            "title": target.get("title"),
            "focusedByUser": False,
            "stackIndex": None,
            "occluded": False,
            "wmId": target.get("wmId"),
            "pid": target.get("pid"),
            "gone": True,
            "lastKnown": dict(target),
        }
        return {
            "ok": False,
            "gone": True,
            "id": tid,
            "lastKnown": dict(target),
            "window": echo,
            "hint": "The bound target window closed. Bind a new target via launch, snapshot {window}, or windows {action:'target'}.",
        }

    def _bind_target(self, win: Any, *, by: str = "auto") -> dict[str, Any]:
        data = win.to_dict() if hasattr(win, "to_dict") else dict(win or {})
        if hasattr(win, "id") and getattr(win, "id", None):
            self._window_cache[str(win.id)] = win
            pid = getattr(win, "pid", None)
            if pid:
                self._window_pids[str(win.id)] = int(pid)
        target = self.memory.set_target(data, by=by)
        try:
            setter = getattr(self.context, "set_target", None)
            if callable(setter):
                setter(target)
        except Exception:
            pass
        return target

    def _clear_target(self) -> None:
        self.memory.clear_target()
        try:
            setter = getattr(self.context, "set_target", None)
            if callable(setter):
                setter(None)
        except Exception:
            pass

    def _bound_wm_id(self) -> str | None:
        try:
            target = self.memory.get_target()
        except Exception:
            target = None
        if not isinstance(target, dict):
            return None
        if target.get("wmId"):
            return str(target.get("wmId"))
        tid = target.get("id")
        if tid and self.registry is not None:
            try:
                rec = self.registry.get(str(tid))
                if rec is not None and rec.wm_id:
                    return str(rec.wm_id)
            except Exception:
                pass
        win = self._window_cache.get(str(tid))
        if win is not None:
            return getattr(win, "wm_id", None)
        return None

    def _resolve_target(
        self,
        args: dict[str, Any],
        wins: list[Any] | None = None,
        *,
        bind_explicit: bool = True,
        by: str = "auto",
    ) -> tuple[Any | None, dict[str, Any] | None]:
        wins = wins if wins is not None else self._list_windows()
        query = args.get("window")
        if query is not None and str(query).strip():
            win = resolve_window(str(query), wins)
            if win is None:
                target = self.memory.get_target()
                q = str(query).strip()
                if isinstance(target, dict) and str(target.get("id")) == q:
                    return None, self._gone_result(target)
                if self.registry is not None:
                    try:
                        if self.registry.is_gone(q):
                            return None, self._gone_result({"id": q, **({"boundBy": "registry"} if False else {})})
                    except Exception:
                        pass
                return None, {
                    "ok": False,
                    "error": f"Window not found: {query!r}",
                    "needsTarget": True,
                    "candidates": self._candidates(wins),
                }
            if bind_explicit:
                self._bind_target(win, by=by)
            self._effect_target_wm_id = getattr(win, "wm_id", None)
            return win, None
        target = self.memory.get_target()
        if not isinstance(target, dict) or not target.get("id"):
            return None, self._needs_target(wins)
        tid = str(target.get("id"))
        win = resolve_window(tid, wins)
        if win is None:
            return None, self._gone_result(target)
        self._effect_target_wm_id = getattr(win, "wm_id", None)
        return win, None

    def _set_effect_target(self, win: Any) -> None:
        if win is not None:
            wm_id = getattr(win, "wm_id", None)
            if wm_id:
                self._effect_target_wm_id = str(wm_id)

    def _provider_caps(self) -> dict[str, bool]:
        try:
            caps = self.wm.capabilities() if self.wm is not None else {}
            return dict(caps or {})
        except Exception:
            return {}

    # ------------------------------------------------------------------ input ladder helpers
    def _needs_foreground(
        self,
        action: str,
        window: dict[str, Any] | None,
        reason: str,
        *,
        ref: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        out: dict[str, Any] = {
            "ok": False,
            "needsForeground": True,
            "action": action,
            "window": window,
            "reason": reason,
            "hint": "use handoff or pass raise:true with user permission",
        }
        if ref:
            out["ref"] = ref
        if extra:
            out.update(extra)
        return out

    def _focus_previous_wm_id(self) -> str | None:
        try:
            if self.wm is not None and self.wm.available():
                for w in self.wm.list_windows():
                    if getattr(w, "focused", False):
                        return str(getattr(w, "wm_id", "") or "") or None
        except Exception:
            pass
        return None

    def _try_acquire_lease(
        self,
        win: Any,
        action: str,
        echo: dict[str, Any],
        *,
        ref: str | None = None,
    ) -> tuple[Any | None, dict[str, Any] | None]:
        wm_id = getattr(win, "wm_id", None) if win is not None else None
        if not wm_id:
            return None, self._needs_foreground(
                action,
                echo,
                "target has no window-manager id for a keyboard focus lease",
                ref=ref,
            )
        previous = self._focus_previous_wm_id()
        try:
            grant = self.focus_lease.acquire(str(wm_id), previous=previous)
            return grant, None
        except LeaseDenied as exc:
            extra: dict[str, Any] = {"leaseDenied": exc.code}
            if exc.code == "user_active":
                extra["yieldedToUser"] = True
            return None, self._needs_foreground(action, echo, str(exc), ref=ref, extra=extra)

    def _lease_aborted(self, action: str, echo: dict[str, Any], *, ref: str | None = None) -> dict[str, Any]:
        return self._needs_foreground(
            action,
            echo,
            "user activity detected or lease expired mid-sequence; aborted",
            ref=ref,
            extra={"yieldedToUser": True, "leaseAborted": True},
        )

    def _release_lease(self, grant: Any) -> None:
        try:
            self.focus_lease.release(grant)
        except Exception:
            pass

    def _lease_valid(self, grant: Any) -> bool:
        try:
            return bool(self.focus_lease.validate(grant))
        except Exception:
            return False

    def _can_xsend(self, win: Any) -> bool:
        if win is None or not getattr(win, "wm_id", None):
            return False
        provider = str(getattr(win, "wm_provider", "") or "")
        if provider not in ("x11_ewmh", "x11"):
            return False
        try:
            int(str(win.wm_id), 0)
            return True
        except (TypeError, ValueError):
            return False

    @staticmethod
    def _entry_window_relative(entry: RefEntry, win: Any) -> tuple[int, int] | None:
        if entry.cx is None or entry.cy is None:
            return None
        ext = entry.window_extents or getattr(win, "extents", None)
        if not ext:
            return None
        wx, wy, ww, wh = ext
        rel_x = int(entry.cx - wx)
        rel_y = int(entry.cy - wy)
        if rel_x < 0 or rel_y < 0 or rel_x >= ww or rel_y >= wh:
            return None
        return rel_x, rel_y

    def _try_xsend_click(self, entry: RefEntry, win: Any, *, button: str, count: int) -> dict[str, Any] | None:
        if not self._can_xsend(win):
            return None
        rel = self._entry_window_relative(entry, win)
        if rel is None:
            return None
        button_num = {"left": 1, "middle": 2, "right": 3}.get(button.lower(), 1)
        res: dict[str, Any] | None = None
        for _ in range(max(1, count)):
            res = xsend_button_click(int(str(win.wm_id), 0), rel[0], rel[1], button=button_num)
            if not res.get("ok"):
                return None
        return {
            "ok": True,
            "method": "xsend-event",
            "backgroundSafe": True,
            "workspace": False,
            "ref": entry.ref,
            "x": entry.cx,
            "y": entry.cy,
        }

    def _focus_window_explicit(self, win: Any, echo: dict[str, Any], *, action: str) -> dict[str, Any] | None:
        """Focus/raise a window because the caller explicitly allowed it."""
        try:
            self._guard_if_foreground(False, False)
        except UserActiveError:
            raise
        wm_id = getattr(win, "wm_id", None) if win is not None else None
        ok = False
        if wm_id and self._provider_caps().get("focus"):
            try:
                ok = bool(self.wm.focus(str(wm_id)))
            except Exception:
                ok = False
        if not ok and win is not None:
            ok = window_action(win, "focus", session_type=self.backend.session_type, allow_raise=True)
        if not ok:
            return self._needs_foreground(action, echo, "could not raise/focus target explicitly", extra={"focusFailed": True})
        if wm_id:
            self._release_watches_for(str(wm_id))
        self._mark_if_foreground(False)
        return None

    def _release_watches_for(self, wm_id: str | None) -> None:
        """Stop keep-below watches for a target when the user explicitly raises it."""
        if not wm_id:
            return
        key = str(wm_id)
        for token, target in list(self._watch_targets.items()):
            if target != key:
                continue
            try:
                self.wm.release_below(token)
            except Exception:
                pass
            self._watch_targets.pop(token, None)
            try:
                self._watch_tokens.remove(token)
            except ValueError:
                pass

    # ------------------------------------------------------------------ status / windows
    def _tool_status(self, _args: dict[str, Any]) -> dict[str, Any]:
        bstatus = self.backend.status()
        wins, apps_count = self._enumerate_windows()
        active = next((w for w in wins if getattr(w, "focused", False) or getattr(w, "active", False)), None)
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
            next_step = "Optional: install tesseract-ocr (`sudo apt install tesseract-ocr`) for visible-window OCR fallback."
        try:
            wm_status = self.wm.status() if self.wm is not None else {"provider": None, "available": False}
        except Exception as exc:
            wm_status = {"provider": None, "available": False, "error": str(exc)}
        try:
            ctx_status = self.context.status()
        except Exception:
            ctx_status = {"cursor": 0, "health": {}, "lagMs": None}
        try:
            target = self.memory.get_target()
        except Exception:
            target = None
        session_type = detect_session_type()
        bridge = wm_status.get("bridge") if isinstance(wm_status, dict) else None
        bridge_connected = bool(isinstance(bridge, dict) and bridge.get("connected"))
        needs_relogin = bool(isinstance(bridge, dict) and bridge.get("needsRelogin"))
        needs_extension = bool(
            session_type == "wayland"
            and "gnome" in (os.environ.get("XDG_CURRENT_DESKTOP") or "").lower()
            and not bridge_connected
        )
        return {
            "daemon": "running",
            "sessionType": session_type,
            "backend": bstatus,
            "wm": wm_status,
            "needsExtension": needs_extension,
            "needsRelogin": needs_relogin,
            "workspace": self.workspace.status(),
            "memory": self.memory.compact_status(),
            "browser": self.browser.status(),
            "voice": self.voice.status(),
            "mcp": mcp_status,
            "target": target,
            "context": {
                "cursor": ctx_status.get("cursor"),
                "health": ctx_status.get("health"),
                "lagMs": ctx_status.get("lagMs"),
            },
            "focusLease": self.focus_lease.status(),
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
            "activeWindow": active.to_dict() if active is not None else None,
            "nextStep": next_step,
        }

    def _tool_windows(self, args: dict[str, Any]) -> dict[str, Any]:
        action = str(args.get("action") or "list").lower()
        wins = self._list_windows()
        if action == "list":
            ws_running = self.workspace.is_running()
            out = []
            for w in wins:
                d = w.to_dict()
                if ws_running:
                    d["inWorkspace"] = self.workspace.owns_pid(w.pid)
                out.append(d)
            return {"windows": out}

        if action == "target":
            query = args.get("window")
            if not query:
                tgt = self.memory.get_target()
                if tgt:
                    live = resolve_window(str(tgt.get("id")), wins)
                    if live is None:
                        return self._gone_result(tgt)
                    echo = self._window_echo(live)
                    return {"ok": True, "action": "target", "target": echo, "window": echo, "boundBy": tgt.get("boundBy")}
                return self._needs_target(wins)
            win = resolve_window(str(query), wins)
            if win is None:
                q = str(query).strip()
                tgt = self.memory.get_target()
                if isinstance(tgt, dict) and str(tgt.get("id")) == q:
                    return self._gone_result(tgt)
                return {
                    "ok": False,
                    "error": f"Window not found: {query!r}",
                    "needsTarget": True,
                    "candidates": self._candidates(wins),
                }
            target = self._bind_target(win, by="windows")
            echo = self._window_echo(win)
            return {
                "ok": True,
                "action": "target",
                "target": echo,
                "window": echo,
                "boundBy": target.get("boundBy"),
            }

        win, fail = self._resolve_target(args, wins, bind_explicit=True, by="windows")
        if fail is not None:
            return fail
        echo = self._window_echo(win)
        self._set_effect_target(win)

        if action == "focus":
            refusal = self.policy.gate_raise("focus", args, echo)
            if refusal is not None:
                return {**refusal, "window": echo}
            use_ws = self._use_workspace(args, window_id=win.id, pid=win.pid)
            self._guard_if_foreground(use_ws, force=bool(args.get("force", False)))
            target_display = self.workspace.display if use_ws and self.workspace.is_running() else None
            ok = False
            if use_ws:
                ok = window_action(
                    win,
                    action,
                    session_type="x11",
                    display=target_display,
                    allow_raise=True,
                )
            else:
                wm_id = getattr(win, "wm_id", None)
                if wm_id:
                    self._release_watches_for(str(wm_id))
                if wm_id and self._provider_caps().get("focus"):
                    try:
                        ok = bool(self.wm.focus(str(wm_id)))
                    except Exception:
                        ok = False
                if not ok:
                    ok = window_action(win, action, session_type=self.backend.session_type, display=target_display, allow_raise=True)
            self._mark_if_foreground(use_ws)
            return {
                "ok": ok,
                "action": action,
                "method": "focus" if ok else None,
                "explicitRaise": True,
                "window": echo,
                "workspace": use_ws,
                "backgroundSafe": use_ws,
            }

        if action == "maximize":
            refusal = self.policy.gate_raise("maximize", args, echo)
            if refusal is not None:
                return {**refusal, "window": echo}
            wm_id = getattr(win, "wm_id", None)
            if wm_id:
                self._release_watches_for(str(wm_id))
        if action not in ("close", "minimize", "maximize"):
            raise ValueError(f"Unknown windows action: {action!r}")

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
        res: dict[str, Any] = {
            "ok": ok,
            "action": action,
            "window": echo,
            "workspace": use_ws,
            "backgroundSafe": use_ws,
        }
        if action in ("maximize",) and self.policy.allows_explicit_raise(args):
            res["explicitRaise"] = True
        return res

    # ------------------------------------------------------------------ launch
    def _detect_new_window(
        self,
        proc_pid: int,
        target: str,
        before_ids: set[tuple[int, str]],
        before_wm_ids: set[str],
        deadline: float,
        *,
        use_ws: bool = False,
    ) -> Any | None:
        needle = Path(target).stem.lower()
        while time.monotonic() < deadline:
            if use_ws:
                for w in self._workspace_window_infos():
                    if w.wm_id and w.wm_id in before_wm_ids:
                        continue
                    if w.pid == proc_pid or needle in w.app.lower() or needle in w.title.lower():
                        return w
            else:
                wins = self._list_windows()
                for w in wins:
                    if (w.pid, w.title) not in before_ids:
                        if w.pid == proc_pid or needle in w.app.lower() or needle in w.title.lower():
                            return w
                # Fallback to raw WM windows (apps without AT-SPI frames)
                try:
                    if self.wm is not None and self.wm.available():
                        prov_name = getattr(self.wm, "name", "wm")
                        for wm_w in self.wm.list_windows():
                            wid = str(getattr(wm_w, "wm_id", "") or "")
                            if not wid or wid in before_wm_ids:
                                continue
                            if int(getattr(wm_w, "pid", 0) or 0) == proc_pid:
                                win = self._wm_window_to_info(
                                    wm_w,
                                    provider=str(getattr(wm_w, "provider", None) or prov_name),
                                )
                                if win is not None:
                                    return win
                except Exception:
                    pass
            time.sleep(0.2)
        return None

    def _verify_below_placement(
        self,
        before: dict[str, Any],
        wm_id: str | None,
        *,
        mode: str,
    ) -> dict[str, Any]:
        settle_ms = max(0, min(250, int(self.policy.z_order_settle_ms or 0)))
        if settle_ms:
            time.sleep(settle_ms / 1000.0)
        after = self.meter.snapshot(self.wm, wm_id)
        caps = self._provider_caps()
        stack_known = bool(after.get("stackKnown"))
        before_focus = before.get("focused")
        after_focus = after.get("focused")
        focus_preserved = before_focus == after_focus
        target_index = after.get("targetIndex")
        verified = False
        degraded = not stack_known
        if mode == "foreground":
            verified = bool(wm_id and after_focus == wm_id and (not stack_known or target_index is not None))
        else:
            if stack_known and wm_id and target_index is not None and after_focus is not None:
                stack = [str(x) for x in after.get("stack") or []]
                if str(after_focus) in stack:
                    focus_idx = stack.index(str(after_focus))
                    if target_index > focus_idx and focus_preserved:
                        verified = True
        if not verified and mode == "below" and wm_id and caps.get("lower"):
            try:
                self.wm.lower(str(wm_id))
            except Exception:
                pass
            if settle_ms:
                time.sleep(settle_ms / 1000.0)
            after2 = self.meter.snapshot(self.wm, wm_id)
            stack_known = bool(after2.get("stackKnown"))
            target_index = after2.get("targetIndex")
            after_focus2 = after2.get("focused")
            if stack_known and target_index is not None and after_focus2 is not None:
                stack = [str(x) for x in after2.get("stack") or []]
                if str(after_focus2) in stack:
                    focus_idx = stack.index(str(after_focus2))
                    if target_index > focus_idx and before_focus == after_focus2:
                        verified = True
                        focus_preserved = True
            after = after2
            if not stack_known:
                degraded = True
        provider_name = None
        try:
            st = self.wm.status() if self.wm is not None else {}
            provider_name = st.get("provider")
        except Exception:
            provider_name = None
        target_below = False
        if wm_id:
            win_meta = ((after.get("windows") or {}).get(str(wm_id)) or {})
            target_below = bool(win_meta.get("below"))
        out: dict[str, Any] = {
            "mode": mode,
            "provider": provider_name,
            "stackIndex": target_index,
            "focusPreserved": bool(focus_preserved),
            "verified": bool(verified),
            "degraded": bool(degraded),
        }
        if target_below:
            out["evidence"] = {"belowState": True}
        if mode == "below" and not verified:
            if not stack_known or after_focus is None:
                degraded = True
                out["degraded"] = True
            if target_below and stack_known and after_focus is None:
                out["warning"] = (
                    "native focused-window stack is unavailable while the bridge is disconnected or "
                    "the focused window is native Wayland; target reports _NET_WM_STATE_BELOW but placement "
                    "relative to native windows could not be verified"
                )
            elif degraded:
                out["warning"] = "placement could not be verified (stack unknown or target not below focus); never raised the target"
            else:
                out["warning"] = "target could not be verified below the focused user window"
        return out

    def _tool_launch(self, args: dict[str, Any]) -> dict[str, Any]:
        target = str(args["target"])
        extra = [str(a) for a in (args.get("args") or [])]
        wait_seconds = float(args.get("waitSeconds", 5.0))
        no_a11y_flags = bool(args.get("noA11yFlags", False))
        placement_mode = self.policy.resolve_launch_placement(args)
        use_ws = placement_mode == "hidden"
        explicit_raise = placement_mode == "foreground" or bool(args.get("raise"))

        before_wins = self._list_windows()
        before_ids = {(w.pid, w.title) for w in before_wins}
        before = self.meter.snapshot(self.wm, None)
        if use_ws:
            before_wm_ids = {str(w.wm_id) for w in self._workspace_window_infos() if w.wm_id}
        else:
            before_wm_ids = set(str(x) for x in (before.get("windows") or {}).keys())
        restore_focus_id = before.get("focused")

        base_env = self.workspace.isolated_env() if use_ws else None
        spec = prepare_launch_spec(target, extra, no_a11y_flags=no_a11y_flags, base_env=base_env)
        cmd = spec["cmd"]
        if not cmd:
            raise ValueError(f"Could not resolve launch command for {target!r}")
        if not shutil.which(cmd[0]) and not Path(cmd[0]).exists():
            raise FileNotFoundError(f"Executable not found: {cmd[0]!r}")
        env = dict(spec["env"])
        if placement_mode == "below":
            env = strip_activation_env(env)

        proc = subprocess.Popen(
            cmd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        if use_ws:
            self.workspace.track_pid(proc.pid)
        try:
            track = getattr(self.context, "track_pid", None)
            if callable(track):
                track(proc.pid)
        except Exception:
            pass
        # Reap child exit status in background so launched apps do not become zombies.
        threading.Thread(target=proc.wait, daemon=True).start()

        arm_token = None
        caps = self._provider_caps()
        if placement_mode == "below" and self.wm is not None and caps.get("arm_launch"):
            try:
                arm_token = self.wm.arm_background_launch(
                    proc.pid,
                    ttl_ms=int(max(1000, min(8000, wait_seconds * 1000))),
                    restore_focus_id=restore_focus_id,
                )
            except Exception:
                arm_token = None

        new_win = None
        if wait_seconds > 0:
            new_win = self._detect_new_window(
                proc.pid,
                target,
                before_ids,
                before_wm_ids,
                time.monotonic() + wait_seconds,
                use_ws=use_ws,
            )

        if new_win is not None:
            self._window_cache[str(new_win.id)] = new_win
            self._window_pids[str(new_win.id)] = new_win.pid
            if use_ws:
                self.workspace.track_pid(new_win.pid)
            self._bind_target(new_win, by="launch")
        invalidate_dbus_pid_cache()
        win_dict = new_win.to_dict() if new_win is not None else None

        watch_token = None
        if (
            placement_mode == "below"
            and new_win is not None
            and getattr(new_win, "wm_id", None)
            and self.policy.keep_below_watch
            and caps.get("keep_below")
        ):
            try:
                watch_token = self.wm.watch_below([str(new_win.wm_id)], ttl_ms=3600_000)
                if watch_token:
                    self._watch_tokens.append(watch_token)
                    self._watch_targets[watch_token] = str(new_win.wm_id)
            except Exception:
                watch_token = None

        if placement_mode == "hidden":
            placement_result: dict[str, Any] = {
                "mode": "hidden",
                "provider": "workspace" if use_ws else None,
                "stackIndex": None,
                "focusPreserved": True,
                "verified": bool(new_win is not None or self.workspace.is_running()),
                "degraded": False,
            }
        else:
            wm_id = getattr(new_win, "wm_id", None) if new_win is not None else None
            placement_result = self._verify_below_placement(before, str(wm_id) if wm_id else None, mode=placement_mode)
            if new_win is None:
                placement_result["verified"] = False
                placement_result["degraded"] = True
                placement_result["warning"] = "launched process but no window was detected within waitSeconds"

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
            "backgroundSafe": placement_mode in ("below", "hidden"),
            "placementMode": placement_mode,
            "placement": placement_result,
            "window": win_dict,
        }
        if placement_mode == "below":
            res["method"] = "launch-background"
        elif placement_mode == "foreground":
            res["method"] = "launch-foreground"
            res["explicitRaise"] = True
        if use_ws:
            res["display"] = self.workspace.display
        if explicit_raise and placement_mode != "foreground":
            res["explicitRaise"] = True
        return res

    # ------------------------------------------------------------------ actions / elementary AT-SPI tools
    def _tool_actions(self, args: dict[str, Any]) -> dict[str, Any]:
        mode = str(args.get("action") or "list").lower()
        if mode == "mpris":
            out = mpris_control(
                action=str(args.get("mprisAction") or "status"),
                target=args.get("target"),
            )
            if isinstance(out, dict):
                out.setdefault("method", "mpris")
            return out

        wins = self._list_windows()
        win, fail = self._resolve_target(args, wins, bind_explicit=bool(args.get("window")), by="actions")
        if fail is not None:
            return fail
        self._set_effect_target(win)
        echo = self._window_echo(win)

        if mode == "list":
            listing = list_dbus_app_actions(win.pid)
            return {
                "ok": True,
                "backgroundSafe": True,
                "method": "dbus-list",
                "window": echo,
                **listing,
            }
        if mode == "invoke":
            action_name = args.get("name")
            if not action_name:
                raise ValueError("Provide `name` for actions invoke.")
            out = invoke_dbus_app_action(
                win.pid,
                str(action_name),
                scope=str(args.get("scope") or "auto"),
                window_index=int(args.get("windowIndex", 1)),
                param=args.get("param"),
            )
            if isinstance(out, dict):
                out["window"] = echo
            return out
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
            "window": self._entry_echo(entry),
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
            "window": self._entry_echo(entry),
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

    # ------------------------------------------------------------------ snapshot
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
        wins = self._list_windows()
        explicit = bool(args.get("window"))
        win, fail = self._resolve_target(args, wins, bind_explicit=explicit, by="snapshot")
        if fail is not None:
            return fail
        self._window_cache[str(win.id)] = win
        self._window_pids[str(win.id)] = win.pid
        self._set_effect_target(win)
        use_ws = self._use_workspace(args, window_id=win.id, pid=win.pid)
        snap = self.snapshots.snapshot_window(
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
            workspace=use_ws,
        )
        echo = self._window_echo(win)
        win_out = snap.get("window")
        if isinstance(win_out, dict):
            win_out.update({k: v for k, v in echo.items() if v is not None or k in ("focusedByUser", "occluded")})
        snap["window"] = echo if not isinstance(win_out, dict) else win_out
        snap["windowEcho"] = echo
        if explicit:
            snap["targetBound"] = True
        return snap

    # ------------------------------------------------------------------ geometry helpers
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

    # ------------------------------------------------------------------ input ladder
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
            win = self._cached_window_for_entry(entry)
            self._set_effect_target(win)
            echo = self._entry_echo(entry)

            if entry.kind == "ocr":
                if entry.cx is None or entry.cy is None:
                    raise ValueError(f"OCR ref {ref_id!r} has no coordinates.")
                if not use_ws and not entry.window_active:
                    return self._needs_foreground(
                        "click",
                        echo,
                        "OCR target is occluded/unfocused; pointer click would hit another window",
                        ref=ref_id,
                    )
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
                    "window": echo,
                }

            # Tier 1: AT-SPI2 direct action (zero cursor, background-safe)
            if not force_pointer and button == "left" and count == 1 and entry.accessible is not None:
                ok, action_name = perform_node_action(entry.accessible)
                if ok:
                    return {
                        "ok": True,
                        "method": "atspi-action",
                        "backgroundSafe": True,
                        "action": action_name,
                        "ref": ref_id,
                        "window": echo,
                    }

            # Tier 4: X11/XWayland synthetic XSendEvent directly to the target window
            if not use_ws and win is not None and not force_pointer:
                xres = self._try_xsend_click(entry, win, button=button, count=count)
                if xres is not None:
                    xres["window"] = echo
                    return xres

            target_foreground = use_ws or (
                entry.window_active and not bool(getattr(win, "occluded", False)) if win is not None else entry.window_active
            )
            if not target_foreground:
                if self.policy.allows_explicit_raise(args):
                    refusal = None if use_ws else self._focus_window_explicit(win, echo, action="click") if win is not None else self._needs_foreground("click", echo, "no window metadata for explicit raise", ref=ref_id)
                    if refusal is not None:
                        return refusal
                    if entry.accessible is not None and button == "left" and count == 1:
                        grab_node_focus(entry.accessible, allow_raise=True)
                        target_backend.key_combo("Return")
                        self._mark_if_foreground(use_ws)
                        return {
                            "ok": True,
                            "method": "focus+return",
                            "backgroundSafe": False,
                            "workspace": use_ws,
                            "explicitRaise": True,
                            "ref": ref_id,
                            "window": echo,
                        }
                    if entry.cx is not None and entry.cy is not None:
                        target_backend.pointer_click(entry.cx, entry.cy, button=button, count=count)
                        self._mark_if_foreground(use_ws)
                        return {
                            "ok": True,
                            "method": "pointer",
                            "backgroundSafe": False,
                            "workspace": use_ws,
                            "explicitRaise": True,
                            "ref": ref_id,
                            "x": entry.cx,
                            "y": entry.cy,
                            "window": echo,
                        }
                if win is not None and entry.accessible is not None and not force_pointer:
                    grant, fail = self._try_acquire_lease(win, "click", echo, ref=ref_id)
                    if fail is not None:
                        return fail
                    try:
                        if not self._lease_valid(grant):
                            return self._lease_aborted("click", echo, ref=ref_id)
                        grab_node_focus(entry.accessible, allow_raise=True)
                        target_backend.key_combo("Return")
                        if not self._lease_valid(grant):
                            return self._lease_aborted("click", echo, ref=ref_id)
                        return {
                            "ok": True,
                            "method": "focus-lease",
                            "backgroundSafe": True,
                            "workspace": use_ws,
                            "ref": ref_id,
                            "window": echo,
                        }
                    finally:
                        self._release_lease(grant)
                return self._needs_foreground(
                    "click",
                    echo,
                    "target window is occluded/unfocused; a real pointer click would hit the foreground window or steal focus",
                    ref=ref_id,
                )

            # Tier pointer on visible/active target or workspace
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
                    "window": echo,
                }

            # Fallback focus + Return (gated under background policy)
            refusal = self.policy.gate_raise("click", args, echo)
            if refusal is not None:
                return {**refusal, "window": echo, "ref": ref_id}
            self._guard_if_foreground(use_ws, force=force)
            if entry.accessible is not None and grab_node_focus(entry.accessible, allow_raise=True):
                target_backend.key_combo("Return")
                self._mark_if_foreground(use_ws)
                return {
                    "ok": True,
                    "method": "focus+return",
                    "backgroundSafe": use_ws,
                    "workspace": use_ws,
                    "ref": ref_id,
                    "window": echo,
                }
            return self._needs_foreground(
                "click",
                echo,
                "no direct AT-SPI action and no reliable global coordinates for pointer click",
                ref=ref_id,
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
            win = self._cached_window_for_entry(entry)
            self._set_effect_target(win)
            echo = self._entry_echo(entry)
            if not use_ws and not entry.window_active:
                return self._needs_foreground(
                    "move",
                    echo,
                    "target window is occluded/unfocused; moving the real pointer would interact with the user's window",
                    ref=str(ref_id),
                )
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
        use_ws = self._use_workspace(args, window_id=entry.window_id)
        win = self._cached_window_for_entry(entry)
        self._set_effect_target(win)
        echo = self._entry_echo(entry)

        # Tier 1: direct AT-SPI2 EditableText (zero focus/pointer change)
        if entry.kind == "atspi" and entry.accessible is not None and not paste:
            if set_node_text(entry.accessible, text):
                return {
                    "ok": True,
                    "method": "atspi-editable-text",
                    "backgroundSafe": True,
                    "ref": ref_id,
                    "window": echo,
                }

        target_backend = self._select_backend(use_ws)
        target_foreground = use_ws or (
            entry.window_active and not bool(getattr(win, "occluded", False)) if win is not None else entry.window_active
        )
        if not target_foreground and not self.policy.allows_explicit_raise(args):
            if win is None:
                return self._needs_foreground(
                    "fill",
                    echo,
                    "target window is occluded/unfocused and has no window-manager id for a focus lease",
                    ref=ref_id,
                )
            grant, fail = self._try_acquire_lease(win, "fill", echo, ref=ref_id)
            if fail is not None:
                return fail
            try:
                if not self._lease_valid(grant):
                    return self._lease_aborted("fill", echo, ref=ref_id)
                if entry.accessible is not None:
                    grab_node_focus(entry.accessible, allow_raise=True)
                time.sleep(0.05)
                if clear:
                    target_backend.key_combo("Control+a")
                    time.sleep(0.03)
                if not self._lease_valid(grant):
                    return self._lease_aborted("fill", echo, ref=ref_id)
                mode = self._enter_text(text, paste=paste, backend=target_backend, use_ws=True)
                if not self._lease_valid(grant):
                    return self._lease_aborted("fill", echo, ref=ref_id)
                return {
                    "ok": True,
                    "method": f"focus-lease+{mode}",
                    "backgroundSafe": True,
                    "workspace": use_ws,
                    "ref": ref_id,
                    "window": echo,
                }
            finally:
                self._release_lease(grant)
        if not target_foreground and self.policy.allows_explicit_raise(args) and win is not None:
            refusal = self._focus_window_explicit(win, echo, action="fill")
            if refusal is not None:
                return refusal
            target_foreground = True

        self._guard_if_foreground(use_ws, force=force)
        if entry.kind == "ocr" and entry.cx is not None and entry.cy is not None:
            target_backend.pointer_click(entry.cx, entry.cy, button="left", count=1)
        elif entry.accessible is not None:
            if not grab_node_focus(entry.accessible, allow_raise=True):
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
            "method": f"focus+{mode}" if not target_foreground else f"pointer+{mode}",
            "backgroundSafe": use_ws,
            "workspace": use_ws,
            "ref": ref_id,
            "window": echo,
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
        win = self._cached_window_for_entry(entry) if entry is not None else None
        self._set_effect_target(win)
        echo = self._entry_echo(entry) if entry is not None else None

        if entry is not None and not use_ws and not entry.window_active and not self.policy.allows_explicit_raise(args):
            if win is None:
                return self._needs_foreground(
                    "type",
                    echo,
                    "target window is occluded/unfocused and has no window-manager id for a focus lease",
                    ref=str(ref_id) if ref_id else None,
                )
            grant, fail = self._try_acquire_lease(win, "type", echo or {}, ref=str(ref_id) if ref_id else None)
            if fail is not None:
                return fail
            try:
                if not self._lease_valid(grant):
                    return self._lease_aborted("type", echo or {}, ref=str(ref_id) if ref_id else None)
                if entry.kind == "ocr" and entry.cx is not None and entry.cy is not None:
                    target_backend.pointer_click(entry.cx, entry.cy)
                elif entry.accessible is not None:
                    grab_node_focus(entry.accessible, allow_raise=True)
                time.sleep(0.05)
                mode = self._enter_text(text, paste=paste, backend=target_backend, use_ws=True)
                if not self._lease_valid(grant):
                    return self._lease_aborted("type", echo or {}, ref=str(ref_id) if ref_id else None)
                return {
                    "ok": True,
                    "method": f"focus-lease+{mode}",
                    "backgroundSafe": True,
                    "workspace": use_ws,
                    "length": len(text),
                    "window": echo,
                }
            finally:
                self._release_lease(grant)

        self._guard_if_foreground(use_ws, force=force)
        if entry is not None:
            if not entry.window_active and self.policy.allows_explicit_raise(args) and win is not None:
                refusal = self._focus_window_explicit(win, echo or {}, action="type")
                if refusal is not None:
                    return refusal
            if entry.kind == "ocr" and entry.cx is not None and entry.cy is not None:
                target_backend.pointer_click(entry.cx, entry.cy)
            elif entry.accessible is not None:
                grab_node_focus(entry.accessible, allow_raise=True)
            time.sleep(0.05)
        mode = self._enter_text(text, paste=paste, backend=target_backend, use_ws=use_ws)
        out = {
            "ok": True,
            "method": mode,
            "backgroundSafe": use_ws,
            "workspace": use_ws,
            "length": len(text),
        }
        if echo is not None:
            out["window"] = echo
        return out

    def _tool_press(self, args: dict[str, Any]) -> dict[str, Any]:
        combo = str(args["combo"])
        ref_id = args.get("ref")
        entry = self.snapshots.lookup_ref(str(ref_id), args.get("window")) if ref_id else None
        use_ws = self._use_workspace(args, window_id=entry.window_id if entry else None)
        target_backend = self._select_backend(use_ws)
        win = self._cached_window_for_entry(entry) if entry is not None else None
        self._set_effect_target(win)
        echo = self._entry_echo(entry) if entry is not None else None

        if entry is not None and not use_ws and not entry.window_active and not self.policy.allows_explicit_raise(args):
            if win is None:
                return self._needs_foreground(
                    "press",
                    echo,
                    "target window is occluded/unfocused and has no window-manager id for a focus lease",
                    ref=str(ref_id) if ref_id else None,
                )
            grant, fail = self._try_acquire_lease(win, "press", echo or {}, ref=str(ref_id) if ref_id else None)
            if fail is not None:
                return fail
            try:
                if not self._lease_valid(grant):
                    return self._lease_aborted("press", echo or {}, ref=str(ref_id) if ref_id else None)
                target_backend.key_combo(combo)
                if not self._lease_valid(grant):
                    return self._lease_aborted("press", echo or {}, ref=str(ref_id) if ref_id else None)
                return {
                    "ok": True,
                    "method": "focus-lease+key",
                    "combo": combo,
                    "backgroundSafe": True,
                    "workspace": use_ws,
                    "window": echo,
                }
            finally:
                self._release_lease(grant)

        self._guard_if_foreground(use_ws, force=bool(args.get("force", False)))
        if entry is not None:
            if not entry.window_active and self.policy.allows_explicit_raise(args) and win is not None:
                refusal = self._focus_window_explicit(win, echo or {}, action="press")
                if refusal is not None:
                    return refusal
            if entry.accessible is not None:
                grab_node_focus(entry.accessible, allow_raise=True)
                time.sleep(0.04)
        target_backend.key_combo(combo)
        self._mark_if_foreground(use_ws)
        out = {
            "ok": True,
            "method": "key-combo",
            "combo": combo,
            "backgroundSafe": use_ws,
            "workspace": use_ws,
        }
        if echo is not None:
            out["window"] = echo
        return out

    def _tool_hover(self, args: dict[str, Any]) -> dict[str, Any]:
        force = bool(args.get("force", False))
        ref_id = args.get("ref")
        if ref_id:
            entry = self.snapshots.lookup_ref(str(ref_id), args.get("window"))
            if entry is None:
                raise ValueError(f"Unknown ref: {ref_id!r}. Run snapshot first.")
            use_ws = self._use_workspace(args, window_id=entry.window_id)
            target_backend = self._select_backend(use_ws)
            win = self._cached_window_for_entry(entry)
            self._set_effect_target(win)
            echo = self._entry_echo(entry)
            if not use_ws and not entry.window_active:
                return self._needs_foreground(
                    "hover",
                    echo,
                    "target window is occluded/unfocused; moving the real pointer would interact with the user's window",
                    ref=str(ref_id),
                )
            if not self._entry_has_valid_global_coords(entry, backend=target_backend):
                raise ValueError(
                    f"Ref {ref_id!r} has no reliable global screen coordinates on this session. "
                    "Use OCR refs from a visible target or explicit x/y coordinates."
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
                "window": echo,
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
                    "Use OCR refs from a visible target or explicit x/y coordinates."
                )
            return float(entry.cx), float(entry.cy)
        if x is None or y is None:
            raise ValueError("Provide ref or both x and y coordinates.")
        return float(x), float(y)

    def _tool_drag(self, args: dict[str, Any]) -> dict[str, Any]:
        win_query = args.get("window")
        use_ws = self._use_workspace(args)
        target_backend = self._select_backend(use_ws)
        for ref_key in ("fromRef", "toRef"):
            rid = args.get(ref_key)
            if rid and not use_ws:
                entry = self.snapshots.lookup_ref(str(rid), win_query)
                if entry is not None and not entry.window_active:
                    return self._needs_foreground(
                        "drag",
                        self._entry_echo(entry),
                        "drag target is occluded/unfocused; real pointer drag would interact with the user's window",
                        ref=str(rid),
                    )
        x1, y1 = self._resolve_point(args.get("fromRef"), args.get("x1"), args.get("y1"), win_query, backend=target_backend)
        x2, y2 = self._resolve_point(args.get("toRef"), args.get("x2"), args.get("y2"), win_query, backend=target_backend)
        button = str(args.get("button") or "left")
        self._guard_if_foreground(use_ws, force=bool(args.get("force", False)))
        target_backend.pointer_drag(x1, y1, x2, y2, button=button)
        self._mark_if_foreground(use_ws)
        return {
            "ok": True,
            "method": "pointer-drag",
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
                return {
                    "ok": True,
                    "method": "atspi-scroll-to",
                    "backgroundSafe": True,
                    "ref": ref_id,
                    "window": self._entry_echo(entry),
                }

        use_ws = self._use_workspace(args, window_id=entry.window_id if entry else None)
        target_backend = self._select_backend(use_ws)
        win = self._cached_window_for_entry(entry) if entry is not None else None
        self._set_effect_target(win)
        if entry is not None and not use_ws and not entry.window_active:
            return self._needs_foreground(
                "scroll",
                self._entry_echo(entry),
                "target window is occluded/unfocused; pointer scroll would hit the foreground window",
                ref=str(ref_id) if ref_id else None,
            )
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
        return {
            "ok": True,
            "method": "pointer-scroll",
            "dx": dx,
            "dy": dy,
            "backgroundSafe": use_ws,
            "workspace": use_ws,
        }

    # ------------------------------------------------------------------ context / system
    def _tool_context(self, args: dict[str, Any]) -> dict[str, Any]:
        include_raw = args.get("include")
        include = [str(x) for x in include_raw] if isinstance(include_raw, list) else None
        since = args.get("since")
        since_int = int(since) if since is not None else None
        max_events = int(args.get("maxEvents", 50) or 50)
        explicit = args.get("window")
        target_for_query: dict[str, Any] | None = None
        if explicit is not None and str(explicit).strip():
            wins = self._list_windows()
            win = resolve_window(str(explicit), wins)
            if win is None:
                q = str(explicit).strip()
                bound = self.memory.get_target()
                if isinstance(bound, dict) and str(bound.get("id")) == q:
                    return self._gone_result(bound)
                return {
                    "ok": False,
                    "error": f"Window not found: {explicit!r}",
                    "needsTarget": True,
                    "candidates": self._candidates(wins),
                }
            target_for_query = {**win.to_dict(), **self._window_echo(win)}
        else:
            bound = self.memory.get_target()
            if bound:
                target_for_query = dict(bound)
                try:
                    setter = getattr(self.context, "set_target", None)
                    if callable(setter):
                        setter(bound)
                except Exception:
                    pass
        try:
            return self.context.context_snapshot(
                since=since_int,
                include=include,
                max_events=max_events,
                target=target_for_query,
            )
        except Exception as exc:
            return {"ok": False, "error": f"context unavailable: {exc}", "cursor": 0}

    def _tool_system(self, args: dict[str, Any]) -> dict[str, Any]:
        try:
            return self.system.run(args)
        except ValueError as exc:
            return {"ok": False, "action": args.get("action"), "error": str(exc)}

    # ------------------------------------------------------------------ wait_for
    def _tool_wait_for(self, args: dict[str, Any]) -> dict[str, Any]:
        timeout = float(args.get("timeout", 10.0))
        want_text = str(args["text"]).lower() if args.get("text") else None
        gone_text = str(args["textGone"]).lower() if args.get("textGone") else None
        want_win = str(args["window"]).lower() if args.get("window") else None
        want_app = str(args["app"]).lower() if args.get("app") else None
        want_ref = str(args["ref"]) if args.get("ref") else None
        use_ocr = bool(args.get("ocr", False))
        event_filter = str(args.get("event") or "").strip().lower() or None
        world = getattr(self.context, "world", None)
        since_raw = args.get("since")
        cursor = int(since_raw) if since_raw is not None else (int(world.seq) if world is not None else 0)
        event_seen = False

        def _events_since(c: int) -> list[dict[str, Any]]:
            if world is None:
                return []
            try:
                return list(world.events_since(c, limit=200))
            except Exception:
                return []

        deadline = time.monotonic() + timeout
        lease = self.backend.session_lease() if use_ocr else None
        if lease is not None:
            lease.__enter__()
        try:
            while True:
                wins = self._list_windows()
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
                target = None
                if want_text or gone_text or (want_ref and not ref_ok):
                    target, fail = self._resolve_target(args, wins, bind_explicit=False)
                    if fail is not None or target is None:
                        if fail is not None and (fail.get("needsTarget") or fail.get("gone")):
                            return fail
                        text_ok = False
                    else:
                        snap = self.snapshots.snapshot_window(
                            target,
                            ocr="always" if use_ocr else "auto",
                            ocr_runner=self._run_ocr_capture,
                            stateless=True,
                            workspace=self._use_workspace(args, window_id=target.id, pid=target.pid),
                        )
                        hay = snap["text"].lower()
                        if want_text:
                            text_ok = want_text in hay
                        if gone_text:
                            gone_ok = gone_text not in hay
                        if want_ref and not ref_ok:
                            ref_ok = want_ref in snap.get("refs", [])

                if event_filter:
                    evs = _events_since(cursor)
                    if evs:
                        cursor = max(cursor, max(int(e.get("seq", 0)) for e in evs))
                    for ev in evs:
                        etype = str(ev.get("type", "")).lower()
                        if etype.startswith(event_filter) or event_filter in etype:
                            event_seen = True
                            break
                event_ok = True if not event_filter else event_seen

                if win_ok and app_ok and ref_ok and text_ok and gone_ok and event_ok:
                    return {
                        "ok": True,
                        "matched": True,
                        "cursor": int(world.seq) if world is not None else cursor,
                        "window": self._window_echo(target) if target is not None else None,
                    }

                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                wait_window = min(0.25, remaining)
                if world is not None:
                    if world.seq == cursor:
                        world.wait_for_change(cursor, wait_window)
                    elif not event_filter:
                        cursor = int(world.seq)
                else:
                    time.sleep(min(0.12, remaining))
        finally:
            if lease is not None:
                lease.__exit__(None, None, None)

        return {
            "ok": False,
            "matched": False,
            "error": f"Timed out after {timeout}s",
            "cursor": int(world.seq) if world is not None else cursor,
        }

    # ------------------------------------------------------------------ clipboard / handoff / memory / browser / voice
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
        if action == "target":
            tgt = self.memory.get_target()
            if not tgt:
                return {"ok": True, "target": None, "window": None}
            live = resolve_window(str(tgt.get("id")), self._list_windows())
            if live is None:
                return self._gone_result(tgt)
            echo = self._window_echo(live)
            return {"ok": True, "action": "target", "target": echo, "window": echo, "boundBy": tgt.get("boundBy")}
        if action == "set_target":
            query = args.get("window")
            if not query or not str(query).strip():
                return {"ok": False, "error": "Provide `window` for memory set_target.", "needsTarget": True}
            wins = self._list_windows()
            win = resolve_window(str(query), wins)
            if win is None:
                q = str(query).strip()
                tgt = self.memory.get_target()
                if isinstance(tgt, dict) and str(tgt.get("id")) == q:
                    return self._gone_result(tgt)
                return {
                    "ok": False,
                    "error": f"Window not found: {query!r}",
                    "needsTarget": True,
                    "candidates": self._candidates(wins),
                }
            bound = self._bind_target(win, by="memory")
            echo = self._window_echo(win)
            return {"ok": True, "action": "set_target", "target": echo, "window": echo, "boundBy": bound.get("boundBy")}
        if action == "clear_target":
            self._clear_target()
            return {"ok": True, "action": "clear_target", "target": None}
        if action == "set_task":
            window_arg = args.get("window")
            if window_arg:
                wins = self._list_windows()
                win = resolve_window(str(window_arg), wins)
                if win is not None:
                    self._bind_target(win, by="set_task")
                    window_arg = win.to_dict()
            res = self.memory.set_task(
                args.get("task"),
                window=window_arg,
                note=args.get("note"),
            )
            if args.get("window"):
                try:
                    bound = self.memory.get_target()
                    setter = getattr(self.context, "set_target", None)
                    if bound and callable(setter):
                        setter(bound)
                except Exception:
                    pass
            return res
        if action == "clear":
            self._clear_target()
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
        if action == "dom":
            return self.browser.dom(
                tab_id=tab_id,
                selector=args.get("selector"),
                xpath=args.get("xpath"),
                pierce=bool(args.get("pierce", True)),
                attrs=args.get("attrs"),
                styles=args.get("styles"),
                max_nodes=int(args.get("maxNodes", 100)),
                visible_only=bool(args.get("visibleOnly", True)),
            )
        if action == "ax":
            return self.browser.ax(
                tab_id=tab_id,
                max_nodes=int(args.get("maxNodes", 200)),
                interactive_only=bool(args.get("interactiveOnly", False)),
                find=args.get("find"),
            )
        if action == "events":
            return self.browser.events(
                since=args.get("since"),
                clear=bool(args.get("clear", False)),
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
