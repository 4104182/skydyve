"""Background Skydyve daemon hosting the GLib MainLoop, portal session, and Unix socket RPC."""

from __future__ import annotations

import json
import os
import signal
import socketserver
import threading
from typing import Any

from skydyve.a11y.tree import enable_dbus_a11y_status
from skydyve.backends import create_backend
from skydyve.config import PID_PATH, SOCKET_PATH, configure_logging, ensure_dirs, load_settings, set_process_name
from skydyve.overlay import OverlayService
from skydyve.protocol import is_daemon_running
from skydyve.tools import SkydyveEngine

try:
    import gi

    gi.require_version("GLib", "2.0")
    from gi.repository import GLib
except Exception:  # pragma: no cover
    GLib = None



def _reject_json_constant(value: str) -> None:
    raise ValueError(f"Non-finite JSON constant not allowed: {value}")


class _UnixJSONRPCServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True


class SkydyveDaemon:
    """Runs the persistent desktop automation daemon."""

    def __init__(self) -> None:
        self.backend = create_backend()
        self.engine = SkydyveEngine(self.backend)
        self._loop: Any = GLib.MainLoop() if GLib is not None else None
        self._stop_event = threading.Event()
        self._server: _UnixJSONRPCServer | None = None
        self._overlay: OverlayService | None = None
        self._log = configure_logging()

    def _handle_rpc(self, method: str, params: dict[str, Any]) -> Any:
        if method == "ping":
            return {"pong": True}
        if method == "tool":
            name = str(params["name"])
            args = params.get("args") or {}
            meta = params.get("meta")
            if not isinstance(meta, dict):
                meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else None
            return self.engine.dispatch(name, args, meta=meta)
        if method == "register_client":
            cid = str(params.get("clientId") or "").strip()
            existing = False
            clients_map = getattr(self.engine, "_connected_clients", None)
            if cid and isinstance(clients_map, dict):
                existing = cid in clients_map
            res = self.engine.register_client(params)
            if not existing:
                self._log.info("MCP client connected: %s (id=%s)", res.get("name"), res.get("clientId"))
            return res
        if method == "unregister_client":
            cid = str(params.get("clientId") or "")
            res = self.engine.unregister_client(cid)
            self._log.info("MCP client disconnected: id=%s removed=%s", cid, res.get("removed"))
            return res
        if method == "pair":
            res = self.backend.connect(interactive=True)
            if (
                isinstance(res, dict)
                and res.get("connected")
                and load_settings().get("remoteAccessOnDemand", True)
            ):
                self.backend.release_session()
                return {**res, "paired": True, "connected": False, "standby": True, "onDemand": True}
            return res
        if method == "resume":
            return self.engine.resume_handoff(params.get("id"))
        if method == "overlay_state":
            return self.engine.overlay_state()
        if method == "overlay_action":
            act = str(params.get("action", ""))
            self._log.info("HUD action: %s", act)
            return self.engine.overlay_action(act)
        if method == "shutdown":
            self._log.info("Shutdown requested over RPC")
            threading.Timer(0.1, self.stop).start()
            return {"stopping": True}
        raise ValueError(f"Unknown RPC method: {method!r}")

    def stop(self) -> None:
        if self._stop_event.is_set():
            return
        self._stop_event.set()
        if self._server is not None:
            threading.Thread(target=self._server.shutdown, daemon=True).start()
        if self._loop is not None:
            GLib.idle_add(self._loop.quit)

    def _start_background_reconnect(self) -> bool:
        """Schedule silent portal reconnect only when on-demand mode is disabled."""
        if load_settings().get("remoteAccessOnDemand", True):
            return False
        threading.Thread(
            target=lambda: self.backend.connect(interactive=False),
            daemon=True,
        ).start()
        return False  # run once in GLib.idle_add

    def _start_voice(self) -> bool:
        """Start default-on Voice Mode once the main loop is running."""
        voice = getattr(self.engine, "voice", None)
        set_ucb = getattr(voice, "set_utterance_callback", None)
        if callable(set_ucb):
            try:
                set_ucb(
                    lambda entry: self._log.info(
                        "Voice utterance captured: id=%s dur=%sms engine=%s transcript=%s",
                        entry.get("id"),
                        entry.get("durationMs"),
                        entry.get("engine"),
                        (entry.get("transcript") or "<audio-only>")[:80],
                    )
                )
            except Exception:
                pass
        starter = getattr(self.engine, "start_voice_if_enabled", None)
        if callable(starter):
            try:
                res = starter()
                self._log.info("Voice startup: state=%s mode=%s listening=%s", res.get("state"), res.get("mode"), res.get("listening"))
            except Exception as exc:
                self._log.warning("Voice startup failed: %s", exc)
        return False  # run once in GLib.idle_add

    def _start_overlay(self) -> None:
        """Own org.skydyve.Overlay on the user session bus for the HUD."""
        try:
            overlay = OverlayService(
                self.engine.overlay_state,
                self.engine.overlay_action,
                getattr(self.engine, "set_overlay_position", None),
            )
            setter = getattr(self.engine, "set_overlay_notifier", None)
            if callable(setter):
                setter(overlay.publish)
            self._overlay = overlay
            ok = overlay.start()
            self._log.info("Overlay D-Bus service started: ok=%s", ok)
        except Exception as exc:
            self._log.warning("Overlay D-Bus service failed: %s", exc)
            self._overlay = None

    def serve_forever(self) -> None:
        # Single-instance: login autostart and agent/CLI starts can race; if a
        # healthy daemon already answers the socket, exit quietly.
        if is_daemon_running():
            return
        set_process_name(with_glib=True)
        ensure_dirs()
        self._log = configure_logging()
        self._log.info("Skydyve daemon starting (pid=%d socket=%s)", os.getpid(), SOCKET_PATH)
        settings = load_settings()
        if settings.get("autoEnableA11y", True):
            enable_dbus_a11y_status(enable=True)
        try:
            self.engine.start_background()
        except Exception:
            pass
        self._start_overlay()

        if SOCKET_PATH.exists():
            try:
                SOCKET_PATH.unlink()
            except OSError:
                pass
        PID_PATH.write_text(f"{os.getpid()}\n", encoding="utf-8")

        daemon_ref = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self) -> None:
                while True:
                    try:
                        raw = self.rfile.readline()
                    except OSError:
                        return
                    if not raw:
                        return
                    req_id = None
                    try:
                        req = json.loads(raw.decode("utf-8"), parse_constant=_reject_json_constant)
                        req_id = req.get("id")
                        method = str(req.get("method", ""))
                        params = req.get("params") or {}
                        result = daemon_ref._handle_rpc(method, params)
                        resp = {"id": req_id, "result": result}
                    except Exception as exc:
                        daemon_ref._log.exception("RPC error in %s: %s", req_id, exc)
                        resp = {
                            "id": req_id,
                            "error": {"code": -32000, "message": str(exc)},
                        }
                    try:
                        self.wfile.write((json.dumps(resp, allow_nan=False) + "\n").encode("utf-8"))
                        self.wfile.flush()
                    except OSError:
                        return

        self._server = _UnixJSONRPCServer(str(SOCKET_PATH), Handler)
        try:
            os.chmod(SOCKET_PATH, 0o600)
        except OSError:
            pass

        def _on_sig(_signum: int, _frame: Any) -> None:
            self.stop()

        signal.signal(signal.SIGTERM, _on_sig)
        signal.signal(signal.SIGINT, _on_sig)

        server_thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        server_thread.start()

        try:
            if self._loop is not None:
                GLib.idle_add(self._start_background_reconnect)
                GLib.idle_add(self._start_voice)
                self._loop.run()
            else:
                self._start_background_reconnect()
                self._start_voice()
                self._stop_event.wait()
        finally:
            self._log.info("Skydyve daemon stopping")
            if self._overlay is not None:
                try:
                    self._overlay.stop()
                except Exception:
                    pass
                self._overlay = None
            self.engine.shutdown()
            self.backend.disconnect()
            if self._server is not None:
                self._server.server_close()
            for p in (SOCKET_PATH, PID_PATH):
                try:
                    p.unlink()
                except OSError:
                    pass


def run_daemon() -> None:
    """Entry point for `skydyve serve`."""
    SkydyveDaemon().serve_forever()
