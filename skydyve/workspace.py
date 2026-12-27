"""Isolated background virtual display workspace (Xvfb + optional Openbox)."""

from __future__ import annotations

import os
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from skydyve.backends.base import BackendError
from skydyve.backends.x11 import X11Backend
from skydyve.config import DEFAULT_A11Y_ENV, load_settings
from skydyve.wm.x11_ewmh import X11EwmhProvider


def _is_display_free(num: int) -> bool:
    sock = Path(f"/tmp/.X11-unix/X{num}")
    lock = Path(f"/tmp/.X{num}-lock")
    return not sock.exists() and not lock.exists()


def find_free_display(start: int = 99, end: int = 199) -> str:
    """Return the first unused X11 display string (e.g. ':99')."""
    for num in range(start, end + 1):
        if _is_display_free(num):
            return f":{num}"
    raise RuntimeError(f"No free X11 display found in range :{start}-:{end}")


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _proc_has_display(pid: int, display: str) -> bool:
    if pid <= 0 or not display:
        return False
    try:
        raw = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return False
    needle = f"DISPLAY={display}".encode("utf-8")
    return needle in raw.split(b"\x00")


class WorkspaceManager:
    """Manages an isolated Xvfb virtual desktop with independent pointer, keyboard, and clipboard."""

    def __init__(
        self,
        *,
        auto_restart: bool | None = None,
        restart_delay: float = 0.5,
    ) -> None:
        self._lock = threading.RLock()
        self._xvfb_proc: subprocess.Popen[Any] | None = None
        self._wm_proc: subprocess.Popen[Any] | None = None
        self._wm_name: str | None = None
        self.display: str | None = None
        self.size: tuple[int, int] | None = None
        self.backend: X11Backend | None = None
        self.wm_provider: X11EwmhProvider | None = None
        self._tracked_pids: set[int] = set()
        self._auto_restart = (
            bool(load_settings().get("autoRestartWorkspace", True))
            if auto_restart is None
            else bool(auto_restart)
        )
        self._restart_delay = float(restart_delay)
        self._want_running = False
        self._desired_size: tuple[int, int] = (1920, 1080)
        self._restart_count = 0
        self._restart_timestamps: list[float] = []

    def _on_xvfb_exit(self, xvfb_proc: Any) -> bool:
        with self._lock:
            if not self._want_running or not self._auto_restart or self._xvfb_proc is not xvfb_proc:
                return False
            now = time.monotonic()
            self._restart_timestamps = [t for t in self._restart_timestamps if (now - t) < 60.0]
            if len(self._restart_timestamps) >= 5:
                return False
            self._restart_timestamps.append(now)

            if self._wm_proc is not None and self._wm_proc.poll() is None:
                try:
                    self._wm_proc.terminate()
                    self._wm_proc.wait(timeout=1.5)
                except Exception:
                    try:
                        self._wm_proc.kill()
                    except Exception:
                        pass
            self._wm_proc = None
            self._xvfb_proc = None
            self._wm_name = None
            self.display = None
            self.size = None
            self.backend = None
            self.wm_provider = None
            target_size = self._desired_size

        if self._restart_delay > 0:
            time.sleep(self._restart_delay)

        with self._lock:
            if not self._want_running:
                return False
            try:
                self.start(*target_size)
                self._restart_count += 1
                return True
            except Exception:
                return False

    def _watch_xvfb(self, xvfb_proc: subprocess.Popen[Any]) -> None:
        try:
            xvfb_proc.wait()
        except Exception:
            return
        self._on_xvfb_exit(xvfb_proc)

    @staticmethod
    def is_available() -> dict[str, bool]:
        return {
            "xvfb": bool(shutil.which("Xvfb")),
            "openbox": bool(shutil.which("openbox")),
            "fluxbox": bool(shutil.which("fluxbox")),
            "xdotool": bool(shutil.which("xdotool")),
            "wmctrl": bool(shutil.which("wmctrl")),
            "xclip": bool(shutil.which("xclip")),
            "import": bool(shutil.which("import")),
        }

    def is_running(self) -> bool:
        with self._lock:
            return (
                self._xvfb_proc is not None
                and self._xvfb_proc.poll() is None
                and self.display is not None
            )

    def start(self, width: int = 1920, height: int = 1080) -> dict[str, Any]:
        with self._lock:
            if self.is_running():
                return self.status()
            if not shutil.which("Xvfb"):
                raise BackendError(
                    "Xvfb is not installed for background workspaces. "
                    "Install with: sudo apt install -y xvfb openbox"
                )

            w = max(640, int(width))
            h = max(480, int(height))
            disp = find_free_display()
            disp_num = disp.lstrip(":")
            xvfb_cmd = [
                "Xvfb",
                disp,
                "-screen",
                "0",
                f"{w}x{h}x24",
                "-nolisten",
                "tcp",
                "-ac",
            ]
            xvfb_proc = subprocess.Popen(
                xvfb_cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )

            sock = Path(f"/tmp/.X11-unix/X{disp_num}")
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if xvfb_proc.poll() is not None:
                    raise BackendError(f"Xvfb exited unexpectedly (code={xvfb_proc.returncode})")
                if sock.exists():
                    break
                time.sleep(0.05)
            else:
                xvfb_proc.terminate()
                raise BackendError(f"Timed out waiting for Xvfb display {disp}")

            wm_proc: subprocess.Popen[Any] | None = None
            wm_name: str | None = None
            for candidate in ("openbox", "fluxbox"):
                if shutil.which(candidate):
                    wm_env = dict(os.environ)
                    wm_env["DISPLAY"] = disp
                    wm_env.pop("WAYLAND_DISPLAY", None)
                    wm_proc = subprocess.Popen(
                        [candidate],
                        env=wm_env,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        start_new_session=True,
                    )
                    wm_name = candidate
                    time.sleep(0.1)
                    break

            self._xvfb_proc = xvfb_proc
            self._wm_proc = wm_proc
            self._wm_name = wm_name
            self.display = disp
            self.size = (w, h)
            self._desired_size = (w, h)
            self._want_running = True
            self.backend = X11Backend(display=disp)
            self.wm_provider = X11EwmhProvider(display=disp)
            if self._auto_restart:
                threading.Thread(target=self._watch_xvfb, args=(xvfb_proc,), daemon=True).start()
            return self.status()

    def stop(self) -> dict[str, Any]:
        with self._lock:
            self._want_running = False
            for proc in (self._wm_proc, self._xvfb_proc):
                if proc is not None and proc.poll() is None:
                    try:
                        proc.terminate()
                        proc.wait(timeout=2.0)
                    except Exception:
                        try:
                            proc.kill()
                        except Exception:
                            pass
            self._wm_proc = None
            self._xvfb_proc = None
            self._wm_name = None
            self.display = None
            self.size = None
            self.backend = None
            self.wm_provider = None
            self._tracked_pids.clear()
            return self.status()

    def ensure_backend(self) -> X11Backend:
        with self._lock:
            if not self.is_running() or self.backend is None:
                self.start()
            assert self.backend is not None
            return self.backend

    def provider(self) -> X11EwmhProvider | None:
        """EWMH provider bound to the workspace display while it is running."""
        with self._lock:
            if not self.is_running():
                return None
            return self.wm_provider

    def isolated_env(self, base_env: dict[str, str] | None = None) -> dict[str, str]:
        with self._lock:
            if not self.is_running() or not self.display:
                self.start()
            env = dict(os.environ if base_env is None else base_env)
            env["DISPLAY"] = str(self.display)
            env.pop("WAYLAND_DISPLAY", None)
            env["GDK_BACKEND"] = "x11"
            env["QT_QPA_PLATFORM"] = "xcb"
            env["MOZ_ENABLE_WAYLAND"] = "0"
            env["ELECTRON_OZONE_PLATFORM_HINT"] = "x11"
            for k, v in DEFAULT_A11Y_ENV.items():
                if k == "GTK_MODULES":
                    existing = env.get(k, "")
                    parts = [p for p in existing.split(":") if p]
                    for mod in v.split(":"):
                        if mod not in parts:
                            parts.append(mod)
                    env[k] = ":".join(parts)
                else:
                    env[k] = v
            return env

    def track_pid(self, pid: int) -> None:
        if pid > 0:
            with self._lock:
                self._tracked_pids.add(int(pid))

    def owns_pid(self, pid: int) -> bool:
        with self._lock:
            if not self.is_running() or not self.display or pid <= 0:
                return False
            if int(pid) in self._tracked_pids:
                return True
            if _proc_has_display(pid, self.display):
                self._tracked_pids.add(int(pid))
                return True
            return False

    def status(self) -> dict[str, Any]:
        with self._lock:
            self._tracked_pids = {p for p in self._tracked_pids if _pid_alive(p)}
            running = self.is_running()
            return {
                "running": running,
                "display": self.display if running else None,
                "size": list(self.size) if running and self.size else None,
                "wm": self._wm_name if running else None,
                "autoRestart": self._auto_restart,
                "restartCount": self._restart_count,
                "pids": sorted(self._tracked_pids),
                "available": self.is_available(),
            }
