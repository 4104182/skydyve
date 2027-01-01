"""Skydyve command-line interface."""

from __future__ import annotations

import argparse
import json


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"Non-finite JSON constant not allowed: {value}")
import os
import sys
from typing import Any

from skydyve import __version__
from skydyve.config import set_process_name
from skydyve.protocol import compute_tool_timeout, send_request, start_daemon_background, stop_daemon


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"Non-finite JSON constant not allowed: {value}")


def _print_result(data: Any, json_out: bool = False, raw_text_key: str | None = None) -> None:
    if json_out:
        print(json.dumps(data, indent=2, allow_nan=False))
        return
    if raw_text_key and isinstance(data, dict) and raw_text_key in data:
        print(data[raw_text_key])
        return
    print(json.dumps(data, indent=2, allow_nan=False))


_CLI_META: dict[str, Any] | None = None


def _call_tool(name: str, args: dict[str, Any], json_out: bool = False, raw_text_key: str | None = None) -> int:
    kwargs: dict[str, Any] = {"timeout": compute_tool_timeout(name, args)}
    if _CLI_META:
        kwargs["meta"] = dict(_CLI_META)
    res = send_request("tool", {"name": name, "args": args}, **kwargs)
    _print_result(res, json_out=json_out, raw_text_key=raw_text_key)
    if isinstance(res, dict) and res.get("ok") is False:
        return 1
    return 0


def _meta_from_ns(ns: argparse.Namespace) -> dict[str, Any] | None:
    """Resolve per-agent/session/run metadata from CLI flags and environment."""
    out: dict[str, Any] = {}
    for dest, key in (("meta_agent", "agent"), ("meta_session", "session"), ("meta_run", "run")):
        val = getattr(ns, dest, None)
        if val is not None and str(val).strip():
            out[key] = str(val).strip()
    for key, env_name in (("agent", "SKYDYVE_AGENT"), ("session", "SKYDYVE_SESSION"), ("run", "SKYDYVE_RUN")):
        if key not in out:
            val = os.environ.get(env_name)
            if val and val.strip():
                out[key] = val.strip()
    if not out:
        combined = os.environ.get("SKYDYVE_CONTEXT")
        if combined and combined.strip():
            for key, val in zip(("agent", "session", "run"), combined.strip().split(":")):
                if val.strip():
                    out[key] = val.strip()
    return out or None


