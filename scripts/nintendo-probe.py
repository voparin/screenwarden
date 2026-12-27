#!/usr/bin/env -S uv run --locked --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["pynintendoparental==2.7.2"]
# ///
"""Read-only look at a parent's Nintendo Switch parental-control data.

Usage: scripts/nintendo-probe.py [--forget]     (needs uv: brew install uv)

An experiment, not part of ScreenWarden: it shows what Nintendo's unofficial
API returns, so we can decide whether to integrate it. uv keeps the locked
dependencies in its own cache, outside the repo.

read_only_guard() refuses every request that is not on its short list, so
nothing in the library can change a setting. The saved session token can
control the parental settings: it is never printed, and --forget deletes it.
"""
import argparse
import asyncio
import contextlib
import json
import logging
import os
import re
import select
import signal
import stat
import sys
import tempfile
import termios
import webbrowser
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import aiohttp
from pynintendoauth.exceptions import HttpException, InvalidSessionTokenException
from pynintendoparental.api import Api
from pynintendoparental.authenticator import Authenticator

ACCOUNTS = "https://accounts.nintendo.com"
MOON = "https://app.lp1.znma.srv.nintendo.net"
REDIRECT = "npf54789befb391a838://auth"

# (method, address, exact query keys): the login, and three reads.
ALLOWED = {
    ("POST", f"{ACCOUNTS}/connect/1.0.0/api/session_token", ()),
    ("POST", f"{ACCOUNTS}/connect/1.0.0/api/token", ()),
    ("GET", "https://api.accounts.nintendo.com/2.0.0/users/me", ()),
    ("GET", f"{MOON}/v3/actions/user/fetchOwnedDevices", ()),
    ("GET", f"{MOON}/v2/actions/playSummary/fetchDailySummaries", ("deviceId",)),
    ("GET", f"{MOON}/v3/actions/parentalControlSetting/fetchParentalControlSetting", ("deviceId",)),
}

DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
REGULATION_KEYS = ("timerMode", "restrictionMode", "dailyRegulations", "eachDayOfTheWeekRegulations")
MISSING = "hiányzik (a Nintendo nem küldte)"
UNEXPECTED = "A Nintendo válasza nem a várt formájú, lehet, hogy megváltozott a szolgáltatás."
MAX_LINK = 16_384
PASTE_START, PASTE_END = b"\x1b[200~", b"\x1b[201~"
QUIET_SECONDS = 0.3

WRITE_FIELDS = """\
Ami a beállításhoz kellene (a könyvtár forrásából; ez a program NEM hívja meg):
  Napi limit és esti lefekvés: POST /v3/actions/parentalControlSetting/updatePlayTimer
    deviceId, playTimerRegulations: timerMode, restrictionMode, dailyRegulations,
    eachDayOfTheWeekRegulations (napi limit: timeToPlayInOneDay.enabled + limitTime percben;
    lefekvés: bedtime.enabled + endingTime este + startingTime reggel)
  Extra idő mára: POST /v2/actions/device/updateExtraPlayingTime
    deviceId, additionalTime percben, status: TO_ADDED (visszavonás: TO_CANCELED)
  Ha az extra idő belelógna a lefekvésbe: POST /v2/actions/device/confirmExtraPlayingTime
    deviceId, additionalTime, withBedtime"""


class ProbeError(Exception):
    """A problem with a message that is safe to show."""


class RequestRefused(ProbeError):
    """The read-only guard stopped a request."""


async def read_only_guard(request, handler):
    """aiohttp middleware: runs before every request, redirects included."""
    url = request.url
    address = f"{url.scheme}://{url.raw_authority}{url.raw_path}"
    if (request.method, address, tuple(url.query.keys())) not in ALLOWED:
        raise RequestRefused(
            f"A program leállított egy nem engedélyezett kérést, mielőtt elment volna: {request.method} "
            f"{clean(url.host)}{clean(url.raw_path)}")
    return await handler(request)


