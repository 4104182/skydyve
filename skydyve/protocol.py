"""Unix domain socket JSON-RPC client and background daemon lifecycle helpers."""

from __future__ import annotations

import json
import math
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid
from typing import Any

from skydyve.config import LOG_PATH, PID_PATH, PROCESS_NAME, SOCKET_PATH, ensure_dirs



def _reject_json_constant(value: str) -> None:
    raise ValueError(f"Non-finite JSON constant not allowed: {value}")

class DaemonError(RuntimeError):
    """Raised when the Skydyve daemon cannot be reached or returns an error."""


def is_daemon_running(timeout: float = 0.5) -> bool:
    """Return True if the daemon Unix socket is accepting connections."""
    if not SOCKET_PATH.exists():
        return False
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect(str(SOCKET_PATH))
        return True
    except OSError:
        return False
    finally:
        sock.close()


def start_daemon_background(wait_seconds: float = 5.0) -> bool:
    """Start `skydyve serve` detached and wait for its socket to become ready."""
    if is_daemon_running():
        return True
    ensure_dirs()
    log_fh = open(LOG_PATH, "a", encoding="utf-8")
    env = dict(os.environ)
    # Ensure the repo root is importable when running straight from source
    repo_root = str(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    existing_pp = env.get("PYTHONPATH", "")
    if repo_root not in existing_pp.split(os.pathsep):
        env["PYTHONPATH"] = f"{repo_root}{os.pathsep}{existing_pp}" if existing_pp else repo_root
    try:
        # Use argv[0]="Skydyve" on system Python so ps/cmdline show Skydyve cleanly;
        # keep sys.executable inside virtualenvs so pyvenv.cfg resolves properly.
        if sys.prefix == sys.base_prefix:
            cmd = [PROCESS_NAME, "-m", "skydyve", "serve"]
        else:
            cmd = [sys.executable, "-m", "skydyve", "serve"]
        subprocess.Popen(
            cmd,
            executable=sys.executable,
            stdin=subprocess.DEVNULL,
            stdout=log_fh,
            stderr=log_fh,
            start_new_session=True,
            close_fds=True,
            env=env,
        )
    finally:
        log_fh.close()

    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        if is_daemon_running(timeout=0.3):
            return True
        time.sleep(0.08)
    return is_daemon_running(timeout=0.5)


def stop_daemon(wait_seconds: float = 3.0) -> bool:
    """Gracefully stop the running daemon via RPC, then SIGTERM fallback."""
    if is_daemon_running():
        try:
            send_request("shutdown", {}, timeout=2.0, auto_start=False)
        except DaemonError:
            pass
        deadline = time.monotonic() + wait_seconds
        while time.monotonic() < deadline:
            if not is_daemon_running(timeout=0.2):
                return True
            time.sleep(0.08)

    # Fallback: PID file SIGTERM
    if PID_PATH.exists():
        try:
            pid = int(PID_PATH.read_text(encoding="utf-8").strip())
            os.kill(pid, signal.SIGTERM)
            deadline = time.monotonic() + wait_seconds
            while time.monotonic() < deadline:
                try:
                    os.kill(pid, 0)
                    time.sleep(0.08)
                except OSError:
                    break
        except (OSError, ValueError):
            pass
        try:
            PID_PATH.unlink()
        except OSError:
            pass
    try:
        if SOCKET_PATH.exists() and not is_daemon_running(timeout=0.2):
            SOCKET_PATH.unlink()
    except OSError:
        pass
    return not is_daemon_running(timeout=0.2)


def _safe_nonneg_float(value: Any, fallback: float) -> float:
    """Parse a finite non-negative float, rejecting bool/None/NaN/inf/invalid strings."""
    if isinstance(value, bool) or value is None:
        return fallback
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return fallback
    if not math.isfinite(parsed):
        return fallback
    return max(0.0, parsed)


def compute_tool_timeout(
    tool_name: str,
    args: dict[str, Any] | None = None,
    default: float = 60.0,
) -> float:
    """Compute an appropriate Unix socket timeout for long-running tools."""
    params = args or {}
    name = tool_name.replace("-", "_")
    if name == "handoff":
        return max(default, _safe_nonneg_float(params.get("timeout"), 300.0) + 15.0)
    if name == "wait_for":
        return max(default, _safe_nonneg_float(params.get("timeout"), 10.0) + 15.0)
    if name == "system":
        return 15.0
    if name in ("type", "fill", "window_input") or (
        name == "browser" and str(params.get("action") or "").lower() == "fill"
    ):
        if not params.get("paste") and params.get("sequential", True) is not False:
            txt_len = len(str(params.get("text") or ""))
            delay_ms = _safe_nonneg_float(params.get("delayMs"), 20.0)
            if txt_len > 0:
                return max(default, (txt_len * delay_ms / 1000.0) + 30.0)
    if name == "voice":
        action = str(params.get("action") or "status").lower().replace("-", "_")
        if action == "listen":
            return max(
                default,
                _safe_nonneg_float(params.get("timeout"), 8.0)
                + _safe_nonneg_float(params.get("maxDuration"), 15.0)
                + 20.0,
            )
        if action == "wait":
            return max(default, _safe_nonneg_float(params.get("timeout"), 30.0) + 15.0)
        if action == "calibrate":
            return max(default, _safe_nonneg_float(params.get("duration"), 2.0) + 15.0)
    if name == "run_steps":
        steps = params.get("steps") or []
        total = 120.0
        if isinstance(steps, list):
            for step in steps:
                if isinstance(step, dict):
                    s_name = str(step.get("tool", ""))
                    s_args = step.get("args") or {}
                    if s_name in ("handoff", "wait_for"):
                        total += compute_tool_timeout(s_name, s_args, default=15.0)
                    else:
                        total += 15.0
        return max(default, total)
    return default


def _connect_daemon_socket(timeout: float) -> socket.socket:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect(str(SOCKET_PATH))
        return sock
    except OSError:
        sock.close()
        raise


def _read_rpc_response(sock: socket.socket, line_buf: bytearray | None = None) -> dict[str, Any]:
    buf = line_buf if line_buf is not None else bytearray()
    while True:
        nl = buf.find(b"\n")
        if nl != -1:
            raw_line = bytes(buf[:nl])
            del buf[: nl + 1]
            break
        chunk = sock.recv(65536)
        if not chunk:
            if not buf:
                raise DaemonError("Empty response from Skydyve daemon.")
            raw_line = bytes(buf)
            buf.clear()
            break
        buf.extend(chunk)
    line = raw_line.decode("utf-8", errors="replace")
    try:
        resp = json.loads(line, parse_constant=_reject_json_constant)
    except (json.JSONDecodeError, ValueError) as exc:
        raise DaemonError(f"Invalid JSON from daemon: {line[:200]}") from exc
    if resp.get("error"):
        err = resp["error"]
        msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
        raise DaemonError(msg)
    return resp


class DaemonClient:
    """Thread-safe persistent keep-alive Unix socket client for the Skydyve daemon."""

    def __init__(
        self,
        *,
        auto_start: bool = True,
        on_reconnect: Any = None,
    ) -> None:
        self._auto_start = auto_start
        self._on_reconnect = on_reconnect
        self._in_reconnect = False
        self._lock = threading.RLock()
        self._sock: socket.socket | None = None
        self._buf = bytearray()

    def _ensure_socket(self, timeout: float) -> socket.socket:
        if self._sock is not None:
            self._sock.settimeout(timeout)
            return self._sock
        try:
            sock = _connect_daemon_socket(timeout)
        except OSError:
            if not self._auto_start:
                raise DaemonError("Skydyve daemon is not running.")
            if not start_daemon_background():
                raise DaemonError(f"Failed to start Skydyve daemon. Check logs at {LOG_PATH}")
            sock = _connect_daemon_socket(timeout)
        self._sock = sock
        self._buf = bytearray()
        cb = self._on_reconnect
        if callable(cb) and not self._in_reconnect:
            self._in_reconnect = True
            try:
                cb(self)
            except Exception:
                pass
            finally:
                self._in_reconnect = False
        return sock

    def _reset_locked(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        self._buf = bytearray()

    def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        timeout: float = 60.0,
        *,
        meta: dict[str, Any] | None = None,
    ) -> Any:
        req_id = uuid.uuid4().hex
        payload_params = dict(params or {})
        if meta:
            payload_params["meta"] = dict(meta)
        raw = (
            json.dumps({"id": req_id, "method": method, "params": payload_params}, allow_nan=False) + "\n"
        ).encode("utf-8")
        with self._lock:
            for attempt in range(2):
                had_existing = self._sock is not None
                try:
                    sock = self._ensure_socket(timeout)
                    sock.sendall(raw)
                    resp = _read_rpc_response(sock, self._buf)
                    return resp.get("result")
                except (OSError, DaemonError) as exc:
                    self._reset_locked()
                    # Retry once transparently if a stale keep-alive socket broke mid-call
                    if attempt == 0 and had_existing and isinstance(exc, (OSError, DaemonError)):
                        if "Daemon communication error" in str(exc) or "Empty response" in str(exc) or isinstance(exc, OSError):
                            continue
                    if isinstance(exc, OSError):
                        raise DaemonError(f"Daemon communication error: {exc}") from exc
                    raise

    def close(self) -> None:
        with self._lock:
            self._reset_locked()


def send_request(
    method: str,
    params: dict[str, Any] | None = None,
    timeout: float = 60.0,
    auto_start: bool = True,
    *,
    meta: dict[str, Any] | None = None,
) -> Any:
    """Send a newline-delimited JSON-RPC request to the Skydyve daemon."""
    payload_params = dict(params or {})
    if meta:
        payload_params["meta"] = dict(meta)
    try:
        sock = _connect_daemon_socket(timeout)
    except OSError:
        if not auto_start:
            raise DaemonError("Skydyve daemon is not running.")
        if not start_daemon_background():
            raise DaemonError(
                f"Failed to start Skydyve daemon. Check logs at {LOG_PATH}"
            )
        try:
            sock = _connect_daemon_socket(timeout)
        except OSError as exc:
            raise DaemonError(f"Daemon communication error: {exc}") from exc

    req_id = uuid.uuid4().hex
    raw = (
        json.dumps({"id": req_id, "method": method, "params": payload_params}, allow_nan=False) + "\n"
    ).encode("utf-8")
    try:
        sock.sendall(raw)
        resp = _read_rpc_response(sock)
    except OSError as exc:
        raise DaemonError(f"Daemon communication error: {exc}") from exc
    finally:
        sock.close()
    return resp.get("result")
