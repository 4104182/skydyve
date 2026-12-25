"""Unit tests for launch accessibility env vars and Chromium/Electron flag injection."""

from __future__ import annotations

import unittest
from pathlib import Path

from skydyve.a11y.tree import is_chromium_or_electron
from skydyve.tools import parse_desktop_exec, prepare_launch_spec


class TestLaunch(unittest.TestCase):
    def test_is_chromium_or_electron(self) -> None:
        self.assertTrue(is_chromium_or_electron("code", "/usr/share/code/code"))
        self.assertTrue(is_chromium_or_electron("Google Chrome"))
        self.assertTrue(is_chromium_or_electron("discord"))
        self.assertTrue(is_chromium_or_electron("slack"))
        self.assertTrue(is_chromium_or_electron("spotify"))
        self.assertTrue(is_chromium_or_electron("obsidian"))
        self.assertFalse(is_chromium_or_electron("tilix", "/usr/bin/tilix"))

    def test_parse_desktop_exec_strips_field_codes(self) -> None:
        self.assertEqual(
            parse_desktop_exec("/usr/bin/google-chrome-stable %U"),
            ["/usr/bin/google-chrome-stable"],
        )
        self.assertEqual(
            parse_desktop_exec("/usr/share/code/code --unity-launch %F"),
            ["/usr/share/code/code", "--unity-launch"],
        )

    def test_prepare_launch_injects_env_and_flag(self) -> None:
        spec = prepare_launch_spec(
            "discord",
            base_env={"PATH": "/usr/bin"},
            desktop_lookup=lambda _name: None,
        )
        self.assertTrue(spec["a11yFlagAdded"])
        self.assertIn("--force-renderer-accessibility", spec["cmd"])
        self.assertEqual(spec["env"]["QT_ACCESSIBILITY"], "1")
        self.assertEqual(spec["env"]["ACCESSIBILITY_ENABLED"], "1")
        self.assertIn("gail", spec["env"]["GTK_MODULES"])
        self.assertIn("atk-bridge", spec["env"]["GTK_MODULES"])

    def test_no_duplicate_flag_and_opt_out(self) -> None:
        spec_dup = prepare_launch_spec(
            "chromium --force-renderer-accessibility",
            base_env={},
            desktop_lookup=lambda _name: None,
        )
        self.assertFalse(spec_dup["a11yFlagAdded"])
        self.assertEqual(spec_dup["cmd"].count("--force-renderer-accessibility"), 1)

        spec_off = prepare_launch_spec(
            "slack",
            no_a11y_flags=True,
            base_env={},
            desktop_lookup=lambda _name: None,
        )
        self.assertFalse(spec_off["a11yFlagAdded"])
        self.assertNotIn("--force-renderer-accessibility", spec_off["cmd"])

    def test_desktop_entry_resolution(self) -> None:
        spec = prepare_launch_spec(
            "code",
            base_env={"GTK_MODULES": "appmenu-gtk-module"},
            desktop_lookup=lambda _name: Path("/usr/share/applications/code.desktop"),
            exec_reader=lambda _p: "/usr/share/code/code --unity-launch %F",
        )
        self.assertEqual(spec["kind"], "desktop")
        self.assertTrue(spec["a11yFlagAdded"])
        self.assertEqual(
            spec["cmd"],
            ["/usr/share/code/code", "--unity-launch", "--force-renderer-accessibility"],
        )
        self.assertEqual(spec["env"]["GTK_MODULES"], "appmenu-gtk-module:gail:atk-bridge")


if __name__ == "__main__":
    unittest.main()
