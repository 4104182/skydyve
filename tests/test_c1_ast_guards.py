"""Permanent AST guard tests from C1 static audit."""
import ast
from pathlib import Path
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent

HARDENED_JSON_FILES = (
    "skydyve/installer.py",
    "skydyve/protocol.py",
    "skydyve/config.py",
    "skydyve/daemon.py",
    "skydyve/window_registry.py",
    "skydyve/voice_bridge.py",
    "skydyve/voice.py",
    "skydyve/browser_cdp.py",
    "skydyve/__main__.py",
    "skydyve/mcp_server.py",
    "skydyve/_stt_worker.py",
    "skydyve/acp_client.py",
    "skydyve/memory.py",
    "skydyve/wm/gnome_bridge.py",
    "skydyve/wm/hyprland.py",
    "skydyve/wm/sway.py",
)


def _call_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parts = [node.attr]
        cur = node.value
        while isinstance(cur, ast.Attribute):
            parts.append(cur.attr)
            cur = cur.value
        if isinstance(cur, ast.Name):
            parts.append(cur.id)
        return ".".join(reversed(parts))
    return ""


def _has_kw(node: ast.Call, kw: str) -> bool:
    return any(k.arg == kw for k in node.keywords)


def _active_non_test_py_files():
    return sorted(
        p for p in REPO_ROOT.rglob("*.py")
        if ".git" not in p.parts
        and "tests" not in p.parts
        and not p.name.startswith("test_")
    )


class TestC1AstSecurityGuards(unittest.TestCase):
    def test_no_unbounded_subprocess_http_or_dangerous_calls(self):
        violations = []
        for path in _active_non_test_py_files():
            rel = path.relative_to(REPO_ROOT).as_posix()
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                name = _call_name(node.func)
                short = name.split(".")[-1]

                if name in ("subprocess.run", "subprocess.check_output", "subprocess.check_call"):
                    if not _has_kw(node, "timeout"):
                        violations.append(f"{rel}:{node.lineno}: {name} missing timeout=")

                if short == "urlopen" or (
                    name.startswith("requests.")
                    and name not in (
                        "requests.Session",
                        "requests.adapters",
                        "requests.utils",
                        "requests.exceptions",
                    )
                ):
                    if not _has_kw(node, "timeout"):
                        violations.append(f"{rel}:{node.lineno}: {name} missing timeout=")

                if name in ("eval", "exec", "pickle.load", "pickle.loads", "os.system"):
                    violations.append(f"{rel}:{node.lineno}: forbidden call {name}")

                if name == "yaml.load":
                    safe = any(
                        kw.arg == "Loader" and _call_name(kw.value).endswith(("SafeLoader", "CSafeLoader"))
                        for kw in node.keywords
                    )
                    if not safe:
                        violations.append(f"{rel}:{node.lineno}: unsafe yaml.load without SafeLoader")

                if any(
                    kw.arg == "shell" and isinstance(kw.value, ast.Constant) and kw.value.value is True
                    for kw in node.keywords
                ):
                    violations.append(f"{rel}:{node.lineno}: {name} uses shell=True")

        self.assertEqual(violations, [], "AST guard violations:\n" + "\n".join(violations))

    def test_all_active_py_files_require_json_parse_constant(self):
        violations = []
        for path in _active_non_test_py_files():
            rel = path.relative_to(REPO_ROOT).as_posix()
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                name = _call_name(node.func)
                if name in ("json.loads", "json.load") and not _has_kw(node, "parse_constant"):
                    violations.append(f"{rel}:{node.lineno}: {name} missing parse_constant=")
        self.assertEqual(violations, [], "JSON parse_constant guard violations:\n" + "\n".join(violations))

    def test_wm_providers_reject_non_finite_json_constants(self):
        from types import SimpleNamespace
        from unittest import mock

        from skydyve.wm.base import ProviderError
        from skydyve.wm.hyprland import HyprlandProvider
        from skydyve.wm.sway import SwayProvider

        hypr = HyprlandProvider()
        sway = SwayProvider()
        for bad in ("[NaN]", "[Infinity]", '{"x": -Infinity}'):
            fake = SimpleNamespace(returncode=0, stdout=bad, stderr="")
            with self.subTest(provider="hyprland", stdout=bad):
                with mock.patch.object(hypr, "available", return_value=True), mock.patch(
                    "skydyve.wm.hyprland.subprocess.run", return_value=fake
                ):
                    with self.assertRaises(ProviderError):
                        hypr.list_windows()
            with self.subTest(provider="sway", stdout=bad):
                with mock.patch.object(sway, "available", return_value=True), mock.patch(
                    "skydyve.wm.sway.subprocess.run", return_value=fake
                ):
                    with self.assertRaises(ProviderError):
                        sway.list_windows()


if __name__ == "__main__":
    unittest.main()
