import logging
import pwd
import subprocess
import time

from screenwarden.daemon.session import SessionDetector

logger = logging.getLogger(__name__)


ADMIN_GROUPS = {"sudo", "wheel", "admin"}

# How long the desktop gets to act on a lock request
LOCK_TIMEOUT_SECONDS = 3
# How long the child has to save their work once locking turned out not to work
LOGOUT_AFTER_SECONDS = 30


class Enforcer:
    def __init__(self, username: str):
        self._username = username
        self._lock_failing_since: float | None = None

    def enforce_lock(self, detector: SessionDetector):
        """Locks the user's sessions, and logs them out if locking does not work.

        "loginctl lock-session" only sends the desktop a request and succeeds
        even if nobody acts on it: without a password, with locking disabled, on
        a text console or without GDM the screen stays usable. So look whether a
        session is still in use afterwards.
        """
        for session_id in detector.get_session_ids():
            subprocess.run(["loginctl", "lock-session", session_id], capture_output=True)

        deadline = time.monotonic() + LOCK_TIMEOUT_SECONDS
        while in_use := detector.get_sessions_in_use():
            if time.monotonic() >= deadline:
                break
            time.sleep(0.5)
        if not in_use:
            self._lock_failing_since = None
            return

        now = time.monotonic()
        if self._lock_failing_since is None:
            self._lock_failing_since = now
            logger.warning("Session %s of %s did not lock", ", ".join(in_use), self._username)
            if self._is_admin():
                # Most likely the parent's own account, set up by mistake
                logger.warning("%s is an admin, so not logging them out", self._username)
            else:
                self.send_desktop_notification(
                    "Screen time is over",
                    f"You will be logged out in {LOGOUT_AFTER_SECONDS} seconds. Save your work now.",
                )
        elif now - self._lock_failing_since >= LOGOUT_AFTER_SECONDS and not self._is_admin():
            logger.warning("Logging out session %s of %s", ", ".join(in_use), self._username)
            for session_id in in_use:
                subprocess.run(["loginctl", "terminate-session", session_id], capture_output=True)
            self._lock_failing_since = None

    def lock_not_needed(self):
        """Locked by now, away, or given more time: a later failure starts over with a warning."""
        self._lock_failing_since = None

    def _is_admin(self) -> bool:
        result = subprocess.run(["id", "-nG", self._username], capture_output=True, text=True)
        return bool(ADMIN_GROUPS & set(result.stdout.split()))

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
