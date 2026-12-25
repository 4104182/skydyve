# Skydyve

**Skydyve** is a lightweight Linux desktop automation CLI, background daemon, and MCP server that lets AI agents **see, understand, and navigate** a real Linux/Ubuntu desktop on **Wayland** and **X11** — with zero external pip dependencies.

## Install

Run the one-line installer. It checks the target machine and installs **only missing** prerequisites (`git`, `python3`, desktop packages, and optional OCR), installs `~/.local/bin/skydyve`, adds global `SKILL.md` files, configures detected MCP agents, enables silent session accessibility, and pairs the Wayland portal once:

```bash
# Interactive install (humans — prompts via /dev/tty even when piped)
curl -fsSL https://raw.githubusercontent.com/MO3-Labs/skydyve/main/install.sh | bash

# Non-interactive / agent-friendly install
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
| `--no-a11y`            | Skip session-wide accessibility setup (`gsettings`, `environment.d`, D-Bus).                                           |
| `--no-pair`            | Skip interactive Wayland portal pairing during install (run `skydyve pair` later).                                      |
| `--no-skills`          | Skip installing global `SKILL.md` files.                                                                               |
| `--no-uinput`          | Skip installing `/etc/udev/rules.d/80-skydyve-uinput.rules` (`TAG+="uaccess"`).                                         |
| `--no-modify-path`     | Do not append `~/.local/bin` to shell profiles (`~/.bashrc`, `~/.zshrc`, `~/.profile`).                                |
| `-a`, `--agent <name>` | Configure only the named agent(s) (repeatable: `gemini`, `claude`, `cursor`, `opencode`, `codex`).                     |
| `--dir <path>`         | Custom checkout directory for remote installs (default: `${XDG_DATA_HOME:-~/.local/share}/skydyve/app`).                |
| `--repo <url>`         | Custom git repository URL for remote installs.                                                                         |
| `--ref <branch\|tag>`  | Git branch or tag to install (default: `main`).                                                                        |

> When `git` is missing and cannot be bootstrapped, `install.sh` falls back to downloading the archive tarball via `curl` + `tar`.

## Universal 3-Pillar OS Architecture

Skydyve works across Linux distributions and desktop managers (GNOME, KDE Plasma, Sway, Hyprland, XFCE, X11, Wayland, headless) with **zero GNOME Shell extensions** and **zero external pip dependencies**:

1. **Zero-Cursor OS IPC (Background-Safe on Any DE):**
   - Fast lazy **AT-SPI2** semantic tree (`e1`, `e2` refs): checks `showing` first (skipping hidden/collapsed subtrees and skipping redundant D-Bus calls on layout containers), tracks semantic depth so GTK4/libadwaita & Electron trees stay intact, and exposes background `Action`, `EditableText`, `Selection`, `Value`, and `scroll_to`.
   - Universal **D-Bus** control (`actions` tool): `org.gtk.Actions` (app & window actions), `org.mpris.MediaPlayer2` media control, and `org.freedesktop.Application.Activate` window focus.
   - Silent upfront accessibility: sets `org.a11y.Status.IsEnabled = true`, `gsettings toolkit-accessibility true`, and `~/.config/environment.d/90-skydyve-a11y.conf` — **never toggles `ScreenReaderEnabled` or launches an audio screen reader**.
2. **Isolated Background Workspace (`Xvfb` + optional `openbox`):**
   - `skydyve launch --background <app>` (or `workspace` tool) runs interactive GUI apps inside a private virtual X11 display with its own independent pointer, keyboard, clipboard, and EWMH window focus — your real mouse, keyboard, and visible desktop stay 100% untouched.
3. **Kernel `/dev/uinput` Virtual HID + Hardened Portal / X11 Fallback:**
   - Pure-stdlib Linux kernel `/dev/uinput` virtual keyboard & pointer (`<0.5 ms` latency, zero portal session drops, works across Wayland & X11). `skydyve install` sets up a 1-line `TAG+="uaccess"` udev rule (`/etc/udev/rules.d/80-skydyve-uinput.rules`, no root daemon, no re-login).
   - When `/dev/uinput` is unavailable or for Wayland screenshots, falls back to a hardened `RemoteDesktop` v2 + `ScreenCast` v5 portal (with `Session.Closed` handling, PipeWire EOS detection, and silent `restore-token` auto-reconnect), `grim` on wlroots, or `X11Backend` (`xdotool`/`wmctrl`/`xclip`/`import`).
   - Local OCR (`o1`, `o2` refs via optional `tesseract-ocr`) and `screenshot` (`--grid` / `--labels`) remain available strictly as last-resort fallbacks for custom canvases.

## User Input Priority & Safety

Your input and output always come first:

- **Automatic yielding:** Skydyve checks hardware idle time via `org.gnome.Mutter.IdleMonitor` (or `xprintidle` on X11) before any pointer, keyboard, focus, or clipboard-write action. If you are actively interacting (default idle `< 2000ms`), Skydyve waits briefly (`3s`) and returns `{"ok": false, "yieldedToUser": true, "userIdleMs": ...}` instead of fighting your cursor or keyboard.
- **Explicit override only:** Pass `--force` (CLI) or `force: true` (MCP) only when you explicitly permit interrupting active input.
- **Non-invasive defaults:** Read-only calls (`status`, `windows list`, `snapshot`, `screenshot`) and direct AT-SPI2 widget actions (`Action.do_action`, `EditableText`) never block or grab your mouse.
- **Clipboard preservation:** Paste-based `fill` / `type` saves and restores your previous clipboard contents automatically.
- **Human handoffs:** `handoff` sends a desktop notification with a **Continue** button (or resume via `skydyve resume`) for `sudo` passwords, 2FA, passkeys, payments, or visual challenges.

## Wayland vs X11

- **Wayland (Ubuntu GNOME / KDE / Sway / Hyprland):** Uses Linux kernel `/dev/uinput` for fast foreground input when accessible (no portal session drops), with automatic fallback to a hardened `org.freedesktop.portal.RemoteDesktop` v2 + `org.freedesktop.portal.ScreenCast` v5 session (`persist_mode = 2`, rotating `restore-token`, `Session.Closed` handling, PipeWire EOS guard, and silent auto-reconnect). On wlroots compositors, `grim` is also supported for zero-popup capture.
  - Because native Wayland windows often report `(0, 0)` frame origins, ref clicks always prefer AT-SPI2 actions first and guard against clicking occluded windows via raw coordinates.
- **X11 fallback:** Automatically switches to `xdotool`, `wmctrl`, `xclip`, and `import` (or `gnome-screenshot`) with zero portal prompts.

## MCP & Global Skills (MCP First, CLI Fallback)

`skydyve install` configures **both** so agents work out of the box:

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

   MCP gives agents typed tool schemas, persistent low-latency IPC, native PNG image blocks from `screenshot` and `browser screenshot`, and the `skill://skydyve/SKILL.md` resource.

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

