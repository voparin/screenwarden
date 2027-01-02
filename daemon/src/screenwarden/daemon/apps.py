"""Which apps a user has running: their names, and nothing about what happens in them.

The desktop puts every app it starts into a control group of its own, named after
the app, so this needs no help from the user's session. Whether the app is in front
is not known, and neither are the websites open in a browser.
"""
import logging
import pwd
import re
from dataclasses import dataclass, field
from itertools import islice
from pathlib import Path

logger = logging.getLogger(__name__)

CGROUPS = Path("/sys/fs/cgroup")
# Only places the child cannot write to: this runs as root
DESKTOP_FILES = [Path(p) for p in (
    "/usr/local/share/applications",
    "/usr/share/applications",
    "/var/lib/snapd/desktop/applications",
    "/var/lib/flatpak/exports/share/applications",
)]
# What starts with every desktop, like our own tray icon
AUTOSTART_FILES = Path("/etc/xdg/autostart")
# The child can create any number of groups, and name them anything
MAX_GROUPS = 5000
MAX_OWN_APPS = 20
MAX_NAME = 100
INCOMPLETE = "(Túl sok folyamat, a lista hiányos)"
# These start other programs, so they say nothing about which app it is
LAUNCHERS = {"env", "sh", "bash", "flatpak", "snap", "python3", "gjs", "pkexec", "sudo", "java", "wine"}


@dataclass
class Running:
    # Apps in the computer's menu, by their names there
    known: set[str] = field(default_factory=set)
    # What only the child's own files know. The child chooses these names.
    own: set[str] = field(default_factory=set)


@dataclass
class Entry:
    name: str
    hidden: bool
    program: str
    snap: str
    autostarted: bool = False


def app_id(unit: str) -> tuple[str, bool] | None:
    """The app a unit belongs to, and whether the user started it from the desktop."""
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
        # Much of what starts at login is part of the desktop
        return _unescape(match[1]), "@autostart" not in unit
    return None


def _unescape(name: str) -> str:
    return re.sub(r"(?:\\x[0-9a-f]{2})+", lambda m: bytes.fromhex(m[0].replace("\\x", "")).decode(errors="replace"), name)


def _clean(name: str) -> str:
    """The database takes no broken characters."""
    return "".join(c for c in name if c.isprintable()).strip()[:MAX_NAME]


def _read_entry(path: Path) -> Entry | None:
    try:
        text = path.read_text(errors="replace")
    except OSError:
        return None
    values = {}
    for line in text.partition("[Desktop Entry]")[2].splitlines():
        if line.startswith("["):
            break
        key, _, value = line.partition("=")
        values.setdefault(key.strip(), value.strip())
    program = values.get("Exec", "").split(" ")[0].strip('"').rpartition("/")[2]
    return Entry(
        name=_clean(values.get("Name[hu]") or values.get("Name") or path.stem) or path.stem,
        hidden=values.get("NoDisplay") == "true" or values.get("Hidden") == "true",
        program="" if program in LAUNCHERS else program,
        snap=values.get("X-SnapInstanceName", ""),
    )


_menu_state = None
_menu_entries: dict[str, Entry] = {}


def _menu() -> dict[str, Entry]:
    """The apps installed for everyone. Read again only when one comes or goes."""
    global _menu_state, _menu_entries
    state = []
    for directory in [*DESKTOP_FILES, AUTOSTART_FILES]:
        try:
            state.append((directory, directory.stat().st_mtime_ns))
        except OSError:
            continue
    if state != _menu_state:
        entries = {}
        for directory, _ in state:
            for path in directory.glob("*.desktop"):
                if directory == AUTOSTART_FILES:
                    entry = entries.setdefault(path.stem, Entry(path.stem, hidden=True, program="", snap=""))
                    entry.autostarted = True
                elif path.stem not in entries and (entry := _read_entry(path)):
                    entries[path.stem] = entry
        _menu_state, _menu_entries = state, entries
    return _menu_entries


def _name_in_menu(app: str, menu: dict[str, Entry]) -> tuple[str | None, bool]:
    """Its name, and whether the menu knows this app at all."""
    entry = menu.get(app)
    if entry and not entry.hidden:
        return entry.name, True
    visible = [(i, e) for i, e in sorted(menu.items()) if not e.hidden]
    if entry and entry.program:
        # Chrome has a second, hidden entry, and runs under that name
        for _, other in visible:
            if other.program == entry.program:
                return other.name, True
    snap, underscore, _ = app.partition("_")
    if underscore:
        # The entry of a snap need not be named after the command that runs
        for other_id, other in visible:
            if other.snap == snap or other_id.startswith(f"{snap}_"):
                return other.name, True
    return None, entry is not None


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


def running_apps(username: str) -> Running:
    running = Running()
    menu = _menu()
    try:
        groups = list(islice(_groups(pwd.getpwnam(username).pw_uid), MAX_GROUPS + 1))
    except (OSError, KeyError):
        return running  # not logged in to a desktop
    incomplete = len(groups) > MAX_GROUPS
    for group in groups:
        app = app_id(group.name)
        if not app or not _in_use(group):
            continue
        identifier, started = app
        if "@autostart" in group.name and identifier in menu and menu[identifier].autostarted:
            continue  # part of the desktop, and not what the child opened
        name, known = _name_in_menu(identifier, menu)
        if name:
            running.known.add(name)
        elif started and not known and (name := _clean(identifier)):
            if len(running.own) < MAX_OWN_APPS:
                running.own.add(name)
            elif name not in running.own:
                incomplete = True
    if incomplete:
        logger.warning("%s runs too many things to list them all", username)
        running.known.add(INCOMPLETE)
    return running
