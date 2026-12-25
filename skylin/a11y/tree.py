"""AT-SPI2 tree inspection, /proc enrichment, window management, and live a11y activation."""

from __future__ import annotations

import os
import shutil
import subprocess
import warnings
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

try:
    import gi

    gi.require_version("Atspi", "2.0")
    gi.require_version("Gio", "2.0")
    gi.require_version("GLib", "2.0")
    from gi.repository import Atspi, Gio, GLib
except Exception as exc:  # pragma: no cover - runtime check
    Atspi = None
    Gio = None
    GLib = None
    _ATSPI_IMPORT_ERROR = exc
else:
    _ATSPI_IMPORT_ERROR = None


CHROMIUM_ELECTRON_TOKENS: tuple[str, ...] = (
    "chrome",
    "chromium",
    "brave",
    "msedge",
    "microsoft-edge",
    "vivaldi",
    "opera",
    "discord",
    "slack",
    "spotify",
    "obsidian",
    "notion",
    "postman",
    "electron",
    "vscode",
    "visual studio code",
    "codium",
    "cursor",
    "element-desktop",
    "signal-desktop",
    "teams-for-linux",
)

CHROMIUM_ELECTRON_BASENAMES: set[str] = {
    "code",
    "code-insiders",
    "codium",
    "cursor",
    "chrome",
    "google-chrome",
    "google-chrome-stable",
    "chromium",
    "chromium-browser",
    "brave",
    "brave-browser",
    "microsoft-edge",
    "msedge",
    "vivaldi",
    "opera",
    "discord",
    "slack",
    "spotify",
    "obsidian",
    "postman",
    "electron",
}


def is_atspi_available() -> bool:
    return Atspi is not None


def get_dbus_a11y_status() -> dict[str, Any]:
    """Read org.a11y.Status properties from org.a11y.Bus."""
    if Gio is None or GLib is None:
        return {"available": False, "error": str(_ATSPI_IMPORT_ERROR)}
    try:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        res = bus.call_sync(
            "org.a11y.Bus",
            "/org/a11y/bus",
            "org.freedesktop.DBus.Properties",
            "GetAll",
            GLib.Variant("(s)", ("org.a11y.Status",)),
            None,
            Gio.DBusCallFlags.NONE,
            3000,
            None,
        )
        props = res.unpack()[0]
        return {
            "available": True,
            "isEnabled": bool(props.get("IsEnabled", False)),
            "screenReaderEnabled": bool(props.get("ScreenReaderEnabled", False)),
        }
    except Exception as exc:
        return {"available": False, "error": str(exc)}


def enable_dbus_a11y_status(enable: bool = True, screen_reader: bool = True) -> dict[str, Any]:
    """Set org.a11y.Status properties on org.a11y.Bus without launching Orca."""
    if Gio is None or GLib is None:
        return {"ok": False, "error": str(_ATSPI_IMPORT_ERROR)}
    try:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        for prop, val in (("IsEnabled", bool(enable)), ("ScreenReaderEnabled", bool(screen_reader))):
            bus.call_sync(
                "org.a11y.Bus",
                "/org/a11y/bus",
                "org.freedesktop.DBus.Properties",
                "Set",
                GLib.Variant("(ssv)", ("org.a11y.Status", prop, GLib.Variant("b", val))),
                None,
                Gio.DBusCallFlags.NONE,
                3000,
                None,
            )
        status = get_dbus_a11y_status()
        status["ok"] = True
        return status
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def read_proc_info(pid: int) -> dict[str, str]:
    """Safely read /proc/<pid>/exe and /proc/<pid>/cmdline for OS-level app identification."""
    info = {"exe": "", "cmdline": ""}
    if pid <= 0:
        return info
    proc_dir = Path(f"/proc/{pid}")
    try:
        exe = os.readlink(proc_dir / "exe")
        info["exe"] = exe
    except OSError:
        pass
    try:
        raw = (proc_dir / "cmdline").read_bytes()
        parts = [p.decode("utf-8", errors="replace") for p in raw.split(b"\x00") if p]
        info["cmdline"] = " ".join(parts)[:240]
    except OSError:
        pass
    return info


