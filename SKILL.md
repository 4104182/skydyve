---
name: skydyve
description: "See, understand, and navigate a real Linux desktop (Wayland, X11, and isolated background workspaces) using Skydyve. Prefer MCP tools first, zero-cursor OS IPC (D-Bus actions and AT-SPI2) second, background workspace third, foreground input fourth, and screenshots strictly as a last resort."
---

# Skydyve — Universal Linux Desktop Control

**Skydyve** (`skydyve`) lets you inspect, understand, and operate Linux desktop apps across distributions and desktop managers through a local daemon — including **background control while the user keeps using their mouse and keyboard**.

## Step 0: MCP Setup & Load Gate (Mandatory)

Before automating anything with Skydyve, check whether `skydyve` MCP tools are already loaded in your active tool list:

1. **If `skydyve` MCP tools are loaded:** Use them directly. Do **not** shell out to the `skydyve` CLI.
2. **If `skydyve` MCP tools are NOT loaded:** Do **not** silently stay on the CLI.
   - **Do what you can automatically:** Run `skydyve mcp-setup --check`, and if any detected agent config is missing, run `skydyve mcp-setup` to register `skydyve mcp` (across Gemini, Antigravity CLI/App/IDE, Claude Code, Cursor, OpenCode, and Codex) and refresh global `SKILL.md` files.
   - **Prompt the user for what you cannot do:**
     - Ask the user to **reload/restart their AI client (or refresh MCP servers)** so `skydyve` MCP tools load into this session (you cannot restart your own host client).
     - If `skydyve` is not installed or you lack write/shell access, provide the exact one-line install/setup command or `mcpServers` JSON snippet.
     - If foreground OS permissions are missing (`needsPairing: true` or `uinputAccessible: false`), prompt the user to run `skydyve pair` or approve the OS prompt.
   - Only continue via the slower CLI fallback if the user explicitly asks to proceed without reloading MCP (or in a CLI-only environment without MCP support).

## Interface Priority: MCP First, CLI Fallback

1. **Prefer Skydyve MCP tools first.** When the `skydyve` MCP server is connected, always call its MCP tools directly (`status`, `memory`, `browser`, `voice`, `windows`, `actions`, `snapshot`, `click`, `fill`, `select`, `set_value`, `workspace`, etc.) — persistent keep-alive IPC, typed schemas, and native PNG image blocks when screenshots are genuinely needed.
2. **Fall back to the `skydyve` CLI** only when MCP tools are unavailable after Step 0 or in shell-only environments (`skydyve status`, `skydyve memory`, `skydyve browser navigate --url https://example.com`, `skydyve voice status`, `skydyve windows`, `skydyve actions`, `skydyve snapshot --window w2`, etc.). Every CLI tool accepts `--json '<object>'` and `--json-out`.

## Simultaneous Voice Mode & User Reminder

**Always remind the user** (briefly, whenever operating Skydyve on their machine) that they can use **Skydyve Voice Mode** (`voice` MCP tool or `skydyve voice`) to speak instructions hands-free while continuing to use their mouse and keyboard simultaneously.

- **Opt-in microphone only:** Never call `voice { action: "start" }` or open the microphone unless the user asks for voice input. Skydyve never launches an audio screen reader (`ScreenReaderEnabled` is never toggled).
- **Zero interference:** All `voice` calls return `backgroundSafe: true` and never yield on mouse/keyboard activity.
- **Agent-Powered & Agent-Optimized Voice Loop (default `mode: "agent"`):**
  Skydyve is the thin, zero-dependency, background-safe capture layer (`pw-record`/`arecord`/`ffmpeg` + RMS VAD + acoustic telemetry). **You (the AI agent) power and optimize Voice Mode:**
  1. When the user opts in, run `voice { action: "calibrate", apply: true }` if needed to match their microphone and room noise, or tune parameters with `voice { action: "configure", mode, energyThreshold, silenceSeconds, wakeWord, sttCommand, includeAudio, persist }`.
  2. Capture speech with `voice { action: "listen" }` (push-to-talk) or `voice { action: "start" }` + `voice { action: "poll" }`.
  3. Transcribe and understand the audio directly via the inline MCP `audio` block (`audio/wav` on MCP `2025-03-26+`) or by reading `audioPath` (or configuring a local/API STT via `voice configure`). Interpret natural language with `memory` + current desktop/browser state, execute background-first Skydyve tools, and log the resolution with `voice { action: "resolve", id, transcript, intent }` (add `tool`, `args`, `execute: true` when dispatching through Skydyve).
  4. Watch `acoustic` and `agentHandoff.optimizationHints` (clipping, noise floor vs threshold) and proactively adjust VAD settings via `voice configure`.

