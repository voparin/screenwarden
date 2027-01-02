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

_lock = threading.Lock()
_latest: str | None = None
_fetched_at: float | None = None


def parse(version: str | None) -> tuple[int, ...] | None:
    """Only plain releases such as 1.2.3 count."""
    if not version or not re.fullmatch(r"\d{1,5}(\.\d{1,5}){1,3}", version):
        return None
    return tuple(int(part) for part in version.split("."))


def _fetch() -> str:
    with urllib.request.urlopen(URL, timeout=5) as resp:
        version = json.load(resp)["info"]["version"]
    if parse(version) is None:
        raise ValueError(f"Unexpected version {version!r}")
    return version


def latest() -> str | None:
    """None if it was never found out. A failed look-up is not repeated at once either."""
    global _latest, _fetched_at
    with _lock:
        if _fetched_at is None or time.monotonic() - _fetched_at > CACHE_SECONDS:
            try:
                _latest = _fetch()
            except (OSError, ValueError, KeyError, TypeError) as e:
                logger.warning("Could not look up the newest version: %s", e)
            _fetched_at = time.monotonic()
        return _latest


def newer_than(version: str | None) -> str | None:
    """The newest version, if it is newer than this one."""
    have, newest = parse(version), latest()
    return newest if have and newest and parse(newest) > have else None
