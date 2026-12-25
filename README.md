# SkyLin

**SkyLin** (pronounced *skyline*) is a lightweight Linux desktop automation CLI, background daemon, and MCP server that lets AI agents **see, understand, and navigate** a real Ubuntu/Linux desktop on **Wayland** and **X11** — with zero external pip dependencies.

## Features

- **Upfront Accessibility Enforcement:**
  - Enables `org.a11y.Status.IsEnabled` via D-Bus (never toggles `ScreenReaderEnabled` or launches a screen reader).
  - Configures `gsettings org.gnome.desktop.interface toolkit-accessibility true` and `~/.config/environment.d/90-skylin-a11y.conf` (plus live `systemctl --user` / D-Bus activation env) so apps launched normally from the Dock or launcher expose full trees.
  - Automatically injects `QT_ACCESSIBILITY=1`, `ACCESSIBILITY_ENABLED=1`, `GTK_MODULES=gail:atk-bridge`, and `--force-renderer-accessibility` for Chromium/Electron apps in `skylin launch`.
  - Runs a live AT-SPI2 wake-up probe for already-running Chromium/Electron windows that appear shallow.
- **4-Tier Progressive Fallback Chain:**
  1. **AT-SPI2 semantic tree** (`e1`, `e2` refs) — fast, compact, password-redacted UI outlines with `--find`, `--interactive`, `--within`, `--diff`, and `--delta`.
  2. **Optional local OCR fallback** (`o1`, `o2` refs via `tesseract --tsv`) — activates automatically when AT-SPI2 is sparse so games, remote viewers, and custom GPU apps still get clickable text refs.
  3. **Screenshots with coordinate grid** (`--grid`, `--labels`, `screenshot-diff`) — instant PipeWire capture on Wayland or `import` on X11, with labeled original-coordinate rulers for vision models.
  4. **Clipboard & `/proc` introspection** (`clipboard copy_focused`, `/proc/<pid>` metadata on every window).
- **Zero-Root Wayland Support:** Combines `org.freedesktop.portal.RemoteDesktop` v2 and `org.freedesktop.portal.ScreenCast` v5 with `persist_mode = 2` and rotating `restore_token` (`0600`). One approval grants real mouse/keyboard input and zero-popup PipeWire screenshots.
- **User-Priority Input Guard:** Monitors seat idle time (`org.gnome.Mutter.IdleMonitor` / `xprintidle`) and automatically yields pointer, keyboard, focus, and clipboard-write calls whenever the user is actively interacting (`yieldedToUser: true`), never overriding user input without explicit `force: true`. Paste operations also save and restore the user's previous clipboard text.
- **X11 Fallback:** Automatic fallback using `xdotool`, `wmctrl`, `xclip`, and `import`.
- **MCP Server:** Zero-dependency stdio JSON-RPC 2.0 server (`skylin mcp`) serving image blocks for screenshots and `skill://skylin/SKILL.md`.

## Requirements (Linux)

`python3 -m skylin install` **automatically detects what this machine lacks** and installs only the missing packages via `apt-get`, `dnf`, or `pacman` (skip with `--no-deps`, or skip optional `tesseract-ocr` with `--no-ocr-deps`).

If everything is already installed, no package manager command is run.

Check your machine anytime with:

```bash
python3 -m skylin doctor
```

## Quickstart

One-line remote install (checks and installs missing prerequisites and OS packages automatically, installs `~/.local/bin/skylin`, adds global `SKILL.md` files, configures detected MCP agents, enables silent session accessibility, and pairs the Wayland portal once):

```bash
# Interactive install (humans)
curl -fsSL https://raw.githubusercontent.com/MO3-Labs/skylin/main/install.sh | bash

# Non-interactive / agent-friendly install
curl -fsSL https://raw.githubusercontent.com/MO3-Labs/skylin/main/install.sh | bash -s -- -y
```

While the repository is private, run via GitHub CLI or clone first:

```bash
gh api repos/MO3-Labs/skylin/contents/install.sh -H "Accept: application/vnd.github.raw" | bash -s -- -y
# or:
git clone https://github.com/MO3-Labs/skylin.git && cd skylin && ./install.sh -y
```

Useful installer flags:

```bash
-y, --yes         # Skip confirmation prompts (agent-friendly)
--non-interactive # Never prompt for sudo password (uses sudo -n) or GUI pairing
--no-deps         # Check dependencies without running the package manager
--no-ocr-deps     # Skip optional tesseract-ocr auto-install
--no-pair         # Skip interactive Wayland portal pairing for now
--no-skills       # Skip installing global SKILL.md files
--no-modify-path  # Do not append ~/.local/bin to shell profiles
```

Or run the CLI directly after installing:

```bash
# Pair the Wayland portal separately (if skipped above)
skylin pair

# Inspect status, windows, and semantic UI tree
skylin status
skylin windows
skylin snapshot
skylin snapshot --interactive --find "Save"
skylin snapshot --diff

# Interact using refs or coordinates
skylin click e3
skylin fill e4 "hello world"
skylin press "Control+s"
skylin launch code

# Visual inspection and diffs
skylin screenshot --grid --output /tmp/screen.png
skylin screenshot-diff /tmp/screen.png

# Clipboard & handoff
skylin clipboard copy_focused
skylin handoff "Please enter your sudo password, then click Continue."
```

## MCP & Global Skills

`skylin install` sets up **both**:

1. **MCP server (preferred for agents):** Registers `skylin mcp` (stdio JSON-RPC 2.0, local only) in detected agent configs (`gemini`, `claude`, `cursor`, `opencode`, `codex`), serving typed tools, native PNG image blocks for screenshots, and `skill://skylin/SKILL.md`.
2. **Global skill files (CLI fallback & skill discovery):** Installs `SKILL.md` into `~/.agents/skills/skylin/SKILL.md` and every detected agent's global skills directory (`~/.gemini/skills/`, `~/.claude/skills/`, `~/.codex/skills/`, `~/.cursor/skills/`, `~/.config/opencode/skills/`).

Pass `--no-skills` to skip writing global skill files. Manual MCP entry:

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

## Uninstall

```bash
skylin uninstall
```

This removes SkyLin MCP entries, stops the daemon, deletes runtime/token files, removes `~/.local/bin/skylin`, and reverts `~/.config/environment.d/90-skylin-a11y.conf` and D-Bus status properties.

## Running Tests

```bash
python3 -m unittest discover -s tests -v
```
