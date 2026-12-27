"""Unit tests for the live context engine: cursor, coalescing, redaction, sources, waits."""

from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from skydyve.a11y.tree import WindowInfo
from skydyve.context.engine import ContextEngine
from skydyve.context.sources.browser_source import BrowserSource
from skydyve.context.sources.dbus_source import DbusSource
from skydyve.context.sources.procs_source import ProcsSource
from skydyve.context.sources.wm_source import WmSource
from skydyve.context.world import WorldModel, sanitize_value
from skydyve.memory import SessionMemory
from skydyve.tools import SkydyveEngine
from skydyve.user_guard import UserPriorityGuard
from skydyve.window_registry import StableWindowRegistry
from skydyve.wm.base import WmWindow
from test_user_guard import FakeBackend, FakeClock


class _FakeWmProvider:
    name = "fake"

    def __init__(self) -> None:
        self.windows: list[WmWindow] = []
        self.available_flag = True

    def available(self) -> bool:
        return self.available_flag

    def capabilities(self) -> dict[str, bool]:
        return {"list": True, "stacking": True}

    def list_windows(self) -> list[WmWindow]:
        return list(self.windows)

    def status(self) -> dict[str, Any]:
        return {
            "provider": self.name,
            "available": self.available_flag,
            "connected": self.available_flag,
            "stackKnown": self.available_flag,
        }


class TestWorldModel(unittest.TestCase):
    def test_sequence_since_and_ring_buffer(self) -> None:
        world = WorldModel(max_events=50, coalesce_ms=0)
        e1 = world.publish("test", "a.one", {"summary": "first"})
        e2 = world.publish("test", "a.two", {"summary": "second"})
        e3 = world.publish("test", "a.three", {"summary": "third"})
        self.assertEqual([e1["seq"], e2["seq"], e3["seq"]], [1, 2, 3])
        self.assertEqual(world.seq, 3)
        since = world.events_since(1)
        self.assertEqual([e["seq"] for e in since], [2, 3])
        filtered = world.events_since(0, types=["a.th", "a.on"])
        self.assertEqual({e["type"] for e in filtered}, {"a.three", "a.one"})
        self.assertEqual([e["seq"] for e in world.events_since(0, limit=1)], [3])
        snap = world.snapshot(since=2, max_events=10)
        self.assertEqual(snap["cursor"], 3)
        self.assertEqual([e["seq"] for e in snap["events"]], [3])
        self.assertEqual(world.recent_types(0, limit=3), ["a.one", "a.two", "a.three"])
        # Ring cap at 50: push 60 events
        for i in range(60):
            world.publish("test", "bulk", {"i": i})
        self.assertEqual(world.event_count(), 50)
        self.assertEqual(world.seq, 63)

    def test_coalescing_window_keyed_event(self) -> None:
        now = [0.0]
        world = WorldModel(max_events=100, coalesce_ms=100, clock=lambda: now[0])
        first = world.publish("atspi", "object:text-changed", {"window": "w1", "topic": "text", "summary": "a"})
        now[0] = 0.05
        second = world.publish("atspi", "object:text-changed", {"window": "w1", "topic": "text", "summary": "b"})
        self.assertEqual(second["coalesced"], 2)
        self.assertEqual(second["summary"], "b")
        self.assertGreater(second["seq"], first["seq"])
        self.assertEqual(world.event_count(), 1)
        # Different topic or expired window creates new event
        now[0] = 0.2
        third = world.publish("atspi", "object:text-changed", {"window": "w1", "topic": "text", "summary": "c"})
        self.assertEqual(third["seq"], 3)
        self.assertEqual(world.event_count(), 2)
        # Events without a window key are never coalesced
        a = world.publish("proc", "proc.busy", {"topic": "busy", "pid": 1})
        b = world.publish("proc", "proc.busy", {"topic": "busy", "pid": 1})
        self.assertEqual((a["seq"], b["seq"]), (4, 5))

    def test_sanitize_redaction_clipping_depth(self) -> None:
        self.assertEqual(sanitize_value("password", "hunter2"), "<redacted>")
        self.assertEqual(sanitize_value("api_key", "abc"), "<redacted>")
        self.assertEqual(sanitize_value("Cookie", "sid=1"), "<redacted>")
        self.assertEqual(sanitize_value("postData", "secret"), "<redacted>")
        hashed = sanitize_value("clipboard", "secret-password")
        self.assertTrue(hashed.startswith("<hash:"))
        self.assertNotIn("secret-password", hashed)
        self.assertEqual(sanitize_value("x", "a" * 300), "a" * 197 + "...")
        self.assertEqual(sanitize_value("x", 42), 42)
        self.assertIsNone(sanitize_value("x", None))
        self.assertEqual(sanitize_value("value", "pw", role_hint="password"), "<redacted>")
        # Depth clip
        nested: Any = "leaf"
        for _ in range(8):
            nested = {"k": nested}
        clipped = sanitize_value("root", nested)
        depth = 0
        cur = clipped
        while isinstance(cur, dict):
            depth += 1
            cur = cur.get("k")
        self.assertLessEqual(depth, 5)
        self.assertEqual(cur, "<max-depth>")
        # Lists and long dicts bounded
        big_list = sanitize_value("items", list(range(100)))
        self.assertEqual(len(big_list), 60)
        big_dict = sanitize_value("obj", {f"k{i}": i for i in range(80)})
        self.assertEqual(len(big_dict), 40)
        # Nested sensitive keys redacted recursively
        nested_secret = sanitize_value("data", {"headers": {"Authorization": "Bearer x"}, "ok": "v"})
        self.assertEqual(nested_secret["headers"], "<redacted>")
        self.assertEqual(nested_secret["ok"], "v")

    def test_wait_for_change_wakes(self) -> None:
        world = WorldModel(coalesce_ms=0)
        self.assertFalse(world.wait_for_change(0, timeout=0.01))

        def pub() -> None:
            time.sleep(0.05)
            world.publish("test", "wake", {"summary": "hi"})

        t = threading.Thread(target=pub, daemon=True)
        t.start()
        start = time.monotonic()
        woke = world.wait_for_change(0, timeout=2.0)
        elapsed = time.monotonic() - start
        t.join(timeout=1.0)
        self.assertTrue(woke)
        self.assertLess(elapsed, 1.5)
        self.assertTrue(world.wait_for_change(0, timeout=0.01))
        self.assertEqual(world.seq, 1)


