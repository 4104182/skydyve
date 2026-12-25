---
name: skylin
description: "See, understand, and navigate a real Linux/Ubuntu desktop (Wayland and X11) using SkyLin. Use whenever asked to inspect open desktop apps/windows, click/type/fill native UI controls, launch desktop apps, take screenshots, read/write clipboard, or automate Linux GUI workflows. Prefer SkyLin MCP tools first, with the `skylin` CLI as fallback."
---

# SkyLin — Linux Desktop Control

**SkyLin** (`skylin`) lets you inspect, understand, and interact with the user's real Linux desktop (Wayland and X11) through a local daemon. Always report plainly what you did, protect user data, and respect user input priority.

## Interface Priority: MCP First, CLI Fallback

1. **Prefer SkyLin MCP tools first.** When the `skylin` MCP server is connected, always call its MCP tools directly (`status`, `windows`, `snapshot`, `click`, `fill`, `screenshot`, etc.) — they give typed schemas, avoid shell quoting bugs, and return native PNG image blocks for `screenshot`.
2. **Fall back to the `skylin` CLI** only when MCP tools are unavailable or in shell-only environments:
   - Use subcommands such as `skylin status`, `skylin windows`, `skylin snapshot --window w2`, `skylin click e3`, `skylin fill e4 "hello"`, `skylin screenshot --grid`.
   - Every CLI tool command accepts `--json '<object>'` for structured arguments and `--json-out` for machine-readable JSON output.

## 4-Tier Progressive Fallback (Always Start Lightest)

Do not take screenshots blindly or guess coordinates when a structured UI tree exists:

1. **Tier 1 — AT-SPI2 semantic tree (`snapshot`, `e*` refs)** *(Default)*
   - Fast, compact, token-efficient, and works for text-only models.
   - Returns roles, names, states, redacted password values, and refs like `[ref=e1]`.
   - Automatically runs a live wake-up probe for shallow Chromium/Electron windows.
   - Prefer `click { ref: "e5" }` and `fill { ref: "e4", text: "..." }` over coordinates — on Wayland, direct AT-SPI2 actions work cleanly without moving the user's mouse.
2. **Tier 2 — Local OCR (`o*` refs)** *(Automatic fallback when sparse)*
   - Runs automatically (`ocr: "auto"`) when AT-SPI2 returns fewer than 3 interactive controls and `tesseract` is installed.
   - Force it explicitly with `ocr: "always"` for games, remote viewers, PDFs, or custom GPU UIs.
   - Click OCR refs directly by id: `click { ref: "o1" }`.
3. **Tier 3 — Visual screenshot + coordinate grid (`screenshot`)** *(When pixels matter)*
   - Use for icon-only toolbars, canvases (GIMP/Blender/charts), visual verification, or when neither AT-SPI2 nor OCR gives a clear handle.
   - Pass `grid: true` (optional `gridStep: 100`) to draw labeled rulers in **original screen coordinates**, and `labels: true` to draw ref badges over elements with known coordinates.
   - Use `screenshot_diff` against a baseline PNG to verify visual changes.
4. **Tier 4 — Clipboard & `/proc` introspection (`clipboard`, `windows`)**
   - Use `clipboard { action: "copy_focused" }` when a custom editor, terminal, or viewer does not expose text buffers.
   - `windows` always includes `/proc/<pid>` `exe` and `cmdline` metadata even when a window's accessibility tree is empty.

## Standard Workflow

