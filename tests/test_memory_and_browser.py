"""Unit tests for session memory, CDP browser control, voice mode, X11 clip fix, and performance."""

from __future__ import annotations

import io
import json
import os
import socket
import struct
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from skydyve.__main__ import _build_parser
from skydyve.a11y import tree as tree_mod
from skydyve.a11y.snapshot import RefEntry
from skydyve.backends.base import DesktopBackend
from skydyve.backends.x11 import X11Backend
from skydyve.browser_cdp import BrowserManager, decode_ws_frame, encode_ws_frame
from skydyve.config import set_process_name
from skydyve.mcp_server import SERVER_INSTRUCTIONS, handle_message
from skydyve.memory import SessionMemory
from skydyve.protocol import DaemonClient
from skydyve.tools import SkydyveEngine
from skydyve.user_guard import UserPriorityGuard
from skydyve.voice import (
    CHUNK_BYTES,
    VoiceManager,
    calibrate_microphone,
    compute_rms_s16le,
    parse_voice_command,
    record_utterance,
    strip_wake_word,
)


class _DummyBackend(DesktopBackend):
    session_type = "x11"

    def connect(self, interactive: bool = False) -> dict:
        return {"connected": True}

    def disconnect(self) -> None:
        pass

    def status(self) -> dict:
        return {"connected": True, "sessionType": "x11", "inputBackend": "x11"}

    def pointer_move(self, x: float, y: float) -> None:
        pass

    def pointer_button(self, button: str, pressed: bool) -> None:
        pass

    def pointer_scroll(self, dx: float = 0.0, dy: float = 0.0, x: float | None = None, y: float | None = None) -> None:
        pass

    def pointer_drag(self, x1: float, y1: float, x2: float, y2: float, button: str = "left", steps: int = 10) -> None:
        pass

    def key_combo(self, combo: str) -> None:
        pass

    def type_text(self, text: str) -> None:
        pass

    def screenshot(self, output_path=None, region=None, max_width=None) -> dict:
        return {"path": "/tmp/fake.png", "width": 100, "height": 100}

    def clipboard_get(self) -> str:
        return ""

    def clipboard_set(self, text: str) -> None:
        pass

    def notify_handoff(self, handoff_id: str, message: str, on_continue) -> bool:
        return True


class _FakeWS:
    def __init__(self, url: str) -> None:
        self.url = url
        self.commands: list[tuple[str, dict]] = []
        self.closed = False

    def send_command(self, method: str, params: dict | None = None, timeout: float | None = None) -> dict:
        p = params or {}
        self.commands.append((method, p))
        if method == "Runtime.evaluate":
            expr = p.get("expression", "")
            if "readyState" in expr:
                return {"result": {"value": {"ready": "complete", "title": "Example", "url": "https://example.com"}}}
            if "data-skydyve-ref" in expr and "querySelectorAll" in expr:
                return {
                    "result": {
                        "value": {
                            "title": "Example",
                            "url": "https://example.com",
                            "lines": ['  a "Learn more" [ref=b1 x=100 y=200]'],
                            "refs": ["b1"],
                            "count": 1,
                            "truncated": False,
                        }
                    }
                }
            if "scrollIntoView" in expr and "getBoundingClientRect" in expr:
                return {"result": {"value": {"x": 100.0, "y": 200.0}}}
            if "dispatchEvent" in expr:
                return {"result": {"value": {"ok": True, "tag": "input"}}}
            if "innerText" in expr:
                return {"result": {"value": {"title": "Example", "url": "https://example.com", "total": 11, "text": "Hello World"}}}
            if "scrollBy" in expr:
                return {"result": {"value": {"x": 0, "y": 600}}}
            return {"result": {"value": 42}}
        return {}

    def close(self) -> None:
        self.closed = True


