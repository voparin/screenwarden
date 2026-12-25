#!/usr/bin/env bash
# screenwarden install/update/uninstall script
# Usage:
#   Install/update: curl -fsSL https://raw.githubusercontent.com/voparin/screenwarden/main/scripts/get-screenwarden.sh | sudo bash
#   Uninstall:      curl -fsSL https://raw.githubusercontent.com/voparin/screenwarden/main/scripts/get-screenwarden.sh | sudo bash -s -- --uninstall
#
# Installs into its own virtualenv, because current distros don't allow pip to
# install into the system Python (PEP 668).

set -euo pipefail

VENV=/opt/screenwarden
BIN_DIR=/usr/local/bin
CONFIG=/etc/screenwarden/config.yaml
UNIT=/etc/systemd/system/screenwarden.service
# What pip installs; can point to a local wheel for testing
PACKAGE="${SCREENWARDEN_PACKAGE:-screenwarden}"

log() { echo "[screenwarden] $*"; }
err() { echo "[screenwarden] ERROR: $*" >&2; exit 1; }

# Older versions of this script installed into the system Python
remove_system_package() {
  python3 -m pip show screenwarden &>/dev/null || return 0
  log "Removing the old system-wide package..."
  python3 -m pip uninstall -y screenwarden 2>/dev/null \
    || python3 -m pip uninstall -y --break-system-packages screenwarden \
    || log "Could not remove it. Remove it by hand: pip uninstall screenwarden"
}

uninstall() {
  log "Uninstalling screenwarden..."
  systemctl disable --now screenwarden 2>/dev/null || true
  remove_system_package

  local name
  for name in screenwarden screenwarden-daemon; do
    if [[ "$(readlink "$BIN_DIR/$name" || true)" == "$VENV/bin/$name" ]]; then
      rm -f "$BIN_DIR/$name"
    fi
  done
  rm -rf "$VENV" /etc/screenwarden /var/lib/screenwarden
  rm -f "$UNIT"
  systemctl daemon-reload
  log "screenwarden has been uninstalled."
}

check_python() {
  command -v python3 &>/dev/null \
    || err "Python 3 is not installed. Install it first: sudo apt install python3 (Debian/Ubuntu) or sudo dnf install python3 (Fedora)"
  python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' \
    || err "Python 3.11+ is required (found $(python3 -V)). Upgrade Python first."

  # Debian and Ubuntu ship the venv module separately
  if ! python3 -c 'import ensurepip' &>/dev/null; then
    command -v apt-get &>/dev/null || err "Python's venv module is missing. Install it first."
    log "Installing python3-venv..."
    apt-get update -qq
    apt-get install -y python3-venv
  fi
}

install_package() {
  # Also rebuilds a venv broken by a distro upgrade that replaced Python
  if ! "$VENV/bin/python" -m pip --version &>/dev/null; then
    python3 -m venv --clear "$VENV"
  fi
  "$VENV/bin/python" -m pip install --quiet --upgrade "$PACKAGE"
  remove_system_package
  mkdir -p "$BIN_DIR"
  ln -sf "$VENV/bin/screenwarden" "$VENV/bin/screenwarden-daemon" "$BIN_DIR/"
  log "Installed version $("$VENV/bin/python" -c 'from importlib.metadata import version; print(version("screenwarden"))')."
}

main() {
  [[ "$(id -u)" -eq 0 ]] || err "This script must be run as root. Use: sudo bash"
  if [[ "${1:-}" == "--uninstall" ]]; then
    uninstall
    return
  fi

  check_python
  install_package

  if [[ -f "$CONFIG" && -f "$UNIT" ]]; then
    sed -i "s|^ExecStart=.*|ExecStart=$VENV/bin/screenwarden-daemon|" "$UNIT"
    systemctl daemon-reload
    systemctl restart screenwarden
    log "Updated. screenwarden is running."
  elif { : </dev/tty; } 2>/dev/null; then
    # stdin is this script when piped from curl, so ask on the terminal
    # When piped, sudo starts this shell in the background of its terminal and
    # brings it forward on the first read. That read has to come from the shell
    # itself: a child process doing it would stay stopped.
    local _
    read -rp "[screenwarden] Press Enter to start the setup: " _ </dev/tty
    PATH="$VENV/bin:$PATH" "$VENV/bin/screenwarden" install </dev/tty
  else
    err "No terminal to ask for the settings. Finish with: sudo $BIN_DIR/screenwarden install"
  fi
}

# Runs only once the whole script has been read from the pipe
main "$@"
