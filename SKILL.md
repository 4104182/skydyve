---
name: skylin
description: "How to understand, navigate, and automate a real Linux desktop with SkyLin: progressive fallback from AT-SPI2 snapshots to OCR refs, coordinate-grid screenshots, clipboard, and handoffs."
---

`skylin` drives the user's real Linux desktop (Wayland and X11) through a local daemon and MCP tools. Be careful with desktop state and report plainly what you did.

## Progressive Fallback Order

Always use the lightest, highest-signal layer first:

1. **AT-SPI2 semantic tree (`snapshot`)** — Default. Returns structured windows, roles, names, states, and refs (`e1`, `e2`, ...). Automatically wakes shallow Chromium/Electron apps. Password fields are redacted.
2. **Local OCR (`o1`, `o2`, ... refs)** — Runs automatically (`ocr: "auto"`) when AT-SPI2 returns a sparse tree and `tesseract` is installed. Click OCR refs by id (`click { ref: "o1" }`).
3. **Visual screenshots (`screenshot`)** — For icon-only, graphical, or canvas apps (games, design tools, charts). Pass `grid: true` to overlay labeled screen-coordinate rulers for accurate `(x, y)` clicks.
4. **Clipboard & `/proc` introspection (`clipboard`, `windows`)** — Use `clipboard { action: "copy_focused" }` when an app does not expose text buffers. `windows` always includes `/proc/<pid>` executable metadata.

## Operating Workflow

- **Inspect first.** Call `windows` or `snapshot` before acting. Prefer `ref` actions (`click`, `fill`) over guessing coordinates.
- **Re-snapshot after changes.** Use `diff: true` or `delta: true` to see only what changed. Refs go stale after major UI updates.
- **Batch dependent steps.** Use `run_steps` when executing a short, known sequence of actions to reduce round trips.
- **Launch with accessibility.** Prefer `launch` over raw shell commands so toolkit accessibility variables and Chromium/Electron flags are applied automatically.
- **Verify outcomes.** Confirm meaningful actions with a fresh `snapshot`, `wait_for`, or `screenshot_diff`.

## User Input Priority & Safety

- **User input/output always comes first.** SkyLin keeps the screen silently readable in the background without launching an audio screen reader, and yields mouse, keyboard, focus, and clipboard-write actions whenever the user is actively interacting.
- **Respect `yieldedToUser: true`.** Read-only calls (`status`, `windows list`, `snapshot`, `screenshot`) and direct AT-SPI2 widget actions are non-invasive. If an input call returns `yieldedToUser: true`, stop and wait or ask the user — never loop or pass `force: true` without explicit permission.
- **Never guess credentials or bypass security prompts.** Use `handoff` for `sudo` passwords, logins/2FA without credentials, passkeys, payments, or visual challenges. Wait for it to return, then re-inspect the desktop.
- **Ask before destructive actions.** Confirm before deleting files, closing unsaved work, sending messages, or changing critical system settings.
- **Pairing errors.** If `status` reports `needsPairing: true` on Wayland, ask the user to run `skylin pair` (or `skylin install`) and approve the GNOME Remote Desktop prompt once.
