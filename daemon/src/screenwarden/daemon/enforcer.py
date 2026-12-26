import fcntl
import logging
import os
import pwd
import re
import struct
import subprocess
import time

from screenwarden.daemon.session import SessionDetector

logger = logging.getLogger(__name__)


ADMIN_GROUPS = {"sudo", "wheel", "admin"}

# How long the desktop gets to act on a lock request
LOCK_TIMEOUT_SECONDS = 3
# How long the child has to save their work once locking turned out not to work
LOGOUT_AFTER_SECONDS = 30
# ... or if the warning may not have reached them
LOGOUT_UNWARNED_SECONDS = 120
# After this long away from the screen, the child gets that time again
FORGET_FAILURE_SECONDS = 300

# Desktops that tell logind when the screen is locked. On others an unset
# LockedHint proves nothing, and logging out could cost work behind a locked screen.
REPORTING_DESKTOPS = {"gnome", "ubuntu", "kde", "plasma"}


class Enforcer:
    def __init__(self, username: str):
        self._username = username
        # Per session: when to log it out, and when it was last seen unlocked
        self._logout_at: dict[str, float] = {}
        self._last_failure: dict[str, float] = {}

    def enforce_lock(self, detector: SessionDetector):
        """Locks the user's sessions, and logs them out if locking does not work.

        "loginctl lock-session" only sends the desktop a request and succeeds
        even if nobody acts on it: without a password, with locking disabled, on
        a text console or without GDM the screen stays usable. So look whether a
        session is still in use afterwards.
        """
        unlocked = detector.get_unlocked_sessions()
        if not unlocked:
            self.lock_not_needed()
            return
        self._forget_locked(unlocked)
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
        self._forget_locked(unlocked)
        if in_use:
            self._handle_failure(in_use)

    def _handle_failure(self, in_use: dict[str, dict[str, str]]):
        now = time.monotonic()
        is_admin = self._is_admin()
        for session_id, props in in_use.items():
            last = self._last_failure.get(session_id)
            self._last_failure[session_id] = now
            is_new = last is None or now - last > FORGET_FAILURE_SECONDS
            if is_new:
                logger.warning("Session %s of %s did not lock", session_id, self._username)
                self._logout_at.pop(session_id, None)
            if is_admin or not self._is_surely_unlocked(props):
                if is_new:
                    # An admin is most likely the parent, set up by mistake
                    logger.warning("Not logging it out: an admin, or a desktop that does not report locking")
            elif session_id not in self._logout_at:
                warned = self._warn_before_logout(props)
                self._logout_at[session_id] = now + (LOGOUT_AFTER_SECONDS if warned else LOGOUT_UNWARNED_SECONDS)
            elif now >= self._logout_at[session_id]:
                logger.warning("Logging out session %s of %s", session_id, self._username)
                subprocess.run(["loginctl", "terminate-session", session_id], capture_output=True)
                del self._logout_at[session_id]

    @staticmethod
    def _is_surely_unlocked(props: dict[str, str]) -> bool:
        if props.get("Type") == "tty":
            # A text console or SSH has no lock screen, a desktop from "startx" may
            return not Enforcer._shows_graphics(props.get("TTY", ""))
        # Whole names, as in "ubuntu-wayland": Xubuntu and Lubuntu have other lockers
        return bool(REPORTING_DESKTOPS & set(re.split(r"[:;-]", props.get("Desktop", "").lower())))

    @staticmethod
    def _shows_graphics(tty: str) -> bool:
        if not re.fullmatch(r"tty\d+", tty):
            return False
        try:
            fd = os.open(f"/dev/{tty}", os.O_RDONLY | os.O_NOCTTY | os.O_NONBLOCK)
            try:
                KDGETMODE = 0x4B3B
                return struct.unpack("i", fcntl.ioctl(fd, KDGETMODE, bytes(4)))[0] != 0
            finally:
                os.close(fd)
        except OSError:
            return True  # unknown, so rather not log out

    def _warn_before_logout(self, props: dict[str, str]) -> bool:
        """Whether the warning was delivered."""
        title = "Screen time is over"
        text = "You will be logged out in less than a minute. Save your work now."
        if props.get("Type") != "tty":
            # Urgent, so that it shows in "do not disturb" and over full-screen apps
            return self.send_desktop_notification(title, text, urgent=True)
        tty = props.get("TTY", "")
        if not re.fullmatch(r"tty\d+|pts/\d+", tty):
            return False
        return self._write_to_terminal(f"/dev/{tty}", f"\r\n\a*** {title}. {text} ***\r\n")

    @staticmethod
    def _write_to_terminal(device: str, text: str) -> bool:
        try:
            # Never wait for a terminal whose output is paused
            fd = os.open(device, os.O_WRONLY | os.O_NOCTTY | os.O_NONBLOCK)
            try:
                os.write(fd, text.encode())
            finally:
                os.close(fd)
        except OSError as e:
            logger.warning("Could not write to %s: %s", device, e)
            return False
        return True

    def _forget_locked(self, unlocked: dict[str, dict[str, str]]):
        for session_id in list(self._last_failure):
            if session_id not in unlocked:
                del self._last_failure[session_id]
                self._logout_at.pop(session_id, None)

    def lock_not_needed(self):
        """Locked, or there is time again: a later failure starts over with a warning."""
        self._logout_at.clear()
        self._last_failure.clear()

    def _is_admin(self) -> bool:
        result = subprocess.run(["id", "-nG", self._username], capture_output=True, text=True)
        return bool(ADMIN_GROUPS & set(result.stdout.split()))

    def send_desktop_notification(self, title: str, body: str, urgent: bool = False) -> bool:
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
                    "notify-send", *(["--urgency=critical"] if urgent else []), title, body,
                ],
                capture_output=True,
                text=True,
                timeout=10,
            )
        except (KeyError, OSError, subprocess.TimeoutExpired) as e:
            logger.warning("Could not notify %s: %s", self._username, e)
            return False
        if result.returncode != 0:
            logger.warning("Could not notify %s: %s", self._username, result.stderr.strip())
        return result.returncode == 0
