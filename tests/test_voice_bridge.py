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

    def test_strip_wake_word_phonetic_and_punctuation_and_reject_noise(self) -> None:
        from skydyve.voice import strip_wake_word

        ok1, cmd1 = strip_wake_word("Hey, skydive open firefox", wake_word="skydyve")
        self.assertTrue(ok1)
        self.assertEqual(cmd1, "open firefox")

        ok2, cmd2 = strip_wake_word("Okay sky dive, status please", wake_word="skydyve")
        self.assertTrue(ok2)
        self.assertEqual(cmd2, "status please")

        ok3, cmd3 = strip_wake_word("Skydyve, check mail", wake_word="skydyve")
        self.assertTrue(ok3)
        self.assertEqual(cmd3, "check mail")

        ok4, cmd4 = strip_wake_word("pass me the coffee please", wake_word="skydyve")
        self.assertFalse(ok4)
        self.assertEqual(cmd4, "pass me the coffee please")

        ok5, cmd5 = strip_wake_word("The weather outside is sunny today.", wake_word="skydyve")
        self.assertFalse(ok5)
        self.assertEqual(cmd5, "The weather outside is sunny today.")

    def test_adaptive_delivery_format_and_connected_agent_matching(self) -> None:
        from skydyve.voice_bridge import match_connected_agent, negotiate_delivery_format

        self.assertEqual(negotiate_delivery_format("agy", has_transcript=False), "audio")
        self.assertEqual(negotiate_delivery_format("agy", has_transcript=True), "audio+text")
        self.assertEqual(negotiate_delivery_format("gemini", has_transcript=True), "audio+text")
        self.assertEqual(negotiate_delivery_format("claude", has_transcript=True), "text")
        self.assertEqual(negotiate_delivery_format("codex", has_transcript=False), "text")
        self.assertEqual(negotiate_delivery_format("opencode", has_transcript=True), "text")
        self.assertEqual(negotiate_delivery_format("openai-api", has_transcript=True), "text")
        self.assertEqual(negotiate_delivery_format("agy", supports_audio=False, has_transcript=True), "text")
        self.assertEqual(negotiate_delivery_format("claude", supports_audio=True, has_transcript=True), "audio+text")

        avail = ["agy", "gemini", "claude", "codex", "opencode"]
        self.assertEqual(match_connected_agent("antigravity-client", avail), "agy")
        self.assertEqual(match_connected_agent("claude-code", avail), "claude")
        self.assertEqual(match_connected_agent("codex-cli", avail), "codex")
        self.assertEqual(match_connected_agent("Gemini CLI", avail), "gemini")
        self.assertEqual(match_connected_agent("opencode-desktop", avail), "opencode")
        self.assertIsNone(match_connected_agent("unknown-mcp", avail))

    def test_fast_local_prefilter_and_latest_wins_and_fallback_reply(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / "u.wav"
            wav.write_bytes(b"RIFFdata")
            runner_calls: list[dict[str, Any]] = []
            discarded: list[str] = []
            dictated: list[tuple[str, str]] = []
            resolved: list[tuple[str, str, str, str, str]] = []
            ev_noise = threading.Event()
            ev_real = threading.Event()

            # 1) Non-wake-word audio is rejected locally BEFORE runner_fn is ever invoked!
            def fake_stt_noise(_p: str) -> dict[str, Any]:
                return {"engine": "faster_whisper", "transcript": "just talking about lunch"}

            def fake_runner(agent, path, **kw):
                runner_calls.append({"agent": agent, "path": path, **kw})
                return {"matchedWakeWord": True, "transcript": kw.get("transcript_hint") or "", "reply": "Confirmed."}

            b_noise = AgentVoiceBridge(
                mode="agy",
                secrets_path=Path(tmp) / "sec.json",
                conversation_path=Path(tmp) / "conv.id",
                runner_fn=fake_runner,
                transcribe_fn=fake_stt_noise,
            )
            b_noise.submit(
                {"id": "v-noise", "audioPath": str(wav)},
                wake_word="skydyve",
                require_wake_word=True,
                on_discard=lambda uid: (discarded.append(uid), ev_noise.set()),
            )
            self.assertTrue(ev_noise.wait(timeout=2.0))
            self.assertEqual(discarded, ["v-noise"])
            self.assertEqual(runner_calls, [])

            # 2) Wake-word audio dictates immediately and passes audio+text to agy (and text to claude)
            b_real = AgentVoiceBridge(
                mode="auto",
                secrets_path=Path(tmp) / "sec.json",
                conversation_path=Path(tmp) / "conv.id",
                which=lambda b: f"/usr/bin/{b}" if b in ("agy", "claude") else None,
                runner_fn=fake_runner,
                transcribe_fn=lambda _p: {"engine": "faster_whisper", "transcript": "Hey, skydive reply confirmed"},
                client_info_provider=lambda: {"modelConnected": True, "primaryModel": "claude-code", "connectedModels": ["claude-code"]},
                has_local_stt_fn=lambda: True,
            )
            chosen, _ = b_real.active_bridge()
            self.assertEqual(chosen, "claude")
            b_real.submit(
                {"id": "v-claude", "audioPath": str(wav)},
                wake_word="skydyve",
                require_wake_word=True,
                on_dictate=lambda uid, txt: dictated.append((uid, txt)),
                on_resolve=lambda *a: (resolved.append(a), ev_real.set()),
            )
            self.assertTrue(ev_real.wait(timeout=2.0))
            self.assertEqual(dictated[0], ("v-claude", "reply confirmed"))
            self.assertEqual(runner_calls[-1]["agent"], "claude")
            self.assertEqual(runner_calls[-1]["delivery_format"], "text")
            self.assertEqual(runner_calls[-1]["transcript_hint"], "reply confirmed")
            self.assertEqual(resolved[-1][3], "Confirmed.")

            # 3) Latest-wins slot supersedes stale unstarted utterance while worker is busy
            started_first = threading.Event()
            release_first = threading.Event()
            done_last = threading.Event()
            seen_ids: list[str] = []
            superseded_ids: list[str] = []

            def blocking_runner(agent, path, **kw):
                hint = kw.get("transcript_hint") or path
                seen_ids.append(hint)
                if hint == "first":
                    started_first.set()
                    release_first.wait(timeout=2.0)
                return {"matchedWakeWord": True, "transcript": hint, "reply": f"ok {hint}"}

            b_lw = AgentVoiceBridge(
                mode="agy",
                secrets_path=Path(tmp) / "sec.json",
                conversation_path=Path(tmp) / "conv.id",
                runner_fn=blocking_runner,
            )
            b_lw.submit({"id": "j1", "audioPath": str(wav), "transcript": "first"}, wake_word="skydyve", require_wake_word=False)
            self.assertTrue(started_first.wait(timeout=2.0))
            b_lw.submit(
                {"id": "j2", "audioPath": str(wav), "transcript": "stale"},
                wake_word="skydyve",
                require_wake_word=False,
                on_discard=lambda uid: superseded_ids.append(uid),
            )
            b_lw.submit(
                {"id": "j3", "audioPath": str(wav), "transcript": "latest"},
                wake_word="skydyve",
                require_wake_word=False,
                on_resolve=lambda *_a: done_last.set(),
            )
            release_first.set()
            self.assertTrue(done_last.wait(timeout=2.0))
            self.assertEqual(superseded_ids, ["j2"])
            self.assertEqual(seen_ids, ["first", "latest"])

            # 4) Empty reply from bridge triggers concise spoken confirmation fallback in VoiceManager
            spoken: list[str] = []
            vm = VoiceManager(
                settings_path=Path(tmp) / "settings.json",
                secrets_path=Path(tmp) / "sec.json",
                which=lambda b: "/usr/bin/pw-record" if b == "pw-record" else None,
                speak_fn=lambda text, **_kw: (spoken.append(text), {"ok": True, "engine": "edge-tts", "outputMode": "edge-tts", "played": True})[1],
            )
            vm._on_bridge_resolve("v-empty", "open calculator", "Opened calculator", "", "")
            time.sleep(0.15)
            self.assertEqual(spoken, ["Opened calculator"])
            vm._on_bridge_resolve("v-empty2", "check", "check", "", "")
            time.sleep(0.15)
            self.assertEqual(spoken[-1], "Done.")
            vm.stop()

    def test_text_agent_cli_turn_claude_and_opencode_argv(self) -> None:
        from skydyve.voice_bridge import _run_text_agent_cli_turn

        calls: list[list[str]] = []

        def fake_run(argv, **_kw):
            calls.append(list(argv))
            if argv[0] == "/usr/bin/claude":
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    stdout=json.dumps({"result": '{"matchedWakeWord": true, "transcript": "hi", "intent": "greet", "reply": "Hello!"}'}),
                    stderr="",
                )
            return subprocess.CompletedProcess(argv, 0, stdout='{"matchedWakeWord": true, "reply": "Ready."}', stderr="")

        with patch("skydyve.voice_bridge.subprocess.run", side_effect=fake_run):
            c_res = _run_text_agent_cli_turn("claude", "hi", which=lambda b: f"/usr/bin/{b}")
            o_res = _run_text_agent_cli_turn("opencode", "status", which=lambda b: f"/usr/bin/{b}")

        self.assertEqual(calls[0][:2], ["/usr/bin/claude", "-p"])
        self.assertIn("--output-format", calls[0])
        self.assertEqual(c_res["reply"], "Hello!")
        self.assertEqual(calls[1][:2], ["/usr/bin/opencode", "run"])
        self.assertEqual(o_res["reply"], "Ready.")

    def test_play_audio_file_falls_back_on_ffplay_exit_123(self) -> None:
        from skydyve.voice import _play_audio_file

        with tempfile.TemporaryDirectory() as tmp:
            mp3 = Path(tmp) / "reply.mp3"
            mp3.write_bytes(b"ID3fake")
            tried: list[str] = []

            class _FakeProc:
                def __init__(self, rc: int) -> None:
                    self.returncode = rc

                def poll(self):
                    return self.returncode

                def terminate(self) -> None:
                    pass

                def wait(self, timeout: float = 1.0) -> int:
                    return self.returncode

                def kill(self) -> None:
                    pass

            def fake_popen(argv, **_kw):
                tried.append(argv[0])
                return _FakeProc(123 if argv[0] == "ffplay" else 0)

            with patch("skydyve.voice.subprocess.Popen", side_effect=fake_popen):
                ok, err = _play_audio_file(mp3, which=lambda b: f"/usr/bin/{b}" if b in ("ffplay", "pw-play") else None)

            self.assertTrue(ok)
            self.assertIsNone(err)
            self.assertEqual(tried, ["ffplay", "pw-play"])

    def test_voice_venv_negative_probe_not_permanently_cached_and_live_placeholder_capped(self) -> None:
        from skydyve.voice import _reset_cli_probe_cache, _resolve_voice_venv_python

        _reset_cli_probe_cache()
        with tempfile.TemporaryDirectory() as tmp:
            vdir = Path(tmp) / "voice-venv"
            self.assertIsNone(_resolve_voice_venv_python(vdir))
            vpy = vdir / "bin" / "python"
            vpy.parent.mkdir(parents=True, exist_ok=True)
            vpy.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            vpy.chmod(0o755)
            # First probe after creation returns True cleanly because missing dir was NOT permanently cached!
            self.assertEqual(_resolve_voice_venv_python(vdir), str(vpy))

            vm = VoiceManager(
                settings_path=Path(tmp) / "settings.json",
                secrets_path=Path(tmp) / "sec.json",
                which=lambda b: "/usr/bin/pw-record" if b == "pw-record" else None,
            )
            vm._upsert_dialogue("user", "Dictating... (awaiting model transcript)", entry_id="v1", live=True)
            vm._upsert_dialogue("user", "Dictating... (awaiting model transcript)", entry_id="v2", live=True)
            vm._upsert_dialogue("user", "Dictating... (awaiting model transcript)", entry_id="v3", live=True)
            live_user = [d for d in vm._dialogue if d.get("role") == "user" and d.get("live")]
            self.assertEqual(len(live_user), 1)
            self.assertEqual(live_user[0]["id"], "v3")
            vm.stop()
        _reset_cli_probe_cache()


def shutil_which_sentinel():
    import shutil

    return shutil.which


if __name__ == "__main__":
    unittest.main()
