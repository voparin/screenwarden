#!/usr/bin/env bash
# screenwarden install/update/uninstall script
# Usage (the parent page shows the first line with a fresh code):
#   Install and connect: curl -fsSL https://screenwarden-cloud.onrender.com/install.sh | sudo bash -s -- SW-XXXXXX
#   Update:              curl -fsSL https://screenwarden-cloud.onrender.com/install.sh | sudo bash
#   Uninstall:           curl -fsSL https://screenwarden-cloud.onrender.com/install.sh | sudo bash -s -- --uninstall
#
# cloud/src/cloud/web/install.sh is a copy of scripts/get-screenwarden.sh; a test
# keeps the two the same.
#
# Installs into its own virtualenv, because current distros don't allow pip to
# install into the system Python (PEP 668).

set -euo pipefail

VENV=/opt/screenwarden
BIN_DIR=/usr/local/bin
CONFIG=/etc/screenwarden/config.yaml
UNIT=/etc/systemd/system/screenwarden.service
HOLD=/run/screenwarden/no-update
# Other package managers may be busy, such as Ubuntu's automatic updates
APT_OPTIONS=(-q -o DPkg::Lock::Timeout=120)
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

# An update from the parent page may be under way. What is installed by hand wins.
stop_update() {
  local proven=yes
  # On its own: "disable --now" stops nothing once the unit file is gone
  systemctl stop screenwarden-update 2>/dev/null || true
  if grep -qE '"phase": "(check|go back)"' /var/lib/screenwarden/update-request.json 2>/dev/null; then
    proven=
  fi
  rm -rf "$VENV".{new,broken}
  if [[ -e "$VENV" && -n "$proven" ]]; then
    rm -rf "$VENV.old"
  elif [[ -e "$VENV.old" ]]; then
    # Back to the version that is known to work, in case this installs nothing
    [[ ! -e "$VENV" ]] || mv "$VENV" "$VENV.broken"
    mv "$VENV.old" "$VENV"
    rm -rf "$VENV.broken"
    systemctl try-restart screenwarden 2>/dev/null || true
  fi
  # Last, because it tells whether to go back: this may be interrupted and run again
  rm -f /var/lib/screenwarden/update-request.json
  # Whatever went wrong before, this installation is a new start
  rm -f /var/lib/screenwarden/update-result.json
  systemctl disable screenwarden-update 2>/dev/null || true
  rm -f /etc/systemd/system/screenwarden-update.service
}

# From here on neither the service nor the updater changes what this script does
keep_updates_away() {
  mkdir -p /run/screenwarden
  touch "$HOLD"
  trap 'rm -f "$HOLD"' EXIT
  stop_update
  # Nobody else may even read it: that is enough to lock it
  ( umask 077; : >>/run/screenwarden/update.lock )
  exec 9>/run/screenwarden/update.lock
  until flock -w 2 9; do stop_update; done
}

uninstall() {
  log "Uninstalling screenwarden..."
  keep_updates_away
  systemctl disable --now screenwarden 2>/dev/null || true
  stop_update  # in case the service was just starting one
  pkill -f "^/usr/bin/python3 -I $VENV/lib/.*/tray/__main__\.py" || true
  remove_system_package

  local name
  for name in screenwarden screenwarden-daemon; do
    if [[ "$(readlink "$BIN_DIR/$name" || true)" == "$VENV/bin/$name" ]]; then
      rm -f "$BIN_DIR/$name"
    fi
  done
  rm -rf "$VENV" /etc/screenwarden /var/lib/screenwarden /run/screenwarden
  rm -f "$UNIT" /etc/xdg/autostart/screenwarden-tray.desktop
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
    apt-get "${APT_OPTIONS[@]}" update </dev/null
    apt-get "${APT_OPTIONS[@]}" install -y python3-venv </dev/null
  fi
}