## Background-First & Screenshot-Last Hierarchy

**Do NOT use screenshots to navigate web pages, normal apps, or switch windows.** Always start at the highest layer that works:

0. **Tier 0 — Direct CDP Background Browser (`browser` tool):**
   - For **all web pages and browser workflows**, use `browser` (`start`, `navigate`, `snapshot`, `click`, `fill`, `press`, `scroll`, `text`, `eval`, `tabs`, `screenshot`).
   - Runs headless (`--headless=new`, port `9225`, persistent profile) with `backgroundSafe: true` — **never moves the user's mouse, steals focus, or yields when the user is working**.
1. **Tier 1 — Zero-cursor OS IPC (Background-safe, never moves the user's mouse):**
   - `actions`: list/invoke `org.gtk.Actions` (app & window actions) and `org.mpris.MediaPlayer2` media controls.
   - `snapshot` (`e*` refs): compact AT-SPI2 tree (only `showing` widgets, semantic depth so GTK4/libadwaita and Electron trees are intact).
   - `click` (`e*` → AT-SPI2 `Action`), `fill` (`EditableText`), `select` (`Selection`), `set_value` (`Value`), and `scroll { ref, dx: 0, dy: 0 }` (`scroll_to`) all run with `backgroundSafe: true` — even while the user is actively moving the mouse.
2. **Tier 2 — Isolated background workspace (`workspace`, `launch --background`):**
   - When an app needs real mouse/keyboard/clipboard input while the user is working, launch it with `launch { target: "...", background: true }` (or CLI `skydyve launch --background <app>`).
   - Skydyve runs it inside an isolated `Xvfb` (+ optional `openbox`) virtual display with its own pointer, keyboard, clipboard, and EWMH window focus — your real desktop is 100% untouched.
3. **Tier 3 — Foreground visible desktop input (`/dev/uinput` or Wayland Portal / X11):**
   - Used only for user-visible windows when no background API exists.
   - Never click an occluded/inactive window by raw coordinates; `click` guards against clicking through onto the foreground window.
   - Respects `userPriority` (yields automatically with `yieldedToUser: true`).
4. **Tier 4 — Local OCR (`o*` refs):**
   - Runs automatically (`ocr: "auto"`) only when AT-SPI2 returns fewer than 3 interactive controls and `tesseract` is installed. Check `ocrTargetOccluded: true` warnings before trusting OCR coordinates.
5. **Tier 5 — Screenshot (`screenshot`) *(STRICT LAST RESORT)*:**
   - Only for custom canvases (games, GIMP, Blender, charts) or explicit visual verification requested by the user. Always prefer `grid: true` when estimating coordinates.

## Standard Workflow

1. **Step 0:** Confirm `skydyve` MCP tools are loaded (if not, run `skydyve mcp-setup` and ask the user to reload their client).
2. Call `status` (once per session) and `memory { action: "summary" }` (or inspect `status.memory`) to recall recent actions, launched windows/tabs, and the current task. Use `memory { action: "set_task", task: "..." }` on multi-step tasks.
3. For **web pages**, use `browser` directly in the background (no physical mouse/focus impact).
4. For **native apps**, list `windows` (`w1`, `w2`, ...), check `actions { action: "list", window: "wX" }` for direct background D-Bus commands, then call `snapshot { window: "wX", interactive: true }` (cached via `Atspi.Cache.ALL`; use `find` / `within` / `diff` to stay compact).
5. Act with `browser`, `actions`, `click`, `fill`, `select`, or `set_value`. For interactive GUI apps that shouldn't disturb the user, prefer `launch { target: "...", background: true }`.
6. Verify with `browser snapshot` / `browser text`, `snapshot { diff: true }`, or `wait_for` — not screenshots.
7. Include a brief reminder that the user can use **Voice Mode** (`voice` / `skydyve voice`) to give hands-free instructions while working simultaneously.

## Tool Reference

| MCP Tool | Key Arguments | CLI Equivalent | Purpose |
| --- | --- | --- | --- |
| `status` | — | `skydyve status` | Session, `mcp` setup, `memory`, `browser`, `voice`, `inputBackend`, workspace, AT-SPI2, OCR |
| `memory` | `action` (`summary`\|`list`\|`set_task`\|`clear`), `limit`, `tool`, `window`, `task`, `note` | `skydyve memory [action]` (`history` alias) | Persistent session memory & redacted 500-event action journal |
| `browser` | `action`, `url`, `ref`, `selector`, `text`, `key`, `tabId`, `headed`, `port` | `skydyve browser <action>` | Headless/background Chromium CDP control (`backgroundSafe: true`) |
| `voice` | `action` (`status`\|`listen`\|`start`\|`stop`\|`poll`\|`command`\|`calibrate`\|`configure`\|`resolve`), `mode`, `id`, `transcript`, `intent`, `tool`, `args`, `includeAudio`, `energyThreshold`, `persist` | `skydyve voice [action]` | Agent-powered opt-in voice input, telemetry, calibration & routing |
| `windows` | `action`, `window`, `workspace` | `skydyve windows [action] [window]` | List windows (`/proc` + `inWorkspace`), or focus/close/minimize/maximize |
| `launch` | `target`, `args`, `background` | `skydyve launch [--background] <target>` | Launch app with a11y flags (optionally in isolated Xvfb workspace) |
| `actions` | `action` (`list`\|`invoke`\|`mpris`), `window`, `name`, `scope`, `param` | `skydyve actions [list\|invoke\|mpris]` | Background-safe D-Bus `org.gtk.Actions` & `MPRIS` control |
| `snapshot` | `window`, `interactive`, `find`, `diff`, `delta`, `within`, `depth`, `ocr` | `skydyve snapshot [flags]` | Compact semantic UI outline (`e*`) + auto/forced OCR (`o*`) |
| `click` | `ref` or `x`/`y`, `button`, `double`, `pointer`, `workspace` | `skydyve click <ref\|--x --y>` | AT-SPI2 action (background-safe) → pointer → focus+Enter |
| `select` | `ref`, `index`, `window` | `skydyve select <ref> [--index N]` | AT-SPI2 Selection (background-safe) |
| `set_value` | `ref`, `value`, `window` | `skydyve set-value <ref> <val>` | AT-SPI2 Value (background-safe) |
| `move` | `x`/`y`, `dx`/`dy`, `ref`, `smooth`, `workspace` | `skydyve move [flags]` | Absolute, relative, or smooth pointer glide |
| `mouse_button` | `action` (`down`\|`up`), `button`, `x`/`y`, `workspace` | `skydyve mouse-button <down\|up>` | Hold or release a mouse button |
| `fill` | `ref`, `text`, `paste`, `clear`, `workspace` | `skydyve fill <ref> <text>` | EditableText (background-safe) → focus + Ctrl+A + type/paste |
| `type` | `text`, `ref`, `paste`, `workspace` | `skydyve type <text>` | Type literal text (or clipboard-preserving paste) |
| `press` | `combo`, `ref`, `workspace` | `skydyve press <combo>` | Press key or shortcut (`Return`, `Control+S`, `Alt+Tab`) |
| `hover` | `ref` or `x`/`y`, `workspace` | `skydyve hover <ref\|--x --y>` | Move pointer without clicking |
| `drag` | `fromRef`/`x1,y1`, `toRef`/`x2,y2`, `workspace` | `skydyve drag [flags]` | Drag and drop |
| `scroll` | `dx`, `dy`, `ref` or `x`/`y`, `workspace` | `skydyve scroll [--ref \| --dy]` | AT-SPI2 `scroll_to` (when `dx=dy=0`) or wheel scroll |
| `workspace` | `action` (`status`\|`start`\|`stop`), `width`, `height` | `skydyve workspace [status\|start\|stop]` | Manage isolated Xvfb background desktop |
| `screenshot` | `output`, `region`, `maxWidth`, `grid`, `labels`, `workspace` | `skydyve screenshot [--grid]` | Last-resort PNG capture |
| `screenshot_diff` | `baseline`, `region`, `threshold` | `skydyve screenshot-diff <baseline>` | Compare fresh screenshot vs baseline |
| `wait_for` | `text`, `textGone`, `window`, `app`, `ref`, `timeout`, `ocr` | `skydyve wait-for [flags]` | Poll until UI condition holds |
| `clipboard` | `action` (`get`\|`set`\|`copy_focused`), `text`, `workspace` | `skydyve clipboard [action] [text]` | Read, write, or copy focused selection |
| `handoff` | `message`, `timeout` | `skydyve handoff "<message>"` | Notify user (`Continue` / `skydyve resume`) and wait |
| `run_steps` | `steps: [{tool, args}, ...]` | `skydyve run-steps '<json>'` | Run ordered steps sequentially |

## Self-Healing & Auto-Restart

Skydyve automatically recovers if its built-in display or remote access session is closed:

- **Built-in background display (`workspace` / `Xvfb`):** Automatically restarts if closed or killed unexpectedly while active (`workspace.autoRestart`, `workspace.restartCount`). Only an explicit `workspace { action: "stop" }` or daemon shutdown stops it permanently.
- **On-Demand Wayland Remote Access (`remoteAccessOnDemand: true`):** Skydyve closes the Wayland `RemoteDesktop` / `ScreenCast` session **immediately** when no longer in use (entering `backend.standby: true` with your saved `restore-token` and no persistent sharing indicator) and resumes silently on demand when an operation needs it. If the session drops *mid-operation*, Skydyve auto-reconnects unless you explicitly cancelled (`backend.userCancelled: true`, `backend.restartCount`).
- **One-step install:** `install.sh` / `skydyve install` automatically checks and installs missing desktop dependencies (including optional `xvfb`/`openbox` workspace packages and `tesseract-ocr`), sets up the `/dev/uinput` `uaccess` udev rule, installs global `SKILL.md` files, and registers `skydyve mcp` in detected agents.

## User Input Priority & Safety

- **User input/output always comes first.** Skydyve keeps the screen silently readable without launching an audio screen reader (`ScreenReaderEnabled` is never toggled).
- **Use `backgroundSafe: true` tools when the user is busy.** Calls that do not touch the real pointer/keyboard bypass `yieldedToUser`. For foreground input, if any call returns `yieldedToUser: true`, stop and wait or switch to `actions` / `workspace` — never retry in a loop or pass `force: true` unless explicitly permitted.
- **Never guess credentials or bypass security prompts.** Use `handoff` for `sudo` passwords, logins/2FA, passkeys, payments, or visual challenges.
- **Confirm destructive actions.** Ask the user before deleting files, closing unsaved windows, sending messages, or changing critical system settings.

## Troubleshooting

- **`backend.userCancelled: true`:** The user explicitly cancelled the Wayland Remote Desktop prompt. Do **not** retry in a loop; inform the user and wait until they run `skydyve pair` (or rely on `backgroundSafe: true` `actions`/AT-SPI2 tools).
- **`needsPairing: true` on Wayland:** Ask the user to run `skydyve pair` once (or enable `/dev/uinput` via `skydyve install`) for foreground input/screenshots. Do not loop.
- **Check live health fields:** `skydyve status` reports `backend.inputBackend` (`uinput`/`portal`/`x11`), `backend.uinputAvailable`, `backend.connected`, `backend.userCancelled`, `backend.restartCount`, `workspace.running`, and `workspace.restartCount`.
- **Occluded window click error:** Either run `windows focus <id>`, use `actions` for background D-Bus control, or launch with `launch --background`.
- **Stale ref error:** Re-run `snapshot` on the target window to refresh `e*`/`o*` refs.
