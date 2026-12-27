"""AT-SPI2 accessibility event listener source (GLib thread, compact delivery)."""

from __future__ import annotations

import threading
from typing import Any

from skydyve.context.world import WorldModel

try:
    import gi

    gi.require_version("Atspi", "2.0")
    gi.require_version("GLib", "2.0")
    from gi.repository import Atspi, GLib
except Exception:  # pragma: no cover - runtime check
    Atspi = None
    GLib = None

_EVENT_FILTERS = (
    "window:create",
    "window:activate",
    "window:deactivate",
    "window:close",
    "object:state-changed:checked",
    "object:state-changed:selected",
    "object:state-changed:expanded",
    "object:state-changed:disabled",
    "object:state-changed:pressed",
    "object:state-changed:focused",
    "object:property-change:accessible-name",
    "object:text-changed",
    "object:children-changed",
)


class AtspiSource:
    name = "atspi"

    def __init__(self, world: WorldModel, *, known_pids: Any = None) -> None:
        self.world = world
        self._known_pids = known_pids
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._listener: Any = None
        self._loop: Any = None
        self._started = False

    def start(self) -> bool:
        if self._started:
            return True
        if Atspi is None or GLib is None:
            self.world.set_source_health(self.name, False, "AT-SPI2 unavailable")
            return False
        try:
            Atspi.init()
            self._listener = Atspi.EventListener.new(self._on_event)
            for filt in _EVENT_FILTERS:
                try:
                    self._listener.register(filt)
                except Exception:
                    pass
            self._stop.clear()
            self._thread = threading.Thread(target=self._run_loop, daemon=True, name="skydyve-atspi-source")
            self._thread.start()
            self._started = True
            self.world.set_source_health(self.name, True, "listening")
            return True
        except Exception as exc:
            self.world.set_source_health(self.name, False, str(exc))
            return False

    def _run_loop(self) -> None:
        try:
            self._loop = GLib.MainLoop()
            if not self._stop.is_set():
                self._loop.run()
        except Exception:
            pass

    def stop(self) -> None:
        self._stop.set()
        loop = self._loop
        if loop is not None and GLib is not None:
            try:
                GLib.idle_add(loop.quit)
            except Exception:
                pass
        if self._listener is not None:
            try:
                for filt in _EVENT_FILTERS:
                    try:
                        self._listener.deregister(filt)
                    except Exception:
                        pass
            except Exception:
                pass
        self._started = False

    def _pid_allowed(self, pid: int) -> bool:
        if pid <= 0 or self._known_pids is None:
            return True
        try:
            known = self._known_pids()
            if not known:
                return True
            return pid in known
        except Exception:
            return True

    def emit(
        self,
        event_type: str,
        *,
        window: str | None = None,
        topic: str | None = None,
        summary: str = "",
        role: str = "",
        state: str = "",
        value: Any = None,
        name: str = "",
    ) -> dict[str, Any]:
        data: dict[str, Any] = {
            "window": window,
            "topic": topic or event_type,
            "summary": summary or event_type,
            "role": role,
            "state": state,
        }
        if name:
            data["name"] = name
        if value is not None:
            data["value"] = value
        if (role or "").lower() in ("password text", "password"):
            data["value"] = "<redacted>"
        ev = self.world.publish("atspi", event_type, data)
        if (role or "").lower() in ("dialog", "alert") and "window:create" in event_type:
            dialogs = self.world.get_state("dialogs") or []
            entry = {"window": window, "title": name or topic or "dialog", "role": role}
            if entry not in dialogs:
                dialogs = (dialogs + [entry])[-20:]
                self.world.set_dialogs(dialogs)
        return ev

    def _on_event(self, event: Any) -> None:
        try:
            etype = str(getattr(event, "type", "") or "")
            source = getattr(event, "source", None)
            app = getattr(event, "app", None)
            detail1 = getattr(event, "detail1", None)
            detail2 = getattr(event, "detail2", None)
            role = ""
            name = ""
            window = None
            pid = 0
            if source is not None:
                try:
                    role = str(source.get_role_name() or "").lower()
                except Exception:
                    pass
                try:
                    name = str(source.get_name() or "")[:120]
                except Exception:
                    pass
                try:
                    pid = int(source.get_process_id())
                except Exception:
                    pid = 0
                try:
                    if role in ("frame", "window", "dialog", "alert", "file chooser"):
                        window = f"pid:{pid}:{name}"
                except Exception:
                    pass
            if app is not None and not pid:
                try:
                    pid = int(app.get_process_id())
                except Exception:
                    pass
            if not self._pid_allowed(pid):
                return
            if etype.startswith("window:") or etype.startswith("object:state-changed:"):
                topic = f"{role} {name}".strip() or etype
                summary = f"{detail1}={detail2}" if detail1 is not None else etype
            elif etype.startswith("object:property-change:accessible-name"):
                topic = f"{role} name"
                summary = f"name={detail1 or name}"
            elif etype.startswith("object:text-changed"):
                topic = f"{role} text"
                summary = "text changed"
            else:
                topic = f"{role} {name}".strip() or etype
                summary = etype
            is_window = etype.startswith("window:") and role in ("frame", "window", "dialog", "alert")
            self.emit(
                etype.replace(":", "."),
                window=window if is_window else None,
                topic=topic,
                summary=summary,
                role=role,
                state=str(detail1 or ""),
                name=name,
                value=None if role == "password text" else name,
            )
            if role in ("password text", "password"):
                pass
        except Exception:
            pass
