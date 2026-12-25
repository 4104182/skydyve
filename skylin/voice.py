"""Zero-dependency voice input, RMS VAD, pluggable STT, and safe background command routing."""

from __future__ import annotations

import json
import math
import os
import re
import shlex
import shutil
import struct
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid
import wave
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from skylin.config import VOICE_DIR, ensure_dirs, load_settings

SAMPLE_RATE = 16000
CHANNELS = 1
SAMPLE_WIDTH = 2  # 16-bit signed LE
CHUNK_MS = 100
CHUNK_BYTES = int(SAMPLE_RATE * SAMPLE_WIDTH * CHANNELS * (CHUNK_MS / 1000.0))  # 3200 bytes
MAX_SAVED_CLIPS = 20
MAX_INBOX_ITEMS = 50


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def detect_audio_recorder(which: Callable[[str], str | None] = shutil.which) -> str | None:
    """Detect the best available microphone capture CLI (PipeWire -> ALSA -> ffmpeg)."""
    for candidate in ("pw-record", "arecord", "ffmpeg"):
        if which(candidate):
            return candidate
    return None


def _recorder_argv(recorder: str) -> list[str]:
    if recorder == "pw-record":
        return [
            "pw-record",
            "--rate",
            str(SAMPLE_RATE),
            "--channels",
            str(CHANNELS),
            "--format",
            "s16",
            "-",
        ]
    if recorder == "arecord":
        return [
            "arecord",
            "-q",
            "-f",
            "S16_LE",
            "-r",
            str(SAMPLE_RATE),
            "-c",
            str(CHANNELS),
            "-t",
            "raw",
            "-",
        ]
    if recorder == "ffmpeg":
        return [
            "ffmpeg",
            "-loglevel",
            "quiet",
            "-f",
            "pulse",
            "-i",
            "default",
            "-ar",
            str(SAMPLE_RATE),
            "-ac",
            str(CHANNELS),
            "-f",
            "s16le",
            "pipe:1",
        ]
    raise ValueError(f"Unsupported audio recorder: {recorder!r}")


def compute_rms_s16le(pcm_bytes: bytes) -> float:
    """Compute root-mean-square amplitude for 16-bit signed little-endian PCM bytes."""
    count = len(pcm_bytes) // 2
    if count <= 0:
        return 0.0
    samples = struct.unpack(f"<{count}h", pcm_bytes[: count * 2])
    total = sum(s * s for s in samples)
    return math.sqrt(total / count)


def _prune_clips(voice_dir: Path, keep: int = MAX_SAVED_CLIPS) -> None:
    try:
        clips = sorted(
            (p for p in voice_dir.glob("*.wav") if p.is_file()),
            key=lambda p: p.stat().st_mtime,
        )
        for old in clips[:-keep]:
            try:
                old.unlink()
            except OSError:
                pass
    except OSError:
        pass