1. **Check state first:** Call `status` (if you haven't yet this session) and `windows` to find the right window handle (`w1`, `w2`, ...).
2. **Inspect:** Call `snapshot` for the target window (`interactive: true` for controls only, `find: "Save"` or `/regex/i` to search, `within: "e2"` to scope a subtree).
3. **Act:** Prefer `e*` refs, then `o*` refs, then explicit `(x, y)` coordinates from a `grid: true` screenshot.
   - Use `launch` instead of raw shell commands when starting GUI apps so toolkit accessibility env vars (`QT_ACCESSIBILITY`, `ACCESSIBILITY_ENABLED`, `GTK_MODULES`) and Chromium/Electron `--force-renderer-accessibility` are applied automatically.
   - Batch short, predictable sequences with `run_steps` to avoid unnecessary round trips.
4. **Verify:** Re-read with `snapshot { diff: true }` / `delta: true`, `wait_for`, or `screenshot_diff`. A returned click is not proof the UI changed.

### Quick Example (MCP Calls)

1. `windows { action: "list" }` → find `"w3"` (`app: "code"`).
2. `snapshot { window: "w3", interactive: true }` → see `button "Save" [ref=e7]`.
3. `click { ref: "e7" }` → invokes AT-SPI2 `click` without moving the user's cursor.
4. `snapshot { window: "w3", interactive: true, diff: true }` → verify the change.

### CLI Fallback Equivalents

```bash
skylin windows
skylin snapshot --window w3 --interactive
skylin click e7
skylin snapshot --window w3 --interactive --diff
```

## Tool Reference

| MCP Tool | Key Arguments | CLI Equivalent | Purpose |
| --- | --- | --- | --- |
| `status` | — | `skylin status` | Session type, daemon, AT-SPI2, OCR, user idle, portal pairing, active window |
| `windows` | `action` (`list`\|`focus`\|`close`\|`minimize`\|`maximize`), `window` | `skylin windows [action] [window]` | List windows with `/proc` info or manage a window |
| `launch` | `target`, `args`, `waitSeconds`, `noA11yFlags` | `skylin launch <target>` | Launch `.desktop` app, command, file, or URL with a11y enabled |
| `snapshot` | `window`, `interactive`, `find`, `context`, `diff`, `delta`, `within`, `depth`, `maxItems`, `ocr` | `skylin snapshot [flags]` | Compact semantic UI outline (`e*`) with optional/auto OCR (`o*`) |
| `click` | `ref` or `x`/`y`, `window`, `button`, `double`, `pointer` | `skylin click <ref\|--x --y>` | Click ref or screen coords (AT-SPI2 → pointer → focus+Enter) |
| `fill` | `ref`, `text`, `window`, `paste`, `clear` | `skylin fill <ref> <text>` | Set input value (EditableText → focus + Ctrl+A + type/paste) |
| `type` | `text`, `ref`, `window`, `paste` | `skylin type <text>` | Type literal text (or safe clipboard paste that restores previous clipboard) |
| `press` | `combo`, `ref`, `window` | `skylin press <combo>` | Press key or shortcut (`Return`, `Escape`, `Control+S`, `Alt+Tab`, `Super`) |
| `hover` | `ref` or `x`/`y`, `window` | `skylin hover <ref\|--x --y>` | Move pointer without clicking |
| `drag` | `fromRef`/`x1,y1`, `toRef`/`x2,y2`, `window`, `button` | `skylin drag [flags]` | Drag and drop with mouse |
| `scroll` | `dx`, `dy`, `ref` or `x`/`y`, `window` | `skylin scroll --dy <n>` | Scroll mouse wheel horizontally/vertically |
| `screenshot` | `output`, `region`, `maxWidth`, `grid`, `gridStep`, `labels`, `window` | `skylin screenshot [--grid] [--labels]` | Capture PNG (returns image block via MCP) |
| `screenshot_diff` | `baseline`, `region`, `maxWidth`, `threshold` | `skylin screenshot-diff <baseline>` | Compare fresh screenshot against a baseline PNG |
| `wait_for` | `text`, `textGone`, `window`, `app`, `ref`, `timeout`, `ocr` | `skylin wait-for [flags]` | Poll until a UI condition holds |
| `clipboard` | `action` (`get`\|`set`\|`copy_focused`), `text` | `skylin clipboard [action] [text]` | Read, write, or copy focused selection |
| `handoff` | `message`, `timeout` | `skylin handoff "<message>"` | Notify user (`Continue` button / `skylin resume`) and wait |
| `run_steps` | `steps: [{tool, args}, ...]` | `skylin run-steps '<json>'` | Execute dependent steps sequentially in one call |

## User Input Priority & Safety

- **User input/output always comes first.** SkyLin keeps the screen silently readable without launching an audio screen reader (`ScreenReaderEnabled` is never toggled). Whenever the user is actively moving the mouse or typing, SkyLin automatically yields pointer, keyboard, focus, and clipboard-write actions.
- **Respect `yieldedToUser: true`.** Read-only calls (`status`, `windows list`, `snapshot`, `screenshot`) and direct AT-SPI2 widget actions are non-invasive. If any input call returns `yieldedToUser: true`, stop and wait or ask the user — never retry in a loop or pass `force: true` unless the user explicitly permits it.
- **Never guess credentials or bypass security prompts.** Use `handoff` for `sudo` passwords, logins/2FA without credentials, passkeys, payments, or visual challenges. Wait for `handoff` to return, then re-read the desktop state.
- **Confirm destructive actions.** Ask the user before deleting files, closing windows with unsaved work, sending messages, or changing critical system settings.

## Troubleshooting

- **`needsPairing: true` on Wayland:** Ask the user to run `skylin pair` (or `skylin install`) once and approve the native GNOME Remote Desktop / Screen Sharing prompt. Do not loop.
- **Sparse app with no OCR:** Check `status.ocr.available`. If `false`, you can suggest `sudo apt install -y tesseract-ocr` for Tier 2 OCR refs, or use `screenshot` with `grid: true` immediately.
- **Stale ref error:** Re-run `snapshot` on the target window to refresh `e*`/`o*` refs.
