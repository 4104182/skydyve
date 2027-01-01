"""Core Skydyve tools, schemas, launch preparation, and progressive fallback execution engine."""

from __future__ import annotations

import configparser
import json
import os
import shlex
import shutil
import subprocess
import threading
import time
import uuid
from contextlib import nullcontext
from pathlib import Path
from typing import Any

from skydyve.a11y import ocr as ocr_mod
from skydyve.a11y.snapshot import RefEntry, SnapshotManager
from skydyve.a11y.tree import (
    WindowInfo,
    delete_node_text,
    focus_window,
    get_dbus_a11y_status,
    grab_node_focus,
    insert_node_text,
    invalidate_dbus_pid_cache,
    invoke_dbus_app_action,
    is_atspi_available,
    is_chromium_or_electron,
    list_apps,
    list_dbus_app_actions,
    list_windows,
    list_windows_and_app_count,
    mpris_control,
    node_action_names,
    node_is_editable,
    node_supports_actions,
    node_text_selection,
    node_text_value,
    perform_node_action,
    perform_node_action_verified,
    probe_atspi_capabilities,
    resolve_window,
    scroll_node_into_view,
    scroll_node_into_view_verified,
    select_node,
    node_set_text_selection,
    set_node_text,
    set_node_text_verified,
    set_node_value,
    window_action,
)
from skydyve.backends.base import BackendError, DesktopBackend
from skydyve.backends.uinput import can_type_ascii
from skydyve.backends.x11 import (
    xsend_button_click,
    xsend_drag,
    xsend_key_combo,
    xsend_motion,
    xsend_scroll,
    xsend_type_text,
)
from skydyve.browser_cdp import BrowserManager
from skydyve.config import (
    DEFAULT_A11Y_ENV,
    SCREENSHOTS_DIR,
    detect_session_type,
    ensure_dirs,
    load_settings,
    save_settings,
)
from skydyve.context.effects import EffectRecorder
from skydyve.context.engine import ContextEngine
from skydyve.focus_lease import FocusLeaseManager, LeaseDenied
from skydyve.installer import check_mcp_setup
from skydyve.memory import SessionMemory
from skydyve.overlay import (
    GREETING_LINES,
    GREETING_TITLE,
    OVERLAY_ACTIONS,
)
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
            "pairing status, active window (with /proc info), per-window background input "
            "capabilities (atspiActions, editableText, cdp, xsend), idle-resume policy, and nextStep."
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
            "Click a snapshot ref or screen coordinates. Bound unfocused targets try focus-free "
            "routes first (AT-SPI2 action -> per-tab CDP -> XSendEvent) and never raise/focus "
            "implicitly; they return needsForeground or resume foreground only after the user is "
            "idle for 10s when resumeWhenIdle:true is passed."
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
                "resumeWhenIdle": {"type": "boolean", "default": False, "description": "If focus-free input is impossible, wait for the user to be idle for 10s, then resume foreground input; abort/yield if the user returns."},
                "requireBackground": {"type": "boolean", "default": False, "description": "Never fall through to explicit raise, idle resume, or foreground input; fail with needsForeground instead."},
                "windowRelative": {"type": "boolean", "default": False, "description": "Treat x/y as window-relative coordinates."},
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
            "Set text inside an input ref. Background routes try AT-SPI2 EditableText -> CDP -> "
            "XSendEvent; unfocused targets never get an implicit focus lease. Explicit foreground "
            "requires raise:true or resumeWhenIdle:true after 10s user idle."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "ref": {"type": "string"},
                "text": {"type": "string"},
                "window": {"type": "string"},
                "paste": {"type": "boolean", "default": False},
                "clear": {"type": "boolean", "default": True},
                "sequential": {"type": "boolean", "default": True, "description": "Type characters sequentially instead of bulk setting (default true)."},
                "delayMs": {"type": "number", "description": "Inter-character delay in ms for sequential typing (default from settings: 20)."},
                "workspace": {"type": "boolean", "default": False},
                "force": {"type": "boolean", "default": False, "description": "Proceed even if user input was recently detected (only when explicitly permitted)."},
                "resumeWhenIdle": {"type": "boolean", "default": False, "description": "If focus-free input is impossible, wait for the user to be idle for 10s, then resume foreground input; abort/yield if the user returns."},
                "requireBackground": {"type": "boolean", "default": False, "description": "Never fall through to explicit raise, idle resume, or foreground input; fail with needsForeground instead."},
                "raise": {"type": "boolean", "default": False, "description": "Explicitly allow raising/focusing the target (requires user permission under background policy)."},
            },
            "required": ["ref", "text"],
            "additionalProperties": False,
        },
    },
    {
        "name": "type",
        "description": (
            "Type literal text sequentially into an optional ref/window. Background routes try AT-SPI2 "
            "EditableText -> CDP -> XSendEvent; unfocused targets never get an implicit focus lease. "
            "Only pastes when paste:true is explicitly set."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string"},
                "ref": {"type": "string"},
                "window": {"type": "string"},
                "paste": {"type": "boolean", "default": False},
                "sequential": {"type": "boolean", "default": True, "description": "Type characters sequentially (default true)."},
                "delayMs": {"type": "number", "description": "Inter-character delay in ms for sequential typing (default from settings: 20)."},
                "workspace": {"type": "boolean", "default": False},
                "force": {"type": "boolean", "default": False, "description": "Proceed even if user input was recently detected (only when explicitly permitted)."},
                "resumeWhenIdle": {"type": "boolean", "default": False, "description": "If focus-free input is impossible, wait for the user to be idle for 10s, then resume foreground input; abort/yield if the user returns."},
                "requireBackground": {"type": "boolean", "default": False, "description": "Never fall through to explicit raise, idle resume, or foreground input; fail with needsForeground instead."},
                "raise": {"type": "boolean", "default": False, "description": "Explicitly allow raising/focusing the target (requires user permission under background policy)."},
            },
            "required": ["text"],
            "additionalProperties": False,
        },
    },
    {
        "name": "press",
        "description": (
            "Press a key or shortcut combo such as 'Return', 'Escape', 'Control+C', 'Alt+Tab', or 'Super'. "
            "Bound unfocused targets try CDP/XSendEvent focus-free routes before needsForeground."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "combo": {"type": "string"},
                "ref": {"type": "string"},
                "window": {"type": "string"},
                "workspace": {"type": "boolean", "default": False},
                "force": {"type": "boolean", "default": False, "description": "Proceed even if user input was recently detected (only when explicitly permitted)."},
                "resumeWhenIdle": {"type": "boolean", "default": False, "description": "If focus-free input is impossible, wait for the user to be idle for 10s, then resume foreground input; abort/yield if the user returns."},
                "requireBackground": {"type": "boolean", "default": False, "description": "Never fall through to explicit raise, idle resume, or foreground input; fail with needsForeground instead."},
                "raise": {"type": "boolean", "default": False, "description": "Explicitly allow raising/focusing the target (requires user permission under background policy)."},
            },
            "required": ["combo"],
            "additionalProperties": False,
        },
    },
    {
        "name": "hover",
        "description": (
            "Move the pointer to a ref or screen coordinates. Bound targets try CDP/XSendEvent "
            "hover without moving the real pointer; occluded targets never get real-pointer moves."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "ref": {"type": "string"},
                "x": {"type": "number"},
                "y": {"type": "number"},
                "window": {"type": "string"},
                "workspace": {"type": "boolean", "default": False},
                "force": {"type": "boolean", "default": False, "description": "Proceed even if user input was recently detected (only when explicitly permitted)."},
                "resumeWhenIdle": {"type": "boolean", "default": False, "description": "If focus-free input is impossible, wait for the user to be idle for 10s, then resume foreground input; abort/yield if the user returns."},
                "requireBackground": {"type": "boolean", "default": False, "description": "Never fall through to explicit raise, idle resume, or foreground input; fail with needsForeground instead."},
                "windowRelative": {"type": "boolean", "default": False, "description": "Treat x/y as window-relative coordinates."},
                "raise": {"type": "boolean", "default": False, "description": "Explicitly allow raising/focusing the target (requires user permission under background policy)."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "drag",
        "description": (
            "Drag from (x1, y1)/fromRef to (x2, y2)/toRef. Bound targets try CDP/XSendEvent "
            "first; occluded targets never get real-pointer drags."
        ),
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
                "resumeWhenIdle": {"type": "boolean", "default": False, "description": "If focus-free input is impossible, wait for the user to be idle for 10s, then resume foreground input; abort/yield if the user returns."},
                "requireBackground": {"type": "boolean", "default": False, "description": "Never fall through to explicit raise, idle resume, or foreground input; fail with needsForeground instead."},
                "windowRelative": {"type": "boolean", "default": False, "description": "Treat x1/y1/x2/y2 as window-relative coordinates."},
                "raise": {"type": "boolean", "default": False, "description": "Explicitly allow raising/focusing the target (requires user permission under background policy)."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "scroll",
        "description": (
            "Scroll horizontally (dx) or vertically (dy) at optional ref or screen coordinates. "
            "Background routes try AT-SPI2 scroll_to -> CDP -> XSendEvent wheel without stealing focus."
        ),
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
                "resumeWhenIdle": {"type": "boolean", "default": False, "description": "If focus-free input is impossible, wait for the user to be idle for 10s, then resume foreground input; abort/yield if the user returns."},
                "requireBackground": {"type": "boolean", "default": False, "description": "Never fall through to explicit raise, idle resume, or foreground input; fail with needsForeground instead."},
                "windowRelative": {"type": "boolean", "default": False, "description": "Treat x/y as window-relative coordinates."},
                "raise": {"type": "boolean", "default": False, "description": "Explicitly allow raising/focusing the target (requires user permission under background policy)."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "window_input",
        "description": (
            "Focus-free target-directed input on a bound/explicit window and optional snapshot ref. "
            "Actions: click, fill, type, press, scroll, drag, hover, invoke. Tries AT-SPI2 semantic "
            "operations -> per-tab CDP -> XSendEvent without raising/focusing the target, moving the "
            "real pointer, or touching the clipboard. Returns {ok, method, backgroundSafe, "
            "focusPreserved, targetFocusedByUser, verified, window}; impossible targets return "
            "{ok:false, needsForeground:true, reason, capabilities:{atspiActions, editableText, cdp, xsend}} "
            "with idleResume guidance (retry with resumeWhenIdle:true to wait for 10s user idle). "
            "Coordinates x/y/x1/y1/x2/y2 are window-relative unless windowRelative:false."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["click", "fill", "type", "press", "scroll", "drag", "hover", "invoke"],
                },
                "window": {"type": "string", "description": "Optional explicit target window (id/app/title)."},
                "ref": {"type": "string", "description": "Optional snapshot ref or browser DOM ref."},
                "selector": {"type": "string", "description": "Optional CSS selector for CDP browser targets."},
                "text": {"type": "string"},
                "combo": {"type": "string"},
                "x": {"type": "number"},
                "y": {"type": "number"},
                "x1": {"type": "number"},
                "y1": {"type": "number"},
                "x2": {"type": "number"},
                "y2": {"type": "number"},
                "fromRef": {"type": "string"},
                "toRef": {"type": "string"},
                "dx": {"type": "number", "default": 0},
                "dy": {"type": "number", "default": 0},
                "button": {"type": "string", "enum": ["left", "right", "middle"], "default": "left"},
                "double": {"type": "boolean", "default": False},
                "clear": {"type": "boolean", "default": True},
                "paste": {"type": "boolean", "default": False},
                "sequential": {"type": "boolean", "default": True, "description": "Type characters sequentially (default true)."},
                "delayMs": {"type": "number", "description": "Inter-character delay in ms for sequential typing (default from settings: 20)."},
                "pointer": {"type": "boolean", "default": False},
                "windowRelative": {"type": "boolean", "default": True},
                "requireBackground": {"type": "boolean", "default": False, "description": "Fail with needsForeground instead of using explicit raise or idle resume."},
                "resumeWhenIdle": {"type": "boolean", "default": False, "description": "If focus-free input is impossible, wait for 10s user idle then resume foreground input; abort if the user returns."},
                "raise": {"type": "boolean", "default": False, "description": "Explicitly allow raising/focusing the target (requires user permission)."},
                "workspace": {"type": "boolean", "default": False},
                "force": {"type": "boolean", "default": False},
            },
            "required": ["action"],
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
            "history, isolated per agent/session/run via MCP _meta or SKYDYVE_AGENT/SESSION/RUN. "
            "Supports current task, launched windows, origin window, refocus, complete_task, and contexts."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "summary",
                        "list",
                        "set_task",
                        "clear",
                        "target",
                        "set_target",
                        "clear_target",
                        "contexts",
                        "set_origin",
                        "clear_origin",
                        "refocus",
                        "complete_task",
                    ],
                    "default": "summary",
                },
                "limit": {"type": "integer", "default": 15},
                "tool": {"type": "string", "description": "Optional tool name filter for action='list'."},
                "window": {"type": "string", "description": "Optional window filter, target, or origin window reference."},
                "task": {"type": "string", "description": "Task description for action='set_task'."},
                "note": {"type": "string", "description": "Short progress note to append for action='set_task' or complete_task."},
                "refocus": {
                    "type": "boolean",
                    "default": True,
                    "description": "For complete_task: attempt to refocus the origin window (false to skip). Only focuses under raise:true or resumeWhenIdle:true policy.",
                },
                "raise": {"type": "boolean", "default": False, "description": "Explicitly allow raising/focusing the origin window (requires user permission)."},
                "resumeWhenIdle": {"type": "boolean", "default": False, "description": "After 10s of user idle, focus the origin window; abort/yield if the user returns."},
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
                "sequential": {"type": "boolean", "default": True, "description": "Type characters sequentially for fill (default true)."},
                "delayMs": {"type": "number", "description": "Inter-character delay in ms for sequential fill (default from settings: 20)."},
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
            "Default-on model-powered hands-free Live Voice Mode (mode='agent'). Persistent ACP "
            "live sessions (agy acp / opencode acp) stream the connected agent's reply sentences "
            "into local Piper TTS and the top-right HUD; local faster-whisper STT gates the "
            "'skydyve' wake word and provides universal agent text, while raw audio is attached "
            "when the agent advertises audio support. Starts listening at daemon/login startup, "
            "supports mute/unmute, push_to_talk, wake-word follow-up turns, and barge-in via "
            "session/cancel, and persists mute. Capture uses 16 kHz mono audio, RMS VAD, and "
            "acoustic telemetry; the consuming model can also resolve via 'resolve' and tune VAD "
            "via 'calibrate'/'configure'. Hybrid/local modes opt into local STT. "
            "Always backgroundSafe=true."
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
                        "mute",
                        "unmute",
                        "push_to_talk",
                        "poll",
                        "wait",
                        "get_audio",
                        "dictate",
                        "speak",
                        "stop_speaking",
                        "command",
                        "calibrate",
                        "configure",
                        "connect",
                        "resolve",
                    ],
                    "default": "status",
                },
                "text": {"type": "string", "description": "Spoken phrase for 'command', dictation text for 'dictate', or talk-back text for 'speak'."},
                "mode": {"type": "string", "enum": ["agent", "hybrid", "local"]},
                "duration": {"type": "number", "default": 2.0},
                "apply": {"type": "boolean", "default": True},
                "persist": {"type": "boolean", "default": False},
                "sttCommand": {"type": ["string", "null"]},
                "sttUrl": {"type": ["string", "null"]},
                "talkBack": {"type": "boolean", "description": "Enable/disable automatic spoken talk-back on voice resolve."},
                "ttsCommand": {"type": ["string", "null"], "description": "Custom TTS command template ({text} or stdin)."},
                "ttsVoice": {"type": ["string", "null"], "description": "Neural TTS voice name (e.g. en-US-AndrewNeural)."},
                "ttsRate": {"type": ["string", "null"], "description": "TTS speaking rate (e.g. +0%, +10%)."},
                "aiProvider": {"type": "string", "enum": ["auto", "gemini", "openai", "elevenlabs", "custom"], "description": "Primary AI voice provider for native voice output."},
                "aiVoice": {"type": ["string", "null"], "description": "AI voice name/id for the active AI voice provider."},
                "apiKey": {"type": "string", "description": "API key saved securely to 0600 voice-secrets.json for action='connect' (never echoed)."},
                "voiceApiUrl": {"type": "string", "description": "Custom HTTP voice bridge URL for action='connect'."},
                "agentBridge": {"type": "string", "enum": ["auto", "custom", "gemini-api", "openai-api", "agy", "gemini", "claude", "codex", "opencode", "off"], "description": "Autonomous agent voice input bridge."},
                "agentCommand": {"type": ["string", "null"], "description": "Custom voice agent command template ({audio} placeholder)."},
                "agentLive": {"type": "boolean", "description": "Enable persistent ACP Live Voice Mode sessions (streaming replies, follow-ups, barge-in)."},
                "acpPermissionPolicy": {"type": "string", "enum": ["deny", "allow"], "description": "Permission policy for ACP session/request_permission prompts (default deny)."},
                "sttModel": {"type": ["string", "null"], "description": "Local faster-whisper model size (default base.en)."},
                "piperModel": {"type": ["string", "null"], "description": "Path to a local Piper .onnx voice model."},
                "followUpSeconds": {"type": "number", "description": "Seconds after a reply during which follow-up speech needs no wake word."},
                "allowOfflineFallback": {"type": "boolean", "description": "Allow local offline fallback (Piper/espeak) when no AI/neural voice is configured."},
                "audioPath": {"type": "string", "description": "Optional model-generated audio file path for action='speak'."},
                "audioBase64": {"type": "string", "description": "Optional base64-encoded model audio for action='speak'."},
                "voice": {"type": "string", "description": "Override TTS voice for action='speak'."},
                "rate": {"type": "string", "description": "Override TTS rate for action='speak'."},
                "wait": {"type": "boolean", "default": False, "description": "Wait for playback to finish in action='speak'."},
                "speak": {"type": "boolean", "description": "Speak reply aloud during action='resolve'."},
                "final": {"type": "boolean", "default": True, "description": "Whether action='dictate' text is final or live interim."},
                "includeAudio": {"type": "string", "enum": ["auto", "always", "never"]},
                "reminderEnabled": {"type": "boolean"},
                "autoStart": {"type": "boolean", "description": "Persist default-on Voice Mode startup for action='configure'."},
                "id": {"type": "string", "description": "Utterance id for action='resolve', 'get_audio', or 'dictate'."},
                "transcript": {"type": "string", "description": "Agent transcript for action='resolve'."},
                "intent": {"type": "string", "description": "Agent-inferred intent for action='resolve'."},
                "reply": {"type": "string", "description": "Model reply displayed in the HUD dialogue bay and spoken aloud for action='resolve'."},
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
            "window_input",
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
        self._overlay_notifier: Any = None
        self._greeting_seq: str = uuid.uuid4().hex
        self._greeting_dismissed: bool = False
        self._clients_lock = threading.RLock()
        self._connected_clients: dict[str, dict[str, Any]] = {}
        self.voice = (
            voice
            if voice is not None
            else VoiceManager(
                dispatcher=self.dispatch,
                memory=self.memory,
                state_callback=self._notify_overlay,
                client_info_provider=self._client_info_summary,
            )
        )
        set_cb = getattr(self.voice, "set_state_callback", None)
        if callable(set_cb):
            try:
                set_cb(self._notify_overlay)
            except Exception:
                pass
        set_cip = getattr(self.voice, "set_client_info_provider", None)
        if callable(set_cip):
            try:
                set_cip(self._client_info_summary)
            except Exception:
                pass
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
        self._atspi_cap_cache: dict[str, tuple[float, dict[str, bool]]] = {}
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

    def register_client(self, info: dict[str, Any] | None) -> dict[str, Any]:
        """Track a live connected MCP model client so Voice Mode & HUD show real linkage."""
        data = info if isinstance(info, dict) else {}
        client_id = str(data.get("clientId") or f"mcp-{uuid.uuid4().hex[:8]}").strip()
        name = str(data.get("name") or "mcp-client").strip()
        entry = {
            "clientId": client_id,
            "name": name,
            "version": str(data.get("version") or ""),
            "protocolVersion": str(data.get("protocolVersion") or "2024-11-05"),
            "supportsSampling": bool(data.get("supportsSampling", False)),
            "supportsAudio": bool(data.get("supportsAudio", str(data.get("protocolVersion") or "") >= "2025-03-26")),
            "connectedAt": time.time(),
            "lastSeenAt": time.time(),
        }
        with self._clients_lock:
            self._connected_clients[client_id] = entry
        self._notify_overlay()
        return {**entry, **self._client_info_summary()}

    def unregister_client(self, client_id: str) -> dict[str, Any]:
        """Remove a disconnected MCP model client."""
        cid = str(client_id or "").strip()
        removed = False
        with self._clients_lock:
            removed = self._connected_clients.pop(cid, None) is not None
        self._notify_overlay()
        return {"ok": True, "removed": removed, "clientId": cid, **self._client_info_summary()}

    def _client_info_summary(self) -> dict[str, Any]:
        lock = getattr(self, "_clients_lock", None)
        mapping = getattr(self, "_connected_clients", None)
        if lock is None or not isinstance(mapping, dict):
            return {
                "modelConnected": False,
                "connectedModels": [],
                "primaryModel": None,
                "supportsSampling": False,
                "supportsAudio": False,
                "primarySupportsAudio": False,
                "preferredDeliveryFormat": "text",
                "clients": [],
            }
        with lock:
            clients = list(mapping.values())
        clients.sort(key=lambda c: float(c.get("lastSeenAt") or 0.0), reverse=True)
        names = [str(c.get("name") or "mcp-client") for c in clients]
        primary_audio = bool(clients[0].get("supportsAudio")) if clients else False
        sanitized = [
            {
                "clientId": str(c.get("clientId") or ""),
                "name": str(c.get("name") or "mcp-client"),
                "protocolVersion": str(c.get("protocolVersion") or "2024-11-05"),
                "supportsSampling": bool(c.get("supportsSampling", False)),
                "supportsAudio": bool(c.get("supportsAudio", False)),
            }
            for c in clients
        ]
        return {
            "modelConnected": bool(clients),
            "connectedModels": names,
            "primaryModel": names[0] if names else None,
            "supportsSampling": any(bool(c.get("supportsSampling")) for c in clients),
            "supportsAudio": any(bool(c.get("supportsAudio")) for c in clients),
            "primarySupportsAudio": primary_audio,
            "preferredDeliveryFormat": "audio" if primary_audio else "text",
            "clients": sanitized,
        }

    # ------------------------------------------------------------------ overlay HUD
    def set_overlay_notifier(self, callback: Any) -> None:
        """Register a callback invoked when HUD-visible state changes."""
        self._overlay_notifier = callback if callable(callback) else None

    def _notify_overlay(self) -> None:
        cb = getattr(self, "_overlay_notifier", None)
        if cb is None:
            return
        try:
            cb()
        except Exception:
            pass

    def start_voice_if_enabled(self) -> dict[str, Any]:
        """Start default-on Voice Mode when configured (daemon startup path)."""
        auto = bool(self.settings.get("voiceAutoStart", True))
        if not auto:
            try:
                if getattr(self.voice, "_auto_start", True):
                    self.voice.mute(persist=False)
            except Exception:
                pass
            return self.voice.status()
        try:
            res = self.voice.start()
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        self._notify_overlay()
        return res

    def overlay_state(self) -> dict[str, Any]:
        """Build the read-only state snapshot consumed by the top-right HUD."""
        try:
            v = self.voice.status()
        except Exception:
            v = {}
        try:
            mem = self.memory.compact_status()
        except Exception:
            mem = {}
        ctx = mem.get("context") if isinstance(mem.get("context"), dict) else {}
        ctx_key = str(ctx.get("key") or "default")
        agent = str(ctx.get("agent") or "")
        session = str(ctx.get("session") or "")
        run = str(ctx.get("run") or "")
        target = mem.get("targetWindow") if isinstance(mem.get("targetWindow"), dict) else {}
        if not target and isinstance(mem.get("lastWindow"), dict):
            target = mem.get("lastWindow") or {}
        last_action_raw = mem.get("lastAction") if isinstance(mem.get("lastAction"), dict) else {}
        last_tool = str(last_action_raw.get("tool") or "")
        last_act = str(last_action_raw.get("action") or last_action_raw.get("summary") or "")
        last_action = " ".join(x for x in (last_tool, last_act) if x).strip()
        if last_action and last_action_raw.get("ok") is False:
            last_action = f"{last_action} !"
        last_heard = v.get("lastHeard") if isinstance(v.get("lastHeard"), dict) else {}
        overlay_enabled = bool(self.settings.get("voiceOverlayEnabled", True))
        greeting_enabled = bool(self.settings.get("voiceGreetingEnabled", True))
        cinfo = self._client_info_summary()
        tts_info = v.get("tts") if isinstance(v.get("tts"), dict) else {}
        raw_dialogue = v.get("dialogue") if isinstance(v.get("dialogue"), list) else []
        trimmed_dialogue = [
            {
                "id": str(d.get("id") or ""),
                "role": "skydyve" if d.get("role") == "skydyve" else "user",
                "text": str(d.get("text") or ""),
                "model": str(d.get("model") or ""),
                "live": bool(d.get("live", False)),
                "speaking": bool(d.get("speaking", False)),
            }
            for d in raw_dialogue[-6:]
            if isinstance(d, dict) and str(d.get("text") or "").strip()
        ]
        user_dictation = str(v.get("lastUserText") or last_heard.get("transcript") or "")
        skydyve_reply = str(v.get("lastReply") or last_heard.get("reply") or "")
        recent_logs: list[str] = []
        try:
            recent_fn = getattr(self.memory, "recent", None)
            if callable(recent_fn):
                for rec in recent_fn(limit=4) or []:
                    if not isinstance(rec, dict):
                        continue
                    r_tool = str(rec.get("tool") or "").strip()
                    r_sum = str(rec.get("action") or rec.get("summary") or rec.get("target") or "").strip()
                    line = " ".join(x for x in (r_tool, r_sum) if x).strip()
                    if line:
                        recent_logs.append(line[:24])
        except Exception:
            pass
        if not recent_logs:
            if last_action:
                recent_logs.append(last_action[:24])
            cur_task = str(mem.get("currentTask") or "").strip()
            if cur_task:
                recent_logs.append(f"task: {cur_task}"[:24])
            if bool(v.get("speaking", False)):
                recent_logs.append("speaking reply...")
            elif v.get("listening"):
                recent_logs.append("listening...")
        recent_logs = recent_logs[-4:]
        bridge_info = v.get("agentBridge") if isinstance(v.get("agentBridge"), dict) else {}
        bridge_active = str(bridge_info.get("active") or "")
        mcp_connected = bool(cinfo.get("modelConnected", False))
        effective_model_connected = mcp_connected or bool(bridge_info.get("enabled", False))
        effective_model_name = str(cinfo.get("primaryModel") or "") or (f"{bridge_active} (voice)" if bridge_active else "")
        return {
            "online": True,
            "overlayEnabled": overlay_enabled,
            "hudOpacity": max(0.15, min(1.0, float(self.settings.get("hudOpacity", 0.50)))),
            "hudX": self.settings.get("hudX"),
            "hudY": self.settings.get("hudY"),
            "greetingEnabled": greeting_enabled,
            "greetingVisible": bool(greeting_enabled and not self._greeting_dismissed),
            "greetingSeq": self._greeting_seq,
            "greetingTitle": GREETING_TITLE,
            "greetingLines": list(GREETING_LINES),
            "voiceState": str(v.get("state") or "offline"),
            "voiceListening": bool(v.get("listening")),
            "voiceSpeaking": bool(v.get("speaking", False)),
            "talkBackEnabled": bool(v.get("talkBack", self.settings.get("voiceTalkBack", True))),
            "voiceOutputMode": str(v.get("voiceOutputMode") or "none"),
            "ttsEngine": str(v.get("lastTtsEngine") or tts_info.get("active") or ""),
            "voiceAvailable": bool(v.get("available")),
            "voiceAutoStart": bool(v.get("autoStart", self.settings.get("voiceAutoStart", True))),
            "voiceMode": str(v.get("mode") or "agent"),
            "voicePoweredBy": str(v.get("poweredBy") or "model"),
            "modelConnected": effective_model_connected,
            "connectedModel": effective_model_name,
            "voiceInbox": int(v.get("inboxCount") or 0),
            "voiceLevel": float(v.get("level") or 0.0),
            "voiceError": str(v.get("lastError") or ""),
            "wakeWord": str(v.get("wakeWord") or ""),
            "agent": agent,
            "session": session,
            "run": run,
            "context": ctx_key,
            "task": str(mem.get("currentTask") or ""),
            "lastAction": last_action,
            "target": str(target.get("title") or ""),
            "targetApp": str(target.get("app") or ""),
            "lastTranscript": str(last_heard.get("transcript") or ""),
            "lastIntent": str(last_heard.get("intent") or ""),
            "lastReply": skydyve_reply,
            "userDictation": user_dictation,
            "skydyveReply": skydyve_reply,
            "recentLogs": recent_logs,
            "dialogueJson": json.dumps(trimmed_dialogue, separators=(",", ":"), allow_nan=False),
            "historyCount": int(mem.get("historyCount") or 0),
            "backgroundInput": "ATSPI/CDP/XSEND",
            "backgroundSafe": True,
            "inputRoutes": ["atspi", "cdp", "xsend"],
            "zOrderPolicy": str(self.settings.get("zOrderPolicy", "background")),
            "overlayService": "org.skydyve.Overlay",
        }

    def set_overlay_position(self, x: Any, y: Any) -> dict[str, Any]:
        """Persist a validated HUD drag position (clamped to a sane screen range)."""
        try:
            nx = int(round(float(x)))
            ny = int(round(float(y)))
        except (TypeError, ValueError):
            return {"ok": False, "error": "HUD position must be numeric (x, y)."}
        if not (-32768 <= nx <= 32767 and -32768 <= ny <= 32767):
            return {"ok": False, "error": "HUD position out of range."}
        self.settings["hudX"] = nx
        self.settings["hudY"] = ny
        try:
            save_settings(self.settings)
        except OSError as exc:
            return {"ok": False, "error": f"Could not persist HUD position: {exc}", "hudX": nx, "hudY": ny}
        self._notify_overlay()
        return {"ok": True, "hudX": nx, "hudY": ny}

    def overlay_action(self, action: str) -> dict[str, Any]:
        """Handle a validated HUD action; never executes arbitrary commands."""
        act = str(action or "").strip()
        if act not in OVERLAY_ACTIONS:
            return {"ok": False, "action": act, "error": f"Unsupported overlay action: {act!r}"}
        if act == "mute":
            res = self.voice.mute(persist=True)
            out = {"ok": bool(res.get("ok", True)), "action": act, "muted": True, "state": res.get("state")}
        elif act == "unmute":
            res = self.voice.unmute(persist=True)
            out = {
                "ok": bool(res.get("ok", True)),
                "action": act,
                "muted": False,
                "state": res.get("state"),
                **({"error": res.get("error")} if res.get("error") else {}),
            }
        elif act == "pushToTalk":
            res = self.voice.push_to_talk()
            out = {"ok": bool(res.get("ok", True)), "action": act, **({"error": res.get("error")} if res.get("error") else {})}
        elif act == "replayGreeting":
            self._greeting_dismissed = False
            self._greeting_seq = uuid.uuid4().hex
            out = {"ok": True, "action": act, "greetingSeq": self._greeting_seq}
        else:  # dismissGreeting
            self._greeting_dismissed = True
            out = {"ok": True, "action": act}
        self._notify_overlay()
        return out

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
        if name == "voice" and str(params.get("action") or "status").lower() in ("status", "poll", "wait", "get_audio"):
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
    @staticmethod
    def _context_meta(meta: dict[str, Any] | None, args: dict[str, Any] | None) -> dict[str, Any] | None:
        """Resolve per-agent/session/run context metadata from RPC meta, args, or env."""
        out: dict[str, Any] = {}
        sources: list[Any] = [meta]
        if isinstance(args, dict):
            sources.append(args.get("meta"))
            sources.append(args.get("_meta"))
        for src in sources:
            if not isinstance(src, dict):
                continue
            for key in ("agent", "session", "run"):
                val = src.get(key)
                if val is not None and str(val).strip():
                    out[key] = str(val).strip()
        if not out and isinstance(args, dict):
            for key in ("agent", "session", "run"):
                val = args.get(key)
                if isinstance(val, str) and val.strip():
                    out[key] = val.strip()
        env_keys = (("agent", "SKYDYVE_AGENT"), ("session", "SKYDYVE_SESSION"), ("run", "SKYDYVE_RUN"))
        for key, env_name in env_keys:
            if key not in out:
                val = os.environ.get(env_name)
                if val and val.strip():
                    out[key] = val.strip()
        if not out:
            combined = os.environ.get("SKYDYVE_CONTEXT")
            if combined and combined.strip():
                parts = combined.strip().split(":")
                for key, val in zip(("agent", "session", "run"), parts):
                    if val.strip():
                        out[key] = val.strip()
        return out or None

    def dispatch(
        self,
        tool_name: str,
        args: dict[str, Any] | None = None,
        *,
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        params = args or {}
        ctx_meta = self._context_meta(meta, params)
        try:
            if ctx_meta:
                with self.memory.context(ctx_meta):
                    res = self._dispatch_impl(tool_name, params)
            else:
                res = self._dispatch_impl(tool_name, params)
        finally:
            self._notify_overlay()
        return res

    def _dispatch_impl(self, tool_name: str, params: dict[str, Any]) -> dict[str, Any]:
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
            "window_input": self._tool_window_input,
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
                win.hidden_workspace = True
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
            "hiddenWorkspace": bool(d.get("hiddenWorkspace", d.get("hidden_workspace", False))),
            "gone": bool(d.get("gone", False)),
        }

    def _window_echo(self, window: Any, *, gone: bool = False) -> dict[str, Any]:
        if window is None:
            return {"id": None, "app": None, "title": None, "focusedByUser": False, "stackIndex": None, "occluded": False, "hiddenWorkspace": False, "gone": gone}
        out = self._win_threshold(window)
        if gone:
            out["gone"] = True
        return out

    def _entry_echo(self, entry: RefEntry) -> dict[str, Any]:
        win = self._window_cache.get(str(entry.window_id))
        if win is not None:
            return self._window_echo(win)
        # Never trust snapshot-time window_active: report unknown focus as unfocused.
        return {
            "id": entry.window_id,
            "app": "",
            "title": "",
            "focusedByUser": False,
            "stackIndex": None,
            "occluded": True,
            "wmId": None,
            "pid": None,
            "hiddenWorkspace": False,
            "gone": False,
        }

    def _cached_window_for_entry(self, entry: RefEntry) -> Any:
        return self._window_cache.get(str(entry.window_id))

    def _live_window_for_entry(self, entry: RefEntry) -> Any:
        """Resolve the live window for a snapshot ref (focus state is never snapshot-stale)."""
        wid = str(entry.window_id)
        try:
            wins = self._list_windows()
        except Exception:
            wins = []
        live = resolve_window(wid, wins) if wins else None
        if live is not None:
            self._window_cache[wid] = live
            pid = getattr(live, "pid", None)
            if pid:
                self._window_pids[wid] = int(pid)
            return live
        return self._window_cache.get(wid)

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
    _CAPABILITY_KEYS = ("atspiActions", "editableText", "cdp", "xsend")

    def _empty_capabilities(self) -> dict[str, bool]:
        return {k: False for k in self._CAPABILITY_KEYS}

    def _cdp_pages_once(self) -> list[dict[str, Any]] | None:
        """Return currently attached CDP page targets once (None when CDP unavailable)."""
        browser = self.browser
        if browser is None:
            return None
        try:
            raw = getattr(browser, "_raw_pages", None)
            if callable(raw):
                pages = raw()
                if isinstance(pages, list):
                    return [p for p in pages if isinstance(p, dict)]
                return []
            status = getattr(browser, "status", None)
            if callable(status):
                st = status()
                if not isinstance(st, dict) or not st.get("connected", st.get("ok", False)):
                    return None
                pages = st.get("pages") or []
                return [p for p in pages if isinstance(p, dict)]
        except Exception:
            return None
        return None

    @staticmethod
    def _match_cdp_tab(win: Any, pages: list[dict[str, Any]] | None) -> dict[str, Any] | None:
        if win is None or not pages:
            return None
        title = str(getattr(win, "title", "") or "").strip().lower()
        if title:
            for p in pages:
                pt = str(p.get("title") or "").strip().lower()
                if pt and (title in pt or pt in title):
                    return p
            for p in pages:
                pu = str(p.get("url") or "").lower()
                if title and title in pu:
                    return p
        browser_like = is_chromium_or_electron(
            str(getattr(win, "app", "") or ""),
            str(getattr(win, "exe", "") or ""),
            str(getattr(win, "cmdline", "") or ""),
        )
        if browser_like and len(pages) == 1:
            return pages[0]
        return None

    def _probe_window_atspi_caps(self, win: Any, *, ttl_seconds: float = 5.0) -> dict[str, bool]:
        """Bounded cached AT-SPI capability probe for window-level reporting."""
        key = str(getattr(win, "id", None) or getattr(win, "wm_id", None) or id(win))
        now = time.monotonic()
        cached = self._atspi_cap_cache.get(key)
        if cached is not None and now - cached[0] < ttl_seconds:
            return dict(cached[1])
        frame = getattr(win, "accessible", None)
        try:
            probed = probe_atspi_capabilities(frame)
        except Exception:
            probed = {"actions": False, "editable": False}
        self._atspi_cap_cache[key] = (now, probed)
        if len(self._atspi_cap_cache) > 200:
            cutoff = now - ttl_seconds
            self._atspi_cap_cache = {
                k: v for k, v in self._atspi_cap_cache.items() if v[0] >= cutoff
            }
        return dict(probed)

    def _capabilities_for_window(
        self,
        win: Any = None,
        entry: RefEntry | None = None,
        *,
        pages: list[dict[str, Any]] | None = None,
        window_data: dict[str, Any] | None = None,
    ) -> tuple[dict[str, bool], dict[str, Any] | None]:
        caps = self._empty_capabilities()
        if entry is not None and entry.kind == "atspi" and entry.accessible is not None:
            caps["atspiActions"] = bool(node_supports_actions(entry.accessible))
            caps["editableText"] = bool(node_is_editable(entry.accessible))
        elif win is not None and getattr(win, "accessible", None) is not None:
            acaps = self._probe_window_atspi_caps(win)
            caps["atspiActions"] = bool(acaps.get("actions"))
            caps["editableText"] = bool(acaps.get("editable"))
        data = window_data
        if data is None and win is not None:
            try:
                data = win.to_dict() if hasattr(win, "to_dict") else dict(win)
            except Exception:
                data = None
        tab: dict[str, Any] | None = None
        if pages:
            if win is not None:
                tab = self._match_cdp_tab(win, pages)
            elif isinstance(data, dict):
                # Match stack/target dicts that lack the WindowInfo wrapper.
                title = str(data.get("title") or "").strip().lower()
                if title:
                    for p in pages:
                        pt = str(p.get("title") or "").strip().lower()
                        if pt and (title in pt or pt in title):
                            tab = p
                            break
                    if tab is None:
                        for p in pages:
                            if title in str(p.get("url") or "").lower():
                                tab = p
                                break
                if tab is None and len(pages) == 1:
                    app_hint = f"{data.get('app', '')} {data.get('cmdline', '')}"
                    if is_chromium_or_electron(app_hint):
                        tab = pages[0]
        if tab is not None:
            caps["cdp"] = True
        if win is not None:
            caps["xsend"] = bool(self._can_xsend(win))
        elif isinstance(data, dict):
            caps["xsend"] = bool(self._can_xsend_data(data))
        return caps, tab

    def _window_echo_with_caps(
        self,
        win: Any,
        *,
        pages: list[dict[str, Any]] | None = None,
        entry: RefEntry | None = None,
    ) -> dict[str, Any]:
        echo = self._window_echo(win)
        caps, _tab = self._capabilities_for_window(win, entry, pages=pages)
        echo["capabilities"] = caps
        return echo

    def _needs_foreground(
        self,
        action: str,
        window: dict[str, Any] | None,
        reason: str,
        *,
        ref: str | None = None,
        extra: dict[str, Any] | None = None,
        capabilities: dict[str, bool] | None = None,
    ) -> dict[str, Any]:
        caps = self._empty_capabilities()
        if isinstance(capabilities, dict):
            for k in self._CAPABILITY_KEYS:
                if k in capabilities:
                    caps[k] = bool(capabilities[k])
        try:
            active, idle_ms = self.user_guard.is_user_active()
        except Exception:
            active, idle_ms = True, None
        try:
            idle_info = self.policy.idle_resume_info(idle_ms, user_active=active)
        except Exception:
            idle_info = {
                "allowed": False,
                "eligible": False,
                "idleRequiredMs": self.policy.resume_foreground_idle_ms,
                "maxWaitMs": self.policy.resume_foreground_max_wait_ms,
            }
        out: dict[str, Any] = {
            "ok": False,
            "needsForeground": True,
            "action": action,
            "window": window,
            "reason": reason,
            "capabilities": caps,
            "idleResume": idle_info,
            "hint": (
                "Retry with resumeWhenIdle:true to wait until the user is idle for "
                f"{self.policy.resume_foreground_idle_ms}ms, use handoff, or pass raise:true "
                "only with user permission. Native Wayland apps without AT-SPI actions/editable "
                "text or CDP cannot receive focus-free input."
            ),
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

    def _can_xsend_data(self, data: dict[str, Any] | None) -> bool:
        if not isinstance(data, dict) or not data.get("wmId"):
            return False
        provider = str(data.get("wmProvider") or data.get("provider") or "")
        if provider not in ("x11_ewmh", "x11", "workspace:x11_ewmh"):
            return False
        try:
            int(str(data.get("wmId")), 0)
            return True
        except (TypeError, ValueError):
            return False

    def _can_xsend(self, win: Any) -> bool:
        if win is None or not getattr(win, "wm_id", None):
            return False
        provider = str(getattr(win, "wm_provider", "") or "")
        if provider not in ("x11_ewmh", "x11", "workspace:x11_ewmh"):
            return False
        try:
            int(str(win.wm_id), 0)
            return True
        except (TypeError, ValueError):
            return False

    def _xsend_display(self, win: Any, use_ws: bool = False) -> str | None:
        if use_ws and self.workspace.is_running():
            return getattr(self.workspace, "display", None)
        return None

    @staticmethod
    def _entry_window_relative(entry: RefEntry, win: Any) -> tuple[int, int] | None:
        if entry.cx is None or entry.cy is None:
            try:
                entry.ensure_extents()
            except Exception:
                pass
        if entry.cx is None or entry.cy is None:
            return None
        ext = getattr(win, "extents", None) if win is not None else None
        if not ext:
            ext = entry.window_extents
        if not ext:
            return None
        wx, wy, ww, wh = ext
        rel_x = int(entry.cx - wx)
        rel_y = int(entry.cy - wy)
        if rel_x < 0 or rel_y < 0 or rel_x >= ww or rel_y >= wh:
            return None
        return rel_x, rel_y

    def _relative_point(
        self,
        args: dict[str, Any],
        entry: RefEntry | None,
        win: Any,
        *,
        default_center: bool = False,
    ) -> tuple[int, int] | None:
        """Resolve a window-relative point from a ref entry, window-relative x/y, or screen x/y."""
        if entry is not None:
            rel = self._entry_window_relative(entry, win)
            if rel is not None:
                return rel
        x = args.get("x")
        y = args.get("y")
        if x is not None and y is not None:
            window_relative = args.get("windowRelative")
            if window_relative is None:
                window_relative = bool(args.get("_windowRelativeDefault", False))
            if window_relative:
                return int(round(float(x))), int(round(float(y)))
            ext = getattr(win, "extents", None) if win is not None else None
            if not ext and entry is not None:
                ext = entry.window_extents
            if ext:
                return int(round(float(x) - ext[0])), int(round(float(y) - ext[1]))
            return int(round(float(x))), int(round(float(y)))
        if default_center:
            ext = getattr(win, "extents", None) if win is not None else None
            if ext and ext[2] and ext[3]:
                return int(ext[2] // 2), int(ext[3] // 2)
            return 0, 0
        return None

    def _xsend_click(self, win: Any, rel: tuple[int, int], *, button: str, count: int, use_ws: bool) -> dict[str, Any] | None:
        button_num = {"left": 1, "middle": 2, "right": 3}.get(button.lower(), 1)
        display = self._xsend_display(win, use_ws)
        res: dict[str, Any] | None = None
        for _ in range(max(1, count)):
            res = xsend_button_click(int(str(win.wm_id), 0), rel[0], rel[1], button=button_num, display_name=display)
            if not res.get("ok"):
                return None
        return res

    # ------------------------------------------------------------------ focus-free input router
    def _bg_success(
        self,
        action: str,
        method: str,
        echo: dict[str, Any] | None,
        *,
        verified: bool,
        **extra: Any,
    ) -> dict[str, Any]:
        out: dict[str, Any] = {
            "ok": True,
            "action": action,
            "method": method,
            "backgroundSafe": True,
            "focusPreserved": True,
            "targetFocusedByUser": bool((echo or {}).get("focusedByUser")),
            "verified": bool(verified),
            "window": echo,
        }
        out.update(extra)
        return out

    @staticmethod
    def _observe_node(node: Any) -> Any:
        if node is None:
            return None
        try:
            text = node_text_value(node)
        except Exception:
            text = None
        try:
            sel = node_text_selection(node)
        except Exception:
            sel = None
        return (text, sel)

    def _try_cdp_background(
        self,
        action: str,
        args: dict[str, Any],
        *,
        entry: RefEntry | None,
        win: Any,
        echo: dict[str, Any] | None,
        tab: dict[str, Any] | None,
    ) -> dict[str, Any] | None:
        if tab is None:
            return None
        tab_id = str(tab.get("id") or "") or None
        if not tab_id:
            return None
        ref_arg = args.get("ref")
        selector = args.get("selector")
        # Only treat a ref as a DOM ref when it is not a desktop snapshot ref.
        dom_ref = str(ref_arg) if (ref_arg and entry is None) else None
        window_rel = bool(args.get("windowRelative", args.get("_windowRelativeDefault", False)))
        x = args.get("x")
        y = args.get("y")
        button = str(args.get("button") or "left")
        double = bool(args.get("double", False))
        browser = self.browser

        def checked(r: Any) -> dict[str, Any] | None:
            if not isinstance(r, dict) or r.get("ok") is False:
                return None
            return r

        try:
            if action in ("click", "invoke"):
                if dom_ref or selector:
                    r = checked(browser.click(
                        ref=dom_ref,
                        selector=selector,
                        tab_id=tab_id,
                        button=button,
                        double=double,
                    ))
                    if r is None:
                        return None
                    return self._bg_success(
                        action,
                        str(r.get("method") or "cdp-mouse"),
                        echo,
                        verified=bool(r.get("verified", True)),
                        tab=r.get("tab") or tab,
                        focusEmulated=bool(r.get("focusEmulated", False)),
                        ref=(dom_ref or ref_arg),
                    )
                if window_rel and x is not None and y is not None:
                    r = checked(browser.click(
                        x=float(x),
                        y=float(y),
                        tab_id=tab_id,
                        button=button,
                        double=double,
                    ))
                    if r is None:
                        return None
                    return self._bg_success(
                        action,
                        str(r.get("method") or "cdp-mouse"),
                        echo,
                        verified=bool(r.get("verified", True)),
                        tab=r.get("tab") or tab,
                        focusEmulated=bool(r.get("focusEmulated", False)),
                    )
                return None
            if action == "fill":
                if not (dom_ref or selector):
                    return None
                fill_kw: dict[str, Any] = {
                    "ref": dom_ref,
                    "selector": selector,
                    "text": str(args.get("text") or ""),
                    "clear": bool(args.get("clear", True)),
                    "tab_id": tab_id,
                    "sequential": (not bool(args.get("paste", False))) and bool(args.get("sequential", True)),
                    "delay_ms": self._typing_delay_ms(args),
                }
                try:
                    r = checked(browser.fill(**fill_kw))
                except TypeError:
                    fill_kw.pop("sequential", None)
                    fill_kw.pop("delay_ms", None)
                    r = checked(browser.fill(**fill_kw))
                if r is None:
                    return None
                return self._bg_success(
                    "fill",
                    str(r.get("method") or "cdp-fill"),
                    echo,
                    verified=bool(r.get("verified", True)),
                    tab=r.get("tab") or tab,
                    focusEmulated=bool(r.get("focusEmulated", False)),
                    sequential=bool(r.get("sequential", True)),
                    ref=(dom_ref or ref_arg),
                )
            if action == "type":
                text = str(args.get("text") or "")
                delay_ms = self._typing_delay_ms(args)
                sequential = (not bool(args.get("paste", False))) and bool(args.get("sequential", True))
                if dom_ref or selector:
                    fill_kw = {
                        "ref": dom_ref,
                        "selector": selector,
                        "text": text,
                        "clear": False,
                        "tab_id": tab_id,
                        "sequential": sequential,
                        "delay_ms": delay_ms,
                    }
                    try:
                        r = checked(browser.fill(**fill_kw))
                    except TypeError:
                        fill_kw.pop("sequential", None)
                        fill_kw.pop("delay_ms", None)
                        r = checked(browser.fill(**fill_kw))
                    if r is None:
                        return None
                    return self._bg_success(
                        "type",
                        "cdp-type",
                        echo,
                        verified=bool(r.get("verified", True)),
                        tab=r.get("tab") or tab,
                        focusEmulated=bool(r.get("focusEmulated", False)),
                        sequential=sequential,
                        length=len(text),
                    )
                insert = getattr(browser, "insert_text", None)
                if callable(insert):
                    try:
                        r = checked(insert(text, tab_id=tab_id, delay_ms=delay_ms))
                    except TypeError:
                        r = checked(insert(text, tab_id=tab_id))
                    if r is None:
                        return None
                    return self._bg_success(
                        "type",
                        str(r.get("method") or "cdp-input-text"),
                        echo,
                        verified=bool(r.get("verified", True)),
                        tab=r.get("tab") or tab,
                        focusEmulated=bool(r.get("focusEmulated", False)),
                        sequential=bool(r.get("sequential", True)),
                        length=len(text),
                    )
                return None
            if action == "press":
                combo = str(args.get("combo") or "")
                if not combo:
                    return None
                r = checked(browser.press(combo, tab_id=tab_id))
                if r is None:
                    return None
                return self._bg_success(
                    "press",
                    str(r.get("method") or "cdp-key"),
                    echo,
                    verified=bool(r.get("verified", True)),
                    combo=combo,
                    tab=r.get("tab") or tab,
                    focusEmulated=bool(r.get("focusEmulated", False)),
                )
            if action == "scroll":
                dx = float(args.get("dx", 0) or 0)
                dy = float(args.get("dy", 0) or 0)
                kwargs: dict[str, Any] = {"dx": dx, "dy": dy, "tab_id": tab_id}
                if dom_ref or selector:
                    kwargs["ref"] = dom_ref
                    kwargs["selector"] = selector
                elif window_rel and x is not None and y is not None:
                    kwargs["x"] = float(x)
                    kwargs["y"] = float(y)
                r = checked(browser.scroll(**kwargs))
                if r is None:
                    return None
                return self._bg_success(
                    "scroll",
                    str(r.get("method") or "cdp-scroll"),
                    echo,
                    verified=bool(r.get("verified", True)),
                    dx=dx,
                    dy=dy,
                    tab=r.get("tab") or tab,
                    position=r.get("position"),
                    focusEmulated=bool(r.get("focusEmulated", False)),
                )
            if action == "hover":
                kwargs = {"tab_id": tab_id}
                if dom_ref or selector:
                    kwargs["ref"] = dom_ref
                    kwargs["selector"] = selector
                elif window_rel and x is not None and y is not None:
                    kwargs["x"] = float(x)
                    kwargs["y"] = float(y)
                else:
                    return None
                r = checked(browser.hover(**kwargs))
                if r is None:
                    return None
                return self._bg_success(
                    "hover",
                    str(r.get("method") or "cdp-hover"),
                    echo,
                    verified=bool(r.get("verified", True)),
                    tab=r.get("tab") or tab,
                    x=r.get("x"),
                    y=r.get("y"),
                    focusEmulated=bool(r.get("focusEmulated", False)),
                )
            if action == "drag":
                kwargs = {"button": button, "tab_id": tab_id}
                from_ref = args.get("fromRef")
                to_ref = args.get("toRef")
                if selector and from_ref:
                    kwargs["from_ref"] = str(from_ref)
                    kwargs["to_selector"] = selector
                elif dom_ref and to_ref:
                    kwargs["from_selector"] = str(dom_ref)
                    kwargs["to_ref"] = str(to_ref)
                elif window_rel:
                    vals = [args.get(k) for k in ("x1", "y1", "x2", "y2")]
                    if all(v is not None for v in vals):
                        kwargs["x1"], kwargs["y1"], kwargs["x2"], kwargs["y2"] = [float(v) for v in vals]
                    else:
                        return None
                else:
                    return None
                r = checked(browser.drag(**kwargs))
                if r is None:
                    return None
                return self._bg_success(
                    "drag",
                    str(r.get("method") or "cdp-drag"),
                    echo,
                    verified=bool(r.get("verified", True)),
                    tab=r.get("tab") or tab,
                    **{"from": r.get("from"), "to": r.get("to")},
                    focusEmulated=bool(r.get("focusEmulated", False)),
                )
        except Exception:
            return None
        return None

    def _try_xsend_background(
        self,
        action: str,
        args: dict[str, Any],
        *,
        entry: RefEntry | None,
        win: Any,
        echo: dict[str, Any] | None,
        use_ws: bool,
    ) -> dict[str, Any] | None:
        if win is None or not self._can_xsend(win):
            return None
        try:
            wid = int(str(win.wm_id), 0)
        except (TypeError, ValueError):
            return None
        display = self._xsend_display(win, use_ws)
        ref_id = entry.ref if entry is not None else args.get("ref")
        accessible = entry.accessible if entry is not None and entry.kind == "atspi" else None
        button = str(args.get("button") or "left")
        button_num = {"left": 1, "middle": 2, "right": 3}.get(button.lower(), 1)
        count = 2 if args.get("double") else 1

        def deliver(
            method: str,
            verified: bool,
            r: dict[str, Any] | None = None,
            **extra: Any,
        ) -> dict[str, Any]:
            extra.setdefault("delivered", bool((r or {}).get("ok", True)))
            if ref_id:
                extra.setdefault("ref", ref_id)
            return self._bg_success(action, method, echo, verified=verified, **extra)

        if action in ("click", "invoke"):
            rel = self._relative_point(args, entry, win)
            if rel is None:
                return None
            before = self._observe_node(accessible)
            r = self._xsend_click(win, rel, button=button, count=count, use_ws=use_ws)
            if r is None:
                return None
            after = self._observe_node(accessible)
            verified = bool(accessible is not None and before != after)
            return deliver("xsend-event", verified, r, x=rel[0], y=rel[1], button=button, compatibility=True)
        if action in ("fill", "type"):
            text = str(args.get("text") or "")
            if action == "fill":
                rel = self._relative_point(args, entry, win)
                if rel is None:
                    return None
                r = self._xsend_click(win, rel, button="left", count=1, use_ws=use_ws)
                if r is None:
                    return None
                if bool(args.get("clear", True)):
                    r = xsend_key_combo(wid, "Control+a", display_name=display)
                    if not r.get("ok"):
                        return None
            else:
                rel = self._relative_point(args, entry, win)
                if entry is not None and entry.kind == "ocr" and rel is None:
                    return None
            existing = node_text_value(accessible, redact_password=False) if accessible is not None else None
            delay_ms = self._typing_delay_ms(args)
            try:
                r = xsend_type_text(wid, text, display_name=display, delay_ms=delay_ms)
            except TypeError:
                r = xsend_type_text(wid, text, display_name=display)
            if not r.get("ok"):
                return None
            verified = False
            note = "xsend-event-delivered; verify effect with snapshot/context"
            if accessible is not None and existing is not None:
                expected = text if (action == "fill" and bool(args.get("clear", True))) else (existing + text)
                actual = node_text_value(accessible, redact_password=False)
                role = str(getattr(entry, "role", "") or "").lower()
                if actual is not None and "password" not in role:
                    verified = actual == expected
                    note = "readback-verified" if verified else "readback-mismatch"
                else:
                    note = "readback-unavailable"
            extra: dict[str, Any] = {"length": len(text)}
            if rel is not None:
                extra["x"], extra["y"] = rel
            return deliver("xsend-event", verified, r, note=note, compatibility=True, **extra)
        if action == "press":
            combo = str(args.get("combo") or "")
            if not combo:
                return None
            before = self._observe_node(accessible)
            r = xsend_key_combo(wid, combo, display_name=display)
            if not r.get("ok"):
                return None
            after = self._observe_node(accessible)
            verified = bool(accessible is not None and before != after)
            return deliver("xsend-event", verified, r, combo=combo, compatibility=True)
        if action == "scroll":
            rel = self._relative_point(args, entry, win, default_center=True)
            if rel is None:
                return None
            before = self._observe_node(accessible)
            r = xsend_scroll(
                wid,
                x=rel[0],
                y=rel[1],
                dx=float(args.get("dx", 0) or 0),
                dy=float(args.get("dy", 0) or 0),
                display_name=display,
            )
            if not r.get("ok"):
                return None
            after = self._observe_node(accessible)
            verified = bool(accessible is not None and before != after)
            return deliver(
                "xsend-event",
                verified,
                r,
                x=rel[0],
                y=rel[1],
                dx=float(args.get("dx", 0) or 0),
                dy=float(args.get("dy", 0) or 0),
                compatibility=True,
            )
        if action == "hover":
            rel = self._relative_point(args, entry, win, default_center=True)
            if rel is None:
                return None
            r = xsend_motion(wid, x=rel[0], y=rel[1], display_name=display)
            if not r.get("ok"):
                return None
            return deliver("xsend-event", False, r, x=rel[0], y=rel[1], compatibility=True)
        if action == "drag":
            from_ref = args.get("fromRef")
            to_ref = args.get("toRef")
            from_entry = entry if entry is not None and (from_ref is None or str(from_ref) == entry.ref) else None
            to_entry = entry if entry is not None and (to_ref is None or str(to_ref) == entry.ref) else None
            if from_ref is not None or to_ref is not None:
                try:
                    if from_ref is not None:
                        from_entry = self.snapshots.lookup_ref(str(from_ref), args.get("window")) or from_entry
                    if to_ref is not None:
                        to_entry = self.snapshots.lookup_ref(str(to_ref), args.get("window")) or to_entry
                except Exception:
                    pass
            p1 = self._relative_point(
                {"x": args.get("x1"), "y": args.get("y1"), "windowRelative": args.get("windowRelative"), "_windowRelativeDefault": args.get("_windowRelativeDefault", False)},
                from_entry,
                win,
            )
            p2 = self._relative_point(
                {"x": args.get("x2"), "y": args.get("y2"), "windowRelative": args.get("windowRelative"), "_windowRelativeDefault": args.get("_windowRelativeDefault", False)},
                to_entry,
                win,
            )
            if p1 is None or p2 is None:
                return None
            r = xsend_drag(
                wid,
                x1=p1[0],
                y1=p1[1],
                x2=p2[0],
                y2=p2[1],
                button=button_num,
                display_name=display,
            )
            if not r.get("ok"):
                return None
            return deliver(
                "xsend-event",
                False,
                r,
                **{"from": list(p1), "to": list(p2), "button": button, "compatibility": True},
            )
        return None

    def _try_background_input(
        self,
        action: str,
        args: dict[str, Any],
        *,
        entry: RefEntry | None,
        win: Any,
        echo: dict[str, Any] | None,
        use_ws: bool,
        backend: DesktopBackend,
        capabilities: dict[str, bool],
        tab: dict[str, Any] | None,
    ) -> dict[str, Any] | None:
        """Attempt focus-free target-directed routes in priority order: AT-SPI -> CDP -> XSendEvent."""
        caps = capabilities or self._empty_capabilities()
        accessible = entry.accessible if entry is not None and entry.kind == "atspi" else None
        force_pointer = bool(args.get("pointer", False))
        button = str(args.get("button") or "left")
        count = 2 if args.get("double") else 1
        ref_id = entry.ref if entry is not None else args.get("ref")

        # 1) AT-SPI2 semantic actions / editable text / selection / scroll (zero focus/pointer)
        if accessible is not None and not force_pointer:
            if action in ("click", "invoke") and button == "left" and count == 1 and caps.get("atspiActions"):
                verified = perform_node_action_verified(accessible)
                if verified.get("ok"):
                    return self._bg_success(
                        action,
                        "atspi-action",
                        echo,
                        verified=bool(verified.get("verified", True)),
                        actionName=verified.get("action"),
                        ref=ref_id,
                    )
            if action == "fill" and caps.get("editableText") and not args.get("paste"):
                delay_ms = self._typing_delay_ms(args)
                sequential = bool(args.get("sequential", True))
                r = set_node_text_verified(
                    accessible,
                    str(args.get("text") or ""),
                    clear=bool(args.get("clear", True)),
                    sequential=sequential,
                    delay_ms=delay_ms,
                )
                if r.get("ok"):
                    return self._bg_success(
                        action,
                        "atspi-editable-text",
                        echo,
                        verified=bool(r.get("verified", False)),
                        ref=ref_id,
                        length=len(str(args.get("text") or "")),
                        sequential=bool(r.get("sequential", sequential)),
                        note=r.get("reason") or ("readback-verified" if r.get("verified") else None),
                    )
            if action == "type" and caps.get("editableText"):
                delay_ms = self._typing_delay_ms(args)
                sequential = (not bool(args.get("paste", False))) and bool(args.get("sequential", True))
                r = set_node_text_verified(
                    accessible,
                    str(args.get("text") or ""),
                    clear=False,
                    sequential=sequential,
                    delay_ms=delay_ms,
                )
                if r.get("ok"):
                    return self._bg_success(
                        action,
                        "atspi-editable-text",
                        echo,
                        verified=bool(r.get("verified", False)),
                        ref=ref_id,
                        length=len(str(args.get("text") or "")),
                        sequential=bool(r.get("sequential", sequential)),
                        note=r.get("reason") or ("readback-verified" if r.get("verified") else None),
                    )
            if action == "scroll" and float(args.get("dx", 0) or 0) == 0.0 and float(args.get("dy", 0) or 0) == 0.0:
                r = scroll_node_into_view_verified(accessible)
                if r.get("ok"):
                    return self._bg_success(
                        action,
                        "atspi-scroll-to",
                        echo,
                        verified=bool(r.get("verified", False)),
                        ref=ref_id,
                    )

        # 2) Per-tab CDP input (never activates tabs/windows; focus emulation only)
        cdp = self._try_cdp_background(action, args, entry=entry, win=win, echo=echo, tab=tab)
        if cdp is not None:
            return cdp

        # 3) X11/XWayland XSendEvent compatibility route (window-relative synthetic events)
        xres = self._try_xsend_background(action, args, entry=entry, win=win, echo=echo, use_ws=use_ws)
        if xres is not None:
            return xres
        return None

    def _target_foreground(self, win: Any, entry: RefEntry | None = None) -> bool:
        """Whether a real-pointer/foreground operation can run on an already focused visible target."""
        if win is None:
            return False
        if getattr(win, "hidden_workspace", False):
            return False
        focused = getattr(win, "focused", None)
        if focused is None:
            focused = getattr(win, "active", False)
        return bool(focused) and not bool(getattr(win, "occluded", False)) and not bool(getattr(win, "minimized", False))

    def _wait_for_idle_resume(self, win: Any, echo: dict[str, Any], action: str, args: dict[str, Any]) -> dict[str, Any] | None:
        if not self.policy.allows_idle_resume(args):
            return None
        required = self.policy.resume_foreground_idle_ms
        max_wait_s = self.policy.resume_foreground_max_wait_ms / 1000.0
        try:
            ready, idle_ms, active = self.user_guard.wait_until_idle(
                required,
                timeout_seconds=max_wait_s,
                poll_seconds=0.1,
            )
        except Exception:
            return {"ready": False, "idleMs": None, "userActive": True, "aborted": False}
        if ready and not active:
            try:
                active2, idle2 = self.user_guard.is_user_active()
            except Exception:
                active2, idle2 = True, idle_ms
            if active2 or (idle2 is not None and idle2 < required):
                return {"ready": False, "idleMs": idle2, "userActive": True, "aborted": True}
            return {"ready": True, "idleMs": idle_ms, "userActive": False, "aborted": False}
        return {
            "ready": False,
            "idleMs": idle_ms,
            "userActive": bool(active),
            "aborted": bool(active),
        }

    def _execute_foreground(
        self,
        action: str,
        args: dict[str, Any],
        *,
        entry: RefEntry | None,
        win: Any,
        echo: dict[str, Any] | None,
        use_ws: bool,
        backend: DesktopBackend,
        explicit: bool,
        idle_resume: bool = False,
        capabilities: dict[str, bool] | None = None,
        ref_id: str | None = None,
        lease: Any | None = None,
    ) -> dict[str, Any]:
        """Run foreground input (explicit raise, idle-resumed, active target, or hidden workspace)."""
        caps = capabilities or self._empty_capabilities()
        force = bool(args.get("force", False))
        button = str(args.get("button") or "left")
        count = 2 if args.get("double") else 1
        echo = echo or {}
        if not use_ws:
            if explicit:
                self._guard_if_foreground(False, force=False)
            else:
                self._guard_if_foreground(False, force=force)

        def fg_point(xv: Any, yv: Any) -> tuple[float, float]:
            fx, fy = float(xv), float(yv)
            window_rel = args.get("windowRelative")
            if window_rel is None:
                window_rel = bool(args.get("_windowRelativeDefault", False))
            if window_rel and not use_ws:
                ext = getattr(win, "extents", None) if win is not None else None
                if ext:
                    return fx + ext[0], fy + ext[1]
            return fx, fy

        def lease_ok() -> bool:
            if lease is None:
                return True
            return self._lease_valid(lease)

        def aborted() -> dict[str, Any]:
            return self._needs_foreground(
                action,
                echo,
                "user activity detected during foreground sequence; aborted",
                capabilities=caps,
                ref=ref_id,
                extra={"yieldedToUser": True, "leaseAborted": True},
            )

        def done(method: str, verified: bool = True, **extra: Any) -> dict[str, Any]:
            out: dict[str, Any] = {
                "ok": True,
                "action": action,
                "method": method,
                "backgroundSafe": bool(use_ws),
                "focusPreserved": bool(use_ws) or not explicit,
                "targetFocusedByUser": bool(echo.get("focusedByUser")) if not use_ws else False,
                "verified": bool(verified),
            }
            if use_ws:
                out["workspace"] = True
            if echo:
                out["window"] = echo
            if explicit and not use_ws:
                out["explicitRaise"] = True
            if idle_resume:
                out["idleResume"] = True
                out["backgroundSafe"] = False
                out["focusPreserved"] = False
            if ref_id:
                out["ref"] = ref_id
            out.update(extra)
            return out

        if action in ("click", "invoke"):
            if entry is not None:
                if entry.kind == "ocr":
                    if entry.cx is None or entry.cy is None:
                        raise ValueError("OCR ref has no coordinates.")
                    if not lease_ok():
                        return aborted()
                    backend.pointer_click(entry.cx, entry.cy, button=button, count=count)
                    self._mark_if_foreground(use_ws)
                    return done("ocr-pointer", True, x=entry.cx, y=entry.cy)
                if entry.accessible is not None and button == "left" and count == 1:
                    if not lease_ok():
                        return aborted()
                    grab_node_focus(entry.accessible, allow_raise=True)
                    if not lease_ok():
                        return aborted()
                    if action == "click":
                        backend.key_combo("Return")
                        self._mark_if_foreground(use_ws)
                        return done("focus+return", True)
                    r = perform_node_action_verified(entry.accessible)
                    return done("focus+action", bool(r.get("verified", r.get("ok"))), actionName=r.get("action"))
                if entry.cx is not None and entry.cy is not None:
                    if not lease_ok():
                        return aborted()
                    backend.pointer_click(entry.cx, entry.cy, button=button, count=count)
                    self._mark_if_foreground(use_ws)
                    return done("pointer", True, x=entry.cx, y=entry.cy)
                return self._needs_foreground(action, echo, "no actionable AT-SPI or coordinates for foreground click", ref=ref_id, capabilities=caps)
            x = args.get("x")
            y = args.get("y")
            if x is not None and y is not None:
                ptx, pty = fg_point(x, y)
                backend.pointer_click(ptx, pty, button=button, count=count)
                self._mark_if_foreground(use_ws)
                return done("pointer", True, x=ptx, y=pty)
            return self._needs_foreground(action, echo, "no ref or coordinates for click", ref=ref_id, capabilities=caps)
        if action == "fill":
            text = str(args.get("text") or "")
            clear = bool(args.get("clear", True))
            paste = bool(args.get("paste", False))
            if entry is not None:
                if entry.kind == "ocr" and entry.cx is not None and entry.cy is not None:
                    backend.pointer_click(entry.cx, entry.cy, button="left", count=1)
                elif entry.accessible is not None:
                    if not grab_node_focus(entry.accessible, allow_raise=True):
                        if entry.cx is not None and entry.cy is not None:
                            backend.pointer_click(entry.cx, entry.cy, button="left", count=1)
                        else:
                            perform_node_action(entry.accessible)
            time.sleep(0.05)
            if clear:
                backend.key_combo("Control+a")
                time.sleep(0.03)
            if not lease_ok():
                return aborted()
            mode = self._enter_text(
                text,
                paste=paste,
                backend=backend,
                use_ws=use_ws,
                delay_ms=self._typing_delay_ms(args),
            )
            if not lease_ok():
                return aborted()
            return done(f"{'idle-resume' if idle_resume else 'focus+' if explicit else 'pointer+'}{mode}", False)
        if action == "type":
            text = str(args.get("text") or "")
            paste = bool(args.get("paste", False))
            if entry is not None:
                if entry.kind == "ocr" and entry.cx is not None and entry.cy is not None:
                    backend.pointer_click(entry.cx, entry.cy)
                elif entry.accessible is not None:
                    grab_node_focus(entry.accessible, allow_raise=True)
                time.sleep(0.05)
            if not lease_ok():
                return aborted()
            mode = self._enter_text(
                text,
                paste=paste,
                backend=backend,
                use_ws=use_ws,
                delay_ms=self._typing_delay_ms(args),
            )
            if not lease_ok():
                return aborted()
            return done(f"{'idle-resume+' if idle_resume else ''}{mode}", False, length=len(text))
        if action == "press":
            combo = str(args.get("combo") or "")
            if entry is not None and entry.accessible is not None:
                grab_node_focus(entry.accessible, allow_raise=True)
                time.sleep(0.04)
            if not lease_ok():
                return aborted()
            backend.key_combo(combo)
            self._mark_if_foreground(use_ws)
            if not lease_ok():
                return aborted()
            return done("key-combo", False, combo=combo)
        if action == "hover":
            if entry is not None:
                if not self._entry_has_valid_global_coords(entry, backend=backend):
                    raise ValueError(
                        f"Ref {ref_id!r} has no reliable global screen coordinates on this session. "
                        "Use OCR refs from a visible target or explicit x/y coordinates."
                    )
                ptx, pty = float(entry.cx), float(entry.cy)
            else:
                x, y = args.get("x"), args.get("y")
                if x is None or y is None:
                    raise ValueError("Provide ref or x/y for hover.")
                ptx, pty = fg_point(x, y)
            backend.pointer_move(ptx, pty)
            self._mark_if_foreground(use_ws)
            return done("pointer", True, x=ptx, y=pty)
        if action == "drag":
            pts: list[tuple[float, float]] = []
            for rk, xk, yk, allow_entry_ref in (
                ("fromRef", "x1", "y1", True),
                ("toRef", "x2", "y2", False),
            ):
                rid = args.get(rk)
                if not rid and allow_entry_ref and ref_id and entry is not None:
                    rid = ref_id
                if rid:
                    e = self.snapshots.lookup_ref(str(rid), args.get("window"))
                    if e is None or not self._entry_has_valid_global_coords(e, backend=backend):
                        raise ValueError(f"Ref {rid!r} has no reliable global screen coordinates.")
                    # Ref coordinates are already global screen coordinates.
                    pts.append((float(e.cx), float(e.cy)))
                else:
                    xv, yv = args.get(xk), args.get(yk)
                    if xv is None or yv is None:
                        raise ValueError("Provide fromRef/toRef or x1,y1 and x2,y2 coordinates.")
                    pts.append(fg_point(xv, yv))
            (x1, y1), (x2, y2) = pts[0], pts[1]
            backend.pointer_drag(x1, y1, x2, y2, button=button)
            self._mark_if_foreground(use_ws)
            return done("pointer-drag", True, **{"from": [x1, y1], "to": [x2, y2], "button": button})
        if action == "scroll":
            dx = float(args.get("dx", 0) or 0)
            dy = float(args.get("dy", 0) or 0)
            x = args.get("x")
            y = args.get("y")
            ptx = pty = None
            if entry is not None:
                if not self._entry_has_valid_global_coords(entry, backend=backend):
                    raise ValueError(f"Ref {ref_id!r} has no reliable global screen coordinates.")
                ptx, pty = float(entry.cx), float(entry.cy)
            elif x is not None and y is not None:
                ptx, pty = fg_point(x, y)
            backend.pointer_scroll(dx=dx, dy=dy, x=ptx, y=pty)
            self._mark_if_foreground(use_ws)
            return done("pointer-scroll", True, dx=dx, dy=dy)
        if action == "move":
            x = args.get("x")
            y = args.get("y")
            if x is not None and y is not None:
                backend.pointer_move(float(x), float(y))
            elif args.get("dx") is not None or args.get("dy") is not None:
                backend.pointer_move_relative(float(args.get("dx") or 0.0), float(args.get("dy") or 0.0))
            elif entry is not None and self._entry_has_valid_global_coords(entry, backend=backend):
                backend.pointer_move(float(entry.cx), float(entry.cy))
            if args.get("smooth"):
                backend.pointer_move_smooth(float(x or 0), float(y or 0), steps=int(args.get("steps", 12)), duration_ms=int(args.get("durationMs", 180)))
            self._mark_if_foreground(use_ws)
            return done("move-smooth" if args.get("smooth") else "move", True)
        return self._needs_foreground(action, echo, f"unsupported foreground action: {action}", ref=ref_id, capabilities=caps)

    def _maybe_idle_resume(
        self,
        action: str,
        args: dict[str, Any],
        *,
        entry: RefEntry | None,
        win: Any,
        echo: dict[str, Any] | None,
        use_ws: bool,
        backend: DesktopBackend,
        capabilities: dict[str, bool],
        ref_id: str | None = None,
    ) -> dict[str, Any] | None:
        if use_ws or not self.policy.allows_idle_resume(args):
            return None
        wait = self._wait_for_idle_resume(win, echo or {}, action, args)
        if wait is None:
            return None
        if not wait.get("ready"):
            extra: dict[str, Any] = {"idleResume": wait}
            if wait.get("aborted") or wait.get("userActive"):
                extra["yieldedToUser"] = True
            reason = (
                "user returned during idle-resume wait; aborted"
                if wait.get("aborted")
                else "user did not remain idle long enough to resume foreground work"
            )
            return self._needs_foreground(action, echo, reason, ref=ref_id, capabilities=capabilities, extra=extra)
        lease = None
        wm_id = getattr(win, "wm_id", None) if win is not None else None
        if wm_id:
            try:
                lease = self.focus_lease.acquire(str(wm_id), previous=self._focus_previous_wm_id())
            except LeaseDenied as exc:
                if exc.code == "user_active":
                    return self._needs_foreground(
                        action,
                        echo,
                        "user became active before idle-resume focus; yielded",
                        ref=ref_id,
                        capabilities=capabilities,
                        extra={"yieldedToUser": True, "leaseDenied": exc.code},
                    )
                lease = None
            except Exception:
                lease = None
        if lease is None:
            try:
                refusal = self._focus_window_explicit(win, echo or {}, action=action, capabilities=capabilities)
            except UserActiveError as exc:
                aborted_wait = dict(wait) if isinstance(wait, dict) else {}
                aborted_wait["aborted"] = True
                aborted_wait["userActive"] = True
                return self._needs_foreground(
                    action,
                    echo,
                    str(exc) or "user became active before idle-resume focus; yielded",
                    ref=ref_id,
                    capabilities=capabilities,
                    extra={"yieldedToUser": True, "idleResume": aborted_wait},
                )
            if refusal is not None:
                if isinstance(refusal, dict) and "capabilities" not in refusal:
                    refusal["capabilities"] = dict(capabilities or {})
                return refusal
        try:
            try:
                res = self._execute_foreground(
                    action,
                    args,
                    entry=entry,
                    win=win,
                    echo=echo,
                    use_ws=False,
                    backend=backend,
                    explicit=True,
                    idle_resume=True,
                    capabilities=capabilities,
                    ref_id=ref_id,
                    lease=lease,
                )
            except UserActiveError as exc:
                aborted_wait = dict(wait) if isinstance(wait, dict) else {}
                aborted_wait["aborted"] = True
                aborted_wait["userActive"] = True
                return self._needs_foreground(
                    action,
                    echo,
                    str(exc) or "user became active during idle-resumed input; yielded",
                    ref=ref_id,
                    capabilities=capabilities,
                    extra={"yieldedToUser": True, "idleResume": aborted_wait},
                )
            if isinstance(res, dict) and res.get("yieldedToUser") and isinstance(wait, dict):
                aborted_wait = dict(wait)
                aborted_wait["aborted"] = True
                aborted_wait["userActive"] = True
                res["idleResume"] = aborted_wait
            return res
        finally:
            if lease is not None:
                self._release_lease(lease)

    def _focus_window_explicit(
        self,
        win: Any,
        echo: dict[str, Any],
        *,
        action: str,
        capabilities: dict[str, bool] | None = None,
    ) -> dict[str, Any] | None:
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
            return self._needs_foreground(
                action,
                echo,
                "could not raise/focus target explicitly",
                capabilities=capabilities,
                extra={"focusFailed": True},
            )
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
        pages = self._cdp_pages_once()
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
        if isinstance(target, dict) and target.get("id"):
            live_target = resolve_window(str(target.get("id")), wins)
            if live_target is not None:
                echo = self._window_echo_with_caps(live_target, pages=pages)
                merged_target = {**live_target.to_dict(), **echo}
                merged_target["boundBy"] = target.get("boundBy")
                if target.get("boundAt"):
                    merged_target["boundAt"] = target.get("boundAt")
                target = merged_target
            else:
                target = {**target, "gone": True, "focusedByUser": False}
        active_window: dict[str, Any] | None = None
        if active is not None:
            active_window = active.to_dict()
            active_window["capabilities"] = self._capabilities_for_window(active, pages=pages)[0]
        try:
            u_status = self.user_guard.status()
            idle_ms_now = u_status.get("idleMs")
            user_active_now = bool(u_status.get("userActive"))
        except Exception:
            idle_ms_now = None
            user_active_now = True
        try:
            idle_info = self.policy.idle_resume_info(idle_ms_now, user_active=user_active_now)
        except Exception:
            idle_info = {"allowed": False, "eligible": False}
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
            "overlay": {
                "service": "org.skydyve.Overlay",
                "objectPath": "/org/skydyve/Overlay",
                "enabled": bool(self.settings.get("voiceOverlayEnabled", True)),
                "greetingEnabled": bool(self.settings.get("voiceGreetingEnabled", True)),
                "anchor": "top-right",
            },
            "mcp": mcp_status,
            "target": target,
            "context": {
                "cursor": ctx_status.get("cursor"),
                "health": ctx_status.get("health"),
                "lagMs": ctx_status.get("lagMs"),
            },
            "focusLease": self.focus_lease.status(),
            "backgroundInput": {
                "routes": ["atspi", "cdp", "xsend"],
                "nativeWaylandLimit": (
                    "Accessible apps and attached CDP tabs can receive focus-free input; native Wayland "
                    "surfaces without AT-SPI actions/editable text or CDP cannot and report needsForeground "
                    "with handoff, hidden-workspace, or idle-resume options."
                ),
                "idleResume": idle_info,
            },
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
            "activeWindow": active_window,
            "nextStep": next_step,
        }

    def _tool_windows(self, args: dict[str, Any]) -> dict[str, Any]:
        action = str(args.get("action") or "list").lower()
        wins = self._list_windows()
        pages = self._cdp_pages_once()
        if action == "list":
            ws_running = self.workspace.is_running()
            out = []
            for w in wins:
                d = w.to_dict()
                caps, tab = self._capabilities_for_window(w, pages=pages)
                d["capabilities"] = caps
                if tab is not None:
                    d["cdpTab"] = {"id": tab.get("id"), "title": tab.get("title"), "url": tab.get("url")}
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
                    echo = self._window_echo_with_caps(live, pages=pages)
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
            echo = self._window_echo_with_caps(win, pages=pages)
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
    # ------------------------------------------------------------------ target-directed input pipeline
    @staticmethod
    def _origin_candidate(wins: list[Any]) -> Any | None:
        env_q = os.environ.get("SKYDYVE_AGENT_WINDOW")
        chosen = resolve_window(env_q.strip(), wins) if env_q and env_q.strip() else None
        if chosen is None:
            for w in wins:
                if getattr(w, "hidden_workspace", False):
                    continue
                if getattr(w, "focused", False) or getattr(w, "active", False):
                    return w
        return chosen

    def _capture_origin(self, wins: list[Any], *, force: bool = False) -> None:
        """Record the agent's own window once per session/run for post-task refocus."""
        try:
            if not wins or (self.memory.get_origin() and not force):
                return
            chosen = self._origin_candidate(wins)
            if chosen is not None:
                self.memory.set_origin(chosen.to_dict(), auto=True)
        except Exception:
            pass

    def _refocus_origin(self, args: dict[str, Any] | None = None) -> dict[str, Any]:
        """Focus back the window where the agent runs, only under explicit raise or idle-resume policy."""
        a = args if isinstance(args, dict) else {}
        wins = self._list_windows()
        origin = self.memory.get_origin()
        live: Any = None
        if isinstance(origin, dict) and origin.get("id"):
            live = resolve_window(str(origin.get("id")), wins)
        if live is None:
            live = self._origin_candidate(wins)
            if live is not None:
                origin = self.memory.set_origin(live.to_dict(), auto=True)
        if live is None:
            return {
                "ok": False,
                "attempted": True,
                "done": False,
                "reason": "no origin window recorded or resolved",
                "hint": (
                    "Set SKYDYVE_AGENT_WINDOW to the agent window, or call "
                    "memory {action:'set_origin', window:'...'} while it is visible."
                ),
            }
        pages = self._cdp_pages_once()
        echo = self._window_echo_with_caps(live, pages=pages)
        if self._target_foreground(live):
            return {
                "ok": True,
                "attempted": True,
                "done": True,
                "method": "already-focused",
                "backgroundSafe": True,
                "focusPreserved": True,
                "targetFocusedByUser": True,
                "verified": True,
                "window": echo,
                "originWindow": origin,
            }
        if self.policy.allows_explicit_raise(a):
            try:
                refusal = self._focus_window_explicit(live, echo, action="refocus")
            except UserActiveError as exc:
                return {
                    "ok": False,
                    "attempted": True,
                    "done": False,
                    "yieldedToUser": True,
                    "reason": str(exc),
                    "window": echo,
                }
            if refusal is not None:
                return {
                    "ok": False,
                    "attempted": True,
                    "done": False,
                    "reason": refusal.get("reason") or "could not focus origin window",
                    "refusal": refusal,
                    "window": echo,
                }
            return {
                "ok": True,
                "attempted": True,
                "done": True,
                "method": "explicit-raise",
                "backgroundSafe": False,
                "focusPreserved": False,
                "explicitRaise": True,
                "verified": True,
                "window": echo,
                "originWindow": origin,
            }
        if self.policy.allows_idle_resume(a):
            wait = self._wait_for_idle_resume(live, echo, "refocus", a)
            if not (isinstance(wait, dict) and wait.get("ready")):
                out: dict[str, Any] = {
                    "ok": False,
                    "attempted": True,
                    "done": False,
                    "method": "idle-resume",
                    "idleResume": wait,
                    "reason": "user did not remain idle for the required interval; refocus aborted",
                    "window": echo,
                    "originWindow": origin,
                }
                if isinstance(wait, dict) and (wait.get("aborted") or wait.get("userActive")):
                    out["yieldedToUser"] = True
                return out
            try:
                refusal = self._focus_window_explicit(live, echo, action="refocus")
            except UserActiveError as exc:
                return {
                    "ok": False,
                    "attempted": True,
                    "done": False,
                    "yieldedToUser": True,
                    "method": "idle-resume",
                    "idleResume": wait,
                    "reason": str(exc),
                    "window": echo,
                }
            if refusal is not None:
                return {
                    "ok": False,
                    "attempted": True,
                    "done": False,
                    "method": "idle-resume",
                    "idleResume": wait,
                    "reason": refusal.get("reason") or "could not focus origin window",
                    "refusal": refusal,
                    "window": echo,
                }
            return {
                "ok": True,
                "attempted": True,
                "done": True,
                "method": "idle-resume",
                "backgroundSafe": False,
                "focusPreserved": False,
                "idleResume": wait,
                "verified": True,
                "window": echo,
                "originWindow": origin,
            }
        try:
            active, idle_ms = self.user_guard.is_user_active()
            idle_info = self.policy.idle_resume_info(idle_ms, user_active=active)
        except Exception:
            idle_info = self.policy.idle_resume_info()
        return {
            "ok": False,
            "attempted": True,
            "done": False,
            "needsForeground": True,
            "reason": "refocus requires explicit raise:true or resumeWhenIdle:true",
            "hint": (
                "Retry with raise:true (only with user permission) or resumeWhenIdle:true to wait "
                f"for {self.policy.resume_foreground_idle_ms}ms of user idle; never focus while the user is active."
            ),
            "idleResume": idle_info,
            "window": echo,
            "originWindow": origin,
        }

    def _prepare_target_input(
        self,
        action: str,
        args: dict[str, Any],
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        ref_id = args.get("ref")
        win_query = args.get("window")
        entry: RefEntry | None = None
        if ref_id:
            entry = self.snapshots.lookup_ref(str(ref_id), win_query)
            if (
                entry is None
                and not args.get("selector")
                and not (win_query is not None and str(win_query).strip())
            ):
                target = self.memory.get_target()
                if not isinstance(target, dict) or not target.get("id"):
                    raise ValueError(f"Unknown ref: {ref_id!r}. Run snapshot first.")
        win: Any = None
        wins: list[Any] = []
        if win_query is not None and str(win_query).strip():
            wins = self._list_windows()
            self._capture_origin(wins)
            win = resolve_window(str(win_query), wins)
            if win is None:
                target = self.memory.get_target()
                q = str(win_query).strip()
                if isinstance(target, dict) and str(target.get("id")) == q:
                    return None, self._gone_result(target)
                return None, {
                    "ok": False,
                    "error": f"Window not found: {win_query!r}",
                    "needsTarget": True,
                    "candidates": self._candidates(wins),
                }
        elif entry is not None:
            win = self._live_window_for_entry(entry)
        else:
            target = self.memory.get_target()
            if not isinstance(target, dict) or not target.get("id"):
                pages0 = self._cdp_pages_once()
                if args.get("selector") and isinstance(pages0, list) and len(pages0) == 1:
                    # Allow a selector-only window_input against one attached CDP page.
                    win = None
                else:
                    wins = self._list_windows()
                    self._capture_origin(wins)
                    return None, self._needs_target(wins)
            else:
                wins = self._list_windows()
                self._capture_origin(wins)
                win = resolve_window(str(target.get("id")), wins)
                if win is None:
                    return None, self._gone_result(target)
        if ref_id and entry is None and not args.get("selector"):
            # A DOM ref without a desktop snapshot entry is valid only when a CDP tab resolves.
            pages = self._cdp_pages_once()
            tab_guess = self._match_cdp_tab(win, pages) if (win is not None and pages) else None
            if tab_guess is None and not (pages and len(pages) == 1 and win is not None and is_chromium_or_electron(str(getattr(win, "app", "") or ""))):
                raise ValueError(f"Unknown ref: {ref_id!r}. Run snapshot first.")
        if win is not None:
            wid = getattr(win, "id", None)
            if wid:
                self._window_cache[str(wid)] = win
                pid = getattr(win, "pid", None)
                if pid:
                    self._window_pids[str(wid)] = int(pid)
            self._set_effect_target(win)
        use_ws = self._use_workspace(
            args,
            window_id=getattr(win, "id", None),
            pid=getattr(win, "pid", None),
        )
        if win is not None and getattr(win, "hidden_workspace", False):
            use_ws = True
        pages = self._cdp_pages_once()
        caps, tab = self._capabilities_for_window(win, entry, pages=pages)
        if tab is None and self.browser is not None:
            try:
                if win is not None and is_chromium_or_electron(
                    str(getattr(win, "app", "") or ""),
                    str(getattr(win, "exe", "") or ""),
                    str(getattr(win, "cmdline", "") or ""),
                ):
                    tab = self.browser.resolve_tab_for_window(
                        title=str(getattr(win, "title", "") or ""),
                        app=str(getattr(win, "app", "") or ""),
                    )
                elif args.get("selector") or (ref_id and entry is None):
                    tab = self.browser.resolve_tab_for_window()
            except Exception:
                tab = None
            if tab is not None:
                caps["cdp"] = True
        echo = self._window_echo(win) if win is not None else (self._entry_echo(entry) if entry is not None else None)
        if echo is not None:
            echo["capabilities"] = dict(caps)
            try:
                self.memory.note_window(echo)
            except Exception:
                pass
        return {
            "entry": entry,
            "win": win,
            "echo": echo,
            "use_ws": use_ws,
            "backend": self._select_backend(use_ws),
            "capabilities": caps,
            "tab": tab,
            "ref_id": ref_id,
        }, None

    @staticmethod
    def _occluded_reason(action: str, echo: dict[str, Any] | None) -> str:
        if isinstance(echo, dict) and echo.get("minimized"):
            return f"target window is minimized/unfocused; {action} needs foreground or a background-safe route"
        verb = {
            "click": "a real pointer click",
            "invoke": "a real pointer click",
            "fill": "a real keyboard/mouse sequence",
            "type": "a real keyboard sequence",
            "press": "a real keyboard sequence",
            "scroll": "a real pointer scroll",
            "hover": "moving the real pointer",
            "drag": "a real pointer drag",
        }.get(action, "foreground input")
        if isinstance(echo, dict) and (echo.get("occluded") or not echo.get("focusedByUser")):
            return (
                f"target window is occluded/unfocused; {verb} would hit the foreground window "
                "or steal focus, and no focus-free AT-SPI/CDP/XSendEvent route succeeded"
            )
        return f"target window is not foreground; {verb} requires foreground input or a background-safe route"

    def _execute_untargeted(self, action: str, args: dict[str, Any]) -> dict[str, Any]:
        """Legacy focused-window keyboard input when no target/ref is supplied."""
        use_ws = self._use_workspace(args)
        backend = self._select_backend(use_ws)
        self._guard_if_foreground(use_ws, force=bool(args.get("force", False)))
        if action == "type":
            text = str(args.get("text") or "")
            mode = self._enter_text(
                text,
                paste=bool(args.get("paste", False)),
                backend=backend,
                use_ws=use_ws,
                delay_ms=self._typing_delay_ms(args),
            )
            return {
                "ok": True,
                "action": "type",
                "method": mode,
                "backgroundSafe": use_ws,
                "focusPreserved": bool(use_ws),
                "workspace": use_ws,
                "verified": False,
                "length": len(text),
            }
        if action == "press":
            combo = str(args.get("combo") or "")
            backend.key_combo(combo)
            self._mark_if_foreground(use_ws)
            return {
                "ok": True,
                "action": "press",
                "method": "key-combo",
                "combo": combo,
                "backgroundSafe": use_ws,
                "focusPreserved": bool(use_ws),
                "workspace": use_ws,
                "verified": False,
            }
        raise ValueError(f"Unsupported untargeted action: {action!r}")

    def _handle_target_input(
        self,
        action: str,
        args: dict[str, Any],
        *,
        untargeted_ok: bool = False,
    ) -> dict[str, Any]:
        prep, err = self._prepare_target_input(action, args)
        if err is not None:
            if untargeted_ok and err.get("needsTarget"):
                return self._execute_untargeted(action, args)
            return err
        assert prep is not None
        entry = prep["entry"]
        win = prep["win"]
        echo = prep["echo"]
        use_ws = prep["use_ws"]
        backend = prep["backend"]
        caps = prep["capabilities"]
        tab = prep["tab"]
        ref_id = prep["ref_id"]

        force_pointer = bool(args.get("pointer", False))
        require_bg = bool(args.get("requireBackground", False))

        # 1) Target-directed focus-free routes in priority order: AT-SPI -> CDP -> XSendEvent
        bg: dict[str, Any] | None = None
        if not force_pointer and action != "move":
            bg = self._try_background_input(
                action,
                args,
                entry=entry,
                win=win,
                echo=echo,
                use_ws=use_ws,
                backend=backend,
                capabilities=caps,
                tab=tab,
            )
        if bg is not None:
            if use_ws:
                bg["workspace"] = True
            return bg

        # 2) requireBackground never falls through to focus/raise/idle-resume
        if require_bg and not use_ws:
            return self._needs_foreground(
                action,
                echo,
                "background-safe target-directed route unavailable (requireBackground=true)",
                ref=ref_id,
                capabilities=caps,
                extra={"requireBackground": True},
            )

        # 3) If target is not already focused/visible (and not the isolated workspace), never steal focus implicitly
        target_fg = use_ws or self._target_foreground(win, entry)
        if not target_fg:
            if self.policy.allows_explicit_raise(args):
                refusal = self._focus_window_explicit(win, echo or {}, action=action, capabilities=caps)
                if refusal is not None:
                    if isinstance(refusal, dict) and "capabilities" not in refusal:
                        refusal["capabilities"] = dict(caps)
                    return refusal
                try:
                    return self._execute_foreground(
                        action,
                        args,
                        entry=entry,
                        win=win,
                        echo=echo,
                        use_ws=False,
                        backend=backend,
                        explicit=True,
                        capabilities=caps,
                        ref_id=ref_id,
                    )
                except UserActiveError as exc:
                    return self._needs_foreground(
                        action,
                        echo,
                        str(exc) or "user became active before foreground input; yielded",
                        ref=ref_id,
                        capabilities=caps,
                        extra={"yieldedToUser": True},
                    )
            if self.policy.allows_idle_resume(args):
                res = self._maybe_idle_resume(
                    action,
                    args,
                    entry=entry,
                    win=win,
                    echo=echo,
                    use_ws=use_ws,
                    backend=backend,
                    capabilities=caps,
                    ref_id=ref_id,
                )
                if res is not None:
                    return res
            return self._needs_foreground(
                action,
                echo,
                self._occluded_reason(action, echo),
                ref=ref_id,
                capabilities=caps,
            )

        # 4) Already focused/visible target (or isolated hidden workspace): foreground input is safe.
        explicit = (not use_ws) and bool(self.policy.allows_explicit_raise(args))
        return self._execute_foreground(
            action,
            args,
            entry=entry,
            win=win,
            echo=echo,
            use_ws=use_ws,
            backend=backend,
            explicit=explicit,
            capabilities=caps,
            ref_id=ref_id,
        )

    # ------------------------------------------------------------------ input tools
    def _tool_window_input(self, args: dict[str, Any]) -> dict[str, Any]:
        action = str(args.get("action") or "").strip().lower()
        if action not in ("click", "fill", "type", "press", "scroll", "drag", "hover", "invoke"):
            raise ValueError(
                "window_input action must be one of: click, fill, type, press, scroll, drag, hover, invoke."
            )
        norm = dict(args)
        if "windowRelative" not in norm:
            norm["windowRelative"] = True
        if action == "fill" and not (norm.get("ref") or norm.get("selector")):
            raise ValueError("window_input fill requires `ref` or `selector`.")
        if action == "press" and not str(norm.get("combo") or ""):
            raise ValueError("window_input press requires `combo`.")
        if action in ("type", "fill") and norm.get("text") is None:
            raise ValueError(f"window_input {action} requires `text`.")
        return self._handle_target_input(action, norm)

    def _tool_click(self, args: dict[str, Any]) -> dict[str, Any]:
        if args.get("ref") or (args.get("window") is not None and str(args.get("window")).strip()):
            return self._handle_target_input("click", args)
        button = str(args.get("button") or "left")
        count = 2 if args.get("double") else 1
        force = bool(args.get("force", False))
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
            "action": "click",
            "method": "pointer",
            "backgroundSafe": use_ws,
            "focusPreserved": bool(use_ws),
            "targetFocusedByUser": False,
            "verified": True,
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
            win = self._live_window_for_entry(entry)
            self._set_effect_target(win)
            echo = self._window_echo(win) if win is not None else self._entry_echo(entry)
            if not use_ws and not self._target_foreground(win, entry):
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

    def _typing_delay_ms(self, args: dict[str, Any] | None = None) -> float:
        raw = (args or {}).get("delayMs") if isinstance(args, dict) else None
        if raw is None:
            raw = self.settings.get("typeCharDelayMs", 20.0) if hasattr(self, "settings") else 20.0
        try:
            return max(0.0, float(raw))
        except (TypeError, ValueError):
            return 20.0

    @staticmethod
    def _call_backend_type(target_backend: DesktopBackend, text: str, delay_ms: float) -> None:
        try:
            target_backend.type_text(text, delay_ms=delay_ms)
        except TypeError:
            target_backend.type_text(text)

    def _enter_text(
        self,
        text: str,
        paste: bool = False,
        *,
        backend: DesktopBackend | None = None,
        use_ws: bool = False,
        delay_ms: float | None = None,
    ) -> str:
        target_backend = backend or self.backend
        # Only use bulk clipboard paste when explicitly requested via paste=True.
        if bool(paste):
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
        use_delay = self._typing_delay_ms({"delayMs": delay_ms} if delay_ms is not None else None)
        self._call_backend_type(target_backend, text, use_delay)
        self._mark_if_foreground(use_ws)
        return "type"

    def _tool_fill(self, args: dict[str, Any]) -> dict[str, Any]:
        if not args.get("ref"):
            raise ValueError("Provide `ref` for fill.")
        return self._handle_target_input("fill", args)

    def _tool_type(self, args: dict[str, Any]) -> dict[str, Any]:
        if "text" not in args:
            raise ValueError("Provide `text` for type.")
        has_target = bool(args.get("ref") or args.get("selector") or str(args.get("window") or "").strip())
        return self._handle_target_input("type", args, untargeted_ok=not has_target)

    def _tool_press(self, args: dict[str, Any]) -> dict[str, Any]:
        if not str(args.get("combo") or ""):
            raise ValueError("Provide `combo` for press.")
        has_target = bool(args.get("ref") or args.get("selector") or str(args.get("window") or "").strip())
        return self._handle_target_input("press", args, untargeted_ok=not has_target)

    def _tool_hover(self, args: dict[str, Any]) -> dict[str, Any]:
        force = bool(args.get("force", False))
        ref_id = args.get("ref")
        if ref_id or (args.get("window") is not None and str(args.get("window")).strip()):
            if ref_id:
                entry = self.snapshots.lookup_ref(str(ref_id), args.get("window"))
                if entry is None:
                    raise ValueError(f"Unknown ref: {ref_id!r}. Run snapshot first.")
                use_ws = self._use_workspace(args, window_id=entry.window_id)
                target_backend = self._select_backend(use_ws)
                win = self._live_window_for_entry(entry)
                if not use_ws and not self._entry_has_valid_global_coords(entry, backend=target_backend):
                    can_bg = win is not None and (self._can_xsend(win) or self._cdp_pages_once() is not None)
                    if not can_bg:
                        raise ValueError(
                            f"Ref {ref_id!r} has no reliable global screen coordinates on this session. "
                            "Use OCR refs from a visible target or explicit x/y coordinates."
                        )
            return self._handle_target_input("hover", args)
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
            "method": "pointer",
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
        if args.get("fromRef") or args.get("toRef") or (args.get("window") is not None and str(args.get("window")).strip()):
            return self._handle_target_input("drag", args)
        win_query = args.get("window")
        use_ws = self._use_workspace(args)
        target_backend = self._select_backend(use_ws)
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
        if args.get("ref") or (args.get("window") is not None and str(args.get("window")).strip()):
            return self._handle_target_input("scroll", args)
        dx = float(args.get("dx", 0))
        dy = float(args.get("dy", 0))
        x = args.get("x")
        y = args.get("y")
        use_ws = self._use_workspace(args)
        target_backend = self._select_backend(use_ws)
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
        live_wins: list[Any] | None = None
        pages = self._cdp_pages_once()
        if explicit is not None and str(explicit).strip():
            live_wins = self._list_windows()
            win = resolve_window(str(explicit), live_wins)
            if win is None:
                q = str(explicit).strip()
                bound = self.memory.get_target()
                if isinstance(bound, dict) and str(bound.get("id")) == q:
                    return self._gone_result(bound)
                return {
                    "ok": False,
                    "error": f"Window not found: {explicit!r}",
                    "needsTarget": True,
                    "candidates": self._candidates(live_wins),
                }
            target_for_query = {**win.to_dict(), **self._window_echo_with_caps(win, pages=pages)}
        else:
            bound = self.memory.get_target()
            if bound:
                live_wins = self._list_windows()
                live_bound = resolve_window(str(bound.get("id")), live_wins) if bound.get("id") else None
                if live_bound is not None:
                    target_for_query = {
                        **bound,
                        **live_bound.to_dict(),
                        **self._window_echo_with_caps(live_bound, pages=pages),
                    }
                else:
                    target_for_query = {**bound, "gone": True, "focusedByUser": False}
                try:
                    setter = getattr(self.context, "set_target", None)
                    if callable(setter):
                        setter(bound)
                except Exception:
                    pass
        try:
            snap = self.context.context_snapshot(
                since=since_int,
                include=include,
                max_events=max_events,
                target=target_for_query,
            )
        except Exception as exc:
            return {"ok": False, "error": f"context unavailable: {exc}", "cursor": 0}
        if isinstance(snap, dict):
            win_by_id: dict[str, Any] = {}
            if live_wins is None:
                try:
                    live_wins = self._list_windows()
                except Exception:
                    live_wins = []
            for w in live_wins or []:
                wid = getattr(w, "id", None)
                if wid:
                    win_by_id[str(wid)] = w
            target_data = snap.get("target")
            if isinstance(target_data, dict):
                tw = win_by_id.get(str(target_data.get("id")))
                if tw is not None:
                    caps, tab = self._capabilities_for_window(tw, pages=pages)
                    target_data["capabilities"] = caps
                    target_data["focusedByUser"] = bool(
                        getattr(tw, "focused", None)
                        if getattr(tw, "focused", None) is not None
                        else getattr(tw, "active", False)
                    )
                    target_data["hiddenWorkspace"] = bool(getattr(tw, "hidden_workspace", False))
                    if tab is not None:
                        target_data["cdpTab"] = {"id": tab.get("id"), "title": tab.get("title"), "url": tab.get("url")}
            stack = snap.get("stack")
            if isinstance(stack, list):
                for entry in stack:
                    if not isinstance(entry, dict):
                        continue
                    ew = win_by_id.get(str(entry.get("id")))
                    if ew is None:
                        ew = self._window_cache.get(str(entry.get("id")))
                    if ew is not None:
                        caps, tab = self._capabilities_for_window(ew, pages=pages)
                        entry["capabilities"] = caps
                        entry["focusedByUser"] = bool(
                            getattr(ew, "focused", None)
                            if getattr(ew, "focused", None) is not None
                            else getattr(ew, "active", False)
                        )
                        entry["hiddenWorkspace"] = bool(getattr(ew, "hidden_workspace", False))
                        if tab is not None:
                            entry["cdpTab"] = {"id": tab.get("id"), "title": tab.get("title"), "url": tab.get("url")}
            try:
                polled = self.voice.poll(limit=1, clear=False, include_audio="never")
                count = int(polled.get("count") or 0) + int(polled.get("remaining") or 0)
                if count > 0 and polled.get("items"):
                    latest = polled["items"][-1]
                    snap["pendingVoice"] = {
                        "count": max(count, len(polled["items"])),
                        "latestId": latest.get("id"),
                        "latestAudioPath": latest.get("audioPath"),
                        "latestDurationMs": latest.get("durationMs"),
                        "awaitingModel": latest.get("transcript") is None,
                    }
            except Exception:
                pass
        return snap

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
        try:
            target = self.memory.get_target()
            handoff_window = target if isinstance(target, dict) else None
            self.memory.record_handoff(hid, message=message, status="waiting", window=handoff_window)
        except Exception:
            handoff_window = None

        notified = self.backend.notify_handoff(hid, message, ev.set)
        try:
            resumed = ev.wait(timeout=timeout)
        finally:
            with self._handoff_lock:
                self._handoffs.pop(hid, None)
            self.backend.remove_handoff_notification(hid)
            try:
                self.memory.record_handoff(
                    hid,
                    message=message,
                    status="resumed" if resumed else "timeout",
                    window=handoff_window,
                    resumed=bool(resumed),
                )
            except Exception:
                pass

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
            echo = self._window_echo_with_caps(live, pages=self._cdp_pages_once())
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
            echo = self._window_echo_with_caps(win, pages=self._cdp_pages_once())
            return {"ok": True, "action": "set_target", "target": echo, "window": echo, "boundBy": bound.get("boundBy")}
        if action == "clear_target":
            self._clear_target()
            return {"ok": True, "action": "clear_target", "target": None}
        if action == "contexts":
            return {
                "ok": True,
                "action": "contexts",
                "current": self.memory.current_meta(),
                "contexts": self.memory.list_contexts(),
            }
        if action == "set_origin":
            wins = self._list_windows()
            query = args.get("window")
            win = resolve_window(str(query), wins) if query and str(query).strip() else self._origin_candidate(wins)
            if win is None:
                return {
                    "ok": False,
                    "error": "No origin window found. Pass `window` or set SKYDYVE_AGENT_WINDOW.",
                }
            origin = self.memory.set_origin(win.to_dict(), auto=False)
            echo = self._window_echo_with_caps(win, pages=self._cdp_pages_once())
            return {"ok": True, "action": "set_origin", "originWindow": origin, "window": echo}
        if action == "clear_origin":
            self.memory.clear_origin()
            return {"ok": True, "action": "clear_origin", "originWindow": None}
        if action == "refocus":
            return self._refocus_origin(args)
        if action == "complete_task":
            task_summary = self.memory.complete_task(note=args.get("note"))
            out: dict[str, Any] = {"ok": True, "action": "complete_task", **task_summary}
            if args.get("refocus") is False:
                out["refocus"] = {
                    "attempted": False,
                    "done": False,
                    "reason": "refocus disabled by request",
                }
            else:
                refocus_res = self._refocus_origin(args)
                out["refocus"] = refocus_res
                if isinstance(refocus_res, dict) and refocus_res.get("window"):
                    out["window"] = refocus_res["window"]
                if isinstance(refocus_res, dict) and refocus_res.get("yieldedToUser"):
                    out["yieldedToUser"] = True
            return out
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
            fill_kw: dict[str, Any] = {
                "ref": args.get("ref"),
                "selector": args.get("selector"),
                "text": str(args.get("text", "")),
                "clear": bool(args.get("clear", True)),
                "tab_id": tab_id,
                "sequential": bool(args.get("sequential", True)),
                "delay_ms": self._typing_delay_ms(args),
            }
            try:
                return self.browser.fill(**fill_kw)
            except TypeError:
                fill_kw.pop("sequential", None)
                fill_kw.pop("delay_ms", None)
                return self.browser.fill(**fill_kw)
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
                prefer_text=bool(args.get("preferText", False)),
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
        if action == "mute":
            return self.voice.mute(persist=bool(args.get("persist", True)))
        if action == "unmute":
            return self.voice.unmute(persist=bool(args.get("persist", True)))
        if action == "push_to_talk":
            return self.voice.push_to_talk(timeout=float(args.get("timeout", 8.0)))
        if action == "poll":
            return self.voice.poll(
                limit=int(args.get("limit", 20)),
                clear=bool(args.get("clear", True)),
                include_audio=args.get("includeAudio"),
                prefer_text=bool(args.get("preferText", False)),
            )
        if action == "wait":
            return self.voice.wait(
                timeout=float(args.get("timeout", 30.0)),
                clear=bool(args.get("clear", True)),
                include_audio=args.get("includeAudio"),
                prefer_text=bool(args.get("preferText", False)),
            )
        if action == "get_audio":
            return self.voice.get_audio(
                utterance_id=args.get("id"),
                include_audio=args.get("includeAudio", "always"),
                prefer_text=bool(args.get("preferText", False)),
            )
        if action == "dictate":
            return self.voice.dictate(
                str(args.get("text") or ""),
                utterance_id=args.get("id"),
                final=bool(args.get("final", True)),
            )
        if action == "speak":
            return self.voice.speak(
                str(args.get("text") or ""),
                audio_path=args.get("audioPath"),
                audio_base64=args.get("audioBase64"),
                voice=args.get("voice") or args.get("ttsVoice"),
                rate=args.get("rate") or args.get("ttsRate"),
                wait=bool(args.get("wait", False)),
                utterance_id=args.get("id"),
            )
        if action == "stop_speaking":
            return self.voice.stop_speaking()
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
                "auto_start": args.get("autoStart"),
                "persist": bool(args.get("persist", False)),
            }
            if "wakeWord" in args:
                cfg_kwargs["wake_word"] = args["wakeWord"]
            if "sttCommand" in args:
                cfg_kwargs["stt_command"] = args["sttCommand"]
            if "sttUrl" in args:
                cfg_kwargs["stt_url"] = args["sttUrl"]
            if "talkBack" in args:
                cfg_kwargs["talk_back"] = args["talkBack"]
            if "ttsCommand" in args:
                cfg_kwargs["tts_command"] = args["ttsCommand"]
            if "ttsVoice" in args:
                cfg_kwargs["tts_voice"] = args["ttsVoice"]
            if "ttsRate" in args:
                cfg_kwargs["tts_rate"] = args["ttsRate"]
            if "aiProvider" in args:
                cfg_kwargs["ai_provider"] = args["aiProvider"]
            if "aiVoice" in args:
                cfg_kwargs["ai_voice"] = args["aiVoice"]
            if "allowOfflineFallback" in args:
                cfg_kwargs["allow_offline_fallback"] = args["allowOfflineFallback"]
            if "agentBridge" in args:
                cfg_kwargs["agent_bridge"] = args["agentBridge"]
            if "agentLive" in args:
                cfg_kwargs["agent_live"] = args["agentLive"]
            if "acpPermissionPolicy" in args:
                cfg_kwargs["acp_permission_policy"] = args["acpPermissionPolicy"]
            if "sttModel" in args:
                cfg_kwargs["stt_model"] = args["sttModel"]
            if "piperModel" in args:
                cfg_kwargs["piper_model"] = args["piperModel"]
            if "followUpSeconds" in args:
                cfg_kwargs["follow_up_seconds"] = args["followUpSeconds"]
            if "agentCommand" in args:
                cfg_kwargs["agent_command"] = args["agentCommand"]
            return self.voice.configure(**cfg_kwargs)
        if action == "connect":
            conn_kwargs: dict[str, Any] = {
                "persist": bool(args.get("persist", True)),
            }
            if "agentBridge" in args:
                conn_kwargs["agent_bridge"] = args["agentBridge"]
            if "agentCommand" in args:
                conn_kwargs["agent_command"] = args["agentCommand"]
            if "aiProvider" in args:
                conn_kwargs["ai_provider"] = args["aiProvider"]
            if "aiVoice" in args:
                conn_kwargs["ai_voice"] = args["aiVoice"]
            if "apiKey" in args:
                conn_kwargs["api_key"] = args["apiKey"]
            if "voiceApiUrl" in args:
                conn_kwargs["voice_api_url"] = args["voiceApiUrl"]
            if "allowOfflineFallback" in args:
                conn_kwargs["allow_offline_fallback"] = args["allowOfflineFallback"]
            return self.voice.connect(**conn_kwargs)
        if action == "resolve":
            return self.voice.resolve(
                utterance_id=args.get("id"),
                transcript=args.get("transcript"),
                intent=args.get("intent"),
                reply=args.get("reply"),
                speak=args.get("speak"),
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
