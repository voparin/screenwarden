import subprocess
from unittest.mock import patch
import pytest
from screenwarden.daemon.session import SessionDetector


def make_loginctl_output(user: str, session_id: str = "3", seat: str = "seat0") -> str:
    return f"SESSION  UID  USER   SEAT   TTY\n      {session_id} 1000  {user}  {seat}   tty2\n\n1 sessions listed."


def make_empty_loginctl_output() -> str:
    return "SESSION  UID  USER   SEAT   TTY\n\n0 sessions listed."


def test_is_active_returns_true_when_user_has_session():
    detector = SessionDetector("jakob")
    with patch("screenwarden.daemon.session.subprocess.run") as mock_run:
        mock_run.return_value.stdout = make_loginctl_output("jakob")
        mock_run.return_value.returncode = 0
        assert detector.is_active() is True


def test_is_active_returns_false_when_no_sessions():
    detector = SessionDetector("jakob")
    with patch("screenwarden.daemon.session.subprocess.run") as mock_run:
        mock_run.return_value.stdout = make_empty_loginctl_output()
        mock_run.return_value.returncode = 0
        assert detector.is_active() is False


def test_is_active_returns_false_when_different_user():
    detector = SessionDetector("jakob")
    with patch("screenwarden.daemon.session.subprocess.run") as mock_run:
        mock_run.return_value.stdout = make_loginctl_output("anna")
        mock_run.return_value.returncode = 0
        assert detector.is_active() is False


def test_get_session_ids_returns_id_for_user():
    detector = SessionDetector("jakob")
    with patch("screenwarden.daemon.session.subprocess.run") as mock_run:
        mock_run.return_value.stdout = make_loginctl_output("jakob", session_id="7")
        mock_run.return_value.returncode = 0
        assert detector.get_session_ids() == ["7"]


def test_get_session_ids_returns_empty_when_not_active():
    detector = SessionDetector("jakob")
    with patch("screenwarden.daemon.session.subprocess.run") as mock_run:
        mock_run.return_value.stdout = make_empty_loginctl_output()
        mock_run.return_value.returncode = 0
        assert detector.get_session_ids() == []


def test_get_session_ids_returns_every_session_of_the_user():
    # Format of systemd 256+, which also lists the user manager
    output = (
        "SESSION  UID USER  SEAT  LEADER CLASS   TTY  IDLE SINCE\n"
        "      1 1000 jakob -     900    manager -    no   -\n"
        "      2 1000 jakob seat0 910    user    tty2 no   -\n"
        "      3 1001 anna  -     920    user    -    no   -\n"
    )
    with patch("screenwarden.daemon.session.subprocess.run") as mock_run:
        mock_run.return_value.stdout = output
        assert SessionDetector("jakob").get_session_ids() == ["1", "2"]


ONE_SESSION = "SESSION UID USER SEAT TTY\n7 1001 alex seat0 tty2\n"


@pytest.mark.parametrize("properties, expected", [
    ("Active=yes\nState=active\nClass=user\nLockedHint=no\n", True),
    # Another user is at the screen ("switch user")
    ("Active=no\nState=online\nClass=user\nLockedHint=no\n", False),
    ("Active=yes\nState=active\nClass=user\nLockedHint=yes\n", False),
    ("Active=no\nState=closing\nClass=user\nLockedHint=no\n", False),
    ("Active=yes\nState=active\nClass=manager\nLockedHint=no\n", False),
    # No answer from loginctl must not give free time
    ("", True),
])
def test_only_a_session_at_the_screen_counts(properties, expected):
    def run(command, **kwargs):
        out = ONE_SESSION if command[1] == "list-sessions" else properties
        return subprocess.CompletedProcess(command, 0, stdout=out, stderr="")
    with patch("screenwarden.daemon.session.subprocess.run", side_effect=run):
        assert SessionDetector("alex").is_active() is expected
