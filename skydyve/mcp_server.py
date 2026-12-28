"""Zero-dependency stdio MCP JSON-RPC 2.0 server for Skydyve."""

from __future__ import annotations

import base64
import json
import sys
from pathlib import Path
from typing import Any, Callable

from skydyve import __version__
from skydyve.config import set_process_name
from skydyve.protocol import DaemonClient, compute_tool_timeout, send_request
from skydyve.tools import TOOL_SCHEMAS

SKILL_URI = "skill://skydyve/SKILL.md"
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
    "Voice Mode is primarily powered by you (the consuming model): in default `mode: 'agent'` "
    "Skydyve bypasses local STT and returns raw `audio-only` audio (`poweredBy: 'model'`) plus "
    "acoustic telemetry; you transcribe via the attached MCP audio block or `audioPath`, interpret "
    "intent with `memory` and desktop context, log via `voice { action: 'resolve' }`, and tune "
    "VAD via `voice { action: 'calibrate' }` / `voice { action: 'configure' }`. Keep mode='agent' "
    "unless the user explicitly opts into hybrid/local STT."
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
    if result.get("audioPath") and (pref == "always" or result.get("engine") == "audio-only"):
        candidate = result.get("audioPath")
    elif isinstance(result.get("items"), list):
        for item in reversed(result["items"]):
            if not isinstance(item, dict) or not item.get("audioPath"):
                continue
            if pref == "always" or (item.get("engine") == "audio-only" and not item.get("resolvedBy")):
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
        content.append({"type": "text", "text": json.dumps(result, indent=2)})
    return {"content": content, "isError": False}


def handle_message(
    msg: dict[str, Any],
    dispatcher: Callable[[str, dict[str, Any]], Any] | None = None,
    *,
    protocol_version: str = "2024-11-05",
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
                    "resources": {"listChanged": False},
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
                    }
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
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "error": {"code": -32002, "message": f"Resource not found: {uri}"},
        }

    if method == "tools/call":
        tool_name = str(params.get("name") or "")
        raw_args = params.get("arguments") or {}
        args = dict(raw_args) if isinstance(raw_args, dict) else {}
        arg_meta = args.pop("_meta", None)
        if isinstance(arg_meta, dict):
            request_meta = _context_meta(arg_meta, base=request_meta)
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


def run_stdio_server(
    in_stream: Any = None,
    out_stream: Any = None,
    dispatcher: Callable[[str, dict[str, Any]], Any] | None = None,
) -> None:
    """Run the MCP JSON-RPC 2.0 loop over newline-delimited stdio."""
    set_process_name(with_glib=True)
    reader = in_stream if in_stream is not None else sys.stdin
    writer = out_stream if out_stream is not None else sys.stdout
    client: DaemonClient | None = None
    active_dispatcher = dispatcher
    if active_dispatcher is None:
        client = DaemonClient(auto_start=True)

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

    negotiated_protocol = "2024-11-05"
    try:
        for line in reader:
            raw = line.strip()
            if not raw:
                continue
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError as exc:
                err_resp = {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": f"Parse error: {exc}"},
                }
                writer.write(json.dumps(err_resp) + "\n")
                writer.flush()
                continue
            resp = handle_message(
                msg,
                dispatcher=active_dispatcher,
                protocol_version=negotiated_protocol,
            )
            if (
                msg.get("method") == "initialize"
                and isinstance(resp, dict)
                and isinstance(resp.get("result"), dict)
                and resp["result"].get("protocolVersion")
            ):
                negotiated_protocol = str(resp["result"]["protocolVersion"])
            if resp is not None:
                writer.write(json.dumps(resp) + "\n")
                writer.flush()
    finally:
        if client is not None:
            client.close()
