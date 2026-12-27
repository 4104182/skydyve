"""Unit tests for the read-only `system` tool and bounded SystemInspector."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from skydyve.system import MAX_OUTPUT_BYTES, SystemInspector, _bound
from skydyve.tools import SkydyveEngine
from skydyve.memory import SessionMemory
from skydyve.protocol import compute_tool_timeout
from skydyve.user_guard import UserPriorityGuard

from test_user_guard import FakeBackend, FakeClock


def _cp(stdout: str = "", stderr: str = "", returncode: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


def _write_proc(root: Path, pid: int, comm: str, cmdline: str, *, state: str = "S", ppid: int = 1, utime: int = 100, stime: int = 20, rss_pages: int = 100) -> None:
    d = root / str(pid)
    d.mkdir(parents=True, exist_ok=True)
    # /proc/<pid>/stat fields after the comm field (index 0 = state, 1 = ppid, 11 = utime,
    # 12 = stime, 21 = rss).
    fields = [
        state, str(ppid), "1", "1", "0", "-1", "4194304", "0", "0", "0", "0",
        str(utime), str(stime), "0", "0", "20", "0", "1", "0", "12345", "1000000",
        str(rss_pages), "0", "0",
    ]
    (d / "stat").write_text(f"{pid} ({comm}) " + " ".join(fields) + "\n", encoding="utf-8")
    (d / "cmdline").write_bytes(cmdline.replace(" ", "\x00").encode("utf-8") + b"\x00")


class _FakeRunner:
    def __init__(self, responses: dict[tuple[str, ...], subprocess.CompletedProcess[str]] | None = None) -> None:
        self.responses = responses or {}
        self.calls: list[tuple[list[str], float]] = []

    def __call__(self, cmd: list[str], timeout: float = 3.0) -> subprocess.CompletedProcess[str]:
        assert isinstance(cmd, list), "runner must receive an argv list, never a shell string"
        assert all(isinstance(part, str) for part in cmd)
        self.calls.append((list(cmd), timeout))
        key = tuple(cmd)
        if key in self.responses:
            return self.responses[key]
        for k, res in self.responses.items():
            if cmd[: len(k)] == list(k):
                return res
        return _cp("", "", 0)


class TestSystemInspector(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.proc = self.root / "proc"
        self.proc.mkdir()
        _write_proc(self.proc, 123, "code", "/usr/bin/code --type=renderer", rss_pages=300)
        _write_proc(self.proc, 456, "firefox", "/usr/lib/firefox/firefox -contentproc", state="Z")
        _write_proc(self.proc, 789, "sleep", "sleep 30", ppid=123)
        self.mounts = self.root / "mounts"
        self.mounts.write_text(
            "/dev/sda1 / ext4 rw,relatime 0 0\n"
            "tmpfs /tmp tmpfs rw,nosuid 0 0\n"
            "badline\n",
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_status_shape_and_readonly(self) -> None:
        insp = SystemInspector(proc_root=str(self.proc), mounts_path=str(self.mounts))
        st = insp.status()
        self.assertTrue(st["readOnly"])
        self.assertEqual(st["maxOutputBytes"], MAX_OUTPUT_BYTES)
        for action in ("processes", "sessions", "power", "network", "notifications", "logs", "mounts", "all"):
            self.assertIn(action, st["actions"])
        self.assertEqual(set(st["tools"]), {"journalctl", "loginctl", "nmcli", "upower"})

    def test_processes_parse_filter_pid_and_limits(self) -> None:
        insp = SystemInspector(proc_root=str(self.proc), mounts_path=str(self.mounts), runner=_FakeRunner())
        res = insp.processes()
        self.assertTrue(res["ok"])
        self.assertEqual(res["action"], "processes")
        # zombies are filtered from listings
        names = sorted(p["comm"] for p in res["processes"])
        self.assertEqual(names, ["code", "sleep"])
        code = next(p for p in res["processes"] if p["comm"] == "code")
        self.assertEqual(code["pid"], 123)
        self.assertEqual(code["ppid"], 1)
        self.assertEqual(code["cmdline"], "/usr/bin/code --type=renderer")
        self.assertGreater(code["rss"], 0)
        self.assertIn("cpu", code)

        only = insp.processes(pid=789)
        self.assertEqual([p["pid"] for p in only["processes"]], [789])
        self.assertEqual(only["processes"][0]["ppid"], 123)

        filt = insp.processes(filter="firef")
        self.assertEqual(filt["processes"], [])  # zombie excluded after filtering
        filt2 = insp.processes(filter="rend")
        self.assertEqual([p["pid"] for p in filt2["processes"]], [123])

        # limit is clamped to [1, 200]
        lim = insp.processes(limit=1)
        self.assertEqual(len(lim["processes"]), 1)
        lim0 = insp.processes(limit=0)
        self.assertEqual(len(lim0["processes"]), 1)
        lim_big = insp.processes(limit=10000)
        self.assertEqual(len(lim_big["processes"]), 2)

        with self.assertRaises(ValueError):
            insp.processes(pid="abc")
        with self.assertRaises(ValueError):
            insp.processes(pid=0)
        with self.assertRaises(ValueError):
            insp.processes(filter="code; rm -rf /")
        with self.assertRaises(ValueError):
            insp.processes(filter="$(id)")

    def test_logs_sessions_network_notifications_mounts_use_argv(self) -> None:
        runner = _FakeRunner(
            {
                ("journalctl",): _cp("\n".join(f"line {i} ok" for i in range(250))),
                ("loginctl",): _cp("c1 1000 mazio seat0\nc2 1001 other seat0\n"),
                ("nmcli",): _cp("connected full\n"),
                ("upower",): _cp("Device: battery\npercentage: 80%\n"),
            }
        )
        insp = SystemInspector(proc_root=str(self.proc), mounts_path=str(self.mounts), runner=runner)

        # logs: validation + line clamp to 200 + argv sequence
        res = insp.logs(unit="nginx.service", lines=9999, priority="err")
        self.assertTrue(res["ok"])
        self.assertEqual(len(res["entries"]), 200)
        cmd = runner.calls[-1][0]
        self.assertEqual(
            cmd,
            ["journalctl", "--user", "-n", "200", "--no-pager", "-o", "short-iso", "-u", "nginx.service", "-p", "err"],
        )
        for bad_unit in ("nginx; rm", "nginx service", "$(id)", "a" * 200):
            with self.assertRaises(ValueError):
                insp.logs(unit=bad_unit)
        with self.assertRaises(ValueError):
            insp.logs(priority="loud")
        self.assertTrue(insp.logs(priority="warning")["ok"])
        self.assertEqual(runner.calls[-1][0][-2:], ["-p", "warning"])

        # runner failure handled as structured error
        bad_runner = _FakeRunner({("journalctl",): _cp("", "journal unavailable", 1)})
        bad_insp = SystemInspector(proc_root=str(self.proc), mounts_path=str(self.mounts), runner=bad_runner)
        fail = bad_insp.logs()
        self.assertFalse(fail["ok"])
        self.assertIn("journal unavailable", fail["error"])
        none_runner = type("R", (), {"__call__": lambda self, cmd, timeout=3.0: None})()
        self.assertEqual(SystemInspector(runner=none_runner).logs()["error"], "journalctl unavailable")

        # sessions parses loginctl (D-Bus enrichment silently skipped)
        with patch.dict(sys.modules, {"gi": None}):
            sess = insp.sessions()
        self.assertTrue(sess["ok"])
        self.assertEqual([s["id"] for s in sess["sessions"]], ["c1", "c2"])
        self.assertEqual(sess["sessions"][0]["user"], "mazio")
        self.assertEqual(sess["sessions"][0]["seat"], "seat0")

        # power/network fall back to CLI tools with no shell interpolation
        with patch.dict(sys.modules, {"gi": None}):
            pwr = insp.power()
            net = insp.network()
        self.assertTrue(pwr["ok"])
        self.assertEqual(pwr["action"], "power")
        self.assertIn("details", pwr)
        self.assertTrue(net["ok"])
        self.assertEqual(net["general"], ["connected full"])
        self.assertEqual(net["activeConnections"], ["connected full"])
        self.assertIn(["nmcli", "-t", "-f", "STATE,CONNECTIVITY", "general"], [c[0] for c in runner.calls])
        self.assertIn(
            ["nmcli", "-t", "-f", "NAME,TYPE,DEVICE,STATE", "connection", "show", "--active"],
            [c[0] for c in runner.calls],
        )

        notif = insp.notifications()
        self.assertTrue(notif["ok"])
        self.assertIsInstance(notif["notifications"], list)

        mnt = insp.mounts()
        self.assertTrue(mnt["ok"])
        self.assertEqual(len(mnt["mounts"]), 2)
        self.assertEqual(mnt["mounts"][0], {"device": "/dev/sda1", "mountpoint": "/", "fstype": "ext4"})
        self.assertEqual(set(mnt["mounts"][1]), {"device", "mountpoint", "fstype"})

        missing = SystemInspector(proc_root=str(self.proc), mounts_path=str(self.root / "nope"), runner=runner).mounts()
        self.assertFalse(missing["ok"])
        self.assertIn("error", missing)

    def test_run_validation_and_all(self) -> None:
        runner = _FakeRunner(
            {
                ("loginctl",): _cp("c1 1000 mazio seat0\n"),
                ("nmcli",): _cp("connected full\n"),
                ("upower",): _cp("Device: battery\n"),
            }
        )
        insp = SystemInspector(proc_root=str(self.proc), mounts_path=str(self.mounts), runner=runner)
        for action in ("processes", "sessions", "power", "network", "notifications", "logs", "mounts", "all"):
            with patch.dict(sys.modules, {"gi": None}):
                res = insp.run({"action": action, "limit": 2, "lines": 2})
            self.assertTrue(res["ok"], action)
            self.assertEqual(res["action"], action)
        with patch.dict(sys.modules, {"gi": None}):
            everything = insp.run({"action": "all", "limit": 1})
        self.assertIn("processes", everything)
        self.assertEqual(everything["action"], "all")
        self.assertIn("general", everything)  # network overview
        self.assertIn("sessions", everything)
        with self.assertRaises(ValueError):
            insp.run({"action": "rm -rf /"})
        with self.assertRaises(ValueError):
            insp.run({"action": "exec"})
        with self.assertRaises(ValueError):
            insp.run({"action": "processes", "pid": "abc"})

    def test_bound_enforces_50kb(self) -> None:
        small = {"ok": True, "items": [1, 2, 3]}
        self.assertEqual(_bound(small), small)

        huge = {"ok": True, "processes": [{"pid": i, "cmd": "x" * 200} for i in range(2000)]}
        out = _bound(huge)
        encoded = json.dumps(out, separators=(",", ":"), default=str)
        self.assertLessEqual(len(encoded.encode("utf-8")), MAX_OUTPUT_BYTES)
        self.assertLess(len(out["processes"]), 2000)

        # Non-trimmable oversized scalar falls back to a truncated marker within the cap.
        blob = _bound({"ok": True, "blob": "y" * (MAX_OUTPUT_BYTES + 100)})
        self.assertTrue(blob.get("truncated"))
        self.assertIn("50KB", blob["message"])
        self.assertLessEqual(len(json.dumps(blob).encode("utf-8")), MAX_OUTPUT_BYTES)

    def test_engine_system_dispatch_and_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            eng = SkydyveEngine(
                FakeBackend(),
                user_guard=UserPriorityGuard(
                    idle_provider=lambda: 9000,
                    clock=FakeClock(),
                    sleeper=lambda _s: None,
                    yield_wait_seconds=0.0,
                ),
                memory=SessionMemory(tdir / "history.jsonl", tdir / "session.json"),
                context=type("Ctx", (), {"world": None})(),
                system=SystemInspector(
                    proc_root=str(self.proc), mounts_path=str(self.mounts),
                    runner=_FakeRunner({("loginctl",): _cp(""), ("journalctl",): _cp("")}),
                ),
                settings={"zOrderPolicy": "background"},
            )
            with patch.dict(sys.modules, {"gi": None}):
                ok = eng.dispatch("system", {"action": "mounts"})
                self.assertTrue(ok["ok"])
                self.assertEqual(len(ok["mounts"]), 2)

                bad = eng.dispatch("system", {"action": "bogus"})
                self.assertFalse(bad["ok"])
                self.assertEqual(bad["action"], "bogus")
                self.assertIn("Unknown system action", bad["error"])

                badpid = eng.dispatch("system", {"action": "processes", "pid": "abc"})
                self.assertFalse(badpid["ok"])
                self.assertIn("pid", badpid["error"])

            self.assertNotIn("screenshot", eng.dispatch.__self__._EFFECT_TOOLS)
        self.assertEqual(compute_tool_timeout("system", {}), 15.0)


if __name__ == "__main__":
    unittest.main()
