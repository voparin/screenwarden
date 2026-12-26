import subprocess
from unittest.mock import patch

import pytest

from screenwarden.daemon import enforcer as enforcer_module
from screenwarden.daemon.enforcer import Enforcer
from screenwarden.daemon.session import SessionDetector


def test_notification_is_sent_as_the_user_on_their_session_bus():
    with (
        patch("screenwarden.daemon.enforcer.pwd.getpwnam") as getpwnam,
        patch("screenwarden.daemon.enforcer.subprocess.run") as mock_run,
    ):
        getpwnam.return_value.pw_uid = 1001
        mock_run.return_value.returncode = 0
        Enforcer("jakob").send_desktop_notification("Screen time warning", "5 minutes left")
    assert mock_run.call_args.args[0] == [
        "runuser", "-u", "jakob", "--",
        "env",
        "XDG_RUNTIME_DIR=/run/user/1001",
        "DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1001/bus",
        "notify-send", "Screen time warning", "5 minutes left",
    ]


def test_failed_notification_does_not_raise():
    with patch("screenwarden.daemon.enforcer.pwd.getpwnam", side_effect=KeyError("jakob")):
        Enforcer("jakob").send_desktop_notification("title", "body")


@pytest.fixture
def desktop(monkeypatch):
    """A fake computer with one session of alex's, and a clock that sleeping moves."""
    class Desktop:
        obeys_lock = True
        delivers = True
        graphics = False
        locked = False
        active = True
        session = "7"
        kind = "Type=wayland\nDesktop=ubuntu\nTTY=tty2"
        groups = "alex"
        time = 1000.0
        commands = []
        notes = []

        def run(self, command, **kwargs):
            out = ""
            if command[:2] == ["loginctl", "list-sessions"]:
                out = f"SESSION UID USER SEAT TTY\n{self.session} 1001 alex seat0 tty2\n"
            elif command[:2] == ["loginctl", "show-session"]:
                out = (f"Active={'yes' if self.active else 'no'}\nState=active\nClass=user\n"
                       f"LockedHint={'yes' if self.locked else 'no'}\n{self.kind}\n")
            elif command[0] == "id":
                out = self.groups
            else:
                self.commands.append(command[1:])
                if command[1] == "lock-session":
                    self.locked = self.obeys_lock
            # Like the real loginctl, successful even if nothing locked
            return subprocess.CompletedProcess(command, 0, stdout=out, stderr="")

        def sleep(self, seconds):
            self.time += seconds

    d = Desktop()
    d.commands, d.notes = [], []
    monkeypatch.setattr(subprocess, "run", d.run)
    monkeypatch.setattr(enforcer_module.time, "monotonic", lambda: d.time)
    monkeypatch.setattr(enforcer_module.time, "sleep", d.sleep)
    monkeypatch.setattr(Enforcer, "send_desktop_notification", lambda self, title, body, urgent=False: d.notes.append(body) or d.delivers)
    monkeypatch.setattr(Enforcer, "_shows_graphics", staticmethod(lambda tty: d.graphics))
    return d


LOCK = ["lock-session", "7"]
LOGOUT = ["terminate-session", "7"]


def test_a_screen_that_locks_is_only_locked(desktop):
    enforcer = Enforcer("alex")
    for _ in range(5):
        desktop.locked = False  # the child unlocks it
        enforcer.enforce_lock(SessionDetector("alex"))
        desktop.time += 30
    assert desktop.commands == [LOCK] * 5
    assert desktop.notes == []


def test_logs_out_after_a_warning_when_the_screen_does_not_lock(desktop):
    desktop.obeys_lock = False
    enforcer = Enforcer("alex")
    enforcer.enforce_lock(SessionDetector("alex"))
    assert LOGOUT not in desktop.commands
    assert desktop.notes == ["You will be logged out in less than a minute. Save your work now."]
    desktop.time += 10
    enforcer.enforce_lock(SessionDetector("alex"))
    assert LOGOUT not in desktop.commands
    desktop.time += 20
    enforcer.enforce_lock(SessionDetector("alex"))
    assert desktop.commands[-1] == LOGOUT
    assert len(desktop.notes) == 1


def test_an_admin_is_never_logged_out(desktop):
    desktop.obeys_lock = False
    desktop.groups = "parent adm sudo"
    enforcer = Enforcer("alex")
    for _ in range(4):
        enforcer.enforce_lock(SessionDetector("alex"))
        desktop.time += 30
    assert LOGOUT not in desktop.commands
    assert desktop.notes == []


