# Skydyve

> Current release: **v0.2.0** · **License:** [MIT](LICENSE) · **Contributing:** [CONTRIBUTING.md](CONTRIBUTING.md)

**Skydyve** (`skydyve`) is a lightweight Linux desktop automation CLI, background daemon, and MCP server that lets AI agents **understand and operate** a real Linux desktop on **Wayland** and **X11** — without stealing focus, raising windows, or interrupting your mouse and keyboard.

Background work is now the default: launches stay **below** your windows, actions target a **bound window**, `context` provides a live world model, and results report measured `zOrder`/effects. No image capture is needed or exposed to agents.

## Previews

| Expanded 50% B&W Honeycomb HUD | Collapsed Stacked Activity-Log Hex |
| --- | --- |
| ![Skydyve 50% B&W 8-hexagon honeycomb HUD](docs/previews/skydyve-hud.png) | ![Skydyve collapsed stacked hexagon showing live logs](docs/previews/skydyve-hud-collapsed.png) |

| Full-Screen Mouse-Interactive Installer TUI | Live CLI Output (`doctor`, `context`, `voice status`) |
| --- | --- |
| ![Skydyve full-screen mouse-interactive installer TUI](docs/previews/skydyve-tui-preview.png) | ![Skydyve live CLI output](docs/previews/skydyve-cli-action.png) |

## Install

Run the one-line installer. It checks the target machine and installs **only missing** prerequisites (`git`, `python3`, desktop packages, and optional OCR), installs `~/.local/bin/skydyve`, adds global `SKILL.md` files, configures detected MCP agents, enables silent session accessibility, installs the **Skydyve Bridge + HUD** GNOME Shell extension and single-instance daemon login autostart (`~/.config/autostart/skydyve-daemon.desktop`), and pairs the Wayland portal once. GNOME Shell loads the updated extension/HUD after one logout/login (Skydyve never logs you out automatically):

Interactive install (humans — prompts via `/dev/tty` even when piped):

```bash
curl -fsSL https://raw.githubusercontent.com/MO3-Labs/skydyve/main/install.sh | bash
```

Non-interactive / agent-friendly install:

```bash
curl -fsSL https://raw.githubusercontent.com/MO3-Labs/skydyve/main/install.sh | bash -s -- -y
```

### Installer Flags

| Flag                   | Description                                                                                                            |
| ---------------------- | ---------------------------------------------------------------------------------------------------------------------- |
| `-y`, `--yes`          | Skip confirmation prompts (agent-friendly).                                                                            |
| `--non-interactive`    | Never prompt for `sudo` password (uses `sudo -n`) or GUI pairing; fails fast with manual commands if `sudo` is needed. |
| `--no-deps`            | Check dependencies only; do not invoke the system package manager.                                                     |
| `--no-ocr-deps`        | Skip auto-installing optional `tesseract-ocr` / `tesseract`.                                                           |
| `--no-workspace-deps`  | Skip auto-installing optional `xvfb` / `openbox` (and Wayland workspace X11 helpers).                                  |
| `--no-voice-deps`      | Skip auto-installing missing voice packages (`pipewire-bin`/`ffmpeg`/`espeak-ng`), local Piper TTS + voice model, neural `edge-tts`, and isolated faster-whisper STT. |
| `--no-a11y`            | Skip session-wide accessibility setup (`gsettings`, `environment.d`, D-Bus).                                           |
| `--no-pair`            | Skip interactive Wayland portal pairing during install (run `skydyve pair` later).                                      |
| `--no-skills`          | Skip installing global `SKILL.md` files.                                                                               |
| `--no-uinput`          | Skip installing `/etc/udev/rules.d/80-skydyve-uinput.rules` (`TAG+="uaccess"`).                                         |
| `--no-extension`       | Skip installing the Skydyve Bridge GNOME Shell extension.                                                              |
| `--no-modify-path`     | Do not append `~/.local/bin` to shell profiles (`~/.bashrc`, `~/.zshrc`, `~/.profile`).                                |
| `-a`, `--agent <name>` | Configure only the named agent(s) (repeatable: `gemini`, `claude`, `cursor`, `opencode`, `codex`).                     |
| `--dir <path>`         | Custom checkout directory for remote installs (default: `${XDG_DATA_HOME:-~/.local/share}/skydyve/app`).                |
| `--repo <url>`         | Custom git repository URL for remote installs.                                                                         |
| `--ref <branch\|tag>`  | Git branch or tag to install (default: `main`).                                                                        |

> When `git` is missing and cannot be bootstrapped, `install.sh` falls back to downloading the archive tarball via `curl` + `tar`.

## Architecture

Skydyve works across Linux distributions and desktop managers (GNOME, KDE Plasma, Sway, Hyprland, XFCE, X11, Wayland, headless) with zero external pip dependencies:

1. **Live Context Engine (`context`):**
   - A background world model tracks focused window, stack order with occlusion, bound target, dialogs, busy processes, browser events, and system flags.
   - Events are sequenced and coalesced; `context { since }` returns only deltas, and `wait_for` wakes on events instead of polling.
   - Sensitive fields (passwords, tokens, cookies, clipboard contents, network headers) are redacted before events enter the model.
