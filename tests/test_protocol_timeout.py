"""Regression tests for safe numeric timeout parsing in compute_tool_timeout."""

from __future__ import annotations

import math
import unittest

from skydyve.protocol import compute_tool_timeout


class TestProtocolTimeout(unittest.TestCase):
    def test_valid_timeouts(self) -> None:
        self.assertEqual(compute_tool_timeout("status", {}), 60.0)
        self.assertEqual(compute_tool_timeout("handoff", {}), 315.0)
        self.assertEqual(compute_tool_timeout("handoff", {"timeout": 600}), 615.0)
        self.assertEqual(compute_tool_timeout("wait_for", {"timeout": 90}), 105.0)
        self.assertEqual(
            compute_tool_timeout("voice", {"action": "listen", "timeout": 10, "maxDuration": 40}),
            70.0,
        )

    def test_invalid_bool_and_nonfinite_values_fall_back(self) -> None:
        for bad in (None, "abc", True, False, float("nan"), float("inf"), float("-inf")):
            with self.subTest(bad=bad):
                self.assertEqual(compute_tool_timeout("handoff", {"timeout": bad}), 315.0)
                self.assertEqual(compute_tool_timeout("wait_for", {"timeout": bad}), 60.0)
                self.assertEqual(
                    compute_tool_timeout("voice", {"action": "listen", "timeout": bad, "maxDuration": bad}),
                    60.0,
                )
                self.assertEqual(compute_tool_timeout("voice", {"action": "wait", "timeout": bad}), 60.0)
                self.assertEqual(compute_tool_timeout("voice", {"action": "calibrate", "duration": bad}), 60.0)
                delay_timeout = compute_tool_timeout("type", {"text": "abc", "delayMs": bad})
                self.assertTrue(math.isfinite(delay_timeout))

    def test_negative_timeout_clamped(self) -> None:
        self.assertEqual(compute_tool_timeout("handoff", {"timeout": -10}), 60.0)
        self.assertEqual(
            compute_tool_timeout("run_steps", {"steps": [{"tool": "wait_for", "args": {"timeout": "bad"}}]}),
            145.0,
        )


if __name__ == "__main__":
    unittest.main()
