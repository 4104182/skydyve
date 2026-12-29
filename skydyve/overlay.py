"""Skydyve desktop HUD state and user-session D-Bus service.

The GNOME Shell extension renders the HUD and talks to ``org.skydyve.Overlay``
over the user session bus. This module owns the read-only state snapshot and
the small whitelist of HUD actions (mute/unmute/push-to-talk/greeting).
"""

from __future__ import annotations

import threading
from typing import Any, Callable

OVERLAY_BUS_NAME = "org.skydyve.Overlay"
OVERLAY_OBJECT_PATH = "/org/skydyve/Overlay"
OVERLAY_INTERFACE = "org.skydyve.Overlay"

OVERLAY_IFACE_XML = """
<node>
  <interface name="org.skydyve.Overlay">
    <method name="GetState">
      <arg type="a{sv}" direction="out" name="state"/>
    </method>
    <method name="Action">
      <arg type="s" direction="in" name="action"/>
      <arg type="a{sv}" direction="out" name="result"/>
    </method>
    <method name="SetPosition">
      <arg type="i" direction="in" name="x"/>
      <arg type="i" direction="in" name="y"/>
      <arg type="a{sv}" direction="out" name="result"/>
    </method>
    <signal name="StateChanged">
      <arg type="a{sv}" name="state"/>
    </signal>
  </interface>
</node>
"""

OVERLAY_ACTIONS = ("mute", "unmute", "pushToTalk", "replayGreeting", "dismissGreeting")

GREETING_TITLE = "SKYDYVE // ONLINE"
GREETING_LINES = (
    "Voice Mode & talk-back are model-powered by the AI agent using Skydyve.",
    'Say "Skydyve..." or press TALK; MUTE/UNMUTE persists across restarts.',
    "Live dictation (YOU) and model replies (SKYDYVE) print in the open bay.",
    "I see through AT-SPI2 accessibility, browser CDP, and geometry - never screenshots.",
    "Input runs in the background without stealing your focus, pointer, or clipboard.",
    "If an app blocks background input, I say so and wait for idle or handoff.",
)


def _variant(value: Any) -> Any:
    """Convert a JSON-like Python value into a GLib.Variant (caller imports GLib)."""
    from gi.repository import GLib

    if isinstance(value, bool):
        return GLib.Variant("b", value)
    if isinstance(value, int):
        return GLib.Variant("x", value)
    if isinstance(value, float):
        return GLib.Variant("d", float(value))
    if isinstance(value, (list, tuple)):
        return GLib.Variant("as", [str(v) for v in value])
    if isinstance(value, dict):
        return GLib.Variant(
            "a{sv}",
            {str(k): _variant(v) for k, v in value.items() if v is not None},
        )
    if value is None:
        return GLib.Variant("s", "")
    return GLib.Variant("s", str(value))


def state_to_variant(state: dict[str, Any]) -> Any:
    """Serialize the HUD state dict as a{sv}."""
    return _variant(state)


def reply_variant(state: dict[str, Any]) -> Any:
    """Serialize the HUD state dict as the (a{sv}) D-Bus reply/signal payload."""
    from gi.repository import GLib

    inner = {str(k): _variant(v) for k, v in state.items() if v is not None}
    return GLib.Variant("(a{sv})", (inner,))


