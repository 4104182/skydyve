"""Regression tests for _reject_json_constant in C2-hardened modules."""
import json
import unittest

from skydyve import __main__ as cli_main
from skydyve import browser_cdp, mcp_server, voice, voice_bridge


MODULES = (voice_bridge, voice, browser_cdp, cli_main, mcp_server)


class TestC2JsonParseConstant(unittest.TestCase):
    def test_reject_json_constant_rejects_non_finite_values(self):
        for mod in MODULES:
            with self.subTest(module=mod.__name__):
                for bad in ("NaN", "Infinity", "-Infinity"):
                    with self.assertRaises(ValueError):
                        json.loads(bad, parse_constant=mod._reject_json_constant)

    def test_reject_json_constant_allows_finite_json(self):
        for mod in MODULES:
            with self.subTest(module=mod.__name__):
                parsed = json.loads('{"ok": true, "n": 42}', parse_constant=mod._reject_json_constant)
                self.assertEqual(parsed, {"ok": True, "n": 42})


if __name__ == "__main__":
    unittest.main()