## Session Memory, Background Browser & Voice Mode

### Persistent Session Memory (`memory` / `history`)
Skydyve automatically records a rolling 500-event redacted journal (`~/.local/share/skydyve/history.jsonl`) and active working state (`~/.local/share/skydyve/session.json`, `0600` permissions) shared across MCP, CLI, and daemon restarts. Sensitive keys (`password`, `secret`, `token`, `cookie`) and long payloads (`>120` chars) are redacted automatically.

### Uninterrupted Background Browser (`browser` via CDP)
Control Chromium-based browsers (Chrome, Brave, Chromium) directly over Chrome DevTools Protocol using a pure-stdlib RFC 6455 WebSocket client with pooled tab connections. Defaults to `--headless=new` on port `9225` with a persistent profile (`~/.local/share/skydyve/browser-profile`). Always `backgroundSafe: true` — never moves your mouse, steals focus, or yields when you use the machine.

### Simultaneous Voice Input & Control (`voice`)
Speak instructions hands-free while keeping your hands on the mouse and keyboard. Skydyve captures 16 kHz mono audio via native PipeWire (`pw-record`), ALSA (`arecord`), or `ffmpeg` with pure-stdlib RMS Voice Activity Detection and live acoustic telemetry — and **the AI agent using Skydyve powers and optimizes Voice Mode** (default `mode: "agent"`).