def open_session(connector=None):
    return aiohttp.ClientSession(
        connector=connector, middlewares=(read_only_guard,), timeout=aiohttp.ClientTimeout(total=30))


# --- the saved token ---------------------------------------------------------

def token_path():
    return Path.home() / ".config" / "screenwarden" / "nintendo-session-token"


def load_token():
    try:
        fd = os.open(token_path(), os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    with os.fdopen(fd) as file:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            raise ProbeError(f"A mentett belépés nem a te saját fájlod, ezért nem használom: {token_path()}")
        os.fchmod(fd, 0o600)
        return file.read().strip() or None


def save_token(token):
    path = token_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".nintendo-")  # created with mode 0600
    try:
        with os.fdopen(fd, "w") as file:
            file.write(token)
        os.replace(temp, path)
    except BaseException:
        os.unlink(temp)
        raise


def forget_token():
    for leftover in token_path().parent.glob(".nintendo-*"):  # from a save that was killed halfway
        leftover.unlink(missing_ok=True)
    try:
        token_path().unlink()
    except FileNotFoundError:
        return "Nem volt mentett Nintendo-belépés, nincs mit törölni."
    return ("Töröltem a mentett Nintendo-belépést erről a gépről. "
            "A Nintendo oldalán ettől a belépés még nem szűnik meg.")


# --- login -------------------------------------------------------------------

def set_signals(fd, on):
    """Whether Ctrl+C sends a signal. Off while reading: asyncio would swallow the first one."""
    mode = termios.tcgetattr(fd)
    mode[3] = mode[3] | termios.ISIG if on else mode[3] & ~termios.ISIG
    termios.tcsetattr(fd, termios.TCSANOW, mode)


def drain(fd):
    """Throw away input until it has been quiet, so no late part of a paste reaches the shell."""
    while select.select([fd], [], [], QUIET_SECONDS)[0] and os.read(fd, 4096):
        pass


def read_line(fd):
    """Read up to Enter. Line breaks inside a bracketed paste do not end the line."""
    line, pasting = bytearray(), False
    while char := os.read(fd, 1):
        if char == b"\x03":
            raise KeyboardInterrupt
        if char in (b"\n", b"\r", b"\x04"):
            if pasting:
                continue
            break
        if char in (b"\x7f", b"\x08"):
            del line[-1:]
            continue
        line += char
        for marker, starts in ((PASTE_START, True), (PASTE_END, False)):
            if line.endswith(marker):
                del line[-len(marker):]
                pasting = starts
        if len(line) > MAX_LINK:  # no link is this long; keep only enough to see a marker
            del line[:-len(PASTE_END)]
    return line.decode(errors="replace").strip()


def interrupt(_number, _frame):
    raise KeyboardInterrupt


@contextlib.contextmanager
def hidden_prompt():
    """Yield ask(prompt), and keep the terminal from echoing until the block ends.

    getpass would not do: macOS cuts terminal lines at 1024 characters, and it
    turns echo back on while the rest of a paste may still be arriving.
    """
    try:
        fd = os.open("/dev/tty", os.O_RDWR | os.O_NOCTTY)
    except OSError:
        raise ProbeError("A belépéshez a Terminalból indítsd el a programot.") from None

    def ask(prompt):
        os.write(fd, prompt.encode())
        set_signals(fd, False)
        try:
            line = read_line(fd)
            drain(fd)
        finally:
            set_signals(fd, True)
            os.write(fd, b"\n")
        return line

    try:
        before = termios.tcgetattr(fd)
        hidden = termios.tcgetattr(fd)
        hidden[3] &= ~(termios.ECHO | termios.ICANON)
        hidden[6][termios.VMIN], hidden[6][termios.VTIME] = 1, 0
        # Ctrl+Z and Ctrl+\ would leave the terminal hidden
        hidden[6][termios.VSUSP] = hidden[6][termios.VQUIT] = bytes([os.fpathconf(fd, "PC_VDISABLE") & 0xFF])
        handlers = {number: signal.signal(number, interrupt) for number in (signal.SIGTERM, signal.SIGHUP)}
        try:
            termios.tcsetattr(fd, termios.TCSAFLUSH, hidden)
            os.write(fd, b"\x1b[?2004h")  # bracketed paste on
            yield ask
        finally:
            try:
                set_signals(fd, False)
                os.write(fd, b"\x1b[?2004l")
                drain(fd)
            finally:
                termios.tcsetattr(fd, termios.TCSAFLUSH, before)
                for number, handler in handlers.items():
                    signal.signal(number, handler)
    finally:
        os.close(fd)


