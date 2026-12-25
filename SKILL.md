---
name: skylin
description: "See, understand, and navigate a real Linux desktop (Wayland, X11, and isolated background workspaces) using SkyLin. Prefer MCP tools first, zero-cursor OS IPC (D-Bus actions and AT-SPI2) second, background workspace third, foreground input fourth, and screenshots strictly as a last resort."
---

# SkyLin — Universal Linux Desktop Control

**SkyLin** (`skylin`) lets you inspect, understand, and operate Linux desktop apps across distributions and desktop managers through a local daemon — including **background control while the user keeps using their mouse and keyboard**.

## Interface Priority: MCP First, CLI Fallback

1. **Prefer SkyLin MCP tools first.** When the `skylin` MCP server is connected, always call its MCP tools directly (`status`, `windows`, `actions`, `snapshot`, `click`, `fill`, `select`, `set_value`, `workspace`, etc.) — zero shell startup overhead, typed schemas, and native image blocks when screenshots are genuinely needed.
2. **Fall back to the `skylin` CLI** only when MCP tools are unavailable or in shell-only environments (`skylin status`, `skylin windows`, `skylin actions`, `skylin snapshot --window w2`, etc.). Every CLI tool accepts `--json '<object>'` and `--json-out`.

## Background-First & Screenshot-Last Hierarchy

**Do NOT use screenshots to navigate normal apps or switch windows.** Always start at the highest layer that works:

