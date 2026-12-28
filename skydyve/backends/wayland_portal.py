"""Wayland backend using XDG Desktop Portals (RemoteDesktop + ScreenCast) and PipeWire."""

from __future__ import annotations

import os
import shutil
import subprocess
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

from PIL import Image

from skydyve.backends.base import BackendError, DesktopBackend
from skydyve.backends.keys import char_to_keysym, parse_key_combo, resolve_keysym
from skydyve.backends.uinput import UInputDevice, can_type_ascii, uinput_available
from skydyve.config import (
    SCREENSHOTS_DIR,
    ensure_dirs,
    load_restore_token,
    load_settings,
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
SESSION_IFACE = "org.freedesktop.portal.Session"
RD_IFACE = "org.freedesktop.portal.RemoteDesktop"
SC_IFACE = "org.freedesktop.portal.ScreenCast"
NOTIF_IFACE = "org.freedesktop.portal.Notification"

_SESSION_INVALID_MARKERS = (
    "invalid session",
    "accessdenied",
    "unknownobject",
    "unknownmethod",
)

_EVDEV_BUTTONS = {
    "left": 272,
    "middle": 274,
    "right": 273,
}


def _is_session_invalid_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(marker in msg for marker in _SESSION_INVALID_MARKERS)


class PortalCancelledError(BackendError):
    """Raised when the user explicitly cancels a Wayland portal authorization prompt."""


class WaylandPortalBackend(DesktopBackend):
    """Hybrid Wayland backend: kernel /dev/uinput (when accessible) + hardened RemoteDesktop/ScreenCast portal."""

    session_type = "wayland"

    def __init__(
        self,
        *,
        auto_restart: bool | None = None,
        on_demand: bool | None = None,
        idle_timeout: float | None = None,
        restart_delay: float = 1.0,
        restart_cooldown: float = 3.0,
    ) -> None:
        settings = load_settings()
        self._lock = threading.Lock()
        self._io_lock = threading.Lock()
        self._lease_lock = threading.Lock()
        self._in_use_count: int = 0
        self._idle_timer: threading.Timer | None = None
        self._releasing: bool = False
        self._bus: Any = None
        self._session_handle: str | None = None
        self._session_closed_sub_id: int | None = None
        self._stream_id: int | None = None
        self._stream_ended: bool = False
        self._granted_devices: int = 0
        self._screen_size: tuple[int, int] = (0, 0)
        self._pipewire_fd: int | None = None
        self._pipeline: Any = None
        self._appsink: Any = None
        self._connected = False
        self._last_error: str | None = None
        self._handoff_callbacks: dict[str, Callable[[], None]] = {}
        self._notif_sub_id: int | None = None
        self._uinput: UInputDevice | None = None
        self._uinput_failed = False
        self._auto_restart = (
            bool(settings.get("autoRestartRemoteAccess", True))
            if auto_restart is None
            else bool(auto_restart)
        )
        self._on_demand = (
            bool(settings.get("remoteAccessOnDemand", True))
            if on_demand is None
            else bool(on_demand)
        )
        self._idle_timeout = (
            max(0.0, float(settings.get("remoteAccessIdleTimeoutSeconds", 0.0)))
            if idle_timeout is None
            else max(0.0, float(idle_timeout))
        )
        self._restart_delay = float(restart_delay)
        self._restart_cooldown = float(restart_cooldown)
        self._shutting_down = False
        self._user_cancelled = False
        self._last_auto_restart_at = 0.0
        self._restart_count = 0

    @contextmanager
    def session_lease(self) -> Iterator[None]:
        """Hold the Wayland portal session only for the active operation or batch."""
        with self._lease_lock:
            self._in_use_count += 1
            if self._idle_timer is not None:
                self._idle_timer.cancel()
                self._idle_timer = None
        try:
            yield
        finally:
            should_release_now = False
            with self._lease_lock:
                self._in_use_count = max(0, self._in_use_count - 1)
                if (
                    self._on_demand
                    and self._in_use_count == 0
                    and (self._connected or self._session_handle or self._pipeline)
                ):
                    if self._idle_timeout <= 0.0:
                        should_release_now = True
                    else:
                        if self._idle_timer is not None:
                            self._idle_timer.cancel()
                        t = threading.Timer(self._idle_timeout, self._release_if_idle)
                        t.daemon = True
                        self._idle_timer = t
                        t.start()
            if should_release_now:
                self.release_session()

    def _release_if_idle(self) -> None:
        with self._lease_lock:
            self._idle_timer = None
            if self._in_use_count > 0:
                return
        self.release_session()

    def release_session(self) -> bool:
        """Close the active Wayland portal session immediately while preserving pairing token and uinput."""
        with self._lease_lock:
            if self._idle_timer is not None:
                self._idle_timer.cancel()
                self._idle_timer = None
        with self._lock:
            if not (self._connected or self._session_handle or self._pipeline):
                return False
            self._releasing = True
            try:
                self._teardown_locked()
                self._last_error = None
                return True
            finally:
                self._releasing = False

    def _get_uinput(self) -> UInputDevice | None:
        if self._uinput_failed:
            return None
        if self._uinput is not None:
            return self._uinput
        if not uinput_available():
            return None
        try:
            self._uinput = UInputDevice()
            return self._uinput
        except Exception:
            self._uinput_failed = True
            return None

    def _detect_screen_size(self) -> tuple[int, int]:
        if self._screen_size != (0, 0):
            return self._screen_size
        try:
            import gi

            gi.require_version("Gdk", "3.0")
            from gi.repository import Gdk

            display = Gdk.Display.get_default()
            if display is not None:
                mon = display.get_primary_monitor() or display.get_monitor(0)
                if mon is not None:
                    geo = mon.get_geometry()
                    if geo.width > 0 and geo.height > 0:
                        self._screen_size = (int(geo.width), int(geo.height))
                        return self._screen_size
        except Exception:
            pass
        return (1920, 1080)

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
            self._shutting_down = False
            if interactive:
                self._user_cancelled = False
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
                        "Run `skydyve pair` (or `skydyve install`) and approve the Ubuntu GNOME "
                        "Remote Desktop / Screen Sharing prompt once."
                    ),
                }

            try:
                self._connect_locked(token=token)
                self._user_cancelled = False
                return self.status()
            except PortalCancelledError as exc:
                self._user_cancelled = True
                self._last_error = str(exc)
                self._teardown_locked()
                return {
                    "connected": False,
                    "cancelled": True,
                    "userCancelled": True,
                    "sessionType": self.session_type,
                    "needsPairing": True,
                    "hasRestoreToken": bool(load_restore_token()),
                    "error": str(exc),
                    "nextStep": (
                        "Run `skydyve pair` when ready to re-authorize Wayland Remote Desktop."
                    ),
                }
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
                        "Run `skydyve pair` to re-authorize the Wayland Remote Desktop portal."
                    ),
                }

    def _handle_session_closed(self, path: str) -> bool:
        """Tear down a closed Wayland session and auto-restart only if actively in use."""
        if self._shutting_down or self._releasing or path != self._session_handle:
            return False
        self._connected = False
        self._stream_ended = True
        self._last_error = "Wayland RemoteDesktop session closed by desktop or user."

        with self._lock:
            if self._session_handle == path:
                self._teardown_locked()

        if self._on_demand and self._in_use_count <= 0:
            return False

        if not self._auto_restart or self._shutting_down or self._user_cancelled:
            return False

        now = time.monotonic()
        if self._last_auto_restart_at > 0 and (now - self._last_auto_restart_at) < self._restart_cooldown:
            return False
        self._last_auto_restart_at = now

        if self._restart_delay > 0:
            time.sleep(self._restart_delay)

        if self._shutting_down or self._connected or self._user_cancelled:
            return False

        self._restart_count += 1
        self.connect(interactive=True)
        return True

    def _connect_locked(self, token: str | None) -> None:
        bus = self._ensure_bus()

        # 1. Create RemoteDesktop session
        handle_tok = f"skydyve_{uuid.uuid4().hex[:12]}"
        session_tok = f"skydyve_sess_{uuid.uuid4().hex[:12]}"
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

        def _on_session_closed(
            _conn: Any,
            _sender: str,
            path: str,
            _iface: str,
            _signal: str,
            _params: Any,
        ) -> None:
            if self._shutting_down or path != self._session_handle:
                return
            threading.Thread(
                target=self._handle_session_closed,
                args=(path,),
                daemon=True,
            ).start()

        self._session_closed_sub_id = bus.signal_subscribe(
            PORTAL_BUS,
            SESSION_IFACE,
            "Closed",
            session_handle,
            None,
            Gio.DBusSignalFlags.NONE,
            _on_session_closed,
        )

        # 2. SelectDevices (persistence options live ONLY here per FreeDesktop spec)
        handle_tok = f"skydyve_{uuid.uuid4().hex[:12]}"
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
        handle_tok = f"skydyve_{uuid.uuid4().hex[:12]}"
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
        handle_tok = f"skydyve_{uuid.uuid4().hex[:12]}"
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
        if code == 1:
            raise PortalCancelledError("RemoteDesktop.Start cancelled by user (code=1)")
        if code != 0:
            raise BackendError(f"RemoteDesktop.Start failed (code={code})")

        new_token = res.get("restore_token")
        if isinstance(new_token, str) and new_token.strip():
            save_restore_token(new_token)

        self._granted_devices = int(res["devices"]) if "devices" in res else 7
        self._stream_ended = False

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

    def _check_stream_alive_locked(self) -> bool:
        if self._stream_ended:
            return False
        if self._appsink is not None:
            try:
                if bool(self._appsink.get_property("eos")):
                    self._stream_ended = True
                    self._connected = False
                    self._last_error = "PipeWire ScreenCast stream reached EOS."
                    return False
            except Exception:
                pass
        if self._pipeline is not None and Gst is not None:
            try:
                gst_bus = self._pipeline.get_bus()
                if gst_bus is not None:
                    msg = gst_bus.pop_filtered(Gst.MessageType.EOS | Gst.MessageType.ERROR)
                    if msg is not None:
                        self._stream_ended = True
                        self._connected = False
                        self._last_error = (
                            "PipeWire ScreenCast stream reached EOS."
                            if msg.type == Gst.MessageType.EOS
                            else "PipeWire ScreenCast stream error."
                        )
                        return False
            except Exception:
                pass
        return True

    def _teardown_locked(self) -> None:
        if self._session_closed_sub_id is not None and self._bus is not None:
            try:
                self._bus.signal_unsubscribe(self._session_closed_sub_id)
            except Exception:
                pass
            self._session_closed_sub_id = None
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
                    SESSION_IFACE,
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
        self._granted_devices = 0
        self._stream_ended = False
        self._connected = False

    def disconnect(self) -> None:
        with self._lease_lock:
            if self._idle_timer is not None:
                self._idle_timer.cancel()
                self._idle_timer = None
        with self._lock:
            self._shutting_down = True
            self._teardown_locked()
            if self._uinput is not None:
                self._uinput.close()
                self._uinput = None
            if self._notif_sub_id is not None and self._bus is not None:
                try:
                    self._bus.signal_unsubscribe(self._notif_sub_id)
                except Exception:
                    pass
                self._notif_sub_id = None

    def status(self) -> dict[str, Any]:
        has_token = bool(load_restore_token())
        has_uinput = uinput_available()
        standby = bool(self._on_demand and not self._connected and has_token and not self._user_cancelled)
        input_backend = "uinput" if has_uinput else "portal"
        input_enabled = bool(has_uinput or (self._connected and self._granted_devices) or standby)
        info: dict[str, Any] = {
            "connected": self._connected,
            "sessionType": self.session_type,
            "inputBackend": input_backend,
            "uinputAvailable": has_uinput,
            "grantedDevices": self._granted_devices,
            "inputEnabled": input_enabled,
            "autoRestart": self._auto_restart,
            "onDemand": self._on_demand,
            "standby": standby,
            "inUse": self._in_use_count > 0,
            "idleTimeoutSeconds": self._idle_timeout,
            "userCancelled": self._user_cancelled,
            "restartCount": self._restart_count,
            "hasRestoreToken": has_token,
            "screenSize": list(self._screen_size) if self._screen_size != (0, 0) else None,
            "streamId": self._stream_id,
        }
        if self._connected and self._granted_devices == 0 and not has_uinput:
            info["needsPairing"] = True
            info["nextStep"] = (
                "Re-run `skydyve pair` and enable 'Allow remote interaction' in the GNOME prompt."
            )
        elif not self._connected:
            if standby:
                info["needsPairing"] = False
            else:
                info["needsPairing"] = not has_uinput and not shutil.which("grim")
                if self._last_error:
                    info["error"] = self._last_error
                if has_uinput:
                    info["nextStep"] = (
                        "Kernel /dev/uinput input is active. Run `skydyve pair` only if you need "
                        "Wayland ScreenCast screenshots or OCR fallback."
                    )
                else:
                    info["nextStep"] = (
                        "Run `skydyve pair` (or `skydyve install`) and approve the Ubuntu GNOME "
                        "Remote Desktop / Screen Sharing prompt once."
                    )
        return info

    def _require_connected(self) -> tuple[Any, str, int]:
        if not self._connected:
            self.connect(interactive=False)
        if not self._connected or self._bus is None or not self._session_handle or self._stream_id is None:
            raise BackendError(
                "Wayland portal is not paired yet. Run `skydyve pair` (or `skydyve install`) "
                "and approve the GNOME Remote Desktop prompt once."
            )
        return self._bus, self._session_handle, self._stream_id

    def _call_remote_desktop(
        self,
        method: str,
        args_builder: Callable[[str, int], Any],
    ) -> None:
        bus, session, stream_id = self._require_connected()
        if self._granted_devices == 0:
            raise BackendError(
                "Wayland RemoteDesktop session has no input devices granted. "
                "Re-run `skydyve pair` and enable 'Allow remote interaction'."
            )
        try:
            bus.call_sync(
                PORTAL_BUS,
                PORTAL_PATH,
                RD_IFACE,
                method,
                args_builder(session, stream_id),
                None,
                Gio.DBusCallFlags.NONE,
                5000,
                None,
            )
        except Exception as exc:
            if not _is_session_invalid_error(exc):
                raise
            # Session died on compositor side: tear down and attempt one silent reconnect.
            with self._lock:
                self._teardown_locked()
            self.connect(interactive=False)
            if not self._connected or self._bus is None or not self._session_handle or self._stream_id is None:
                raise BackendError(
                    "Wayland RemoteDesktop session was closed or expired. "
                    "Run `skydyve pair` once to reconnect."
                ) from exc
            if self._granted_devices == 0:
                raise BackendError(
                    "Reconnected Wayland session has no input devices granted. "
                    "Re-run `skydyve pair` and enable 'Allow remote interaction'."
                ) from exc
            self._bus.call_sync(
                PORTAL_BUS,
                PORTAL_PATH,
                RD_IFACE,
                method,
                args_builder(self._session_handle, self._stream_id),
                None,
                Gio.DBusCallFlags.NONE,
                5000,
                None,
            )

    def pointer_move(self, x: float, y: float) -> None:
        uinput = self._get_uinput()
        if uinput is not None:
            sw, sh = self._detect_screen_size()
            uinput.move_abs(x, y, sw, sh)
            return
        with self.session_lease():
            with self._io_lock:
                self._pointer_move_unlocked(x, y)

    def pointer_move_relative(self, dx: float, dy: float) -> None:
        uinput = self._get_uinput()
        if uinput is not None:
            uinput.move_rel(dx, dy)
            return
        with self.session_lease():
            with self._io_lock:
                self._call_remote_desktop(
                    "NotifyPointerMotion",
                    lambda session, _sid: GLib.Variant("(oa{sv}dd)", (session, {}, float(dx), float(dy))),
                )

    def pointer_move_smooth(
        self,
        x: float,
        y: float,
        steps: int = 12,
        duration_ms: int = 180,
    ) -> None:
        uinput = self._get_uinput()
        if uinput is not None:
            sw, sh = self._detect_screen_size()
            uinput.move_smooth(x, y, sw, sh, steps=steps, duration_ms=duration_ms)
            return
        self.pointer_move(x, y)

    def _pointer_move_unlocked(self, x: float, y: float) -> None:
        self._call_remote_desktop(
            "NotifyPointerMotionAbsolute",
            lambda session, stream_id: GLib.Variant(
                "(oa{sv}udd)", (session, {}, stream_id, float(x), float(y))
            ),
        )

    def pointer_button(self, button: str, pressed: bool) -> None:
        uinput = self._get_uinput()
        if uinput is not None:
            uinput.button(button, pressed)
            return
        with self.session_lease():
            with self._io_lock:
                self._pointer_button_unlocked(button, pressed)

    def _pointer_button_unlocked(self, button: str, pressed: bool) -> None:
        code = _EVDEV_BUTTONS.get(button.lower(), 272)
        state = 1 if pressed else 0
        self._call_remote_desktop(
            "NotifyPointerButton",
            lambda session, _sid: GLib.Variant("(oa{sv}iu)", (session, {}, code, state)),
        )

    def pointer_click(
        self,
        x: float | None = None,
        y: float | None = None,
        button: str = "left",
        count: int = 1,
    ) -> None:
        uinput = self._get_uinput()
        if uinput is not None:
            sw, sh = self._detect_screen_size()
            uinput.click(x, y, sw, sh, button=button, count=count)
            return
        with self.session_lease():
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
        uinput = self._get_uinput()
        if uinput is not None:
            sw, sh = self._detect_screen_size()
            uinput.scroll(dx=dx, dy=dy, x=x, y=y, screen_w=sw, screen_h=sh)
            return
        with self.session_lease():
            with self._io_lock:
                if x is not None and y is not None:
                    self._pointer_move_unlocked(x, y)
                try:
                    if dy:
                        steps = int(round(dy / 120.0)) if abs(dy) >= 120 else (1 if dy > 0 else -1)
                        self._call_remote_desktop(
                            "NotifyPointerAxisDiscrete",
                            lambda session, _sid: GLib.Variant("(oa{sv}ui)", (session, {}, 0, steps)),
                        )
                    if dx:
                        steps = int(round(dx / 120.0)) if abs(dx) >= 120 else (1 if dx > 0 else -1)
                        self._call_remote_desktop(
                            "NotifyPointerAxisDiscrete",
                            lambda session, _sid: GLib.Variant("(oa{sv}ui)", (session, {}, 1, steps)),
                        )
                except BackendError:
                    raise
                except Exception:
                    self._call_remote_desktop(
                        "NotifyPointerAxis",
                        lambda session, _sid: GLib.Variant(
                            "(oa{sv}dd)",
                            (session, {"finish": GLib.Variant("b", True)}, float(dx), float(dy)),
                        ),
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
        uinput = self._get_uinput()
        if uinput is not None:
            sw, sh = self._detect_screen_size()
            uinput.drag(x1, y1, x2, y2, sw, sh, button=button, steps=steps)
            return
        with self.session_lease():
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
        self._call_remote_desktop(
            "NotifyKeyboardKeysym",
            lambda session, _sid: GLib.Variant(
                "(oa{sv}iu)", (session, {}, int(keysym), 1 if pressed else 0)
            ),
        )

    def key_combo(self, combo: str) -> None:
        uinput = self._get_uinput()
        if uinput is not None:
            try:
                uinput.key_combo(combo)
                return
            except ValueError:
                pass
        modifiers, main_key = parse_key_combo(combo)
        mod_syms = [resolve_keysym(m) for m in modifiers]
        key_sym = resolve_keysym(main_key)
        with self.session_lease():
            with self._io_lock:
                for sym in mod_syms:
                    self._notify_keysym(sym, True)
                try:
                    self._notify_keysym(key_sym, True)
                    self._notify_keysym(key_sym, False)
                finally:
                    for sym in reversed(mod_syms):
                        self._notify_keysym(sym, False)

    def type_text(self, text: str, *, delay_ms: float | None = None) -> None:
        d_ms = 20.0 if delay_ms is None else max(0.0, float(delay_ms))
        sleep_s = d_ms / 1000.0
        payload = str(text)
        total = len(payload)
        uinput = self._get_uinput()
        if uinput is not None and can_type_ascii(payload):
            uinput.type_text(payload, delay_ms=d_ms)
            return
        with self.session_lease():
            with self._io_lock:
                for idx, ch in enumerate(payload):
                    if uinput is not None and can_type_ascii(ch):
                        uinput.type_char(ch)
                    else:
                        sym = char_to_keysym(ch)
                        self._notify_keysym(sym, True)
                        self._notify_keysym(sym, False)
                    if sleep_s > 0 and idx + 1 < total:
                        time.sleep(sleep_s)

    def _screenshot_grim(
        self,
        output_path: Path | None,
        region: tuple[int, int, int, int] | None,
        max_width: int | None,
    ) -> dict[str, Any]:
        ensure_dirs()
        target = Path(output_path) if output_path else SCREENSHOTS_DIR / f"shot-{int(time.time() * 1000)}.png"
        target.parent.mkdir(parents=True, exist_ok=True)
        cmd = ["grim"]
        if region is not None:
            rx, ry, rw, rh = region
            cmd.extend(["-g", f"{int(rx)},{int(ry)} {int(rw)}x{int(rh)}"])
        cmd.append(str(target))
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        if proc.returncode != 0:
            raise BackendError(f"grim screenshot failed: {proc.stderr.strip()}")
        with Image.open(target) as raw_img:
            img = raw_img.convert("RGB")
        raw_w, raw_h = self._detect_screen_size()
        offset_x, offset_y = (int(region[0]), int(region[1])) if region is not None else (0, 0)
        scale_x = 1.0
        scale_y = 1.0
        if max_width and img.size[0] > max_width:
            ratio = max_width / img.size[0]
            new_h = max(1, int(round(img.size[1] * ratio)))
            scale_x = max_width / img.size[0]
            scale_y = new_h / img.size[1]
            img = img.resize((int(max_width), new_h), Image.Resampling.LANCZOS)
            img.save(target, format="PNG", compress_level=1)
        return {
            "path": str(target),
            "width": img.size[0],
            "height": img.size[1],
            "screenWidth": raw_w if region is not None else img.size[0],
            "screenHeight": raw_h if region is not None else img.size[1],
            "scaleX": scale_x,
            "scaleY": scale_y,
            "offsetX": offset_x,
            "offsetY": offset_y,
        }

    def capture_image(self) -> tuple[Image.Image, int, int]:
        """Capture the current PipeWire frame directly as an in-memory PIL Image (no disk I/O)."""
        if not self._connected and shutil.which("grim"):
            ensure_dirs()
            tmp = SCREENSHOTS_DIR / f"ocr-{int(time.time() * 1000)}.png"
            try:
                meta = self._screenshot_grim(tmp, None, None)
                with Image.open(tmp) as raw_img:
                    return raw_img.convert("RGB"), int(meta["screenWidth"]), int(meta["screenHeight"])
            finally:
                try:
                    tmp.unlink()
                except OSError:
                    pass

        with self.session_lease():
            with self._io_lock:
                self._require_connected()
                if not self._check_stream_alive_locked():
                    with self._lock:
                        self._teardown_locked()
                    self.connect(interactive=False)
                    if not self._connected or not self._check_stream_alive_locked():
                        raise BackendError(
                            "Wayland ScreenCast stream ended or session was closed. "
                            "Run `skydyve pair` once to reconnect."
                        )
                if self._appsink is None:
                    raise BackendError("PipeWire capture pipeline is not running.")

                sample = self._appsink.emit("try-pull-sample", 0)
                if sample is None:
                    sample = self._appsink.get_property("last-sample")
                if sample is None:
                    sample = self._appsink.emit("try-pull-sample", 3 * Gst.SECOND)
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
            return img, raw_w, raw_h

    def screenshot(
        self,
        output_path: Path | None = None,
        region: tuple[int, int, int, int] | None = None,
        max_width: int | None = None,
    ) -> dict[str, Any]:
        # On wlroots compositors (Sway/Hyprland), grim captures immediately with zero portal setup.
        if not self._connected and shutil.which("grim"):
            return self._screenshot_grim(output_path, region, max_width)

        img, raw_w, raw_h = self.capture_image()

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
        img.save(target, format="PNG", compress_level=1)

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
                "title": GLib.Variant("s", "Skydyve — Action Required"),
                "body": GLib.Variant("s", message),
                "icon": GLib.Variant("s", "skydyve"),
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
                    ["notify-send", "-i", "skydyve", "-u", "critical", "Skydyve — Action Required", message],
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
