"""Hands out the Android app.

Android 6 does not trust the certificate of GitHub's download servers, so the
phone cannot fetch the release itself. We fetch it and pass it on.
"""
import logging
import threading
import time
import urllib.request

from fastapi import FastAPI, HTTPException
from fastapi.responses import Response

logger = logging.getLogger(__name__)

APK_URL = "https://github.com/voparin/screenwarden/releases/latest/download/screenwarden.apk"
MAX_BYTES = 20 * 1024 * 1024
CACHE_SECONDS = 600

_lock = threading.Lock()
_cached: bytes | None = None
_fetched_at = 0.0


def _download() -> bytes:
    with urllib.request.urlopen(APK_URL, timeout=20) as resp:
        data = resp.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES or not data.startswith(b"PK"):
        raise ValueError("Not an APK")
    return data


def get_apk() -> bytes:
    global _cached, _fetched_at
    with _lock:
        if _cached is None or time.monotonic() - _fetched_at > CACHE_SECONDS:
            try:
                _cached = _download()
            except (OSError, ValueError):
                logger.exception("Could not fetch the Android app")
                if _cached is None:
                    raise HTTPException(status_code=502, detail="The app is not available right now")
            _fetched_at = time.monotonic()
        return _cached


def mount_android(app: FastAPI) -> None:
    @app.api_route("/app", methods=["GET", "HEAD"], include_in_schema=False)
    def android_app():
        return Response(
            get_apk(),
            media_type="application/vnd.android.package-archive",
            headers={
                "Content-Disposition": 'attachment; filename="screenwarden.apk"',
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "no-cache",
            },
        )
