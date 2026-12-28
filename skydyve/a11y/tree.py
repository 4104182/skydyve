"""AT-SPI2 tree inspection, /proc enrichment, window management, and live a11y activation."""

from __future__ import annotations

import os
import shutil
import subprocess
import time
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


def enable_dbus_a11y_status(enable: bool = True) -> dict[str, Any]:
    """Set org.a11y.Status.IsEnabled on org.a11y.Bus without toggling ScreenReaderEnabled."""
    if Gio is None or GLib is None:
        return {"ok": False, "error": str(_ATSPI_IMPORT_ERROR)}
    try:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        bus.call_sync(
            "org.a11y.Bus",
            "/org/a11y/bus",
            "org.freedesktop.DBus.Properties",
            "Set",
            GLib.Variant("(ssv)", ("org.a11y.Status", "IsEnabled", GLib.Variant("b", bool(enable)))),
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
    stack_index: int | None = None
    occluded: bool = False
    focused: bool | None = None
    minimized: bool = False
    workspace: int | None = None
    wm_id: str | None = None
    wm_provider: str | None = None
    stack_known: bool = False
    stable_seq: int | None = None
    atspi_key: str = ""
    hidden_workspace: bool = False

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
            "stackIndex": self.stack_index,
            "occluded": self.occluded,
            "focused": bool(self.focused if self.focused is not None else self.active),
            "focusedByUser": bool(self.focused if self.focused is not None else self.active),
            "minimized": self.minimized,
            "workspace": self.workspace,
            "rect": list(self.extents) if self.extents else None,
            "wmId": self.wm_id,
            "wmProvider": self.wm_provider,
            "stableSeq": self.stable_seq,
            "stackKnown": self.stack_known,
            "hiddenWorkspace": bool(self.hidden_workspace),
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


def _enable_app_cache(app: Any) -> None:
    """Enable libatspi property caching so tree walks batch D-Bus IPC via Cache.GetItems."""
    if Atspi is None or app is None or not hasattr(app, "set_cache_mask"):
        return
    try:
        app.set_cache_mask(Atspi.Cache.ALL)
    except Exception:
        pass


def _safe_interfaces(node: Any) -> set[str] | None:
    """Return implemented AT-SPI2 interface names when exposed, else None."""
    if not hasattr(node, "get_interfaces"):
        return None
    try:
        raw = node.get_interfaces()
        if raw is None:
            return None
        return {str(i) for i in raw}
    except Exception:
        return None


def _is_showing_fast(node: Any) -> bool | None:
    """Fast check for ATSPI_STATE_SHOWING using StateSet.contains (no full state enum)."""
    if Atspi is None:
        return None
    try:
        ss = node.get_state_set()
        if ss is None:
            return False
        if hasattr(ss, "contains"):
            return bool(ss.contains(Atspi.StateType.SHOWING))
    except Exception:
        return None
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


def _action_name_at(act: Any, index: int) -> str:
    """Read an AT-SPI Action name across GI/pyatspi/mock bindings.

    GI wraps Atspi.Action on Atspi.Accessible, whose ``get_name()`` takes no
    arguments and is *not* the action name; prefer ``get_action_name(index)``.
    """
    for attr in ("get_action_name", "get_name"):
        fn = getattr(act, attr, None)
        if not callable(fn):
            continue
        try:
            name = fn(int(index))
        except TypeError:
            continue
        except Exception:
            return ""
        if name is not None:
            return str(name)
    return ""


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
                name = _action_name_at(act, i)
                if name:
                    actions.append(name)
    except Exception:
        pass
    return actions


def _text_counts(node: Any) -> int | None:
    """Read AT-SPI2 character count across GI/pyatspi/mock bindings."""
    for obj in (_text_iface(node), node):
        fn = getattr(obj, "get_character_count", None)
        if callable(fn):
            try:
                return int(fn())
            except TypeError:
                continue
            except Exception:
                return None
    if Atspi is not None:
        try:
            return int(Atspi.Text.get_character_count(node))
        except Exception:
            pass
    return None


def _text_contents(node: Any, start: int = 0, end: int | None = None) -> str | None:
    """Read AT-SPI2 text, handling GI's unbound Text interface methods.

    In GI, ``node.get_text(start, end)`` raises TypeError even though
    ``node.get_text_iface()`` returns the node itself; the working calls are
    ``Atspi.Text.get_text(node, start, end)`` and friends.
    """
    if end is None:
        end = _text_counts(node)
        if end is None:
            return None
    for obj in (_text_iface(node), node):
        fn = getattr(obj, "get_text", None)
        if callable(fn):
            try:
                return fn(int(start), int(end))
            except TypeError:
                continue
            except Exception:
                return None
    if Atspi is not None:
        try:
            return Atspi.Text.get_text(node, int(start), int(end))
        except Exception:
            pass
    return None


def _text_n_selections(node: Any) -> int:
    for obj in (_text_iface(node), node):
        fn = getattr(obj, "get_n_selections", None)
        if callable(fn):
            try:
                return int(fn())
            except TypeError:
                continue
            except Exception:
                return 0
    if Atspi is not None:
        try:
            return int(Atspi.Text.get_n_selections(node))
        except Exception:
            pass
    return 0


def _text_get_selection(node: Any, index: int = 0) -> Any:
    for obj in (_text_iface(node), node):
        fn = getattr(obj, "get_selection", None)
        if callable(fn):
            try:
                return fn(int(index))
            except TypeError:
                continue
            except Exception:
                return None
    if Atspi is not None:
        try:
            return Atspi.Text.get_selection(node, int(index))
        except Exception:
            pass
    return None


def _text_caret_offset(node: Any) -> int | None:
    for obj in (_text_iface(node), node):
        fn = getattr(obj, "get_caret_offset", None)
        if callable(fn):
            try:
                return int(fn())
            except TypeError:
                continue
            except Exception:
                return None
    if Atspi is not None:
        try:
            return int(Atspi.Text.get_caret_offset(node))
        except Exception:
            pass
    return None


def _text_set_caret_offset(node: Any, offset: int) -> bool:
    for obj in (_text_iface(node), node):
        fn = getattr(obj, "set_caret_offset", None)
        if callable(fn):
            try:
                if bool(fn(int(offset))):
                    return True
            except TypeError:
                continue
            except Exception:
                return False
    if Atspi is not None:
        try:
            return bool(Atspi.Text.set_caret_offset(node, int(offset)))
        except Exception:
            pass
    return False


def _text_set_selection(node: Any, index: int, start: int, end: int) -> bool:
    for obj in (_text_iface(node), node):
        fn = getattr(obj, "set_selection", None)
        if callable(fn):
            try:
                if bool(fn(int(index), int(start), int(end))):
                    return True
            except TypeError:
                continue
            except Exception:
                break
    if Atspi is not None:
        try:
            return bool(Atspi.Text.set_selection(node, int(index), int(start), int(end)))
        except Exception:
            pass
    return False


def _safe_text(node: Any, role: str) -> str | None:
    if role == "password text":
        return "[redacted]"
    try:
        count = _text_counts(node)
        if count is not None and count > 0:
            text = _text_contents(node, 0, min(count, 200))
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


_LAYOUT_ONLY_ROLES: set[str] = {
    "filler",
    "panel",
    "section",
    "scroll pane",
    "viewport",
    "split pane",
    "layered pane",
    "root pane",
    "grouping",
    "redundant object",
    "internal frame",
    "separator",
    "image",
    "icon",
}

_TEXT_VALUE_ROLES: set[str] = {
    "entry",
    "text",
    "password text",
    "spin button",
    "slider",
    "combo box",
    "label",
    "paragraph",
    "document web",
    "document frame",
    "terminal",
    "heading",
    "status bar",
    "alert",
    "notification",
    "progress bar",
    "level bar",
    "scroll bar",
}

_EDITABLE_ROLES: set[str] = {
    "entry",
    "text",
    "password text",
    "spin button",
    "document web",
    "document frame",
    "paragraph",
    "combo box",
    "terminal",
}

_DBUS_IGNORED_PREFIXES: tuple[str, ...] = (
    ":",
    "org.freedesktop.DBus",
    "org.freedesktop.portal.",
    "org.gnome.Shell",
    "org.a11y.",
)


def extract_node_info(
    node: Any,
    *,
    skip_hidden: bool = False,
    need_extents: bool = False,
    interactive_only: bool = False,
) -> dict[str, Any]:
    """Safely extract structured accessibility metadata from an AT-SPI2 or mock node."""
    # Fast path for duck-typed test mocks
    if hasattr(node, "to_node_info") and callable(node.to_node_info):
        return node.to_node_info()

    # Check ATSPI_STATE_SHOWING first so hidden/collapsed subtrees skip all remaining D-Bus calls.
    if skip_hidden:
        showing = _is_showing_fast(node)
        if showing is False:
            return {
                "role": "",
                "name": "",
                "description": "",
                "states": set(),
                "actions": [],
                "text": None,
                "extents": None,
                "editable": False,
            }

    states = _safe_states(node)
    if skip_hidden and "showing" not in states:
        return {
            "role": "",
            "name": "",
            "description": "",
            "states": states,
            "actions": [],
            "text": None,
            "extents": None,
            "editable": False,
        }

    role = ""
    name = ""
    try:
        role = str(node.get_role_name() or "").lower()
    except Exception:
        pass
    try:
        name = str(node.get_name() or "").strip()
    except Exception:
        pass

    ifaces = _safe_interfaces(node)
    if ifaces is not None:
        actions = _safe_actions(node) if "Action" in ifaces else []
        extents = _safe_extents(node) if (need_extents and "Component" in ifaces and (role not in _LAYOUT_ONLY_ROLES or actions)) else None
        want_text = role in _TEXT_VALUE_ROLES and (not interactive_only or role in _EDITABLE_ROLES or role in ("slider", "spin button"))
        text = _safe_text(node, role) if (want_text and ("Text" in ifaces or "Value" in ifaces)) else None
        editable = False
        if role in _EDITABLE_ROLES and "EditableText" in ifaces:
            try:
                editable = bool(node.get_editable_text_iface())
            except Exception:
                pass
    else:
        actions = [] if role in _LAYOUT_ONLY_ROLES else _safe_actions(node)
        extents = _safe_extents(node) if (need_extents and (role not in _LAYOUT_ONLY_ROLES or actions)) else None
        want_text = role in _TEXT_VALUE_ROLES and (not interactive_only or role in _EDITABLE_ROLES or role in ("slider", "spin button"))
        text = _safe_text(node, role) if want_text else None
        editable = False
        if role in _EDITABLE_ROLES:
            try:
                editable = bool(node.get_editable_text_iface())
            except Exception:
                pass

    return {
        "role": role,
        "name": name,
        "description": "",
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


def _rects_overlap(
    a: tuple[int, int, int, int] | None,
    b: tuple[int, int, int, int] | None,
) -> bool:
    if not a or not b:
        return False
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    return ax < bx + bw and bx < ax + aw and ay < by + bh and by < ay + ah


def _atspi_key(pid: int, role: str, title: str, frame_index: int) -> str:
    return f"{pid}:{role}:{title}:{frame_index}"


def _enumerate_atspi_windows() -> tuple[list[WindowInfo], int]:
    if Atspi is None:
        return [], 0
    windows: list[WindowInfo] = []
    try:
        desktop = Atspi.get_desktop(0)
        app_count = int(desktop.get_child_count())
    except Exception:
        return [], 0

    apps_seen = 0
    for i in range(app_count):
        app = desktop.get_child_at_index(i)
        if not app:
            continue
        _enable_app_cache(app)
        try:
            app_name = str(app.get_name() or "")
            pid = int(app.get_process_id())
            frame_count = int(app.get_child_count())
        except Exception:
            continue
        apps_seen += 1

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
                    id="",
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
                    focused=active,
                    atspi_key=_atspi_key(pid, role, title, j),
                )
            )
    return windows, apps_seen


