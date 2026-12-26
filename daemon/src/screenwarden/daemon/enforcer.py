import logging
import os
import pwd
import re
import subprocess
import time

from screenwarden.daemon.session import SessionDetector

logger = logging.getLogger(__name__)


ADMIN_GROUPS = {"sudo", "wheel", "admin"}

# How long the desktop gets to act on a lock request
LOCK_TIMEOUT_SECONDS = 3
# How long the child has to save their work once locking turned out not to work
LOGOUT_AFTER_SECONDS = 30
# After this long away from the screen, the child gets that time again
FORGET_FAILURE_SECONDS = 300

# Desktops that tell logind when the screen is locked. On others an unset
# LockedHint proves nothing, and logging out could cost work behind a locked screen.
REPORTING_DESKTOPS = ("gnome", "ubuntu", "kde", "plasma")


class Enforcer:
    def __init__(self, username: str):
        self._username = username
        self._lock_failing_since: float | None = None
        self._last_failure = 0.0

    def enforce_lock(self, detector: SessionDetector):
        """Locks the user's sessions, and logs them out if locking does not work.

        "loginctl lock-session" only sends the desktop a request and succeeds
        even if nobody acts on it: without a password, with locking disabled, on
        a text console or without GDM the screen stays usable. So look whether a
        session is still in use afterwards.
        """
        unlocked = detector.get_unlocked_sessions()
        if not unlocked:
            self._lock_failing_since = None
            return
        if not detector.at_the_screen(unlocked):
            # Only away, perhaps on another console for a moment: that must not
            # restart the countdown
            return

        for session_id in detector.get_session_ids():
            subprocess.run(["loginctl", "lock-session", session_id], capture_output=True)

        deadline = time.monotonic() + LOCK_TIMEOUT_SECONDS
        while in_use := detector.at_the_screen(unlocked):
            if time.monotonic() >= deadline:
                break
            time.sleep(0.5)
            unlocked = detector.get_unlocked_sessions()
        if not unlocked:
            self._lock_failing_since = None
        if in_use:
            self._handle_failure(in_use)

    def _handle_failure(self, in_use: dict[str, dict[str, str]]):
        now = time.monotonic()
        if now - self._last_failure > FORGET_FAILURE_SECONDS:
            self._lock_failing_since = None
        self._last_failure = now
        may_log_out = not self._is_admin() and all(map(self._is_surely_unlocked, in_use.values()))

        if self._lock_failing_since is None:
            self._lock_failing_since = now
            logger.warning("Session %s of %s did not lock", ", ".join(in_use), self._username)
            if may_log_out:
                self._warn_before_logout(in_use)
            else:
                # An admin is most likely the parent, set up by mistake
                logger.warning("Not logging %s out: an admin, or a desktop that does not report locking",
                               self._username)
        elif may_log_out and now - self._lock_failing_since >= LOGOUT_AFTER_SECONDS:
            logger.warning("Logging out session %s of %s", ", ".join(in_use), self._username)
            for session_id in in_use:
                subprocess.run(["loginctl", "terminate-session", session_id], capture_output=True)
            self._lock_failing_since = None

    @staticmethod
    def _is_surely_unlocked(props: dict[str, str]) -> bool:
        if props.get("Type") == "tty":
            return True  # a text console or SSH has no lock screen
        desktop = props.get("Desktop", "").lower()
        return any(name in desktop for name in REPORTING_DESKTOPS)

    def _warn_before_logout(self, in_use: dict[str, dict[str, str]]):
        text = f"You will be logged out in {LOGOUT_AFTER_SECONDS} seconds. Save your work now."
        if any(props.get("Type") != "tty" for props in in_use.values()):
            self.send_desktop_notification("Screen time is over", text)
        for props in in_use.values():
            tty = props.get("TTY", "")
            if props.get("Type") == "tty" and re.fullmatch(r"tty\d+|pts/\d+", tty):
                self._write_to_terminal(f"/dev/{tty}", f"\r\n\a*** Screen time is over. {text} ***\r\n")

    @staticmethod
    def _write_to_terminal(device: str, text: str):
        try:
            # Never wait for a terminal whose output is paused
            fd = os.open(device, os.O_WRONLY | os.O_NOCTTY | os.O_NONBLOCK)
            try:
                os.write(fd, text.encode())
            finally:
                os.close(fd)
        except OSError as e:
            logger.warning("Could not write to %s: %s", device, e)

    def lock_not_needed(self):
        """There is time again, so a later failure starts over with a warning."""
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