def link_problem(link, login_url):
    """Why the pasted link cannot work, or None. Never quotes the link."""
    if not link.startswith(REDIRECT + "#"):
        return f"Ez nem a jó link. A „Select this person” gomb linkje így kezdődik: {REDIRECT}"
    answer = parse_qs(urlsplit(link).fragment)
    if not answer.get("session_token_code"):
        return "A link hiányos, nincs benne a belépési kód. Másold ki újra az egészet."
    if answer.get("state") != parse_qs(urlsplit(login_url).query)["state"]:
        return "Ez a link egy korábbi belépésből való. A most megnyitott oldalról másold ki."
    return None


async def log_in(session, ask, open_browser):
    auth = Authenticator(client_session=session)
    print("Belépés a Nintendo-fiókodba (egyszer kell):\n"
          "  1. Megnyílik a Nintendo oldala a böngészőben. Lépj be a SZÜLŐI fiókkal.\n"
          "  2. A „Select this person” gombra NE kattints: jobb klikk rajta (vagy Ctrl+kattintás),\n"
          "     majd „Link címének másolása”.\n"
          "  3. Illeszd be ide (Cmd+V), és nyomj Entert. A beillesztett link nem látszik, ez szándékos.\n"
          "     Senkinek ne küldd el.\n"
          f"\nHa nem nyílt meg magától, ez a cím:\n{auth.login_url}\n")
    open_browser(auth.login_url)
    for attempts_left in (2, 1, 0):
        link = ask("A link: ")
        problem = link_problem(link, auth.login_url)
        if problem is None:
            break
        if not attempts_left:
            raise ProbeError(problem)
        print(problem)
    try:
        await auth.async_complete_login(link)
    except Exception as error:
        if auth.session_token is not None:
            raise ProbeError(f"{describe(error)}\nA belépésed viszont sikerült, és elmentettem: "
                             "új link nem kell, csak indítsd újra a programot.") from None
        if isinstance(error, HttpException) and 400 <= error.status_code < 500 and error.status_code != 429:
            raise ProbeError("A Nintendo nem fogadta el a linket: hibás vagy már lejárt. "
                             "Indítsd újra a programot, és másold ki frissen a linket.") from None
        raise
    finally:
        if auth.session_token is not None:  # the link works only once
            save_token(auth.session_token)
    print("Sikerült a belépés, legközelebb nem kell.\n")
    return auth


async def resume(session, token):
    auth = Authenticator(session_token=token, client_session=session)
    try:
        await auth.async_complete_login(use_session_token=True)
    except InvalidSessionTokenException as error:  # the library uses it for every HTTP 400
        if error.message != "invalid_grant":
            raise
        raise ProbeError("A mentett belépés lejárt vagy visszavonták. Töröld a --forget kapcsolóval, "
                         "aztán indítsd újra a programot, és lépj be megint.") from None
    return auth


# --- reading Nintendo's answers ----------------------------------------------

def clean(text):
    """Text from outside, without terminal control characters."""
    return "".join(char for char in str(text) if char.isprintable())


def dig(data, *keys):
    """The nested value, or None when any step is missing or has another shape."""
    for key in keys:
        if not isinstance(data, dict):
            return None
        data = data.get(key)
    return data


def rows(data, *keys):
    value = dig(data, *keys)
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []


def number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def duration(minutes):
    minutes = int(minutes)
    return f"{minutes // 60} óra {minutes % 60} perc" if minutes >= 60 else f"{minutes} perc"


