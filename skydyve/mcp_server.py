"""Zero-dependency stdio MCP JSON-RPC 2.0 server for Skydyve."""

from __future__ import annotations

import base64
import json


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"Non-finite JSON constant not allowed: {value}")
import sys
import threading
import uuid
from pathlib import Path
from typing import Any, Callable

from skydyve import __version__
from skydyve.config import set_process_name
from skydyve.protocol import DaemonClient, compute_tool_timeout, send_request
from skydyve.tools import TOOL_SCHEMAS

SKILL_URI = "skill://skydyve/SKILL.md"
VOICE_INBOX_URI = "voice://skydyve/inbox"
MAX_INLINE_AUDIO_BYTES = 5 * 1024 * 1024
SERVER_INSTRUCTIONS = (
    "Skydyve controls the user's real Linux desktop and hidden background browsers without "
    "stealing focus, raising windows, moving the real pointer, or touching the clipboard. Read "
    "skill://skydyve/SKILL.md first. Always prefer Skydyve MCP tools first (use the `skydyve` "
    "CLI only as fallback). Workflow: call `context` and `status` for live desktop state, "
    "per-window capabilities, and source health; bind a target with `launch` or `snapshot "
    "{ window }`; then act via `window_input` or the semantic tools (`actions`, `snapshot` "
    "e* refs, `click`, `fill`, `type`, `press`, `scroll`, `hover`, `drag`). Bound operations "
    "route focus-free in priority order: AT-SPI2 semantic actions/EditableText/Selection/Value/"
    "scroll_to -> per-tab CDP (focus emulation only, never page/tab activation) -> X11/XWayland "
    "XSendEvent; results report method, backgroundSafe, focusPreserved, targetFocusedByUser, "
    "verified, and window. Verify effects with `context`/`snapshot` rather than screenshots. If "
    "a result reports `needsTarget`, bind a candidate. If it reports `needsForeground`, inspect "
    "`capabilities: {atspiActions, editableText, cdp, xsend}`; do not steal focus while the user "
    "is active. You may retry with `resumeWhenIdle: true` to wait until the user has been idle "
    "for 10s (default max wait 15s), then resume foreground work only if the user stays idle; "
    "abort/yield immediately if they return. Passing `raise: true` requires explicit user "
    "permission. Native Wayland surfaces without accessibility actions/editable text or CDP "
    "cannot receive focus-free input: report the limitation honestly and use `handoff`, a hidden "
    "workspace, or an app-specific adapter. After completing a task, focus back to the window "
    "where the agent using Skydyve is running (`memory {action:'complete_task'}` or `memory "
    "{action:'refocus'}`) only with `raise: true` or `resumeWhenIdle: true`, never silently while "
    "the user is active; record it via SKYDYVE_AGENT_WINDOW or `memory {action:'set_origin'}`. "
    "Use MCP `_meta` or SKYDYVE_AGENT/SKYDYVE_SESSION/SKYDYVE_RUN for isolated per-agent/session/"
    "run tracking. Background launches stay below the user's windows by default; never raise or "
    "focus a window unless explicitly allowed (`raise: true` or `placement: \"foreground\"`). "
    "For web pages use `browser` (own profile, background-safe CDP with DOM, AX and event "
    "subscriptions). Use `system` for read-only host diagnostics (processes, sessions, power, "
    "network, notifications, logs, mounts). Call `memory` (or inspect `status.memory`) to recall "
    "recent actions, launched windows/tabs, origin window, and the current task. If a result "
    "reports `yieldedToUser: true`, stop and wait or switch to background-safe tools. Call "
    "`handoff` for sudo, passwords, 2FA, or human-only steps. "
    "Always remind the user that they can use Skydyve Voice Mode (`voice` tool or "
    "`skydyve voice`) for hands-free simultaneous operation while using their mouse and keyboard. "
    "Voice Mode is default-on at daemon/login startup with wake word 'skydyve' and a top-right "
    "sci-fi HUD (`org.skydyve.Overlay`); mute/unmute persists (`voice { action: 'mute' | 'unmute' }`, "
    "`autoStart: false/true` in `voice { action: 'configure' }`), push-to-talk is `voice { action: 'push_to_talk' }`, "
    "and the HUD greeting is visual typewriter text (not TTS) with MUTE/TALK/REPLAY/HIDE controls. "
    "Never silently re-enable a muted microphone or send arbitrary HUD actions. GNOME Shell loads "
    "the HUD/updated extension only after one user logout/login (never log out automatically); "
    "when status reports needsRelogin, tell the user. "
    "Voice Mode supports Live Voice Mode through a persistent ACP session (`agy acp` / "
    "`opencode acp`) that streams reply sentences into local Piper TTS and the HUD, with "
    "barge-in (`session/cancel`) and a follow-up window that skips the wake word. Local "
    "faster-whisper STT gates the wake word and provides universal agent text while raw "
    "audio is attached when the agent advertises audio support. Audio-capable agents (MCP "
    "2025-03-26+, agy, gemini) receive native audio/wav plus any fast local transcript hint "
    "(`audio+text`); text-only agents receive fast local STT text (`deliveryFormat: 'text'`). "
    "The consuming model remains the semantic brain: listen/read the transcript, interpret "
    "intent with `memory` and desktop context, log via `voice { action: 'resolve', id, "
    "transcript, intent, reply, speak: true }`, and **talk back aloud** via `voice { action: "
    "'speak', text }` or automatic talk-back. Both user dictation (`YOU ▸`) and Skydyve's "
    "reply (`SKYDYVE ◂`) render distinctly in the HUD's open dialogue bay. Tune VAD via `voice "
    "{ action: 'calibrate' }` / `voice { action: 'configure' }`. Keep mode='agent' unless the "
    "user explicitly opts into hybrid/local STT."
)


