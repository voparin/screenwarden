import json
import logging
import urllib.request
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.error import HTTPError, URLError

logger = logging.getLogger(__name__)


@dataclass
class SyncResult:
    commands: list = field(default_factory=list)
    config: dict = field(default_factory=dict)
    ok: bool = False
    # The parent disconnected this computer
    revoked: bool = False
    # By the server's clock; this computer's may be wrong
    now: datetime | None = None
    # The update the parent asked for: its id and version
    update: dict | None = None
    # A version newer than the one the server knows to be here
    newer_version: str | None = None


def _server_time(headers) -> datetime | None:
    try:
        return parsedate_to_datetime(headers["Date"]).astimezone()
    except (KeyError, TypeError, ValueError):
        return None


class CloudSync:
    def __init__(self, api_url: str, device_token: str):
        self._api_url = api_url.rstrip("/")
        self._device_token = device_token

    def sync(self, users: dict[str, int], today: date, version: str | None = None,
             update_failed: dict | None = None, apps: dict[str, list] | None = None) -> SyncResult:
        payload = {
            "users": [
                {
                    "username": username,
                    "date": today.isoformat(),
                    "total_seconds": total_seconds,
                    "last_sync_at": datetime.now(timezone.utc).isoformat(),
                }
                for username, total_seconds in users.items()
            ]
        }
        for user in payload["users"]:
            # Without any, this may be a desktop that does not tell
            if apps and apps.get(user["username"]):
                user["apps"] = apps[user["username"]]
        if version:
            payload["client"] = {"platform": "linux", "version": version}
        if update_failed:
            payload["update_failed"] = update_failed
        try:
            req = urllib.request.Request(
                f"{self._api_url}/sync",
                data=json.dumps(payload).encode(),
                headers={
                    "Content-Type": "application/json",
                    "X-Device-Token": self._device_token,
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                if resp.status != 200:
                    logger.warning("Cloud sync returned status %d", resp.status)
                    return SyncResult()
                body = json.loads(resp.read().decode())
                return SyncResult(
                    commands=body.get("commands", []),
                    config=body.get("config", {}),
                    update=body.get("update"),
                    newer_version=body.get("newer_version"),
                    ok=True,
                    now=_server_time(resp.headers),
                )
        except HTTPError as e:
            logger.warning("Cloud sync refused: HTTP %d", e.code)
            return SyncResult(revoked=e.code == 401, now=_server_time(e.headers))
        except (URLError, OSError, TimeoutError) as e:
            logger.warning("Cloud sync failed (network): %s", e)
            return SyncResult()
        except Exception as e:
            logger.warning("Cloud sync failed (unexpected): %s", e)
            return SyncResult()

    def register(self, pairing_code: str, device_name: str) -> str:
        payload = {"pairing_code": pairing_code, "device_name": device_name}
        try:
            req = urllib.request.Request(
                f"{self._api_url}/devices/register",
                data=json.dumps(payload).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=90) as resp:
                body = json.loads(resp.read().decode())
                return body["device_token"]
        except HTTPError as e:
            if e.code == 404:
                raise RuntimeError(
                    f"Pairing code '{pairing_code}' not found or expired. "
                    "Generate a new code in the screenwarden web app."
                ) from e
            if e.code == 410:
                raise RuntimeError(
                    f"Pairing code '{pairing_code}' has expired or was already used. "
                    "Generate a new code in the screenwarden web app."
                ) from e
            raise RuntimeError(f"Registration failed: HTTP {e.code}") from e
        except OSError as e:
            raise RuntimeError(f"Cannot reach cloud API at {self._api_url}: {e}") from e
