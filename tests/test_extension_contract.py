"""Unit tests for the GNOME Shell bridge extension contract and installer wiring."""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from skydyve import installer
from skydyve.wm.gnome_bridge import BRIDGE_BUS_NAME, BRIDGE_OBJECT_PATH, BRIDGE_UUID, GnomeBridgeProvider


def _cp(returncode: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


class TestExtensionContract(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(__file__).resolve().parent.parent
        self.ext_dir = self.root / "skydyve" / "extension" / "skydyve-bridge@mo3-labs"
        self.metadata = json.loads((self.ext_dir / "metadata.json").read_text(encoding="utf-8"))
        self.js = (self.ext_dir / "extension.js").read_text(encoding="utf-8")

    def test_metadata_matches_provider_contract(self) -> None:
        self.assertEqual(self.metadata["uuid"], BRIDGE_UUID)
        self.assertEqual(BRIDGE_UUID, "skydyve-bridge@mo3-labs")
        self.assertEqual(BRIDGE_BUS_NAME, "org.skydyve.Shell")
        self.assertEqual(BRIDGE_OBJECT_PATH, "/org/skydyve/Shell")
        versions = self.metadata["shell-version"]
        for v in ("45", "46", "47", "48", "49", "50"):
            self.assertIn(v, versions)
        self.assertEqual(self.metadata["session-modes"], ["user"])
        self.assertTrue(self.metadata["description"])
        self.assertGreaterEqual(int(self.metadata["version"]), 3)

    def test_dbus_interface_surface_present(self) -> None:
        for method in (
            "ListWindows",
            "Lower",
            "RestoreFocus",
            "FocusNoRaise",
            "ArmBackgroundLaunch",
            "WatchBelow",
            "ReleaseBelow",
            "Cancel",
        ):
            self.assertIn(f'<method name="{method}"', self.js)
        for signal in ("Created", "Closed", "FocusChanged", "Restacked", "TitleChanged", "DemandsAttention"):
            self.assertIn(f'<signal name="{signal}"', self.js)
        self.assertIn('interface name="org.skydyve.Shell"', self.js)
        self.assertIn("Gio.DBusExportedObject.wrapJSObject", self.js)
        self.assertIn("Gio.bus_own_name", self.js)
        self.assertIn("Gio.bus_unown_name", self.js)
        self.assertIn("'org.skydyve.Shell'", self.js)
        self.assertIn("export default class SkydyveBridgeExtension extends Extension", self.js)
        # TTL clamping and id validation guard rails
        self.assertIn("MAX_TTL_MS = 5000", self.js)
        self.assertIn("CLAMP_TTL", self.js)
        self.assertIn("VALID_ID", self.js)
        # No session-mode/shell tampering or screen-reader toggling in extension
        self.assertNotIn("ScreenReaderEnabled", self.js)
        self.assertNotIn("bringToFront", self.js)

    def test_extension_js_parses_as_module(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        for fname in ("extension.js", "hud_core.js", "overlay.js"):
            src = (self.ext_dir / fname).read_text(encoding="utf-8")
            proc = subprocess.run(
                [node, "--input-type=module", "--check"],
                input=src,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(proc.returncode, 0, f"{fname}: {proc.stderr}")

    def test_gjs_module_check_if_available(self) -> None:
        gjs = shutil.which("gjs")
        if not gjs:
            self.skipTest("gjs not installed")
        hud_core_uri = (self.ext_dir / "hud_core.js").resolve().as_uri()
        script = (
            f"import * as H from '{hud_core_uri}';\n"
            "if (H.DEFAULT_HUD_OPACITY !== 0.5) throw new Error('opacity');\n"
            "if (H.MARGIN_TOP !== 0 || H.MARGIN_RIGHT !== 0) throw new Error('margins');\n"
            "const hexes = H.getHexLayout(H.HUD_WIDTH);\n"
            "if (hexes.length !== 8) throw new Error('expected 8 hexagons, got ' + hexes.length);\n"
            "const idHex = hexes.find((h) => h.id === 'identity');\n"
            "if (!idHex) throw new Error('missing identity hex');\n"
            "if (Math.abs((idHex.cy - idHex.r) - 1) > 0.5) throw new Error('not flush top');\n"
            "if (Math.abs((idHex.cx + H.HEX_HALF_W) - (H.HUD_WIDTH - 1)) > 0.5) throw new Error('not flush right');\n"
            "// Collapse/expand animation & hit-test checks\n"
            "if (!H.pointInHex(idHex.cx, idHex.cy, idHex.cx, idHex.cy, idHex.r)) throw new Error('center miss');\n"
            "if (H.pointInHex(idHex.cx + idHex.r * 2, idHex.cy, idHex.cx, idHex.cy, idHex.r)) throw new Error('outside hit');\n"
            "if (H.easeInOutCubic(0) !== 0 || H.easeInOutCubic(1) !== 1) throw new Error('easing bounds');\n"
            "const fMid = H.interpolateHexFrame(hexes, 0.5, 0.5);\n"
            "const fCol = H.interpolateHexFrame(hexes, 1.0, 0.5);\n"
            "if (fCol.length !== 8) throw new Error('collapsed frame len');\n"
            "if (fCol[fCol.length - 1].id !== 'identity') throw new Error('anchor not last/top');\n"
            "if (fCol[fCol.length - 1].cx !== idHex.cx || fCol[fCol.length - 1].cy !== idHex.cy) throw new Error('anchor moved');\n"
            "const target0 = fCol.find((h) => h.id === 'target');\n"
            "if (Math.hypot(target0.cx - idHex.cx, target0.cy - idHex.cy) > 30) throw new Error('target not stacked under anchor');\n"
            "if (fMid.length !== 8) throw new Error('mid frame len');\n"
            "const st = H.normalizeHudState({}, {recentLogs: ['a', 'b', 'c', 'd', 'e']});\n"
            "if (st.recentLogs.length !== 4) throw new Error('recentLogs not capped at 4');\n"
            "// Drag position clamp and state normalization\n"
            "const c = H.clampHudPosition(900, 700, {x: 0, y: 0, width: 1000, height: 800}, 400, 300);\n"
            "if (c.x !== 600 || c.y !== 500) throw new Error('clamp max failed: ' + JSON.stringify(c));\n"
            "const c2 = H.clampHudPosition(-20, -10, {x: 10, y: 20, width: 1000, height: 800}, 400, 300);\n"
            "if (c2.x !== 10 || c2.y !== 20) throw new Error('clamp min failed: ' + JSON.stringify(c2));\n"
            "const stPos = H.normalizeHudState({}, {hudX: 42.6, hudY: -8, recentLogs: []});\n"
            "if (stPos.hudX !== 43 || stPos.hudY !== -8) throw new Error('hud pos normalization failed');\n"
            "const stNull = H.normalizeHudState({}, {hudX: null, hudY: '', recentLogs: []});\n"
            "if (stNull.hudX !== null || stNull.hudY !== null) throw new Error('hud null pos failed');\n"
            "// Controls width & interactive target exclusion checks\n"
            "if (!(H.HEX_CONTROLS_W > H.HEX_CONTENT_W && H.HEX_CONTROLS_W < 2 * H.HEX_HALF_W)) throw new Error('HEX_CONTROLS_W bounds');\n"
            "if (H.isInteractiveTarget(null) !== false) throw new Error('null interactive');\n"
            "if (H.isInteractiveTarget({_skydyveInteractive: true}) !== true) throw new Error('direct button');\n"
            "const childOfBtn = {get_parent: () => ({_skydyveInteractive: true, get_parent: () => null})};\n"
            "if (H.isInteractiveTarget(childOfBtn) !== true) throw new Error('child of button');\n"
            "if (H.isInteractiveTarget({_skydyveNoCollapse: true}) !== true) throw new Error('noCollapse container');\n"
            "if (H.isInteractiveTarget({style_class: 'skydyve-hex-btn skydyve-hex-btn-inv'}) !== true) throw new Error('style_class button');\n"
            "class StButton {}\n"
            "if (H.isInteractiveTarget(new StButton()) !== true) throw new Error('StButton ctor');\n"
            "if (H.isInteractiveTarget({style_class: 'skydyve-hex-slot', get_parent: () => null}) !== false) throw new Error('plain slot');\n"
            "const cycA = {style_class: 'skydyve-hex-slot'};\n"
            "const cycB = {style_class: 'skydyve-hex-slot', get_parent: () => cycA};\n"
            "cycA.get_parent = () => cycB;\n"
            "if (H.isInteractiveTarget(cycA) !== false) throw new Error('cyclic parent');\n"
            "print('gjs-hud-core-ok');\n"
        )
        with tempfile.NamedTemporaryFile("w", suffix=".mjs", delete=True) as f:
            f.write(script)
            f.flush()
            proc = subprocess.run([gjs, "-m", f.name], capture_output=True, text=True, timeout=10)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("gjs-hud-core-ok", proc.stdout)

    def test_installer_copies_and_enables_extension(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            calls: list[list[str]] = []

            def fake_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
                calls.append(list(cmd))
                if cmd[:2] == ["gnome-extensions", "enable"]:
                    return _cp(0, stdout="")
                return _cp(0)

            with patch.object(installer, "dbus_bridge_connected", return_value=False), patch.object(
                installer, "gnome_shell_version", return_value="50"
            ):
                res = installer.install_gnome_extension(
                    home_dir=home,
                    source_dir=self.ext_dir,
                    which=lambda name: "/usr/bin/gnome-extensions" if name == "gnome-extensions" else None,
                    runner=fake_runner,
                )
            dest = home / ".local" / "share" / "gnome-shell" / "extensions" / BRIDGE_UUID
            self.assertEqual(Path(res["path"]), dest)
            self.assertTrue((dest / "metadata.json").is_file())
            self.assertTrue((dest / "extension.js").is_file())
            self.assertTrue(res["installed"])
            self.assertTrue(res["enabled"])
            self.assertTrue(res["needsRelogin"])  # enabled but D-Bus owner not present until relogin
            self.assertFalse(res["connected"])
            self.assertEqual(res["uuid"], BRIDGE_UUID)
            self.assertEqual(res["shellVersion"], "50")
            self.assertEqual(calls, [["gnome-extensions", "enable", BRIDGE_UUID]])

            # Second install with live bridge connected -> no relogin needed
            with patch.object(installer, "dbus_bridge_connected", return_value=True), patch.object(
                installer, "gnome_shell_version", return_value="50"
            ):
                res2 = installer.install_gnome_extension(
                    home_dir=home,
                    source_dir=self.ext_dir,
                    which=lambda name: "/usr/bin/gnome-extensions",
                    runner=fake_runner,
                )
            self.assertTrue(res2["connected"])
            self.assertFalse(res2["needsRelogin"])

            # Missing source is reported safely
            missing = installer.install_gnome_extension(
                home_dir=home,
                source_dir=home / "does-not-exist",
                which=lambda name: None,
                runner=fake_runner,
            )
            self.assertFalse(missing["installed"])
            self.assertFalse(missing["enabled"])
            self.assertIn("error", missing)

            # gnome-extensions missing -> installed but not enabled, no relogin claim
            res_no_cli = installer.install_gnome_extension(
                home_dir=home,
                source_dir=self.ext_dir,
                which=lambda name: None,
                runner=fake_runner,
            )
            self.assertTrue(res_no_cli["installed"])
            self.assertFalse(res_no_cli["enabled"])
            self.assertFalse(res_no_cli["needsRelogin"])
            self.assertIn("gnome-extensions", res_no_cli["error"])

    def test_installer_gsettings_fallback_before_shell_reload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            state = {
                "enabled-extensions": ["other@ext"],
                "disabled-extensions": [BRIDGE_UUID],
            }

            def fake_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
                if cmd[:2] == ["gnome-extensions", "enable"]:
                    return _cp(1, stderr=f"Extension “{BRIDGE_UUID}” does not exist")
                if cmd[:2] == ["gnome-extensions", "disable"]:
                    return _cp(1, stderr=f"Extension “{BRIDGE_UUID}” does not exist")
                if cmd[:3] == ["gsettings", "get", "org.gnome.shell"]:
                    key = cmd[3]
                    values = "".join(f"'{item}', " for item in state[key])
                    return _cp(0, stdout=f"[{values.rstrip(', ')}]\n")
                if cmd[:3] == ["gsettings", "set", "org.gnome.shell"]:
                    key, raw = cmd[3], cmd[4]
                    state[key] = installer._parse_gsettings_strv(raw)
                    return _cp(0)
                return _cp(1)

            def fake_which(name: str) -> str | None:
                if name in ("gnome-extensions", "gsettings"):
                    return f"/usr/bin/{name}"
                return None

            with patch.object(installer, "dbus_bridge_connected", return_value=False), patch.object(
                installer, "gnome_shell_version", return_value="50"
            ):
                res = installer.install_gnome_extension(
                    home_dir=home,
                    source_dir=self.ext_dir,
                    which=fake_which,
                    runner=fake_runner,
                )
            self.assertTrue(res["installed"])
            self.assertTrue(res["enabled"])
            self.assertTrue(res["needsRelogin"])
            self.assertNotIn("error", res)
            self.assertIn(BRIDGE_UUID, state["enabled-extensions"])
            self.assertNotIn(BRIDGE_UUID, state["disabled-extensions"])

            res_un = installer.uninstall_gnome_extension(
                home_dir=home,
                which=fake_which,
                runner=fake_runner,
            )
            self.assertTrue(res_un["removed"])
            self.assertNotIn(BRIDGE_UUID, state["enabled-extensions"])

    def test_installer_uninstall_removes_extension(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            calls: list[list[str]] = []

            def fake_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
                calls.append(list(cmd))
                return _cp(0)

            with patch.object(installer, "dbus_bridge_connected", return_value=True), patch.object(
                installer, "gnome_shell_version", return_value="50"
            ):
                installer.install_gnome_extension(
                    home_dir=home,
                    source_dir=self.ext_dir,
                    which=lambda name: "/usr/bin/gnome-extensions",
                    runner=fake_runner,
                )
            dest = installer.gnome_extension_dir(home)
            self.assertTrue(dest.exists())
            res = installer.uninstall_gnome_extension(
                home_dir=home,
                which=lambda name: "/usr/bin/gnome-extensions",
                runner=fake_runner,
            )
            self.assertTrue(res["removed"])
            self.assertTrue(res["disabled"])
            self.assertEqual(res["uuid"], BRIDGE_UUID)
            self.assertFalse(dest.exists())
            self.assertIn(["gnome-extensions", "disable", BRIDGE_UUID], calls)
            # Second uninstall is a safe no-op
            res2 = installer.uninstall_gnome_extension(
                home_dir=home,
                which=lambda name: "/usr/bin/gnome-extensions",
                runner=fake_runner,
            )
            self.assertFalse(res2["removed"])

    def test_gnome_provider_bridge_status_relogin_contract(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ext_dir = Path(tmp) / BRIDGE_UUID
            shutil.copytree(self.ext_dir, ext_dir)
            prov = GnomeBridgeProvider(extension_dir=ext_dir)
            # Installed + enabled but D-Bus name unowned -> needsRelogin
            with patch.object(prov, "enabled", return_value=True), patch.object(
                prov, "hermes_connected", return_value=False
            ):
                st = prov.bridge_status()
                self.assertTrue(st["installed"])
                self.assertTrue(st["enabled"])
                self.assertFalse(st["connected"])
                self.assertTrue(st["needsRelogin"])
                self.assertEqual(st["uuid"], BRIDGE_UUID)
                self.assertEqual(st["shellVersion"], "50")
                self.assertFalse(prov.available())
                self.assertFalse(prov.status()["available"])
                self.assertEqual(prov.status()["provider"], "gnome_bridge")
                self.assertFalse(any(prov.capabilities().values()))

            with patch.object(prov, "enabled", return_value=True), patch.object(
                prov, "hermes_connected", return_value=True
            ):
                st2 = prov.bridge_status()
                self.assertTrue(st2["connected"])
                self.assertFalse(st2["needsRelogin"])
                caps = prov.capabilities()
                self.assertTrue(caps["focus_no_raise"])
                self.assertTrue(caps["stacking"])
                self.assertTrue(caps["lower"])
                self.assertTrue(caps["keep_below"])

            # Installed but disabled -> no relogin hint
            with patch.object(prov, "enabled", return_value=False), patch.object(
                prov, "hermes_connected", return_value=False
            ):
                st3 = prov.bridge_status()
                self.assertTrue(st3["installed"])
                self.assertFalse(st3["enabled"])
                self.assertFalse(st3["needsRelogin"])

    def test_check_dependencies_reports_extension_fields(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            ext_dir = home / ".local" / "share" / "gnome-shell" / "extensions" / BRIDGE_UUID
            shutil.copytree(self.ext_dir, ext_dir)
            fake_wm = {
                "provider": "gnome_bridge",
                "available": False,
                "connected": False,
                "stackKnown": False,
                "capabilities": {},
                "bridge": {
                    "installed": True,
                    "enabled": True,
                    "connected": False,
                    "needsRelogin": True,
                    "uuid": BRIDGE_UUID,
                    "shellVersion": "50",
                },
            }
            with patch("pathlib.Path.home", return_value=home), patch(
                "skydyve.wm.detect_provider"
            ) as mock_detect, patch.object(installer, "detect_session_type", return_value="wayland"), patch.object(
                installer, "dbus_bridge_connected", return_value=False
            ), patch.object(installer, "check_mcp_setup", return_value={"missing": [], "configured": []}):
                mock_detect.return_value.status.return_value = fake_wm
                deps = installer.check_dependencies()
            self.assertIn("extension", deps)
            # Find the extension report either top-level or nested under dependencies
            ext = deps.get("extension") or (deps.get("dependencies") or {}).get("extension")
            self.assertIsNotNone(ext)
            self.assertTrue(ext["installed"])
            self.assertTrue(ext.get("enabled"))
            self.assertTrue(ext.get("needsRelogin"))
            self.assertEqual(ext.get("uuid"), BRIDGE_UUID)
            self.assertIn("wm", deps)
            self.assertTrue(deps.get("needsRelogin") or (deps.get("dependencies") or {}).get("needsRelogin"))


if __name__ == "__main__":
    unittest.main()
