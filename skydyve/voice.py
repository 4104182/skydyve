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

from skydyve.config import VOICE_DIR, ensure_dirs, load_settings, save_settings

SAMPLE_RATE = 16000
CHANNELS = 1
SAMPLE_WIDTH = 2  # 16-bit signed LE
CHUNK_MS = 100
CHUNK_BYTES = int(SAMPLE_RATE * SAMPLE_WIDTH * CHANNELS * (CHUNK_MS / 1000.0))  # 3200 bytes
MAX_SAVED_CLIPS = 20
MAX_INBOX_ITEMS = 50
VALID_VOICE_MODES = ("agent", "hybrid", "local")
VALID_INCLUDE_AUDIO = ("auto", "always", "never")
_UNSET = object()


def _normalize_include_audio(value: Any) -> str:
    if value is None:
        return "auto"
    if isinstance(value, bool):
        return "always" if value else "never"
    norm = str(value).strip().lower()
    if norm in VALID_INCLUDE_AUDIO:
        return norm
    raise ValueError(f"Invalid includeAudio value {value!r}; expected one of {VALID_INCLUDE_AUDIO}.")


def _compute_suggested_threshold(noise_floor: float, peak_noise: float = 0.0, default: float = 450.0) -> float:
    if noise_floor <= 0 and peak_noise <= 0:
        return float(default)
    candidate = max(peak_noise * 1.6, noise_floor * 2.5, noise_floor + 150.0)
    return round(max(200.0, min(2500.0, candidate)), 1)


def _build_optimization_hints(
    *,
    noise_floor: float,
    avg_speech: float,
    peak_rms: float,
    clipped: bool,
    threshold: float,
    suggested_threshold: float,
) -> list[str]:
    hints: list[str] = []
    if clipped or peak_rms >= 31000.0:
        hints.append("Audio clipped (peakRms >= 31000); ask user to lower mic input gain.")
    if noise_floor > 0 and noise_floor >= threshold * 0.8:
        hints.append(
            f"Ambient noise ({noise_floor} RMS) is close to energyThreshold ({threshold}); "
            f"call voice configure with energyThreshold={suggested_threshold}."
        )
    if avg_speech > 0 and avg_speech < threshold * 1.3:
        hints.append(
            "Speech level is close to threshold; consider lowering energyThreshold or running voice calibrate."
        )
    return hints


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
    level_callback: Callable[[float, bool], None] | None = None,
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
    noise_rms_samples: list[float] = []
    speech_rms_samples: list[float] = []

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
                    speech_rms_samples.append(rms)
                else:
                    noise_rms_samples.append(rms)
                    waited_chunks += 1
                    if waited_chunks >= max_wait_chunks:
                        break
            else:
                frames.append(chunk)
                speech_chunks += 1
                if rms < energy_threshold:
                    silence_chunks += 1
                    if silence_chunks >= max_silence_chunks:
                        if level_callback is not None:
                            try:
                                level_callback(rms, speech_started)
                            except Exception:
                                pass
                        break
                else:
                    silence_chunks = 0
                    speech_rms_samples.append(rms)
                if speech_chunks >= max_speech_chunks:
                    if level_callback is not None:
                        try:
                            level_callback(rms, speech_started)
                        except Exception:
                            pass
                    break
            if level_callback is not None:
                try:
                    level_callback(rms, speech_started)
                except Exception:
                    pass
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

    noise_floor = round(sum(noise_rms_samples) / len(noise_rms_samples), 1) if noise_rms_samples else 0.0
    avg_speech = round(sum(speech_rms_samples) / len(speech_rms_samples), 1) if speech_rms_samples else 0.0
    clipped = bool(peak_rms >= 31000.0)
    suggested_threshold = (
        _compute_suggested_threshold(noise_floor, default=float(energy_threshold))
        if noise_floor > 0
        else float(energy_threshold)
    )
    telemetry = {
        "peakRms": round(peak_rms, 1),
        "noiseFloorRms": noise_floor,
        "avgSpeechRms": avg_speech,
        "clipped": clipped,
        "suggestedThreshold": suggested_threshold,
    }

    if not speech_started or not frames:
        return {
            "ok": True,
            "speechDetected": False,
            "audioPath": None,
            "durationMs": 0,
            "recorder": rec_name,
            **telemetry,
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
        "recorder": rec_name,
        **telemetry,
    }


