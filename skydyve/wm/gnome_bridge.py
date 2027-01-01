"""GNOME Shell bridge client (org.skydyve.Shell) over the session D-Bus."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable

from skydyve.wm.base import ProviderError, WmWindow, WindowManagerProvider

try:
    import gi

    gi.require_version("Gio", "2.0")
    gi.require_version("GLib", "2.0")
    from gi.repository import Gio, GLib
except Exception:  # pragma: no cover - runtime check
    Gio = None
    GLib = None

BRIDGE_BUS_NAME = "org.skydyve.Shell"
BRIDGE_OBJECT_PATH = "/org/skydyve/Shell"
BRIDGE_INTERFACE = "org.skydyve.Shell"
BRIDGE_UUID = "skydyve-bridge@mo3-labs"
EXTENSION_SOURCE_NAME = "skydyve-bridge@mo3-labs"


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"Non-finite JSON constant not allowed: {value}")


def _unwrap(value: Any) -> Any:
    """Recursively convert GLib.Variant values into plain Python data."""
    if GLib is not None and isinstance(value, GLib.Variant):
        return _unwrap(value.unpack())
    if isinstance(value, dict):
        return {str(k): _unwrap(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_unwrap(v) for v in value]
    return value


def _app_ids_dir() -> Path:
    return Path.home() / ".local" / "share" / "gnome-shell" / "extensions"


def parse_shell_version(text: str) -> str | None:
    for tok in (text or "").replace("GNOME Shell", "").strip().split():
        if tok and tok[0].isdigit():
            return tok.rstrip(",")
    return None


def _parse_gsettings_strv(text: str) -> list[str]:
    return re.findall(r"'([^']+)'", text or "")


def _gvariant_strv(items: list[str]) -> str:
    escaped = [item.replace("'", "") for item in items]
    return "[" + ", ".join(f"'{item}'" for item in escaped) + "]"


def _gsettings_read_extensions(
    key: str,
    *,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> list[str] | None:
    try:
        proc = runner(
            ["gsettings", "get", "org.gnome.shell", key],
            capture_output=True,
            text=True,
            timeout=2.0,
        )
        if int(getattr(proc, "returncode", 1)) != 0:
            return None
        return _parse_gsettings_strv(getattr(proc, "stdout", "") or "")
    except Exception:
        return None


def gsettings_extension_enabled(
    uuid: str = BRIDGE_UUID,
    *,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    which: Callable[[str], str | None] = shutil.which,
) -> bool:
    """Return whether GNOME Shell is configured to load ``uuid`` on next login."""
    if not which("gsettings"):
        return False
    enabled = _gsettings_read_extensions("enabled-extensions", runner=runner)
    if not enabled or uuid not in enabled:
        return False
    disabled = _gsettings_read_extensions("disabled-extensions", runner=runner)
    if disabled and uuid in disabled:
        return False
    return True


def set_gsettings_extension_enabled(
    uuid: str = BRIDGE_UUID,
    enabled: bool = True,
    *,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    which: Callable[[str], str | None] = shutil.which,
) -> bool:
    """Enable/disable an extension in GNOME Shell settings (takes effect at next login)."""
    if not which("gsettings"):
        return False
    enabled_list = _gsettings_read_extensions("enabled-extensions", runner=runner)
    disabled_list = _gsettings_read_extensions("disabled-extensions", runner=runner)
    if enabled_list is None or disabled_list is None:
        return False
    if enabled:
        if uuid not in enabled_list:
            enabled_list.append(uuid)
        if uuid in disabled_list:
            disabled_list.remove(uuid)
    else:
        if uuid in enabled_list:
            enabled_list.remove(uuid)
        if uuid in disabled_list:
            disabled_list.remove(uuid)
    try:
        for key, items in (
            ("enabled-extensions", enabled_list),
            ("disabled-extensions", disabled_list),
        ):
            proc = runner(
                ["gsettings", "set", "org.gnome.shell", key, _gvariant_strv(items)],
                capture_output=True,
                text=True,
                timeout=2.0,
            )
            if int(getattr(proc, "returncode", 1)) != 0:
                return False
        return True
    except Exception:
        return False


class GnomeBridgeProvider(WindowManagerProvider):
    """Client for the GNOME Shell extension exposing stack/lower/focus-no-raise."""

    name = "gnome_bridge"
    is_native = True

    def __init__(
        self,
        *,
        bus_name: str = BRIDGE_BUS_NAME,
        object_path: str = BRIDGE_OBJECT_PATH,
        interface: str = BRIDGE_INTERFACE,
        extension_dir: Path | None = None,
        runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    ) -> None:
        self.bus_name = bus_name
        self.object_path = object_path
        self.interface = interface
        self.extension_dir = extension_dir or (_app_ids_dir() / BRIDGE_UUID)
        self._runner = runner or subprocess.run
        self._lock = threading.RLock()
        self._events: list[dict[str, Any]] = []
        self._connected_cache: tuple[float, bool] | None = None
        self._enabled_cache: tuple[float, bool] | None = None
        self._focus_no_raise_ok = True
        self._subscribed = False
        self._bus: Any = None
        self._meta_to_id: dict[str, int] = {}
        self._tokens: dict[str, dict[str, Any]] = {}

    # ------------------------------------------------------------------ detection
    def hermes_connected(self) -> bool:
        if Gio is None or GLib is None:
            return False
        with self._lock:
            if self._connected_cache and time.monotonic() - self._connected_cache[0] < 1.0:
                return self._connected_cache[1]
        connected = False
        try:
            bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            res = bus.call_sync(
                "org.freedesktop.DBus",
                "/org/freedesktop/DBus",
                "org.freedesktop.DBus",
                "NameHasOwner",
                GLib.Variant("(s)", (self.bus_name,)),
                GLib.VariantType.new("(b)"),
                Gio.DBusCallFlags.NONE,
                800,
                None,
            )
            connected = bool(res.unpack()[0])
        except Exception:
            connected = False
        with self._lock:
            self._connected_cache = (time.monotonic(), connected)
        return connected

    def connected(self) -> bool:
        return self.hermes_connected()

    def installed(self) -> bool:
        return (self.extension_dir / "metadata.json").is_file() and (self.extension_dir / "extension.js").is_file()

    def enabled(self) -> bool:
        with self._lock:
            if self._enabled_cache and time.monotonic() - self._enabled_cache[0] < 2.0:
                return self._enabled_cache[1]
        ok = False
        if shutil.which("gnome-extensions") or self._runner is not subprocess.run:
            try:
                res = self._runner(
                    ["gnome-extensions", "info", BRIDGE_UUID],
                    capture_output=True,
                    text=True,
                    timeout=2.0,
                )
                out = f"{res.stdout or ''}\n{res.stderr or ''}"
                ok = "Enabled: Yes" in out or "State: ENABLED" in out or "enabled" in out.lower() and "disabled" not in out.lower()
            except Exception:
                ok = False
        if not ok and self._runner is subprocess.run:
            # A freshly installed extension is not visible to the running shell
            # until the next login, so gnome-extensions info may still report it
            # as unknown while enabled-extensions already lists it.
            ok = gsettings_extension_enabled(BRIDGE_UUID)
        with self._lock:
            self._enabled_cache = (time.monotonic(), ok)
        return ok

    def shell_version(self) -> str | None:
        meta = self.extension_dir / "metadata.json"
        try:
            if meta.is_file():
                data = json.loads(meta.read_text(encoding="utf-8"), parse_constant=_reject_json_constant)
                versions = data.get("shell-version") or []
                if versions:
                    return str(versions[-1])
        except Exception:
            pass
        try:
            res = self._runner(["gnome-shell", "--version"], capture_output=True, text=True, timeout=2.0)
            return parse_shell_version(res.stdout or "")
        except Exception:
            return None

    def available(self) -> bool:
        if self.hermes_connected():
            self._ensure_subscribed()
            return True
        return False

    def capabilities(self) -> dict[str, bool]:
        connected = self.hermes_connected()
        self._ensure_subscribed()
        return {
            "list": connected,
            "stacking": connected,
            "lower": connected,
            "focus": connected,
            "focus_no_raise": bool(connected and self._focus_no_raise_ok),
            "restore_focus": connected,
            "events": connected,
            "arm_launch": connected,
            "keep_below": connected,
        }

    def bridge_status(self) -> dict[str, Any]:
        inst = self.installed()
        enabled = self.enabled()
        connected = self.hermes_connected()
        return {
            "installed": inst,
            "enabled": enabled,
            "connected": connected,
            "needsRelogin": bool(inst and enabled and not connected),
            "uuid": BRIDGE_UUID,
            "shellVersion": self.shell_version(),
        }

    def status(self) -> dict[str, Any]:
        caps = self.capabilities()
        bridge = self.bridge_status()
        return {
            "provider": self.name,
            "available": bool(bridge["connected"]),
            "connected": bool(bridge["connected"]),
            "capabilities": caps,
            "stackKnown": bool(bridge["connected"]),
            "bridge": bridge,
        }

    # ------------------------------------------------------------------ D-Bus calls
    def _call(self, method: str, params: Any = None, reply_type: str | None = None, timeout_ms: int = 2500) -> Any:
        if Gio is None or GLib is None:
            raise ProviderError("Gio/GLib unavailable")
        try:
            bus = self._bus or Gio.bus_get_sync(Gio.BusType.SESSION, None)
            self._bus = bus
            val = params if isinstance(params, GLib.Variant) else GLib.Variant("()", ())
            res = bus.call_sync(
                self.bus_name,
                self.object_path,
                self.interface,
                method,
                val,
                GLib.VariantType.new(reply_type) if reply_type else None,
                Gio.DBusCallFlags.NONE,
                timeout_ms,
                None,
            )
            return res.unpack()
        except Exception as exc:
            self._bus = None
            with self._lock:
                self._connected_cache = (time.monotonic(), False)
            raise ProviderError(f"org.skydyve.Shell.{method} failed: {exc}") from exc

    def _ensure_subscribed(self) -> None:
        if self._subscribed or Gio is None or GLib is None:
            return
        try:
            bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            self._bus = bus

            def _cb(_conn: Any, _sender: str, _path: str, _iface: str, signal: str, params: Any) -> None:
                try:
                    args = _unwrap(params.unpack())
                except Exception:
                    args = []
                self._handle_signal(signal, args if isinstance(args, list) else [args])

            bus.signal_subscribe(
                self.bus_name,
                self.interface,
                None,
                self.object_path,
                None,
                Gio.DBusSignalFlags.NONE,
                _cb,
            )
            self._subscribed = True
        except Exception:
            pass

    def _handle_signal(self, signal: str, args: list[Any]) -> None:
        now = time.time()
        ev: dict[str, Any]
        if signal == "Created" and args:
            rec = args[0] if isinstance(args[0], dict) else {}
            wid = _coerce_int(rec.get("id"))
            if wid is not None:
                self._meta_to_id[str(rec.get("metaId", wid))] = wid
                rec = {**rec, "id": wid, "provider": self.name}
            ev = {"type": "wm.created", "window": rec, **rec}
        elif signal == "Closed" and args:
            wid = _coerce_int(args[0])
            ev = {"type": "wm.closed", "wm_id": str(wid) if wid is not None else str(args[0])}
        elif signal == "FocusChanged" and len(args) >= 2:
            ev = {"type": "wm.focus", "wm_id": _s(args[0]), "previous": _s(args[1])}
        elif signal == "Restacked":
            ev = {"type": "wm.restack"}
        elif signal == "TitleChanged" and len(args) >= 2:
            ev = {"type": "wm.title", "wm_id": _s(args[0]), "title": str(args[1])[:200]}
        elif signal == "DemandsAttention" and args:
            ev = {"type": "wm.demands_attention", "wm_id": _s(args[0])}
        else:
            ev = {"type": f"wm.{signal.lower()}"}
        ev["ts"] = now
        with self._lock:
            self._events.append(ev)
            if len(self._events) > 500:
                del self._events[:250]

    # ------------------------------------------------------------------ enumerate
    def list_windows(self) -> list[WmWindow]:
        if not self.available():
            raise ProviderError("GNOME bridge extension is not connected")
        raw = self._call("ListWindows", GLib.Variant("()", ()), "(a(a{sv}))")
        rows = raw[0] if isinstance(raw, tuple) and raw else raw
        out: list[WmWindow] = []
        for rec in rows or []:
            if not isinstance(rec, dict):
                continue
            wid = _coerce_int(rec.get("id"))
            if wid is None:
                continue
            meta_id = rec.get("metaId")
            if meta_id is not None:
                self._meta_to_id[str(meta_id)] = wid
            rect = rec.get("rect")
            rect_t: tuple[int, int, int, int] | None = None
            if isinstance(rect, (list, tuple)) and len(rect) == 4:
                try:
                    rect_t = tuple(int(v) for v in rect)  # type: ignore[assignment]
                except (TypeError, ValueError):
                    rect_t = None
            stack_idx = _coerce_int(rec.get("stackIndex"))
            out.append(
                WmWindow(
                    wm_id=str(wid),
                    provider=self.name,
                    pid=_coerce_int(rec.get("pid")) or 0,
                    app=str(rec.get("appId") or rec.get("app") or ""),
                    title=str(rec.get("title") or ""),
                    rect=rect_t,
                    workspace=_coerce_int(rec.get("workspace")),
                    minimized=bool(rec.get("minimized", False)),
                    fullscreen=bool(rec.get("fullscreen", False)),
                    above=bool(rec.get("above", False)),
                    below=bool(rec.get("below", False)),
                    window_type=str(rec.get("windowType") or rec.get("type") or ""),
                    stack_index=(stack_idx if stack_idx is not None and stack_idx >= 0 else None),
                    focused=bool(rec.get("focused", False)),
                    stable_seq=wid,
                    app_id=str(rec.get("appId") or ""),
                )
            )
        out.sort(key=lambda w: w.stack_index if w.stack_index is not None else 1_000_000)
        return out

    def _resolve_stable(self, wm_id: str) -> int:
        try:
            return int(wm_id)
        except (TypeError, ValueError):
            if wm_id in self._meta_to_id:
                return self._meta_to_id[wm_id]
            raise ProviderError(f"Invalid GNOME window id: {wm_id!r}")

    def lower(self, wm_id: str) -> bool:
        wid = self._resolve_stable(wm_id)
        raw = self._call("Lower", GLib.Variant("(t)", (wid,)), "(b)")
        return bool(raw[0] if isinstance(raw, tuple) else raw)

    def focus(self, wm_id: str) -> bool:
        wid = self._resolve_stable(wm_id)
        raw = self._call("RestoreFocus", GLib.Variant("(t)", (wid,)), "(b)")
        return bool(raw[0] if isinstance(raw, tuple) else raw)

    def focus_no_raise(self, wm_id: str, ttl_ms: int = 0) -> tuple[bool, str]:
        if not self._focus_no_raise_ok:
            return False, "unsupported"
        wid = self._resolve_stable(wm_id)
        ttl = max(0, min(5000, int(ttl_ms or 0)))
        raw = self._call("FocusNoRaise", GLib.Variant("(ti)", (wid, ttl)), "(bs)")
        ok = bool(raw[0])
        reason = str(raw[1])
        if not ok and reason == "unsupported":
            self._focus_no_raise_ok = False
        return ok, reason

    def restore_focus(self, wm_id: str) -> bool:
        if not wm_id:
            return False
        wid = self._resolve_stable(wm_id)
        raw = self._call("RestoreFocus", GLib.Variant("(t)", (wid,)), "(b)")
        return bool(raw[0] if isinstance(raw, tuple) else raw)

    def arm_background_launch(
        self,
        pid: int,
        ttl_ms: int = 3000,
        restore_focus_id: str | None = None,
    ) -> str | None:
        restore = 0
        if restore_focus_id:
            try:
                restore = self._resolve_stable(restore_focus_id)
            except ProviderError:
                restore = 0
        ttl = max(100, min(10000, int(ttl_ms or 0)))
        raw = self._call("ArmBackgroundLaunch", GLib.Variant("(iit)", (int(pid), ttl, restore)), "(s)")
        token = str(raw[0] if isinstance(raw, tuple) else raw)
        if token:
            with self._lock:
                self._tokens[token] = {"kind": "arm", "pid": int(pid)}
        return token or None

    def watch_below(self, wm_ids: list[str], ttl_ms: int = 0) -> str | None:
        ids: list[int] = []
        for wid in wm_ids:
            try:
                ids.append(self._resolve_stable(str(wid)))
            except ProviderError:
                continue
        if not ids:
            return None
        raw = self._call(
            "WatchBelow",
            GLib.Variant("(ati)", (ids, max(0, min(60_000, int(ttl_ms or 0))))),
            "(s)",
        )
        token = str(raw[0] if isinstance(raw, tuple) else raw)
        if token:
            with self._lock:
                self._tokens[token] = {"kind": "watch", "ids": ids}
        return token or None

    def release_below(self, token: str) -> bool:
        if not token:
            return False
        try:
            raw = self._call("ReleaseBelow", GLib.Variant("(s)", (token,)), "(b)")
            return bool(raw[0] if isinstance(raw, tuple) else raw)
        except ProviderError:
            return False

    def cancel(self, token: str) -> bool:
        if not token:
            return False
        try:
            raw = self._call("Cancel", GLib.Variant("(s)", (token,)), "(b)")
            return bool(raw[0] if isinstance(raw, tuple) else raw)
        finally:
            with self._lock:
                self._tokens.pop(token, None)

    def drain_events(self) -> list[dict[str, Any]]:
        with self._lock:
            ev = list(self._events)
            self._events.clear()
            return ev


def _coerce_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _s(value: Any) -> str:
    v = _coerce_int(value)
    return str(v) if v is not None else str(value or "")
