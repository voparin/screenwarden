"""Reads play time from Nintendo's parental controls. Nintendo offers no official way:
this is what its phone app does, and it may stop working with any change there.

Nothing here can change a setting, because only these requests exist:
the login, and three that read.
"""
import base64
import hashlib
import http.client
import json
import logging
import os
import secrets
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta
from urllib.parse import parse_qs, urlencode, urlsplit

from cryptography.fernet import Fernet, InvalidToken

logger = logging.getLogger("uvicorn.error")

ACCOUNTS = "https://accounts.nintendo.com/connect/1.0.0"
MOON = "https://app.lp1.znma.srv.nintendo.net"
CLIENT_ID = "54789befb391a838"
REDIRECT = f"npf{CLIENT_ID}://auth"
# The app asks for these, and Nintendo knows no smaller set for it
SCOPES = ("openid user moonUser:administration moonDevice:create moonOwnedDevice:administration "
          "moonParentalControlSetting moonParentalControlSetting:update moonParentalControlSettingState "
          "moonPairingState moonSmartDevice:administration moonDailySummary moonMonthlySummary")
# Nintendo refuses app versions it finds too old
APP_VERSION, APP_BUILD = "2.7.0", "740"
LOGIN_SECONDS = 3600
TIMEOUT_SECONDS = 10
MAX_ANSWER = 5_000_000
MAX_CONSOLES = 5
# No further console is asked after this, as the page waits 90 seconds
READ_SECONDS = 40
# What is kept of a console that cannot be read any more, as in db/retention.py
KEEP_SECONDS = 30 * 24 * 3600
NOTHING_READ = {"read_at": None, "updated_at": None, "players": {}, "days": {}, "week": None, "stops": False, "extra": None}
DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