def calibrate_microphone(
    *,
    duration: float = 2.0,
    recorder: str | None = None,
    pcm_stream: Any = None,
) -> dict[str, Any]:
    """Sample ambient microphone noise and recommend a VAD energyThreshold."""
    if pcm_stream is None:
        rec_name = recorder or detect_audio_recorder()
        if not rec_name:
            return {
                "ok": False,
                "backgroundSafe": True,
                "error": "No microphone recorder found (tried pw-record, arecord, ffmpeg).",
            }
    else:
        rec_name = recorder or "stream"

    clamped = max(0.3, min(10.0, float(duration)))
    target_chunks = max(3, int(round(clamped * 1000.0 / CHUNK_MS)))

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

    samples: list[float] = []
    try:
        for _ in range(target_chunks):
            chunk = stream.read(CHUNK_BYTES)
            if not chunk:
                break
            samples.append(compute_rms_s16le(chunk))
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

    ambient = round(sum(samples) / len(samples), 1) if samples else 0.0
    peak_noise = round(max(samples), 1) if samples else 0.0
    recommended = _compute_suggested_threshold(ambient, peak_noise=peak_noise, default=450.0)
    return {
        "ok": True,
        "backgroundSafe": True,
        "recorder": rec_name,
        "durationMs": len(samples) * CHUNK_MS,
        "ambientRms": ambient,
        "peakNoiseRms": peak_noise,
        "recommendedThreshold": recommended,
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
    env_cmd = stt_command or os.environ.get("SKYDYVE_STT_CMD")
    env_url = stt_url or os.environ.get("SKYDYVE_STT_URL")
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
    boundary = f"----skydyve-{uuid.uuid4().hex}"
    model = os.environ.get("SKYDYVE_STT_MODEL", "whisper-1")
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
    token = api_key or os.environ.get("SKYDYVE_STT_API_KEY")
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
    env_cmd = stt_command or os.environ.get("SKYDYVE_STT_CMD")
    env_url = stt_url or os.environ.get("SKYDYVE_STT_URL")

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
            model = os.environ.get("SKYDYVE_WHISPER_MODEL", "")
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

            model_size = os.environ.get("SKYDYVE_WHISPER_MODEL", "base.en")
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
            "or set SKYDYVE_STT_CMD / SKYDYVE_STT_URL, or install whisper-cli / faster-whisper."
        ),
    }