1. **Tier 1 — Zero-cursor OS IPC (Background-safe, never moves the user's mouse):**
   - `actions`: list/invoke `org.gtk.Actions` (app & window actions) and `org.mpris.MediaPlayer2` media controls.
   - `snapshot` (`e*` refs): compact AT-SPI2 tree (only `showing` widgets, semantic depth so GTK4/libadwaita and Electron trees are intact).
   - `click` (`e*` → AT-SPI2 `Action`), `fill` (`EditableText`), `select` (`Selection`), `set_value` (`Value`), and `scroll { ref, dx: 0, dy: 0 }` (`scroll_to`) all run with `backgroundSafe: true` — even while the user is actively moving the mouse.
2. **Tier 2 — Isolated background workspace (`workspace`, `launch --background`):**
   - When an app needs real mouse/keyboard/clipboard input while the user is working, launch it with `launch { target: "...", background: true }` (or CLI `skylin launch --background <app>`).
   - SkyLin runs it inside an isolated `Xvfb` (+ optional `openbox`) virtual display with its own pointer, keyboard, clipboard, and EWMH window focus — your real desktop is 100% untouched.
3. **Tier 3 — Foreground visible desktop input (`/dev/uinput` or Wayland Portal / X11):**
   - Used only for user-visible windows when no background API exists.
   - Never click an occluded/inactive window by raw coordinates; `click` guards against clicking through onto the foreground window.
   - Respects `userPriority` (yields automatically with `yieldedToUser: true`).
4. **Tier 4 — Local OCR (`o*` refs):**
   - Runs automatically (`ocr: "auto"`) only when AT-SPI2 returns fewer than 3 interactive controls and `tesseract` is installed. Check `ocrTargetOccluded: true` warnings before trusting OCR coordinates.
5. **Tier 5 — Screenshot (`screenshot`) *(STRICT LAST RESORT)*:**
   - Only for custom canvases (games, GIMP, Blender, charts) or explicit visual verification requested by the user. Always prefer `grid: true` when estimating coordinates.

## Standard Workflow

1. `status` (once per session) and `windows` to find the target handle (`w1`, `w2`, ...).
2. Check `actions { action: "list", window: "wX" }` for direct background D-Bus commands (e.g., `reload`, `scan-folder`, `new-session`).
3. Call `snapshot { window: "wX", interactive: true }` (use `find` / `within` / `diff` to stay compact).
4. Act with `actions`, `click`, `fill`, `select`, or `set_value`. For interactive apps that shouldn't disturb the user, prefer `launch { target: "...", background: true }`.
5. Verify with `snapshot { diff: true }` or `wait_for` — not screenshots.

## Tool Reference

| MCP Tool | Key Arguments | CLI Equivalent | Purpose |
| --- | --- | --- | --- |
| `status` | — | `skylin status` | Session, inputBackend (`uinput`/`portal`/`x11`), workspace, AT-SPI2, OCR, user idle |
| `windows` | `action`, `window`, `workspace` | `skylin windows [action] [window]` | List windows (`/proc` + `inWorkspace`), or focus/close/minimize/maximize |
| `launch` | `target`, `args`, `background` | `skylin launch [--background] <target>` | Launch app with a11y flags (optionally in isolated Xvfb workspace) |
| `actions` | `action` (`list`\|`invoke`\|`mpris`), `window`, `name`, `scope`, `param` | `skylin actions [list\|invoke\|mpris]` | Background-safe D-Bus `org.gtk.Actions` & `MPRIS` control |
| `snapshot` | `window`, `interactive`, `find`, `diff`, `delta`, `within`, `depth`, `ocr` | `skylin snapshot [flags]` | Compact semantic UI outline (`e*`) + auto/forced OCR (`o*`) |
| `click` | `ref` or `x`/`y`, `button`, `double`, `pointer`, `workspace` | `skylin click <ref\|--x --y>` | AT-SPI2 action (background-safe) → pointer → focus+Enter |
| `select` | `ref`, `index`, `window` | `skylin select <ref> [--index N]` | AT-SPI2 Selection (background-safe) |
| `set_value` | `ref`, `value`, `window` | `skylin set-value <ref> <val>` | AT-SPI2 Value (background-safe) |
| `move` | `x`/`y`, `dx`/`dy`, `ref`, `smooth`, `workspace` | `skylin move [flags]` | Absolute, relative, or smooth pointer glide |
| `mouse_button` | `action` (`down`\|`up`), `button`, `x`/`y`, `workspace` | `skylin mouse-button <down\|up>` | Hold or release a mouse button |
| `fill` | `ref`, `text`, `paste`, `clear`, `workspace` | `skylin fill <ref> <text>` | EditableText (background-safe) → focus + Ctrl+A + type/paste |
| `type` | `text`, `ref`, `paste`, `workspace` | `skylin type <text>` | Type literal text (or clipboard-preserving paste) |
| `press` | `combo`, `ref`, `workspace` | `skylin press <combo>` | Press key or shortcut (`Return`, `Control+S`, `Alt+Tab`) |
| `hover` | `ref` or `x`/`y`, `workspace` | `skylin hover <ref\|--x --y>` | Move pointer without clicking |
| `drag` | `fromRef`/`x1,y1`, `toRef`/`x2,y2`, `workspace` | `skylin drag [flags]` | Drag and drop |
| `scroll` | `dx`, `dy`, `ref` or `x`/`y`, `workspace` | `skylin scroll [--ref \| --dy]` | AT-SPI2 `scroll_to` (when `dx=dy=0`) or wheel scroll |
| `workspace` | `action` (`status`\|`start`\|`stop`), `width`, `height` | `skylin workspace [status\|start\|stop]` | Manage isolated Xvfb background desktop |
| `screenshot` | `output`, `region`, `maxWidth`, `grid`, `labels`, `workspace` | `skylin screenshot [--grid]` | Last-resort PNG capture |
| `screenshot_diff` | `baseline`, `region`, `threshold` | `skylin screenshot-diff <baseline>` | Compare fresh screenshot vs baseline |
| `wait_for` | `text`, `textGone`, `window`, `app`, `ref`, `timeout`, `ocr` | `skylin wait-for [flags]` | Poll until UI condition holds |
| `clipboard` | `action` (`get`\|`set`\|`copy_focused`), `text`, `workspace` | `skylin clipboard [action] [text]` | Read, write, or copy focused selection |
| `handoff` | `message`, `timeout` | `skylin handoff "<message>"` | Notify user (`Continue` / `skylin resume`) and wait |
| `run_steps` | `steps: [{tool, args}, ...]` | `skylin run-steps '<json>'` | Run ordered steps sequentially |

## Self-Healing & Auto-Restart

SkyLin automatically recovers if its built-in display or remote access session is closed:

- **Built-in background display (`workspace` / `Xvfb`):** Automatically restarts if closed or killed unexpectedly while active (`workspace.autoRestart`, `workspace.restartCount`). Only an explicit `workspace { action: "stop" }` or daemon shutdown stops it permanently.
- **Wayland Remote Access (`RemoteDesktop` / `ScreenCast`):** Automatically reconnects when closed by the desktop or user (`backend.autoRestart`, `backend.restartCount`) — silently if the saved `restore-token` is still valid, or prompts once if revoked. If the user explicitly clicks **Cancel**, SkyLin sets `backend.userCancelled: true` and stops auto-prompting to avoid popup loops.
- **One-step install:** `install.sh` / `skylin install` automatically checks and installs missing desktop dependencies (including optional `xvfb`/`openbox` workspace packages and `tesseract-ocr`), sets up the `/dev/uinput` `uaccess` udev rule, installs global `SKILL.md` files, and registers `skylin mcp` in detected agents.

## User Input Priority & Safety

- **User input/output always comes first.** SkyLin keeps the screen silently readable without launching an audio screen reader (`ScreenReaderEnabled` is never toggled).
- **Use `backgroundSafe: true` tools when the user is busy.** Calls that do not touch the real pointer/keyboard bypass `yieldedToUser`. For foreground input, if any call returns `yieldedToUser: true`, stop and wait or switch to `actions` / `workspace` — never retry in a loop or pass `force: true` unless explicitly permitted.
- **Never guess credentials or bypass security prompts.** Use `handoff` for `sudo` passwords, logins/2FA, passkeys, payments, or visual challenges.
- **Confirm destructive actions.** Ask the user before deleting files, closing unsaved windows, sending messages, or changing critical system settings.

## Troubleshooting

- **`backend.userCancelled: true`:** The user explicitly cancelled the Wayland Remote Desktop prompt. Do **not** retry in a loop; inform the user and wait until they run `skylin pair` (or rely on `backgroundSafe: true` `actions`/AT-SPI2 tools).
- **`needsPairing: true` on Wayland:** Ask the user to run `skylin pair` once (or enable `/dev/uinput` via `skylin install`) for foreground input/screenshots. Do not loop.
- **Check live health fields:** `skylin status` reports `backend.inputBackend` (`uinput`/`portal`/`x11`), `backend.uinputAvailable`, `backend.connected`, `backend.userCancelled`, `backend.restartCount`, `workspace.running`, and `workspace.restartCount`.
- **Occluded window click error:** Either run `windows focus <id>`, use `actions` for background D-Bus control, or launch with `launch --background`.
- **Stale ref error:** Re-run `snapshot` on the target window to refresh `e*`/`o*` refs.
