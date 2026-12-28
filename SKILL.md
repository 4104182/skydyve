---
name: skydyve
description: "See, understand, and navigate a real Linux desktop (Wayland, X11, and hidden background workspaces) with focus-free background input using Skydyve. Prefer MCP tools first; work context -> window_input/semantic action -> effect check without raising, stealing focus, moving the pointer, or touching the clipboard; use a bound target, per-target capabilities, opt-in idle-resume, and explicit foreground handoff only when needed."
---

# Skydyve — Universal Linux Desktop Control

**Skydyve** (`skydyve`) lets you inspect, understand, and operate Linux desktop apps across distributions and desktop managers through a local daemon — including **background control while the user keeps using their mouse and keyboard**.

Skydyve never raises or focuses windows unless the user explicitly permits it (`raise: true` or `placement: "foreground"`), or you explicitly opt into the idle-resume policy (`resumeWhenIdle: true`) that waits for 10s of user idle and aborts if the user returns. It works without image capture: use live context, semantic accessibility trees, DOM/accessibility trees in the browser, and effect checks instead.

**Focus-free background input:** `window_input` (and the existing `click`/`fill`/`type`/`press`/`scroll`/`hover`/`drag` tools on a bound target/ref) routes without focus, pointer movement, or clipboard writes in priority order: **AT-SPI2 no-focus actions / EditableText / Selection / Value / scroll-to (with readback verification) → per-tab browser CDP input (focus emulation, never activating the tab/window) → X11/XWayland `XSendEvent`** (compatibility route, window-relative events). Bound targets and refs survive focus changes. When no route can work, Skydyve returns an honest `needsForeground: true` with `capabilities: {atspiActions, editableText, cdp, xsend}` instead of stealing focus.

## Step 0: MCP Setup & Load Gate (Mandatory)

Before automating anything with Skydyve, check whether `skydyve` MCP tools are already loaded in your active tool list:

1. **If `skydyve` MCP tools are loaded:** Use them directly. Do **not** shell out to the `skydyve` CLI.
2. **If `skydyve` MCP tools are NOT loaded:** Do **not** silently stay on the CLI.
   - **Do what you can automatically:** Run `skydyve mcp-setup --check`, and if any detected agent config is missing, run `skydyve mcp-setup` to register `skydyve mcp` (across Gemini, Antigravity CLI/App/IDE, Claude Code, Cursor, OpenCode, and Codex) and refresh global `SKILL.md` files.
   - **Prompt the user for what you cannot do:**
     - Ask the user to **reload/restart their AI client (or refresh MCP servers)** so `skydyve` MCP tools load into this session (you cannot restart your own host client).
     - If `skydyve` is not installed or you lack write/shell access, provide the exact one-line install/setup command or `mcpServers` JSON snippet.
     - If foreground OS permissions are missing (`needsPairing: true` or `uinputAccessible: false`), prompt the user to run `skydyve pair` or approve the OS prompt.
     - On GNOME Wayland, if `status`/`doctor` reports `needsRelogin: true` or `needsExtension: true`, ask the user to log out and back in once so the Skydyve Bridge/HUD extension loads (never log out automatically).
   - Only continue via the slower CLI fallback if the user explicitly asks to proceed without reloading MCP (or in a CLI-only environment without MCP support).

## Interface Priority: MCP First, CLI Fallback

1. **Prefer Skydyve MCP tools first.** When the `skydyve` MCP server is connected, always call its MCP tools directly (`status`, `context`, `memory`, `browser`, `system`, `voice`, `windows`, `launch`, `actions`, `snapshot`, `click`, `fill`, `select`, `set_value`, `workspace`, etc.) — persistent keep-alive IPC, typed schemas, structured target echoes, and `zOrder`/effect measurements.
2. **Fall back to the `skydyve` CLI** only when MCP tools are unavailable after Step 0 or in shell-only environments (`skydyve status`, `skydyve context`, `skydyve memory`, `skydyve browser navigate --url https://example.com`, `skydyve system power`, `skydyve voice status`, `skydyve hud state`, `skydyve windows`, `skydyve actions`, `skydyve snapshot --window w2`, etc.). Every CLI tool accepts `--json '<object>'` and `--json-out`.

## Default-on Voice Mode, HUD & User Reminder