def _merge_wm_windows(
    atspi_wins: list[WindowInfo],
    wm_windows: list[Any],
) -> list[WindowInfo]:
    """Merge compositor/EWMH window records with AT-SPI frames."""
    remaining = list(atspi_wins)
    merged: list[WindowInfo] = []
    for wm in wm_windows:
        match: WindowInfo | None = None
        wm_pid = int(getattr(wm, "pid", 0) or 0)
        wm_title = str(getattr(wm, "title", "") or "").strip().lower()
        wm_rect = getattr(wm, "rect", None)
        # Pass 1: pid + title match
        for cand in remaining:
            if wm_pid and cand.pid == wm_pid:
                ctitle = (cand.title or "").strip().lower()
                if wm_title and ctitle and (wm_title == ctitle or wm_title in ctitle or ctitle in wm_title):
                    match = cand
                    break
        # Pass 2: pid + rect overlap
        if match is None and wm_pid:
            for cand in remaining:
                if cand.pid == wm_pid and _rects_overlap(cand.extents, wm_rect):
                    match = cand
                    break
        # Pass 3: pid only (single-frame apps) or title+rect overlap
        if match is None and wm_pid:
            pid_cands = [c for c in remaining if c.pid == wm_pid]
            if len(pid_cands) == 1:
                match = pid_cands[0]
        if match is None and wm_title:
            for cand in remaining:
                ctitle = (cand.title or "").strip().lower()
                if ctitle and (wm_title == ctitle or wm_title in ctitle or ctitle in wm_title) and _rects_overlap(cand.extents, wm_rect):
                    match = cand
                    break
        if match is not None:
            remaining.remove(match)
            target = match
        else:
            target = WindowInfo(
                id="",
                app=str(getattr(wm, "app", "") or ""),
                title=str(getattr(wm, "title", "") or ""),
                pid=wm_pid,
                role="window",
                active=bool(getattr(wm, "focused", False)),
                exe="",
                cmdline="",
                extents=wm_rect,
                accessible=None,
                app_accessible=None,
            )
        target.wm_id = str(getattr(wm, "wm_id", "") or "") or None
        target.wm_provider = str(getattr(wm, "provider", "") or "") or None
        target.stable_seq = getattr(wm, "stable_seq", None)
        target.stack_index = getattr(wm, "stack_index", None)
        target.focused = bool(getattr(wm, "focused", False))
        target.active = target.focused
        target.minimized = bool(getattr(wm, "minimized", False))
        target.workspace = getattr(wm, "workspace", None)
        target.stack_known = target.stack_index is not None
        if wm_rect and not target.extents:
            target.extents = wm_rect
        if not target.title:
            target.title = str(getattr(wm, "title", "") or "")
        if not target.app:
            target.app = str(getattr(wm, "app", "") or "")
        merged.append(target)
    # Remaining AT-SPI windows (no WM match)
    for cand in remaining:
        cand.stack_known = False
        cand.occluded = False
        merged.append(cand)
    return merged