def _merge_json_arg(base: dict[str, Any], raw_json: str | None) -> dict[str, Any]:
    if not raw_json:
        return base
    parsed = json.loads(raw_json, parse_constant=_reject_json_constant)
    if not isinstance(parsed, dict):
        raise ValueError("--json must be a JSON object")
    merged = dict(base)
    merged.update(parsed)
    return merged


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="skydyve",
        description="Skydyve — Linux desktop automation CLI, daemon, and MCP server.",
    )
    parser.add_argument("--json-out", action="store_true", help="Print output as formatted JSON.")
    parser.add_argument("--agent", dest="meta_agent", default=None, help="Agent identifier for isolated session memory (or SKYDYVE_AGENT).")
    parser.add_argument("--session", dest="meta_session", default=None, help="Session identifier for isolated session memory (or SKYDYVE_SESSION).")
    parser.add_argument("--run", dest="meta_run", default=None, help="Run identifier for isolated session memory (or SKYDYVE_RUN).")
    sub = parser.add_subparsers(dest="command", required=True)

    # Setup & lifecycle
    sub.add_parser("version", help="Print Skydyve version.")
    sub.add_parser("tools", help="List available desktop tools.")
    sub.add_parser("doctor", help="Check system dependencies and accessibility state.")
    sub.add_parser("serve", help="Run the Skydyve background daemon in the foreground.")
    sub.add_parser("restart", help="Restart the Skydyve background daemon.")
    sub.add_parser("stop", help="Stop the Skydyve background daemon.")
    sub.add_parser("mcp", help="Run the stdio MCP server for AI agents.")
    sub.add_parser("pair", help="Pair the Wayland RemoteDesktop/ScreenCast portal once.")
    p_uninst = sub.add_parser("uninstall", help="Uninstall Skydyve from agents and clean up files.")
    p_uninst.add_argument("-y", "--yes", action="store_true", help="Skip uninstall confirmation dialogue.")
    p_uninst.add_argument("--plain", action="store_true", help="Disable the sci-fi TUI confirmation/progress view.")

    p_inst = sub.add_parser("install", help="Install missing deps, launcher, logo, global skills, a11y, MCP, and pair.")
    p_inst.add_argument("-y", "--yes", action="store_true", help="Run without interactive confirmation prompts (agent-friendly).")
    p_inst.add_argument("--non-interactive", action="store_true", help="Never prompt for sudo password or GUI pairing.")
    p_inst.add_argument("--plain", action="store_true", help="Disable the sci-fi TUI and print JSON output.")
    p_inst.add_argument("--no-deps", action="store_true", help="Check dependencies only; do not auto-install missing system packages.")
    p_inst.add_argument("--no-ocr-deps", action="store_true", help="Do not auto-install optional tesseract-ocr when missing.")
    p_inst.add_argument("--no-workspace-deps", action="store_true", help="Do not auto-install optional Xvfb/Openbox background workspace packages.")
    p_inst.add_argument("--no-voice-deps", action="store_true", help="Do not auto-install missing voice module packages or neural edge-tts.")
    p_inst.add_argument("--no-a11y", action="store_true", help="Skip session-wide accessibility setup.")
    p_inst.add_argument("--no-pair", action="store_true", help="Skip interactive Wayland portal pairing.")
    p_inst.add_argument("--no-skills", action="store_true", help="Skip installing global SKILL.md files.")
    p_inst.add_argument("--no-uinput", action="store_true", help="Skip installing the /dev/uinput udev rule.")
    p_inst.add_argument("--no-extension", action="store_true", help="Skip installing the GNOME Shell bridge extension.")
    p_inst.add_argument("--agent", "-a", action="append", help="Configure specific agent(s) only.")

    p_res = sub.add_parser("resume", help="Resume a waiting handoff prompt.")
    p_res.add_argument("id", nargs="?", help="Optional handoff id.")

    # Tool commands
    def add_json_flag(p: argparse.ArgumentParser) -> None:
        p.add_argument("--json", dest="json_arg", help="Pass arguments as a JSON object.")
        p.add_argument("--agent", dest="meta_agent", default=argparse.SUPPRESS, help="Agent identifier for isolated session memory.")
        p.add_argument("--session", dest="meta_session", default=argparse.SUPPRESS, help="Session identifier for isolated session memory.")
        p.add_argument("--run", dest="meta_run", default=argparse.SUPPRESS, help="Run identifier for isolated session memory.")

    def add_force_flag(p: argparse.ArgumentParser) -> None:
        p.add_argument("--force", action="store_true", help="Proceed even if user input was recently detected.")

    def add_input_policy_flags(p: argparse.ArgumentParser) -> None:
        p.add_argument("--resume-when-idle", action="store_true", help="If focus-free input fails, wait 10s user idle then resume foreground; abort if user returns.")
        p.add_argument("--require-background", action="store_true", help="Fail with needsForeground instead of raising/idle-resuming/foreground input.")
        p.add_argument(
            "--window-relative",
            action=argparse.BooleanOptionalAction,
            default=None,
            help="Treat x/y (or x1/y1/x2/y2) as window-relative coordinates.",
        )

    def add_workspace_flag(p: argparse.ArgumentParser) -> None:
        p.add_argument("--workspace", action="store_true", help="Target Skydyve's isolated background Xvfb workspace.")

    def add_raise_flag(p: argparse.ArgumentParser) -> None:
        p.add_argument("--raise", dest="raise_window", action="store_true", help="Explicitly allow raising/focusing the target (requires user permission).")

    p_status = sub.add_parser("status", help="Report desktop, daemon, AT-SPI2, OCR, uinput, workspace, and portal status.")
    add_json_flag(p_status)

    p_win = sub.add_parser("windows", help="List or control desktop windows.")
    p_win.add_argument("action", nargs="?", default="list", choices=["list", "target", "focus", "close", "minimize", "maximize"])
    p_win.add_argument("window", nargs="?")
    add_workspace_flag(p_win)
    add_raise_flag(p_win)
    add_force_flag(p_win)
    add_json_flag(p_win)

    p_launch = sub.add_parser("launch", help="Launch an app, command, file, or URL with accessibility enabled.")
    p_launch.add_argument("target", nargs="?")
    p_launch.add_argument("--wait", type=float, default=5.0)
    p_launch.add_argument("--no-a11y-flags", action="store_true")
    p_launch.add_argument("--background", action="store_true", help="Launch below user windows (placement=below; visible, focus preserved).")
    p_launch.add_argument("--placement", choices=["below", "hidden", "foreground"], help="Placement mode: below (default), hidden (Xvfb), foreground (explicit raise).")
    add_workspace_flag(p_launch)
    add_raise_flag(p_launch)
    p_launch.add_argument("extra_args", nargs=argparse.REMAINDER)
    add_json_flag(p_launch)

    p_actions = sub.add_parser("actions", help="List or invoke background-safe D-Bus org.gtk.Actions / MPRIS actions.")
    p_actions.add_argument("action", nargs="?", default="list", choices=["list", "invoke", "mpris"])
    p_actions.add_argument("name", nargs="?", help="Action name (for invoke) or MPRIS command (for mpris).")
    p_actions.add_argument("--window", "-w")
    p_actions.add_argument("--scope", choices=["auto", "app", "window"], default="auto")
    p_actions.add_argument("--window-index", type=int, default=1)
    p_actions.add_argument("--param")
    p_actions.add_argument("--target", help="Optional MPRIS player name filter.")
    add_json_flag(p_actions)

    p_select = sub.add_parser("select", help="Select a list/tab/menu item via AT-SPI2 Selection (background-safe).")
    p_select.add_argument("ref", nargs="?")
    p_select.add_argument("--index", type=int)
    p_select.add_argument("--window", "-w")
    add_json_flag(p_select)

    p_val = sub.add_parser("set-value", help="Set a slider/spinbutton value via AT-SPI2 Value (background-safe).")
    p_val.add_argument("ref", nargs="?")
    p_val.add_argument("value", nargs="?", type=float)
    p_val.add_argument("--window", "-w")
    add_json_flag(p_val)

    p_ws = sub.add_parser("workspace", help="Manage isolated background Xvfb workspace.")
    p_ws.add_argument("action", nargs="?", default="status", choices=["status", "start", "stop"])
    p_ws.add_argument("--width", type=int, default=1920)
    p_ws.add_argument("--height", type=int, default=1080)
    add_json_flag(p_ws)

    p_snap = sub.add_parser("snapshot", help="Read compact semantic UI tree (with OCR fallback).")
    p_snap.add_argument("--window", "-w")
    p_snap.add_argument("--interactive", action="store_true")
    p_snap.add_argument("--find")
    p_snap.add_argument("--context", type=int, default=2)
    p_snap.add_argument("--diff", action="store_true")
    p_snap.add_argument("--delta", action="store_true")
    p_snap.add_argument("--within")
    p_snap.add_argument("--depth", type=int, default=10)
    p_snap.add_argument("--max-items", type=int, default=100)
    p_snap.add_argument("--ocr", choices=["auto", "always", "never"], default="auto")
    add_json_flag(p_snap)

    p_click = sub.add_parser("click", help="Click a snapshot ref (e*/o*) or screen coordinates.")
    p_click.add_argument("ref", nargs="?")
    p_click.add_argument("--x", type=float)
    p_click.add_argument("--y", type=float)
    p_click.add_argument("--window", "-w")
    p_click.add_argument("--button", choices=["left", "right", "middle"], default="left")
    p_click.add_argument("--double", action="store_true")
    p_click.add_argument("--pointer", action="store_true")
    add_workspace_flag(p_click)
    add_raise_flag(p_click)
    add_force_flag(p_click)
    add_input_policy_flags(p_click)
    add_json_flag(p_click)

    p_move = sub.add_parser("move", help="Move pointer absolutely, relatively (dx/dy), or smoothly.")
    p_move.add_argument("ref", nargs="?")
    p_move.add_argument("--x", type=float)
    p_move.add_argument("--y", type=float)
    p_move.add_argument("--dx", type=float)
    p_move.add_argument("--dy", type=float)
    p_move.add_argument("--window", "-w")
    p_move.add_argument("--smooth", action="store_true")
    p_move.add_argument("--steps", type=int, default=12)
    p_move.add_argument("--duration-ms", type=int, default=180)
    add_workspace_flag(p_move)
    add_force_flag(p_move)
    add_json_flag(p_move)

    p_mbtn = sub.add_parser("mouse-button", help="Press ('down') or release ('up') a mouse button.")
    p_mbtn.add_argument("action", nargs="?", choices=["down", "up"])
    p_mbtn.add_argument("--button", choices=["left", "right", "middle"], default="left")
    p_mbtn.add_argument("--x", type=float)
    p_mbtn.add_argument("--y", type=float)
    add_workspace_flag(p_mbtn)
    add_force_flag(p_mbtn)
    add_json_flag(p_mbtn)

    p_fill = sub.add_parser("fill", help="Fill an input ref sequentially.")
    p_fill.add_argument("ref", nargs="?")
    p_fill.add_argument("text", nargs="?")
    p_fill.add_argument("--window", "-w")
    p_fill.add_argument("--paste", action="store_true")
    p_fill.add_argument("--delay-ms", dest="delay_ms", type=float, help="Inter-character delay in ms for sequential typing.")
    p_fill.add_argument("--no-sequential", dest="no_sequential", action="store_true", help="Disable sequential typing.")
    p_fill.add_argument("--no-clear", action="store_true")
    add_workspace_flag(p_fill)
    add_raise_flag(p_fill)
    add_force_flag(p_fill)
    add_input_policy_flags(p_fill)
    add_json_flag(p_fill)

    p_type = sub.add_parser("type", help="Type literal text sequentially.")
    p_type.add_argument("text", nargs="?")
    p_type.add_argument("--ref")
    p_type.add_argument("--window", "-w")
    p_type.add_argument("--paste", action="store_true")
    p_type.add_argument("--delay-ms", dest="delay_ms", type=float, help="Inter-character delay in ms for sequential typing.")
    p_type.add_argument("--no-sequential", dest="no_sequential", action="store_true", help="Disable sequential typing.")
    add_workspace_flag(p_type)
    add_raise_flag(p_type)
    add_force_flag(p_type)
    add_input_policy_flags(p_type)
    add_json_flag(p_type)

    p_press = sub.add_parser("press", help="Press a key or shortcut combo.")
    p_press.add_argument("combo", nargs="?")
    p_press.add_argument("--ref")
    p_press.add_argument("--window", "-w")
    add_workspace_flag(p_press)
    add_raise_flag(p_press)
    add_force_flag(p_press)
    add_input_policy_flags(p_press)
    add_json_flag(p_press)

    p_hover = sub.add_parser("hover", help="Move pointer to a ref or coordinates.")
    p_hover.add_argument("ref", nargs="?")
    p_hover.add_argument("--x", type=float)
    p_hover.add_argument("--y", type=float)
    p_hover.add_argument("--window", "-w")
    add_workspace_flag(p_hover)
    add_force_flag(p_hover)
    add_raise_flag(p_hover)
    add_input_policy_flags(p_hover)
    add_json_flag(p_hover)

    p_drag = sub.add_parser("drag", help="Drag between coordinates or refs.")
    p_drag.add_argument("--x1", type=float)
    p_drag.add_argument("--y1", type=float)
    p_drag.add_argument("--x2", type=float)
    p_drag.add_argument("--y2", type=float)
    p_drag.add_argument("--from-ref")
    p_drag.add_argument("--to-ref")
    p_drag.add_argument("--window", "-w")
    p_drag.add_argument("--button", choices=["left", "right", "middle"], default="left")
    add_workspace_flag(p_drag)
    add_force_flag(p_drag)
    add_raise_flag(p_drag)
    add_input_policy_flags(p_drag)
    add_json_flag(p_drag)

    p_scroll = sub.add_parser("scroll", help="Scroll vertically/horizontally.")
    p_scroll.add_argument("--dx", type=float, default=0.0)
    p_scroll.add_argument("--dy", type=float, default=0.0)
    p_scroll.add_argument("--x", type=float)
    p_scroll.add_argument("--y", type=float)
    p_scroll.add_argument("--ref")
    p_scroll.add_argument("--window", "-w")
    add_workspace_flag(p_scroll)
    add_force_flag(p_scroll)
    add_raise_flag(p_scroll)
    add_input_policy_flags(p_scroll)
    add_json_flag(p_scroll)

    p_winput = sub.add_parser(
        "window-input",
        help="Focus-free target-directed input on a bound/explicit window (AT-SPI2 -> CDP -> XSendEvent).",
    )
    p_winput.add_argument(
        "action",
        choices=["click", "fill", "type", "press", "scroll", "drag", "hover", "invoke"],
    )
    p_winput.add_argument("--window", "-w")
    p_winput.add_argument("--ref")
    p_winput.add_argument("--selector")
    p_winput.add_argument("--text")
    p_winput.add_argument("--combo")
    p_winput.add_argument("--x", type=float)
    p_winput.add_argument("--y", type=float)
    p_winput.add_argument("--x1", type=float)
    p_winput.add_argument("--y1", type=float)
    p_winput.add_argument("--x2", type=float)
    p_winput.add_argument("--y2", type=float)
    p_winput.add_argument("--from-ref")
    p_winput.add_argument("--to-ref")
    p_winput.add_argument("--dx", type=float, default=0.0)
    p_winput.add_argument("--dy", type=float, default=0.0)
    p_winput.add_argument("--button", choices=["left", "right", "middle"], default="left")
    p_winput.add_argument("--double", action="store_true")
    p_winput.add_argument("--clear", action=argparse.BooleanOptionalAction, default=True)
    p_winput.add_argument("--paste", action="store_true")
    p_winput.add_argument("--delay-ms", dest="delay_ms", type=float, help="Inter-character delay in ms for sequential typing.")
    p_winput.add_argument("--no-sequential", dest="no_sequential", action="store_true")
    p_winput.add_argument("--pointer", action="store_true")
    add_workspace_flag(p_winput)
    add_force_flag(p_winput)
    add_raise_flag(p_winput)
    p_winput.add_argument("--resume-when-idle", action="store_true")
    p_winput.add_argument("--require-background", action="store_true")
    p_winput.add_argument(
        "--window-relative",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Coordinates are window-relative by default for window-input; pass --no-window-relative for screen coordinates.",
    )
    add_json_flag(p_winput)

    p_ctx = sub.add_parser("context", help="Read live desktop world model, deltas, dialogs, busy apps, and source health.")
    p_ctx.add_argument("--since", type=int, help="Return events with seq > since.")
    p_ctx.add_argument("--include", help="Comma-separated sections: stack,events,dialogs,busy,system,browser,focus.")
    p_ctx.add_argument("--max-events", type=int, default=50)
    p_ctx.add_argument("--window", "-w", help="Query a specific window without rebinding the target.")
    add_json_flag(p_ctx)

    p_sys = sub.add_parser("system", help="Read-only OS state: processes, sessions, power, network, notifications, logs, mounts.")
    p_sys.add_argument("action", nargs="?", default="all", choices=["processes", "sessions", "power", "network", "notifications", "logs", "mounts", "all"])
    p_sys.add_argument("--pid", type=int)
    p_sys.add_argument("--filter")
    p_sys.add_argument("--limit", type=int, default=50)
    p_sys.add_argument("--unit")
    p_sys.add_argument("--lines", type=int, default=40)
    p_sys.add_argument("--priority")
    add_json_flag(p_sys)

    p_debug = sub.add_parser("debug", help="Human-only diagnostic commands (not exposed to MCP agents).")
    p_debug_sub = p_debug.add_subparsers(dest="debug_command", required=True)
    p_dbg_shot = p_debug_sub.add_parser("screenshot", help="Capture a diagnostic PNG locally.")
    p_dbg_shot.add_argument("--output", "-o")
    p_dbg_shot.add_argument("--region", help="x,y,w,h")
    p_dbg_shot.add_argument("--max-width", type=int)
    add_json_flag(p_dbg_shot)

    p_wait = sub.add_parser("wait-for", help="Wait for UI text, window, app, or ref.")
    p_wait.add_argument("--text")
    p_wait.add_argument("--text-gone")
    p_wait.add_argument("--window", "-w")
    p_wait.add_argument("--app")
    p_wait.add_argument("--ref")
    p_wait.add_argument("--timeout", type=float, default=10.0)
    p_wait.add_argument("--ocr", action="store_true")
    p_wait.add_argument("--since", type=int, help="Context cursor for event-driven waits.")
    p_wait.add_argument("--event", help="Event type prefix to match (e.g. browser.dialog, wm.created).")
    add_json_flag(p_wait)

    p_clip = sub.add_parser("clipboard", help="Read, write, or copy focused text.")
    p_clip.add_argument("action", nargs="?", default="get", choices=["get", "set", "copy_focused"])
    p_clip.add_argument("text", nargs="?")
    add_workspace_flag(p_clip)
    add_force_flag(p_clip)
    add_json_flag(p_clip)

    p_ho = sub.add_parser("handoff", help="Pause and notify the user to complete a manual step.")
    p_ho.add_argument("message", nargs="?")
    p_ho.add_argument("--timeout", type=float, default=300.0)
    add_json_flag(p_ho)

    p_steps = sub.add_parser("run-steps", help="Run a JSON array of {tool, args} steps sequentially.")
    p_steps.add_argument("steps_json", nargs="?")
    add_json_flag(p_steps)

    p_mcpset = sub.add_parser("mcp-setup", help="Check or register `skydyve mcp` in detected AI agent configs.")
    p_mcpset.add_argument("--check", action="store_true", help="Inspect MCP config status without modifying files.")
    p_mcpset.add_argument("--agent", "-a", action="append", help="Configure specific agent(s) only.")
    p_mcpset.add_argument("--no-skills", action="store_true", help="Skip refreshing global SKILL.md files.")

    for mem_name in ("memory", "history"):
        p_mem = sub.add_parser(mem_name, help="Read or update persistent session memory and action history.")
        p_mem.add_argument(
            "action",
            nargs="?",
            default="summary",
            choices=[
                "summary",
                "list",
                "set-task",
                "clear",
                "target",
                "set-target",
                "clear-target",
                "contexts",
                "set-origin",
                "clear-origin",
                "refocus",
                "complete-task",
            ],
        )
        p_mem.add_argument("--limit", type=int, default=15)
        p_mem.add_argument("--tool")
        p_mem.add_argument("--window", "-w")
        p_mem.add_argument("--task")
        p_mem.add_argument("--note")
        p_mem.add_argument("--raise", dest="raise_window", action="store_true", help="Explicitly allow raising/focusing the origin window.")
        p_mem.add_argument("--resume-when-idle", action="store_true", help="Wait for 10s user idle then focus the origin window; abort if user returns.")
        p_mem.add_argument("--refocus", action=argparse.BooleanOptionalAction, default=None, help="For complete-task: attempt origin refocus (default true).")
        add_json_flag(p_mem)

    p_br = sub.add_parser("browser", help="Control a background Chromium browser via pure-stdlib CDP.")
    p_br.add_argument(
        "action",
        nargs="?",
        default="status",
        choices=[
            "status",
            "start",
            "connect",
            "stop",
            "tabs",
            "open",
            "navigate",
            "close",
            "snapshot",
            "click",
            "fill",
            "press",
            "scroll",
            "text",
            "eval",
            "dom",
            "ax",
            "events",
        ],
    )
    p_br.add_argument("target", nargs="?", help="Optional URL, ref, key, or JS expression.")
    p_br.add_argument("--url")
    p_br.add_argument("--port", type=int)
    p_br.add_argument("--headed", action="store_true", help="Launch visible browser window instead of headless=new.")
    p_br.add_argument("--binary")
    p_br.add_argument("--tab", dest="tab_id")
    p_br.add_argument("--ref")
    p_br.add_argument("--selector")
    p_br.add_argument("--x", type=float)
    p_br.add_argument("--y", type=float)
    p_br.add_argument("--text")
    p_br.add_argument("--key")
    p_br.add_argument("--delay-ms", dest="delay_ms", type=float)
    p_br.add_argument("--no-sequential", dest="no_sequential", action="store_true")
    p_br.add_argument("--dx", type=float, default=0.0)
    p_br.add_argument("--dy", type=float, default=600.0)
    p_br.add_argument("--expression")
    p_br.add_argument("--output", "-o")
    p_br.add_argument("--find")
    p_br.add_argument("--xpath")
    p_br.add_argument("--pierce", action=argparse.BooleanOptionalAction, default=None)
    p_br.add_argument("--attrs", help="Comma-separated DOM attribute names to include.")
    p_br.add_argument("--styles", help="Comma-separated computed style names to include.")
    p_br.add_argument("--max-nodes", type=int)
    p_br.add_argument("--interactive-only", action="store_true")
    p_br.add_argument("--since", type=float)
    p_br.add_argument("--full", action="store_true", help="Include headings and text nodes in snapshot.")
    p_br.add_argument("--max-items", type=int, default=100)
    p_br.add_argument("--max-chars", type=int, default=8000)
    p_br.add_argument("--no-clear", action="store_true")
    p_br.add_argument("--button", choices=["left", "right", "middle"], default="left")
    p_br.add_argument("--double", action="store_true")
    add_json_flag(p_br)

    p_voice = sub.add_parser("voice", help="Default-on agent-powered voice input and optimization.")
    p_voice.add_argument(
        "action",
        nargs="?",
        default="status",
        choices=[
            "status",
            "listen",
            "start",
            "stop",
            "mute",
            "unmute",
            "push-to-talk",
            "push_to_talk",
            "poll",
            "wait",
            "get-audio",
            "get_audio",
            "dictate",
            "speak",
            "stop-speaking",
            "stop_speaking",
            "command",
            "calibrate",
            "configure",
            "connect",
            "resolve",
        ],
    )
    p_voice.add_argument("text", nargs="?", help="Spoken phrase for `voice command`.")
    p_voice.add_argument("--mode", choices=["agent", "hybrid", "local"])
    p_voice.add_argument("--duration", type=float)
    p_voice.add_argument("--no-apply", action="store_true")
    p_voice.add_argument("--persist", action="store_true")
    p_voice.add_argument("--stt-cmd", dest="stt_cmd")
    p_voice.add_argument("--stt-url", dest="stt_url")
    p_voice.add_argument("--tts-cmd", dest="tts_cmd")
    p_voice.add_argument("--tts-voice", dest="tts_voice")
    p_voice.add_argument("--tts-rate", dest="tts_rate")
    p_voice.add_argument("--ai-provider", dest="ai_provider", choices=["auto", "gemini", "openai", "elevenlabs", "custom"])
    p_voice.add_argument("--ai-voice", dest="ai_voice")
    p_voice.add_argument("--api-key", dest="api_key", help="API key for `voice connect` (stored in 0600 voice-secrets.json).")
    p_voice.add_argument("--voice-api-url", dest="voice_api_url", help="Custom HTTP voice API URL for `voice connect`.")
    p_voice.add_argument("--agent-bridge", dest="agent_bridge", choices=["auto", "custom", "gemini-api", "openai-api", "agy", "gemini", "claude", "codex", "opencode", "off"])
    p_voice.add_argument("--agent-cmd", dest="agent_cmd", help="Custom agent voice bridge command ({audio} placeholder).")
    p_voice.add_argument("--agent-live", dest="agent_live", action=argparse.BooleanOptionalAction, default=None, help="Enable/disable persistent ACP Live Voice Mode sessions.")
    p_voice.add_argument("--acp-permission-policy", dest="acp_permission_policy", choices=["deny", "allow"], help="Permission policy for ACP permission requests.")
    p_voice.add_argument("--stt-model", dest="stt_model", help="Local faster-whisper model size (default base.en).")
    p_voice.add_argument("--piper-model", dest="piper_model", help="Path to a local Piper .onnx voice model.")
    p_voice.add_argument("--follow-up-seconds", dest="follow_up_seconds", type=float, help="Seconds after a reply where follow-up speech needs no wake word.")
    p_voice.add_argument("--test", dest="voice_test", action="store_true", help="Speak a short confirmation test after `voice connect`.")
    p_voice.add_argument("--offline-fallback", dest="allow_offline_fallback", action=argparse.BooleanOptionalAction, default=None, help="Allow/forbid local offline TTS fallback when no AI/neural voice is configured.")
    p_voice.add_argument("--audio-path", dest="audio_path")
    p_voice.add_argument("--wait", action="store_true", help="Wait for TTS playback to finish for `voice speak`.")
    p_voice.add_argument("--speak", dest="voice_speak", action=argparse.BooleanOptionalAction, default=None, help="Speak reply aloud during `voice resolve`.")
    p_voice.add_argument("--talk-back", dest="voice_talk_back", action=argparse.BooleanOptionalAction, default=None, help="Enable/disable automatic talk-back (configure).")
    p_voice.add_argument("--interim", action="store_true", help="Mark `voice dictate` text as live interim rather than final.")
    p_voice.add_argument("--include-audio", dest="include_audio", choices=["auto", "always", "never"])
    p_voice.add_argument("--id", dest="utterance_id")
    p_voice.add_argument("--transcript")
    p_voice.add_argument("--intent")
    p_voice.add_argument("--reply", help="Short model confirmation displayed on the HUD for `voice resolve`.")
    p_voice.add_argument("--tool")
    p_voice.add_argument("--tool-args", dest="tool_args", help="JSON object of tool args for `voice resolve`.")
    p_voice.add_argument("--timeout", type=float, default=8.0)
    p_voice.add_argument("--max-duration", type=float)
    p_voice.add_argument("--silence", type=float)
    p_voice.add_argument("--threshold", type=float)
    p_voice.add_argument("--wake-word")
    p_voice.add_argument("--auto-dispatch", action="store_true")
    p_voice.add_argument("--execute", action="store_true", help="Execute resolved command/tool in `voice resolve`.")
    p_voice.add_argument("--no-execute", action="store_true")
    p_voice.add_argument("--no-keep", action="store_true")
    p_voice.add_argument("--no-persist", action="store_true", help="Do not persist mute/unmute or configure changes.")
    p_voice.add_argument("--auto-start", dest="voice_auto_start", action=argparse.BooleanOptionalAction, default=None, help="Persist default-on Voice Mode startup (configure).")
    p_voice.add_argument("--limit", type=int, default=20)
    add_json_flag(p_voice)

    p_hud = sub.add_parser("hud", help="Inspect or control the top-right HUD over org.skydyve.Overlay.")
    p_hud.add_argument(
        "action",
        nargs="?",
        default="state",
        choices=["state", "mute", "unmute", "push-to-talk", "replay-greeting", "dismiss-greeting"],
    )

    return parser