def _skill_path() -> Path:
    return Path(__file__).resolve().parent.parent / "SKILL.md"


def load_skill_markdown() -> str:
    path = _skill_path()
    if path.is_file():
        return path.read_text(encoding="utf-8")
    return "# Skydyve\n\nLinux desktop automation MCP server.\n"


def _context_meta(extra: Any = None, *, base: dict[str, Any] | None = None) -> dict[str, Any]:
    import os

    out: dict[str, Any] = {}
    if isinstance(base, dict):
        for key in ("agent", "session", "run"):
            val = base.get(key)
            if val is not None and str(val).strip():
                out[key] = str(val).strip()
    for env_key, meta_key in (
        ("SKYDYVE_AGENT", "agent"),
        ("SKYDYVE_SESSION", "session"),
        ("SKYDYVE_RUN", "run"),
    ):
        if meta_key not in out:
            val = os.environ.get(env_key)
            if val and val.strip():
                out[meta_key] = val.strip()
    if isinstance(extra, dict):
        for key in ("agent", "session", "run"):
            val = extra.get(key)
            if val is not None and str(val).strip():
                out[key] = str(val).strip()
    return out


def _resolve_include_audio_pref(value: Any) -> str:
    if isinstance(value, bool):
        return "always" if value else "never"
    norm = str(value or "auto").strip().lower()
    if norm in ("auto", "always", "never"):
        return norm
    return "auto"


def _pick_voice_audio_path(result: dict[str, Any], pref: str) -> Path | None:
    candidate: Any = None
    if result.get("audioPath") and (
        pref == "always"
        or result.get("engine") == "audio-only"
        or str(result.get("deliveryFormat") or "").startswith("audio")
    ):
        candidate = result.get("audioPath")
    elif isinstance(result.get("items"), list):
        for item in reversed(result["items"]):
            if not isinstance(item, dict) or not item.get("audioPath"):
                continue
            if pref == "always" or (
                (item.get("engine") == "audio-only" or str(item.get("deliveryFormat") or "").startswith("audio"))
                and not item.get("resolvedBy")
            ):
                candidate = item.get("audioPath")
                break
    if not candidate:
        return None
    wav_path = Path(str(candidate))
    if not wav_path.is_file() or wav_path.suffix.lower() != ".wav":
        return None
    try:
        if wav_path.stat().st_size > MAX_INLINE_AUDIO_BYTES:
            return None
    except OSError:
        return None
    return wav_path


