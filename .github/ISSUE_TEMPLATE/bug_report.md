---
name: Bug Report
about: Report something that broke or behaved unexpectedly in Skydyve
title: "[Bug]: "
labels: bug
---

## Summary
A clear description of what happened and what you expected instead.

## Environment
- **Linux distro & version:** (e.g. Ubuntu 24.04, Fedora 41, Arch)
- **Session type (`echo $XDG_SESSION_TYPE`):** (wayland / x11)
- **Desktop (`echo $XDG_CURRENT_DESKTOP`):** (e.g. GNOME, KDE, Sway, Hyprland)
- **Skydyve version / commit:** (`skydyve version`)

## Steps to Reproduce
1. ...
2. ...
3. ...

## Diagnostics
Paste the relevant output from:
```bash
skydyve --json-out doctor
```

And any relevant lines from `~/.local/share/skydyve/daemon.log` (redact secrets if present):
```text
...
```

## Additional Context
Screenshots, terminal output, or related issues.
