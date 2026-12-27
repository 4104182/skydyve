"""Persistent session memory and rolling redacted action journal for Skydyve."""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from skydyve.config import HISTORY_PATH, SESSION_PATH, _atomic_write_text

_SENSITIVE_KEYS = frozenset(
    {
        "password",
        "passwd",
        "secret",
        "token",
        "api_key",
        "apikey",
        "authorization",
        "cookie",
        "credential",
        "passphrase",
    }
)
_PASSWORD_HINTS = ("password", "passwd", "passphrase", "secret", "api_key", "apikey", "bearer ")
_MAX_TEXT_LEN = 120
_MAX_NOTES = 50
DEFAULT_MAX_ENTRIES = 500


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _looks_sensitive_hint(hint: str | None) -> bool:
    if not hint:
        return False
    low = hint.lower()
    return any(tok in low for tok in _PASSWORD_HINTS)


def redact_value(key: str, value: Any, *, ref_hint: str | None = None) -> Any:
    """Redact sensitive arguments and summarize oversized payloads."""
    low_key = key.lower()
    if low_key in _SENSITIVE_KEYS or any(s in low_key for s in ("password", "secret", "token")):
        return "<redacted>"
    if isinstance(value, str):
        if low_key in ("text", "value") and _looks_sensitive_hint(ref_hint):
            return "<redacted>"
        if low_key == "text" and _looks_sensitive_hint(value):
            return "<redacted>"
        if len(value) > _MAX_TEXT_LEN:
            return f"<{len(value)} chars>"
        return value
    if isinstance(value, dict):
        return {str(k): redact_value(str(k), v, ref_hint=ref_hint) for k, v in list(value.items())[:20]}
    if isinstance(value, list):
        return [redact_value(key, item, ref_hint=ref_hint) for item in value[:20]]
    return value


def redact_args(args: dict[str, Any] | None, *, ref_hint: str | None = None) -> dict[str, Any]:
    """Return a compact redacted copy of tool arguments safe for persistence."""
    if not isinstance(args, dict):
        return {}
    out: dict[str, Any] = {}
    for k, v in args.items():
        if v is None:
            continue
        out[str(k)] = redact_value(str(k), v, ref_hint=ref_hint)
    return out


def _empty_session() -> dict[str, Any]:
    return {
        "currentTask": None,
        "notes": [],
        "lastWindow": None,
        "lastTab": None,
        "targetWindow": None,
        "launchedWindows": {},
    }


