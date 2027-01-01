"""Installer, dependency doctor, session-wide accessibility setup, and MCP agent wiring."""

from __future__ import annotations

import compileall
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from skydyve.a11y import ocr as ocr_mod
from skydyve.a11y.tree import enable_dbus_a11y_status, get_dbus_a11y_status
from skydyve.backends.uinput import UINPUT_PATH, uinput_available
from skydyve.config import (
    CONFIG_DIR,
    DATA_DIR,
    DEFAULT_A11Y_ENV,
    ENV_D_PATH,
    RUNTIME_DIR,
    clear_restore_token,
    detect_session_type,
    load_restore_token,
)
from skydyve.protocol import send_request, stop_daemon
from skydyve.wm.gnome_bridge import (
    _parse_gsettings_strv,
    gsettings_extension_enabled,
    set_gsettings_extension_enabled,
)


UDEV_UINPUT_RULE_PATH = Path("/etc/udev/rules.d/80-skydyve-uinput.rules")
UDEV_UINPUT_RULE_CONTENT = 'KERNEL=="uinput", MODE="0660", TAG+="uaccess"\n'

EXTENSION_UUID = "skydyve-bridge@mo3-labs"
EXTENSION_SOURCE_DIR = Path(__file__).resolve().parent / "extension" / EXTENSION_UUID
AUTOSTART_FILENAME = "skydyve-daemon.desktop"


def autostart_dir(home_dir: Path | None = None) -> Path:
    home = home_dir or Path.home()
    return home / ".config" / "autostart"


def autostart_path(home_dir: Path | None = None) -> Path:
    return autostart_dir(home_dir) / AUTOSTART_FILENAME


def _inset_triangle(
    pts: list[tuple[float, float]], gap: float
) -> list[tuple[float, float]]:
    """Offset a triangle's edges inward along their normals for crisp uniform seam gaps."""
    import math

    p0, p1, p2 = pts
    cx = (p0[0] + p1[0] + p2[0]) / 3.0
    cy = (p0[1] + p1[1] + p2[1]) / 3.0
    lines: list[tuple[float, float, float, float]] = []
    for a, b in ((p0, p1), (p1, p2), (p2, p0)):
        dx = b[0] - a[0]
        dy = b[1] - a[1]
        length = math.hypot(dx, dy) or 1.0
        nx = -dy / length
        ny = dx / length
        if (cx - (a[0] + b[0]) / 2.0) * nx + (cy - (a[1] + b[1]) / 2.0) * ny < 0:
            nx, ny = -nx, -ny
        lines.append((a[0] + nx * gap, a[1] + ny * gap, dx, dy))

    def _intersect(
        l1: tuple[float, float, float, float], l2: tuple[float, float, float, float]
    ) -> tuple[float, float]:
        det = l1[2] * l2[3] - l1[3] * l2[2]
        if abs(det) < 1e-6:
            return (l1[0], l1[1])
        t = ((l2[0] - l1[0]) * l2[3] - (l2[1] - l1[1]) * l2[2]) / det
        return (l1[0] + t * l1[2], l1[1] + t * l1[3])

    return [_intersect(lines[2], lines[0]), _intersect(lines[0], lines[1]), _intersect(lines[1], lines[2])]


def _render_logo_png(target: Path, size: int) -> bool:
    """Render the plain B&W Skydyve 6-triangle hexagon logo PNG (strictly #000000 & #ffffff)."""
    try:
        from PIL import Image, ImageDraw
    except Exception:
        return False
    try:
        img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)

        def pt(x: float, y: float) -> tuple[float, float]:
            return (x * size / 256.0, y * size / 256.0)

        center = (128.0, 128.0)
        verts = [
            (128.0, 22.0),
            (220.0, 75.0),
            (220.0, 181.0),
            (128.0, 234.0),
            (36.0, 181.0),
            (36.0, 75.0),
        ]
        # Solid pure black backing + crisp thin pure white outer border (zero gradients/shades)
        hex_pts = [pt(*v) for v in verts]
        draw.polygon(hex_pts, fill=(0, 0, 0, 255))
        border_w = max(1, int(round(5.0 * size / 256.0)))
        draw.line(hex_pts + [hex_pts[0]], fill=(255, 255, 255, 255), width=border_w)

        # 6 visibly separated solid pure white equilateral triangles
        for i in range(6):
            tri = _inset_triangle([verts[i], verts[(i + 1) % 6], center], 6.5)
            draw.polygon([pt(*v) for v in tri], fill=(255, 255, 255, 255))

        r_hub = 13.0 * size / 256.0
        cx, cy = pt(*center)
        draw.ellipse((cx - r_hub, cy - r_hub, cx + r_hub, cy + r_hub), fill=(0, 0, 0, 255))

        target.parent.mkdir(parents=True, exist_ok=True)
        img.save(target, format="PNG", compress_level=1)
        return True
    except Exception:
        return False


def logo_source_path() -> Path:
    return Path(__file__).resolve().parent / "assets" / "skydyve.svg"


