"""XDG paths, session detection, settings, and secure restore-token storage."""

from __future__ import annotations

import ctypes
import json
import logging
import os
import tempfile
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

PROCESS_NAME: str = "Skydyve"


def set_process_name(name: str = PROCESS_NAME, *, with_glib: bool = False) -> bool:
    """Set Linux process name (/proc/comm) via prctl and optionally GLib names."""
    ok = False
    try:
        libc = ctypes.CDLL("libc.so.6")
        encoded = name.encode("utf-8")[:15] + b"\x00"
        ok = libc.prctl(15, encoded, 0, 0, 0) == 0  # PR_SET_NAME = 15
    except Exception:
        pass
    if with_glib:
        try:
            import gi

            gi.require_version("GLib", "2.0")
            from gi.repository import GLib

            # Lowercase prgname matches skydyve.desktop & skydyve.svg for shell/icon association.
            GLib.set_prgname(name.lower())
            GLib.set_application_name(name)
        except Exception:
            pass
    return ok


def configure_logging(log_path: Path | None = None, *, level: int = logging.INFO) -> logging.Logger:
    """Configure the rotating file logger identifying Skydyve daemon activity."""
    target = Path(log_path) if log_path is not None else LOG_PATH
    logger = logging.getLogger("skydyve")
    logger.setLevel(level)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        resolved = str(target.resolve())
        for existing in logger.handlers:
            if isinstance(existing, RotatingFileHandler) and getattr(existing, "baseFilename", None) == resolved:
                return logger
        handler = RotatingFileHandler(target, maxBytes=1_048_576, backupCount=2, encoding="utf-8")
        handler.setFormatter(
            logging.Formatter("%(asctime)s [Skydyve pid=%(process)d] %(levelname)s %(name)s: %(message)s")
        )
        logger.addHandler(handler)
        logger.propagate = False
    except OSError:
        pass
    return logger


def _xdg_dir(env_var: str, fallback: Path) -> Path:
    val = os.environ.get(env_var)
    if val:
        return Path(val) / "skydyve"
    return fallback / "skydyve"


CONFIG_DIR: Path = _xdg_dir("XDG_CONFIG_HOME", Path.home() / ".config")
DATA_DIR: Path = _xdg_dir("XDG_DATA_HOME", Path.home() / ".local" / "share")


def _runtime_dir() -> Path:
    xdg = os.environ.get("XDG_RUNTIME_DIR")
    if xdg:
        return Path(xdg) / "skydyve"
    return Path(tempfile.gettempdir()) / f"skydyve-{os.getuid()}"


RUNTIME_DIR: Path = _runtime_dir()

SETTINGS_PATH: Path = CONFIG_DIR / "settings.json"
VOICE_SECRETS_PATH: Path = CONFIG_DIR / "voice-secrets.json"
RESTORE_TOKEN_PATH: Path = DATA_DIR / "restore-token"
LOG_PATH: Path = DATA_DIR / "daemon.log"
HISTORY_PATH: Path = DATA_DIR / "history.jsonl"
SESSION_PATH: Path = DATA_DIR / "session.json"
WINDOW_REGISTRY_PATH: Path = DATA_DIR / "window-registry.json"
VOICE_CONVERSATION_PATH: Path = DATA_DIR / "voice-conversation-id"
BROWSER_PROFILE_DIR: Path = DATA_DIR / "browser-profile"

SOCKET_PATH: Path = RUNTIME_DIR / "skydyve.sock"
PID_PATH: Path = RUNTIME_DIR / "daemon.pid"
SCREENSHOTS_DIR: Path = RUNTIME_DIR / "screenshots"
VOICE_DIR: Path = RUNTIME_DIR / "voice"

ENV_D_PATH: Path = Path.home() / ".config" / "environment.d" / "90-skydyve-a11y.conf"

DEFAULT_A11Y_ENV: dict[str, str] = {
    "QT_ACCESSIBILITY": "1",
    "ACCESSIBILITY_ENABLED": "1",
    "GTK_MODULES": "gail:atk-bridge",
}

