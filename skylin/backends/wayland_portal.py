"""Wayland backend using XDG Desktop Portals (RemoteDesktop + ScreenCast) and PipeWire."""

from __future__ import annotations

import os
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from PIL import Image

from skylin.backends.base import BackendError, DesktopBackend
from skylin.backends.keys import char_to_keysym, parse_key_combo, resolve_keysym
from skylin.config import (
    SCREENSHOTS_DIR,
    ensure_dirs,
    load_restore_token,
    save_restore_token,
)

try:
    import gi

    gi.require_version("Gio", "2.0")
    gi.require_version("GLib", "2.0")
    gi.require_version("Gst", "1.0")
    from gi.repository import Gio, GLib, Gst

    Gst.init(None)
except Exception as exc:  # pragma: no cover - runtime check
    Gio = None
    GLib = None
    Gst = None
    _GI_IMPORT_ERROR = exc
else:
    _GI_IMPORT_ERROR = None


PORTAL_BUS = "org.freedesktop.portal.Desktop"
PORTAL_PATH = "/org/freedesktop/portal/desktop"
REQUEST_IFACE = "org.freedesktop.portal.Request"
RD_IFACE = "org.freedesktop.portal.RemoteDesktop"
SC_IFACE = "org.freedesktop.portal.ScreenCast"
NOTIF_IFACE = "org.freedesktop.portal.Notification"

_EVDEV_BUTTONS = {
    "left": 272,
    "middle": 274,
    "right": 273,
}