class TestSessionMemory(unittest.TestCase):
    def test_redaction_cap_reload_and_engine_wiring(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hpath = Path(tmp) / "history.jsonl"
            spath = Path(tmp) / "session.json"
            mem = SessionMemory(history_path=hpath, session_path=spath, max_entries=12)

            # Password & long text redaction
            ev = mem.record(
                "fill",
                {"ref": "e2", "text": "super-secret-value", "token": "tok-123"},
                {"ok": True, "method": "atspi-editable-text", "backgroundSafe": True},
                duration_ms=4.2,
                ref_hint="password text Password",
            )
            self.assertEqual(ev["args"]["text"], "<redacted>")
            self.assertEqual(ev["args"]["token"], "<redacted>")

            ev_long = mem.record("type", {"text": "x" * 200}, {"ok": True})
            self.assertEqual(ev_long["args"]["text"], "<200 chars>")

            # Rolling cap
            for i in range(20):
                mem.record("click", {"ref": f"e{i}"}, {"ok": True})
            self.assertEqual(len(mem.list_events(limit=50)), 12)

            mem.set_task("Verify Skydyve memory", window="w2", note="Step 1 done")
            mem.track_launch("baobab", os.getpid(), window={"id": "w9", "app": "baobab", "title": "Disk"})

            # Reload from disk
            reloaded = SessionMemory(history_path=hpath, session_path=spath, max_entries=12)
            summary = reloaded.summary(limit=5)
            self.assertEqual(summary["currentTask"], "Verify Skydyve memory")
            self.assertEqual(summary["lastWindow"]["id"], "w9")
            self.assertEqual(len(summary["launchedWindows"]), 1)
            self.assertEqual(summary["historyCount"], 12)

            # Clear
            cleared = reloaded.clear()
            self.assertEqual(cleared["clearedEvents"], 12)
            self.assertEqual(reloaded.summary()["historyCount"], 0)

    def test_engine_records_actions_and_exposes_status_memory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mem = SessionMemory(
                history_path=Path(tmp) / "history.jsonl",
                session_path=Path(tmp) / "session.json",
            )
            active_guard = UserPriorityGuard(
                idle_provider=lambda: 20,  # user is actively using mouse/keyboard
                clock=lambda: 100.0,
                sleeper=lambda _s: None,
                enabled=True,
                idle_threshold_ms=2000,
                yield_wait_seconds=0.0,
            )
            engine = SkydyveEngine(_DummyBackend(), user_guard=active_guard, memory=mem)
            with patch("skydyve.tools.list_windows_and_app_count", return_value=([], 0)):
                st = engine.dispatch("status", {})
            self.assertIn("memory", st)
            self.assertIn("browser", st)
            self.assertIn("voice", st)
            self.assertIn("mcp", st)
            self.assertEqual(st["memory"]["historyCount"], 0)  # status itself not recorded

            engine.dispatch("memory", {"action": "set_task", "task": "Test task"})
            st2 = engine.dispatch("memory", {"action": "summary"})
            self.assertEqual(st2["currentTask"], "Test task")


class TestBrowserCDP(unittest.TestCase):
    def test_ws_frame_encode_decode_short_and_126_byte(self) -> None:
        for payload in (b"hello", b"A" * 200):
            mask = b"\x12\x34\x56\x78"
            frame = encode_ws_frame(payload, opcode=0x1, mask=mask)
            opcode, fin, decoded, consumed = decode_ws_frame(frame)
            self.assertEqual(opcode, 0x1)
            self.assertTrue(fin)
            self.assertEqual(decoded, payload)
            self.assertEqual(consumed, len(frame))

    def test_browser_manager_ops_and_ws_pooling(self) -> None:
        created_ws: list[_FakeWS] = []

        def fake_http(url: str, method: str = "GET", timeout: float = 5.0):
            if "/json/version" in url:
                return {"Browser": "Chrome/130", "webSocketDebuggerUrl": "ws://127.0.0.1:9225/devtools/browser/1"}
            if "/json/list" in url:
                return [
                    {
                        "id": "tab-1",
                        "type": "page",
                        "title": "Example",
                        "url": "https://example.com",
                        "webSocketDebuggerUrl": "ws://127.0.0.1:9225/devtools/page/tab-1",
                    }
                ]
            if "/json/close/" in url:
                return "Target is closing"
            return {}

        def fake_ws_factory(url: str) -> _FakeWS:
            ws = _FakeWS(url)
            created_ws.append(ws)
            return ws

        mgr = BrowserManager(default_port=9225, http_json=fake_http, ws_factory=fake_ws_factory)
        nav = mgr.navigate("https://example.com")
        self.assertTrue(nav["ok"])
        self.assertTrue(nav["backgroundSafe"])

        snap = mgr.snapshot()
        self.assertEqual(snap["refs"], ["b1"])

        clk = mgr.click(ref="b1")
        self.assertEqual(clk["method"], "cdp-mouse")

        fl = mgr.fill(ref="b1", text="hi")
        self.assertEqual(fl["method"], "cdp-fill")

        txt = mgr.text()
        self.assertEqual(txt["text"], "Hello World")

        # Persistent WS pool reused a single connection across all 5 CDP calls
        self.assertEqual(len(created_ws), 1)
        mgr.close_tab("tab-1")
        self.assertTrue(created_ws[0].closed)

    def test_browser_and_voice_bypass_user_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mem = SessionMemory(Path(tmp) / "h.jsonl", Path(tmp) / "s.json")
            active_guard = UserPriorityGuard(
                idle_provider=lambda: 15,  # user moving mouse right now
                clock=lambda: 100.0,
                sleeper=lambda _s: None,
                enabled=True,
                idle_threshold_ms=2000,
                yield_wait_seconds=0.0,
            )
            fake_browser = BrowserManager(
                default_port=9225,
                http_json=lambda url, **_: {"Browser": "Chrome"} if "/json/version" in url else [],
            )
            fake_voice = VoiceManager(which=lambda _b: "/usr/bin/pw-record")
            engine = SkydyveEngine(
                _DummyBackend(),
                user_guard=active_guard,
                memory=mem,
                browser=fake_browser,
                voice=fake_voice,
            )

            br = engine.dispatch("browser", {"action": "status"})
            self.assertTrue(br["ok"])
            self.assertTrue(br["backgroundSafe"])
            self.assertNotIn("yieldedToUser", br)

            vo = engine.dispatch("voice", {"action": "status"})
            self.assertTrue(vo["ok"])
            self.assertTrue(vo["backgroundSafe"])
            self.assertNotIn("yieldedToUser", vo)

            # Foreground click still yields to active user
            fg = engine.dispatch("click", {"x": 100, "y": 100})
            self.assertTrue(fg.get("yieldedToUser"))


class TestX11ClipboardAndDocs(unittest.TestCase):
    def test_x11_clipboard_set_uses_devnull(self) -> None:
        captured_kwargs: dict = {}

        def fake_run(cmd, **kwargs):
            captured_kwargs.update(kwargs)

            class OK:
                returncode = 0

            return OK()

        backend = X11Backend(display=":99")
        with patch("shutil.which", return_value="/usr/bin/xclip"), patch("subprocess.run", side_effect=fake_run):
            backend.clipboard_set("hello")
        self.assertIs(captured_kwargs.get("stdout"), subprocess.DEVNULL)
        self.assertIs(captured_kwargs.get("stderr"), subprocess.DEVNULL)
        self.assertNotIn("capture_output", captured_kwargs)

    def test_skill_readme_and_instructions_include_mcp_gate_and_voice_reminder(self) -> None:
        root = Path(__file__).resolve().parent.parent
        skill = (root / "SKILL.md").read_text(encoding="utf-8")
        readme = (root / "README.md").read_text(encoding="utf-8")

        self.assertIn("Step 0: MCP Setup & Load Gate", skill)
        self.assertIn("skydyve mcp-setup", skill)
        self.assertIn("Default-on Voice Mode, HUD & User Reminder", skill)
        self.assertIn("Always remind the user", skill)
        self.assertIn("skydyve voice", readme)
        self.assertIn("skydyve hud", skill)
        self.assertIn("Voice Mode", SERVER_INSTRUCTIONS)
        self.assertIn("Always remind the user", SERVER_INSTRUCTIONS)
        self.assertIn("org.skydyve.Overlay", SERVER_INSTRUCTIONS)


class TestVoice(unittest.TestCase):
    def test_rms_vad_and_record_utterance(self) -> None:
        silence = struct.pack("<" + "h" * (CHUNK_BYTES // 2), *([0] * (CHUNK_BYTES // 2)))
        speech = struct.pack("<" + "h" * (CHUNK_BYTES // 2), *([3000] * (CHUNK_BYTES // 2)))
        self.assertEqual(compute_rms_s16le(silence), 0.0)
        self.assertGreater(compute_rms_s16le(speech), 2000.0)

        stream = io.BytesIO(silence * 2 + speech * 3 + silence * 5)
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "clip.wav"
            res = record_utterance(
                out,
                timeout=3.0,
                silence_seconds=0.3,
                energy_threshold=500,
                pcm_stream=stream,
            )
            self.assertTrue(res["ok"])
            self.assertTrue(res["speechDetected"])
            self.assertTrue(out.is_file())
            self.assertGreater(res["durationMs"], 0)
            self.assertIn("noiseFloorRms", res)
            self.assertIn("avgSpeechRms", res)
            self.assertIn("clipped", res)
            self.assertFalse(res["clipped"])
            self.assertIn("suggestedThreshold", res)

    def test_calibrate_configure_and_resolve_agent_voice(self) -> None:
        noise = struct.pack("<" + "h" * (CHUNK_BYTES // 2), *([120] * (CHUNK_BYTES // 2)))
        stream = io.BytesIO(noise * 5)
        cal_raw = calibrate_microphone(duration=0.5, pcm_stream=stream)
        self.assertTrue(cal_raw["ok"])
        self.assertEqual(cal_raw["ambientRms"], 120.0)
        self.assertEqual(cal_raw["peakNoiseRms"], 120.0)
        self.assertGreaterEqual(cal_raw["recommendedThreshold"], 200.0)

        with tempfile.TemporaryDirectory() as tmp:
            settings_path = Path(tmp) / "settings.json"
            mem = SessionMemory(Path(tmp) / "h.jsonl", Path(tmp) / "s.json")
            wav_path = Path(tmp) / "utt.wav"
            wav_path.write_bytes(b"RIFF\x24\x00\x00\x00WAVEfmt ")
            dispatched: list[tuple[str, dict]] = []

            vm = VoiceManager(
                dispatcher=lambda t, a: (dispatched.append((t, a)), {"ok": True, "tool": t})[1],
                memory=mem,
                recorder_fn=lambda **_: {
                    "ok": True,
                    "speechDetected": True,
                    "audioPath": str(wav_path),
                    "durationMs": 700,
                    "peakRms": 1800.0,
                    "noiseFloorRms": 100.0,
                    "avgSpeechRms": 1200.0,
                    "clipped": False,
                    "suggestedThreshold": 250.0,
                },
                transcribe_fn=lambda p, **_: {"engine": "audio-only", "transcript": None, "audioPath": p},
                calibrate_fn=lambda **_: {
                    "ok": True,
                    "backgroundSafe": True,
                    "recorder": "stream",
                    "durationMs": 500,
                    "ambientRms": 120.0,
                    "peakNoiseRms": 150.0,
                    "recommendedThreshold": 300.0,
                },
                settings_path=settings_path,
                which=lambda b: "/usr/bin/pw-record" if b == "pw-record" else None,
            )

            st = vm.status()
            self.assertEqual(st["mode"], "agent")
            self.assertTrue(st["agentPowered"])

            cal = vm.calibrate(duration=0.5, apply=True, persist=True)
            self.assertTrue(cal["applied"])
            self.assertTrue(cal["persisted"])
            self.assertEqual(cal["energyThreshold"], 300.0)

            cfg = vm.configure(mode="hybrid", energy_threshold=320.0, include_audio="always", persist=True)
            self.assertTrue(cfg["persisted"])
            self.assertEqual(cfg["mode"], "hybrid")
            self.assertEqual(cfg["includeAudio"], "always")
            self.assertEqual(cfg["energyThreshold"], 320.0)

            # Reload from persisted settings.json to verify durability
            reloaded = VoiceManager(settings_path=settings_path, which=lambda _b: "/usr/bin/pw-record")
            self.assertEqual(reloaded.status()["mode"], "hybrid")
            self.assertEqual(reloaded.status()["includeAudio"], "always")
            self.assertEqual(reloaded.status()["energyThreshold"], 320.0)

            heard = vm.listen(timeout=1.0)
            self.assertTrue(heard["agentHandoff"]["needsTranscription"])
            self.assertIn("acoustic", heard)

            resolved = vm.resolve(
                utterance_id=heard["id"],
                transcript="check status",
                intent="check daemon health",
                tool="status",
                args={},
                execute=True,
                keep_audio=False,
            )
            self.assertTrue(resolved["ok"])
            self.assertEqual(resolved["resolvedBy"], "agent")
            self.assertTrue(resolved["executed"])
            self.assertTrue(resolved["audioDeleted"])
            self.assertFalse(wav_path.exists())
            self.assertEqual(dispatched[-1], ("status", {}))
            events = mem.list_events(limit=5)
            self.assertEqual(events[0]["tool"], "voice.resolve")

    def test_mcp_voice_audio_content_block_negotiation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wav_path = Path(tmp) / "clip.wav"
            wav_path.write_bytes(b"RIFF\x24\x00\x00\x00WAVEfmt ")
            payload_auto = {
                "ok": True,
                "engine": "audio-only",
                "audioPath": str(wav_path),
                "includeAudio": "auto",
            }
            call_msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "voice", "arguments": {"action": "listen"}}}

            # 2025-03-26+ attaches inline audio/wav in auto mode
            r_new = handle_message(call_msg, dispatcher=lambda _t, _a: payload_auto, protocol_version="2025-03-26")
            assert r_new is not None
            types_new = [c["type"] for c in r_new["result"]["content"]]
            self.assertIn("audio", types_new)
            self.assertEqual(r_new["result"]["content"][0]["mimeType"], "audio/wav")

            # 2024-11-05 omits audio in auto mode
            r_old = handle_message(call_msg, dispatcher=lambda _t, _a: payload_auto, protocol_version="2024-11-05")
            assert r_old is not None
            self.assertEqual([c["type"] for c in r_old["result"]["content"]], ["text"])

            # includeAudio="always" attaches audio even on 2024-11-05
            payload_always = {**payload_auto, "includeAudio": "always"}
            r_always = handle_message(call_msg, dispatcher=lambda _t, _a: payload_always, protocol_version="2024-11-05")
            assert r_always is not None
            self.assertIn("audio", [c["type"] for c in r_always["result"]["content"]])

    def test_wake_word_and_command_parser(self) -> None:
        self.assertEqual(strip_wake_word("Hey Skydyve, pause music", wake_word="skydyve"), (True, "pause music"))
        self.assertEqual(strip_wake_word("pause music", wake_word="skydyve"), (False, "pause music"))

        self.assertEqual(parse_voice_command("pause")["tool"], "actions")
        self.assertEqual(parse_voice_command("go to example dot com")["tool"], "browser")
        self.assertEqual(parse_voice_command("go to example dot com")["args"]["url"], "https://example.com")
        bg_open = parse_voice_command("open calculator in background")
        self.assertEqual(bg_open["tool"], "launch")
        self.assertTrue(bg_open["args"]["background"])
        self.assertEqual(parse_voice_command("what did you do")["tool"], "memory")
        self.assertEqual(parse_voice_command("summarize my latest email nicely")["kind"], "agent_prompt")

    def test_voice_manager_listen_audio_only_poll_and_command(self) -> None:
        dispatched: list[tuple[str, dict]] = []
        with tempfile.TemporaryDirectory() as tmp:
            wav_path = str(Path(tmp) / "v.wav")
            Path(wav_path).write_bytes(b"RIFFtest")
            vm = VoiceManager(
                dispatcher=lambda t, a: (dispatched.append((t, a)), {"ok": True})[1],
                recorder_fn=lambda **_: {
                    "ok": True,
                    "speechDetected": True,
                    "audioPath": wav_path,
                    "durationMs": 900,
                },
                transcribe_fn=lambda p, **_: {"engine": "audio-only", "transcript": None, "audioPath": p},
                which=lambda b: "/usr/bin/pw-record" if b == "pw-record" else None,
            )
            res = vm.listen(timeout=1.0)
            self.assertTrue(res["ok"])
            self.assertEqual(res["engine"], "audio-only")
            self.assertEqual(res["audioPath"], wav_path)

            polled = vm.poll(clear=True)
            self.assertEqual(polled["count"], 1)
            self.assertEqual(vm.poll(clear=False)["count"], 0)

            cmd_res = vm.command("next track", execute=True)
            self.assertTrue(cmd_res["executed"])
            self.assertEqual(dispatched[-1], ("actions", {"action": "mpris", "mprisAction": "next"}))

    def test_cli_parsers_for_memory_history_browser_voice(self) -> None:
        parser = _build_parser()
        self.assertEqual(parser.parse_args(["memory", "list", "--limit", "5"]).command, "memory")
        self.assertEqual(parser.parse_args(["history", "summary"]).command, "history")
        br = parser.parse_args(["browser", "navigate", "https://example.com", "--headed"])
        self.assertEqual(br.command, "browser")
        self.assertEqual(br.action, "navigate")
        self.assertEqual(br.target, "https://example.com")
        self.assertTrue(br.headed)
        vo = parser.parse_args(["voice", "start", "--wake-word", "skydyve", "--auto-dispatch"])
        self.assertEqual(vo.command, "voice")
        self.assertEqual(vo.action, "start")
        self.assertEqual(vo.wake_word, "skydyve")
        self.assertTrue(vo.auto_dispatch)

        vcal = parser.parse_args(["voice", "calibrate", "--duration", "1.5", "--no-apply", "--persist"])
        self.assertEqual(vcal.action, "calibrate")
        self.assertEqual(vcal.duration, 1.5)
        self.assertTrue(vcal.no_apply)
        self.assertTrue(vcal.persist)

        vcfg = parser.parse_args(["voice", "configure", "--mode", "hybrid", "--include-audio", "always"])
        self.assertEqual(vcfg.action, "configure")
        self.assertEqual(vcfg.mode, "hybrid")
        self.assertEqual(vcfg.include_audio, "always")

        vres = parser.parse_args(
            ["voice", "resolve", "--id", "v-123", "--transcript", "hi", "--intent", "greet", "--tool", "status", "--execute"]
        )
        self.assertEqual(vres.action, "resolve")
        self.assertEqual(vres.utterance_id, "v-123")
        self.assertEqual(vres.transcript, "hi")
        self.assertEqual(vres.intent, "greet")
        self.assertEqual(vres.tool, "status")
        self.assertTrue(vres.execute)


class TestPerformanceOptimizations(unittest.TestCase):
    def test_lazy_ref_entry_ensure_extents_only_queries_once(self) -> None:
        calls = {"n": 0}

        class FakeAccessible:
            def get_component_iface(self):
                calls["n"] += 1

                class Comp:
                    def get_extents(self, _coord):
                        class Ext:
                            x, y, width, height = 10, 20, 100, 40

                        return Ext()

                return Comp()

        entry = RefEntry(ref="e1", kind="atspi", window_id="w1", role="push button", name="OK", accessible=FakeAccessible())
        self.assertIsNone(entry.extents)
        self.assertEqual(entry.ensure_extents(), (10, 20, 100, 40))
        self.assertEqual((entry.cx, entry.cy), (60, 40))
        self.assertEqual(entry.ensure_extents(), (10, 20, 100, 40))
        self.assertEqual(calls["n"], 1)

    def test_dbus_pid_cache_and_invalidation(self) -> None:
        tree_mod.invalidate_dbus_pid_cache()
        calls = {"n": 0}

        class FakeRes:
            def __init__(self, val):
                self._val = val

            def unpack(self):
                return self._val

        class FakeBus:
            def call_sync(self, _dest, _path, _iface, method, *_args):
                calls["n"] += 1
                if method == "ListNames":
                    return FakeRes((["org.example.App"],))
                return FakeRes((4242,))

        class FakeGio:
            class DBusCallFlags:
                NONE = 0

        class FakeGLib:
            @staticmethod
            def Variant(_sig, val):
                return val

        with patch.object(tree_mod, "Gio", FakeGio), patch.object(tree_mod, "GLib", FakeGLib), patch.object(
            tree_mod, "_get_session_bus", return_value=FakeBus()
        ):
            self.assertEqual(tree_mod.find_dbus_names_for_pid(4242), ["org.example.App"])
            self.assertEqual(tree_mod.find_dbus_names_for_pid(4242), ["org.example.App"])
            first_count = calls["n"]
            self.assertEqual(first_count, 2)  # ListNames + GetConnectionUnixProcessID once
            tree_mod.invalidate_dbus_pid_cache(4242)
            self.assertEqual(tree_mod.find_dbus_names_for_pid(4242), ["org.example.App"])
            self.assertEqual(calls["n"], 4)

    def test_keep_alive_daemon_client_reuses_single_socket(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sock_path = Path(tmp) / "test.sock"
            accepted = {"count": 0}

            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(str(sock_path))
            srv.listen(2)

            def serve():
                conn, _ = srv.accept()
                accepted["count"] += 1
                buf = b""
                while True:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    buf += chunk
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        req = json.loads(line.decode("utf-8"))
                        resp = {"id": req["id"], "result": {"echo": req["method"]}}
                        conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))
                conn.close()
                srv.close()

            t = threading.Thread(target=serve, daemon=True)
            t.start()

            with patch("skydyve.protocol.SOCKET_PATH", sock_path):
                client = DaemonClient(auto_start=False)
                self.assertEqual(client.call("ping"), {"echo": "ping"})
                self.assertEqual(client.call("tool"), {"echo": "tool"})
                client.close()
            t.join(timeout=2.0)
            self.assertEqual(accepted["count"], 1)

    def test_set_process_name_without_glib_fast_path(self) -> None:
        self.assertIsInstance(set_process_name("Skydyve", with_glib=False), bool)


if __name__ == "__main__":
    unittest.main()
