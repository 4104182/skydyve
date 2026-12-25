"""Installer, dependency doctor, session-wide accessibility setup, and MCP agent wiring."""

from __future__ import annotations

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

from skylin.a11y import ocr as ocr_mod
from skylin.a11y.tree import enable_dbus_a11y_status, get_dbus_a11y_status
from skylin.config import (
    CONFIG_DIR,
    DATA_DIR,
    DEFAULT_A11Y_ENV,
    ENV_D_PATH,
    RUNTIME_DIR,
    clear_restore_token,
    detect_session_type,
    load_restore_token,
)
from skylin.protocol import send_request, stop_daemon


ENV_D_CONTENT = "\n".join(
    [
        "# Managed by SkyLin — enables toolkit accessibility trees session-wide.",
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
    if not has_gi:
        missing_required.append("PyGObject (GLib/Gio)")
        apt_hints.append("python3-gi")
    if not has_atspi:
        missing_required.append("AT-SPI2 introspection")
        apt_hints.append("gir1.2-atspi-2.0")
    if not has_gdk:
        missing_required.append("GDK3 introspection")
        apt_hints.append("gir1.2-gtk-3.0")
    if not has_pil:
        missing_required.append("Pillow (PIL)")
        apt_hints.append("python3-pil")
    if session == "wayland":
        if not has_gst or not has_pw:
            missing_required.append("GStreamer PipeWire plugin")
            apt_hints.extend(["gir1.2-gstreamer-1.0", "gstreamer1.0-pipewire"])
        if not has_wl_clip:
            missing_required.append("wl-clipboard")
            apt_hints.append("wl-clipboard")
    elif session == "x11":
        if not has_xdo:
            missing_required.append("xdotool")
            apt_hints.append("xdotool")
        if not has_xclip:
            missing_required.append("xclip")
            apt_hints.append("xclip")

    return {
        "sessionType": session,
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
        },
        "accessibility": {
            "gsettingsToolkitAccessibility": gsettings_a11y,
            "envDInstalled": ENV_D_PATH.is_file(),
            "dbusStatus": get_dbus_a11y_status(),
        },
        "pairing": {
            "hasRestoreToken": bool(load_restore_token()),
        },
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

    result["dbusStatus"] = enable_dbus_a11y_status(enable=True, screen_reader=True)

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
    """Revert session-wide accessibility configuration created by SkyLin."""
    target = env_d_path or ENV_D_PATH
    removed = False
    if target.exists():
        target.unlink()
        removed = True
    result: dict[str, Any] = {"envDPath": str(target), "envDRemoved": removed}

    if not apply_live:
        return result

    if shutil.which("systemctl"):
        subprocess.run(
            ["systemctl", "--user", "unset-environment", "ACCESSIBILITY_ENABLED"],
            capture_output=True,
            timeout=5,
        )
    enable_dbus_a11y_status(enable=False, screen_reader=False)
    return result


def install_launcher(bin_dir: Path | None = None, repo_root: Path | None = None) -> Path:
    """Install an executable `skylin` launcher in ~/.local/bin/skylin."""
    target_dir = bin_dir or (Path.home() / ".local" / "bin")
    target_dir.mkdir(parents=True, exist_ok=True)
    launcher = target_dir / "skylin"
    root = repo_root or Path(__file__).resolve().parent.parent
    script = (
        "#!/usr/bin/env python3\n"
        "import sys\n"
        f"sys.path.insert(0, {str(root)!r})\n"
        "from skylin.__main__ import main\n"
        "raise SystemExit(main())\n"
    )
    _atomic_write(launcher, script, mode=0o755)
    os.chmod(launcher, launcher.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return launcher


def _patch_json_mcp(path: Path, container_key: str, entry: dict[str, Any]) -> bool:
    if not path.parent.exists():
        return False
    data: dict[str, Any] = {}
    if path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        except json.JSONDecodeError:
            return False
    servers = data.setdefault(container_key, {})
    if not isinstance(servers, dict):
        return False
    servers["skylin"] = entry
    _atomic_write(path, json.dumps(data, indent=2) + "\n", mode=0o600)
    return True


def _unpatch_json_mcp(path: Path, container_key: str) -> bool:
    if not path.exists():
        return False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return False
    servers = data.get(container_key) if isinstance(data, dict) else None
    if isinstance(servers, dict) and "skylin" in servers:
        del servers["skylin"]
        _atomic_write(path, json.dumps(data, indent=2) + "\n", mode=0o600)
        return True
    return False


_CODEX_SECTION_RE = re.compile(
    r"(?ms)^\[mcp_servers\.skylin\]\n.*?(?=^\[|\Z)"
)


def _patch_codex_toml(path: Path, command: str) -> bool:
    if not path.parent.exists():
        return False
    existing = path.read_text(encoding="utf-8") if path.exists() else ""
    block = f'[mcp_servers.skylin]\ncommand = "{command}"\nargs = ["mcp"]\n'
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


def configure_agents(
    command: str,
    agents: list[str] | None = None,
    home_dir: Path | None = None,
) -> list[str]:
    """Register `skylin mcp` in detected (or explicitly selected) AI agent configs."""
    home = home_dir or Path.home()
    selected = {a.lower() for a in agents} if agents else None
    configured: list[str] = []

    def want(name: str) -> bool:
        return selected is None or "*" in selected or name in selected

    std_entry = {"command": command, "args": ["mcp"]}
    opencode_entry = {"type": "local", "command": [command, "mcp"], "enabled": True}

    if want("gemini") and _patch_json_mcp(home / ".gemini" / "settings.json", "mcpServers", std_entry):
        configured.append("gemini")
    if want("claude") and (home / ".claude.json").exists():
        if _patch_json_mcp(home / ".claude.json", "mcpServers", std_entry):
            configured.append("claude")
    if want("cursor") and _patch_json_mcp(home / ".cursor" / "mcp.json", "mcpServers", std_entry):
        configured.append("cursor")
    if want("opencode") and _patch_json_mcp(
        home / ".config" / "opencode" / "opencode.json", "mcp", opencode_entry
    ):
        configured.append("opencode")
    if want("codex") and (home / ".codex").exists():
        if _patch_codex_toml(home / ".codex" / "config.toml", command):
            configured.append("codex")

    return configured


def unconfigure_agents(home_dir: Path | None = None) -> list[str]:
    """Remove `skylin` MCP entries from known agent config files."""
    home = home_dir or Path.home()
    removed: list[str] = []
    if _unpatch_json_mcp(home / ".gemini" / "settings.json", "mcpServers"):
        removed.append("gemini")
    if _unpatch_json_mcp(home / ".claude.json", "mcpServers"):
        removed.append("claude")
    if _unpatch_json_mcp(home / ".cursor" / "mcp.json", "mcpServers"):
        removed.append("cursor")
    if _unpatch_json_mcp(home / ".config" / "opencode" / "opencode.json", "mcp"):
        removed.append("opencode")
    if _unpatch_codex_toml(home / ".codex" / "config.toml"):
        removed.append("codex")
    return removed


def run_install(
    *,
    no_a11y: bool = False,
    no_pair: bool = False,
    agents: list[str] | None = None,
) -> dict[str, Any]:
    """Install launcher, configure session a11y, register agents, and optionally pair Wayland."""
    deps = check_dependencies()
    launcher = install_launcher()
    a11y_res = None
    if not no_a11y:
        a11y_res = install_a11y_session(apply_live=True)
    configured = configure_agents(str(launcher), agents=agents)

    pair_res = None
    if not no_pair and deps["sessionType"] == "wayland":
        pair_res = send_request("pair", {}, timeout=180.0, auto_start=True)

    return {
        "launcher": str(launcher),
        "dependencies": deps,
        "accessibility": a11y_res,
        "configuredAgents": configured,
        "pairing": pair_res,
    }


def run_uninstall() -> dict[str, Any]:
    """Remove SkyLin MCP entries, launcher, session a11y drop-in, daemon, and runtime files."""
    removed_agents = unconfigure_agents()
    a11y_res = uninstall_a11y_session(apply_live=True)
    stop_daemon()
    clear_restore_token()

    launcher = Path.home() / ".local" / "bin" / "skylin"
    launcher_removed = False
    if launcher.exists():
        launcher.unlink()
        launcher_removed = True

    for d in (RUNTIME_DIR, DATA_DIR, CONFIG_DIR):
        if d.exists():
            shutil.rmtree(d, ignore_errors=True)

    return {
        "removedAgents": removed_agents,
        "launcherRemoved": launcher_removed,
        "accessibility": a11y_res,
    }


def run_doctor() -> dict[str, Any]:
    """Return full diagnostic report of dependencies, accessibility, and pairing."""
    return check_dependencies()