def clock_minutes(value):
    hour, minute = number(dig(value, "hour")), number(dig(value, "minute"))
    return None if hour is None or minute is None else hour * 60 + minute


def clock(minutes):
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def timestamp(value, zone):
    value = number(value)
    return datetime.fromtimestamp(value, zone).strftime("%Y-%m-%d %H:%M") if value else None


def until_bedtime(now, evening, morning):
    """Minutes until the evening bedtime; 0 between bedtime and morning."""
    morning = morning or 0
    minute = now.hour * 60 + now.minute
    if evening <= morning:  # moved past midnight
        evening += 24 * 60
    if minute < morning:
        minute += 24 * 60
    return max(0, evening - minute)


def setting_lines(answer, played, now):
    """Limit, extra time, bedtime and remaining time. `played` is None when unknown."""
    regulations = dig(answer, "parentalControlSetting", "playTimerRegulations")
    mode = dig(regulations, "timerMode")
    if mode == "EACH_DAY_OF_THE_WEEK":
        today, source = dig(regulations, "eachDayOfTheWeekRegulations", DAYS[now.weekday()]), "naponta eltérő"
    else:
        today, source = dig(regulations, "dailyRegulations"), "minden nap ugyanaz"

    limit = number(dig(today, "timeToPlayInOneDay", "limitTime"))
    limit_on = dig(today, "timeToPlayInOneDay", "enabled")
    if limit_on is False:
        limit, limit_text = None, "nincs beállítva"
    elif limit is None:
        limit_text = MISSING
    else:
        limit_on, limit_text = True, f"{duration(limit)} ({source})"

    device = dig(answer, "ownedDevice", "device")
    extra = dig(device, "extraPlayingTime")
    extra_known = isinstance(device, dict) and "extraPlayingTime" in device
    unlimited = dig(extra, "inOneDay", "isInfinity") is True
    bonus = 0 if extra is None else number(dig(extra, "inOneDay", "duration"))
    if unlimited:
        extra_text = "ma korlátlan"
    elif bonus:
        extra_text = duration(bonus)
    elif not extra_known:
        extra_text = MISSING
    else:
        extra_text = "nincs" if bonus == 0 else "van, de a mértéke hiányzik"

    bedtime_on = dig(today, "bedtime", "enabled")
    evening = clock_minutes(dig(today, "bedtime", "endingTime"))
    morning = clock_minutes(dig(today, "bedtime", "startingTime"))
    moved = clock_minutes(dig(extra, "bedtime", "endTime"))
    if bedtime_on is False:
        evening, bedtime_text = None, "nincs beállítva"
    elif evening is None:
        bedtime_text = MISSING
    else:
        bedtime_on = True
        bedtime_text = f"este {clock(evening)}" + (f", reggel {clock(morning)}-ig" if morning is not None else "")
        if moved is not None:
            evening = moved
            bedtime_text += f" (ma kitolva eddig: {clock(moved)})"

    if limit_on is None or bedtime_on is None or (limit_on and limit is None) or (bedtime_on and evening is None):
        left_text = "nem számolható, mert hiányzik hozzá adat"
    elif limit is not None and bonus is None and not unlimited:
        left_text = "nem számolható, mert az extra idő mértéke hiányzik"
    else:
        bounds = []
        if limit is not None and not unlimited:
            bounds.append(max(0, limit + bonus - (played or 0)))
        if evening is not None:
            bounds.append(until_bedtime(now, evening, morning))
        if not bounds:
            left_text = "nincs korlát"
        elif played is None and limit is not None and not unlimited:
            left_text = f"legfeljebb {duration(min(bounds))} (a mai játékidő nem ismert)"
        else:
            left_text = f"{duration(min(bounds))} (a program számolta)"
        if bounds and not extra_known:
            left_text += ", az esetleges extra idő nélkül"

    action = {"FORCED_TERMINATION": "a konzol leállítja a játékot", "ALARM": "csak figyelmeztet"}.get(
        dig(regulations, "restrictionMode"), MISSING)
    present = [key for key in REGULATION_KEYS if dig(regulations, key) is not None]
    absent = [key for key in REGULATION_KEYS if key not in present]
    return [
        f"Napi limit: {limit_text}",
        f"Extra idő mára: {extra_text}",
        f"Hátralévő idő: {left_text}",
        f"Lefekvés: {bedtime_text}",
        f"Ha lejár az idő: {action}",
        "Beállításhoz kellő mezők: " + (f"hiányzik: {', '.join(absent)}" if absent else "mind megvan"),
    ]