class WaylandPortalBackend(DesktopBackend):
    """Combined RemoteDesktop v2 + ScreenCast v5 portal backend with PipeWire capture."""

    session_type = "wayland"

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._io_lock = threading.Lock()
        self._bus: Any = None
        self._session_handle: str | None = None
        self._stream_id: int | None = None
        self._screen_size: tuple[int, int] = (0, 0)
        self._pipewire_fd: int | None = None
        self._pipeline: Any = None
        self._appsink: Any = None
        self._connected = False
        self._last_error: str | None = None
        self._handoff_callbacks: dict[str, Callable[[], None]] = {}
        self._notif_sub_id: int | None = None

    def _ensure_bus(self) -> Any:
        if _GI_IMPORT_ERROR is not None:
            raise BackendError(f"PyGObject/GStreamer unavailable: {_GI_IMPORT_ERROR}")
        if self._bus is None:
            self._bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        return self._bus

    def _sender_clean(self) -> str:
        unique = self._ensure_bus().get_unique_name()
        return unique.lstrip(":").replace(".", "_")

    def _portal_call_and_wait(
        self,
        iface: str,
        method: str,
        args: Any,
        handle_token: str,
        timeout: float = 120.0,
    ) -> tuple[int, dict[str, Any]]:
        bus = self._ensure_bus()
        expected_path = (
            f"/org/freedesktop/portal/desktop/request/{self._sender_clean()}/{handle_token}"
        )
        done = threading.Event()
        result_box: dict[str, Any] = {"code": 2, "results": {}}

        def _on_response(
            _conn: Any,
            _sender: str,
            _path: str,
            _iface: str,
            _signal: str,
            params: Any,
        ) -> None:
            code, results = params.unpack()
            result_box["code"] = int(code)
            result_box["results"] = results if isinstance(results, dict) else {}
            done.set()

        sub_id = bus.signal_subscribe(
            PORTAL_BUS,
            REQUEST_IFACE,
            "Response",
            expected_path,
            None,
            Gio.DBusSignalFlags.NONE,
            _on_response,
        )
        try:
            bus.call_sync(
                PORTAL_BUS,
                PORTAL_PATH,
                iface,
                method,
                args,
                None,
                Gio.DBusCallFlags.NONE,
                30000,
                None,
            )
            if not done.wait(timeout=timeout):
                raise BackendError(f"Timed out waiting for portal response ({iface}.{method})")
        finally:
            bus.signal_unsubscribe(sub_id)

        return result_box["code"], result_box["results"]

    def connect(self, interactive: bool = False) -> dict[str, Any]:
        with self._lock:
            if self._connected:
                return self.status()

            token = load_restore_token()
            if not interactive and not token:
                self._last_error = "No saved Wayland portal restore token."
                return {
                    "connected": False,
                    "sessionType": self.session_type,
                    "needsPairing": True,
                    "hasRestoreToken": False,
                    "nextStep": (
                        "Run `skylin pair` (or `skylin install`) and approve the Ubuntu GNOME "
                        "Remote Desktop / Screen Sharing prompt once."
                    ),
                }

            try:
                self._connect_locked(token=token)
                return self.status()
            except Exception as exc:
                self._last_error = str(exc)
                self._teardown_locked()
                return {
                    "connected": False,
                    "sessionType": self.session_type,
                    "needsPairing": True,
                    "hasRestoreToken": bool(load_restore_token()),
                    "error": str(exc),
                    "nextStep": (
                        "Run `skylin pair` to re-authorize the Wayland Remote Desktop portal."
                    ),
                }

    def _connect_locked(self, token: str | None) -> None:
        bus = self._ensure_bus()

        # 1. Create RemoteDesktop session
        handle_tok = f"skylin_{uuid.uuid4().hex[:12]}"
        session_tok = f"skylin_sess_{uuid.uuid4().hex[:12]}"
        code, res = self._portal_call_and_wait(
            RD_IFACE,
            "CreateSession",
            GLib.Variant(
                "(a{sv})",
                (
                    {
                        "handle_token": GLib.Variant("s", handle_tok),
                        "session_handle_token": GLib.Variant("s", session_tok),
                    },
                ),
            ),
            handle_tok,
            timeout=30.0,
        )
        if code != 0 or "session_handle" not in res:
            raise BackendError(f"RemoteDesktop.CreateSession failed (code={code})")
        session_handle = str(res["session_handle"])
        self._session_handle = session_handle

        # 2. SelectDevices (persistence options live ONLY here per FreeDesktop spec)
        handle_tok = f"skylin_{uuid.uuid4().hex[:12]}"
        dev_opts: dict[str, Any] = {
            "handle_token": GLib.Variant("s", handle_tok),
            "types": GLib.Variant("u", 7),  # keyboard + pointer + touchscreen
            "persist_mode": GLib.Variant("u", 2),  # persist until revoked
        }
        if token:
            dev_opts["restore_token"] = GLib.Variant("s", token)
        code, _ = self._portal_call_and_wait(
            RD_IFACE,
            "SelectDevices",
            GLib.Variant("(oa{sv})", (session_handle, dev_opts)),
            handle_tok,
            timeout=30.0,
        )
        if code != 0:
            raise BackendError(f"RemoteDesktop.SelectDevices failed (code={code})")

        # 3. ScreenCast.SelectSources (NO persist_mode / restore_token here)
        handle_tok = f"skylin_{uuid.uuid4().hex[:12]}"
        sc_opts: dict[str, Any] = {
            "handle_token": GLib.Variant("s", handle_tok),
            "types": GLib.Variant("u", 1),  # monitor
            "multiple": GLib.Variant("b", False),
            "cursor_mode": GLib.Variant("u", 2),  # embedded cursor
        }
        code, _ = self._portal_call_and_wait(
            SC_IFACE,
            "SelectSources",
            GLib.Variant("(oa{sv})", (session_handle, sc_opts)),
            handle_tok,
            timeout=30.0,
        )
        if code != 0:
            raise BackendError(f"ScreenCast.SelectSources failed (code={code})")

        # 4. Start combined session (shows prompt only when no valid restore_token exists)
        handle_tok = f"skylin_{uuid.uuid4().hex[:12]}"
        code, res = self._portal_call_and_wait(
            RD_IFACE,
            "Start",
            GLib.Variant(
                "(osa{sv})",
                (session_handle, "", {"handle_token": GLib.Variant("s", handle_tok)}),
            ),
            handle_tok,
            timeout=180.0,
        )
        if code != 0:
            raise BackendError(f"RemoteDesktop.Start cancelled or failed (code={code})")

        new_token = res.get("restore_token")
        if isinstance(new_token, str) and new_token.strip():
            save_restore_token(new_token)

        streams = res.get("streams") or []
        if not streams:
            raise BackendError("Portal Start returned no PipeWire streams.")
        stream_id, props = streams[0]
        self._stream_id = int(stream_id)
        size = props.get("size") if isinstance(props, dict) else None
        if size and len(size) == 2:
            self._screen_size = (int(size[0]), int(size[1]))

        # 5. Open PipeWire remote FD
        reply, fd_list = bus.call_with_unix_fd_list_sync(
            PORTAL_BUS,
            PORTAL_PATH,
            SC_IFACE,
            "OpenPipeWireRemote",
            GLib.Variant("(oa{sv})", (session_handle, {})),
            None,
            Gio.DBusCallFlags.NONE,
            30000,
            None,
            None,
        )
        fd_index = int(reply.unpack()[0])
        raw_fd = fd_list.get(fd_index)
        self._pipewire_fd = os.dup(raw_fd)

        # 6. Start lightweight damage-driven GStreamer PipeWire capture pipeline
        self._start_pipeline_locked()
        self._connected = True
        self._last_error = None

    def _start_pipeline_locked(self) -> None:
        if self._pipewire_fd is None or self._stream_id is None:
            raise BackendError("Missing PipeWire FD or stream ID.")
        # Duplicate FD so GStreamer pipewiresrc owns its own descriptor and never double-closes ours.
        gst_fd = os.dup(self._pipewire_fd)
        pipeline_desc = (
            f"pipewiresrc fd={gst_fd} path={self._stream_id} do-timestamp=true "
            f"! videoconvert ! video/x-raw,format=RGB "
            f"! appsink name=sink max-buffers=1 drop=true emit-signals=false enable-last-sample=true"
        )
        try:
            self._pipeline = Gst.parse_launch(pipeline_desc)
            self._appsink = self._pipeline.get_by_name("sink")
            self._pipeline.set_state(Gst.State.PLAYING)
        except Exception:
            try:
                os.close(gst_fd)
            except OSError:
                pass
            raise

    def _teardown_locked(self) -> None:
        if self._pipeline is not None:
            try:
                self._pipeline.set_state(Gst.State.NULL)
            except Exception:
                pass
            self._pipeline = None
            self._appsink = None
        if self._pipewire_fd is not None:
            try:
                os.close(self._pipewire_fd)
            except OSError:
                pass
            self._pipewire_fd = None
        if self._session_handle and self._bus is not None:
            try:
                self._bus.call_sync(
                    PORTAL_BUS,
                    self._session_handle,
                    "org.freedesktop.portal.Session",
                    "Close",
                    None,
                    None,
                    Gio.DBusCallFlags.NONE,
                    2000,
                    None,
                )
            except Exception:
                pass
        self._session_handle = None
        self._stream_id = None
        self._connected = False

    def disconnect(self) -> None:
        with self._lock:
            self._teardown_locked()
            if self._notif_sub_id is not None and self._bus is not None:
                try:
                    self._bus.signal_unsubscribe(self._notif_sub_id)
                except Exception:
                    pass
                self._notif_sub_id = None

    def status(self) -> dict[str, Any]:
        has_token = bool(load_restore_token())
        info: dict[str, Any] = {
            "connected": self._connected,
            "sessionType": self.session_type,
            "hasRestoreToken": has_token,
            "screenSize": list(self._screen_size) if self._screen_size != (0, 0) else None,
            "streamId": self._stream_id,
        }
        if not self._connected:
            info["needsPairing"] = True
            if self._last_error:
                info["error"] = self._last_error
            info["nextStep"] = (
                "Run `skylin pair` (or `skylin install`) and approve the Ubuntu GNOME "
                "Remote Desktop / Screen Sharing prompt once."
            )
        return info

    def _require_connected(self) -> tuple[Any, str, int]:
        if not self._connected:
            self.connect(interactive=False)
        if not self._connected or self._bus is None or not self._session_handle or self._stream_id is None:
            raise BackendError(
                "Wayland portal is not paired yet. Run `skylin pair` (or `skylin install`) "
                "and approve the GNOME Remote Desktop prompt once."
            )
        return self._bus, self._session_handle, self._stream_id

    def pointer_move(self, x: float, y: float) -> None:
        with self._io_lock:
            self._pointer_move_unlocked(x, y)

    def _pointer_move_unlocked(self, x: float, y: float) -> None:
        bus, session, stream_id = self._require_connected()
        bus.call_sync(
            PORTAL_BUS,
            PORTAL_PATH,
            RD_IFACE,
            "NotifyPointerMotionAbsolute",
            GLib.Variant("(oa{sv}udd)", (session, {}, stream_id, float(x), float(y))),
            None,
            Gio.DBusCallFlags.NONE,
            5000,
            None,
        )

    def pointer_button(self, button: str, pressed: bool) -> None:
        with self._io_lock:
            self._pointer_button_unlocked(button, pressed)

    def _pointer_button_unlocked(self, button: str, pressed: bool) -> None:
        bus, session, _ = self._require_connected()
        code = _EVDEV_BUTTONS.get(button.lower(), 272)
        state = 1 if pressed else 0
        bus.call_sync(
            PORTAL_BUS,
            PORTAL_PATH,
            RD_IFACE,
            "NotifyPointerButton",
            GLib.Variant("(oa{sv}iu)", (session, {}, code, state)),
            None,
            Gio.DBusCallFlags.NONE,
            5000,
            None,
        )

    def pointer_click(
        self,
        x: float | None = None,
        y: float | None = None,
        button: str = "left",
        count: int = 1,
    ) -> None:
        with self._io_lock:
            if x is not None and y is not None:
                self._pointer_move_unlocked(x, y)
            for _ in range(max(1, count)):
                self._pointer_button_unlocked(button, True)
                self._pointer_button_unlocked(button, False)

    def pointer_scroll(
        self,
        dx: float = 0.0,
        dy: float = 0.0,
        x: float | None = None,
        y: float | None = None,
    ) -> None:
        with self._io_lock:
            bus, session, _ = self._require_connected()
            if x is not None and y is not None:
                self._pointer_move_unlocked(x, y)
            try:
                if dy:
                    steps = int(round(dy / 120.0)) if abs(dy) >= 120 else (1 if dy > 0 else -1)
                    bus.call_sync(
                        PORTAL_BUS,
                        PORTAL_PATH,
                        RD_IFACE,
                        "NotifyPointerAxisDiscrete",
                        GLib.Variant("(oa{sv}ui)", (session, {}, 0, steps)),
                        None,
                        Gio.DBusCallFlags.NONE,
                        5000,
                        None,
                    )
                if dx:
                    steps = int(round(dx / 120.0)) if abs(dx) >= 120 else (1 if dx > 0 else -1)
                    bus.call_sync(
                        PORTAL_BUS,
                        PORTAL_PATH,
                        RD_IFACE,
                        "NotifyPointerAxisDiscrete",
                        GLib.Variant("(oa{sv}ui)", (session, {}, 1, steps)),
                        None,
                        Gio.DBusCallFlags.NONE,
                        5000,
                        None,
                    )
            except Exception:
                bus.call_sync(
                    PORTAL_BUS,
                    PORTAL_PATH,
                    RD_IFACE,
                    "NotifyPointerAxis",
                    GLib.Variant("(oa{sv}dd)", (session, {"finish": GLib.Variant("b", True)}, float(dx), float(dy))),
                    None,
                    Gio.DBusCallFlags.NONE,
                    5000,
                    None,
                )

    def pointer_drag(
        self,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        button: str = "left",
        steps: int = 10,
    ) -> None:
        with self._io_lock:
            self._pointer_move_unlocked(x1, y1)
            self._pointer_button_unlocked(button, True)
            n = max(2, steps)
            try:
                for i in range(1, n + 1):
                    t = i / n
                    self._pointer_move_unlocked(x1 + (x2 - x1) * t, y1 + (y2 - y1) * t)
                    time.sleep(0.015)
            finally:
                self._pointer_button_unlocked(button, False)

    def _notify_keysym(self, keysym: int, pressed: bool) -> None:
        bus, session, _ = self._require_connected()
        bus.call_sync(
            PORTAL_BUS,
            PORTAL_PATH,
            RD_IFACE,
            "NotifyKeyboardKeysym",
            GLib.Variant("(oa{sv}iu)", (session, {}, int(keysym), 1 if pressed else 0)),
            None,
            Gio.DBusCallFlags.NONE,
            5000,
            None,
        )

    def key_combo(self, combo: str) -> None:
        modifiers, main_key = parse_key_combo(combo)
        mod_syms = [resolve_keysym(m) for m in modifiers]
        key_sym = resolve_keysym(main_key)
        with self._io_lock:
            for sym in mod_syms:
                self._notify_keysym(sym, True)
            try:
                self._notify_keysym(key_sym, True)
                self._notify_keysym(key_sym, False)
            finally:
                for sym in reversed(mod_syms):
                    self._notify_keysym(sym, False)

    def type_text(self, text: str) -> None:
        with self._io_lock:
            for ch in text:
                sym = char_to_keysym(ch)
                self._notify_keysym(sym, True)
                self._notify_keysym(sym, False)
                time.sleep(0.005)

    def screenshot(
        self,
        output_path: Path | None = None,
        region: tuple[int, int, int, int] | None = None,
        max_width: int | None = None,
    ) -> dict[str, Any]:
        with self._io_lock:
            self._require_connected()
            if self._appsink is None:
                raise BackendError("PipeWire capture pipeline is not running.")

            # Non-blocking check avoids stalling 2s on idle damage-driven Wayland screens.
            sample = self._appsink.emit("try-pull-sample", 0)
            if sample is None:
                sample = self._appsink.get_property("last-sample")
            if sample is None:
                sample = self._appsink.emit("try-pull-sample", 2 * Gst.SECOND)
            if sample is None:
                raise BackendError("No video frame received from PipeWire ScreenCast stream.")

        caps = sample.get_caps()
        struct = caps.get_structure(0)
        raw_w = int(struct.get_value("width"))
        raw_h = int(struct.get_value("height"))
        self._screen_size = (raw_w, raw_h)

        buf = sample.get_buffer()
        ok, map_info = buf.map(Gst.MapFlags.READ)
        if not ok:
            raise BackendError("Failed to map PipeWire frame buffer.")
        try:
            img = Image.frombytes("RGB", (raw_w, raw_h), bytes(map_info.data))
        finally:
            buf.unmap(map_info)

        offset_x, offset_y = 0, 0
        if region is not None:
            rx, ry, rw, rh = region
            x1 = max(0, min(raw_w, int(rx)))
            y1 = max(0, min(raw_h, int(ry)))
            x2 = max(x1 + 1, min(raw_w, x1 + int(rw)))
            y2 = max(y1 + 1, min(raw_h, y1 + int(rh)))
            img = img.crop((x1, y1, x2, y2))
            offset_x, offset_y = x1, y1

        scale_x = 1.0
        scale_y = 1.0
        if max_width and img.size[0] > max_width:
            ratio = max_width / img.size[0]
            new_h = max(1, int(round(img.size[1] * ratio)))
            scale_x = max_width / img.size[0]
            scale_y = new_h / img.size[1]
            img = img.resize((int(max_width), new_h), Image.Resampling.LANCZOS)

        ensure_dirs()
        target = Path(output_path) if output_path else SCREENSHOTS_DIR / f"shot-{int(time.time() * 1000)}.png"
        target.parent.mkdir(parents=True, exist_ok=True)
        img.save(target, format="PNG")

        return {
            "path": str(target),
            "width": img.size[0],
            "height": img.size[1],
            "screenWidth": raw_w,
            "screenHeight": raw_h,
            "scaleX": scale_x,
            "scaleY": scale_y,
            "offsetX": offset_x,
            "offsetY": offset_y,
        }

    def clipboard_get(self) -> str:
        try:
            proc = subprocess.run(
                ["wl-paste", "--no-newline"],
                capture_output=True,
                text=True,
                timeout=5,
            )
        except FileNotFoundError as exc:
            raise BackendError("wl-clipboard is not installed. Run: sudo apt install wl-clipboard") from exc
        if proc.returncode != 0:
            # Empty clipboard exits 1 in wl-paste
            if "Nothing is copied" in (proc.stderr or ""):
                return ""
            raise BackendError(f"wl-paste failed: {proc.stderr.strip()}")
        return proc.stdout

    def clipboard_set(self, text: str) -> None:
        # Redirect stdout/stderr to DEVNULL so wl-copy's forked daemon does not hold pipes open.
        try:
            proc = subprocess.run(
                ["wl-copy"],
                input=text,
                text=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
            )
        except FileNotFoundError as exc:
            raise BackendError("wl-clipboard is not installed. Run: sudo apt install wl-clipboard") from exc
        if proc.returncode != 0:
            raise BackendError(f"wl-copy failed with exit code {proc.returncode}")

    def _ensure_notif_subscription(self) -> None:
        if self._notif_sub_id is not None:
            return
        bus = self._ensure_bus()

        def _on_action(
            _conn: Any,
            _sender: str,
            _path: str,
            _iface: str,
            _signal: str,
            params: Any,
        ) -> None:
            nid, action, _param = params.unpack()
            if action == "continue":
                cb = self._handoff_callbacks.pop(str(nid), None)
                if cb:
                    cb()

        self._notif_sub_id = bus.signal_subscribe(
            PORTAL_BUS,
            NOTIF_IFACE,
            "ActionInvoked",
            PORTAL_PATH,
            None,
            Gio.DBusSignalFlags.NONE,
            _on_action,
        )

    def notify_handoff(
        self,
        handoff_id: str,
        message: str,
        on_continue: Callable[[], None],
    ) -> bool:
        self._handoff_callbacks[handoff_id] = on_continue
        try:
            bus = self._ensure_bus()
            self._ensure_notif_subscription()
            notif = {
                "title": GLib.Variant("s", "SkyLin — Action Required"),
                "body": GLib.Variant("s", message),
                "priority": GLib.Variant("s", "high"),
                "default-action": GLib.Variant("s", "continue"),
                "buttons": GLib.Variant(
                    "aa{sv}",
                    [
                        {
                            "label": GLib.Variant("s", "Continue"),
                            "action": GLib.Variant("s", "continue"),
                        }
                    ],
                ),
            }
            bus.call_sync(
                PORTAL_BUS,
                PORTAL_PATH,
                NOTIF_IFACE,
                "AddNotification",
                GLib.Variant("(sa{sv})", (handoff_id, notif)),
                None,
                Gio.DBusCallFlags.NONE,
                5000,
                None,
            )
            return True
        except Exception:
            try:
                subprocess.Popen(
                    ["notify-send", "-u", "critical", "SkyLin — Action Required", message],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                return True
            except OSError:
                return False

    def remove_handoff_notification(self, handoff_id: str) -> None:
        self._handoff_callbacks.pop(handoff_id, None)
        if self._bus is None:
            return
        try:
            self._bus.call_sync(
                PORTAL_BUS,
                PORTAL_PATH,
                NOTIF_IFACE,
                "RemoveNotification",
                GLib.Variant("(s)", (handoff_id,)),
                None,
                Gio.DBusCallFlags.NONE,
                2000,
                None,
            )
        except Exception:
            pass
