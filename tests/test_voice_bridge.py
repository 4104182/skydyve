"""Unit tests for AgentVoiceBridge, 0600 voice secrets, MCP reconnect, and uvx edge-tts."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from skydyve import installer
from skydyve.protocol import DaemonClient
from skydyve.voice import VoiceManager, detect_ai_voice_providers, detect_tts_backends, synthesize_and_play
from skydyve.voice_bridge import (
    AgentVoiceBridge,
    _parse_bridge_json,
    detect_agent_bridges,
    load_voice_secrets,
    resolve_voice_credential,
    save_voice_secrets,
)


class TestVoiceSecretsAndReconnect(unittest.TestCase):
    def test_voice_secrets_0600_and_precedence_and_no_leak(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sec = Path(tmp) / "voice-secrets.json"
            flags = save_voice_secrets({"geminiApiKey": "AIzaSecret12345"}, path=sec)
            self.assertTrue(flags["geminiApiKey"])
            mode = stat.S_IMODE(sec.stat().st_mode)
            self.assertEqual(mode, 0o600)
            self.assertEqual(load_voice_secrets(sec)["geminiApiKey"], "AIzaSecret12345")

            # File credential resolved when env is absent; env overrides file.
            with patch.dict(os.environ, {}, clear=True):
                self.assertEqual(resolve_voice_credential(("GEMINI_API_KEY",), "geminiApiKey", secrets_path=sec), "AIzaSecret12345")
                self.assertIn("gemini", detect_ai_voice_providers(secrets_path=sec))
            with patch.dict(os.environ, {"GEMINI_API_KEY": "env-wins"}, clear=True):
                self.assertEqual(resolve_voice_credential(("GEMINI_API_KEY",), "geminiApiKey", secrets_path=sec), "env-wins")

            # VoiceManager.status() exposes booleans only, never raw keys.
            vm = VoiceManager(
                settings_path=Path(tmp) / "settings.json",
                secrets_path=sec,
                which=lambda b: "/usr/bin/pw-record" if b == "pw-record" else None,
            )
            st = vm.status()
            self.assertTrue(st["secretsConfigured"]["geminiApiKey"])
            self.assertNotIn("AIzaSecret12345", json.dumps(st))

    def test_daemon_client_on_reconnect_runs_without_deadlock(self) -> None:
        calls: list[str] = []

        class _FakeSock:
            def __init__(self) -> None:
                self.sent: list[bytes] = []
                self._buf = bytearray()

            def settimeout(self, _t: float) -> None:
                pass

            def sendall(self, data: bytes) -> None:
                self.sent.append(data)
                req = json.loads(data.decode("utf-8"))
                calls.append(req["method"])
                self._buf.extend((json.dumps({"id": req["id"], "result": {"ok": True}}) + "\n").encode("utf-8"))

            def recv(self, n: int) -> bytes:
                out = bytes(self._buf[:n])
                del self._buf[:n]
                return out

            def close(self) -> None:
                pass

        reconnected: list[bool] = []
        dc = DaemonClient(
            auto_start=False,
            on_reconnect=lambda c: (reconnected.append(True), c.call("register_client", {"clientId": "c1"})),
        )
        with patch("skydyve.protocol._connect_daemon_socket", side_effect=lambda _t: _FakeSock()):
            res = dc.call("ping")
        self.assertEqual(res, {"ok": True})
        self.assertEqual(reconnected, [True])
        self.assertEqual(calls, ["register_client", "ping"])
        dc.close()


class TestAgentVoiceBridge(unittest.TestCase):
    def test_detect_agent_bridges_and_parse_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sec = Path(tmp) / "voice-secrets.json"
            with patch.dict(os.environ, {}, clear=True):
                info = detect_agent_bridges(
                    which=lambda b: f"/usr/bin/{b}" if b in ("agy", "gemini", "claude") else None,
                    secrets_path=sec,
                )
            self.assertEqual(info["active"], "agy")
            self.assertIn("agy", info["multimodalNative"])
            self.assertIn("gemini", info["multimodalNative"])
            self.assertIn("claude", info["available"])

            save_voice_secrets({"geminiApiKey": "AIzaKey"}, path=sec)
            with patch.dict(os.environ, {}, clear=True):
                info2 = detect_agent_bridges(which=lambda _b: None, secrets_path=sec)
            self.assertEqual(info2["active"], "gemini-api")

        parsed = _parse_bridge_json('```json\n{"matchedWakeWord": true, "transcript": "hey skydyve status", "intent": "status", "reply": "All systems ready."}\n```')
        self.assertTrue(parsed["matchedWakeWord"])
        self.assertEqual(parsed["transcript"], "hey skydyve status")
        self.assertEqual(parsed["reply"], "All systems ready.")

        wrapped = _parse_bridge_json(json.dumps({"conversationId": "conv-42", "response": '{"matchedWakeWord": false, "transcript": "random room chat"}'}))
        self.assertFalse(wrapped["matchedWakeWord"])
        self.assertEqual(wrapped["conversationId"], "conv-42")

    def test_bridge_wake_word_gating_ptt_bypass_and_discard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / "u1.wav"
            wav.write_bytes(b"RIFFdata")
            seen: dict[str, list[Any]] = {"dictate": [], "resolve": [], "discard": []}
            done = threading.Event()

            # Continuous mic: utterance WITHOUT wake word -> discarded cleanly!
            def runner_no_wake(_agent, _path, **_kw):
                return {"matchedWakeWord": True, "transcript": "pass me the coffee please", "reply": "no"}

            bridge = AgentVoiceBridge(
                mode="agy",
                secrets_path=Path(tmp) / "sec.json",
                conversation_path=Path(tmp) / "conv.id",
                runner_fn=runner_no_wake,
            )
            entry = {"id": "v-1", "audioPath": str(wav)}
            ok = bridge.submit(
                entry,
                wake_word="skydyve",
                require_wake_word=True,
                on_dictate=lambda *a: seen["dictate"].append(a),
                on_resolve=lambda *a: seen["resolve"].append(a),
                on_discard=lambda uid: (seen["discard"].append(uid), done.set()),
            )
            self.assertTrue(ok)
            self.assertTrue(done.wait(timeout=2.0))
            self.assertEqual(seen["discard"], ["v-1"])
            self.assertEqual(seen["resolve"], [])

            # PTT (require_wake_word=False): bypasses wake word, dictates & resolves + saves conversationId
            done2 = threading.Event()

            def runner_ptt(_agent, _path, **_kw):
                return {
                    "matchedWakeWord": True,
                    "transcript": "what is open",
                    "intent": "list windows",
                    "reply": "VS Code is open.",
                    "conversationId": "conv-voice-1",
                }

            bridge2 = AgentVoiceBridge(
                mode="agy",
                secrets_path=Path(tmp) / "sec.json",
                conversation_path=Path(tmp) / "conv.id",
                runner_fn=runner_ptt,
            )
            bridge2.submit(
                {"id": "v-2", "audioPath": str(wav)},
                wake_word="skydyve",
                require_wake_word=False,
                on_dictate=lambda *a: seen["dictate"].append(a),
                on_resolve=lambda *a: (seen["resolve"].append(a), done2.set()),
                on_discard=lambda uid: seen["discard"].append(uid),
            )
            self.assertTrue(done2.wait(timeout=2.0))
            self.assertEqual(seen["dictate"][-1], ("v-2", "what is open"))
            self.assertEqual(seen["resolve"][-1][3], "VS Code is open.")
            self.assertEqual((Path(tmp) / "conv.id").read_text(encoding="utf-8").strip(), "conv-voice-1")

    def test_uvx_fallback_when_edge_tts_shim_broken_and_installer_repair(self) -> None:
        # Broken edge-tts shim + working uvx -> reports edge-tts active via uvx!
        def fake_which(name: str, _w=None):
            if name == "edge-tts":
                return "/fake/edge-tts"
            if name == "uvx":
                return "/fake/uvx"
            if name == "espeak":
                return "/usr/bin/espeak"
            return None

        def fake_runnable(path: str, args: tuple[str, ...] = ("--version",), **_k) -> bool:
            return path == "/fake/uvx"

        with patch("skydyve.voice._which_binary", side_effect=fake_which), patch(
            "skydyve.voice._cli_runnable", side_effect=fake_runnable
        ):
            info = detect_tts_backends(which=shutil_which_sentinel())
        self.assertIn("edge-tts", info["broken"])
        self.assertIn("edge-tts", info["available"])
        self.assertTrue(info["edgeViaUvx"])
        self.assertEqual(info["active"], "edge-tts")

        # Installer ensure_neural_tts runs uv tool install --force edge-tts when shim broken
        cmds: list[list[str]] = []

        def fake_runner(cmd, **_kw):
            cmds.append(list(cmd))
            if cmd[-1] == "--version":
                return subprocess.CompletedProcess(cmd, 1)
            return subprocess.CompletedProcess(cmd, 0)

        rep = installer.ensure_neural_tts(
            which=lambda b: f"/bin/{b}" if b in ("edge-tts", "uv") else None,
            runner=fake_runner,
        )
        self.assertTrue(rep["ok"])
        self.assertTrue(rep["repaired"])
        self.assertEqual(rep["method"], "uv")
        self.assertIn(["/bin/uv", "tool", "install", "--force", "edge-tts"], cmds)

        # synthesize_and_play invokes uvx fallback cleanly when edge-tts shim fails
        captured_argv: list[list[str]] = []

        def fake_tts(argv, **_kw):
            captured_argv.append(list(argv))
            out_idx = argv.index("--write-media") + 1
            Path(argv[out_idx]).write_bytes(b"ID3fake")
            return True, None

        with patch("skydyve.voice._which_binary", side_effect=fake_which), patch(
            "skydyve.voice._cli_runnable", side_effect=fake_runnable
        ), patch("skydyve.voice._run_tts_process", side_effect=fake_tts), patch(
            "skydyve.voice._play_audio_file", return_value=(True, None)
        ), patch.dict(os.environ, {}, clear=True):
            res = synthesize_and_play("Hello", which=shutil_which_sentinel())
        self.assertTrue(res["ok"])
        self.assertEqual(res["outputMode"], "edge-tts")
        self.assertTrue(res["viaUvx"])
        self.assertEqual(captured_argv[0][:4], ["/fake/uvx", "--from", "edge-tts", "edge-tts"])

    def test_run_agy_turn_flag_format_and_model_fallback(self) -> None:
        from skydyve.voice_bridge import _run_agy_turn

        calls: list[list[str]] = []

        def fake_run(argv, **_kw):
            calls.append(list(argv))
            if "--model" in argv:
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    stdout=json.dumps({
                        "conversation_id": "",
                        "status": "ERROR",
                        "response": "",
                        "error": "invalid model selection (--model bad)",
                    }),
                    stderr="",
                )
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout="warning line\n" + json.dumps({
                    "conversation_id": "conv-snake-99",
                    "status": "SUCCESS",
                    "response": '{"matchedWakeWord": true, "transcript": "hey skydyve status", "intent": "status", "reply": "Online."}',
                }),
                stderr="",
            )

        with patch("skydyve.voice_bridge.subprocess.run", side_effect=fake_run):
            parsed = _run_agy_turn(
                "/tmp/sample.wav",
                wake_word="skydyve",
                require_wake_word=True,
                conversation_id=None,
                which=lambda b: "/usr/bin/agy" if b == "agy" else None,
            )

        self.assertEqual(len(calls), 2)
        # First call passes --output-format json before --print=... (never bare --print followed by --output-format)
        self.assertEqual(calls[0][:3], ["/usr/bin/agy", "--output-format", "json"])
        self.assertIn("--model", calls[0])
        self.assertTrue(calls[0][-1].startswith("--print="))
        # Second call retries cleanly without --model
        self.assertNotIn("--model", calls[1])
        self.assertTrue(calls[1][-1].startswith("--print="))
        self.assertEqual(parsed["conversationId"], "conv-snake-99")
        self.assertEqual(parsed["transcript"], "hey skydyve status")
        self.assertEqual(parsed["reply"], "Online.")

    def test_edge_tts_retries_fallback_neural_voice_before_espeak(self) -> None:
        attempts: list[str] = []

        def fake_tts(argv, **_kw):
            v = argv[argv.index("--voice") + 1]
            attempts.append(v)
            if len(attempts) == 1:
                return False, "ConnectionClosedBeforeAudio: 1006"
            out_idx = argv.index("--write-media") + 1
            Path(argv[out_idx]).write_bytes(b"ID3valid")
            return True, None

        with patch("skydyve.voice._resolve_edge_tts_cmd", return_value=(["/usr/bin/edge-tts"], None)), patch(
            "skydyve.voice._run_tts_process", side_effect=fake_tts
        ), patch("skydyve.voice._play_audio_file", return_value=(True, None)), patch(
            "skydyve.voice.time.sleep"
        ), patch.dict(os.environ, {}, clear=True):
            res = synthesize_and_play("Hello retry.", tts_voice="en-US-GuyNeural", allow_offline_fallback=False)

        self.assertTrue(res["ok"])
        self.assertEqual(res["outputMode"], "edge-tts")
        self.assertEqual(res["engine"], "edge-tts")
        self.assertEqual(res["attempts"], 2)
        self.assertEqual(attempts, ["en-US-GuyNeural", "en-US-AriaNeural"])


def shutil_which_sentinel():
    import shutil

    return shutil.which


if __name__ == "__main__":
    unittest.main()