def today_summary(answer, now):
    today = now.strftime("%Y-%m-%d")
    return next((day for day in rows(answer, "dailySummaries") if day.get("date") == today), None)


def played_lines(answer, now):
    """Today's play time, in total and per player and game."""
    day = today_summary(answer, now)
    if day is None:
        dates = [clean(row["date"]) for row in rows(answer, "dailySummaries") if row.get("date")]
        last = f"az utolsó nap, amiről van: {max(dates)}" if dates else "korábbi napokról sincs"
        return [f"Ma játszott: nincs mai adat ({last}). Vagy nem játszott, vagy a konzol még nem jelentkezett."]
    total = number(day.get("playingTime"))
    lines = [f"Ma játszott: {MISSING if total is None else duration(total)}"]
    players = rows(day, "players")
    if not players:
        lines.append("Játékosonként: nincs adat")
    for player in players:
        minutes = number(player.get("playingTime"))
        name = clean(dig(player, "profile", "nickname") or "névtelen játékos")
        lines.append(f"  {name}: {MISSING if minutes is None else duration(minutes)}")
        games = rows(player, "playedGames")
        if not games:
            lines.append("    játékonként: nincs adat")
        for game in games:
            minutes = number(game.get("playingTime"))
            title = clean(dig(game, "meta", "title") or "ismeretlen játék")
            lines.append(f"    {title}: {MISSING if minutes is None else duration(minutes)}")
    return lines


def sync_lines(device, summaries, settings, zone):
    synced = None
    for source in (dig(settings, "ownedDevice", "device"), device.get("device")):
        synced = synced or timestamp(dig(source, "synchronizedParentalControlSetting", "synchronizedAt"), zone)
    return [f"Utolsó szinkron a konzollal: {synced or MISSING}",
            f"Játékadatok frissítve: {timestamp(dig(summaries, 'lastUpdatedAt'), zone) or MISSING}"]


# --- errors ------------------------------------------------------------------

def http_problem(error):
    """A message without the response body, which could hold private data."""
    code = str(error.error_code or "")
    if error.status_code == 426 or "update_required" in f"{code} {error.message}".lower():
        return ("A Nintendo újabb alkalmazásverziót követel, a használt könyvtár ehhez már régi. "
                "Nem a te hibád: a programot kell frissíteni.")
    if error.status_code in (401, 403):
        return f"A Nintendo megtagadta a hozzáférést (HTTP {error.status_code})."
    if error.status_code == 429:
        return "Túl sok kérés ment a Nintendónak. Várj egy órát, és csak utána próbáld újra."
    if error.status_code >= 500:
        return f"A Nintendo szervere most hibázik (HTTP {error.status_code}). Próbáld később."
    shown = f", {code}" if re.fullmatch(r"[A-Za-z0-9_.-]{1,60}", code) else ""
    return f"A Nintendo hibát jelzett (HTTP {error.status_code}{shown})."


def describe(error):
    """A safe message for any exception. Its own text is never shown: it could hold a secret."""
    if isinstance(error, ProbeError):
        return str(error)
    if isinstance(error, HttpException):
        return http_problem(error)
    if isinstance(error, aiohttp.ClientConnectorCertificateError):
        return "Nem biztonságos a kapcsolat a Nintendóhoz (hibás tanúsítvány), ezért megszakítottam."
    if isinstance(error, (aiohttp.ContentTypeError, json.JSONDecodeError, KeyError)):
        return "A Nintendo érthetetlen választ küldött. Próbáld később."
    if isinstance(error, (aiohttp.ClientError, TimeoutError)):
        return ("Nem érem el a Nintendo szervereit, vagy megszakadt a kapcsolat. "
                "Van internet? Ha igen, próbáld később.")
    return f"Váratlan hiba: {type(error).__name__}."