def _apply_occlusion(windows: list[WindowInfo]) -> None:
    known = [w for w in windows if w.stack_known and w.stack_index is not None]
    for w in windows:
        if not w.stack_known or w.stack_index is None or w.minimized:
            w.occluded = False
            continue
        occluded = False
        for other in known:
            if other is w or other.minimized or other.stack_index is None:
                continue
            if other.stack_index < w.stack_index and _rects_overlap(w.extents, other.extents):
                occluded = True
                break
        w.occluded = occluded


def list_windows_and_app_count(
    wm_provider: Any = None,
    registry: Any = None,
    *,
    include_workspace: bool = False,
) -> tuple[list[WindowInfo], int]:
    """Enumerate visible top-level windows and AT-SPI2 app count in a single pass.

    When ``wm_provider`` is supplied, EWMH/compositor data is merged in (stack order,
    focus, geometry, minimize/workspace). When ``registry`` is supplied, ids are
    allocated from :class:`StableWindowRegistry` and remain stable across churn.
    """
    atspi_wins, apps_seen = _enumerate_atspi_windows()
    wm_list: list[Any] = []
    if wm_provider is not None:
        try:
            if wm_provider.available():
                wm_list = list(wm_provider.list_windows())
        except Exception:
            wm_list = []
    windows = _merge_wm_windows(atspi_wins, wm_list) if wm_list else atspi_wins
    if wm_list:
        _apply_occlusion(windows)
    elif windows:
        for w in windows:
            w.stack_known = False
            w.occluded = False

    if registry is not None:
        for w in windows:
            if w.wm_id and w.wm_provider:
                rec = registry.resolve_or_create(
                    provider=w.wm_provider,
                    wm_id=w.wm_id,
                    stable_seq=w.stable_seq,
                    pid=w.pid,
                    app=w.app,
                    title=w.title,
                )
                # Attach stable AT-SPI key for later merges when WM data is absent
                if w.atspi_key and not rec.atspi_key:
                    registry.update(rec.id, atspi_key=w.atspi_key)
            else:
                rec = registry.resolve_or_create(
                    atspi_key=w.atspi_key or f"{w.pid}:{w.role}:{w.title}",
                    pid=w.pid,
                    app=w.app,
                    title=w.title,
                )
                if w.atspi_key and not rec.atspi_key:
                    registry.update(rec.id, atspi_key=w.atspi_key)
            w.id = rec.id
    else:
        for idx, w in enumerate(windows, 1):
            w.id = f"w{idx}"
    return windows, apps_seen


def list_windows(wm_provider: Any = None, registry: Any = None) -> list[WindowInfo]:
    """Enumerate visible top-level windows enriched with /proc/<pid> metadata."""
    wins, _ = list_windows_and_app_count(wm_provider=wm_provider, registry=registry)
    return wins


