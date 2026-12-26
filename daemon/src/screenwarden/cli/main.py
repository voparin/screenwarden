import argparse
import getpass
import hashlib
import json
import os
import pwd
import shutil
import socket
import subprocess
import sys
import time
from importlib.metadata import version
from pathlib import Path

import yaml

CONFIG_DIR = Path("/etc/screenwarden")
CONFIG_FILE = CONFIG_DIR / "config.yaml"
DATA_DIR = Path("/var/lib/screenwarden")
SERVICE_FILE = Path("/etc/systemd/system/screenwarden.service")
TRAY_AUTOSTART = Path("/etc/xdg/autostart/screenwarden-tray.desktop")
STATUS_FILE = Path("/run/screenwarden/status.json")

SYSTEMD_UNIT = """\
[Unit]
Description=screenwarden parental control daemon
After=network.target

[Service]
Type=simple
ExecStart={exec_path}
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
"""

TRAY_DESKTOP_ENTRY = """\
[Desktop Entry]
Type=Application
Name=ScreenWarden
Comment=Shows the screen time left today
Exec=/usr/bin/python3 -I {tray}
Icon={icon}
NoDisplay=true
"""

DEFAULT_LIMITS = {"daily_limit_minutes": 120, "warning_minutes": 5, "grace_minutes": 5}
DEFAULT_API_URL = "https://screenwarden-cloud.onrender.com"

# How long the daemon gets to start and reach the cloud, which may be waking up
START_TIMEOUT_SECONDS = 60

ADMIN_GROUPS = {"sudo", "wheel", "admin"}


def _daemon_path() -> str:
    # Same environment as this command, which may be a venv outside root's PATH
    sibling = Path(sys.executable).with_name("screenwarden-daemon")
    if sibling.exists():
        return str(sibling)
    return shutil.which("screenwarden-daemon") or "/usr/bin/screenwarden-daemon"


def _is_admin(username: str) -> bool:
    groups = subprocess.run(["id", "-nG", username], capture_output=True, text=True).stdout.split()
    return username == os.environ.get("SUDO_USER") or bool(ADMIN_GROUPS & set(groups))


def _user_exists(username: str) -> bool:
    try:
        pwd.getpwnam(username)
    except KeyError:
        return False
    return True


def _child_candidates() -> list[str]:
    """People's accounts on this computer that are not an admin's."""
    return sorted(
        entry.pw_name
        for entry in pwd.getpwall()
        if 1000 <= entry.pw_uid < 60000
        and not entry.pw_shell.endswith(("/nologin", "/false"))
        and not _is_admin(entry.pw_name)
    )


def _require_root(command: str):
    if os.geteuid() != 0:
        sys.exit(f"Error: 'screenwarden {command}' must be run as root (use sudo)")


def _read_config() -> dict:
    if not CONFIG_FILE.exists():
        return {}
    with open(CONFIG_FILE) as f:
        return yaml.safe_load(f) or {}