def record_utterance(
    output_path: Path | None = None,
    *,
    timeout: float = 8.0,
    max_duration: float = 15.0,
    silence_seconds: float = 1.2,
    energy_threshold: float = 450.0,
    recorder: str | None = None,
    pcm_stream: Any = None,
    stop_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Capture a single spoken utterance using pure-stdlib RMS Voice Activity Detection.

    Returns a dict with ok, speechDetected, audioPath, durationMs, peakRms, recorder.
    """
    if pcm_stream is None:
        rec_name = recorder or detect_audio_recorder()
        if not rec_name:
            return {
                "ok": False,
                "speechDetected": False,
                "error": "No microphone recorder found (tried pw-record, arecord, ffmpeg).",
            }
    else:
        rec_name = recorder or "stream"

    ensure_dirs()
    target = (
        Path(output_path)
        if output_path is not None
        else VOICE_DIR / f"utterance-{int(time.time() * 1000)}-{uuid.uuid4().hex[:6]}.wav"
    )
    target.parent.mkdir(parents=True, exist_ok=True)

    proc: subprocess.Popen[bytes] | None = None
    stream = pcm_stream
    if stream is None:
        proc = subprocess.Popen(
            _recorder_argv(rec_name),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        stream = proc.stdout

    pre_roll: deque[bytes] = deque(maxlen=3)  # ~300 ms lead-in before onset
    frames: list[bytes] = []
    speech_started = False
    silence_chunks = 0
    max_silence_chunks = max(2, int(round(silence_seconds * 1000.0 / CHUNK_MS)))
    max_wait_chunks = max(1, int(round(timeout * 1000.0 / CHUNK_MS)))
    max_speech_chunks = max(2, int(round(max_duration * 1000.0 / CHUNK_MS)))
    waited_chunks = 0
    speech_chunks = 0
    peak_rms = 0.0

    try:
        while True:
            if stop_event is not None and stop_event.is_set():
                break
            chunk = stream.read(CHUNK_BYTES)
            if not chunk:
                break
            rms = compute_rms_s16le(chunk)
            if rms > peak_rms:
                peak_rms = rms

            if not speech_started:
                pre_roll.append(chunk)
                if rms >= energy_threshold:
                    speech_started = True
                    frames.extend(pre_roll)
                    pre_roll.clear()
                    speech_chunks = 1
                    silence_chunks = 0
                else:
                    waited_chunks += 1
                    if waited_chunks >= max_wait_chunks:
                        break
            else:
                frames.append(chunk)
                speech_chunks += 1
                if rms < energy_threshold:
                    silence_chunks += 1
                    if silence_chunks >= max_silence_chunks:
                        break
                else:
                    silence_chunks = 0
                if speech_chunks >= max_speech_chunks:
                    break
    finally:
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except (subprocess.TimeoutExpired, OSError):
                try:
                    proc.kill()
                    proc.wait(timeout=1.0)
                except OSError:
                    pass

    if not speech_started or not frames:
        return {
            "ok": True,
            "speechDetected": False,
            "audioPath": None,
            "durationMs": 0,
            "peakRms": round(peak_rms, 1),
            "recorder": rec_name,
        }

    pcm_data = b"".join(frames)
    duration_ms = int(round((len(pcm_data) / (SAMPLE_RATE * SAMPLE_WIDTH * CHANNELS)) * 1000.0))
    with wave.open(str(target), "wb") as wf:
        wf.setnchannels(CHANNELS)
        wf.setsampwidth(SAMPLE_WIDTH)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(pcm_data)
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass
    _prune_clips(target.parent)

    return {
        "ok": True,
        "speechDetected": True,
        "audioPath": str(target),
        "durationMs": duration_ms,
        "peakRms": round(peak_rms, 1),
        "recorder": rec_name,
    }


def _has_python_module(name: str) -> bool:
    try:
        import importlib.util

        return importlib.util.find_spec(name) is not None
    except Exception:
        return False


def detect_stt_backends(
    which: Callable[[str], str | None] = shutil.which,
    *,
    stt_command: str | None = None,
    stt_url: str | None = None,
) -> dict[str, Any]:
    """Detect available local/configured speech-to-text backends (with audio-only fallback)."""
    env_cmd = stt_command or os.environ.get("SKYLIN_STT_CMD")
    env_url = stt_url or os.environ.get("SKYLIN_STT_URL")
    available: list[str] = []

    if env_cmd:
        available.append("custom")
    for binary in ("whisper-cli", "whisper-cpp", "whisper"):
        if which(binary):
            available.append(binary)
    for mod in ("faster_whisper", "whisper", "vosk"):
        if _has_python_module(mod):
            name = f"python:{mod}"
            if name not in available:
                available.append(name)
    if which("pocketsphinx"):
        available.append("pocketsphinx")
    if env_url:
        available.append("http")
    available.append("audio-only")

    return {
        "active": available[0],
        "available": available,
        "hasLocalTextStt": available[0] != "audio-only",
    }


def _transcribe_http(wav_path: Path, url: str, api_key: str | None = None) -> str:
    boundary = f"----skylin-{uuid.uuid4().hex}"
    model = os.environ.get("SKYLIN_STT_MODEL", "whisper-1")
    wav_bytes = wav_path.read_bytes()
    body = bytearray()
    body.extend(f"--{boundary}\r\n".encode("ascii"))
    body.extend(b'Content-Disposition: form-data; name="model"\r\n\r\n')
    body.extend(f"{model}\r\n".encode("utf-8"))
    body.extend(f"--{boundary}\r\n".encode("ascii"))
    body.extend(
        f'Content-Disposition: form-data; name="file"; filename="{wav_path.name}"\r\n'
        "Content-Type: audio/wav\r\n\r\n".encode("ascii")
    )
    body.extend(wav_bytes)
    body.extend(f"\r\n--{boundary}--\r\n".encode("ascii"))

    headers = {"Content-Type": f"multipart/form-data; boundary={boundary}"}
    token = api_key or os.environ.get("SKYLIN_STT_API_KEY")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=bytes(body), headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=30.0) as resp:
        raw = resp.read().decode("utf-8", errors="replace").strip()
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict) and "text" in parsed:
            return str(parsed["text"]).strip()
    except json.JSONDecodeError:
        pass
    return raw


def transcribe_wav(
    wav_path: Path | str,
    *,
    stt_command: str | None = None,
    stt_url: str | None = None,
    api_key: str | None = None,
    which: Callable[[str], str | None] = shutil.which,
) -> dict[str, Any]:
    """Transcribe a WAV file using the best detected STT backend, or return audio-only fallback."""
    path = Path(wav_path)
    info = detect_stt_backends(which=which, stt_command=stt_command, stt_url=stt_url)
    env_cmd = stt_command or os.environ.get("SKYLIN_STT_CMD")
    env_url = stt_url or os.environ.get("SKYLIN_STT_URL")

    # 1. Custom command template (supports {file} placeholder or appends path)
    if env_cmd:
        try:
            tokens = shlex.split(env_cmd)
            if any("{file}" in t for t in tokens):
                cmd = [t.replace("{file}", str(path)) for t in tokens]
            else:
                cmd = [*tokens, str(path)]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
            if proc.returncode == 0:
                return {
                    "engine": "custom",
                    "transcript": proc.stdout.strip(),
                    "audioPath": str(path),
                }
        except Exception:
            pass

    # 2. whisper-cli / whisper-cpp / whisper CLIs
    for binary in ("whisper-cli", "whisper-cpp"):
        if which(binary):
            model = os.environ.get("SKYLIN_WHISPER_MODEL", "")
            cmd = [binary, "-f", str(path), "-nt"]
            if model:
                cmd.extend(["-m", model])
            try:
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
                if proc.returncode == 0 and proc.stdout.strip():
                    return {
                        "engine": binary,
                        "transcript": proc.stdout.strip(),
                        "audioPath": str(path),
                    }
            except Exception:
                pass

    if which("whisper"):
        try:
            out_dir = path.parent
            proc = subprocess.run(
                ["whisper", str(path), "--output_format", "txt", "--output_dir", str(out_dir)],
                capture_output=True,
                text=True,
                timeout=90,
            )
            txt_path = out_dir / f"{path.stem}.txt"
            if proc.returncode == 0 and txt_path.is_file():
                text = txt_path.read_text(encoding="utf-8").strip()
                try:
                    txt_path.unlink()
                except OSError:
                    pass
                return {"engine": "whisper", "transcript": text, "audioPath": str(path)}
        except Exception:
            pass

    # 3. Python faster_whisper
    if _has_python_module("faster_whisper"):
        try:
            from faster_whisper import WhisperModel  # type: ignore

            model_size = os.environ.get("SKYLIN_WHISPER_MODEL", "base.en")
            model = WhisperModel(model_size, device="cpu", compute_type="int8")
            segments, _ = model.transcribe(str(path), beam_size=1)
            text = " ".join(seg.text.strip() for seg in segments).strip()
            return {"engine": "faster_whisper", "transcript": text, "audioPath": str(path)}
        except Exception:
            pass

    # 4. Pocketsphinx CLI
    if which("pocketsphinx"):
        try:
            proc = subprocess.run(
                ["pocketsphinx", "single", str(path)],
                capture_output=True,
                text=True,
                timeout=30,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                return {
                    "engine": "pocketsphinx",
                    "transcript": proc.stdout.strip(),
                    "audioPath": str(path),
                }
        except Exception:
            pass

    # 5. Optional HTTP OpenAI-compatible STT endpoint
    if env_url:
        try:
            text = _transcribe_http(path, env_url, api_key=api_key)
            return {"engine": "http", "transcript": text, "audioPath": str(path)}
        except Exception as exc:
            return {
                "engine": "audio-only",
                "transcript": None,
                "audioPath": str(path),
                "warning": f"HTTP STT failed ({exc}); returning raw audio path.",
            }

    # 6. Zero-download multimodal fallback
    return {
        "engine": "audio-only",
        "transcript": None,
        "audioPath": str(path),
        "availableBackends": info["available"],
        "hint": (
            "No local STT engine is installed. Pass audioPath directly to a multimodal agent, "
            "or set SKYLIN_STT_CMD / SKYLIN_STT_URL, or install whisper-cli / faster-whisper."
        ),
    }


def strip_wake_word(text: str, wake_word: str | None = None) -> tuple[bool, str]:
    """Strip an optional wake word prefix (e.g. 'skylin', 'hey skylin').

    Returns (matched, cleaned_text). When wake_word is None/empty, always matches.
    """
    cleaned = " ".join(text.strip().split())
    if not cleaned:
        return False, ""
    if not wake_word:
        return True, cleaned
    ww = re.escape(wake_word.strip().lower())
    pattern = re.compile(rf"^(?:hey\s+|ok\s+)?{ww}[\s,.:;!?-]*(.*)$", re.IGNORECASE)
    m = pattern.match(cleaned)
    if not m:
        return False, cleaned
    return True, m.group(1).strip()


def _normalize_spoken_url(raw: str) -> str:
    candidate = raw.strip().rstrip(".,!?")
    candidate = re.sub(r"\s+dot\s+", ".", candidate, flags=re.IGNORECASE)
    candidate = re.sub(r"\s+", "", candidate)
    if not re.match(r"^[a-z]+://", candidate, re.IGNORECASE):
        candidate = f"https://{candidate}"
    return candidate


def parse_voice_command(text: str, *, wake_word: str | None = None) -> dict[str, Any]:
    """Parse a spoken phrase into a deterministic background-first SkyLin tool call or agent prompt."""
    matched, cleaned = strip_wake_word(text, wake_word=wake_word)
    if not matched or not cleaned:
        return {"kind": "ignored", "matchedWakeWord": matched, "text": cleaned}

    low = cleaned.lower().rstrip(".,!?")

    if low in ("stop listening", "voice stop", "stop voice", "stop voice mode"):
        return {"kind": "tool", "tool": "voice", "args": {"action": "stop"}, "text": cleaned}

    if any(p in low for p in ("what did you do", "what are you doing", "show history", "memory summary", "recent actions")):
        return {"kind": "tool", "tool": "memory", "args": {"action": "summary"}, "text": cleaned}

    if low in ("status", "skylin status", "check status"):
        return {"kind": "tool", "tool": "status", "args": {}, "text": cleaned}

    # Media controls via background-safe MPRIS D-Bus
    mpris_map = {
        "play": "play",
        "resume": "play",
        "resume music": "play",
        "pause": "pause",
        "pause music": "pause",
        "play pause": "play_pause",
        "toggle playback": "play_pause",
        "next": "next",
        "next track": "next",
        "next song": "next",
        "skip": "next",
        "previous": "previous",
        "previous track": "previous",
        "previous song": "previous",
    }
    if low in mpris_map:
        return {
            "kind": "tool",
            "tool": "actions",
            "args": {"action": "mpris", "mprisAction": mpris_map[low]},
            "text": cleaned,
        }

    # Browser navigation (100% background-safe CDP)
    m_url = re.match(r"^(?:go to|navigate to|open url|visit)\s+(.+)$", cleaned, re.IGNORECASE)
    if m_url:
        url = _normalize_spoken_url(m_url.group(1))
        return {
            "kind": "tool",
            "tool": "browser",
            "args": {"action": "navigate", "url": url},
            "text": cleaned,
        }

    # Scroll
    if low in ("scroll down", "page down"):
        return {"kind": "tool", "tool": "scroll", "args": {"dy": 600}, "text": cleaned}
    if low in ("scroll up", "page up"):
        return {"kind": "tool", "tool": "scroll", "args": {"dy": -600}, "text": cleaned}

    # Open / launch app (supports "in background")
    m_launch = re.match(r"^(?:open|launch|start)\s+(.+)$", cleaned, re.IGNORECASE)
    if m_launch:
        target = m_launch.group(1).strip().rstrip(".,!?")
        bg = False
        m_bg = re.match(r"^(.+?)\s+(?:in\s+(?:the\s+)?background|background)$", target, re.IGNORECASE)
        if m_bg:
            target = m_bg.group(1).strip()
            bg = True
        if target and " " not in target or (bg and target):
            return {
                "kind": "tool",
                "tool": "launch",
                "args": {"target": target.lower(), "background": bg},
                "text": cleaned,
            }

    # Dictate / type text
    m_type = re.match(r"^(?:type|dictate)\s+(.+)$", cleaned, re.IGNORECASE)
    if m_type:
        return {
            "kind": "tool",
            "tool": "type",
            "args": {"text": m_type.group(1).strip()},
            "text": cleaned,
        }

    return {"kind": "agent_prompt", "text": cleaned}


class VoiceManager:
    """Thread-safe opt-in voice input manager enabling simultaneous hands-free control."""

    def __init__(
        self,
        *,
        dispatcher: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
        memory: Any = None,
        recorder_fn: Callable[..., dict[str, Any]] | None = None,
        transcribe_fn: Callable[..., dict[str, Any]] | None = None,
        which: Callable[[str], str | None] = shutil.which,
    ) -> None:
        settings = load_settings()
        self._dispatcher = dispatcher
        self._memory = memory
        self._recorder_fn = recorder_fn or record_utterance
        self._transcribe_fn = transcribe_fn or transcribe_wav
        self._which = which
        self._lock = threading.RLock()
        self._inbox: deque[dict[str, Any]] = deque(maxlen=MAX_INBOX_ITEMS)
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._listening = False
        self._wake_word: str | None = settings.get("voiceWakeWord")
        self._auto_dispatch: bool = bool(settings.get("voiceAutoDispatch", False))
        self._energy_threshold: float = float(settings.get("voiceEnergyThreshold", 450))
        self._silence_seconds: float = float(settings.get("voiceSilenceSeconds", 1.2))
        self._max_duration: float = float(settings.get("voiceMaxDurationSeconds", 15.0))
        self._stt_command: str | None = settings.get("voiceSttCommand")
        self._reminder_enabled: bool = bool(settings.get("voiceReminderEnabled", True))
        self._last_error: str | None = None
        self._last_heard: dict[str, Any] | None = None

    def status(self) -> dict[str, Any]:
        rec = detect_audio_recorder(which=self._which)
        stt = detect_stt_backends(which=self._which, stt_command=self._stt_command)
        with self._lock:
            return {
                "ok": True,
                "backgroundSafe": True,
                "available": rec is not None,
                "recorder": rec,
                "stt": stt,
                "listening": self._listening,
                "wakeWord": self._wake_word,
                "autoDispatch": self._auto_dispatch,
                "inboxCount": len(self._inbox),
                "reminderEnabled": self._reminder_enabled,
                "lastHeard": dict(self._last_heard) if isinstance(self._last_heard, dict) else None,
                "lastError": self._last_error,
            }

    def _enqueue_and_maybe_execute(
        self,
        *,
        transcript: str | None,
        audio_path: str | None,
        engine: str,
        duration_ms: int = 0,
        auto_dispatch: bool | None = None,
        wake_word: str | None = None,
    ) -> dict[str, Any]:
        use_wake = self._wake_word if wake_word is None else wake_word
        do_exec = self._auto_dispatch if auto_dispatch is None else bool(auto_dispatch)
        entry: dict[str, Any] = {
            "id": f"v-{uuid.uuid4().hex[:8]}",
            "ts": _utc_now(),
            "engine": engine,
            "transcript": transcript,
            "audioPath": audio_path,
            "durationMs": duration_ms,
        }
        if transcript:
            parsed = parse_voice_command(transcript, wake_word=use_wake)
            entry["parsed"] = parsed
            if do_exec and parsed.get("kind") == "tool" and self._dispatcher is not None:
                try:
                    entry["execution"] = self._dispatcher(parsed["tool"], parsed.get("args") or {})
                    entry["executed"] = True
                except Exception as exc:
                    entry["executed"] = False
                    entry["error"] = str(exc)
        else:
            entry["parsed"] = {"kind": "audio_only", "audioPath": audio_path}

        with self._lock:
            self._last_heard = entry
            self._inbox.append(entry)
        return entry

    def listen(
        self,
        *,
        timeout: float = 8.0,
        max_duration: float | None = None,
        silence_seconds: float | None = None,
        energy_threshold: float | None = None,
        auto_dispatch: bool | None = None,
        wake_word: str | None = None,
        keep_audio: bool = True,
    ) -> dict[str, Any]:
        """Record one spoken utterance on demand, transcribe (or return audioPath), and optionally execute."""
        rec = self._recorder_fn(
            timeout=float(timeout),
            max_duration=float(max_duration if max_duration is not None else self._max_duration),
            silence_seconds=float(silence_seconds if silence_seconds is not None else self._silence_seconds),
            energy_threshold=float(energy_threshold if energy_threshold is not None else self._energy_threshold),
            stop_event=self._stop_event,
        )
        if not rec.get("ok"):
            return {"ok": False, "backgroundSafe": True, "error": rec.get("error", "Recording failed")}
        if not rec.get("speechDetected"):
            return {
                "ok": True,
                "backgroundSafe": True,
                "speechDetected": False,
                "message": "No speech detected before timeout.",
            }

        audio_path = rec.get("audioPath")
        stt = self._transcribe_fn(audio_path, stt_command=self._stt_command)
        transcript = stt.get("transcript")
        engine = str(stt.get("engine") or "audio-only")
        if transcript and not keep_audio and audio_path:
            try:
                Path(audio_path).unlink()
                audio_path = None
            except OSError:
                pass

        entry = self._enqueue_and_maybe_execute(
            transcript=transcript,
            audio_path=audio_path,
            engine=engine,
            duration_ms=int(rec.get("durationMs", 0)),
            auto_dispatch=auto_dispatch,
            wake_word=wake_word,
        )
        out: dict[str, Any] = {
            "ok": True,
            "backgroundSafe": True,
            "speechDetected": True,
            **entry,
        }
        if stt.get("hint"):
            out["hint"] = stt["hint"]
        if stt.get("warning"):
            out["warning"] = stt["warning"]
        return out

    def _listen_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                res = self.listen(timeout=4.0, keep_audio=True)
                if not res.get("ok"):
                    with self._lock:
                        self._last_error = res.get("error")
                    time.sleep(0.5)
            except Exception as exc:
                with self._lock:
                    self._last_error = str(exc)
                time.sleep(0.5)
        with self._lock:
            self._listening = False

    def start(
        self,
        *,
        wake_word: str | None = None,
        auto_dispatch: bool | None = None,
        energy_threshold: float | None = None,
        silence_seconds: float | None = None,
    ) -> dict[str, Any]:
        """Start opt-in continuous background listening for simultaneous voice control."""
        rec = detect_audio_recorder(which=self._which)
        if not rec:
            return {
                "ok": False,
                "backgroundSafe": True,
                "error": "No microphone recorder found (tried pw-record, arecord, ffmpeg).",
            }
        with self._lock:
            if wake_word is not None:
                self._wake_word = wake_word.strip() or None
            if auto_dispatch is not None:
                self._auto_dispatch = bool(auto_dispatch)
            if energy_threshold is not None:
                self._energy_threshold = float(energy_threshold)
            if silence_seconds is not None:
                self._silence_seconds = float(silence_seconds)
            if self._listening and self._thread and self._thread.is_alive():
                return {**self.status(), "alreadyListening": True}
            self._stop_event.clear()
            self._last_error = None
            self._listening = True
            self._thread = threading.Thread(target=self._listen_loop, name="skylin-voice", daemon=True)
            self._thread.start()
        return {**self.status(), "started": True}

    def stop(self) -> dict[str, Any]:
        """Stop continuous background listening immediately."""
        self._stop_event.set()
        with self._lock:
            thread = self._thread
            was_listening = self._listening
            self._listening = False
            self._thread = None
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        return {
            "ok": True,
            "backgroundSafe": True,
            "stopped": was_listening,
            "listening": False,
        }

    def poll(self, *, limit: int = 20, clear: bool = True) -> dict[str, Any]:
        """Read queued voice utterances/commands for the AI agent."""
        n = max(1, min(MAX_INBOX_ITEMS, int(limit)))
        with self._lock:
            items = list(self._inbox)[-n:]
            if clear:
                if n >= len(self._inbox):
                    self._inbox.clear()
                else:
                    for _ in range(n):
                        self._inbox.pop()
            remaining = len(self._inbox)
        return {
            "ok": True,
            "backgroundSafe": True,
            "items": items,
            "count": len(items),
            "remaining": remaining,
        }

    def command(self, text: str, *, execute: bool = True, wake_word: str | None = None) -> dict[str, Any]:
        """Route a transcribed or agent-supplied voice command through SkyLin's parser."""
        cleaned = (text or "").strip()
        if not cleaned:
            raise ValueError("Provide non-empty `text` for voice command.")
        entry = self._enqueue_and_maybe_execute(
            transcript=cleaned,
            audio_path=None,
            engine="text",
            duration_ms=0,
            auto_dispatch=execute,
            wake_word=wake_word,
        )
        return {"ok": True, "backgroundSafe": True, **entry}
