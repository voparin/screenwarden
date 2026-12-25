import logging
import pwd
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
        # The daemon runs outside the child's session, so notify-send has to be
        # told where that session's bus is.
        try:
            runtime_dir = f"/run/user/{pwd.getpwnam(self._username).pw_uid}"
            result = subprocess.run(
                [
                    "runuser", "-u", self._username, "--",
                    "env",
                    f"XDG_RUNTIME_DIR={runtime_dir}",
                    f"DBUS_SESSION_BUS_ADDRESS=unix:path={runtime_dir}/bus",
                    "notify-send", title, body,
                ],
                capture_output=True,
                text=True,
                timeout=10,
            )
        except (KeyError, OSError, subprocess.TimeoutExpired) as e:
            logger.warning("Could not notify %s: %s", self._username, e)
            return
        if result.returncode != 0:
            logger.warning("Could not notify %s: %s", self._username, result.stderr.strip())
