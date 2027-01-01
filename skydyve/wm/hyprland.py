"""Best-effort Hyprland IPC window-manager provider."""

from __future__ import annotations

import json
import os
import shutil
import subprocess

from skydyve.wm.base import ProviderError, WmWindow, WindowManagerProvider


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"Non-finite JSON constant not allowed: {value}")


class HyprlandProvider(WindowManagerProvider):
    name = "hyprland"

    def available(self) -> bool:
        return bool(os.environ.get("HYPRLAND_INSTANCE_SIGNATURE") and shutil.which("hyprctl"))

    def capabilities(self) -> dict[str, bool]:
        avail = self.available()
        return {
            "list": avail,
            "stacking": False,
            "lower": False,
            "focus": avail,
            "focus_no_raise": False,
            "restore_focus": avail,
            "events": False,
            "arm_launch": False,
            "keep_below": False,
        }

    def list_windows(self) -> list[WmWindow]:
        if not self.available():
            raise ProviderError("Hyprland IPC unavailable")
        res = subprocess.run(["hyprctl", "clients", "-j"], capture_output=True, text=True, timeout=2.5)
        if res.returncode != 0:
            raise ProviderError(f"hyprctl failed: {res.stderr[:120]}")
        try:
            clients = json.loads(res.stdout or "[]", parse_constant=_reject_json_constant)
        except (json.JSONDecodeError, ValueError) as exc:
            raise ProviderError(f"Invalid hyprctl JSON: {exc}") from exc
        out: list[WmWindow] = []
        for c in clients if isinstance(clients, list) else []:
            if not isinstance(c, dict):
                continue
            at = c.get("at") or [0, 0]
            size = c.get("size") or [0, 0]
            out.append(
                WmWindow(
                    wm_id=str(c.get("address") or ""),
                    provider=self.name,
                    pid=int(c.get("pid") or 0),
                    app=str(c.get("class") or ""),
                    title=str(c.get("title") or ""),
                    rect=(int(at[0]), int(at[1]), int(size[0]), int(size[1])),
                    workspace=(c.get("workspace") or {}).get("id") if isinstance(c.get("workspace"), dict) else None,
                    minimized=bool(c.get("hidden", False)),
                    fullscreen=bool(c.get("fullscreen", False)),
                    focused=bool(c.get("focusHistoryID") == 0),
                    stack_index=None,
                )
            )
        return out

    def focus(self, wm_id: str) -> bool:
        if not self.available():
            return False
        res = subprocess.run(
            ["hyprctl", "dispatch", "focuswindow", f"address:{wm_id}"],
            capture_output=True,
            text=True,
            timeout=2.0,
        )
        return res.returncode == 0

    def restore_focus(self, wm_id: str) -> bool:
        return self.focus(wm_id)
