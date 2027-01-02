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
    (r"app-screenwarden\x2dtray@autostart.service", None),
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
    assert apps.running_apps(me.pw_name) == set()
    assert apps.running_apps("nobody-by-this-name") == set()

    def group(name, populated=1):
        (top / name).mkdir(parents=True)
        (top / name / "cgroup.events").write_text(f"populated {populated}\nfrozen 0\n")

    def desktop(name, text):
        (files / f"{name}.desktop").write_text(text)

    desktop("firefox_firefox", "[Desktop Entry]\nName=Firefox\n[Desktop Action new]\nName=New Window\n")
    desktop("org.gnome.Nautilus", "# x\n[Desktop Entry]\nName=Files\nName[hu]=Fájlok\n")
    desktop("helper", "[Desktop Entry]\nName=Helper\nNoDisplay=true\n")
    desktop("closed", "[Desktop Entry]\nName=Closed\n")
    group("app-gnome-firefox_firefox-12.scope")
    group(f"snap.firefox.firefox-{UUID}.scope")
    group(r"app-dbus\x2d:1.2\x2dorg.gnome.Nautilus.slice/dbus-:1.2-org.gnome.Nautilus@0.service")
    group("dbus-:1.2-org.gnome.Something@0.service")
    group("app-gnome-helper-3.scope")
    group("app-gnome-closed-4.scope", populated=0)
    group("app-gnome-" + "x" * 150 + "-5.scope")
    assert apps.running_apps(me.pw_name) == {"Firefox", "Fájlok", "x" * 100}
