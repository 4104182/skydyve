"""Best-effort Sway IPC window-manager provider."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from typing import Any

from skydyve.wm.base import ProviderError, WmWindow, WindowManagerProvider


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"Non-finite JSON constant not allowed: {value}")


class SwayProvider(WindowManagerProvider):
    name = "sway"

    def available(self) -> bool:
        return bool(os.environ.get("SWAYSOCK") and shutil.which("swaymsg"))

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
            raise ProviderError("sway IPC unavailable")
        res = subprocess.run(
            ["swaymsg", "-t", "get_tree", "--raw"],
            capture_output=True,
            text=True,
            timeout=2.5,
        )
        if res.returncode != 0:
            raise ProviderError(f"swaymsg failed: {res.stderr[:120]}")
        try:
            tree = json.loads(res.stdout or "{}", parse_constant=_reject_json_constant)
        except (json.JSONDecodeError, ValueError) as exc:
            raise ProviderError(f"Invalid sway tree JSON: {exc}") from exc
        out: list[WmWindow] = []
        idx = 0

        def _walk(node: dict[str, Any]) -> None:
            nonlocal idx
            if node.get("type") == "con" and node.get("pid"):
                rect = node.get("rect") or {}
                out.append(
                    WmWindow(
                        wm_id=str(node.get("id")),
                        provider=self.name,
                        pid=int(node.get("pid") or 0),
                        app=str(node.get("app_id") or node.get("window_properties", {}).get("class") or ""),
                        title=str(node.get("name") or ""),
                        rect=(
                            int(rect.get("x", 0)),
                            int(rect.get("y", 0)),
                            int(rect.get("width", 0)),
                            int(rect.get("height", 0)),
                        ),
                        workspace=None,
                        stack_index=None,
                        focused=bool(node.get("focused", False)),
                    )
                )
                idx += 1
            for child in list(node.get("nodes") or []) + list(node.get("floating_nodes") or []):
                if isinstance(child, dict):
                    _walk(child)

        _walk(tree)
        return out

    def focus(self, wm_id: str) -> bool:
        if not self.available():
            return False
        res = subprocess.run(
            ["swaymsg", f"[con_id={wm_id}]", "focus"],
            capture_output=True,
            text=True,
            timeout=2.0,
        )
        return res.returncode == 0

    def restore_focus(self, wm_id: str) -> bool:
        return self.focus(wm_id)