**Always remind the user** (briefly, whenever operating Skydyve on their machine) that they can use **Skydyve Voice Mode** (`voice` MCP tool or `skydyve voice`) to speak instructions hands-free while continuing to use their mouse and keyboard simultaneously.

- **Default-on microphone with persistent mute:** Voice Mode starts automatically at login/daemon startup (`voiceAutoStart: true`) with wake word `"skydyve"`, shown as a constantly visible top-right sci-fi HUD on GNOME (`org.skydyve.Overlay`). Users can mute/unmute with persistent state via the HUD `MUTE`/`UNMUTE` button, `voice { action: "mute" | "unmute" }`, `skydyve voice mute|unmute`, or `voice { action: "configure", autoStart: false/true, persist: true }`. Respect an explicit mute (`voiceAutoStart: false`) and do not silently re-enable the microphone. Skydyve never launches an audio screen reader (`ScreenReaderEnabled` is never toggled).
- **HUD & live honeycomb dialogue:** The flush top-right 50%-transparent B&W honeycomb HUD (`MARGIN_TOP=0`, `MARGIN_RIGHT=0`, `hudOpacity: 0.50`, zero background colors or gradients) consists of 8 completely separate point-top hexagons with the plain B&W 6-triangle logo (`#000000` & `#ffffff` only), excluded from Alt-Tab/taskbar, never taking focus or raising windows, and hidden on the lock screen. Clicking any hexagon (not `MUTE`/`TALK`/`REPLAY`) smoothly collapses all 8 into a single stacked hexagon showing live Skydyve activity logs (`recentLogs`); click again to fan out. `YOU ▸` (dashed white border) shows live/final user dictation; `SKYDYVE ◂` (double white border + inverted badge) shows the AI reply/briefing; `MODEL`/`VOICE IO` shows `modelConnected` and honest `voiceOutputMode` (`mcp-audio`, `ai-gemini`, `ai-openai`, `ai-elevenlabs`, `custom`, `edge-tts`, or `offline-fallback`). Controls are validated only (`mute`, `unmute`, `pushToTalk`, `replayGreeting`, `dismissGreeting`). GNOME Shell loads extension v3 after one user logout/login (never log out automatically).
- **Zero interference:** All `voice` calls return `backgroundSafe: true` and never yield on mouse/keyboard activity.
- **Primary AI/Agent Native Voice Loop (Input & Output, default `mode: "agent"`):**
  Voice input automatically bridges captured audio through `AgentVoiceBridge` (`voiceAgentBridge: "auto"`, disable with `"off"`): (1) custom `SKYDYVE_VOICE_AGENT_CMD`, (2) multimodal `gemini-api` / `openai-api` (env or `0600` `~/.config/skydyve/voice-secrets.json`), (3) signed-in `agy --print` (reusing a dedicated Skydyve voice conversation with native `.wav` audio + full MCP tools), (4) `gemini -p` (`@<wav>`), or (5) local STT + `claude`/`codex`/`opencode`. Continuous listening enforces the wake word (`"skydyve"`) and silently discards unmatched chatter; HUD `TALK` push-to-talk bypasses wake-word gating. MCP `DaemonClient` auto-re-registers client linkage on daemon restart so `modelConnected` stays live.
  Voice output priority is: (1) direct MCP native audio (`audioBase64` / `audioPath` -> `outputMode: "mcp-audio"`), (2) direct pure-stdlib AI voice APIs (`GEMINI_API_KEY`/`GOOGLE_API_KEY`, `OPENAI_API_KEY`, `ELEVENLABS_API_KEY`, or `SKYDYVE_VOICE_API_URL` / `SKYDYVE_TTS_CMD` — env or `0600` `voice-secrets.json`), (3) verified runnable neural `edge-tts` (with automatic `uvx --from edge-tts edge-tts` fallback if the shim is broken, and auto-repair via `uv tool install --force edge-tts` during install), and (4) last-resort offline fallback (`piper`/`espeak-ng`/`espeak`/`spd-say`/`festival`/`flite`, explicitly labeled `outputMode: "offline-fallback"`; disable with `allowOfflineFallback: false`).
  Connect credentials anytime via `skydyve voice connect --agent auto|agy|gemini|claude|codex|opencode|off --provider auto|gemini|openai|elevenlabs|custom --test` (or `voice { action: "connect" }`). Secrets are stored atomically in `0600` `~/.config/skydyve/voice-secrets.json` and never echoed.
  1. Run `voice { action: "calibrate", apply: true }` if needed, or tune with `voice { action: "configure", mode, energyThreshold, silenceSeconds, wakeWord, sttCommand, includeAudio, autoStart, talkBack, ttsCommand, ttsVoice, ttsRate, persist }`. Settings live in `~/.config/skydyve/settings.json`.
  2. Capture speech with `voice { action: "wait" }` (blocks until an utterance arrives), `voice { action: "get_audio", id }`, `voice { action: "push_to_talk" }`, `voice { action: "listen" }`, or `voice { action: "poll" }`. MCP clients can also subscribe to `voice://skydyve/inbox` and watch `context.pendingVoice` and `modelConnected`.
  3. Push live or final dictation text with `voice { action: "dictate", text, final }`, transcribe via inline MCP `audio` (`audio/wav` on MCP `2025-03-26+`) or `audioPath`, execute context-first Skydyve tools, and resolve with `voice { action: "resolve", id, transcript, intent, reply, speak: true }` (prints both `YOU ▸` and `SKYDYVE ◂` in the HUD and speaks `reply` aloud automatically when `talkBack` is enabled). Or call `voice { action: "speak", text }` (accepts optional `audioPath`/`audioBase64` for model-generated audio) and `voice { action: "stop_speaking" }`.
  4. Watch `acoustic` and `agentHandoff.optimizationHints` (clipping, noise floor vs threshold) and proactively adjust VAD settings via `voice configure`.