2. **Z-order-Safe Background Control:**
   - **Placement policy:** `zOrderPolicy: "background"` by default. `launch` opens apps **below** your windows (`placement: "below"`), strips activation tokens, arms the compositor to keep them lowered, verifies focus/stack with `ZOrderMeter`, and binds the new window as the target. `placement: "hidden"` (or `workspace: true`) uses an isolated Xvfb desktop; `placement: "foreground"`/`raise: true` requires explicit user permission.
   - **Bound target:** `launch`, the first `snapshot { window }`, `windows { action: "target" }`, and `memory { action: "set_target" }` bind a target. Bound targets/refs survive focus changes. Calls that omit `window` operate only on the bound target — Skydyve never falls back to the currently active window. Every window echo carries `{id, app, title, focusedByUser, stackIndex, occluded, hiddenWorkspace, capabilities: {atspiActions, editableText, cdp, xsend}}`; visible/unfocused and hidden-workspace windows report `focusedByUser: false` (stale snapshot focus flags are ignored); closed targets return `gone: true`; unbound calls return `needsTarget: true` with `candidates`. Per-target capabilities are reported in `windows`, `context`, and `status`.
   - **Per-agent/session/run tracking:** pass MCP `meta`/`_meta` (`{agent, session, run}`), `SKYDYVE_AGENT`/`SKYDYVE_SESSION`/`SKYDYVE_RUN`/`SKYDYVE_CONTEXT`, or CLI `--agent/--session/--run` to isolate target, task, origin window, tabs, handoffs, and journal per agent/session/run; `memory { action: "contexts" }` lists them.
   - **Window-manager providers:** a GNOME Shell bridge extension (`org.skydyve.Shell`) for native Wayland stacking/lowering/no-raise focus; EWMH via `xprop`/`xdotool`/`wmctrl`/`xwininfo` for X11/XWayland; plus Sway, Hyprland, and KDE providers. If a bridge is unavailable, native Wayland degrades to `stackKnown: false`/`needsExtension` while semantic control continues.
3. **Focus-Free Background Input (`window_input` + shared router, never fights the user):**
   - **True focus-free input:** `window_input` (actions `click|fill|type|press|scroll|drag|hover|invoke`) and the existing input tools route through one shared router in priority order: **AT-SPI2** no-focus actions / EditableText / caret-selection / Value / `scroll_to` with readback verification → D-Bus `org.gtk.Actions`/MPRIS → **per-tab browser CDP** (`Input.*`/DOM with `Emulation.setFocusEmulationEnabled`; never `Page.bringToFront`/`Target.activateTarget`) → **X11/XWayland `XSendEvent`** window-relative key/button/motion/wheel/drag events. Background paths never call focus/raise, `xdotool type/key/mousemove`, XTest, uinput, global paste, or touch the clipboard; they preserve focus, pointer position, and clipboard.
   - **Coordinates:** `window_input` treats `x/y/x1/y1/x2/y2` as window-relative by default (`windowRelative: true`); pass `windowRelative: false` for screen coordinates.
   - **Success contract:** `{ok, method, backgroundSafe, focusPreserved, targetFocusedByUser, verified, window}`. **Failure contract:** `{ok: false, needsForeground: true, reason, capabilities: {atspiActions, editableText, cdp, xsend}, idleResume, hint}`. There is no automatic focus-lease fallback; focusing happens only under explicit `raise: true`, `handoff`, or the opt-in idle-resume path.
   - **Opt-in idle-resume:** settings defaults `resumeForegroundAfterIdle: true`, `resumeForegroundIdleMs: 10000`, `resumeForegroundMaxWaitMs: 15000`. Pass `resumeWhenIdle: true` per call to wait for 10s of user idle and resume foreground work if no background route works; if the user returns during the wait it aborts with `yieldedToUser: true` and never steals focus while the user is active. `requireBackground: true` forbids idle-resume/raise/foreground fallback.
   - **Native Wayland limit:** GNOME offers no general API to route input to an unfocused native surface. AT-SPI-accessible apps and attached CDP tabs work focus-free; unsupported native Wayland apps return an honest `needsForeground` (offer `handoff`, hidden workspace, opt-in idle-resume, or an app adapter) and are never silently focused. Normal Chrome without remote debugging cannot be attached.
   - **Post-task refocus:** after completing a task, focus back to the window where the agent using Skydyve is running via `memory { action: "complete_task" }` or `memory { action: "refocus" }` — only with explicit `raise: true` or `resumeWhenIdle: true`, never silently while the user is active. The origin window is auto-captured (or set via `SKYDYVE_AGENT_WINDOW` / `memory { action: "set_origin" }`).
   - If you are actively interacting, foreground input yields with `{"ok": false, "yieldedToUser": true}` instead of fighting your cursor or keyboard.
4. **Full Browser Control (`browser` via CDP):**
   - Own headless Chromium profile over Chrome DevTools Protocol: `start`, `navigate`, `snapshot`, `dom` (shadow-root/iframe piercing, selectors/xpath, attrs/styles/rects), `ax` (accessibility tree), `events`, `click`, `fill`, `press`, `scroll`, `text`, `eval`, `tabs`, `stop`.
   - Always `backgroundSafe: true`: never calls `Page.bringToFront` or `Target.activateTarget`, never moves your mouse or steals focus. Page navigation/console/network/dialog/DOM events feed `context`.
5. **Zero-Cursor OS IPC & Accessibility:**
   - Fast lazy **AT-SPI2** semantic tree (`e*` refs) with `showing` filtering, semantic depth for GTK4/libadwaita and Electron, and background `Action`/`EditableText`/`Selection`/`Value`/`scroll_to`.
   - Universal **D-Bus** control (`actions`): `org.gtk.Actions` and `org.mpris.MediaPlayer2`.
   - Silent upfront accessibility (`org.a11y.Status.IsEnabled`, `gsettings toolkit-accessibility`, `environment.d`) — never toggles `ScreenReaderEnabled` and never launches an audio screen reader.
6. **Hidden Workspace (`Xvfb` + optional `openbox`):**
   - `workspace` (or `launch --placement hidden`) runs GUI apps on a private virtual X11 display with its own pointer, keyboard, clipboard, and EWMH focus.