def test_the_warning_comes_again_after_extra_time_or_a_long_absence(desktop):
    desktop.obeys_lock = False
    enforcer = Enforcer("alex")
    enforcer.enforce_lock(SessionDetector("alex"))
    enforcer.lock_not_needed()
    desktop.time += 60
    enforcer.enforce_lock(SessionDetector("alex"))
    assert len(desktop.notes) == 2
    desktop.time += 600
    enforcer.enforce_lock(SessionDetector("alex"))
    assert len(desktop.notes) == 3
    assert LOGOUT not in desktop.commands


def test_a_moment_on_another_console_does_not_restart_the_countdown(desktop):
    desktop.obeys_lock = False
    enforcer = Enforcer("alex")
    enforcer.enforce_lock(SessionDetector("alex"))
    desktop.time += 25
    desktop.active = False
    enforcer.enforce_lock(SessionDetector("alex"))
    desktop.time += 5
    desktop.active = True
    enforcer.enforce_lock(SessionDetector("alex"))
    assert desktop.commands[-1] == LOGOUT


@pytest.mark.parametrize("name", ["i3", "Lubuntu", "xubuntu", ""])
def test_no_logout_on_a_desktop_that_does_not_report_locking(desktop, name):
    desktop.obeys_lock = False
    desktop.kind = f"Type=x11\nDesktop={name}\nTTY="
    enforcer = Enforcer("alex")
    for _ in range(4):
        enforcer.enforce_lock(SessionDetector("alex"))
        desktop.time += 30
    assert LOGOUT not in desktop.commands
    assert desktop.notes == []


def test_a_text_console_is_warned_on_the_console(desktop, monkeypatch):
    desktop.obeys_lock = False
    desktop.kind = "Type=tty\nDesktop=\nTTY=tty3"
    written = []
    monkeypatch.setattr(Enforcer, "_write_to_terminal", staticmethod(lambda device, text: written.append((device, text)) or True))
    enforcer = Enforcer("alex")
    enforcer.enforce_lock(SessionDetector("alex"))
    assert written[0][0] == "/dev/tty3"
    assert "logged out in less than a minute" in written[0][1]
    desktop.time += 30
    enforcer.enforce_lock(SessionDetector("alex"))
    assert desktop.commands[-1] == LOGOUT


@pytest.mark.parametrize("first", ["Type=x11\nDesktop=i3\nTTY=", "Type=wayland\nDesktop=ubuntu-wayland\nTTY="])
def test_another_session_gets_its_own_warning(desktop, first):
    desktop.obeys_lock = False
    desktop.kind = first
    enforcer = Enforcer("alex")
    enforcer.enforce_lock(SessionDetector("alex"))
    before = len(desktop.notes)
    desktop.time += 60
    desktop.session, desktop.kind = "8", "Type=wayland\nDesktop=ubuntu\nTTY="
    enforcer.enforce_lock(SessionDetector("alex"))
    assert len(desktop.notes) == before + 1
    assert not [c for c in desktop.commands if c[0] == "terminate-session"]


def test_waits_longer_when_the_warning_was_not_delivered(desktop):
    desktop.obeys_lock = desktop.delivers = False
    enforcer = Enforcer("alex")
    enforcer.enforce_lock(SessionDetector("alex"))
    desktop.time += 60
    enforcer.enforce_lock(SessionDetector("alex"))
    assert LOGOUT not in desktop.commands
    desktop.time += 60
    enforcer.enforce_lock(SessionDetector("alex"))
    assert desktop.commands[-1] == LOGOUT


def test_a_desktop_started_from_a_console_is_not_logged_out(desktop):
    desktop.obeys_lock = False
    desktop.kind, desktop.graphics = "Type=tty\nDesktop=\nTTY=tty3", True
    enforcer = Enforcer("alex")
    for _ in range(4):
        enforcer.enforce_lock(SessionDetector("alex"))
        desktop.time += 60
    assert LOGOUT not in desktop.commands


def test_a_session_that_locked_is_forgotten_even_if_another_stays_open():
    enforcer = Enforcer("alex")
    enforcer._last_failure = {"7": 1.0, "8": 1.0}
    enforcer._logout_at = {"7": 31.0, "8": 31.0}
    enforcer._forget_locked({"8": {}})
    assert enforcer._logout_at == {"8": 31.0}
    assert enforcer._last_failure == {"8": 1.0}
