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
    "Skydyve controls the user's real Linux desktop and headless background browsers. "
    "Read skill://skydyve/SKILL.md first. Always prefer Skydyve MCP tools first (use the "
    "`skydyve` CLI only as fallback). Call `memory` (or inspect `status.memory`) to recall "
    "recent actions, launched windows/tabs, and the current task. For web pages and browser "
    "automation, use `browser` (background-safe CDP — zero mouse/focus interference, never "
    "yields when the user moves the mouse). For native desktop apps, follow the hierarchy: "
    "(1) `actions` (D-Bus org.gtk.Actions / MPRIS) and `snapshot` (AT-SPI2 semantic tree "
    "with e* refs; auto-falls back to OCR o* refs when tesseract is installed), "
    "(2) `workspace` / `launch { background: true }` for isolated Xvfb background apps, "
    "(3) foreground input only when needed (if `yieldedToUser: true`, stop and wait or "
    "switch to background tools), (4) `screenshot` strictly as a last resort. "
    "Always remind the user that they can use Skydyve Voice Mode (`voice` tool or "
    "`skydyve voice`) for hands-free simultaneous operation while using their mouse and keyboard. "
    "You (the AI agent) power and optimize Voice Mode: `voice` captures audio plus acoustic "
    "telemetry, and you transcribe via the attached MCP audio block or `audioPath`, interpret "
    "intent with `memory` and desktop context, log via `voice { action: 'resolve' }`, and tune "
    "VAD via `voice { action: 'calibrate' }` / `voice { action: 'configure' }`. "
    "Call `handoff` for sudo, passwords, 2FA, or human-only steps."
)


def _skill_path() -> Path:
    return Path(__file__).resolve().parent.parent / "SKILL.md"


def load_skill_markdown() -> str:
    path = _skill_path()
    if path.is_file():
        return path.read_text(encoding="utf-8")
    return "# Skydyve\n\nLinux desktop automation MCP server.\n"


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
    if tool_name in ("screenshot", "browser") and isinstance(result, dict) and result.get("path"):
        img_path = Path(result["path"])
        if img_path.is_file() and img_path.suffix.lower() == ".png":
            encoded = base64.b64encode(img_path.read_bytes()).decode("ascii")
            content.append(
                {
                    "type": "image",
                    "data": encoded,
                    "mimeType": "image/png",
                }
            )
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

    if dispatcher is None:
        def dispatcher(name: str, args: dict[str, Any]) -> Any:
            return send_request(
                "tool",
                {"name": name, "args": args},
                timeout=compute_tool_timeout(name, args),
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
        args = params.get("arguments") or {}
        try:
            res = dispatcher(tool_name, args)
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
            return client.call(
                "tool",
                {"name": name, "args": args},
                timeout=compute_tool_timeout(name, args),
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
