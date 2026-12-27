#!/usr/bin/env bash
set -euo pipefail

# Wrapped in main() so piped execution (curl | bash) only runs once fully downloaded.
main() {
  local REPO_URL="https://github.com/MO3-Labs/skydyve.git"
  local REF="main"
  local INSTALL_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/skydyve/app"
  local DIR_OVERRIDE=0
  local NO_DEPS=0
  local YES=0
  local NON_INTERACTIVE=0
  local NO_MODIFY_PATH=0
  local PASS_ARGS=()

  usage() {
    cat <<'EOF'
Skydyve one-line installer

Supports both remote one-line installation (curl | bash) and local checkouts,
with interactive confirmation for humans and -y / --non-interactive for agents.

Usage:
  curl -fsSL https://raw.githubusercontent.com/MO3-Labs/skydyve/main/install.sh | bash
  curl -fsSL https://raw.githubusercontent.com/MO3-Labs/skydyve/main/install.sh | bash -s -- -y
  ./install.sh [options]

Options:
  -y, --yes           Skip confirmation prompts (agent-friendly)
  --non-interactive   Never prompt for sudo password or GUI pairing (uses sudo -n)
  --dir <path>        Install checkout directory (remote install only)
  --repo <url>        Git repository URL (default: https://github.com/MO3-Labs/skydyve.git)
  --ref <branch|tag>  Git branch or tag (default: main)
  --no-deps           Check dependencies only; do not auto-install missing packages
  --no-ocr-deps       Do not auto-install optional tesseract-ocr when missing
  --no-workspace-deps Do not auto-install optional Xvfb/Openbox background workspace packages
  --no-a11y           Skip session-wide accessibility setup
  --no-pair           Skip interactive Wayland portal pairing
  --no-skills         Skip installing global SKILL.md files
  --no-uinput         Skip installing the /dev/uinput udev rule
  --no-extension      Skip installing the GNOME Shell bridge extension
  -a, --agent <name>  Configure specific agent(s) only (repeatable)
  --no-modify-path    Do not append ~/.local/bin to shell profile files
  -h, --help          Show this help text
EOF
  }

  while [[ $# -gt 0 ]]; do
    case "$1" in
      -y|--yes)
        YES=1
        PASS_ARGS+=("-y")
        shift
        ;;
      --non-interactive)
        NON_INTERACTIVE=1
        YES=1
        PASS_ARGS+=("--non-interactive")
        shift
        ;;
      --dir)
        INSTALL_DIR="$2"
        DIR_OVERRIDE=1
        shift 2
        ;;
      --repo)
        REPO_URL="$2"
        shift 2
        ;;
      --ref)
        REF="$2"
        shift 2
        ;;
      --no-deps)
        NO_DEPS=1
        PASS_ARGS+=("$1")
        shift
        ;;
      --no-ocr-deps|--no-workspace-deps|--no-a11y|--no-pair|--no-skills|--no-uinput|--no-extension)
        PASS_ARGS+=("$1")
        shift
        ;;
      -a|--agent)
        PASS_ARGS+=("$1" "$2")
        shift 2
        ;;
      --no-modify-path)
        NO_MODIFY_PATH=1
        shift
        ;;
      -h|--help)
        usage
        exit 0
        ;;
      *)
        echo "skydyve installer: unknown option: $1" >&2
        usage >&2
        exit 1
        ;;
    esac
  done

  detect_pkg_mgr() {
    for mgr in apt-get dnf pacman; do
      if command -v "$mgr" >/dev/null 2>&1; then
        echo "$mgr"
        return 0
      fi
    done
    echo ""
  }

  bootstrap_pkg() {
    local pkg="$1"
    if command -v "$pkg" >/dev/null 2>&1; then
      return 0
    fi
    if [[ "$NO_DEPS" -eq 1 ]]; then
      echo "skydyve installer: missing required command '$pkg' (and --no-deps was set)." >&2
      return 1
    fi
    local mgr
    mgr="$(detect_pkg_mgr)"
    if [[ -z "$mgr" ]]; then
      echo "skydyve installer: '$pkg' is missing and no supported package manager (apt-get, dnf, pacman) was found." >&2
      return 1
    fi
    local sudo_cmd=()
    if [[ "$(id -u)" -ne 0 ]]; then
      if [[ "$NON_INTERACTIVE" -eq 1 ]]; then
        sudo_cmd=(sudo -n)
      else
        sudo_cmd=(sudo)
      fi
    fi
    echo "skydyve installer: installing missing prerequisite '$pkg' via $mgr..."
    case "$mgr" in
      apt-get)
        if ! "${sudo_cmd[@]}" apt-get install -y "$pkg"; then
          "${sudo_cmd[@]}" apt-get update || true
          "${sudo_cmd[@]}" apt-get install -y "$pkg"
        fi
        ;;
      dnf)
        "${sudo_cmd[@]}" dnf install -y "$pkg"
        ;;
      pacman)
        "${sudo_cmd[@]}" pacman -S --noconfirm --needed "$pkg"
        ;;
    esac
  }

  confirm_install() {
    if [[ "$YES" -eq 1 || "$NON_INTERACTIVE" -eq 1 ]]; then
      return 0
    fi
    if [[ ! -r /dev/tty ]]; then
      return 0
    fi
    cat >&2 <<'EOF'
Skydyve setup will:
  1. Check and install only missing Linux desktop dependencies (+ optional OCR & Xvfb/Openbox workspace)
  2. Install ~/.local/bin/skydyve, global SKILL.md files, and /dev/uinput uaccess rule
  3. Register `skydyve mcp` in detected local AI agents
  4. Enable silent session accessibility (never launches an audio screen reader)
  5. Install the Skydyve Bridge GNOME Shell extension (log out/in once to activate)
EOF
    local reply=""
    printf 'Proceed with Skydyve installation? [Y/n] ' >/dev/tty
    IFS= read -r reply </dev/tty || true
    case "${reply:-Y}" in
      [Yy]|[Yy][Ee][Ss]|"")
        return 0
        ;;
      *)
        echo "skydyve installer: cancelled." >&2
        exit 0
        ;;
    esac
  }

  fetch_tarball() {
    local base_url="${REPO_URL%.git}"
    local archive_url="${base_url}/archive/refs/heads/${REF}.tar.gz"
    local tmp_tar
    tmp_tar="$(mktemp /tmp/skydyve-src.XXXXXX.tar.gz)"
    trap 'rm -f "${tmp_tar:-}"' RETURN
    echo "skydyve installer: downloading archive from $archive_url..."
    curl -fsSL "$archive_url" -o "$tmp_tar"
    mkdir -p "$INSTALL_DIR"
    tar -xzf "$tmp_tar" -C "$INSTALL_DIR" --strip-components=1
  }

  ensure_local_bin_on_path() {
    if [[ "$NO_MODIFY_PATH" -eq 1 ]]; then
      return 0
    fi
    local local_bin="$HOME/.local/bin"
    if [[ ":$PATH:" == *":$local_bin:"* ]]; then
      return 0
    fi
    local export_line='export PATH="$HOME/.local/bin:$PATH" # Skydyve'
    local updated=()
    for profile in "$HOME/.bashrc" "$HOME/.zshrc"; do
      if [[ -f "$profile" ]]; then
        if ! grep -qF '# Skydyve' "$profile" && ! grep -qF '$HOME/.local/bin' "$profile"; then
          printf '\n%s\n' "$export_line" >> "$profile"
          updated+=("$profile")
        fi
      fi
    done
    if [[ "${#updated[@]}" -eq 0 ]]; then
      local fallback="$HOME/.profile"
      touch "$fallback"
      if ! grep -qF '# Skydyve' "$fallback" && ! grep -qF '$HOME/.local/bin' "$fallback"; then
        printf '\n%s\n' "$export_line" >> "$fallback"
        updated+=("$fallback")
      fi
    fi
    if [[ "${#updated[@]}" -gt 0 ]]; then
      echo "skydyve installer: added ~/.local/bin to PATH in: ${updated[*]}"
    fi
  }

  confirm_install

  # Detect local checkout safely (empty/unset when executed via `curl | bash`)
  local SCRIPT_DIR=""
  if [[ -n "${BASH_SOURCE[0]:-}" && -f "${BASH_SOURCE[0]}" ]]; then
    SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  fi

  local APP_DIR=""
  if [[ "$DIR_OVERRIDE" -eq 0 && -n "$SCRIPT_DIR" && -f "$SCRIPT_DIR/skydyve/__main__.py" ]]; then
    APP_DIR="$SCRIPT_DIR"
  else
    mkdir -p "$(dirname "$INSTALL_DIR")"
    if command -v git >/dev/null 2>&1 || bootstrap_pkg git; then
      if [[ -d "$INSTALL_DIR/.git" ]]; then
        echo "skydyve installer: updating existing checkout in $INSTALL_DIR..."
        git -C "$INSTALL_DIR" fetch --depth 1 origin "$REF"
        git -C "$INSTALL_DIR" checkout -f FETCH_HEAD
      else
        echo "skydyve installer: cloning $REPO_URL ($REF) into $INSTALL_DIR..."
        git clone --depth 1 --branch "$REF" "$REPO_URL" "$INSTALL_DIR"
      fi
    elif command -v curl >/dev/null 2>&1 && command -v tar >/dev/null 2>&1; then
      fetch_tarball
    else
      echo "skydyve installer: git (or curl + tar) is required to download Skydyve." >&2
      exit 1
    fi
    APP_DIR="$INSTALL_DIR"
  fi

  bootstrap_pkg python3

  echo "skydyve installer: running Skydyve setup from $APP_DIR..."
  PYTHONPATH="$APP_DIR${PYTHONPATH:+:$PYTHONPATH}" python3 -m skydyve install "${PASS_ARGS[@]}"

  ensure_local_bin_on_path

  echo ""
  echo "Skydyve installed at: $HOME/.local/bin/skydyve"
  echo "Verify anytime with: skydyve status"
}

main "$@"