7. **Read-only System Inspection (`system`):**
   - Validated, shell-free access to `processes`, `sessions`, `power`, `network`, `notifications`, `logs`, and `mounts` with output bounded to 50 KB. Never runs root commands.
8. **Optional Internal OCR:**
   - Local OCR (`o*` refs via `tesseract`) is used only when AT-SPI2 returns sparse controls for a **visible/active or workspace** target. Occluded windows are never captured and report `ocrSkipped: "occluded"`.
9. **Default-on AI-Powered Voice Mode, Plain B&W Honeycomb HUD & Full-Screen Mouse TUI:**
   - The single-instance daemon starts automatically at login (`~/.config/autostart/skydyve-daemon.desktop`, identified by the **plain B&W 6-triangle hexagon logo** — strictly `#000000` & `#ffffff`, zero gradients/shades — and rotating `~/.local/share/skydyve/daemon.log` lines `[Skydyve pid=...]`).
   - On GNOME, the Skydyve extension (v5) renders a **50%-transparent B&W honeycomb HUD** defaulting flush top-right (`MARGIN_TOP = 0`, `MARGIN_RIGHT = 0`, `hudOpacity: 0.50`) built from **8 completely separate point-top hexagons** with zero background colors or gradients: `TARGET`/`TASK`, `MODEL`/`VOICE IO`, `SKYDYVE` identity (plain B&W logo + inverted status pill), `YOU ▸` dictation (dashed white border), `MIC LIVE` equalizer, clickable `MUTE`/`TALK`/`REPLAY` pills, `SKYDYVE ◂` talk-back (double white border + inverted badge), and `LAST`/`MODE`. **Drag any hexagon** (not the buttons) to reposition the HUD; the position is clamped to the monitor work area and persisted to settings via the overlay service's `SetPosition` method. Clicking **any** hexagon without dragging smoothly collapses all 8 hexagons into a single stacked deck whose face displays live Skydyve activity logs (`recentLogs`); clicking it again fans all 8 hexagons back out.
   - **Primary AI/agent voice (input & output):**
     - **Persistent ACP Live Voice Mode (`skydyve/acp_client.py` + `skydyve/voice_bridge.py`, `voiceAgentLive: true`):** keeps one dedicated voice session open over newline-delimited JSON-RPC stdio with `agy acp` or `opencode acp` (same runtime, account, model, and tools as your agent, separate from your text session). Streamed reply sentences are spoken in order through local Piper TTS and accumulated in the HUD. Barge-in (new speech, push-to-talk, or explicit stop) cancels the in-flight turn with `session/cancel`; after a reply, a follow-up window (`voiceFollowUpSeconds`, default 12s) lets you continue without repeating the wake word. ACP permission requests are denied by default (`voiceAcpPermissionPolicy: "deny"`) and can be opted into with `"allow"`.
     - **Autonomous input bridge (`skydyve/voice_bridge.py`, `voiceAgentBridge: "auto"`):** adapts delivery automatically to **speech or text** based on what the connected/target agent handles best — audio-capable agents (`agy`, `gemini`, `gemini-api`, MCP `2025-03-26+`) receive native `.wav` audio plus fast transcript hints (`deliveryFormat: "audio+text"`), while text-only agents (`claude`, `codex`, `opencode`, `openai-api`, MCP `< 2025-03-26`) automatically receive fast local STT text (`deliveryFormat: "text"`). Fast local STT (`faster-whisper` in isolated `~/.local/share/skydyve/voice-venv`, default `base.en`, auto-installed only when missing by `skydyve install`) gates the wake word locally in under a second using tolerant matching (`"skydyve"`, greetings, and phonetic spellings like `"skydive"`), and a latest-wins slot ensures newer speech is never buried behind older noise. HUD `TALK` push-to-talk bypasses wake-word gating. MCP `DaemonClient` auto-re-registers on daemon restart so `modelConnected` never drops. Transport fallback order: persistent ACP live session → MCP sampling → MCP inbox/notification → CLI bridge.
     - **Voice output priority:** (1) direct MCP native audio (`outputMode: "mcp-audio"`), (2) pure-stdlib AI voice APIs (env or `0600` `~/.config/skydyve/voice-secrets.json` configured via `skydyve voice connect`), (3) preferred local neural **Piper** (`piper-tts`, MIT, CPU-only, `outputMode: "local-neural"`, model in `~/.local/share/skydyve/voice-models/`), (4) verified runnable neural `edge-tts` (with automatic `uvx --from edge-tts edge-tts` fallback and `uv tool install --force edge-tts` repair during install), and (5) optional offline fallback (`espeak-ng`/`espeak`/`spd-say`/`festival`/`flite`, `outputMode: "offline-fallback"`).
   - **Sequential typing by default (`typeCharDelayMs: 20`):** `type`, `fill`, `window_input`, and `browser fill` type sequentially character-by-character across AT-SPI2 `EditableText`, browser CDP, X11 `XSendEvent` (per-char `XFlush`), `uinput`, Wayland keysyms, and `xdotool`. Skydyve never silently switches to bulk clipboard paste on `\n` or `>120` chars — clipboard paste is opt-in only via `paste: true` / `--paste`.
   - Both `install.sh` / `skydyve install` and `skydyve uninstall` run a **full-screen, mouse-interactive terminal TUI** (alternate screen buffer, SGR-1006 live hover / click / scroll wheel, live resize, `/dev/tty` support for `curl | bash`). Pass `--plain`, `--json-out`, or `--non-interactive` to bypass it.

## User Input Priority & Safety

Your input and output always come first:

- **Never raise or focus silently:** Focus/raise paths return `{ok: false, refused: "zOrderPolicy=background", needsForeground: true, hint}` unless the caller passes `raise: true` (or `placement: "foreground"` on `launch`) with explicit user permission, or opts into idle-resume per call with `resumeWhenIdle: true` (10s idle wait, aborts with `yieldedToUser: true` if the user returns). Every mutating tool measures and returns `zOrder: {raised, focusChanged, targetStackIndex, focusedByUser, focusWindow, stackKnown}` and sets `policyViolation: true` on unexpected raises.
- **Focus-free background input:** `window_input` and bound `click`/`fill`/`type`/`press`/`scroll`/`hover`/`drag` route AT-SPI2 → per-tab CDP → XSendEvent without focus, pointer movement, or clipboard changes; unsupported targets return honest `needsForeground` with `capabilities` and `idleResume` guidance.
- **Automatic yielding:** Skydyve checks hardware idle time before any foreground pointer, keyboard, focus, or clipboard-write action. If you are actively interacting, it yields with `{"ok": false, "yieldedToUser": true, "userIdleMs": ...}`.
- **Explicit override only:** Pass `--force` (CLI) or `force: true` (MCP) only when you explicitly permit interrupting active input.
- **Background-safe by default:** `context`, `snapshot`, `actions`, browser DOM/AX/events, `system`, and direct AT-SPI2 widgets never grab your mouse or move focus.
- **Clipboard preservation:** Paste-based `fill`/`type` saves and restores your previous clipboard.
- **Human handoffs:** `handoff` sends a desktop notification with a **Continue** button (or resume via `skydyve resume`) for `sudo` passwords, 2FA, passkeys, payments, or visual challenges. When a target reports `needsForeground`, use `handoff` or ask the user.

## MCP & Global Skills (MCP First, CLI Fallback)

`skydyve install` configures **both** so agents work out of the box (plus daemon login autostart at `~/.config/autostart/skydyve-daemon.desktop` and the HUD extension; one logout/login loads the GNOME extension):

1. **MCP server (preferred):** Registers `skydyve mcp` (local stdio JSON-RPC 2.0 over a persistent keep-alive Unix socket to the daemon) in detected configs:
   - Gemini (`~/.gemini/settings.json`)
   - Antigravity CLI (`~/.gemini/config/mcp_config.json`)
   - Antigravity (`~/.gemini/antigravity/mcp_config.json`)
   - Antigravity IDE (`~/.gemini/antigravity-ide/mcp_config.json`)
   - Claude Code (`~/.claude.json`)
   - Cursor (`~/.cursor/mcp.json`)
   - OpenCode (`~/.config/opencode/opencode.json`)
   - Codex (`~/.codex/config.toml`)

   Run `skydyve mcp-setup --check` to inspect or `skydyve mcp-setup` to register `skydyve mcp` and refresh global `SKILL.md` files anytime. When MCP tools are not yet loaded, agents following `SKILL.md` automatically register what they can and prompt you to reload/restart your AI client (or approve OS pairing).

   MCP gives agents typed tool schemas, persistent low-latency IPC, structured context/effect results, inline `audio/wav` blocks for default-on Voice Mode, HUD control via `voice`, and the `skill://skydyve/SKILL.md` resource.

2. **Global skill files (CLI fallback & skill discovery):** Installs [SKILL.md](SKILL.md) to `~/.agents/skills/skydyve/SKILL.md` and every detected agent's global skills directory (`~/.gemini/skills/`, `~/.claude/skills/`, `~/.codex/skills/`, `~/.cursor/skills/`, `~/.config/opencode/skills/`).

Manual MCP entry:

```json
{
  "mcpServers": {
    "skydyve": {
      "command": "/home/YOUR_USER/.local/bin/skydyve",
      "args": ["mcp"]
    }
  }
}
```

## Session Memory, Context, Browser & Voice Mode

### Persistent Session Memory (`memory` / `history`)
Skydyve records a rolling 500-event redacted journal (`~/.local/share/skydyve/history.jsonl`) and active working state (`~/.local/share/skydyve/session.json`, `0600` permissions) shared across MCP, CLI, and daemon restarts. It stores per-agent/session/run contexts (keyed `agent:session:run`, selectable via MCP `meta`/`_meta`, env vars, or CLI `--agent/--session/--run`; `memory contexts` lists them), the bound target (`memory target` / `memory set-target` / `memory clear-target`), task notes, origin window (`memory set-origin` / `clear-origin` / `refocus` / `complete-task`), and launched windows/tabs. Sensitive keys (`password`, `secret`, `token`, `cookie`) and long payloads (`>120` chars) are redacted automatically.

### Live Context (`context`)
`context` returns the warm world model: `target`, `stack` (with `stackIndex`, `focused`, `occluded`), `focused`, `dialogs`, `busy`, `browser`, `system`, sequenced `events`, `cursor`, and `health` (per-source health, WM provider/connection/stack status, lag). Pass the previous `cursor` as `since` for deltas only. `wait_for` accepts `since` and `event` for event-driven waits.

### Uninterrupted Background Browser (`browser` via CDP)
Control Chromium-based browsers (Chrome, Brave, Chromium) over Chrome DevTools Protocol using a pure-stdlib RFC 6455 WebSocket client with pooled tab connections. Defaults to `--headless=new` on port `9225` with a persistent profile (`~/.local/share/skydyve/browser-profile`). `dom`, `ax`, and `events` expose page structure and runtime events without visual capture; a dedicated event connection ingests navigation, console errors, failed requests, dialogs, downloads, and DOM mutations into `context`.

