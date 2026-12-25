# SkyLin

**SkyLin** (pronounced _skyline_) is a lightweight Linux desktop automation CLI, background daemon, and MCP server that lets AI agents **see, understand, and navigate** a real Linux/Ubuntu desktop on **Wayland** and **X11** — with zero external pip dependencies.

## Install

Run the one-line installer. It checks the target machine and installs **only missing** prerequisites (`git`, `python3`, desktop packages, and optional OCR), installs `~/.local/bin/skylin`, adds global `SKILL.md` files, configures detected MCP agents, enables silent session accessibility, and pairs the Wayland portal once:

```bash
# Interactive install (humans — prompts via /dev/tty even when piped)
curl -fsSL https://raw.githubusercontent.com/MO3-Labs/skylin/main/install.sh | bash

# Non-interactive / agent-friendly install
curl -fsSL https://raw.githubusercontent.com/MO3-Labs/skylin/main/install.sh | bash -s -- -y
```

### Installer Flags

| Flag                   | Description                                                                                                            |
| ---------------------- | ---------------------------------------------------------------------------------------------------------------------- |
| `-y`, `--yes`          | Skip confirmation prompts (agent-friendly).                                                                            |
| `--non-interactive`    | Never prompt for `sudo` password (uses `sudo -n`) or GUI pairing; fails fast with manual commands if `sudo` is needed. |
| `--no-deps`            | Check dependencies only; do not invoke the system package manager.                                                     |
| `--no-ocr-deps`        | Skip auto-installing optional `tesseract-ocr` / `tesseract`.                                                           |
| `--no-a11y`            | Skip session-wide accessibility setup (`gsettings`, `environment.d`, D-Bus).                                           |
| `--no-pair`            | Skip interactive Wayland portal pairing during install (run `skylin pair` later).                                      |
| `--no-skills`          | Skip installing global `SKILL.md` files.                                                                               |
| `--no-modify-path`     | Do not append `~/.local/bin` to shell profiles (`~/.bashrc`, `~/.zshrc`, `~/.profile`).                                |
| `-a`, `--agent <name>` | Configure only the named agent(s) (repeatable: `gemini`, `claude`, `cursor`, `opencode`, `codex`).                     |
| `--dir <path>`         | Custom checkout directory for remote installs (default: `${XDG_DATA_HOME:-~/.local/share}/skylin/app`).                |
| `--repo <url>`         | Custom git repository URL for remote installs.                                                                         |
| `--ref <branch\|tag>`  | Git branch or tag to install (default: `main`).                                                                        |

> When `git` is missing and cannot be bootstrapped, `install.sh` falls back to downloading the archive tarball via `curl` + `tar`.

## How It Works (4-Tier Progressive Fallback)

SkyLin always starts with the lightest, highest-signal layer and falls back only when needed:

0. **Silent Upfront Accessibility (Tier 0):**
   - Sets `org.a11y.Status.IsEnabled = true` via D-Bus on `install` and daemon startup — **never toggles `ScreenReaderEnabled` or launches an audio screen reader**.
   - Enables `gsettings org.gnome.desktop.interface toolkit-accessibility true` and writes `~/.config/environment.d/90-skylin-a11y.conf` (`QT_ACCESSIBILITY=1`, `ACCESSIBILITY_ENABLED=1`, `GTK_MODULES=gail:atk-bridge`), applying them live via `systemctl --user set-environment` and `dbus-update-activation-environment` so apps launched normally from the Dock or launcher expose full trees.
   - `skylin launch` injects those env vars immediately and auto-appends `--force-renderer-accessibility` for Chromium/Electron apps (Chrome, Chromium, Brave, Edge, Vivaldi, VS Code, Cursor, Discord, Slack, Spotify, Obsidian, etc.).
   - For already-running Chromium/Electron windows with shallow trees, `snapshot` performs a live AT-SPI2 wake-up probe (`get_attributes()` + `get_relation_set()`).
1. **AT-SPI2 Semantic Tree (`e1`, `e2` refs):**
   - Compact, password-redacted outlines of windows, roles, names, states, and interactive controls with `--interactive`, `--find`, `--context`, `--within`, `--diff`, and `--delta`.
