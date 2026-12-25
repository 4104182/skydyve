"""X11 fallback backend using xdotool, wmctrl, xclip, and ImageMagick import."""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Callable

from PIL import Image

from skydyve.backends.base import BackendError, DesktopBackend
from skydyve.backends.keys import to_xdotool_combo
from skydyve.config import SCREENSHOTS_DIR, ensure_dirs

_XDO_BUTTONS = {
    "left": "1",
    "middle": "2",
    "right": "3",
}


class X11Backend(DesktopBackend):
    """Lean X11 desktop backend requiring zero portal prompts (also supports isolated Xvfb displays)."""

    session_type = "x11"

    def __init__(self, display: str | None = None) -> None:
        self.display = display
        self._connected = True

    def _env(self) -> dict[str, str] | None:
        if not self.display:
            return None
        env = dict(os.environ)
        env["DISPLAY"] = self.display
        env.pop("WAYLAND_DISPLAY", None)
        return env

    def connect(self, interactive: bool = False) -> dict[str, Any]:
        self._connected = bool(shutil.which("xdotool"))
        return self.status()

    def disconnect(self) -> None:
        pass

    def _screen_size(self) -> tuple[int, int] | None:
        if not shutil.which("xdotool"):
            return None
        proc = subprocess.run(
            ["xdotool", "getdisplaygeometry"],
            env=self._env(),
            capture_output=True,
            text=True,
            timeout=5,
        )
        if proc.returncode == 0:
            parts = proc.stdout.strip().split()
            if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                return int(parts[0]), int(parts[1])
        return None

    def status(self) -> dict[str, Any]:
        has_xdo = bool(shutil.which("xdotool"))
        size = self._screen_size()
        info: dict[str, Any] = {
            "connected": has_xdo,
            "sessionType": self.session_type,
            "display": self.display or os.environ.get("DISPLAY"),
            "inputBackend": "x11",
            "hasRestoreToken": False,
            "screenSize": list(size) if size else None,
            "xdotool": has_xdo,
            "wmctrl": bool(shutil.which("wmctrl")),
            "xclip": bool(shutil.which("xclip")),
            "import": bool(shutil.which("import")),
        }
        if not has_xdo:
            info["nextStep"] = "Install xdotool: sudo apt install xdotool"
        return info

    def _run_xdo(self, args: list[str]) -> None:
        if not shutil.which("xdotool"):
            raise BackendError("xdotool is not installed. Run: sudo apt install xdotool")
        proc = subprocess.run(
            ["xdotool", *args],
            env=self._env(),
            capture_output=True,
            text=True,
            timeout=10,
        )
        if proc.returncode != 0:
            raise BackendError(f"xdotool failed: {proc.stderr.strip()}")

    def pointer_move(self, x: float, y: float) -> None:
        self._run_xdo(["mousemove", "--sync", str(int(round(x))), str(int(round(y)))])

    def pointer_move_relative(self, dx: float, dy: float) -> None:
        self._run_xdo(["mousemove_relative", "--sync", "--", str(int(round(dx))), str(int(round(dy)))])

    def pointer_move_smooth(
        self,
        x: float,
        y: float,
        steps: int = 12,
        duration_ms: int = 180,
    ) -> None:
        x0, y0 = float(x), float(y)
        if shutil.which("xdotool"):
            proc = subprocess.run(
                ["xdotool", "getmouselocation", "--shell"],
                env=self._env(),
                capture_output=True,
                text=True,
                timeout=3,
            )
            if proc.returncode == 0:
                kv = dict(line.split("=", 1) for line in proc.stdout.splitlines() if "=" in line)
                try:
                    x0, y0 = float(kv["X"]), float(kv["Y"])
                except (KeyError, ValueError):
                    pass
        n = max(2, int(steps))
        delay = max(0.0, float(duration_ms) / 1000.0 / n)
        for i in range(1, n + 1):
            t = i / n
            self.pointer_move(x0 + (x - x0) * t, y0 + (y - y0) * t)
            if delay > 0:
                time.sleep(delay)

    def pointer_button(self, button: str, pressed: bool) -> None:
        btn = _XDO_BUTTONS.get(button.lower(), "1")
        self._run_xdo(["mousedown" if pressed else "mouseup", btn])

    def pointer_scroll(
        self,
        dx: float = 0.0,
        dy: float = 0.0,
        x: float | None = None,
        y: float | None = None,
    ) -> None:
        if x is not None and y is not None:
            self.pointer_move(x, y)
        if dy:
            btn = "5" if dy > 0 else "4"
            repeat = max(1, min(20, int(round(abs(dy) / 120.0)) or 1))
            self._run_xdo(["click", "--repeat", str(repeat), btn])
        if dx:
            btn = "7" if dx > 0 else "6"
            repeat = max(1, min(20, int(round(abs(dx) / 120.0)) or 1))
            self._run_xdo(["click", "--repeat", str(repeat), btn])

    def pointer_drag(
        self,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        button: str = "left",
        steps: int = 10,
    ) -> None:
        btn = _XDO_BUTTONS.get(button.lower(), "1")
        self.pointer_move(x1, y1)
        self._run_xdo(["mousedown", btn])
        try:
            n = max(2, steps)
            for i in range(1, n + 1):
                t = i / n
                self.pointer_move(x1 + (x2 - x1) * t, y1 + (y2 - y1) * t)
                time.sleep(0.015)
        finally:
            self._run_xdo(["mouseup", btn])

    def key_combo(self, combo: str) -> None:
        self._run_xdo(["key", "--clearmodifiers", to_xdotool_combo(combo)])

    def type_text(self, text: str) -> None:
        self._run_xdo(["type", "--clearmodifiers", "--delay", "8", "--", text])

    def screenshot(
        self,
        output_path: Path | None = None,
        region: tuple[int, int, int, int] | None = None,
        max_width: int | None = None,
    ) -> dict[str, Any]:
        ensure_dirs()
        target = Path(output_path) if output_path else SCREENSHOTS_DIR / f"shot-{int(time.time() * 1000)}.png"
        target.parent.mkdir(parents=True, exist_ok=True)
        raw_path = SCREENSHOTS_DIR / f"raw-{int(time.time() * 1000)}.png"

        if shutil.which("import"):
            proc = subprocess.run(
                ["import", "-window", "root", str(raw_path)],
                env=self._env(),
                capture_output=True,
                text=True,
                timeout=15,
            )
            if proc.returncode != 0:
                raise BackendError(f"import screenshot failed: {proc.stderr.strip()}")
        elif shutil.which("gnome-screenshot"):
            proc = subprocess.run(
                ["gnome-screenshot", "-f", str(raw_path)],
                env=self._env(),
                capture_output=True,
                text=True,
                timeout=15,
            )
            if proc.returncode != 0:
                raise BackendError(f"gnome-screenshot failed: {proc.stderr.strip()}")
        else:
            raise BackendError(
                "No X11 screenshot tool found. Install imagemagick or gnome-screenshot."
            )

        try:
            img = Image.open(raw_path).convert("RGB")
            raw_w, raw_h = img.size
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

            img.save(target, format="PNG", compress_level=1)
        finally:
            try:
                raw_path.unlink()
            except OSError:
                pass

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
        if not shutil.which("xclip"):
            raise BackendError("xclip is not installed. Run: sudo apt install xclip")
        proc = subprocess.run(
            ["xclip", "-selection", "clipboard", "-o"],
            env=self._env(),
            capture_output=True,
            text=True,
            timeout=5,
        )
        if proc.returncode != 0:
            return ""
        return proc.stdout

    def clipboard_set(self, text: str) -> None:
        if not shutil.which("xclip"):
            raise BackendError("xclip is not installed. Run: sudo apt install xclip")
        proc = subprocess.run(
            ["xclip", "-selection", "clipboard"],
            env=self._env(),
            input=text,
            text=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
        )
        if proc.returncode != 0:
            raise BackendError(f"xclip failed with exit code {proc.returncode}")

    def notify_handoff(
        self,
        handoff_id: str,
        message: str,
        on_continue: Callable[[], None],
    ) -> bool:
        try:
            subprocess.Popen(
                ["notify-send", "-u", "critical", "Skydyve — Action Required", message],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return True
        except OSError:
            return False