### Simultaneous Voice Input & Control (`voice`)
Speak instructions hands-free while keeping your hands on the mouse and keyboard. Skydyve captures 16 kHz mono audio via native PipeWire (`pw-record`), ALSA (`arecord`), or `ffmpeg` with pure-stdlib RMS Voice Activity Detection and live acoustic telemetry — and **the AI agent using Skydyve powers and optimizes Voice Mode** (default `mode: "agent"`).

- **Live Voice Mode over ACP (`voiceAgentLive: true`):** For `agy` and `opencode`, Skydyve keeps a persistent, dedicated voice ACP session open (`agy acp` / `opencode acp`) using the same runtime, account, model, and tools as the user's agent. The connected agent is still the brain; local components are ears and mouth. Reply sentences stream into a sequential local Piper TTS queue and the HUD dialogue bay as they arrive. Barge-in stops speech, clears queued sentences, and sends `session/cancel`. After a reply, `voiceFollowUpSeconds` (default `12`) keeps a follow-up window open so you can continue speaking without the wake word. ACP permission requests default to deny (`voiceAcpPermissionPolicy: "deny"`); set `"allow"` to opt in. If ACP is unavailable, Skydyve falls back to MCP sampling, MCP inbox/notification, and then the CLI bridge.
- **Model-powered with adaptive speech-or-text routing (`mode: "agent"`):** Voice Mode is **primarily powered by the model using it**. Local `faster-whisper` (`base.en` by default, isolated in `~/.local/share/skydyve/voice-venv`) gates the wake word and supplies agent text, while raw audio is attached only when the agent advertises audio support. Audio-capable agents receive inline `audio/wav` (or `audioPath`) plus the transcript hint (`audio+text`); text-only agents receive fast local STT text (`deliveryFormat: "text"`). The consuming AI model interprets intent with full `memory` and desktop/browser context, logs it with `voice resolve`, and speaks back aloud. Local STT also accepts `SKYDYVE_STT_CMD`, `whisper-cli`/`whisper-cpp`/`whisper`, `vosk`, `pocketsphinx`, or `SKYDYVE_STT_URL`.
- **Preferred local TTS (Piper):** `piper-tts` (MIT, CPU-only, fully offline) with the `en_US-lessac-medium` voice model is installed by `skydyve install` into the isolated voice environments. Piper runs before `edge-tts` and final offline fallbacks, and is configurable via `voicePiperModel` / `voice configure --piper-model`.
- **Default-on with persistent mute:** Voice Mode starts at login/daemon startup with wake word `"skydyve"`, and the top-right HUD shows listening state and an audio meter. Mute/unmute persists (`voiceAutoStart: false/true`) via the HUD `MUTE`/`UNMUTE` button, `skydyve voice mute|unmute`, or `voice { action: "mute"|"unmute" }`. Use push-to-talk (`TALK` / `skydyve voice push-to-talk` / `voice { action: "push_to_talk" }`) to capture one utterance while muted. Skydyve never launches an audio screen reader (`ScreenReaderEnabled` is never toggled).
- **Visual HUD greeting:** The startup briefing is rendered as animated typewriter text in the HUD, not spoken aloud; `REPLAY` replays it. The HUD is read-only state plus validated controls, never steals focus, and **can be dragged by any hexagon** (except `MUTE`/`TALK`/`REPLAY`) anywhere inside the work area; the position is persisted via `SetPosition` (`hudX`/`hudY`) across reloads. Clicking without dragging collapses/expands the honeycomb. After installing/updating the extension, one user logout/login is required for GNOME Shell to load the HUD (never logged out automatically).
- **Agents always remind you:** `SKILL.md` and MCP `SERVER_INSTRUCTIONS` direct agents to remind you that Voice Mode is available for simultaneous hands-free operation.

## Wayland vs X11

- **Wayland (Ubuntu GNOME / KDE / Sway / Hyprland):** Uses Linux kernel `/dev/uinput` for foreground input when accessible, with automatic fallback to a hardened `org.freedesktop.portal.RemoteDesktop` v2 + `org.freedesktop.portal.ScreenCast` v5 session (`restore-token`, `Session.Closed` handling, silent auto-reconnect) when needed for pointer/input. Native window stack control and placement use the compositor provider (Skydyve Bridge extension on GNOME with one logout/login after install; Sway/Hyprland/KDE native protocols otherwise). Without a native provider, stack knowledge is reported as degraded and semantic control continues.
- **X11 / XWayland:** Automatically uses `xprop`, `xdotool`, `wmctrl`, `xwininfo`, and `xclip` for EWMH stacking/lowering/no-raise focus and clipboard.

## Configuration & Dependencies

Settings live in `~/.config/skydyve/settings.json` (defaults applied automatically):

```json
{
  "autoEnableA11y": true,
  "autoRestartRemoteAccess": true,
  "remoteAccessOnDemand": true,
  "remoteAccessIdleTimeoutSeconds": 0.0,
  "autoRestartWorkspace": true,
  "defaultOcrMode": "auto",
  "snapshotDepth": 10,
  "snapshotMaxItems": 100,
  "ocrMinConfidence": 45,
  "userPriority": true,
  "userIdleThresholdMs": 2000,
  "yieldWaitSeconds": 0.8,
  "zOrderPolicy": "background",
  "backgroundPlacement": "below",
  "focusLeaseIdleMs": 1500,
  "focusLeaseMaxMs": 3000,
  "resumeForegroundAfterIdle": true,
  "resumeForegroundIdleMs": 10000,
  "resumeForegroundMaxWaitMs": 15000,
  "keepBelowWatch": true,
  "zOrderSettleMs": 200,
  "contextMaxEvents": 1000,
  "contextReconcileMs": 1000,
  "contextProcsIntervalMs": 500,
  "settingsVersion": 2,
  "voiceReminderEnabled": true,
  "voiceAutoStart": true,
  "voiceOverlayEnabled": true,
  "voiceGreetingEnabled": true,
  "voiceMode": "agent",
  "voiceIncludeAudio": "auto",
  "voiceWakeWord": "skydyve",
  "voiceEnergyThreshold": 450,
  "voiceSilenceSeconds": 1.2,
  "voiceMaxDurationSeconds": 15.0,
  "voiceAutoDispatch": false,
  "voiceSttCommand": null,
  "voiceTalkBack": true,
  "voiceTtsCommand": null,
  "voiceTtsVoice": "en-US-AndrewNeural",
  "voiceTtsRate": "+0%",
  "voiceAgentBridge": "auto",
  "voiceAgentCommand": null,
  "voiceAgentLive": true,
  "voiceAcpPermissionPolicy": "deny",
  "voiceSttModel": "base.en",
  "voicePiperModel": null,
  "voiceFollowUpSeconds": 12.0,
  "typeCharDelayMs": 20
}
```

