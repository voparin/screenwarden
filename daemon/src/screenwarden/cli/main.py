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

TRAY_UNIT = "screenwarden-tray.service"
TRAY_IMPORTS = 'import gi; gi.require_version("Gtk", "3.0"); gi.require_version("AyatanaAppIndicator3", "0.1")'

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


def _write(path: Path, text: str):
    """All of it or nothing: with a full disk the old one stays."""
    new = path.with_name(path.name + ".new")
    try:
        new.write_text(text)
        new.chmod(0o644)
        os.replace(new, path)
    finally:
        new.unlink(missing_ok=True)


def _start_service():
    _write(SERVICE_FILE, SYSTEMD_UNIT.format(exec_path=_daemon_path()))
    subprocess.run(["systemctl", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "enable", "--quiet", "screenwarden"], check=True)
    # Not "enable --now": that leaves a running daemon on the old settings
    subprocess.run(["systemctl", "restart", "screenwarden"], check=True)


def _install_tray() -> bool:
    """Starts the icon at every login. It shows nothing to users who are not involved."""
    if not TRAY_AUTOSTART.parent.is_dir():
        return False  # no desktop on this computer
    tray = Path(__file__).resolve().parent.parent / "tray"
    _write(TRAY_AUTOSTART, TRAY_DESKTOP_ENTRY.format(tray=tray / "__main__.py", icon=tray / "icons" / "ok.svg"))
    return True


def _desktop_users() -> set[str]:
    """Who is logged in to a desktop now."""
    users = set()
    listed = subprocess.run(["loginctl", "list-sessions", "--no-legend", "--no-pager"],
                            capture_output=True, text=True).stdout
    for line in listed.splitlines():
        shown = subprocess.run(
            ["loginctl", "show-session", line.split()[0], "-p", "Name", "-p", "Type", "-p", "Class", "-p", "State"],
            capture_output=True, text=True).stdout
        props = dict(p.split("=", 1) for p in shown.splitlines() if "=" in p)
        if (props.get("Type") in ("x11", "wayland") and props.get("Class") == "user"
                and props.get("State") != "closing"):
            users.add(props["Name"])
    return users


def _run_as(username: str, *command: str) -> subprocess.CompletedProcess:
    """Runs a command on the user's own session bus."""
    runtime_dir = f"/run/user/{pwd.getpwnam(username).pw_uid}"
    return subprocess.run(
        ["runuser", "-u", username, "--", "env", f"XDG_RUNTIME_DIR={runtime_dir}",
         f"DBUS_SESSION_BUS_ADDRESS=unix:path={runtime_dir}/bus", *command],
        capture_output=True, text=True, timeout=20)


def _start_tray(username: str) -> str | None:
    """Starts the icon in a desktop that is already open. Returns what went wrong."""
    program = str(Path(__file__).resolve().parent.parent / "tray" / "__main__.py")
    try:
        # The one from before an update still runs the old code
        subprocess.run(["pkill", "-u", username, "-f", r"^/usr/bin/python3 -I .*/screenwarden/tray/__main__\.py"])
        _run_as(username, "systemctl", "--user", "stop", TRAY_UNIT)
        # The user's service manager knows the display, this process does not
        started = _run_as(
            username, "systemd-run", "--user", "--quiet", "--collect", f"--unit={TRAY_UNIT}",
            "--property=PartOf=graphical-session.target",
            "/usr/bin/python3", "-I", program)
        time.sleep(2)
        if started.returncode != 0 or _run_as(username, "systemctl", "--user", "is-active", TRAY_UNIT).returncode != 0:
            return "it did not start now, log out and in again"
        if "org.kde.StatusNotifierWatcher" not in _run_as(username, "busctl", "--user", "--no-pager", "list").stdout:
            return ("this desktop shows no tray icons. Install gnome-shell-extension-appindicator, "
                    "turn on the AppIndicator extension, then log out and in again")
    except (KeyError, OSError, subprocess.TimeoutExpired) as e:
        return f"it did not start now ({e}), log out and in again"
    return None


def _start_trays(children: list[str]):
    try:
        ready = subprocess.run(["/usr/bin/python3", "-I", "-c", TRAY_IMPORTS],
                               capture_output=True, timeout=30).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        ready = False  # no system Python there, for example
    if not ready:
        print("[--] No tray icon: its packages are missing. Limits work without it.")
        return
    # Everyone else would see nothing
    for username in sorted(u for u in _desktop_users() if u in children or _is_admin(u)):
        problem = _start_tray(username)
        print(f"[--] Tray icon for {username}: {problem}" if problem else f"[ok] Tray icon started for {username}",
              flush=True)
    print("     Everyone else gets the tray icon at their next login.")


def _wait_for_status(since: float, paired: bool) -> dict | None:
    """The daemon's first status after `since`, with the cloud reached if paired."""
    status = None
    started = time.monotonic()
    next_note = 10
    while (waited := time.monotonic() - started) < START_TIMEOUT_SECONDS:
        if waited >= next_note:
            what = "the parent page's server, which may be waking up" if status else "the service"
            print(f"  waiting for {what} ({next_note} of at most {START_TIMEOUT_SECONDS} s)", flush=True)
            next_note += 10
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
    if not status.get("limits_work", True):
        print("[!!] The time used cannot be counted or saved. Is the disk full? See:")
        print("     sudo journalctl -u screenwarden")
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
        print("Connecting to the parent page, up to a minute if its server was asleep...", flush=True)
        try:
            _pair(raw, args.code)
        except RuntimeError as e:
            pairing_error = e

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    _write_config(raw)
    since = time.time()
    print("Starting the service...", flush=True)
    _start_service()
    # The service runs by now, and an update must not be taken back for an icon
    try:
        has_desktop = _install_tray()
    except OSError as e:
        has_desktop = False
        print(f"[--] No tray icon: {e}. Limits work without it.")
    paired = bool(raw["cloud"]["device_token"])
    print("Checking that everything works...", flush=True)
    ok = _report(_wait_for_status(since, paired), paired)
    if has_desktop:
        try:
            _start_trays(list(raw["users"]))
        except Exception as e:  # also program names that are not valid text
            print(f"[--] The tray icon did not start now: {e}. Log out and in again.")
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
