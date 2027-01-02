"""Starts the update the parent asked for, and tells how it went. See updater.py."""
import json
import logging
import re
import subprocess
import sys
from importlib.metadata import version
from pathlib import Path

from screenwarden import updater

logger = logging.getLogger(__name__)

# Read once: during an update the files on disk are already the next version's
VERSION = version("screenwarden")


def _parse(text: str) -> tuple[int, ...]:
    return tuple(int(part) for part in text.split("."))


class Updates:
    def __init__(self):
        self._started: str | None = None

    def failed(self) -> dict | None:
        """What to report to the cloud about the last update."""
        last = self._last()
        if last.get("state") != "failed":
            return None
        return {"id": last["id"], "error": last.get("error") or "unknown error"}

    def handle(self, wanted: dict | None):
        """Each request is tried once. The cloud repeats it until it hears how it went."""
        if not wanted or wanted["id"] in (self._started, self._last().get("id")):
            return
        self._started = wanted["id"]
        target = wanted["version"]
        # Only ever forward, and only to a plain release
        if not re.fullmatch(r"\d{1,5}(\.\d{1,5}){1,3}", target) or _parse(target) <= _parse(VERSION):
            logger.warning("Ignored an update to %r", target)
            updater.write_result(wanted["id"], "failed", "not a newer version")
            return
        if not Path(sys.prefix).samefile(updater.VENV):
            updater.write_result(wanted["id"], "failed", "not installed with the installer")
            return
        logger.info("Updating to %s", target)
        # A unit of its own, so that restarting this service does not stop it
        started = subprocess.run(
            ["systemd-run", "--quiet", "--collect", "--unit=screenwarden-update",
             str(Path(sys.executable).resolve()), "-I", updater.__file__, wanted["id"], target],
            capture_output=True, text=True, timeout=30)
        if started.returncode != 0:
            logger.warning("Could not start the update: %s", started.stderr.strip())
            updater.write_result(wanted["id"], "failed", "the update could not be started")

    @staticmethod
    def _last() -> dict:
        try:
            last = json.loads(updater.RESULT_FILE.read_text())
            return last if isinstance(last, dict) and "id" in last else {}
        except (OSError, ValueError):
            return {}
