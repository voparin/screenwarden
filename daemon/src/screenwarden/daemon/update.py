"""Starts the update the parent asked for, and tells how it went. See updater.py."""
import fcntl
import logging
import re
import subprocess
import sys
import threading
import time
from importlib.metadata import version
from pathlib import Path

from screenwarden import updater

logger = logging.getLogger(__name__)

# Read once: during an update the files on disk are already the next version's
VERSION = version("screenwarden")

UNIT = "screenwarden-update.service"
UNIT_FILE = Path("/etc/systemd/system") / UNIT
# Outside the environment, which gets replaced
UPDATER_COPY = Path("/var/lib/screenwarden/updater.py")
# The installer puts this here while it works
HOLD_FILE = Path("/run/screenwarden/no-update")
# It stops a running update before it takes the lock
HOLD_SECONDS = 600

# Apart from the daemon's own unit, so that restarting that does not stop it
UNIT_TEXT = """\
[Unit]
Description=screenwarden update asked for on the parent page
ConditionPathExists={request}
Wants=network-online.target
After=network-online.target

[Service]
Type=exec
ExecStart={python} -I {updater}
Restart=on-failure
RestartSec=30

[Install]
WantedBy=multi-user.target
"""


def _systemctl(*args: str):
    subprocess.run(["systemctl", *args], check=True, capture_output=True, timeout=30)


def installer_at_work() -> bool:
    """It soon holds the lock too. Without that the file was left behind by one that was killed."""
    try:
        age = time.time() - HOLD_FILE.stat().st_mtime
    except OSError:
        return False
    if abs(age) < HOLD_SECONDS:
        return True
    try:
        with open(updater.LOCK_FILE) as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        pass
    return False


class Updates:
    def __init__(self, server: str, token: str | None = None):
        self._server = server
        self._token = token
        self._thread: threading.Thread | None = None

    def handle_soon(self, wanted: dict | None):
        """In the background: a slow systemd must not hold up the lock screen."""
        if not wanted or (self._thread and self._thread.is_alive()):
            return
        self._thread = threading.Thread(target=self._handle_safely, args=(wanted,), daemon=True)
        self._thread.start()

    def _handle_safely(self, wanted: dict):
        try:
            self.handle(wanted)
        except Exception:
            logger.exception("Could not update")

    def running(self) -> bool:
        return updater.REQUEST_FILE.exists()

    def proven_version(self) -> str | None:
        """Not told during an update: this may be the new version, which might yet be taken back."""
        return None if self.running() else VERSION

    def failed(self) -> dict | None:
        """What to report to the cloud about the last update."""
        last = updater.read(updater.RESULT_FILE)
        return {"id": last["id"], "error": last["error"]} if last.get("error") else None

    def works(self):
        """Called once this version has proven itself for a while, so the warning about it is over."""
        if (self.failed() or {}).get("error") == updater.INSTALLED_IS_BROKEN:
            last = updater.read(updater.RESULT_FILE)
            updater.write(updater.RESULT_FILE, {**last, "error": None})

    def handle(self, wanted: dict | None):
        """Each request is tried once. The cloud repeats it until it hears how it went."""
        if not wanted or updater.read(updater.RESULT_FILE).get("id") == wanted["id"]:
            return
        if installer_at_work():
            return
        if self.running() and not UNIT_FILE.exists():
            # An installer removed the unit at the same moment. Nothing works on this request.
            updater.REQUEST_FILE.unlink(missing_ok=True)
        if self.running():
            _systemctl("start", "--no-block", UNIT)  # changes nothing if it is at work
            return
        try:
            self._start(wanted["id"], wanted["version"])
        except Exception as e:
            logger.exception("Could not start the update")
            updater.REQUEST_FILE.unlink(missing_ok=True)
            updater.write(updater.RESULT_FILE, {
                "id": wanted["id"],
                "error": str(e) if isinstance(e, updater.UpdateError) else "the update could not be started"})

    def _start(self, update_id: str, target: str):
        if not updater.VENV.is_dir() or not updater.VENV.samefile(sys.prefix):
            raise updater.UpdateError("not installed with the installer")
        # Only ever forward, and only to a plain release
        if not re.fullmatch(r"\d{1,5}(\.\d{1,5}){1,3}", target) or updater.parse(target) <= updater.parse(VERSION):
            raise updater.UpdateError("not a newer version")
        logger.info("Updating to %s", target)
        updater.write_text(UPDATER_COPY, Path(updater.__file__).read_text())
        updater.write_text(UNIT_FILE, UNIT_TEXT.format(
            request=updater.REQUEST_FILE, python=Path(sys.executable).resolve(), updater=UPDATER_COPY), 0o644)
        _systemctl("daemon-reload")
        _systemctl("enable", "--quiet", UNIT)
        if installer_at_work():
            return  # the installer started meanwhile; the cloud asks again
        updater.write(updater.REQUEST_FILE, {"id": update_id, "version": target, "server": self._server, "token": self._token,
                                             "asked_at": time.time()})
        try:
            _systemctl("start", "--no-block", UNIT)
        except Exception as e:
            # It may have started all the same, so this is no failure. The next sync starts it again.
            logger.warning("Starting the update: %r", e)