## Context-First & Background-First Hierarchy

**Workflow is always: `context` (state + event deltas) → semantic action (`actions`, `snapshot` AT-SPI, browser DOM/AX) → effect check (`context`/`snapshot`/`wait_for`).** Never ask for or rely on image capture; narrate changes from structured results.

0. **Tier 0 — Live Context (`context` tool):**
   - Call `context` for the warm world model: focused window, stack order with occlusion, bound target, dialogs, busy processes, browser state/events, system flags, recent sequenced events, and source health.
   - Pass the returned `cursor` as `since` to fetch only deltas (p95 < 15 ms warm). `wait_for` is event-driven and wakes on context events; keep using it for text/window/dialog/ref conditions.
   - The model reports `world`, `target`, `stack`, `focus`, `dialogs`, `busy`, `system`, `browser`, `events`, and `health`. If a source is degraded, `health` says so; fall back to `snapshot`/`windows`/`dom`.
1. **Tier 1 — Direct CDP background browser (`browser` tool):**
   - Use `browser` for all web pages and browser workflows: `start`, `navigate`, `snapshot`, `dom` (shadow/iframe piercing, selectors/xpath, attrs/styles/rects), `ax` (accessibility tree), `events` (console/network/navigation/DOM), `click`, `fill`, `press`, `scroll`, `text`, `eval`, `tabs`.
   - Runs headless (`--headless=new`, port `9225`, persistent profile) with `backgroundSafe: true`; page events feed `context`. Never calls `Page.bringToFront` or activates a target; never moves the user's mouse or steals focus.
