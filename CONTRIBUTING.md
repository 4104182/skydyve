# Contributing to Skydyve

Thanks for wanting to help build **Skydyve** — a free, open-source Linux desktop agent, MCP server, and voice HUD. Contributions of all sizes are welcome: bug reports, distro testing, documentation, adapters, window-manager providers, and core improvements.

## Core Principles

Every change should respect these guardrails:

1. **Zero external pip dependencies for core Skydyve.** Core Python modules use only the standard library plus OS bindings (`gi` / AT-SPI2 / GTK / GStreamer / PipeWire). Optional voice packages (`piper-tts`, `edge-tts`, `faster-whisper`) live cleanly in isolated environments (`uv` tool or `~/.local/share/skydyve/voice-venv`), and the Piper voice model lives in `~/.local/share/skydyve/voice-models/`.
2. **Context-first, no screenshot loops.** Agents understand the desktop via the live world model (`context`), AT-SPI2 semantic trees, browser CDP DOM/AX/events, and geometry — never by relying on screenshot capture.
3. **Background-first & z-order safe.** Default `zOrderPolicy` is `"background"`. Launches stay below the user's windows, bound targets survive focus switches, and background routes never steal focus, move the real pointer, or touch the clipboard.
4. **User input priority.** The human always wins. Foreground paths yield when the user is active (`yieldedToUser: true`). Never introduce silent focus stealing.
5. **Silent accessibility.** Enabling AT-SPI2 must never launch an audio screen reader or toggle `ScreenReaderEnabled`.
6. **Honest capability reporting.** When a native Wayland window cannot receive focus-free input, return `needsForeground: true` with its capability flags rather than faking success.

## Local Development Setup

```bash
git clone https://github.com/MO3-Labs/skydyve.git
cd skydyve

# Check system dependencies and environment
PYTHONPATH=. python3 -m skydyve doctor

# Run the CLI directly from checkout
PYTHONPATH=. python3 -m skydyve status
```

## Verification Checks

Before opening a pull request, run the relevant checks:

```bash
# Full unit test suite (pure stdlib unittest)
python3 -m unittest discover -s tests

# Shell syntax check for the installer
bash -n install.sh

# Syntax check for the GNOME Shell bridge & honeycomb HUD
node --check skydyve/extension/skydyve-bridge@mo3-labs/*.js

# Compile check across Python modules
python3 -m compileall -q skydyve/
```

## Repository & Module Map

| Path | Responsibility |
| --- | --- |
| `skydyve/tools.py` | MCP/CLI tool schemas, `SkydyveEngine`, focus-free input router, target binding |
| `skydyve/context/` | Live OS context engine, sequenced delta events, occlusion & source health |
| `skydyve/browser_cdp.py` | Headless Chromium CDP client (RFC 6455 WebSocket, DOM/AX/events, sequential typing) |
| `skydyve/voice.py` | RMS VAD capture, `LocalSttWorker`, tolerant wake-word matching, streamed Piper/edge-tts talk-back TTS, follow-up window, barge-in & player fallback |
| `skydyve/voice_bridge.py` | `AgentVoiceBridge`, persistent ACP Live Voice Mode, adaptive speech-or-text routing, connected-client matching, latest-wins queue |
| `skydyve/acp_client.py` | Pure-stdlib ACP stdio JSON-RPC client: persistent sessions, streamed updates, audio prompts, permissions, `session/cancel` |
| `skydyve/_stt_worker.py` | Isolated `faster-whisper` subprocess worker run inside `voice-venv` |
| `skydyve/mcp_server.py` | Stdio MCP JSON-RPC 2.0 server with persistent daemon IPC & auto-reconnect |
| `skydyve/daemon.py` | Single-instance background daemon & `org.skydyve.Overlay` D-Bus publisher |
| `skydyve/installer.py` | Machine-aware dependency detection/install, launcher, logo, autostart, MCP & skills setup |
| `skydyve/tui.py` | Full-screen mouse-interactive terminal TUI (differential rendering, SGR-1006 mouse) |
| `skydyve/extension/skydyve-bridge@mo3-labs/` | GNOME Shell bridge extension & 50% B&W 8-hexagon honeycomb HUD |
| `skydyve/wm/` | Window-manager providers (GNOME bridge, EWMH/X11, Sway, Hyprland, KDE) |
| `skydyve/backends/` | Desktop input backends (`uinput`, Wayland RemoteDesktop portal, X11) |
| `skydyve/a11y/` | AT-SPI2 semantic tree inspection & no-focus widget actions |
| `install.sh` | One-line bootstrap installer (`apt-get` / `dnf` / `pacman`) |
| `tests/` | Unit & contract tests (using isolated mocks so host state stays untouched) |

## Good First Contributions

Looking for a concrete place to start? Pick a [`good first issue`](https://github.com/MO3-Labs/skydyve/issues?q=is%3Aissue+is%3Aopen+label%3A%22good+first+issue%22) on GitHub. The current starter issues cover:

- [Malformed JSON and reconnect backoff tests for the ACP client](https://github.com/MO3-Labs/skydyve/issues/1)
- [A `voice models` action for installed local STT/TTS models](https://github.com/MO3-Labs/skydyve/issues/2)
- [HUD and window-manager docs for KDE, Sway, Hyprland, and XFCE](https://github.com/MO3-Labs/skydyve/issues/3)
- [A Piper voice selector in the installer and doctor output](https://github.com/MO3-Labs/skydyve/issues/4)
- [Configurable wake-word phonetic aliases for non-English users](https://github.com/MO3-Labs/skydyve/issues/5)

Other high-impact, self-contained areas:

- **Window-manager providers & HUDs:** deepen KDE Plasma (KWin), Sway, Hyprland, and XFCE support in `skydyve/wm/` or build lightweight native HUD overlays for non-GNOME compositors.
- **App-specific background adapters:** clean semantic adapters for Electron, GTK4/libadwaita, Qt6, LibreOffice, or terminal apps where native Wayland surfaces expose sparse AT-SPI2 trees.
- **Voice engines & multilingual wake words:** pluggable local STT/TTS engines and customizable non-English phonetic wake-word profiles in `skydyve/voice.py`.
- **Linux packaging:** AUR `PKGBUILD`, Fedora COPR spec, Debian `.deb` packaging, or Nix flake.
- **Distro testing & docs:** verify `install.sh` and `skydyve doctor` on Fedora, Arch, Debian, Ubuntu, Pop!_OS, or NixOS and submit fixes or troubleshooting notes.
- **Test hygiene:** keep daemon/registry tests strictly isolated in temporary directories so running tests never mutates live `~/.local/share/skydyve/`.

## Pull Request Workflow

1. Fork the repo and create a focused branch (`feat/...`, `fix/...`, `docs/...`).
2. Keep changes minimal and scoped to one problem or feature.
3. Add or update unit tests covering your change.
4. Ensure no secrets, API keys, personal file paths, or session dumps are included.
5. Run the verification commands above and paste the result summary into your PR description.
6. Write clear, descriptive commit messages.

## Questions & Security Issues

- For bugs and feature proposals, open an issue using the repository templates.
- For security vulnerabilities or Code of Conduct reports, contact **secondarymazi@gmail.com** privately instead of posting a public issue.