- **Agent-powered by default:** Zero mandatory local STT downloads. On MCP `2025-03-26+`, Skydyve attaches inline `audio/wav` content blocks directly to `voice` tool responses (or returns the `0600` `audioPath` alongside `acoustic` telemetry and `agentHandoff` hints). The agent transcribes/understands speech with full `memory` and desktop/browser context, logs it with `voice resolve`, and tunes VAD thresholds dynamically via `voice calibrate` / `voice configure`. Optional local or HTTP STT (`SKYDYVE_STT_CMD`, `whisper-cli`/`whisper-cpp`/`whisper`, Python `faster_whisper`/`vosk`, `pocketsphinx`, `SKYDYVE_STT_URL`) works seamlessly in `hybrid` or `local` modes.
- **Privacy first (opt-in only):** Skydyve never opens your microphone automatically and never launches an audio screen reader (`ScreenReaderEnabled` is never toggled). Use push-to-talk (`skydyve voice listen`) or explicitly start continuous listening (`skydyve voice start --wake-word skydyve`).
- **Agents always remind you:** `SKILL.md` and MCP `SERVER_INSTRUCTIONS` direct agents to remind you that Voice Mode is available for simultaneous hands-free operation.

## Performance Highlights

- **`Atspi.Cache.ALL` batching + lazy `extents`:** Cuts large GTK4 window snapshots (e.g. `Resources`, 663 nodes) from ~709 ms down to ~5–15 ms.
- **Occluded auto-OCR skip + in-memory grayscale BMP `stdin`:** Avoids 3.5–4.2 s stalls on occluded windows and cuts active OCR overhead.
- **Fast CLI startup & keep-alive IPC:** Skips `gi`/`GLib` import in short CLI commands, pre-compiles `.pyc` bytecode during install, caches D-Bus PID service names for 5 s, pools CDP WebSockets, and uses a persistent keep-alive socket in `skydyve mcp`.
- **Fast lossless PNGs:** Uses `compress_level=1` for screenshots.

## CLI Usage

```bash
# Check / configure MCP registration
skydyve mcp-setup --check
skydyve mcp-setup

# Inspect state, memory, windows, and semantic UI tree
skydyve status
skydyve memory
skydyve memory set-task --task "Organize project files" --note "Started scan"
skydyve doctor
skydyve windows
skydyve snapshot
skydyve snapshot --window w2 --interactive --find "Save"
skydyve snapshot --window w2 --diff
skydyve snapshot --ocr always

# Background browser control (CDP, never interrupts your mouse/focus)
skydyve browser start
skydyve browser navigate https://example.com
skydyve browser snapshot
skydyve browser click b1
skydyve browser text
skydyve browser stop

# Opt-in agent-powered hands-free voice mode (simultaneous operation)
skydyve voice status
skydyve voice calibrate --duration 2.0 --persist
skydyve voice configure --mode agent --include-audio auto --persist
skydyve voice listen
skydyve voice start --wake-word skydyve --auto-dispatch
skydyve voice resolve --transcript "check skydyve status" --intent "verify daemon" --tool status --execute
skydyve voice command "what did you do"
skydyve voice stop

# Interact using e* (AT-SPI2) or o* (OCR) refs, or explicit coordinates
skydyve click e3
skydyve click --x 960 --y 540
skydyve fill e4 "hello world"
skydyve type "text" --paste
skydyve press "Control+s"
skydyve launch code

# Visual inspection and diffs
skydyve screenshot --grid --output /tmp/screen.png
skydyve screenshot --labels --output /tmp/labeled.png
skydyve screenshot-diff /tmp/screen.png

# Wait, clipboard, handoff, and batched steps
skydyve wait-for --text "Done" --timeout 15
skydyve clipboard copy_focused
skydyve handoff "Please enter your sudo password, then click Continue."
skydyve run-steps '[{"tool":"click","args":{"ref":"e1"}},{"tool":"press","args":{"combo":"Return"}}]'
```

Every tool subcommand also accepts `--json '<object>'` and `--json-out`.

### Tool Reference

