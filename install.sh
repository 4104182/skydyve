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
  local PLAIN=0
  local JSON_OUT=0
  local NO_MODIFY_PATH=0
  local PASS_ARGS=()

  usage() {
    cat <<'EOF'
Skydyve one-line installer

Supports both remote one-line installation (curl | bash) and local checkouts,
with a full-screen mouse-interactive TUI for humans and -y / --non-interactive
for agents.

Usage:
  curl -fsSL https://raw.githubusercontent.com/MO3-Labs/skydyve/main/install.sh | bash
  curl -fsSL https://raw.githubusercontent.com/MO3-Labs/skydyve/main/install.sh | bash -s -- -y
  ./install.sh [options]

Options:
  -y, --yes           Skip confirmation prompts (agent-friendly)
  --non-interactive   Never prompt for sudo password or GUI pairing (uses sudo -n)
  --plain             Disable the full-screen TUI and print plain output
  --json-out          Print full JSON result instead of the TUI
  --dir <path>        Install checkout directory (remote install only)
  --repo <url>        Git repository URL (default: https://github.com/MO3-Labs/skydyve.git)
  --ref <branch|tag>  Git branch or tag (default: main)
  --no-deps           Check dependencies only; do not auto-install missing packages
  --no-ocr-deps       Do not auto-install optional tesseract-ocr when missing
  --no-workspace-deps Do not auto-install optional Xvfb/Openbox background workspace packages
  --no-voice-deps     Do not auto-install missing voice packages, local Piper TTS, neural edge-tts, or local STT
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
      --plain)
        PLAIN=1
        PASS_ARGS+=("--plain")
        shift
        ;;
      --json-out)
        JSON_OUT=1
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
      --no-ocr-deps|--no-workspace-deps|--no-voice-deps|--no-a11y|--no-pair|--no-skills|--no-uinput|--no-extension)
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
    echo "skydyve installer: installing missing prerequisite '$pkg' via $mgr..." >&2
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

  # Styling (TTY/color aware; respects NO_COLOR and --json-out)
  local USE_COLOR=0
  if [[ -z "${NO_COLOR:-}" && -t 2 && "$JSON_OUT" -eq 0 ]]; then
    USE_COLOR=1
  fi
  local C_RESET="" C_CYAN="" C_GREEN="" C_RED="" C_DIM="" C_BOLD=""
  if [[ "$USE_COLOR" -eq 1 ]]; then
    C_RESET=$'\033[0m'
    C_CYAN=$'\033[38;5;51m'
    C_GREEN=$'\033[38;5;49m'
    C_RED=$'\033[38;5;203m'
    C_DIM=$'\033[38;5;244m'
    C_BOLD=$'\033[1m'
  fi

  tui_step() {
    if [[ "$JSON_OUT" -eq 0 ]]; then
      printf '%s>%s %s\n' "$C_CYAN" "$C_RESET" "$1" >&2
    fi
  }
  tui_err() { printf '%s!%s %s\n' "$C_RED" "$C_RESET" "$1" >&2; }

  fetch_tarball() {
    local base_url="${REPO_URL%.git}"
    local archive_url="${base_url}/archive/refs/heads/${REF}.tar.gz"
    local tmp_tar
    tmp_tar="$(mktemp /tmp/skydyve-src.XXXXXX.tar.gz)"
    trap 'rm -f "${tmp_tar:-}"' RETURN
    tui_step "Downloading archive from $archive_url..."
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
    if [[ "${#updated[@]}" -gt 0 && "$JSON_OUT" -eq 0 ]]; then
      printf '%s>%s Added ~/.local/bin to PATH in: %s\n' "$C_CYAN" "$C_RESET" "${updated[*]}" >&2
    fi
  }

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
        tui_step "Updating existing checkout in $INSTALL_DIR ($REF)..."
        if ! git -C "$INSTALL_DIR" fetch --depth 1 origin "$REF"; then
          tui_err "Could not fetch $REPO_URL ($REF). If the repo is private, check 'gh auth status' or use --repo with SSH."
          exit 1
        fi
        git -C "$INSTALL_DIR" checkout -B "$REF" FETCH_HEAD >/dev/null
      else
        tui_step "Cloning $REPO_URL ($REF) into $INSTALL_DIR..."
        if ! git clone --depth 1 --branch "$REF" "$REPO_URL" "$INSTALL_DIR"; then
          tui_err "Could not clone $REPO_URL ($REF). If the repo is private, check 'gh auth status' or use --repo with SSH."
          exit 1
        fi
      fi
    elif command -v curl >/dev/null 2>&1 && command -v tar >/dev/null 2>&1; then
      fetch_tarball
    else
      tui_err "git (or curl + tar) is required to download Skydyve."
      exit 1
    fi
    APP_DIR="$INSTALL_DIR"
  fi

  bootstrap_pkg python3

  local GLOBAL_FLAGS=()
  if [[ "$JSON_OUT" -eq 1 ]]; then
    GLOBAL_FLAGS+=("--json-out")
  fi

  tui_step "Launching Skydyve setup from $APP_DIR..."
  PYTHONPATH="$APP_DIR${PYTHONPATH:+:$PYTHONPATH}" python3 -m skydyve "${GLOBAL_FLAGS[@]}" install "${PASS_ARGS[@]}"

  ensure_local_bin_on_path

  # Restart running daemon cleanly so upgraded code takes effect immediately.
  if [[ -x "$HOME/.local/bin/skydyve" && "$NON_INTERACTIVE" -eq 0 && "$JSON_OUT" -eq 0 ]]; then
    if "$HOME/.local/bin/skydyve" restart >/dev/null 2>&1; then
      printf '%s+%s Daemon restarted with latest build.\n' "$C_GREEN" "$C_RESET" >&2
    fi
  fi
}

main "$@"