class OverlayService:
    """Own ``org.skydyve.Overlay`` on the session bus and publish HUD state."""

    def __init__(
        self,
        state_provider: Callable[[], dict[str, Any]],
        action_handler: Callable[[str], dict[str, Any]],
        position_handler: Callable[[int, int], dict[str, Any]] | None = None,
    ) -> None:
        self._state_provider = state_provider
        self._action_handler = action_handler
        self._position_handler = position_handler
        self._lock = threading.RLock()
        self._connection: Any = None
        self._registration: Any = None
        self._owner_id: int = 0
        self._started = False

    @property
    def connected(self) -> bool:
        with self._lock:
            return self._connection is not None and self._registration is not None

    def start(self) -> bool:
        """Request the user-session bus name; returns False when Gio is unavailable."""
        try:
            import gi

            gi.require_version("Gio", "2.0")
            from gi.repository import Gio

            self._owner_id = Gio.bus_own_name(
                Gio.BusType.SESSION,
                OVERLAY_BUS_NAME,
                Gio.BusNameOwnerFlags.NONE,
                self._on_bus_acquired,
                None,
                self._on_name_lost,
            )
            with self._lock:
                self._started = True
            return True
        except Exception:
            return False

    def _on_bus_acquired(self, connection: Any, _name: str) -> None:
        try:
            import gi

            gi.require_version("Gio", "2.0")
            from gi.repository import Gio

            node = Gio.DBusNodeInfo.new_for_xml(OVERLAY_IFACE_XML)
            reg = connection.register_object(
                OVERLAY_OBJECT_PATH,
                node.interfaces[0],
                self._on_method_call,
                None,
                None,
            )
            with self._lock:
                self._connection = connection
                self._registration = reg
            self.publish()
        except Exception:
            with self._lock:
                self._connection = None
                self._registration = None

    def _on_name_lost(self, _connection: Any, _name: str) -> None:
        with self._lock:
            self._connection = None
            self._registration = None

    def _on_method_call(
        self,
        _connection: Any,
        _sender: str,
        _object_path: str,
        _interface_name: str,
        method_name: str,
        parameters: Any,
        invocation: Any,
    ) -> None:
        try:
            import gi

            gi.require_version("GLib", "2.0")
            from gi.repository import GLib

            if method_name == "GetState":
                invocation.return_value(reply_variant(self._state_provider()))
                return
            if method_name == "Action":
                values = parameters.unpack()
                action = str(values[0] if values else "")
                result = self._action_handler(action)
                if not isinstance(result, dict):
                    result = {"ok": bool(result)}
                invocation.return_value(reply_variant(result))
                self.publish()
                return
            if method_name == "SetPosition":
                values = parameters.unpack()
                try:
                    x = int(values[0]) if len(values) > 0 else 0
                    y = int(values[1]) if len(values) > 1 else 0
                except (TypeError, ValueError):
                    x, y = 0, 0
                if self._position_handler is not None:
                    result = self._position_handler(x, y)
                else:
                    result = {"ok": False, "error": "HUD position handler unavailable"}
                if not isinstance(result, dict):
                    result = {"ok": bool(result), "hudX": x, "hudY": y}
                invocation.return_value(reply_variant(result))
                self.publish()
                return
            invocation.return_dbus_error(
                "org.freedesktop.DBus.Error.UnknownMethod",
                f"Unknown overlay method: {method_name}",
            )
        except Exception as exc:
            try:
                invocation.return_dbus_error(
                    "org.skydyve.Overlay.Error",
                    str(exc),
                )
            except Exception:
                pass

    def publish(self, _state: dict[str, Any] | None = None) -> None:
        """Emit StateChanged on the GLib main loop (safe from worker threads)."""
        try:
            from gi.repository import GLib
        except Exception:
            return
        with self._lock:
            connection = self._connection
            registration = self._registration
        if connection is None or registration is None:
            return
        try:
            GLib.idle_add(self._emit_state)
        except Exception:
            pass

    def _emit_state(self) -> bool:
        with self._lock:
            connection = self._connection
            registration = self._registration
        if connection is None or registration is None:
            return False
        try:
            import gi

            gi.require_version("GLib", "2.0")
            from gi.repository import GLib

            connection.emit_signal(
                None,
                OVERLAY_OBJECT_PATH,
                OVERLAY_INTERFACE,
                "StateChanged",
                reply_variant(self._state_provider()),
            )
        except Exception:
            pass
        return False

    def stop(self) -> None:
        try:
            import gi

            gi.require_version("Gio", "2.0")
            from gi.repository import Gio

            with self._lock:
                connection = self._connection
                registration = self._registration
                owner_id = self._owner_id
                self._connection = None
                self._registration = None
                self._owner_id = 0
            if connection is not None and registration is not None:
                try:
                    connection.unregister_object(registration)
                except Exception:
                    pass
            if owner_id:
                Gio.bus_unown_name(owner_id)
        except Exception:
            pass
