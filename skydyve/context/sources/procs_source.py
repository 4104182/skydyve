"""Process sampler source for tracked pids: CPU busy/idle and exit events."""

from __future__ import annotations

import os
import threading
import time
from typing import Any, Callable

from skydyve.context.world import WorldModel

_CLK_TCK = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100
_PAGE_SIZE = os.sysconf("SC_PAGE_SIZE") if hasattr(os, "sysconf") else 4096
_BUSY_CPU = 60.0


def read_proc_stat(pid: int) -> dict[str, Any] | None:
    try:
        raw = open(f"/proc/{pid}/stat", "r", encoding="utf-8").read()
    except OSError:
        return None
    try:
        rparen = raw.rfind(")")
        comm = raw[raw.find("(") + 1 : rparen]
        rest = raw[rparen + 2 :].split()
        state = rest[0]
        utime = int(rest[11])
        stime = int(rest[12])
        rss_pages = int(rest[21])
        return {
            "pid": pid,
            "comm": comm[:60],
            "state": state,
            "cpu_ticks": utime + stime,
            "rss": rss_pages * _PAGE_SIZE,
        }
    except (IndexError, ValueError):
        return None


class ProcsSource:
    name = "procs"

    def __init__(
        self,
        world: WorldModel,
        *,
        interval: float = 0.5,
        reader: Callable[[int], dict[str, Any] | None] = read_proc_stat,
        clock: Callable[[], float] = time.monotonic,
        sleeper: Any = time.sleep,
        min_cpu: float = _BUSY_CPU,
    ) -> None:
        self.world = world
        self.interval = max(0.1, float(interval or 0.5))
        self._reader = reader
        self._clock = clock
        self._sleep = sleeper
        self.min_cpu = min_cpu
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_ticks: dict[int, tuple[float, float]] = {}
        self._busy: dict[int, dict[str, Any]] = {}
        self._exited: set[int] = set()

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True, name="skydyve-procs-source")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.sample_once()
            except Exception as exc:  # pragma: no cover
                self.world.set_source_health(self.name, False, str(exc))
            self._stop.wait(self.interval)

    def sample_once(self) -> None:
        now = self._clock()
        pids = self.world.tracked_pids()
        with self._lock:
            busy_list: list[dict[str, Any]] = []
            for pid in pids:
                info = self._reader(pid)
                if info is None or info.get("state") == "Z":
                    if pid not in self._exited:
                        self._exited.add(pid)
                        self._busy.pop(pid, None)
                        self.world.publish(
                            "proc",
                            "proc.exited",
                            {
                                "topic": "exited",
                                "summary": f"process {pid} exited",
                                "pid": pid,
                            },
                        )
                    continue
                self._exited.discard(pid)
                ticks = float(info.get("cpu_ticks", 0))
                prev = self._last_ticks.get(pid)
                cpu_pct = 0.0
                if prev is not None and now > prev[0]:
                    cpu_pct = max(0.0, (ticks - prev[1]) / _CLK_TCK / (now - prev[0]) * 100.0)
                self._last_ticks[pid] = (now, ticks)
                was_busy = pid in self._busy
                if cpu_pct >= self.min_cpu:
                    entry = {
                        "id": f"pid:{pid}",
                        "pid": pid,
                        "comm": info.get("comm", ""),
                        "cpu": round(cpu_pct, 1),
                        "rss": int(info.get("rss", 0)),
                        "reason": f"cpu {cpu_pct:.0f}%",
                    }
                    self._busy[pid] = entry
                    busy_list.append(entry)
                    if not was_busy:
                        self.world.publish(
                            "proc",
                            "proc.busy",
                            {
                                "topic": "busy",
                                "summary": f"{info.get('comm', pid)} cpu {cpu_pct:.0f}%",
                                "pid": pid,
                                "cpu": round(cpu_pct, 1),
                            },
                        )
                else:
                    if was_busy:
                        self._busy.pop(pid, None)
                        self.world.publish(
                            "proc",
                            "proc.idle",
                            {
                                "topic": "idle",
                                "summary": f"process {pid} idle",
                                "pid": pid,
                            },
                        )
            for pid in list(self._busy):
                if pid not in pids:
                    self._busy.pop(pid, None)
            for pid, entry in self._busy.items():
                if not any(b["pid"] == pid for b in busy_list):
                    busy_list.append(entry)
            self.world.update_state(busy=busy_list)
        self.world.set_source_health(self.name, True, f"{len(pids)} tracked")