install_package() {
  # Also rebuilds a venv broken by a distro upgrade that replaced Python
  if ! "$VENV/bin/python" -m pip --version &>/dev/null; then
    log "Creating $VENV..."
    python3 -m venv --clear "$VENV"
  fi
  log "Downloading screenwarden..."
  "$VENV/bin/python" -m pip install --disable-pip-version-check --upgrade "$PACKAGE"
  remove_system_package
  mkdir -p "$BIN_DIR"
  ln -sf "$VENV/bin/screenwarden" "$VENV/bin/screenwarden-daemon" "$BIN_DIR/"
  log "Installed version $("$VENV/bin/python" -c 'from importlib.metadata import version; print(version("screenwarden"))')."
}

has_terminal() { { : </dev/tty; } 2>/dev/null; }

# The tray icon needs GTK bindings for the system Python. Optional: limits work without it.
install_tray_packages() {
  compgen -G "/usr/share/xsessions/*" >/dev/null || compgen -G "/usr/share/wayland-sessions/*" >/dev/null || return 0
  /usr/bin/python3 -c 'import gi; gi.require_version("AyatanaAppIndicator3", "0.1")' &>/dev/null && return 0
  if command -v apt-get &>/dev/null; then
    log "Installing what the tray icon needs. This can take a minute or two..."
    apt-get "${APT_OPTIONS[@]}" update </dev/null || true
    DEBIAN_FRONTEND=noninteractive apt-get "${APT_OPTIONS[@]}" install -y --no-install-recommends \
      python3-gi gir1.2-gtk-3.0 gir1.2-ayatanaappindicator3-0.1 </dev/null && return 0
  fi
  log "No tray icon: could not install it here. Everything else works without it."
}

# Sets CHILD when there are several accounts to choose from. With one, or with
# a child already set up, "screenwarden install" needs no help.
CHILD=
choose_child() {
  [[ ! -f "$CONFIG" ]] || return 0
  local names i reply
  mapfile -t names < <("$VENV/bin/screenwarden" children)
  (( ${#names[@]} > 1 )) || return 0
  has_terminal || err "Several accounts could be the child's: ${names[*]}. Run in a terminal to choose."

  log "Whose screen time should be limited?"
  for i in "${!names[@]}"; do
    echo "  $((i + 1))) ${names[i]}"
  done
  # stdin is this script when piped from curl, so ask on the terminal. The read
  # has to come from this shell: when piped, sudo starts it in the background
  # of its terminal, where a child process doing it would stay stopped.
  while true; do
    read -rp "[screenwarden] Number (1-${#names[@]}): " reply </dev/tty || err "No answer."
    if [[ "$reply" =~ ^[1-9][0-9]?$ ]] && (( reply <= ${#names[@]} )); then
      CHILD="${names[reply - 1]}"
      return 0
    fi
  done
}

main() {
  [[ "$(id -u)" -eq 0 ]] || err "This script must be run as root. Use: sudo bash"
  # Only a path given on purpose: a file here that happens to have the package's
  # name must not replace it
  if [[ -n "${SCREENWARDEN_PACKAGE:-}" && -f "$PACKAGE" ]]; then
    PACKAGE="$(realpath "$PACKAGE")"
  fi
  # Python looks for modules in the current directory first, which may be one
  # where the child can put files
  cd /
  local code="${1:-}"
  if [[ "$code" == "--uninstall" ]]; then
    uninstall
    return
  fi
  [[ -z "$code" || "$code" =~ ^SW-[A-Z0-9]+$ ]] || err "'$code' is not a pairing code. It looks like SW-ABC123."

  log "Checking Python..."
  check_python
  keep_updates_away
  install_package
  install_tray_packages
  choose_child

  local options=()
  [[ -z "$code" ]] || options+=("$code")
  [[ -z "$CHILD" ]] || options+=(--child "$CHILD")
  "$VENV/bin/screenwarden" install ${options[@]+"${options[@]}"} </dev/null
}

# Runs only once the whole script has been read from the pipe
main "$@"
