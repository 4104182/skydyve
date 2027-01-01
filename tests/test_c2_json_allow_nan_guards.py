"""C2 AST regression guard: enforce allow_nan=False on all non-test json.dump/json.dumps calls."""
from __future__ import annotations

import ast
from pathlib import Path
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent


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


class TestC2JsonAllowNanGuards(unittest.TestCase):
    def test_no_json_dump_without_allow_nan_false(self) -> None:
        violations: list[str] = []
        for path in sorted(REPO_ROOT.rglob("*.py")):
            if ".git" in path.parts or "tests" in path.parts or path.name.startswith("test_") or path.name == "conftest.py":
                continue
            rel = path.relative_to(REPO_ROOT).as_posix()
            tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"), filename=rel)
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                name = _call_name(node.func)
                if name not in ("json.dump", "json.dumps"):
                    continue
                kw = {k.arg: k.value for k in node.keywords if k.arg is not None}
                val = kw.get("allow_nan")
                if not (isinstance(val, ast.Constant) and val.value is False):
                    violations.append(f"{rel}:{node.lineno}: {name} missing allow_nan=False")
        self.assertEqual(violations, [], "json.dump(s) allow_nan=False violations:\n" + "\n".join(violations))


if __name__ == "__main__":
    unittest.main()
