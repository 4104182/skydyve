"""Window-manager source: polls provider stack/focus and publishes wm.* events."""

from __future__ import annotations

import threading
import time
from typing import Any

from skydyve.context.world import WorldModel
from skydyve.placement import compute_occluded


class WmSource:
    name = "wm"

    def __init__(
        self,
        provider: Any,
        world: WorldModel,
        registry: Any = None,
        *,
        interval: float = 1.0,
        sleeper: Any = time.sleep,
        on_windows: Any = None,
    ) -> None:
        self.provider = provider
        self.world = world
        self.registry = registry
        self.interval = max(0.1, float(interval or 1.0))
        self._sleep = sleeper
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._prev_windows: dict[str, dict[str, Any]] = {}
        self._prev_stack: list[str] | None = None
        self._prev_focused: str | None = None
        self._on_windows = on_windows
        self._last_reconcile: float = 0.0

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True, name="skydyve-wm-source")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.reconcile()
            except Exception as exc:  # pragma: no cover - defensive runtime guard
                self.world.set_source_health(self.name, False, str(exc))
            self._stop.wait(self.interval)

    def reconcile(self) -> list[dict[str, Any]]:
        provider = self.provider
        avail = False
        try:
            avail = bool(provider is not None and provider.available())
        except Exception:
            avail = False
        if not avail:
            self.world.set_source_health(self.name, False, "provider unavailable")
            return []
        try:
            raw_wins = list(provider.list_windows())
        except Exception as exc:
            self.world.set_source_health(self.name, False, str(exc))
            return []
        caps = {}
        try:
            caps = provider.capabilities()
        except Exception:
            pass
        stack_known = bool(caps.get("stacking", False)) and any(
            getattr(w, "stack_index", None) is not None for w in raw_wins
        )
        wins: list[dict[str, Any]] = []
        by_wm: dict[str, dict[str, Any]] = {}
        for w in raw_wins:
            wm_id = str(w.wm_id)
            stable_id = f"wm:{wm_id}"
            if self.registry is not None:
                try:
                    rec = self.registry.resolve_or_create(
                        provider=getattr(w, "provider", None) or getattr(provider, "name", "wm"),
                        wm_id=wm_id,
                        stable_seq=getattr(w, "stable_seq", None),
                        pid=int(getattr(w, "pid", 0) or 0),
                        app=str(getattr(w, "app", "") or ""),
                        title=str(getattr(w, "title", "") or ""),
                    )
                    stable_id = rec.id
                except Exception:
                    pass
            entry = {
                "id": stable_id,
                "wmId": wm_id,
                "app": str(getattr(w, "app", "") or ""),
                "title": str(getattr(w, "title", "") or ""),
                "pid": int(getattr(w, "pid", 0) or 0),
                "stackIndex": getattr(w, "stack_index", None),
                "focused": bool(getattr(w, "focused", False)),
                "minimized": bool(getattr(w, "minimized", False)),
                "rect": list(getattr(w, "rect", None) or []) or None,
                "workspace": getattr(w, "workspace", None),
                "stackKnown": bool(stack_known),
                "stableSeq": getattr(w, "stable_seq", None),
                "provider": getattr(w, "provider", None) or getattr(provider, "name", ""),
                "occluded": False,
            }
            wins.append(entry)
            by_wm[wm_id] = entry
            if stable_id != f"wm:{wm_id}":
                by_wm[stable_id] = entry

        for wid, entry in by_wm.items():
            if not wid.startswith("wm:"):
                entry["occluded"] = compute_occluded(raw_wins, entry["wmId"])

        focused_entry = next((w for w in wins if w["focused"]), None)
        with self._lock:
            prev = self._prev_windows
            prev_stack = self._prev_stack
            prev_focused = self._prev_focused
            cur_ids = {w["wmId"] for w in wins}
            for w in wins:
                wm_id = w["wmId"]
                if wm_id not in prev:
                    self.world.publish(
                        "wm",
                        "wm.created",
                        {
                            "window": w["id"],
                            "wmId": wm_id,
                            "topic": "created",
                            "summary": f"{w['app']} window created: {w['title']}",
                            "app": w["app"],
                            "title": w["title"],
                        },
                    )
                    if "dialog" in str(getattr(w, "window_type", "")).lower():
                        pass
                else:
                    old = prev[wm_id]
                    if old.get("title") != w["title"]:
                        self.world.publish(
                            "wm",
                            "wm.title",
                            {
                                "window": w["id"],
                                "wmId": wm_id,
                                "topic": "title",
                                "summary": f"title changed: {w['title']}",
                                "title": w["title"],
                                "previous": old.get("title"),
                            },
                        )
            for old_id, old in prev.items():
                if old_id not in cur_ids:
                    self.world.publish(
                        "wm",
                        "wm.closed",
                        {
                            "window": old.get("id"),
                            "wmId": old_id,
                            "topic": "closed",
                            "summary": f"window closed: {old.get('title')}",
                            "app": old.get("app"),
                            "title": old.get("title"),
                        },
                    )
            cur_focused = focused_entry["wmId"] if focused_entry else None
            if cur_focused != prev_focused:
                self.world.publish(
                    "wm",
                    "wm.focus",
                    {
                        "window": focused_entry["id"] if focused_entry else None,
                        "wmId": cur_focused,
                        "topic": "focus",
                        "summary": f"focus -> {(focused_entry or {}).get('app', 'none')}",
                        "previous": prev_focused,
                    },
                )
            stack = [
                str(w.wm_id)
                for w in sorted(
                    raw_wins,
                    key=lambda x: getattr(x, "stack_index", None)
                    if getattr(x, "stack_index", None) is not None
                    else 999999,
                )
            ] if stack_known else []
            if stack_known and prev_stack is not None and stack != prev_stack:
                self.world.publish(
                    "wm",
                    "wm.restack",
                    {
                        "topic": "restack",
                        "summary": "stack order changed",
                        "stack": stack,
                    },
                )
            self._prev_windows = {w["wmId"]: w for w in wins}
            self._prev_stack = stack if stack_known else None
            self._prev_focused = cur_focused
        # Drain provider-native events (GNOME D-Bus signals)
        try:
            for ev in provider.drain_events() or []:
                if isinstance(ev, dict):
                    etype = str(ev.get("type") or "wm.event")
                    if etype.startswith("wm."):
                        payload = dict(ev)
                        payload.pop("type", None)
                        payload.setdefault("topic", etype.split(".", 1)[-1])
                        self.world.publish("wm", etype, payload)
        except Exception:
            pass
        self.world.update_state(
            windows=wins,
            focused=(
                {
                    "id": focused_entry["id"],
                    "wmId": focused_entry["wmId"],
                    "app": focused_entry["app"],
                    "title": focused_entry["title"],
                }
                if focused_entry
                else None
            ),
        )
        # Update target entry if bound target is among windows
        target = self.world.get_state("target")
        if isinstance(target, dict) and target.get("id"):
            match = next((w for w in wins if w["id"] == target["id"]), None)
            if match:
                updated = dict(target)
                updated.update(
                    {
                        "focusedByUser": match["focused"],
                        "stackIndex": match["stackIndex"],
                        "occluded": match["occluded"],
                        "title": match["title"] or target.get("title"),
                        "wmId": match["wmId"],
                        "gone": False,
                    }
                )
                self.world.set_target(updated)
        if self._on_windows is not None:
            try:
                self._on_windows(wins)
            except Exception:
                pass
        self._last_reconcile = time.monotonic()
        self.world.set_source_health(self.name, True, "reconciled")
        return wins
