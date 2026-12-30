"""Unit tests for installer MCP config patching, environment.d drop-in, and launcher."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from skydyve.__main__ import _build_parser
from skydyve.installer import (
    build_install_commands,
    check_mcp_setup,
    configure_agents,
    install_a11y_session,
    install_launcher,
    install_missing_dependencies,
    install_skills,
    setup_mcp,
    unconfigure_agents,
    uninstall_a11y_session,
    uninstall_skills,
)


class TestInstaller(unittest.TestCase):
    def test_configure_and_unconfigure_agents_preserves_other_servers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            # Prepare existing agent configs (including all Antigravity MCP config paths)
            (home / ".gemini" / "config").mkdir(parents=True)
            (home / ".gemini" / "antigravity").mkdir(parents=True)
            (home / ".gemini" / "antigravity-ide").mkdir(parents=True)
            (home / ".gemini" / "settings.json").write_text(
                json.dumps({"mcpServers": {"other": {"command": "other", "args": []}}}),
                encoding="utf-8",
            )
            (home / ".gemini" / "config" / "mcp_config.json").write_text(
                json.dumps({"mcpServers": {"existingA": {"command": "a", "args": []}}}),
                encoding="utf-8",
            )
            (home / ".cursor").mkdir(parents=True)
            (home / ".cursor" / "mcp.json").write_text(
                json.dumps({"mcpServers": {"keep": {"command": "keep"}}}),
                encoding="utf-8",
            )
            (home / ".config" / "opencode").mkdir(parents=True)
            (home / ".config" / "opencode" / "opencode.json").write_text(
                json.dumps({"mcp": {"existing": {"type": "local", "command": ["x"]}}}),
                encoding="utf-8",
            )
            (home / ".claude.json").write_text(
                json.dumps({"mcpServers": {"otherClaude": {"command": "c"}}}),
                encoding="utf-8",
            )
            (home / ".codex").mkdir(parents=True)
            (home / ".codex" / "config.toml").write_text(
                '[mcp_servers.existing]\ncommand = "foo"\nargs = ["bar"]\n',
                encoding="utf-8",
            )

            expected_agents = {
                "gemini",
                "antigravity-cli",
                "antigravity",
                "antigravity-ide",
                "claude",
                "cursor",
                "opencode",
                "codex",
            }
            configured = configure_agents("/home/u/.local/bin/skydyve", home_dir=home)
            self.assertEqual(set(configured), expected_agents)

            gemini = json.loads((home / ".gemini" / "settings.json").read_text(encoding="utf-8"))
            self.assertIn("other", gemini["mcpServers"])
            self.assertEqual(gemini["mcpServers"]["skydyve"]["args"], ["mcp"])

            ag_cli = json.loads((home / ".gemini" / "config" / "mcp_config.json").read_text(encoding="utf-8"))
            self.assertIn("existingA", ag_cli["mcpServers"])
            self.assertEqual(ag_cli["mcpServers"]["skydyve"]["command"], "/home/u/.local/bin/skydyve")

            ag_app = json.loads((home / ".gemini" / "antigravity" / "mcp_config.json").read_text(encoding="utf-8"))
            self.assertEqual(ag_app["mcpServers"]["skydyve"]["args"], ["mcp"])

            ag_ide = json.loads((home / ".gemini" / "antigravity-ide" / "mcp_config.json").read_text(encoding="utf-8"))
            self.assertEqual(ag_ide["mcpServers"]["skydyve"]["args"], ["mcp"])

            opencode = json.loads((home / ".config" / "opencode" / "opencode.json").read_text(encoding="utf-8"))
            self.assertIn("existing", opencode["mcp"])
            self.assertTrue(opencode["mcp"]["skydyve"]["enabled"])

            codex = (home / ".codex" / "config.toml").read_text(encoding="utf-8")
            self.assertIn("[mcp_servers.existing]", codex)
            self.assertIn("[mcp_servers.skydyve]", codex)

            removed = unconfigure_agents(home_dir=home)
            self.assertEqual(set(removed), expected_agents)

            gemini_after = json.loads((home / ".gemini" / "settings.json").read_text(encoding="utf-8"))
            self.assertIn("other", gemini_after["mcpServers"])
            self.assertNotIn("skydyve", gemini_after["mcpServers"])

            ag_cli_after = json.loads((home / ".gemini" / "config" / "mcp_config.json").read_text(encoding="utf-8"))
            self.assertIn("existingA", ag_cli_after["mcpServers"])
            self.assertNotIn("skydyve", ag_cli_after["mcpServers"])

            codex_after = (home / ".codex" / "config.toml").read_text(encoding="utf-8")
            self.assertIn("[mcp_servers.existing]", codex_after)
            self.assertNotIn("[mcp_servers.skydyve]", codex_after)

    def test_check_mcp_setup_and_setup_mcp(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / ".gemini" / "config").mkdir(parents=True)
            before = check_mcp_setup(home_dir=home)
            self.assertFalse(before["allConfigured"])
            self.assertIn("antigravity-cli", before["missing"])

            res = setup_mcp(
                home_dir=home,
                bin_dir=home / ".local" / "bin",
                repo_root=Path(__file__).resolve().parent.parent,
            )
            self.assertTrue(res["ok"])
            self.assertTrue(res["reloadRequired"])
            self.assertTrue(res["mcp"]["allConfigured"])
            self.assertIn("antigravity-cli", res["newlyConfigured"])
            self.assertTrue(res["userActionRequired"])
            self.assertTrue((home / ".local" / "bin" / "skydyve").is_file())

            # Second call is idempotent (no newly configured entries)
            res2 = setup_mcp(
                home_dir=home,
                bin_dir=home / ".local" / "bin",
                repo_root=Path(__file__).resolve().parent.parent,
                install_skill_files=False,
            )
            self.assertFalse(res2["reloadRequired"])
            self.assertEqual(res2["newlyConfigured"], [])

    def test_cli_mcp_setup_parser(self) -> None:
        parser = _build_parser()
        ns = parser.parse_args(["mcp-setup", "--check", "--agent", "antigravity-cli", "--no-skills"])
        self.assertEqual(ns.command, "mcp-setup")
        self.assertTrue(ns.check)
        self.assertEqual(ns.agent, ["antigravity-cli"])
        self.assertTrue(ns.no_skills)

    def test_a11y_env_d_install_and_uninstall(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            drop_in = Path(tmp) / "environment.d" / "90-skydyve-a11y.conf"
            res = install_a11y_session(env_d_path=drop_in, apply_live=False)
            self.assertTrue(res["envDWritten"])
            text = drop_in.read_text(encoding="utf-8")
            self.assertIn("QT_ACCESSIBILITY=1", text)
            self.assertIn("ACCESSIBILITY_ENABLED=1", text)
            self.assertIn("GTK_MODULES=gail:atk-bridge", text)

            rm = uninstall_a11y_session(env_d_path=drop_in, apply_live=False)
            self.assertTrue(rm["envDRemoved"])
            self.assertFalse(drop_in.exists())

    def test_install_and_uninstall_skills_globally(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            # Bare home still gets ~/.agents/skills/skydyve/SKILL.md
            bare_installed = install_skills(home_dir=home)
            self.assertEqual(bare_installed, [str(home / ".agents" / "skills" / "skydyve" / "SKILL.md")])

            # Create agent directories and re-install
            for sub in (".gemini", ".claude", ".codex", ".cursor", ".config/opencode"):
                (home / sub).mkdir(parents=True, exist_ok=True)
            installed = install_skills(home_dir=home)
            self.assertEqual(len(installed), 6)
            for p in installed:
                text = Path(p).read_text(encoding="utf-8")
                self.assertIn("Prefer Skydyve MCP tools first", text)
                self.assertIn("CLI Fallback", text)

            removed = uninstall_skills(home_dir=home)
            self.assertEqual(set(removed), set(installed))
            for p in installed:
                self.assertFalse(Path(p).exists())

    def test_install_missing_deps_skips_when_all_present(self) -> None:
        deps = {
            "sessionType": "wayland",
            "required": {
                "gi": True,
                "atspi": True,
                "gdk": True,
                "pil": True,
                "gst": True,
                "pipewiresrc": True,
                "wlClipboard": True,
            },
            "optional": {"tesseractOcr": True},
        }
        calls: list[list[str]] = []
        res = install_missing_dependencies(
            deps,
            runner=lambda cmd: calls.append(cmd),
            which=lambda name: f"/usr/bin/{name}" if name == "apt-get" else None,
        )
        self.assertTrue(res["ok"])
        self.assertFalse(res["needed"])
        self.assertEqual(calls, [])

    def test_install_missing_deps_wayland_installs_only_missing_apt(self) -> None:
        deps = {
            "sessionType": "wayland",
            "required": {
                "gi": True,
                "atspi": True,
                "gdk": True,
                "pil": True,
                "gst": True,
                "pipewiresrc": False,
                "wlClipboard": True,
                "xdotool": False,
                "xclip": False,
            },
            "optional": {"tesseractOcr": False},
        }
        calls: list[list[str]] = []

        class OK:
            returncode = 0

        res = install_missing_dependencies(
            deps,
            runner=lambda cmd: (calls.append(cmd), OK())[1],
            which=lambda name: f"/usr/bin/{name}" if name == "apt-get" else None,
            is_root=False,
        )
        self.assertTrue(res["ok"])
        self.assertTrue(res["needed"])
        self.assertEqual(res["installed"], ["gstreamer1.0-pipewire", "tesseract-ocr"])
        self.assertEqual(
            calls,
            [
                ["sudo", "apt-get", "install", "-y", "gstreamer1.0-pipewire", "tesseract-ocr"],
            ],
        )

    def test_install_missing_deps_apt_update_ppa_error_non_fatal(self) -> None:
        deps = {
            "sessionType": "wayland",
            "required": {
                "gi": True,
                "atspi": True,
                "gdk": True,
                "pil": True,
                "gst": True,
                "pipewiresrc": False,
                "wlClipboard": True,
            },
            "optional": {"tesseractOcr": False},
        }
        calls: list[list[str]] = []

        class Res:
            def __init__(self, rc: int) -> None:
                self.returncode = rc

        # 1st install fails (stale cache), apt-get update exits 100 (broken PPA), retry install succeeds
        outcomes = iter([Res(100), Res(100), Res(0)])
        res = install_missing_dependencies(
            deps,
            runner=lambda cmd: (calls.append(cmd), next(outcomes))[1],
            which=lambda name: f"/usr/bin/{name}" if name == "apt-get" else None,
            is_root=False,
        )
        self.assertTrue(res["ok"])
        self.assertTrue(res["requiredOk"])
        self.assertEqual(res["installed"], ["gstreamer1.0-pipewire", "tesseract-ocr"])
        self.assertIn("third-party repo", res["warning"])
        self.assertEqual(len(calls), 3)

    def test_optional_ocr_failure_does_not_fail_required_ok(self) -> None:
        deps = {
            "sessionType": "wayland",
            "required": {
                "gi": True,
                "atspi": True,
                "gdk": True,
                "pil": True,
                "gst": True,
                "pipewiresrc": True,
                "wlClipboard": True,
            },
            "optional": {"tesseractOcr": False},
        }

        class Fail:
            returncode = 100

        res = install_missing_dependencies(
            deps,
            runner=lambda _cmd: Fail(),
            which=lambda name: f"/usr/bin/{name}" if name == "apt-get" else None,
            is_root=False,
        )
        self.assertTrue(res["ok"])
        self.assertTrue(res["requiredOk"])
        self.assertFalse(res["optionalOk"])
        self.assertIn("warning", res)
        self.assertIn("tesseract-ocr", res["warning"])

    def test_install_missing_deps_x11_dnf_and_no_ocr(self) -> None:
        deps = {
            "sessionType": "x11",
            "required": {
                "gi": True,
                "atspi": True,
                "gdk": True,
                "pil": True,
                "xdotool": False,
                "xclip": False,
                "wmctrl": True,
                "import": True,
            },
            "optional": {"tesseractOcr": False},
        }
        calls: list[list[str]] = []

        class OK:
            returncode = 0

        res = install_missing_dependencies(
            deps,
            include_ocr=False,
            runner=lambda cmd: (calls.append(cmd), OK())[1],
            which=lambda name: f"/usr/bin/{name}" if name == "dnf" else None,
            is_root=True,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["installed"], ["xclip", "xdotool"])
        self.assertEqual(calls, [["dnf", "install", "-y", "xclip", "xdotool"]])

    def test_install_missing_deps_handles_unsupported_pkg_mgr_and_failure(self) -> None:
        deps = {
            "sessionType": "wayland",
            "required": {"gi": False, "atspi": True, "gdk": True, "pil": True, "gst": True, "pipewiresrc": True, "wlClipboard": True},
            "optional": {"tesseractOcr": True},
        }
        res_none = install_missing_dependencies(deps, which=lambda _n: None)
        self.assertFalse(res_none["ok"])
        self.assertTrue(res_none["needed"])
        self.assertIsNone(res_none["packageManager"])

        class Fail:
            returncode = 100

        res_fail = install_missing_dependencies(
            deps,
            runner=lambda _cmd: Fail(),
            which=lambda name: f"/usr/bin/{name}" if name == "apt-get" else None,
        )
        self.assertFalse(res_fail["ok"])
        self.assertIn("exit code 100", res_fail["error"])

    def test_install_missing_deps_workspace_optional_and_opt_out(self) -> None:
        deps = {
            "sessionType": "wayland",
            "required": {
                "gi": True,
                "atspi": True,
                "gdk": True,
                "pil": True,
                "gst": True,
                "pipewiresrc": True,
                "wlClipboard": True,
                "xdotool": False,
                "wmctrl": True,
                "xclip": False,
                "import": True,
            },
            "optional": {
                "tesseractOcr": True,
                "xvfb": False,
                "openbox": False,
            },
        }
        calls: list[list[str]] = []

        class OK:
            returncode = 0

        res = install_missing_dependencies(
            deps,
            runner=lambda cmd: (calls.append(cmd), OK())[1],
            which=lambda name: f"/usr/bin/{name}" if name == "apt-get" else None,
            is_root=False,
        )
        self.assertTrue(res["ok"])
        self.assertTrue(res["requiredOk"])
        self.assertEqual(res["installed"], ["openbox", "xclip", "xdotool", "xvfb"])

        # Opt-out skips workspace packages completely
        calls.clear()
        skipped = install_missing_dependencies(
            deps,
            include_workspace=False,
            runner=lambda cmd: (calls.append(cmd), OK())[1],
            which=lambda name: f"/usr/bin/{name}" if name == "apt-get" else None,
            is_root=False,
        )
        self.assertFalse(skipped["needed"])
        self.assertEqual(calls, [])

        # Failure of optional workspace packages never fails requiredOk
        class Fail:
            returncode = 100

        failed = install_missing_dependencies(
            deps,
            runner=lambda _cmd: Fail(),
            which=lambda name: f"/usr/bin/{name}" if name == "apt-get" else None,
            is_root=False,
        )
        self.assertTrue(failed["ok"])
        self.assertTrue(failed["requiredOk"])
        self.assertFalse(failed["optionalOk"])
        self.assertIn("warning", failed)

    def test_cli_install_parses_no_deps_and_no_ocr_deps(self) -> None:
        parser = _build_parser()
        ns = parser.parse_args(
            [
                "install",
                "-y",
                "--non-interactive",
                "--no-deps",
                "--no-ocr-deps",
                "--no-workspace-deps",
                "--no-uinput",
                "--no-skills",
            ]
        )
        self.assertTrue(ns.yes)
        self.assertTrue(ns.non_interactive)
        self.assertTrue(ns.no_deps)
        self.assertTrue(ns.no_ocr_deps)
        self.assertTrue(ns.no_workspace_deps)
        self.assertTrue(ns.no_uinput)
        self.assertTrue(ns.no_skills)

    def test_build_install_commands_non_interactive_uses_sudo_n(self) -> None:
        cmds = build_install_commands("apt-get", ["python3-gi"], is_root=False, non_interactive=True)
        self.assertEqual(
            cmds,
            [
                ["sudo", "-n", "apt-get", "update"],
                ["sudo", "-n", "apt-get", "install", "-y", "python3-gi"],
            ],
        )

    def test_install_sh_syntax_and_isolated_run(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        script = repo_root / "install.sh"
        self.assertTrue(script.is_file())
        self.assertTrue(os.access(script, os.X_OK))

        syntax = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True, timeout=10)
        self.assertEqual(syntax.returncode, 0, syntax.stderr)

        help_res = subprocess.run([str(script), "--help"], capture_output=True, text=True, timeout=10)
        self.assertEqual(help_res.returncode, 0, help_res.stderr)
        self.assertIn("--non-interactive", help_res.stdout)
        self.assertIn("--no-uinput", help_res.stdout)
        self.assertIn("--no-workspace-deps", help_res.stdout)

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            env = {
                "HOME": str(home),
                "PATH": "/usr/local/bin:/usr/bin:/bin",
                "XDG_CONFIG_HOME": str(home / ".config"),
                "XDG_DATA_HOME": str(home / ".local" / "share"),
                "XDG_RUNTIME_DIR": str(home / "run"),
            }
            res = subprocess.run(
                [str(script), "-y", "--non-interactive", "--no-deps", "--no-voice-deps", "--no-a11y", "--no-pair"],
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(res.returncode, 0, f"stdout={res.stdout}\nstderr={res.stderr}")

            launcher = home / ".local" / "bin" / "skydyve"
            self.assertTrue(launcher.is_file())
            self.assertTrue(os.access(launcher, os.X_OK))

            ver = subprocess.run([str(launcher), "version"], env=env, capture_output=True, text=True, timeout=10)
            self.assertEqual(ver.returncode, 0, ver.stderr)
            self.assertIn("skydyve 0.2.0", ver.stdout)

            self.assertTrue((home / ".agents" / "skills" / "skydyve" / "SKILL.md").is_file())
            profile = home / ".profile"
            self.assertTrue(profile.is_file())
            self.assertIn(".local/bin", profile.read_text(encoding="utf-8"))

            # Simulate `curl | bash -s -- -y` remote install from a local git URL
            piped_home = home / "piped"
            piped_app = piped_home / "app"
            piped_env = {
                "HOME": str(piped_home),
                "PATH": "/usr/local/bin:/usr/bin:/bin",
                "XDG_CONFIG_HOME": str(piped_home / ".config"),
                "XDG_DATA_HOME": str(piped_home / ".local" / "share"),
                "XDG_RUNTIME_DIR": str(piped_home / "run"),
            }
            script_text = script.read_text(encoding="utf-8")
            piped = subprocess.run(
                [
                    "bash",
                    "-s",
                    "--",
                    "-y",
                    "--non-interactive",
                    "--no-deps",
                    "--no-voice-deps",
                    "--no-a11y",
                    "--no-pair",
                    "--dir",
                    str(piped_app),
                    "--repo",
                    f"file://{repo_root}",
                ],
                input=script_text,
                env=piped_env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(piped.returncode, 0, f"stdout={piped.stdout}\nstderr={piped.stderr}")
            self.assertTrue((piped_app / "skydyve" / "__main__.py").is_file())
            self.assertTrue((piped_home / ".local" / "bin" / "skydyve").is_file())
            self.assertTrue((piped_home / ".agents" / "skills" / "skydyve" / "SKILL.md").is_file())

    def test_bw_hex_logo_and_desktop_install_uninstall(self) -> None:
        import re
        from PIL import Image
        from skydyve.installer import install_logo_and_desktop, logo_source_path, uninstall_logo_and_desktop

        svg_text = logo_source_path().read_text(encoding="utf-8")
        # 6 separated triangular facets, ZERO gradients, strictly #000000 and #ffffff only
        facets = re.findall(r'<polygon id="facet-\d+"', svg_text)
        self.assertEqual(len(facets), 6)
        self.assertNotIn("linearGradient", svg_text)
        self.assertNotIn("radialGradient", svg_text)
        colors = {hx.lower() for hx in re.findall(r"#([0-9a-fA-F]{6})", svg_text)}
        self.assertEqual(colors, {"000000", "ffffff"})

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            res = install_logo_and_desktop(
                home_dir=home,
                launcher_path=home / ".local" / "bin" / "skydyve",
                which=lambda _n: None,
            )
            self.assertTrue(res["installed"])
            self.assertTrue(Path(res["svgPath"]).is_file())
            self.assertTrue(Path(res["desktopPath"]).is_file())
            self.assertIn("Icon=skydyve", Path(res["desktopPath"]).read_text(encoding="utf-8"))
            # Verify PNG pixels are strictly pure B&W (zero gray shades or color!)
            png_path = home / ".local" / "share" / "icons" / "hicolor" / "128x128" / "apps" / "skydyve.png"
            img = Image.open(png_path).convert("RGBA")
            unique_rgb = {(r, g, b) for r, g, b, a in img.getdata() if a > 0}
            self.assertTrue(unique_rgb.issubset({(0, 0, 0), (255, 255, 255)}), f"non-B&W pixels: {unique_rgb}")
            rm = uninstall_logo_and_desktop(home_dir=home)
            self.assertTrue(len(rm["removed"]) >= 2)
            self.assertFalse(Path(res["desktopPath"]).exists())

    def test_rotating_daemon_log_identifies_skydyve_pid(self) -> None:
        from skydyve.config import configure_logging

        with tempfile.TemporaryDirectory() as tmp:
            log_file = Path(tmp) / "daemon.log"
            logger = configure_logging(log_file)
            logger.info("daemon online probe")
            for h in list(logger.handlers):
                h.flush()
            text = log_file.read_text(encoding="utf-8")
            self.assertIn("[Skydyve pid=", text)
            self.assertIn("daemon online probe", text)

    def test_tui_install_and_uninstall_confirmation(self) -> None:
        import io
        from skydyve.tui import InstallTUI, UninstallTUI

        out = io.StringIO()
        inst = InstallTUI(stream=out)
        inst.update("deps", "done", "ready")
        inst.render_summary({"launcher": "/tmp/skydyve", "configuredAgents": ["gemini"]})
        self.assertIn("SKYDYVE", out.getvalue())

        # Empty / 'n' cancels; 'y' confirms.
        u_out = io.StringIO()
        ui_no = UninstallTUI(stream=u_out)
        self.assertFalse(ui_no.confirm(in_stream=io.StringIO("\n")))
        ui_yes = UninstallTUI(stream=u_out)
        self.assertTrue(ui_yes.confirm(in_stream=io.StringIO("y\n")))
        self.assertIn("UNINSTALL", u_out.getvalue())

    def test_install_launcher_executable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = Path(tmp) / "bin"
            launcher = install_launcher(bin_dir=bin_dir, repo_root=Path("/tmp/fake-skydyve"))
            self.assertTrue(launcher.exists())
            self.assertTrue(os.access(launcher, os.X_OK))
            self.assertIn("from skydyve.__main__ import main", launcher.read_text(encoding="utf-8"))

    def test_voice_module_packaged_and_machine_aware_deps(self) -> None:
        from skydyve.installer import ensure_neural_tts, missing_package_list

        # Machine lacking voice audio + fallback TTS gets only those packages across apt/dnf/pacman
        deps_missing = {
            "sessionType": "wayland",
            "required": {"gi": True, "atspi": True, "gdk": True, "pil": True, "gst": True, "pipewiresrc": True, "wlClipboard": True},
            "optional": {"tesseractOcr": True, "xvfb": True, "openbox": True, "voiceRecorder": False, "voicePlayer": False, "voiceFallbackTts": False},
        }
        self.assertEqual(missing_package_list(deps_missing, "apt-get"), ["espeak-ng", "ffmpeg", "pipewire-bin"])
        self.assertEqual(missing_package_list(deps_missing, "dnf"), ["espeak-ng", "ffmpeg-free", "pipewire-utils"])
        self.assertEqual(missing_package_list(deps_missing, "pacman"), ["espeak-ng", "ffmpeg", "pipewire"])
        self.assertEqual(missing_package_list(deps_missing, "apt-get", include_voice=False), [])

        # Machine already having voice packages gets zero redundant installs
        deps_full = {
            "sessionType": "wayland",
            "required": dict(deps_missing["required"]),
            "optional": {"tesseractOcr": True, "xvfb": True, "openbox": True, "voiceRecorder": True, "voicePlayer": True, "voiceFallbackTts": True},
        }
        self.assertEqual(missing_package_list(deps_full, "apt-get"), [])

        # ensure_neural_tts is a no-op when runnable edge-tts already exists
        noop = ensure_neural_tts(
            which=lambda b: "/usr/bin/edge-tts" if b == "edge-tts" else None,
            runner=lambda cmd, **_k: subprocess.CompletedProcess(cmd, 0),
        )
        self.assertTrue(noop["ok"])
        self.assertFalse(noop["needed"])

        # ensure_neural_tts falls back to isolated venv when neither uv nor pipx is present
        with tempfile.TemporaryDirectory() as tmp:
            vdir = Path(tmp) / "voice-venv"
            bdir = Path(tmp) / "bin"
            (vdir / "bin").mkdir(parents=True, exist_ok=True)
            (vdir / "bin" / "edge-tts").write_text("#!/bin/sh\n", encoding="utf-8")
            (vdir / "bin" / "edge-tts").chmod(0o755)
            cmds: list[list[str]] = []

            def fake_venv_run(cmd, **_k):
                cmds.append(list(cmd))
                if cmd[-1] == "--version":
                    return subprocess.CompletedProcess(cmd, 1)
                return subprocess.CompletedProcess(cmd, 0)

            res_venv = ensure_neural_tts(which=lambda _b: None, runner=fake_venv_run, venv_dir=vdir, bin_dir=bdir)
            self.assertTrue(res_venv["ok"])
            self.assertTrue(res_venv["needed"])
            self.assertEqual(res_venv["method"], "venv")
            self.assertTrue((bdir / "edge-tts").is_symlink())
            self.assertTrue(any("-m" in c and "venv" in c for c in cmds))

        # pyproject.toml bundles assets and GNOME bridge/HUD extension
        repo_root = Path(__file__).resolve().parent.parent
        pyproj = (repo_root / "pyproject.toml").read_text(encoding="utf-8")
        self.assertIn("[tool.setuptools.package-data]", pyproj)
        self.assertIn("assets/*", pyproj)
        self.assertIn("extension/skydyve-bridge@mo3-labs/*", pyproj)
        self.assertIn('voice = ["edge-tts>=7.0", "faster-whisper>=1.0", "piper-tts>=1.2"]', pyproj)

        help_res = subprocess.run(["bash", str(repo_root / "install.sh"), "--help"], capture_output=True, text=True, timeout=10)
        self.assertEqual(help_res.returncode, 0)
        self.assertIn("--no-voice-deps", help_res.stdout)

    def test_ensure_local_stt_existing_and_uv_and_venv_fallback(self) -> None:
        from skydyve.installer import ensure_local_stt

        # Existing CLI engine -> needed=False
        already = ensure_local_stt(
            which=lambda b: "/usr/bin/whisper-cli" if b == "whisper-cli" else None,
            runner=lambda cmd, **_k: subprocess.CompletedProcess(cmd, 0),
        )
        self.assertTrue(already["ok"])
        self.assertFalse(already["needed"])
        self.assertEqual(already["engine"], "whisper-cli")

        # Missing everywhere + uv present -> installs faster-whisper into isolated voice-venv via uv
        with tempfile.TemporaryDirectory() as tmp:
            vdir = Path(tmp) / "voice-venv"
            cmds: list[list[str]] = []

            def fake_uv_run(cmd, **_k):
                cmds.append(list(cmd))
                return subprocess.CompletedProcess(cmd, 0)

            res_uv = ensure_local_stt(
                which=lambda b: "/bin/uv" if b == "uv" else None,
                runner=fake_uv_run,
                venv_dir=vdir,
            )
            self.assertTrue(res_uv["ok"])
            self.assertTrue(res_uv["needed"])
            self.assertEqual(res_uv["method"], "uv")
            self.assertTrue(any(c[:2] == ["/bin/uv", "venv"] for c in cmds))
            self.assertTrue(any("faster-whisper" in c for c in cmds))

        # Already installed inside isolated voice-venv -> probe succeeds, needed=False
        with tempfile.TemporaryDirectory() as tmp:
            vdir = Path(tmp) / "voice-venv"
            vpy = vdir / "bin" / "python"
            vpy.parent.mkdir(parents=True, exist_ok=True)
            vpy.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            vpy.chmod(0o755)
            res_ok = ensure_local_stt(
                which=lambda _b: None,
                runner=lambda cmd, **_k: subprocess.CompletedProcess(cmd, 0),
                venv_dir=vdir,
            )
            self.assertTrue(res_ok["ok"])
            self.assertFalse(res_ok["needed"])
            self.assertEqual(res_ok["engine"], "venv:faster_whisper")


if __name__ == "__main__":
    unittest.main()