def is_chromium_or_electron(name: str, exe: str = "", cmdline: str = "") -> bool:
    """Return True if an app name, executable, or cmdline matches Chromium/Electron."""
    if exe:
        base = os.path.basename(exe).lower()
        if base in CHROMIUM_ELECTRON_BASENAMES:
            return True
    name_low = (name or "").strip().lower()
    if name_low in CHROMIUM_ELECTRON_BASENAMES:
        return True
    haystack = " ".join((name_low, (exe or "").lower(), (cmdline or "").lower()))
    return any(tok in haystack for tok in CHROMIUM_ELECTRON_TOKENS)


@dataclass
class WindowInfo:
    id: str
    app: str
    title: str
    pid: int
    role: str
    active: bool
    exe: str = ""
    cmdline: str = ""
    extents: tuple[int, int, int, int] | None = None
    accessible: Any = field(default=None, repr=False)
    app_accessible: Any = field(default=None, repr=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "app": self.app,
            "title": self.title,
            "pid": self.pid,
            "role": self.role,
            "active": self.active,
            "exe": self.exe,
            "cmdline": self.cmdline,
            "extents": list(self.extents) if self.extents else None,
        }


def _safe_extents(node: Any) -> tuple[int, int, int, int] | None:
    try:
        comp = node.get_component_iface() if hasattr(node, "get_component_iface") else None
        if comp is None:
            return None
        coord_type = Atspi.CoordType.SCREEN if Atspi is not None else 0
        ext = comp.get_extents(coord_type)
        x, y, w, h = int(ext.x), int(ext.y), int(ext.width), int(ext.height)
        if x <= -100000 or y <= -100000 or w <= 0 or h <= 0:
            return None
        return (x, y, w, h)
    except Exception:
        return None


def _safe_states(node: Any) -> set[str]:
    states: set[str] = set()
    try:
        ss = node.get_state_set()
        if ss is None:
            return states
        if hasattr(ss, "get_states"):
            for st in ss.get_states():
                nick = getattr(st, "value_nick", None)
                if nick:
                    states.add(str(nick).lower())
                elif hasattr(st, "value_name"):
                    states.add(str(st.value_name).replace("ATSPI_STATE_", "").replace("_", "-").lower())
                else:
                    states.add(str(st).lower())
    except Exception:
        pass
    return states


def _safe_actions(node: Any) -> list[str]:
    actions: list[str] = []
    try:
        act = node.get_action_iface() if hasattr(node, "get_action_iface") else None
        if act is None:
            return actions
        n = int(act.get_n_actions())
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            for i in range(n):
                if hasattr(act, "get_name"):
                    name = act.get_name(i)
                elif hasattr(act, "get_action_name"):
                    name = act.get_action_name(i)
                else:
                    name = ""
                if name:
                    actions.append(str(name))
    except Exception:
        pass
    return actions


def _safe_text(node: Any, role: str) -> str | None:
    if role == "password text":
        return "[redacted]"
    try:
        ti = node.get_text_iface() if hasattr(node, "get_text_iface") else None
        if ti is not None:
            count = int(ti.get_character_count())
            if count > 0:
                text = ti.get_text(0, min(count, 200))
                if text:
                    return str(text).replace("\n", " ").strip()
    except Exception:
        pass
    try:
        vi = node.get_value_iface() if hasattr(node, "get_value_iface") else None
        if vi is not None:
            val = vi.get_current_value()
            if val is not None:
                return str(val)
    except Exception:
        pass
    return None


def extract_node_info(node: Any) -> dict[str, Any]:
    """Safely extract structured accessibility metadata from an AT-SPI2 or mock node."""
    # Fast path for duck-typed test mocks
    if hasattr(node, "to_node_info") and callable(node.to_node_info):
        return node.to_node_info()

    role = ""
    name = ""
    desc = ""
    try:
        role = str(node.get_role_name() or "").lower()
    except Exception:
        pass
    try:
        name = str(node.get_name() or "").strip()
    except Exception:
        pass
    try:
        desc = str(node.get_description() or "").strip()
    except Exception:
        pass

    states = _safe_states(node)
    actions = _safe_actions(node)
    extents = _safe_extents(node)
    text = _safe_text(node, role)

    editable = False
    try:
        editable = bool(node.get_editable_text_iface())
    except Exception:
        pass

    return {
        "role": role,
        "name": name,
        "description": desc,
        "states": states,
        "actions": actions,
        "text": text,
        "extents": extents,
        "editable": editable,
    }