def _compact_window(win: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(win, dict):
        return None
    out: dict[str, Any] = {}
    for key in (
        "id",
        "app",
        "title",
        "pid",
        "inWorkspace",
        "wmId",
        "wmProvider",
        "stackKnown",
        "boundBy",
        "boundAt",
        "focusedByUser",
        "stackIndex",
        "occluded",
        "gone",
    ):
        if key in win and win[key] is not None:
            out[key] = win[key]
    return out or None


def _compact_tab(tab: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(tab, dict):
        return None
    out: dict[str, Any] = {}
    for key in ("id", "title", "url"):
        if key in tab and tab[key] is not None:
            out[key] = tab[key]
    return out or None


class SessionMemory:
    """Thread-safe persistent memory for Skydyve actions, launches, active window/tab, and task context."""

    def __init__(
        self,
        history_path: Path | None = None,
        session_path: Path | None = None,
        max_entries: int = DEFAULT_MAX_ENTRIES,
    ) -> None:
        self.history_path = Path(history_path) if history_path is not None else HISTORY_PATH
        self.session_path = Path(session_path) if session_path is not None else SESSION_PATH
        self.max_entries = max(10, int(max_entries))
        self._lock = threading.RLock()
        self._events: list[dict[str, Any]] = []
        self._session: dict[str, Any] = _empty_session()
        self._load()

    def _load(self) -> None:
        with self._lock:
            self._events = []
            if self.history_path.is_file():
                try:
                    for line in self.history_path.read_text(encoding="utf-8").splitlines():
                        raw = line.strip()
                        if not raw:
                            continue
                        try:
                            item = json.loads(raw)
                            if isinstance(item, dict):
                                self._events.append(item)
                        except json.JSONDecodeError:
                            continue
                except OSError:
                    pass
                if len(self._events) > self.max_entries:
                    self._events = self._events[-self.max_entries :]

            self._session = _empty_session()
            if self.session_path.is_file():
                try:
                    loaded = json.loads(self.session_path.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        self._session["currentTask"] = loaded.get("currentTask")
                        notes = loaded.get("notes")
                        if isinstance(notes, list):
                            self._session["notes"] = [str(n) for n in notes[-_MAX_NOTES:]]
                        self._session["lastWindow"] = _compact_window(loaded.get("lastWindow"))
                        self._session["lastTab"] = _compact_tab(loaded.get("lastTab"))
                        self._session["targetWindow"] = _compact_window(loaded.get("targetWindow"))
                        launched = loaded.get("launchedWindows")
                        if isinstance(launched, dict):
                            self._session["launchedWindows"] = {
                                str(k): v for k, v in launched.items() if isinstance(v, dict)
                            }
                except (OSError, json.JSONDecodeError):
                    pass

    def _save_session(self) -> None:
        _atomic_write_text(
            self.session_path,
            json.dumps(self._session, indent=2) + "\n",
            mode=0o600,
        )

    def _rewrite_history(self) -> None:
        content = "".join(json.dumps(ev, separators=(",", ":")) + "\n" for ev in self._events)
        _atomic_write_text(self.history_path, content, mode=0o600)

    def _append_history(self, event: dict[str, Any]) -> None:
        self.history_path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(event, separators=(",", ":")) + "\n"
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
        fd = os.open(str(self.history_path), flags, 0o600)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as fh:
                fh.write(line)
                fh.flush()
        except BaseException:
            try:
                os.close(fd)
            except OSError:
                pass
            raise

    def _prune_launched_locked(self) -> bool:
        launched = self._session.get("launchedWindows")
        if not isinstance(launched, dict):
            self._session["launchedWindows"] = {}
            return True
        removed = False
        for pid_key, info in list(launched.items()):
            try:
                pid = int(info.get("pid", pid_key))
            except (TypeError, ValueError):
                del launched[pid_key]
                removed = True
                continue
            if not _pid_alive(pid):
                del launched[pid_key]
                removed = True
        return removed

    def record(
        self,
        tool: str,
        args: dict[str, Any] | None,
        result: dict[str, Any] | None = None,
        *,
        duration_ms: float = 0.0,
        error: str | None = None,
        ref_hint: str | None = None,
    ) -> dict[str, Any]:
        """Record a tool execution in the rolling redacted journal and update session state."""
        safe_args = redact_args(args, ref_hint=ref_hint)
        res = result if isinstance(result, dict) else {}
        ok = error is None and res.get("ok", True) is not False

        event: dict[str, Any] = {
            "ts": _utc_now(),
            "tool": tool,
            "ok": bool(ok),
            "durationMs": round(float(duration_ms), 1),
        }
        action = safe_args.get("action")
        if action is not None:
            event["action"] = str(action)
        if "backgroundSafe" in res:
            event["backgroundSafe"] = bool(res["backgroundSafe"])
        if "method" in res and res["method"] is not None:
            event["method"] = str(res["method"])
        if res.get("yieldedToUser"):
            event["yieldedToUser"] = True
        if error is not None:
            event["error"] = str(error)[:240]
        elif not ok and res.get("error"):
            event["error"] = str(res["error"])[:240]
        elif not ok and res.get("message"):
            event["error"] = str(res["message"])[:240]

        # Extract compact target descriptor
        target: dict[str, Any] = {}
        if isinstance(res.get("window"), dict):
            w = _compact_window(res["window"])
            if w:
                target["window"] = w.get("id") or w.get("app") or w.get("title")
        elif safe_args.get("window"):
            target["window"] = str(safe_args["window"])
        if safe_args.get("ref"):
            target["ref"] = str(safe_args["ref"])
        if safe_args.get("target"):
            target["app"] = str(safe_args["target"])
        if safe_args.get("url"):
            target["url"] = str(safe_args["url"])
        if isinstance(res.get("tab"), dict):
            tab = _compact_tab(res["tab"])
            if tab:
                target["tab"] = tab.get("id")
                if tab.get("url"):
                    target["url"] = tab["url"]
        if target:
            event["target"] = target
        if safe_args:
            event["args"] = safe_args
        effect = res.get("effect")
        if isinstance(effect, dict):
            summary = str(effect.get("summary") or "")[:160]
            if summary:
                event["effectSummary"] = summary
            seqs = effect.get("eventSeqs")
            if isinstance(seqs, list) and seqs:
                event["eventSeqs"] = [int(s) for s in seqs[:10] if isinstance(s, (int, float))]

        with self._lock:
            self._events.append(event)
            if len(self._events) > self.max_entries:
                self._events = self._events[-self.max_entries :]
                self._rewrite_history()
            else:
                self._append_history(event)

            dirty = False
            if isinstance(res.get("window"), dict):
                cw = _compact_window(res["window"])
                if cw and cw != self._session.get("lastWindow"):
                    self._session["lastWindow"] = cw
                    dirty = True
            if tool == "browser":
                tab_obj = res.get("tab")
                if isinstance(tab_obj, dict):
                    ct = _compact_tab(tab_obj)
                    if ct and ct != self._session.get("lastTab"):
                        self._session["lastTab"] = ct
                        dirty = True
                elif res.get("id") and res.get("url"):
                    ct = _compact_tab(res)
                    if ct and ct != self._session.get("lastTab"):
                        self._session["lastTab"] = ct
                        dirty = True
            if dirty:
                self._save_session()
        return event

    def track_launch(
        self,
        target: str,
        pid: int,
        *,
        window: dict[str, Any] | None = None,
        workspace: bool = False,
        display: str | None = None,
    ) -> dict[str, Any]:
        """Track a Skydyve-launched process/window in session state."""
        cw = _compact_window(window)
        entry: dict[str, Any] = {
            "target": target,
            "pid": int(pid),
            "windowId": cw.get("id") if cw else None,
            "app": cw.get("app") if cw else None,
            "title": cw.get("title") if cw else None,
            "workspace": bool(workspace),
            "display": display,
            "launchedAt": _utc_now(),
        }
        with self._lock:
            self._prune_launched_locked()
            self._session.setdefault("launchedWindows", {})[str(pid)] = entry
            if cw:
                self._session["lastWindow"] = cw
            self._save_session()
        return entry

    def set_target(self, window: dict[str, Any] | str, *, by: str = "manual") -> dict[str, Any]:
        """Bind the persistent target window; survives user focus changes."""
        with self._lock:
            if isinstance(window, dict):
                cw = _compact_window(window) or {}
            else:
                cw = {"id": str(window).strip()}
            if cw.get("id"):
                cw["boundBy"] = str(by)
                cw["boundAt"] = _utc_now()
                self._session["targetWindow"] = cw
                self._save_session()
            return dict(self._session.get("targetWindow") or {})

    def clear_target(self) -> None:
        with self._lock:
            self._session["targetWindow"] = None
            self._save_session()

    def get_target(self) -> dict[str, Any] | None:
        with self._lock:
            tgt = self._session.get("targetWindow")
            return dict(tgt) if isinstance(tgt, dict) else None

    def set_task(
        self,
        task: str | None = None,
        *,
        window: dict[str, Any] | str | None = None,
        note: str | None = None,
    ) -> dict[str, Any]:
        """Update the current task description, active window reference, or append a note."""
        with self._lock:
            if task is not None:
                self._session["currentTask"] = task.strip() or None
            if window is not None:
                if isinstance(window, dict):
                    self._session["lastWindow"] = _compact_window(window)
                    if window.get("id"):
                        self.set_target(window, by="set_task")
                elif isinstance(window, str) and window.strip():
                    self._session["lastWindow"] = {"id": window.strip()}
                    self.set_target(window.strip(), by="set_task")
            if note is not None and note.strip():
                notes = self._session.setdefault("notes", [])
                notes.append(f"[{_utc_now()}] {note.strip()[:240]}")
                if len(notes) > _MAX_NOTES:
                    self._session["notes"] = notes[-_MAX_NOTES:]
            self._save_session()
            return self.summary()

    def list_events(
        self,
        limit: int = 25,
        *,
        tool: str | None = None,
        window: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return the most recent matching events (chronological order, newest last)."""
        n = max(1, min(self.max_entries, int(limit)))
        tool_q = tool.strip().lower() if tool else None
        win_q = window.strip().lower() if window else None
        with self._lock:
            items = self._events
            if tool_q:
                items = [e for e in items if str(e.get("tool", "")).lower() == tool_q]
            if win_q:
                filtered: list[dict[str, Any]] = []
                for e in items:
                    tgt = e.get("target") or {}
                    e_args = e.get("args") or {}
                    hay = f"{tgt.get('window', '')} {e_args.get('window', '')}".lower()
                    if win_q in hay:
                        filtered.append(e)
                items = filtered
            return [dict(e) for e in items[-n:]]

    def summary(self, limit: int = 15) -> dict[str, Any]:
        """Return full session context plus the latest rolling events (pruning dead PIDs)."""
        with self._lock:
            if self._prune_launched_locked():
                self._save_session()
            recent = self.list_events(limit=limit)
            launched = list(self._session.get("launchedWindows", {}).values())
            return {
                "ok": True,
                "currentTask": self._session.get("currentTask"),
                "notes": list(self._session.get("notes", [])[-10:]),
                "lastWindow": self._session.get("lastWindow"),
                "lastTab": self._session.get("lastTab"),
                "targetWindow": self._session.get("targetWindow"),
                "launchedWindows": launched,
                "historyCount": len(self._events),
                "recent": recent,
            }

    def compact_status(self) -> dict[str, Any]:
        """Return a tiny status summary suitable for embedding inside `skydyve status`."""
        with self._lock:
            if self._prune_launched_locked():
                self._save_session()
            last = self._events[-1] if self._events else None
            last_action: dict[str, Any] | None = None
            if last:
                last_action = {
                    "ts": last.get("ts"),
                    "tool": last.get("tool"),
                    "action": last.get("action"),
                    "ok": last.get("ok"),
                }
            return {
                "currentTask": self._session.get("currentTask"),
                "lastAction": last_action,
                "lastWindow": self._session.get("lastWindow"),
                "lastTab": self._session.get("lastTab"),
                "targetWindow": self._session.get("targetWindow"),
                "launchedCount": len(self._session.get("launchedWindows", {})),
                "historyCount": len(self._events),
            }

    def clear(self) -> dict[str, Any]:
        """Clear all recorded history and session state from memory and disk."""
        with self._lock:
            cleared = len(self._events)
            self._events = []
            self._session = _empty_session()
            self._rewrite_history()
            self._save_session()
            return {"ok": True, "clearedEvents": cleared}