2. **Tier 2 — Zero-cursor OS IPC (background-safe, never moves the user's mouse):**
   - `actions`: list/invoke `org.gtk.Actions` (app & window actions) and `org.mpris.MediaPlayer2` media controls.
   - `snapshot` (`e*` refs): compact AT-SPI2 tree (only `showing` widgets, semantic depth so GTK4/libadwaita and Electron trees remain intact). When `window` is omitted, snapshot operates on the session-bound target.
   - `click` (`e*` → AT-SPI2 action), `fill` (`EditableText`), `select` (`Selection`), `set_value` (`Value`), and `scroll { ref, dx: 0, dy: 0 }` (`scroll_to`) all run with `backgroundSafe: true` — even while the user is actively moving the mouse.
3. **Tier 3 — Background placement below user windows (`launch`, default `placement: "below"`):**
   - `launch { target: "...", placement: "below" }` (or CLI `skydyve launch <app>`) opens on the real desktop **under** the user's windows with activation tokens stripped, verifies the stack/focus with `ZOrderMeter`, binds the new window as the target, and returns `placement` + `zOrder`. `background: true` is an alias for `below`.
   - For an isolated, invisible Xvfb desktop use `placement: "hidden"` (or `workspace: true`) — existing `workspace` behavior with its own pointer, keyboard, clipboard, and EWMH focus.
   - On GNOME Wayland, native placement/stacking uses the **Skydyve Bridge** extension over `org.skydyve.Shell` (one logout/login after install). Without it, X11/XWayland stack control still works and native Wayland reports `stackKnown: false` / `needsExtension` while semantic control continues.
4. **Tier 4 — Focus-free input router for unfocused/occluded targets (`window_input`):**
   - Use `window_input { action, window, ref?, selector?, ... }` with actions `click|fill|type|press|scroll|drag|hover|invoke`. Coordinates `x/y/x1/y1/x2/y2` are **window-relative by default** (`windowRelative: true`); pass `windowRelative: false` for screen coordinates. All input tools route through the same shared focus-free router.
   - Priority: **AT-SPI2** no-focus actions / EditableText / caret-selection / Value / `scroll_to` with readback verification → **D-Bus** `org.gtk.Actions`/MPRIS (`actions` tool) → **per-tab CDP** input (`Input.*`/DOM, `Emulation.setFocusEmulationEnabled`, never `Page.bringToFront`/`Target.activateTarget`) → **X11/XWayland `XSendEvent`** (window-relative key/button/motion/wheel/drag events; compatibility-only and verified where possible). There is **no automatic focus-lease fallback**.
   - A successful background result returns `{ok, method, backgroundSafe, focusPreserved, targetFocusedByUser, verified, window}`. When impossible the failure contract is `{ok: false, needsForeground: true, reason, capabilities: {atspiActions, editableText, cdp, xsend}, idleResume, hint}` — stop and use `handoff`, a hidden workspace, an app adapter, or an explicit opt-in route.
   - **Native Wayland hard limit:** GNOME provides no general API to route input to an unfocused native surface. Accessible apps (AT-SPI actions/editable text) and attached CDP tabs work focus-free; other native Wayland apps cannot receive background input without focus. Report the limitation honestly and offer `handoff`, a hidden Xvfb workspace (`workspace: true`), or an app-specific adapter. Normal Chrome without remote debugging cannot be attached via CDP.
   - **Opt-in idle-resume (`resumeWhenIdle: true`):** policy defaults `resumeForegroundAfterIdle: true`, `resumeForegroundIdleMs: 10000`, `resumeForegroundMaxWaitMs: 15000`. When passed per call and a background route was impossible, Skydyve waits until the user has been idle for 10s, then resumes foreground work; if the user returns during the wait it aborts and returns `yieldedToUser: true` (never steal focus while the user is active). This is opt-in per call, not automatic.
   - **`requireBackground: true`** refuses to raise/idle-resume/use foreground input and returns `needsForeground` only.
   - Never move the real pointer onto an occluded window, never click through onto the user's foreground window, never touch the clipboard, and never silently focus or raise it. Occlusion blocks only real-pointer foreground paths, not AT-SPI/CDP background routes.
5. **Tier 5 — Local OCR (`o*` refs):**
   - Optional and internal: only for visible/active or workspace targets when AT-SPI2 returns fewer than 3 interactive controls and `tesseract` is installed. Occluded targets are never captured; results report `ocrSkipped: "occluded"`. Prefer context/DOM/AX/AT-SPI over OCR.

## Targets, Placement, and Refusals

- **Bound target:** `launch`, the first successful `snapshot` with `window`, `windows { action: "target", window }`, and `memory { action: "set_target", window }` bind a target. Omitting `window` acts on the bound target — Skydyve never falls back to the currently active window.
- **Window echo:** every window result includes `{id, app, title, focusedByUser, stackIndex, occluded, hiddenWorkspace}` plus per-target `capabilities: {atspiActions, editableText, cdp, xsend}`. Visible/unfocused and hidden-workspace windows report `focusedByUser: false` (hidden workspace also `hiddenWorkspace: true`). Stale snapshot `window_active`/focus flags are ignored; `focusedByUser` always reflects the live stack. Closed targets return `gone: true` with `lastKnown`; unbound actions return `needsTarget: true` with `candidates`.
- **Per-agent/session/run tracking:** pass MCP `meta`/`_meta` (`{agent, session, run}`), `SKYDYVE_AGENT`/`SKYDYVE_SESSION`/`SKYDYVE_RUN` (or `SKYDYVE_CONTEXT=agent:session:run`), or CLI `--agent/--session/--run` to isolate target, tasks, tabs, handoffs, origin window, notes, and journal per agent/session/run. `memory { action: "contexts" }` lists contexts and the current key.
- **Policy:** under `zOrderPolicy: "background"`, focus/raise/maximize paths return `{ok: false, refused: "zOrderPolicy=background", needsForeground: true, window, hint}` unless the caller passes `raise: true` (or `placement: "foreground"` on `launch`) with explicit user permission. Every mutating tool attaches measured `zOrder: {raised, focusChanged, targetStackIndex, focusedByUser, focusWindow, stackKnown}`; unexpected raises set `policyViolation: true`.
- **Effect checks:** `snapshot { diff: true }`, `context { since }`, or `wait_for --event <type>` confirm the result. Do not assume an action succeeded.

## Standard Workflow

1. **Step 0:** Confirm `skydyve` MCP tools are loaded (if not, run `skydyve mcp-setup` and ask the user to reload their client).
2. Call `status` (once per session) and `memory { action: "summary" }` (or inspect `status.memory`) to recall recent actions, launched windows/tabs, and the current task. Use `memory { action: "set_task", task: "..." }` on multi-step tasks. Check `status.wm`, `status.context`, and `status.target`.
3. Call `context` to see the live stack/focus/dialogs/events and use `wait_for` for changes.
4. For **web pages**, use `browser` directly (`dom`/`ax`/`events`) — no physical mouse/focus impact.
5. For **native apps**, use the bound target or `windows { action: "list" }`, check `actions { action: "list", window: "wX" }`, then `snapshot { window: "wX", interactive: true }` (use `find` / `within` / `diff` to stay compact).
6. Act with `window_input` (preferred for bound targets), `browser`, `actions`, `select`, or `set_value`. Existing `click`/`fill`/`type`/`press`/`scroll`/`hover`/`drag` route through the same focus-free router. To open an app without disturbing the user, use `launch { target: "...", placement: "below" }`.
7. Verify with `context { since }`, `snapshot { diff: true }`, or `wait_for` (event-driven), and narrate what changed from those results.
8. **After completing a task, focus back to the window where you (the agent using Skydyve) are running** via `memory { action: "complete_task" }` or `memory { action: "refocus" }` — **only** with explicit `raise: true` (with user permission) or `resumeWhenIdle: true` (waits for 10s idle and aborts if the user returns). Never focus silently while the user is active. Record the origin via `SKYDYVE_AGENT_WINDOW` or `memory { action: "set_origin", window: "..." }`; otherwise Skydyve auto-captures the focused non-hidden window as origin.
9. Include a brief reminder that the user can use **Voice Mode** (`voice` / `skydyve voice`) to give hands-free instructions while working simultaneously; mention the top-right HUD `MUTE`/`TALK` controls (and that one logout/login loads the GNOME HUD if `needsRelogin: true`).

## Tool Reference

| MCP Tool | Key Arguments | CLI Equivalent | Purpose |
| --- | --- | --- | --- |
| `status` | — | `skydyve status` | Session, daemon, `wm`/bridge, `target`, `context`, `mcp` setup, `memory`, `browser`, `voice`, workspace, AT-SPI2, OCR |
| `context` | `since`, `include` (`stack`/`events`/`dialogs`/`busy`/`system`/`browser`/`focus`), `maxEvents`, `window` | `skydyve context [--since N]` | Live world model + event deltas + source health |
| `system` | `action` (`processes`\|`sessions`\|`power`\|`network`\|`notifications`\|`logs`\|`mounts`\|`all`), `pid`, `filter`, `limit`, `unit`, `lines`, `priority` | `skydyve system [action]` | Read-only OS state, bounded output, no shell |
| `memory` | `action` (`summary`\|`list`\|`set_task`\|`clear`\|`target`\|`set_target`\|`clear_target`\|`contexts`\|`set_origin`\|`clear_origin`\|`refocus`\|`complete_task`), `limit`, `tool`, `window`, `task`, `note`, `raise`, `resumeWhenIdle`, `refocus` | `skydyve memory [action]` (`history` alias) | Per-agent/session/run memory, target binding, origin window, post-task refocus, redacted action journal |
| `browser` | `action` (`status`\|`start`\|`navigate`\|`snapshot`\|`dom`\|`ax`\|`events`\|`click`\|`fill`\|`press`\|`scroll`\|`text`\|`eval`\|`tabs`\|`stop`), `url`, `ref`, `selector`, `xpath`, `attrs`, `styles`, `since` | `skydyve browser <action>` | Background Chromium CDP control incl. DOM/AX/events (`backgroundSafe: true`) |
| `voice` | `action` (`status`\|`listen`\|`start`\|`stop`\|`mute`\|`unmute`\|`push_to_talk`\|`poll`\|`wait`\|`get_audio`\|`dictate`\|`speak`\|`stop_speaking`\|`command`\|`calibrate`\|`configure`\|`resolve`), `mode`, `id`, `text`, `transcript`, `intent`, `reply`, `speak`, `talkBack`, `audioPath`, `audioBase64`, `voice`, `rate`, `wait`, `final`, `tool`, `args`, `includeAudio`, `energyThreshold`, `autoStart`, `persist` | `skydyve voice [action] [--speak\|--no-speak] [--wait] [--no-auto-start]` | Default-on model-powered voice input, live dictation, talk-back TTS, persistent mute/unmute, push-to-talk, telemetry, calibration & routing |
| `hud` | CLI only (`state`\|`mute`\|`unmute`\|`push-to-talk`\|`replay-greeting`\|`dismiss-greeting`) | `skydyve hud [action]` | Read HUD state or send validated `org.skydyve.Overlay` action |
| `windows` | `action` (`list`\|`target`\|`focus`\|`close`\|`minimize`\|`maximize`), `window`, `workspace`, `raise`, `force` | `skydyve windows [action] [window] [--raise]` | List windows/stack/occlusion + per-target capabilities, bind target, or control windows (focus gated) |
| `launch` | `target`, `args`, `placement` (`below`\|`hidden`\|`foreground`), `background`, `workspace`, `raise` | `skydyve launch [--placement below\|hidden\|foreground] <target>` | Launch below user windows by default; hidden Xvfb via `hidden`/`--workspace`; binds target |
| `actions` | `action` (`list`\|`invoke`\|`mpris`), `window`, `name`, `scope`, `param` | `skydyve actions [list\|invoke\|mpris]` | Background-safe D-Bus `org.gtk.Actions` & `MPRIS` control |
| `snapshot` | `window`, `interactive`, `find`, `diff`, `delta`, `within`, `depth`, `ocr` | `skydyve snapshot [flags]` | Compact semantic UI outline (`e*`), target-bound by default; OCR only visible/workspace |
| `window_input` | `action` (`click`\|`fill`\|`type`\|`press`\|`scroll`\|`drag`\|`hover`\|`invoke`), `window`, `ref`, `selector`, `text`, `combo`, `x`/`y`/`x1`/`y1`/`x2`/`y2` (window-relative by default), `button`, `double`, `clear`, `paste`, `pointer`, `windowRelative`, `requireBackground`, `resumeWhenIdle`, `raise`, `workspace` | `skydyve window-input <action> [flags]` | Focus-free target-directed input: AT-SPI2 → CDP → XSendEvent; returns explicit contract or `needsForeground` with capabilities/idleResume |
| `click` | `ref` or `x`/`y`, `button`, `double`, `pointer`, `window`, `requireBackground`, `resumeWhenIdle`, `workspace`, `raise` | `skydyve click <ref\|--x --y> [--raise]` | Routed through focus-free input router (AT-SPI2/CDP/XSendEvent) → `needsForeground`; explicit `raise` gated |
| `select` | `ref`, `index`, `window` | `skydyve select <ref> [--index N]` | AT-SPI2 Selection (background-safe) |
| `set_value` | `ref`, `value`, `window` | `skydyve set-value <ref> <val>` | AT-SPI2 Value (background-safe) |
| `move` | `x`/`y`, `dx`/`dy`, `ref`, `smooth`, `workspace` | `skydyve move [flags]` | Absolute, relative, or smooth pointer glide |
| `mouse_button` | `action` (`down`\|`up`), `button`, `x`/`y`, `workspace` | `skydyve mouse-button <down\|up>` | Hold or release a mouse button |
| `fill` | `ref`, `text`, `paste`, `clear`, `sequential`, `delayMs`, `window`, `requireBackground`, `resumeWhenIdle`, `workspace`, `raise` | `skydyve fill <ref> <text> [--delay-ms N] [--raise]` | Sequential EditableText/CDP/XSendEvent with readback → `needsForeground`; clipboard preserved (bulk paste only with `paste: true`) |
| `type` | `text`, `ref`, `window`, `selector`, `paste`, `sequential`, `delayMs`, `requireBackground`, `resumeWhenIdle`, `workspace`, `raise` | `skydyve type <text> [--delay-ms N] [--raise]` | Sequential character-by-character typing via focus-free router (default `typeCharDelayMs: 20`; never auto-pastes on `\n` or `>120` chars — bulk paste only with `paste: true`) |
| `press` | `combo`, `ref`, `window`, `selector`, `requireBackground`, `resumeWhenIdle`, `workspace`, `raise` | `skydyve press <combo> [--raise]` | Press key/shortcut via focus-free router (CDP Input / XSendEvent) or `needsForeground` |
| `hover` | `ref` or `x`/`y`, `workspace` | `skydyve hover <ref\|--x --y>` | Move pointer without clicking (occluded → `needsForeground`) |
| `drag` | `fromRef`/`x1,y1`, `toRef`/`x2,y2`, `workspace` | `skydyve drag [flags]` | Drag and drop |
| `scroll` | `dx`, `dy`, `ref` or `x`/`y`, `workspace` | `skydyve scroll [--ref \| --dy]` | AT-SPI2 `scroll_to` (when `dx=dy=0`) or wheel scroll |
| `workspace` | `action` (`status`\|`start`\|`stop`), `width`, `height` | `skydyve workspace [status\|start\|stop]` | Manage isolated hidden Xvfb background desktop |
| `wait_for` | `text`, `textGone`, `window`, `app`, `ref`, `timeout`, `ocr`, `since`, `event` | `skydyve wait-for [flags]` | Event-driven wait (context cursor + event prefix) or stateless condition polling |
| `clipboard` | `action` (`get`\|`set`\|`copy_focused`), `text`, `workspace` | `skydyve clipboard [action] [text]` | Read, write, or copy focused selection |
| `handoff` | `message`, `timeout` | `skydyve handoff "<message>"` | Notify user (`Continue` / `skydyve resume`) and wait |
| `run_steps` | `steps: [{tool, args}, ...]` | `skydyve run-steps '<json>'` | Run ordered steps sequentially |

Human-only diagnostics (not available to MCP/agents): `skydyve doctor` and `skydyve debug`.

## Self-Healing & Auto-Restart

Skydyve automatically recovers if its built-in display or remote access session is closed:

- **Built-in hidden display (`workspace` / `Xvfb`):** Automatically restarts if closed or killed unexpectedly while active (`workspace.autoRestart`, `workspace.restartCount`). Only an explicit `workspace { action: "stop" }` or daemon shutdown stops it permanently.
- **On-Demand Wayland Remote Access (`remoteAccessOnDemand: true`):** Skydyve closes the Wayland `RemoteDesktop` / `ScreenCast` session **immediately** when no longer in use (entering `backend.standby: true` with your saved `restore-token` and no persistent sharing indicator) and resumes silently on demand when an operation needs it. If the session drops *mid-operation*, Skydyve auto-reconnects unless you explicitly cancelled (`backend.userCancelled: true`, `backend.restartCount`).
- **One-step install:** `install.sh` / `skydyve install` ships the complete Voice module (Python modules, HUD extension, logo assets) and automatically detects and installs only what the target machine is lacking — desktop packages, optional `xvfb`/`openbox` and `tesseract-ocr`, missing voice audio/TTS packages (`pipewire-bin`/`ffmpeg`/`espeak-ng` + runnable neural `edge-tts` via `uv`, `pipx`, or isolated `voice-venv`), `/dev/uinput` udev rule, Skydyve Bridge + HUD GNOME extension, global `SKILL.md` files, and `skydyve mcp` registration. Pass `--no-voice-deps` to skip voice package installation.

## User Input Priority & Safety

- **User input/output always comes first.** Skydyve keeps the screen silently readable without launching an audio screen reader and never toggles `ScreenReaderEnabled`.
- **Use `backgroundSafe: true` tools when the user is busy.** Calls that do not touch the real pointer/keyboard bypass `yieldedToUser`. For foreground input, if any call returns `yieldedToUser: true`, stop and wait or switch to `actions` / `context` / `browser` / `workspace` — never retry in a loop or pass `force: true` unless explicitly permitted.
- **Never raise, focus, or steal focus unless the user allows it.** The HUD must never take keyboard focus, appear in Alt-Tab/taskbar, or be driven by arbitrary commands. Keep `zOrderPolicy: "background"`; only pass `raise: true` / `placement: "foreground"` when the user has explicitly asked for that window to come forward, or pass `resumeWhenIdle: true` for the opt-in idle-resume policy (10s idle wait, aborts with `yieldedToUser: true` if the user returns). Background routes never grab focus, move the real pointer, or change the clipboard, and never use `xdotool type/key/mousemove`, XTest, uinput, global paste, `Page.bringToFront`, or `Target.activateTarget`. If a result says `needsForeground: true` or `refused: "zOrderPolicy=background"`, use `handoff`, a hidden workspace, or ask the user.
- **Report unsupported native Wayland honestly:** if a native Wayland window lacks AT-SPI actions/editable text and CDP, do not silently steal focus — return/relay the limitation and offer handoff, hidden workspace, idle-resume (opt-in), or an app adapter.
- **Never guess credentials or bypass security prompts.** Use `handoff` for `sudo` passwords, logins/2FA, passkeys, payments, or visual challenges.
- **Confirm destructive actions.** Ask the user before deleting files, closing unsaved windows, sending messages, or changing critical system settings.
- **`system` is read-only.** It validates arguments, bounds output to 50 KB, and never runs a shell or root command.

## Troubleshooting

- **`backend.userCancelled: true`:** The user explicitly cancelled the Wayland Remote Desktop prompt. Do **not** retry in a loop; inform the user and wait until they run `skydyve pair` (or rely on `backgroundSafe: true` `actions`/AT-SPI2/`browser` tools).
- **`needsPairing: true` on Wayland:** Ask the user to run `skydyve pair` once (or enable `/dev/uinput` via `skydyve install`) for foreground input. Do not loop.
- **`needsTarget: true`:** Bind a candidate from `candidates` via `windows { action: "target", window: "wX" }`, `snapshot { window: "wX" }`, or `memory { action: "set_target", window: "wX" }`. If the result says `gone: true`, the old target closed — bind a new target.
- **`needsForeground: true` / `refused: "zOrderPolicy=background"`:** The target is occluded/unfocused and no background-safe input path succeeded. Inspect `capabilities: {atspiActions, editableText, cdp, xsend}` and `idleResume`; use `actions`/`context`/`browser`, `handoff`, hidden workspace, or retry with `resumeWhenIdle: true` only when appropriate. Native Wayland surfaces without AT-SPI actions/editable text or CDP cannot receive focus-free input.
- **`yieldedToUser: true` during idle-resume:** The user returned while waiting for 10s idle; stopped instead of stealing focus. Wait and retry later or use background-safe tools.
- **Post-task refocus refused:** Call `memory { action: "refocus" }` or `complete_task` with `raise: true` (with user permission) or `resumeWhenIdle: true`; set `SKYDYVE_AGENT_WINDOW` or `memory { action: "set_origin" }` if the agent window is unknown.
- **`needsExtension` / `needsRelogin` on GNOME Wayland:** The Skydyve Bridge extension is not connected. Install with `skydyve install` and ask the user to log out and back in once (extension installs do not take effect until the shell reloads). Until then native Wayland runs in degraded semantic mode while X11/XWayland stack control still works.
- **`status` / `doctor` health fields:** Check `wm.provider`, `wm.capabilities`, `wm.bridge.connected`, `wm.bridge.needsRelogin`, `context.health`/`lagMs`, `backend.inputBackend`, `backend.connected`, `workspace.running`.
- **Stale ref error:** Re-run `snapshot` on the target window to refresh `e*`/`o*` refs.