| Tool              | Purpose                                                                                                     |
| ----------------- | ----------------------------------------------------------------------------------------------------------- |
| `status`          | Session, `mcp` setup, `memory`, `browser`, `voice`, `inputBackend`, workspace, AT-SPI2, OCR, user idle      |
| `memory`          | Persistent session memory & redacted 500-event action journal (`summary`/`list`/`set_task`/`clear`)         |
| `browser`         | Background Chromium CDP control (tabs, navigate, snapshot, click, fill, press, scroll, text, eval, PNG)     |
| `voice`           | Agent-powered opt-in voice input, acoustic telemetry, `calibrate`, `configure`, `resolve` & safe routing  |
| `windows`         | List windows (`w1`, `w2`, ...) with `/proc/<pid>` & `inWorkspace`, or `focus`/`close`/`minimize`/`maximize` |
| `launch`          | Launch `.desktop` app, command, file, or URL (supports `--background` isolated workspace)                   |
| `actions`         | List/invoke background-safe D-Bus `org.gtk.Actions` and `org.mpris.MediaPlayer2` controls                   |
| `select`          | Select a list/tab/menu item via AT-SPI2 `Selection` (background-safe)                                       |
| `set_value`       | Set a slider/spinbutton value via AT-SPI2 `Value` (background-safe)                                         |
| `workspace`       | Manage isolated `Xvfb` (+ optional `openbox`) background desktop (`status`/`start`/`stop`)                  |
| `snapshot`        | Compact semantic UI outline (`e*`) with auto Chromium wake-up and auto/forced OCR (`o*`)                    |
| `click`           | Click `e*` ref (AT-SPI2 → occluded guard → pointer → focus+Enter), `o*` OCR ref, or `(x, y)`                |
| `move`            | Move pointer to `(x, y)`, ref, or relative `(dx, dy)` with optional smooth glide                            |
| `mouse_button`    | Press (`down`) or release (`up`) a mouse button                                                             |
| `fill`            | Fill an input ref (`EditableText` → focus + `Ctrl+A` + type or clipboard-safe paste)                        |
| `type`            | Type literal text (or paste with previous clipboard preserved)                                              |
| `press`           | Press a key or shortcut (`Return`, `Escape`, `Control+S`, `Alt+Tab`, `Super`)                               |
| `hover`           | Move pointer to a coordinate-valid ref or `(x, y)`                                                          |
| `drag`            | Drag and drop between refs or coordinates                                                                   |
| `scroll`          | Scroll horizontally/vertically at optional ref or `(x, y)`                                                  |
| `screenshot`      | Capture PNG with optional `--region`, `--max-width`, `--grid`, `--labels`                                   |
| `screenshot_diff` | Compare fresh capture against a baseline PNG                                                                |
| `wait_for`        | Stateless polling for `text`, `textGone`, `window`, `app`, or `ref`                                         |
| `clipboard`       | `get`, `set`, or `copy_focused` (`Ctrl+C` + read)                                                           |
| `handoff`         | Notify user (`Continue` button / `skydyve resume`) and wait                                                  |
| `run_steps`       | Execute ordered `{tool, args}` steps sequentially, stopping on error or user yield                          |

### Lifecycle Commands

`skydyve install` · `skydyve mcp-setup` · `skydyve pair` · `skydyve doctor` · `skydyve status` · `skydyve memory` · `skydyve browser` · `skydyve voice` · `skydyve serve` · `skydyve restart` · `skydyve stop` · `skydyve resume` · `skydyve mcp` · `skydyve tools` · `skydyve uninstall` · `skydyve version`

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
  "voiceReminderEnabled": true,
  "voiceMode": "agent",
  "voiceIncludeAudio": "auto",
  "voiceWakeWord": null,
  "voiceEnergyThreshold": 450,
  "voiceSilenceSeconds": 1.2,
  "voiceMaxDurationSeconds": 15.0,
  "voiceAutoDispatch": false,
  "voiceSttCommand": null
}
```

Set `SKYDYVE_BACKEND=wayland` or `SKYDYVE_BACKEND=x11` to override session auto-detection.

Supported package managers for automatic missing-dependency installation: `apt-get` (Ubuntu/Debian), `dnf` (Fedora/RHEL), and `pacman` (Arch). If every required (and optional OCR) package is already present, the package manager is not invoked. Check status anytime with `skydyve doctor`.

## Uninstall

```bash
skydyve uninstall
```

Removes Skydyve MCP entries, global `SKILL.md` files, `~/.local/bin/skydyve`, `~/.config/environment.d/90-skydyve-a11y.conf`, reverts `gsettings toolkit-accessibility` and `org.a11y.Status.IsEnabled`, stops the daemon, and deletes Skydyve config/data/runtime files (including `restore-token`).

## Running Tests

```bash
python3 -m unittest discover -s tests -v
```
