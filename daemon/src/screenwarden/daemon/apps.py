"""Which apps a user has running: their names, and nothing about what happens in them.

The desktop puts every app it starts into a control group of its own, named after
the app, so this needs no help from the user's session. Whether the app is in front
is not known, and neither are the websites open in a browser.
"""
import pwd
import re
from itertools import islice
from pathlib import Path

CGROUPS = Path("/sys/fs/cgroup")
# Only places the child cannot write to: this runs as root
DESKTOP_FILES = [Path(p) for p in (
    "/usr/local/share/applications",
    "/usr/share/applications",
    "/var/lib/snapd/desktop/applications",
    "/var/lib/flatpak/exports/share/applications",
)]
# The child can create any number of groups
MAX_GROUPS = 1000
MAX_APPS = 100
MAX_NAME = 100


def app_id(unit: str) -> tuple[str, bool] | None:
    """The app a unit belongs to, and whether the user started it from the desktop."""
    if "@autostart" in unit:
        return None
    if unit == "gnome-terminal-server.service":
        return "org.gnome.Terminal", False
    # snap.firefox.firefox-<uuid>.scope, or with a dot before the uuid
    if match := re.fullmatch(r"snap\.([^.]+)\.(.+?)[-.][0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\.scope", unit):
        return f"{match[1]}_{match[2]}", False
    # dbus-:1.2-org.gnome.Nautilus@0.service
    if match := re.fullmatch(r"dbus-:[\d.]+-(.+)@\d+\.service", unit):
        return _unescape(match[1]), False
    # app-gnome-org.gnome.Calculator-1234.scope; a dash in the name itself is escaped
    if match := re.fullmatch(r"app-(?:[^-]+-)?([^-]+)-[^-]+\.scope", unit):
        return _unescape(match[1]), True
    if match := re.fullmatch(r"app-(?:[^-]+-)?([^-@]+)(?:@[^@]*)?\.service", unit):
        return _unescape(match[1]), True
    return None


def _unescape(name: str) -> str:
    return re.sub(r"(?:\\x[0-9a-f]{2})+", lambda m: bytes.fromhex(m[0].replace("\\x", "")).decode(errors="replace"), name)


def app_name(app: str, started: bool) -> str | None:
    """Its name in the menu, or None for what is not an app to the user."""
    if "/" in app or "\0" in app:
        return None
    for directory in DESKTOP_FILES:
        try:
            text = (directory / f"{app}.desktop").read_text(errors="replace")
        except OSError:
            continue
        entry = {}
        for line in text.partition("[Desktop Entry]")[2].splitlines():
            if line.startswith("["):
                break
            key, _, value = line.partition("=")
            entry.setdefault(key.strip(), value.strip())
        if entry.get("NoDisplay") == "true":
            return None
        return (entry.get("Name[hu]") or entry.get("Name") or app)[:MAX_NAME]
    # Installed by the user alone. Of the rest, most are parts of the desktop.
    return app[:MAX_NAME] if started else None


def _in_use(group: Path) -> bool:
    try:
        return "populated 1" in (group / "cgroup.events").read_text()
    except OSError:
        return False  # it just ended


def _groups(uid: int):
    top = CGROUPS / f"user.slice/user-{uid}.slice/user@{uid}.service/app.slice"
    for group in top.iterdir():
        yield group
        if group.name.endswith(".slice"):
            try:
                yield from group.iterdir()
            except OSError:
                continue


def running_apps(username: str) -> set[str]:
    names = set()
    try:
        for group in islice(_groups(pwd.getpwnam(username).pw_uid), MAX_GROUPS):
            app = app_id(group.name)
            if app and _in_use(group) and (name := app_name(*app)):
                names.add(name)
    except (OSError, KeyError):
        pass  # not logged in to a desktop
    return set(sorted(names)[:MAX_APPS])