class NintendoError(Exception):
    """code is shown to the parent, translated in app.js. Never holds what Nintendo said, which may be private."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


# --- What is kept secret -----------------------------------------------------

def _box() -> Fernet | None:
    key = os.getenv("NINTENDO_KEY")
    try:
        return Fernet(key) if key else None
    except ValueError:
        logger.error("NINTENDO_KEY is not a valid key")
        return None


def available() -> bool:
    return _box() is not None


def encrypt(data: dict) -> str:
    return _box().encrypt(json.dumps(data).encode()).decode()


def decrypt(text: str, ttl: int | None = None) -> dict:
    """Raises InvalidToken if it is not ours, was changed, is too old, or the key is another one."""
    box = _box()
    if box is None:
        raise InvalidToken
    return json.loads(box.decrypt(text.encode(), ttl=ttl))


# --- Requests ----------------------------------------------------------------

class _NoRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None  # the login must not travel anywhere else


_opener = urllib.request.build_opener(_NoRedirects)


def _request(method: str, url: str, headers: dict, body: bytes | None = None) -> dict:
    request = urllib.request.Request(url, data=body, headers={"Accept": "application/json", **headers}, method=method)
    try:
        with _opener.open(request, timeout=TIMEOUT_SECONDS) as response:
            answer = json.loads(response.read(MAX_ANSWER))
    except urllib.error.HTTPError as e:
        raise NintendoError(_refusal(e)) from None
    except (OSError, ValueError, http.client.HTTPException) as e:
        logger.warning("No usable answer from Nintendo: %s", type(e).__name__)
        raise NintendoError("unreachable") from None
    if not isinstance(answer, dict):
        raise NintendoError("unexpected")
    return answer


def _refusal(error: urllib.error.HTTPError) -> str:
    try:
        text = error.read(10_000).decode(errors="replace").lower()
    except (OSError, http.client.HTTPException):
        text = ""
    logger.warning("Nintendo answered HTTP %d", error.code)
    if "invalid_grant" in text:
        return "expired"
    if error.code == 426 or "update_required" in text:
        return "outdated"
    return {401: "refused", 403: "refused", 429: "too many requests"}.get(
        error.code, "unreachable" if error.code >= 500 else "unexpected")


# --- Login -------------------------------------------------------------------

def start_login(family_id: str) -> dict:
    """The address to log in at, and what finish_login() needs, which only the server can read."""
    verifier, state = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    query = urlencode({
        "client_id": CLIENT_ID, "redirect_uri": REDIRECT, "response_type": "session_token_code", "scope": SCOPES,
        "session_token_code_challenge": challenge, "session_token_code_challenge_method": "S256",
        "state": state, "theme": "login_form",
    })
    return {"login_url": f"{ACCOUNTS}/authorize?{query}",
            "login": encrypt({"family": family_id, "verifier": verifier, "state": state})}


def finish_login(family_id: str, login: str, link: str) -> str:
    """Trades the link of the "Select this person" button for the login to keep."""
    try:
        started = decrypt(login, ttl=LOGIN_SECONDS)
    except InvalidToken:
        raise NintendoError("login too old") from None
    link = link.strip()
    if started.get("family") != family_id:
        raise NintendoError("login too old")
    if not link.startswith(f"{REDIRECT}#"):
        raise NintendoError("wrong link")
    try:
        answer = parse_qs(urlsplit(link).fragment)
    except ValueError:
        raise NintendoError("wrong link") from None
    if not answer.get("session_token_code"):
        raise NintendoError("wrong link")
    if answer.get("state") != [started["state"]]:
        raise NintendoError("login too old")
    try:
        token = _request("POST", f"{ACCOUNTS}/api/session_token",
                         {"Content-Type": "application/x-www-form-urlencoded"},
                         urlencode({"client_id": CLIENT_ID, "session_token_code": answer["session_token_code"][0],
                                    "session_token_code_verifier": started["verifier"]}).encode()).get("session_token")
    except NintendoError as e:
        # Whatever it says, the link is used up or too old
        raise NintendoError("link refused" if e.code in ("expired", "refused", "unexpected") else e.code) from None
    if not isinstance(token, str) or not token:
        raise NintendoError("unexpected")
    return token


# --- Reading -----------------------------------------------------------------

def _dig(data, *keys):
    """The nested value, or None when any step is missing or has another shape."""
    for key in keys:
        data = data.get(key) if isinstance(data, dict) else None
    return data


def _rows(data, *keys) -> list[dict]:
    value = _dig(data, *keys)
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []


def _minutes(value) -> int | None:
    return max(0, int(value)) if isinstance(value, (int, float)) and not isinstance(value, bool) and abs(value) < 1e15 else None


def _timestamp(value) -> int | None:
    """In seconds, and not from a future that would say the data is always fresh."""
    value = _minutes(value)
    return value if value is not None and value < time.time() + 86400 else None


def _text(value, otherwise: str) -> str:
    return "".join(c for c in str(value or "") if c.isprintable())[:100] or otherwise


def _clock(value) -> int | None:
    hour, minute = _minutes(_dig(value, "hour")), _minutes(_dig(value, "minute"))
    return None if hour is None or minute is None else hour * 60 + minute


def read_consoles(token: str, zone: str, before: list[dict] | None = None) -> list[dict]:
    """Every console of the parent, with only what the page shows. Raises NintendoError.

    One console that cannot be read does not hide the others: it has an error, and its data from before.
    """
    deadline = time.monotonic() + READ_SECONDS
    access = _request("POST", f"{ACCOUNTS}/api/token", {"Content-Type": "application/json"}, json.dumps({
        "client_id": CLIENT_ID, "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer-session-token",
        "session_token": token}).encode()).get("id_token")
    if not isinstance(access, str):
        raise NintendoError("unexpected")
    headers = {
        "Authorization": f"Bearer {access}",
        "User-Agent": f"moon_ANDROID/{APP_VERSION} (com.nintendo.znma; build:{APP_BUILD}; ANDROID 34)",
        "X-Moon-App-Id": "com.nintendo.znma", "X-Moon-Os": "ANDROID", "X-Moon-Os-Version": "34",
        "X-Moon-Model": "Pixel 4 XL", "X-Moon-App-Display-Version": APP_VERSION,
        "X-Moon-App-Internal-Version": APP_BUILD, "X-Moon-TimeZone": zone,
        "X-Moon-Os-Language": "en-GB", "X-Moon-App-Language": "en-GB",
    }

    def read(path: str, **query) -> dict:
        return _request("GET", f"{MOON}{path}" + (f"?{urlencode(query)}" if query else ""), headers)

    devices = read("/v3/actions/user/fetchOwnedDevices")
    if not isinstance(devices.get("ownedDevices"), list):
        raise NintendoError("unexpected")
    known = {console["id"]: console for console in before or []
             if (console["read_at"] or 0) > time.time() - KEEP_SECONDS}
    consoles = []
    for device in _rows(devices, "ownedDevices")[:MAX_CONSOLES]:
        if not isinstance(device.get("deviceId"), str):
            continue
        identity = device["deviceId"]
        console = {**known.get(identity, NOTHING_READ), "id": identity,
                   "name": _text(device.get("label"), "Nintendo Switch"), "error": None}
        try:
            if consoles and consoles[-1]["error"] == "too many requests":
                raise NintendoError("too many requests")
            if time.monotonic() > deadline:
                raise NintendoError("unreachable")
            summaries = read("/v2/actions/playSummary/fetchDailySummaries", deviceId=identity)
            settings = read("/v3/actions/parentalControlSetting/fetchParentalControlSetting", deviceId=identity)
            if not isinstance(summaries.get("dailySummaries"), list):
                raise NintendoError("unexpected")
            console.update(read_at=int(time.time()), updated_at=_timestamp(summaries.get("lastUpdatedAt")),
                           **_played(_rows(summaries, "dailySummaries")), **_rules(settings))
        except NintendoError as e:
            if e.code == "outdated":
                raise  # true for all of them
            console["error"] = e.code
        consoles.append(console)
    if consoles and all(console["error"] == "refused" for console in consoles):
        raise NintendoError("refused")
    return consoles


def _played(summaries: list[dict]) -> dict:
    """The last two days, as "today" depends on the parent's time zone, and everyone seen in any of them."""
    summaries = sorted((day for day in summaries if isinstance(day.get("date"), str)),
                       key=lambda day: day["date"], reverse=True)
    names, days = {}, {}
    for number, day in enumerate(summaries):
        players = {}
        for player in _rows(day, "players"):
            identity = _dig(player, "profile", "playerId")
            if not isinstance(identity, str):
                continue
            names.setdefault(identity, _text(_dig(player, "profile", "nickname"), "névtelen játékos"))
            games = [{"name": _text(_dig(game, "meta", "title"), "ismeretlen játék"),
                      "minutes": _minutes(game.get("playingTime")) or 0} for game in _rows(player, "playedGames")]
            players[identity] = {"minutes": _minutes(player.get("playingTime")) or 0,
                                 "games": sorted(games, key=lambda game: -game["minutes"])[:20]}
        if number < 2:
            days[day["date"]] = {"minutes": _minutes(day.get("playingTime")), "players": players}
    return {"players": names, "days": days}