def _parse_region(raw: str | None) -> list[int] | None:
    if not raw:
        return None
    parts = [int(p.strip()) for p in raw.split(",")]
    if len(parts) != 4:
        raise ValueError("--region must be x,y,w,h")
    return parts


def main(argv: list[str] | None = None) -> int:
    set_process_name(with_glib=False)
    parser = _build_parser()
    ns = parser.parse_args(argv)
    cmd = ns.command
    global _CLI_META
    _CLI_META = _meta_from_ns(ns)

    def policy_args(target: dict[str, Any]) -> dict[str, Any]:
        if getattr(ns, "resume_when_idle", False):
            target["resumeWhenIdle"] = True
        if getattr(ns, "require_background", False):
            target["requireBackground"] = True
        wr = getattr(ns, "window_relative", None)
        if wr is not None:
            target["windowRelative"] = bool(wr)
        return target

    try:
        if cmd == "version":
            print(f"skydyve {__version__}")
            return 0
        if cmd == "tools":
            from skydyve.tools import TOOL_SCHEMAS

            if ns.json_out:
                print(json.dumps(TOOL_SCHEMAS, indent=2, allow_nan=False))
            else:
                for t in TOOL_SCHEMAS:
                    print(f"  {t['name']:<18} {t['description']}")
            return 0
        if cmd == "doctor":
            from skydyve.installer import run_doctor

            _print_result(run_doctor(), json_out=True)
            return 0
        if cmd == "serve":
            from skydyve.daemon import run_daemon

            run_daemon()
            return 0
        if cmd == "stop":
            stopped = stop_daemon()
            print(json.dumps({"stopped": stopped}, allow_nan=False))
            return 0 if stopped else 1
        if cmd == "restart":
            stop_daemon()
            started = start_daemon_background()
            print(json.dumps({"restarted": started}, allow_nan=False))
            return 0 if started else 1
        if cmd == "mcp":
            from skydyve.mcp_server import run_stdio_server

            run_stdio_server()
            return 0
        if cmd == "mcp-setup":
            from skydyve.installer import check_mcp_setup, setup_mcp

            if ns.check:
                res = check_mcp_setup()
                print(json.dumps(res, indent=2, allow_nan=False))
                return 0 if res.get("allConfigured") else 1
            res = setup_mcp(agents=ns.agent, install_skill_files=not ns.no_skills)
            print(json.dumps(res, indent=2, allow_nan=False))
            return 0 if res.get("ok") else 1
        if cmd == "install":
            from skydyve.config import detect_session_type
            from skydyve.installer import run_install
            from skydyve.tui import DEFAULT_AGENTS, InstallApp, InstallOptions, should_use_tui

            use_tui = should_use_tui(
                json_out=ns.json_out,
                plain=ns.plain,
                non_interactive=ns.non_interactive,
            )
            if use_tui:
                opts = InstallOptions(
                    auto_install_deps=not ns.no_deps,
                    include_ocr=not ns.no_ocr_deps,
                    include_workspace=not ns.no_workspace_deps,
                    include_voice=not ns.no_voice_deps,
                    no_a11y=ns.no_a11y,
                    no_pair=ns.no_pair,
                    no_skills=ns.no_skills,
                    no_uinput=ns.no_uinput,
                    no_extension=ns.no_extension,
                    agents=list(ns.agent) if ns.agent else list(DEFAULT_AGENTS),
                )
                app = InstallApp(options=opts, yes=ns.yes, session_type=detect_session_type())

                def _run(selected: InstallOptions, ui: InstallApp) -> dict[str, Any]:
                    return run_install(
                        auto_install_deps=selected.auto_install_deps,
                        include_ocr=selected.include_ocr,
                        include_workspace=selected.include_workspace,
                        include_voice=selected.include_voice,
                        no_a11y=selected.no_a11y,
                        no_pair=selected.no_pair,
                        no_skills=selected.no_skills,
                        no_uinput=selected.no_uinput,
                        no_extension=selected.no_extension,
                        yes=True,
                        non_interactive=ns.non_interactive,
                        agents=selected.agents or None,
                        progress_callback=ui.update,
                        pause_ui=ui.pause,
                        resume_ui=ui.resume,
                    )

                res = app.run(_run, auto_exit_on_yes=bool(ns.yes or ns.non_interactive))
                if res.get("cancelled"):
                    print("Skydyve installation cancelled.")
                    return 0
                if ns.json_out or ns.plain:
                    print(json.dumps(res, indent=2, allow_nan=False))
                else:
                    ext = res.get("extension") or {}
                    voice_d = (res.get("dependencies") or {}).get("voice") or {}
                    agents_n = len(res.get("configuredAgents") or [])
                    print(f"Skydyve installed: {res.get('launcher', '~/.local/bin/skydyve')}")
                    print(
                        f"  MCP agents: {agents_n}  |  Voice: {'ready' if voice_d.get('ready') else 'partial'}"
                        f" (TTS={voice_d.get('neuralTts')}, STT={voice_d.get('localStt')})"
                    )
                    if ext.get("needsRelogin"):
                        print("  Note: log out and back in once so GNOME Shell loads the updated HUD/bridge extension.")
                    print(f"  Verify: skydyve doctor  |  skydyve status  |  skydyve voice status")
            else:
                res = run_install(
                    auto_install_deps=not ns.no_deps,
                    include_ocr=not ns.no_ocr_deps,
                    include_workspace=not ns.no_workspace_deps,
                    include_voice=not ns.no_voice_deps,
                    no_a11y=ns.no_a11y,
                    no_pair=ns.no_pair,
                    no_skills=ns.no_skills,
                    no_uinput=ns.no_uinput,
                    no_extension=ns.no_extension,
                    yes=ns.yes,
                    non_interactive=ns.non_interactive,
                    agents=ns.agent,
                )
                print(json.dumps(res, indent=2, allow_nan=False))
            dep_res = res.get("dependencyInstall") or {}
            return 0 if dep_res.get("requiredOk", dep_res.get("ok", True)) else 1
        if cmd == "uninstall":
            from skydyve.installer import run_uninstall
            from skydyve.tui import UninstallApp, should_use_tui

            use_tui = should_use_tui(json_out=ns.json_out, plain=ns.plain)
            if use_tui:
                app = UninstallApp(yes=ns.yes)
                res = app.run(lambda ui: run_uninstall(progress_callback=ui.update), auto_exit_on_yes=bool(ns.yes))
                if res.get("cancelled"):
                    print("Skydyve uninstall cancelled.")
                    return 0
                if ns.json_out or ns.plain:
                    print(json.dumps(res, indent=2, allow_nan=False))
                else:
                    print(f"Skydyve uninstalled (removed {len(res.get('removedAgents') or [])} agent config(s)).")
                    if res.get("uinputNote"):
                        print(f"  Note: {res['uinputNote']}")
                return 0
            if not ns.yes:
                if not ns.json_out:
                    sys.stderr.write("Proceed with Skydyve uninstall? [y/N] ")
                    sys.stderr.flush()
                try:
                    reply = sys.stdin.readline()
                except (OSError, EOFError, KeyboardInterrupt):
                    reply = ""
                if (reply or "").strip().lower() not in ("y", "yes"):
                    if ns.json_out:
                        print(json.dumps({"cancelled": True}, allow_nan=False))
                    else:
                        print("Skydyve uninstall cancelled.")
                    return 0
            res = run_uninstall()
            print(json.dumps(res, indent=2, allow_nan=False))
            return 0
        if cmd == "pair":
            res = send_request("pair", {}, timeout=180.0, auto_start=True)
            print(json.dumps(res, indent=2, allow_nan=False))
            return 0 if isinstance(res, dict) and res.get("connected") else 1
        if cmd == "resume":
            res = send_request("resume", {"id": ns.id}, timeout=10.0, auto_start=False)
            print(json.dumps(res, indent=2, allow_nan=False))
            return 0

        # Tool dispatch
        if cmd == "status":
            args = _merge_json_arg({}, ns.json_arg)
            status_kwargs: dict[str, Any] = {"timeout": compute_tool_timeout("status", args)}
            if _CLI_META:
                status_kwargs["meta"] = dict(_CLI_META)
            res = send_request("tool", {"name": "status", "args": args}, **status_kwargs)
            _print_result(res, json_out=ns.json_out)
            if isinstance(res, dict):
                mcp_info = res.get("mcp") or {}
                missing_mcp = mcp_info.get("missing") or []
                if missing_mcp:
                    print(
                        f"skydyve hint: MCP not configured for {', '.join(missing_mcp)}. "
                        "Run `skydyve mcp-setup` and reload your AI client so MCP tools load.",
                        file=sys.stderr,
                    )
                if res.get("ok") is False:
                    return 1
            return 0
        if cmd == "windows":
            args = {"action": ns.action}
            if ns.window:
                args["window"] = ns.window
            if ns.workspace:
                args["workspace"] = True
            if ns.force:
                args["force"] = True
            if getattr(ns, "raise_window", False):
                args["raise"] = True
            return _call_tool("windows", _merge_json_arg(args, ns.json_arg), ns.json_out)
        if cmd == "launch":
            args = {
                "waitSeconds": ns.wait,
                "noA11yFlags": ns.no_a11y_flags,
            }
            if ns.background:
                args["background"] = True
            if ns.workspace:
                args["workspace"] = True
            if ns.placement:
                args["placement"] = ns.placement
            if getattr(ns, "raise_window", False):
                args["raise"] = True
            if ns.target:
                args["target"] = ns.target
            extra = [a for a in (ns.extra_args or []) if a != "--"]
            if extra:
                args["args"] = extra
            return _call_tool("launch", _merge_json_arg(args, ns.json_arg), ns.json_out)
        if cmd == "actions":
            args = {"action": ns.action, "scope": ns.scope, "windowIndex": ns.window_index}
            if ns.window:
                args["window"] = ns.window
            if ns.action == "mpris" and ns.name:
                args["mprisAction"] = ns.name
            elif ns.name:
                args["name"] = ns.name
            if ns.param is not None:
                args["param"] = ns.param
            if ns.target:
                args["target"] = ns.target
            return _call_tool("actions", _merge_json_arg(args, ns.json_arg), ns.json_out)
        if cmd == "select":
            args = {}
            if ns.ref:
                args["ref"] = ns.ref
            if ns.index is not None:
                args["index"] = ns.index
            if ns.window:
                args["window"] = ns.window
            return _call_tool("select", _merge_json_arg(args, ns.json_arg), ns.json_out)
        if cmd == "set-value":
            args = {}
            if ns.ref:
                args["ref"] = ns.ref
            if ns.value is not None:
                args["value"] = ns.value
            if ns.window:
                args["window"] = ns.window
            return _call_tool("set_value", _merge_json_arg(args, ns.json_arg), ns.json_out)
        if cmd == "workspace":
            args = {"action": ns.action, "width": ns.width, "height": ns.height}
            return _call_tool("workspace", _merge_json_arg(args, ns.json_arg), ns.json_out)
        if cmd == "snapshot":
            args: dict[str, Any] = {
                "interactive": ns.interactive,
                "context": ns.context,
                "diff": ns.diff,
                "delta": ns.delta,
                "depth": ns.depth,
                "maxItems": ns.max_items,
                "ocr": ns.ocr,
            }
            if ns.window:
                args["window"] = ns.window
            if ns.find:
                args["find"] = ns.find
            if ns.within:
                args["within"] = ns.within
            return _call_tool("snapshot", _merge_json_arg(args, ns.json_arg), ns.json_out, raw_text_key="text")
        if cmd == "click":
            args = {"button": ns.button, "double": ns.double, "pointer": ns.pointer}
            if ns.ref:
                args["ref"] = ns.ref
            if ns.x is not None:
                args["x"] = ns.x
            if ns.y is not None:
                args["y"] = ns.y
            if ns.window:
                args["window"] = ns.window
            if ns.workspace:
                args["workspace"] = True
            if ns.force:
                args["force"] = True
            if getattr(ns, "raise_window", False):
                args["raise"] = True
            policy_args(args)
            return _call_tool("click", _merge_json_arg(args, ns.json_arg), ns.json_out)
        if cmd == "move":
            args = {"smooth": ns.smooth, "steps": ns.steps, "durationMs": ns.duration_ms}
            for k, v in (
                ("ref", ns.ref),
                ("x", ns.x),
                ("y", ns.y),
                ("dx", ns.dx),
                ("dy", ns.dy),
                ("window", ns.window),
            ):
                if v is not None:
                    args[k] = v
            if ns.workspace:
                args["workspace"] = True
            if ns.force:
                args["force"] = True
            return _call_tool("move", _merge_json_arg(args, ns.json_arg), ns.json_out)
        if cmd == "mouse-button":
            args = {"button": ns.button}
            if ns.action:
                args["action"] = ns.action
            if ns.x is not None:
                args["x"] = ns.x
            if ns.y is not None:
                args["y"] = ns.y
            if ns.workspace:
                args["workspace"] = True
            if ns.force:
                args["force"] = True
            return _call_tool("mouse_button", _merge_json_arg(args, ns.json_arg), ns.json_out)
        if cmd == "fill":
            args = {"paste": ns.paste, "clear": not ns.no_clear}
            if ns.ref:
                args["ref"] = ns.ref
            if ns.text is not None:
                args["text"] = ns.text
            if getattr(ns, "delay_ms", None) is not None:
                args["delayMs"] = ns.delay_ms
            if getattr(ns, "no_sequential", False):
                args["sequential"] = False
            if ns.window:
                args["window"] = ns.window
            if ns.workspace:
                args["workspace"] = True
            if ns.force:
                args["force"] = True
            if getattr(ns, "raise_window", False):
                args["raise"] = True
            policy_args(args)
            return _call_tool("fill", _merge_json_arg(args, ns.json_arg), ns.json_out)
        if cmd == "type":
            args = {"paste": ns.paste}
            if ns.text is not None:
                args["text"] = ns.text
            if getattr(ns, "delay_ms", None) is not None:
                args["delayMs"] = ns.delay_ms
            if getattr(ns, "no_sequential", False):
                args["sequential"] = False
            if ns.ref:
                args["ref"] = ns.ref
            if ns.window:
                args["window"] = ns.window
            if ns.workspace:
                args["workspace"] = True
            if ns.force:
                args["force"] = True
            if getattr(ns, "raise_window", False):
                args["raise"] = True
            policy_args(args)
            return _call_tool("type", _merge_json_arg(args, ns.json_arg), ns.json_out)
        if cmd == "press":
            args = {}
            if ns.combo:
                args["combo"] = ns.combo
            if ns.ref:
                args["ref"] = ns.ref
            if ns.window:
                args["window"] = ns.window
            if ns.workspace:
                args["workspace"] = True
            if ns.force:
                args["force"] = True
            if getattr(ns, "raise_window", False):
                args["raise"] = True
            policy_args(args)
            return _call_tool("press", _merge_json_arg(args, ns.json_arg), ns.json_out)
        if cmd == "hover":
            args = {}
            if ns.ref:
                args["ref"] = ns.ref
            if ns.x is not None:
                args["x"] = ns.x
            if ns.y is not None:
                args["y"] = ns.y
            if ns.window:
                args["window"] = ns.window
            if ns.workspace:
                args["workspace"] = True
            if ns.force:
                args["force"] = True
            if getattr(ns, "raise_window", False):
                args["raise"] = True
            policy_args(args)
            return _call_tool("hover", _merge_json_arg(args, ns.json_arg), ns.json_out)
        if cmd == "drag":
            args = {"button": ns.button}
            for k, v in (
                ("x1", ns.x1),
                ("y1", ns.y1),
                ("x2", ns.x2),
                ("y2", ns.y2),
                ("fromRef", ns.from_ref),
                ("toRef", ns.to_ref),
                ("window", ns.window),
            ):
                if v is not None:
                    args[k] = v
            if ns.workspace:
                args["workspace"] = True
            if ns.force:
                args["force"] = True
            if getattr(ns, "raise_window", False):
                args["raise"] = True
            policy_args(args)
            return _call_tool("drag", _merge_json_arg(args, ns.json_arg), ns.json_out)
        if cmd == "scroll":
            args = {"dx": ns.dx, "dy": ns.dy}
            for k, v in (("x", ns.x), ("y", ns.y), ("ref", ns.ref), ("window", ns.window)):
                if v is not None:
                    args[k] = v
            if ns.workspace:
                args["workspace"] = True
            if ns.force:
                args["force"] = True
            if getattr(ns, "raise_window", False):
                args["raise"] = True
            policy_args(args)
            return _call_tool("scroll", _merge_json_arg(args, ns.json_arg), ns.json_out)
        if cmd == "window-input":
            args: dict[str, Any] = {
                "action": ns.action,
                "button": ns.button,
                "dx": ns.dx,
                "dy": ns.dy,
                "clear": ns.clear,
            }
            for key, val in (
                ("window", ns.window),
                ("ref", ns.ref),
                ("selector", ns.selector),
                ("text", ns.text),
                ("combo", ns.combo),
                ("x", ns.x),
                ("y", ns.y),
                ("x1", ns.x1),
                ("y1", ns.y1),
                ("x2", ns.x2),
                ("y2", ns.y2),
                ("fromRef", ns.from_ref),
                ("toRef", ns.to_ref),
            ):
                if val is not None:
                    args[key] = val
            if ns.double:
                args["double"] = True
            if ns.paste:
                args["paste"] = True
            if getattr(ns, "delay_ms", None) is not None:
                args["delayMs"] = ns.delay_ms
            if getattr(ns, "no_sequential", False):
                args["sequential"] = False
            if ns.pointer:
                args["pointer"] = True
            if ns.workspace:
                args["workspace"] = True
            if ns.force:
                args["force"] = True
            if getattr(ns, "raise_window", False):
                args["raise"] = True
            policy_args(args)
            return _call_tool("window_input", _merge_json_arg(args, ns.json_arg), ns.json_out)
        if cmd == "context":
            args: dict[str, Any] = {"maxEvents": ns.max_events}
            if ns.since is not None:
                args["since"] = ns.since
            if ns.include:
                args["include"] = [x.strip() for x in ns.include.split(",") if x.strip()]
            if ns.window:
                args["window"] = ns.window
            return _call_tool("context", _merge_json_arg(args, ns.json_arg), ns.json_out)
        if cmd == "system":
            args = {"action": ns.action, "limit": ns.limit, "lines": ns.lines}
            for k, v in (
                ("pid", ns.pid),
                ("filter", ns.filter),
                ("unit", ns.unit),
                ("priority", ns.priority),
            ):
                if v is not None:
                    args[k] = v
            return _call_tool("system", _merge_json_arg(args, ns.json_arg), ns.json_out)
        if cmd == "debug":
            if ns.debug_command == "screenshot":
                from skydyve.backends import create_backend

                backend = create_backend()
                try:
                    if getattr(backend, "session_type", "x11") != "x11":
                        try:
                            backend.connect(interactive=True)
                        except Exception:
                            pass
                    reg = _parse_region(ns.region)
                    res = backend.screenshot(
                        output_path=__import__("pathlib").Path(ns.output) if ns.output else None,
                        region=tuple(reg) if reg else None,
                        max_width=ns.max_width,
                    )
                finally:
                    try:
                        backend.disconnect()
                    except Exception:
                        pass
                _print_result(res, json_out=ns.json_out)
                return 0
            raise ValueError(f"Unknown debug command: {ns.debug_command!r}")
        if cmd == "wait-for":
            args = {"timeout": ns.timeout, "ocr": ns.ocr}
            for k, v in (
                ("text", ns.text),
                ("textGone", ns.text_gone),
                ("window", ns.window),
                ("app", ns.app),
                ("ref", ns.ref),
                ("since", ns.since),
                ("event", ns.event),
            ):
                if v is not None:
                    args[k] = v
            return _call_tool("wait_for", _merge_json_arg(args, ns.json_arg), ns.json_out)
        if cmd == "clipboard":
            args = {"action": ns.action}
            if ns.text is not None:
                args["text"] = ns.text
            if ns.workspace:
                args["workspace"] = True
            if ns.force:
                args["force"] = True
            return _call_tool("clipboard", _merge_json_arg(args, ns.json_arg), ns.json_out)
        if cmd == "handoff":
            args = {"timeout": ns.timeout}
            if ns.message:
                args["message"] = ns.message
            return _call_tool("handoff", _merge_json_arg(args, ns.json_arg), ns.json_out)
        if cmd == "run-steps":
            args = {}
            if ns.steps_json:
                args["steps"] = json.loads(ns.steps_json, parse_constant=_reject_json_constant)
            return _call_tool("run_steps", _merge_json_arg(args, ns.json_arg), ns.json_out)
        if cmd in ("memory", "history"):
            args = {"action": ns.action, "limit": ns.limit}
            if ns.tool:
                args["tool"] = ns.tool
            if ns.window:
                args["window"] = ns.window
            if ns.task is not None:
                args["task"] = ns.task
            if ns.note is not None:
                args["note"] = ns.note
            if getattr(ns, "raise_window", False):
                args["raise"] = True
            if getattr(ns, "resume_when_idle", False):
                args["resumeWhenIdle"] = True
            refocus_opt = getattr(ns, "refocus", None)
            if refocus_opt is not None:
                args["refocus"] = bool(refocus_opt)
            return _call_tool("memory", _merge_json_arg(args, ns.json_arg), ns.json_out)
        if cmd == "browser":
            act = ns.action
            args: dict[str, Any] = {
                "action": act,
                "interactive": not ns.full,
                "maxItems": ns.max_items,
                "maxChars": ns.max_chars,
                "clear": not ns.no_clear,
                "button": ns.button,
                "double": ns.double,
                "dx": ns.dx,
                "dy": ns.dy,
            }
            if ns.headed:
                args["headed"] = True
                args["headless"] = False
            if getattr(ns, "delay_ms", None) is not None:
                args["delayMs"] = ns.delay_ms
            if getattr(ns, "no_sequential", False):
                args["sequential"] = False
            for k, v in (
                ("url", ns.url),
                ("port", ns.port),
                ("binary", ns.binary),
                ("tabId", ns.tab_id),
                ("ref", ns.ref),
                ("selector", ns.selector),
                ("xpath", ns.xpath),
                ("pierce", ns.pierce),
                ("x", ns.x),
                ("y", ns.y),
                ("text", ns.text),
                ("key", ns.key),
                ("expression", ns.expression),
                ("output", ns.output),
                ("find", ns.find),
                ("since", ns.since),
            ):
                if v is not None:
                    args[k] = v
            if ns.attrs:
                args["attrs"] = [x.strip() for x in ns.attrs.split(",") if x.strip()]
            if ns.styles:
                args["styles"] = [x.strip() for x in ns.styles.split(",") if x.strip()]
            if ns.max_nodes is not None:
                args["maxNodes"] = ns.max_nodes
            if ns.interactive_only:
                args["interactiveOnly"] = True
            if ns.target is not None:
                if act in ("navigate", "open", "start") and "url" not in args:
                    args["url"] = ns.target
                elif act == "click" and "ref" not in args:
                    args["ref"] = ns.target
                elif act == "press" and "key" not in args:
                    args["key"] = ns.target
                elif act == "eval" and "expression" not in args:
                    args["expression"] = ns.target
                elif act == "fill" and "ref" not in args:
                    args["ref"] = ns.target
            return _call_tool(
                "browser",
                _merge_json_arg(args, ns.json_arg),
                ns.json_out,
                raw_text_key="text" if act in ("snapshot", "text") else None,
            )
        if cmd == "hud":
            if ns.action == "state":
                res = send_request("overlay_state", {}, timeout=5.0, auto_start=True)
            else:
                action_map = {
                    "mute": "mute",
                    "unmute": "unmute",
                    "push-to-talk": "pushToTalk",
                    "replay-greeting": "replayGreeting",
                    "dismiss-greeting": "dismissGreeting",
                }
                res = send_request(
                    "overlay_action",
                    {"action": action_map[ns.action]},
                    timeout=15.0,
                    auto_start=True,
                )
            _print_result(res, json_out=True)
            return 0 if not (isinstance(res, dict) and res.get("ok") is False) else 1
        if cmd == "voice":
            voice_action = ns.action.replace("-", "_")
            args = {
                "action": voice_action,
                "timeout": ns.timeout,
                "limit": ns.limit,
                "keepAudio": not ns.no_keep,
            }
            if ns.action == "resolve":
                args["execute"] = bool(ns.execute) and not ns.no_execute
            else:
                args["execute"] = not ns.no_execute
            if ns.text is not None:
                args["text"] = ns.text
            if ns.mode is not None:
                args["mode"] = ns.mode
            if ns.duration is not None:
                args["duration"] = ns.duration
            if ns.no_apply:
                args["apply"] = False
            if ns.persist:
                args["persist"] = True
            if ns.no_persist:
                args["persist"] = False
            if ns.voice_auto_start is not None:
                args["autoStart"] = bool(ns.voice_auto_start)
            if ns.stt_cmd is not None:
                args["sttCommand"] = ns.stt_cmd
            if ns.stt_url is not None:
                args["sttUrl"] = ns.stt_url
            if ns.tts_cmd is not None:
                args["ttsCommand"] = ns.tts_cmd
            if ns.tts_voice is not None:
                args["ttsVoice"] = ns.tts_voice
            if ns.tts_rate is not None:
                args["ttsRate"] = ns.tts_rate
            if ns.ai_provider is not None:
                args["aiProvider"] = ns.ai_provider
            if ns.ai_voice is not None:
                args["aiVoice"] = ns.ai_voice
            if getattr(ns, "agent_bridge", None) is not None:
                args["agentBridge"] = ns.agent_bridge
            if getattr(ns, "agent_cmd", None) is not None:
                args["agentCommand"] = ns.agent_cmd
            if getattr(ns, "agent_live", None) is not None:
                args["agentLive"] = bool(ns.agent_live)
            if getattr(ns, "acp_permission_policy", None) is not None:
                args["acpPermissionPolicy"] = ns.acp_permission_policy
            if getattr(ns, "stt_model", None) is not None:
                args["sttModel"] = ns.stt_model
            if getattr(ns, "piper_model", None) is not None:
                args["piperModel"] = ns.piper_model
            if getattr(ns, "follow_up_seconds", None) is not None:
                args["followUpSeconds"] = ns.follow_up_seconds
            if getattr(ns, "voice_api_url", None) is not None:
                args["voiceApiUrl"] = ns.voice_api_url
            if getattr(ns, "api_key", None) is not None:
                args["apiKey"] = ns.api_key
            elif voice_action == "connect" and ns.ai_provider in ("gemini", "openai", "elevenlabs", "custom") and sys.stdin.isatty():
                import getpass

                entered = getpass.getpass(f"Enter API key for {ns.ai_provider} (leave blank to keep existing): ").strip()
                if entered:
                    args["apiKey"] = entered
            if ns.allow_offline_fallback is not None:
                args["allowOfflineFallback"] = bool(ns.allow_offline_fallback)
            if ns.audio_path is not None:
                args["audioPath"] = ns.audio_path
            if ns.wait:
                args["wait"] = True
            if ns.voice_speak is not None:
                args["speak"] = bool(ns.voice_speak)
            if ns.voice_talk_back is not None:
                args["talkBack"] = bool(ns.voice_talk_back)
            if ns.interim:
                args["final"] = False
            if ns.include_audio is not None:
                args["includeAudio"] = ns.include_audio
            if ns.utterance_id is not None:
                args["id"] = ns.utterance_id
            if ns.transcript is not None:
                args["transcript"] = ns.transcript
            if ns.intent is not None:
                args["intent"] = ns.intent
            if ns.reply is not None:
                args["reply"] = ns.reply
            if ns.tool is not None:
                args["tool"] = ns.tool
            if ns.tool_args is not None:
                parsed_args = json.loads(ns.tool_args, parse_constant=_reject_json_constant)
                if not isinstance(parsed_args, dict):
                    raise ValueError("--tool-args must be a JSON object.")
                args["args"] = parsed_args
            if ns.max_duration is not None:
                args["maxDuration"] = ns.max_duration
            if ns.silence is not None:
                args["silenceSeconds"] = ns.silence
            if ns.threshold is not None:
                args["energyThreshold"] = ns.threshold
            if ns.wake_word is not None:
                args["wakeWord"] = ns.wake_word
            if ns.auto_dispatch:
                args["autoDispatch"] = True
            rc = _call_tool("voice", _merge_json_arg(args, ns.json_arg), ns.json_out)
            if rc == 0 and voice_action == "connect" and getattr(ns, "voice_test", False):
                return _call_tool("voice", {"action": "speak", "text": "Skydyve agent voice is now connected.", "wait": True}, ns.json_out)
            return rc

    except Exception as exc:
        print(f"skydyve error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