def strip_wake_word(text: str, wake_word: str | None = None) -> tuple[bool, str]:
    """Strip an optional wake word prefix (e.g. 'skydyve', 'hey skydyve').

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
    """Parse a spoken phrase into a deterministic background-first Skydyve tool call or agent prompt."""
    matched, cleaned = strip_wake_word(text, wake_word=wake_word)
    if not matched or not cleaned:
        return {"kind": "ignored", "matchedWakeWord": matched, "text": cleaned}

    low = cleaned.lower().rstrip(".,!?")

    if low in ("stop listening", "voice stop", "stop voice", "stop voice mode"):
        return {"kind": "tool", "tool": "voice", "args": {"action": "stop"}, "text": cleaned}

    if any(p in low for p in ("what did you do", "what are you doing", "show history", "memory summary", "recent actions")):
        return {"kind": "tool", "tool": "memory", "args": {"action": "summary"}, "text": cleaned}

    if low in ("status", "skydyve status", "check status"):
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
    """Thread-safe voice input manager enabling simultaneous hands-free control."""

    def __init__(
        self,
        *,
        dispatcher: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
        memory: Any = None,
        recorder_fn: Callable[..., dict[str, Any]] | None = None,
        transcribe_fn: Callable[..., dict[str, Any]] | None = None,
        calibrate_fn: Callable[..., dict[str, Any]] | None = None,
        settings_path: Path | None = None,
        which: Callable[[str], str | None] = shutil.which,
        state_callback: Callable[[], None] | None = None,
    ) -> None:
        self._settings_path = settings_path
        settings = load_settings(settings_path)
        self._dispatcher = dispatcher
        self._memory = memory
        self._recorder_fn = recorder_fn or record_utterance
        self._transcribe_fn = transcribe_fn or transcribe_wav
        self._calibrate_fn = calibrate_fn or calibrate_microphone
        self._which = which
        self._lock = threading.RLock()
        self._inbox: deque[dict[str, Any]] = deque(maxlen=MAX_INBOX_ITEMS)
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._listening = False
        self._ptt_stop_event = threading.Event()
        self._ptt_thread: threading.Thread | None = None
        self._ptt_running = False
        self._state_callback = state_callback
        self._state = "ready"
        self._level = 0.0
        self._last_notify = 0.0
        self._auto_start: bool = bool(settings.get("voiceAutoStart", True))
        self._state = "ready" if self._auto_start else "muted"
        raw_mode = str(settings.get("voiceMode") or "agent").strip().lower()
        self._mode: str = raw_mode if raw_mode in VALID_VOICE_MODES else "agent"
        try:
            self._include_audio: str = _normalize_include_audio(settings.get("voiceIncludeAudio", "auto"))
        except ValueError:
            self._include_audio = "auto"
        self._wake_word: str | None = settings.get("voiceWakeWord")
        self._auto_dispatch: bool = bool(settings.get("voiceAutoDispatch", False))
        self._energy_threshold: float = float(settings.get("voiceEnergyThreshold", 450))
        self._silence_seconds: float = float(settings.get("voiceSilenceSeconds", 1.2))
        self._max_duration: float = float(settings.get("voiceMaxDurationSeconds", 15.0))
        self._stt_command: str | None = settings.get("voiceSttCommand")
        self._stt_url: str | None = None
        self._reminder_enabled: bool = bool(settings.get("voiceReminderEnabled", True))
        self._last_error: str | None = None
        self._last_heard: dict[str, Any] | None = None

    def set_state_callback(self, callback: Callable[[], None] | None) -> None:
        self._state_callback = callback

    def _emit_state(self, *, force: bool = True) -> None:
        cb = self._state_callback
        if cb is None:
            return
        now = time.monotonic()
        with self._lock:
            if not force and (now - self._last_notify) < 0.12:
                return
            self._last_notify = now
        try:
            cb()
        except Exception:
            pass

    def _restore_idle_state(self) -> None:
        with self._lock:
            if self._ptt_running:
                self._state = "capturing"
            elif self._listening and not self._stop_event.is_set():
                self._state = "listening"
            elif not self._auto_start:
                self._state = "muted"
            else:
                self._state = "ready"
            self._level = 0.0

    def _on_level(self, rms: float, speech_started: bool) -> None:
        with self._lock:
            threshold = max(1.0, self._energy_threshold * 4.0)
            self._level = round(min(1.0, float(rms) / threshold), 3)
            changed = False
            if speech_started and self._state != "capturing":
                self._state = "capturing"
                changed = True
        self._emit_state(force=changed)

    def status(self) -> dict[str, Any]:
        rec = detect_audio_recorder(which=self._which)
        stt = detect_stt_backends(
            which=self._which,
            stt_command=self._stt_command,
            stt_url=self._stt_url,
        )
        mode = self._mode
        powered_by = {"agent": "model", "hybrid": "model+local", "local": "local"}.get(mode, "model")
        if mode == "agent":
            # Agent mode is primarily powered by the model using Skydyve: raw audio
            # is handed to that model; local STT is only used in hybrid/local mode.
            stt = {
                **stt,
                "active": "audio-only",
                "localAvailable": list(stt.get("available") or []),
                "deferredToModel": True,
            }
        with self._lock:
            return {
                "ok": True,
                "backgroundSafe": True,
                "available": rec is not None,
                "recorder": rec,
                "stt": stt,
                "mode": self._mode,
                "poweredBy": powered_by,
                "agentPowered": self._mode in ("agent", "hybrid") or not stt["hasLocalTextStt"],
                "includeAudio": self._include_audio,
                "energyThreshold": self._energy_threshold,
                "silenceSeconds": self._silence_seconds,
                "maxDuration": self._max_duration,
                "sttCommand": self._stt_command,
                "listening": self._listening,
                "listeningContinuous": self._listening,
                "pushToTalkRunning": self._ptt_running,
                "state": (
                    "unavailable"
                    if rec is None and self._state in ("ready", "listening", "capturing")
                    else self._state
                ),
                "level": round(float(self._level), 3),
                "autoStart": self._auto_start,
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
        acoustic: dict[str, Any] | None = None,
        include_audio: str | None = None,
    ) -> dict[str, Any]:
        use_wake = self._wake_word if wake_word is None else wake_word
        use_include = _normalize_include_audio(include_audio) if include_audio is not None else self._include_audio
        if self._mode == "agent":
            do_exec = bool(auto_dispatch) if auto_dispatch is not None else False
        else:
            do_exec = self._auto_dispatch if auto_dispatch is None else bool(auto_dispatch)

        entry: dict[str, Any] = {
            "id": f"v-{uuid.uuid4().hex[:8]}",
            "ts": _utc_now(),
            "engine": engine,
            "transcript": transcript,
            "audioPath": audio_path,
            "durationMs": duration_ms,
            "includeAudio": use_include,
        }
        if acoustic is not None:
            entry["acoustic"] = acoustic
            hints = _build_optimization_hints(
                noise_floor=float(acoustic.get("noiseFloorRms", 0.0)),
                avg_speech=float(acoustic.get("avgSpeechRms", 0.0)),
                peak_rms=float(acoustic.get("peakRms", 0.0)),
                clipped=bool(acoustic.get("clipped", False)),
                threshold=self._energy_threshold,
                suggested_threshold=float(acoustic.get("suggestedThreshold", self._energy_threshold)),
            )
        else:
            hints = []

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
            parsed = {"kind": "audio_only", "audioPath": audio_path}
            entry["parsed"] = parsed

        entry["agentHandoff"] = {
            "mode": self._mode,
            "needsTranscription": transcript is None,
            "needsInterpretation": (transcript is None)
            or (self._mode == "agent")
            or (parsed.get("kind") == "agent_prompt"),
            "optimizationHints": hints,
            "recommendedFlow": (
                "Listen to the attached MCP audio block or read audioPath, interpret the user's "
                "intent with memory + desktop/browser context, execute background-first Skydyve tools, "
                "and call voice { action: 'resolve', id, transcript, intent } to log the utterance."
                if transcript is None
                else "Interpret the transcript with memory + desktop/browser context, execute "
                "background-first Skydyve tools, and optionally tune VAD via voice configure."
            ),
            "poweredBy": {"agent": "model", "hybrid": "model+local", "local": "local"}.get(self._mode, "model"),
        }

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
        include_audio: str | None = None,
        _stop_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Record one spoken utterance on demand, transcribe (or return audioPath), and hand off to agent."""
        use_include = _normalize_include_audio(include_audio) if include_audio is not None else self._include_audio
        use_threshold = float(energy_threshold if energy_threshold is not None else self._energy_threshold)
        stop_ev = _stop_event if _stop_event is not None else self._stop_event
        with self._lock:
            self._state = "listening" if (self._listening and not self._ptt_running) else "capturing"
            self._level = 0.0
        self._emit_state()
        rec_kwargs = dict(
            timeout=float(timeout),
            max_duration=float(max_duration if max_duration is not None else self._max_duration),
            silence_seconds=float(silence_seconds if silence_seconds is not None else self._silence_seconds),
            energy_threshold=use_threshold,
            stop_event=stop_ev,
            level_callback=self._on_level,
        )
        try:
            rec = self._recorder_fn(**rec_kwargs)
        except TypeError:
            rec_kwargs.pop("level_callback", None)
            rec = self._recorder_fn(**rec_kwargs)
        if not rec.get("ok"):
            with self._lock:
                self._last_error = rec.get("error", "Recording failed")
            self._restore_idle_state()
            self._emit_state()
            return {"ok": False, "backgroundSafe": True, "error": rec.get("error", "Recording failed")}

        acoustic = {
            "peakRms": rec.get("peakRms", 0.0),
            "noiseFloorRms": rec.get("noiseFloorRms", 0.0),
            "avgSpeechRms": rec.get("avgSpeechRms", 0.0),
            "clipped": bool(rec.get("clipped", False)),
            "suggestedThreshold": rec.get("suggestedThreshold", use_threshold),
        }
        if not rec.get("speechDetected"):
            self._restore_idle_state()
            self._emit_state()
            return {
                "ok": True,
                "backgroundSafe": True,
                "speechDetected": False,
                "includeAudio": use_include,
                "acoustic": acoustic,
                "message": "No speech detected before timeout.",
            }

        with self._lock:
            self._state = "processing"
            self._level = 0.0
        self._emit_state()
        audio_path = rec.get("audioPath")
        if self._mode == "agent":
            # Default: the consuming model hears the raw audio and interprets it.
            # Local STT is reserved for opt-in hybrid/local modes.
            stt = {
                "engine": "audio-only",
                "transcript": None,
                "audioPath": audio_path,
                "poweredBy": "model",
                "deferredToModel": True,
            }
        else:
            stt = self._transcribe_fn(audio_path, stt_command=self._stt_command, stt_url=self._stt_url)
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
            acoustic=acoustic,
            include_audio=use_include,
        )
        self._restore_idle_state()
        self._emit_state()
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

    def calibrate(
        self,
        *,
        duration: float = 2.0,
        apply: bool = True,
        persist: bool = False,
        recorder_fn: Callable[..., dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Measure ambient room noise and optionally apply/persist the recommended VAD threshold."""
        fn = recorder_fn or self._calibrate_fn
        res = fn(duration=float(duration))
        if not res.get("ok"):
            return {"ok": False, "backgroundSafe": True, "error": res.get("error", "Calibration failed")}

        with self._lock:
            prev = self._energy_threshold
            if apply and res.get("recommendedThreshold") is not None:
                self._energy_threshold = float(res["recommendedThreshold"])
            current = self._energy_threshold

        persisted = False
        if persist and apply:
            settings = load_settings(self._settings_path)
            settings["voiceEnergyThreshold"] = current
            save_settings(settings, path=self._settings_path)
            persisted = True

        return {
            **res,
            "previousThreshold": prev,
            "energyThreshold": current,
            "applied": bool(apply),
            "persisted": persisted,
        }

    def configure(
        self,
        *,
        mode: str | None = None,
        energy_threshold: float | None = None,
        silence_seconds: float | None = None,
        max_duration: float | None = None,
        wake_word: Any = _UNSET,
        auto_dispatch: bool | None = None,
        stt_command: Any = _UNSET,
        stt_url: Any = _UNSET,
        include_audio: Any = None,
        reminder_enabled: bool | None = None,
        auto_start: bool | None = None,
        persist: bool = False,
    ) -> dict[str, Any]:
        """Dynamically tune Voice Mode settings at runtime and optionally persist to settings.json."""
        updates: dict[str, Any] = {}
        with self._lock:
            if mode is not None:
                norm_mode = str(mode).strip().lower()
                if norm_mode not in VALID_VOICE_MODES:
                    raise ValueError(f"Invalid voice mode {mode!r}; expected one of {VALID_VOICE_MODES}.")
                self._mode = norm_mode
                updates["voiceMode"] = norm_mode
            if energy_threshold is not None:
                val = float(energy_threshold)
                if val <= 0:
                    raise ValueError("energyThreshold must be > 0.")
                self._energy_threshold = val
                updates["voiceEnergyThreshold"] = val
            if silence_seconds is not None:
                val = float(silence_seconds)
                if val < 0.2:
                    raise ValueError("silenceSeconds must be >= 0.2.")
                self._silence_seconds = val
                updates["voiceSilenceSeconds"] = val
            if max_duration is not None:
                val = float(max_duration)
                if val < 1.0:
                    raise ValueError("maxDuration must be >= 1.0.")
                self._max_duration = val
                updates["voiceMaxDurationSeconds"] = val
            if wake_word is not _UNSET:
                cleaned_ww = str(wake_word).strip() if wake_word is not None else ""
                self._wake_word = cleaned_ww or None
                updates["voiceWakeWord"] = self._wake_word
            if auto_dispatch is not None:
                self._auto_dispatch = bool(auto_dispatch)
                updates["voiceAutoDispatch"] = self._auto_dispatch
            if stt_command is not _UNSET:
                cleaned_cmd = str(stt_command).strip() if stt_command is not None else ""
                self._stt_command = cleaned_cmd or None
                updates["voiceSttCommand"] = self._stt_command
            if stt_url is not _UNSET:
                cleaned_url = str(stt_url).strip() if stt_url is not None else ""
                self._stt_url = cleaned_url or None
            if include_audio is not None:
                norm_inc = _normalize_include_audio(include_audio)
                self._include_audio = norm_inc
                updates["voiceIncludeAudio"] = norm_inc
            if reminder_enabled is not None:
                self._reminder_enabled = bool(reminder_enabled)
                updates["voiceReminderEnabled"] = self._reminder_enabled
            if auto_start is not None:
                self._auto_start = bool(auto_start)
                updates["voiceAutoStart"] = self._auto_start

        persisted = False
        if persist and updates:
            settings = load_settings(self._settings_path)
            settings.update(updates)
            save_settings(settings, path=self._settings_path)
            persisted = True
        if auto_start is not None:
            if self._auto_start:
                self.start()
            else:
                self.stop()

        return {**self.status(), "persisted": persisted}

    def resolve(
        self,
        *,
        utterance_id: str | None = None,
        transcript: str | None = None,
        intent: str | None = None,
        tool: str | None = None,
        args: dict[str, Any] | None = None,
        execute: bool = False,
        keep_audio: bool = True,
    ) -> dict[str, Any]:
        """Record the agent's transcription/intent for a captured utterance and optionally execute."""
        with self._lock:
            entry: dict[str, Any] | None = None
            if utterance_id:
                for item in self._inbox:
                    if item.get("id") == utterance_id:
                        entry = item
                        break
                if entry is None and isinstance(self._last_heard, dict) and self._last_heard.get("id") == utterance_id:
                    entry = self._last_heard
            if entry is None:
                entry = {
                    "id": utterance_id or f"v-{uuid.uuid4().hex[:8]}",
                    "ts": _utc_now(),
                    "engine": "agent",
                    "transcript": None,
                    "audioPath": None,
                    "durationMs": 0,
                }
            if transcript is not None:
                entry["transcript"] = str(transcript).strip()
            if intent is not None:
                entry["intent"] = str(intent).strip()
            entry["resolvedBy"] = "agent"
            entry["resolvedAt"] = _utc_now()

            if not keep_audio and entry.get("audioPath"):
                p = Path(str(entry["audioPath"]))
                try:
                    if p.exists():
                        p.unlink()
                    entry["audioDeleted"] = True
                    entry["audioPath"] = None
                except OSError:
                    entry["audioDeleted"] = False

            self._last_heard = entry

        if self._memory is not None:
            try:
                self._memory.record(
                    "voice.resolve",
                    {
                        "id": entry.get("id"),
                        "transcript": entry.get("transcript"),
                        "intent": intent,
                        "tool": tool,
                    },
                    {"ok": True, "resolvedBy": "agent"},
                    duration_ms=0.0,
                )
            except Exception:
                pass

        if execute and self._dispatcher is not None:
            if tool:
                try:
                    entry["execution"] = self._dispatcher(str(tool), dict(args or {}))
                    entry["executed"] = True
                except Exception as exc:
                    entry["executed"] = False
                    entry["error"] = str(exc)
            elif entry.get("transcript"):
                parsed = parse_voice_command(str(entry["transcript"]), wake_word=None)
                entry["parsed"] = parsed
                if parsed.get("kind") == "tool":
                    try:
                        entry["execution"] = self._dispatcher(parsed["tool"], parsed.get("args") or {})
                        entry["executed"] = True
                    except Exception as exc:
                        entry["executed"] = False
                        entry["error"] = str(exc)

        return {"ok": True, "backgroundSafe": True, **entry}

    def _listen_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                res = self.listen(timeout=4.0, keep_audio=True)
                if not res.get("ok"):
                    err = str(res.get("error") or "Recording failed")
                    with self._lock:
                        self._last_error = err
                        if not self._stop_event.is_set():
                            self._state = "error"
                    self._emit_state()
                    time.sleep(0.8)
            except Exception as exc:
                with self._lock:
                    self._last_error = str(exc)
                    if not self._stop_event.is_set():
                        self._state = "error"
                self._emit_state()
                time.sleep(0.8)
        with self._lock:
            self._listening = False
            self._state = "ready" if self._auto_start else "muted"
            self._level = 0.0
        self._emit_state()

    def start(
        self,
        *,
        wake_word: str | None = None,
        auto_dispatch: bool | None = None,
        energy_threshold: float | None = None,
        silence_seconds: float | None = None,
    ) -> dict[str, Any]:
        """Start continuous background listening for simultaneous voice control."""
        rec = detect_audio_recorder(which=self._which)
        if not rec:
            with self._lock:
                self._last_error = "No microphone recorder found (tried pw-record, arecord, ffmpeg)."
                self._state = "unavailable"
            self._emit_state()
            return {
                "ok": False,
                "backgroundSafe": True,
                "error": "No microphone recorder found (tried pw-record, arecord, ffmpeg).",
                "state": "unavailable",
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
            self._state = "listening"
            self._level = 0.0
            self._thread = threading.Thread(target=self._listen_loop, name="skydyve-voice", daemon=True)
            self._thread.start()
        self._emit_state()
        return {**self.status(), "started": True}

    def stop(self) -> dict[str, Any]:
        """Stop continuous listening and any in-flight push-to-talk capture."""
        self._stop_event.set()
        self._ptt_stop_event.set()
        with self._lock:
            thread = self._thread
            ptt_thread = self._ptt_thread
            was_listening = self._listening
            self._listening = False
            self._thread = None
            self._ptt_running = False
            self._ptt_thread = None
        for t in (thread, ptt_thread):
            if t is not None and t.is_alive() and t is not threading.current_thread():
                t.join(timeout=2.0)
        self._restore_idle_state()
        self._emit_state()
        return {
            "ok": True,
            "backgroundSafe": True,
            "stopped": was_listening,
            "listening": False,
            "state": self.status().get("state"),
        }

    def _persist_auto_start(self, enabled: bool) -> bool:
        settings = load_settings(self._settings_path)
        settings["voiceAutoStart"] = bool(enabled)
        save_settings(settings, path=self._settings_path)
        return True

    def mute(self, *, persist: bool = True) -> dict[str, Any]:
        """Stop listening and optionally persist mute (voiceAutoStart=false)."""
        self.stop()
        with self._lock:
            self._auto_start = False
            self._state = "muted"
            self._level = 0.0
        if persist:
            self._persist_auto_start(False)
        self._emit_state()
        return {**self.status(), "muted": True, "persisted": bool(persist)}

    def unmute(self, *, persist: bool = True) -> dict[str, Any]:
        """Clear persisted mute and start continuous listening."""
        with self._lock:
            self._auto_start = True
        if persist:
            self._persist_auto_start(True)
        res = self.start()
        return {**self.status(), **res, "muted": False, "persisted": bool(persist)}

    def push_to_talk(self, *, timeout: float = 8.0) -> dict[str, Any]:
        """Capture one utterance in the background without enabling continuous listening."""
        rec = detect_audio_recorder(which=self._which)
        if not rec:
            return {
                "ok": False,
                "backgroundSafe": True,
                "error": "No microphone recorder found (tried pw-record, arecord, ffmpeg).",
            }
        with self._lock:
            if self._listening:
                return {**self.status(), "alreadyListening": True}
            if self._ptt_running and self._ptt_thread and self._ptt_thread.is_alive():
                return {**self.status(), "alreadyListening": True}
            self._ptt_stop_event = threading.Event()
            self._ptt_running = True
            self._state = "capturing"
            self._level = 0.0
            ev = self._ptt_stop_event
            thread = threading.Thread(
                target=self._ptt_worker,
                args=(float(timeout), ev),
                name="skydyve-voice-ptt",
                daemon=True,
            )
            self._ptt_thread = thread
            thread.start()
        self._emit_state()
        return {**self.status(), "started": True, "backgroundSafe": True}

    def _ptt_worker(self, timeout: float, ev: threading.Event) -> None:
        try:
            self.listen(timeout=timeout, _stop_event=ev)
        except Exception as exc:
            with self._lock:
                self._last_error = str(exc)
        finally:
            with self._lock:
                self._ptt_running = False
                self._ptt_thread = None
            self._restore_idle_state()
            self._emit_state()

    def poll(self, *, limit: int = 20, clear: bool = True, include_audio: str | None = None) -> dict[str, Any]:
        """Read queued voice utterances/commands for the AI agent."""
        use_include = _normalize_include_audio(include_audio) if include_audio is not None else self._include_audio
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
            "includeAudio": use_include,
            "items": items,
            "count": len(items),
            "remaining": remaining,
        }

    def command(self, text: str, *, execute: bool = True, wake_word: str | None = None) -> dict[str, Any]:
        """Route a transcribed or agent-supplied voice command through Skydyve's parser."""
        cleaned = (text or "").strip()
        if not cleaned:
            raise ValueError("Provide non-empty `text` for voice command.")
        entry = self._enqueue_and_maybe_execute(
            transcript=cleaned,
            audio_path=None,
            engine="text",
            duration_ms=0,
            auto_dispatch=execute,
            wake_word="" if wake_word is None else wake_word,
        )
        return {"ok": True, "backgroundSafe": True, **entry}
