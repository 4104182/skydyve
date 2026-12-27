"""Window-manager provider detection and composition."""

from __future__ import annotations

import os
import threading
import time
from typing import Any

from skydyve.wm.base import (
    PlacementResult,
    ProviderError,
    ProviderUnavailable,
    WindowManagerProvider,
    WmWindow,
)
from skydyve.wm.gnome_bridge import BRIDGE_UUID, EXTENSION_SOURCE_NAME, GnomeBridgeProvider
from skydyve.wm.hyprland import HyprlandProvider
from skydyve.wm.kde import KdeProvider
from skydyve.wm.sway import SwayProvider
from skydyve.wm.x11_ewmh import X11EwmhProvider

__all__ = [
    "PlacementResult",
    "ProviderError",
    "ProviderUnavailable",
    "WindowManagerProvider",
    "WmWindow",
    "X11EwmhProvider",
    "GnomeBridgeProvider",
    "SwayProvider",
    "HyprlandProvider",
    "KdeProvider",
    "CompositeProvider",
    "detect_provider",
    "get_default_provider",
    "reset_provider_cache",
    "BRIDGE_UUID",
    "EXTENSION_SOURCE_NAME",
]


class CompositeProvider(WindowManagerProvider):
    """Combine a native compositor provider with the X11/XWayland EWMH provider."""

    name = "composite"
    is_native = False

    def __init__(
        self,
        native: WindowManagerProvider | None,
        x11: WindowManagerProvider | None,
    ) -> None:
        self.native = native
        self.x11 = x11
        self._owner: dict[str, WindowManagerProvider] = {}
        self._tokens: dict[str, list[tuple[WindowManagerProvider, str]]] = {}
        self._lock = threading.RLock()

    def _active(self) -> WindowManagerProvider | None:
        if self.native is not None and self.native.available():
            return self.native
        if self.x11 is not None and self.x11.available():
            return self.x11
        return None

    @property
    def name(self) -> str:  # type: ignore[override]
        if self.native is not None and self.native.available():
            return self.native.name
        if self.x11 is not None and self.x11.available():
            return self.x11.name
        return self.native.name if self.native is not None else "unavailable"

    def available(self) -> bool:
        return self._active() is not None

    def capabilities(self) -> dict[str, bool]:
        active = self._active()
        if active is None:
            return {k: False for k in ("list", "stacking", "lower", "focus", "focus_no_raise", "restore_focus", "events", "arm_launch", "keep_below")}
        caps = dict(active.capabilities())
        # On GNOME Wayland with bridge connected, XWayland windows may still be EWMH-managed.
        if active is self.native and self.x11 is not None and self.x11.available():
            xcaps = self.x11.capabilities()
            caps["list"] = bool(caps.get("list") or xcaps.get("list"))
        return caps

    def status(self) -> dict[str, Any]:
        active = self._active()
        bridge = None
        if isinstance(self.native, GnomeBridgeProvider):
            bridge = self.native.bridge_status()
        if active is None:
            return {
                "provider": "unavailable",
                "available": False,
                "connected": False,
                "capabilities": self.capabilities(),
                "stackKnown": False,
                "bridge": bridge,
                "x11": self.x11.status() if self.x11 is not None else None,
            }
        st = active.status()
        st["bridge"] = bridge if bridge is not None else st.get("bridge")
        st["x11"] = self.x11.status() if self.x11 is not None else None
        if self.native is not None:
            st["native"] = self.native.status()
        return st

    def list_windows(self) -> list[WmWindow]:
        native_wins: list[WmWindow] = []
        x11_wins: list[WmWindow] = []
        if self.native is not None and self.native.available():
            try:
                native_wins = self.native.list_windows()
            except Exception:
                native_wins = []
        if self.x11 is not None and self.x11.available():
            try:
                x11_wins = self.x11.list_windows()
            except Exception:
                x11_wins = []
        with self._lock:
            self._owner.clear()
            for w in native_wins:
                self._owner[w.wm_id] = self.native  # type: ignore[assignment]
            for w in x11_wins:
                self._owner[w.wm_id] = self.x11  # type: ignore[assignment]
        if native_wins:
            # GNOME native list is authoritative for stack order. Merge XWayland windows
            # only if they are absent from the native list (dedupe by pid+title).
            seen = {(w.pid, w.title.lower()) for w in native_wins}
            merged = list(native_wins)
            for w in x11_wins:
                if (w.pid, w.title.lower()) not in seen:
                    # If native stack is known, X11 windows are usually already included as
                    # native Meta windows; avoid duplicates with no stack index.
                    if w.pid and any(nw.pid == w.pid for nw in native_wins):
                        continue
                    merged.append(w)
            return merged
        return x11_wins

    def _provider_for(self, wm_id: str) -> WindowManagerProvider | None:
        with self._lock:
            prov = self._owner.get(wm_id)
        if prov is not None:
            return prov
        for cand in (self.native, self.x11):
            if cand is not None and cand.available():
                return cand
        return None

    def lower(self, wm_id: str) -> bool:
        prov = self._provider_for(wm_id)
        return bool(prov and prov.lower(wm_id))

    def focus(self, wm_id: str) -> bool:
        prov = self._provider_for(wm_id)
        return bool(prov and prov.focus(wm_id))

    def focus_no_raise(self, wm_id: str, ttl_ms: int = 0) -> tuple[bool, str]:
        prov = self._provider_for(wm_id)
        if prov is None:
            return False, "unsupported"
        return prov.focus_no_raise(wm_id, ttl_ms=ttl_ms)

    def restore_focus(self, wm_id: str) -> bool:
        prov = self._provider_for(wm_id)
        return bool(prov and prov.restore_focus(wm_id))

    def arm_background_launch(
        self,
        pid: int,
        ttl_ms: int = 3000,
        restore_focus_id: str | None = None,
    ) -> str | None:
        for cand in (self.native, self.x11):
            if cand is not None and cand.available():
                try:
                    tok = cand.arm_background_launch(pid, ttl_ms=ttl_ms, restore_focus_id=restore_focus_id)
                    if tok:
                        return tok
                except Exception:
                    pass
        return None

    def watch_below(self, wm_ids: list[str], ttl_ms: int = 0) -> str | None:
        tokens = []
        for cand in (self.native, self.x11):
            if cand is not None and cand.available():
                try:
                    tok = cand.watch_below(wm_ids, ttl_ms=ttl_ms)
                    if tok:
                        tokens.append((cand, tok))
                except Exception:
                    pass
        if not tokens:
            return None
        token = f"composite-{int(time.time() * 1000)}"
        with self._lock:
            self._tokens[token] = tokens
        return token

    def release_below(self, token: str) -> bool:
        toks = self._tokens.pop(token, None)
        if not toks:
            return False
        ok = False
        for cand, tok in toks:
            try:
                if cand.release_below(tok):
                    ok = True
            except Exception:
                pass
        return ok

    def drain_events(self) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        for cand in (self.native, self.x11):
            if cand is not None:
                try:
                    events.extend(cand.drain_events())
                except Exception:
                    pass
        return events