Set `SKYDYVE_BACKEND=wayland` or `SKYDYVE_BACKEND=x11` to override session auto-detection. Supported package managers for automatic missing-dependency installation: `apt-get` (Ubuntu/Debian), `dnf` (Fedora/RHEL), and `pacman` (Arch). Check status anytime with `skydyve doctor` or `skydyve status`.

## CLI Usage

### Check & Configure MCP Registration

Preview detected AI clients without modifying configs:

```bash
skydyve mcp-setup --check
```

Register `skydyve mcp` and refresh global `SKILL.md` files:

```bash
skydyve mcp-setup
```

### Inspect State, Context, Memory, Windows, and Semantic UI Tree

Show live daemon, backend, target, browser, voice, and workspace status:

```bash
skydyve status
```

Read the live world model:

```bash
skydyve context
```

Read incremental context deltas for specific sections since a cursor:

```bash
skydyve context --since 42 --include stack,events,dialogs
```

Inspect session memory summary:

```bash
skydyve memory
```

Show the currently bound target window:

```bash
skydyve memory target
```

Record the active task and note in session memory:

```bash
skydyve memory set-task --task "Organize project files" --note "Started scan"
```

Inspect system power/battery status:

```bash
skydyve system power
```

Inspect recent Skydyve unit logs:

```bash
skydyve system logs --unit skydyve --lines 40
```

Run environment and dependency diagnostics:

```bash
skydyve doctor
```

List top-level windows with stack order, occlusion, and capabilities:

```bash
skydyve windows
```

Bind a target window (e.g. `w2`):

```bash
skydyve windows target w2
```

Capture a semantic UI snapshot of the bound target:

```bash
skydyve snapshot
```

Capture an interactive snapshot filtered by text on a specific window:

```bash
skydyve snapshot --window w2 --interactive --find "Save"
```

Capture a diff snapshot against the previous snapshot:

```bash
skydyve snapshot --window w2 --diff
```

Capture a snapshot with automatic internal OCR fallback when sparse:

```bash
skydyve snapshot --ocr auto
```

### Background Launch & Explicit Foreground

Launch an application below user windows (focus-free default):

```bash
skydyve launch gedit
```

Launch an application on an isolated hidden Xvfb workspace:

```bash
skydyve launch gedit --placement hidden
```

Explicitly focus and raise a window when permitted:

```bash
skydyve windows focus w2 --raise
```

### Background Browser Control (CDP)

Start the managed background Chromium browser:

```bash
skydyve browser start
```

Navigate the background browser to a URL:

```bash
skydyve browser navigate https://example.com
```

Capture a semantic snapshot of the current page:

```bash
skydyve browser snapshot
```

Query DOM nodes with specific attributes:

```bash
skydyve browser dom --selector "#main" --attrs id,class
```

Inspect interactive nodes in the browser accessibility tree:

```bash
skydyve browser ax --interactive-only
```

Read captured browser runtime events:

```bash
skydyve browser events
```

Click a browser element ref without stealing focus:

```bash
skydyve browser click b1
```

Extract readable page text:

```bash
skydyve browser text
```

Stop the managed background browser:

```bash
skydyve browser stop
```

### Default-On Agent-Powered Hands-Free Voice Mode

Check Voice Mode status and telemetry:

```bash
skydyve voice status
```

Mute Voice Mode persistently:

```bash
skydyve voice mute
```

Unmute Voice Mode persistently:

```bash
skydyve voice unmute
```

Capture one utterance with push-to-talk (works even while muted):

```bash
skydyve voice push-to-talk
```

Calibrate ambient microphone energy threshold and persist it:

```bash
skydyve voice calibrate --duration 2.0 --persist
```

Configure agent-powered voice mode with automatic audio delivery:

```bash
skydyve voice configure --mode agent --include-audio auto --persist
```

Enable persistent ACP live voice mode with local STT and follow-up window:

```bash
skydyve voice configure --agent-live --acp-permission-policy deny --stt-model base.en --follow-up-seconds 12 --persist
```

Disable persistent ACP live voice mode:

```bash
skydyve voice configure --no-agent-live --persist
```

Disable automatic Voice Mode startup at daemon launch:

```bash
skydyve voice configure --no-auto-start --persist
```

Listen for the next voice utterance:

```bash
skydyve voice listen
```

Start Voice Mode with a wake word and auto-dispatch:

```bash
skydyve voice start --wake-word skydyve --auto-dispatch
```

Resolve a transcript, speak a reply, and execute a tool:

```bash
skydyve voice resolve --transcript "check skydyve status" --intent "verify daemon" --reply "Skydyve is online and ready." --speak --tool status --execute
```

Send a live dictation utterance:

```bash
skydyve voice dictate "open disk usage analyzer"
```

