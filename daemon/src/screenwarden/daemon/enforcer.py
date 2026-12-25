import logging
import shlex
import subprocess

logger = logging.getLogger(__name__)


class Enforcer:
    def __init__(self, username: str):
        self._username = username

    def lock_sessions(self, session_ids: list[str]):
        # Some session types refuse to lock; that is fine if another one did.
        locked = False
        for session_id in session_ids:
            result = subprocess.run(
                ["loginctl", "lock-session", session_id],
                capture_output=True,
            )
            if result.returncode == 0:
                locked = True
        if not locked:
            logger.warning("loginctl could not lock any session, falling back to vlock")
            subprocess.run(
                ["su", "-", self._username, "-c", "vlock"],
                capture_output=True,
            )

    def send_desktop_notification(self, title: str, body: str):
        cmd = f"notify-send {shlex.quote(title)} {shlex.quote(body)}"
        subprocess.run(
            ["su", "-", self._username, "-c", cmd],
            capture_output=True,
        )