def resolve_window(
    query: str | None = None,
    windows: list[WindowInfo] | None = None,
    *,
    target_id: str | None = None,
) -> WindowInfo | None:
    """Resolve a window handle ('w1'), app name, or title substring.

    Never falls back to the currently active window: when ``query`` is omitted,
    only ``target_id`` (the session-bound target) is resolved.
    """
    wins = windows if windows is not None else list_windows()
    if not wins:
        return None
    if not query:
        if not target_id:
            return None
        tid = str(target_id).strip().lower()
        for w in wins:
            if w.id.lower() == tid:
                return w
        return None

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
    try:
        if hasattr(node, "perform_action") and callable(node.perform_action):
            return node.perform_action(preferred)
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
                names.append((i, _action_name_at(act, i)))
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


def grab_node_focus(node: Any, *, allow_raise: bool = False) -> bool:
    """Attempt to focus an accessible node via AT-SPI2 Component interface.

    Focus changes are refused unless the caller explicitly allows them (after
    the placement/raise policy has been checked).
    """
    if not allow_raise:
        return False
    try:
        if hasattr(node, "grab_focus") and callable(node.grab_focus):
            return bool(node.grab_focus())
        comp = node.get_component_iface()
        if comp is not None:
            return bool(comp.grab_focus())
    except Exception:
        return False
    return False


def set_node_text(node: Any, text: str) -> bool:
    """Set text via AT-SPI2 EditableText when available."""
    try:
        if hasattr(node, "set_text") and callable(node.set_text):
            return bool(node.set_text(text))
        et = node.get_editable_text_iface()
        if et is None:
            return False
        return bool(et.set_text_contents(text))
    except Exception:
        return False


def _node_role(node: Any) -> str:
    try:
        if hasattr(node, "to_node_info"):
            return str((node.to_node_info() or {}).get("role") or "").lower()
        if hasattr(node, "get_role_name"):
            return str(node.get_role_name() or "").lower()
    except Exception:
        pass
    return ""


def node_action_names(node: Any) -> list[str]:
    """Return available AT-SPI2 action names without invoking anything."""
    if node is None:
        return []
    try:
        if hasattr(node, "actions") and isinstance(node.actions, list):
            return [str(a) for a in node.actions]
        if hasattr(node, "to_node_info"):
            acts = (node.to_node_info() or {}).get("actions")
            if isinstance(acts, list) and acts:
                return [str(a) for a in acts]
            if hasattr(node, "perform_action") and callable(node.perform_action):
                return ["perform_action"]
    except Exception:
        pass
    return _safe_actions(node)


def node_supports_actions(node: Any) -> bool:
    """True when a node exposes a deterministic AT-SPI2 Action path."""
    if node is None:
        return False
    if hasattr(node, "perform_action") and callable(node.perform_action):
        return True
    return bool(node_action_names(node))


def node_text_value(node: Any, *, redact_password: bool = True) -> str | None:
    """Read back a node's text/value via AT-SPI2 Text or Value (never focuses)."""
    if node is None:
        return None
    role = _node_role(node)
    try:
        if hasattr(node, "to_node_info"):
            info = node.to_node_info() or {}
            if "text" in info:
                val = info.get("text")
                if val is not None:
                    if redact_password and (role == "password text" or val == "[redacted]"):
                        return "[redacted]"
                    return str(val)
        if hasattr(node, "text") and isinstance(node.text, str):
            return "[redacted]" if redact_password and role == "password text" else node.text
    except Exception:
        pass
    try:
        count = _text_counts(node)
        if count is not None and count >= 0:
            text = _text_contents(node, 0, count)
            if text is not None:
                if redact_password and role == "password text":
                    return "[redacted]"
                return str(text)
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


def node_is_editable(node: Any) -> bool:
    """True when a node exposes AT-SPI2 EditableText and can be written without focus."""
    if node is None:
        return False
    try:
        if hasattr(node, "to_node_info"):
            info = node.to_node_info() or {}
            if bool(info.get("editable")):
                return True
        if hasattr(node, "editable") and bool(node.editable):
            return True
        if hasattr(node, "get_editable_text_iface"):
            et = node.get_editable_text_iface()
            if et is not None:
                return True
        if hasattr(node, "set_text") and callable(node.set_text):
            return True
        ifaces = _safe_interfaces(node)
        if ifaces is not None and "EditableText" in ifaces:
            return True
    except Exception:
        pass
    return False


def probe_atspi_capabilities(
    root: Any,
    *,
    max_nodes: int = 80,
    max_depth: int = 4,
) -> dict[str, bool]:
    """Bounded, no-focus probe for whether a window exposes AT-SPI actions/editable text.

    Used for per-window capability reporting in ``windows``/``context``/``status``.
    Never invokes actions, grabs focus, or mutates state.
    """
    out = {"actions": False, "editable": False}
    if root is None:
        return out
    try:
        if node_supports_actions(root):
            out["actions"] = True
        if node_is_editable(root):
            out["editable"] = True
    except Exception:
        pass
    if out["actions"] and out["editable"]:
        return out
    stack: list[tuple[Any, int]] = [(root, 0)]
    visited = 0
    while stack and visited < max_nodes:
        node, depth = stack.pop(0)
        visited += 1
        try:
            count = int(node.get_child_count())
        except Exception:
            continue
        for i in range(min(count, 30)):
            try:
                child = node.get_child_at_index(i)
            except Exception:
                continue
            if child is None:
                continue
            try:
                if not out["actions"] and node_supports_actions(child):
                    out["actions"] = True
                if not out["editable"] and node_is_editable(child):
                    out["editable"] = True
            except Exception:
                pass
            if out["actions"] and out["editable"]:
                return out
            if depth + 1 < max_depth:
                stack.append((child, depth + 1))
    return out