Speak text aloud and wait for playback to finish:

```bash
skydyve voice speak "Disk usage analyzer is ready in the background." --wait
```

Stop active speech playback immediately (barge-in):

```bash
skydyve voice stop-speaking
```

Wait for an incoming voice utterance:

```bash
skydyve voice wait --timeout 30
```

Fetch recorded audio metadata/payload by utterance ID:

```bash
skydyve voice get-audio --id v-12345678
```

Send a text voice command:

```bash
skydyve voice command "what did you do"
```

Stop Voice Mode:

```bash
skydyve voice stop
```

### Top-Right HUD State & Controls (`org.skydyve.Overlay` via Daemon)

Inspect current HUD state:

```bash
skydyve hud state
```

Mute via HUD control:

```bash
skydyve hud mute
```

Unmute via HUD control:

```bash
skydyve hud unmute
```

Trigger push-to-talk via HUD control:

```bash
skydyve hud push-to-talk
```

Replay the startup visual greeting in the HUD:

```bash
skydyve hud replay-greeting
```

Dismiss the HUD greeting:

```bash
skydyve hud dismiss-greeting
```

### Interact Using `e*` (AT-SPI2), `o*` (Internal OCR) Refs, or Coordinates

Click a semantic UI ref:

```bash
skydyve click e3
```

Click explicit screen coordinates:

```bash
skydyve click --x 960 --y 540
```

Fill an input ref sequentially with readback verification:

```bash
skydyve fill e4 "hello world"
```

Paste text using clipboard-preserving paste:

```bash
skydyve type "text" --paste
```

Press a key combination:

```bash
skydyve press "Control+s"
```

### True Focus-Free Background Input (`window-input`)

> Routes through AT-SPI2 → per-tab CDP → `XSendEvent` using window-relative coordinates by default.

Send a window-relative background click:

```bash
skydyve window-input click --window w2 --x 40 --y 80
```

Fill a selector inside a bound background window:

```bash
skydyve window-input fill --window w2 --selector "#search" --text "skydyve"
```

Send a key combo directly to a bound background window:

```bash
skydyve window-input press --window w2 --combo "Control+s"
```

Click a selector and forbid any foreground or idle-resume fallback:

```bash
skydyve window-input click --window w2 --selector "#go" --require-background
```

Opt into idle-resume (wait for 10s of user idle; abort if the user returns):

```bash
skydyve window-input click --window w2 --x 40 --y 80 --resume-when-idle
```

### Per-Agent/Session/Run Isolation & Post-Task Refocus

Query target memory scoped to a specific agent, session, and run:

```bash
skydyve --agent codex --session s1 --run r1 memory target
```

Set the origin window to return to after task completion:

```bash
skydyve memory set-origin w1
```

Complete the task and refocus the origin window once the user is idle:

```bash
skydyve memory complete-task --resume-when-idle
```

### Event-Driven Wait, Clipboard, Handoff, and Batched Steps

Wait for a specific context event after a cursor:

```bash
skydyve wait-for --since 42 --event browser.dialog --timeout 15
```

Wait for text to appear on the bound target:

```bash
skydyve wait-for --text "Done" --timeout 15
```

Copy selection from the focused control via clipboard:

```bash
skydyve clipboard copy_focused
```

Notify the user for a human handoff and pause until resumed:

```bash
skydyve handoff "Please enter your sudo password, then click Continue."
```

Run a sequence of tool steps in one call:

```bash
skydyve run-steps '[{"tool":"click","args":{"ref":"e1"}},{"tool":"press","args":{"combo":"Return"}}]'
```

Every tool subcommand also accepts `--json '<object>'` and `--json-out`.

### Tool Reference

| Tool | Purpose |
| --- | --- |
| `status` | Session, `wm`/bridge, `target`, `context` health, `mcp`, `memory`, `browser`, `voice`, input backend, workspace, AT-SPI2, OCR |
| `context` | Live world model + event deltas (`since`), `include` sections, `maxEvents`, `window` filter |
| `system` | Read-only OS state: `processes`, `sessions`, `power`, `network`, `notifications`, `logs`, `mounts`, `all` (bounded, no shell) |
| `memory` | Per-agent/session/run memory (`summary`/`list`/`set_task`/`clear`), target binding (`target`/`set_target`/`clear_target`), contexts, origin/refocus (`set_origin`/`clear_origin`/`refocus`/`complete_task`) |
| `browser` | Background Chromium CDP: `status`/`start`/`navigate`/`snapshot`/`dom`/`ax`/`events`/`click`/`fill`/`press`/`scroll`/`text`/`eval`/`tabs`/`stop` |
| `voice` | Default-on model-powered/Live ACP voice input, streamed sentence TTS, follow-up window, barge-in, live dictation (`dictate`), talk-back (`speak`/`stop_speaking`), `wait`, `get_audio`, persistent mute/unmute, push-to-talk, telemetry, `calibrate`, `configure`, `resolve` |
| `windows` | List windows (`w1`, `w2`, ...) with stack/occlusion, bind `target`, or `focus`/`close`/`minimize`/`maximize` (focus gated) |
| `launch` | Launch an app `below` user windows by default, `hidden` (Xvfb) or `foreground` (explicit); auto-binds target; returns `placement` + `zOrder` |
| `actions` | List/invoke background-safe D-Bus `org.gtk.Actions` and `org.mpris.MediaPlayer2` controls |
| `select` | Select a list/tab/menu item via AT-SPI2 `Selection` (background-safe) |
| `set_value` | Set a slider/spinbutton value via AT-SPI2 `Value` (background-safe) |
| `workspace` | Manage isolated `Xvfb` (+ optional `openbox`) background desktop (`status`/`start`/`stop`) |
| `snapshot` | Compact semantic UI outline (`e*`) of the bound/explicit target; optional internal OCR for visible/workspace targets |
| `window_input` | Focus-free target-directed input (`click`/`fill`/`type`/`press`/`scroll`/`drag`/`hover`/`invoke`): AT-SPI2 → per-tab CDP → XSendEvent; window-relative coords by default; returns success contract or `needsForeground` with `capabilities` + `idleResume` |
| `click` | Act on an `e*` ref, internal OCR ref, or coordinates through the shared focus-free router; returns `needsForeground` when unsafe |
| `move` | Move pointer to `(x, y)`, ref, or relative `(dx, dy)` |
| `mouse_button` | Press (`down`) or release (`up`) a mouse button |
| `fill` | Fill an input ref via AT-SPI2 EditableText (readback verified) → CDP/XSendEvent → `needsForeground`; clipboard preserved |
| `type` | Type literal text (or clipboard-preserving paste) |
| `press` | Press a key or shortcut via focus-free router (CDP Input / XSendEvent) or `needsForeground` |
| `hover` | Move pointer to a coordinate-valid ref or `(x, y)`; bound targets try CDP/XSendEvent first, occluded targets return `needsForeground` |
| `drag` | Drag and drop between refs or coordinates; bound targets try CDP/XSendEvent first, occluded targets return `needsForeground` |
| `scroll` | AT-SPI2 `scroll_to` when `dx=dy=0`, else CDP/XSendEvent wheel scroll; returns `needsForeground` when unsafe |
| `wait_for` | Event-driven wait (`since`/`event`) and text/window/app/ref condition polling |
| `clipboard` | `get`, `set`, or `copy_focused` |
| `handoff` | Notify user (`Continue` button / `skydyve resume`) and wait |
| `run_steps` | Execute ordered `{tool, args}` steps sequentially, stopping on error or user yield |