def install_logo_and_desktop(
    home_dir: Path | None = None,
    launcher_path: Path | None = None,
    *,
    source_svg: Path | None = None,
    which: Any = shutil.which,
    runner: Any = subprocess.run,
) -> dict[str, Any]:
    """Install the Skydyve SVG/PNG icons and user desktop entry for process identity."""
    home = home_dir or Path.home()
    hicolor = home / ".local" / "share" / "icons" / "hicolor"
    svg_src = source_svg or logo_source_path()
    svg_dest = hicolor / "scalable" / "apps" / "skydyve.svg"
    png_paths: list[str] = []
    svg_installed = False
    error: str | None = None

    try:
        if svg_src.is_file():
            svg_dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(svg_src, svg_dest)
            os.chmod(svg_dest, 0o644)
            svg_installed = True
        for sz in (48, 128):
            png_dest = hicolor / f"{sz}x{sz}" / "apps" / "skydyve.png"
            if _render_logo_png(png_dest, sz):
                png_paths.append(str(png_dest))
        if (svg_installed or png_paths) and which("gtk-update-icon-cache"):
            try:
                runner(
                    ["gtk-update-icon-cache", "-f", "-t", str(hicolor)],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
            except Exception:
                pass
    except OSError as exc:
        error = str(exc)

    launcher = launcher_path or (home / ".local" / "bin" / "skydyve")
    desktop_path = home / ".local" / "share" / "applications" / "skydyve.desktop"
    desktop_content = (
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=Skydyve\n"
        "Comment=Skydyve OS-level desktop agent and voice HUD\n"
        f"Exec={launcher} serve\n"
        "Icon=skydyve\n"
        "StartupWMClass=Skydyve\n"
        "Terminal=false\n"
        "NoDisplay=true\n"
    )
    desktop_installed = False
    try:
        desktop_path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write(desktop_path, desktop_content, mode=0o644)
        desktop_installed = True
    except OSError as exc:
        if error is None:
            error = str(exc)

    return {
        "installed": bool(svg_installed and desktop_installed),
        "svgPath": str(svg_dest) if svg_installed else None,
        "pngPaths": png_paths,
        "desktopPath": str(desktop_path),
        "iconName": "skydyve",
        **({"error": error} if error else {}),
    }


def uninstall_logo_and_desktop(home_dir: Path | None = None) -> dict[str, Any]:
    """Remove installed Skydyve icons and user desktop entry."""
    home = home_dir or Path.home()
    hicolor = home / ".local" / "share" / "icons" / "hicolor"
    candidates = [
        hicolor / "scalable" / "apps" / "skydyve.svg",
        hicolor / "48x48" / "apps" / "skydyve.png",
        hicolor / "128x128" / "apps" / "skydyve.png",
        home / ".local" / "share" / "applications" / "skydyve.desktop",
    ]
    removed: list[str] = []
    for p in candidates:
        if p.exists():
            try:
                p.unlink()
                removed.append(str(p))
            except OSError:
                pass
    return {"removed": removed}


def install_daemon_autostart(
    home_dir: Path | None = None,
    launcher_path: Path | None = None,
) -> dict[str, Any]:
    """Install XDG login autostart for the single-instance Skydyve daemon."""
    home = home_dir or Path.home()
    target = autostart_path(home)
    launcher = launcher_path or (home / ".local" / "bin" / "skydyve")
    exec_line = f"{launcher} serve"
    content = (
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=Skydyve Daemon\n"
        "Comment=Skydyve default-on Voice Mode and top-right HUD daemon\n"
        f"Exec={exec_line}\n"
        "Icon=skydyve\n"
        "StartupWMClass=Skydyve\n"
        "Terminal=false\n"
        "NoDisplay=true\n"
        "X-GNOME-Autostart-enabled=true\n"
        "X-GNOME-Autostart-Delay=2\n"
    )
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write(target, content, mode=0o644)
        installed = True
        error = None
    except OSError as exc:
        installed = False
        error = str(exc)
    return {
        "installed": installed,
        "path": str(target),
        "exec": exec_line,
        "enabled": installed,
        "singleInstance": True,
        **({"error": error} if error else {}),
    }


def uninstall_daemon_autostart(home_dir: Path | None = None) -> dict[str, Any]:
    """Remove the XDG login autostart entry for the Skydyve daemon."""
    target = autostart_path(home_dir)
    removed = False
    if target.exists():
        try:
            target.unlink()
            removed = True
        except OSError:
            pass
    return {"removed": removed, "path": str(target)}


def gnome_extension_dir(home_dir: Path | None = None) -> Path:
    home = home_dir or Path.home()
    return home / ".local" / "share" / "gnome-shell" / "extensions" / EXTENSION_UUID


def dbus_bridge_connected(timeout_ms: int = 400) -> bool:
    """Check whether the Skydyve GNOME bridge owns org.skydyve.Shell."""
    try:
        import gi

        gi.require_version("Gio", "2.0")
        gi.require_version("GLib", "2.0")
        from gi.repository import Gio, GLib

        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        res = bus.call_sync(
            "org.freedesktop.DBus",
            "/org/freedesktop/DBus",
            "org.freedesktop.DBus",
            "NameHasOwner",
            GLib.Variant("(s)", ("org.skydyve.Shell",)),
            GLib.VariantType.new("(b)"),
            Gio.DBusCallFlags.NONE,
            timeout_ms,
            None,
        )
        return bool(res.unpack()[0])
    except Exception:
        return False


def gnome_shell_version() -> str | None:
    """Best-effort GNOME Shell major version (e.g. '50')."""
    if not shutil.which("gnome-shell"):
        return None
    try:
        proc = subprocess.run(
            ["gnome-shell", "--version"],
            capture_output=True,
            text=True,
            timeout=3,
        )
        m = re.search(r"(\d+)(?:\.\d+)*", proc.stdout or "")
        return m.group(1) if m else None
    except Exception:
        return None


def install_gnome_extension(
    home_dir: Path | None = None,
    source_dir: Path | None = None,
    *,
    which: Any = shutil.which,
    runner: Any = subprocess.run,
) -> dict[str, Any]:
    """Copy the GNOME Shell bridge extension and enable it for the current user."""
    source = source_dir or EXTENSION_SOURCE_DIR
    dest = gnome_extension_dir(home_dir)
    if not source.is_dir():
        return {
            "installed": False,
            "enabled": False,
            "needsRelogin": False,
            "uuid": EXTENSION_UUID,
            "path": str(dest),
            "error": f"Extension source not found: {source}",
        }
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(source, dest, dirs_exist_ok=True)
    enabled = False
    enable_error: str | None = None
    if which("gnome-extensions"):
        try:
            proc = runner(
                ["gnome-extensions", "enable", EXTENSION_UUID],
                capture_output=True,
                text=True,
                timeout=10,
            )
            enabled = int(getattr(proc, "returncode", 1)) == 0
            if not enabled:
                enable_error = (getattr(proc, "stderr", "") or "").strip() or None
        except Exception as exc:
            enable_error = str(exc)
    else:
        enable_error = "gnome-extensions CLI not found"
    if not enabled:
        # The running GNOME Shell only scans the extension directory at login, so
        # `gnome-extensions enable` can fail right after a fresh copy even though
        # the files are present. Persist the setting so the next login loads it.
        if set_gsettings_extension_enabled(EXTENSION_UUID, True, runner=runner, which=which):
            enabled = True
            enable_error = None
        elif enable_error is None:
            enable_error = "could not enable GNOME extension"
    connected = dbus_bridge_connected()
    return {
        "installed": True,
        "enabled": enabled,
        "needsRelogin": bool(enabled and not connected),
        "uuid": EXTENSION_UUID,
        "path": str(dest),
        "shellVersion": gnome_shell_version(),
        "connected": connected,
        **({"error": enable_error} if enable_error else {}),
    }


def uninstall_gnome_extension(
    home_dir: Path | None = None,
    *,
    which: Any = shutil.which,
    runner: Any = subprocess.run,
) -> dict[str, Any]:
    """Disable and remove the GNOME Shell bridge extension files."""
    dest = gnome_extension_dir(home_dir)
    disabled = False
    if which("gnome-extensions"):
        try:
            proc = runner(
                ["gnome-extensions", "disable", EXTENSION_UUID],
                capture_output=True,
                text=True,
                timeout=10,
            )
            disabled = int(getattr(proc, "returncode", 1)) == 0
        except Exception:
            pass
    removed = False
    if dest.exists():
        shutil.rmtree(dest, ignore_errors=True)
        removed = True
    if which("gsettings"):
        set_gsettings_extension_enabled(EXTENSION_UUID, False, runner=runner, which=which)
    return {
        "removed": removed,
        "disabled": disabled,
        "path": str(dest),
        "uuid": EXTENSION_UUID,
    }

PACKAGE_MANAGERS: dict[str, dict[str, str]] = {
    "apt-get": {
        "gi": "python3-gi",
        "atspi": "gir1.2-atspi-2.0",
        "gdk": "gir1.2-gtk-3.0",
        "pil": "python3-pil",
        "gst": "gir1.2-gstreamer-1.0",
        "pipewiresrc": "gstreamer1.0-pipewire",
        "wlClipboard": "wl-clipboard",
        "xdotool": "xdotool",
        "wmctrl": "wmctrl",
        "xclip": "xclip",
        "import": "imagemagick",
        "tesseractOcr": "tesseract-ocr",
        "xvfb": "xvfb",
        "openbox": "openbox",
        "voiceRecorder": "pipewire-bin",
        "voicePlayer": "ffmpeg",
        "voiceFallbackTts": "espeak-ng",
    },
    "dnf": {
        "gi": "python3-gobject",
        "atspi": "at-spi2-core",
        "gdk": "gtk3",
        "pil": "python3-pillow",
        "gst": "gstreamer1",
        "pipewiresrc": "pipewire-gstreamer",
        "wlClipboard": "wl-clipboard",
        "xdotool": "xdotool",
        "wmctrl": "wmctrl",
        "xclip": "xclip",
        "import": "ImageMagick",
        "tesseractOcr": "tesseract",
        "xvfb": "xorg-x11-server-Xvfb",
        "openbox": "openbox",
        "voiceRecorder": "pipewire-utils",
        "voicePlayer": "ffmpeg-free",
        "voiceFallbackTts": "espeak-ng",
    },
    "pacman": {
        "gi": "python-gobject",
        "atspi": "at-spi2-core",
        "gdk": "gtk3",
        "pil": "python-pillow",
        "gst": "gstreamer",
        "pipewiresrc": "gst-plugin-pipewire",
        "wlClipboard": "wl-clipboard",
        "xdotool": "xdotool",
        "wmctrl": "wmctrl",
        "xclip": "xclip",
        "import": "imagemagick",
        "tesseractOcr": "tesseract",
        "xvfb": "xorg-server-xvfb",
        "openbox": "openbox",
        "voiceRecorder": "pipewire",
        "voicePlayer": "ffmpeg",
        "voiceFallbackTts": "espeak-ng",
    },
}


def detect_package_manager(which: Any = shutil.which) -> str | None:
    """Detect the system package manager available on this Linux machine."""
    for mgr in ("apt-get", "dnf", "pacman"):
        if which(mgr):
            return mgr
    return None


def missing_package_list(
    deps: dict[str, Any],
    pkg_mgr: str | None = None,
    *,
    include_ocr: bool = True,
    include_workspace: bool = True,
    include_voice: bool = True,
) -> list[str]:
    """Return deduplicated sorted system packages missing for this session type."""
    mgr = pkg_mgr if pkg_mgr in PACKAGE_MANAGERS else "apt-get"
    pkg_map = PACKAGE_MANAGERS[mgr]
    req = deps.get("required") or {}
    opt = deps.get("optional") or {}
    session = str(deps.get("sessionType") or "unknown").lower()

    missing_keys: list[str] = []
    for key in ("gi", "atspi", "gdk", "pil"):
        if not req.get(key):
            missing_keys.append(key)
    if session == "wayland":
        for key in ("gst", "pipewiresrc", "wlClipboard"):
            if not req.get(key):
                missing_keys.append(key)
    elif session == "x11":
        for key in ("xdotool", "xclip"):
            if not req.get(key):
                missing_keys.append(key)
        if not req.get("wmctrl"):
            missing_keys.append("wmctrl")
        if not req.get("import"):
            missing_keys.append("import")
    if include_ocr and not opt.get("tesseractOcr"):
        missing_keys.append("tesseractOcr")
    if include_workspace:
        for key in ("xvfb", "openbox"):
            if opt.get(key) is False:
                missing_keys.append(key)
        if session == "wayland" and ("xvfb" in opt or "openbox" in opt):
            for key in ("xdotool", "wmctrl", "xclip", "import"):
                if req.get(key) is False:
                    missing_keys.append(key)
    if include_voice:
        for key in ("voiceRecorder", "voicePlayer", "voiceFallbackTts"):
            if opt.get(key) is False:
                missing_keys.append(key)

    return sorted({pkg_map[k] for k in missing_keys if k in pkg_map})


def build_install_commands(
    pkg_mgr: str,
    packages: list[str],
    is_root: bool | None = None,
    non_interactive: bool = False,
) -> list[list[str]]:
    """Build package-manager argv commands, prepending sudo (or sudo -n) when non-root."""
    root = (os.geteuid() == 0) if is_root is None else is_root
    prefix: list[str] = [] if root else (["sudo", "-n"] if non_interactive else ["sudo"])
    if pkg_mgr == "apt-get":
        return [
            [*prefix, "apt-get", "update"],
            [*prefix, "apt-get", "install", "-y", *packages],
        ]
    if pkg_mgr == "dnf":
        return [[*prefix, "dnf", "install", "-y", *packages]]
    if pkg_mgr == "pacman":
        return [[*prefix, "pacman", "-S", "--noconfirm", "--needed", *packages]]
    raise ValueError(f"Unsupported package manager: {pkg_mgr!r}")


def install_missing_dependencies(
    deps: dict[str, Any] | None = None,
    *,
    include_ocr: bool = True,
    include_workspace: bool = True,
    include_voice: bool = True,
    runner: Any = subprocess.run,
    which: Any = shutil.which,
    is_root: bool | None = None,
    non_interactive: bool = False,
) -> dict[str, Any]:
    """Automatically detect and install only the system packages missing on this machine."""
    report = deps if deps is not None else check_dependencies()
    pkg_mgr = detect_package_manager(which=which)
    packages = missing_package_list(
        report,
        pkg_mgr,
        include_ocr=include_ocr,
        include_workspace=include_workspace,
        include_voice=include_voice,
    )
    required_missing = missing_package_list(
        report,
        pkg_mgr,
        include_ocr=False,
        include_workspace=False,
        include_voice=False,
    )
    optional_missing = [p for p in packages if p not in required_missing]

    if not packages:
        return {
            "needed": False,
            "ok": True,
            "requiredOk": True,
            "optionalOk": True,
            "packageManager": pkg_mgr,
            "installed": [],
            "commands": [],
        }
    if pkg_mgr is None:
        return {
            "needed": True,
            "ok": not required_missing,
            "requiredOk": not required_missing,
            "optionalOk": not optional_missing,
            "packageManager": None,
            "missing": packages,
            "error": "No supported package manager (apt-get, dnf, pacman) found.",
        }

    root = (os.geteuid() == 0) if is_root is None else is_root
    prefix: list[str] = [] if root else (["sudo", "-n"] if non_interactive else ["sudo"])
    executed: list[list[str]] = []
    warnings: list[str] = []
    failed_cmd: list[str] | None = None
    last_rc = 0

    if pkg_mgr == "apt-get":
        # Try direct install first so broken third-party PPAs do not abort apt-get update.
        install_cmd = [*prefix, "apt-get", "install", "-y", *packages]
        executed.append(install_cmd)
        proc = runner(install_cmd)
        last_rc = int(getattr(proc, "returncode", 1))
        if last_rc != 0:
            update_cmd = [*prefix, "apt-get", "update"]
            executed.append(update_cmd)
            upd = runner(update_cmd)
            upd_rc = int(getattr(upd, "returncode", 0))
            if upd_rc != 0:
                warnings.append(
                    f"apt-get update exited with code {upd_rc} (possibly a third-party repo); retrying install anyway."
                )
            executed.append(install_cmd)
            proc = runner(install_cmd)
            last_rc = int(getattr(proc, "returncode", 1))
            if last_rc != 0:
                failed_cmd = install_cmd
    else:
        for cmd in build_install_commands(
            pkg_mgr,
            packages,
            is_root=root,
            non_interactive=non_interactive,
        ):
            executed.append(cmd)
            proc = runner(cmd)
            last_rc = int(getattr(proc, "returncode", 1))
            if last_rc != 0:
                failed_cmd = cmd
                break

    if failed_cmd is not None:
        manual = [
            " ".join(c)
            for c in build_install_commands(
                pkg_mgr,
                packages,
                is_root=False,
                non_interactive=False,
            )
        ]
        if not required_missing:
            # Only optional packages (e.g. tesseract-ocr) failed — never block setup/pairing.
            warn_msg = (
                f"Optional package(s) ({', '.join(optional_missing)}) failed to install "
                f"(exit code {last_rc}); continuing without them."
            )
            warnings.append(warn_msg)
            return {
                "needed": True,
                "ok": True,
                "requiredOk": True,
                "optionalOk": False,
                "packageManager": pkg_mgr,
                "missing": packages,
                "installed": [],
                "failedCommand": failed_cmd,
                "commands": executed,
                "manualCommands": manual,
                "requiresSudo": (not root and non_interactive),
                "warning": " ".join(warnings),
            }
        return {
            "needed": True,
            "ok": False,
            "requiredOk": False,
            "optionalOk": not optional_missing,
            "packageManager": pkg_mgr,
            "missing": packages,
            "failedCommand": failed_cmd,
            "commands": executed,
            "manualCommands": manual,
            "requiresSudo": (not root and non_interactive),
            "error": f"Command failed with exit code {last_rc}: {' '.join(failed_cmd)}",
            **({"warning": " ".join(warnings)} if warnings else {}),
        }

    result: dict[str, Any] = {
        "needed": True,
        "ok": True,
        "requiredOk": True,
        "optionalOk": True,
        "packageManager": pkg_mgr,
        "installed": packages,
        "commands": executed,
    }
    if warnings:
        result["warning"] = " ".join(warnings)
    return result


ENV_D_CONTENT = "\n".join(
    [
        "# Managed by Skydyve — enables toolkit accessibility trees session-wide.",
        *(f"{k}={v}" for k, v in DEFAULT_A11Y_ENV.items()),
        "",
    ]
)


def _atomic_write(path: Path, text: str, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.")
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _check_gi_module(name: str, version: str) -> bool:
    try:
        import gi

        gi.require_version(name, version)
        __import__(f"gi.repository.{name}", fromlist=[name])
        return True
    except Exception:
        return False


def _check_gst_element(element: str) -> bool:
    try:
        import gi

        gi.require_version("Gst", "1.0")
        from gi.repository import Gst

        Gst.init(None)
        return Gst.ElementFactory.find(element) is not None
    except Exception:
        return False


def check_dependencies() -> dict[str, Any]:
    """Inspect required and optional Ubuntu desktop dependencies."""
    session = detect_session_type()
    has_gi = _check_gi_module("GLib", "2.0") and _check_gi_module("Gio", "2.0")
    has_atspi = _check_gi_module("Atspi", "2.0")
    has_gdk = _check_gi_module("Gdk", "3.0")
    has_gst = _check_gi_module("Gst", "1.0")
    has_pw = _check_gst_element("pipewiresrc")
    try:
        import PIL  # noqa: F401

        has_pil = True
    except ImportError:
        has_pil = False

    has_wl_clip = bool(shutil.which("wl-copy") and shutil.which("wl-paste"))
    has_xdo = bool(shutil.which("xdotool"))
    has_wmctrl = bool(shutil.which("wmctrl"))
    has_xclip = bool(shutil.which("xclip"))
    has_import = bool(shutil.which("import"))
    has_tesseract = ocr_mod.is_available()
    has_xvfb = bool(shutil.which("Xvfb"))
    has_openbox = bool(shutil.which("openbox"))
    uinput_exists = os.path.exists(UINPUT_PATH)
    uinput_ok = uinput_available()

    gsettings_a11y = None
    if shutil.which("gsettings"):
        proc = subprocess.run(
            ["gsettings", "get", "org.gnome.desktop.interface", "toolkit-accessibility"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if proc.returncode == 0:
            gsettings_a11y = proc.stdout.strip().lower() == "true"

    missing_required: list[str] = []
    apt_hints: list[str] = []
    apt_map = PACKAGE_MANAGERS["apt-get"]
    if not has_gi:
        missing_required.append("PyGObject (GLib/Gio)")
        apt_hints.append(apt_map["gi"])
    if not has_atspi:
        missing_required.append("AT-SPI2 introspection")
        apt_hints.append(apt_map["atspi"])
    if not has_gdk:
        missing_required.append("GDK3 introspection")
        apt_hints.append(apt_map["gdk"])
    if not has_pil:
        missing_required.append("Pillow (PIL)")
        apt_hints.append(apt_map["pil"])
    if session == "wayland":
        if not has_gst or not has_pw:
            missing_required.append("GStreamer PipeWire plugin")
            apt_hints.extend([apt_map["gst"], apt_map["pipewiresrc"]])
        if not has_wl_clip:
            missing_required.append("wl-clipboard")
            apt_hints.append(apt_map["wlClipboard"])
    elif session == "x11":
        if not has_xdo:
            missing_required.append("xdotool")
            apt_hints.append(apt_map["xdotool"])
        if not has_xclip:
            missing_required.append("xclip")
            apt_hints.append(apt_map["xclip"])

    try:
        from skydyve.wm import detect_provider

        wm_provider = detect_provider()
        wm_info = wm_provider.status()
    except Exception as exc:
        wm_info = {
            "provider": "unavailable",
            "available": False,
            "connected": False,
            "stackKnown": False,
            "capabilities": {},
            "bridge": None,
            "error": str(exc),
        }
    bridge = wm_info.get("bridge") if isinstance(wm_info, dict) else None
    ext_dir = gnome_extension_dir()
    ext_installed = (ext_dir / "metadata.json").is_file() and (ext_dir / "extension.js").is_file()
    ext_enabled = bool(isinstance(bridge, dict) and bridge.get("enabled")) or None
    if ext_enabled is None:
        ext_enabled = False
        if shutil.which("gnome-extensions"):
            try:
                proc = subprocess.run(
                    ["gnome-extensions", "list"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                ext_enabled = EXTENSION_UUID in (proc.stdout or "")
            except Exception:
                ext_enabled = False
        if not ext_enabled:
            ext_enabled = gsettings_extension_enabled(EXTENSION_UUID)
    bridge_connected = bool(isinstance(bridge, dict) and bridge.get("connected")) or dbus_bridge_connected()
    needs_relogin = bool(ext_installed and ext_enabled and not bridge_connected)
    autostart_file = autostart_path()
    autostart_installed = autostart_file.is_file()
    needs_extension = bool(
        session == "wayland"
        and "gnome" in (os.environ.get("XDG_CURRENT_DESKTOP") or "").lower()
        and not bridge_connected
    )
    ewmh_tools = {
        name: bool(shutil.which(name)) for name in ("wmctrl", "xdotool", "xprop", "xwininfo")
    }

    # Voice module live stack probe
    try:
        from skydyve.voice import detect_audio_player, detect_audio_recorder, detect_stt_backends, detect_tts_backends
        from skydyve.voice_bridge import detect_agent_bridges

        voice_rec = detect_audio_recorder()
        voice_player = detect_audio_player()
        voice_mp3_player = next((c for c in ("ffplay", "pw-play", "paplay", "mpv") if shutil.which(c)), None)
        tts_info = detect_tts_backends()
        stt_info = detect_stt_backends()
        bridge_info = detect_agent_bridges()
        try:
            from skydyve.acp_client import detect_acp_agents

            acp_info = detect_acp_agents()
        except Exception:
            acp_info = {"available": [], "supported": []}
        voice_neural_ok = "edge-tts" in (tts_info.get("available") or [])
        voice_neural_broken = "edge-tts" in (tts_info.get("broken") or [])
        voice_local_tts = "piper" in (tts_info.get("available") or [])
        voice_local_tts_model = tts_info.get("piperModel")
        voice_local_tts_binary = tts_info.get("piperBinary")
        voice_local_stt = bool(stt_info.get("hasLocalTextStt"))
        voice_local_stt_engine = str(stt_info.get("active") or "audio-only")
        voice_offline_tts = any(
            x in (tts_info.get("available") or [])
            for x in ("espeak-ng", "espeak", "piper", "spd-say", "festival", "flite")
        )
        voice_ai_providers = list(tts_info.get("aiProviders") or [])
    except Exception:
        voice_rec = None
        voice_player = None
        voice_mp3_player = None
        voice_neural_ok = False
        voice_neural_broken = False
        voice_local_stt = False
        voice_local_stt_engine = "audio-only"
        voice_offline_tts = False
        voice_local_tts = False
        voice_local_tts_model = None
        voice_local_tts_binary = None
        voice_ai_providers = []
        acp_info = {"available": [], "supported": []}
        bridge_info = {"active": None, "available": [], "hasAgentBridge": False}

    pkg_mgr_now = detect_package_manager()
    voice_opt_probe = {
        "voiceRecorder": bool(voice_rec),
        "voicePlayer": bool(voice_mp3_player),
        "voiceFallbackTts": bool(voice_offline_tts),
    }
    voice_missing_pkgs = (
        sorted({PACKAGE_MANAGERS[pkg_mgr_now][k] for k, ok in voice_opt_probe.items() if not ok and k in PACKAGE_MANAGERS[pkg_mgr_now]})
        if pkg_mgr_now in PACKAGE_MANAGERS
        else []
    )

    return {
        "sessionType": session,
        "wm": wm_info,
        "extension": {
            "uuid": EXTENSION_UUID,
            "installed": ext_installed,
            "enabled": ext_enabled,
            "connected": bridge_connected,
            "needsRelogin": needs_relogin,
            "sourceAvailable": EXTENSION_SOURCE_DIR.is_dir(),
            "path": str(ext_dir),
        },
        "autostart": {
            "installed": autostart_installed,
            "path": str(autostart_file),
            "singleInstance": True,
        },
        "needsExtension": needs_extension,
        "needsRelogin": needs_relogin,
        "ewmhTools": ewmh_tools,
        "voice": {
            "recorder": voice_rec,
            "player": voice_player,
            "mp3Player": voice_mp3_player,
            "localTts": voice_local_tts,
            "localTtsEngine": "piper" if voice_local_tts else None,
            "localTtsBinary": voice_local_tts_binary,
            "localTtsModel": voice_local_tts_model,
            "neuralTts": voice_neural_ok,
            "neuralTtsBroken": voice_neural_broken,
            "localStt": voice_local_stt,
            "localSttEngine": voice_local_stt_engine,
            "offlineTts": voice_offline_tts,
            "aiProviders": voice_ai_providers,
            "agentBridge": bridge_info,
            "liveAcpAgents": list(acp_info.get("available") or []),
            "missingSystemPackages": voice_missing_pkgs,
            "ready": bool(voice_rec and voice_mp3_player and (voice_local_tts or voice_neural_ok or voice_ai_providers or voice_offline_tts)),
        },
        "required": {
            "gi": has_gi,
            "atspi": has_atspi,
            "gdk": has_gdk,
            "pil": has_pil,
            "gst": has_gst,
            "pipewiresrc": has_pw,
            "wlClipboard": has_wl_clip,
            "xdotool": has_xdo,
            "wmctrl": has_wmctrl,
            "xclip": has_xclip,
            "import": has_import,
        },
        "optional": {
            "tesseractOcr": has_tesseract,
            "xvfb": has_xvfb,
            "openbox": has_openbox,
            "voiceRecorder": bool(voice_rec),
            "voicePlayer": bool(voice_mp3_player),
            "voiceFallbackTts": bool(voice_offline_tts),
            "localTts": voice_local_tts,
            "neuralTts": voice_neural_ok,
            "localStt": voice_local_stt,
        },
        "kernel": {
            "uinputExists": uinput_exists,
            "uinputAccessible": uinput_ok,
            "uinputRuleInstalled": UDEV_UINPUT_RULE_PATH.is_file(),
        },
        "accessibility": {
            "gsettingsToolkitAccessibility": gsettings_a11y,
            "envDInstalled": ENV_D_PATH.is_file(),
            "dbusStatus": get_dbus_a11y_status(),
        },
        "pairing": {
            "hasRestoreToken": bool(load_restore_token()),
        },
        "skills": {
            "globalInstalled": (Path.home() / ".agents" / "skills" / "skydyve" / "SKILL.md").is_file(),
        },
        "mcp": check_mcp_setup(),
        "missingRequired": missing_required,
        "aptCommand": (
            f"sudo apt install -y {' '.join(sorted(set(apt_hints)))}" if apt_hints else None
        ),
        "optionalAptCommand": None if has_tesseract else "sudo apt install -y tesseract-ocr",
    }


def install_a11y_session(
    env_d_path: Path | None = None,
    apply_live: bool = True,
) -> dict[str, Any]:
    """Enable accessibility trees session-wide (persistent + live, without launching Orca)."""
    target = env_d_path or ENV_D_PATH
    _atomic_write(target, ENV_D_CONTENT, mode=0o644)
    result: dict[str, Any] = {"envDPath": str(target), "envDWritten": True}

    if not apply_live:
        return result

    if shutil.which("gsettings"):
        proc = subprocess.run(
            ["gsettings", "set", "org.gnome.desktop.interface", "toolkit-accessibility", "true"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        result["gsettingsSet"] = proc.returncode == 0

    result["dbusStatus"] = enable_dbus_a11y_status(enable=True)

    env_assignments = [f"{k}={v}" for k, v in DEFAULT_A11Y_ENV.items()]
    if shutil.which("systemctl"):
        proc = subprocess.run(
            ["systemctl", "--user", "set-environment", *env_assignments],
            capture_output=True,
            text=True,
            timeout=5,
        )
        result["systemctlEnvSet"] = proc.returncode == 0
    if shutil.which("dbus-update-activation-environment"):
        proc = subprocess.run(
            ["dbus-update-activation-environment", "--systemd", *env_assignments],
            capture_output=True,
            text=True,
            timeout=5,
        )
        result["dbusEnvUpdated"] = proc.returncode == 0
    return result


def uninstall_a11y_session(
    env_d_path: Path | None = None,
    apply_live: bool = True,
) -> dict[str, Any]:
    """Revert session-wide accessibility configuration created by Skydyve."""
    target = env_d_path or ENV_D_PATH
    removed = False
    if target.exists():
        target.unlink()
        removed = True
    result: dict[str, Any] = {"envDPath": str(target), "envDRemoved": removed}

    if not apply_live:
        return result

    if shutil.which("gsettings"):
        proc = subprocess.run(
            ["gsettings", "set", "org.gnome.desktop.interface", "toolkit-accessibility", "false"],
            capture_output=True,
            timeout=5,
        )
        result["gsettingsReverted"] = proc.returncode == 0
    if shutil.which("systemctl"):
        subprocess.run(
            ["systemctl", "--user", "unset-environment", "ACCESSIBILITY_ENABLED", "QT_ACCESSIBILITY"],
            capture_output=True,
            timeout=5,
        )
    enable_dbus_a11y_status(enable=False)
    return result


def install_launcher(bin_dir: Path | None = None, repo_root: Path | None = None) -> Path:
    """Install an executable `skydyve` launcher in ~/.local/bin/skydyve."""
    target_dir = bin_dir or (Path.home() / ".local" / "bin")
    target_dir.mkdir(parents=True, exist_ok=True)
    launcher = target_dir / "skydyve"
    root = repo_root or Path(__file__).resolve().parent.parent
    script = (
        "#!/usr/bin/env python3\n"
        "import sys\n"
        f"sys.path.insert(0, {str(root)!r})\n"
        "from skydyve.__main__ import main\n"
        "raise SystemExit(main())\n"
    )
    _atomic_write(launcher, script, mode=0o755)
    os.chmod(launcher, launcher.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    try:
        pkg_dir = root / "skydyve"
        if pkg_dir.is_dir():
            compileall.compile_dir(str(pkg_dir), quiet=1, force=False)
    except Exception:
        pass
    return launcher


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"Non-finite JSON constant not allowed: {value}")


def _patch_json_mcp(path: Path, container_key: str, entry: dict[str, Any]) -> bool:
    if not path.parent.exists():
        return False
    data: dict[str, Any] = {}
    if path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"), parse_constant=_reject_json_constant)
            if isinstance(loaded, dict):
                data = loaded
        except (json.JSONDecodeError, ValueError):
            return False
    servers = data.setdefault(container_key, {})
    if not isinstance(servers, dict):
        return False
    servers["skydyve"] = entry
    _atomic_write(path, json.dumps(data, indent=2, allow_nan=False) + "\n", mode=0o600)
    return True


def _unpatch_json_mcp(path: Path, container_key: str) -> bool:
    if not path.exists():
        return False
    try:
        data = json.loads(path.read_text(encoding="utf-8"), parse_constant=_reject_json_constant)
    except (json.JSONDecodeError, ValueError):
        return False
    servers = data.get(container_key) if isinstance(data, dict) else None
    if isinstance(servers, dict) and "skydyve" in servers:
        del servers["skydyve"]
        _atomic_write(path, json.dumps(data, indent=2, allow_nan=False) + "\n", mode=0o600)
        return True
    return False


_CODEX_SECTION_RE = re.compile(
    r"(?ms)^\[mcp_servers\.skydyve\]\n.*?(?=^\[|\Z)"
)


def _patch_codex_toml(path: Path, command: str) -> bool:
    if not path.parent.exists():
        return False
    existing = path.read_text(encoding="utf-8") if path.exists() else ""
    block = f"[mcp_servers.skydyve]\ncommand = {json.dumps(command, allow_nan=False)}\nargs = [\"mcp\"]\n"
    if _CODEX_SECTION_RE.search(existing):
        updated = _CODEX_SECTION_RE.sub(block + "\n", existing)
    else:
        sep = "" if (not existing or existing.endswith("\n\n")) else ("\n" if existing.endswith("\n") else "\n\n")
        updated = existing + sep + block
    _atomic_write(path, updated, mode=0o600)
    return True


def _unpatch_codex_toml(path: Path) -> bool:
    if not path.exists():
        return False
    existing = path.read_text(encoding="utf-8")
    if not _CODEX_SECTION_RE.search(existing):
        return False
    updated = _CODEX_SECTION_RE.sub("", existing).rstrip() + "\n"
    _atomic_write(path, updated, mode=0o600)
    return True


def _agent_mcp_targets(home: Path) -> list[dict[str, Any]]:
    """Single source of truth for supported AI agent MCP config paths."""
    return [
        {
            "agent": "gemini",
            "path": home / ".gemini" / "settings.json",
            "format": "json",
            "key": "mcpServers",
            "detected": (home / ".gemini").exists(),
        },
        {
            "agent": "antigravity-cli",
            "path": home / ".gemini" / "config" / "mcp_config.json",
            "format": "json",
            "key": "mcpServers",
            "detected": (home / ".gemini" / "config").exists(),
        },
        {
            "agent": "antigravity",
            "path": home / ".gemini" / "antigravity" / "mcp_config.json",
            "format": "json",
            "key": "mcpServers",
            "detected": (home / ".gemini" / "antigravity").exists(),
        },
        {
            "agent": "antigravity-ide",
            "path": home / ".gemini" / "antigravity-ide" / "mcp_config.json",
            "format": "json",
            "key": "mcpServers",
            "detected": (home / ".gemini" / "antigravity-ide").exists(),
        },
        {
            "agent": "claude",
            "path": home / ".claude.json",
            "format": "json",
            "key": "mcpServers",
            "detected": (home / ".claude.json").exists(),
        },
        {
            "agent": "cursor",
            "path": home / ".cursor" / "mcp.json",
            "format": "json",
            "key": "mcpServers",
            "detected": (home / ".cursor").exists(),
        },
        {
            "agent": "opencode",
            "path": home / ".config" / "opencode" / "opencode.json",
            "format": "json",
            "key": "mcp",
            "detected": (home / ".config" / "opencode").exists(),
            "opencode": True,
        },
        {
            "agent": "codex",
            "path": home / ".codex" / "config.toml",
            "format": "toml",
            "detected": (home / ".codex").exists(),
        },
    ]


def _is_agent_mcp_configured(target: dict[str, Any]) -> bool:
    path: Path = target["path"]
    if not path.is_file():
        return False
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return False
    if target["format"] == "toml":
        return bool(_CODEX_SECTION_RE.search(raw))
    try:
        data = json.loads(raw, parse_constant=_reject_json_constant)
    except (json.JSONDecodeError, ValueError):
        return False
    servers = data.get(target["key"]) if isinstance(data, dict) else None
    return isinstance(servers, dict) and "skydyve" in servers


def check_mcp_setup(home_dir: Path | None = None) -> dict[str, Any]:
    """Check whether `skydyve mcp` is registered across all detected AI agent configs."""
    home = home_dir or Path.home()
    configured: list[str] = []
    missing: list[str] = []
    configs: list[dict[str, Any]] = []
    for target in _agent_mcp_targets(home):
        if not target["detected"]:
            continue
        is_cfg = _is_agent_mcp_configured(target)
        agent = str(target["agent"])
        if is_cfg:
            configured.append(agent)
        else:
            missing.append(agent)
        configs.append(
            {
                "agent": agent,
                "path": str(target["path"]),
                "exists": target["path"].is_file(),
                "configured": is_cfg,
            }
        )
    all_ok = len(missing) == 0 and (len(configured) > 0 or len(configs) == 0)
    return {
        "configured": configured,
        "missing": missing,
        "configs": configs,
        "allConfigured": all_ok,
        "reloadRequiredHint": (
            "Reload/restart your AI client (or refresh MCP servers) so `skydyve` MCP tools load into this session."
        ),
    }


def configure_agents(
    command: str,
    agents: list[str] | None = None,
    home_dir: Path | None = None,
) -> list[str]:
    """Register `skydyve mcp` in detected (or explicitly selected) AI agent configs."""
    home = home_dir or Path.home()
    selected = {a.lower() for a in agents} if agents else None
    configured: list[str] = []

    std_entry = {"command": command, "args": ["mcp"]}
    opencode_entry = {"type": "local", "command": [command, "mcp"], "enabled": True}

    for target in _agent_mcp_targets(home):
        name = str(target["agent"])
        if selected is not None and "*" not in selected and name not in selected:
            continue
        if not target["detected"]:
            continue
        path: Path = target["path"]
        if target["format"] == "toml":
            if _patch_codex_toml(path, command):
                configured.append(name)
        else:
            entry = opencode_entry if target.get("opencode") else std_entry
            if _patch_json_mcp(path, str(target["key"]), entry):
                configured.append(name)

    return configured


def unconfigure_agents(home_dir: Path | None = None) -> list[str]:
    """Remove `skydyve` MCP entries from known agent config files."""
    home = home_dir or Path.home()
    removed: list[str] = []
    for target in _agent_mcp_targets(home):
        name = str(target["agent"])
        path: Path = target["path"]
        if target["format"] == "toml":
            if _unpatch_codex_toml(path):
                removed.append(name)
        else:
            if _unpatch_json_mcp(path, str(target["key"])):
                removed.append(name)
    return removed


def setup_mcp(
    agents: list[str] | None = None,
    home_dir: Path | None = None,
    install_skill_files: bool = True,
    bin_dir: Path | None = None,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Ensure launcher exists, register `skydyve mcp` in detected agent configs, and refresh SKILL.md."""
    home = home_dir or Path.home()
    before = check_mcp_setup(home_dir=home)
    launcher = install_launcher(
        bin_dir=bin_dir if bin_dir is not None else (home / ".local" / "bin"),
        repo_root=repo_root,
    )
    configured = configure_agents(str(launcher), agents=agents, home_dir=home)
    installed_skills = install_skills(home_dir=home) if install_skill_files else []
    after = check_mcp_setup(home_dir=home)
    before_set = set(before["configured"])
    newly = [a for a in after["configured"] if a not in before_set]
    reload_required = bool(newly)
    user_actions: list[str] = []
    if reload_required or after["configured"]:
        user_actions.append(after["reloadRequiredHint"])
    if after["missing"]:
        user_actions.append(
            f"Some detected agent configs could not be updated automatically: {', '.join(after['missing'])}."
        )
    return {
        "ok": True,
        "launcher": str(launcher),
        "configuredAgents": configured,
        "newlyConfigured": newly,
        "installedSkills": installed_skills,
        "mcp": after,
        "reloadRequired": reload_required,
        "userActionRequired": user_actions,
    }


def _skill_source_path() -> Path:
    return Path(__file__).resolve().parent.parent / "SKILL.md"


def _skill_target_dirs(home: Path) -> list[Path]:
    """Return global skill directories to install SKILL.md into."""
    targets: list[Path] = [home / ".agents" / "skills" / "skydyve"]
    if (home / ".gemini").exists():
        targets.append(home / ".gemini" / "skills" / "skydyve")
    if (home / ".claude").exists() or (home / ".claude.json").exists():
        targets.append(home / ".claude" / "skills" / "skydyve")
    if (home / ".codex").exists():
        targets.append(home / ".codex" / "skills" / "skydyve")
    if (home / ".cursor").exists():
        targets.append(home / ".cursor" / "skills" / "skydyve")
    if (home / ".config" / "opencode").exists():
        targets.append(home / ".config" / "opencode" / "skills" / "skydyve")
    return targets


def install_skills(
    home_dir: Path | None = None,
    skill_source: Path | None = None,
) -> list[str]:
    """Install SKILL.md globally into ~/.agents/skills and detected agent skill dirs."""
    home = home_dir or Path.home()
    source = skill_source or _skill_source_path()
    content = source.read_text(encoding="utf-8")
    installed: list[str] = []
    for target_dir in _skill_target_dirs(home):
        dest = target_dir / "SKILL.md"
        _atomic_write(dest, content, mode=0o644)
        installed.append(str(dest))
    return installed


def uninstall_skills(home_dir: Path | None = None) -> list[str]:
    """Remove globally installed Skydyve SKILL.md files from all known skill dirs."""
    home = home_dir or Path.home()
    candidates = [
        home / ".agents" / "skills" / "skydyve",
        home / ".gemini" / "skills" / "skydyve",
        home / ".claude" / "skills" / "skydyve",
        home / ".codex" / "skills" / "skydyve",
        home / ".cursor" / "skills" / "skydyve",
        home / ".config" / "opencode" / "skills" / "skydyve",
    ]
    removed: list[str] = []
    for target_dir in candidates:
        skill_file = target_dir / "SKILL.md"
        if skill_file.exists():
            skill_file.unlink()
            removed.append(str(skill_file))
        if target_dir.is_dir():
            try:
                target_dir.rmdir()
            except OSError:
                pass
    return removed


def setup_uinput_rule(
    *,
    rule_path: Path | None = None,
    runner: Any = subprocess.run,
    is_root: bool | None = None,
    non_interactive: bool = False,
) -> dict[str, Any]:
    """Install a local uaccess udev rule granting the active desktop user /dev/uinput access."""
    target = rule_path or UDEV_UINPUT_RULE_PATH
    if uinput_available():
        return {"needed": False, "ok": True, "uinputAccessible": True, "rulePath": str(target)}
    if not os.path.exists(UINPUT_PATH):
        return {
            "needed": False,
            "ok": False,
            "uinputAccessible": False,
            "warning": f"{UINPUT_PATH} not present on this kernel; falling back to portal/X11 input.",
        }

    root = (os.geteuid() == 0) if is_root is None else is_root
    prefix: list[str] = [] if root else (["sudo", "-n"] if non_interactive else ["sudo"])
    manual = [
        f"echo '{UDEV_UINPUT_RULE_CONTENT.strip()}' | sudo tee {target}",
        "sudo udevadm control --reload-rules && sudo udevadm trigger --name-match=uinput",
    ]

    try:
        write_proc = runner(
            [*prefix, "tee", str(target)],
            input=UDEV_UINPUT_RULE_CONTENT,
            text=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if int(getattr(write_proc, "returncode", 1)) != 0:
            return {
                "needed": True,
                "ok": False,
                "uinputAccessible": False,
                "rulePath": str(target),
                "manualCommands": manual,
                "warning": "Could not write /dev/uinput udev rule; falling back to portal/X11 input.",
            }
        runner([*prefix, "udevadm", "control", "--reload-rules"], capture_output=True)
        runner([*prefix, "udevadm", "trigger", "--name-match=uinput"], capture_output=True)
        return {
            "needed": True,
            "ok": True,
            "uinputAccessible": uinput_available(),
            "rulePath": str(target),
        }
    except Exception as exc:
        return {
            "needed": True,
            "ok": False,
            "uinputAccessible": False,
            "rulePath": str(target),
            "manualCommands": manual,
            "warning": f"udev setup skipped ({exc}); falling back to portal/X11 input.",
        }


PIPER_MODEL_FILENAME = "en_US-lessac-medium.onnx"
PIPER_MODEL_BASE_URL = "https://huggingface.co/rhasspy/piper-voices/resolve/main/en/en_US/lessac/medium/"


def _download_to_file(url: str, dest: Path, timeout: float = 120.0) -> bool:
    try:
        import urllib.request

        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(dest.suffix + ".part")
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            with open(tmp, "wb") as fh:
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    fh.write(chunk)
        if tmp.stat().st_size <= 0:
            tmp.unlink(missing_ok=True)
            return False
        tmp.replace(dest)
        return True
    except Exception:
        return False


def _find_uv(which: Callable[[str], str | None]) -> str | None:
    """Find uv on PATH, with a Homebrew fallback only when that bin dir is on PATH."""
    uv_bin = which("uv")
    if not uv_bin and which is shutil.which:
        brew_dir = Path("/home/linuxbrew/.linuxbrew/bin")
        if str(brew_dir) in os.environ.get("PATH", "").split(os.pathsep):
            brew_uv = brew_dir / "uv"
            if brew_uv.is_file() and os.access(brew_uv, os.X_OK):
                uv_bin = str(brew_uv)
    return uv_bin


def ensure_local_tts(
    *,
    which: Callable[[str], str | None] = shutil.which,
    runner: Callable[..., Any] = subprocess.run,
    venv_dir: Path | None = None,
    model_dir: Path | None = None,
    downloader: Callable[[str, Path], bool] | None = None,
) -> dict[str, Any]:
    """Ensure the preferred local neural TTS stack: Piper binary + voice model."""
    v_dir = Path(venv_dir) if venv_dir is not None else (DATA_DIR / "voice-venv")
    v_py = v_dir / "bin" / "python"
    v_piper = v_dir / "bin" / "piper"
    m_dir = Path(model_dir) if model_dir is not None else (DATA_DIR / "voice-models")
    model_name = PIPER_MODEL_FILENAME
    env_model = os.environ.get("SKYDYVE_PIPER_MODEL", "").strip()
    model_path = Path(env_model).expanduser() if env_model else (m_dir / model_name)

    candidates: list[str] = []
    found = which("piper")
    if found:
        candidates.append(found)
    local_piper = Path.home() / ".local" / "bin" / "piper"
    if local_piper.is_file() and os.access(local_piper, os.X_OK):
        candidates.append(str(local_piper))
    if v_piper.is_file() and os.access(v_piper, os.X_OK):
        candidates.append(str(v_piper))
    if str(v_piper) not in candidates and v_dir.exists():
        # In isolated installs the venv shim is the canonical path after installation.
        pass
    binary = candidates[0] if candidates else None
    method: str | None = None
    needed = False
    install_errs: list[str] = []

    if not binary:
        needed = True
        uv_bin = _find_uv(which)
        if uv_bin:
            try:
                v_dir.parent.mkdir(parents=True, exist_ok=True)
                if not (v_py.is_file() and os.access(v_py, os.X_OK)):
                    mk = runner([uv_bin, "venv", str(v_dir)], capture_output=True, text=True, timeout=60)
                    if int(getattr(mk, "returncode", 1)) != 0:
                        install_errs.append((getattr(mk, "stderr", "") or "").strip() or "uv venv failed")
                if not install_errs:
                    inst = runner(
                        [uv_bin, "pip", "install", "--python", str(v_py), "piper-tts"],
                        capture_output=True,
                        text=True,
                        timeout=300,
                    )
                    if int(getattr(inst, "returncode", 1)) == 0:
                        method = "uv"
                        binary = str(v_piper)
                    else:
                        install_errs.append((getattr(inst, "stderr", "") or "").strip() or "uv pip install piper-tts failed")
            except Exception as exc:
                install_errs.append(str(exc))
        if not binary:
            try:
                v_dir.parent.mkdir(parents=True, exist_ok=True)
                if not (v_py.is_file() and os.access(v_py, os.X_OK)):
                    mk = runner([sys.executable, "-m", "venv", str(v_dir)], capture_output=True, text=True, timeout=60)
                    if int(getattr(mk, "returncode", 1)) != 0:
                        install_errs.append((getattr(mk, "stderr", "") or "").strip() or "python -m venv failed")
                if not install_errs or (v_py.is_file() and os.access(v_py, os.X_OK)):
                    v_pip = v_dir / "bin" / "pip"
                    inst = runner(
                        [str(v_pip), "install", "--upgrade", "piper-tts"],
                        capture_output=True,
                        text=True,
                        timeout=300,
                    )
                    if int(getattr(inst, "returncode", 1)) == 0:
                        method = "venv"
                        binary = str(v_piper)
                    else:
                        install_errs.append((getattr(inst, "stderr", "") or "").strip() or "pip install piper-tts failed")
            except Exception as exc:
                install_errs.append(str(exc))

    model_ok = model_path.is_file() and model_path.stat().st_size > 0
    config_path = Path(str(model_path) + ".json")
    config_ok = config_path.is_file() and config_path.stat().st_size > 0
    if not model_ok or not config_ok:
        needed = True
        dl = downloader or _download_to_file
        base = os.environ.get("SKYDYVE_PIPER_MODEL_BASE_URL", "").strip() or PIPER_MODEL_BASE_URL
        base = base.rstrip("/") + "/"
        if not model_ok:
            url = base + model_path.name
            try:
                ok_dl = bool(dl(url, model_path))
            except Exception:
                ok_dl = False
            if not ok_dl:
                install_errs.append(f"model download failed: {url}")
            model_ok = model_path.is_file() and model_path.stat().st_size > 0
        if model_ok and not config_ok:
            url = base + config_path.name
            try:
                ok_cfg = bool(dl(url, config_path))
            except Exception:
                ok_cfg = False
            if not ok_cfg:
                install_errs.append(f"model config download failed: {url}")
            config_ok = config_path.is_file() and config_path.stat().st_size > 0

    ok = bool(binary and model_ok and config_ok)
    out: dict[str, Any] = {
        "ok": ok,
        "needed": needed,
        "installed": ok,
        "repaired": bool(ok and needed),
        "engine": "piper",
        "path": binary,
        "model": str(model_path),
        "modelPath": str(model_path),
        "modelReady": bool(model_ok and config_ok),
        "method": method,
    }
    if install_errs and not ok:
        out["error"] = "; ".join(install_errs)
    return out


def ensure_neural_tts(
    *,
    which: Callable[[str], str | None] = shutil.which,
    runner: Callable[..., Any] = subprocess.run,
    venv_dir: Path | None = None,
    bin_dir: Path | None = None,
) -> dict[str, Any]:
    """Ensure runnable neural edge-tts is installed (PATH -> ~/.local/bin -> uv -> pipx -> isolated venv)."""
    v_dir = Path(venv_dir) if venv_dir is not None else (DATA_DIR / "voice-venv")
    b_dir = Path(bin_dir) if bin_dir is not None else (Path.home() / ".local" / "bin")
    candidates: list[str] = []
    found_on_path = which("edge-tts")
    if found_on_path:
        candidates.append(found_on_path)
    if which is shutil.which or bin_dir is not None:
        local_edge = b_dir / "edge-tts"
        if local_edge.is_file() and os.access(local_edge, os.X_OK) and str(local_edge) not in candidates:
            candidates.append(str(local_edge))
    venv_edge = v_dir / "bin" / "edge-tts"
    if venv_edge.is_file() and os.access(venv_edge, os.X_OK) and str(venv_edge) not in candidates:
        candidates.append(str(venv_edge))

    for edge_bin in candidates:
        try:
            probe = runner(
                [edge_bin, "--version"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
            )
            if int(getattr(probe, "returncode", 1)) == 0:
                return {"ok": True, "needed": False, "installed": True, "repaired": False, "engine": "edge-tts", "path": edge_bin}
        except Exception:
            pass

    uv_bin = _find_uv(which)
    if uv_bin:
        try:
            proc = runner(
                [uv_bin, "tool", "install", "--force", "edge-tts"],
                capture_output=True,
                text=True,
                timeout=120,
            )
            if int(getattr(proc, "returncode", 1)) == 0:
                return {"ok": True, "needed": True, "installed": True, "repaired": True, "engine": "edge-tts", "method": "uv"}
        except Exception as exc:
            uv_err = str(exc)
    else:
        uv_err = ""

    pipx_bin = which("pipx")
    if pipx_bin:
        try:
            proc = runner(
                [pipx_bin, "install", "--force", "edge-tts"],
                capture_output=True,
                text=True,
                timeout=120,
            )
            if int(getattr(proc, "returncode", 1)) == 0:
                return {"ok": True, "needed": True, "installed": True, "repaired": True, "engine": "edge-tts", "method": "pipx"}
        except Exception as exc:
            pipx_err = str(exc)
    else:
        pipx_err = ""

    # Pure-stdlib isolated venv fallback when neither uv nor pipx is available.
    try:
        v_dir.parent.mkdir(parents=True, exist_ok=True)
        mk = runner(
            [sys.executable, "-m", "venv", str(v_dir)],
            capture_output=True,
            text=True,
            timeout=60,
        )
        if int(getattr(mk, "returncode", 1)) == 0:
            v_pip = v_dir / "bin" / "pip"
            inst = runner(
                [str(v_pip), "install", "--upgrade", "edge-tts"],
                capture_output=True,
                text=True,
                timeout=120,
            )
            if int(getattr(inst, "returncode", 1)) == 0:
                shim_path = b_dir / "edge-tts"
                try:
                    b_dir.mkdir(parents=True, exist_ok=True)
                    if shim_path.is_symlink() or shim_path.exists():
                        shim_path.unlink()
                    shim_path.symlink_to(venv_edge)
                except OSError:
                    pass
                return {
                    "ok": True,
                    "needed": True,
                    "installed": True,
                    "repaired": True,
                    "engine": "edge-tts",
                    "method": "venv",
                    "path": str(venv_edge),
                }
    except Exception as exc:
        venv_err = str(exc)
    else:
        venv_err = ""

    return {
        "ok": False,
        "needed": True,
        "installed": False,
        "repaired": False,
        "engine": "edge-tts",
        "error": "; ".join(e for e in (uv_err, pipx_err, venv_err) if e) or "Could not install edge-tts (uv, pipx, or venv pip failed).",
    }


def ensure_local_stt(
    *,
    which: Callable[[str], str | None] = shutil.which,
    runner: Callable[..., Any] = subprocess.run,
    venv_dir: Path | None = None,
) -> dict[str, Any]:
    """Ensure fast local STT exists (existing CLI/module or faster-whisper in isolated voice-venv)."""
    v_dir = Path(venv_dir) if venv_dir is not None else (DATA_DIR / "voice-venv")
    v_py = v_dir / "bin" / "python"

    # 1. Check already-installed CLI engines.
    for binary in ("whisper-cli", "whisper-cpp", "whisper", "pocketsphinx"):
        found = which(binary)
        if found:
            return {"ok": True, "needed": False, "installed": True, "engine": binary, "path": found}

    # 2. Check system Python modules (only when caller didn't force a custom venv_dir in tests).
    if venv_dir is None:
        import importlib.util

        for mod in ("faster_whisper", "whisper", "vosk"):
            try:
                if importlib.util.find_spec(mod) is not None:
                    return {"ok": True, "needed": False, "installed": True, "engine": f"python:{mod}"}
            except Exception:
                pass

    # 3. Probe existing isolated voice-venv for faster_whisper.
    if v_py.is_file() and os.access(v_py, os.X_OK):
        try:
            probe = runner(
                [str(v_py), "-c", "import faster_whisper"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
            )
            if int(getattr(probe, "returncode", 1)) == 0:
                return {
                    "ok": True,
                    "needed": False,
                    "installed": True,
                    "engine": "venv:faster_whisper",
                    "path": str(v_py),
                }
        except Exception:
            pass

    # 4. Install faster-whisper into isolated voice-venv (uv preferred, else stdlib venv + pip).
    uv_err = ""
    uv_bin = _find_uv(which)
    if uv_bin:
        try:
            v_dir.parent.mkdir(parents=True, exist_ok=True)
            if not (v_py.is_file() and os.access(v_py, os.X_OK)):
                mk = runner([uv_bin, "venv", str(v_dir)], capture_output=True, text=True, timeout=60)
                if int(getattr(mk, "returncode", 1)) != 0:
                    uv_err = (getattr(mk, "stderr", "") or "").strip() or "uv venv failed"
            if not uv_err:
                inst = runner(
                    [uv_bin, "pip", "install", "--python", str(v_py), "faster-whisper"],
                    capture_output=True,
                    text=True,
                    timeout=300,
                )
                if int(getattr(inst, "returncode", 1)) == 0:
                    return {
                        "ok": True,
                        "needed": True,
                        "installed": True,
                        "engine": "venv:faster_whisper",
                        "method": "uv",
                        "path": str(v_py),
                    }
                uv_err = (getattr(inst, "stderr", "") or "").strip() or "uv pip install faster-whisper failed"
        except Exception as exc:
            uv_err = str(exc)

    venv_err = ""
    try:
        v_dir.parent.mkdir(parents=True, exist_ok=True)
        if not (v_py.is_file() and os.access(v_py, os.X_OK)):
            mk = runner([sys.executable, "-m", "venv", str(v_dir)], capture_output=True, text=True, timeout=60)
            if int(getattr(mk, "returncode", 1)) != 0:
                venv_err = (getattr(mk, "stderr", "") or "").strip() or "python -m venv failed"
        if not venv_err:
            v_pip = v_dir / "bin" / "pip"
            inst = runner(
                [str(v_pip), "install", "--upgrade", "faster-whisper"],
                capture_output=True,
                text=True,
                timeout=300,
            )
            if int(getattr(inst, "returncode", 1)) == 0:
                return {
                    "ok": True,
                    "needed": True,
                    "installed": True,
                    "engine": "venv:faster_whisper",
                    "method": "venv",
                    "path": str(v_py),
                }
            venv_err = (getattr(inst, "stderr", "") or "").strip() or "pip install faster-whisper failed"
    except Exception as exc:
        venv_err = str(exc)

    return {
        "ok": False,
        "needed": True,
        "installed": False,
        "engine": "venv:faster_whisper",
        "error": "; ".join(e for e in (uv_err, venv_err) if e) or "Could not install faster-whisper in isolated voice-venv.",
    }


def run_install(
    *,
    auto_install_deps: bool = True,
    include_ocr: bool = True,
    include_workspace: bool = True,
    include_voice: bool = True,
    no_a11y: bool = False,
    no_pair: bool = False,
    no_skills: bool = False,
    no_uinput: bool = False,
    no_extension: bool = False,
    yes: bool = False,
    non_interactive: bool = False,
    agents: list[str] | None = None,
    progress_callback: Any = None,
    pause_ui: Any = None,
    resume_ui: Any = None,
) -> dict[str, Any]:
    """Check/install missing deps, launcher, logo, skills, a11y, uinput, extension, MCP configs, and pairing."""
    def _emit(step: str, state: str, detail: str = "") -> None:
        if callable(progress_callback):
            try:
                progress_callback(step, state, detail)
            except Exception:
                pass

    def _pause() -> None:
        if callable(pause_ui):
            try:
                pause_ui()
            except Exception:
                pass

    def _resume() -> None:
        if callable(resume_ui):
            try:
                resume_ui()
            except Exception:
                pass

    effective_non_interactive = non_interactive or (yes and not sys.stdin.isatty())
    deps = check_dependencies()
    dep_install: dict[str, Any] | None = None
    if auto_install_deps:
        _emit("deps", "running", "Checking required and optional system packages...")
        pkg_mgr = detect_package_manager()
        missing_preview = (
            missing_package_list(
                deps,
                pkg_mgr,
                include_ocr=include_ocr,
                include_workspace=include_workspace,
                include_voice=include_voice,
            )
            if pkg_mgr
            else []
        )
        will_prompt = bool(not effective_non_interactive and missing_preview)
        if will_prompt:
            _pause()
        try:
            dep_install = install_missing_dependencies(
                deps,
                include_ocr=include_ocr,
                include_workspace=include_workspace,
                include_voice=include_voice,
                non_interactive=effective_non_interactive,
            )
        finally:
            if will_prompt:
                _resume()
        if dep_install.get("needed") and dep_install.get("ok"):
            deps = check_dependencies()
        if not dep_install.get("needed"):
            _emit("deps", "done", "All required packages already installed")
        elif dep_install.get("requiredOk", dep_install.get("ok")):
            _emit("deps", "done" if dep_install.get("ok") else "warn", "Required ready (optional partial)")
        else:
            _emit("deps", "error", str(dep_install.get("error") or "Missing required packages"))
    else:
        _emit("deps", "skip", "Skipped (--no-deps)")

    _emit("launcher", "running", "Installing ~/.local/bin/skydyve launcher...")
    launcher = install_launcher()
    _emit("launcher", "done", str(launcher))

    _emit("logo", "running", "Installing Skydyve icon & desktop entry...")
    logo_res = install_logo_and_desktop(launcher_path=launcher)
    _emit("logo", "done" if logo_res.get("installed") else "warn", logo_res.get("svgPath") or "icon partial")

    _emit("autostart", "running", "Configuring login autostart...")
    autostart_res = install_daemon_autostart(launcher_path=launcher)
    _emit("autostart", "done" if autostart_res.get("installed") else "warn", autostart_res.get("path", ""))

    a11y_res = None
    if not no_a11y:
        _emit("a11y", "running", "Enabling silent accessibility bus (no audio reader)...")
        a11y_res = install_a11y_session(apply_live=True)
        _emit("a11y", "done", "AT-SPI2 enabled silently")
    else:
        _emit("a11y", "skip", "Skipped (--no-a11y)")

    uinput_res = None
    if not no_uinput:
        _emit("uinput", "running", "Setting up /dev/uinput uaccess rule...")
        if not effective_non_interactive:
            _pause()
        try:
            uinput_res = setup_uinput_rule(non_interactive=effective_non_interactive)
        finally:
            if not effective_non_interactive:
                _resume()
        _emit(
            "uinput",
            "done" if uinput_res.get("uinputAccessible") else "warn",
            "Accessible" if uinput_res.get("uinputAccessible") else "Needs udev/sudo (fallback ready)",
        )
    else:
        _emit("uinput", "skip", "Skipped (--no-uinput)")

    ext_res = None
    if not no_extension:
        _emit("extension", "running", "Installing GNOME Shell bridge & sculpted HUD...")
        ext_res = install_gnome_extension()
        if ext_res.get("needsRelogin"):
            _emit("extension", "warn", "Installed — one logout/login loads extension")
        elif ext_res.get("installed"):
            _emit("extension", "done", "Bridge & HUD active")
        else:
            _emit("extension", "warn", str(ext_res.get("error") or "Extension unavailable"))
    else:
        _emit("extension", "skip", "Skipped (--no-extension)")

    _emit("mcp", "running", "Registering MCP server & global skills...")
    configured = configure_agents(str(launcher), agents=agents)
    installed_skills = [] if no_skills else install_skills()
    _emit("mcp", "done", f"{len(configured)} agent(s), {len(installed_skills)} skill dir(s)")

    tts_res = None
    local_tts_res = None
    stt_res = None
    if auto_install_deps and include_voice:
        _emit("voice", "running", "Checking voice module (local Piper TTS + local STT + Live ACP)...")
        local_tts_res = ensure_local_tts()
        tts_res = ensure_neural_tts()
        stt_res = ensure_local_stt()
        if local_tts_res.get("ok") and stt_res.get("ok"):
            tts_lbl = "Piper ready" if not local_tts_res.get("needed") else f"Piper via {local_tts_res.get('method') or 'local'}"
            stt_lbl = "local STT ready" if not stt_res.get("needed") else f"local STT via {stt_res.get('method')}"
            _emit("voice", "done", f"{tts_lbl} · {stt_lbl}")
        elif local_tts_res.get("ok"):
            _emit("voice", "warn", "Piper TTS ready; local STT unavailable (audio-native ACP agents still hear audio)")
        elif stt_res.get("ok"):
            _emit("voice", "warn", "Local STT ready; local TTS fallback active (eSpeak/edge-tts)")
        else:
            _emit("voice", "warn", "Fallback ready (offline/API voice available)")
    else:
        _emit("voice", "skip", "Skipped (--no-voice-deps)" if not include_voice else "Skipped (--no-voice-install)")

    pair_res = None
    required_deps_ok = not deps.get("missingRequired")
    if not no_pair and deps["sessionType"] == "wayland" and required_deps_ok:
        if effective_non_interactive and not load_restore_token():
            pair_res = {
                "connected": False,
                "needsPairing": True,
                "skippedNonInteractive": True,
                "nextStep": (
                    "Run `skydyve pair` once in a desktop session to approve the "
                    "GNOME Remote Desktop / Screen Sharing prompt."
                ),
            }
            _emit("pairing", "skip", "Skipped in non-interactive mode (run `skydyve pair`)")
        else:
            _emit("pairing", "running", "Checking Wayland RemoteDesktop portal pairing...")
            _pause()
            try:
                pair_res = send_request("pair", {}, timeout=180.0, auto_start=True)
            finally:
                _resume()
            _emit(
                "pairing",
                "done" if (isinstance(pair_res, dict) and (pair_res.get("connected") or pair_res.get("paired"))) else "warn",
                "Paired (on-demand standby)" if (isinstance(pair_res, dict) and (pair_res.get("paired") or pair_res.get("standby"))) else "Pending",
            )
    else:
        reason = "Skipped (--no-pair)" if no_pair else ("Not Wayland" if deps["sessionType"] != "wayland" else "Required deps missing")
        _emit("pairing", "skip", reason)

    # Refresh dependency/state report so envDInstalled, skills, uinput, and restoreToken are accurate.
    deps = check_dependencies()

    return {
        "launcher": str(launcher),
        "logo": logo_res,
        "autostart": autostart_res,
        "nonInteractive": effective_non_interactive,
        "dependencyInstall": dep_install,
        "dependencies": deps,
        "accessibility": a11y_res,
        "uinput": uinput_res,
        "extension": ext_res,
        "localTts": local_tts_res,
        "neuralTts": tts_res,
        "localStt": stt_res,
        "configuredAgents": configured,
        "installedSkills": installed_skills,
        "pairing": pair_res,
    }


def run_uninstall(
    *,
    progress_callback: Any = None,
) -> dict[str, Any]:
    """Remove Skydyve MCP entries, global skills, launcher, logo, session a11y drop-in, daemon, and runtime files."""
    def _emit(step: str, state: str, detail: str = "") -> None:
        if callable(progress_callback):
            try:
                progress_callback(step, state, detail)
            except Exception:
                pass

    _emit("agents", "running", "Removing Skydyve MCP entries from AI clients...")
    removed_agents = unconfigure_agents()
    _emit("agents", "done", f"{len(removed_agents)} agent config(s) cleaned")

    _emit("skills", "running", "Removing global SKILL.md files...")
    removed_skills = uninstall_skills()
    _emit("skills", "done", f"{len(removed_skills)} skill dir(s) removed")

    _emit("a11y", "running", "Reverting silent accessibility session settings...")
    a11y_res = uninstall_a11y_session(apply_live=True)
    _emit("a11y", "done", "Accessibility settings reverted")

    _emit("extension", "running", "Removing GNOME Shell bridge & sculpted HUD...")
    ext_res = uninstall_gnome_extension()
    _emit("extension", "done" if ext_res.get("removed") else "skip", "Removed" if ext_res.get("removed") else "Not installed")

    _emit("autostart", "running", "Removing login autostart entry...")
    autostart_res = uninstall_daemon_autostart()
    _emit("autostart", "done" if autostart_res.get("removed") else "skip", "Removed" if autostart_res.get("removed") else "Not present")

    _emit("logo", "running", "Removing Skydyve logo icons & desktop entry...")
    logo_res = uninstall_logo_and_desktop()
    _emit("logo", "done" if logo_res.get("removed") else "skip", f"{len(logo_res.get('removed') or [])} file(s) removed")

    _emit("cleanup", "running", "Stopping daemon and clearing runtime/data/launcher...")
    stop_daemon()
    clear_restore_token()

    launcher = Path.home() / ".local" / "bin" / "skydyve"
    launcher_removed = False
    if launcher.exists():
        launcher.unlink()
        launcher_removed = True

    for d in (RUNTIME_DIR, DATA_DIR, CONFIG_DIR):
        if d.exists():
            shutil.rmtree(d, ignore_errors=True)

    uinput_note = None
    if UDEV_UINPUT_RULE_PATH.exists():
        if os.geteuid() == 0:
            try:
                UDEV_UINPUT_RULE_PATH.unlink()
                subprocess.run(["udevadm", "control", "--reload-rules"], capture_output=True, timeout=15)
            except (OSError, subprocess.SubprocessError):
                pass
        else:
            uinput_note = f"To remove the uinput udev rule, run: sudo rm -f {UDEV_UINPUT_RULE_PATH} && sudo udevadm control --reload-rules"
    _emit("cleanup", "done", "Daemon stopped and local state removed")

    out: dict[str, Any] = {
        "removedAgents": removed_agents,
        "removedSkills": removed_skills,
        "launcherRemoved": launcher_removed,
        "accessibility": a11y_res,
        "extension": ext_res,
        "autostart": autostart_res,
        "logo": logo_res,
    }
    if uinput_note:
        out["uinputNote"] = uinput_note
    return out


def run_doctor() -> dict[str, Any]:
    """Return full diagnostic report of dependencies, accessibility, and pairing."""
    return check_dependencies()