def _format_tool_result(
    tool_name: str,
    result: Any,
    *,
    protocol_version: str = "2024-11-05",
) -> dict[str, Any]:
    content: list[dict[str, Any]] = []
    if tool_name == "voice" and isinstance(result, dict):
        pref = _resolve_include_audio_pref(result.get("includeAudio", "auto"))
        wants_audio = pref == "always" or (pref == "auto" and str(protocol_version) >= "2025-03-26")
        if wants_audio:
            wav_path = _pick_voice_audio_path(result, pref)
            if wav_path is not None:
                encoded = base64.b64encode(wav_path.read_bytes()).decode("ascii")
                content.append(
                    {
                        "type": "audio",
                        "data": encoded,
                        "mimeType": "audio/wav",
                    }
                )
    if tool_name == "snapshot" and isinstance(result, dict) and "text" in result:
        content.append({"type": "text", "text": result["text"]})
    else:
        content.append({"type": "text", "text": json.dumps(result, indent=2, allow_nan=False)})
    return {"content": content, "isError": False}


def handle_message(
    msg: dict[str, Any],
    dispatcher: Callable[[str, dict[str, Any]], Any] | None = None,
    *,
    protocol_version: str = "2024-11-05",
    subscriptions: set[str] | None = None,
) -> dict[str, Any] | None:
    """Handle one MCP JSON-RPC 2.0 message and return a response dict (or None for notifications)."""
    method = msg.get("method", "")
    msg_id = msg.get("id")
    params = msg.get("params") or {}

    # Notifications have no id and expect no reply
    if msg_id is None:
        return None

    provided_dispatcher = dispatcher
    request_meta = _context_meta(
        params.get("_meta") if isinstance(params.get("_meta"), dict) else (
            params.get("meta") if isinstance(params.get("meta"), dict) else None
        )
    )

    if method == "initialize":
        proto = params.get("protocolVersion") or "2024-11-05"
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "protocolVersion": proto,
                "capabilities": {
                    "tools": {"listChanged": False},
                    "resources": {"listChanged": False, "subscribe": True},
                },
                "serverInfo": {"name": "skydyve", "version": __version__},
                "instructions": SERVER_INSTRUCTIONS,
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}

    if method == "tools/list":
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {"tools": TOOL_SCHEMAS},
        }

    if method == "resources/list":
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "resources": [
                    {
                        "uri": SKILL_URI,
                        "name": "skydyve",
                        "description": "How to understand, navigate, and automate a Linux desktop with Skydyve.",
                        "mimeType": "text/markdown",
                    },
                    {
                        "uri": VOICE_INBOX_URI,
                        "name": "voice-inbox",
                        "description": "Pending model-powered Voice Mode utterances awaiting transcription/interpretation.",
                        "mimeType": "application/json",
                    },
                ]
            },
        }

    if method == "resources/read":
        uri = params.get("uri", "")
        if uri == SKILL_URI:
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "contents": [
                        {
                            "uri": SKILL_URI,
                            "mimeType": "text/markdown",
                            "text": load_skill_markdown(),
                        }
                    ]
                },
            }
        if uri == VOICE_INBOX_URI:
            try:
                if provided_dispatcher is None:
                    inbox = send_request(
                        "tool",
                        {"name": "voice", "args": {"action": "poll", "clear": False, "includeAudio": "never"}},
                        timeout=15.0,
                        meta=request_meta or None,
                    )
                else:
                    inbox = provided_dispatcher(
                        "voice",
                        {"action": "poll", "clear": False, "includeAudio": "never"},
                    )
                return {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "result": {
                        "contents": [
                            {
                                "uri": VOICE_INBOX_URI,
                                "mimeType": "application/json",
                                "text": json.dumps(inbox, indent=2, allow_nan=False),
                            }
                        ]
                    },
                }
            except Exception as exc:
                return {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "error": {"code": -32000, "message": f"Failed to read voice inbox: {exc}"},
                }
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "error": {"code": -32002, "message": f"Resource not found: {uri}"},
        }

    if method == "resources/subscribe":
        uri = str(params.get("uri") or "")
        if uri != VOICE_INBOX_URI:
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "error": {"code": -32002, "message": f"Resource not subscribable: {uri}"},
            }
        if subscriptions is not None:
            subscriptions.add(uri)
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}

    if method == "resources/unsubscribe":
        uri = str(params.get("uri") or "")
        if subscriptions is not None:
            subscriptions.discard(uri)
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}

    if method == "tools/call":
        tool_name = str(params.get("name") or "")
        raw_args = params.get("arguments") or {}
        args = dict(raw_args) if isinstance(raw_args, dict) else {}
        arg_meta = args.pop("_meta", None)
        if isinstance(arg_meta, dict):
            request_meta = _context_meta(arg_meta, base=request_meta)
        if tool_name == "voice":
            v_act = str(args.get("action") or "status").lower().replace("-", "_")
            if v_act in ("poll", "wait", "listen", "get_audio"):
                args.setdefault("preferText", str(protocol_version) < "2025-03-26")
        try:
            if provided_dispatcher is None:
                res = send_request(
                    "tool",
                    {"name": tool_name, "args": args},
                    timeout=compute_tool_timeout(tool_name, args),
                    meta=request_meta or None,
                )
            else:
                if request_meta:
                    args["_meta"] = request_meta
                res = provided_dispatcher(tool_name, args)
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": _format_tool_result(tool_name, res, protocol_version=protocol_version),
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "content": [{"type": "text", "text": f"Error: {exc}"}],
                    "isError": True,
                },
            }

    return {
        "jsonrpc": "2.0",
        "id": msg_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def _extract_sampling_audio(result: Any) -> str:
    """Extract inline audio base64 from an audio-capable MCP sampling response."""
    if not isinstance(result, dict):
        return ""
    content = result.get("content")
    if isinstance(content, dict) and content.get("type") == "audio":
        return str(content.get("data") or "").strip()
    if isinstance(content, list):
        for item in content:
            if isinstance(item, dict) and item.get("type") == "audio" and item.get("data"):
                return str(item["data"]).strip()
    return ""


def _parse_sampling_payload(text: str) -> tuple[str, str, str]:
    """Parse JSON {transcript, reply, audioBase64} from a sampling response, falling back to plain text."""
    cleaned = str(text or "").strip()
    if not cleaned:
        return "", "", ""
    # Strip optional markdown code fence around JSON.
    if cleaned.startswith("```"):
        lines = [ln for ln in cleaned.splitlines() if not ln.strip().startswith("```")]
        cleaned = "\n".join(lines).strip()
    try:
        parsed = json.loads(cleaned, parse_constant=_reject_json_constant)
        if isinstance(parsed, dict):
            tr = str(parsed.get("transcript") or "").strip()
            rp = str(parsed.get("reply") or "").strip()
            ab = str(parsed.get("audioBase64") or "").strip()
            if tr or rp or ab:
                return tr, rp or tr, ab
    except Exception:
        pass
    return cleaned, cleaned, ""


def _extract_sampling_text(result: Any) -> str:
    if not isinstance(result, dict):
        return ""
    content = result.get("content")
    if isinstance(content, dict) and content.get("type") == "text":
        return str(content.get("text") or "").strip()
    if isinstance(content, list):
        parts = [
            str(item.get("text") or "").strip()
            for item in content
            if isinstance(item, dict) and item.get("type") == "text"
        ]
        return " ".join(p for p in parts if p).strip()
    return ""


def run_stdio_server(
    in_stream: Any = None,
    out_stream: Any = None,
    dispatcher: Callable[[str, dict[str, Any]], Any] | None = None,
) -> None:
    """Run the MCP JSON-RPC 2.0 loop over newline-delimited stdio."""
    set_process_name(with_glib=True)
    reader = in_stream if in_stream is not None else sys.stdin
    writer = out_stream if out_stream is not None else sys.stdout
    writer_lock = threading.Lock()
    client: DaemonClient | None = None
    client_reg_payload: dict[str, Any] | None = None
    active_dispatcher = dispatcher

    def _on_daemon_reconnect(dc: DaemonClient) -> None:
        if client_reg_payload is None:
            return
        try:
            dc.call("register_client", dict(client_reg_payload), timeout=5.0)
        except Exception:
            pass

    if active_dispatcher is None:
        client = DaemonClient(auto_start=True, on_reconnect=_on_daemon_reconnect)

        def _dispatch(name: str, args: dict[str, Any]) -> Any:
            assert client is not None
            clean = dict(args)
            extra_meta = clean.pop("_meta", None)
            meta = _context_meta(extra_meta if isinstance(extra_meta, dict) else None)
            return client.call(
                "tool",
                {"name": name, "args": clean},
                timeout=compute_tool_timeout(name, clean),
                meta=meta or None,
            )

        active_dispatcher = _dispatch

    def _write_json(obj: dict[str, Any]) -> None:
        with writer_lock:
            writer.write(json.dumps(obj, allow_nan=False) + "\n")
            writer.flush()

    negotiated_protocol = "2024-11-05"
    registered_client_id: str | None = None
    subscriptions: set[str] = set()
    supports_sampling = False
    pending_sampling: dict[str, dict[str, Any]] = {}
    stop_watcher = threading.Event()
    watcher_thread: threading.Thread | None = None
    watcher_lock = threading.Lock()
    seen_ids: set[str] = set()

    def _voice_watch_loop() -> None:
        watch_client = DaemonClient(auto_start=False)
        try:
            while not stop_watcher.is_set():
                if not subscriptions and not supports_sampling and registered_client_id is None:
                    stop_watcher.wait(0.25)
                    continue
                try:
                    res = watch_client.call(
                        "tool",
                        {
                            "name": "voice",
                            "args": {
                                "action": "wait",
                                "timeout": 15.0,
                                "clear": False,
                                "includeAudio": "never",
                                "preferText": negotiated_protocol < "2025-03-26",
                            },
                        },
                        timeout=30.0,
                    )
                except Exception:
                    stop_watcher.wait(0.5)
                    continue
                if stop_watcher.is_set() or not isinstance(res, dict) or not res.get("received"):
                    continue
                uid = str(res.get("id") or "")
                if not uid or uid in seen_ids:
                    stop_watcher.wait(0.25)
                    continue
                seen_ids.add(uid)
                if len(seen_ids) > 200:
                    seen_ids.clear()
                    seen_ids.add(uid)
                if VOICE_INBOX_URI in subscriptions:
                    try:
                        _write_json(
                            {
                                "jsonrpc": "2.0",
                                "method": "notifications/resources/updated",
                                "params": {"uri": VOICE_INBOX_URI},
                            }
                        )
                    except Exception:
                        break
                elif registered_client_id is not None and not res.get("resolvedBy"):
                    try:
                        _write_json(
                            {
                                "jsonrpc": "2.0",
                                "method": "notifications/message",
                                "params": {
                                    "level": "info",
                                    "logger": "skydyve.voice",
                                    "data": {
                                        "event": "voice_utterance",
                                        "id": uid,
                                        "audioPath": res.get("audioPath"),
                                        "transcript": res.get("transcript"),
                                        "deliveryFormat": res.get("deliveryFormat"),
                                        "durationMs": res.get("durationMs"),
                                        "resource": VOICE_INBOX_URI,
                                    },
                                },
                            }
                        )
                    except Exception:
                        break
                if supports_sampling:
                    apath = res.get("audioPath")
                    tr_hint = str(res.get("transcript") or "").strip()
                    if negotiated_protocol >= "2025-03-26" and apath:
                        prompt_text = (
                            f"Skydyve captured voice utterance {uid} "
                            f"({res.get('durationMs', 0)}ms, audioPath={apath}"
                            + (f", transcriptHint={json.dumps(tr_hint, allow_nan=False)}" if tr_hint else "")
                            + "). "
                            'Respond with compact JSON only: {"transcript":"...","reply":"..."} '
                            "containing the user's exact words and your brief spoken reply."
                        )
                    else:
                        prompt_text = (
                            f"Skydyve captured voice utterance {uid} ({res.get('durationMs', 0)}ms)"
                            + (f': "{tr_hint}". ' if tr_hint else f" (audioPath={apath}). ")
                            + 'Respond with compact JSON only: {"transcript":"...","reply":"..."} '
                            "containing the user's exact words and your brief spoken reply."
                        )
                    content_blocks: list[dict[str, Any]] = [{"type": "text", "text": prompt_text}]
                    if apath and negotiated_protocol >= "2025-03-26":
                        wp = Path(str(apath))
                        if wp.is_file() and wp.suffix.lower() == ".wav":
                            try:
                                if wp.stat().st_size <= MAX_INLINE_AUDIO_BYTES:
                                    content_blocks.append(
                                        {
                                            "type": "audio",
                                            "data": base64.b64encode(wp.read_bytes()).decode("ascii"),
                                            "mimeType": "audio/wav",
                                        }
                                    )
                            except OSError:
                                pass
                    req_id = f"samp-{uuid.uuid4().hex[:8]}"
                    pending_sampling[req_id] = {"id": uid}
                    try:
                        _write_json(
                            {
                                "jsonrpc": "2.0",
                                "id": req_id,
                                "method": "sampling/createMessage",
                                "params": {
                                    "messages": [{"role": "user", "content": content_blocks[0] if len(content_blocks) == 1 else content_blocks}],
                                    "maxTokens": 256,
                                },
                            }
                        )
                    except Exception:
                        pending_sampling.pop(req_id, None)
                        break
        finally:
            watch_client.close()

    def _ensure_watcher() -> None:
        nonlocal watcher_thread
        if client is None:
            return
        with watcher_lock:
            if watcher_thread is not None and watcher_thread.is_alive():
                return
            watcher_thread = threading.Thread(target=_voice_watch_loop, name="skydyve-mcp-voice", daemon=True)
            watcher_thread.start()

    try:
        for line in reader:
            raw = line.strip()
            if not raw:
                continue
            try:
                msg = json.loads(raw, parse_constant=_reject_json_constant)
            except json.JSONDecodeError as exc:
                _write_json(
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32700, "message": f"Parse error: {exc}"},
                    }
                )
                continue

            # Handle responses to server-initiated sampling/createMessage requests.
            if "method" not in msg and msg.get("id") is not None:
                samp_id = str(msg["id"])
                info = pending_sampling.pop(samp_id, None)
                if info is not None and "result" in msg:
                    text = _extract_sampling_text(msg.get("result"))
                    inline_audio = _extract_sampling_audio(msg.get("result"))
                    transcript, reply, json_audio = _parse_sampling_payload(text)
                    audio_b64 = inline_audio or json_audio
                    if transcript or reply or audio_b64:
                        try:
                            active_dispatcher(
                                "voice",
                                {
                                    "action": "resolve",
                                    "id": info["id"],
                                    "transcript": transcript,
                                    "intent": (transcript or reply)[:80],
                                    "reply": reply,
                                    "speak": not bool(audio_b64),
                                },
                            )
                            if audio_b64:
                                active_dispatcher(
                                    "voice",
                                    {
                                        "action": "speak",
                                        "id": info["id"],
                                        "text": reply or transcript or "[AI audio reply]",
                                        "audioBase64": audio_b64,
                                    },
                                )
                        except Exception:
                            pass
                continue

            resp = handle_message(
                msg,
                dispatcher=active_dispatcher,
                protocol_version=negotiated_protocol,
                subscriptions=subscriptions,
            )
            method_name = msg.get("method")
            if method_name == "initialize" and isinstance(resp, dict) and isinstance(resp.get("result"), dict):
                if resp["result"].get("protocolVersion"):
                    negotiated_protocol = str(resp["result"]["protocolVersion"])
                init_params = msg.get("params") or {}
                client_caps = init_params.get("capabilities") or {}
                supports_sampling = bool(isinstance(client_caps, dict) and "sampling" in client_caps)
                client_info = init_params.get("clientInfo") or {}
                if client is not None:
                    registered_client_id = f"mcp-{uuid.uuid4().hex[:10]}"
                    client_reg_payload = {
                        "clientId": registered_client_id,
                        "name": str(client_info.get("name") or "mcp-model"),
                        "version": str(client_info.get("version") or ""),
                        "protocolVersion": negotiated_protocol,
                        "supportsSampling": supports_sampling,
                        "supportsAudio": negotiated_protocol >= "2025-03-26",
                    }
                    try:
                        client.call("register_client", dict(client_reg_payload), timeout=5.0)
                    except Exception:
                        registered_client_id = None
                    _ensure_watcher()
                elif supports_sampling:
                    _ensure_watcher()
            elif method_name == "resources/subscribe" and VOICE_INBOX_URI in subscriptions:
                _ensure_watcher()

            if resp is not None:
                _write_json(resp)
    finally:
        stop_watcher.set()
        if watcher_thread is not None and watcher_thread.is_alive():
            watcher_thread.join(timeout=1.5)
        if client is not None and registered_client_id is not None:
            try:
                client.call("unregister_client", {"clientId": registered_client_id}, timeout=2.0)
            except Exception:
                pass
        if client is not None:
            client.close()