### Lifecycle Commands

`skydyve install` · `skydyve uninstall` · `skydyve mcp-setup` · `skydyve pair` · `skydyve doctor` · `skydyve status` · `skydyve context` · `skydyve system` · `skydyve memory` · `skydyve browser` · `skydyve voice` · `skydyve serve` · `skydyve restart` · `skydyve stop` · `skydyve resume` · `skydyve mcp` · `skydyve tools` · `skydyve version`

## Uninstall

Interactive uninstall (prompts sci-fi TUI confirmation dialogue, defaults to No):

```bash
skydyve uninstall
```

Non-interactive uninstall (skip confirmation):

```bash
skydyve uninstall -y
```

Disables and removes the Skydyve Bridge/HUD GNOME extension and daemon login autostart, removes the B&W logo icons/desktop entry, removes Skydyve MCP entries, global `SKILL.md` files, `~/.local/bin/skydyve`, `~/.config/environment.d/90-skydyve-a11y.conf`, reverts `gsettings toolkit-accessibility` and `org.a11y.Status.IsEnabled`, stops the daemon, and deletes Skydyve config/data/runtime files (including `restore-token` and `daemon.log`).

## Troubleshooting

- **`needsRelogin` / `needsExtension` on GNOME Wayland:** Install with `skydyve install` (or `skydyve install --no-extension` to skip) and log out/in once so the Bridge extension loads. Until then native Wayland runs in degraded semantic mode while X11/XWayland stack control still works.
- **`needsTarget: true`:** Bind a candidate from `candidates` via `windows { action: "target", window: "wX" }`, `snapshot { window: "wX" }`, or `memory { action: "set_target", window: "wX" }`.
- **`gone: true`:** The bound window closed; bind a new target.
- **`needsForeground: true` / `refused: "zOrderPolicy=background"`:** The target is occluded/unfocused and no background-safe input path succeeded. Check `capabilities: {atspiActions, editableText, cdp, xsend}` and `idleResume`; use `actions`/`context`/`browser`, `handoff`, hidden workspace, or opt-in `resumeWhenIdle: true`. Native Wayland apps without AT-SPI actions/editable text or CDP cannot receive focus-free input; normal Chrome without remote debugging cannot be attached via CDP.
- **`yieldedToUser: true`:** The user is active (or returned during an idle-resume wait); wait or switch to background-safe tools.
- **Idle-resume:** `resumeWhenIdle: true` waits for 10s of user idle (`resumeForegroundIdleMs`, `resumeForegroundMaxWaitMs`), then resumes foreground input; aborts with `yieldedToUser: true` if the user returns.
- **Post-task refocus:** `memory refocus` / `complete-task` only focuses the origin window with explicit `raise: true` or `resumeWhenIdle: true`; otherwise it returns `needsForeground` with guidance.

## Running Tests

```bash
python3 -m unittest discover -s tests -v
```

## Open Source & Contributing

Skydyve is free and open-source under the [MIT License](LICENSE) (`Copyright (c) 2026 maziofweb3 (MO3 Labs)`).

- Read [CONTRIBUTING.md](CONTRIBUTING.md) for core principles, local dev setup, module map, and PR workflow.
- Follow the [Code of Conduct](CODE_OF_CONDUCT.md) when participating.
- Report bugs or propose features using the [issue templates](.github/ISSUE_TEMPLATE/) and [pull request template](.github/PULL_REQUEST_TEMPLATE.md).

High-impact areas looking for contributors right now:

- **Window-manager providers & HUDs** for KDE Plasma, Sway, Hyprland, and XFCE
- **App-specific background adapters** for Electron, GTK4/libadwaita, Qt6, and Wayland apps
- **Additional local STT/TTS engines & multilingual wake-word profiles**
- **Linux packaging** (AUR, `.deb`, Fedora COPR, Nix) and distro QA/docs
