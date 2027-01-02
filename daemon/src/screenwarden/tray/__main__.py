"""The tray icon. Only shows; closing it changes nothing about the limits.

Runs in the desktop session with the system's Python, which has the GTK
bindings, so nothing here may import the rest of the package's dependencies.
"""
import fcntl
import os
import pwd
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from view import View, build_view, read_statuses  # noqa: E402

import gi  # noqa: E402

gi.require_version("Gtk", "3.0")
gi.require_version("AyatanaAppIndicator3", "0.1")
from gi.repository import AyatanaAppIndicator3 as Indicator  # noqa: E402
from gi.repository import GLib, Gtk  # noqa: E402

STATUS_DIR = Path("/run/screenwarden/users")
ICONS = Path(__file__).resolve().parent / "icons"
REFRESH_SECONDS = 10
# The top bar misses a label that is set while the icon is still being added
LABEL_AGAIN_MS = (1500, 5000)


def open_page(url: str):
    command = ["xdg-open", url]
    if shutil.which("systemd-run"):
        # In a scope of its own: a browser started here must not end with the icon,
        # nor keep the icon's unit from starting again
        command = ["systemd-run", "--user", "--scope", "--quiet", "--collect", *command]
    subprocess.Popen(command)


class Tray:
    def __init__(self, status_dir: Path):
        self._dir = status_dir
        self._me = pwd.getpwuid(os.getuid()).pw_name
        self._shown: View | None = None
        self._indicator = Indicator.Indicator.new(
            "screenwarden", str(ICONS / "ok.svg"), Indicator.IndicatorCategory.APPLICATION_STATUS
        )
        self._indicator.set_title("ScreenWarden")
        self._indicator.set_menu(self._menu(View("ok", "")))

    def refresh(self) -> bool:
        view = build_view(read_statuses(self._dir, self._me), self._me)
        # Rebuilding the menu would close it while someone reads it
        if view != self._shown:
            self._shown = view
            was_hidden = self._indicator.get_status() == Indicator.IndicatorStatus.PASSIVE
            if view is None:
                self._indicator.set_status(Indicator.IndicatorStatus.PASSIVE)
            else:
                self._indicator.set_icon_full(str(ICONS / f"{view.icon}.svg"), view.lines[0].strip())
                self._indicator.set_label(view.label, "00:00")
                self._indicator.set_menu(self._menu(view))
                self._indicator.set_status(Indicator.IndicatorStatus.ACTIVE)
                if was_hidden:
                    for delay in LABEL_AGAIN_MS:
                        GLib.timeout_add(delay, self._send_label_again)
        return True  # keeps the timer running

    def _send_label_again(self) -> bool:
        if self._shown:
            self._indicator.set_label("", "00:00")
            # On its own: set together, only the last one is sent, and the bar
            # ignores a label equal to the one it has
            GLib.timeout_add(500, self._restore_label)
        return False  # once

    def _restore_label(self) -> bool:
        if self._shown:
            self._indicator.set_label(self._shown.label, "00:00")
        return False

    def _menu(self, view: View) -> Gtk.Menu:
        menu = Gtk.Menu()
        for line in view.lines:
            item = Gtk.MenuItem(label=line)
            item.set_sensitive(False)
            menu.append(item)
        if view.parent_page:
            menu.append(Gtk.SeparatorMenuItem())
            item = Gtk.MenuItem(label="Szülői oldal megnyitása")
            item.connect("activate", lambda _: open_page(view.parent_page))
            menu.append(item)
            if view.newer_version:
                item = Gtk.MenuItem(label=f"Új verzió: {view.newer_version} (frissítés a szülői oldalon)")
                item.connect("activate", lambda _: open_page(view.parent_page))
                menu.append(item)
        if view.version:
            menu.append(Gtk.SeparatorMenuItem())
            item = Gtk.MenuItem(label=f"Verzió: {view.version}")
            item.set_sensitive(False)
            menu.append(item)
        menu.show_all()
        return menu


def only_one():
    """Keeps a second icon away. Returns the lock, held until this process ends."""
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    if not runtime_dir:
        return None  # nowhere private to keep it; two icons are better than none
    try:
        lock = open(Path(runtime_dir) / "screenwarden-tray.lock", "w")
    except OSError:
        return None
    # After a quick logout and login the previous one may still be stopping
    for _ in range(15):
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return lock
        except BlockingIOError:
            time.sleep(1)
    sys.exit("The icon is already running")


def main():
    if not Gtk.init_check(None)[0]:
        sys.exit("No desktop to show the icon on")
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    tray = Tray(Path(os.environ.get("SCREENWARDEN_STATUS_DIR", STATUS_DIR)))
    tray.refresh()
    if "--check" in sys.argv:  # for the installer's test
        print(tray._shown)
        return
    lock = only_one()  # noqa: F841
    GLib.timeout_add_seconds(REFRESH_SECONDS, tray.refresh)
    Gtk.main()


main()
