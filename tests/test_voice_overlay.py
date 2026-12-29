"""Unit tests for default-on Voice Mode, HUD state, overlay actions, autostart, and extension assets."""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from skydyve import installer
from skydyve.config import DEFAULT_SETTINGS, load_settings, save_settings
from skydyve.overlay import (
    GREETING_LINES,
    GREETING_TITLE,
    OVERLAY_ACTIONS,
    OVERLAY_BUS_NAME,
    OVERLAY_IFACE_XML,
    OVERLAY_OBJECT_PATH,
    reply_variant,
)
from skydyve.tools import SkydyveEngine
from skydyve.voice import VoiceManager


class _FakeVoice:
    def __init__(self, *, auto_start: bool = True) -> None:
        self.auto_start = auto_start
        self.calls: list[str] = []
        self._settings_path = None

    def status(self) -> dict:
        return {
            "ok": True,
            "backgroundSafe": True,
            "available": True,
            "mode": "agent",
            "state": "listening" if self.auto_start else "muted",
            "listening": self.auto_start,
            "autoStart": self.auto_start,
            "level": 0.4,
            "wakeWord": "skydyve",
            "inboxCount": 2,
            "lastError": None,
            "lastHeard": {"transcript": "hello", "intent": "greet"},
        }

    def start(self, **_kwargs) -> dict:
        self.calls.append("start")
        self.auto_start = True
        return {**self.status(), "started": True}

    def stop(self) -> dict:
        self.calls.append("stop")
        return {**self.status(), "stopped": True}

    def mute(self, *, persist: bool = True) -> dict:
        self.calls.append(f"mute:{persist}")
        self.auto_start = False
        return {**self.status(), "muted": True, "persisted": persist}

    def unmute(self, *, persist: bool = True) -> dict:
        self.calls.append(f"unmute:{persist}")
        self.auto_start = True
        return {**self.status(), "muted": False, "persisted": persist}

    def push_to_talk(self, *, timeout: float = 8.0) -> dict:
        self.calls.append(f"push_to_talk:{timeout}")
        return {**self.status(), "started": True}

    def set_state_callback(self, callback) -> None:
        self.callback = callback


class _FakeMemory:
    def compact_status(self) -> dict:
        return {
            "context": {"key": "codex:s1:r1", "agent": "codex", "session": "s1", "run": "r1"},
            "currentTask": "organize files",
            "lastAction": {"tool": "window_input", "action": "click", "ok": True},
            "targetWindow": {"title": "Files", "app": "nautilus"},
            "historyCount": 7,
        }


def _make_engine(voice: _FakeVoice | None = None, settings: dict | None = None) -> SkydyveEngine:
    eng = SkydyveEngine.__new__(SkydyveEngine)
    eng.settings = dict(DEFAULT_SETTINGS)
    if settings:
        eng.settings.update(settings)
    eng.voice = voice or _FakeVoice()
    eng.memory = _FakeMemory()
    eng._greeting_seq = "seq-1"
    eng._greeting_dismissed = False
    eng._overlay_notifier = None
    return eng


