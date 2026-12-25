from unittest.mock import patch, call
import pytest
from screenwarden.daemon.enforcer import Enforcer


def test_lock_sessions_uses_loginctl(tmp_path):
    enforcer = Enforcer("jakob")
    with patch("screenwarden.daemon.enforcer.subprocess.run") as mock_run:
        mock_run.return_value.returncode = 0
        enforcer.lock_sessions(["3"])
        mock_run.assert_called_once_with(
            ["loginctl", "lock-session", "3"],
            capture_output=True,
        )


def test_lock_session_falls_back_to_vlock_on_failure():
    enforcer = Enforcer("jakob")
    with patch("screenwarden.daemon.enforcer.subprocess.run") as mock_run:
        # loginctl fails (non-zero return), vlock succeeds
        mock_run.side_effect = [
            type("R", (), {"returncode": 1})(),
            type("R", (), {"returncode": 0})(),
        ]
        enforcer.lock_sessions(["3"])
        assert mock_run.call_count == 2
        assert mock_run.call_args_list[1] == call(
            ["su", "-", "jakob", "-c", "vlock"],
            capture_output=True,
        )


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


def test_no_vlock_fallback_when_one_of_the_sessions_locked():
    with patch("screenwarden.daemon.enforcer.subprocess.run") as mock_run:
        mock_run.side_effect = [
            type("R", (), {"returncode": 1})(),
            type("R", (), {"returncode": 0})(),
        ]
        Enforcer("jakob").lock_sessions(["1", "2"])
    assert [c.args[0] for c in mock_run.call_args_list] == [
        ["loginctl", "lock-session", "1"],
        ["loginctl", "lock-session", "2"],
    ]
