#!/usr/bin/env bash
set -euo pipefail

REPO_URL="https://github.com/MO3-Labs/skylin.git"
REF="main"
INSTALL_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/skylin/app"
DIR_OVERRIDE=0
NO_DEPS=0
NO_MODIFY_PATH=0
PASS_ARGS=()

usage() {
  cat <<'EOF'
SkyLin single-flow installer

Checks and installs missing prerequisites (python3, git, OS desktop packages,
optional OCR), installs ~/.local/bin/skylin, adds global SKILL.md files, wires
up detected AI agents over MCP, enables silent session accessibility, and pairs
the Wayland portal once.

Usage:
  ./install.sh [options]

Options:
  --dir <path>        Install checkout directory (remote install only)
  --repo <url>        Git repository URL (default: https://github.com/MO3-Labs/skylin.git)
  --ref <branch|tag>  Git branch or tag (default: main)
  --no-deps           Check dependencies only; do not auto-install missing packages
  --no-ocr-deps       Do not auto-install optional tesseract-ocr when missing
  --no-a11y           Skip session-wide accessibility setup
  --no-pair           Skip interactive Wayland portal pairing
  --no-skills         Skip installing global SKILL.md files
  -a, --agent <name>  Configure specific agent(s) only (repeatable)
  --no-modify-path    Do not append ~/.local/bin to shell profile files
  -h, --help          Show this help text
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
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
    --no-ocr-deps|--no-a11y|--no-pair|--no-skills)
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
      echo "skylin installer: unknown option: $1" >&2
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
    echo "skylin installer: missing required command '$pkg' (and --no-deps was set)." >&2
    exit 1
  fi
  local mgr
  mgr="$(detect_pkg_mgr)"
  if [[ -z "$mgr" ]]; then
    echo "skylin installer: '$pkg' is missing and no supported package manager (apt-get, dnf, pacman) was found." >&2
    exit 1
  fi
  local sudo_cmd=()
  if [[ "$(id -u)" -ne 0 ]]; then
    sudo_cmd=(sudo)
  fi
  echo "skylin installer: installing missing prerequisite '$pkg' via $mgr..."
  case "$mgr" in
    apt-get)
      "${sudo_cmd[@]}" apt-get update
      "${sudo_cmd[@]}" apt-get install -y "$pkg"
      ;;
    dnf)
      "${sudo_cmd[@]}" dnf install -y "$pkg"
      ;;
    pacman)
      "${sudo_cmd[@]}" pacman -S --noconfirm --needed "$pkg"
      ;;
  esac
}

ensure_local_bin_on_path() {
  if [[ "$NO_MODIFY_PATH" -eq 1 ]]; then
    return 0
  fi
  local local_bin="$HOME/.local/bin"
  if [[ ":$PATH:" == *":$local_bin:"* ]]; then
    return 0
  fi
  local export_line='export PATH="$HOME/.local/bin:$PATH" # SkyLin'
  local updated=()
  for profile in "$HOME/.bashrc" "$HOME/.zshrc"; do
    if [[ -f "$profile" ]]; then
      if ! grep -qF '# SkyLin' "$profile" && ! grep -qF '$HOME/.local/bin' "$profile"; then
        printf '\n%s\n' "$export_line" >> "$profile"
        updated+=("$profile")
      fi
    fi
  done
  if [[ "${#updated[@]}" -eq 0 ]]; then
    local fallback="$HOME/.profile"
    touch "$fallback"
    if ! grep -qF '# SkyLin' "$fallback" && ! grep -qF '$HOME/.local/bin' "$fallback"; then
      printf '\n%s\n' "$export_line" >> "$fallback"
      updated+=("$fallback")
    fi
  fi
  if [[ "${#updated[@]}" -gt 0 ]]; then
    echo "skylin installer: added ~/.local/bin to PATH in: ${updated[*]}"
  fi
}

# Resolve script directory safely even when invoked via stdin (e.g., curl | bash)
SCRIPT_DIR=""
if [[ -n "${BASH_SOURCE[0]:-}" && -f "${BASH_SOURCE[0]}" ]]; then
  SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
fi

if [[ "$DIR_OVERRIDE" -eq 0 && -n "$SCRIPT_DIR" && -f "$SCRIPT_DIR/skylin/__main__.py" ]]; then
  APP_DIR="$SCRIPT_DIR"
else
  bootstrap_pkg git
  mkdir -p "$(dirname "$INSTALL_DIR")"
  if [[ -d "$INSTALL_DIR/.git" ]]; then
    echo "skylin installer: updating existing checkout in $INSTALL_DIR..."
    git -C "$INSTALL_DIR" fetch --depth 1 origin "$REF"
    git -C "$INSTALL_DIR" checkout -f FETCH_HEAD
  else
    echo "skylin installer: cloning $REPO_URL ($REF) into $INSTALL_DIR..."
    git clone --depth 1 --branch "$REF" "$REPO_URL" "$INSTALL_DIR"
  fi
  APP_DIR="$INSTALL_DIR"
fi

bootstrap_pkg python3

echo "skylin installer: running SkyLin setup from $APP_DIR..."
PYTHONPATH="$APP_DIR${PYTHONPATH:+:$PYTHONPATH}" python3 -m skylin install "${PASS_ARGS[@]}"

ensure_local_bin_on_path

echo ""
echo "SkyLin installed at: $HOME/.local/bin/skylin"
echo "Verify anytime with: skylin status"
