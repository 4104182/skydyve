"""Unit tests for StableWindowRegistry: stable ids, tombstones, persistence, WM merge."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from skydyve.a11y import tree as tree_mod
from skydyve.a11y.tree import WindowInfo, list_windows_and_app_count
from skydyve.window_registry import StableWindowRegistry
from skydyve.wm.base import WmWindow


class _FakeProvider:
    name = "fake"

    def __init__(self, wins: list[WmWindow]) -> None:
        self.wins = wins

    def available(self) -> bool:
        return True

    def capabilities(self) -> dict[str, bool]:
        return {"list": True, "stacking": True}

    def list_windows(self) -> list[WmWindow]:
        return list(self.wins)

    def status(self) -> dict:
        return {"provider": self.name, "available": True, "connected": True, "stackKnown": True}


class TestWindowRegistry(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "registry.json"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_monotonic_ids_and_reuse_of_matching_window(self) -> None:
        reg = StableWindowRegistry(self.path)
        a = reg.resolve_or_create(provider="x11_ewmh", wm_id="0x1", pid=10, app="a", title="First")
        b = reg.resolve_or_create(provider="x11_ewmh", wm_id="0x2", pid=20, app="b", title="Second")
        self.assertEqual(a.id, "w1")
        self.assertEqual(b.id, "w2")
        again = reg.resolve_or_create(provider="x11_ewmh", wm_id="0x1", title="Renamed")
        self.assertEqual(again.id, "w1")
        self.assertEqual(again.title, "Renamed")
        self.assertEqual(reg.get("w1").title, "Renamed")

        # Resolve by stable sequence when wm id is missing/changed
        by_seq = reg.resolve_or_create(provider="gnome_bridge", stable_seq=77, pid=30, app="c", title="C")
        self.assertEqual(by_seq.id, "w3")
        by_seq_again = reg.resolve_or_create(provider="gnome_bridge", wm_id="99", stable_seq=77)
        self.assertEqual(by_seq_again.id, "w3")
        self.assertEqual(by_seq_again.wm_id, "99")

    def test_tombstones_are_never_reused(self) -> None:
        reg = StableWindowRegistry(self.path)
        first = reg.resolve_or_create(provider="x11_ewmh", wm_id="0x1", pid=10, title="Terminal")
        self.assertEqual(first.id, "w1")
        gone = reg.mark_gone("w1")
        self.assertTrue(gone.tombstone)
        self.assertIsNotNone(gone.closed_at)
        self.assertTrue(reg.is_gone("w1"))
        self.assertEqual(reg.all_records(), [])
        self.assertEqual(len(reg.all_records(include_tombstones=True)), 1)

        # Same wm/pid/title after close gets a fresh id, not w1
        reopened = reg.resolve_or_create(provider="x11_ewmh", wm_id="0x1", pid=10, title="Terminal")
        self.assertEqual(reopened.id, "w2")
        self.assertFalse(reopened.tombstone)
        # Tombstone cannot be overwritten by update
        updated = reg.update("w1", title="changed")
        self.assertEqual(updated.title, "changed")
        self.assertTrue(updated.tombstone)

    def test_persistence_reload_and_corrupt_file(self) -> None:
        reg = StableWindowRegistry(self.path)
        reg.resolve_or_create(provider="x11_ewmh", wm_id="0x1", pid=10, title="A")
        reg.resolve_or_create(provider="x11_ewmh", wm_id="0x2", pid=20, title="B")
        reg.mark_gone("w1")
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(raw["next_id"], 3)
        self.assertEqual(set(raw["records"].keys()), {"w1", "w2"})

        reloaded = StableWindowRegistry(self.path)
        self.assertTrue(reloaded.is_gone("w1"))
        self.assertEqual(reloaded.get("w2").title, "B")
        new = reloaded.resolve_or_create(provider="x11_ewmh", wm_id="0x3", pid=30, title="C")
        self.assertEqual(new.id, "w3")

        # Corrupt JSON is ignored safely and ids restart at w1 (never crash)
        self.path.write_text("{not-json", encoding="utf-8")
        broken = StableWindowRegistry(self.path)
        self.assertEqual(broken.all_records(), [])
        self.assertEqual(broken.resolve_or_create(wm_id="0x9", pid=1, title="X").id, "w1")

    def test_clear_resets_records_but_keeps_id_barrier(self) -> None:
        reg = StableWindowRegistry(self.path)
        reg.resolve_or_create(wm_id="0x1", pid=1, title="A")
        reg.resolve_or_create(wm_id="0x2", pid=2, title="B")
        reg.clear()
        self.assertEqual(reg.all_records(include_tombstones=True), [])
        nxt = reg.resolve_or_create(wm_id="0x3", pid=3, title="C")
        self.assertEqual(nxt.id, "w3")

    def test_merge_with_wm_windows_assigns_stable_ids_and_metadata(self) -> None:
        reg = StableWindowRegistry(self.path)
        atspi_win = WindowInfo(
            id="",
            app="gedit",
            title="Notes - gedit",
            pid=4242,
            role="frame",
            active=False,
            extents=(10, 10, 800, 600),
            atspi_key="4242:frame:notes",
        )
        wm_wins = [
            WmWindow(
                wm_id="0x10",
                provider="x11_ewmh",
                pid=4242,
                app="gedit",
                title="Notes - gedit",
                rect=(10, 10, 800, 600),
                stack_index=0,
                focused=True,
            ),
            WmWindow(
                wm_id="0x20",
                provider="x11_ewmh",
                pid=5555,
                app="baobab",
                title="Disk Usage Analyzer",
                rect=(50, 50, 500, 400),
                stack_index=1,
            ),
        ]
        provider = _FakeProvider(wm_wins)
        with patch.object(tree_mod, "_enumerate_atspi_windows", return_value=([atspi_win], 1)):
            wins, apps = list_windows_and_app_count(provider, reg)
        self.assertEqual(apps, 1)
        self.assertEqual(len(wins), 2)
        by_title = {w.title: w for w in wins}
        gedit = by_title["Notes - gedit"]
        self.assertEqual(gedit.id, "w1")
        self.assertEqual(gedit.wm_id, "0x10")
        self.assertEqual(gedit.wm_provider, "x11_ewmh")
        self.assertEqual(gedit.stack_index, 0)
        self.assertTrue(gedit.focused)
        self.assertFalse(gedit.occluded)
        baobab = by_title["Disk Usage Analyzer"]
        self.assertEqual(baobab.id, "w2")
        self.assertEqual(baobab.stack_index, 1)
        self.assertTrue(baobab.occluded)  # gedit overlaps it above
        self.assertEqual(baobab.stack_known, True)

        # Re-enumerating preserves ids
        with patch.object(tree_mod, "_enumerate_atspi_windows", return_value=([], 0)):
            wins2, _ = list_windows_and_app_count(provider, reg)
        self.assertEqual({w.title: w.id for w in wins2}, {"Notes - gedit": "w1", "Disk Usage Analyzer": "w2"})

        # Closed window tombstoned; a new window gets a new id
        reg.mark_gone("w2")
        wm_wins.pop(1)
        wm_wins.append(WmWindow(wm_id="0x30", provider="x11_ewmh", pid=7777, app="calc", title="Calculator", stack_index=1))
        with patch.object(tree_mod, "_enumerate_atspi_windows", return_value=([], 0)):
            wins3, _ = list_windows_and_app_count(provider, reg)
        self.assertEqual({w.title: w.id for w in wins3}, {"Notes - gedit": "w1", "Calculator": "w3"})


if __name__ == "__main__":
    unittest.main()