2. **Local OCR (`o1`, `o2` refs via optional `tesseract-ocr`):**
   - Triggers automatically (`--ocr auto`) when AT-SPI2 returns fewer than 3 interactive controls, turning visible text in games, remote viewers, or custom GPU UIs into clickable screen-coordinate refs.
3. **Screenshots with Coordinate Grid (`screenshot`):**
   - On-demand visual capture with `--grid` (labeled rulers in original screen coordinates), `--labels` (ref bounding-box badges), and `screenshot-diff` for visual verification.
4. **Clipboard & `/proc/<pid>` Introspection:**
   - `clipboard copy_focused` reads text from apps with poor text-buffer exposure; `windows` includes `/proc/<pid>` `exe` and `cmdline` metadata even when a window's UI tree is empty.

## User Input Priority & Safety

Your input and output always come first:

- **Automatic yielding:** SkyLin checks hardware idle time via `org.gnome.Mutter.IdleMonitor` (or `xprintidle` on X11) before any pointer, keyboard, focus, or clipboard-write action. If you are actively interacting (default idle `< 2000ms`), SkyLin waits briefly (`3s`) and returns `{"ok": false, "yieldedToUser": true, "userIdleMs": ...}` instead of fighting your cursor or keyboard.
- **Explicit override only:** Pass `--force` (CLI) or `force: true` (MCP) only when you explicitly permit interrupting active input.
- **Non-invasive defaults:** Read-only calls (`status`, `windows list`, `snapshot`, `screenshot`) and direct AT-SPI2 widget actions (`Action.do_action`, `EditableText`) never block or grab your mouse.
- **Clipboard preservation:** Paste-based `fill` / `type` saves and restores your previous clipboard contents automatically.
- **Human handoffs:** `handoff` sends a desktop notification with a **Continue** button (or resume via `skylin resume`) for `sudo` passwords, 2FA, passkeys, payments, or visual challenges.

## Wayland vs X11

- **Wayland (Ubuntu GNOME default):** Uses a single combined `org.freedesktop.portal.RemoteDesktop` v2 + `org.freedesktop.portal.ScreenCast` v5 session with `persist_mode = 2` and a rotating single-use `restore-token` (`0600`). One approval grants real mouse/keyboard input and zero-popup, damage-driven PipeWire screenshots — no `sudo`, no `/dev/uinput`, and no GNOME Shell extensions.
  - Because native Wayland windows often report `(0, 0)` frame origins, ref clicks always prefer AT-SPI2 actions first and reject window-relative child coordinates for raw pointer clicks.
- **X11 fallback:** Automatically switches to `xdotool`, `wmctrl`, `xclip`, and `import` (or `gnome-screenshot`) with zero portal prompts.

## MCP & Global Skills (MCP First, CLI Fallback)

`skylin install` configures **both** so agents work out of the box:

1. **MCP server (preferred):** Registers `skylin mcp` (local stdio JSON-RPC 2.0, talking to the daemon over `$XDG_RUNTIME_DIR/skylin/skylin.sock`) in detected configs:
   - Gemini / Antigravity (`~/.gemini/settings.json`)
   - Claude Code (`~/.claude.json`)
   - Cursor (`~/.cursor/mcp.json`)
   - OpenCode (`~/.config/opencode/opencode.json`)
   - Codex (`~/.codex/config.toml`)

   MCP gives agents typed tool schemas, native PNG image blocks from `screenshot`, and the `skill://skylin/SKILL.md` resource.

2. **Global skill files (CLI fallback & skill discovery):** Installs [SKILL.md](SKILL.md) to `~/.agents/skills/skylin/SKILL.md` and every detected agent's global skills directory (`~/.gemini/skills/`, `~/.claude/skills/`, `~/.codex/skills/`, `~/.cursor/skills/`, `~/.config/opencode/skills/`).

Manual MCP entry:

```json
{
  "mcpServers": {
    "skylin": {
      "command": "/home/YOUR_USER/.local/bin/skylin",
      "args": ["mcp"]
    }
  }
}
```

## CLI Usage

