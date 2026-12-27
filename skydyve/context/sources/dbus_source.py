"""D-Bus signal source (MPRIS, login1 lock/sleep, UPower, NetworkManager)."""

from __future__ import annotations

import threading
from typing import Any

from skydyve.context.world import WorldModel

try:
    import gi

    gi.require_version("Gio", "2.0")
    gi.require_version("GLib", "2.0")
    from gi.repository import Gio, GLib
except Exception:  # pragma: no cover - runtime check
    Gio = None
    GLib = None


class DbusSource:
    name = "dbus"

    def __init__(self, world: WorldModel) -> None:
        self.world = world
        self._started = False
        self._subs: list[int] = []
        self._connections: list[Any] = []
        self._loop: Any = None

    def start(self) -> bool:
        if self._started:
            return True
        if Gio is None or GLib is None:
            self.world.set_source_health(self.name, False, "Gio unavailable")
            return False
        subscribed = 0
        try:
            session = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            try:
                session.call_sync(
                    "org.freedesktop.DBus",
                    "/org/freedesktop/DBus",
                    "org.freedesktop.DBus",
                    "AddMatch",
                    GLib.Variant("(s)", ("type='signal',interface='org.mpris.MediaPlayer2.Player'",)),
                    None,
                    Gio.DBusCallFlags.NONE,
                    1000,
                    None,
                )
            except Exception:
                pass
            sid = session.signal_subscribe(
                None,
                "org.mpris.MediaPlayer2.Player",
                "PropertiesChanged",
                None,
                None,
                Gio.DBusSignalFlags.NONE,
                lambda conn, sender, path, iface, sig, params: self._on_mpris(sender, params),
            )
            self._subs.append(sid)
            self._connections.append(session)
            subscribed += 1
        except Exception:
            pass

        try:
            system = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
            for iface, member in (
                ("org.freedesktop.login1.Manager", "PrepareForSleep"),
                ("org.freedesktop.login1.Manager", "SessionLock"),
                ("org.freedesktop.login1.Manager", "SessionUnlock"),
                ("org.freedesktop.UPower.Device", None),
                ("org.freedesktop.NetworkManager", "StateChanged"),
            ):
                try:
                    sid = system.signal_subscribe(
                        None,
                        iface,
                        member,
                        None,
                        None,
                        Gio.DBusSignalFlags.NONE,
                        lambda conn, sender, path, ifc, sig, params, _ifc=iface: self._on_system(_ifc, sig, params),
                    )
                    self._subs.append(sid)
                    subscribed += 1
                except Exception:
                    continue
            self._connections.append(system)
        except Exception:
            pass

        self._started = True
        if subscribed:
            self._loop = GLib.MainLoop()
            threading.Thread(target=self._run_loop, daemon=True, name="skydyve-dbus-source").start()
            self.world.set_source_health(self.name, True, f"{subscribed} subscriptions")
            return True
        self.world.set_source_health(self.name, False, "no subscriptions")
        return False

    def _run_loop(self) -> None:
        try:
            self._loop.run()
        except Exception:
            pass

    def stop(self) -> None:
        self._started = False
        loop = self._loop
        if loop is not None and GLib is not None:
            try:
                GLib.idle_add(loop.quit)
            except Exception:
                pass
        for conn, sid in zip(self._connections, self._subs):
            try:
                conn.signal_unsubscribe(sid)
            except Exception:
                pass

    def _on_mpris(self, sender: str | None, params: Any) -> None:
        try:
            data = params.unpack() if params is not None else []
            iface = data[0] if len(data) > 0 else ""
            changed = data[1] if len(data) > 1 else {}
            keys = sorted(changed.keys())[:8] if isinstance(changed, dict) else []
            self.world.publish(
                "dbus",
                "dbus.mpris",
                {
                    "topic": "mpris",
                    "summary": f"player {sender} changed: {','.join(keys)}",
                    "keys": keys,
                },
            )
        except Exception:
            pass

    def _on_system(self, iface: str, member: str, params: Any) -> None:
        try:
            args = params.unpack() if params is not None else []
        except Exception:
            args = []
        sys_state = dict(self.world.get_state("system") or {})
        if member == "PrepareForSleep":
            sleeping = bool(args[0]) if args else False
            sys_state["sleeping"] = sleeping
            self.world.publish("dbus", "system.sleep", {"topic": "sleep", "summary": f"prepare for sleep={sleeping}"})
        elif member == "SessionLock":
            sys_state["locked"] = True
            self.world.publish("dbus", "system.lock", {"topic": "lock", "summary": "session locked"})
        elif member == "SessionUnlock":
            sys_state["locked"] = False
            self.world.publish("dbus", "system.unlock", {"topic": "lock", "summary": "session unlocked"})
        elif member == "StateChanged":
            sys_state["networkState"] = args[0] if args else None
            self.world.publish("dbus", "system.network", {"topic": "network", "summary": f"network state {args[:1]}"})
        else:
            self.world.publish("dbus", "system.other", {"topic": "system", "summary": f"{iface} {member}"})
        self.world.update_state(system=sys_state)
