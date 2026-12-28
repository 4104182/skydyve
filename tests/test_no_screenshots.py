"""Surface tests: screenshots removed from the agent surface, human-only debug retained."""

from __future__ import annotations

import contextlib
import io
import re
import unittest
from pathlib import Path

from skydyve import __main__ as cli
from skydyve import mcp_server
from skydyve.tools import TOOL_SCHEMAS, SkydyveEngine


class TestNoScreenshots(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(__file__).resolve().parent.parent
        self.schemas = {s["name"]: s for s in TOOL_SCHEMAS}

    def test_tool_schema_has_no_screenshot_tools(self) -> None:
        names = set(self.schemas)
        self.assertNotIn("screenshot", names)
        self.assertNotIn("screenshot_diff", names)
        self.assertNotIn("screenshotDiff", names)
        for required in ("status", "windows", "launch", "snapshot", "context", "system", "browser", "memory", "voice", "handoff", "actions", "click", "fill", "type", "press"):
            self.assertIn(required, names)
        browser_actions = self.schemas["browser"]["inputSchema"]["properties"]["action"]["enum"]
        self.assertNotIn("screenshot", browser_actions)
        for action in ("dom", "ax", "events"):
            self.assertIn(action, browser_actions)
        # No screenshot/grid/labels flags or properties anywhere in schemas.
        blob = str(TOOL_SCHEMAS).lower()
        self.assertNotIn('"screenshot"', blob)
        self.assertNotIn("--grid", blob)
        self.assertNotIn("--labels", blob)
        # click/fill/type/press expose explicit opt-in raise gating.
        for tool in ("click", "fill", "type", "press"):
            props = self.schemas[tool]["inputSchema"]["properties"]
            self.assertIn("raise", props, tool)

    def test_engine_dispatch_rejects_screenshot_tools(self) -> None:
        for attr in ("_tool_screenshot", "_tool_screenshot_diff"):
            self.assertFalse(hasattr(SkydyveEngine, attr), attr)
        eng = SkydyveEngine.__new__(SkydyveEngine)
        for name in ("screenshot", "screenshot_diff"):
            with self.assertRaises(ValueError):
                SkydyveEngine.dispatch(eng, name, {})

    def test_cli_surface_no_screenshot_commands_but_debug_screenshot_human_only(self) -> None:
        parser = cli._build_parser()
        for argv in (["screenshot"], ["screenshot-diff"], ["browser", "screenshot"]):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit, msg=str(argv)):
                parser.parse_args(argv)
        # grid/labels flags are gone from the agent CLI
        for argv in (["snapshot", "--grid"], ["snapshot", "--labels"], ["click", "--grid"]):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit, msg=str(argv)):
                parser.parse_args(argv)
        # human-only debug screenshot remains parseable
        parsed = parser.parse_args(["debug", "screenshot", "--output", "/tmp/x.png"])
        self.assertEqual(parsed.debug_command, "screenshot")
        self.assertEqual(parsed.output, "/tmp/x.png")

        # New agent-facing CLI commands/flags exist
        ctx = parser.parse_args(["context", "--since", "4", "--include", "stack,events"])
        self.assertEqual(ctx.since, 4)
        sysp = parser.parse_args(["system", "processes", "--limit", "5"])
        self.assertEqual(sysp.action, "processes")
        dom = parser.parse_args(["browser", "dom", "--selector", "input", "--xpath", "//a", "--attrs", "id", "--styles", "display"])
        self.assertEqual(dom.action, "dom")
        ax = parser.parse_args(["browser", "ax", "--interactive-only", "--find", "Submit", "--max-nodes", "5"])
        self.assertEqual(ax.action, "ax")
        ev = parser.parse_args(["browser", "events", "--since", "1.5"])
        self.assertEqual(ev.action, "events")
        click = parser.parse_args(["click", "e1", "--raise"])
        self.assertTrue(click.raise_window)

    def test_mcp_surface_never_returns_image_blocks(self) -> None:
        resp = mcp_server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        names = {t["name"] for t in resp["result"]["tools"]}
        self.assertNotIn("screenshot", names)
        self.assertNotIn("screenshot_diff", names)
        for name in ("context", "system", "browser", "memory", "voice", "windows", "launch"):
            self.assertIn(name, names)

        # Dispatcher returning payloads with image-ish keys/strings still yields text-only content.
        def dispatcher(name: str, args: dict) -> dict:
            if name == "maybe_image":
                return {"ok": True, "image": "iVBORw0KGgo=", "png": "data:image/png;base64,AAAA", "mimeType": "image/png"}
            return {"ok": True, "text": "done", "image": "iVBORw0KGgo="}

        for name, args, proto in (
            ("maybe_image", {}, "2025-03-26"),
            ("snapshot", {}, "2025-03-26"),
            ("context", {}, "2025-03-26"),
        ):
            res = mcp_server.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": name, "arguments": args},
                },
                dispatcher=dispatcher,
                protocol_version=proto,
            )
            content = res["result"]["content"]
            self.assertTrue(content)
            for block in content:
                self.assertNotEqual(block.get("type"), "image")
                self.assertNotEqual(block.get("mimeType"), "image/png")
                self.assertNotIn("type", {k for k in block if block.get(k) == "image"})
        self.assertNotIn('"type": "image"', (self.root / "skydyve" / "mcp_server.py").read_text(encoding="utf-8"))

    def test_no_screen_reader_toggle_or_mic_always_on(self) -> None:
        src_files = list((self.root / "skydyve").rglob("*.py")) + list(
            (self.root / "skydyve" / "extension").rglob("*.js")
        )
        for path in src_files:
            text = path.read_text(encoding="utf-8", errors="replace")
            # tree.py reads the property to report status; it must never write/toggle it.
            if path.name != "tree.py":
                self.assertNotIn("ScreenReaderEnabled", text, f"unexpected ScreenReaderEnabled in {path}")
            self.assertNotRegex(text, r"ScreenReaderEnabled['\"]?\s*[:=]\s*(True|true)")
        # Extension is user-session only and does not expose shell eval/exec or screen capture.
        ext_js = (self.root / "skydyve" / "extension" / "skydyve-bridge@mo3-labs" / "extension.js").read_text(encoding="utf-8")
        meta = (self.root / "skydyve" / "extension" / "skydyve-bridge@mo3-labs" / "metadata.json").read_text(encoding="utf-8")
        self.assertIn('"session-modes": ["user"]', meta)
        for forbidden in ("GLib.shell_parse_argv", "eval(", "captureScreenshot", "Gio.File"):
            self.assertNotIn(forbidden, ext_js)

    def test_browser_manager_internal_screenshot_is_not_agent_exposed(self) -> None:
        # Internal method may remain for human diagnostics, but no tool schema/CLI/MCP exposes it.
        schemas_text = (self.root / "skydyve" / "tools.py").read_text(encoding="utf-8")
        self.assertNotIn('"name": "screenshot"', schemas_text)
        self.assertNotIn("_tool_screenshot", schemas_text)
        main_text = (self.root / "skydyve" / "__main__.py").read_text(encoding="utf-8")
        self.assertNotIn('add_parser("screenshot-diff"', main_text)
        self.assertIsNone(re.search(r'^\s*sub\.add_parser\("screenshot', main_text, re.M))
        # Only the debug subcommand parser is named screenshot.
        matches = re.findall(r'add_parser\("screenshot[^"]*"', main_text)
        self.assertEqual(matches, ['add_parser("screenshot"'])
        self.assertEqual(main_text.count('add_parser("screenshot"'), 1)
        self.assertIn("p_debug_sub.add_parser(\"screenshot\"", main_text)

    def test_docs_hygiene_and_required_agent_guidance(self) -> None:
        docs = {
            "SKILL.md": (self.root / "SKILL.md").read_text(encoding="utf-8"),
            "README.md": (self.root / "README.md").read_text(encoding="utf-8"),
        }
        forbidden = (
            "brow" + "se",
            "reverse-" + "engineer",
            "reverse " + "engineer",
            "sky" + "lin",
        )
        for name, text in docs.items():
            lowered = text.lower()
            self.assertNotRegex(lowered, r"\b" + forbidden[0] + r"\b", name)
            for token in forbidden[1:]:
                self.assertNotIn(token, lowered, name)
            self.assertNotRegex(text, r"skydyve\s+screenshot", name)
            self.assertNotRegex(text, r"browser\s+screenshot", name)
            self.assertNotIn("screenshot_diff", text, name)
            self.assertNotIn("screenshot-diff", text, name)
            self.assertNotIn("--grid", text, name)
            self.assertNotIn("--labels", text, name)
        skill = docs["SKILL.md"]
        for needle in (
            "MCP First, CLI Fallback",
            "Context-First & Background-First Hierarchy",
            "Step 0: MCP Setup & Load Gate",
            "skydyve mcp-setup",
            "Default-on Voice Mode, HUD & User Reminder",
            "Always remind the user",
            "skydyve voice",
            "skydyve hud",
            "org.skydyve.Overlay",
            "needsRelogin",
            "placement",
            "needsTarget",
            "needsForeground",
            "debug",
        ):
            self.assertIn(needle, skill, needle)
        # README advertises the v0.2.0 surface.
        self.assertIn("0.2.0", docs["README.md"])
        self.assertNotIn("skydyve.backends.overlay", docs["README.md"] + skill)


if __name__ == "__main__":
    unittest.main()