```bash
# Inspect state, windows, and semantic UI tree
skylin status
skylin doctor
skylin windows
skylin snapshot
skylin snapshot --window w2 --interactive --find "Save"
skylin snapshot --window w2 --diff
skylin snapshot --ocr always

# Interact using e* (AT-SPI2) or o* (OCR) refs, or explicit coordinates
skylin click e3
skylin click --x 960 --y 540
skylin fill e4 "hello world"
skylin type "text" --paste
skylin press "Control+s"
skylin launch code

# Visual inspection and diffs
skylin screenshot --grid --output /tmp/screen.png
skylin screenshot --labels --output /tmp/labeled.png
skylin screenshot-diff /tmp/screen.png

# Wait, clipboard, handoff, and batched steps
skylin wait-for --text "Done" --timeout 15
skylin clipboard copy_focused
skylin handoff "Please enter your sudo password, then click Continue."
skylin run-steps '[{"tool":"click","args":{"ref":"e1"}},{"tool":"press","args":{"combo":"Return"}}]'
```

Every tool subcommand also accepts `--json '<object>'` and `--json-out`.

### Tool Reference

| Tool              | Purpose                                                                                          |
| ----------------- | ------------------------------------------------------------------------------------------------ |
| `status`          | Session type, daemon, AT-SPI2, D-Bus status, OCR, user idle, portal pairing, active window       |
| `windows`         | List windows (`w1`, `w2`, ...) with `/proc/<pid>` info, or `focus`/`close`/`minimize`/`maximize` |
| `launch`          | Launch `.desktop` app, command, file, or URL with accessibility flags enabled                    |
| `snapshot`        | Compact semantic UI outline (`e*`) with auto Chromium wake-up and auto/forced OCR (`o*`)         |
| `click`           | Click `e*` ref (AT-SPI2 → pointer → focus+Enter), `o*` OCR ref, or `(x, y)`                      |
| `fill`            | Fill an input ref (`EditableText` → focus + `Ctrl+A` + type or clipboard-safe paste)             |
| `type`            | Type literal text (or paste with previous clipboard preserved)                                   |
| `press`           | Press a key or shortcut (`Return`, `Escape`, `Control+S`, `Alt+Tab`, `Super`)                    |
| `hover`           | Move pointer to a coordinate-valid ref or `(x, y)`                                               |
| `drag`            | Drag and drop between refs or coordinates                                                        |
| `scroll`          | Scroll horizontally/vertically at optional ref or `(x, y)`                                       |
| `screenshot`      | Capture PNG with optional `--region`, `--max-width`, `--grid`, `--labels`                        |
| `screenshot_diff` | Compare fresh capture against a baseline PNG                                                     |
| `wait_for`        | Stateless polling for `text`, `textGone`, `window`, `app`, or `ref`                              |
| `clipboard`       | `get`, `set`, or `copy_focused` (`Ctrl+C` + read)                                                |
| `handoff`         | Notify user (`Continue` button / `skylin resume`) and wait                                       |
| `run_steps`       | Execute ordered `{tool, args}` steps sequentially, stopping on error or user yield               |

### Lifecycle Commands

`skylin install` · `skylin pair` · `skylin doctor` · `skylin status` · `skylin serve` · `skylin restart` · `skylin stop` · `skylin resume` · `skylin mcp` · `skylin tools` · `skylin uninstall` · `skylin version`

## Configuration & Dependencies

Settings live in `~/.config/skylin/settings.json` (defaults applied automatically):

```json
{
  "autoEnableA11y": true,
  "defaultOcrMode": "auto",
  "snapshotDepth": 10,
  "snapshotMaxItems": 100,
  "ocrMinConfidence": 45,
  "userPriority": true,
  "userIdleThresholdMs": 2000,
  "yieldWaitSeconds": 3.0
}
```

Set `SKYLIN_BACKEND=wayland` or `SKYLIN_BACKEND=x11` to override session auto-detection.

Supported package managers for automatic missing-dependency installation: `apt-get` (Ubuntu/Debian), `dnf` (Fedora/RHEL), and `pacman` (Arch). If every required (and optional OCR) package is already present, the package manager is not invoked. Check status anytime with `skylin doctor`.

## Uninstall

```bash
skylin uninstall
```

Removes SkyLin MCP entries, global `SKILL.md` files, `~/.local/bin/skylin`, `~/.config/environment.d/90-skylin-a11y.conf`, reverts `gsettings toolkit-accessibility` and `org.a11y.Status.IsEnabled`, stops the daemon, and deletes SkyLin config/data/runtime files (including `restore-token`).

## Running Tests

```bash
python3 -m unittest discover -s tests -v
```
