"""Read-only OS state inspection used by the `system` tool (no shell, bounded output)."""

from __future__ import annotations

import os
import re
import subprocess
import time
from typing import Any, Callable

MAX_OUTPUT_BYTES = 50 * 1024
_UNIT_RE = re.compile(r"^[A-Za-z0-9_.@:-]{1,96}$")
_FILTER_RE = re.compile(r"^[A-Za-z0-9_ .:/@+-]{1,64}$")
_PRIORITY_ALLOWED = {"emerg", "alert", "crit", "err", "warning", "notice", "info", "debug", "0", "1", "2", "3", "4", "5", "6", "7"}
_SAFE_ACTIONS = ("processes", "sessions", "power", "network", "notifications", "logs", "mounts", "all")

_CLK_TCK = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100
_PAGE_SIZE = os.sysconf("SC_PAGE_SIZE") if hasattr(os, "sysconf") else 4096


def _default_runner(cmd: list[str], timeout: float = 3.0) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None


def _clip(text: str, limit: int = 200) -> str:
    text = str(text or "").replace("\x00", "")
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _bound(data: Any) -> dict[str, Any]:
    import json

    encoded = json.dumps(data, separators=(",", ":"), default=str, allow_nan=False)
    if len(encoded.encode("utf-8")) <= MAX_OUTPUT_BYTES:
        return data
    # Trim lists until under cap, keep structure.
    trimmed = dict(data) if isinstance(data, dict) else {"value": data}
    for key in ("processes", "logs", "mounts", "sessions", "notifications", "items"):
        val = trimmed.get(key)
        while isinstance(val, list) and val and len(encoded.encode("utf-8")) > MAX_OUTPUT_BYTES:
            val = val[: max(0, len(val) // 2)]
            trimmed[key] = val
            encoded = json.dumps(trimmed, separators=(",", ":"), default=str, allow_nan=False)
    if len(encoded.encode("utf-8")) > MAX_OUTPUT_BYTES:
        trimmed = {"truncated": True, "message": "Output exceeded 50KB limit."}
    return trimmed


class SystemInspector:
    """Validated, read-only access to process/session/power/network/log/mount state."""

    def __init__(
        self,
        *,
        runner: Callable[..., subprocess.CompletedProcess[str] | None] | None = None,
        proc_root: str = "/proc",
        mounts_path: str = "/proc/mounts",
    ) -> None:
        self._runner_override = runner
        self.proc_root = proc_root
        self.mounts_path = mounts_path

    def _run(self, cmd: list[str], timeout: float = 3.0) -> subprocess.CompletedProcess[str] | None:
        runner = self._runner_override or _default_runner
        try:
            if self._runner_override is not None:
                return runner(cmd, timeout=timeout)
            return _default_runner(cmd, timeout=timeout)
        except (OSError, subprocess.SubprocessError, TypeError):
            return None

    def status(self) -> dict[str, Any]:
        return {
            "readOnly": True,
            "maxOutputBytes": MAX_OUTPUT_BYTES,
            "actions": list(_SAFE_ACTIONS),
            "tools": {t: bool(_which(t)) for t in ("journalctl", "loginctl", "nmcli", "upower")},
        }

    # ------------------------------------------------------------------ processes
    def _read_proc(self, pid: int, prev_ticks: dict[int, tuple[float, int]] | None = None, now: float | None = None) -> dict[str, Any] | None:
        try:
            with open(f"{self.proc_root}/{pid}/stat", "r", encoding="utf-8") as fh:
                raw = fh.read()
        except OSError:
            return None
        try:
            lp = raw.find("(")
            rp = raw.rfind(")")
            comm = raw[lp + 1 : rp]
            rest = raw[rp + 2 :].split()
            state = rest[0]
            ppid = int(rest[1])
            utime = int(rest[11])
            stime = int(rest[12])
            rss_pages = int(rest[21])
            ticks = utime + stime
        except (IndexError, ValueError):
            return None
        try:
            with open(f"{self.proc_root}/{pid}/cmdline", "rb") as fh:
                cmdline = fh.read().replace(b"\x00", b" ").decode("utf-8", "replace").strip()
        except OSError:
            cmdline = ""
        cpu = 0.0
        if prev_ticks and prev_ticks.get(pid) and now is not None:
            t0, ticks0 = prev_ticks[pid]
            if now > t0:
                cpu = max(0.0, (ticks - ticks0) / max(1, _CLK_TCK) / (now - t0) * 100.0)
        return {
            "pid": pid,
            "comm": _clip(comm, 60),
            "state": state,
            "cpu": round(cpu, 1),
            "rss": rss_pages * _PAGE_SIZE,
            "ppid": ppid,
            "cmdline": _clip(cmdline, 160),
            "_ticks": ticks,
        }

    def processes(self, *, pid: int | None = None, filter: str | None = None, limit: int = 50) -> dict[str, Any]:
        if pid is not None:
            try:
                pid = int(pid)
            except (TypeError, ValueError):
                raise ValueError("pid must be an integer.")
            if pid <= 0:
                raise ValueError("pid must be positive.")
        if filter is not None:
            filter = str(filter)
            if not _FILTER_RE.match(filter):
                raise ValueError("filter must be a short literal token (letters, digits, _ . : / @ + -).")
        limit = max(1, min(200, int(50 if limit is None else limit)))
        # Take two samples 80ms apart for CPU delta.
        pids: list[int] = []
        if pid is not None:
            pids = [pid]
        else:
            try:
                pids = [int(n) for n in os.listdir(self.proc_root) if n.isdigit()]
            except OSError:
                pids = []
        now0 = time.monotonic()
        first: dict[int, tuple[float, int]] = {}
        rows: list[dict[str, Any]] = []
        for p in pids:
            row = self._read_proc(p, now=now0)
            if row is None:
                continue
            first[p] = (now0, row.pop("_ticks"))
            rows.append(row)
        time.sleep(0.08)
        now1 = time.monotonic()
        if pid is None and len(rows) > 200:
            # First-pass selection: apply filter/state and pick by memory as a stable subset.
            rows = [r for r in rows if r["state"] != "Z"]
            if filter is not None:
                nl = filter.lower()
                rows = [r for r in rows if nl in r["comm"].lower() or nl in r["cmdline"].lower()]
            rows.sort(key=lambda r: r["rss"], reverse=True)
            rows = rows[: min(limit * 2, 120)]
        for row in rows:
            row2 = self._read_proc(row["pid"], prev_ticks=first, now=now1)
            if row2 is not None:
                row2.pop("_ticks", None)
                row.update(row2)
        if pid is None:
            rows = [r for r in rows if r["state"] != "Z"]
            if filter is not None:
                nl = filter.lower()
                rows = [r for r in rows if nl in r["comm"].lower() or nl in r["cmdline"].lower()]
            rows.sort(key=lambda r: (r.get("cpu", 0.0), r.get("rss", 0)), reverse=True)
            rows = rows[:limit]
        return {"ok": True, "action": "processes", "count": len(rows), "processes": rows}

    # ------------------------------------------------------------------ sessions
    def sessions(self) -> dict[str, Any]:
        res = self._run(["loginctl", "list-sessions", "--no-legend"])
        sessions: list[dict[str, Any]] = []
        if res is not None and res.returncode == 0:
            for line in (res.stdout or "").splitlines():
                parts = line.split()
                if not parts:
                    continue
                sess: dict[str, Any] = {"id": parts[0]}
                if len(parts) > 1:
                    sess["uid"] = parts[1]
                if len(parts) > 2:
                    sess["user"] = parts[2]
                if len(parts) > 3:
                    sess["seat"] = parts[3]
                sessions.append(sess)
        # Enrich with login1 properties for current session.
        try:
            import gi

            gi.require_version("Gio", "2.0")
            from gi.repository import Gio, GLib

            bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
            for sess in sessions[:20]:
                res2 = bus.call_sync(
                    "org.freedesktop.login1",
                    f"/org/freedesktop/login1/session/{sess['id']}",
                    "org.freedesktop.DBus.Properties",
                    "GetAll",
                    GLib.Variant("(s)", ("org.freedesktop.login1.Session",)),
                    None,
                    Gio.DBusCallFlags.NONE,
                    800,
                    None,
                )
                props = res2.unpack()[0]
                sess["state"] = props.get("State")
                sess["active"] = bool(props.get("Active"))
                sess["idleHint"] = bool(props.get("IdleHint"))
                sess["lockedHint"] = bool(props.get("LockedHint"))
        except Exception:
            pass
        return {"ok": True, "action": "sessions", "sessions": sessions}

    # ------------------------------------------------------------------ power
    def power(self) -> dict[str, Any]:
        out: dict[str, Any] = {"ok": True, "action": "power"}
        # UPower via D-Bus if available.
        try:
            import gi

            gi.require_version("Gio", "2.0")
            from gi.repository import Gio, GLib

            bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
            res = bus.call_sync(
                "org.freedesktop.UPower",
                "/org/freedesktop/UPower/devices/DisplayDevice",
                "org.freedesktop.DBus.Properties",
                "GetAll",
                GLib.Variant("(s)", ("org.freedesktop.UPower.Device",)),
                None,
                Gio.DBusCallFlags.NONE,
                1200,
                None,
            )
            props = res.unpack()[0]
            out["onBattery"] = bool(props.get("OnBattery"))
            out["percentage"] = props.get("Percentage")
            out["state"] = props.get("State")
            out["timeToEmpty"] = props.get("TimeToEmpty")
            return out
        except Exception:
            pass
        res = self._run(["upower", "-i"])
        if res is not None and res.returncode == 0:
            txt = res.stdout or ""
            out["details"] = [_clip(line, 160) for line in txt.splitlines()[:12]]
        return out

    # ------------------------------------------------------------------ network
    def network(self) -> dict[str, Any]:
        out: dict[str, Any] = {"ok": True, "action": "network"}
        res = self._run(["nmcli", "-t", "-f", "STATE,CONNECTIVITY", "general"])
        if res is not None and res.returncode == 0:
            out["general"] = [_clip(line, 120) for line in (res.stdout or "").splitlines()[:5]]
        res2 = self._run(["nmcli", "-t", "-f", "NAME,TYPE,DEVICE,STATE", "connection", "show", "--active"])
        if res2 is not None and res2.returncode == 0:
            out["activeConnections"] = [_clip(line, 160) for line in (res2.stdout or "").splitlines()[:20]]
        if "general" not in out:
            try:
                with open(f"{self.proc_root}/net/route", "r", encoding="utf-8") as fh:
                    for line in fh:
                        if line.startswith("Iface"):
                            out["interfaces"] = [_clip(line, 80)]
                            break
            except OSError:
                pass
        return out

    # ------------------------------------------------------------------ notifications
    def notifications(self) -> dict[str, Any]:
        # Best-effort: read recent notification summaries from the session journal if available.
        out: dict[str, Any] = {"ok": True, "action": "notifications", "notifications": []}
        res = self._run(["journalctl", "--user", "-n", "20", "--no-pager", "-o", "cat", "_TRANSPORT=dbus"], timeout=2.5)
        if res is not None and res.returncode == 0:
            lines = [_clip(l, 160) for l in (res.stdout or "").splitlines() if "Notify" in l or "notification" in l.lower()]
            out["notifications"] = lines[:10]
        return out

    # ------------------------------------------------------------------ logs
    def logs(self, *, unit: str | None = None, lines: int = 40, priority: str | None = None) -> dict[str, Any]:
        lines = max(1, min(200, int(lines or 40)))
        cmd = ["journalctl", "--user", "-n", str(lines), "--no-pager", "-o", "short-iso"]
        if unit:
            unit = str(unit).strip()
            if not _UNIT_RE.match(unit):
                raise ValueError("Invalid unit name.")
            cmd += ["-u", unit]
        if priority is not None:
            pr = str(priority).strip().lower()
            if pr not in _PRIORITY_ALLOWED:
                raise ValueError("Invalid priority.")
            cmd += ["-p", pr]
        res = self._run(cmd, timeout=3.0)
        if res is None:
            return {"ok": False, "action": "logs", "error": "journalctl unavailable"}
        if res.returncode != 0:
            return {"ok": False, "action": "logs", "error": _clip(res.stderr or "journalctl failed", 200)}
        entries = [_clip(line, 220) for line in (res.stdout or "").splitlines()[-lines:]]
        return {"ok": True, "action": "logs", "entries": entries}

    # ------------------------------------------------------------------ mounts
    def mounts(self) -> dict[str, Any]:
        rows: list[dict[str, Any]] = []
        try:
            with open(self.mounts_path, "r", encoding="utf-8") as fh:
                for line in fh:
                    parts = line.split()
                    if len(parts) < 3:
                        continue
                    dev, mnt, fstype = parts[0], parts[1], parts[2]
                    # Skip virtual/secret-heavy filesystems; only safe fields.
                    rows.append({"device": _clip(dev, 120), "mountpoint": _clip(mnt, 160), "fstype": _clip(fstype, 40)})
                    if len(rows) >= 120:
                        break
        except OSError as exc:
            return {"ok": False, "action": "mounts", "error": str(exc)}
        return {"ok": True, "action": "mounts", "mounts": rows}

    # ------------------------------------------------------------------ dispatch
    def run(self, args: dict[str, Any]) -> dict[str, Any]:
        action = str(args.get("action") or "all").strip().lower()
        if action not in _SAFE_ACTIONS:
            raise ValueError(f"Unknown system action: {action!r}. Allowed: {', '.join(_SAFE_ACTIONS)}")
        if action == "processes":
            return _bound(self.processes(pid=args.get("pid"), filter=args.get("filter"), limit=int(args.get("limit", 50))))
        if action == "sessions":
            return _bound(self.sessions())
        if action == "power":
            return _bound(self.power())
        if action == "network":
            return _bound(self.network())
        if action == "notifications":
            return _bound(self.notifications())
        if action == "logs":
            return _bound(self.logs(unit=args.get("unit"), lines=int(args.get("lines", 40)), priority=args.get("priority")))
        if action == "mounts":
            return _bound(self.mounts())
        combined: dict[str, Any] = {"ok": True, "action": "all"}
        for part in (
            self.processes(limit=int(args.get("limit", 10))),
            self.power(),
            self.network(),
            self.sessions(),
        ):
            bounded = _bound(part)
            if isinstance(bounded, dict):
                combined.update({k: v for k, v in bounded.items() if k not in ("ok", "action")})
        return _bound(combined)


def _which(tool: str) -> str | None:
    import shutil

    return shutil.which(tool)