class TestVoiceConfigDefaults(unittest.TestCase):
    def test_defaults_enable_voice_hud_and_greeting(self) -> None:
        self.assertTrue(DEFAULT_SETTINGS["voiceAutoStart"])
        self.assertEqual(DEFAULT_SETTINGS["voiceWakeWord"], "skydyve")
        self.assertTrue(DEFAULT_SETTINGS["voiceOverlayEnabled"])
        self.assertTrue(DEFAULT_SETTINGS["voiceGreetingEnabled"])
        self.assertEqual(DEFAULT_SETTINGS["voiceMode"], "agent")
        self.assertEqual(DEFAULT_SETTINGS["settingsVersion"], 2)

    def test_v1_settings_migrate_wake_word_but_preserve_explicit_opt_out(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            path.write_text(json.dumps({"voiceWakeWord": None, "voiceAutoStart": False}), encoding="utf-8")
            loaded = load_settings(path)
            self.assertEqual(loaded["voiceWakeWord"], "skydyve")
            self.assertFalse(loaded["voiceAutoStart"])
            self.assertEqual(loaded["settingsVersion"], 2)
            self.assertTrue(loaded["voiceOverlayEnabled"])
            self.assertTrue(loaded["voiceGreetingEnabled"])

    def test_v2_explicit_always_listen_wake_word_and_muted_opt_out_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            path.write_text(
                json.dumps(
                    {
                        "settingsVersion": 2,
                        "voiceWakeWord": None,
                        "voiceAutoStart": False,
                        "voiceOverlayEnabled": False,
                        "voiceGreetingEnabled": False,
                    }
                ),
                encoding="utf-8",
            )
            loaded = load_settings(path)
            self.assertIsNone(loaded["voiceWakeWord"])
            self.assertFalse(loaded["voiceAutoStart"])
            self.assertFalse(loaded["voiceOverlayEnabled"])
            self.assertFalse(loaded["voiceGreetingEnabled"])

    def test_save_settings_persists_v2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            save_settings({"voiceAutoStart": False}, path=path)
            persisted = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(persisted["settingsVersion"], 2)
            self.assertFalse(persisted["voiceAutoStart"])


class TestVoiceAutoStartAndMute(unittest.TestCase):
    def _manager(self, tmp: str, calls: list[dict] | None = None, *, hold: float = 0.3) -> VoiceManager:
        def fake_recorder(**kwargs):
            calls.append(kwargs) if calls is not None else None
            stop = kwargs.get("stop_event")
            if stop is not None:
                stop.wait(hold)
            return {"ok": True, "speechDetected": False}

        return VoiceManager(
            recorder_fn=fake_recorder,
            transcribe_fn=lambda *_a, **_k: {"engine": "audio-only", "transcript": None},
            settings_path=Path(tmp) / "settings.json",
            which=lambda name: "/usr/bin/pw-record" if name == "pw-record" else None,
        )

    def test_default_auto_start_listens_mute_persists_and_unmute_resumes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            callbacks: list[bool] = []
            vm = self._manager(tmp)
            vm.set_state_callback(lambda: callbacks.append(True))
            self.assertEqual(vm.status()["wakeWord"], "skydyve")
            self.assertTrue(vm.status()["autoStart"])
            self.assertFalse(vm.status()["listening"])

            started = vm.start()
            self.assertTrue(started["ok"])
            self.assertTrue(started["listening"])
            self.assertEqual(vm.status()["state"], "listening")

            muted = vm.mute(persist=True)
            self.assertTrue(muted["muted"])
            self.assertEqual(muted["state"], "muted")
            self.assertFalse(vm.status()["listening"])
            persisted = json.loads((Path(tmp) / "settings.json").read_text(encoding="utf-8"))
            self.assertFalse(persisted["voiceAutoStart"])
            self.assertGreater(len(callbacks), 0)

            unmuted = vm.unmute(persist=True)
            self.assertTrue(unmuted["ok"])
            self.assertFalse(unmuted["muted"])
            self.assertEqual(unmuted["state"], "listening")
            persisted2 = json.loads((Path(tmp) / "settings.json").read_text(encoding="utf-8"))
            self.assertTrue(persisted2["voiceAutoStart"])
            vm.stop()

    def test_persisted_mute_stays_muted_on_new_manager(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vm = self._manager(tmp)
            vm.mute(persist=True)
            vm2 = self._manager(tmp)
            self.assertFalse(vm2.status()["autoStart"])
            self.assertEqual(vm2.status()["state"], "muted")

    def test_push_to_talk_captures_without_continuous_start(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            calls: list[dict] = []
            vm = self._manager(tmp, calls=calls, hold=0.0)
            vm.mute(persist=True)
            res = vm.push_to_talk(timeout=1.0)
            self.assertTrue(res["ok"])
            self.assertTrue(res["started"])
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline and vm.status().get("pushToTalkRunning"):
                time.sleep(0.02)
            self.assertFalse(vm.status()["listening"])
            self.assertFalse(vm.status()["pushToTalkRunning"])
            self.assertGreaterEqual(len(calls), 1)

    def test_configure_auto_start_persists_and_controls_listening(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vm = self._manager(tmp)
            res = vm.configure(auto_start=True, persist=True)
            self.assertTrue(res["autoStart"])
            self.assertTrue(vm.status()["listening"])
            vm.stop()
            res2 = vm.configure(auto_start=False, persist=True)
            self.assertFalse(res2["autoStart"])
            self.assertEqual(vm.status()["state"], "muted")
            persisted = json.loads((Path(tmp) / "settings.json").read_text(encoding="utf-8"))
            self.assertFalse(persisted["voiceAutoStart"])


class TestOverlayStateAndActions(unittest.TestCase):
    def test_overlay_contract_constants(self) -> None:
        self.assertEqual(OVERLAY_BUS_NAME, "org.skydyve.Overlay")
        self.assertEqual(OVERLAY_OBJECT_PATH, "/org/skydyve/Overlay")
        self.assertIn('<method name="GetState">', OVERLAY_IFACE_XML)
        self.assertIn('<method name="Action">', OVERLAY_IFACE_XML)
        self.assertIn('<signal name="StateChanged">', OVERLAY_IFACE_XML)
        self.assertEqual(
            set(OVERLAY_ACTIONS),
            {"mute", "unmute", "pushToTalk", "replayGreeting", "dismissGreeting"},
        )
        self.assertEqual(GREETING_TITLE, "SKYDYVE // ONLINE")
        joined = " ".join(GREETING_LINES).lower()
        self.assertIn("focus", joined)
        self.assertIn("at-spi", joined)
        self.assertIn("model-powered", joined)
        self.assertIn("ai agent", joined)

    def test_overlay_state_contains_hud_stats_and_greeting(self) -> None:
        eng = _make_engine()
        state = eng.overlay_state()
        self.assertTrue(state["online"])
        self.assertTrue(state["overlayEnabled"])
        self.assertTrue(state["greetingVisible"])
        self.assertEqual(state["greetingSeq"], "seq-1")
        self.assertEqual(state["greetingTitle"], GREETING_TITLE)
        self.assertEqual(state["greetingLines"], list(GREETING_LINES))
        self.assertEqual(state["voiceState"], "listening")
        self.assertEqual(state["voiceLevel"], 0.4)
        self.assertEqual(state["wakeWord"], "skydyve")
        self.assertEqual(state["voiceMode"], "agent")
        self.assertEqual(state["voicePoweredBy"], "model")
        self.assertEqual(state["agent"], "codex")
        self.assertEqual(state["session"], "s1")
        self.assertEqual(state["run"], "r1")
        self.assertEqual(state["target"], "Files")
        self.assertEqual(state["targetApp"], "nautilus")
        self.assertEqual(state["task"], "organize files")
        self.assertEqual(state["lastAction"], "window_input click")
        self.assertEqual(state["voiceInbox"], 2)
        self.assertEqual(state["backgroundInput"], "ATSPI/CDP/XSEND")
        self.assertTrue(state["backgroundSafe"])
        self.assertEqual(state["overlayService"], "org.skydyve.Overlay")

    def test_overlay_reply_variant_is_valid_dbus_tuple(self) -> None:
        try:
            import gi

            gi.require_version("GLib", "2.0")
            from gi.repository import GLib
        except Exception:
            self.skipTest("PyGObject not available")
        variant = reply_variant(
            {
                "online": True,
                "voiceLevel": 0.5,
                "voiceInbox": 3,
                "greetingLines": ["a", "b"],
                "task": "demo",
            }
        )
        self.assertTrue(isinstance(variant, GLib.Variant))
        self.assertEqual(variant.get_type_string(), "(a{sv})")
        unpacked = variant.unpack()
        self.assertEqual(unpacked[0]["online"], True)
        self.assertEqual(unpacked[0]["voiceLevel"], 0.5)
        self.assertEqual(unpacked[0]["greetingLines"], ["a", "b"])

    def test_overlay_actions_whitelisted_and_never_arbitrary(self) -> None:
        voice = _FakeVoice()
        eng = _make_engine(voice)
        notified: list[bool] = []
        eng.set_overlay_notifier(lambda: notified.append(True))

        bad = eng.overlay_action("runCommand")
        self.assertFalse(bad["ok"])
        self.assertIn("Unsupported", bad["error"])
        self.assertEqual(voice.calls, [])

        mute = eng.overlay_action("mute")
        self.assertTrue(mute["ok"])
        self.assertEqual(voice.calls[-1], "mute:True")
        unmute = eng.overlay_action("unmute")
        self.assertTrue(unmute["ok"])
        self.assertEqual(voice.calls[-1], "unmute:True")
        ptt = eng.overlay_action("pushToTalk")
        self.assertTrue(ptt["ok"])
        self.assertTrue(voice.calls[-1].startswith("push_to_talk"))

        first_seq = eng.overlay_state()["greetingSeq"]
        dismiss = eng.overlay_action("dismissGreeting")
        self.assertTrue(dismiss["ok"])
        self.assertFalse(eng.overlay_state()["greetingVisible"])
        replay = eng.overlay_action("replayGreeting")
        self.assertTrue(replay["ok"])
        state = eng.overlay_state()
        self.assertTrue(state["greetingVisible"])
        self.assertNotEqual(state["greetingSeq"], first_seq)
        self.assertGreaterEqual(len(notified), 5)

    def test_overlay_set_position_persists_valid_position_and_rejects_bad(self) -> None:
        eng = _make_engine()
        notified: list[bool] = []
        eng.set_overlay_notifier(lambda: notified.append(True))
        with patch("skydyve.tools.save_settings") as save:
            res = eng.set_overlay_position(120.4, 240.6)
            self.assertEqual(res, {"ok": True, "hudX": 120, "hudY": 241})
            self.assertEqual(eng.settings["hudX"], 120)
            self.assertEqual(eng.settings["hudY"], 241)
            save.assert_called_once()
            self.assertEqual(eng.overlay_state()["hudX"], 120)
            self.assertEqual(eng.overlay_state()["hudY"], 241)
            bad = eng.set_overlay_position("nope", 10)
            self.assertFalse(bad["ok"])
            far = eng.set_overlay_position(999999, 10)
            self.assertFalse(far["ok"])
            self.assertEqual(save.call_count, 1)
        self.assertGreaterEqual(len(notified), 1)

    def test_agent_mode_is_primarily_powered_by_consuming_model(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            calls: list[str] = []

            def fake_transcribe(path, **_kwargs):
                calls.append(str(path))
                return {"engine": "whisper", "transcript": "local transcript"}

            vm = VoiceManager(
                recorder_fn=lambda **_: {
                    "ok": True,
                    "speechDetected": True,
                    "audioPath": str(Path(tmp) / "utt.wav"),
                    "durationMs": 500,
                },
                transcribe_fn=fake_transcribe,
                settings_path=Path(tmp) / "settings.json",
                which=lambda b: "/usr/bin/pw-record" if b == "pw-record" else None,
            )
            st = vm.status()
            self.assertEqual(st["mode"], "agent")
            self.assertEqual(st["poweredBy"], "model")
            self.assertEqual(st["stt"]["active"], "audio-only")
            self.assertTrue(st["stt"]["deferredToModel"])
            res = vm.listen(timeout=1.0)
            self.assertEqual(calls, [])
            self.assertEqual(res["engine"], "audio-only")
            self.assertIsNone(res["transcript"])
            self.assertTrue(res["agentHandoff"]["needsTranscription"])
            self.assertEqual(res["agentHandoff"]["poweredBy"], "model")

    def test_hybrid_mode_can_use_configured_local_stt_as_assist(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vm = VoiceManager(
                recorder_fn=lambda **_: {
                    "ok": True,
                    "speechDetected": True,
                    "audioPath": str(Path(tmp) / "utt.wav"),
                    "durationMs": 500,
                },
                transcribe_fn=lambda p, **_: {"engine": "custom", "transcript": "hello skydyve", "audioPath": p},
                settings_path=Path(tmp) / "settings.json",
                which=lambda b: "/usr/bin/pw-record" if b == "pw-record" else None,
            )
            vm.configure(mode="hybrid")
            self.assertEqual(vm.status()["poweredBy"], "model+local")
            res = vm.listen(timeout=1.0)
            self.assertEqual(res["engine"], "custom")
            self.assertEqual(res["transcript"], "hello skydyve")
            self.assertEqual(res["agentHandoff"]["poweredBy"], "model+local")

    def test_start_voice_if_enabled_respects_setting(self) -> None:
        auto_voice = _FakeVoice()
        eng = _make_engine(auto_voice)
        eng.start_voice_if_enabled()
        self.assertIn("start", auto_voice.calls)

        muted_voice = _FakeVoice(auto_start=False)
        eng2 = _make_engine(muted_voice, {"voiceAutoStart": False})
        eng2.start_voice_if_enabled()
        self.assertNotIn("start", muted_voice.calls)


class TestDaemonOverlayWiring(unittest.TestCase):
    def test_daemon_starts_overlay_and_voice_and_is_single_instance_guard(self) -> None:
        from skydyve import daemon as daemon_mod

        fake_backend = MagicMock()
        fake_engine = MagicMock()
        fake_engine.overlay_state.return_value = {"online": True}
        fake_engine.overlay_action.return_value = {"ok": True}
        with patch("skydyve.daemon.create_backend", return_value=fake_backend), patch(
            "skydyve.daemon.SkydyveEngine", return_value=fake_engine
        ), patch("skydyve.daemon.configure_logging", return_value=MagicMock()), patch("skydyve.daemon.GLib", None):
            d = daemon_mod.SkydyveDaemon()
        overlay = MagicMock()
        with patch("skydyve.daemon.OverlayService", return_value=overlay):
            d._start_overlay()
        fake_engine.set_overlay_notifier.assert_called_once_with(overlay.publish)
        overlay.start.assert_called_once()
        self.assertIs(d._overlay, overlay)

        d._start_voice()
        fake_engine.start_voice_if_enabled.assert_called_once()

        self.assertEqual(d._handle_rpc("overlay_state", {}), {"online": True})
        self.assertEqual(d._handle_rpc("overlay_action", {"action": "mute"}), {"ok": True})
        fake_engine.overlay_action.assert_called_once_with("mute")

        with patch("skydyve.daemon.is_daemon_running", return_value=True):
            d.serve_forever()
        fake_backend.status.assert_not_called()


class TestAutostartInstaller(unittest.TestCase):
    def test_install_and_uninstall_autostart_desktop_entry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            res = installer.install_daemon_autostart(home_dir=home)
            target = installer.autostart_path(home)
            self.assertTrue(res["installed"])
            self.assertTrue(res["enabled"])
            self.assertTrue(res["singleInstance"])
            self.assertEqual(Path(res["path"]), target)
            self.assertTrue(target.is_file())
            text = target.read_text(encoding="utf-8")
            self.assertIn("[Desktop Entry]", text)
            self.assertIn("X-GNOME-Autostart-enabled=true", text)
            self.assertIn(f"Exec={home}/.local/bin/skydyve serve", text)
            self.assertNotIn("Hidden=true", text)

            rm = installer.uninstall_daemon_autostart(home_dir=home)
            self.assertTrue(rm["removed"])
            self.assertFalse(target.exists())


class TestHudExtensionContract(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(__file__).resolve().parent.parent
        self.ext_dir = self.root / "skydyve" / "extension" / "skydyve-bridge@mo3-labs"
        self.overlay_js = (self.ext_dir / "overlay.js").read_text(encoding="utf-8")
        self.extension_js = (self.ext_dir / "extension.js").read_text(encoding="utf-8")
        self.css = (self.ext_dir / "stylesheet.css").read_text(encoding="utf-8")

    def test_hud_assets_installed_with_extension(self) -> None:
        self.assertTrue((self.ext_dir / "overlay.js").is_file())
        self.assertTrue((self.ext_dir / "stylesheet.css").is_file())
        self.assertIn("import {SkydyveHud} from './overlay.js';", self.extension_js)
        self.assertIn("new SkydyveHud()", self.extension_js)
        self.assertIn("this._hud.enable()", self.extension_js)
        self.assertIn("this._hud.disable()", self.extension_js)

    def test_overlay_dbus_contract_and_safe_actions(self) -> None:
        self.assertIn("org.skydyve.Overlay", self.overlay_js)
        self.assertIn("'/org/skydyve/Overlay'", self.overlay_js)
        self.assertIn("'GetState'", self.overlay_js)
        self.assertIn("'Action'", self.overlay_js)
        self.assertIn("'StateChanged'", self.overlay_js)
        for act in ("mute", "unmute", "pushToTalk", "replayGreeting", "dismissGreeting"):
            self.assertIn(f"'{act}'", self.overlay_js)
        self.assertIn("ALLOWED_ACTIONS.has(action)", self.overlay_js)
        # No focus/raise, modal grab, file/network/eval paths in the HUD module.
        for forbidden in (
            "eval(",
            "fetch(",
            "Gio.File",
            "pushModal",
            "grab_key_focus",
            "bringToFront",
            "Global.display.focus_window",
            "focus_window",
        ):
            self.assertNotIn(forbidden, self.overlay_js)

    def test_hud_anchor_focus_lock_and_typewriter(self) -> None:
        self.assertIn("addTopChrome", self.overlay_js)
        self.assertIn("primaryMonitor", self.overlay_js)
        self.assertIn("getWorkAreaForMonitor", self.overlay_js)
        self.assertIn("MARGIN_RIGHT", self.overlay_js)
        self.assertIn("MARGIN_TOP", self.overlay_js)
        self.assertIn("isLocked", self.overlay_js)
        self.assertIn("unlock-dialog", self.overlay_js)
        self.assertIn("can_focus: false", self.overlay_js)
        self.assertIn("reactive: false", self.overlay_js)
        self.assertIn("_startGreeting", self.overlay_js)
        self.assertIn("_greetingFull.slice(0, this._greetingShown)", self.overlay_js)
        self.assertIn("drawSkydyveLogo", self.overlay_js)
        self.assertIn("drawHexTile", self.overlay_js)
        self.assertIn("getHexLayout", self.overlay_js)
        self.assertIn("_toggleCollapse", self.overlay_js)
        self.assertIn("interpolateHexFrame", self.overlay_js)
        self.assertIn("button-press-event", self.overlay_js)
        self.assertIn("isInteractiveTarget", self.overlay_js)
        self.assertIn("HEX_CONTROLS_W", self.overlay_js)
        self.assertIn("collapsible: false", self.overlay_js)
        self.assertIn("Pango.EllipsizeMode.NONE", self.overlay_js)
        self.assertIn("single_line_mode = true", self.overlay_js)
        self.assertIn("_skydyveCollapsible", self.overlay_js)
        self.assertIn("_interactiveButtons", self.overlay_js)
        self.assertIn("_eventInHex", self.overlay_js)
        # Dragging the HUD repositions it and persists via the daemon overlay service.
        self.assertIn("_attachDragPress", self.overlay_js)
        self.assertIn("_handleDragEvent", self.overlay_js)
        self.assertIn("captured-event", self.overlay_js)
        self.assertIn("clampHudPosition", self.overlay_js)
        self.assertIn("'SetPosition'", self.overlay_js)
        self.assertIn('method name="SetPosition"', OVERLAY_IFACE_XML)
        self.assertIn("skydyve-hex-hud", self.css)
        self.assertIn("skydyve-hex-btn", self.css)
        self.assertIn("skydyve-hex-btn-label", self.css)
        self.assertNotIn("color: inherit", self.css)
        self.assertIn("skydyve-hex-pill-inv", self.css)
        self.assertIn("skydyve-hex-logs", self.css)
        self.assertNotIn("linear-gradient", self.css)
        self.assertNotIn("radial-gradient", self.css)

    def test_gjs_variant_unpack_and_dialogue_normalization(self) -> None:
        gjs = shutil.which("gjs")
        if not gjs:
            self.skipTest("gjs not installed")
        hud_core_uri = (self.ext_dir / "hud_core.js").resolve().as_uri()
        script = f"""
import GLib from 'gi://GLib';
import {{dictFromVariant, normalizeHudState}} from '{hud_core_uri}';

const inner = {{
  online: GLib.Variant.new_boolean(true),
  voiceState: GLib.Variant.new_string('speaking'),
  voiceSpeaking: GLib.Variant.new_boolean(true),
  wakeWord: GLib.Variant.new_string('skydyve'),
  modelConnected: GLib.Variant.new_boolean(true),
  connectedModel: GLib.Variant.new_string('claude-opus'),
  ttsEngine: GLib.Variant.new_string('edge-tts'),
  dialogueJson: GLib.Variant.new_string(JSON.stringify([
    {{id: 'u1', role: 'user', text: 'Open files', live: false, speaking: false}},
    {{id: 's1', role: 'skydyve', text: 'Opened Files below.', model: 'claude-opus', live: false, speaking: true}},
  ])),
  greetingLines: GLib.Variant.new_strv(['Line A', 'Line B']),
}};
const boxed = new GLib.Variant('(a{{sv}})', [inner]);
const dict = dictFromVariant(boxed.get_child_value(0));
if (dict.wakeWord !== 'skydyve') throw new Error('wakeWord unwrap failed: ' + dict.wakeWord);
if (dict.voiceSpeaking !== true) throw new Error('voiceSpeaking unwrap failed');
const st = normalizeHudState({{}}, dict);
if (st.wakeWord.toUpperCase() !== 'SKYDYVE') throw new Error('wakeWord not string');
if (!st.voiceSpeaking) throw new Error('voiceSpeaking not bool');
if (st.dialogue.length !== 2) throw new Error('expected 2 dialogue entries');
if (st.dialogue[0].role !== 'user' || st.dialogue[1].role !== 'skydyve') throw new Error('roles wrong');
if (st.dialogue[1].speaking !== true) throw new Error('speaking flag wrong');
// Malformed safety check
const safe = normalizeHudState(st, {{wakeWord: {{bad: true}}, dialogueJson: '{{not-json', voiceLevel: 'nan'}});
if (typeof safe.wakeWord !== 'string') throw new Error('malformed wakeWord crashed');
if (!Number.isFinite(safe.voiceLevel)) throw new Error('malformed voiceLevel not finite');
print('gjs-variant-ok');
"""
        with tempfile.NamedTemporaryFile("w", suffix=".mjs", delete=True) as f:
            f.write(script)
            f.flush()
            proc = subprocess.run([gjs, "-m", f.name], capture_output=True, text=True, timeout=10)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("gjs-variant-ok", proc.stdout)

    def test_overlay_js_parses_as_module(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        proc = subprocess.run(
            [node, "--input-type=module", "--check"],
            input=self.overlay_js,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)


class TestTalkBackDialogueAndVadGuards(unittest.TestCase):
    def test_vad_rejects_single_spike_and_ambient_hum(self) -> None:
        import io
        import struct
        from skydyve.voice import CHUNK_BYTES, record_utterance

        def make_chunk(amp: int) -> bytes:
            return struct.pack(f"<{CHUNK_BYTES // 2}h", *([amp] * (CHUNK_BYTES // 2)))

        # Single loud click surrounded by silence must NOT trigger onset_chunks=2.
        spike = make_chunk(0) * 3 + make_chunk(900) + make_chunk(0) * 6
        with tempfile.TemporaryDirectory() as tmp:
            res_spike = record_utterance(
                Path(tmp) / "spike.wav",
                timeout=1.0,
                energy_threshold=450.0,
                onset_chunks=2,
                min_speech_chunks=3,
                pcm_stream=io.BytesIO(spike),
            )
            self.assertTrue(res_spike["ok"])
            self.assertFalse(res_spike["speechDetected"])

            # Constant low ambient hum above threshold (no silence baseline) -> ambientTooHigh.
            hum = make_chunk(520) * 18
            res_hum = record_utterance(
                Path(tmp) / "hum.wav",
                timeout=1.0,
                max_duration=1.8,
                energy_threshold=450.0,
                onset_chunks=2,
                min_speech_chunks=3,
                pcm_stream=io.BytesIO(hum),
            )
            self.assertTrue(res_hum["ok"])
            self.assertFalse(res_hum["speechDetected"])
            self.assertTrue(res_hum.get("ambientTooHigh"))

    def test_voice_wait_get_audio_dictate_speak_and_resolve_dialogue(self) -> None:
        spoken_calls: list[dict] = []

        def fake_speak(text: str, **kwargs):
            spoken_calls.append({"text": text, **kwargs})
            return {"ok": True, "engine": "mock-tts", "text": text, "played": True}

        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / "u1.wav"
            wav.write_bytes(b"RIFFtest")
            vm = VoiceManager(
                recorder_fn=lambda **_k: {"ok": True, "speechDetected": False},
                speak_fn=fake_speak,
                settings_path=Path(tmp) / "settings.json",
                which=lambda name: "/usr/bin/pw-record" if name in ("pw-record", "pw-play") else None,
                client_info_provider=lambda: {
                    "modelConnected": True,
                    "connectedModels": ["test-model"],
                    "primaryModel": "test-model",
                },
            )
            # Dictate updates user turn cleanly
            d_res = vm.dictate("Open terminal", utterance_id="u-1", final=True)
            self.assertTrue(d_res["ok"])
            self.assertEqual(vm.status()["lastUserText"], "Open terminal")

            # Resolve with reply auto-triggers model-powered talk-back
            r_res = vm.resolve(
                utterance_id="u-1",
                transcript="Open terminal",
                intent="launch terminal",
                reply="Opening terminal in the background.",
                speak=True,
            )
            self.assertTrue(r_res["ok"])
            self.assertTrue(r_res["spoken"])
            deadline = time.monotonic() + 2.0
            while not spoken_calls and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertEqual(len(spoken_calls), 1)
            self.assertEqual(spoken_calls[0]["text"], "Opening terminal in the background.")

            st = vm.status()
            roles = [d["role"] for d in st["dialogue"]]
            self.assertIn("user", roles)
            self.assertIn("skydyve", roles)
            self.assertEqual(st["lastReply"], "Opening terminal in the background.")
            self.assertTrue(st["modelConnected"])
            self.assertEqual(st["primaryModel"], "test-model")

            # Direct speak(wait=True) returns engine and clears speaking flag
            sp = vm.speak("Ready for your next command.", wait=True)
            self.assertTrue(sp["ok"])
            self.assertEqual(sp["engine"], "mock-tts")
            self.assertFalse(vm.status()["speaking"])

            # Enqueue + wait + get_audio
            vm._enqueue_and_maybe_execute(
                transcript=None,
                audio_path=str(wav),
                engine="audio-only",
                duration_ms=500,
            )
            w = vm.wait(timeout=1.0, clear=False)
            self.assertTrue(w["received"])
            ga = vm.get_audio(utterance_id=w["id"])
            self.assertTrue(ga["ok"])
            self.assertTrue(ga["audioExists"])

    def test_mcp_voice_inbox_resource_and_sampling_parser(self) -> None:
        from skydyve.mcp_server import VOICE_INBOX_URI, _extract_sampling_audio, _parse_sampling_payload, handle_message

        tr, rp, ab = _parse_sampling_payload(
            '```json\n{"transcript":"Check status","reply":"All systems online.","audioBase64":"UklGRg=="}\n```'
        )
        self.assertEqual(tr, "Check status")
        self.assertEqual(rp, "All systems online.")
        self.assertEqual(ab, "UklGRg==")
        self.assertEqual(
            _extract_sampling_audio({"content": [{"type": "audio", "data": "QUJD", "mimeType": "audio/wav"}]}),
            "QUJD",
        )

        subs: set[str] = set()
        sub_resp = handle_message(
            {"jsonrpc": "2.0", "id": 1, "method": "resources/subscribe", "params": {"uri": VOICE_INBOX_URI}},
            subscriptions=subs,
        )
        self.assertEqual(sub_resp["result"], {})
        self.assertIn(VOICE_INBOX_URI, subs)

        read_resp = handle_message(
            {"jsonrpc": "2.0", "id": 2, "method": "resources/read", "params": {"uri": VOICE_INBOX_URI}},
            dispatcher=lambda tool, args: {"ok": True, "items": [], "count": 0},
        )
        self.assertIn("items", read_resp["result"]["contents"][0]["text"])

    def test_ai_voice_priority_broken_shim_and_offline_policy(self) -> None:
        from skydyve.voice import detect_tts_backends, synthesize_and_play

        # Broken edge-tts shim is skipped cleanly when using real shutil.which
        with patch("skydyve.voice._which_binary", side_effect=lambda b, _w=None: "/fake/edge-tts" if b == "edge-tts" else ("/usr/bin/espeak" if b == "espeak" else None)), patch(
            "skydyve.voice._cli_runnable", return_value=False
        ):
            info = detect_tts_backends(which=shutil.which)
            self.assertIn("edge-tts", info["broken"])
            self.assertNotIn("edge-tts", info["available"])
            self.assertEqual(info["active"], "espeak")

        # Model-supplied audioBase64 takes priority #1 -> outputMode='mcp-audio'
        with patch("skydyve.voice._play_audio_file", return_value=(True, None)):
            res_mcp = synthesize_and_play("Hi", audio_base64="UklGRg==", which=lambda _b: None)
        self.assertTrue(res_mcp["ok"])
        self.assertEqual(res_mcp["outputMode"], "mcp-audio")

        # Offline fallback refused when allow_offline_fallback=False
        with patch.dict("os.environ", {}, clear=True):
            res_no_fb = synthesize_and_play(
                "Hi",
                allow_offline_fallback=False,
                which=lambda b: "/usr/bin/espeak" if b == "espeak" else None,
            )
        self.assertFalse(res_no_fb["ok"])
        self.assertEqual(res_no_fb["outputMode"], "none")

        # Offline fallback explicitly labeled outputMode='offline-fallback'
        with patch.dict("os.environ", {}, clear=True), patch(
            "skydyve.voice._run_tts_process", return_value=(True, None)
        ):
            res_fb = synthesize_and_play(
                "Hi",
                allow_offline_fallback=True,
                which=lambda b: "/usr/bin/espeak" if b == "espeak" else None,
            )
        self.assertTrue(res_fb["ok"])
        self.assertEqual(res_fb["outputMode"], "offline-fallback")

    def test_overlay_state_exposes_dialogue_and_client_info(self) -> None:
        eng = _make_engine()
        eng._connected_clients = {
            "c1": {"clientId": "c1", "name": "claude-test", "lastSeenAt": time.time()}
        }
        import threading as _t

        eng._clients_lock = _t.RLock()
        st = eng.overlay_state()
        self.assertTrue(st["modelConnected"])
        self.assertEqual(st["connectedModel"], "claude-test")
        self.assertIn("dialogueJson", st)
        self.assertIn("voiceSpeaking", st)
        self.assertIn("talkBackEnabled", st)
        self.assertIn("ttsEngine", st)
        self.assertIn("userDictation", st)
        self.assertIn("skydyveReply", st)


if __name__ == "__main__":
    unittest.main()
