"""Unix domain socket JSON-RPC client and background daemon lifecycle helpers."""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import time
import uuid
from typing import Any

from skylin.config import LOG_PATH, PID_PATH, PROCESS_NAME, SOCKET_PATH, ensure_dirs


class DaemonError(RuntimeError):
    """Raised when the SkyLin daemon cannot be reached or returns an error."""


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
    """Start `skylin serve` detached and wait for its socket to become ready."""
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
        # Use argv[0]="SkyLin" on system Python so ps/cmdline show SkyLin cleanly;
        # keep sys.executable inside virtualenvs so pyvenv.cfg resolves properly.
        if sys.prefix == sys.base_prefix:
            cmd = [PROCESS_NAME, "-m", "skylin", "serve"]
        else:
            cmd = [sys.executable, "-m", "skylin", "serve"]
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


def compute_tool_timeout(
    tool_name: str,
    args: dict[str, Any] | None = None,
    default: float = 60.0,
) -> float:
    """Compute an appropriate Unix socket timeout for long-running tools."""
    params = args or {}
    name = tool_name.replace("-", "_")
    if name == "handoff":
        return max(default, float(params.get("timeout", 300.0)) + 15.0)
    if name == "wait_for":
        return max(default, float(params.get("timeout", 10.0)) + 15.0)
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


def send_request(
    method: str,
    params: dict[str, Any] | None = None,
    timeout: float = 60.0,
    auto_start: bool = True,
) -> Any:
    """Send a newline-delimited JSON-RPC request to the SkyLin daemon."""
    if not is_daemon_running():
        if not auto_start:
            raise DaemonError("SkyLin daemon is not running.")
        if not start_daemon_background():
            raise DaemonError(
                f"Failed to start SkyLin daemon. Check logs at {LOG_PATH}"
            )

    req_id = uuid.uuid4().hex
    payload = {
        "id": req_id,
        "method": method,
        "params": params or {},
    }
    raw = (json.dumps(payload) + "\n").encode("utf-8")

    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect(str(SOCKET_PATH))
        sock.sendall(raw)
        chunks: list[bytes] = []
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
            if b"\n" in chunk:
                break
    except OSError as exc:
        raise DaemonError(f"Daemon communication error: {exc}") from exc
    finally:
        sock.close()

    if not chunks:
        raise DaemonError("Empty response from SkyLin daemon.")
    line = b"".join(chunks).split(b"\n", 1)[0].decode("utf-8", errors="replace")
    try:
        resp = json.loads(line)
    except json.JSONDecodeError as exc:
        raise DaemonError(f"Invalid JSON from daemon: {line[:200]}") from exc

    if resp.get("error"):
        err = resp["error"]
        msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
        raise DaemonError(msg)
    return resp.get("result")