def list_apps() -> list[dict[str, Any]]:
    """Return summary of applications currently registered on AT-SPI2."""
    if Atspi is None:
        return []
    apps: list[dict[str, Any]] = []
    try:
        desktop = Atspi.get_desktop(0)
        count = int(desktop.get_child_count())
        for i in range(count):
            app = desktop.get_child_at_index(i)
            if not app:
                continue
            try:
                pid = int(app.get_process_id())
                name = str(app.get_name() or "")
                n_children = int(app.get_child_count())
            except Exception:
                continue
            apps.append({"name": name, "pid": pid, "windows": n_children})
    except Exception:
        pass
    return apps


def list_windows() -> list[WindowInfo]:
    """Enumerate visible top-level windows enriched with /proc/<pid> metadata."""
    if Atspi is None:
        return []
    windows: list[WindowInfo] = []
    try:
        desktop = Atspi.get_desktop(0)
        app_count = int(desktop.get_child_count())
    except Exception:
        return []

    idx = 1
    for i in range(app_count):
        app = desktop.get_child_at_index(i)
        if not app:
            continue
        try:
            app_name = str(app.get_name() or "")
            pid = int(app.get_process_id())
            frame_count = int(app.get_child_count())
        except Exception:
            continue

        proc_info = read_proc_info(pid)
        for j in range(frame_count):
            frame = app.get_child_at_index(j)
            if not frame:
                continue
            try:
                role = str(frame.get_role_name() or "").lower()
                title = str(frame.get_name() or "").strip()
            except Exception:
                continue
            if role not in ("frame", "window", "dialog", "alert", "file chooser"):
                continue
            ext = _safe_extents(frame)
            states = _safe_states(frame)
            # Filter unnamed ghost frames with tiny/missing geometry
            if not title and (ext is None or ext[2] < 50 or ext[3] < 50):
                continue
            if not title and app_name.lower() in ("google chrome", "chromium") and ext and ext[3] < 200:
                continue
            active = "active" in states or "focused" in states
            windows.append(
                WindowInfo(
                    id=f"w{idx}",
                    app=app_name,
                    title=title,
                    pid=pid,
                    role=role,
                    active=active,
                    exe=proc_info["exe"],
                    cmdline=proc_info["cmdline"],
                    extents=ext,
                    accessible=frame,
                    app_accessible=app,
                )
            )
            idx += 1
    return windows


def resolve_window(
    query: str | None = None,
    windows: list[WindowInfo] | None = None,
) -> WindowInfo | None:
    """Resolve a window handle ('w1'), app name, or title substring."""
    wins = windows if windows is not None else list_windows()
    if not wins:
        return None
    if not query:
        for w in wins:
            if w.active and w.app.lower() != "gnome-shell":
                return w
        for w in wins:
            if w.app.lower() not in ("gnome-shell", "gjs"):
                return w
        return wins[0]

    q = query.strip()
    q_low = q.lower()
    for w in wins:
        if w.id.lower() == q_low:
            return w
    for w in wins:
        if w.app.lower() == q_low:
            return w
    for w in wins:
        if q_low in w.title.lower():
            return w
    for w in wins:
        if q_low in w.app.lower():
            return w
    return None


def wake_up_accessible_tree(app: Any, frame: Any) -> bool:
    """Trigger lazy Chromium/Electron AT-SPI2 bridge activation without Orca."""
    woke = False
    for node in (app, frame):
        if node is None:
            continue
        try:
            if hasattr(node, "get_attributes"):
                _ = node.get_attributes()
                woke = True
        except Exception:
            pass
        try:
            if hasattr(node, "get_relation_set"):
                _ = node.get_relation_set()
                woke = True
        except Exception:
            pass
    return woke


