"""Backend factory selecting Wayland Portal or X11 fallback."""

from __future__ import annotations

from skydyve.backends.base import DesktopBackend
from skydyve.backends.wayland_portal import WaylandPortalBackend
from skydyve.backends.x11 import X11Backend
from skydyve.config import detect_session_type


def create_backend(session_type: str | None = None) -> DesktopBackend:
    """Instantiate the appropriate desktop backend for the active session."""
    kind = (session_type or detect_session_type()).lower()
    if kind == "x11":
        return X11Backend()
    return WaylandPortalBackend()