DEFAULT_SETTINGS: dict[str, Any] = {
    "autoEnableA11y": True,
    "autoRestartRemoteAccess": True,
    "remoteAccessOnDemand": True,
    "remoteAccessIdleTimeoutSeconds": 0.0,
    "autoRestartWorkspace": True,
    "defaultOcrMode": "auto",
    "snapshotDepth": 10,
    "snapshotMaxItems": 100,
    "ocrMinConfidence": 45,
    "userPriority": True,
    "userIdleThresholdMs": 2000,
    "yieldWaitSeconds": 0.8,
    "settingsVersion": 2,
    "voiceReminderEnabled": True,
    "voiceAutoStart": True,
    "voiceOverlayEnabled": True,
    "voiceGreetingEnabled": True,
    "voiceMode": "agent",
    "voiceIncludeAudio": "auto",
    "voiceWakeWord": "skydyve",
    "voiceEnergyThreshold": 450,
    "voiceSilenceSeconds": 1.2,
    "voiceMaxDurationSeconds": 15.0,
    "voiceAutoDispatch": False,
    "voiceSttCommand": None,
    "voiceTalkBack": True,
    "voiceTtsCommand": None,
    "voiceTtsVoice": "en-US-GuyNeural",
    "voiceTtsRate": "+0%",
    "voiceAiProvider": "auto",
    "voiceAiVoice": "",
    "voiceAllowOfflineFallback": True,
    "voiceAgentBridge": "auto",
    "voiceAgentCommand": None,
    "voiceAgentLive": True,
    "voiceAcpPermissionPolicy": "deny",
    "voiceSttModel": "base.en",
    "voicePiperModel": None,
    "voiceFollowUpSeconds": 12.0,
    "typeCharDelayMs": 20,
    "hudOpacity": 0.50,
    "hudX": None,
    "hudY": None,
    "zOrderPolicy": "background",
    "backgroundPlacement": "below",
    "focusLeaseIdleMs": 1500,
    "focusLeaseMaxMs": 3000,
    "resumeForegroundAfterIdle": True,
    "resumeForegroundIdleMs": 10000,
    "resumeForegroundMaxWaitMs": 15000,
    "keepBelowWatch": True,
    "zOrderSettleMs": 200,
    "contextMaxEvents": 1000,
    "contextReconcileMs": 1000,
    "contextProcsIntervalMs": 500,
}


def ensure_dirs() -> None:
    """Create Skydyve XDG directories with restrictive permissions on runtime/data."""
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)
    VOICE_DIR.mkdir(parents=True, exist_ok=True)
    for d in (DATA_DIR, RUNTIME_DIR, SCREENSHOTS_DIR, VOICE_DIR):
        try:
            os.chmod(d, 0o700)
        except OSError:
            pass


def detect_session_type() -> str:
    """Detect whether the current desktop session is wayland, x11, or unknown."""
    override = os.environ.get("SKYDYVE_BACKEND", "").strip().lower()
    if override in ("wayland", "x11"):
        return override
    session = os.environ.get("XDG_SESSION_TYPE", "").strip().lower()
    if session == "wayland":
        return "wayland"
    if session == "x11":
        return "x11"
    if os.environ.get("WAYLAND_DISPLAY"):
        return "wayland"
    if os.environ.get("DISPLAY"):
        return "x11"
    return "unknown"


def _atomic_write_text(path: Path, text: str, mode: int = 0o600) -> None:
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


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"Non-finite JSON constant not allowed: {value}")


def load_settings(path: Path | None = None) -> dict[str, Any]:
    """Load persisted settings merged with defaults."""
    target = path or SETTINGS_PATH
    data = dict(DEFAULT_SETTINGS)
    try:
        if target.exists():
            loaded = json.loads(target.read_text(encoding="utf-8"), parse_constant=_reject_json_constant)
            if isinstance(loaded, dict):
                if "settingsVersion" not in loaded:
                    # Pre-v2 settings treated a null wake word as "always listening";
                    # migrate that old default to the wake-word default without
                    # touching explicit opt-outs such as voiceAutoStart=false.
                    if loaded.get("voiceWakeWord") is None:
                        loaded["voiceWakeWord"] = "skydyve"
                    loaded["settingsVersion"] = 2
                data.update(loaded)
    except (OSError, json.JSONDecodeError, ValueError):
        pass
    return data


def save_settings(settings: dict[str, Any], path: Path | None = None) -> None:
    """Atomically write settings JSON."""
    target = path or SETTINGS_PATH
    payload = dict(settings)
    payload["settingsVersion"] = 2
    _atomic_write_text(target, json.dumps(payload, indent=2, allow_nan=False) + "\n", mode=0o600)


def load_restore_token(path: Path | None = None) -> str | None:
    """Read the saved Wayland portal restore_token, if any."""
    target = path or RESTORE_TOKEN_PATH
    try:
        if target.exists():
            token = target.read_text(encoding="utf-8").strip()
            return token or None
    except OSError:
        pass
    return None


def save_restore_token(token: str, path: Path | None = None) -> None:
    """Atomically persist the single-use portal restore_token with 0600 permissions."""
    target = path or RESTORE_TOKEN_PATH
    _atomic_write_text(target, token.strip() + "\n", mode=0o600)


def clear_restore_token(path: Path | None = None) -> None:
    """Remove saved portal restore_token if present."""
    target = path or RESTORE_TOKEN_PATH
    try:
        target.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        pass