def _tokens_placeholder() -> None:  # pragma: no cover
    return None


def detect_provider() -> WindowManagerProvider:
    """Detect the best available provider for the current desktop session."""
    session = os.environ.get("XDG_SESSION_TYPE", "").strip().lower()
    desktop = (os.environ.get("XDG_CURRENT_DESKTOP") or "").lower()
    x11 = X11EwmhProvider()

    gnome_bridge = GnomeBridgeProvider()
    gnome_native = gnome_bridge if (gnome_bridge.available() or ("gnome" in desktop and session == "wayland")) else None
    if gnome_native is not None:
        return CompositeProvider(gnome_native, x11)

    if os.environ.get("SWAYSOCK") and "sway" in desktop or (os.environ.get("SWAYSOCK") and session == "wayland"):
        sway = SwayProvider()
        if sway.available():
            return CompositeProvider(sway, x11)
    hypr = HyprlandProvider()
    if hypr.available():
        return CompositeProvider(hypr, x11)
    kde = KdeProvider()
    if kde.available():
        return CompositeProvider(kde, x11)
    if x11.available():
        return CompositeProvider(None, x11)
    # Degraded Wayland fallback: bridge not installed yet
    if "gnome" in desktop or session == "wayland":
        return CompositeProvider(gnome_bridge, x11)
    return CompositeProvider(None, None)


_provider_lock = threading.Lock()
_default_provider: WindowManagerProvider | None = None


def get_default_provider() -> WindowManagerProvider:
    global _default_provider
    with _provider_lock:
        if _default_provider is None:
            _default_provider = detect_provider()
        return _default_provider


def reset_provider_cache() -> None:
    global _default_provider
    with _provider_lock:
        _default_provider = None