def _write_config(raw: dict):
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    new = CONFIG_FILE.with_suffix(".new")
    # Holds the device token, so never readable by others, not even briefly
    fd = os.open(new, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        yaml.dump(raw, f, default_flow_style=False)
    os.replace(new, CONFIG_FILE)


def _choose_users(current: dict, child: str | None, replace_admin: bool) -> dict:
    """The users section to run with. Exits when only the parent can decide."""
    if child:
        if not _user_exists(child):
            sys.exit(f"Error: there is no user '{child}' on this computer.")
        return {child: current.get(child, DEFAULT_LIMITS)}

    wrong = [name for name in current if not _user_exists(name) or _is_admin(name)]
    if current and not (replace_admin and len(wrong) == len(current)):
        for name in wrong:
            print(f"Note: '{name}' is an admin account or does not exist. "
                  "To limit someone else: sudo screenwarden install --child NAME")
        return current

    candidates = _child_candidates()
    if not candidates:
        sys.exit("Error: every account on this computer is an admin's. "
                 "Create a normal account for the child, then run this again.")
    if len(candidates) > 1:
        sys.exit("Error: there are several accounts: " + ", ".join(candidates)
                 + ".\nChoose one with: sudo screenwarden install [CODE] --child NAME")
    limits = next(iter(current.values()), DEFAULT_LIMITS)
    return {candidates[0]: limits}


def _pair(raw: dict, code: str):
    from screenwarden.daemon.cloud_sync import CloudSync

    cloud = raw["cloud"]
    cloud["device_token"] = CloudSync(cloud["api_url"], "").register(code, socket.gethostname())
    # Limits kept from an earlier pairing are not this one's
    (DATA_DIR / "cloud-limits.json").unlink(missing_ok=True)
    # Limits are set on the parent page from now on
    raw["dashboard"]["enabled"] = False


def _start_service():
    SERVICE_FILE.write_text(SYSTEMD_UNIT.format(exec_path=_daemon_path()))
    subprocess.run(["systemctl", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "enable", "--quiet", "screenwarden"], check=True)
    # Not "enable --now": that leaves a running daemon on the old settings
    subprocess.run(["systemctl", "restart", "screenwarden"], check=True)


def _install_tray():
    """Starts the icon at every login. It shows nothing to users who are not involved."""
    if not TRAY_AUTOSTART.parent.is_dir():
        return  # no desktop on this computer
    tray = Path(__file__).resolve().parent.parent / "tray"
    TRAY_AUTOSTART.write_text(TRAY_DESKTOP_ENTRY.format(tray=tray / "__main__.py", icon=tray / "icons" / "ok.svg"))
    TRAY_AUTOSTART.chmod(0o644)


def _wait_for_status(since: float, paired: bool) -> dict | None:
    """The daemon's first status after `since`, with the cloud reached if paired."""
    status = None
    deadline = time.monotonic() + START_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        try:
            found = json.loads(STATUS_FILE.read_text())
            if found["updated_at"] >= since:
                status = found
                if not paired or found["cloud_ok_at"]:
                    break
        except (OSError, ValueError):
            pass
        time.sleep(1)
    return status


def _report(status: dict | None, paired: bool) -> bool:
    """Says what works and what to do about the rest. True if all is well."""
    if status is None:
        print("[!!] The service did not start. See: sudo journalctl -u screenwarden")
        return False
    for name, user in status["users"].items():
        print(f"[ok] Watching {name}, limit {user['daily_limit_minutes']} minutes a day")
    if not paired:
        print("[!!] Not connected to the parent page yet. Get a code there with")
        print("     'Eszköz hozzáadása' and run the command it shows.")
        return False
    if not status["cloud_ok_at"]:
        print("[!!] The parent page's server did not answer yet. The limit works meanwhile,")
        print("     and the service keeps trying by itself.")
        return False
    print("[ok] Connected to the parent page")
    return True


def cmd_install(args):
    _require_root("install")
    raw = _read_config()
    raw.setdefault("cloud", {})
    raw["cloud"].setdefault("api_url", os.environ.get("SCREENWARDEN_API_URL", DEFAULT_API_URL))
    raw["cloud"].setdefault("device_token", "")
    # Off unless an earlier version already set it up with a password
    raw.setdefault("dashboard", {"enabled": False, "port": 8080, "password_hash": ""})
    raw["users"] = _choose_users(raw.get("users") or {}, args.child, replace_admin=bool(args.code))

    pairing_error = None
    if args.code:
        print("Connecting to the parent page...")
        try:
            _pair(raw, args.code)
        except RuntimeError as e:
            pairing_error = e

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    _write_config(raw)
    since = time.time()
    _start_service()
    _install_tray()
    paired = bool(raw["cloud"]["device_token"])
    ok = _report(_wait_for_status(since, paired), paired)
    if pairing_error:
        print(f"[!!] {pairing_error}")
        sys.exit(1)
    print("Done." if ok else "Installed, but not everything works yet: see the lines marked [!!].")


def cmd_children(args):
    print("\n".join(_child_candidates()))


def cmd_dashboard(args):
    _require_root("dashboard")
    raw = _read_config()
    if not raw:
        sys.exit("Error: run 'sudo screenwarden install' first.")
    dashboard = raw.setdefault("dashboard", {})
    if args.state == "on":
        print("Choose a new password for the parent's dashboard. Do not tell it to the child.")
        password = getpass.getpass("New dashboard password: ")
        if not password:
            sys.exit("Error: the password cannot be empty.")
        dashboard["password_hash"] = hashlib.sha256(password.encode()).hexdigest()
    dashboard["enabled"] = args.state == "on"
    _write_config(raw)
    subprocess.run(["systemctl", "restart", "screenwarden"], check=True)
    if args.state == "on":
        print(f"Dashboard: http://localhost:{dashboard.get('port', 8080)}")
    else:
        print("Dashboard turned off.")


def cmd_status(args):
    subprocess.run(["systemctl", "status", "screenwarden"])


def cmd_register(args):
    _require_root("register")
    if not CONFIG_FILE.exists():
        sys.exit(f"Error: config not found at {CONFIG_FILE}. Run 'sudo screenwarden install' first.")
    args.child = None
    cmd_install(args)


def main():
    parser = argparse.ArgumentParser(prog="screenwarden")
    parser.add_argument("--version", action="version", version=version("screenwarden"))
    sub = parser.add_subparsers(dest="command")

    install_parser = sub.add_parser("install", help="Set up or update the service, keeping its settings")
    install_parser.add_argument("code", nargs="?", help="Pairing code from the parent page (e.g. SW-ABC123)")
    install_parser.add_argument("--child", metavar="NAME", help="The account to limit")
    sub.add_parser("children", help="List the accounts that could be the child's")
    dashboard_parser = sub.add_parser("dashboard", help="Turn the local dashboard on or off")
    dashboard_parser.add_argument("state", choices=["on", "off"])
    sub.add_parser("status", help="Show service status")

    register_parser = sub.add_parser("register", help="Register this device with the cloud app")
    register_parser.add_argument("code", help="Pairing code from the screenwarden web app (e.g. SW-ABC123)")

    args = parser.parse_args()

    if args.command == "install":
        cmd_install(args)
    elif args.command == "children":
        cmd_children(args)
    elif args.command == "dashboard":
        cmd_dashboard(args)
    elif args.command == "status":
        cmd_status(args)
    elif args.command == "register":
        cmd_register(args)
    else:
        parser.print_help()
