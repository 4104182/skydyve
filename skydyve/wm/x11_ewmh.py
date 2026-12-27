"""X11/XWayland EWMH window-manager provider using xprop, xdotool, xwininfo, wmctrl."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
import time
from typing import Any, Callable

from skydyve.wm.base import ProviderError, WmWindow, WindowManagerProvider

# Parse "window id # 0x3a00007, 0x3a0000b" / hex id lists from xprop output.
_HEX_ID_RE = re.compile(r"0x[0-9a-fA-F]+")


def parse_hex_ids(line: str) -> list[str]:
    """Extract window ids from an xprop line, normalizing to 0x-prefixed lowercase."""
    if not line:
        return []
    return [h.lower() for h in _HEX_ID_RE.findall(line)]


def parse_xprop_root(text: str) -> dict[str, Any]:
    """Parse root xprop output for _NET_SUPPORTED / _NET_CLIENT_LIST_STACKING / _NET_ACTIVE_WINDOW."""
    out: dict[str, Any] = {
        "supported": [],
        "stacking": [],
        "active": None,
    }
    for line in (text or "").splitlines():
        if line.startswith("_NET_SUPPORTED"):
            out["supported"] = re.findall(r"[A-Za-z0-9_]+", line.split(":", 1)[-1] if ":" in line else line)
        elif line.startswith("_NET_CLIENT_LIST_STACKING"):
            ids = parse_hex_ids(line)
            out["stacking"] = ids
        elif line.startswith("_NET_ACTIVE_WINDOW"):
            ids = parse_hex_ids(line)
            out["active"] = ids[0] if ids else None
    return out


def parse_xprop_window(text: str) -> dict[str, Any]:
    """Parse per-window xprop output into normalized fields."""
    fields: dict[str, Any] = {}
    for line in (text or "").splitlines():
        if "=" in line:
            key, _, val = line.partition("=")
        elif ":" in line:
            key, _, val = line.partition(":")
        else:
            continue
        key = key.strip()
        # xprop prints the property type next to the key, e.g. "_NET_WM_PID(CARDINAL)".
        key = key.split("(", 1)[0].strip()
        val = val.strip()
        if key == "_NET_WM_PID":
            m = re.search(r"\d+", val)
            fields["pid"] = int(m.group(0)) if m else 0
        elif key == "_NET_WM_NAME":
            m = re.search(r'"(.*)"', val)
            fields["name"] = m.group(1) if m else val.strip('"')
        elif key == "WM_NAME":
            m = re.search(r'"(.*)"', val)
            fields["wm_name"] = m.group(1) if m else val.strip('"')
        elif key == "_NET_WM_STATE":
            fields["states"] = re.findall(r"_NET_WM_STATE_[A-Z_]+", val)
        elif key == "_NET_WM_DESKTOP":
            m = re.search(r"\d+", val)
            fields["workspace"] = int(m.group(0)) if m else None
        elif key == "_NET_WM_WINDOW_TYPE":
            fields["window_type"] = val.strip()
        elif key == "WM_CLASS":
            parts = re.findall(r'"([^"]*)"', val)
            fields["wm_class"] = parts
    return fields


def parse_xwininfo(text: str) -> tuple[int, int, int, int] | None:
    """Parse xwininfo geometry output into (x, y, w, h)."""
    vals: dict[str, int] = {}
    for line in (text or "").splitlines():
        low = line.strip().lower()
        for prefix, key in (
            ("absolute upper-left x:", "x"),
            ("absolute upper-left y:", "y"),
            ("width:", "w"),
            ("height:", "h"),
        ):
            if low.startswith(prefix):
                try:
                    vals[key] = int(line.split(":", 1)[1].strip())
                except ValueError:
                    pass
    if len(vals) == 4:
        return (vals["x"], vals["y"], vals["w"], vals["h"])
    return None


def parse_xdotool_geometry(text: str) -> tuple[int, int, int, int] | None:
    vals: dict[str, int] = {}
    for line in (text or "").splitlines():
        if "=" in line:
            k, _, v = line.partition("=")
            if k.strip() in ("X", "Y", "WIDTH", "HEIGHT"):
                try:
                    vals[k.strip()] = int(v.strip())
                except ValueError:
                    pass
    if all(k in vals for k in ("X", "Y", "WIDTH", "HEIGHT")):
        return (vals["X"], vals["Y"], vals["WIDTH"], vals["HEIGHT"])
    return None


class X11EwmhProvider(WindowManagerProvider):
    """EWMH provider for X11 and XWayland windows."""

    name = "x11_ewmh"
    is_native = False

    def __init__(
        self,
        *,
        display: str | None = None,
        runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
        which: Callable[[str], str | None] | None = None,
    ) -> None:
        self.display = display
        self._runner = runner or self._default_run
        self._which = which or shutil.which
        self._lock = threading.RLock()
        self._events: list[dict[str, Any]] = []
        self._watch_stop = threading.Event()
        self._watch_thread: threading.Thread | None = None
        self._tokens: dict[str, dict[str, Any]] = {}
        self._last_stack_state: tuple[list[str], str | None] | None = None
        self._container_ids: set[str] = set()
        self._game_capability: dict[str, bool] | None = None

    # ------------------------------------------------------------------ helpers
    def _env(self) -> dict[str, str] | None:
        if not self.display:
            return None
        env = dict(os.environ)
        env["DISPLAY"] = self.display
        env.pop("WAYLAND_DISPLAY", None)
        return env

    def _default_run(
        self,
        cmd: list[str],
        *,
        timeout: float = 3.0,
        env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env if env is not None else self._env(),
        )

    def _run(self, cmd: list[str], *, timeout: float = 3.0) -> subprocess.CompletedProcess[str] | None:
        try:
            return self._runner(cmd, timeout=timeout, env=self._env())
        except (OSError, subprocess.SubprocessError):
            return None

    def _has(self, tool: str) -> bool:
        return bool(self._which(tool))

    def available(self) -> bool:
        if not self._has("xprop"):
            return False
        if self.display is None and not os.environ.get("DISPLAY"):
            return False
        root = self._run(["xprop", "-root", "_NET_SUPPORTED"], timeout=2.0)
        if root is None or root.returncode != 0:
            return False
        supported = parse_xprop_root(root.stdout or "").get("supported") or []
        return any("_NET_SUPPORTED" not in s for s in supported) or bool(supported)

    def capabilities(self) -> dict[str, bool]:
        has_xprop = self._has("xprop")
        has_xdotool = self._has("xdotool")
        has_wmctrl = self._has("wmctrl")
        has_xwininfo = self._has("xwininfo")
        avail = self.available() if has_xprop else False
        return {
            "list": bool(avail and has_xprop),
            "stacking": bool(avail and has_xprop),
            "lower": bool(avail and (has_xdotool or has_wmctrl)),
            "focus": bool(avail and (has_wmctrl or has_xdotool)),
            "focus_no_raise": bool(avail and has_xdotool),
            "restore_focus": bool(avail and available_tool_placeholder(has_xdotool, has_wmctrl)),
            "events": bool(avail and has_xprop),
            "arm_launch": bool(avail),
            "keep_below": bool(avail and (has_xdotool or has_wmctrl)),
        }

    def status(self) -> dict[str, Any]:
        caps = self.capabilities()
        avail = self.available()
        return {
            "provider": self.name,
            "available": avail,
            "connected": avail,
            "capabilities": caps,
            "stackKnown": bool(avail and caps.get("stacking")),
            "bridge": None,
        }

    def _root_props(self) -> dict[str, Any]:
        res = self._run(
            [
                "xprop",
                "-root",
                "_NET_SUPPORTED",
                "_NET_CLIENT_LIST_STACKING",
                "_NET_ACTIVE_WINDOW",
            ],
            timeout=2.5,
        )
        if res is None or res.returncode != 0:
            return {"supported": [], "stacking": [], "active": None}
        return parse_xprop_root(res.stdout or "")

    def _window_props(self, wm_id: str) -> dict[str, Any]:
        res = self._run(
            [
                "xprop",
                "-id",
                wm_id,
                "_NET_WM_PID",
                "_NET_WM_NAME",
                "WM_NAME",
                "_NET_WM_STATE",
                "_NET_WM_DESKTOP",
                "_NET_WM_WINDOW_TYPE",
                "WM_CLASS",
            ],
            timeout=2.0,
        )
        if res is None or res.returncode != 0:
            return {}
        return parse_xprop_window(res.stdout or "")

    def _window_rect(self, wm_id: str) -> tuple[int, int, int, int] | None:
        if self._has("xwininfo"):
            res = self._run(["xwininfo", "-id", wm_id], timeout=2.0)
            if res is not None and res.returncode == 0:
                rect = parse_xwininfo(res.stdout or "")
                if rect:
                    return rect
        if self._has("xdotool"):
            res = self._run(["xdotool", "getwindowgeometry", "--shell", wm_id], timeout=2.0)
            if res is not None and res.returncode == 0:
                return parse_xdotool_geometry(res.stdout or "")
        return None

    # ------------------------------------------------------------------ enumerate
    def list_windows(self) -> list[WmWindow]:
        props = self._root_props()
        stacking = list(props.get("stacking") or [])
        active = props.get("active")
        # EWMH lists stacking bottom-to-top; stack_index 0 == topmost.
        ordered = list(reversed(stacking))
        out: list[WmWindow] = []
        for idx, wid in enumerate(ordered):
            wp = self._window_props(wid)
            states = set(wp.get("states") or [])
            wm_class = wp.get("wm_class") or []
            app = str(wp.get("name") or wm_class[-1] if wm_class else wp.get("wm_name") or "")
            if wm_class:
                app = wm_class[-1] if len(wm_class) > 1 else wm_class[0]
            title = str(wp.get("name") or wp.get("wm_name") or "")
            out.append(
                WmWindow(
                    wm_id=wid,
                    provider=self.name,
                    pid=int(wp.get("pid") or 0),
                    app=app,
                    title=title,
                    rect=self._window_rect(wid),
                    workspace=wp.get("workspace"),
                    minimized=("_NET_WM_STATE_HIDDEN" in states),
                    fullscreen=("_NET_WM_STATE_FULLSCREEN" in states),
                    above=("_NET_WM_STATE_ABOVE" in states),
                    below=("_NET_WM_STATE_BELOW" in states),
                    window_type=str(wp.get("window_type") or ""),
                    stack_index=idx,
                    focused=(wid == active),
                )
            )
        return out

    # ------------------------------------------------------------------ actions
    def lower(self, wm_id: str) -> bool:
        if self._has("xdotool"):
            res = self._run(["xdotool", "windowlower", wm_id], timeout=2.0)
            if res is not None and res.returncode == 0:
                return True
        if self._has("wmctrl"):
            res = self._run(["wmctrl", "-i", "-r", wm_id, "-b", "add,below"], timeout=2.0)
            return bool(res is not None and res.returncode == 0)
        return False

    def focus(self, wm_id: str) -> bool:
        # Explicit raise/focus path (policy-gated in tools.py): clear background below state,
        # raise, and activate so a previously lowered target really comes to the front.
        if self._has("wmctrl"):
            self._run(["wmctrl", "-i", "-r", wm_id, "-b", "remove,below"], timeout=2.0)
        if self._has("xdotool"):
            self._run(["xdotool", "windowraise", wm_id], timeout=2.0)
            res = self._run(["xdotool", "windowactivate", "--sync", wm_id], timeout=2.0)
            if res is not None and res.returncode == 0:
                return True
        if self._has("wmctrl"):
            res = self._run(["wmctrl", "-i", "-a", wm_id], timeout=2.0)
            return bool(res is not None and res.returncode == 0)
        return False

    def focus_no_raise(self, wm_id: str, ttl_ms: int = 0) -> tuple[bool, str]:
        if not self._has("xdotool"):
            return False, "unsupported"
        res = self._run(["xdotool", "windowfocus", "--sync", wm_id], timeout=2.0)
        if res is not None and res.returncode == 0:
            return True, "x11-windowfocus"
        return False, "failed"

    def restore_focus(self, wm_id: str) -> bool:
        if not wm_id:
            return False
        if self._has("xdotool"):
            res = self._run(["xdotool", "windowfocus", "--sync", wm_id], timeout=2.0)
            if res is not None and res.returncode == 0:
                return True
        if self._has("wmctrl"):
            res = self._run(["wmctrl", "-i", "-a", wm_id], timeout=2.0)
            if res is not None and res.returncode == 0:
                return True
        return self.focus(wm_id)

    def arm_background_launch(
        self,
        pid: int,
        ttl_ms: int = 3000,
        restore_focus_id: str | None = None,
    ) -> str | None:
        token = f"x11-arm-{int(pid)}-{int(time.time() * 1000)}"
        new_ids = {w.wm_id for w in self.list_windows()}
        entry: dict[str, Any] = {
            "pid": int(pid),
            "restore": restore_focus_id,
            "expires": time.monotonic() + max(0.1, ttl_ms / 1000.0),
            "known": new_ids,
            "lowered": set(),
        }
        with self._lock:
            self._tokens[token] = entry
        t = threading.Thread(target=self._arm_loop, args=(token,), daemon=True)
        t.start()
        return token

    def _arm_loop(self, token: str) -> None:
        with self._lock:
            entry = self._tokens.get(token)
        if not entry:
            return
        while time.monotonic() < entry["expires"]:
            try:
                wins = self.list_windows()
            except Exception:
                wins = []
            for w in wins:
                if w.pid == entry["pid"] and w.wm_id not in entry["known"]:
                    self.lower(w.wm_id)
                    entry["lowered"].add(w.wm_id)
                    if entry.get("restore"):
                        self.restore_focus(str(entry["restore"]))
                    with self._lock:
                        self._events.append(
                            {
                                "type": "wm.armed_launch",
                                "wm_id": w.wm_id,
                                "pid": w.pid,
                            }
                        )
                    with self._lock:
                        self._tokens.pop(token, None)
                    return
            time.sleep(0.08)
        with self._lock:
            self._tokens.pop(token, None)

    def watch_below(self, wm_ids: list[str], ttl_ms: int = 0) -> str | None:
        token = f"x11-watch-{int(time.time() * 1000)}"
        entry = {
            "ids": set(str(i) for i in wm_ids),
            "expires": time.monotonic() + (max(0.1, ttl_ms / 1000.0) if ttl_ms else 3600.0),
        }
        with self._lock:
            self._tokens[token] = entry
        threading.Thread(target=self._watch_below_loop, args=(token,), daemon=True).start()
        return token

    def _watch_below_loop(self, token: str) -> None:
        with self._lock:
            entry = self._tokens.get(token)
        if not entry:
            return
        while time.monotonic() < entry["expires"]:
            with self._lock:
                if token not in self._tokens:
                    return
            try:
                wins = self.list_windows()
            except Exception:
                wins = []
            for w in wins:
                if w.wm_id in entry["ids"] and w.focused:
                    self.lower(w.wm_id)
            time.sleep(0.15)

    def release_below(self, token: str) -> bool:
        with self._lock:
            return self._tokens.pop(token, None) is not None

    # ------------------------------------------------------------------ events
    def start_watching(self, interval: float = 0.25) -> None:
        with self._lock:
            if self._watch_thread and self._watch_thread.is_alive():
                return
            self._watch_stop.clear()
            self._watch_thread = threading.Thread(target=self._event_loop, args=(interval,), daemon=True)
            self._watch_thread.start()

    def stop_watching(self) -> None:
        self._watch_stop.set()

    def _event_loop(self, interval: float) -> None:
        while not self._watch_stop.is_set():
            state = self._poll_stack()
            if state is not None:
                stack, active = state
                with self._lock:
                    prev = self._last_stack_state
                    self._last_stack_state = (stack, active)
                if prev is not None:
                    prev_stack, prev_active = prev
                    if active != prev_active:
                        self._events.append({"type": "wm.focus", "wm_id": active, "previous": prev_active})
                    if stack != prev_stack:
                        self._events.append({"type": "wm.restack", "stack": stack})
            self._watch_stop.wait(interval)

    def _poll_stack(self) -> tuple[list[str], str | None] | None:
        props = self._root_props()
        if not props.get("supported"):
            return None
        return (list(props.get("stacking") or []), props.get("active"))

    def drain_events(self) -> list[dict[str, Any]]:
        with self._lock:
            ev = list(self._events)
            self._events.clear()
            return ev


def available_tool_placeholder(*flags: bool) -> bool:
    return any(flags)