def _editable_iface(node: Any) -> Any:
    try:
        if hasattr(node, "get_editable_text_iface"):
            return node.get_editable_text_iface()
    except Exception:
        pass
    return None


def _text_iface(node: Any) -> Any:
    try:
        if hasattr(node, "get_text_iface"):
            return node.get_text_iface()
    except Exception:
        pass
    return None


def node_text_selection(node: Any) -> tuple[int, int] | None:
    """Return the current (start, end) selection/caret offset, or None if unavailable."""
    if node is None:
        return None
    try:
        if _text_n_selections(node) > 0:
            sel = _text_get_selection(node, 0)
            if sel is not None:
                return int(sel.start_offset), int(sel.end_offset)
        off = _text_caret_offset(node)
        if off is not None and off >= 0:
            return off, off
    except Exception:
        pass
    return None


def node_set_text_selection(node: Any, start: int, end: int) -> bool:
    """Set a text selection/caret range through AT-SPI2 Text (no focus grab)."""
    if node is None:
        return False
    try:
        if _text_iface(node) is None:
            return False
        if start == end:
            return _text_set_caret_offset(node, int(start))
        if _text_set_selection(node, 0, int(start), int(end)):
            return True
        for obj in (_text_iface(node), node):
            fn = getattr(obj, "add_selection", None)
            if callable(fn):
                try:
                    return bool(fn(int(start), int(end)))
                except TypeError:
                    continue
                except Exception:
                    break
        if Atspi is not None:
            return bool(Atspi.Text.add_selection(node, int(start), int(end)))
    except Exception:
        pass
    return False


def insert_node_text(node: Any, text: str, *, position: int | None = None) -> bool:
    """Insert literal text via AT-SPI2 EditableText.insert_text without focusing."""
    if node is None:
        return False
    try:
        et = _editable_iface(node)
        if et is not None and hasattr(et, "insert_text"):
            if position is None:
                position = int(_text_counts(node) or 0)
            return bool(et.insert_text(int(position), str(text), len(str(text))))
        if hasattr(node, "insert_text") and callable(node.insert_text):
            return bool(node.insert_text(str(text), position))
    except Exception:
        pass
    return False


def delete_node_text(node: Any, start: int, end: int) -> bool:
    """Delete a text range via AT-SPI2 EditableText.delete_text without focusing."""
    if node is None or end <= start:
        return False
    try:
        et = _editable_iface(node)
        if et is not None and hasattr(et, "delete_text"):
            return bool(et.delete_text(int(start), int(end)))
        if hasattr(node, "delete_text") and callable(node.delete_text):
            return bool(node.delete_text(int(start), int(end)))
    except Exception:
        pass
    return False


def set_node_text_verified(
    node: Any,
    text: str,
    *,
    clear: bool = True,
    paste: bool = False,
    sequential: bool = True,
    delay_ms: float = 20.0,
) -> dict[str, Any]:
    """Write an editable node without focus (sequentially by default) and verify via AT-SPI2 readback.

    Never calls ``grab_focus`` or synthesizes input. Returns a structured result
    with ``ok`` and ``verified`` so callers can fall back honestly.
    """
    if node is None or not node_is_editable(node):
        return {"ok": False, "verified": False, "reason": "editable-text-unsupported"}
    raw_text = str(text)
    existing = ""
    if not clear:
        existing_val = node_text_value(node, redact_password=False)
        existing = "" if existing_val is None else existing_val
    target_text = raw_text if clear else (existing + raw_text)
    role = _node_role(node)
    redact = role == "password text"
    applied = False
    sleep_s = max(0.0, float(delay_ms)) / 1000.0
    try:
        if sequential and not paste and len(raw_text) > 1:
            if clear:
                cleared = set_node_text(node, "")
                if cleared:
                    if insert_node_text(node, raw_text[0], position=0):
                        applied = True
                        for idx, ch in enumerate(raw_text[1:], start=1):
                            if sleep_s > 0:
                                time.sleep(sleep_s)
                            if not insert_node_text(node, ch, position=idx):
                                applied = False
                                break
                    else:
                        # Node exposes set_text only; step prefix-by-prefix sequentially.
                        applied = True
                        for idx in range(len(raw_text)):
                            if not set_node_text(node, raw_text[: idx + 1]):
                                applied = False
                                break
                            if sleep_s > 0 and idx + 1 < len(raw_text):
                                time.sleep(sleep_s)
                else:
                    applied = set_node_text(node, target_text)
            else:
                base_pos = _text_counts(node)
                if base_pos is not None and insert_node_text(node, raw_text[0], position=int(base_pos)):
                    applied = True
                    for idx, ch in enumerate(raw_text[1:], start=1):
                        if sleep_s > 0:
                            time.sleep(sleep_s)
                        if not insert_node_text(node, ch, position=int(base_pos) + idx):
                            applied = False
                            break
                else:
                    applied = True
                    for idx in range(len(raw_text)):
                        if not set_node_text(node, existing + raw_text[: idx + 1]):
                            applied = False
                            break
                        if sleep_s > 0 and idx + 1 < len(raw_text):
                            time.sleep(sleep_s)
        elif clear:
            applied = set_node_text(node, target_text)
        else:
            pos = _text_counts(node)
            if pos is not None and insert_node_text(node, raw_text, position=pos):
                applied = True
            else:
                applied = set_node_text(node, target_text)
    except Exception:
        applied = False
    if not applied:
        return {"ok": False, "verified": False, "reason": "editable-text-write-failed"}
    actual = node_text_value(node, redact_password=True)
    if actual is None:
        return {"ok": True, "verified": False, "reason": "readback-unavailable"}
    if redact:
        # Password values are redacted on readback; accept a successful write only
        # when the node exposes a redacted sentinel or a deterministic length.
        verified = actual == "[redacted]"
    else:
        verified = actual == target_text
    return {
        "ok": True,
        "verified": bool(verified),
        "value": actual if not redact else "[redacted]",
        "sequential": bool(sequential and not paste),
        "reason": None if verified else "readback-mismatch",
    }