def _rules(settings: dict) -> dict:
    """By weekday from Monday: [limit in minutes, bedtime, morning], None where there is none."""
    regulations = _dig(settings, "parentalControlSetting", "playTimerRegulations")
    if not isinstance(regulations, dict):
        raise NintendoError("unexpected")
    each_day = regulations.get("timerMode") == "EACH_DAY_OF_THE_WEEK"
    week = []
    for name in DAYS:
        day = _dig(regulations, "eachDayOfTheWeekRegulations", name) if each_day else regulations.get("dailyRegulations")
        limited = _dig(day, "timeToPlayInOneDay", "enabled") is True
        sleeps = _dig(day, "bedtime", "enabled") is True
        week.append([
            _minutes(_dig(day, "timeToPlayInOneDay", "limitTime")) if limited else None,
            _clock(_dig(day, "bedtime", "endingTime")) if sleeps else None,
            _clock(_dig(day, "bedtime", "startingTime")) if sleeps else None,
        ])
    extra = _dig(settings, "ownedDevice", "device", "extraPlayingTime")
    return {
        "week": week,
        "stops": regulations.get("restrictionMode") == "FORCED_TERMINATION",
        "extra": {"minutes": _minutes(_dig(extra, "inOneDay", "duration")) or 0,
                  "unlimited": _dig(extra, "inOneDay", "isInfinity") is True,
                  "bedtime": _clock(_dig(extra, "bedtime", "endTime"))},
    }


@dataclass
class Today:
    """What one console's data means at a moment."""
    minutes: int
    limit: int | None
    bedtime: int | None
    remaining: int | None


def today(console: dict, now: datetime) -> Today | None:
    """None if the console told nothing today, or nobody asked: then nobody knows what was played."""
    if console["read_at"] is None:
        return None
    read_on = datetime.fromtimestamp(console["read_at"], now.tzinfo).date()
    if read_on != now.date():
        return None
    day = console["days"].get(now.date().isoformat())
    told_on = datetime.fromtimestamp(console["updated_at"] or 0, now.tzinfo).date()
    if day is None and told_on < now.date():
        return None
    limit, evening, morning = console["week"][now.weekday()]
    extra = console["extra"]
    played = (day or {}).get("minutes") or 0
    if limit is not None:
        limit = None if extra["unlimited"] else limit + extra["minutes"]
    past_midnight = evening is not None and evening <= (morning or 0)
    if evening is not None and extra["bedtime"] is not None:
        past_midnight = extra["bedtime"] < evening or past_midnight  # only ever moved to later
        evening = extra["bedtime"]
    minute = now.hour * 60 + now.minute
    bounds = [] if limit is None else [max(0, limit - played)]
    last_night = console["week"][(now - timedelta(days=1)).weekday()]
    if last_night[1] is not None and minute < (last_night[2] or 0):
        # Still the night that began yesterday. Nintendo does not say if its bedtime was moved.
        if last_night[1] > last_night[2]:
            return Today(played, limit, last_night[1], None)
        return Today(played, limit, last_night[1], max(0, min([*bounds, last_night[1] - minute])))
    if evening is not None:
        bounds.append(evening + (24 * 60 if past_midnight else 0) - minute)
    return Today(played, limit, evening, max(0, min(bounds)) if bounds else None)
