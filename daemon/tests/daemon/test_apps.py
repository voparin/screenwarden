import os
import pwd

import pytest

from screenwarden.daemon import apps

UUID = "0f3e2d1c-aaaa-bbbb-cccc-0123456789ab"


@pytest.mark.parametrize("unit, expected", [
    ("app-gnome-org.gnome.Calculator-4321.scope", ("org.gnome.Calculator", True)),
    (r"app-gnome-google\x2dchrome-4321.scope", ("google-chrome", True)),
    ("app-flatpak-org.mozilla.Thunderbird-99.scope", ("org.mozilla.Thunderbird", True)),
    (r"app-gnome-j\xc3\xa1t\xc3\xa9k-1.scope", ("játék", True)),
    ("app-org.kde.kate@abc.service", ("org.kde.kate", True)),
    (f"snap.firefox.firefox-{UUID}.scope", ("firefox_firefox", False)),
    (f"snap.code.url-handler.{UUID}.scope", ("code_url-handler", False)),
    ("dbus-:1.2-org.gnome.Nautilus@0.service", ("org.gnome.Nautilus", False)),
    ("gnome-terminal-server.service", ("org.gnome.Terminal", False)),
    (r"app-screenwarden\x2dtray@autostart.service", ("screenwarden-tray", True)),
    ("vte-spawn-1234.scope", None),
    ("app-gnome.slice", None),
])
def test_app_id(unit, expected):
    assert apps.app_id(unit) == expected


def test_running_apps(tmp_path, monkeypatch):
    me = pwd.getpwuid(os.getuid())
    top = tmp_path / f"user.slice/user-{me.pw_uid}.slice/user@{me.pw_uid}.service/app.slice"
    files = tmp_path / "applications"
    files.mkdir()
    monkeypatch.setattr(apps, "CGROUPS", tmp_path)
    monkeypatch.setattr(apps, "DESKTOP_FILES", [tmp_path / "missing", files])
    monkeypatch.setattr(apps, "AUTOSTART_FILES", tmp_path / "autostart")
    (tmp_path / "autostart").mkdir()
    (tmp_path / "autostart/org.gnome.Software.desktop").write_text("[Desktop Entry]\nName=Software\n")
    (tmp_path / "autostart/screenwarden-tray.desktop").write_text("[Desktop Entry]\nName=Tray\nExec=/usr/games/steam\n")
    assert apps.running_apps(me.pw_name) == apps.Running()
    assert apps.running_apps("nobody-by-this-name") == apps.Running()

    def group(name, populated=1):
        (top / name).mkdir(parents=True)
        (top / name / "cgroup.events").write_text(f"populated {populated}\nfrozen 0\n")

    def desktop(name, text):
        (files / f"{name}.desktop").write_text(text)

    desktop("firefox_firefox", "[Desktop Entry]\nName=Firefox\n[Desktop Action new]\nName=New Window\n")
    desktop("org.gnome.Nautilus", "# x\n[Desktop Entry]\nName=Files\nName[hu]=Fájlok\n")
    desktop("helper", "[Desktop Entry]\nName=Helper\nNoDisplay=true\nExec=/usr/bin/env helper\n")
    desktop("other", "[Desktop Entry]\nName=Other\nExec=env other\n")
    desktop("closed", "[Desktop Entry]\nName=Closed\n")
    desktop("steam", "[Desktop Entry]\nName=Steam\nExec=/usr/games/steam %U\n")
    desktop("google-chrome", "[Desktop Entry]\nName=Google Chrome\nExec=/usr/bin/google-chrome-stable %U\n")
    desktop("com.google.Chrome", "[Desktop Entry]\nName=Chrome\nNoDisplay=true\nExec=/usr/bin/google-chrome-stable\n")
    desktop("game_game", "[Desktop Entry]\nName=The Game\nX-SnapInstanceName=game\n")
    group("app-gnome-firefox_firefox-12.scope")
    group(f"snap.firefox.firefox-{UUID}.scope")
    group(f"snap.game.launcher-{UUID}.scope")
    group(r"app-dbus\x2d:1.2\x2dorg.gnome.Nautilus.slice/dbus-:1.2-org.gnome.Nautilus@0.service")
    group("dbus-:1.2-org.gnome.Something@0.service")
    group("app-steam@autostart.service")
    group(r"app-screenwarden\x2dtray@autostart.service")
    group(r"app-gnome-screenwarden\x2dtray-2301.scope")
    desktop("org.gnome.Software", "[Desktop Entry]\nName=Software\n")
    group("app-org.gnome.Software@autostart.service")
    group("app-com.google.Chrome-77.scope")
    group("app-gnome-helper-3.scope")
    group("app-gnome-closed-4.scope", populated=0)
    group("app-gnome-" + "x" * 150 + "-5.scope")
    group(r"app-gnome-bad\x00\xff\x0aname-6.scope")
    desktop("org.chat", "[Desktop Entry]\nName=Chat\n")
    (tmp_path / "autostart/org.chat.desktop").write_text("[Desktop Entry]\nName=Chat\n")
    group("app-gnome-org.chat-88.scope")  # opened by hand
    group("app-mygame@autostart.service")  # the child made it start at login
    group("app-gnome-firefox_game-9.scope")
    group("app-gnome-_game-9.scope")
    known = {"Chat", "Firefox", "The Game", "Fájlok", "Steam", "Google Chrome"}
    assert apps.running_apps(me.pw_name) == apps.Running(known, {"x" * 100, "bad\ufffdname", "mygame", "Helper", "firefox_game", "_game"})

    # Made up ones do not push out the real ones, and the parent can see that something is wrong
    for i in range(30):
        group(f"app-x-AAA{i}-1.scope")
    running = apps.running_apps(me.pw_name)
    assert running.known == known | {apps.INCOMPLETE} and len(running.own) == 20
    monkeypatch.setattr(apps, "MAX_GROUPS", 3)
    assert apps.INCOMPLETE in apps.running_apps(me.pw_name).known

    desktop("new", "[Desktop Entry]\nName=New\n")
    assert "new" in apps._menu()


def test_broken_characters_in_names():
    assert apps._clean("a\udcffb\0c\n") == "abc"