def perform_node_action_verified(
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
) -> dict[str, Any]:
    """Invoke an AT-SPI2 Action and report deterministic acceptance + state evidence."""
    before_checked: bool | None = None
    try:
        if hasattr(node, "to_node_info"):
            st = set((node.to_node_info() or {}).get("states") or ())
            if "checked" in st:
                before_checked = True
            elif "checkable" in st or "checked" in st:
                before_checked = False
        if hasattr(node, "get_state_set"):
            states = _safe_states(node)
            if "checked" in states:
                before_checked = True
            elif "checked" in states:
                before_checked = False
    except Exception:
        before_checked = None
    ok, action_name = perform_node_action(node, preferred)
    verified = bool(ok)
    if ok and before_checked is not None:
        try:
            if hasattr(node, "to_node_info"):
                after_states = set((node.to_node_info() or {}).get("states") or ())
                verified = ("checked" in after_states) != before_checked
            elif hasattr(node, "get_state_set"):
                after_states = _safe_states(node)
                verified = ("checked" in after_states) != before_checked
        except Exception:
            pass
    return {"ok": bool(ok), "verified": verified, "action": action_name}


def select_node(node: Any, child_index: int | None = None) -> bool:
    """Select a child or this node via AT-SPI2 Selection interface (zero cursor)."""
    try:
        if hasattr(node, "select") and callable(node.select):
            return bool(node.select(child_index))
        if child_index is not None:
            sel = node.get_selection_iface() if hasattr(node, "get_selection_iface") else None
            if sel is None:
                return False
            return bool(sel.select_child(int(child_index)))
        parent = node.get_parent() if hasattr(node, "get_parent") else None
        if parent is not None:
            sel = parent.get_selection_iface() if hasattr(parent, "get_selection_iface") else None
            if sel is not None and hasattr(node, "get_index_in_parent"):
                idx = int(node.get_index_in_parent())
                if idx >= 0:
                    return bool(sel.select_child(idx))
    except Exception:
        return False
    return False


def set_node_value(node: Any, value: float) -> bool:
    """Set a numeric control value via AT-SPI2 Value interface (zero cursor)."""
    try:
        if hasattr(node, "set_value") and callable(node.set_value):
            return bool(node.set_value(float(value)))
        vi = node.get_value_iface() if hasattr(node, "get_value_iface") else None
        if vi is None:
            return False
        return bool(vi.set_current_value(float(value)))
    except Exception:
        return False


def scroll_node_into_view(node: Any) -> bool:
    """Scroll an accessible node into view via AT-SPI2 Component interface (zero cursor)."""
    try:
        if hasattr(node, "scroll_into_view") and callable(node.scroll_into_view):
            return bool(node.scroll_into_view())
        comp = node.get_component_iface() if hasattr(node, "get_component_iface") else None
        if comp is None or not hasattr(comp, "scroll_to"):
            return False
        scroll_type = getattr(Atspi.ScrollType, "ANYWHERE", 6) if Atspi is not None else 6
        return bool(comp.scroll_to(scroll_type))
    except Exception:
        return False


def scroll_node_into_view_verified(node: Any) -> dict[str, Any]:
    """Scroll an accessible node into view without focus and report verification."""
    before = _safe_extents(node) if node is not None else None
    states_before = _safe_states(node) if node is not None and Atspi is not None else set()
    ok = scroll_node_into_view(node)
    after = _safe_extents(node) if node is not None else None
    states_after = _safe_states(node) if node is not None and Atspi is not None else set()
    verified = bool(ok)
    if ok and before is not None and after is not None:
        verified = before != after or "showing" in states_after or "visible" in states_after
    elif ok and states_before:
        verified = "showing" in states_after or "visible" in states_after
    return {"ok": bool(ok), "verified": bool(verified)}


def _dbus_object_path_from_name(name: str) -> str:
    return "/" + name.replace(".", "/")


def _get_session_bus() -> Any:
    if Gio is None or GLib is None:
        return None
    return Gio.bus_get_sync(Gio.BusType.SESSION, None)


_DBUS_PID_CACHE: dict[int, tuple[float, list[str]]] = {}
_DBUS_PID_CACHE_TTL = 5.0


def invalidate_dbus_pid_cache(pid: int | None = None) -> None:
    """Invalidate cached session D-Bus service names for one PID or all PIDs."""
    if pid is None:
        _DBUS_PID_CACHE.clear()
    else:
        _DBUS_PID_CACHE.pop(pid, None)


def find_dbus_names_for_pid(pid: int) -> list[str]:
    """Find well-known session D-Bus service names owned by `pid` (cached for 5s)."""
    if pid <= 0 or Gio is None or GLib is None:
        return []
    now = time.monotonic()
    cached = _DBUS_PID_CACHE.get(pid)
    if cached is not None and (now - cached[0]) < _DBUS_PID_CACHE_TTL:
        return list(cached[1])
    matches: list[str] = []
    try:
        bus = _get_session_bus()
        res = bus.call_sync(
            "org.freedesktop.DBus",
            "/org/freedesktop/DBus",
            "org.freedesktop.DBus",
            "ListNames",
            None,
            None,
            Gio.DBusCallFlags.NONE,
            1500,
            None,
        )
        names = res.unpack()[0]
        for raw_name in names:
            name = str(raw_name)
            if any(name.startswith(pref) for pref in _DBUS_IGNORED_PREFIXES):
                continue
            try:
                owner_res = bus.call_sync(
                    "org.freedesktop.DBus",
                    "/org/freedesktop/DBus",
                    "org.freedesktop.DBus",
                    "GetConnectionUnixProcessID",
                    GLib.Variant("(s)", (name,)),
                    None,
                    Gio.DBusCallFlags.NONE,
                    1500,
                    None,
                )
                owner_pid = int(owner_res.unpack()[0])
                if owner_pid == pid:
                    matches.append(name)
            except Exception:
                continue
    except Exception:
        return []
    result = sorted(matches)
    _DBUS_PID_CACHE[pid] = (now, result)
    return list(result)