def perform_node_action(
    node: Any,
    preferred: tuple[str, ...] = (
        "click",
        "press",
        "activate",
        "dodefault",
        "toggle",
        "open",
        "jump",
        "select",
    ),
) -> tuple[bool, str | None]:
    """Invoke the best AT-SPI2 Action on a node."""
    if hasattr(node, "perform_action") and callable(node.perform_action):
        return node.perform_action(preferred)
    try:
        act = node.get_action_iface()
        if act is None:
            return False, None
        n = int(act.get_n_actions())
        if n <= 0:
            return False, None
        names: list[tuple[int, str]] = []
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            for i in range(n):
                if hasattr(act, "get_name"):
                    name = str(act.get_name(i) or "")
                elif hasattr(act, "get_action_name"):
                    name = str(act.get_action_name(i) or "")
                else:
                    name = ""
                names.append((i, name))
        for pref in preferred:
            for idx, name in names:
                if name.lower() == pref:
                    if act.do_action(idx):
                        return True, name
        # Fallback to first available action if it isn't context-menu only
        for idx, name in names:
            if name.lower() != "showcontextmenu":
                if act.do_action(idx):
                    return True, name or f"action#{idx}"
    except Exception:
        return False, None
    return False, None


def grab_node_focus(node: Any) -> bool:
    """Attempt to focus an accessible node via AT-SPI2 Component interface."""
    if hasattr(node, "grab_focus") and callable(node.grab_focus):
        return bool(node.grab_focus())
    try:
        comp = node.get_component_iface()
        if comp is not None:
            return bool(comp.grab_focus())
    except Exception:
        pass
    return False


def set_node_text(node: Any, text: str) -> bool:
    """Set text via AT-SPI2 EditableText when available."""
    if hasattr(node, "set_text") and callable(node.set_text):
        return bool(node.set_text(text))
    try:
        et = node.get_editable_text_iface()
        if et is None:
            return False
        return bool(et.set_text_contents(text))
    except Exception:
        return False


def focus_window(win: WindowInfo, session_type: str = "wayland") -> bool:
    """Focus a window via AT-SPI2 grab_focus, frame action, or wmctrl (X11)."""
    if win.accessible is not None:
        if grab_node_focus(win.accessible):
            return True
        ok, _ = perform_node_action(win.accessible, ("activate", "raise", "dodefault"))
        if ok:
            return True
    if session_type == "x11" and shutil.which("wmctrl") and win.title:
        proc = subprocess.run(
            ["wmctrl", "-a", win.title],
            capture_output=True,
            text=True,
            timeout=5,
        )
        return proc.returncode == 0
    return False


def window_action(win: WindowInfo, action: str, session_type: str = "wayland") -> bool:
    """Execute focus, close, minimize, or maximize on a window."""
    act = action.lower()
    if act == "focus":
        return focus_window(win, session_type=session_type)

    action_aliases = {
        "close": ("window.close", "close"),
        "minimize": ("window.minimize", "minimize", "iconify"),
        "maximize": ("window.toggle-maximized", "window.maximize", "maximize"),
    }
    if act in action_aliases and win.accessible is not None:
        ok, _ = perform_node_action(win.accessible, action_aliases[act])
        if ok:
            return True
        # Search direct child header-bar buttons for Close/Minimize/Maximize
        target_names = set(action_aliases[act])
        stack = [win.accessible]
        visited = 0
        while stack and visited < 80:
            node = stack.pop(0)
            visited += 1
            info = extract_node_info(node)
            if info["role"] in ("push button", "button") and info["name"].lower() in target_names:
                ok, _ = perform_node_action(node)
                if ok:
                    return True
            try:
                count = int(node.get_child_count())
                for c in range(min(count, 20)):
                    ch = node.get_child_at_index(c)
                    if ch is not None:
                        stack.append(ch)
            except Exception:
                continue

    if session_type == "x11" and shutil.which("wmctrl") and win.title:
        if act == "close":
            return subprocess.run(["wmctrl", "-c", win.title], capture_output=True, timeout=5).returncode == 0
        if act == "maximize":
            return (
                subprocess.run(
                    ["wmctrl", "-r", win.title, "-b", "toggle,maximized_vert,maximized_horz"],
                    capture_output=True,
                    timeout=5,
                ).returncode
                == 0
            )
    return False
