"""Best-effort KDE/KWin provider (explicit degraded native Wayland support)."""

from __future__ import annotations

import os
import shutil

from skydyve.wm.base import ProviderUnavailable, WmWindow, WindowManagerProvider


class KdeProvider(WindowManagerProvider):
    name = "kde"

    def available(self) -> bool:
        desktop = (os.environ.get("XDG_CURRENT_DESKTOP") or "").lower()
        return "kde" in desktop or bool(os.environ.get("KDE_FULL_SESSION"))

    def capabilities(self) -> dict[str, bool]:
        has_kdotool = bool(shutil.which("kdotool"))
        avail = self.available()
        return {
            "list": False,
            "stacking": False,
            "lower": False,
            "focus": bool(avail and has_kdotool),
            "focus_no_raise": False,
            "restore_focus": bool(avail and has_kdotool),
            "events": False,
            "arm_launch": False,
            "keep_below": False,
        }

    def list_windows(self) -> list[WmWindow]:
        raise ProviderUnavailable("kde native Wayland listing is not implemented; use semantic AT-SPI actions or explicit foreground")

    def focus(self, wm_id: str) -> bool:
        if not (self.available() and shutil.which("kdotool")):
            return False
        import subprocess

        res = subprocess.run(["kdotool", "windowactivate", wm_id], capture_output=True, text=True, timeout=2.0)
        return res.returncode == 0