def _activate_dbus_application(pid: int) -> bool:
    """Ask a running app to focus/present itself via org.freedesktop.Application.Activate."""
    if pid <= 0 or Gio is None or GLib is None:
        return False
    names = find_dbus_names_for_pid(pid)
    if not names:
        return False
    try:
        bus = _get_session_bus()
    except Exception:
        return False
    for name in names:
        path = _dbus_object_path_from_name(name)
        try:
            bus.call_sync(
                name,
                path,
                "org.freedesktop.Application",
                "Activate",
                GLib.Variant("(a{sv})", ({},)),
                None,
                Gio.DBusCallFlags.NONE,
                1500,
                None,
            )
            return True
        except Exception:
            continue
    return False


def list_dbus_app_actions(pid: int) -> dict[str, Any]:
    """List background-safe org.gtk.Actions exposed by `pid` on app and window paths."""
    result: dict[str, Any] = {"pid": pid, "services": []}
    if pid <= 0 or Gio is None or GLib is None:
        return result
    names = find_dbus_names_for_pid(pid)
    if not names:
        return result
    try:
        bus = _get_session_bus()
    except Exception:
        return result
    for name in names:
        base_path = _dbus_object_path_from_name(name)
        app_actions: list[str] = []
        win_actions: dict[str, list[str]] = {}
        try:
            res = bus.call_sync(
                name,
                base_path,
                "org.gtk.Actions",
                "List",
                None,
                None,
                Gio.DBusCallFlags.NONE,
                1500,
                None,
            )
            app_actions = sorted(str(a) for a in res.unpack()[0])
        except Exception:
            pass
        for win_idx in range(1, 4):
            try:
                wres = bus.call_sync(
                    name,
                    f"{base_path}/window/{win_idx}",
                    "org.gtk.Actions",
                    "List",
                    None,
                    None,
                    Gio.DBusCallFlags.NONE,
                    1500,
                    None,
                )
                win_actions[str(win_idx)] = sorted(str(a) for a in wres.unpack()[0])
            except Exception:
                break
        if app_actions or win_actions:
            result["services"].append(
                {
                    "busName": name,
                    "app": app_actions,
                    "windows": win_actions,
                }
            )
    return result


def _to_glib_variant(value: Any) -> Any:
    if isinstance(value, bool):
        return GLib.Variant("b", value)
    if isinstance(value, int):
        return GLib.Variant("i", value)
    if isinstance(value, float):
        return GLib.Variant("d", value)
    return GLib.Variant("s", str(value))


def invoke_dbus_app_action(
    pid: int,
    action_name: str,
    *,
    scope: str = "auto",
    window_index: int = 1,
    param: Any = None,
) -> dict[str, Any]:
    """Invoke a background-safe org.gtk.Actions action without touching focus or pointer."""
    if Gio is None or GLib is None:
        return {"ok": False, "error": "GLib/Gio D-Bus support is unavailable."}
    listing = list_dbus_app_actions(pid)
    services = listing.get("services") or []
    if not services:
        return {"ok": False, "error": f"No org.gtk.Actions D-Bus service found for PID {pid}."}

    scope_low = (scope or "auto").lower()
    win_key = str(max(1, int(window_index)))
    chosen: tuple[str, str, str] | None = None
    for svc in services:
        bus_name = svc["busName"]
        base_path = _dbus_object_path_from_name(bus_name)
        if scope_low in ("window", "auto"):
            wlist = (svc.get("windows") or {}).get(win_key) or []
            if action_name in wlist or scope_low == "window":
                chosen = (bus_name, f"{base_path}/window/{win_key}", f"window/{win_key}")
                break
        if scope_low in ("app", "auto"):
            alist = svc.get("app") or []
            if action_name in alist or scope_low == "app":
                chosen = (bus_name, base_path, "app")
                break
    if chosen is None:
        return {
            "ok": False,
            "error": f"Action {action_name!r} not found for PID {pid}.",
            "available": services,
        }

    bus_name, obj_path, chosen_scope = chosen
    params_list = [] if param is None else [_to_glib_variant(param)]
    try:
        bus = _get_session_bus()
        bus.call_sync(
            bus_name,
            obj_path,
            "org.gtk.Actions",
            "Activate",
            GLib.Variant("(sava{sv})", (action_name, params_list, {})),
            None,
            Gio.DBusCallFlags.NONE,
            2000,
            None,
        )
        return {
            "ok": True,
            "method": "dbus-gtk-action",
            "backgroundSafe": True,
            "busName": bus_name,
            "scope": chosen_scope,
            "action": action_name,
        }
    except Exception as exc:
        return {"ok": False, "error": f"D-Bus action {action_name!r} failed: {exc}"}


_MPRIS_METHODS: dict[str, str] = {
    "play_pause": "PlayPause",
    "playpause": "PlayPause",
    "play": "Play",
    "pause": "Pause",
    "next": "Next",
    "previous": "Previous",
    "prev": "Previous",
    "stop": "Stop",
}