async def read(call, device_id, key, shape):
    """(answer, problem) for one console's data, so one failure does not hide the rest."""
    try:
        answer = (await call(device_id))["json"]
    except (HttpException, aiohttp.ClientError, TimeoutError) as error:
        return None, describe(error)
    return (answer, None) if isinstance(dig(answer, key), shape) else (None, UNEXPECTED)


# --- main --------------------------------------------------------------------

def local_zone():
    try:
        return ZoneInfo(os.path.realpath("/etc/localtime").split("zoneinfo/", 1)[1])
    except (IndexError, ValueError, OSError, KeyError):
        return ZoneInfo("Europe/Budapest")


async def show(auth, now, zone):
    """Print every console; return whether all data arrived."""
    api = Api(auth=auth, tz=zone.key, lang="en-GB")
    none_linked = "Ehhez a Nintendo-fiókhoz nincs konzol kapcsolva a Szülői felügyelet alkalmazásban."
    try:
        answer = (await api.async_get_account_devices())["json"]
    except HttpException as error:
        raise ProbeError(none_linked if error.status_code == 404 else http_problem(error)) from None
    if not isinstance(dig(answer, "ownedDevices"), list):
        raise ProbeError(UNEXPECTED)
    devices = rows(answer, "ownedDevices")
    if not devices:
        raise ProbeError(none_linked)

    complete = True
    for device in devices:
        print(f"== {clean(device.get('label') or 'névtelen konzol')} ==")
        device_id = device.get("deviceId")
        if not device_id:
            print("A konzol azonosítója hiányzik, az adatai nem kérhetők le.\n")
            complete = False
            continue
        summaries, played_problem = await read(
            api.async_get_device_daily_summaries, device_id, "dailySummaries", list)
        settings, setting_problem = await read(
            api.async_get_device_parental_control_setting, device_id, "parentalControlSetting", dict)
        played = number(dig(today_summary(summaries, now), "playingTime"))
        lines = ([f"Játékidő: nem sikerült lekérni. {played_problem}"] if played_problem
                 else played_lines(summaries, now))
        lines += ([f"Beállítások: nem sikerült lekérni. {setting_problem}"] if setting_problem
                  else setting_lines(settings, played, now))
        lines += sync_lines(device, summaries, settings, zone)
        print("\n".join(lines) + "\n")
        complete = complete and not played_problem and not setting_problem
    print(WRITE_FIELDS)
    return complete


async def probe(prompt=hidden_prompt, open_browser=webbrowser.open, connector=None, now=None):
    zone = local_zone()
    token = load_token()
    async with open_session(connector) as session:
        if token:
            auth = await resume(session, token)
        else:
            with prompt() as ask:
                auth = await log_in(session, ask, open_browser)
        return await show(auth, now or datetime.now(zone), zone)


def run():
    """Exit code. No traceback, see describe()."""
    try:
        return 0 if asyncio.run(probe()) else 1
    except KeyboardInterrupt:
        message = "Megszakítva."
    except Exception as error:  # noqa: BLE001
        message = describe(error)
    print(message, file=sys.stderr)
    return 1


def main():
    parser = argparse.ArgumentParser(
        description="Megmutatja a Nintendo Switch szülői felügyelet adatait. Csak olvas, semmit nem állít át.")
    parser.add_argument("--forget", action="store_true", help="törli az erre a gépre mentett Nintendo-belépést")
    options = parser.parse_args()
    logging.disable(logging.CRITICAL)  # the library logs addresses and answers
    if options.forget:
        print(forget_token())
        return 0
    return run()


if __name__ == "__main__":
    sys.exit(main())
