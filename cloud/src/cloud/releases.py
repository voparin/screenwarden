"""Knows the newest version of the Linux program."""
import json
import logging
import re
import threading
import time
import urllib.request

logger = logging.getLogger(__name__)

URL = "https://pypi.org/pypi/screenwarden/json"
CACHE_SECONDS = 600
RETRY_SECONDS = 30
# Older knowledge does not count: that version may have been withdrawn
STALE_SECONDS = 1200

_lock = threading.Lock()
_latest: str | None = None
_known_at = 0.0
_looked_up_at: float | None = None


def parse(version: str | None) -> tuple[int, ...] | None:
    """Only plain releases such as 1.2.3 count."""
    if not version or not re.fullmatch(r"\d{1,5}(\.\d{1,5}){1,3}", version):
        return None
    return tuple(int(part) for part in version.split("."))


def _look_up():
    global _latest, _known_at, _looked_up_at
    try:
        with urllib.request.urlopen(URL, timeout=10) as resp:
            version = json.load(resp)["info"]["version"]
        if parse(version) is None:
            raise ValueError(f"Unexpected version {version!r}")
        _latest, _known_at = version, time.monotonic()
    except Exception as e:
        logger.warning("Could not look up the newest version: %r", e)
        _looked_up_at = time.monotonic() - CACHE_SECONDS + RETRY_SECONDS


def latest() -> str | None:
    """Never waits: looks it up in the background, and says what is known by now, or None."""
    global _looked_up_at
    with _lock:
        due = _looked_up_at is None or time.monotonic() - _looked_up_at > CACHE_SECONDS
        if due:
            _looked_up_at = time.monotonic()
    if due:
        threading.Thread(target=_look_up, daemon=True).start()
    return _latest if time.monotonic() - _known_at < STALE_SECONDS else None


def newer_than(version: str | None) -> str | None:
    """The newest version, if it is newer than this one."""
    have, newest = parse(version), latest()
    return newest if have and newest and parse(newest) > have else None