def mpris_control(action: str = "status", target: str | None = None) -> dict[str, Any]:
    """Query or control media players via universal org.mpris.MediaPlayer2 D-Bus API."""
    if Gio is None or GLib is None:
        return {"ok": False, "error": "GLib/Gio D-Bus support is unavailable."}
    try:
        bus = _get_session_bus()
        res = bus.call_sync(
            "org.freedesktop.DBus",
            "/org/freedesktop/DBus",
            "org.freedesktop.DBus",
            "ListNames",
            None,
            None,
            Gio.DBusCallFlags.NONE,
            1500,
            None,
        )
        players = sorted(str(n) for n in res.unpack()[0] if str(n).startswith("org.mpris.MediaPlayer2."))
    except Exception as exc:
        return {"ok": False, "error": f"Failed to query MPRIS players: {exc}"}

    if target:
        needle = target.strip().lower()
        players = [p for p in players if needle in p.lower()]

    if not players:
        return {"ok": False, "players": [], "error": "No matching MPRIS media player found."}

    act_low = (action or "status").strip().lower()
    if act_low == "status":
        info: list[dict[str, Any]] = []
        for bus_name in players:
            entry: dict[str, Any] = {"busName": bus_name}
            try:
                pres = bus.call_sync(
                    bus_name,
                    "/org/mpris/MediaPlayer2",
                    "org.freedesktop.DBus.Properties",
                    "GetAll",
                    GLib.Variant("(s)", ("org.mpris.MediaPlayer2.Player",)),
                    None,
                    Gio.DBusCallFlags.NONE,
                    1500,
                    None,
                )
                props = pres.unpack()[0]
                entry["playbackStatus"] = props.get("PlaybackStatus")
                md = props.get("Metadata") or {}
                entry["title"] = md.get("xesam:title")
                entry["artist"] = md.get("xesam:artist")
                entry["album"] = md.get("xesam:album")
            except Exception as exc:
                entry["error"] = str(exc)
            info.append(entry)
        return {"ok": True, "backgroundSafe": True, "players": info}

    method = _MPRIS_METHODS.get(act_low)
    if not method:
        return {"ok": False, "error": f"Unknown MPRIS action: {action!r}"}

    bus_name = players[0]
    try:
        bus.call_sync(
            bus_name,
            "/org/mpris/MediaPlayer2",
            "org.mpris.MediaPlayer2.Player",
            method,
            None,
            None,
            Gio.DBusCallFlags.NONE,
            1500,
            None,
        )
        return {
            "ok": True,
            "method": "dbus-mpris",
            "backgroundSafe": True,
            "busName": bus_name,
            "action": method,
        }
    except Exception as exc:
        return {"ok": False, "error": f"MPRIS {method} failed on {bus_name}: {exc}"}


def _subprocess_env(display: str | None = None) -> dict[str, str] | None:
    if not display:
        return None
    env = dict(os.environ)
    env["DISPLAY"] = display
    env.pop("WAYLAND_DISPLAY", None)
    return env


def focus_window(
    win: WindowInfo,
    session_type: str = "wayland",
    display: str | None = None,
    *,
    allow_raise: bool = False,
) -> bool:
    """Focus a window across DEs: AT-SPI2 -> D-Bus Application -> X11 -> DE CLI.

    Raising/focusing is denied unless ``allow_raise`` is set by a caller that
    has already checked the placement and explicit-raise policy.
    """
    if not allow_raise:
        return False
    if win.accessible is not None:
        if grab_node_focus(win.accessible, allow_raise=True):
            return True
        ok, _ = perform_node_action(win.accessible, ("activate", "raise", "dodefault"))
        if ok:
            return True

    if display is None and win.pid > 0:
        if _activate_dbus_application(win.pid):
            return True

    env = _subprocess_env(display)
    if session_type == "x11" or display is not None:
        if shutil.which("wmctrl") and win.title:
            try:
                proc = subprocess.run(
                    ["wmctrl", "-a", win.title],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                if proc.returncode == 0:
                    return True
            except Exception:
                pass
        if shutil.which("xdotool") and win.pid > 0:
            try:
                proc = subprocess.run(
                    ["xdotool", "search", "--pid", str(win.pid), "windowactivate"],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                if proc.returncode == 0:
                    return True
            except Exception:
                pass
        return False

    # Optional DE-native Wayland focus commands (only used if present on the host)
    if win.pid > 0:
        if os.environ.get("SWAYSOCK") and shutil.which("swaymsg"):
            try:
                proc = subprocess.run(
                    ["swaymsg", f"[pid={win.pid}]", "focus"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                if proc.returncode == 0:
                    return True
            except Exception:
                pass
        if os.environ.get("HYPRLAND_INSTANCE_SIGNATURE") and shutil.which("hyprctl"):
            try:
                proc = subprocess.run(
                    ["hyprctl", "dispatch", "focuswindow", f"pid:{win.pid}"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                if proc.returncode == 0:
                    return True
            except Exception:
                pass
        if shutil.which("kdotool"):
            try:
                proc = subprocess.run(
                    ["kdotool", "search", "--pid", str(win.pid), "windowactivate"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                if proc.returncode == 0:
                    return True
            except Exception:
                pass
    return False


def window_action(
    win: WindowInfo,
    action: str,
    session_type: str = "wayland",
    display: str | None = None,
    *,
    allow_raise: bool = False,
) -> bool:
    """Execute focus, close, minimize, or maximize on a window."""
    act = action.lower()
    if act == "focus":
        return focus_window(
            win,
            session_type=session_type,
            display=display,
            allow_raise=allow_raise,
        )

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

    env = _subprocess_env(display)
    if (session_type == "x11" or display is not None) and shutil.which("wmctrl") and win.title:
        try:
            if act == "close":
                return (
                    subprocess.run(
                        ["wmctrl", "-c", win.title],
                        env=env,
                        capture_output=True,
                        timeout=5,
                    ).returncode
                    == 0
                )
            if act == "maximize":
                return (
                    subprocess.run(
                        ["wmctrl", "-r", win.title, "-b", "toggle,maximized_vert,maximized_horz"],
                        env=env,
                        capture_output=True,
                        timeout=5,
                    ).returncode
                    == 0
                )
            if act == "minimize" and shutil.which("xdotool") and win.pid > 0:
                return (
                    subprocess.run(
                        ["xdotool", "search", "--pid", str(win.pid), "windowminimize"],
                        env=env,
                        capture_output=True,
                        timeout=5,
                    ).returncode
                    == 0
                )
        except Exception:
            return False
    return False
