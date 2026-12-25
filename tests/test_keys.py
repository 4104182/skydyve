"""Unit tests for key combo parsing and keysym resolution."""

from __future__ import annotations

import unittest

from skydyve.backends.keys import (
    char_to_keysym,
    parse_key_combo,
    resolve_keysym,
    to_xdotool_combo,
)


class TestKeys(unittest.TestCase):
    def test_parse_key_combo(self) -> None:
        self.assertEqual(parse_key_combo("Control+Shift+T"), (["Control_L", "Shift_L"], "T"))
        self.assertEqual(parse_key_combo("Enter"), ([], "Return"))
        self.assertEqual(parse_key_combo("Alt+Tab"), (["Alt_L"], "Tab"))
        self.assertEqual(parse_key_combo("Super"), ([], "Super_L"))
        self.assertEqual(parse_key_combo("Control++"), (["Control_L"], "plus"))
        self.assertEqual(parse_key_combo("ArrowDown"), ([], "Down"))

    def test_resolve_keysym_and_unicode(self) -> None:
        self.assertEqual(resolve_keysym("Return"), 0xFF0D)
        self.assertEqual(resolve_keysym("Escape"), 0xFF1B)
        self.assertEqual(resolve_keysym("Control"), 0xFFE3)
        self.assertEqual(char_to_keysym("\n"), 0xFF0D)
        self.assertEqual(char_to_keysym("\t"), 0xFF09)
        self.assertEqual(char_to_keysym("a"), ord("a"))
        self.assertEqual(char_to_keysym("é"), 0x00E9)

    def test_to_xdotool_combo(self) -> None:
        self.assertEqual(to_xdotool_combo("Control+Shift+T"), "ctrl+shift+T")
        self.assertEqual(to_xdotool_combo("Alt+Tab"), "alt+Tab")
        self.assertEqual(to_xdotool_combo("Super"), "super")


if __name__ == "__main__":
    unittest.main()