class TestContextEngine(unittest.TestCase):
    def setUp(self) -> None:
        self.world = WorldModel(max_events=100, coalesce_ms=0)
        self.provider = _FakeWmProvider()
        self.engine = ContextEngine(
            wm_provider=self.provider,
            start_sources=False,
            settings={"contextMaxEvents": 100, "contextReconcileMs": 1000, "contextProcsIntervalMs": 500},
        )

    def test_context_snapshot_includes_and_health(self) -> None:
        self.provider.windows = [
            WmWindow(
                wm_id="0x1",
                provider="fake",
                pid=10,
                app="gedit",
                title="Notes",
                stack_index=0,
                focused=True,
                rect=(0, 0, 800, 600),
            ),
            WmWindow(
                wm_id="0x2",
                provider="fake",
                pid=20,
                app="code",
                title="Editor",
                stack_index=1,
                rect=(0, 0, 800, 600),
            ),
        ]
        self.engine.set_target({"id": "wm:0x1", "app": "gedit", "title": "Notes"})
        self.engine.world.update_state(
            dialogs=[{"window": "wm:0x1", "title": "Save?"}],
            busy=[{"pid": 123, "cpu": 80.0}],
            browser={"tabs": [{"id": "t1", "url": "https://x"}]},
            system={"locked": False},
        )
        fresh = ContextEngine(wm_provider=self.provider, start_sources=False, settings={"contextMaxEvents": 100})
        fresh.publish("wm", "wm.created", {"window": "wm:0x1", "summary": "new window"})
        fresh.set_target({"id": "wm:0x1", "app": "gedit", "title": "Notes"})
        full = fresh.context_snapshot(max_events=10)
        self.assertTrue(full["ok"])
        self.assertEqual(full["cursor"], fresh.world.seq)
        self.assertEqual(full["target"]["id"], "wm:0x1")
        self.assertFalse(full["target"]["gone"])
        self.assertTrue(full["target"]["focusedByUser"])
        self.assertEqual(full["focused"]["wmId"], "0x1")
        self.assertEqual([w["id"] for w in full["stack"]], ["wm:0x1", "wm:0x2"])
        self.assertEqual(full["health"]["wm"]["provider"], "fake")
        self.assertIn("events", full)
        self.assertGreaterEqual(len(full["events"]), 1)

        # include filters
        only = fresh.context_snapshot(include=["focus", "stack"], max_events=5)
        self.assertIn("focused", only)
        self.assertIn("stack", only)
        self.assertNotIn("events", only)
        self.assertNotIn("dialogs", only)
        only_events = fresh.context_snapshot(include=["events"], since=0, max_events=50)
        self.assertEqual(len(only_events["events"]), full["cursor"])
        self.assertNotIn("focused", only_events)

        # since cursor skip
        self.assertEqual(fresh.context_snapshot(since=full["cursor"])["events"], [])

        # window_filter on events
        ev2 = fresh.publish("atspi", "object.text", {"window": "wm:0x2", "summary": "typed"})
        filt = fresh.context_snapshot(window_filter="0x2", max_events=50)
        self.assertGreaterEqual(len(filt["events"]), 1)
        self.assertTrue(all("0x2" in str(e) for e in filt["events"]))
        self.assertIn(ev2["seq"], [e["seq"] for e in filt["events"]])

        # target gone detection when window disappears from provider
        self.provider.windows = [self.provider.windows[1]]
        gone = fresh.context_snapshot()
        self.assertTrue(gone["target"]["gone"])
        self.assertEqual([w["id"] for w in gone["stack"]], ["wm:0x2"])

        st = fresh.status()
        self.assertIn("cursor", st)
        self.assertIn("health", st)
        self.assertEqual(st["health"]["wm"]["provider"], "fake")
        self.assertTrue(st["health"]["wm"]["connected"])
        self.assertEqual(st["maxEvents"], 100)

        # Additional state pieces are visible when requested
        fresh.world.update_state(
            dialogs=[{"window": "wm:0x2", "title": "Save?"}],
            busy=[{"pid": 123, "cpu": 80.0}],
            browser={"tabs": [{"id": "t1", "url": "https://x"}]},
            system={"locked": False},
        )
        with_extras = fresh.context_snapshot(include=["dialogs", "busy", "browser", "system"])
        self.assertEqual(with_extras["dialogs"][0]["title"], "Save?")
        self.assertEqual(with_extras["busy"][0]["pid"], 123)
        self.assertEqual(with_extras["browser"]["tabs"][0]["id"], "t1")
        self.assertFalse(with_extras["system"]["locked"])

    def test_start_without_sources_and_stop(self) -> None:
        self.engine.start()
        self.assertTrue(self.engine.started)
        self.engine.stop()
        self.assertFalse(self.engine.started)

    def test_wm_source_reconcile_events_and_registry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            reg = StableWindowRegistry(Path(tmp) / "registry.json")
            world = WorldModel(max_events=100, coalesce_ms=0)
            src = WmSource(self.provider, world, reg, interval=0.1)
            self.provider.windows = [
                WmWindow(wm_id="0x1", provider="fake", pid=10, app="code", title="Editor", stack_index=0, focused=True, rect=(0, 0, 800, 600)),
                WmWindow(wm_id="0x2", provider="fake", pid=20, app="gedit", title="Notes", stack_index=1, rect=(0, 0, 800, 600)),
            ]
            src.reconcile()
            types = [e["type"] for e in world.events_since(0)]
            self.assertEqual(types.count("wm.created"), 2)
            self.assertIn("wm.focus", types)
            state = world.get_state()
            self.assertEqual(len(state["windows"]), 2)
            by_title = {w["title"]: w for w in state["windows"]}
            self.assertEqual(by_title["Editor"]["id"], "w1")
            self.assertTrue(by_title["Editor"]["focused"])
            self.assertFalse(by_title["Editor"]["occluded"])
            self.assertTrue(by_title["Notes"]["occluded"])
            self.assertEqual(by_title["Notes"]["wmId"], "0x2")

            # Title change, focus change, restack, close
            self.provider.windows[1].title = "Notes*"
            self.provider.windows[1].focused = True
            self.provider.windows[0].focused = False
            self.provider.windows = [self.provider.windows[1], self.provider.windows[0]]
            self.provider.windows[0].stack_index = 0
            self.provider.windows[1].stack_index = 1
            src.reconcile()
            types2 = [e["type"] for e in world.events_since(2)]
            self.assertIn("wm.title", types2)
            self.assertIn("wm.focus", types2)
            self.assertIn("wm.restack", types2)

            self.provider.windows = [self.provider.windows[0]]
            src.reconcile()
            closed = [e for e in world.events_since(0) if e["type"] == "wm.closed"]
            self.assertEqual(len(closed), 1)
            self.assertEqual(closed[0]["app"], "code")
            self.assertEqual(closed[0]["title"], "Editor")

            # Unavailable provider marks health false and returns []
            self.provider.available_flag = False
            self.assertEqual(src.reconcile(), [])
            self.assertFalse(world.source_health()["wm"]["healthy"])

    def test_wm_source_includes_extra_workspace_provider_without_stealing_focus(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            reg = StableWindowRegistry(Path(tmp) / "registry.json")
            world = WorldModel(max_events=100, coalesce_ms=0)
            ws_provider = _FakeWmProvider()
            ws_provider.name = "x11_ewmh"
            ws_provider.windows = [
                WmWindow(wm_id="0x1", provider="x11_ewmh", pid=30, app="XClock", title="clock", stack_index=0, focused=True, rect=(0, 0, 100, 100)),
            ]
            self.provider.windows = [
                WmWindow(wm_id="0x1", provider="fake", pid=10, app="code", title="Editor", stack_index=0, focused=True, rect=(0, 0, 800, 600)),
            ]
            src = WmSource(
                self.provider,
                world,
                reg,
                interval=0.1,
                extra_providers=lambda: [("workspace:x11_ewmh", ws_provider)],
            )
            wins = src.reconcile()
            self.assertEqual(len(wins), 2)
            self.assertEqual(wins[0]["id"], "w1")
            self.assertEqual(wins[1]["id"], "w2")
            self.assertEqual(wins[1]["provider"], "workspace:x11_ewmh")
            self.assertFalse(wins[1]["focused"])
            self.assertTrue(wins[1]["hiddenWorkspace"])
            state = world.get_state()
            self.assertEqual(state["focused"]["wmId"], "0x1")
            self.assertEqual(state["focused"]["id"], "w1")
            # Workspace-only target remains live and refreshes from the workspace group.
            world.set_target({"id": "w2", "wmId": "0x1", "app": "XClock", "title": "clock"})
            src.reconcile()
            target = world.get_state("target")
            self.assertFalse(target.get("gone", False))
            self.assertEqual(target["id"], "w2")
            self.assertEqual(target["app"], "XClock")

    def test_procs_source_busy_idle_exit(self) -> None:
        world = WorldModel(max_events=100, coalesce_ms=0)
        now = [10.0]
        info = {"pid": 42, "comm": "firefox", "state": "R", "cpu_ticks": 100.0, "rss": 1024}
        src = ProcsSource(world, interval=0.1, reader=lambda pid: info if info.get("state") else None, clock=lambda: now[0], min_cpu=20.0)
        world.track_pid(42)
        src.sample_once()  # baseline sample: no prev delta -> 0%
        self.assertEqual(world.get_state("busy"), [])
        now[0] = 11.0
        info["cpu_ticks"] = 100.0 + 50.0  # delta 50 ticks in 1s = 50%
        # Assume 100 Hz ticks => 50% CPU; if SC_CLK_TCK differs compute accordingly
        import os

        tck = os.sysconf("SC_CLK_TCK")
        info["cpu_ticks"] = 100.0 + (0.5 * tck)
        src.sample_once()
        busy = world.get_state("busy")
        self.assertEqual(len(busy), 1)
        self.assertEqual(busy[0]["pid"], 42)
        self.assertGreaterEqual(busy[0]["cpu"], 20.0)
        self.assertTrue(any(e["type"] == "proc.busy" for e in world.events_since(0)))

        now[0] = 12.0
        info["cpu_ticks"] = 100.0 + (0.5 * tck)  # no delta -> idle
        src.sample_once()
        self.assertEqual(world.get_state("busy"), [])
        self.assertTrue(any(e["type"] == "proc.idle" for e in world.events_since(0)))

        info["state"] = "Z"
        info["cpu_ticks"] = 1.0
        src.sample_once()
        self.assertTrue(any(e["type"] == "proc.exited" for e in world.events_since(0)))
        self.assertTrue(world.source_health()["procs"]["healthy"])

    def test_browser_source_events_and_compact_network(self) -> None:
        class _Client:
            def __init__(self) -> None:
                self.cb = None
                self.pulled = [{"type": "consoleError", "tabId": "t1", "summary": "boom", "message": "x"}]

            def set_callback(self, cb):
                self.cb = cb

            def drain_events(self):
                return list(self.pulled)

        class _Browser:
            def __init__(self) -> None:
                self.event_client = _Client()

        browser = _Browser()
        world = WorldModel(max_events=100, coalesce_ms=0)
        src = BrowserSource(browser, world)
        src.start()
        self.assertEqual(world.source_health()["browser"]["healthy"], True)
        events = world.events_since(0)
        self.assertTrue(any(e["type"] == "browser.consoleError" for e in events))
        # Callback path with tab created + network filtering + password redaction
        browser.event_client.cb(
            {"type": "navigation", "tabId": "t2", "tab": {"id": "t2", "title": "Home", "url": "https://a"}, "url": "https://a", "summary": "nav"}
        )
        browser.event_client.cb(
            {"type": "responseError", "tabId": "t2", "status": 500, "url": "https://a/x", "headers": {"secret": "x"}, "body": "raw", "summary": "HTTP 500"}
        )
        browser.event_client.cb({"type": "mutation", "tabId": "t2", "role": "password", "value": "pw", "summary": "dom"})
        evs = world.events_since(0)
        resp = [e for e in evs if e["type"] == "browser.responseError"][-1]
        self.assertNotIn("headers", resp)
        self.assertNotIn("body", resp)
        self.assertEqual(resp["status"], 500)
        mut = [e for e in evs if e["type"] == "browser.mutation"][-1]
        self.assertEqual(mut["value"], "<redacted>")
        tabs = world.get_state("browser")["tabs"]
        self.assertEqual(tabs[-1]["id"], "t2")
        browser.event_client.cb({"type": "tabClosed", "tabId": "t2", "summary": "closed"})
        tabs2 = world.get_state("browser")["tabs"]
        self.assertNotIn("t2", [t["id"] for t in tabs2])

    def test_dbus_source_system_updates(self) -> None:
        world = WorldModel(max_events=100, coalesce_ms=0)
        src = DbusSource(world)

        class _Params:
            def __init__(self, val) -> None:
                self.val = val

            def unpack(self):
                return self.val

        src._on_system("org.freedesktop.login1.Manager", "PrepareForSleep", _Params([True]))
        self.assertTrue(world.get_state("system")["sleeping"])
        self.assertTrue(any(e["type"] == "system.sleep" for e in world.events_since(0)))
        src._on_system("org.freedesktop.login1.Manager", "SessionLock", _Params([]))
        self.assertTrue(world.get_state("system")["locked"])
        src._on_system("org.freedesktop.login1.Manager", "SessionUnlock", _Params([]))
        self.assertFalse(world.get_state("system")["locked"])
        src._on_system("org.freedesktop.NetworkManager", "StateChanged", _Params([70]))
        self.assertEqual(world.get_state("system")["networkState"], 70)
        src._on_mpris(":1.2", _Params(["org.mpris.MediaPlayer2.Player", {"PlaybackStatus": "Playing", "Metadata": {}}]))
        mpris = [e for e in world.events_since(0) if e["type"] == "dbus.mpris"]
        self.assertEqual(len(mpris), 1)
        self.assertIn("PlaybackStatus", mpris[0]["keys"])


class TestEngineContextAndWait(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        self.mem = SessionMemory(tmp / "history.jsonl", tmp / "session.json")
        self.provider = _FakeWmProvider()
        self.registry = StableWindowRegistry(tmp / "registry.json")
        self.context = ContextEngine(
            wm_provider=self.provider,
            registration=self.registry,
            start_sources=False,
            settings={"zOrderPolicy": "background", "zOrderSettleMs": 0, "contextMaxEvents": 100},
        )
        self.engine = SkydyveEngine(
            FakeBackend(),
            user_guard=UserPriorityGuard(
                idle_provider=lambda: 9000,
                clock=FakeClock(),
                sleeper=lambda _s: None,
                yield_wait_seconds=0.0,
            ),
            memory=self.mem,
            wm_provider=self.provider,
            registry=self.registry,
            context=self.context,
            settings={"zOrderPolicy": "background", "zOrderSettleMs": 0, "contextMaxEvents": 100},
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_context_tool_bound_explicit_and_unknown(self) -> None:
        self.provider.windows = [
            WmWindow(wm_id="0x1", provider="fake", pid=10, app="code", title="Editor", stack_index=0, focused=True, rect=(0, 0, 800, 600)),
            WmWindow(wm_id="0x2", provider="fake", pid=20, app="gedit", title="Notes", stack_index=1, rect=(0, 0, 800, 600)),
        ]
        wins = [
            WindowInfo(
                id="w1",
                app="code",
                title="Editor",
                pid=10,
                role="frame",
                active=True,
                extents=(0, 0, 800, 600),
                stack_index=0,
                occluded=False,
                focused=True,
                wm_id="0x1",
                wm_provider="fake",
                stack_known=True,
            ),
            WindowInfo(
                id="w2",
                app="gedit",
                title="Notes",
                pid=20,
                role="frame",
                active=False,
                extents=(0, 0, 800, 600),
                stack_index=1,
                occluded=True,
                focused=False,
                wm_id="0x2",
                wm_provider="fake",
                stack_known=True,
            ),
        ]
        with patch("skydyve.tools.list_windows_and_app_count", return_value=(wins, 2)):
            res = self.engine.dispatch("context", {"include": ["focus", "stack"]})
            self.assertTrue(res["ok"])
            self.assertIsNone(res["target"])
            self.assertEqual(res["focused"]["wmId"], "0x1")
            self.assertEqual([w["id"] for w in res["stack"]], ["w1", "w2"])

            unknown = self.engine.dispatch("context", {"window": "missing"})
            self.assertFalse(unknown["ok"] or unknown.get("ok"))
            self.assertTrue(unknown["needsTarget"])

            explicit = self.engine.dispatch("context", {"window": "w2"})
            self.assertTrue(explicit["ok"])
            self.assertEqual(explicit["target"]["id"], "w2")
            self.assertTrue(explicit["target"]["occluded"])

    def test_wait_for_event_and_timeout(self) -> None:
        import skydyve.tools as tools_mod

        no_windows = lambda *a, **k: ([], 0)  # noqa: E731
        with patch.object(tools_mod, "list_windows_and_app_count", side_effect=no_windows):
            start_cursor = int(self.context.world.seq)

            def publish_later() -> None:
                time.sleep(0.08)
                self.context.publish("wm", "wm.restack", {"summary": "restacked"})

            t = threading.Thread(target=publish_later, daemon=True)
            t.start()
            res = self.engine.dispatch("wait_for", {"event": "wm.restack", "timeout": 1.5, "since": start_cursor})
            t.join(timeout=1.0)
            self.assertTrue(res["ok"])
            self.assertTrue(res["matched"])
            self.assertGreaterEqual(res["cursor"], start_cursor + 1)

            # Already-seen event since cursor is matched immediately
            again = self.engine.dispatch("wait_for", {"event": "wm.restack", "timeout": 0.5, "since": start_cursor})
            self.assertTrue(again["ok"])

            # Timeout
            t0 = time.monotonic()
            timeout = self.engine.dispatch("wait_for", {"event": "never.happens", "timeout": 0.15})
            self.assertFalse(timeout["ok"])
            self.assertFalse(timeout["matched"])
            self.assertLess(time.monotonic() - t0, 1.0)

    def test_engine_status_has_context(self) -> None:
        import skydyve.tools as tools_mod

        with patch.object(tools_mod, "list_windows_and_app_count", return_value=([], 0)):
            st = self.engine.dispatch("status", {})
        self.assertIn("context", st)
        self.assertIn("cursor", st["context"])
        self.assertIn("health", st["context"])
        self.assertIn("lagMs", st["context"])


if __name__ == "__main__":
    unittest.main()
